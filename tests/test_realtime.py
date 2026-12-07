"""Regression tests for the GTFS-Realtime models and normalizers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from google.transit import gtfs_realtime_pb2 as pb
from pydantic import ValidationError

from metro_map.models import (
    AlertFeed,
    AlertPeriod,
    ServiceAlert,
    VehicleFeed,
    VehiclePosition,
)
from metro_map.wmata.realtime import (
    STALE_AFTER_SECONDS,
    RealtimeError,
    decode_feed,
    normalize_alerts,
    normalize_vehicle_positions,
    parse_alerts,
    parse_vehicle_positions,
)

FEED_TIME = datetime(2026, 12, 6, 20, 0, tzinfo=UTC)
RECEIVED_AT = FEED_TIME + timedelta(seconds=30)


def make_feed(timestamp: datetime | None = FEED_TIME) -> pb.FeedMessage:
    feed = pb.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    if timestamp is not None:
        feed.header.timestamp = int(timestamp.timestamp())
    return feed


def add_vehicle(
    feed: pb.FeedMessage,
    *,
    entity_id: str = "entity-1",
    vehicle_id: str | None = "100",
    label: str | None = "648",
    route_id: str | None = "RED",
    direction_id: int | None = 0,
    trip_id: str | None = "trip-1",
    lat: float = 38.9983,
    lon: float = -77.4794,
    with_position: bool = True,
    bearing: float | None = 127.0,
    speed: float | None = 12.5,
    stop_id: str | None = "PF_N12_C",
    current_status: int | None = pb.VehiclePosition.IN_TRANSIT_TO,
    occupancy_status: int | None = None,
    schedule_relationship: int | None = None,
    timestamp: datetime | None = FEED_TIME,
) -> None:
    entity = feed.entity.add()
    entity.id = entity_id
    vehicle = entity.vehicle
    if vehicle_id is not None:
        vehicle.vehicle.id = vehicle_id
    if label is not None:
        vehicle.vehicle.label = label
    if route_id is not None:
        vehicle.trip.route_id = route_id
    if direction_id is not None:
        vehicle.trip.direction_id = direction_id
    if trip_id is not None:
        vehicle.trip.trip_id = trip_id
    if schedule_relationship is not None:
        vehicle.trip.schedule_relationship = schedule_relationship
    if with_position:
        vehicle.position.latitude = lat
        vehicle.position.longitude = lon
        if bearing is not None:
            vehicle.position.bearing = bearing
        if speed is not None:
            vehicle.position.speed = speed
    if stop_id is not None:
        vehicle.stop_id = stop_id
    if current_status is not None:
        vehicle.current_status = current_status
    if occupancy_status is not None:
        vehicle.occupancy_status = occupancy_status
    if timestamp is not None:
        vehicle.timestamp = int(timestamp.timestamp())


def add_alert(
    feed: pb.FeedMessage,
    *,
    entity_id: str = "alert-1",
    header_text: str | None = "Weekend Planned Work",
    description_text: str | None = "Single tracking between two stations.",
    header_translations: list[tuple[str, str]] | None = None,
    description_translations: list[tuple[str, str]] | None = None,
    url: str | None = None,
    cause: int | None = None,
    effect: int | None = None,
    severity: int | None = None,
    period_start: int | None = None,
    period_end: int | None = None,
    informed_entities: list[dict[str, Any]] | None = None,
) -> None:
    entity = feed.entity.add()
    entity.id = entity_id
    alert = entity.alert

    if header_translations is not None:
        for text, language in header_translations:
            translation = alert.header_text.translation.add()
            translation.text = text
            translation.language = language
    elif header_text is not None:
        translation = alert.header_text.translation.add()
        translation.text = header_text
        translation.language = "en"

    if description_translations is not None:
        for text, language in description_translations:
            translation = alert.description_text.translation.add()
            translation.text = text
            translation.language = language
    elif description_text is not None:
        translation = alert.description_text.translation.add()
        translation.text = description_text
        translation.language = "en"

    if url is not None:
        translation = alert.url.translation.add()
        translation.text = url
        translation.language = "en"
    if cause is not None:
        alert.cause = cause
    if effect is not None:
        alert.effect = effect
    if severity is not None:
        alert.severity_level = severity
    if period_start is not None or period_end is not None:
        period = alert.active_period.add()
        if period_start is not None:
            period.start = period_start
        if period_end is not None:
            period.end = period_end
    for spec in informed_entities or []:
        informed = alert.informed_entity.add()
        if "route_id" in spec:
            informed.route_id = spec["route_id"]
        if "stop_id" in spec:
            informed.stop_id = spec["stop_id"]
        if "trip_id" in spec:
            informed.trip.trip_id = spec["trip_id"]
        if "direction_id" in spec:
            informed.direction_id = spec["direction_id"]
        if "agency_id" in spec:
            informed.agency_id = spec["agency_id"]
        if "route_type" in spec:
            informed.route_type = spec["route_type"]


def test_normalize_vehicle_position_maps_fields() -> None:
    feed = make_feed()
    add_vehicle(
        feed,
        route_id="RED",
        direction_id=0,
        occupancy_status=pb.VehiclePosition.FEW_SEATS_AVAILABLE,
        schedule_relationship=pb.TripDescriptor.SCHEDULED,
    )

    result = normalize_vehicle_positions(feed, received_at=RECEIVED_AT)

    assert result.feed_timestamp == FEED_TIME
    assert result.received_at == RECEIVED_AT
    assert result.stale is False
    assert result.age_seconds == 30.0
    assert result.skipped == 0
    assert len(result.vehicles) == 1

    vehicle = result.vehicles[0]
    assert vehicle.entity_id == "entity-1"
    assert vehicle.vehicle_id == "100"
    assert vehicle.label == "648"
    assert vehicle.trip_id == "trip-1"
    assert vehicle.route_id == "RED"
    assert vehicle.raw_route_id == "RED"
    assert vehicle.service_class == "revenue"
    assert vehicle.direction_id == 0
    assert vehicle.lat == pytest.approx(38.9983)
    assert vehicle.lon == pytest.approx(-77.4794)
    assert vehicle.bearing == pytest.approx(127.0)
    assert vehicle.speed == pytest.approx(12.5)
    assert vehicle.stop_id == "PF_N12_C"
    assert vehicle.current_status == "IN_TRANSIT_TO"
    assert vehicle.occupancy_status == "FEW_SEATS_AVAILABLE"
    assert vehicle.schedule_relationship == "SCHEDULED"
    assert vehicle.timestamp == FEED_TIME

    feature = vehicle.to_geojson_feature()
    assert feature["geometry"] == {
        "type": "Point",
        "coordinates": [pytest.approx(-77.4794), pytest.approx(38.9983)],
    }
    assert feature["properties"]["route_id"] == "RED"
    assert feature["properties"]["line_code"] == "RD"
    assert feature["properties"]["service_class"] == "revenue"


def test_non_revenue_and_unknown_routes_are_labeled_not_dropped() -> None:
    feed = make_feed()
    add_vehicle(
        feed,
        entity_id="nr",
        vehicle_id="248",
        route_id="NR",
        schedule_relationship=pb.TripDescriptor.UNSCHEDULED,
    )
    add_vehicle(feed, entity_id="unknown", vehicle_id="342", route_id="XYZ")
    add_vehicle(feed, entity_id="missing", vehicle_id="343", route_id=None)

    result = normalize_vehicle_positions(feed, received_at=RECEIVED_AT)
    by_id = {vehicle.vehicle_id: vehicle for vehicle in result.vehicles}

    assert result.skipped == 0
    assert result.revenue_count == 0
    assert by_id["248"].service_class == "non_revenue"
    assert by_id["248"].route_id is None
    assert by_id["248"].raw_route_id == "NR"
    assert by_id["248"].schedule_relationship == "UNSCHEDULED"
    assert by_id["342"].service_class == "unknown"
    assert by_id["342"].route_id is None
    assert by_id["342"].raw_route_id == "XYZ"
    assert by_id["343"].service_class == "unknown"
    assert by_id["343"].raw_route_id is None


def test_invalid_vehicle_entities_are_skipped_and_counted() -> None:
    feed = make_feed()
    add_vehicle(feed, entity_id="good", vehicle_id="100")
    add_vehicle(feed, entity_id="no-position", vehicle_id="101", with_position=False)
    add_vehicle(feed, entity_id="bad-lat", vehicle_id="102", lat=200.0)

    result = normalize_vehicle_positions(feed, received_at=RECEIVED_AT)

    assert [vehicle.vehicle_id for vehicle in result.vehicles] == ["100"]
    assert result.skipped == 2


def test_vehicle_id_and_timestamp_fall_back() -> None:
    feed = make_feed()
    add_vehicle(
        feed,
        entity_id="entity-42",
        vehicle_id=None,
        timestamp=None,
    )

    result = normalize_vehicle_positions(feed, received_at=RECEIVED_AT)
    vehicle = result.vehicles[0]

    assert vehicle.entity_id == "entity-42"
    assert vehicle.vehicle_id == "entity-42"
    assert vehicle.timestamp == FEED_TIME


def test_vehicle_without_any_timestamp_keeps_none() -> None:
    feed = make_feed(timestamp=None)
    add_vehicle(feed, timestamp=None)

    result = normalize_vehicle_positions(feed, received_at=RECEIVED_AT)

    assert result.feed_timestamp is None
    assert result.stale is True
    assert result.age_seconds is None
    assert result.vehicles[0].timestamp is None


def test_vehicle_staleness_threshold() -> None:
    feed = make_feed()
    add_vehicle(feed)
    fresh = normalize_vehicle_positions(
        feed,
        received_at=FEED_TIME + timedelta(seconds=STALE_AFTER_SECONDS),
    )
    stale = normalize_vehicle_positions(
        feed,
        received_at=FEED_TIME + timedelta(seconds=STALE_AFTER_SECONDS + 1),
    )

    assert fresh.stale is False
    assert fresh.age_seconds == STALE_AFTER_SECONDS
    assert stale.stale is True
    assert stale.age_seconds == STALE_AFTER_SECONDS + 1


def test_naive_received_at_is_treated_as_utc() -> None:
    feed = make_feed()
    add_vehicle(feed)

    result = normalize_vehicle_positions(
        feed,
        received_at=datetime(2026, 12, 6, 20, 1, tzinfo=None),
    )

    assert result.received_at == datetime(2026, 12, 6, 20, 1, tzinfo=UTC)
    assert result.age_seconds == 60.0


def test_decode_feed_rejects_empty_and_invalid_payloads() -> None:
    with pytest.raises(RealtimeError, match="empty"):
        decode_feed(b"")
    with pytest.raises(RealtimeError, match="invalid"):
        decode_feed(b"not protobuf")


def test_parse_vehicle_positions_round_trip() -> None:
    feed = make_feed()
    add_vehicle(feed)

    result = parse_vehicle_positions(feed.SerializeToString(), received_at=RECEIVED_AT)

    assert len(result.vehicles) == 1
    assert result.vehicles[0].route_id == "RED"


def test_normalize_alert_maps_fields() -> None:
    feed = make_feed()
    add_alert(
        feed,
        url="https://wmata.com/service",
        cause=pb.Alert.MAINTENANCE,
        effect=pb.Alert.MODIFIED_SERVICE,
        severity=pb.Alert.SeverityLevel.WARNING,
        period_start=int(FEED_TIME.timestamp()),
        period_end=int((FEED_TIME + timedelta(hours=2)).timestamp()),
        informed_entities=[
            {
                "route_id": "RED",
                "stop_id": "PF_A01_1",
                "trip_id": "trip-1",
                "direction_id": 0,
                "agency_id": "1",
                "route_type": 1,
            }
        ],
    )

    result = normalize_alerts(feed, received_at=RECEIVED_AT)

    assert result.feed_timestamp == FEED_TIME
    assert result.stale is False
    assert result.skipped == 0
    assert len(result.alerts) == 1

    alert = result.alerts[0]
    assert alert.alert_id == "alert-1"
    assert alert.header_text == "Weekend Planned Work"
    assert alert.description_text == "Single tracking between two stations."
    assert alert.url == "https://wmata.com/service"
    assert alert.cause == "MAINTENANCE"
    assert alert.effect == "MODIFIED_SERVICE"
    assert alert.severity_level == "WARNING"
    assert alert.route_ids == ("RED",)
    assert alert.trip_ids == ("trip-1",)
    assert alert.stop_ids == ("PF_A01_1",)
    assert alert.active_periods[0].start == FEED_TIME
    assert alert.active_periods[0].end == FEED_TIME + timedelta(hours=2)
    assert alert.informed_entities[0].raw_route_id == "RED"
    assert alert.informed_entities[0].route_type == 1
    assert alert.informed_entities[0].direction_id == 0
    assert alert.is_active_at(FEED_TIME + timedelta(hours=1))
    assert not alert.is_active_at(FEED_TIME + timedelta(hours=3))


def test_absent_alert_enums_stay_none() -> None:
    feed = make_feed()
    add_alert(feed)

    alert = normalize_alerts(feed, received_at=RECEIVED_AT).alerts[0]

    assert alert.cause is None
    assert alert.effect is None
    assert alert.severity_level is None


def test_alert_prefers_english_translation() -> None:
    feed = make_feed()
    add_alert(
        feed,
        header_translations=[("Trabajo planificado", "es"), ("Planned work", "en-US")],
        description_translations=[("Solo una via", "es")],
    )

    alert = normalize_alerts(feed, received_at=RECEIVED_AT).alerts[0]

    assert alert.header_text == "Planned work"
    assert alert.description_text == "Solo una via"


def test_open_ended_and_missing_alert_periods() -> None:
    feed = make_feed()
    add_alert(
        feed,
        entity_id="open-ended",
        period_start=int(FEED_TIME.timestamp()),
        period_end=0,
        informed_entities=[{"route_id": "RED"}],
    )
    add_alert(feed, entity_id="no-period", header_text="Always active")

    result = normalize_alerts(feed, received_at=RECEIVED_AT)
    by_id = {alert.alert_id: alert for alert in result.alerts}

    assert by_id["open-ended"].active_periods[0].start == FEED_TIME
    assert by_id["open-ended"].active_periods[0].end is None
    assert by_id["no-period"].active_periods == ()
    assert by_id["no-period"].is_active_at(FEED_TIME)


def test_unknown_informed_route_is_preserved_but_not_canonical() -> None:
    feed = make_feed()
    add_alert(
        feed,
        informed_entities=[
            {"route_id": "NR", "direction_id": 0},
            {"route_id": "UNKNOWN", "stop_id": "PF_X01_1"},
        ],
    )

    alert = normalize_alerts(feed, received_at=RECEIVED_AT).alerts[0]

    assert alert.route_ids == ()
    assert alert.stop_ids == ("PF_X01_1",)
    assert alert.informed_entities[0].route_id is None
    assert alert.informed_entities[0].raw_route_id == "NR"
    assert alert.informed_entities[1].raw_route_id == "UNKNOWN"


def test_alerts_are_sorted_and_other_entities_ignored() -> None:
    feed = make_feed()
    add_vehicle(feed, entity_id="vehicle", vehicle_id="100")
    add_alert(feed, entity_id="alert-b", header_text="B")
    add_alert(feed, entity_id="alert-a", header_text="A")

    result = normalize_alerts(feed, received_at=RECEIVED_AT)

    assert [alert.alert_id for alert in result.alerts] == ["alert-a", "alert-b"]


def test_invalid_alert_period_is_skipped_and_counted() -> None:
    feed = make_feed()
    add_alert(
        feed,
        period_start=int((FEED_TIME + timedelta(hours=2)).timestamp()),
        period_end=int(FEED_TIME.timestamp()),
    )

    result = normalize_alerts(feed, received_at=RECEIVED_AT)

    assert result.alerts == ()
    assert result.skipped == 1


def test_parse_alerts_round_trip() -> None:
    feed = make_feed()
    add_alert(feed, informed_entities=[{"route_id": "BLUE"}])

    result = parse_alerts(feed.SerializeToString(), received_at=RECEIVED_AT)

    assert len(result.alerts) == 1
    assert result.alerts[0].route_ids == ("BLUE",)


def test_vehicle_position_rejects_inconsistent_service_class() -> None:
    with pytest.raises(ValidationError):
        VehiclePosition(
            entity_id="entity-1",
            vehicle_id="100",
            service_class="revenue",
            route_id=None,
            lat=38.9,
            lon=-77.0,
        )
    with pytest.raises(ValidationError):
        VehiclePosition(
            entity_id="entity-1",
            vehicle_id="100",
            service_class="non_revenue",
            route_id="RED",
            lat=38.9,
            lon=-77.0,
        )


def test_alert_period_rejects_inverted_range() -> None:
    with pytest.raises(ValidationError):
        AlertPeriod(start=FEED_TIME, end=FEED_TIME - timedelta(minutes=1))


def test_feed_models_round_trip_through_json() -> None:
    feed = make_feed()
    add_vehicle(feed)
    vehicle_feed = normalize_vehicle_positions(feed, received_at=RECEIVED_AT)

    restored = VehicleFeed.model_validate(vehicle_feed.model_dump(mode="json"))

    assert restored == vehicle_feed

    add_alert(feed, informed_entities=[{"route_id": "RED"}])
    alert_feed = normalize_alerts(feed, received_at=RECEIVED_AT)
    restored_alerts = AlertFeed.model_validate(alert_feed.model_dump(mode="json"))

    assert restored_alerts == alert_feed


def test_service_alert_direct_construction() -> None:
    alert = ServiceAlert(
        alert_id="alert-1",
        header_text="Test",
        route_ids=("SILVER", "RED", "RED"),
        stop_ids=("PF_B01_1", "PF_A01_1", "PF_B01_1"),
    )

    assert alert.route_ids == ("RED", "SILVER")
    assert alert.stop_ids == ("PF_A01_1", "PF_B01_1")
    assert alert.is_active_at(FEED_TIME)
