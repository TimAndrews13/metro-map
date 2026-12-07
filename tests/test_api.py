"""Regression tests for the local live API."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from metro_map import api
from metro_map.cli import build_parser
from metro_map.live import LiveSnapshotStore
from metro_map.models import (
    AlertFeed,
    ServiceAlert,
    VehicleFeed,
    VehiclePosition,
)


def make_vehicle_feed(now: datetime) -> VehicleFeed:
    vehicle = VehiclePosition(
        entity_id="entity-1",
        vehicle_id="100",
        label="648",
        trip_id="trip-1",
        route_id="RED",
        raw_route_id="RED",
        service_class="revenue",
        direction_id=0,
        lat=38.9,
        lon=-77.0,
        stop_id="PF_A01_1",
        current_status="STOPPED_AT",
        timestamp=now,
    )
    return VehicleFeed(
        feed_timestamp=now,
        received_at=now,
        stale=False,
        age_seconds=0.0,
        vehicles=(vehicle,),
    )


def make_alert_feed(now: datetime) -> AlertFeed:
    alert = ServiceAlert(
        alert_id="alert-1",
        header_text="Weekend work",
        route_ids=("RED",),
    )
    return AlertFeed(
        feed_timestamp=now,
        received_at=now,
        stale=False,
        age_seconds=0.0,
        alerts=(alert,),
    )


def write_static_layers(tmp_path: Path) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    directory = tmp_path / "static"
    directory.mkdir()
    stations: dict[str, Any] = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [-77.0, 38.9]},
                "properties": {"station_id": "STN_A01"},
            }
        ],
    }
    lines: dict[str, Any] = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[-77.0, 38.9], [-77.01, 38.91]],
                },
                "properties": {"route_id": "RED"},
            }
        ],
    }
    (directory / "rail-stations.geojson").write_text(json.dumps(stations))
    (directory / "rail-lines.geojson").write_text(json.dumps(lines))
    return directory, stations, lines


def test_live_endpoint_returns_snapshot_and_layers(tmp_path: Path) -> None:
    directory, stations, lines = write_static_layers(tmp_path)
    now = datetime.now(UTC)
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed(now))
    store.update_alerts(make_alert_feed(now))
    client = TestClient(api.create_app(store, static_dir=directory))

    response = client.get("/api/live")

    assert response.status_code == 200
    body = response.json()
    assert body["stale"] is False
    assert body["vehicle_status"]["available"] is True
    assert body["vehicle_status"]["stale"] is False
    assert body["alert_status"]["available"] is True
    assert body["vehicles"][0]["vehicle_id"] == "100"
    assert body["vehicles"][0]["route_id"] == "RED"
    assert body["alerts"][0]["alert_id"] == "alert-1"
    assert body["stations"] == stations
    assert body["lines"] == lines


def test_live_endpoint_keeps_last_good_vehicles_after_failure(tmp_path: Path) -> None:
    directory, _, _ = write_static_layers(tmp_path)
    now = datetime.now(UTC)
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed(now))
    store.update_alerts(make_alert_feed(now))
    store.record_vehicle_failure("HTTP 500 for vehicles")
    client = TestClient(api.create_app(store, static_dir=directory))

    response = client.get("/api/live")

    assert response.status_code == 200
    body = response.json()
    assert body["stale"] is True
    assert body["vehicle_status"]["stale"] is True
    assert body["vehicle_status"]["consecutive_failures"] == 1
    assert body["vehicle_status"]["last_error"] == "HTTP 500 for vehicles"
    assert body["vehicles"][0]["vehicle_id"] == "100"
    assert body["alert_status"]["stale"] is False


def test_live_endpoint_without_data_is_empty_and_stale(tmp_path: Path) -> None:
    directory, stations, lines = write_static_layers(tmp_path)
    client = TestClient(api.create_app(LiveSnapshotStore(), static_dir=directory))

    response = client.get("/api/live")

    assert response.status_code == 200
    body = response.json()
    assert body["stale"] is True
    assert body["vehicles"] == []
    assert body["alerts"] == []
    assert body["vehicle_status"]["available"] is False
    assert body["alert_status"]["available"] is False
    assert body["stations"] == stations
    assert body["lines"] == lines


def test_create_app_requires_station_layer(tmp_path: Path) -> None:
    with pytest.raises(api.LiveConfigError, match="stations layer not found"):
        api.create_app(LiveSnapshotStore(), static_dir=tmp_path)


def test_create_app_rejects_invalid_geojson(tmp_path: Path) -> None:
    (tmp_path / "rail-stations.geojson").write_text("{}")
    (tmp_path / "rail-lines.geojson").write_text("{}")

    with pytest.raises(api.LiveConfigError, match="FeatureCollection"):
        api.create_app(LiveSnapshotStore(), static_dir=tmp_path)


def test_run_live_server_requires_api_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api, "get_api_key", lambda: None)

    with pytest.raises(api.LiveConfigError, match="WMATA_API_KEY"):
        api.run_live_server(static_dir=tmp_path)


def test_run_live_server_rejects_non_positive_intervals() -> None:
    with pytest.raises(api.LiveConfigError, match="positive"):
        api.run_live_server(vehicle_interval=0)
    with pytest.raises(api.LiveConfigError, match="positive"):
        api.run_live_server(alert_interval=-5)


def test_cli_registers_run_command() -> None:
    args = build_parser().parse_args(
        ["run", "--port", "9000", "--vehicle-interval", "5", "--alert-interval", "30"]
    )

    assert args.command == "run"
    assert args.host == "127.0.0.1"
    assert args.port == 9000
    assert args.vehicle_interval == 5.0
    assert args.alert_interval == 30.0
