"""Regression tests for the last-good live snapshot store."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from metro_map.live import LiveSnapshotStore
from metro_map.models import (
    AlertFeed,
    FeedStatus,
    ServiceAlert,
    VehicleFeed,
    VehiclePosition,
)

FEED_TIME = datetime(2026, 12, 6, 20, 0, tzinfo=UTC)


def make_vehicle(vehicle_id: str = "100") -> VehiclePosition:
    return VehiclePosition(
        entity_id=f"entity-{vehicle_id}",
        vehicle_id=vehicle_id,
        label=vehicle_id,
        trip_id=f"trip-{vehicle_id}",
        route_id="RED",
        raw_route_id="RED",
        service_class="revenue",
        direction_id=0,
        lat=38.9,
        lon=-77.0,
        stop_id="PF_A01_1",
        current_status="STOPPED_AT",
        timestamp=FEED_TIME,
    )


def make_vehicle_feed(
    *,
    received_at: datetime = FEED_TIME,
    feed_timestamp: datetime | None = FEED_TIME,
    stale: bool = False,
    vehicle_ids: tuple[str, ...] = ("100",),
) -> VehicleFeed:
    return VehicleFeed(
        feed_timestamp=feed_timestamp,
        received_at=received_at,
        stale=stale,
        age_seconds=0.0,
        vehicles=tuple(make_vehicle(vehicle_id) for vehicle_id in vehicle_ids),
    )


def make_alert(alert_id: str = "alert-1") -> ServiceAlert:
    return ServiceAlert(
        alert_id=alert_id,
        header_text="Weekend work",
        route_ids=("RED",),
        active_periods=(),
    )


def make_alert_feed(
    *,
    received_at: datetime = FEED_TIME,
    feed_timestamp: datetime | None = FEED_TIME,
    stale: bool = False,
) -> AlertFeed:
    return AlertFeed(
        feed_timestamp=feed_timestamp,
        received_at=received_at,
        stale=stale,
        age_seconds=0.0,
        alerts=(make_alert(),),
    )


def assert_status(
    status: FeedStatus,
    *,
    available: bool,
    stale: bool,
    failures: int = 0,
) -> None:
    assert status.available is available
    assert status.stale is stale
    assert status.consecutive_failures == failures


def test_empty_store_is_unavailable_and_stale() -> None:
    store = LiveSnapshotStore()
    snapshot = store.snapshot(now=FEED_TIME)

    assert snapshot.stale is True
    assert snapshot.vehicles == ()
    assert snapshot.alerts == ()
    assert_status(snapshot.vehicle_status, available=False, stale=True)
    assert_status(snapshot.alert_status, available=False, stale=True)


def test_fresh_vehicle_and_alert_feeds_are_not_stale() -> None:
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed())
    store.update_alerts(make_alert_feed())

    snapshot = store.snapshot(now=FEED_TIME + timedelta(seconds=10))

    assert snapshot.stale is False
    assert len(snapshot.vehicles) == 1
    assert len(snapshot.alerts) == 1
    assert_status(snapshot.vehicle_status, available=True, stale=False)
    assert_status(snapshot.alert_status, available=True, stale=False)
    assert snapshot.vehicle_status.updated_at == FEED_TIME
    assert snapshot.vehicle_status.age_seconds == 10.0


def test_vehicle_only_update_is_still_stale_because_alerts_are_missing() -> None:
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed())

    snapshot = store.snapshot(now=FEED_TIME)

    assert snapshot.stale is True
    assert_status(snapshot.vehicle_status, available=True, stale=False)
    assert_status(snapshot.alert_status, available=False, stale=True)


def test_failure_keeps_last_good_data_and_marks_feed_stale() -> None:
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed())
    store.update_alerts(make_alert_feed())

    store.record_vehicle_failure("HTTP 500 for vehicles")

    snapshot = store.snapshot(now=FEED_TIME + timedelta(seconds=5))

    assert snapshot.stale is True
    assert len(snapshot.vehicles) == 1
    assert snapshot.vehicles[0].vehicle_id == "100"
    assert_status(snapshot.vehicle_status, available=True, stale=True, failures=1)
    assert snapshot.vehicle_status.last_error == "HTTP 500 for vehicles"
    assert snapshot.vehicle_status.updated_at == FEED_TIME
    assert_status(snapshot.alert_status, available=True, stale=False)


def test_age_marks_a_feed_stale_without_a_poll_failure() -> None:
    store = LiveSnapshotStore(stale_after_seconds=90)
    store.update_vehicles(make_vehicle_feed())
    store.update_alerts(make_alert_feed())

    snapshot = store.snapshot(now=FEED_TIME + timedelta(seconds=91))

    assert snapshot.stale is True
    assert_status(snapshot.vehicle_status, available=True, stale=True)
    assert_status(snapshot.alert_status, available=True, stale=True)
    assert snapshot.vehicle_status.consecutive_failures == 0


def test_recovery_clears_failure_state() -> None:
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed(vehicle_ids=("100",)))
    store.record_vehicle_failure("boom")
    store.update_vehicles(
        make_vehicle_feed(
            received_at=FEED_TIME + timedelta(seconds=20),
            vehicle_ids=("100", "101"),
        )
    )

    snapshot = store.snapshot(now=FEED_TIME + timedelta(seconds=25))

    assert snapshot.stale is True
    assert [vehicle.vehicle_id for vehicle in snapshot.vehicles] == ["100", "101"]
    assert_status(snapshot.vehicle_status, available=True, stale=False, failures=0)
    assert snapshot.vehicle_status.last_error is None
    assert snapshot.vehicle_status.updated_at == FEED_TIME + timedelta(seconds=20)


def test_vehicle_and_alert_failures_are_independent() -> None:
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed())
    store.update_alerts(make_alert_feed())

    store.record_alert_failure("bad alert payload")

    snapshot = store.snapshot(now=FEED_TIME)

    assert snapshot.stale is True
    assert_status(snapshot.vehicle_status, available=True, stale=False)
    assert_status(snapshot.alert_status, available=True, stale=True, failures=1)


def test_stale_feed_flag_is_preserved() -> None:
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed(stale=True))
    store.update_alerts(make_alert_feed())

    snapshot = store.snapshot(now=FEED_TIME)

    assert snapshot.vehicle_status.stale is True
    assert snapshot.alert_status.stale is False


def test_feed_without_timestamp_is_stale() -> None:
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed(feed_timestamp=None))
    store.update_alerts(make_alert_feed())

    snapshot = store.snapshot(now=FEED_TIME)

    assert snapshot.vehicle_status.stale is True
    assert snapshot.vehicle_status.age_seconds is None


def test_naive_now_is_treated_as_utc() -> None:
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed())
    store.update_alerts(make_alert_feed())

    snapshot = store.snapshot(now=datetime(2026, 12, 6, 20, 0, 30))

    assert snapshot.generated_at == datetime(2026, 12, 6, 20, 0, 30, tzinfo=UTC)


def test_failure_message_is_truncated() -> None:
    store = LiveSnapshotStore()
    store.record_vehicle_failure("x" * 600)

    snapshot = store.snapshot(now=FEED_TIME)

    assert snapshot.vehicle_status.last_error is not None
    assert len(snapshot.vehicle_status.last_error) == 500


def test_store_rejects_non_positive_stale_threshold() -> None:
    with pytest.raises(ValueError, match="positive"):
        LiveSnapshotStore(stale_after_seconds=0)
