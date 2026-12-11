"""Tests for station sign predictions, trip updates, and the arrival boards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from google.transit import gtfs_realtime_pb2 as pb

from metro_map.arrivals import station_board, train_arrivals
from metro_map.models import (
    FeedStatus,
    PredictionFeed,
    StopTimeEstimate,
    TrainPrediction,
    TripUpdate,
    TripUpdateFeed,
    VehiclePosition,
)
from metro_map.wmata.predictions import PredictionError, parse_predictions
from metro_map.wmata.realtime import normalize_trip_updates

NOW = datetime(2026, 12, 10, 22, 0, tzinfo=UTC)
FRESH = FeedStatus(available=True, stale=False)


def sign_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "Car": "8",
        "Destination": "Shady Grv",
        "DestinationCode": "A15",
        "DestinationName": "Shady Grove",
        "Group": "2",
        "Line": "RD",
        "LocationCode": "A01",
        "LocationName": "Metro Center",
        "Min": "4",
    }
    row.update(overrides)
    return row


# Sign feed parsing -----------------------------------------------------------


def test_sign_rows_keep_minutes_arr_and_brd() -> None:
    feed = parse_predictions(
        {"Trains": [sign_row(Min="7"), sign_row(Min="ARR"), sign_row(Min="BRD")]},
        received_at=NOW,
    )

    assert [(row.minutes, row.status) for row in feed.predictions] == [
        (7, None),
        (None, "ARR"),
        (None, "BRD"),
    ]
    first = feed.predictions[0]
    assert first.route_id == "RED"
    assert first.cars == 8
    assert first.destination == "Shady Grv"  # the sign's own abbreviation
    assert first.destination_name == "Shady Grove"
    assert feed.feed_timestamp == NOW  # the feed has no timestamp of its own


def test_placeholder_and_malformed_rows_are_skipped() -> None:
    feed = parse_predictions(
        {
            "Trains": [
                sign_row(Min="---"),
                sign_row(Min=""),
                sign_row(Min=None),
                sign_row(Group="3"),
                sign_row(LocationCode="nope"),
                "not a row",
                sign_row(),
            ]
        }
    )

    assert len(feed.predictions) == 1
    assert feed.skipped == 6


def test_no_passenger_trains_use_the_full_destination_name() -> None:
    # Real data: Line "No", Car null, Destination truncated to "ssenger".
    row = sign_row(
        Line="No",
        Car=None,
        Destination="ssenger",
        DestinationCode=None,
        DestinationName="No Passenger",
        Min="ARR",
    )

    (prediction,) = parse_predictions({"Trains": [row]}).predictions

    assert prediction.route_id is None
    assert prediction.cars is None
    assert prediction.destination == "No Passenger"


def test_unknown_car_count_is_none() -> None:
    feed = parse_predictions({"Trains": [sign_row(Car="-"), sign_row(Car=None)]})

    assert [row.cars for row in feed.predictions] == [None, None]


@pytest.mark.parametrize("payload", [None, [], {}, {"Trains": None}])
def test_payload_without_trains_list_is_an_error(payload: Any) -> None:
    with pytest.raises(PredictionError):
        parse_predictions(payload)


# Trip update parsing ---------------------------------------------------------


def trip_update_feed() -> pb.FeedMessage:
    base = int(NOW.timestamp())
    feed = pb.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = base
    entity = feed.entity.add()
    entity.id = "1"
    update = entity.trip_update
    update.trip.trip_id = "trip-1"
    update.trip.route_id = "RED"
    update.trip.direction_id = 0
    update.vehicle.id = "475"
    origin = update.stop_time_update.add()
    origin.stop_sequence = 1
    origin.stop_id = "PF_A15_C"
    origin.departure.time = base + 60  # the origin has only a departure
    skipped = update.stop_time_update.add()
    skipped.stop_sequence = 2
    skipped.stop_id = "PF_A14_C"
    skipped.arrival.time = base + 120
    skipped.schedule_relationship = pb.TripUpdate.StopTimeUpdate.SKIPPED
    later = update.stop_time_update.add()
    later.stop_sequence = 3
    later.stop_id = "PF_A13_C"
    later.arrival.time = base + 300
    no_trip = feed.entity.add()
    no_trip.id = "2"
    no_trip.trip_update.vehicle.id = "476"
    return feed


def test_trip_updates_use_departure_at_origin_and_drop_skipped_stops() -> None:
    feed = normalize_trip_updates(trip_update_feed(), received_at=NOW)

    (trip,) = feed.trips
    assert trip.trip_id == "trip-1"
    assert trip.vehicle_id == "475"
    assert trip.route_id == "RED"
    assert [stop.stop_id for stop in trip.stops] == ["PF_A15_C", "PF_A13_C"]
    assert trip.stops[0].time == NOW + timedelta(seconds=60)
    assert feed.skipped == 1  # the update with no trip ID


# Station boards --------------------------------------------------------------


def prediction(**fields: Any) -> TrainPrediction:
    values: dict[str, Any] = {
        "location_code": "A01",
        "group": "1",
        "route_id": "RED",
        "cars": 8,
        "destination": "Glenmont",
    }
    values.update(fields)
    if "minutes" not in values and "status" not in values:
        values["minutes"] = 5
    return TrainPrediction(**values)


def predictions(*rows: TrainPrediction) -> PredictionFeed:
    return PredictionFeed(received_at=NOW, feed_timestamp=NOW, stale=False, predictions=rows)


METRO_CENTER = {
    "name": "Metro Center",
    "codes": ["A01", "C01"],
    "route_ids": ["RED", "BLUE", "ORANGE", "SILVER"],
}


def test_board_has_a_sign_per_track_per_level_in_sign_order() -> None:
    feed = predictions(
        prediction(minutes=9),
        prediction(status="BRD"),
        prediction(minutes=2),
        prediction(minutes=20),
        prediction(group="2", destination="Shady Grv", status="ARR"),
        prediction(location_code="C01", route_id="SILVER", destination="Ashburn", minutes=3),
        prediction(location_code="C01", group="2", route_id="BLUE", destination="Largo"),
        prediction(location_code="B01", minutes=1),  # another station
    )

    board = station_board("STN_A01_C01", METRO_CENTER, feed, FRESH)

    assert [(b.location_code, b.track) for b in board.boards] == [
        ("A01", "1"),
        ("A01", "2"),
        ("C01", "1"),
        ("C01", "2"),
    ]
    red_1 = board.boards[0]
    # Boarding first, then arriving, then by minutes; three rows like the signs.
    assert [(t.status, t.minutes) for t in red_1.trains] == [("BRD", None), (None, 2), (None, 9)]
    assert red_1.route_ids == ("RED",)
    assert board.boards[2].route_ids == ("BLUE", "SILVER")


def test_single_level_station_keeps_empty_tracks() -> None:
    station = {"name": "Farragut North", "codes": ["A02"], "route_ids": ["RED"]}

    board = station_board("STN_A02", station, predictions(), FRESH)

    assert [(b.track, b.trains, b.route_ids) for b in board.boards] == [
        ("1", (), ("RED",)),
        ("2", (), ("RED",)),
    ]


def test_board_without_any_feed_is_empty() -> None:
    board = station_board(
        "STN_A01_C01", METRO_CENTER, None, FeedStatus(available=False, stale=True)
    )

    assert board.boards == ()
    assert board.status.stale is True


# Train next stops ------------------------------------------------------------

INDEX: dict[str, Any] = {
    "stations": {
        "STN_A15": {"name": "Shady Grove"},
        "STN_A14": {"name": "Rockville"},
        "STN_A13": {"name": "Twinbrook"},
        "STN_A12": {"name": "White Flint"},
        "STN_A11": {"name": "Grosvenor"},
    },
    "platforms": {
        f"PF_{code}_C": {"station_id": f"STN_{code}"}
        for code in ("A15", "A14", "A13", "A12", "A11")
    },
}


def vehicle(**fields: Any) -> VehiclePosition:
    values: dict[str, Any] = {
        "entity_id": "e1",
        "vehicle_id": "475",
        "trip_id": "trip-1",
        "route_id": "RED",
        "service_class": "revenue",
        "lat": 39.1,
        "lon": -77.2,
    }
    values.update(fields)
    return VehiclePosition(**values)


def trips(*, seconds: tuple[int, ...] = (-200, -20, 30, 200, 400)) -> TripUpdateFeed:
    codes = ("A15", "A14", "A13", "A12", "A11")
    stops = tuple(
        StopTimeEstimate(
            stop_id=f"PF_{code}_C", stop_sequence=index + 1, time=NOW + timedelta(seconds=offset)
        )
        for index, (code, offset) in enumerate(zip(codes, seconds, strict=True))
    )
    trip = TripUpdate(trip_id="trip-1", vehicle_id="475", route_id="RED", stops=stops)
    return TripUpdateFeed(received_at=NOW, feed_timestamp=NOW, stale=False, trips=(trip,))


def test_next_stops_start_at_the_trains_current_stop_sequence() -> None:
    train = vehicle(current_stop_sequence=3, current_status="IN_TRANSIT_TO", stop_id="PF_A13_C")

    result = train_arrivals(train, trips(), FRESH, index=INDEX, now=NOW)

    assert result.destination == "Grosvenor"
    assert [(s.name, s.minutes, s.status) for s in result.stops] == [
        ("Twinbrook", None, "ARR"),  # 30 s away
        ("White Flint", 3, None),
        ("Grosvenor", 6, None),
    ]
    assert result.stops[0].station_id == "STN_A13"


def test_a_train_stopped_at_a_station_is_boarding_there() -> None:
    train = vehicle(current_stop_sequence=2, current_status="STOPPED_AT", stop_id="PF_A14_C")

    result = train_arrivals(train, trips(), FRESH, index=INDEX, now=NOW)

    assert [(s.name, s.status) for s in result.stops] == [
        ("Rockville", "BRD"),
        ("Twinbrook", "ARR"),
        ("White Flint", None),
    ]


def test_without_a_stop_sequence_past_stops_are_dropped_by_time() -> None:
    train = vehicle(current_status="IN_TRANSIT_TO")

    result = train_arrivals(train, trips(), FRESH, index=INDEX, now=NOW)

    # -200 s is gone; -20 s is within the grace period and shows as arriving.
    assert [s.name for s in result.stops] == ["Rockville", "Twinbrook", "White Flint"]
    assert result.stops[0].status == "ARR"


def test_trip_is_found_by_vehicle_id_when_trip_ids_differ() -> None:
    train = vehicle(trip_id="other-trip", current_stop_sequence=4)

    result = train_arrivals(train, trips(), FRESH, index=INDEX, now=NOW)

    assert [s.name for s in result.stops] == ["White Flint", "Grosvenor"]


def test_train_without_a_trip_update_has_no_stops() -> None:
    train = vehicle(trip_id="missing", vehicle_id="999")

    result = train_arrivals(train, trips(), FRESH, index=INDEX, now=NOW)

    assert result.stops == ()
    assert result.destination is None
