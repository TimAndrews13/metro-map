"""Static station/line layers held in memory, and their background refresh.

The API serves layers from a :class:`StaticLayers` holder rather than from
disk, so :class:`StaticRefresher` can swap in a newly published feed while the
server is running. A failed refresh keeps the previous layers and records the
error in :class:`~metro_map.models.StaticStatus`.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from metro_map.config import STATIC_CHECK_INTERVAL_SECONDS, STATIC_DIR
from metro_map.models import StaticManifest, StaticStatus
from metro_map.wmata.static import (
    ARTIFACT_CORRIDORS,
    ARTIFACT_INDEX,
    ARTIFACT_LINES,
    ARTIFACT_STATIONS,
)
from metro_map.wmata.static_refresh import (
    RefreshResult,
    classify_feed,
    read_manifest,
    refresh_static,
    service_date,
)

logger = logging.getLogger(__name__)

MAX_ERROR_LENGTH = 500

RefreshFunction = Callable[..., RefreshResult]


class StaticLayerError(Exception):
    """The static layers on disk are missing or are not valid GeoJSON."""


@dataclass(frozen=True)
class StaticBundle:
    """One consistent set of static artifacts, swapped in as a unit."""

    stations: dict[str, Any]
    lines: dict[str, Any]
    corridors: dict[str, Any]
    index: dict[str, Any]
    manifest: StaticManifest | None


class StaticLayers:
    """Thread-safe holder for the static artifacts the API serves."""

    def __init__(self, bundle: StaticBundle, *, loaded_at: datetime | None = None) -> None:
        self._lock = threading.Lock()
        self._bundle = bundle
        self._loaded_at = loaded_at or datetime.now(UTC)
        self._last_checked_at: datetime | None = None
        self._last_check_error: str | None = None

    @classmethod
    def from_directory(cls, directory: Path) -> StaticLayers:
        return cls(load_layers(directory))

    def reload(self, directory: Path) -> None:
        """Load artifacts from ``directory`` and swap them in; keep the old ones on error."""
        bundle = load_layers(directory)
        with self._lock:
            self._bundle = bundle
            self._loaded_at = datetime.now(UTC)

    def record_check(self, *, error: str | None, at: datetime | None = None) -> None:
        with self._lock:
            self._last_checked_at = at or datetime.now(UTC)
            self._last_check_error = _clean_error(error) if error is not None else None

    def layers(self) -> StaticBundle:
        with self._lock:
            return self._bundle

    def status(self, *, now: datetime | None = None) -> StaticStatus:
        today = service_date(now)
        with self._lock:
            manifest = self._bundle.manifest
            return StaticStatus(
                state=classify_feed(
                    manifest.feed_end_date if manifest is not None else None,
                    today=today,
                ),
                service_date=today,
                feed_start_date=manifest.feed_start_date if manifest is not None else None,
                feed_end_date=manifest.feed_end_date if manifest is not None else None,
                archive_sha256=manifest.archive_sha256 if manifest is not None else None,
                downloaded_at=manifest.downloaded_at if manifest is not None else None,
                loaded_at=self._loaded_at,
                last_checked_at=self._last_checked_at,
                last_check_error=self._last_check_error,
            )


def try_refresh(
    api_key: str,
    *,
    output_dir: Path,
    archive_path: Path | None = None,
    timeout: float = 60.0,
    refresh: RefreshFunction = refresh_static,
) -> tuple[RefreshResult | None, str | None]:
    """Run one static refresh and log its outcome. Never raises.

    Returns ``(result, None)`` on success and ``(None, error)`` on failure.
    """
    try:
        result = refresh(
            api_key,
            archive_path=archive_path,
            output_dir=output_dir,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - a failed refresh must not stop the server
        error = _describe_error(exc)
        logger.warning("static feed refresh failed, keeping previous layers: %s", error)
        return None, error

    manifest = result.manifest
    window = f"{manifest.feed_start_date} to {manifest.feed_end_date}"
    if result.outcome == "updated":
        logger.info("static feed updated: %s", window)
    else:
        logger.info("static feed %s: %s", result.outcome.replace("_", " "), window)
    return result, None


def warn_if_expiring(status: StaticStatus) -> None:
    """Log a warning while the served static feed is expiring, expired, or undated."""
    if status.state == "valid":
        return
    if status.state == "unknown":
        logger.warning("static feed has no end date; cannot tell whether it is current")
        return
    logger.warning(
        "static feed %s: it ends %s (service date %s)",
        "is EXPIRED" if status.state == "expired" else "is expiring",
        status.feed_end_date,
        status.service_date,
    )


class StaticRefresher:
    """Periodically check WMATA for a new static feed and swap it in."""

    def __init__(
        self,
        layers: StaticLayers,
        *,
        api_key: str,
        output_dir: Path | None = None,
        archive_path: Path | None = None,
        timeout: float = 60.0,
        refresh: RefreshFunction = refresh_static,
    ) -> None:
        self._layers = layers
        self._api_key = api_key
        self._output_dir = Path(output_dir) if output_dir is not None else STATIC_DIR
        self._archive_path = archive_path
        self._timeout = timeout
        self._refresh = refresh

    def refresh_once(self) -> RefreshResult | None:
        result, error = try_refresh(
            self._api_key,
            output_dir=self._output_dir,
            archive_path=self._archive_path,
            timeout=self._timeout,
            refresh=self._refresh,
        )
        if result is not None and result.outcome == "updated":
            try:
                self._layers.reload(self._output_dir)
            except StaticLayerError as exc:
                error = f"new static layers could not be loaded: {exc}"
                logger.warning("%s; keeping previous layers", error)
                result = None
        self._layers.record_check(error=error)
        warn_if_expiring(self._layers.status())
        return result

    def run_forever(
        self,
        *,
        interval: float = STATIC_CHECK_INTERVAL_SECONDS,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Refresh every ``interval`` seconds until ``stop_event`` is set.

        The first check happens after one interval; the server refreshes once
        at startup before this loop begins.
        """
        if interval <= 0:
            raise ValueError("static check interval must be positive")
        stop = stop_event if stop_event is not None else threading.Event()
        while not stop.wait(interval):
            self.refresh_once()


def load_layers(directory: Path) -> StaticBundle:
    """Read every served static artifact and the manifest from ``directory``."""
    return StaticBundle(
        stations=_load_layer(directory / ARTIFACT_STATIONS, "stations"),
        lines=_load_layer(directory / ARTIFACT_LINES, "lines"),
        corridors=_load_layer(directory / ARTIFACT_CORRIDORS, "corridors"),
        index=_load_index(directory / ARTIFACT_INDEX),
        manifest=read_manifest(directory),
    )


def _load_index(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise StaticLayerError(f"index not found: {path}; run refresh-static first") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise StaticLayerError(f"cannot read index {path}: {exc}") from exc
    if not isinstance(payload, dict) or not all(
        isinstance(payload.get(key), dict) for key in ("routes", "stations", "platforms")
    ):
        raise StaticLayerError(f"index {path} lacks routes, stations, or platforms")
    return payload


def _load_layer(path: Path, name: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise StaticLayerError(f"{name} layer not found: {path}; run refresh-static first") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise StaticLayerError(f"cannot read {name} layer {path}: {exc}") from exc

    if (
        not isinstance(payload, dict)
        or payload.get("type") != "FeatureCollection"
        or not isinstance(payload.get("features"), list)
    ):
        raise StaticLayerError(f"{name} layer {path} is not a GeoJSON FeatureCollection")
    return payload


def _clean_error(error: str) -> str:
    text = error.strip()
    return text[:MAX_ERROR_LENGTH] if text else "unknown error"


def _describe_error(exc: BaseException) -> str:
    message = str(exc).strip()
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


__all__ = [
    "StaticBundle",
    "StaticLayerError",
    "StaticLayers",
    "StaticRefresher",
    "load_layers",
    "try_refresh",
    "warn_if_expiring",
]
