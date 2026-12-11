"""Last-good live snapshot store and WMATA feed poller.

The store never discards a successful snapshot. A failed poll increments a
failure counter and marks that feed stale while keeping the previous data; the
next success clears the failure state.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from metro_map.config import (
    RAIL_ALERTS_PATH,
    RAIL_PREDICTIONS_PATH,
    RAIL_TRIP_UPDATES_PATH,
    RAIL_VEHICLE_POSITIONS_PATH,
)
from metro_map.models import (
    AlertFeed,
    FeedStatus,
    LiveSnapshot,
    PredictionFeed,
    TripUpdateFeed,
    VehicleFeed,
)
from metro_map.wmata.client import WmataClient
from metro_map.wmata.predictions import parse_predictions
from metro_map.wmata.realtime import (
    STALE_AFTER_SECONDS,
    parse_alerts,
    parse_trip_updates,
    parse_vehicle_positions,
)

logger = logging.getLogger(__name__)

MAX_ERROR_LENGTH = 500


class LivePollError(Exception):
    """An upstream live feed could not be fetched."""


@dataclass(frozen=True)
class PollResult:
    """Outcome of polling every live feed once."""

    vehicles_ok: bool
    alerts_ok: bool
    predictions_ok: bool = True
    trip_updates_ok: bool = True


@dataclass
class _FeedState:
    feed: VehicleFeed | AlertFeed | PredictionFeed | TripUpdateFeed | None = None
    updated_at: datetime | None = None
    last_error: str | None = None
    consecutive_failures: int = 0


class LiveSnapshotStore:
    """Thread-safe holder for the last good feed of each kind."""

    def __init__(self, *, stale_after_seconds: float = STALE_AFTER_SECONDS) -> None:
        if stale_after_seconds <= 0:
            raise ValueError("stale_after_seconds must be positive")
        self._stale_after_seconds = stale_after_seconds
        self._vehicles = _FeedState()
        self._alerts = _FeedState()
        self._predictions = _FeedState()
        self._trip_updates = _FeedState()
        self._lock = threading.Lock()

    def update_vehicles(self, feed: VehicleFeed) -> None:
        with self._lock:
            self._vehicles = _FeedState(
                feed=feed,
                updated_at=feed.received_at,
            )

    def update_alerts(self, feed: AlertFeed) -> None:
        with self._lock:
            self._alerts = _FeedState(
                feed=feed,
                updated_at=feed.received_at,
            )

    def record_vehicle_failure(self, error: str) -> None:
        with self._lock:
            self._vehicles.consecutive_failures += 1
            self._vehicles.last_error = _clean_error(error)

    def record_alert_failure(self, error: str) -> None:
        with self._lock:
            self._alerts.consecutive_failures += 1
            self._alerts.last_error = _clean_error(error)

    def update_predictions(self, feed: PredictionFeed) -> None:
        with self._lock:
            self._predictions = _FeedState(feed=feed, updated_at=feed.received_at)

    def update_trip_updates(self, feed: TripUpdateFeed) -> None:
        with self._lock:
            self._trip_updates = _FeedState(feed=feed, updated_at=feed.received_at)

    def record_prediction_failure(self, error: str) -> None:
        with self._lock:
            self._predictions.consecutive_failures += 1
            self._predictions.last_error = _clean_error(error)

    def record_trip_update_failure(self, error: str) -> None:
        with self._lock:
            self._trip_updates.consecutive_failures += 1
            self._trip_updates.last_error = _clean_error(error)

    def predictions(
        self, *, now: datetime | None = None
    ) -> tuple[PredictionFeed | None, FeedStatus]:
        """The last good station-sign predictions and their freshness."""
        moment = _as_utc(now)
        with self._lock:
            feed = cast(PredictionFeed | None, self._predictions.feed)
            return feed, self._status(self._predictions, moment)

    def trip_updates(
        self, *, now: datetime | None = None
    ) -> tuple[TripUpdateFeed | None, FeedStatus]:
        """The last good trip updates and their freshness."""
        moment = _as_utc(now)
        with self._lock:
            feed = cast(TripUpdateFeed | None, self._trip_updates.feed)
            return feed, self._status(self._trip_updates, moment)

    def snapshot(self, *, now: datetime | None = None) -> LiveSnapshot:
        """Return the current last-good state, recomputing freshness at ``now``."""
        moment = _as_utc(now)
        with self._lock:
            vehicle_feed = cast(VehicleFeed | None, self._vehicles.feed)
            alert_feed = cast(AlertFeed | None, self._alerts.feed)
            vehicle_status = self._status(self._vehicles, moment)
            alert_status = self._status(self._alerts, moment)
            prediction_status = self._status(self._predictions, moment)
            trip_update_status = self._status(self._trip_updates, moment)
            vehicles = vehicle_feed.vehicles if vehicle_feed is not None else ()
            alerts = alert_feed.alerts if alert_feed is not None else ()

        return LiveSnapshot(
            generated_at=moment,
            stale=vehicle_status.stale or alert_status.stale,
            vehicles=vehicles,
            vehicle_status=vehicle_status,
            alerts=alerts,
            alert_status=alert_status,
            prediction_status=prediction_status,
            trip_update_status=trip_update_status,
        )

    def _status(self, state: _FeedState, now: datetime) -> FeedStatus:
        feed = state.feed
        if feed is None:
            return FeedStatus(
                available=False,
                stale=True,
                updated_at=state.updated_at,
                consecutive_failures=state.consecutive_failures,
                last_error=state.last_error,
            )

        age_seconds = (
            max(0.0, (now - feed.feed_timestamp).total_seconds())
            if feed.feed_timestamp is not None
            else None
        )
        stale = (
            state.consecutive_failures > 0
            or feed.stale
            or age_seconds is None
            or age_seconds > self._stale_after_seconds
        )
        return FeedStatus(
            available=True,
            stale=stale,
            feed_timestamp=feed.feed_timestamp,
            updated_at=state.updated_at,
            age_seconds=age_seconds,
            consecutive_failures=state.consecutive_failures,
            last_error=state.last_error,
        )


class LivePoller:
    """Fetch and normalize the WMATA live feeds into a snapshot store."""

    def __init__(self, client: WmataClient, store: LiveSnapshotStore) -> None:
        self._client = client
        self._store = store
        self._failures = {"vehicle": 0, "alert": 0, "prediction": 0, "trip update": 0}

    def poll_once(self) -> PollResult:
        return PollResult(
            vehicles_ok=self.poll_vehicles(),
            alerts_ok=self.poll_alerts(),
            predictions_ok=self.poll_predictions(),
            trip_updates_ok=self.poll_trip_updates(),
        )

    def poll_vehicles(self) -> bool:
        try:
            payload = self._fetch(RAIL_VEHICLE_POSITIONS_PATH)
            feed = parse_vehicle_positions(payload)
        except Exception as exc:  # noqa: BLE001 - one failed poll must not stop the service
            error = _describe_error(exc)
            self._store.record_vehicle_failure(error)
            self._log_failure("vehicle", error)
            return False
        self._store.update_vehicles(feed)
        self._log_success("vehicle")
        return True

    def poll_alerts(self) -> bool:
        try:
            payload = self._fetch(RAIL_ALERTS_PATH)
            feed = parse_alerts(payload)
        except Exception as exc:  # noqa: BLE001 - one failed poll must not stop the service
            error = _describe_error(exc)
            self._store.record_alert_failure(error)
            self._log_failure("alert", error)
            return False
        self._store.update_alerts(feed)
        self._log_success("alert")
        return True

    def poll_predictions(self) -> bool:
        try:
            response, payload = self._client.get_json(RAIL_PREDICTIONS_PATH)
            if response.status_code >= 400:
                raise LivePollError(f"HTTP {response.status_code} for {RAIL_PREDICTIONS_PATH}")
            if payload is None:
                raise LivePollError(f"empty response for {RAIL_PREDICTIONS_PATH}")
            feed = parse_predictions(payload)
        except Exception as exc:  # noqa: BLE001 - one failed poll must not stop the service
            error = _describe_error(exc)
            self._store.record_prediction_failure(error)
            self._log_failure("prediction", error)
            return False
        self._store.update_predictions(feed)
        self._log_success("prediction")
        return True

    def poll_trip_updates(self) -> bool:
        try:
            payload = self._fetch(RAIL_TRIP_UPDATES_PATH)
            feed = parse_trip_updates(payload)
        except Exception as exc:  # noqa: BLE001 - one failed poll must not stop the service
            error = _describe_error(exc)
            self._store.record_trip_update_failure(error)
            self._log_failure("trip update", error)
            return False
        self._store.update_trip_updates(feed)
        self._log_success("trip update")
        return True

    def run_forever(
        self,
        *,
        vehicle_interval: float = 15.0,
        alert_interval: float = 60.0,
        prediction_interval: float = 20.0,
        trip_update_interval: float = 30.0,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Poll each feed on its own schedule until ``stop_event`` is set."""
        schedule: list[tuple[float, Callable[[], bool]]] = [
            (vehicle_interval, self.poll_vehicles),
            (alert_interval, self.poll_alerts),
            (prediction_interval, self.poll_predictions),
            (trip_update_interval, self.poll_trip_updates),
        ]
        if any(interval <= 0 for interval, _ in schedule):
            raise ValueError("poll intervals must be positive")

        stop = stop_event if stop_event is not None else threading.Event()
        due = [0.0] * len(schedule)

        while not stop.is_set():
            now = time.monotonic()
            for index, (interval, poll) in enumerate(schedule):
                if now >= due[index]:
                    poll()
                    due[index] = time.monotonic() + interval
            stop.wait(max(0.0, min(due) - time.monotonic()))

    def _log_failure(self, feed: str, error: str) -> None:
        """Warn when a feed starts failing; later failures in a row log at debug."""
        self._failures[feed] += 1
        if self._failures[feed] == 1:
            logger.warning("%s feed poll failed, keeping last good data: %s", feed, error)
        else:
            logger.debug(
                "%s feed poll failed again (%d in a row): %s", feed, self._failures[feed], error
            )

    def _log_success(self, feed: str) -> None:
        failures = self._failures[feed]
        if failures:
            logger.info("%s feed recovered after %d failed poll(s)", feed, failures)
        self._failures[feed] = 0

    def _fetch(self, path: str) -> bytes:
        response, payload = self._client.get_bytes(path)
        if response.status_code >= 400:
            raise LivePollError(f"HTTP {response.status_code} for {path}")
        if not payload:
            raise LivePollError(f"empty response for {path}")
        return payload


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _clean_error(error: str) -> str:
    text = error.strip()
    return text[:MAX_ERROR_LENGTH] if text else "unknown error"


def _describe_error(exc: BaseException) -> str:
    message = str(exc).strip()
    if message:
        return f"{type(exc).__name__}: {message}"
    return type(exc).__name__


__all__ = [
    "LivePollError",
    "LivePoller",
    "LiveSnapshotStore",
    "PollResult",
]
