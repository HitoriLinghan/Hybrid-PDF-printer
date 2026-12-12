"""Raster skeletonisation and 8-connected skeleton tracing helpers.

Shared by the handwriting raster fallback, the formula in-place monoliniser and
the embedded-image vectoriser.  The tracer keeps *every* skeleton branch: it
turns the medial-axis pixel graph into edges between endpoints / junctions,
which is lossless with respect to the skeleton even where strokes cross.
"""

from __future__ import annotations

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
) -> List[List[Point]]:
    """Binarise a grayscale crop, skeletonise it and trace to polylines."""
    binary = binarize_dark(image, dark_threshold, min_component_px)
    if not binary.any():
        return []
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
    return trace_skeleton(
        skeleton,
        to_world,
        min_length_mm=min_length_mm,
        simplify_tolerance_mm=simplify_tolerance_mm,
    )
