"""Tests for in-memory static layers, their refresh, and live-poller logging."""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from google.transit import gtfs_realtime_pb2 as pb

from metro_map import api
from metro_map.live import LivePoller, LiveSnapshotStore
from metro_map.models import StaticCounts, StaticManifest
from metro_map.static_layers import StaticLayers, StaticRefresher, try_refresh
from metro_map.wmata.static import StaticFetchError
from metro_map.wmata.static_refresh import RefreshResult
from test_api import write_static_layers

SHA_A = "a" * 64
SHA_B = "b" * 64


def manifest(*, end: date | None = date(2026, 12, 11), sha: str = SHA_A) -> StaticManifest:
    return StaticManifest(
        source_url="https://api.wmata.com/gtfs/rail-gtfs-static.zip",
        archive_bytes=1,
        archive_sha256=sha,
        downloaded_at=datetime(2026, 12, 1, 17, 43, tzinfo=UTC),
        feed_start_date=date(2026, 12, 1),
        feed_end_date=end,
        counts=StaticCounts(
            stations=1, platforms=1, routes=1, trips=1, shapes=1, shape_points=2, stop_times=2
        ),
    )


def write_manifest(directory: Path, value: StaticManifest) -> None:
    (directory / "static-manifest.json").write_text(json.dumps(value.model_dump(mode="json")))


def write_layers_with_manifest(tmp_path: Path) -> Path:
    directory, _, _ = write_static_layers(tmp_path)
    write_manifest(directory, manifest())
    return directory


# --- StaticLayers --------------------------------------------------------------


def test_status_reports_feed_window_and_state(tmp_path: Path) -> None:
    layers = StaticLayers.from_directory(write_layers_with_manifest(tmp_path))

    status = layers.status(now=datetime(2026, 12, 8, 1, 40, tzinfo=UTC))

    assert status.state == "valid"
    assert status.service_date == date(2026, 12, 7)  # 20:40 in Washington
    assert status.feed_start_date == date(2026, 12, 1)
    assert status.feed_end_date == date(2026, 12, 11)
    assert status.archive_sha256 == SHA_A
    assert layers.status(now=datetime(2026, 12, 12, 12, tzinfo=UTC)).state == "expired"


def test_layers_without_manifest_are_unknown(tmp_path: Path) -> None:
    directory, _, _ = write_static_layers(tmp_path)

    status = StaticLayers.from_directory(directory).status()

    assert status.state == "unknown"
    assert status.feed_end_date is None


def test_live_endpoint_includes_static_status(tmp_path: Path) -> None:
    directory = write_layers_with_manifest(tmp_path)
    client = TestClient(api.create_app(LiveSnapshotStore(), static_dir=directory))

    body = client.get("/api/live").json()

    assert body["static_status"]["feed_end_date"] == "2026-12-11"
    assert body["static_status"]["state"] in {"valid", "expiring", "expired"}
    assert body["static_status"]["last_check_error"] is None
    # Static validity is reported separately and does not drive the live flag.
    assert set(body) >= {"stale", "vehicles", "alerts", "static_status"}


# --- StaticRefresher -------------------------------------------------------------


def fake_refresh(outcome: str, value: StaticManifest) -> Any:
    def refresh(*_args: Any, **_kwargs: Any) -> RefreshResult:
        return RefreshResult(outcome=outcome, manifest=value)  # type: ignore[arg-type]

    return refresh


def test_refresher_swaps_layers_into_running_app(tmp_path: Path) -> None:
    directory = write_layers_with_manifest(tmp_path)
    layers = StaticLayers.from_directory(directory)
    client = TestClient(api.create_app(LiveSnapshotStore(), layers=layers))
    assert len(client.get("/api/static").json()["stations"]["features"]) == 1

    # Simulate refresh_static promoting a new build into the same directory.
    stations = json.loads((directory / "rail-stations.geojson").read_text())
    stations["features"].append(
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [-77.1, 38.95]},
            "properties": {"station_id": "STN_B01"},
        }
    )
    (directory / "rail-stations.geojson").write_text(json.dumps(stations))
    new_manifest = manifest(end=date(2026, 12, 21), sha=SHA_B)
    write_manifest(directory, new_manifest)
    refresher = StaticRefresher(
        layers, api_key="k", output_dir=directory, refresh=fake_refresh("updated", new_manifest)
    )

    assert refresher.refresh_once() is not None

    body = client.get("/api/static").json()
    assert len(body["stations"]["features"]) == 2
    assert body["static_status"]["archive_sha256"] == SHA_B
    # /api/live reports the new hash too, which is how the page knows to reload.
    assert client.get("/api/live").json()["static_status"]["archive_sha256"] == SHA_B
    assert body["static_status"]["feed_end_date"] == "2026-12-21"
    assert body["static_status"]["last_checked_at"] is not None
    assert body["static_status"]["last_check_error"] is None


def test_refresher_failure_keeps_layers_and_records_error(tmp_path: Path) -> None:
    directory = write_layers_with_manifest(tmp_path)
    layers = StaticLayers.from_directory(directory)
    before = layers.layers()

    def failing(*_args: Any, **_kwargs: Any) -> RefreshResult:
        raise StaticFetchError("GTFS download failed with HTTP 503")

    refresher = StaticRefresher(layers, api_key="k", output_dir=directory, refresh=failing)

    assert refresher.refresh_once() is None
    assert layers.layers() == before
    status = layers.status()
    assert status.archive_sha256 == SHA_A
    assert status.last_check_error == "StaticFetchError: GTFS download failed with HTTP 503"


def test_refresher_keeps_layers_when_new_files_are_unreadable(tmp_path: Path) -> None:
    directory = write_layers_with_manifest(tmp_path)
    layers = StaticLayers.from_directory(directory)
    before = layers.layers()
    (directory / "rail-lines.geojson").write_text("{}")
    refresher = StaticRefresher(
        layers, api_key="k", output_dir=directory, refresh=fake_refresh("updated", manifest())
    )

    assert refresher.refresh_once() is None
    assert layers.layers() == before
    assert "could not be loaded" in (layers.status().last_check_error or "")


def test_successful_check_clears_previous_error(tmp_path: Path) -> None:
    directory = write_layers_with_manifest(tmp_path)
    layers = StaticLayers.from_directory(directory)
    layers.record_check(error="StaticFetchError: boom")
    refresher = StaticRefresher(
        layers, api_key="k", output_dir=directory, refresh=fake_refresh("not_modified", manifest())
    )

    refresher.refresh_once()

    assert layers.status().last_check_error is None


def test_refresher_rejects_non_positive_interval(tmp_path: Path) -> None:
    layers = StaticLayers.from_directory(write_layers_with_manifest(tmp_path))
    refresher = StaticRefresher(layers, api_key="k", output_dir=tmp_path)
    with pytest.raises(ValueError, match="positive"):
        refresher.run_forever(interval=0)


def test_try_refresh_logs_outcomes(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="metro_map")

    try_refresh("k", output_dir=tmp_path, refresh=fake_refresh("not_modified", manifest()))

    def failing(*_args: Any, **_kwargs: Any) -> RefreshResult:
        raise StaticFetchError("HTTP 503")

    result, error = try_refresh("k", output_dir=tmp_path, refresh=failing)

    assert result is None
    assert error == "StaticFetchError: HTTP 503"
    assert "static feed not modified: 2026-12-01 to 2026-12-11" in caplog.text
    assert "keeping previous layers: StaticFetchError: HTTP 503" in caplog.text


def test_run_live_server_rejects_non_positive_static_interval() -> None:
    with pytest.raises(api.LiveConfigError, match="positive"):
        api.run_live_server(static_check_interval=0)


# --- poller logging ----------------------------------------------------------------


def empty_feed() -> bytes:
    feed = pb.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = int(datetime.now(UTC).timestamp())
    return bytes(feed.SerializeToString())


class FlakyClient:
    """Returns a scripted status for each request; 200 carries a valid empty feed."""

    def __init__(self, statuses: list[int]) -> None:
        self._statuses = statuses

    def get_bytes(self, path: str) -> tuple[httpx.Response, bytes]:
        status = self._statuses.pop(0)
        return httpx.Response(status), empty_feed() if status == 200 else b""


def test_poller_logs_first_failure_and_recovery_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="metro_map")
    client = FlakyClient([500, 500, 500, 200, 200])
    poller = LivePoller(client, LiveSnapshotStore())  # type: ignore[arg-type]

    results = [poller.poll_vehicles() for _ in range(5)]

    assert results == [False, False, False, True, True]

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "vehicle feed poll failed, keeping last good data: LivePollError: HTTP 500" in (
        warnings[0].getMessage()
    )
    assert caplog.text.count("vehicle feed recovered after 3 failed poll(s)") == 1
