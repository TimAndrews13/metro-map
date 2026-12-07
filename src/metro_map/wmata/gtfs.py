"""Readers for the WMATA rail GTFS zip archive.

The archive is a standard GTFS feed: a zip of UTF-8 CSV files. This module
handles the mechanics only (open, validate headers, stream rows); WMATA-specific
normalization lives in :mod:`metro_map.wmata.static`.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from types import TracebackType

GtfsRow = dict[str, str]

DEFAULT_ENCODING = "utf-8-sig"


class GtfsError(Exception):
    """Base class for GTFS reader failures."""


class GtfsArchiveError(GtfsError):
    """The archive could not be opened, or is already closed."""


class GtfsMissingTableError(GtfsError):
    """A required CSV table is not present in the archive."""


class GtfsSchemaError(GtfsError):
    """A table's header or a row does not match the expected shape."""


class GtfsArchive:
    """A read-only GTFS zip archive.

    Use :meth:`read_table` for small tables and :meth:`iter_table` for large
    ones such as ``stop_times.txt``. Both strip whitespace from column names and
    values and turn missing fields into empty strings.
    """

    def __init__(self, path: str | Path, *, encoding: str = DEFAULT_ENCODING) -> None:
        self.path = Path(path)
        self.encoding = encoding
        self._closed = False
        try:
            self._zip = zipfile.ZipFile(self.path)
        except (OSError, zipfile.BadZipFile) as exc:
            raise GtfsArchiveError(f"cannot open GTFS archive {self.path}: {exc}") from exc
        self._names: frozenset[str] = frozenset(
            name for name in self._zip.namelist() if not name.endswith("/")
        )

    def __enter__(self) -> GtfsArchive:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._zip.close()
            self._closed = True

    @property
    def names(self) -> tuple[str, ...]:
        """Member file names, sorted."""
        return tuple(sorted(self._names))

    def has_table(self, name: str) -> bool:
        return name in self._names

    def member_size(self, name: str) -> int:
        """Uncompressed size of a member in bytes."""
        self._ensure_open()
        self._require_member(name)
        return self._zip.getinfo(name).file_size

    def validate(self, required: Iterable[str]) -> None:
        """Raise if any required table is missing from the archive."""
        self._ensure_open()
        missing = sorted(set(required) - self._names)
        if missing:
            raise GtfsMissingTableError(
                f"{self.path} is missing required tables: {', '.join(missing)}"
            )

    def columns(self, name: str) -> tuple[str, ...]:
        """Return a table's cleaned header without reading its rows."""
        self._ensure_open()
        self._require_member(name)
        with io.TextIOWrapper(self._zip.open(name), encoding=self.encoding, newline="") as text:
            reader = csv.reader(text)
            try:
                header = next(reader)
            except StopIteration as exc:
                raise GtfsSchemaError(f"{name} is empty") from exc
        return self._validated_header(name, header)

    def read_table(
        self,
        name: str,
        *,
        required_columns: Sequence[str] | None = None,
    ) -> list[GtfsRow]:
        """Read an entire table into memory. Prefer :meth:`iter_table` for large files."""
        return list(self.iter_table(name, required_columns=required_columns))

    def iter_table(
        self,
        name: str,
        *,
        required_columns: Sequence[str] | None = None,
    ) -> Iterator[GtfsRow]:
        """Stream a table row by row."""
        self._ensure_open()
        self._require_member(name)
        with io.TextIOWrapper(self._zip.open(name), encoding=self.encoding, newline="") as text:
            reader = csv.DictReader(text)
            header = self._validated_header(name, reader.fieldnames)
            reader.fieldnames = list(header)

            if required_columns:
                missing = [column for column in required_columns if column not in header]
                if missing:
                    raise GtfsSchemaError(
                        f"{name} is missing required columns: {', '.join(missing)}"
                    )

            for row in reader:
                if len(row) != len(header):
                    raise GtfsSchemaError(f"{name} has a row with more fields than the header")
                yield {key: (value or "").strip() for key, value in row.items()}

    def count_rows(self, name: str) -> int:
        return sum(1 for _ in self.iter_table(name))

    def _ensure_open(self) -> None:
        if self._closed:
            raise GtfsArchiveError(f"GTFS archive {self.path} is closed")

    def _require_member(self, name: str) -> None:
        if name not in self._names:
            raise GtfsMissingTableError(f"{name} is not present in {self.path}")

    @staticmethod
    def _validated_header(name: str, header: Sequence[str] | None) -> tuple[str, ...]:
        if header is None:
            raise GtfsSchemaError(f"{name} has no header row")
        cleaned = tuple(column.strip() for column in header)
        if not cleaned:
            raise GtfsSchemaError(f"{name} has an empty header row")
        if any(not column for column in cleaned):
            raise GtfsSchemaError(f"{name} has an empty column name")
        if len(set(cleaned)) != len(cleaned):
            raise GtfsSchemaError(f"{name} has duplicate columns")
        return cleaned


__all__ = [
    "DEFAULT_ENCODING",
    "GtfsArchive",
    "GtfsArchiveError",
    "GtfsError",
    "GtfsMissingTableError",
    "GtfsRow",
    "GtfsSchemaError",
]
