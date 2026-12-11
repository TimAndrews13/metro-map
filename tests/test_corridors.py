"""Tests for splitting corridor segments where shared track continues past a station."""

from __future__ import annotations

import math

import pytest

from metro_map.models import CorridorSegment, RouteId
from metro_map.wmata.corridors import SHARED_TOLERANCE_M, split_shared_track

# Around 38.9 N, 0.001 degrees of longitude is about 87 m.
STATION = (-77.000, 38.900)
SPLIT = (-76.994, 38.900)  # ~520 m east of STATION; lines part here
EAST = (-76.980, 38.900)
NORTHEAST = (-76.985, 38.910)
NORTH = (-77.000, 38.910)


def segment(
    start: str,
    end: str,
    routes: tuple[RouteId, ...],
    points: list[tuple[float, float]],
) -> CorridorSegment:
    return CorridorSegment(
        from_node_id=start,
        to_node_id=end,
        route_ids=routes,
        points=tuple(points),
    )


def metres(points: tuple[tuple[float, float], ...]) -> float:
    cos_lat = math.cos(math.radians(38.9))
    return sum(
        math.hypot((b[0] - a[0]) * cos_lat * 111_320, (b[1] - a[1]) * 110_540)
        for a, b in zip(points, points[1:], strict=False)
    )


def by_routes(corridors: tuple[CorridorSegment, ...]) -> dict[tuple[str, ...], CorridorSegment]:
    return {corridor.route_ids: corridor for corridor in corridors}


def test_track_shared_past_a_station_is_split_at_the_junction() -> None:
    # Like Stadium-Armory: Orange and Blue/Silver leave together, then part.
    corridors = (
        segment("STN_D08", "STN_D09", ("ORANGE",), [STATION, SPLIT, EAST]),
        segment("STN_D08", "STN_G01", ("BLUE", "SILVER"), [STATION, SPLIT, NORTHEAST]),
    )

    result = by_routes(split_shared_track(corridors))

    assert set(result) == {("BLUE", "ORANGE", "SILVER"), ("ORANGE",), ("BLUE", "SILVER")}
    shared = result[("BLUE", "ORANGE", "SILVER")]
    assert shared.from_node_id == "STN_D08"
    assert shared.to_node_id == "JCT_D08_1"
    # Downtown band order: Orange, Silver, Blue (each on the side it leaves).
    assert [shared.slot(r) for r in ("ORANGE", "SILVER", "BLUE")] == [-1, 0, 1]
    # The cut lands at the split, give or take the tolerance.
    assert abs(metres(shared.points) - metres((STATION, SPLIT))) <= SHARED_TOLERANCE_M * 3
    orange, blue_silver = result[("ORANGE",)], result[("BLUE", "SILVER")]
    assert (orange.from_node_id, orange.to_node_id) == ("JCT_D08_1", "STN_D09")
    assert (blue_silver.from_node_id, blue_silver.to_node_id) == ("JCT_D08_1", "STN_G01")
    # Pieces meet exactly at the junction, so the drawn lines stay connected.
    assert shared.points[-1] == orange.points[0] == blue_silver.points[0]


def test_segments_drawn_toward_the_station_keep_their_direction() -> None:
    # Like King St-Old Town: direction 0 runs *into* the station from the split.
    corridors = (
        segment("STN_C14", "STN_C13", ("YELLOW",), [EAST, SPLIT, STATION]),
        segment("STN_J02", "STN_C13", ("BLUE",), [NORTHEAST, SPLIT, STATION]),
    )

    result = by_routes(split_shared_track(corridors))

    shared = result[("BLUE", "YELLOW")]
    assert (shared.from_node_id, shared.to_node_id) == ("JCT_C13_1", "STN_C13")
    assert shared.points[-1] == STATION
    assert result[("YELLOW",)].to_node_id == "JCT_C13_1"
    assert result[("BLUE",)].to_node_id == "JCT_C13_1"


def test_lines_that_only_cross_are_left_alone() -> None:
    # Like Red and Green/Yellow at Fort Totten: they meet, but never run together.
    corridors = (
        segment("STN_B06", "STN_B07", ("RED",), [STATION, EAST]),
        segment("STN_B06", "STN_E05", ("GREEN", "YELLOW"), [STATION, NORTH]),
    )

    assert split_shared_track(corridors) == tuple(
        sorted(corridors, key=lambda corridor: corridor.segment_id)
    )


def test_a_segment_shared_all_the_way_uses_its_far_station_as_the_junction() -> None:
    # Blue/Silver end at a nearby station on the same track Orange continues along.
    corridors = (
        segment("STN_D08", "STN_D09", ("ORANGE",), [STATION, SPLIT, EAST]),
        segment("STN_D08", "STN_G01", ("BLUE", "SILVER"), [STATION, SPLIT]),
    )

    result = by_routes(split_shared_track(corridors))

    shared = result[("BLUE", "ORANGE", "SILVER")]
    assert (shared.from_node_id, shared.to_node_id) == ("STN_D08", "STN_G01")
    orange = result[("ORANGE",)]
    assert (orange.from_node_id, orange.to_node_id) == ("STN_G01", "STN_D09")
    assert not any(
        node.startswith("JCT_") for c in result.values() for node in (c.from_node_id, c.to_node_id)
    )


@pytest.mark.parametrize("node", ["STN_A01", "JCT_A01_1"])
def test_corridor_nodes_can_be_stations_or_junctions(node: str) -> None:
    corridor = segment(node, "STN_A02", ("RED",), [STATION, EAST])
    assert corridor.segment_id == f"{node}__STN_A02"
