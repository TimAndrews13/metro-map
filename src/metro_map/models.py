"""Pydantic models for static and live WMATA rail data.

Two naming rules apply throughout:

* The canonical route key is the GTFS ``route_id`` (``RED``, ``BLUE``, ...).
  ``line_code`` is the legacy WMATA abbreviation (``RD``, ``BL``, ...).
* Coordinates are ``(lon, lat)`` in that order, matching GeoJSON.

Static models describe the GTFS archive; live models describe normalized
GTFS-Realtime vehicle positions and service alerts.
"""

from __future__ import annotations

from datetime import date, datetime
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

ServiceClass = Literal["revenue", "non_revenue", "unknown"]
VehicleStopStatus = Literal["INCOMING_AT", "STOPPED_AT", "IN_TRANSIT_TO"]
OccupancyStatus = Literal[
    "EMPTY",
    "MANY_SEATS_AVAILABLE",
    "FEW_SEATS_AVAILABLE",
    "STANDING_ROOM_ONLY",
    "CRUSHED_STANDING_ROOM_ONLY",
    "FULL",
    "NOT_ACCEPTING_PASSENGERS",
    "NO_DATA_AVAILABLE",
    "NOT_BOARDABLE",
]
ScheduleRelationship = Literal[
    "SCHEDULED",
    "ADDED",
    "UNSCHEDULED",
    "CANCELED",
    "REPLACEMENT",
    "DUPLICATED",
    "DELETED",
    "NEW",
]
AlertCause = Literal[
    "UNKNOWN_CAUSE",
    "OTHER_CAUSE",
    "TECHNICAL_PROBLEM",
    "STRIKE",
    "DEMONSTRATION",
    "ACCIDENT",
    "HOLIDAY",
    "WEATHER",
    "MAINTENANCE",
    "CONSTRUCTION",
    "POLICE_ACTIVITY",
    "MEDICAL_EMERGENCY",
    "SPECIAL_EVENT",
]
AlertEffect = Literal[
    "NO_SERVICE",
    "REDUCED_SERVICE",
    "SIGNIFICANT_DELAYS",
    "DETOUR",
    "ADDITIONAL_SERVICE",
    "MODIFIED_SERVICE",
    "OTHER_EFFECT",
    "UNKNOWN_EFFECT",
    "STOP_MOVED",
    "NO_EFFECT",
    "ACCESSIBILITY_ISSUE",
]
AlertSeverity = Literal["UNKNOWN_SEVERITY", "INFO", "WARNING", "SEVERE"]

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
# Left-to-right order of lines drawn side by side on shared track, relative to
# each corridor's direction-0 drawing direction (offsets go to the right). It
# puts each line on the side where it later leaves the shared track: Orange
# north and Blue south of Silver downtown (Stadium-Armory, Rosslyn), Blue west
# of Yellow (Pentagon, King St), Yellow west of Green (L'Enfant Plaza).
# Red never shares track. The one remaining crossing is Orange/Silver at East
# Falls Church.
BAND_ORDER: dict[RouteId, int] = {
    "ORANGE": 0,
    "SILVER": 1,
    "BLUE": 2,
    "YELLOW": 3,
    "GREEN": 4,
    "RED": 5,
}

Latitude = Annotated[float, Field(ge=-90.0, le=90.0)]
Longitude = Annotated[float, Field(ge=-180.0, le=180.0)]
HexColor = Annotated[str, Field(pattern=r"^#[0-9A-F]{6}$")]
StationCode = Annotated[str, Field(pattern=r"^[A-Z][0-9]{2}$")]
StationId = Annotated[str, Field(pattern=r"^STN_[A-Z0-9_]+$")]
PlatformId = Annotated[str, Field(pattern=r"^PF_[A-Z0-9_]+$")]
# A corridor endpoint: a station, or a junction where shared track splits.
NodeId = Annotated[str, Field(pattern=r"^(STN|JCT)_[A-Z0-9_]+$")]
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
    terminal_for: tuple[RouteId, ...] = ()
    # True where lines meet or split: the track segments touching the station
    # do not all carry the same set of lines. Stations on shared track that
    # every line runs straight through (e.g. Foggy Bottom) are not transfers.
    is_transfer: bool = False

    @field_validator("codes")
    @classmethod
    def _normalize_codes(cls, codes: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted(set(codes)))

    @field_validator("route_ids", "terminal_for")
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
                "is_transfer": self.is_transfer,
                "terminal_for": list(self.terminal_for),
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


class CorridorSegment(_FrozenModel):
    """One piece of track between two nodes, and every route that runs on it.

    Nodes are stations (``STN_*``) or junctions (``JCT_*``), where shared
    track splits between stations. ``points`` run in the direction-0 travel
    direction of the routes, so every segment along a corridor is drawn the
    same way. Renderers offset each route by :meth:`slot` line widths to draw
    shared track as parallel bands.
    """

    from_node_id: NodeId
    to_node_id: NodeId
    route_ids: tuple[RouteId, ...] = Field(min_length=1)
    points: tuple[tuple[Longitude, Latitude], ...] = Field(min_length=2)

    @field_validator("route_ids")
    @classmethod
    def _normalize_routes(cls, routes: tuple[RouteId, ...]) -> tuple[RouteId, ...]:
        return tuple(sorted(set(routes), key=ROUTE_ORDER.__getitem__))

    @property
    def segment_id(self) -> str:
        return f"{self.from_node_id}__{self.to_node_id}"

    def slot(self, route_id: RouteId) -> float:
        """Position of ``route_id`` across the band (see ``BAND_ORDER``), centred on zero."""
        ordered = sorted(self.route_ids, key=BAND_ORDER.__getitem__)
        return ordered.index(route_id) - (len(ordered) - 1) / 2

    def to_geojson_features(self) -> list[dict[str, Any]]:
        coordinates = [[lon, lat] for lon, lat in self.points]
        return [
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coordinates},
                "properties": {
                    "segment_id": self.segment_id,
                    "from_node_id": self.from_node_id,
                    "to_node_id": self.to_node_id,
                    "route_id": route_id,
                    "line_code": ROUTE_TO_LINE[route_id],
                    "slot": self.slot(route_id),
                    "route_count": len(self.route_ids),
                },
            }
            for route_id in self.route_ids
        ]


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


class VehiclePosition(_FrozenModel):
    """One normalized rail vehicle position from GTFS-Realtime."""

    entity_id: str = Field(min_length=1)
    vehicle_id: str = Field(min_length=1)
    label: str | None = None
    trip_id: str | None = None
    route_id: RouteId | None = None
    raw_route_id: str | None = None
    service_class: ServiceClass
    direction_id: Literal[0, 1] | None = None
    lat: Latitude
    lon: Longitude
    bearing: float | None = Field(default=None, ge=0, le=360)
    speed: float | None = Field(default=None, ge=0)
    stop_id: str | None = None
    current_stop_sequence: int | None = Field(default=None, ge=0)
    current_status: VehicleStopStatus | None = None
    occupancy_status: OccupancyStatus | None = None
    schedule_relationship: ScheduleRelationship | None = None
    timestamp: AwareDatetime | None = None

    @model_validator(mode="after")
    def _check_service_class(self) -> VehiclePosition:
        if (self.route_id is not None) != (self.service_class == "revenue"):
            raise ValueError("route_id is required for revenue vehicles and forbidden otherwise")
        return self

    def to_geojson_feature(self) -> dict[str, Any]:
        return {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [self.lon, self.lat]},
            "properties": {
                "entity_id": self.entity_id,
                "vehicle_id": self.vehicle_id,
                "label": self.label,
                "trip_id": self.trip_id,
                "route_id": self.route_id,
                "line_code": ROUTE_TO_LINE[self.route_id] if self.route_id else None,
                "raw_route_id": self.raw_route_id,
                "service_class": self.service_class,
                "direction_id": self.direction_id,
                "bearing": self.bearing,
                "speed": self.speed,
                "stop_id": self.stop_id,
                "current_stop_sequence": self.current_stop_sequence,
                "current_status": self.current_status,
                "occupancy_status": self.occupancy_status,
                "schedule_relationship": self.schedule_relationship,
                "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            },
        }


class AlertPeriod(_FrozenModel):
    """One GTFS-Realtime alert time range."""

    start: AwareDatetime | None = None
    end: AwareDatetime | None = None

    @model_validator(mode="after")
    def _check_order(self) -> AlertPeriod:
        if self.start is not None and self.end is not None and self.end < self.start:
            raise ValueError("alert period end must not be before start")
        return self


class AlertInformedEntity(_FrozenModel):
    """One entity targeted by a service alert."""

    agency_id: str | None = None
    route_id: RouteId | None = None
    raw_route_id: str | None = None
    route_type: int | None = None
    trip_id: str | None = None
    stop_id: str | None = None
    direction_id: Literal[0, 1] | None = None


class ServiceAlert(_FrozenModel):
    """One normalized rail service alert."""

    alert_id: str = Field(min_length=1)
    header_text: str = ""
    description_text: str = ""
    url: str | None = None
    cause: AlertCause | None = None
    effect: AlertEffect | None = None
    severity_level: AlertSeverity | None = None
    active_periods: tuple[AlertPeriod, ...] = ()
    informed_entities: tuple[AlertInformedEntity, ...] = ()
    route_ids: tuple[RouteId, ...] = ()
    trip_ids: tuple[str, ...] = ()
    stop_ids: tuple[str, ...] = ()

    @field_validator("route_ids")
    @classmethod
    def _normalize_routes(cls, routes: tuple[RouteId, ...]) -> tuple[RouteId, ...]:
        return tuple(sorted(set(routes), key=ROUTE_ORDER.__getitem__))

    @field_validator("trip_ids", "stop_ids")
    @classmethod
    def _normalize_ids(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted(set(values)))

    def is_active_at(self, moment: datetime) -> bool:
        """Return whether the alert applies at an aware ``moment``."""
        if not self.active_periods:
            return True
        for period in self.active_periods:
            if period.start is not None and moment < period.start:
                continue
            if period.end is not None and moment > period.end:
                continue
            return True
        return False


class _LiveFeed(_FrozenModel):
    """Shared freshness metadata for a normalized realtime feed."""

    feed_timestamp: AwareDatetime | None = None
    received_at: AwareDatetime
    stale: bool
    age_seconds: float | None = Field(default=None, ge=0)
    skipped: int = Field(default=0, ge=0)


class VehicleFeed(_LiveFeed):
    """Normalized vehicle positions plus feed freshness."""

    vehicles: tuple[VehiclePosition, ...] = ()

    @property
    def revenue_count(self) -> int:
        return sum(1 for vehicle in self.vehicles if vehicle.service_class == "revenue")


class AlertFeed(_LiveFeed):
    """Normalized service alerts plus feed freshness."""

    alerts: tuple[ServiceAlert, ...] = ()


PredictionStatus = Literal["ARR", "BRD"]


class TrainPrediction(_FrozenModel):
    """One row of a station's next-train sign (WMATA ``GetPrediction``).

    ``location_code`` is a platform-level station code (Metro Center has
    ``A01`` for Red and ``C01`` for Blue/Orange/Silver); ``group`` is the track
    (``"1"`` or ``"2"``), i.e. the direction. ``minutes`` is ``None`` while the
    sign shows ``ARR`` (arriving) or ``BRD`` (boarding), given in ``status``.
    ``route_id`` is ``None`` for trains not in passenger service.
    """

    location_code: StationCode
    group: Literal["1", "2"]
    route_id: RouteId | None = None
    cars: int | None = Field(default=None, ge=1, le=10)
    destination: str = Field(min_length=1)
    destination_name: str | None = None
    destination_code: StationCode | None = None
    minutes: int | None = Field(default=None, ge=0)
    status: PredictionStatus | None = None

    @model_validator(mode="after")
    def _check_time(self) -> TrainPrediction:
        if (self.minutes is None) == (self.status is None):
            raise ValueError("exactly one of minutes and status must be set")
        return self


class PredictionFeed(_LiveFeed):
    """Every station sign's predictions from one ``GetPrediction/All`` poll."""

    predictions: tuple[TrainPrediction, ...] = ()


class StopTimeEstimate(_FrozenModel):
    """Predicted arrival (or, at a trip's origin, departure) at one stop."""

    stop_id: str = Field(min_length=1)
    stop_sequence: int | None = Field(default=None, ge=0)
    time: AwareDatetime


class TripUpdate(_FrozenModel):
    """Stop-by-stop predictions for one trip (GTFS-Realtime trip updates).

    ``stops`` are in travel order and include stops the train has already
    passed; filter by time when showing what is next.
    """

    trip_id: str = Field(min_length=1)
    vehicle_id: str | None = None
    route_id: RouteId | None = None
    direction_id: Literal[0, 1] | None = None
    stops: tuple[StopTimeEstimate, ...] = ()


class TripUpdateFeed(_LiveFeed):
    """Normalized trip updates plus feed freshness."""

    trips: tuple[TripUpdate, ...] = ()


class FeedStatus(_FrozenModel):
    """Freshness and failure state for one last-good feed."""

    available: bool
    stale: bool
    feed_timestamp: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    age_seconds: float | None = Field(default=None, ge=0)
    consecutive_failures: int = Field(default=0, ge=0)
    last_error: str | None = None


StaticState = Literal["valid", "expiring", "expired", "unknown"]


class StaticStatus(_FrozenModel):
    """Validity of the static GTFS feed behind the served station/line layers.

    ``state`` compares ``feed_end_date`` with ``service_date``, today's date in
    the GTFS service time zone. ``last_check_error`` is the most recent failed
    refresh; the layers keep serving the previous feed when it is set.
    """

    state: StaticState
    service_date: date
    feed_start_date: date | None = None
    feed_end_date: date | None = None
    archive_sha256: Sha256 | None = None
    downloaded_at: AwareDatetime | None = None
    loaded_at: AwareDatetime
    last_checked_at: AwareDatetime | None = None
    last_check_error: str | None = None


class LiveSnapshot(_FrozenModel):
    """The current last-good live state served by ``GET /api/live``."""

    generated_at: AwareDatetime
    stale: bool
    vehicles: tuple[VehiclePosition, ...] = ()
    vehicle_status: FeedStatus
    alerts: tuple[ServiceAlert, ...] = ()
    alert_status: FeedStatus
    # Freshness only; the predictions themselves are served per station and
    # per train. They do not affect ``stale``, which is about positions/alerts.
    prediction_status: FeedStatus
    trip_update_status: FeedStatus


__all__ = [
    "BAND_ORDER",
    "LINE_TO_ROUTE",
    "ROUTE_ORDER",
    "ROUTE_TO_LINE",
    "AlertCause",
    "AlertEffect",
    "AlertFeed",
    "AlertInformedEntity",
    "AlertPeriod",
    "AlertSeverity",
    "CorridorSegment",
    "FeedStatus",
    "LineCode",
    "LiveSnapshot",
    "OccupancyStatus",
    "Platform",
    "PredictionFeed",
    "PredictionStatus",
    "Route",
    "RouteId",
    "ScheduleRelationship",
    "ServiceAlert",
    "ServiceClass",
    "Shape",
    "StaticCounts",
    "StaticManifest",
    "StaticState",
    "StaticStatus",
    "Station",
    "StopTimeEstimate",
    "TrainPrediction",
    "TripUpdate",
    "TripUpdateFeed",
    "VehicleFeed",
    "VehiclePosition",
    "VehicleStopStatus",
]
