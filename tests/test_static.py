"""Regression tests for the static rail GTFS parser."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

from metro_map.cli import build_parser
from metro_map.config import RAIL_STATIC_URL
from metro_map.models import ROUTE_TO_LINE
from metro_map.wmata import static
from metro_map.wmata.static import (
    StaticDataError,
    StaticError,
    StaticFetchError,
    build_static,
    fetch_static,
)

ROUTE_ROWS: dict[str, dict[str, str]] = {
    "RED": {
        "route_id": "RED",
        "agency_id": "1",
        "route_short_name": "R",
        "route_long_name": "Red",
        "route_type": "1",
        "route_url": "",
        "route_color": "C80F2D",
        "as_route": "1",
        "network_id": "Metrorail",
        "route_text_color": "FFFFFF",
    },
    "BLUE": {
        "route_id": "BLUE",
        "agency_id": "1",
        "route_short_name": "B",
        "route_long_name": "Blue",
        "route_type": "1",
        "route_url": "",
        "route_color": "009CDE",
        "as_route": "1",
        "network_id": "Metrorail",
        "route_text_color": "FFFFFF",
    },
    "GREEN": {
        "route_id": "GREEN",
        "agency_id": "1",
        "route_short_name": "G",
        "route_long_name": "Green",
        "route_type": "1",
        "route_url": "",
        "route_color": "00B140",
        "as_route": "1",
        "network_id": "Metrorail",
        "route_text_color": "FFFFFF",
    },
    "YELLOW": {
        "route_id": "YELLOW",
        "agency_id": "1",
        "route_short_name": "Y",
        "route_long_name": "Yellow",
        "route_type": "1",
        "route_url": "",
        "route_color": "FFD100",
        "as_route": "1",
        "network_id": "Metrorail",
        "route_text_color": "000000",
    },
    "ORANGE": {
        "route_id": "ORANGE",
        "agency_id": "1",
        "route_short_name": "O",
        "route_long_name": "Orange",
        "route_type": "1",
        "route_url": "",
        "route_color": "ED8B00",
        "as_route": "1",
        "network_id": "Metrorail",
        "route_text_color": "000000",
    },
    "SILVER": {
        "route_id": "SILVER",
        "agency_id": "1",
        "route_short_name": "S",
        "route_long_name": "Silver",
        "route_type": "1",
        "route_url": "",
        "route_color": "919D9D",
        "as_route": "1",
        "network_id": "Metrorail",
        "route_text_color": "000000",
    },
}


def station_row(
    stop_id: str,
    name: str,
    *,
    lat: float = 38.898,
    lon: float = -77.028,
) -> dict[str, str]:
    return {
        "stop_id": stop_id,
        "stop_name": name,
        "stop_desc": "",
        "stop_lat": str(lat),
        "stop_lon": str(lon),
        "zone_id": "",
        "location_type": "1",
        "parent_station": "",
        "wheelchair_boarding": "1",
        "level_id": "",
    }


def platform_row(
    stop_id: str,
    parent_station: str,
    *,
    lat: float = 38.898,
    lon: float = -77.028,
) -> dict[str, str]:
    return {
        "stop_id": stop_id,
        "stop_name": f"{parent_station} platform",
        "stop_desc": "",
        "stop_lat": str(lat),
        "stop_lon": str(lon),
        "zone_id": "",
        "location_type": "0",
        "parent_station": parent_station,
        "wheelchair_boarding": "1",
        "level_id": "",
    }


def trip_row(
    trip_id: str,
    *,
    route_id: str = "RED",
    direction_id: str = "0",
    shape_id: str = "S_RED_0",
    headsign: str = "Glenmont",
) -> dict[str, str]:
    return {
        "route_id": route_id,
        "service_id": "1",
        "trip_id": trip_id,
        "trip_headsign": headsign,
        "direction_id": direction_id,
        "block_id": "",
        "shape_id": shape_id,
        "scheduled_trip_id": trip_id,
        "train_id": "1",
    }


def stop_time_row(trip_id: str, stop_id: str, sequence: int) -> dict[str, str]:
    return {
        "trip_id": trip_id,
        "arrival_time": "05:00:00",
        "departure_time": "05:00:00",
        "stop_id": stop_id,
        "stop_sequence": str(sequence),
        "stop_headsign": "",
        "pickup_type": "0",
        "drop_off_type": "0",
        "shape_dist_traveled": "",
        "timepoint": "1",
    }


def shape_rows(
    shape_id: str,
    points: list[tuple[float, float]],
    distances: list[float] | None = None,
) -> list[dict[str, str]]:
    if distances is None:
        distances = [float(index) for index in range(len(points))]
    return [
        {
            "shape_id": shape_id,
            "shape_pt_lat": str(lat),
            "shape_pt_lon": str(lon),
            "shape_pt_sequence": str(index + 1),
            "shape_dist_traveled": str(distance),
        }
        for index, ((lat, lon), distance) in enumerate(zip(points, distances, strict=True))
    ]


def write_archive(
    tmp_path: Path,
    *,
    routes: tuple[str, ...] = ("RED",),
    stations: list[dict[str, str]],
    platforms: list[dict[str, str]],
    trips: list[dict[str, str]],
    stop_times: list[dict[str, str]],
    shapes: list[dict[str, str]],
    feed_start: str = "20261201",
    feed_end: str = "20261211",
) -> Path:
    tables: list[tuple[str, list[dict[str, str]]]] = [
        ("routes.txt", [ROUTE_ROWS[route] for route in routes]),
        ("stops.txt", [*stations, *platforms]),
        ("trips.txt", trips),
        ("stop_times.txt", stop_times),
        ("shapes.txt", shapes),
        (
            "feed_info.txt",
            [
                {
                    "feed_publisher_name": "WMATA",
                    "feed_publisher_url": "http://www.wmata.com",
                    "feed_lang": "en",
                    "feed_start_date": feed_start,
                    "feed_end_date": feed_end,
                }
            ],
        ),
    ]
    path = tmp_path / "rail-gtfs-static.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, rows in tables:
            assert rows, f"{name} needs at least one row"
            buffer = io.StringIO()
            writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
            archive.writestr(name, buffer.getvalue())
    return path


def default_feed(
    tmp_path: Path,
    *,
    extra_stations: list[dict[str, str]] | None = None,
    extra_platforms: list[dict[str, str]] | None = None,
    extra_stop_times: list[dict[str, str]] | None = None,
) -> Path:
    stations = [
        station_row("STN_A01", "Metro Center"),
        station_row("STN_B01", "Gallery Place"),
    ]
    platforms = [
        platform_row("PF_A01_1", "STN_A01"),
        platform_row("PF_A01_2", "STN_A01"),
        platform_row("PF_B01_1", "STN_B01"),
        platform_row("PF_B01_2", "STN_B01"),
    ]
    shapes = [
        *shape_rows("S_RED_0", [(38.898, -77.028), (38.900, -77.020)]),
        *shape_rows("S_RED_1", [(38.900, -77.020), (38.898, -77.028)]),
    ]
    trips = [
        trip_row("T0", direction_id="0", shape_id="S_RED_0", headsign="Glenmont"),
        trip_row("T1", direction_id="1", shape_id="S_RED_1", headsign="Shady Grove"),
    ]
    stop_times = [
        stop_time_row("T0", "PF_A01_1", 1),
        stop_time_row("T0", "PF_B01_1", 2),
        stop_time_row("T1", "PF_B01_2", 1),
        stop_time_row("T1", "PF_A01_2", 2),
    ]
    return write_archive(
        tmp_path,
        stations=[*stations, *(extra_stations or [])],
        platforms=[*platforms, *(extra_platforms or [])],
        trips=trips,
        stop_times=[*stop_times, *(extra_stop_times or [])],
        shapes=shapes,
    )


def complete_feed(
    tmp_path: Path,
    *,
    station_lat: float = 38.898,
    extra_stations: list[dict[str, str]] | None = None,
    extra_platforms: list[dict[str, str]] | None = None,
    extra_stop_times: list[dict[str, str]] | None = None,
) -> Path:
    stations = [
        station_row("STN_A01", "Metro Center", lat=station_lat),
        station_row("STN_B01", "Gallery Place"),
        *(extra_stations or []),
    ]
    platforms = [
        platform_row("PF_A01_1", "STN_A01"),
        platform_row("PF_A01_2", "STN_A01"),
        platform_row("PF_B01_1", "STN_B01"),
        platform_row("PF_B01_2", "STN_B01"),
        *(extra_platforms or []),
    ]
    shapes: list[dict[str, str]] = []
    trips: list[dict[str, str]] = []
    stop_times: list[dict[str, str]] = []
    for route in ROUTE_TO_LINE:
        for direction, first, second, headsign in (
            (0, "PF_A01_1", "PF_B01_1", "Terminus B"),
            (1, "PF_B01_2", "PF_A01_2", "Terminus A"),
        ):
            shape_id = f"S_{route}_{direction}"
            points = (
                [(38.898, -77.028), (38.900, -77.020)]
                if direction == 0
                else [(38.900, -77.020), (38.898, -77.028)]
            )
            shapes.extend(shape_rows(shape_id, points))
            trip_id = f"T_{route}_{direction}"
            trips.append(
                trip_row(
                    trip_id,
                    route_id=route,
                    direction_id=str(direction),
                    shape_id=shape_id,
                    headsign=headsign,
                )
            )
            stop_times.extend(
                [
                    stop_time_row(trip_id, first, 1),
                    stop_time_row(trip_id, second, 2),
                ]
            )
    stop_times.extend(extra_stop_times or [])
    return write_archive(
        tmp_path,
        routes=tuple(ROUTE_TO_LINE),
        stations=stations,
        platforms=platforms,
        trips=trips,
        stop_times=stop_times,
        shapes=shapes,
    )


def read_json(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_build_static_emits_all_artifacts(tmp_path: Path) -> None:
    archive = default_feed(tmp_path)
    output = tmp_path / "static"

    dataset = build_static(archive, output_dir=output, strict=False)

    assert len(dataset.stations) == 2
    assert len(dataset.platforms) == 4
    assert len(dataset.routes) == 1
    assert len(dataset.shapes) == 2
    assert dataset.manifest.counts.stations == 2
    assert dataset.manifest.counts.platforms == 4
    assert dataset.manifest.counts.trips == 2
    assert dataset.manifest.counts.shapes == 2
    assert dataset.manifest.counts.shape_points == 4
    assert dataset.manifest.counts.stop_times == 4

    stations = read_json(output / "rail-stations.geojson")
    features = stations["features"]
    assert isinstance(features, list)
    assert len(features) == 2
    metro = next(
        feature for feature in features if feature["properties"]["station_id"] == "STN_A01"
    )
    assert metro["geometry"] == {"type": "Point", "coordinates": [-77.028, 38.898]}
    assert metro["properties"]["route_ids"] == ["RED"]
    assert metro["properties"]["line_codes"] == ["RD"]

    lines = read_json(output / "rail-lines.geojson")
    line_features = lines["features"]
    assert isinstance(line_features, list)
    assert len(line_features) == 2
    northbound = next(
        feature for feature in line_features if feature["properties"]["direction_id"] == 0
    )
    assert northbound["properties"]["shape_id"] == "S_RED_0"
    assert northbound["properties"]["headsign"] == "Glenmont"
    assert northbound["geometry"]["coordinates"] == [
        [-77.028, 38.898],
        [-77.020, 38.900],
    ]

    index = read_json(output / "rail-index.json")
    assert index["platforms"]["PF_A01_1"]["station_id"] == "STN_A01"
    assert index["stations"]["STN_A01"]["codes"] == ["A01"]
    assert index["routes"]["RED"]["line_code"] == "RD"

    manifest = read_json(output / "static-manifest.json")
    assert manifest["feed_start_date"] == "2026-12-01"
    assert manifest["feed_end_date"] == "2026-12-11"
    assert manifest["artifacts"] == [
        "rail-stations.geojson",
        "rail-lines.geojson",
        "rail-index.json",
    ]


def test_station_lines_are_aggregated_from_stop_times(tmp_path: Path) -> None:
    stations = [
        station_row("STN_A01", "Metro Center"),
        station_row("STN_B01", "Gallery Place"),
    ]
    platforms = [
        platform_row("PF_A01_1", "STN_A01"),
        platform_row("PF_A01_2", "STN_A01"),
        platform_row("PF_B01_1", "STN_B01"),
        platform_row("PF_B01_2", "STN_B01"),
    ]
    shapes = [
        *shape_rows("S_RED_0", [(38.898, -77.028), (38.900, -77.020)]),
        *shape_rows("S_RED_1", [(38.900, -77.020), (38.898, -77.028)]),
        *shape_rows("S_BLUE_0", [(38.898, -77.028), (38.900, -77.020)]),
        *shape_rows("S_BLUE_1", [(38.900, -77.020), (38.898, -77.028)]),
    ]
    trips = [
        trip_row("R0", route_id="RED", direction_id="0", shape_id="S_RED_0"),
        trip_row("R1", route_id="RED", direction_id="1", shape_id="S_RED_1"),
        trip_row("B0", route_id="BLUE", direction_id="0", shape_id="S_BLUE_0"),
        trip_row("B1", route_id="BLUE", direction_id="1", shape_id="S_BLUE_1"),
    ]
    stop_times = [
        stop_time_row("R0", "PF_A01_1", 1),
        stop_time_row("R0", "PF_B01_1", 2),
        stop_time_row("R1", "PF_B01_2", 1),
        stop_time_row("R1", "PF_A01_2", 2),
        stop_time_row("B0", "PF_A01_1", 1),
        stop_time_row("B1", "PF_A01_2", 1),
    ]
    archive = write_archive(
        tmp_path,
        routes=("RED", "BLUE"),
        stations=stations,
        platforms=platforms,
        trips=trips,
        stop_times=stop_times,
        shapes=shapes,
    )

    dataset = build_static(archive, output_dir=tmp_path / "static", strict=False)
    by_id = {station.station_id: station for station in dataset.stations}

    assert by_id["STN_A01"].route_ids == ("RED", "BLUE")
    assert by_id["STN_B01"].route_ids == ("RED",)
    assert dataset.index["stations"]["STN_A01"]["route_ids"] == ["RED", "BLUE"]


def test_canonical_shape_uses_most_trips_and_common_headsign(tmp_path: Path) -> None:
    stations = [station_row("STN_A01", "Metro Center")]
    platforms = [platform_row("PF_A01_1", "STN_A01")]
    shapes = [
        *shape_rows("S_POP", [(38.898, -77.028), (38.900, -77.020)], [0.0, 10.0]),
        *shape_rows("S_RARE", [(38.898, -77.028), (38.900, -77.020)], [0.0, 10.0]),
        *shape_rows("S_RED_1", [(38.900, -77.020), (38.898, -77.028)], [0.0, 10.0]),
    ]
    trips = [
        trip_row("T1", shape_id="S_POP", headsign="Glenmont"),
        trip_row("T2", shape_id="S_POP", headsign="Glenmont"),
        trip_row("T3", shape_id="S_POP", headsign="Glenmont"),
        trip_row("T4", shape_id="S_RARE", headsign="Silver Spring"),
        trip_row("T5", direction_id="1", shape_id="S_RED_1", headsign="Shady Grove"),
    ]
    stop_times = [stop_time_row(trip["trip_id"], "PF_A01_1", 1) for trip in trips]
    archive = write_archive(
        tmp_path,
        stations=stations,
        platforms=platforms,
        trips=trips,
        stop_times=stop_times,
        shapes=shapes,
    )

    dataset = build_static(archive, output_dir=tmp_path / "static", strict=False)
    direction_zero = next(
        shape for shape in dataset.shapes if shape.route_id == "RED" and shape.direction_id == 0
    )

    assert direction_zero.shape_id == "S_POP"
    assert direction_zero.trip_count == 3
    assert direction_zero.headsign == "Glenmont"


def test_short_turn_shape_is_replaced_by_full_length_shape(tmp_path: Path) -> None:
    stations = [station_row("STN_A01", "Metro Center")]
    platforms = [platform_row("PF_A01_1", "STN_A01")]
    shapes = [
        *shape_rows("S_SHORT", [(38.898, -77.028), (38.899, -77.027)], [0.0, 1.0]),
        *shape_rows("S_LONG", [(38.898, -77.028), (38.910, -77.010)], [0.0, 10.0]),
        *shape_rows("S_RED_1", [(38.900, -77.020), (38.898, -77.028)], [0.0, 10.0]),
    ]
    trips = [
        *(trip_row(f"SHORT{index}", shape_id="S_SHORT") for index in range(5)),
        trip_row("LONG", shape_id="S_LONG", headsign="Glenmont"),
        trip_row("T1", direction_id="1", shape_id="S_RED_1", headsign="Shady Grove"),
    ]
    stop_times = [stop_time_row(trip["trip_id"], "PF_A01_1", 1) for trip in trips]
    archive = write_archive(
        tmp_path,
        stations=stations,
        platforms=platforms,
        trips=trips,
        stop_times=stop_times,
        shapes=shapes,
    )

    dataset = build_static(archive, output_dir=tmp_path / "static", strict=False)
    direction_zero = next(
        shape for shape in dataset.shapes if shape.route_id == "RED" and shape.direction_id == 0
    )

    assert direction_zero.shape_id == "S_LONG"
    assert direction_zero.trip_count == 1


def test_strict_build_accepts_complete_feed(tmp_path: Path) -> None:
    archive = complete_feed(tmp_path)
    dataset = build_static(archive, output_dir=tmp_path / "static", strict=True)

    assert len(dataset.stations) == 2
    assert len(dataset.shapes) == 12
    assert {shape.route_id for shape in dataset.shapes} == set(ROUTE_TO_LINE)
    assert len(dataset.index["platforms"]) == 4


def test_strict_build_requires_all_six_routes(tmp_path: Path) -> None:
    archive = default_feed(tmp_path)
    with pytest.raises(StaticDataError, match="missing routes"):
        build_static(archive, output_dir=tmp_path / "static", strict=True)


def test_strict_build_rejects_unknown_platform(tmp_path: Path) -> None:
    archive = complete_feed(
        tmp_path,
        extra_stop_times=[stop_time_row("T_RED_0", "PF_GHOST", 3)],
    )
    with pytest.raises(StaticDataError, match="unknown platform"):
        build_static(archive, output_dir=tmp_path / "static", strict=True)


def test_non_strict_build_skips_unserved_station(tmp_path: Path) -> None:
    archive = default_feed(
        tmp_path,
        extra_stations=[station_row("STN_C01", "Unserved")],
        extra_platforms=[platform_row("PF_C01_1", "STN_C01")],
    )
    dataset = build_static(archive, output_dir=tmp_path / "static", strict=False)

    assert [station.station_id for station in dataset.stations] == ["STN_A01", "STN_B01"]
    assert "PF_C01_1" not in dataset.index["platforms"]
    assert dataset.manifest.counts.platforms == 4


def test_strict_build_rejects_unserved_station(tmp_path: Path) -> None:
    archive = complete_feed(
        tmp_path,
        extra_stations=[station_row("STN_C01", "Unserved")],
        extra_platforms=[platform_row("PF_C01_1", "STN_C01")],
    )
    with pytest.raises(StaticDataError, match="not served by any route"):
        build_static(archive, output_dir=tmp_path / "static", strict=True)


def test_strict_build_rejects_coordinates_outside_bbox(tmp_path: Path) -> None:
    archive = complete_feed(tmp_path, station_lat=10.0)
    with pytest.raises(StaticDataError, match="outside the service bbox"):
        build_static(archive, output_dir=tmp_path / "static", strict=True)


def test_rebuild_is_deterministic(tmp_path: Path) -> None:
    archive = complete_feed(tmp_path)
    first = tmp_path / "first"
    second = tmp_path / "second"

    build_static(archive, output_dir=first, strict=True)
    build_static(archive, output_dir=second, strict=True)

    for name in (
        "rail-stations.geojson",
        "rail-lines.geojson",
        "rail-index.json",
        "static-manifest.json",
    ):
        assert (first / name).read_bytes() == (second / name).read_bytes()


def test_duplicate_shape_sequence_is_rejected(tmp_path: Path) -> None:
    archive = default_feed(tmp_path)
    with zipfile.ZipFile(archive) as source:
        members = {name: source.read(name) for name in source.namelist()}
    members["shapes.txt"] = (
        b"shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence,shape_dist_traveled\n"
        b"S_RED_0,38.898,-77.028,1,0\n"
        b"S_RED_0,38.900,-77.020,1,1\n"
    )
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as target:
        for name, content in members.items():
            target.writestr(name, content)

    with pytest.raises(StaticDataError, match="repeats shape_pt_sequence"):
        build_static(archive, output_dir=tmp_path / "static", strict=False)


def test_build_static_requires_an_archive(tmp_path: Path) -> None:
    with pytest.raises(StaticError, match="not found"):
        build_static(tmp_path / "missing.zip", output_dir=tmp_path / "static")


@respx.mock
def test_fetch_static_downloads_and_reuses_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WMATA_API_KEY", "test-key")
    route = respx.get(RAIL_STATIC_URL).mock(return_value=httpx.Response(200, content=b"zip-bytes"))
    destination = tmp_path / "rail-gtfs-static.zip"

    path = fetch_static(dest=destination)
    assert path == destination
    assert path.read_bytes() == b"zip-bytes"
    assert route.call_count == 1

    fetch_static(dest=destination)
    assert route.call_count == 1


@respx.mock
def test_fetch_static_replaces_archive_when_forced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WMATA_API_KEY", "test-key")
    destination = tmp_path / "rail-gtfs-static.zip"
    destination.write_bytes(b"old")
    route = respx.get(RAIL_STATIC_URL).mock(return_value=httpx.Response(200, content=b"new"))

    fetch_static(dest=destination, force=True)

    assert destination.read_bytes() == b"new"
    assert route.call_count == 1


@respx.mock
def test_fetch_static_raises_on_http_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WMATA_API_KEY", "test-key")
    respx.get(RAIL_STATIC_URL).mock(return_value=httpx.Response(500, content=b"nope"))
    destination = tmp_path / "rail-gtfs-static.zip"

    with pytest.raises(StaticFetchError, match="HTTP 500"):
        fetch_static(dest=destination)

    assert not destination.exists()


def test_fetch_static_requires_api_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(static, "get_api_key", lambda: None)
    with pytest.raises(StaticFetchError, match="WMATA_API_KEY"):
        fetch_static(dest=tmp_path / "rail-gtfs-static.zip")


def test_cli_registers_static_commands() -> None:
    parser = build_parser()

    fetch_args = parser.parse_args(["fetch-static", "--force"])
    assert fetch_args.command == "fetch-static"
    assert fetch_args.force is True

    build_args = parser.parse_args(["build-static", "--no-strict"])
    assert build_args.command == "build-static"
    assert build_args.strict is False
