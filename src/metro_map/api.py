"""FastAPI app and server entry point for the local live snapshot."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI

from metro_map.config import STATIC_CHECK_INTERVAL_SECONDS, STATIC_DIR, get_api_key
from metro_map.live import LivePoller, LiveSnapshotStore
from metro_map.static_layers import (
    StaticLayerError,
    StaticLayers,
    StaticRefresher,
    try_refresh,
    warn_if_expiring,
)
from metro_map.wmata.client import WmataClient


class LiveConfigError(Exception):
    """The live server is missing configuration or static artifacts."""


def create_app(
    store: LiveSnapshotStore,
    *,
    static_dir: Path | None = None,
    layers: StaticLayers | None = None,
) -> FastAPI:
    """Build the API app around a snapshot store and the static layers.

    Pass ``layers`` to share a holder that a :class:`StaticRefresher` updates;
    otherwise the layers are loaded once from ``static_dir``.
    """
    if layers is None:
        directory = Path(static_dir) if static_dir is not None else STATIC_DIR
        layers = _load_static_layers(directory)
    static_layers = layers

    app = FastAPI(
        title="metro-map",
        version="0.1.0",
        description="Local snapshot of WMATA rail vehicles, alerts, and static layers.",
    )

    @app.get("/api/live")
    def live() -> dict[str, Any]:
        payload = store.snapshot().model_dump(mode="json")
        stations, lines = static_layers.layers()
        payload["stations"] = stations
        payload["lines"] = lines
        payload["static_status"] = static_layers.status().model_dump(mode="json")
        return payload

    return app


def run_live_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    static_dir: Path | None = None,
    vehicle_interval: float = 15.0,
    alert_interval: float = 60.0,
    static_check_interval: float = STATIC_CHECK_INTERVAL_SECONDS,
    timeout: float = 20.0,
    static_timeout: float = 60.0,
) -> int:
    """Refresh the static feed, poll WMATA in background threads, and serve the API."""
    if vehicle_interval <= 0 or alert_interval <= 0 or static_check_interval <= 0:
        raise LiveConfigError("poll intervals must be positive")

    api_key = get_api_key()
    if api_key is None:
        raise LiveConfigError("WMATA_API_KEY is not set; add it to .env")

    directory = Path(static_dir) if static_dir is not None else STATIC_DIR

    # Refresh once before serving. If WMATA is unreachable, fall back to the
    # layers already on disk; only a missing build stops the server.
    _, startup_error = try_refresh(api_key, output_dir=directory, timeout=static_timeout)
    layers = _load_static_layers(directory)
    layers.record_check(error=startup_error)
    warn_if_expiring(layers.status())

    store = LiveSnapshotStore()
    app = create_app(store, layers=layers)
    stop_event = threading.Event()
    refresher = StaticRefresher(
        layers,
        api_key=api_key,
        output_dir=directory,
        timeout=static_timeout,
    )

    with WmataClient(api_key, timeout=timeout) as client:
        poller = LivePoller(client, store)
        threads = [
            threading.Thread(
                target=poller.run_forever,
                kwargs={
                    "vehicle_interval": vehicle_interval,
                    "alert_interval": alert_interval,
                    "stop_event": stop_event,
                },
                name="wmata-poller",
                daemon=True,
            ),
            threading.Thread(
                target=refresher.run_forever,
                kwargs={"interval": static_check_interval, "stop_event": stop_event},
                name="static-refresher",
                daemon=True,
            ),
        ]
        for thread in threads:
            thread.start()
        try:
            uvicorn.run(app, host=host, port=port)
        finally:
            stop_event.set()
            for thread in threads:
                thread.join(timeout=timeout + 5.0)

    return 0


def _load_static_layers(directory: Path) -> StaticLayers:
    try:
        return StaticLayers.from_directory(directory)
    except StaticLayerError as exc:
        raise LiveConfigError(str(exc)) from exc


__all__ = [
    "LiveConfigError",
    "create_app",
    "run_live_server",
]
