"""FastAPI app and server entry point for the local live snapshot."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

from metro_map.arrivals import StationBoard, TrainArrivals, station_board, train_arrivals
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

# The map page: plain HTML/JS/CSS, no build step, shipped inside the package.
WEB_DIR = Path(__file__).resolve().parent / "web"


class _RevalidatedStaticFiles(StaticFiles):
    """Serve the page with ``Cache-Control: no-cache``.

    Without it, browsers may reuse a cached ``app.js`` without asking, so an
    edited page keeps running old code after a reload. ``no-cache`` makes the
    browser check the ETag on every load; unchanged files cost a 304.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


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
        """Live trains and alerts. Fetch the map layers once from /api/static."""
        payload = store.snapshot().model_dump(mode="json")
        payload["static_status"] = static_layers.status().model_dump(mode="json")
        return payload

    @app.get("/api/static")
    def static() -> dict[str, Any]:
        """Stations, lines, corridors, and lookup tables for the current feed.

        Clients re-fetch this when ``static_status.archive_sha256`` changes in
        /api/live.
        """
        bundle = static_layers.layers()
        return {
            "stations": bundle.stations,
            "lines": bundle.lines,
            "corridors": bundle.corridors,
            "routes": bundle.index["routes"],
            "platforms": bundle.index["platforms"],
            "static_status": static_layers.status().model_dump(mode="json"),
        }

    @app.get("/api/stations/{station_id}/board")
    def board(station_id: str) -> StationBoard:
        """The station's platform signs: next trains on each track."""
        station = static_layers.layers().index["stations"].get(station_id)
        if station is None:
            raise HTTPException(status_code=404, detail=f"unknown station {station_id}")
        feed, status = store.predictions()
        return station_board(station_id, station, feed, status)

    @app.get("/api/trains/{vehicle_id}/next")
    def next_stops(vehicle_id: str) -> TrainArrivals:
        """A train's destination and its next stops with predicted minutes."""
        now = datetime.now(UTC)
        vehicle = next(
            (v for v in store.snapshot(now=now).vehicles if v.vehicle_id == vehicle_id), None
        )
        if vehicle is None:
            raise HTTPException(status_code=404, detail=f"unknown train {vehicle_id}")
        feed, status = store.trip_updates(now=now)
        return train_arrivals(vehicle, feed, status, index=static_layers.layers().index, now=now)

    # API routes are registered first, so they take precedence over the page.
    app.mount("/", _RevalidatedStaticFiles(directory=WEB_DIR, html=True), name="web")
    return app


def run_live_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    static_dir: Path | None = None,
    vehicle_interval: float = 15.0,
    alert_interval: float = 60.0,
    prediction_interval: float = 20.0,
    trip_update_interval: float = 30.0,
    static_check_interval: float = STATIC_CHECK_INTERVAL_SECONDS,
    timeout: float = 20.0,
    static_timeout: float = 60.0,
) -> int:
    """Refresh the static feed, poll WMATA in background threads, and serve the API."""
    intervals = (
        vehicle_interval,
        alert_interval,
        prediction_interval,
        trip_update_interval,
        static_check_interval,
    )
    if any(interval <= 0 for interval in intervals):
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
                    "prediction_interval": prediction_interval,
                    "trip_update_interval": trip_update_interval,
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
