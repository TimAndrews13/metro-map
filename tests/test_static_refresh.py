"""Tests for static feed freshness and the last-good static refresh."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
import respx

from metro_map.cli import build_parser
from metro_map.config import RAIL_STATIC_URL
from metro_map.wmata.static import StaticDataError, StaticFetchError
from metro_map.wmata.static_refresh import (
    classify_feed,
    read_manifest,
    refresh_static,
    service_date,
    validators_path,
)
from test_static import complete_feed

ETAG = '"0x8DF4FD2A6F52FD0"'
LAST_MODIFIED = "Tue, 01 Dec 2026 17:43:47 GMT"


def feed_bytes(tmp_path: Path, name: str, *, station_lat: float = 38.898) -> bytes:
    """Bytes of a complete, strict-valid rail feed built under ``tmp_path/name``."""
    directory = tmp_path / name
    directory.mkdir()
    return complete_feed(directory, station_lat=station_lat).read_bytes()


def ok(content: bytes, etag: str = ETAG) -> httpx.Response:
    return httpx.Response(
        200, content=content, headers={"ETag": etag, "Last-Modified": LAST_MODIFIED}
    )


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setenv("WMATA_API_KEY", "test-key")
    data = tmp_path / "data"
    return data / "rail-gtfs-static.zip", data / "static"


# --- freshness ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (date(2026, 12, 8), "valid"),  # 3 days left
        (date(2026, 12, 9), "expiring"),  # 2 days left
        (date(2026, 12, 11), "expiring"),  # last service day
        (date(2026, 12, 12), "expired"),
    ],
)
def test_classify_feed_by_days_left(today: date, expected: str) -> None:
    assert classify_feed(date(2026, 12, 11), today=today) == expected


def test_classify_feed_without_end_date_is_unknown() -> None:
    assert classify_feed(None, today=date(2026, 12, 8)) == "unknown"


def test_service_date_uses_new_york_not_utc() -> None:
    # 03:00 UTC on Dec 12 is still 22:00 on Dec 11 in Washington.
    assert service_date(datetime(2026, 12, 12, 3, 0, tzinfo=UTC)) == date(2026, 12, 11)
    assert service_date(datetime(2026, 12, 12, 5, 30, tzinfo=UTC)) == date(2026, 12, 12)


# --- refresh -----------------------------------------------------------------


@respx.mock
def test_first_refresh_downloads_builds_and_saves_validators(
    tmp_path: Path, paths: tuple[Path, Path]
) -> None:
    archive, output = paths
    route = respx.get(RAIL_STATIC_URL).mock(return_value=ok(feed_bytes(tmp_path, "v1")))

    result = refresh_static(archive_path=archive, output_dir=output)

    assert result.outcome == "updated"
    assert result.manifest.feed_end_date == date(2026, 12, 11)
    assert "If-None-Match" not in route.calls.last.request.headers
    assert archive.exists()
    assert (output / "rail-stations.geojson").exists()
    meta = json.loads(validators_path(archive).read_text())
    assert meta["etag"] == ETAG
    assert meta["last_modified"] == LAST_MODIFIED
    assert not archive.with_name(f"{archive.name}.part").exists()


@respx.mock
def test_not_modified_sends_validators_and_changes_nothing(
    tmp_path: Path, paths: tuple[Path, Path]
) -> None:
    archive, output = paths
    route = respx.get(RAIL_STATIC_URL).mock(return_value=ok(feed_bytes(tmp_path, "v1")))
    refresh_static(archive_path=archive, output_dir=output)
    before = (archive.read_bytes(), (output / "static-manifest.json").read_text())

    route.mock(return_value=httpx.Response(304))
    result = refresh_static(archive_path=archive, output_dir=output)

    assert result.outcome == "not_modified"
    request = route.calls.last.request
    assert request.headers["If-None-Match"] == ETAG
    assert request.headers["If-Modified-Since"] == LAST_MODIFIED
    assert (archive.read_bytes(), (output / "static-manifest.json").read_text()) == before


@respx.mock
def test_identical_download_is_reported_unchanged(tmp_path: Path, paths: tuple[Path, Path]) -> None:
    archive, output = paths
    content = feed_bytes(tmp_path, "v1")
    respx.get(RAIL_STATIC_URL).mock(return_value=ok(content))
    refresh_static(archive_path=archive, output_dir=output)

    result = refresh_static(archive_path=archive, output_dir=output, force=True)

    assert result.outcome == "unchanged"


@respx.mock
def test_new_feed_replaces_archive_and_layers(tmp_path: Path, paths: tuple[Path, Path]) -> None:
    archive, output = paths
    route = respx.get(RAIL_STATIC_URL).mock(return_value=ok(feed_bytes(tmp_path, "v1")))
    first = refresh_static(archive_path=archive, output_dir=output)

    newer = feed_bytes(tmp_path, "v2", station_lat=38.899)
    route.mock(return_value=ok(newer, etag='"v2"'))
    second = refresh_static(archive_path=archive, output_dir=output)

    assert second.outcome == "updated"
    assert second.manifest.archive_sha256 != first.manifest.archive_sha256
    assert archive.read_bytes() == newer
    on_disk = read_manifest(output)
    assert on_disk is not None
    assert on_disk.archive_sha256 == second.manifest.archive_sha256
    assert json.loads(validators_path(archive).read_text())["etag"] == '"v2"'
    assert sorted(path.name for path in output.parent.iterdir()) == [
        "rail-gtfs-static.meta.json",
        "rail-gtfs-static.zip",
        "static",
    ]


@pytest.mark.parametrize(
    ("bad_content", "message"),
    [
        (b"this is not a zip file", "invalid"),
        (None, "routes.txt is missing routes"),  # valid zip that fails strict checks
    ],
)
@respx.mock
def test_bad_new_feed_keeps_previous_archive_and_layers(
    tmp_path: Path,
    paths: tuple[Path, Path],
    bad_content: bytes | None,
    message: str,
) -> None:
    archive, output = paths
    route = respx.get(RAIL_STATIC_URL).mock(return_value=ok(feed_bytes(tmp_path, "v1")))
    refresh_static(archive_path=archive, output_dir=output)
    before = {path.name: path.read_bytes() for path in output.iterdir()}
    archive_before = archive.read_bytes()

    if bad_content is None:
        from test_static import default_feed  # RED only: fails strict build

        bad_dir = tmp_path / "bad"
        bad_dir.mkdir()
        bad_content = default_feed(bad_dir).read_bytes()
    route.mock(return_value=ok(bad_content, etag='"bad"'))

    with pytest.raises(StaticDataError, match=message):
        refresh_static(archive_path=archive, output_dir=output)

    assert archive.read_bytes() == archive_before
    assert {path.name: path.read_bytes() for path in output.iterdir()} == before
    assert json.loads(validators_path(archive).read_text())["etag"] == ETAG
    assert sorted(path.name for path in output.parent.iterdir()) == [
        "rail-gtfs-static.meta.json",
        "rail-gtfs-static.zip",
        "static",
    ]


@respx.mock
def test_http_error_keeps_previous_feed(tmp_path: Path, paths: tuple[Path, Path]) -> None:
    archive, output = paths
    route = respx.get(RAIL_STATIC_URL).mock(return_value=ok(feed_bytes(tmp_path, "v1")))
    refresh_static(archive_path=archive, output_dir=output)
    archive_before = archive.read_bytes()

    route.mock(return_value=httpx.Response(503))
    with pytest.raises(StaticFetchError, match="HTTP 503"):
        refresh_static(archive_path=archive, output_dir=output)

    assert archive.read_bytes() == archive_before
    assert read_manifest(output) is not None


@respx.mock
def test_force_skips_conditional_headers(tmp_path: Path, paths: tuple[Path, Path]) -> None:
    archive, output = paths
    route = respx.get(RAIL_STATIC_URL).mock(return_value=ok(feed_bytes(tmp_path, "v1")))
    refresh_static(archive_path=archive, output_dir=output)

    refresh_static(archive_path=archive, output_dir=output, force=True)

    assert "If-None-Match" not in route.calls.last.request.headers


@respx.mock
def test_missing_build_downloads_unconditionally(tmp_path: Path, paths: tuple[Path, Path]) -> None:
    archive, output = paths
    route = respx.get(RAIL_STATIC_URL).mock(return_value=ok(feed_bytes(tmp_path, "v1")))
    refresh_static(archive_path=archive, output_dir=output)
    (output / "static-manifest.json").unlink()

    result = refresh_static(archive_path=archive, output_dir=output)

    assert result.outcome == "updated"
    assert "If-None-Match" not in route.calls.last.request.headers


def test_refresh_requires_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WMATA_API_KEY", raising=False)
    with pytest.raises(StaticFetchError, match="WMATA_API_KEY"):
        refresh_static(archive_path=tmp_path / "a.zip", output_dir=tmp_path / "static")


def test_cli_registers_refresh_static_and_check_interval() -> None:
    parser = build_parser()

    refresh = parser.parse_args(["refresh-static", "--force"])
    assert refresh.command == "refresh-static"
    assert refresh.force is True

    run = parser.parse_args(["run", "--static-check-interval", "600"])
    assert run.static_check_interval == 600.0
    assert parser.parse_args(["run"]).static_check_interval == 6 * 60 * 60


@respx.mock
def test_build_from_older_code_is_rebuilt_even_if_feed_is_unchanged(
    tmp_path: Path, paths: tuple[Path, Path]
) -> None:
    archive, output = paths
    route = respx.get(RAIL_STATIC_URL).mock(return_value=ok(feed_bytes(tmp_path, "v1")))
    refresh_static(archive_path=archive, output_dir=output)
    # Simulate a build made before corridors existed.
    (output / "rail-corridors.geojson").unlink()
    manifest_path = output / "static-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["artifacts"] = ["rail-stations.geojson", "rail-lines.geojson", "rail-index.json"]
    manifest_path.write_text(json.dumps(manifest))

    result = refresh_static(archive_path=archive, output_dir=output)

    assert result.outcome == "updated"  # same archive bytes, but rebuilt
    assert "If-None-Match" not in route.calls.last.request.headers
    assert (output / "rail-corridors.geojson").exists()
