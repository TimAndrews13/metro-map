"""Decode and normalize WMATA GTFS-Realtime rail feeds.

The normalizers are deliberately tolerant: one malformed entity does not
discard the rest of the feed. Entities that cannot be used are counted in the
feed's ``skipped`` field. Non-revenue vehicles (``route_id="NR"``) and vehicles
with no route are retained and labeled instead of being dropped.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, cast

from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2 as pb
from pydantic import ValidationError

from metro_map.models import (
    ROUTE_ORDER,
    ROUTE_TO_LINE,
    AlertCause,
    AlertEffect,
    AlertFeed,
    AlertInformedEntity,
    AlertPeriod,
    AlertSeverity,
    OccupancyStatus,
    RouteId,
    ScheduleRelationship,
    ServiceAlert,
    ServiceClass,
    StopTimeEstimate,
    TripUpdate,
    TripUpdateFeed,
    VehicleFeed,
    VehiclePosition,
    VehicleStopStatus,
)

STALE_AFTER_SECONDS = 90.0

_NON_REVENUE_ROUTES = frozenset({"NR"})


class RealtimeError(Exception):
    """A GTFS-Realtime payload could not be decoded."""


def decode_feed(payload: bytes) -> pb.FeedMessage:
    """Parse a GTFS-Realtime protobuf payload."""
    if not payload:
        raise RealtimeError("empty GTFS-Realtime payload")
    feed = pb.FeedMessage()
    try:
        feed.ParseFromString(payload)
    except DecodeError as exc:
        raise RealtimeError("invalid GTFS-Realtime protobuf payload") from exc
    return feed


def parse_vehicle_positions(
    payload: bytes,
    *,
    received_at: datetime | None = None,
) -> VehicleFeed:
    """Decode and normalize a vehicle-position protobuf payload."""
    return normalize_vehicle_positions(decode_feed(payload), received_at=received_at)


def parse_alerts(
    payload: bytes,
    *,
    received_at: datetime | None = None,
) -> AlertFeed:
    """Decode and normalize a service-alert protobuf payload."""
    return normalize_alerts(decode_feed(payload), received_at=received_at)


def normalize_vehicle_positions(
    feed: pb.FeedMessage,
    *,
    received_at: datetime | None = None,
) -> VehicleFeed:
    """Normalize every usable vehicle entity in a decoded feed."""
    feed_timestamp, received, stale, age = _feed_status(feed, received_at)
    vehicles: list[VehiclePosition] = []
    skipped = 0

    for index, entity in enumerate(feed.entity):
        if entity.is_deleted or not entity.HasField("vehicle"):
            continue
        vehicle = _normalize_vehicle(entity, index, feed_timestamp)
        if vehicle is None:
            skipped += 1
            continue
        vehicles.append(vehicle)

    vehicles.sort(key=lambda vehicle: (vehicle.vehicle_id, vehicle.entity_id))
    return VehicleFeed(
        feed_timestamp=feed_timestamp,
        received_at=received,
        stale=stale,
        age_seconds=age,
        skipped=skipped,
        vehicles=tuple(vehicles),
    )


def normalize_alerts(
    feed: pb.FeedMessage,
    *,
    received_at: datetime | None = None,
) -> AlertFeed:
    """Normalize every usable alert entity in a decoded feed."""
    feed_timestamp, received, stale, age = _feed_status(feed, received_at)
    alerts: list[ServiceAlert] = []
    skipped = 0

    for index, entity in enumerate(feed.entity):
        if entity.is_deleted or not entity.HasField("alert"):
            continue
        try:
            alerts.append(_normalize_alert(entity, index))
        except ValidationError:
            skipped += 1

    alerts.sort(key=lambda alert: alert.alert_id)
    return AlertFeed(
        feed_timestamp=feed_timestamp,
        received_at=received,
        stale=stale,
        age_seconds=age,
        skipped=skipped,
        alerts=tuple(alerts),
    )


def parse_trip_updates(
    payload: bytes,
    *,
    received_at: datetime | None = None,
) -> TripUpdateFeed:
    """Decode and normalize a trip-update protobuf payload."""
    return normalize_trip_updates(decode_feed(payload), received_at=received_at)


def normalize_trip_updates(
    feed: pb.FeedMessage,
    *,
    received_at: datetime | None = None,
) -> TripUpdateFeed:
    """Normalize every trip update that names a trip.

    Stops without a predicted time, or that the trip skips, are left out.
    """
    feed_timestamp, received, stale, age = _feed_status(feed, received_at)
    trips: list[TripUpdate] = []
    skipped = 0

    for entity in feed.entity:
        if entity.is_deleted or not entity.HasField("trip_update"):
            continue
        update = entity.trip_update
        try:
            trips.append(
                TripUpdate(
                    trip_id=update.trip.trip_id,
                    vehicle_id=update.vehicle.id or None,
                    route_id=_canonical_route(update.trip.route_id or None),
                    direction_id=_direction(update.trip),
                    stops=tuple(_normalize_stop_times(update.stop_time_update)),
                )
            )
        except ValidationError:
            skipped += 1

    trips.sort(key=lambda trip: trip.trip_id)
    return TripUpdateFeed(
        feed_timestamp=feed_timestamp,
        received_at=received,
        stale=stale,
        age_seconds=age,
        skipped=skipped,
        trips=tuple(trips),
    )


def _normalize_stop_times(updates: Any) -> list[StopTimeEstimate]:
    stops: list[StopTimeEstimate] = []
    for update in updates:
        if update.schedule_relationship == pb.TripUpdate.StopTimeUpdate.SKIPPED:
            continue
        # The origin stop has only a departure time; every other stop an arrival.
        event = update.arrival if update.HasField("arrival") else update.departure
        moment = _optional_timestamp(event.time) if event.time else None
        if moment is None or not update.stop_id:
            continue
        stops.append(
            StopTimeEstimate(
                stop_id=update.stop_id,
                stop_sequence=update.stop_sequence if update.HasField("stop_sequence") else None,
                time=moment,
            )
        )
    return stops


def _normalize_vehicle(
    entity: Any,
    index: int,
    feed_timestamp: datetime | None,
) -> VehiclePosition | None:
    vehicle = entity.vehicle
    if not vehicle.HasField("position"):
        return None

    vehicle_id = vehicle.vehicle.id or entity.id or f"vehicle-{index}"
    entity_id = entity.id or vehicle_id
    position = vehicle.position
    raw_route = vehicle.trip.route_id or None

    if position.latitude == 0.0 and position.longitude == 0.0:
        return None

    try:
        return VehiclePosition(
            entity_id=entity_id,
            vehicle_id=vehicle_id,
            label=vehicle.vehicle.label or None,
            trip_id=vehicle.trip.trip_id or None,
            route_id=_canonical_route(raw_route),
            raw_route_id=raw_route,
            service_class=_service_class(raw_route),
            direction_id=_direction(vehicle.trip),
            lat=position.latitude,
            lon=position.longitude,
            bearing=position.bearing if position.HasField("bearing") else None,
            speed=position.speed if position.HasField("speed") else None,
            stop_id=vehicle.stop_id or None,
            current_stop_sequence=(
                vehicle.current_stop_sequence if vehicle.HasField("current_stop_sequence") else None
            ),
            current_status=cast(
                VehicleStopStatus | None,
                _optional_enum_name(
                    vehicle,
                    "current_status",
                    pb.VehiclePosition.VehicleStopStatus,
                    "INCOMING_AT",
                ),
            ),
            occupancy_status=cast(
                OccupancyStatus | None,
                _optional_enum_name(
                    vehicle,
                    "occupancy_status",
                    pb.VehiclePosition.OccupancyStatus,
                    "NO_DATA_AVAILABLE",
                ),
            ),
            schedule_relationship=cast(
                ScheduleRelationship | None,
                _optional_enum_name(
                    vehicle.trip,
                    "schedule_relationship",
                    pb.TripDescriptor.ScheduleRelationship,
                    "SCHEDULED",
                ),
            ),
            timestamp=_optional_timestamp(vehicle.timestamp) or feed_timestamp,
        )
    except ValidationError:
        return None


def _normalize_alert(entity: Any, index: int) -> ServiceAlert:
    alert = entity.alert
    informed_entities = tuple(
        _normalize_informed_entity(informed) for informed in alert.informed_entity
    )
    route_ids = tuple(
        sorted(
            {informed.route_id for informed in informed_entities if informed.route_id is not None},
            key=ROUTE_ORDER.__getitem__,
        )
    )

    return ServiceAlert(
        alert_id=entity.id or f"alert-{index}",
        header_text=_translated_text(alert.header_text) or "",
        description_text=_translated_text(alert.description_text) or "",
        url=_translated_text(alert.url),
        cause=cast(
            AlertCause | None,
            _optional_enum_name(alert, "cause", pb.Alert.Cause, "UNKNOWN_CAUSE"),
        ),
        effect=cast(
            AlertEffect | None,
            _optional_enum_name(alert, "effect", pb.Alert.Effect, "UNKNOWN_EFFECT"),
        ),
        severity_level=cast(
            AlertSeverity | None,
            _optional_enum_name(
                alert,
                "severity_level",
                pb.Alert.SeverityLevel,
                "UNKNOWN_SEVERITY",
            ),
        ),
        active_periods=tuple(_normalize_period(period) for period in alert.active_period),
        informed_entities=informed_entities,
        route_ids=route_ids,
        trip_ids=tuple(
            informed.trip_id for informed in informed_entities if informed.trip_id is not None
        ),
        stop_ids=tuple(
            informed.stop_id for informed in informed_entities if informed.stop_id is not None
        ),
    )


def _normalize_informed_entity(informed: Any) -> AlertInformedEntity:
    raw_route = informed.route_id or None
    return AlertInformedEntity(
        agency_id=informed.agency_id or None,
        route_id=_canonical_route(raw_route),
        raw_route_id=raw_route,
        route_type=informed.route_type if informed.HasField("route_type") else None,
        trip_id=informed.trip.trip_id or None,
        stop_id=informed.stop_id or None,
        direction_id=_direction(informed),
    )


def _normalize_period(period: Any) -> AlertPeriod:
    return AlertPeriod(
        start=_optional_timestamp(period.start) if period.HasField("start") else None,
        end=_optional_timestamp(period.end) if period.HasField("end") else None,
    )


def _feed_status(
    feed: pb.FeedMessage,
    received_at: datetime | None,
) -> tuple[datetime | None, datetime, bool, float | None]:
    received = _as_utc(received_at)
    if not feed.header.HasField("timestamp"):
        return None, received, True, None
    feed_timestamp = _optional_timestamp(feed.header.timestamp)
    if feed_timestamp is None:
        return None, received, True, None
    age_seconds = max(0.0, (received - feed_timestamp).total_seconds())
    return feed_timestamp, received, age_seconds > STALE_AFTER_SECONDS, age_seconds


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _optional_timestamp(value: int) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromtimestamp(value, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _canonical_route(raw_route: str | None) -> RouteId | None:
    if raw_route is not None and raw_route in ROUTE_TO_LINE:
        return raw_route
    return None


def _service_class(raw_route: str | None) -> ServiceClass:
    if raw_route is not None and raw_route in ROUTE_TO_LINE:
        return "revenue"
    if raw_route in _NON_REVENUE_ROUTES:
        return "non_revenue"
    return "unknown"


def _direction(descriptor: Any) -> Literal[0, 1] | None:
    if not descriptor.HasField("direction_id"):
        return None
    if descriptor.direction_id == 0:
        return 0
    if descriptor.direction_id == 1:
        return 1
    return None


def _optional_enum_name(
    descriptor: Any,
    field_name: str,
    enum_type: Any,
    fallback: str,
) -> str | None:
    if not descriptor.HasField(field_name):
        return None
    return _enum_name(enum_type, getattr(descriptor, field_name), fallback)


def _enum_name(enum_type: Any, value: int, fallback: str) -> str:
    try:
        return str(enum_type.Name(value))
    except ValueError:
        return fallback


def _translated_text(value: Any) -> str | None:
    translations = list(value.translation)
    for translation in translations:
        text = str(translation.text).strip()
        if text and str(translation.language or "").lower().startswith("en"):
            return text
    for translation in translations:
        text = str(translation.text).strip()
        if text:
            return text
    return None


__all__ = [
    "STALE_AFTER_SECONDS",
    "RealtimeError",
    "decode_feed",
    "normalize_alerts",
    "normalize_trip_updates",
    "normalize_vehicle_positions",
    "parse_alerts",
    "parse_trip_updates",
    "parse_vehicle_positions",
]
