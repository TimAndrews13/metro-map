"""Pydantic models for the static WMATA rail dataset.

Two naming rules apply throughout:

* The canonical route key is the GTFS ``route_id`` (``RED``, ``BLUE``, ...).
  ``line_code`` is the legacy WMATA abbreviation (``RD``, ``BL``, ...).
* Coordinates are ``(lon, lat)`` in that order, matching GeoJSON.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
    model_validator,
)

RouteId = Literal["RED", "BLUE", "GREEN", "YELLOW", "ORANGE", "SILVER"]
LineCode = Literal["RD", "BL", "GR", "YL", "OR", "SV"]

ROUTE_TO_LINE: dict[RouteId, LineCode] = {
    "RED": "RD",
    "BLUE": "BL",
    "GREEN": "GR",
    "YELLOW": "YL",
    "ORANGE": "OR",
    "SILVER": "SV",
}
LINE_TO_ROUTE: dict[LineCode, RouteId] = {line: route for route, line in ROUTE_TO_LINE.items()}
ROUTE_ORDER: dict[RouteId, int] = {
    "RED": 0,
    "BLUE": 1,
    "GREEN": 2,
    "YELLOW": 3,
    "ORANGE": 4,
    "SILVER": 5,
}

Latitude = Annotated[float, Field(ge=-90.0, le=90.0)]
Longitude = Annotated[float, Field(ge=-180.0, le=180.0)]
HexColor = Annotated[str, Field(pattern=r"^#[0-9A-F]{6}$")]
StationCode = Annotated[str, Field(pattern=r"^[A-Z][0-9]{2}$")]
StationId = Annotated[str, Field(pattern=r"^STN_[A-Z0-9_]+$")]
PlatformId = Annotated[str, Field(pattern=r"^PF_[A-Z0-9_]+$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _FrozenModel(BaseModel):
    """Shared configuration: immutable, strict about unknown fields."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
    )


def _normalize_hex(value: object) -> str:
    """Return ``#RRGGBB`` for a six-digit hex color, with or without ``#``."""
    if not isinstance(value, str):
        raise ValueError("color must be a string")
    digits = value.strip().lstrip("#").upper()
    if len(digits) != 6 or any(char not in "0123456789ABCDEF" for char in digits):
        raise ValueError("color must be a six-digit hex value")
    return f"#{digits}"


def _default_route_map() -> dict[RouteId, LineCode]:
    return dict(ROUTE_TO_LINE)


class Station(_FrozenModel):
    """One physical Metrorail station.

    WMATA's GTFS feed already merges multi-platform stations, so
    ``station_id`` is the parent ``STN_*`` record (for example
    ``STN_A01_C01`` for Metro Center).
    """

    station_id: StationId
    name: str = Field(min_length=1)
    codes: tuple[StationCode, ...] = Field(min_length=1)
    lat: Latitude
    lon: Longitude
    route_ids: tuple[RouteId, ...] = Field(min_length=1)
    platform_ids: tuple[PlatformId, ...] = ()

    @field_validator("codes")
    @classmethod
    def _normalize_codes(cls, codes: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted(set(codes)))

    @field_validator("route_ids")
    @classmethod
    def _normalize_routes(cls, routes: tuple[RouteId, ...]) -> tuple[RouteId, ...]:
        return tuple(sorted(set(routes), key=ROUTE_ORDER.__getitem__))

    def to_geojson_feature(self) -> dict[str, Any]:
        return {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [self.lon, self.lat]},
            "properties": {
                "station_id": self.station_id,
                "name": self.name,
                "codes": list(self.codes),
                "route_ids": list(self.route_ids),
                "line_codes": [ROUTE_TO_LINE[route] for route in self.route_ids],
                "platform_ids": list(self.platform_ids),
            },
        }


class Platform(_FrozenModel):
    """One boarding platform (``PF_*``) inside a station."""

    platform_id: PlatformId
    station_id: StationId
    name: str = Field(min_length=1)
    lat: Latitude
    lon: Longitude
    code: StationCode | None = None
    track: str | None = None

    def to_index_entry(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "name": self.name,
            "code": self.code,
            "track": self.track,
        }


class Route(_FrozenModel):
    """A Metrorail line, keyed by the GTFS ``route_id``."""

    route_id: RouteId
    line_code: LineCode
    short_name: str = Field(min_length=1)
    long_name: str = Field(min_length=1)
    color: HexColor
    text_color: HexColor
    route_type: int = Field(default=1, ge=0)
    network_id: str | None = None

    @field_validator("color", "text_color", mode="before")
    @classmethod
    def _normalize_color(cls, value: object) -> str:
        return _normalize_hex(value)

    @model_validator(mode="after")
    def _check_line_code(self) -> Route:
        expected = ROUTE_TO_LINE[self.route_id]
        if self.line_code != expected:
            raise ValueError(
                f"route_id {self.route_id!r} must map to line_code {expected!r}, "
                f"got {self.line_code!r}"
            )
        return self


class Shape(_FrozenModel):
    """A canonical route polyline for one route and direction."""

    shape_id: str = Field(min_length=1)
    route_id: RouteId
    direction_id: Literal[0, 1]
    points: tuple[tuple[Longitude, Latitude], ...] = Field(min_length=2)
    headsign: str | None = None
    trip_count: int = Field(ge=0)

    @property
    def line_code(self) -> LineCode:
        return ROUTE_TO_LINE[self.route_id]

    @property
    def point_count(self) -> int:
        return len(self.points)

    def to_geojson_feature(self) -> dict[str, Any]:
        return {
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": [[lon, lat] for lon, lat in self.points],
            },
            "properties": {
                "shape_id": self.shape_id,
                "route_id": self.route_id,
                "line_code": self.line_code,
                "direction_id": self.direction_id,
                "headsign": self.headsign,
                "trip_count": self.trip_count,
                "point_count": self.point_count,
            },
        }


class StaticCounts(_FrozenModel):
    """Row counts recorded in the static manifest."""

    stations: int = Field(ge=0)
    platforms: int = Field(ge=0)
    routes: int = Field(ge=0)
    trips: int = Field(ge=0)
    shapes: int = Field(ge=0)
    shape_points: int = Field(ge=0)
    stop_times: int = Field(ge=0)


class StaticManifest(_FrozenModel):
    """Provenance and integrity record for a built static dataset."""

    source_url: HttpUrl
    archive_bytes: int = Field(ge=0)
    archive_sha256: Sha256
    downloaded_at: AwareDatetime
    feed_start_date: date | None = None
    feed_end_date: date | None = None
    counts: StaticCounts
    route_map: dict[RouteId, LineCode] = Field(default_factory=_default_route_map)
    artifacts: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _check_feed_dates(self) -> StaticManifest:
        if (
            self.feed_start_date is not None
            and self.feed_end_date is not None
            and self.feed_end_date < self.feed_start_date
        ):
            raise ValueError("feed_end_date must not be before feed_start_date")
        return self

    @model_validator(mode="after")
    def _check_route_map(self) -> StaticManifest:
        if self.route_map != ROUTE_TO_LINE:
            raise ValueError("route_map must match the canonical ROUTE_TO_LINE mapping")
        return self


__all__ = [
    "LINE_TO_ROUTE",
    "ROUTE_ORDER",
    "ROUTE_TO_LINE",
    "LineCode",
    "Platform",
    "Route",
    "RouteId",
    "Shape",
    "StaticCounts",
    "StaticManifest",
    "Station",
]
