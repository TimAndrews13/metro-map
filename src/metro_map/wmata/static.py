"""Normalize the WMATA rail GTFS archive into static map artifacts.

The pipeline is:

1. Download ``rail-gtfs-static.zip``.
2. Parse stations, platforms, routes, trips, stop times, and shapes.
3. Aggregate station -> line service from ``stop_times`` and ``trips``.
4. Select one canonical polyline per route and direction.
5. Emit GeoJSON, a runtime lookup index, and a provenance manifest.

Only the aggregate of ``stop_times`` is kept; individual schedules are
discarded after station-line membership is computed.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import HttpUrl, ValidationError

from metro_map.config import (
    RAIL_STATIC_PATH,
    RAIL_STATIC_URL,
    STATIC_DIR,
    USER_AGENT,
    get_api_key,
)
from metro_map.models import (
    ROUTE_ORDER,
    ROUTE_TO_LINE,
    CorridorSegment,
    Platform,
    Route,
    RouteId,
    Shape,
    StaticCounts,
    StaticManifest,
    Station,
)
from metro_map.wmata.corridors import split_shared_track
from metro_map.wmata.gtfs import GtfsArchive, GtfsRow

Direction = Literal[0, 1]

REQUIRED_TABLES: tuple[str, ...] = (
    "stops.txt",
    "routes.txt",
    "trips.txt",
    "stop_times.txt",
    "shapes.txt",
)
DIRECTIONS: tuple[Direction, ...] = (0, 1)

# A shape this much shorter than the longest shape for the same route and
# direction is treated as a short-turn and replaced by the full-length shape.
SHORT_TURN_RATIO = 0.90

# Generous bounding box for the Metrorail service area. Used only for strict
# builds so synthetic fixtures can opt out.
DC_BBOX = (38.75, 39.20, -77.55, -76.80)

SCHEMA_VERSION = 1

ARTIFACT_STATIONS = "rail-stations.geojson"
ARTIFACT_LINES = "rail-lines.geojson"
ARTIFACT_INDEX = "rail-index.json"
ARTIFACT_CORRIDORS = "rail-corridors.geojson"
ARTIFACT_MANIFEST = "static-manifest.json"
ARTIFACTS: tuple[str, ...] = (
    ARTIFACT_STATIONS,
    ARTIFACT_LINES,
    ARTIFACT_CORRIDORS,
    ARTIFACT_INDEX,
)

# A station farther than this from its route's canonical shape means the shape
# and the stop list disagree; strict builds reject it.
MAX_STATION_SHAPE_DISTANCE_M = 500.0


class StaticError(Exception):
    """Base class for static GTFS failures."""


class StaticFetchError(StaticError):
    """The archive could not be downloaded."""


class StaticDataError(StaticError):
    """The archive contents are missing required data or are inconsistent."""


@dataclass(frozen=True)
class _Trip:
    trip_id: str
    route_id: RouteId
    direction_id: Direction
    shape_id: str
    headsign: str | None


@dataclass(frozen=True)
class _ShapeCandidate:
    shape_id: str
    trip_count: int
    point_count: int
    distance: float


@dataclass(frozen=True)
class StaticDataset:
    """The parsed models and manifest produced by :func:`build_static`."""

    manifest: StaticManifest
    stations: tuple[Station, ...]
    platforms: tuple[Platform, ...]
    routes: tuple[Route, ...]
    shapes: tuple[Shape, ...]
    corridors: tuple[CorridorSegment, ...]
    index: dict[str, Any]


def fetch_static(
    api_key: str | None = None,
    *,
    dest: Path | None = None,
    force: bool = False,
    timeout: float = 60.0,
) -> Path:
    """Download the rail GTFS archive, reusing an existing copy unless forced."""
    key = api_key or get_api_key()
    if not key:
        raise StaticFetchError("WMATA_API_KEY is not set; add it to .env")

    target = Path(dest) if dest is not None else RAIL_STATIC_PATH
    if target.exists() and not force:
        return target

    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(f"{target.name}.part")

    try:
        download_archive(key, part, timeout=timeout)
        os.replace(part, target)
    except StaticFetchError:
        part.unlink(missing_ok=True)
        raise
    except OSError as exc:
        part.unlink(missing_ok=True)
        raise StaticFetchError(f"GTFS download failed: {exc}") from exc

    return target


@dataclass(frozen=True)
class CacheValidators:
    """HTTP cache validators WMATA returned with a downloaded archive."""

    etag: str | None = None
    last_modified: str | None = None


def download_archive(
    api_key: str,
    destination: Path,
    *,
    validators: CacheValidators | None = None,
    timeout: float = 60.0,
) -> CacheValidators | None:
    """Stream the rail GTFS archive to ``destination``.

    With ``validators`` the request is conditional. Returns ``None`` when WMATA
    answers ``304 Not Modified`` (``destination`` is not written); otherwise
    returns the validators of the new archive. The caller owns ``destination``
    and must remove it if it is not used.
    """
    headers = {"Accept": "application/zip, application/octet-stream"}
    if validators is not None:
        if validators.etag:
            headers["If-None-Match"] = validators.etag
        if validators.last_modified:
            headers["If-Modified-Since"] = validators.last_modified

    try:
        with (
            httpx.Client(
                timeout=timeout,
                follow_redirects=True,
                headers={"api_key": api_key, "User-Agent": USER_AGENT},
            ) as client,
            client.stream("GET", RAIL_STATIC_URL, headers=headers) as response,
        ):
            if response.status_code == 304:
                return None
            if response.status_code >= 400:
                raise StaticFetchError(f"GTFS download failed with HTTP {response.status_code}")
            with destination.open("wb") as handle:
                for chunk in response.iter_bytes():
                    handle.write(chunk)
            result = CacheValidators(
                etag=response.headers.get("etag") or None,
                last_modified=response.headers.get("last-modified") or None,
            )
    except (httpx.HTTPError, OSError) as exc:
        raise StaticFetchError(f"GTFS download failed: {exc}") from exc

    if destination.stat().st_size == 0:
        raise StaticFetchError("GTFS download returned an empty archive")
    return result


def build_static(
    archive_path: Path | None = None,
    *,
    output_dir: Path | None = None,
    source_url: str = RAIL_STATIC_URL,
    strict: bool = True,
) -> StaticDataset:
    """Parse a rail GTFS archive and write the static artifacts.

    ``strict`` enables whole-feed checks (all six routes, both directions per
    route, every station served, and coordinates inside the service bbox).
    Tests and partial feeds can disable it.
    """
    archive = Path(archive_path) if archive_path is not None else RAIL_STATIC_PATH
    if not archive.exists():
        raise StaticError(f"GTFS archive not found: {archive}; run fetch-static first")
    output = Path(output_dir) if output_dir is not None else STATIC_DIR

    with GtfsArchive(archive) as gtfs:
        gtfs.validate(REQUIRED_TABLES)

        routes_by_id = _read_routes(gtfs, strict=strict)
        station_rows, platform_rows = _read_stops(gtfs)
        station_ids = _check_station_rows(station_rows)
        platform_to_station = _platform_station_map(platform_rows, station_ids, strict=strict)
        trips = _read_trips(gtfs, routes_by_id, strict=strict)
        shape_points = _read_shape_points(gtfs)
        shapes = _select_canonical_shapes(
            trips,
            shape_points,
            routes_by_id,
            strict=strict,
        )
        canonical_trips = _canonical_trips(trips, shapes)
        station_routes, stop_time_count, trip_stations = _aggregate_station_routes(
            gtfs,
            trips,
            platform_to_station,
            station_ids,
            record=set(canonical_trips),
            strict=strict,
        )
        station_orders = _station_orders(canonical_trips, trip_stations, strict=strict)

        kept_station_ids = (
            station_ids
            if strict
            else {station_id for station_id in station_ids if station_routes.get(station_id)}
        )
        platforms = _build_platforms(platform_rows, kept_station_ids, strict=strict)
        stations = _build_stations(
            station_rows,
            platforms,
            station_routes,
            _terminals(station_orders),
            strict=strict,
        )
        _validate_geometry(stations, shapes, strict=strict)
        corridors = _build_corridors(shapes, station_orders, stations, strict=strict)
        # Transfers are judged on station-to-station track, before junctions
        # are added: lines that split just past a station still split there.
        stations = _mark_transfers(stations, corridors)
        corridors = split_shared_track(corridors)

        routes = tuple(sorted(routes_by_id.values(), key=lambda route: ROUTE_ORDER[route.route_id]))
        index = _build_index(routes, stations, platforms)
        feed_start_date, feed_end_date = _read_feed_dates(gtfs)

        manifest = StaticManifest(
            source_url=HttpUrl(source_url),
            archive_bytes=archive.stat().st_size,
            archive_sha256=_sha256(archive),
            downloaded_at=_archive_timestamp(archive),
            feed_start_date=feed_start_date,
            feed_end_date=feed_end_date,
            counts=StaticCounts(
                stations=len(stations),
                platforms=len(platforms),
                routes=len(routes),
                trips=len(trips),
                shapes=len(shape_points),
                shape_points=sum(len(points) for points in shape_points.values()),
                stop_times=stop_time_count,
            ),
            artifacts=ARTIFACTS,
        )

    _write_artifacts(output, stations, shapes, corridors, index, manifest)
    return StaticDataset(
        manifest=manifest,
        stations=stations,
        platforms=platforms,
        routes=routes,
        shapes=shapes,
        corridors=corridors,
        index=index,
    )


def _read_routes(archive: GtfsArchive, *, strict: bool) -> dict[RouteId, Route]:
    rows = archive.read_table(
        "routes.txt",
        required_columns=[
            "route_id",
            "route_short_name",
            "route_long_name",
            "route_color",
            "route_text_color",
        ],
    )
    routes: dict[RouteId, Route] = {}
    for row in rows:
        raw_id = _require(row["route_id"], "routes.txt route_id")
        if raw_id not in ROUTE_TO_LINE:
            if strict:
                raise StaticDataError(f"routes.txt has unknown route_id {raw_id!r}")
            continue
        route_id = raw_id
        try:
            route = Route(
                route_id=route_id,
                line_code=ROUTE_TO_LINE[route_id],
                short_name=_require(row["route_short_name"], f"route {route_id} short name"),
                long_name=_require(row["route_long_name"], f"route {route_id} long name"),
                color=row["route_color"] or row["route_id"],
                text_color=row["route_text_color"] or "FFFFFF",
                route_type=_parse_int(row.get("route_type", "1") or "1", f"route {route_id} type"),
                network_id=row.get("network_id") or None,
            )
        except ValidationError as exc:
            raise StaticDataError(f"invalid route record {route_id!r}: {exc}") from exc
        if route_id in routes:
            raise StaticDataError(f"routes.txt repeats route_id {route_id!r}")
        routes[route_id] = route

    if not routes:
        raise StaticDataError("routes.txt has no known Metrorail routes")
    if strict:
        missing = sorted(set(ROUTE_TO_LINE) - set(routes))
        if missing:
            raise StaticDataError(f"routes.txt is missing routes: {', '.join(missing)}")
    return routes


def _read_stops(archive: GtfsArchive) -> tuple[list[GtfsRow], list[GtfsRow]]:
    rows = archive.read_table(
        "stops.txt",
        required_columns=[
            "stop_id",
            "stop_name",
            "stop_lat",
            "stop_lon",
            "location_type",
            "parent_station",
        ],
    )
    stations = [row for row in rows if row["location_type"] == "1"]
    platforms = [row for row in rows if row["location_type"] == "0"]
    if not stations:
        raise StaticDataError("stops.txt has no station (location_type=1) rows")
    if not platforms:
        raise StaticDataError("stops.txt has no platform (location_type=0) rows")
    return stations, platforms


def _check_station_rows(station_rows: list[GtfsRow]) -> set[str]:
    station_ids: set[str] = set()
    for row in station_rows:
        station_id = _require(row["stop_id"], "stops.txt station stop_id")
        if station_id in station_ids:
            raise StaticDataError(f"stops.txt repeats station stop_id {station_id!r}")
        station_ids.add(station_id)
    return station_ids


def _platform_station_map(
    platform_rows: list[GtfsRow],
    station_ids: set[str],
    *,
    strict: bool,
) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for row in platform_rows:
        platform_id = _require(row["stop_id"], "stops.txt platform stop_id")
        parent = _require(row["parent_station"], f"platform {platform_id} parent_station")
        if parent not in station_ids:
            raise StaticDataError(
                f"platform {platform_id!r} references unknown parent station {parent!r}"
            )
        if platform_id in mapping:
            raise StaticDataError(f"stops.txt repeats platform stop_id {platform_id!r}")
        mapping[platform_id] = parent
    if strict and len(mapping) != len(platform_rows):
        raise StaticDataError("stops.txt has duplicate platform rows")
    return mapping


def _read_trips(
    archive: GtfsArchive,
    routes: dict[RouteId, Route],
    *,
    strict: bool,
) -> dict[str, _Trip]:
    rows = archive.read_table(
        "trips.txt",
        required_columns=["route_id", "trip_id", "trip_headsign", "direction_id", "shape_id"],
    )
    trips: dict[str, _Trip] = {}
    for row in rows:
        trip_id = _require(row["trip_id"], "trips.txt trip_id")
        raw_route = _require(row["route_id"], f"trip {trip_id} route_id")
        if raw_route not in routes:
            if strict:
                raise StaticDataError(f"trip {trip_id!r} references unknown route_id {raw_route!r}")
            continue
        route_id = raw_route
        shape_id = row["shape_id"]
        if not shape_id:
            if strict:
                raise StaticDataError(f"trip {trip_id!r} has no shape_id")
            continue
        direction_id = _parse_direction(row["direction_id"], f"trip {trip_id} direction_id")
        trip = _Trip(
            trip_id=trip_id,
            route_id=route_id,
            direction_id=direction_id,
            shape_id=shape_id,
            headsign=row["trip_headsign"] or None,
        )
        previous = trips.get(trip_id)
        if previous is not None and previous != trip:
            raise StaticDataError(f"trips.txt repeats trip_id {trip_id!r} with different data")
        trips[trip_id] = trip

    if not trips:
        raise StaticDataError("trips.txt has no usable trips")
    return trips


def _aggregate_station_routes(
    archive: GtfsArchive,
    trips: dict[str, _Trip],
    platform_to_station: dict[str, str],
    station_ids: set[str],
    *,
    record: set[str] | None = None,
    strict: bool,
) -> tuple[dict[str, set[RouteId]], int, dict[str, list[tuple[int, str]]]]:
    """Aggregate station -> routes; also keep the stop order of ``record`` trips."""
    station_routes: dict[str, set[RouteId]] = defaultdict(set)
    trip_stations: dict[str, list[tuple[int, str]]] = defaultdict(list)
    recorded = record or set()
    stop_time_count = 0
    for row in archive.iter_table(
        "stop_times.txt",
        required_columns=["trip_id", "stop_id", "stop_sequence"],
    ):
        stop_time_count += 1
        stop_id = row["stop_id"]
        trip_id = row["trip_id"]
        station_id = platform_to_station.get(stop_id)
        if station_id is None:
            if strict:
                raise StaticDataError(f"stop_times.txt references unknown platform {stop_id!r}")
            continue
        if station_id not in station_ids:
            raise StaticDataError(
                f"stop_times.txt maps platform {stop_id!r} to unknown station {station_id!r}"
            )
        trip = trips.get(trip_id)
        if trip is None:
            if strict:
                raise StaticDataError(f"stop_times.txt references unknown trip {trip_id!r}")
            continue
        station_routes[station_id].add(trip.route_id)
        if trip_id in recorded:
            sequence = _parse_int(row["stop_sequence"], f"trip {trip_id} stop_sequence")
            trip_stations[trip_id].append((sequence, station_id))

    if stop_time_count == 0:
        raise StaticDataError("stop_times.txt has no rows")
    return dict(station_routes), stop_time_count, dict(trip_stations)


ShapeKey = tuple[RouteId, Direction]


def _canonical_trips(trips: dict[str, _Trip], shapes: tuple[Shape, ...]) -> dict[str, ShapeKey]:
    """Trips that run on a canonical shape, keyed to that shape's route and direction."""
    canonical = {(shape.route_id, shape.direction_id): shape.shape_id for shape in shapes}
    return {
        trip.trip_id: (trip.route_id, trip.direction_id)
        for trip in trips.values()
        if canonical.get((trip.route_id, trip.direction_id)) == trip.shape_id
    }


def _station_orders(
    canonical_trips: dict[str, ShapeKey],
    trip_stations: dict[str, list[tuple[int, str]]],
    *,
    strict: bool,
) -> dict[ShapeKey, tuple[str, ...]]:
    """The station order of each canonical shape, from its longest trip."""
    best: dict[ShapeKey, tuple[str, ...]] = {}
    # Sorted trip_ids plus a strict ">" keep the smallest trip_id among the
    # longest stop lists, so rebuilds are deterministic.
    for trip_id in sorted(canonical_trips):
        key = canonical_trips[trip_id]
        order: list[str] = []
        for _, station_id in sorted(trip_stations.get(trip_id, [])):
            if not order or order[-1] != station_id:
                order.append(station_id)
        if len(order) > len(best.get(key, ())):
            best[key] = tuple(order)

    orders = {key: order for key, order in best.items() if len(order) >= 2}
    if strict:
        missing = sorted(set(canonical_trips.values()) - set(orders))
        if missing:
            labels = ", ".join(f"{route_id}/{direction}" for route_id, direction in missing)
            raise StaticDataError(f"no station order for canonical shapes: {labels}")
    return orders


def _terminals(station_orders: dict[ShapeKey, tuple[str, ...]]) -> dict[str, set[RouteId]]:
    terminals: dict[str, set[RouteId]] = defaultdict(set)
    for (route_id, _), order in station_orders.items():
        terminals[order[0]].add(route_id)
        terminals[order[-1]].add(route_id)
    return dict(terminals)


def _read_shape_points(
    archive: GtfsArchive,
) -> dict[str, list[tuple[int, float, float, float]]]:
    points: dict[str, list[tuple[int, float, float, float]]] = defaultdict(list)
    for row in archive.iter_table(
        "shapes.txt",
        required_columns=["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
    ):
        shape_id = _require(row["shape_id"], "shapes.txt shape_id")
        sequence = _parse_int(row["shape_pt_sequence"], f"shape {shape_id} sequence")
        lat = _parse_float(row["shape_pt_lat"], f"shape {shape_id} latitude")
        lon = _parse_float(row["shape_pt_lon"], f"shape {shape_id} longitude")
        distance = (
            _parse_float(row["shape_dist_traveled"], f"shape {shape_id} distance")
            if row.get("shape_dist_traveled")
            else 0.0
        )
        points[shape_id].append((sequence, lat, lon, distance))

    if not points:
        raise StaticDataError("shapes.txt has no points")
    for shape_id, rows in points.items():
        rows.sort(key=lambda item: item[0])
        sequences = [item[0] for item in rows]
        if len(set(sequences)) != len(sequences):
            raise StaticDataError(f"shape {shape_id!r} repeats shape_pt_sequence")
    return dict(points)


def _select_canonical_shapes(
    trips: dict[str, _Trip],
    shape_points: dict[str, list[tuple[int, float, float, float]]],
    routes: dict[RouteId, Route],
    *,
    strict: bool,
) -> tuple[Shape, ...]:
    trip_counts: Counter[tuple[RouteId, Direction, str]] = Counter()
    headsigns: dict[tuple[RouteId, Direction, str], Counter[str]] = defaultdict(Counter)
    for trip in trips.values():
        trip_key = (trip.route_id, trip.direction_id, trip.shape_id)
        trip_counts[trip_key] += 1
        if trip.headsign:
            headsigns[trip_key][trip.headsign] += 1

    grouped: dict[tuple[RouteId, Direction], list[_ShapeCandidate]] = defaultdict(list)
    for (route_id, direction_id, shape_id), count in trip_counts.items():
        rows = shape_points.get(shape_id)
        if rows is None:
            if strict:
                raise StaticDataError(f"trip shapes reference missing shape {shape_id!r}")
            continue
        grouped[(route_id, direction_id)].append(
            _ShapeCandidate(
                shape_id=shape_id,
                trip_count=count,
                point_count=len(rows),
                distance=rows[-1][3],
            )
        )

    shapes: list[Shape] = []
    for group in sorted(grouped, key=lambda item: (ROUTE_ORDER[item[0]], item[1])):
        route_id, direction_id = group
        candidates = grouped[group]
        if not candidates:
            continue
        best = max(
            candidates,
            key=lambda item: (item.trip_count, item.point_count, item.distance, item.shape_id),
        )
        longest = max(
            candidates,
            key=lambda item: (item.distance, item.trip_count, item.point_count, item.shape_id),
        )
        if longest.distance > 0 and best.distance < longest.distance * SHORT_TURN_RATIO:
            best = longest

        rows = shape_points[best.shape_id]
        points = tuple((lon, lat) for _, lat, lon, _ in rows)
        headsign_counts = headsigns.get((route_id, direction_id, best.shape_id))
        headsign = headsign_counts.most_common(1)[0][0] if headsign_counts else None
        try:
            shapes.append(
                Shape(
                    shape_id=best.shape_id,
                    route_id=route_id,
                    direction_id=direction_id,
                    points=points,
                    headsign=headsign,
                    trip_count=best.trip_count,
                )
            )
        except ValidationError as exc:
            raise StaticDataError(f"invalid geometry for shape {best.shape_id!r}: {exc}") from exc

    if not shapes:
        raise StaticDataError("no canonical shapes could be selected")
    if strict:
        expected = {(route_id, direction) for route_id in routes for direction in DIRECTIONS}
        missing = sorted(expected - set(grouped), key=lambda item: (ROUTE_ORDER[item[0]], item[1]))
        if missing:
            labels = ", ".join(f"{route_id}/{direction}" for route_id, direction in missing)
            raise StaticDataError(f"missing canonical shapes for route/direction: {labels}")
    return tuple(shapes)


def _build_platforms(
    platform_rows: list[GtfsRow],
    kept_station_ids: set[str],
    *,
    strict: bool,
) -> tuple[Platform, ...]:
    platforms: list[Platform] = []
    for row in platform_rows:
        platform_id = _require(row["stop_id"], "stops.txt platform stop_id")
        station_id = _require(row["parent_station"], f"platform {platform_id} parent_station")
        if station_id not in kept_station_ids:
            if strict:
                raise StaticDataError(
                    f"platform {platform_id!r} belongs to an unkept station {station_id!r}"
                )
            continue
        code, track = _platform_code(platform_id)
        try:
            platforms.append(
                Platform(
                    platform_id=platform_id,
                    station_id=station_id,
                    name=_require(row["stop_name"], f"platform {platform_id} name"),
                    lat=_parse_float(row["stop_lat"], f"platform {platform_id} latitude"),
                    lon=_parse_float(row["stop_lon"], f"platform {platform_id} longitude"),
                    code=code,
                    track=track,
                )
            )
        except ValidationError as exc:
            raise StaticDataError(f"invalid platform record {platform_id!r}: {exc}") from exc
    platforms.sort(key=lambda platform: platform.platform_id)
    return tuple(platforms)


def _build_stations(
    station_rows: list[GtfsRow],
    platforms: tuple[Platform, ...],
    station_routes: dict[str, set[RouteId]],
    terminals: dict[str, set[RouteId]],
    *,
    strict: bool,
) -> tuple[Station, ...]:
    platform_ids: dict[str, list[str]] = defaultdict(list)
    for platform in platforms:
        platform_ids[platform.station_id].append(platform.platform_id)

    stations: list[Station] = []
    for row in station_rows:
        station_id = _require(row["stop_id"], "stops.txt station stop_id")
        route_ids = station_routes.get(station_id, set())
        if not route_ids:
            if strict:
                raise StaticDataError(f"station {station_id!r} is not served by any route")
            continue
        ordered_routes = tuple(sorted(route_ids, key=ROUTE_ORDER.__getitem__))
        try:
            stations.append(
                Station(
                    station_id=station_id,
                    name=_require(row["stop_name"], f"station {station_id} name"),
                    codes=_station_codes(station_id),
                    lat=_parse_float(row["stop_lat"], f"station {station_id} latitude"),
                    lon=_parse_float(row["stop_lon"], f"station {station_id} longitude"),
                    route_ids=ordered_routes,
                    platform_ids=tuple(platform_ids.get(station_id, [])),
                    terminal_for=tuple(terminals.get(station_id, ())),
                )
            )
        except ValidationError as exc:
            raise StaticDataError(f"invalid station record {station_id!r}: {exc}") from exc
    stations.sort(key=lambda station: station.station_id)
    return tuple(stations)


@dataclass(frozen=True)
class _Piece:
    """One canonical shape's track between two consecutive stations."""

    route_id: RouteId
    direction_id: Direction
    from_station_id: str
    to_station_id: str
    points: tuple[tuple[float, float], ...]


def _build_corridors(
    shapes: tuple[Shape, ...],
    station_orders: dict[ShapeKey, tuple[str, ...]],
    stations: tuple[Station, ...],
    *,
    strict: bool,
) -> tuple[CorridorSegment, ...]:
    """Split canonical shapes at stations and merge pieces shared by several routes.

    Each segment takes its geometry and direction from a direction-0 piece when
    one exists (lowest ``ROUTE_ORDER`` first). Routes that share track run the
    same way in direction 0, so a corridor's segments are all drawn the same
    way and per-route offsets stay on the same side from segment to segment.
    """
    coordinates = {station.station_id: (station.lon, station.lat) for station in stations}
    pieces: dict[frozenset[str], list[_Piece]] = defaultdict(list)
    for shape in shapes:
        order = station_orders.get((shape.route_id, shape.direction_id))
        if order is None:
            continue
        for piece in _cut_shape(shape, order, coordinates, strict=strict):
            pieces[frozenset((piece.from_station_id, piece.to_station_id))].append(piece)

    corridors: list[CorridorSegment] = []
    for group in pieces.values():
        reference = min(
            group,
            key=lambda piece: (piece.direction_id, ROUTE_ORDER[piece.route_id]),
        )
        try:
            corridors.append(
                CorridorSegment(
                    from_node_id=reference.from_station_id,
                    to_node_id=reference.to_station_id,
                    route_ids=tuple(piece.route_id for piece in group),
                    points=reference.points,
                )
            )
        except ValidationError as exc:
            raise StaticDataError(
                f"invalid corridor {reference.from_station_id}-{reference.to_station_id}: {exc}"
            ) from exc

    if strict:
        covered = {station_id for key in pieces for station_id in key}
        uncovered = sorted(set(coordinates) - covered)
        if uncovered:
            raise StaticDataError(f"stations missing from corridors: {', '.join(uncovered)}")
    corridors.sort(key=lambda corridor: corridor.segment_id)
    return tuple(corridors)


def _mark_transfers(
    stations: tuple[Station, ...],
    corridors: tuple[CorridorSegment, ...],
) -> tuple[Station, ...]:
    """Flag stations whose adjacent segments carry different sets of lines."""
    route_sets: dict[str, set[tuple[RouteId, ...]]] = defaultdict(set)
    for corridor in corridors:
        route_sets[corridor.from_node_id].add(corridor.route_ids)
        route_sets[corridor.to_node_id].add(corridor.route_ids)
    return tuple(
        station.model_copy(update={"is_transfer": len(route_sets.get(station.station_id, ())) > 1})
        for station in stations
    )


def _cut_shape(
    shape: Shape,
    order: tuple[str, ...],
    coordinates: dict[str, tuple[float, float]],
    *,
    strict: bool,
) -> list[_Piece]:
    """Cut ``shape`` at each station of ``order``, searching forward along the shape."""
    points = shape.points
    cuts: list[tuple[str, int]] = []
    start = 0
    for station_id in order:
        station = coordinates.get(station_id)
        if station is None:
            continue
        index = min(
            range(start, len(points)),
            key=lambda i: _distance_m(points[i], station),
        )
        distance = _distance_m(points[index], station)
        if strict and distance > MAX_STATION_SHAPE_DISTANCE_M:
            raise StaticDataError(
                f"station {station_id} is {distance:.0f} m from shape {shape.shape_id}"
            )
        cuts.append((station_id, index))
        start = index

    pieces: list[_Piece] = []
    for (from_id, from_index), (to_id, to_index) in itertools.pairwise(cuts):
        piece_points = (
            points[from_index : to_index + 1]
            if to_index > from_index
            else (coordinates[from_id], coordinates[to_id])
        )
        pieces.append(
            _Piece(
                route_id=shape.route_id,
                direction_id=shape.direction_id,
                from_station_id=from_id,
                to_station_id=to_id,
                points=tuple(piece_points),
            )
        )
    return pieces


def _distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Approximate distance in metres between two ``(lon, lat)`` points."""
    mean_lat = math.radians((a[1] + b[1]) / 2)
    dx = (a[0] - b[0]) * math.cos(mean_lat) * 111_320.0
    dy = (a[1] - b[1]) * 110_540.0
    return math.hypot(dx, dy)


def _validate_geometry(
    stations: tuple[Station, ...],
    shapes: tuple[Shape, ...],
    *,
    strict: bool,
) -> None:
    if not strict:
        return
    for station in stations:
        _check_bbox(station.lat, station.lon, f"station {station.station_id}")
    for shape in shapes:
        for lon, lat in shape.points:
            _check_bbox(lat, lon, f"shape {shape.shape_id}")


def _check_bbox(lat: float, lon: float, label: str) -> None:
    min_lat, max_lat, min_lon, max_lon = DC_BBOX
    if not (min_lat <= lat <= max_lat and min_lon <= lon <= max_lon):
        raise StaticDataError(f"{label} coordinate ({lat}, {lon}) is outside the service bbox")


def _build_index(
    routes: tuple[Route, ...],
    stations: tuple[Station, ...],
    platforms: tuple[Platform, ...],
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "routes": {
            route.route_id: {
                "line_code": route.line_code,
                "short_name": route.short_name,
                "long_name": route.long_name,
                "color": route.color,
                "text_color": route.text_color,
            }
            for route in routes
        },
        "stations": {
            station.station_id: {
                "name": station.name,
                "codes": list(station.codes),
                "route_ids": list(station.route_ids),
            }
            for station in stations
        },
        "platforms": {platform.platform_id: platform.to_index_entry() for platform in platforms},
    }


def _read_feed_dates(archive: GtfsArchive) -> tuple[date | None, date | None]:
    if not archive.has_table("feed_info.txt"):
        return None, None
    rows = archive.read_table("feed_info.txt")
    if not rows:
        return None, None
    row = rows[0]
    return (
        _parse_feed_date(row.get("feed_start_date", "")),
        _parse_feed_date(row.get("feed_end_date", "")),
    )


def _write_artifacts(
    output_dir: Path,
    stations: tuple[Station, ...],
    shapes: tuple[Shape, ...],
    corridors: tuple[CorridorSegment, ...],
    index: dict[str, Any],
    manifest: StaticManifest,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        output_dir / ARTIFACT_CORRIDORS,
        {
            "type": "FeatureCollection",
            "features": [
                feature for corridor in corridors for feature in corridor.to_geojson_features()
            ],
        },
    )
    _write_json(
        output_dir / ARTIFACT_STATIONS,
        {
            "type": "FeatureCollection",
            "features": [station.to_geojson_feature() for station in stations],
        },
    )
    _write_json(
        output_dir / ARTIFACT_LINES,
        {
            "type": "FeatureCollection",
            "features": [shape.to_geojson_feature() for shape in shapes],
        },
    )
    _write_json(output_dir / ARTIFACT_INDEX, index)
    _write_json(
        output_dir / ARTIFACT_MANIFEST,
        manifest.model_dump(mode="json"),
    )


def _write_json(path: Path, payload: Any) -> None:
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _archive_timestamp(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def _station_codes(station_id: str) -> tuple[str, ...]:
    suffix = station_id.removeprefix("STN_")
    return tuple(suffix.split("_"))


def _platform_code(platform_id: str) -> tuple[str | None, str | None]:
    suffix = platform_id.removeprefix("PF_")
    parts = suffix.split("_")
    code = parts[0] if parts and parts[0] else None
    track = parts[1] if len(parts) > 1 and parts[1] in {"1", "2"} else None
    return code, track


def _require(value: str, context: str) -> str:
    if not value:
        raise StaticDataError(f"missing {context}")
    return value


def _parse_float(value: str, context: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise StaticDataError(f"invalid {context}: {value!r}") from exc


def _parse_int(value: str, context: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise StaticDataError(f"invalid {context}: {value!r}") from exc


def _parse_direction(value: str, context: str) -> Direction:
    if value == "0":
        return 0
    if value == "1":
        return 1
    raise StaticDataError(f"invalid {context}: {value!r}")


def _parse_feed_date(value: str) -> date | None:
    text = value.strip()
    if not text:
        return None
    try:
        if len(text) == 8 and text.isdigit():
            return date(int(text[:4]), int(text[4:6]), int(text[6:]))
        return date.fromisoformat(text)
    except ValueError as exc:
        raise StaticDataError(f"invalid feed date {value!r}") from exc


__all__ = [
    "ARTIFACTS",
    "ARTIFACT_CORRIDORS",
    "ARTIFACT_INDEX",
    "ARTIFACT_LINES",
    "ARTIFACT_MANIFEST",
    "ARTIFACT_STATIONS",
    "DC_BBOX",
    "CacheValidators",
    "StaticDataError",
    "StaticDataset",
    "StaticError",
    "StaticFetchError",
    "build_static",
    "download_archive",
    "fetch_static",
]
