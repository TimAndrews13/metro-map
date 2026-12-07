"""Regression tests for the GTFS zip/CSV readers."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from metro_map.wmata.gtfs import (
    GtfsArchive,
    GtfsArchiveError,
    GtfsMissingTableError,
    GtfsSchemaError,
)

STOPS_CSV = (
    "stop_id,stop_name,stop_lat,stop_lon\n"
    "STN_A01,Metro Center,38.898,-77.028\n"
    "STN_B01,Gallery Place,38.898,-77.022\n"
)


def make_archive(
    tmp_path: Path,
    files: dict[str, str],
) -> Path:
    path = tmp_path / "gtfs.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return path


def test_reads_table_and_strips_whitespace(tmp_path: Path) -> None:
    path = make_archive(
        tmp_path,
        {"stops.txt": " stop_id , stop_name \n STN_A01 , Metro Center \n"},
    )
    with GtfsArchive(path) as archive:
        rows = archive.read_table("stops.txt")
    assert rows == [{"stop_id": "STN_A01", "stop_name": "Metro Center"}]


def test_handles_utf8_bom(tmp_path: Path) -> None:
    path = make_archive(
        tmp_path,
        {"stops.txt": "\ufeffstop_id,stop_name\nSTN_A01,Metro Center\n"},
    )
    with GtfsArchive(path) as archive:
        assert archive.columns("stops.txt") == ("stop_id", "stop_name")
        assert archive.read_table("stops.txt") == [
            {"stop_id": "STN_A01", "stop_name": "Metro Center"}
        ]


def test_handles_crlf_and_quoted_commas(tmp_path: Path) -> None:
    path = make_archive(
        tmp_path,
        {"stops.txt": 'stop_id,stop_name\r\nSTN_A01,"Metro Center, DC"\r\n'},
    )
    with GtfsArchive(path) as archive:
        assert archive.read_table("stops.txt") == [
            {"stop_id": "STN_A01", "stop_name": "Metro Center, DC"}
        ]


def test_iter_table_and_count_rows(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"stops.txt": STOPS_CSV})
    with GtfsArchive(path) as archive:
        assert [row["stop_id"] for row in archive.iter_table("stops.txt")] == [
            "STN_A01",
            "STN_B01",
        ]
        assert archive.count_rows("stops.txt") == 2


def test_missing_fields_become_empty_strings(tmp_path: Path) -> None:
    path = make_archive(
        tmp_path,
        {"stops.txt": "stop_id,stop_name,stop_lat\nSTN_A01,Metro Center\n"},
    )
    with GtfsArchive(path) as archive:
        assert archive.read_table("stops.txt") == [
            {"stop_id": "STN_A01", "stop_name": "Metro Center", "stop_lat": ""}
        ]


def test_names_and_member_size(tmp_path: Path) -> None:
    path = make_archive(
        tmp_path,
        {"stops.txt": STOPS_CSV, "routes.txt": "route_id\nRED\n"},
    )
    with GtfsArchive(path) as archive:
        assert archive.names == ("routes.txt", "stops.txt")
        assert archive.has_table("stops.txt")
        assert not archive.has_table("shapes.txt")
        assert archive.member_size("stops.txt") == len(STOPS_CSV)


def test_validate_required_tables(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"stops.txt": STOPS_CSV})
    with GtfsArchive(path) as archive:
        archive.validate(["stops.txt"])
        with pytest.raises(GtfsMissingTableError):
            archive.validate(["stops.txt", "routes.txt"])


def test_required_columns(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"stops.txt": STOPS_CSV})
    with GtfsArchive(path) as archive:
        archive.read_table("stops.txt", required_columns=["stop_id", "stop_lat"])
        with pytest.raises(GtfsSchemaError):
            archive.read_table("stops.txt", required_columns=["route_id"])


def test_duplicate_columns_are_rejected(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"stops.txt": "stop_id,stop_id\nA,B\n"})
    with GtfsArchive(path) as archive, pytest.raises(GtfsSchemaError):
        archive.columns("stops.txt")


def test_extra_fields_are_rejected(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"stops.txt": "stop_id,stop_name\nA,B,EXTRA\n"})
    with GtfsArchive(path) as archive, pytest.raises(GtfsSchemaError):
        archive.read_table("stops.txt")


def test_empty_file_is_rejected(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"stops.txt": ""})
    with GtfsArchive(path) as archive, pytest.raises(GtfsSchemaError):
        archive.columns("stops.txt")


def test_empty_column_name_is_rejected(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"stops.txt": "stop_id,,stop_name\nA,B,C\n"})
    with GtfsArchive(path) as archive, pytest.raises(GtfsSchemaError):
        archive.columns("stops.txt")


def test_missing_table_raises(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"stops.txt": STOPS_CSV})
    with GtfsArchive(path) as archive:
        with pytest.raises(GtfsMissingTableError):
            archive.read_table("routes.txt")
        with pytest.raises(GtfsMissingTableError):
            archive.member_size("routes.txt")


def test_non_zip_file_raises(tmp_path: Path) -> None:
    path = tmp_path / "not-a-zip.zip"
    path.write_text("this is not a zip file")
    with pytest.raises(GtfsArchiveError):
        GtfsArchive(path)


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(GtfsArchiveError):
        GtfsArchive(tmp_path / "does-not-exist.zip")


def test_closed_archive_raises(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"stops.txt": STOPS_CSV})
    archive = GtfsArchive(path)
    archive.close()
    with pytest.raises(GtfsArchiveError):
        archive.read_table("stops.txt")


def test_context_manager_closes_archive(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"stops.txt": STOPS_CSV})
    with GtfsArchive(path) as archive:
        assert archive.has_table("stops.txt")
    with pytest.raises(GtfsArchiveError):
        archive.read_table("stops.txt")
