"""Regression tests for the Chinese-prose / inline-math overlap fix.

The bug: ``FormulaEngine._cluster`` merged separate inline math runs across
Chinese body text into giant rectangles, and ``_render_region`` rasterised the
whole clip (including non-consumed CJK spans), so Chinese text was rendered
twice -- once as handwriting and once as formula strokes.

This module deliberately avoids importing Pillow / SciPy / scikit-image: it only
needs PyMuPDF, NumPy and ``src.formula_engine``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import fitz
import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.formula_engine import (  # noqa: E402
    FormulaEngine,
    TextSpan,
    _box_hits_barrier,
    _has_cjk,
    extract_text_spans,
)
from src.models import (  # noqa: E402
    BBox,
    bbox_intersection,
    load_pipeline_config,
)
from src.vector_raster_engine import PT_TO_MM, extract_drawings  # noqa: E402

CONFIG = load_pipeline_config()
DEMO_PDF = PROJECT_ROOT / "samples" / "demo_mixed_report.pdf"
TAYLOR_PDF = PROJECT_ROOT / "samples" / "taylor_single_formula.pdf"

_CJK_FONT_CANDIDATES = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhl.ttc",
    "C:/Windows/Fonts/simsun.ttc",
    "C:/Windows/Fonts/simhei.ttf",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _mm(value: float) -> float:
    """Millimetres -> PDF points."""
    return value / PT_TO_MM


def _cjk_font() -> Optional[str]:
    for candidate in _CJK_FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def _box_area(box: Optional[BBox]) -> float:
    if box is None:
        return 0.0
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _cjk_spans(engine: FormulaEngine, spans: Sequence[TextSpan]) -> List[TextSpan]:
    return [s for s in spans if _has_cjk(s.text) and not engine.is_math_span(s)]


def _overlap_area(a: BBox, b: BBox) -> float:
    return _box_area(bbox_intersection(a, b))


def _make_xelatex_style_pdf(path: Path, font_file: str) -> None:
    """Build a small XeLaTeX look-alike page (CJK + prose numerals + math)."""
    doc = fitz.open()
    page = doc.new_page(width=_mm(210), height=_mm(297))
    page.insert_font(fontname="cjk", fontfile=font_file)

    def cjk(x_mm: float, baseline_mm: float, text: str, size: float = 10.0) -> None:
        page.insert_text(
            (_mm(x_mm), _mm(baseline_mm)), text, fontname="cjk", fontsize=size
        )

    def latin(
        x_mm: float, baseline_mm: float, text: str, size: float = 10.0
    ) -> None:
        page.insert_text(
            (_mm(x_mm), _mm(baseline_mm)), text, fontname="helv", fontsize=size
        )

    def math(
        x_mm: float, baseline_mm: float, text: str, size: float = 10.0
    ) -> None:
        # PyMuPDF's builtin "symb" font reports the base font name "Symbol",
        # which is one of FormulaConfig.math_font_keywords.
        page.insert_text(
            (_mm(x_mm), _mm(baseline_mm)), text, fontname="symb", fontsize=size
        )

    # -- prose lines: Chinese body text with plain Latin numerals -----------
    cjk(20.0, 30.0, "一、选择题（共")
    latin(52.0, 30.0, "5")
    cjk(56.0, 30.0, "题，第")
    latin(74.0, 30.0, "1")
    cjk(78.0, 30.0, "章半导体器件）")

    cjk(20.0, 44.0, "第")
    latin(25.0, 44.0, "4")
    cjk(29.0, 44.0, "题")

    cjk(20.0, 54.0, "答案：")
    latin(42.0, 54.0, "2")
    cjk(46.0, 54.0, "（")
    latin(50.0, 54.0, "NPN")
    cjk(65.0, 54.0, "管，")
    latin(74.0, 54.0, "ECB")
    cjk(90.0, 54.0, "）")

    # -- inline math embedded in a Chinese sentence -------------------------
    cjk(20.0, 66.0, "解析：由")
    math(44.0, 66.0, "V", 10.0)
    math(48.0, 68.0, "3", 7.0)
    math(52.0, 66.0, "-", 10.0)
    math(56.0, 66.0, "V", 10.0)
    math(60.0, 68.0, "1", 7.0)
    math(64.0, 66.0, " = 0", 10.0)
    cjk(80.0, 66.0, "可知")

    cjk(20.0, 86.0, "二、大题（共")
    latin(52.0, 86.0, "47")
    cjk(58.0, 86.0, "题）")

    # -- display formula with a real fraction bar ---------------------------
    math(60.0, 104.0, "U", 10.0)
    math(64.0, 106.0, "Y", 7.0)
    math(68.0, 104.0, " =", 10.0)
    math(78.0, 100.5, "9", 10.0)          # numerator
    math(75.5, 109.0, "1 + 9", 10.0)      # denominator
    page.draw_line(
        fitz.Point(_mm(75.0), _mm(104.6)),
        fitz.Point(_mm(88.0), _mm(104.6)),
        color=(0.0, 0.0, 0.0),
        width=0.6,
    )
    math(90.0, 104.0, "E = 0.9E", 10.0)

    doc.save(str(path))
    doc.close()


# ---------------------------------------------------------------------------
# Test 1 - synthetic XeLaTeX-style page
# ---------------------------------------------------------------------------
def test_synthetic_cjk_and_math_stay_separate(tmp_path: Path) -> None:
    font_file = _cjk_font()
    if font_file is None:
        pytest.skip("no CJK system font available")

    pdf_path = tmp_path / "xelatex_style.pdf"
    _make_xelatex_style_pdf(pdf_path, font_file)

    doc = fitz.open(str(pdf_path))
    try:
        page = doc[0]
        spans = extract_text_spans(page)
        drawings = extract_drawings(page)
        assert any(_has_cjk(span.text) for span in spans)
        assert drawings, "fraction bar must be extractable as a vector path"

        # The overlap invariant must hold with the inline-math offload both on
        # (default) and off (legacy formula-only behaviour).
        for offload in (True, False):
            config = load_pipeline_config()
            config.formula.offload_simple_inline = offload
            engine = FormulaEngine(config.formula)
            result = engine.analyze(page, spans, drawings)

            assert result.regions, "inline/display formulas must be detected"
            cjk_spans = _cjk_spans(engine, spans)
            assert cjk_spans

            # (a) no formula region encloses / overlaps a Chinese prose span.
            for region in result.regions:
                for span in cjk_spans:
                    assert _overlap_area(region.bbox_mm, span.bbox_mm) <= 1e-6, (
                        f"region {region.bbox_mm} overlaps CJK span "
                        f"{span.text!r} at {span.bbox_mm} (offload={offload})"
                    )

            # (b) prose numerals stay on the handwriting path.
            prose_indices = {
                span.index
                for span in spans
                if span.text.strip() in {"47", "5", "1", "2", "3", "4", "NPN", "ECB"}
                and "helv" in span.font.lower()
            }
            assert prose_indices, "test page must contain standalone prose numerals"
            assert {"47", "NPN", "ECB"} <= {
                spans[index].text.strip() for index in prose_indices
            }
            assert not (prose_indices & result.consumed_span_indices)

            # (c) the display fraction consumes its bar and yields polylines.
            fraction_regions = [r for r in result.regions if r.drawing_indices]
            assert fraction_regions, "fraction bar must be consumed by a region"
            assert any(r.polylines > 0 for r in fraction_regions)
            fraction_text = " ".join(r.text for r in fraction_regions)
            assert "9" in fraction_text and "1 + 9" in fraction_text
            assert result.consumed_drawing_indices

            # (d) no formula stroke may land inside a non-consumed CJK span.
            offenders = []
            for polyline in result.polylines:
                for x, y in polyline.points:
                    for span in cjk_spans:
                        box = span.bbox_mm
                        if box[0] <= x <= box[2] and box[1] <= y <= box[3]:
                            offenders.append((span.text, (x, y)))
            assert not offenders, f"formula strokes inside CJK text: {offenders[:5]}"
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# Test 2 - pixel masking inside _render_region
# ---------------------------------------------------------------------------
def test_render_region_masks_excluded_spans(tmp_path: Path) -> None:
    pdf_path = tmp_path / "two_glyphs.pdf"
    doc = fitz.open()
    page = doc.new_page(width=_mm(210), height=_mm(297))
    page.insert_text((_mm(40.0), _mm(60.0)), "H", fontname="helv", fontsize=40)
    page.insert_text((_mm(80.0), _mm(60.0)), "A", fontname="helv", fontsize=40)
    doc.save(str(pdf_path))
    doc.close()

    doc = fitz.open(str(pdf_path))
    try:
        page = doc[0]
        spans = extract_text_spans(page)
        assert len(spans) == 2
        keep = next(s for s in spans if s.text.strip() == "H")
        drop = next(s for s in spans if s.text.strip() == "A")

        clip: BBox = (
            min(keep.bbox_mm[0], drop.bbox_mm[0]) - 2.0,
            min(keep.bbox_mm[1], drop.bbox_mm[1]) - 2.0,
            max(keep.bbox_mm[2], drop.bbox_mm[2]) + 2.0,
            max(keep.bbox_mm[3], drop.bbox_mm[3]) + 2.0,
        )

        engine = FormulaEngine(CONFIG.formula)
        # Backwards compatible three-argument call.
        plain = engine._render_region(page, clip, 0)
        assert plain, "unmasked render must trace both glyphs"

        masked = engine._render_region(
            page,
            clip,
            1,
            excluded_bboxes=[drop.bbox_mm],
            included_bboxes=[keep.bbox_mm],
        )
        assert masked, "included glyph must survive the mask"

        def _inside(box: BBox) -> int:
            hits = 0
            for polyline in masked:
                for x, y in polyline.points:
                    if box[0] <= x <= box[2] and box[1] <= y <= box[3]:
                        hits += 1
            return hits

        assert _inside(drop.bbox_mm) == 0, "excluded glyph must be whited out"
        assert _inside(keep.bbox_mm) > 0, "included glyph must remain traced"
        assert all(
            polyline.layer == "formula" for polyline in masked
        )
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# Test 3 - demo_mixed_report.pdf page 3 keeps its matrices/fractions
# ---------------------------------------------------------------------------
def test_demo_page3_formulas_still_detected() -> None:
    if not DEMO_PDF.is_file():
        pytest.skip("demo_mixed_report.pdf not available")

    doc = fitz.open(str(DEMO_PDF))
    try:
        page = doc[2]
        spans = extract_text_spans(page)
        drawings = extract_drawings(page)
        engine = FormulaEngine(CONFIG.formula)
        result = engine.analyze(page, spans, drawings)

        assert result.regions, "page 3 must still detect its formula block"
        assert result.stats["consumed_drawings"] >= 1
        total_length = sum(polyline.length for polyline in result.polylines)
        assert total_length > 90.0, f"formula polylines too short: {total_length}"

        cjk_spans = _cjk_spans(engine, spans)
        for region in result.regions:
            assert not _box_hits_barrier(region.bbox_mm, cjk_spans)
            for span in cjk_spans:
                assert _overlap_area(region.bbox_mm, span.bbox_mm) <= 1e-6

        for polyline in result.polylines:
            for x, y in polyline.points:
                for span in cjk_spans:
                    box = span.bbox_mm
                    assert not (box[0] <= x <= box[2] and box[1] <= y <= box[3])
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# Test 4 - taylor_single_formula.pdf still renders cleanly
# ---------------------------------------------------------------------------
def test_taylor_formula_polylines() -> None:
    if not TAYLOR_PDF.is_file():
        pytest.skip("taylor_single_formula.pdf not available")

    doc = fitz.open(str(TAYLOR_PDF))
    try:
        page = doc[0]
        spans = extract_text_spans(page)
        drawings = extract_drawings(page)
        engine = FormulaEngine(CONFIG.formula)
        result = engine.analyze(page, spans, drawings)

        assert result.regions
        assert result.polylines
        total_length = sum(polyline.length for polyline in result.polylines)
        assert total_length > 60.0
        for region in result.regions:
            assert region.polylines > 0
        cjk_spans = _cjk_spans(engine, spans)
        for region in result.regions:
            assert not _box_hits_barrier(region.bbox_mm, cjk_spans)
    finally:
        doc.close()
