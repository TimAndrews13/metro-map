"""Keep the static rail GTFS archive and its artifacts current.

WMATA publishes short-lived static feeds (about ten days per ``feed_info.txt``)
and answers conditional requests with ``304 Not Modified``, so checking for a
new feed is cheap. :func:`refresh_static` follows the same last-good rule as
the live snapshot:

1. Ask WMATA for the archive, conditionally when a built feed already exists.
2. Download a new archive to ``<archive>.part``.
3. Build it in strict mode into a staging directory next to the output.
4. Only when the build succeeds, swap the staging directory in and replace the
   archive. Any failure leaves the previous archive and artifacts untouched.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from metro_map.config import (
    RAIL_STATIC_PATH,
    SERVICE_TIMEZONE,
    STATIC_DIR,
    STATIC_EXPIRING_WITHIN_DAYS,
    get_api_key,
)
from metro_map.models import StaticManifest, StaticState
from metro_map.wmata.gtfs import GtfsError
from metro_map.wmata.static import (
    ARTIFACT_MANIFEST,
    ARTIFACTS,
    CacheValidators,
    StaticDataError,
    StaticFetchError,
    build_static,
    download_archive,
)

logger = logging.getLogger(__name__)

RefreshOutcome = Literal["not_modified", "unchanged", "updated"]


@dataclass(frozen=True)
class RefreshResult:
    """What :func:`refresh_static` did, and the manifest now in place.

    ``not_modified``: WMATA answered 304; nothing was downloaded.
    ``unchanged``: a download matched the current archive byte for byte.
    ``updated``: a new archive was built and promoted.
    """

    outcome: RefreshOutcome
    manifest: StaticManifest


def service_date(now: datetime | None = None) -> date:
    """Return today's date in the GTFS service time zone."""
    moment = now if now is not None else datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(ZoneInfo(SERVICE_TIMEZONE)).date()


def classify_feed(
    feed_end_date: date | None,
    *,
    today: date,
    expiring_within_days: int = STATIC_EXPIRING_WITHIN_DAYS,
) -> StaticState:
    """Classify a static feed by how many service days it has left."""
    if feed_end_date is None:
        return "unknown"
    days_left = (feed_end_date - today).days
    if days_left < 0:
        return "expired"
    if days_left <= expiring_within_days:
        return "expiring"
    return "valid"


def read_manifest(output_dir: Path) -> StaticManifest | None:
    """Load the manifest of a built static dataset, or ``None`` if unusable."""
    path = output_dir / ARTIFACT_MANIFEST
    try:
        return StaticManifest.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValidationError) as exc:
        logger.warning("ignoring unreadable static manifest %s: %s", path, exc)
        return None


def validators_path(archive_path: Path) -> Path:
    """Where the cache validators for ``archive_path`` are stored."""
    return archive_path.with_name(f"{archive_path.stem}.meta.json")


def refresh_static(
    api_key: str | None = None,
    *,
    archive_path: Path | None = None,
    output_dir: Path | None = None,
    force: bool = False,
    timeout: float = 60.0,
) -> RefreshResult:
    """Fetch, build, and promote a new static feed if WMATA has one.

    Raises :class:`StaticFetchError` or :class:`StaticDataError` on failure, in
    which case the previous archive and artifacts are left as they were.
    """
    key = api_key or get_api_key()
    if not key:
        raise StaticFetchError("WMATA_API_KEY is not set; add it to .env")

    archive = Path(archive_path) if archive_path is not None else RAIL_STATIC_PATH
    output = Path(output_dir) if output_dir is not None else STATIC_DIR
    meta = validators_path(archive)
    current = read_manifest(output)
    # A build from an older version of this code may lack artifacts this
    # version serves (e.g. corridors); treat it as missing so it is rebuilt.
    complete = current is not None and _is_complete(current, output)

    # Only ask "has it changed?" when there is a complete build to fall back on.
    conditional = None if force or not complete or not archive.exists() else _read(meta)

    archive.parent.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    part = archive.with_name(f"{archive.name}.part")
    staging = output.with_name(f".{output.name}.staging")

    try:
        received = download_archive(key, part, validators=conditional, timeout=timeout)
        if received is None:
            if current is None:
                raise StaticFetchError("WMATA answered 304 but no static build exists")
            return RefreshResult(outcome="not_modified", manifest=current)

        _remove_tree(staging)
        try:
            dataset = build_static(part, output_dir=staging, strict=True)
        except GtfsError as exc:
            raise StaticDataError(f"downloaded GTFS archive is invalid: {exc}") from exc

        if (
            current is not None
            and complete
            and dataset.manifest.archive_sha256 == current.archive_sha256
        ):
            _write(meta, received)
            return RefreshResult(outcome="unchanged", manifest=current)

        _swap_directory(staging, output)
        os.replace(part, archive)
        _write(meta, received)
        return RefreshResult(outcome="updated", manifest=read_manifest(output) or dataset.manifest)
    except OSError as exc:
        raise StaticDataError(f"could not promote the new static feed: {exc}") from exc
    finally:
        part.unlink(missing_ok=True)
        _remove_tree(staging)


def _is_complete(manifest: StaticManifest, output: Path) -> bool:
    """Whether ``output`` holds every artifact the current code produces."""
    return tuple(manifest.artifacts) == ARTIFACTS and all(
        (output / name).is_file() for name in ARTIFACTS
    )


def _swap_directory(staging: Path, output: Path) -> None:
    """Replace ``output`` with ``staging``, restoring ``output`` on failure."""
    backup = output.with_name(f".{output.name}.previous")
    _remove_tree(backup)
    if output.exists():
        os.replace(output, backup)
    try:
        os.replace(staging, output)
    except OSError:
        if backup.exists():
            os.replace(backup, output)
        raise
    _remove_tree(backup)


def _remove_tree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _read(path: Path) -> CacheValidators | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    etag = payload.get("etag")
    last_modified = payload.get("last_modified")
    validators = CacheValidators(
        etag=etag if isinstance(etag, str) and etag else None,
        last_modified=last_modified if isinstance(last_modified, str) and last_modified else None,
    )
    if validators.etag is None and validators.last_modified is None:
        return None
    return validators


def _write(path: Path, validators: CacheValidators) -> None:
    payload = {
        "etag": validators.etag,
        "last_modified": validators.last_modified,
        "saved_at": datetime.now(UTC).isoformat(),
    }
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


__all__ = [
    "RefreshOutcome",
    "RefreshResult",
    "classify_feed",
    "read_manifest",
    "refresh_static",
    "service_date",
    "validators_path",
]
