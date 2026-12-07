"""Regression tests for the static data models."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from metro_map.models import (
    LINE_TO_ROUTE,
    ROUTE_TO_LINE,
    Platform,
    Route,
    Shape,
    StaticCounts,
    StaticManifest,
    Station,
)


def make_station(**overrides: Any) -> Station:
    data: dict[str, Any] = {
        "station_id": "STN_A01_C01",
        "name": "Metro Center",
        "codes": ["A01", "C01"],
        "lat": 38.8983,
        "lon": -77.0281,
        "route_ids": ["RED", "BLUE", "ORANGE", "SILVER"],
        "platform_ids": ["PF_A01_1", "PF_A01_2", "PF_C01_C"],
    }
    data.update(overrides)
    return Station(**data)


def make_platform(**overrides: Any) -> Platform:
    data: dict[str, Any] = {
        "platform_id": "PF_A01_2",
        "station_id": "STN_A01_C01",
        "name": "Metro Center, Red Line Track 2 Platform",
        "lat": 38.8983,
        "lon": -77.0281,
        "code": "A01",
        "track": "2",
    }
    data.update(overrides)
    return Platform(**data)


def make_route(**overrides: Any) -> Route:
    data: dict[str, Any] = {
        "route_id": "RED",
        "line_code": "RD",
        "short_name": "R",
        "long_name": "Red",
        "color": "C80F2D",
        "text_color": "FFFFFF",
        "network_id": "Metrorail",
    }
    data.update(overrides)
    return Route(**data)


def make_shape(**overrides: Any) -> Shape:
    data: dict[str, Any] = {
        "shape_id": "RRED_14",
        "route_id": "RED",
        "direction_id": 0,
        "points": [(-77.1646, 39.1199), (-77.15, 39.1)],
        "headsign": "Glenmont",
        "trip_count": 206,
    }
    data.update(overrides)
    return Shape(**data)


def make_counts(**overrides: Any) -> StaticCounts:
    data: dict[str, Any] = {
        "stations": 98,
        "platforms": 125,
        "routes": 6,
        "trips": 8804,
        "shapes": 12,
        "shape_points": 5000,
        "stop_times": 214641,
    }
    data.update(overrides)
    return StaticCounts(**data)


def make_manifest(**overrides: Any) -> StaticManifest:
    data: dict[str, Any] = {
        "source_url": "https://api.wmata.com/gtfs/rail-gtfs-static.zip",
        "archive_bytes": 2_298_609,
        "archive_sha256": "a" * 64,
        "downloaded_at": datetime(2026, 12, 6, 20, 0, tzinfo=UTC),
        "feed_start_date": date(2026, 12, 1),
        "feed_end_date": date(2026, 12, 11),
        "counts": make_counts(),
        "artifacts": ("rail-stations.geojson", "rail-lines.geojson"),
    }
    data.update(overrides)
    return StaticManifest(**data)


def test_route_map_is_bijective() -> None:
    assert set(ROUTE_TO_LINE) == {"RED", "BLUE", "GREEN", "YELLOW", "ORANGE", "SILVER"}
    assert set(LINE_TO_ROUTE.values()) == set(ROUTE_TO_LINE)
    for route_id, line_code in ROUTE_TO_LINE.items():
        assert LINE_TO_ROUTE[line_code] == route_id


def test_station_normalizes_codes_and_routes() -> None:
    station = make_station(
        codes=["C01", "A01", "A01"],
        route_ids=["SILVER", "RED", "SILVER", "BLUE"],
    )
    assert station.codes == ("A01", "C01")
    assert station.route_ids == ("RED", "BLUE", "SILVER")


def test_station_geojson_feature_uses_lon_lat() -> None:
    feature = make_station().to_geojson_feature()
    assert feature["type"] == "Feature"
    assert feature["geometry"] == {
        "type": "Point",
        "coordinates": [-77.0281, 38.8983],
    }
    properties = feature["properties"]
    assert properties["station_id"] == "STN_A01_C01"
    assert properties["name"] == "Metro Center"
    assert properties["line_codes"] == ["RD", "BL", "OR", "SV"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"lat": 91.0},
        {"lon": -181.0},
        {"codes": ["A1"]},
        {"route_ids": []},
        {"station_id": "A01"},
        {"name": ""},
    ],
)
def test_station_rejects_invalid_values(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_station(**overrides)


def test_models_reject_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        make_station(unexpected="value")


def test_models_are_frozen() -> None:
    station = make_station()
    with pytest.raises(ValidationError):
        station.name = "Other"


def test_platform_index_entry() -> None:
    platform = make_platform()
    assert platform.to_index_entry() == {
        "station_id": "STN_A01_C01",
        "name": "Metro Center, Red Line Track 2 Platform",
        "code": "A01",
        "track": "2",
    }


def test_platform_rejects_unknown_id_prefix() -> None:
    with pytest.raises(ValidationError):
        make_platform(platform_id="PLF_A01_C01_RD_SHADY_GROVE")


def test_route_normalizes_colors() -> None:
    route = make_route(color="c80f2d", text_color="ffffff")
    assert route.color == "#C80F2D"
    assert route.text_color == "#FFFFFF"


def test_route_rejects_mismatched_line_code() -> None:
    with pytest.raises(ValidationError):
        make_route(route_id="RED", line_code="BL")


@pytest.mark.parametrize("color", ["C80F2", "GGGGGG", "C80F2D00", ""])
def test_route_rejects_invalid_colors(color: str) -> None:
    with pytest.raises(ValidationError):
        make_route(color=color)


def test_shape_converts_points_and_emits_geojson() -> None:
    shape = make_shape()
    assert shape.points == ((-77.1646, 39.1199), (-77.15, 39.1))
    assert shape.line_code == "RD"
    assert shape.point_count == 2

    feature = shape.to_geojson_feature()
    assert feature["geometry"] == {
        "type": "LineString",
        "coordinates": [[-77.1646, 39.1199], [-77.15, 39.1]],
    }
    properties = feature["properties"]
    assert properties["route_id"] == "RED"
    assert properties["line_code"] == "RD"
    assert properties["direction_id"] == 0
    assert properties["headsign"] == "Glenmont"
    assert properties["trip_count"] == 206


@pytest.mark.parametrize(
    "overrides",
    [
        {"points": [(-77.0, 39.0)]},
        {"points": [(200.0, 39.0), (-77.0, 39.0)]},
        {"direction_id": 2},
        {"trip_count": -1},
    ],
)
def test_shape_rejects_invalid_values(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_shape(**overrides)


def test_static_counts_reject_negative_values() -> None:
    with pytest.raises(ValidationError):
        make_counts(stations=-1)


def test_manifest_defaults_and_json_round_trip() -> None:
    manifest = make_manifest()
    assert manifest.route_map == ROUTE_TO_LINE
    assert manifest.counts.stations == 98

    dumped = manifest.model_dump(mode="json")
    restored = StaticManifest.model_validate(dumped)
    assert restored.model_dump(mode="json") == dumped


def test_manifest_requires_aware_datetime() -> None:
    with pytest.raises(ValidationError):
        make_manifest(downloaded_at=datetime(2026, 12, 6, 20, 0))


def test_manifest_rejects_inverted_feed_dates() -> None:
    with pytest.raises(ValidationError):
        make_manifest(
            feed_start_date=date(2026, 12, 11),
            feed_end_date=date(2026, 12, 1),
        )


def test_manifest_rejects_bad_sha256() -> None:
    with pytest.raises(ValidationError):
        make_manifest(archive_sha256="not-a-hash")


def test_manifest_rejects_wrong_route_map() -> None:
    bad_map = dict(ROUTE_TO_LINE)
    bad_map["RED"] = "BL"
    with pytest.raises(ValidationError):
        make_manifest(route_map=bad_map)
