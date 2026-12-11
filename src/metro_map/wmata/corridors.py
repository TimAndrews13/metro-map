"""Split corridor segments where shared track continues past a station.

Corridor segments are first built station to station. But lines often share
track for a while after a station before they split at a junction: east of
Stadium-Armory, Orange runs with Blue and Silver for about 2.7 km before
heading to Minnesota Av. Station-to-station segments would draw that stretch
as two separate lines on top of each other instead of side by side.

:func:`split_shared_track` finds, at every node, pairs of segments that leave
the node and stay within :data:`SHARED_TOLERANCE_M` of each other for at least
:data:`MIN_SHARED_M`. It cuts both at the point where they part, adds a
junction node (``JCT_*``) there, and turns the overlap into one segment that
carries every route. It repeats until no overlaps remain, which also handles
three-way splits. Lines that only cross (Red under Green/Yellow at Fort
Totten) never run together long enough to match.
"""

from __future__ import annotations

import itertools
import logging
import math
from collections import defaultdict
from dataclasses import dataclass

from metro_map.models import CorridorSegment, RouteId

logger = logging.getLogger(__name__)

# Two lines this close are treated as the same track. GTFS shapes for routes
# sharing track differ by a few metres; separate parallel tracks in the same
# right-of-way also count, which is what a system map wants.
SHARED_TOLERANCE_M = 20.0
# Overlaps shorter than this are lines crossing or touching, not shared track.
MIN_SHARED_M = 100.0
# Spacing of the samples used to measure how far two lines run together.
SAMPLE_STEP_M = 5.0
# Safety stop; the real network needs fewer than ten splits.
MAX_SPLITS = 500

# Local flat projection around Washington, DC. Over the Metrorail area its
# distance error is well under 1%, plenty for a 20 m tolerance.
_COS_LAT = math.cos(math.radians(38.9))

LonLat = tuple[float, float]
XY = tuple[float, float]


@dataclass(frozen=True)
class _Segment:
    from_node: str
    to_node: str
    routes: frozenset[RouteId]
    points: tuple[LonLat, ...]


@dataclass(frozen=True)
class _Overlap:
    node: str
    first: int  # index into the segment list
    first_outbound: bool  # whether the segment starts at ``node``
    second: int
    second_outbound: bool
    shared_m: float


def split_shared_track(corridors: tuple[CorridorSegment, ...]) -> tuple[CorridorSegment, ...]:
    """Return ``corridors`` with shared track past stations split at junctions."""
    segments = [
        _Segment(c.from_node_id, c.to_node_id, frozenset(c.route_ids), tuple(c.points))
        for c in corridors
    ]
    junction_counts: dict[str, int] = defaultdict(int)
    for _ in range(MAX_SPLITS):
        overlap = _find_overlap(segments)
        if overlap is None:
            break
        segments = _split(segments, overlap, junction_counts)
    else:
        logger.warning("shared-track splitting stopped after %d splits", MAX_SPLITS)

    result = [
        CorridorSegment(
            from_node_id=segment.from_node,
            to_node_id=segment.to_node,
            route_ids=tuple(segment.routes),
            points=segment.points,
        )
        for segment in segments
    ]
    result.sort(key=lambda corridor: corridor.segment_id)
    return tuple(result)


def _find_overlap(segments: list[_Segment]) -> _Overlap | None:
    """The first pair of segments that leave a node together, in a fixed order."""
    arms: dict[str, list[tuple[int, bool]]] = defaultdict(list)
    for index, segment in enumerate(segments):
        arms[segment.from_node].append((index, True))
        arms[segment.to_node].append((index, False))

    for node in sorted(arms):
        for (first, first_out), (second, second_out) in itertools.combinations(arms[node], 2):
            if first == second:
                continue
            a = _project(_away(segments[first], first_out))
            b = _project(_away(segments[second], second_out))
            shared = min(_shared_prefix(a, b), _shared_prefix(b, a))
            if shared >= MIN_SHARED_M:
                return _Overlap(node, first, first_out, second, second_out, shared)
    return None


def _split(
    segments: list[_Segment],
    overlap: _Overlap,
    junction_counts: dict[str, int],
) -> list[_Segment]:
    first, second = segments[overlap.first], segments[overlap.second]
    first_out, second_out = overlap.first_outbound, overlap.second_outbound
    a = _away(first, first_out)
    b = _away(second, second_out)

    # If one arm is shared all the way to its far end, that end is the
    # junction and no new node is needed. Make that arm the first one.
    a_full = overlap.shared_m >= _length(_project(a)) - SAMPLE_STEP_M
    b_full = overlap.shared_m >= _length(_project(b)) - SAMPLE_STEP_M
    if b_full and not a_full:
        first, second, first_out, second_out, a, b = second, first, second_out, first_out, b, a
        a_full = True

    routes = first.routes | second.routes
    kept = [s for i, s in enumerate(segments) if i not in (overlap.first, overlap.second)]

    if a_full:
        junction = first.to_node if first_out else first.from_node
        kept.append(_Segment(first.from_node, first.to_node, routes, first.points))
        _, b_rest = _cut(b, overlap.shared_m)
        b_rest = (a[-1], *b_rest[1:])  # start exactly at the junction
    else:
        base = overlap.node.split("_", 1)[1]
        junction_counts[base] += 1
        junction = f"JCT_{base}_{junction_counts[base]}"
        shared, a_rest = _cut(a, overlap.shared_m)
        _, b_rest = _cut(b, overlap.shared_m)
        b_rest = (a_rest[0], *b_rest[1:])
        # Keep the first segment's drawing direction for the shared piece and
        # its remainder; that direction is the corridor's direction 0.
        if first_out:
            kept.append(_Segment(overlap.node, junction, routes, shared))
            kept.append(_Segment(junction, first.to_node, first.routes, a_rest))
        else:
            kept.append(_Segment(junction, overlap.node, routes, _reverse(shared)))
            kept.append(_Segment(first.from_node, junction, first.routes, _reverse(a_rest)))

    if _length(_project(b_rest)) >= 1.0:
        if second_out:
            kept.append(_Segment(junction, second.to_node, second.routes, b_rest))
        else:
            kept.append(_Segment(second.from_node, junction, second.routes, _reverse(b_rest)))
    return kept


# ---------------------------------------------------------------------------
# Geometry (lon/lat in, metres for measuring)


def _away(segment: _Segment, outbound: bool) -> tuple[LonLat, ...]:
    """The segment's points ordered away from the node it is attached at."""
    return segment.points if outbound else _reverse(segment.points)


def _reverse(points: tuple[LonLat, ...]) -> tuple[LonLat, ...]:
    return tuple(reversed(points))


def _project(points: tuple[LonLat, ...]) -> list[XY]:
    return [(lon * _COS_LAT * 111_320.0, lat * 110_540.0) for lon, lat in points]


def _length(line: list[XY]) -> float:
    return sum(math.dist(p, q) for p, q in itertools.pairwise(line))


def _point_along(line: list[XY], distance: float) -> XY:
    for p, q in itertools.pairwise(line):
        step = math.dist(p, q)
        if distance <= step:
            t = distance / step if step else 0.0
            return (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)
        distance -= step
    return line[-1]


def _distance_to_line(point: XY, line: list[XY]) -> float:
    best = math.inf
    for (ax, ay), (bx, by) in itertools.pairwise(line):
        dx, dy = bx - ax, by - ay
        squared = dx * dx + dy * dy
        t = 0.0
        if squared:
            t = max(0.0, min(1.0, ((point[0] - ax) * dx + (point[1] - ay) * dy) / squared))
        best = min(best, math.dist(point, (ax + t * dx, ay + t * dy)))
    return best


def _shared_prefix(a: list[XY], b: list[XY]) -> float:
    """How far along ``a``, from its start, ``a`` stays within tolerance of ``b``."""
    total = _length(a)
    distance = 0.0
    while distance <= total:
        if _distance_to_line(_point_along(a, distance), b) > SHARED_TOLERANCE_M:
            return max(0.0, distance - SAMPLE_STEP_M)
        distance += SAMPLE_STEP_M
    return total


def _cut(
    points: tuple[LonLat, ...],
    distance: float,
) -> tuple[tuple[LonLat, ...], tuple[LonLat, ...]]:
    """Split ``points`` at ``distance`` metres; both halves include the cut point."""
    projected = _project(points)
    travelled = 0.0
    for index, (p, q) in enumerate(itertools.pairwise(projected)):
        step = math.dist(p, q)
        if travelled + step >= distance:
            t = (distance - travelled) / step if step else 0.0
            (lon_p, lat_p), (lon_q, lat_q) = points[index], points[index + 1]
            cut = (lon_p + (lon_q - lon_p) * t, lat_p + (lat_q - lat_p) * t)
            return (*points[: index + 1], cut), (cut, *points[index + 1 :])
        travelled += step
    return points, (points[-1], points[-1])


__all__ = [
    "MIN_SHARED_M",
    "SHARED_TOLERANCE_M",
    "split_shared_track",
]
