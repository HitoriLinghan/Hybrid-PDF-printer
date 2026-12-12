"""Formula stroke-continuity tests: no choppy pen lifts, no lost ink.

Covers the four continuity helpers added to :mod:`src.skeleton_utils`
(:func:`prune_skeleton_spurs`, :func:`smooth_polyline`,
:func:`chain_smooth_paths` and the ``close_gaps`` reconnect pass), the wiring of
the new ``FormulaConfig`` knobs, and the end-to-end effect on the real sample
PDFs (>= 30 % fewer pen lifts with total ink preserved).
"""

from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import List, Sequence, Tuple

import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.formula_engine import FormulaEngine, extract_text_spans  # noqa: E402
from src.models import FormulaConfig, load_pipeline_config  # noqa: E402
from src.path_optimizer import merge_polylines, simplify_polylines  # noqa: E402
from src.skeleton_utils import (  # noqa: E402
    chain_smooth_paths,
    polyline_length,
    prune_skeleton_spurs,
    skeleton_pixel_paths,
    skeletonize_and_trace,
    smooth_polyline,
    trace_skeleton,
)
from src.vector_raster_engine import extract_drawings  # noqa: E402

Point = Tuple[float, float]

TAYLOR_PDF = PROJECT_ROOT / "samples" / "taylor_single_formula.pdf"
DEMO_PDF = PROJECT_ROOT / "samples" / "demo_mixed_report.pdf"

_IDENT = lambda x, y: (float(x), float(y))  # noqa: E731


# ---------------------------------------------------------------------------
# prune_skeleton_spurs
# ---------------------------------------------------------------------------
def test_prune_removes_barb_and_restores_one_continuous_line() -> None:
    """A 2-px dead-end barb off a straight line must collapse it back to ONE edge."""
    skeleton = np.zeros((11, 21), dtype=bool)
    skeleton[5, 2:19] = True       # the stroke
    skeleton[3:5, 8] = True        # 2-px dead-end barb touching it

    before = skeleton_pixel_paths(skeleton)
    pruned = prune_skeleton_spurs(skeleton, max_spur_px=3)
    after = skeleton_pixel_paths(pruned)

    assert len(before) >= 3, "the barb must really fragment the line first"
    assert len(after) == 1, f"expected one clean line, got {after}"
    # The surviving edge is the whole horizontal stroke, nothing shortened.
    assert {(5, c) for c in range(2, 19)} == set(after[0])
    # And the barb pixels are the only thing removed.
    assert not pruned[3, 8] and not pruned[4, 8]
    assert int(skeleton.sum()) - int(pruned.sum()) == 2


def test_prune_keeps_standalone_short_dash() -> None:
    """A free-standing 3-px mark (``.``, ``-``, accent) is never a spur."""
    dash = np.zeros((9, 9), dtype=bool)
    dash[4, 2:5] = True
    assert np.array_equal(prune_skeleton_spurs(dash, max_spur_px=3), dash)

    dot = np.zeros((5, 5), dtype=bool)
    dot[2, 2] = True
    assert np.array_equal(prune_skeleton_spurs(dot, max_spur_px=3), dot)


def test_prune_preserves_real_junctions_and_crossings() -> None:
    """A stem that really ends on a bar, and an X crossing, keep every pixel."""
    tee = np.zeros((21, 21), dtype=bool)
    tee[10, 2:19] = True           # bar
    tee[3:11, 10] = True           # 7-px stem -> a real branch, not a barb
    assert np.array_equal(prune_skeleton_spurs(tee, max_spur_px=3), tee)

    cross = np.zeros((15, 15), dtype=bool)
    for i in range(2, 13):
        cross[i, i] = True
        cross[i, 14 - i] = True
    assert np.array_equal(prune_skeleton_spurs(cross, max_spur_px=3), cross)


def test_prune_is_disabled_for_non_positive_length() -> None:
    skeleton = np.zeros((11, 21), dtype=bool)
    skeleton[5, 2:19] = True
    skeleton[3:5, 8] = True
    assert np.array_equal(prune_skeleton_spurs(skeleton, max_spur_px=0), skeleton)


# ---------------------------------------------------------------------------
# smooth_polyline
# ---------------------------------------------------------------------------
def test_smooth_polyline_flattens_staircase_and_pins_endpoints() -> None:
    """45°/90° grid staircases relax, while the ends stay byte-identical."""
    staircase: List[Point] = []
    for step in range(16):
        staircase.append((float(step // 2), float(step)))

    smoothed = smooth_polyline(staircase, iterations=1, weight=0.25)

    assert smoothed[0] == staircase[0]
    assert smoothed[-1] == staircase[-1]
    assert len(smoothed) == len(staircase)
    # The zig-zag amplitude (deviation from the straight chord) must shrink.
    def wobble(points: Sequence[Point]) -> float:
        x0, y0 = points[0]
        x1, y1 = points[-1]
        span = math.hypot(x1 - x0, y1 - y0)
        total = 0.0
        for x, y in points[1:-1]:
            total += abs((x1 - x0) * (y0 - y) - (y1 - y0) * (x0 - x)) / span
        return total

    assert wobble(smoothed) < wobble(staircase) * 0.8
    # Smoothing never lengthens the pen path.
    assert polyline_length(smoothed) <= polyline_length(staircase)


def test_smooth_polyline_closes_seam_and_honours_iteration_count() -> None:
    square: List[Point] = [(0.0, 0.0), (4.0, 0.0), (4.0, 4.0), (0.0, 4.0), (0.0, 0.0)]
    loop = [(float(x), float(y)) for x, y in square]
    for index in range(1, 5):          # subdivide one side -> a seam corner
        loop.insert(index, (float(index), 0.0))
    loop[-1] = loop[0]

    smoothed = smooth_polyline(loop, iterations=1)
    assert smoothed[0] == smoothed[-1], "a closed polyline stays closed"
    assert len(smoothed) == len(loop)
    # No interior vertex may move while its own neighbours stay still.
    assert smoothed != loop
    assert smooth_polyline(loop, iterations=0) == [(float(x), float(y)) for x, y in loop]


# ---------------------------------------------------------------------------
# chain_smooth_paths
# ---------------------------------------------------------------------------
def test_chain_merges_t_junction_into_two_strokes_without_losing_geometry() -> None:
    """``[left, right, stem]`` -> the two collinear arms become ONE stroke."""
    left: List[Point] = [(2.0 + i, 10.0) for i in range(9)]      # -> (10, 10)
    right: List[Point] = [(10.0 + i, 10.0) for i in range(9)]    # (10, 10) ->
    stem: List[Point] = [(10.0, 10.0 - i) for i in range(8)]     # (10, 10) -> (10, 3)
    originals = [left, right, stem]

    chained = chain_smooth_paths([left, right, stem], max_gap_mm=0.35, max_turn_deg=70.0)

    assert len(chained) == 2, f"3 strokes must become 2, got {chained}"
    lengths = sorted(round(polyline_length(path)) for path in chained)
    assert lengths == [7.0, 16.0], lengths          # stem untouched, bar welded
    # Zero lost geometry: every input point is still present somewhere.
    drawn = {point for path in chained for point in path}
    for path in originals:
        assert set(path) <= drawn
    # The welded bar is a single pen-down movement, in one direction.
    bar = max(chained, key=polyline_length)
    assert bar[0][0] < bar[-1][0]
    assert all(abs(bar[i + 1][1] - bar[i][1]) < 1e-9 for i in range(len(bar) - 1))


def test_chain_bridges_tiny_colinear_break_but_keeps_perpendicular_apart() -> None:
    a: List[Point] = [(0.0, 0.0), (0.5, 0.0), (1.0, 0.0)]
    b: List[Point] = [(1.25, 0.0), (1.75, 0.0), (2.25, 0.0)]       # 0.25mm break
    c: List[Point] = [(1.0, 1.5), (1.0, 2.5), (1.0, 3.5)]          # far + perpendicular
    d: List[Point] = [(3.0, 0.0), (3.5, 0.0), (4.0, 0.0)]          # 1.75mm away
    e: List[Point] = [(1.0, 0.0), (1.0, 1.0), (1.0, 2.0)]          # touching, 90° turn

    chained = chain_smooth_paths(
        [a, b, c, d, e], max_gap_mm=0.35, max_turn_deg=70.0, dedupe_mm=0.08
    )
    merged = [path for path in chained if len(path) >= 4]
    assert len(merged) == 1, f"exactly the collinear break should close: {chained}"
    welded = merged[0]
    assert polyline_length(welded) == pytest.approx(2.25, abs=1e-9)
    assert (1.0, 0.0) in welded and (1.25, 0.0) in welded, "micro-bridge keeps both ends"
    # Nothing else got glued: the perpendicular / distant strokes stay separate.
    assert len(chained) == 4
    for path in chained:
        assert path is welded or len(path) == 3


def test_chain_prefers_straight_continuation_over_a_wider_gap() -> None:
    """Priority = ``turn_deg + 40 * gap``: touching + straight chains first."""
    straight: List[Point] = [(0.0, 0.0), (1.0, 0.0), (2.0, 0.0)]
    along: List[Point] = [(2.0, 0.0), (3.0, 0.0), (4.0, 0.0)]          # gap 0, turn 0
    hook: List[Point] = [(2.2, 0.0), (2.2, 1.0), (2.2, 2.0)]           # gap .2, turn 90

    chained = chain_smooth_paths([straight, along, hook], max_gap_mm=0.35, max_turn_deg=100.0)
    longest = max(chained, key=polyline_length)
    assert polyline_length(longest) == pytest.approx(4.0, abs=1e-9)
    assert len(chained) == 2


def test_chain_never_drops_a_branch() -> None:
    paths: List[List[Point]] = [
        [(0.0, 0.0), (1.0, 0.0)],
        [(50.0, 50.0), (51.0, 50.0)],
        [(80.0, 10.0), (80.0, 11.0)],
    ]
    chained = chain_smooth_paths(paths)
    assert len(chained) == 3
    drawn = {point for path in chained for point in path}
    assert {p for path in paths for p in path} <= drawn


# ---------------------------------------------------------------------------
# skeletonize_and_trace: backwards compatibility + new switches
# ---------------------------------------------------------------------------
def test_skeletonize_and_trace_defaults_are_unchanged() -> None:
    """The legacy positional call must behave exactly as before."""
    image = np.full((24, 40), 255, dtype=np.uint8)
    image[10:14, 4:36] = 0                 # a dark horizontal bar
    image[4:20, 18:22] = 0                 # crossing it

    legacy = skeletonize_and_trace(image, _IDENT, 0.65, 2, 0.0, 0.0)
    explicit = skeletonize_and_trace(
        image,
        _IDENT,
        dark_threshold=0.65,
        min_component_px=2,
        min_length_mm=0.0,
        simplify_tolerance_mm=0.0,
    )
    untouched = skeletonize_and_trace(
        image,
        _IDENT,
        0.65,
        2,
        0.0,
        0.0,
        close_gaps=False,
        prune_spur_px=0,
        smooth_iterations=0,
        chain_junctions=False,
    )
    assert legacy == explicit == untouched
    assert len(legacy) >= 4, "every branch of the crossing must survive"

    # trace_skeleton itself is untouched by the new helpers.
    skeleton = np.zeros((21, 21), dtype=bool)
    skeleton[10, 2:19] = True
    skeleton[2:19, 10] = True
    paths = trace_skeleton(skeleton, _IDENT)
    endpoints = {paths[index][0] for index in range(len(paths))} | {
        paths[index][-1] for index in range(len(paths))
    }
    assert {(2.0, 10.0), (18.0, 10.0), (10.0, 2.0), (10.0, 18.0)} <= endpoints


def test_continuity_switches_reduce_fragment_count() -> None:
    """Same raster: turning the switches on must chain without dropping ink."""
    image = np.full((40, 60), 255, dtype=np.uint8)
    for offset in range(0, 40, 3):        # a broken diagonal hairline
        image[offset, 10 + offset // 3] = 0
        image[offset, 11 + offset // 3] = 0
    image[30:33, 20:50] = 0
    image[10:35, 34:37] = 0

    plain = skeletonize_and_trace(image, _IDENT, 0.65, 1, 0.3, 0.05)
    smooth = skeletonize_and_trace(
        image,
        _IDENT,
        0.65,
        1,
        0.3,
        0.05,
        close_gaps=True,
        prune_spur_px=3,
        smooth_iterations=1,
        chain_junctions=True,
        chain_max_gap_mm=0.35,
        chain_max_turn_deg=72.0,
        chain_absorb_short_mm=2.0,
    )
    assert len(smooth) < len(plain)
    assert polyline_length([p for path in smooth for p in path]) > 0
    assert sum(polyline_length(path) for path in smooth) >= sum(
        polyline_length(path) for path in plain
    ) * 0.9, "chaining must not throw the ink away"
    assert max(len(path) for path in smooth) > max(len(path) for path in plain)


# ---------------------------------------------------------------------------
# Config plumbing
# ---------------------------------------------------------------------------
def test_formula_config_continuity_defaults() -> None:
    config = FormulaConfig()
    assert config.binary_threshold == 0.74
    assert config.min_polyline_length_mm == 0.35
    assert config.close_hairline_gaps is True
    assert config.prune_spur_px == 3
    assert config.smooth_iterations == 1
    assert config.chain_junctions is True
    assert config.chain_max_gap_mm == pytest.approx(0.35)
    assert config.chain_max_turn_deg == pytest.approx(72.0)
    assert config.chain_absorb_short_mm >= 0.0

    loaded = load_pipeline_config().formula
    assert loaded.binary_threshold == pytest.approx(config.binary_threshold)
    assert loaded.chain_junctions is True
    assert loaded.prune_spur_px == config.prune_spur_px
    assert loaded.smooth_iterations == config.smooth_iterations
    assert loaded.min_polyline_length_mm == pytest.approx(config.min_polyline_length_mm)


# ---------------------------------------------------------------------------
# Real PDFs
# ---------------------------------------------------------------------------
def _analyse(pdf: Path, page_index: int, **overrides):
    import fitz

    config = load_pipeline_config().formula
    for key, value in overrides.items():
        setattr(config, key, value)
    doc = fitz.open(str(pdf))
    try:
        page = doc[page_index]
        return FormulaEngine(config).analyze(
            page, extract_text_spans(page), extract_drawings(page)
        )
    finally:
        doc.close()


def _metrics(result) -> Tuple[int, int, float, int, float]:
    lengths = sorted(polyline.length for polyline in result.polylines if len(polyline.points) > 1)
    merged = simplify_polylines(merge_polylines(result.polylines, 0.15), 0.05)
    merged_lengths = sorted(
        polyline.length for polyline in merged if len(polyline.points) > 1
    )
    return (
        len(result.polylines),
        len(merged),
        merged_lengths[len(merged_lengths) // 2] if merged_lengths else 0.0,
        sum(1 for value in merged_lengths if value < 1.5),
        sum(merged_lengths),
    )


OFF = dict(chain_junctions=False, prune_spur_px=0)


@pytest.mark.skipif(not TAYLOR_PDF.is_file(), reason="taylor_single_formula.pdf missing")
def test_taylor_formula_gets_at_least_30_percent_fewer_pen_lifts() -> None:
    before = _analyse(TAYLOR_PDF, 0, **OFF)
    after = _analyse(TAYLOR_PDF, 0)

    before_engine, before_pl, before_med, before_small, before_ink = _metrics(before)
    after_engine, after_pl, after_med, after_small, after_ink = _metrics(after)

    assert after_engine <= before_engine * 0.70, (
        f"engine pen lifts {before_engine} -> {after_engine} (need >= 30% fewer)"
    )
    assert after_pl <= before_pl * 0.70, f"optimised pen lifts {before_pl} -> {after_pl}"
    assert after_med > before_med * 1.5, f"median stroke must get longer: {before_med} -> {after_med}"
    assert after_small < before_small, "fewer sub-1.5mm fragments"
    assert after_ink >= before_ink * 0.97, f"ink lost: {before_ink:.1f} -> {after_ink:.1f}"
    assert len(after.regions) == len(before.regions), "no formula region may disappear"


@pytest.mark.skipif(not DEMO_PDF.is_file(), reason="demo_mixed_report.pdf missing")
def test_demo_page3_pen_lifts_drop_while_every_formula_survives() -> None:
    before = _analyse(DEMO_PDF, 2, **OFF)
    after = _analyse(DEMO_PDF, 2)

    before_engine, before_pl, _, before_small, before_ink = _metrics(before)
    after_engine, after_pl, _, after_small, after_ink = _metrics(after)

    assert after_engine <= before_engine * 0.70, (
        f"engine pen lifts {before_engine} -> {after_engine}"
    )
    assert after_pl <= before_pl * 0.70, f"optimised pen lifts {before_pl} -> {after_pl}"
    assert after_small < before_small
    assert after_ink >= before_ink * 0.97, f"ink lost: {before_ink:.1f} -> {after_ink:.1f}"
    # The regression contract from test_formula_overlap_fix stays satisfied.
    assert after_ink >= 90.0, f"page 3 formula ink too small: {after_ink:.1f}mm"
    assert after.stats["consumed_drawings"] >= 1
    assert len(after.regions) >= 1


@pytest.mark.skipif(not DEMO_PDF.is_file(), reason="demo_mixed_report.pdf missing")
def test_direct_print_path_shares_the_continuity_knobs() -> None:
    """原样直打 must chain exactly like the formula engine does."""
    from src.pdf_pipeline import _render_direct_text_spans
    import fitz

    doc = fitz.open(str(DEMO_PDF))
    try:
        page = doc[1]
        spans = [span for span in extract_text_spans(page) if span.text.strip()][:6]
        assert spans
        config = load_pipeline_config()
        chained = _render_direct_text_spans(page, spans, config)[0]
        config.formula.chain_junctions = False
        config.formula.prune_spur_px = False or 0
        config.formula.smooth_iterations = 0
        config.formula.chain_absorb_short_mm = 0.0
        plain = _render_direct_text_spans(page, spans, config)[0]
    finally:
        doc.close()

    assert chained and plain, "direct print must still trace every span"
    assert len(chained) < len(plain), f"{len(plain)} -> {len(chained)} strokes"
    assert sum(polyline.length for polyline in chained) >= sum(
        polyline.length for polyline in plain
    ) * 0.9
