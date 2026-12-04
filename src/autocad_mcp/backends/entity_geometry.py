"""Length and area of polylines and hatches read through entity_get.

Bulged polyline segments are true circular arcs: a segment's length is its arc length and
its area term is the circular segment between chord and arc. A HATCH's area is the net
hatched area: loops are nested geometrically and the hatch style decides which nesting
depths are filled. A value that cannot be computed exactly is flagged, never returned bare.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import ezdxf.path
from ezdxf.entities.boundary_paths import EdgePath, LineEdge, PolylinePath
from ezdxf.math import Vec2, is_point_in_polygon_2d

# Chord deviation, in drawing units, used to flatten curved hatch edges (arc, ellipse,
# spline) for the nesting test and for the area of an edge boundary that is not all lines.
HATCH_FLATTEN_TOLERANCE = 1e-4

HATCH_STYLES = {0: "normal", 1: "outer", 2: "ignore"}

BOUNDARY_EXTERNAL = 1  # DXF group 92 bit: external (picked) boundary
BOUNDARY_POLYLINE = 2  # DXF group 92 bit: polyline boundary, else edge boundary
BOUNDARY_OUTERMOST = 16  # DXF group 92 bit: outermost boundary


def bulge_segment(p1: Sequence[float], p2: Sequence[float], bulge: float) -> tuple[float, float]:
    """Length and signed circular-segment area of the segment p1 -> p2 with ``bulge``.

    ``bulge`` = tan(included angle / 4); positive is a counter-clockwise arc. The signed
    area term adds to the shoelace area of a counter-clockwise loop when the arc bulges out.
    """
    chord = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
    if bulge == 0 or chord == 0:
        return chord, 0.0
    theta = 4.0 * math.atan(abs(bulge))
    radius = chord / (2.0 * math.sin(theta / 2.0))
    segment = 0.5 * radius * radius * (theta - math.sin(theta))
    return radius * theta, math.copysign(segment, bulge)


def polyline_length_area(
    points: Sequence[Sequence[float]],
    bulges: Sequence[float] | None,
    closed: bool,
) -> tuple[float, float | None]:
    """Length and enclosed area of a 2D polyline honouring bulges.

    A closed polyline includes its closing segment (with the last vertex's bulge). An open
    polyline has no area (None).
    """
    n = len(points)
    if bulges is None:
        bulges = [0.0] * n
    if n < 2:
        return 0.0, (0.0 if closed else None)
    last = n if closed else n - 1
    length = 0.0
    signed = 0.0
    for i in range(last):
        p1, p2 = points[i], points[(i + 1) % n]
        seg_len, seg_area = bulge_segment(p1, p2, bulges[i] or 0.0)
        length += seg_len
        signed += 0.5 * (p1[0] * p2[1] - p2[0] * p1[1]) + seg_area
    return length, (abs(signed) if closed else None)


def polyline3d_length(points: Sequence[Sequence[float]], closed: bool) -> float:
    """Straight-segment length of a 3D polyline (3D polylines carry no bulges)."""
    n = len(points)
    if n < 2:
        return 0.0
    last = n if closed else n - 1
    return sum(math.dist(points[i], points[(i + 1) % n]) for i in range(last))


def _shoelace(points: Sequence[Sequence[float]]) -> float:
    n = len(points)
    return abs(
        0.5 * sum(
            points[i][0] * points[(i + 1) % n][1] - points[(i + 1) % n][0] * points[i][1]
            for i in range(n)
        )
    )


def _flatten(path) -> list[Vec2]:
    pts = [Vec2(v) for v in ezdxf.path.from_hatch_boundary_path(path).flattening(
        HATCH_FLATTEN_TOLERANCE
    )]
    if len(pts) > 1 and pts[0].isclose(pts[-1]):
        pts.pop()
    return pts


def _hatch_loop(path) -> dict:
    flags = int(path.path_type_flags)
    loop: dict = {
        "path_type": "polyline" if isinstance(path, PolylinePath) else "edge",
        "external": bool(flags & BOUNDARY_EXTERNAL),
        "outermost": bool(flags & BOUNDARY_OUTERMOST),
    }
    if isinstance(path, PolylinePath):
        points = [[float(x), float(y)] for x, y, _ in path.vertices]
        bulges = [float(b) for _, _, b in path.vertices]
        _, area = polyline_length_area(points, bulges, closed=True)
        loop.update(points=points, area=area, approximate=False)
        if any(bulges):
            loop["bulges"] = bulges
    elif isinstance(path, EdgePath) and path.edges and all(
        isinstance(edge, LineEdge) for edge in path.edges
    ):
        points = [[float(edge.start[0]), float(edge.start[1])] for edge in path.edges]
        loop.update(points=points, area=_shoelace(points), approximate=False)
    else:
        kinds = sorted({type(edge).__name__.removesuffix("Edge").lower() for edge in path.edges})
        points = [[p.x, p.y] for p in _flatten(path)]
        loop.update(
            points=points,
            area=_shoelace(points) if len(points) >= 3 else 0.0,
            approximate=True,
            approximation=(
                f"edge boundary with {', '.join(kinds) or 'no'} edges flattened to "
                f"{HATCH_FLATTEN_TOLERANCE} drawing units"
            ),
        )
    return loop


def _contained(inner: list[Vec2], outer: list[Vec2]) -> bool:
    """True when ``inner`` lies inside ``outer`` (first vertex not on outer's boundary)."""
    for v in inner:
        side = is_point_in_polygon_2d(v, outer)
        if side != 0:
            return side > 0
    return False


def hatch_geometry(hatch) -> dict:
    """Boundaries and net area of a HATCH entity.

    Each loop's nesting depth is the number of larger loops that contain it. The hatch
    style fills: normal (odd parity) even depths, minus odd depths; outer depth 0 minus
    depth 1; ignore depth 0 only. Curved edge boundaries make the area approximate, and
    the payload says so.
    """
    paths = list(hatch.paths)
    style_code = int(hatch.dxf.get("hatch_style", 0))
    style = HATCH_STYLES.get(style_code, f"unknown({style_code})")
    out: dict = {"hatch_style": style}
    if not paths:
        out.update(boundaries=[], area=None, area_approximate=False,
                   area_note="hatch has no boundary paths")
        return out
    loops = [_hatch_loop(p) for p in paths]
    polygons = [_flatten(p) for p in paths]
    for i, loop in enumerate(loops):
        loop["depth"] = sum(
            1
            for j, other in enumerate(loops)
            if j != i
            and other["area"] > loop["area"]
            and len(polygons[j]) >= 3
            and _contained(polygons[i], polygons[j])
        )
    if style_code == 0:
        area = sum(lp["area"] if lp["depth"] % 2 == 0 else -lp["area"] for lp in loops)
    elif style_code == 1:
        area = sum(lp["area"] if lp["depth"] == 0 else -lp["area"]
                   for lp in loops if lp["depth"] <= 1)
    elif style_code == 2:
        area = sum(lp["area"] for lp in loops if lp["depth"] == 0)
    else:
        area = None
    notes = [lp["approximation"] for lp in loops if lp.get("approximate")]
    if area is None:
        notes = [f"unknown hatch style {style_code}: net area not computed"]
    out.update(boundaries=loops, area=area, area_approximate=area is not None and bool(notes))
    if notes:
        out["area_note"] = "; ".join(notes)
    return out
