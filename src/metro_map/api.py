"""FastAPI app and server entry point for the local live snapshot."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI

from metro_map.config import STATIC_DIR, get_api_key
from metro_map.live import LivePoller, LiveSnapshotStore
from metro_map.wmata.client import WmataClient
from metro_map.wmata.static import ARTIFACT_LINES, ARTIFACT_STATIONS


class LiveConfigError(Exception):
    """The live server is missing configuration or static artifacts."""


def create_app(
    store: LiveSnapshotStore,
    *,
    static_dir: Path | None = None,
) -> FastAPI:
    """Build the API app around a snapshot store and fixed static layers."""
    directory = Path(static_dir) if static_dir is not None else STATIC_DIR
    stations = _load_layer(directory / ARTIFACT_STATIONS, "stations")
    lines = _load_layer(directory / ARTIFACT_LINES, "lines")

    app = FastAPI(
        title="metro-map",
        version="0.1.0",
        description="Local snapshot of WMATA rail vehicles, alerts, and static layers.",
    )

    @app.get("/api/live")
    def live() -> dict[str, Any]:
        payload = store.snapshot().model_dump(mode="json")
        payload["stations"] = stations
        payload["lines"] = lines
        return payload

    return app


def run_live_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    static_dir: Path | None = None,
    vehicle_interval: float = 15.0,
    alert_interval: float = 60.0,
    timeout: float = 20.0,
) -> int:
    """Poll WMATA in a background thread and serve the local API."""
    if vehicle_interval <= 0 or alert_interval <= 0:
        raise LiveConfigError("poll intervals must be positive")

    api_key = get_api_key()
    if api_key is None:
        raise LiveConfigError("WMATA_API_KEY is not set; add it to .env")

    store = LiveSnapshotStore()
    app = create_app(store, static_dir=static_dir)
    stop_event = threading.Event()

    with WmataClient(api_key, timeout=timeout) as client:
        poller = LivePoller(client, store)
        poller_thread = threading.Thread(
            target=poller.run_forever,
            kwargs={
                "vehicle_interval": vehicle_interval,
                "alert_interval": alert_interval,
                "stop_event": stop_event,
            },
            name="wmata-poller",
            daemon=True,
        )
        poller_thread.start()
        try:
            uvicorn.run(app, host=host, port=port)
        finally:
            stop_event.set()
            poller_thread.join(timeout=timeout + 5.0)

    return 0


def _load_layer(path: Path, name: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise LiveConfigError(f"{name} layer not found: {path}; run build-static first") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise LiveConfigError(f"cannot read {name} layer {path}: {exc}") from exc

    if (
        not isinstance(payload, dict)
        or payload.get("type") != "FeatureCollection"
        or not isinstance(payload.get("features"), list)
    ):
        raise LiveConfigError(f"{name} layer {path} is not a GeoJSON FeatureCollection")
    return payload


__all__ = [
    "LiveConfigError",
    "create_app",
    "run_live_server",
]
