"""Regression tests for the WMATA live poller."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import respx
from google.transit import gtfs_realtime_pb2 as pb

from metro_map.config import (
    RAIL_ALERTS_PATH,
    RAIL_VEHICLE_POSITIONS_PATH,
    WMATA_BASE_URL,
)
from metro_map.live import LivePoller, LiveSnapshotStore
from metro_map.wmata.client import WmataClient

VEHICLE_URL = f"{WMATA_BASE_URL}{RAIL_VEHICLE_POSITIONS_PATH}"
ALERT_URL = f"{WMATA_BASE_URL}{RAIL_ALERTS_PATH}"


def make_vehicle_payload() -> bytes:
    now = int(datetime.now(UTC).timestamp())
    feed = pb.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = now
    entity = feed.entity.add()
    entity.id = "entity-1"
    vehicle = entity.vehicle
    vehicle.vehicle.id = "100"
    vehicle.vehicle.label = "648"
    vehicle.trip.trip_id = "trip-1"
    vehicle.trip.route_id = "RED"
    vehicle.trip.direction_id = 0
    vehicle.position.latitude = 38.9
    vehicle.position.longitude = -77.0
    vehicle.stop_id = "PF_A01_1"
    vehicle.current_status = pb.VehiclePosition.STOPPED_AT
    vehicle.timestamp = now
    return feed.SerializeToString()


def make_alert_payload() -> bytes:
    now = int(datetime.now(UTC).timestamp())
    feed = pb.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = now
    entity = feed.entity.add()
    entity.id = "alert-1"
    alert = entity.alert
    alert.header_text.translation.add(text="Weekend work", language="en")
    alert.cause = pb.Alert.MAINTENANCE
    alert.effect = pb.Alert.MODIFIED_SERVICE
    informed = alert.informed_entity.add()
    informed.route_id = "RED"
    return feed.SerializeToString()


def make_poller() -> tuple[LivePoller, LiveSnapshotStore]:
    store = LiveSnapshotStore()
    client = WmataClient("test-key")
    return LivePoller(client, store), store


@respx.mock
def test_poll_once_updates_both_feeds() -> None:
    respx.get(VEHICLE_URL).mock(return_value=httpx.Response(200, content=make_vehicle_payload()))
    respx.get(ALERT_URL).mock(return_value=httpx.Response(200, content=make_alert_payload()))
    poller, store = make_poller()

    result = poller.poll_once()
    snapshot = store.snapshot()

    assert result.vehicles_ok is True
    assert result.alerts_ok is True
    assert snapshot.stale is False
    assert snapshot.vehicle_status.available is True
    assert snapshot.alert_status.available is True
    assert snapshot.vehicle_status.consecutive_failures == 0
    assert snapshot.alert_status.consecutive_failures == 0
    assert [vehicle.vehicle_id for vehicle in snapshot.vehicles] == ["100"]
    assert [alert.alert_id for alert in snapshot.alerts] == ["alert-1"]


@respx.mock
def test_failed_vehicle_poll_keeps_previous_vehicles() -> None:
    route = respx.get(VEHICLE_URL).mock(
        side_effect=[
            httpx.Response(200, content=make_vehicle_payload()),
            httpx.Response(500, content=b"upstream failure"),
        ]
    )
    poller, store = make_poller()

    assert poller.poll_vehicles() is True
    first = store.snapshot()
    assert len(first.vehicles) == 1

    assert poller.poll_vehicles() is False
    second = store.snapshot()

    assert route.call_count == 2
    assert [vehicle.vehicle_id for vehicle in second.vehicles] == ["100"]
    assert second.vehicle_status.stale is True
    assert second.vehicle_status.consecutive_failures == 1
    assert second.vehicle_status.last_error is not None
    assert "HTTP 500" in second.vehicle_status.last_error


@respx.mock
def test_invalid_protobuf_is_recorded_as_a_failure() -> None:
    respx.get(VEHICLE_URL).mock(return_value=httpx.Response(200, content=b"not a protobuf feed"))
    poller, store = make_poller()

    assert poller.poll_vehicles() is False
    snapshot = store.snapshot()

    assert snapshot.vehicle_status.available is False
    assert snapshot.vehicle_status.stale is True
    assert snapshot.vehicle_status.consecutive_failures == 1
    assert snapshot.vehicle_status.last_error is not None
    assert "RealtimeError" in snapshot.vehicle_status.last_error


@respx.mock
def test_empty_response_is_recorded_as_a_failure() -> None:
    respx.get(ALERT_URL).mock(return_value=httpx.Response(200, content=b""))
    poller, store = make_poller()

    assert poller.poll_alerts() is False
    snapshot = store.snapshot()

    assert snapshot.alert_status.consecutive_failures == 1
    assert snapshot.alert_status.last_error is not None
    assert "empty response" in snapshot.alert_status.last_error


@respx.mock
def test_vehicle_and_alert_failures_are_independent() -> None:
    respx.get(VEHICLE_URL).mock(return_value=httpx.Response(200, content=make_vehicle_payload()))
    respx.get(ALERT_URL).mock(return_value=httpx.Response(503))
    poller, store = make_poller()

    result = poller.poll_once()
    snapshot = store.snapshot()

    assert result.vehicles_ok is True
    assert result.alerts_ok is False
    assert snapshot.stale is True
    assert snapshot.vehicle_status.available is True
    assert snapshot.vehicle_status.stale is False
    assert snapshot.alert_status.available is False
    assert snapshot.alert_status.stale is True
    assert snapshot.alert_status.consecutive_failures == 1


def test_run_forever_rejects_non_positive_intervals() -> None:
    poller, _ = make_poller()

    with pytest.raises(ValueError, match="positive"):
        poller.run_forever(vehicle_interval=0)
    with pytest.raises(ValueError, match="positive"):
        poller.run_forever(alert_interval=-1)
