"""Arrival boards for stations and next stops for trains.

Two sources, each used for what only it can do:

* Station boards come from WMATA's sign feed (``GetPrediction``), the same
  data as the real platform signs: line, cars, destination, minutes/ARR/BRD.
  Its rows name no train, so they cannot be tied to a train on the map.
* A train's next stops come from GTFS-Realtime trip updates, which share trip
  and vehicle IDs with the vehicle positions.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from metro_map.models import (
    ROUTE_ORDER,
    FeedStatus,
    PredictionFeed,
    PredictionStatus,
    RouteId,
    StopTimeEstimate,
    TrainPrediction,
    TripUpdate,
    TripUpdateFeed,
    VehiclePosition,
)

# Rows per track, as on the platform signs.
SIGN_ROWS_PER_TRACK = 3
NEXT_STOP_COUNT = 3
# Under a minute away shows as ARR, as on the signs.
ARRIVING_SECONDS = 60
# Without a stop sequence to go by, stops this far in the past still count as
# upcoming: the prediction may simply not have caught up with the train yet.
PAST_STOP_GRACE_SECONDS = 30


class _Response(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TrackBoard(_Response):
    """The sign for one track (direction) at one platform level."""

    location_code: str
    track: Literal["1", "2"]
    route_ids: tuple[RouteId, ...]
    trains: tuple[TrainPrediction, ...]


class StationBoard(_Response):
    """Every track's sign at a station; Metro Center and the like have two levels."""

    station_id: str
    name: str
    boards: tuple[TrackBoard, ...]
    status: FeedStatus


class NextStop(_Response):
    station_id: str | None
    name: str
    minutes: int | None = Field(default=None, ge=0)
    status: PredictionStatus | None = None
    time: AwareDatetime


class TrainArrivals(_Response):
    """A train's destination and next few stops, for its popup."""

    vehicle_id: str
    trip_id: str | None
    route_id: RouteId | None
    destination: str | None
    stops: tuple[NextStop, ...]
    status: FeedStatus


def station_board(
    station_id: str,
    station: dict[str, Any],
    feed: PredictionFeed | None,
    status: FeedStatus,
) -> StationBoard:
    """Build the boards for one station from its ``rail-index.json`` entry.

    Each of the station's codes gets a board per track, even when no train is
    predicted, so an empty board reads as "no trains" rather than vanishing.
    """
    codes: list[str] = list(station.get("codes", ()))
    rows = [row for row in feed.predictions if row.location_code in codes] if feed else []

    boards: list[TrackBoard] = []
    for code in codes:
        at_code = [row for row in rows if row.location_code == code]
        # Lines at this level: from its trains, or the station's own lines when
        # it has a single level and nothing is predicted.
        routes = {row.route_id for row in at_code if row.route_id is not None}
        if not routes and len(codes) == 1:
            routes = set(station.get("route_ids", ()))
        if not at_code and len(codes) > 1:
            continue  # a level with no data says nothing useful
        for track in ("1", "2"):
            trains = sorted((row for row in at_code if row.group == track), key=_sign_order)
            boards.append(
                TrackBoard(
                    location_code=code,
                    track=track,
                    route_ids=tuple(sorted(routes, key=ROUTE_ORDER.__getitem__)),
                    trains=tuple(trains[:SIGN_ROWS_PER_TRACK]),
                )
            )

    return StationBoard(
        station_id=station_id,
        name=str(station["name"]),
        boards=tuple(boards),
        status=status,
    )


def train_arrivals(
    vehicle: VehiclePosition,
    feed: TripUpdateFeed | None,
    status: FeedStatus,
    *,
    index: dict[str, Any],
    now: datetime,
) -> TrainArrivals:
    """The next stops of ``vehicle``'s trip, with minutes from ``now``."""
    trip = _find_trip(vehicle, feed)
    stops: list[NextStop] = []
    destination = None
    if trip is not None and trip.stops:
        destination = _stop_name(trip.stops[-1].stop_id, index)
        for stop in _upcoming(trip, vehicle, now)[:NEXT_STOP_COUNT]:
            boarding = vehicle.current_status == "STOPPED_AT" and stop.stop_id == vehicle.stop_id
            seconds = (stop.time - now).total_seconds()
            minutes = None if boarding or seconds < ARRIVING_SECONDS else int(seconds // 60)
            stops.append(
                NextStop(
                    station_id=_station_id(stop.stop_id, index),
                    name=_stop_name(stop.stop_id, index),
                    minutes=minutes,
                    status="BRD" if boarding else ("ARR" if minutes is None else None),
                    time=stop.time,
                )
            )

    return TrainArrivals(
        vehicle_id=vehicle.vehicle_id,
        trip_id=vehicle.trip_id,
        route_id=vehicle.route_id,
        destination=destination,
        stops=tuple(stops),
        status=status,
    )


def _upcoming(trip: TripUpdate, vehicle: VehiclePosition, now: datetime) -> list[StopTimeEstimate]:
    """Stops not yet left behind: by stop sequence when known, else by time.

    Trip updates keep stops the train has already passed (about a third of
    them in real data), so the list always needs trimming.
    """
    current = vehicle.current_stop_sequence
    if current is not None and all(stop.stop_sequence is not None for stop in trip.stops):
        return [stop for stop in trip.stops if (stop.stop_sequence or 0) >= current]
    return [
        stop
        for stop in trip.stops
        if (stop.time - now).total_seconds() >= -PAST_STOP_GRACE_SECONDS
        or (vehicle.current_status == "STOPPED_AT" and stop.stop_id == vehicle.stop_id)
    ]


def _find_trip(vehicle: VehiclePosition, feed: TripUpdateFeed | None) -> TripUpdate | None:
    if feed is None:
        return None
    if vehicle.trip_id is not None:
        for trip in feed.trips:
            if trip.trip_id == vehicle.trip_id:
                return trip
    for trip in feed.trips:
        if trip.vehicle_id is not None and trip.vehicle_id == vehicle.vehicle_id:
            return trip
    return None


def _sign_order(row: TrainPrediction) -> tuple[int, int]:
    if row.status == "BRD":
        return (0, 0)
    if row.status == "ARR":
        return (1, 0)
    return (2, row.minutes or 0)


def _station_id(stop_id: str, index: dict[str, Any]) -> str | None:
    platform = index["platforms"].get(stop_id)
    if platform is not None:
        return str(platform["station_id"])
    return stop_id if stop_id in index["stations"] else None


def _stop_name(stop_id: str, index: dict[str, Any]) -> str:
    station_id = _station_id(stop_id, index)
    if station_id is not None and station_id in index["stations"]:
        return str(index["stations"][station_id]["name"])
    return stop_id


__all__ = [
    "NextStop",
    "StationBoard",
    "TrackBoard",
    "TrainArrivals",
    "station_board",
    "train_arrivals",
]
