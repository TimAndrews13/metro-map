"""Regression tests for the local live API."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from metro_map import api
from metro_map.cli import build_parser
from metro_map.live import LiveSnapshotStore
from metro_map.models import (
    AlertFeed,
    PredictionFeed,
    ServiceAlert,
    StopTimeEstimate,
    TrainPrediction,
    TripUpdate,
    TripUpdateFeed,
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
    corridors: dict[str, Any] = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[-77.0, 38.9], [-77.01, 38.91]],
                },
                "properties": {"route_id": "RED", "slot": 0, "route_count": 1},
            }
        ],
    }
    index: dict[str, Any] = {
        "schema_version": 1,
        "routes": {"RED": {"line_code": "RD", "short_name": "R", "color": "#C80F2D"}},
        "stations": {
            "STN_A01": {"name": "Metro Center", "codes": ["A01"], "route_ids": ["RED"]},
            "STN_A02": {"name": "Farragut North", "codes": ["A02"], "route_ids": ["RED"]},
        },
        "platforms": {
            "PF_A01_1": {"station_id": "STN_A01", "name": "Metro Center"},
            "PF_A02_C": {"station_id": "STN_A02", "name": "Farragut North"},
        },
    }
    (directory / "rail-stations.geojson").write_text(json.dumps(stations))
    (directory / "rail-lines.geojson").write_text(json.dumps(lines))
    (directory / "rail-corridors.geojson").write_text(json.dumps(corridors))
    (directory / "rail-index.json").write_text(json.dumps(index))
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
    # Map layers moved to /api/static, so the 15-second poll stays small.
    assert "stations" not in body
    assert "lines" not in body

    static = client.get("/api/static").json()
    assert static["stations"] == stations
    assert static["lines"] == lines
    assert static["corridors"]["features"][0]["properties"]["route_id"] == "RED"
    assert static["routes"]["RED"]["short_name"] == "R"
    assert static["platforms"]["PF_A01_1"]["station_id"] == "STN_A01"
    assert static["static_status"]["state"] == "unknown"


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
    static = client.get("/api/static").json()
    assert static["stations"] == stations
    assert static["lines"] == lines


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


def test_root_serves_the_map_page(tmp_path: Path) -> None:
    directory, _, _ = write_static_layers(tmp_path)
    client = TestClient(api.create_app(LiveSnapshotStore(), static_dir=directory))

    page = client.get("/")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert '<script type="module" src="/app.js?v=2">' in page.text

    assert page.headers["cache-control"] == "no-cache"
    for asset, content_type in (("/app.js", "javascript"), ("/style.css", "text/css")):
        response = client.get(asset)
        assert response.status_code == 200, asset
        assert content_type in response.headers["content-type"], asset
        # Browsers must revalidate, or an edited app.js keeps running old code.
        assert response.headers["cache-control"] == "no-cache", asset


def test_unknown_api_path_is_a_404(tmp_path: Path) -> None:
    directory, _, _ = write_static_layers(tmp_path)
    client = TestClient(api.create_app(LiveSnapshotStore(), static_dir=directory))

    assert client.get("/api/does-not-exist").status_code == 404


def test_page_never_references_wmata_or_the_api_key() -> None:
    # The browser must only talk to this server; the key stays server-side.
    for name in ("index.html", "app.js", "style.css"):
        text = (api.WEB_DIR / name).read_text(encoding="utf-8").lower()
        assert "api.wmata.com" not in text, name
        assert "api_key" not in text, name


def test_station_board_endpoint_serves_the_signs(tmp_path: Path) -> None:
    directory, _, _ = write_static_layers(tmp_path)
    now = datetime.now(UTC)
    store = LiveSnapshotStore()
    store.update_predictions(
        PredictionFeed(
            received_at=now,
            feed_timestamp=now,
            stale=False,
            predictions=(
                TrainPrediction(
                    location_code="A01",
                    group="2",
                    route_id="RED",
                    cars=8,
                    destination="Shady Grv",
                    status="BRD",
                ),
            ),
        )
    )
    client = TestClient(api.create_app(store, static_dir=directory))

    body = client.get("/api/stations/STN_A01/board").json()

    assert body["name"] == "Metro Center"
    assert [board["track"] for board in body["boards"]] == ["1", "2"]
    assert body["boards"][0]["trains"] == []
    assert body["boards"][1]["trains"][0]["status"] == "BRD"
    assert body["status"]["stale"] is False
    assert client.get("/api/stations/STN_NOPE/board").status_code == 404


def test_train_next_stops_endpoint(tmp_path: Path) -> None:
    directory, _, _ = write_static_layers(tmp_path)
    now = datetime.now(UTC)
    store = LiveSnapshotStore()
    store.update_vehicles(make_vehicle_feed(now))
    store.update_trip_updates(
        TripUpdateFeed(
            received_at=now,
            feed_timestamp=now,
            stale=False,
            trips=(
                TripUpdate(
                    trip_id="trip-1",
                    stops=(
                        StopTimeEstimate(stop_id="PF_A01_1", time=now),
                        StopTimeEstimate(stop_id="PF_A02_C", time=now + timedelta(minutes=3)),
                    ),
                ),
            ),
        )
    )
    client = TestClient(api.create_app(store, static_dir=directory))

    body = client.get("/api/trains/100/next").json()

    assert body["destination"] == "Farragut North"
    # The test vehicle is STOPPED_AT PF_A01_1.
    assert [(stop["name"], stop["status"]) for stop in body["stops"]] == [
        ("Metro Center", "BRD"),
        ("Farragut North", None),
    ]
    assert body["stops"][1]["minutes"] in (2, 3)
    assert client.get("/api/trains/nope/next").status_code == 404
