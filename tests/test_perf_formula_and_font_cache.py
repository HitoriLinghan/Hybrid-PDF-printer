"""Performance regressions for formula speedup + process-level font cache.

Covers:

* Optimization #2A - lower default render DPI (220) and single-pass page
  rasterisation with per-region NumPy slicing.
* Optimization #2B - simple inline math offloaded to the ``.gfont``/``.tfont``
  handwriting path, and Unicode minus (U+2212) alias handling.
* Optimization #5 - thread-safe process-level ``.tfont`` / raster font cache.

Deliberately NO Pillow / SciPy / scikit-image imports: this module must run on
hosts where ``PIL._imaging`` / ``_ctypes`` cannot be loaded.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import fitz
import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src import handwrite_engine as handwrite_module  # noqa: E402
from src.formula_engine import (  # noqa: E402
    FormulaEngine,
    _has_cjk,
    extract_text_spans,
)
from src.handwrite_engine import (  # noqa: E402
    HandwritingEngine,
    clear_font_cache,
    font_cache_info,
)
from src.models import (  # noqa: E402
    bbox_intersection,
    load_pipeline_config,
)
from src.vector_raster_engine import PT_TO_MM, extract_drawings  # noqa: E402

CONFIG = load_pipeline_config()
DEMO_PDF = PROJECT_ROOT / "samples" / "demo_mixed_report.pdf"
TAYLOR_PDF = PROJECT_ROOT / "samples" / "taylor_single_formula.pdf"
UPLOADED_PDF = Path(
    r"C:\Users\Administrator.DESKTOP-N12A5L3\.gemini\antigravity\brain"
    r"\97004e0a-3136-4d7a-95a7-4138be360acb\.user_uploaded"
    r"\media_1796908834294_1acf4d2f.pdf"
)

_CJK_FONT_CANDIDATES = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhl.ttc",
    "C:/Windows/Fonts/simsun.ttc",
    "C:/Windows/Fonts/simhei.ttf",
)

# Unicode minus and the two dash forms the .tfont files may be missing.
UNICODE_MINUS_TEXT = "V3 \u2212 V1 = 2.7V \u2212 2V = 0.7V"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _mm(value: float) -> float:
    return value / PT_TO_MM


def _cjk_font() -> Optional[str]:
    for candidate in _CJK_FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def _make_inline_math_pdf(path: Path, font_file: str) -> None:
    """Small XeLaTeX look-alike page: CJK prose + inline math + a fraction."""
    doc = fitz.open()
    page = doc.new_page(width=_mm(210), height=_mm(297))
    page.insert_font(fontname="cjk", fontfile=font_file)

    def cjk(x_mm: float, baseline_mm: float, text: str, size: float = 10.0) -> None:
        page.insert_text((_mm(x_mm), _mm(baseline_mm)), text, fontname="cjk", fontsize=size)

    def latin(x_mm: float, baseline_mm: float, text: str, size: float = 10.0) -> None:
        page.insert_text((_mm(x_mm), _mm(baseline_mm)), text, fontname="helv", fontsize=size)

    def math(x_mm: float, baseline_mm: float, text: str, size: float = 10.0) -> None:
        # PyMuPDF's builtin "symb" font reports the base font name "Symbol",
        # which is one of FormulaConfig.math_font_keywords.
        page.insert_text((_mm(x_mm), _mm(baseline_mm)), text, fontname="symb", fontsize=size)

    cjk(20.0, 30.0, "一、选择题（共")
    latin(52.0, 30.0, "5")
    cjk(56.0, 30.0, "题）")

    cjk(20.0, 66.0, "解析：由")
    math(44.0, 66.0, "V", 10.0)
    math(48.0, 68.0, "3", 7.0)
    math(52.0, 66.0, "-", 10.0)
    math(56.0, 66.0, "V", 10.0)
    math(60.0, 68.0, "1", 7.0)
    math(64.0, 66.0, " = 0", 10.0)
    cjk(80.0, 66.0, "可知")

    # Display fraction with a real bar -> must stay in the formula engine.
    math(60.0, 104.0, "U", 10.0)
    math(64.0, 106.0, "Y", 7.0)
    math(68.0, 104.0, " =", 10.0)
    math(78.0, 100.5, "9", 10.0)
    math(75.5, 109.0, "1 + 9", 10.0)
    page.draw_line(
        fitz.Point(_mm(75.0), _mm(104.6)),
        fitz.Point(_mm(88.0), _mm(104.6)),
        color=(0.0, 0.0, 0.0),
        width=0.6,
    )
    math(90.0, 104.0, "E = 0.9E", 10.0)

    doc.save(str(path))
    doc.close()


def _analyze(pdf_path: Path, page_number: int, **overrides):
    config = load_pipeline_config()
    for key, value in overrides.items():
        setattr(config.formula, key, value)
    doc = fitz.open(str(pdf_path))
    try:
        page = doc[page_number - 1]
        spans = extract_text_spans(page)
        drawings = extract_drawings(page)
        engine = FormulaEngine(config.formula)
        result = engine.analyze(page, spans, drawings)
        return engine, result, spans, drawings
    finally:
        doc.close()


def _region_texts(result) -> str:
    return " ".join(region.text for region in result.regions)


def _cjk_overlap_count(engine: FormulaEngine, result, spans) -> int:
    cjk_spans = [
        span for span in spans if _has_cjk(span.text) and not engine.is_math_span(span)
    ]
    offenders = 0
    for region in result.regions:
        for span in cjk_spans:
            intersection = bbox_intersection(region.bbox_mm, span.bbox_mm)
            if intersection is None:
                continue
            area = max(0.0, intersection[2] - intersection[0]) * max(
                0.0, intersection[3] - intersection[1]
            )
            if area > 1e-6:
                offenders += 1
    return offenders


def _polyline_bbox(polylines) -> Optional[tuple]:
    points = [point for polyline in polylines for point in polyline.points]
    if not points:
        return None
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return (min(xs), min(ys), max(xs), max(ys))


def _find_page_with_multiple_regions(pdf_path: Path, limit: int = 12) -> Optional[int]:
    config = load_pipeline_config()
    config.formula.offload_simple_inline = False
    config.formula.render_dpi = 220
    doc = fitz.open(str(pdf_path))
    try:
        for page_number in range(1, min(len(doc), limit) + 1):
            page = doc[page_number - 1]
            spans = extract_text_spans(page)
            drawings = extract_drawings(page)
            engine = FormulaEngine(config.formula)
            result = engine.analyze(page, spans, drawings)
            if len(result.regions) >= 2:
                return page_number
        return None
    finally:
        doc.close()


def _config_for(reset: bool = True):
    config = load_pipeline_config()
    if reset:
        config.formula.offload_simple_inline = False
    return config.formula


# ---------------------------------------------------------------------------
# Optimization #2A - config defaults + single-pass rasterisation
# ---------------------------------------------------------------------------
def test_render_dpi_default_and_offload_flag():
    """Default config uses 220 dpi, offload enabled, and a single-pass render."""
    from src.models import FormulaConfig

    assert FormulaConfig().render_dpi == 220
    assert FormulaConfig().offload_simple_inline is True
    fresh = load_pipeline_config()
    assert fresh.formula.render_dpi == 220
    assert fresh.formula.offload_simple_inline is True


def test_single_pass_slice_matches_per_region_render():
    """One union pixmap sliced per region == one pixmap per region."""
    pdf = UPLOADED_PDF if UPLOADED_PDF.is_file() else DEMO_PDF
    if not pdf.is_file():
        pytest.skip("no multi-region PDF available")
    page_number = _find_page_with_multiple_regions(pdf)
    if page_number is None:
        pytest.skip("no page with >= 2 formula regions")

    engine_single, single, _, _ = _analyze(
        pdf, page_number, offload_simple_inline=False, render_dpi=220
    )
    engine_multi, _, _, _ = _analyze(
        pdf, page_number, offload_simple_inline=False, render_dpi=220
    )
    # Force the per-region path on the reference engine.
    engine_multi._render_union_page_image = lambda page, clusters: (None, None)
    doc = fitz.open(str(pdf))
    try:
        page = doc[page_number - 1]
        spans = extract_text_spans(page)
        drawings = extract_drawings(page)
        per_region = engine_multi.analyze(page, spans, drawings)
        assert len(engine_multi.last_offloaded) == 0
    finally:
        doc.close()

    assert single.stats["page_render_passes"] == 1
    assert per_region.stats["page_render_passes"] == len(per_region.regions)
    assert len(single.regions) == len(per_region.regions)
    assert single.polylines and per_region.polylines
    for region in single.regions:
        assert region.polylines > 0

    assert abs(
        sum(polyline.length for polyline in single.polylines)
        - sum(polyline.length for polyline in per_region.polylines)
    ) <= 0.5

    for fast, slow in zip(single.regions, per_region.regions):
        for first, second in zip(fast.bbox_mm, slow.bbox_mm):
            assert abs(first - second) <= 0.05, (fast.bbox_mm, slow.bbox_mm)

    fast_box = _polyline_bbox(single.polylines)
    slow_box = _polyline_bbox(per_region.polylines)
    assert fast_box is not None and slow_box is not None
    for first, second in zip(fast_box, slow_box):
        assert abs(first - second) <= 0.05


def test_union_render_falls_back_for_huge_union():
    """The 25 M px guard falls back to per-region rendering."""
    if not DEMO_PDF.is_file():
        pytest.skip("demo_mixed_report.pdf not available")
    doc = fitz.open(str(DEMO_PDF))
    try:
        page = doc[2]
        page_rect = page.rect
        whole_page = (
            0.0,
            0.0,
            page_rect.width * PT_TO_MM,
            page_rect.height * PT_TO_MM,
        )
        clusters = [
            {"bbox": whole_page, "clip": whole_page, "indices": set()},
            {"bbox": whole_page, "clip": whole_page, "indices": set()},
        ]
        config = load_pipeline_config()
        config.formula.render_dpi = 2000  # A4 at 2000 dpi ~ 386 M px
        engine = FormulaEngine(config.formula)
        image, bbox = engine._render_union_page_image(page, clusters)
        assert image is None and bbox is None

        # The same union at the default 220 dpi is only ~4.7 M px.
        config.formula.render_dpi = 220
        engine = FormulaEngine(config.formula)
        image, bbox = engine._render_union_page_image(page, clusters)
        assert image is not None and bbox is not None
        assert image.ndim == 2
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# Optimization #2B - inline offload + Unicode minus
# ---------------------------------------------------------------------------
def test_synthetic_inline_math_offloaded_display_fraction_kept(tmp_path: Path):
    font_file = _cjk_font()
    if font_file is None:
        pytest.skip("no CJK system font available")
    pdf_path = tmp_path / "inline_math.pdf"
    _make_inline_math_pdf(pdf_path, font_file)

    engine, result, spans, _ = _analyze(
        pdf_path, 1, offload_simple_inline=True, render_dpi=220
    )
    by_index = {span.index: span for span in spans}

    offloaded_text = " ".join(
        " ".join(by_index[index].text for index in sorted(cluster["indices"]))
        for cluster in engine.last_offloaded
    )
    assert "V" in offloaded_text and "= 0" in offloaded_text
    assert engine.last_offloaded, "simple inline math must be offloaded"

    # The inline expression spans stay on the handwriting path (not consumed)...
    for cluster in engine.last_offloaded:
        assert not (set(cluster["indices"]) & result.consumed_span_indices)
    # ... while the display fraction is still consumed and re-traced.
    assert result.regions
    region_text = _region_texts(result)
    assert "9" in region_text and "1 + 9" in region_text
    assert result.consumed_drawing_indices
    assert result.stats["offloaded_inline"] == len(engine.last_offloaded)
    assert _cjk_overlap_count(engine, result, spans) == 0

    # Same page with the optimisation disabled keeps every cluster.
    engine_off, result_off, spans_off, _ = _analyze(
        pdf_path, 1, offload_simple_inline=False, render_dpi=220
    )
    assert engine_off.last_offloaded == []
    assert result_off.stats["offloaded_inline"] == 0
    assert len(result_off.regions) >= len(result.regions) + 1


def test_real_page1_inline_offload_and_display_kept():
    """Page 1 of the 12-page report: simple inline math -> handwriting."""
    if not UPLOADED_PDF.is_file():
        pytest.skip("uploaded media PDF not available")
    engine, result, spans, _ = _analyze(
        UPLOADED_PDF, 1, offload_simple_inline=True, render_dpi=220
    )
    by_index = {span.index: span for span in spans}
    offloaded_text = " ".join(
        " ".join(by_index[index].text for index in sorted(cluster["indices"]))
        for cluster in engine.last_offloaded
    )
    for expected in ("V", "U", "D", "R", "0"):
        assert expected in offloaded_text

    # Specific expected expressions (whitespace-insensitive, disjoint spans).
    compact = "".join(offloaded_text.split())
    for snippet in ("V3−V1", "UA=UB=0V", "DA", "DB"):
        assert snippet.replace(" ", "") in compact, (snippet, compact[:160])

    region_text = "".join(_region_texts(result).split())
    # Display fraction and the ohm value stay in the formula engine.  The PDF
    # uses OHM SIGN (U+2126); normalise it before comparing.
    normalised = region_text.replace("\u2126", "Ω").replace("\u03a9", "Ω")
    assert "9" in normalised and "1+9" in normalised and "0.9E" in normalised
    assert "0.5kΩ" in normalised
    consumed_text = "".join(
        by_index[index].text for index in sorted(result.consumed_span_indices)
    ).replace(" ", "").replace("\u2126", "Ω").replace("\u03a9", "Ω")
    assert "0.5kΩ" in consumed_text

    assert _cjk_overlap_count(engine, result, spans) == 0
    assert len(result.regions) >= 2


def test_handwriting_renders_unicode_minus_without_raster_fallback():
    """U+2212 must resolve natively from .tfont (no PIL, nothing unresolved)."""
    clear_font_cache()
    try:
        engine = HandwritingEngine(CONFIG.handwriting, CONFIG.fonts)
        try:
            result = engine.layout_text(
                UNICODE_MINUS_TEXT,
                origin=(20.0, 60.0),
                font_size_mm=5.0,
                bbox=(20.0, 54.0, 95.0, 66.0),
            )
            assert result.polylines
            assert result.unresolved_chars == []
            assert result.missing_chars == []
            assert result.system_fallback_chars == []
            sources = {metric.source for metric in result.glyph_metrics}
            assert sources, "glyph metrics missing"
            assert not any(
                source.endswith("(raster fallback)") for source in sources
            ), sources

            # The fallback-only ``µ`` and raster-only ``∂`` behaviour is intact.
            mu = engine.layout_text("µ", origin=(20.0, 40.0), font_size_mm=5.0)
            assert mu.unresolved_chars == []
            assert mu.missing_chars == ["µ"]
            assert not handwrite_module._ASCII_GLYPH_ALIASES.get("µ")
            delta = engine.layout_text("∂", origin=(20.0, 40.0), font_size_mm=5.0)
            if handwrite_module.Image is None:
                # PIL is unavailable on this host: raster fallback is disabled,
                # so ∂ is expected to be unresolved but must not crash.
                assert delta.unresolved_chars == ["∂"]
            else:  # pragma: no cover - depends on host Pillow availability
                assert delta.system_fallback_chars == ["∂"]
                assert delta.unresolved_chars == []
        finally:
            engine.close()
    finally:
        clear_font_cache()


# ---------------------------------------------------------------------------
# Optimization #5 - process-level font cache
# ---------------------------------------------------------------------------
def test_process_font_cache_reuse_and_clear():
    clear_font_cache()
    try:
        assert font_cache_info() == {
            "tfont_sources": 0,
            "raster_sources": 0,
            "tfont_glyphs": 0,
            "raster_glyphs": 0,
        }
        engine_a = HandwritingEngine(CONFIG.handwriting, CONFIG.fonts)
        engine_b = HandwritingEngine(CONFIG.handwriting, CONFIG.fonts)

        primary = engine_a.provider.primary
        assert primary is engine_b.provider.primary
        assert engine_a.provider.fallback is engine_b.provider.fallback
        assert engine_a.provider.raster is engine_b.provider.raster
        assert primary._is_cached is True

        # Populate the shared glyph cache, then close the first engine.
        glyph = primary.get("A")
        assert glyph is not None
        cached_before = len(primary._cache)
        assert cached_before > 0
        engine_a.close()

        # Shared reader outlives ``engine_a.close()`` and keeps its glyph cache.
        assert engine_b.provider.primary is primary
        assert engine_b.provider.primary.get("A") == glyph
        assert len(primary._cache) == cached_before
        layout = engine_b.layout_text("V3 \u2212 V1", origin=(20.0, 50.0), font_size_mm=5.0)
        assert layout.polylines
        assert layout.unresolved_chars == []

        info = font_cache_info()
        assert info["tfont_sources"] == 2
        assert info["raster_sources"] == 1
        assert info["tfont_glyphs"] >= cached_before

        clear_font_cache()
        assert font_cache_info() == {
            "tfont_sources": 0,
            "raster_sources": 0,
            "tfont_glyphs": 0,
            "raster_glyphs": 0,
        }
        # After clearing, a new engine builds fresh sources.
        engine_c = HandwritingEngine(CONFIG.handwriting, CONFIG.fonts)
        try:
            assert engine_c.provider.primary is not primary
            assert engine_c.provider.primary.get("A") is not None
        finally:
            engine_c.close()
    finally:
        clear_font_cache()


def test_cached_engine_close_does_not_close_shared_reader():
    clear_font_cache()
    try:
        engine = HandwritingEngine(CONFIG.handwriting, CONFIG.fonts)
        source = engine.provider.primary
        assert source.has_glyph("工")
        engine.close()
        # Still usable after close(): the process cache owns the reader.
        assert source.has_glyph("工")
        assert source.get("工") is not None
        clear_font_cache()
        # ... and clear_font_cache() really releases it.
        assert font_cache_info()["tfont_sources"] == 0
    finally:
        clear_font_cache()


def test_concurrent_glyph_lookups_are_thread_safe():
    import threading

    clear_font_cache()
    try:
        engine = HandwritingEngine(CONFIG.handwriting, CONFIG.fonts)
        errors: List[BaseException] = []
        outputs: List[int] = []

        def worker() -> None:
            try:
                result = engine.layout_text(
                    UNICODE_MINUS_TEXT, origin=(20.0, 60.0), font_size_mm=5.0
                )
                outputs.append(len(result.polylines))
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors
        assert outputs and len(set(outputs)) == 1
        engine.close()
    finally:
        clear_font_cache()


# ---------------------------------------------------------------------------
# Regression - display formulas still fully rendered at 220 dpi
# ---------------------------------------------------------------------------
def test_demo_page3_still_detected_at_220dpi():
    if not DEMO_PDF.is_file():
        pytest.skip("demo_mixed_report.pdf not available")
    engine, result, spans, _ = _analyze(
        DEMO_PDF, 3, offload_simple_inline=True, render_dpi=220
    )
    assert result.regions
    assert result.stats["consumed_drawings"] >= 1
    assert sum(polyline.length for polyline in result.polylines) > 90.0
    assert _cjk_overlap_count(engine, result, spans) == 0


def test_taylor_formula_still_detected_at_220dpi():
    if not TAYLOR_PDF.is_file():
        pytest.skip("taylor_single_formula.pdf not available")
    engine, result, spans, _ = _analyze(
        TAYLOR_PDF, 1, offload_simple_inline=True, render_dpi=220
    )
    assert result.regions
    assert result.polylines
    assert sum(polyline.length for polyline in result.polylines) > 60.0
    for region in result.regions:
        assert region.polylines > 0
    assert _cjk_overlap_count(engine, result, spans) == 0
