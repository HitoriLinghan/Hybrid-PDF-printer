"""Raster skeletonisation and 8-connected skeleton tracing helpers.

Shared by the handwriting raster fallback, the formula in-place monoliniser and
the embedded-image vectoriser.  The tracer keeps *every* skeleton branch: it
turns the medial-axis pixel graph into edges between endpoints / junctions,
which is lossless with respect to the skeleton even where strokes cross.

On top of that lossless base this module also exposes the continuity helpers the
formula / direct-print engines use to turn those raw graph edges into long,
fluid pen strokes: :func:`prune_skeleton_spurs` (remove 1-3 px serif barbs),
:func:`smooth_polyline` (kill the pixel-grid staircase) and
:func:`chain_smooth_paths` (re-join tangent-continuous fragments that were only
cut apart by a degree-3 junction).
"""

from __future__ import annotations

import heapq
import math
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

import numpy as np

Point = Tuple[float, float]
Pixel = Tuple[int, int]  # (row, col)

_NEIGHBOUR_OFFSETS: Tuple[Pixel, ...] = tuple(
    (dy, dx)
    for dy in (-1, 0, 1)
    for dx in (-1, 0, 1)
    if not (dy == 0 and dx == 0)
)


# ---------------------------------------------------------------------------
# Polyline helpers
# ---------------------------------------------------------------------------
def polyline_length(points: Sequence[Point]) -> float:
    total = 0.0
    for index in range(len(points) - 1):
        x0, y0 = points[index]
        x1, y1 = points[index + 1]
        total += math.hypot(x1 - x0, y1 - y0)
    return total


def _point_line_distance(point: Point, start: Point, end: Point) -> float:
    px, py = point
    ax, ay = start
    bx, by = end
    dx, dy = bx - ax, by - ay
    denominator = math.hypot(dx, dy)
    if denominator < 1e-12:
        return math.hypot(px - ax, py - ay)
    return abs(dx * (ay - py) - dy * (ax - px)) / denominator


def rdp(points: Sequence[Point], tolerance: float) -> List[Point]:
    """Iterative Ramer-Douglas-Peucker simplification."""
    if len(points) < 3 or tolerance <= 0:
        return [(float(x), float(y)) for x, y in points]
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack: List[Tuple[int, int]] = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        if last <= first + 1:
            continue
        max_distance = 0.0
        max_index = -1
        for index in range(first + 1, last):
            distance = _point_line_distance(points[index], points[first], points[last])
            if distance > max_distance:
                max_distance = distance
                max_index = index
        if max_index != -1 and max_distance > tolerance:
            keep[max_index] = True
            stack.append((first, max_index))
            stack.append((max_index, last))
    return [
        (float(points[index][0]), float(points[index][1]))
        for index in range(len(points))
        if keep[index]
    ]


# ---------------------------------------------------------------------------
# Raster -> binary
# ---------------------------------------------------------------------------
def luma_array_to_unit(image: np.ndarray) -> np.ndarray:
    array = np.asarray(image)
    if array.ndim == 3:
        array = array[..., :3].astype(np.float32)
        array = 0.299 * array[..., 0] + 0.587 * array[..., 1] + 0.114 * array[..., 2]
    array = array.astype(np.float32)
    if array.size and float(array.max()) > 1.5:
        array = array / 255.0
    return np.clip(array, 0.0, 1.0)


def binarize_dark(
    image: np.ndarray,
    dark_threshold: float = 0.65,
    min_component_px: int = 2,
) -> np.ndarray:
    """Return a boolean mask of dark (ink) pixels, removing tiny specks."""
    luma = luma_array_to_unit(image)
    binary = luma < float(dark_threshold)
    if min_component_px > 1 and binary.any():
        try:
            from skimage.morphology import remove_small_objects

            binary = remove_small_objects(binary, min_size=int(min_component_px))
        except Exception:  # pragma: no cover - skimage is a hard dependency
            pass
    return binary


# ---------------------------------------------------------------------------
# Skeleton graph tracing
# ---------------------------------------------------------------------------
def _neighbours(pixel: Pixel, pixels: Set[Pixel]) -> List[Pixel]:
    row, col = pixel
    result: List[Pixel] = []
    for dy, dx in _NEIGHBOUR_OFFSETS:
        candidate = (row + dy, col + dx)
        if candidate in pixels:
            result.append(candidate)
    return result


def _edge(a: Pixel, b: Pixel) -> Tuple[Pixel, Pixel]:
    return (a, b) if a <= b else (b, a)


def _degree_map(pixels: Set[Pixel]) -> Dict[Pixel, int]:
    return {pixel: len(_neighbours(pixel, pixels)) for pixel in pixels}


def skeleton_pixel_paths(skeleton: np.ndarray) -> List[List[Pixel]]:
    """Trace a 1-pixel skeleton into pixel paths, one per graph edge.

    Endpoints (degree 1) and junctions (degree >= 3) become edge terminals, so
    crossing strokes are split at the crossing but no branch is discarded.
    Pure cycles (all degree 2) are traced separately.
    """
    pixels: Set[Pixel] = set(map(tuple, np.argwhere(skeleton)))  # type: ignore[arg-type]
    if not pixels:
        return []
    degrees: Dict[Pixel, int] = {pixel: len(_neighbours(pixel, pixels)) for pixel in pixels}
    nodes = {pixel for pixel, degree in degrees.items() if degree != 2}
    used_edges: Set[Tuple[Pixel, Pixel]] = set()
    paths: List[List[Pixel]] = []

    def walk(start: Pixel, first: Pixel) -> List[Pixel]:
        path = [start]
        used_edges.add(_edge(start, first))
        previous, current = start, first
        path.append(current)
        while current not in nodes:
            candidates = [q for q in _neighbours(current, pixels) if q != previous]
            next_pixel: Optional[Pixel] = None
            for candidate in candidates:
                if _edge(current, candidate) not in used_edges:
                    next_pixel = candidate
                    break
            if next_pixel is None:
                break
            used_edges.add(_edge(current, next_pixel))
            path.append(next_pixel)
            previous, current = current, next_pixel
        return path

    for node in sorted(nodes):
        for neighbour in _neighbours(node, pixels):
            if _edge(node, neighbour) in used_edges:
                continue
            paths.append(walk(node, neighbour))

    # Cycles: every pixel is degree 2 and belongs to no endpoint/junction.
    visited_pixels = {pixel for path in paths for pixel in path}
    for pixel in sorted(pixels - visited_pixels):
        if pixel in visited_pixels:
            continue
        path = [pixel]
        visited_pixels.add(pixel)
        previous: Optional[Pixel] = None
        current = pixel
        while True:
            candidates = [
                q
                for q in _neighbours(current, pixels)
                if q != previous and _edge(current, q) not in used_edges
            ]
            if not candidates:
                break
            next_pixel = candidates[0]
            used_edges.add(_edge(current, next_pixel))
            path.append(next_pixel)
            visited_pixels.add(next_pixel)
            previous, current = current, next_pixel
            if next_pixel == pixel:
                break
        if len(path) >= 2:
            paths.append(path)
    return paths


def trace_skeleton(
    skeleton: np.ndarray,
    to_world: Callable[[float, float], Point],
    min_length_mm: float = 0.0,
    simplify_tolerance_mm: float = 0.0,
    drop_closed_duplicate: bool = True,
) -> List[List[Point]]:
    """Convert a skeleton mask into world-space polylines.

    ``to_world`` receives pixel-centre coordinates ``(x, y)``.
    """
    polylines: List[List[Point]] = []
    for pixel_path in skeleton_pixel_paths(skeleton):
        if len(pixel_path) < 2:
            continue
        points = [to_world(float(col), float(row)) for row, col in pixel_path]
        if drop_closed_duplicate and len(points) > 2 and points[0] == points[-1]:
            points = points[:-1]
        if simplify_tolerance_mm > 0:
            points = rdp(points, simplify_tolerance_mm)
        if len(points) < 2:
            continue
        if polyline_length(points) < min_length_mm:
            continue
        polylines.append(points)
    return polylines


# ---------------------------------------------------------------------------
# Continuity helpers (spur pruning / staircase smoothing / junction chaining)
# ---------------------------------------------------------------------------
def _spur_chain(
    endpoint: Pixel,
    pixels: Set[Pixel],
    degrees: Dict[Pixel, int],
    max_spur_px: int,
) -> Optional[Tuple[Pixel, List[Pixel]]]:
    """Walk a dead-end branch starting at ``endpoint``.

    Returns ``(junction, chain)`` when the walk reaches a ``degree >= 3``
    junction within ``max_spur_px`` pixels, otherwise ``None``.  A branch whose
    far end is another endpoint (a standalone dot / minus / short accent) is
    *never* reported as a spur, so free-standing marks survive pruning.
    """
    chain: List[Pixel] = [endpoint]
    previous: Optional[Pixel] = None
    current = endpoint
    while len(chain) <= max_spur_px:
        candidates = [q for q in _neighbours(current, pixels) if q != previous]
        if len(candidates) != 1:
            return None
        step = candidates[0]
        degree = degrees.get(step, 0)
        if degree >= 3:
            return step, chain
        if degree <= 1:
            # Reaches a free endpoint: a real standalone stroke, not a barb.
            return None
        chain.append(step)
        previous, current = current, step
    return None


def _keeps_neighbours_connected(pixel: Pixel, pixels: Set[Pixel], budget: int = 24) -> bool:
    """True when ``pixels - {pixel}`` still joins every neighbour of ``pixel``.

    A pixel that is *not* an articulation point carries no stroke of its own: an
    8-connected diagonal contact between a barb and a stroke leaves exactly such a
    redundant pixel, and deleting it is what turns the fragmented line back into a
    single graph edge.  A real junction (a stem ending on a bar) *is* an
    articulation point, so it is always left intact.
    """
    neighbours = _neighbours(pixel, pixels)
    if len(neighbours) < 2:
        return True
    pool = set(pixels)
    pool.discard(pixel)
    remaining = set(neighbours)
    start = neighbours[0]
    remaining.discard(start)
    if not remaining:
        return True
    seen = {start}
    frontier = [start]
    for _ in range(budget):
        if not remaining:
            return True
        nxt: List[Pixel] = []
        for current in frontier:
            for candidate in _neighbours(current, pool):
                if candidate in seen:
                    continue
                seen.add(candidate)
                if candidate in remaining:
                    remaining.discard(candidate)
                nxt.append(candidate)
        frontier = nxt
        if not frontier:
            break
    return not remaining


def prune_skeleton_spurs(skeleton: np.ndarray, max_spur_px: int = 3) -> np.ndarray:
    """Remove tiny dead-end barbs that turn smooth curves into junction splits.

    Serif corners and stroke thickenings leave 1-3 px spikes on the medial
    axis.  The tracer treats each spike as its own graph edge, so every letter
    is cut into 3-6 fragments at what is really a degree-2 point.  This pass
    deletes only chains that start at a ``degree == 1`` endpoint and run into a
    ``degree >= 3`` junction within ``max_spur_px`` pixels.  Standalone short
    marks (``.``, ``-``, accents, ``=``) are never touched because they do not
    terminate in a junction, and a junction pixel survives unless removing it
    leaves all of its neighbours connected -- i.e. unless it was only a fake
    degree-3 contact created by the barb touching the stroke diagonally.  A real
    junction (stem on bar, crossing, loop closure) is an articulation point and
    is always kept intact.

    A junction that carries several tiny barbs is protected: each pass keeps the
    longest branches when the junction would otherwise lose its real strokes,
    and the loop re-runs on the updated graph.
    """
    pixels: Set[Pixel] = set(map(tuple, np.argwhere(skeleton)))  # type: ignore[arg-type]
    limit = int(max_spur_px)
    if limit > 0 and pixels:
        for _ in range(limit + 4):  # each pass removes >= 1 pixel: this bound is safe
            degrees = _degree_map(pixels)
            spurs_by_junction: Dict[Pixel, List[List[Pixel]]] = {}
            for pixel in sorted(pixels):
                if degrees[pixel] != 1:
                    continue
                found = _spur_chain(pixel, pixels, degrees, limit)
                if found is None:
                    continue
                junction, chain = found
                spurs_by_junction.setdefault(junction, []).append(chain)
            if not spurs_by_junction:
                break
            removed: Set[Pixel] = set()
            cleared: List[Pixel] = []
            for junction, chains in spurs_by_junction.items():
                real_branches = degrees.get(junction, 0) - len(chains)
                # Never let a junction lose its last two real directions.
                keep = max(0, 2 - real_branches)
                ordered = sorted(chains, key=lambda chain: (-len(chain), chain))
                for chain in ordered[keep:]:
                    removed.update(chain)
                if keep == 0:
                    cleared.append(junction)
            if not removed:
                break
            projected = pixels - removed
            for junction in cleared:
                if junction not in projected:
                    continue
                # A diagonal barb contact makes the pixel it touches a fake
                # degree-3 junction that splits a perfectly straight stroke.  Once
                # the barb is gone, a junction with no stroke of its own (not an
                # articulation point) is dead weight; a genuine junction -- a stem
                # ending on a bar, a crossing, a loop closure -- always survives.
                if _keeps_neighbours_connected(junction, projected):
                    removed.add(junction)
            pixels -= removed
            if not pixels:
                break

    result = np.zeros(np.shape(skeleton), dtype=bool)
    for row, col in pixels:
        result[row, col] = True
    return result


def smooth_polyline(
    points: Sequence[Point],
    iterations: int = 1,
    weight: float = 0.25,
) -> List[Point]:
    """Endpoint-preserving Laplacian smoothing of a pixel-grid polyline.

    Every interior point becomes ``(1 - 2w) * p[i] + w * p[i-1] + w * p[i+1]``
    while the two end points stay byte-identical, so segments that meet at a
    junction never detach.  A closed polyline (``points[0] == points[-1]`` and
    ``len >= 4``) is smoothed seamlessly across its seam instead of pinning the
    duplicated corner.  One or two iterations flatten 45°/90° staircases without
    shrinking real corners the way Chaikin subdivision would.
    """
    pts: List[Point] = [(float(x), float(y)) for x, y in points]
    passes = int(iterations)
    if passes <= 0 or len(pts) < 3:
        return pts
    blend = min(max(float(weight), 0.0), 0.5)
    closed = (
        len(pts) >= 4
        and abs(pts[0][0] - pts[-1][0]) < 1e-12
        and abs(pts[0][1] - pts[-1][1]) < 1e-12
    )
    body = pts[:-1] if closed else pts
    for _ in range(passes):
        size = len(body)
        if size < 3:
            break
        if closed:
            body = [
                (
                    (1.0 - 2.0 * blend) * body[index][0]
                    + blend * body[index - 1][0]
                    + blend * body[(index + 1) % size][0],
                    (1.0 - 2.0 * blend) * body[index][1]
                    + blend * body[index - 1][1]
                    + blend * body[(index + 1) % size][1],
                )
                for index in range(size)
            ]
        else:
            smoothed: List[Point] = [body[0]]
            smoothed.extend(
                (
                    (1.0 - 2.0 * blend) * body[index][0]
                    + blend * body[index - 1][0]
                    + blend * body[index + 1][0],
                    (1.0 - 2.0 * blend) * body[index][1]
                    + blend * body[index - 1][1]
                    + blend * body[index + 1][1],
                )
                for index in range(1, size - 1)
            )
            smoothed.append(body[-1])
            body = smoothed
    if closed:
        return body + [body[0]]
    return body


def _endpoint_tangent(points: Sequence[Point], side: int, chord_mm: float) -> Point:
    """Unit direction pointing *outward* through endpoint ``side`` (``0`` / ``-1``).

    The tangent is measured over a short chord (a few tenths of a millimetre)
    instead of the first 1-px step, so pixel quantisation cannot turn a straight
    hairline into an apparent 45° kink.  Because the vector points out of the
    polyline, it is the direction of travel when the pen passes through that
    endpoint in either orientation.
    """
    count = len(points)
    if count < 2:
        return (0.0, 0.0)
    end = 0 if side == 0 else count - 1
    step = 1 if side == 0 else -1
    cursor = end
    while True:
        nxt = cursor + step
        if nxt < 0 or nxt >= count:
            break
        cursor = nxt
        if math.hypot(
            points[cursor][0] - points[end][0],
            points[cursor][1] - points[end][1],
        ) >= chord_mm:
            break
    dx = points[end][0] - points[cursor][0]
    dy = points[end][1] - points[cursor][1]
    norm = math.hypot(dx, dy)
    if norm < 1e-12:
        return (0.0, 0.0)
    return (dx / norm, dy / norm)


def _angle_deg(first: Point, second: Point) -> float:
    norm = math.hypot(*first) * math.hypot(*second)
    if norm < 1e-12:
        return 180.0
    dot = (first[0] * second[0] + first[1] * second[1]) / norm
    return math.degrees(math.acos(max(-1.0, min(1.0, dot))))


def _pixel_pitch_mm(to_world: Callable[[float, float], Point]) -> float:
    """World-space size of one raster pixel, measured through ``to_world``."""
    try:
        ax, ay = to_world(0.0, 0.0)
        bx, by = to_world(1.0, 0.0)
    except Exception:  # pragma: no cover - defensive: a broken mapper just disables it
        return 0.08
    pitch = math.hypot(bx - ax, by - ay)
    return pitch if pitch > 1e-9 else 0.08


def chain_smooth_paths(
    paths: Sequence[List[Point]],
    *,
    max_gap_mm: float = 0.35,
    max_turn_deg: float = 70.0,
    chord_mm: float = 0.55,
    dedupe_mm: float = 0.08,
    absorb_short_mm: float = 0.0,
    absorb_max_turn_deg: float = 130.0,
    splice_gap_mm: float = 0.25,
) -> List[List[Point]]:
    """Re-join tangent-continuous polyline pairs into single fluid strokes.

    :func:`skeleton_pixel_paths` cuts a stroke at *every* skeleton junction, so
    ``0``/``9``/``U``/``E``/``∑``/``∫`` stutter with a pen lift at each crossing.
    This pass greedily merges the pair with the smallest ``turn_deg + 40 * gap``
    cost among all endpoint pairs that are ``<= max_gap_mm`` apart and whose
    tangent continuation turns by at most ``max_turn_deg``: exact touching
    junctions with straight continuation chain first, small hairline gaps are
    only bridged afterwards.

    Ends closer than ``dedupe_mm`` share one junction point (deduplicated);
    slightly wider breaks are joined by a straight micro-bridge.  Every branch
    that is not chained stays as its own clean polyline, so no geometry is lost.

    ``absorb_short_mm`` adds two extra rules for the residue a junction cluster
    leaves behind.  A *touching* fragment no longer than that may also be absorbed
    up to ``absorb_max_turn_deg``, and a short stub whose free end rests against the
    *interior* of another stroke (within ``splice_gap_mm``) is spliced in as an
    out-and-back spike.  Neither adds ink -- the stub is already on the neighbour --
    they only delete a pen lift.  Longer real branches (a ``t`` crossbar, a fraction
    bar) never qualify, and these joins are ranked behind every smooth continuation
    by the same cost.
    """
    chains: List[List[Point]] = [
        [(float(x), float(y)) for x, y in path]
        for path in paths
        if path and len(path) >= 2
    ]
    if len(chains) < 2:
        return chains
    gap_limit = float(max_gap_mm)
    turn_limit = float(max_turn_deg)
    absorb_mm = float(absorb_short_mm)
    absorb_turn = float(absorb_max_turn_deg)
    if gap_limit <= 0.0:
        return chains

    live = [True] * len(chains)
    lengths = [polyline_length(chain) for chain in chains]
    counter = len(chains)
    sequence = 0
    heap: List[Tuple[float, int, int, int, int, int, int]] = []

    def register(index: int) -> None:
        """Queue every admissible join between ``index`` and the live chains."""
        for other in range(len(chains)):
            if other == index or not live[other]:
                continue
            _push_pair(index, other)

    def _join_turn(first: int, side_first: int, second: int, side_second: int, pa: Point, pb: Point, gap: float) -> float:
        out_first = _endpoint_tangent(chains[first], side_first, chord_mm)
        out_second = _endpoint_tangent(chains[second], side_second, chord_mm)
        if out_first == (0.0, 0.0) or out_second == (0.0, 0.0):
            return -1.0
        away_second = (-out_second[0], -out_second[1])
        if gap <= dedupe_mm:
            return _angle_deg(out_first, away_second)
        bridge = (pb[0] - pa[0], pb[1] - pa[1])
        return max(_angle_deg(out_first, bridge), _angle_deg(bridge, away_second))

    def _push_pair(first: int, second: int) -> None:
        nonlocal sequence
        a0, a1 = chains[first][0], chains[first][-1]
        b0, b1 = chains[second][0], chains[second][-1]
        # (side of ``first`` used, side of ``second`` used, joint point pair).
        # ``first`` is traversed into its joint endpoint and ``second`` leaves
        # its joint endpoint, so the merge reverses whichever chain has the joint
        # at its start / end respectively.
        options = (
            (-1, 0, a1, b0),
            (-1, -1, a1, b1),
            (0, 0, a0, b0),
            (0, -1, a0, b1),
        )
        touch_absorb = absorb_mm > 0.0 and min(lengths[first], lengths[second]) <= absorb_mm
        for side_first, side_second, pa, pb in options:
            gap = math.hypot(pb[0] - pa[0], pb[1] - pa[1])
            if gap > gap_limit:
                continue
            turn = _join_turn(first, side_first, second, side_second, pa, pb, gap)
            if turn < 0.0:
                continue
            if turn > turn_limit:
                if not (touch_absorb and gap <= dedupe_mm and turn <= absorb_turn):
                    continue
            sequence += 1
            heapq.heappush(
                heap,
                (
                    turn + 40.0 * gap,
                    sequence,
                    first,
                    second,
                    side_first,
                    side_second,
                    1 if gap <= dedupe_mm else 0,
                ),
            )

    for index in range(len(chains)):
        register(index)

    while heap:
        _cost, _seq, first, second, side_first, side_second, _fuse = heapq.heappop(heap)
        if not live[first] or not live[second] or first == second:
            continue
        # Re-measure: a chain may have grown since the pair was queued, and the
        # joint may no longer be close / straight enough.
        pa = chains[first][-1] if side_first == -1 else chains[first][0]
        pb = chains[second][0] if side_second == 0 else chains[second][-1]
        gap = math.hypot(pb[0] - pa[0], pb[1] - pa[1])
        if gap > gap_limit:
            continue
        fuse = gap <= dedupe_mm
        turn = _join_turn(first, side_first, second, side_second, pa, pb, gap)
        if turn < 0.0:
            continue
        if turn > turn_limit and not (
            fuse and absorb_mm > 0.0
            and min(lengths[first], lengths[second]) <= absorb_mm
            and turn <= absorb_turn
        ):
            continue

        merged = list(chains[first])
        if side_first == 0:
            merged.reverse()
        tail = list(chains[second])
        if side_second == -1:
            tail.reverse()
        merged.extend(tail[1:] if fuse else tail)

        live[first] = False
        live[second] = False
        chains.append(merged)
        lengths.append(polyline_length(merged))
        live.append(True)
        new_index = counter
        counter += 1
        register(new_index)

    result = [chains[index] for index in range(len(chains)) if live[index]]
    if absorb_mm > 0.0:
        result = _splice_touching_residue(result, absorb_mm, splice_gap_mm)
    # Deterministic output order (top-to-bottom, left-to-right by first point).
    return sorted(result, key=lambda chain: (chain[0][1], chain[0][0], chain[-1][0]))


def _splice_touching_residue(
    chains: List[List[Point]],
    absorb_mm: float,
    splice_gap_mm: float,
) -> List[List[Point]]:
    """Fold a short residue into the interior of the stroke it rests against.

    A junction cluster leaves stubs whose free end sits on the *middle* of a
    neighbouring stroke, so no end-to-end chain can ever reach them and each one
    costs a pen lift.  Splicing such a stub into its host as an out-and-back spike
    removes the lift and keeps every pixel of ink: the pen simply travels the stub
    twice, which a 0.45 mm pen cannot show.

    Only stubs no longer than ``absorb_mm`` whose free end is within
    ``splice_gap_mm`` of an interior host vertex are folded, and each fold strictly
    reduces the number of polylines, so the pass terminates.
    """
    working = [list(chain) for chain in chains]
    tolerance = max(float(splice_gap_mm), 1e-6)
    guard = len(working)
    while guard:
        guard -= 1
        # Grid of every interior vertex, keyed by a cell of size ``tolerance``.
        cell = tolerance
        grid: Dict[Tuple[int, int], List[Tuple[int, int]]] = {}
        for chain_index, chain in enumerate(working):
            if chain is None:
                continue
            for vertex in range(1, len(chain) - 1):  # interior vertices only
                key = (int(math.floor(chain[vertex][0] / cell)), int(math.floor(chain[vertex][1] / cell)))
                grid.setdefault(key, []).append((chain_index, vertex))
        folded = False
        for stub_index, stub in enumerate(working):
            if stub is None or len(stub) < 2:
                continue
            if polyline_length(stub) > absorb_mm:
                continue
            best: Optional[Tuple[float, int, int, int]] = None
            for end_index, side in ((0, 0), (len(stub) - 1, -1)):
                end = stub[end_index]
                key = (int(math.floor(end[0] / cell)), int(math.floor(end[1] / cell)))
                for bucket in ((key[0] + dx, key[1] + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)):
                    for host_index, vertex in grid.get(bucket, ()):
                        if host_index == stub_index:
                            continue
                        host = working[host_index]
                        if host is None:
                            continue
                        distance = math.hypot(end[0] - host[vertex][0], end[1] - host[vertex][1])
                        if distance > tolerance:
                            continue
                        if best is None or distance < best[0]:
                            best = (distance, host_index, vertex, side)
            if best is None:
                continue
            _, host_index, vertex, side = best
            host = working[host_index]
            # ``branch`` must start at the stub's *joint* end so the pen walks
            # host -> stub tip -> back to the joint -> host, never across the page.
            branch = list(stub) if side == 0 else list(reversed(stub))
            # No point is moved: the pen bridges onto the stub's free end, traces
            # it, retraces back and resumes the host, so the only "new" ink is the
            # sub-pixel bridge which the following segment already covers.
            working[host_index] = (
                host[: vertex + 1]
                + branch
                + branch[-2::-1]
                + [host[vertex]]
                + host[vertex + 1 :]
            )
            working[stub_index] = None
            folded = True
            break
        if not folded:
            break
    return [chain for chain in working if chain is not None and len(chain) >= 2]


def _connected_labels(mask: np.ndarray) -> Tuple[np.ndarray, int]:
    """8-connected component labels (pure NumPy flood fill, no SciPy needed)."""
    rows, cols = mask.shape
    labels = np.zeros((rows, cols), dtype=np.int32)
    current = 0
    stack: List[Pixel] = []
    for start_row in range(rows):
        for start_col in range(cols):
            if not mask[start_row, start_col] or labels[start_row, start_col]:
                continue
            current += 1
            labels[start_row, start_col] = current
            stack.append((start_row, start_col))
            while stack:
                row, col = stack.pop()
                for dy, dx in _NEIGHBOUR_OFFSETS:
                    neighbour = (row + dy, col + dx)
                    if neighbour[0] < 0 or neighbour[0] >= rows:
                        continue
                    if neighbour[1] < 0 or neighbour[1] >= cols:
                        continue
                    if mask[neighbour] and not labels[neighbour]:
                        labels[neighbour] = current
                        stack.append(neighbour)
    return labels, current


def _bridge_hairline_breaks(binary: np.ndarray) -> np.ndarray:
    """One gentle pass that reconnects *broken* hairlines only.

    A pixel is added when ink sits directly opposite it (horizontally, vertically
    or along either diagonal) **and** those two ink pixels belong to different
    connected components.  Restricting the fill to genuine breaks means an
    already-continuous stroke is never thickened (thickening is what makes
    ``skeletonize`` sprout extra junctions and *more* fragments), while a hairline
    that the threshold chopped in two is welded back together.  Characters that
    are separate components stay separate, so nothing is ever merged across a
    glyph gap.
    """
    mask = np.asarray(binary, dtype=bool)
    if mask.ndim != 2 or not mask.any():
        return mask.astype(bool)
    rows, cols = mask.shape
    padded = np.pad(mask, 1, mode="constant", constant_values=False)
    core = padded[1 : 1 + rows, 1 : 1 + cols]
    left = padded[1 : 1 + rows, 0:cols]
    right = padded[1 : 1 + rows, 2 : 2 + cols]
    up = padded[0:rows, 1 : 1 + cols]
    down = padded[2 : 2 + rows, 1 : 1 + cols]
    up_left = padded[0:rows, 0:cols]
    up_right = padded[0:rows, 2 : 2 + cols]
    down_left = padded[2 : 2 + rows, 0:cols]
    down_right = padded[2 : 2 + rows, 2 : 2 + cols]
    opposing = (left & right) | (up & down) | (up_left & down_right) | (up_right & down_left)
    opposing &= ~core
    if not opposing.any():
        return mask.copy()
    labels, _count = _connected_labels(mask)
    padded_labels = np.pad(labels, 1, mode="constant", constant_values=0)
    pairs = (
        (padded_labels[1 : 1 + rows, 0:cols], padded_labels[1 : 1 + rows, 2 : 2 + cols], left & right),
        (padded_labels[0:rows, 1 : 1 + cols], padded_labels[2 : 2 + rows, 1 : 1 + cols], up & down),
        (padded_labels[0:rows, 0:cols], padded_labels[2 : 2 + rows, 2 : 2 + cols], up_left & down_right),
        (padded_labels[0:rows, 2 : 2 + cols], padded_labels[2 : 2 + rows, 0:cols], up_right & down_left),
    )
    bridge = np.zeros((rows, cols), dtype=bool)
    for first, second, hit in pairs:
        bridge |= hit & (first != second) & (first > 0) & (second > 0)
    if not bridge.any():
        return mask.copy()
    return mask | bridge


def _numpy_erosion_boundary(binary: np.ndarray) -> np.ndarray:
    """Pure-NumPy 3x3 erosion boundary fallback for :func:`skeletonize_and_trace`.

    Used only when neither ``skimage.morphology.skeletonize`` nor
    ``scipy.ndimage.binary_erosion`` can be imported (e.g. a broken/BLAS-less
    SciPy DLL stack).  ``binary - erode(binary)`` keeps the outermost dark
    pixel ring, which the tracer turns into usable monoline contours.
    """
    padded = np.pad(binary.astype(bool), 1, mode="constant", constant_values=False)
    rows, cols = binary.shape
    eroded = np.ones((rows, cols), dtype=bool)
    for dy, dx in _NEIGHBOUR_OFFSETS:
        eroded &= padded[1 + dy : 1 + dy + rows, 1 + dx : 1 + dx + cols]
    return binary.astype(bool) & ~eroded


def skeletonize_and_trace(
    image: np.ndarray,
    to_world: Callable[[float, float], Point],
    dark_threshold: float = 0.65,
    min_component_px: int = 2,
    min_length_mm: float = 0.0,
    simplify_tolerance_mm: float = 0.0,
    *,
    close_gaps: bool = False,
    prune_spur_px: int = 0,
    smooth_iterations: int = 0,
    chain_junctions: bool = False,
    chain_max_gap_mm: float = 0.35,
    chain_max_turn_deg: float = 70.0,
    chain_absorb_short_mm: float = 0.0,
) -> List[List[Point]]:
    """Binarise a grayscale crop, skeletonise it and trace to polylines.

    The six positional/named arguments keep their historical meaning and
    defaults, so existing callers are unaffected.  The keyword-only continuity
    knobs add, in pipeline order:

    ``close_gaps``
        one gentle 1-px hairline reconnect on the binary mask before
        skeletonisation (fixes broken Computer Modern thin strokes);
    ``prune_spur_px``
        remove dead-end barbs of at most this many pixels (:code:`0` = off);
    ``smooth_iterations``
        Laplacian smoothing passes applied *before* RDP simplification;
    ``chain_junctions``
        re-join tangent-continuous fragments (and bridge ``chain_max_gap_mm``
        hairline breaks up to ``chain_max_turn_deg`` of turn) BEFORE the final
        ``min_length_mm`` filter, so two short halves of one long stroke are not
        thrown away before they can be merged;
    ``chain_absorb_short_mm``
        additionally absorb a *touching* residue no longer than this into its
        neighbour (see :func:`chain_smooth_paths`); ``0`` keeps the strict
        tangent-only behaviour.
    """
    binary = binarize_dark(image, dark_threshold, min_component_px)
    if not binary.any():
        return []
    if close_gaps:
        binary = _bridge_hairline_breaks(binary)
    try:
        from skimage.morphology import skeletonize as sk_skeletonize

        skeleton = sk_skeletonize(binary)
    except Exception:  # pragma: no cover - optional dependency chain
        try:
            from scipy.ndimage import binary_erosion

            skeleton = binary & ~binary_erosion(binary)
        except Exception:
            # Pure-NumPy fallback: 3x3 erosion used as a boundary detector.
            # It keeps the outermost dark ring (a "thin" approximation of the
            # ink boundary) and never raises, so a host without a working
            # scikit-image / SciPy DLL stack still gets usable strokes.
            skeleton = _numpy_erosion_boundary(binary)
    if prune_spur_px > 0:
        skeleton = prune_skeleton_spurs(skeleton, max_spur_px=prune_spur_px)

    if not chain_junctions and smooth_iterations <= 0:
        return trace_skeleton(
            skeleton,
            to_world,
            min_length_mm=min_length_mm,
            simplify_tolerance_mm=simplify_tolerance_mm,
        )

    # Continuity path: trace raw edges, smooth, chain, and only then simplify
    # and length-filter, so short fragments can still merge into long strokes.
    polylines = trace_skeleton(skeleton, to_world)
    if smooth_iterations > 0:
        polylines = [smooth_polyline(points, iterations=smooth_iterations) for points in polylines]
    if chain_junctions:
        # Two neighbouring pixel centres *are* the same junction on an
        # 8-connected skeleton, so the "touching" tolerance has to scale with the
        # raster pitch; the neutral 0.08 mm default is below one pixel at 220 dpi.
        touch_mm = min(2.0 * _pixel_pitch_mm(to_world), 0.5 * chain_max_gap_mm)
        polylines = chain_smooth_paths(
            polylines,
            max_gap_mm=chain_max_gap_mm,
            max_turn_deg=chain_max_turn_deg,
            absorb_short_mm=chain_absorb_short_mm,
            dedupe_mm=touch_mm,
            splice_gap_mm=touch_mm,
        )
    result: List[List[Point]] = []
    for points in polylines:
        if simplify_tolerance_mm > 0:
            points = rdp(points, simplify_tolerance_mm)
        if len(points) < 2:
            continue
        if polyline_length(points) < min_length_mm:
            continue
        result.append(points)
    return result
