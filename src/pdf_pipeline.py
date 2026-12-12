"""End-to-end PDF -> SVG / G-code / stats pipeline."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from concurrent.futures import (
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    as_completed,
)
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

import fitz
import numpy as np

from .docx_converter import convert_docx_to_pdf, is_docx_path
from .formula_engine import FormulaEngine, TextSpan, extract_text_spans
from .gcode_generator import GCodeGenerator
from .handwrite_engine import HandwritingEngine
from .models import (
    BBox,
    LayerBundle,
    MachineProfile,
    PageConversionResult,
    PipelineConfig,
    Polyline,
    bbox_intersection,
    bbox_of_points,
    save_layers_json,
)
from .path_optimizer import export_svg, layer_stats, optimize_layer
from .skeleton_utils import skeletonize_and_trace
from .text_editor_pipeline import layout_text_block
from .vector_raster_engine import VectorRasterEngine, extract_drawings

PT_TO_MM = 25.4 / 72.0

#: PDF the pipeline writes when the caller hands it a ``.docx`` instead.
DOCX_SOURCE_PDF_NAME = "_source_from_docx.pdf"


def docx_source_pdf_path(output_dir: Union[str, Path]) -> Path:
    """Where :func:`convert_pdf` stores the PDF rendered from a ``.docx``."""

    return Path(output_dir) / DOCX_SOURCE_PDF_NAME


def _attach_docx_stats(
    results: Sequence["PageConversionResult"],
    docx_path: Path,
    docx_info: Dict[str, Any],
) -> None:
    """Record the originating DOCX (and the backend that rendered it) per page."""

    for result in results:
        result.stats["source_docx"] = str(docx_path)
        result.stats["docx_backend"] = str(docx_info.get("backend", ""))
        stats_path = result.stats_path
        if not stats_path:
            continue
        path = Path(stats_path)
        if not path.is_file():
            continue
        try:  # keep the JSON on disk in sync with the in-memory stats
            with path.open("w", encoding="utf-8") as handle:
                json.dump(result.stats, handle, ensure_ascii=False, indent=2)
        except OSError:  # pragma: no cover - cosmetic only
            pass


def _normalise_configs(
    pipeline_config: Union[PipelineConfig, Dict[str, Any], str, Path],
    machine_profile: Union[MachineProfile, Dict[str, Any], str, Path],
) -> Tuple[PipelineConfig, MachineProfile]:
    if isinstance(pipeline_config, PipelineConfig):
        config = pipeline_config
    elif isinstance(pipeline_config, dict):
        config = PipelineConfig.from_dict(pipeline_config)
    else:
        config = PipelineConfig.load(pipeline_config)
    if isinstance(machine_profile, MachineProfile):
        machine = machine_profile
    elif isinstance(machine_profile, dict):
        machine = MachineProfile.from_dict(machine_profile)
    else:
        machine = MachineProfile.load(machine_profile)
    return config, machine


class _ProgressReporter:
    """Emit real pipeline progress events with a monotonically rising percent.

    ``progress_range`` lets a caller reserve part of the 0-100 track for work
    that happens outside :func:`convert_pdf` (for example G-code preview
    rendering).  The default is the full 0-100 range, so a plain
    ``convert_pdf(..., progress_callback=cb)`` call reports 0% -> 100%.
    """

    # Fraction of a single page spent before each stage starts.  The stages
    # mirror the real work in the page loop below; the last stage is padded to
    # 1.0 so page completion lands exactly on the next page boundary.
    PAGE_STAGE_OFFSETS: Dict[str, float] = {
        "page_parse": 0.00,
        "page_formula": 0.10,
        "page_handwrite": 0.28,
        "page_raster": 0.58,
        "page_optimize": 0.84,
    }

    def __init__(
        self,
        callback: Optional[Callable[[Dict[str, Any]], None]],
        total_pages: int,
        progress_range: Tuple[float, float] = (0.0, 100.0),
    ) -> None:
        self.callback = callback
        self.total_pages = max(0, int(total_pages))
        start = float(progress_range[0])
        end = float(progress_range[1])
        if end < start:
            start, end = end, start
        self.start = max(0.0, min(100.0, start))
        self.end = max(self.start, min(100.0, end))
        self._last_percent = self.start
        self._started_at = time.monotonic()

    def _percent_for_page(self, page_index: int, stage: str) -> float:
        if self.total_pages <= 0:
            return self.end
        offset = self.PAGE_STAGE_OFFSETS.get(stage, 1.0)
        fraction = (page_index + offset) / self.total_pages
        fraction = max(0.0, min(1.0, fraction))
        return self.start + (self.end - self.start) * fraction

    def emit(
        self,
        stage: str,
        current_page: int,
        page_number: int,
        message: str,
        percent: float,
    ) -> None:
        if self.callback is None:
            return
        value = max(self.start, min(self.end, float(percent)))
        # Never go backwards, even when a page is skipped or a float rounds.
        value = max(self._last_percent, value)
        self._last_percent = value
        payload: Dict[str, Any] = {
            "percent": round(value, 4),
            "current_page": int(current_page),
            "total_pages": int(self.total_pages),
            "page_number": int(page_number),
            "stage": str(stage),
            "message": str(message),
            "elapsed_sec": round(time.monotonic() - self._started_at, 3),
        }
        try:
            self.callback(payload)
        except Exception:
            # Progress reporting must never abort a real conversion.
            pass

    def emit_page(
        self, stage: str, page_index: int, page_number: int, message: str
    ) -> None:
        self.emit(
            stage,
            page_index + 1,
            page_number,
            message,
            self._percent_for_page(page_index, stage),
        )

    def emit_done(self, last_page_number: int, message: str) -> None:
        self.emit("done", self.total_pages, last_page_number, message, self.end)


def _span_is_header_footer(span: TextSpan, page_height: float, margin: float) -> bool:
    box = span.bbox_mm
    return box[3] <= margin or box[1] >= page_height - margin


def _span_is_light(span: TextSpan, threshold: float) -> bool:
    luma = 0.299 * span.color[0] + 0.587 * span.color[1] + 0.114 * span.color[2]
    return luma > threshold


def _span_is_placeholder(span: TextSpan, patterns: Sequence[str]) -> bool:
    for pattern in patterns:
        try:
            if re.search(pattern, span.text.strip()):
                return True
        except re.error:
            continue
    return False


def _resolve_page_element_overrides(
    element_overrides: Optional[Dict[Any, Any]], page_number: int
) -> Dict[str, Dict[str, Any]]:
    """Normalise per-page or flat ``element_overrides`` into ``{element_id: spec}``."""

    if not isinstance(element_overrides, dict) or not element_overrides:
        return {}
    # Check paged layout: {1: {"text_0": {...}}} or {"1": {"text_0": {...}}}
    for key in (page_number, str(page_number)):
        bucket = element_overrides.get(key)
        if isinstance(bucket, dict):
            return {
                str(eid): dict(spec)
                for eid, spec in bucket.items()
                if isinstance(spec, dict)
            }
    # Flat layout: {"text_0": {...}} when none of the top keys look like page numbers
    if all(not str(k).isdigit() for k in element_overrides.keys()):
        return {
            str(eid): dict(spec)
            for eid, spec in element_overrides.items()
            if isinstance(spec, dict)
        }
    return {}


def convert_pdf(
    pdf_path: Union[str, Path],
    output_dir: Union[str, Path],
    pipeline_config: Union[PipelineConfig, Dict[str, Any], str, Path],
    machine_profile: Union[MachineProfile, Dict[str, Any], str, Path],
    pages: Optional[Sequence[int]] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    progress_range: Tuple[float, float] = (0.0, 100.0),
    manual_overlays: Optional[List[Dict[str, Any]]] = None,
    element_overrides: Optional[Dict[Any, Any]] = None,
    workers: Optional[int] = None,
    parallel_backend: str = "auto",
) -> List[PageConversionResult]:
    """Convert a PDF (or a ``.docx`` Word document) into per-page outputs.

    Parameters
    ----------
    pdf_path:
        Input PDF.  A ``.docx`` is accepted as well: it is first rendered to
        ``output_dir/_source_from_docx.pdf`` (see
        :mod:`src.docx_converter`) and then converted exactly like a normal PDF.
    output_dir:
        Directory for ``page_XX.svg``, ``page_XX.gcode`` and
        ``page_XX_stats.json``.
    pipeline_config, machine_profile:
        Typed configs, raw mappings or YAML paths.
    pages:
        Optional 1-based page numbers.  ``None`` converts every page.
    progress_callback:
        Optional callable invoked at real execution nodes with a dict holding
        ``percent`` (0-100, monotonically non-decreasing), ``current_page``,
        ``total_pages``, ``page_number``, ``stage``, ``message`` and
        ``elapsed_sec``.
    progress_range:
        Optional ``(start, end)`` slice of the 0-100 track used when another
        stage (e.g. G-code preview rendering) must share the same progress bar.
        Defaults to ``(0.0, 100.0)``.
    manual_overlays:
        Optional list of hand-written annotations merged into the ``text``
        layer.  Every item is ``{"page": 1, "x_mm": 55.0, "y_mm": 182.0,
        "text": "J1=15°, J2=-30°", "font_size_mm": 4.0,
        "max_width_mm": 120.0}`` where ``x_mm`` / ``y_mm`` are the **top-left**
        anchor of the inserted block.  Overlay text is rendered with the same
        ``.tfont`` handwriting font and natural jitter as the PDF text.
    workers:
        Optional multi-page parallelism override.  ``None`` (default) defers to
        ``config.output.parallel_workers``; ``0`` means "auto"
        (``min(4, cpu_count // 2, page_count)``); ``1`` forces the classic
        in-process sequential loop; ``>= 2`` caps the worker count.  A single
        requested page is always converted sequentially so the five per-page
        progress stages stay byte-for-byte compatible.
    parallel_backend:
        ``"auto"`` (default), ``"process"``, ``"thread"`` or ``"sequential"``.
        ``"auto"``/``"process"`` use a ``ProcessPoolExecutor`` and gracefully
        fall back to ``ThreadPoolExecutor`` when the process pool cannot start
        or a worker dies (``BrokenProcessPool`` / ``OSError`` / ``MemoryError``),
        which is common under tight Windows virtual memory.

    Direct print (「原样直打（不换字体）」):
        Set ``config.handwriting.direct_print = True`` (Web form field
        ``direct_print`` / CLI ``--direct-print`` / ``--no-font-render``) to keep
        the document's ORIGINAL typography: text spans are never re-laid-out with
        ``.tfont`` handwriting faces.  The spans' union bbox is rasterised once at
        ``config.formula.render_dpi`` (grayscale) and every span is sliced +
        skeleton-traced in place (``meta.source == "direct_render"``).  Formula
        regions, vector tables/lines, embedded images and every noise filter keep
        working exactly as before; the :class:`HandwritingEngine` is only
        instantiated when non-empty ``manual_overlays`` still need a font.
    """
    config, machine = _normalise_configs(pipeline_config, machine_profile)
    pdf_path = Path(pdf_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    if not pdf_path.is_file():
        raise FileNotFoundError(
            f"{'DOCX' if is_docx_path(pdf_path) else 'PDF'} not found: {pdf_path}"
        )

    docx_source: Optional[Path] = None
    docx_info: Optional[Dict[str, Any]] = None
    if is_docx_path(pdf_path):
        # ``.docx`` is not a PDF: render it to one first, then continue with the
        # ordinary pipeline so every downstream feature behaves identically.
        docx_source = pdf_path
        if progress_callback is not None:
            progress_callback(
                {
                    "percent": float(progress_range[0]),
                    "current_page": 0,
                    "total_pages": 0,
                    "page_number": 0,
                    "stage": "init",
                    "message": "正在将 DOCX 文档转换为标准 PDF…",
                    "elapsed_sec": 0.0,
                }
            )
        pdf_path = docx_source_pdf_path(output_dir)
        docx_info = convert_docx_to_pdf(docx_source, pdf_path)

    doc = fitz.open(str(pdf_path))
    try:
        page_count = len(doc)
        if pages is None:
            page_numbers = list(range(1, page_count + 1))
        else:
            page_numbers = [int(number) for number in pages]
            for number in page_numbers:
                if number < 1 or number > page_count:
                    raise ValueError(
                        f"page {number} out of range 1..{page_count} for {pdf_path.name}"
                    )

        reporter = _ProgressReporter(
            progress_callback, len(page_numbers), progress_range
        )
        if config.handwriting.direct_print:
            reporter.emit(
                "init",
                0,
                0,
                "加载 PDF 文档（原样直打：不加载、不替换手写字体）…",
                reporter.start,
            )
        else:
            reporter.emit("init", 0, 0, "加载 PDF 文档与 .tfont 字库…", reporter.start)


        total_selected = len(page_numbers)
        effective_workers = _resolve_effective_workers(workers, config)
        backend, n_workers = _resolve_worker_plan(
            effective_workers, total_selected, parallel_backend
        )
        results: List[PageConversionResult] = []
        if backend == "sequential" or n_workers <= 1:
            handwriting, vector_engine, formula_engine, gcode_generator = _make_engines(
                config,
                machine,
                want_handwriting=_wants_handwriting_engine(config, manual_overlays),
            )
            try:
                for page_index, page_number in enumerate(page_numbers):
                    results.append(
                        _convert_single_page(
                            doc=doc,
                            page_number=page_number,
                            page_index=page_index,
                            total_selected=total_selected,
                            output_dir=output_dir,
                            pdf_path=pdf_path,
                            config=config,
                            machine=machine,
                            handwriting=handwriting,
                            vector_engine=vector_engine,
                            formula_engine=formula_engine,
                            gcode_generator=gcode_generator,
                            reporter=reporter,
                            manual_overlays=manual_overlays,
                            element_overrides=element_overrides,
                        )
                    )
            finally:
                if handwriting is not None:
                    handwriting.close()
        else:
            results = _convert_pages_parallel(
                pdf_path=pdf_path,
                output_dir=output_dir,
                page_numbers=page_numbers,
                config=config,
                machine=machine,
                reporter=reporter,
                backend=backend,
                n_workers=n_workers,
                manual_overlays=manual_overlays,
                element_overrides=element_overrides,
            )
        last_page = page_numbers[-1] if page_numbers else 0
        if docx_source is not None and docx_info is not None:
            _attach_docx_stats(results, docx_source, docx_info)
        reporter.emit_done(
            last_page,
            f"转换完成：共 {len(results)} 页，已生成 SVG / G-code。",
        )
        return results
    finally:
        doc.close()


def _make_engines(
    config: PipelineConfig,
    machine: MachineProfile,
    *,
    want_handwriting: bool = True,
) -> Tuple[Optional[HandwritingEngine], VectorRasterEngine, FormulaEngine, GCodeGenerator]:
    """Build the per-page engines (cheap: fonts come from the global cache).

    ``want_handwriting`` is False in direct-print mode without manual overlays:
    no ``.tfont`` handwriting face is ever needed there, so the
    :class:`HandwritingEngine` is not even instantiated.
    """

    handwriting = (
        HandwritingEngine(config.handwriting, config.fonts)
        if want_handwriting
        else None
    )
    return (
        handwriting,
        VectorRasterEngine(config.vector, config.noise_filter, config.images),
        FormulaEngine(config.formula),
        GCodeGenerator(machine),
    )


def _wants_handwriting_engine(
    config: PipelineConfig, manual_overlays: Optional[List[Dict[str, Any]]]
) -> bool:
    """``.tfont`` engine is skipped only for 原样直打 without manual overlays."""

    if bool(config.handwriting.direct_print) and not (manual_overlays or []):
        return False
    return True


PARALLEL_BACKENDS = ("auto", "process", "thread", "sequential")


def _resolve_effective_workers(
    workers: Optional[int], config: PipelineConfig
) -> int:
    """``workers`` argument wins, then ``config.output.parallel_workers``, then 0."""

    if workers is not None:
        try:
            return max(0, int(workers))
        except (TypeError, ValueError):
            return 0
    try:
        return max(0, int(getattr(config.output, "parallel_workers", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _resolve_worker_plan(
    effective_workers: int, page_count: int, parallel_backend: str
) -> Tuple[str, int]:
    """Return ``(backend, n_workers)`` for one conversion request."""

    backend = str(parallel_backend or "auto").strip().lower()
    if backend not in PARALLEL_BACKENDS:
        raise ValueError(
            "parallel_backend must be one of "
            + ", ".join(PARALLEL_BACKENDS)
            + f" (got {parallel_backend!r})"
        )
    if page_count <= 1 or backend == "sequential" or int(effective_workers) == 1:
        return "sequential", 1
    if int(effective_workers) <= 0:
        n_workers = min(4, max(1, (os.cpu_count() or 2) // 2), page_count)
    else:
        n_workers = min(int(effective_workers), page_count)
    if n_workers <= 1:
        return "sequential", 1
    if backend == "thread":
        return "thread", n_workers
    # "auto" and "process" both start with the process pool; "auto" may fall
    # back to threads inside _convert_pages_parallel.
    return "process", n_workers


def _convert_page_worker(payload: Dict[str, Any]) -> PageConversionResult:
    """Top-level picklable worker: convert exactly one page.

    Everything in ``payload`` is a plain path / dataclass, so Windows ``spawn``
    can pickle it.  Each call opens its own ``fitz`` document, which makes the
    function safe for both process workers and threads (MuPDF documents are not
    thread safe).
    """

    pdf_path = Path(str(payload["pdf_path"]))
    output_dir = Path(str(payload["output_dir"]))
    config: PipelineConfig = payload["config"]
    machine: MachineProfile = payload["machine"]
    manual_overlays = payload.get("manual_overlays")
    handwriting, vector_engine, formula_engine, gcode_generator = _make_engines(
        config,
        machine,
        want_handwriting=_wants_handwriting_engine(config, manual_overlays),
    )
    doc = fitz.open(str(pdf_path))
    try:
        return _convert_single_page(
            doc=doc,
            page_number=int(payload["page_number"]),
            page_index=int(payload["page_index"]),
            total_selected=int(payload["total_selected"]),
            output_dir=output_dir,
            pdf_path=pdf_path,
            config=config,
            machine=machine,
            handwriting=handwriting,
            vector_engine=vector_engine,
            formula_engine=formula_engine,
            gcode_generator=gcode_generator,
            reporter=_ProgressReporter(None, 1),
            manual_overlays=manual_overlays,
            element_overrides=payload.get("element_overrides"),
        )
    finally:
        try:
            if handwriting is not None:
                handwriting.close()
        finally:
            doc.close()


def _emit_parallel_completion(
    reporter: _ProgressReporter, completed: int, total: int, page_number: int
) -> None:
    span = reporter.end - reporter.start
    fraction = 0.0 if total <= 0 else min(1.0, float(completed) / float(total))
    reporter.emit(
        "page_optimize",
        int(completed),
        int(page_number),
        f"第 {completed}/{total} 页完成：SVG / G-code 已生成（并行 worker）。",
        reporter.start + span * fraction,
    )


def _collect_parallel_results(
    executor: Any,
    payloads: Sequence[Dict[str, Any]],
    reporter: _ProgressReporter,
) -> Dict[int, PageConversionResult]:
    total = len(payloads)
    futures = {executor.submit(_convert_page_worker, item): item for item in payloads}
    ordered: Dict[int, PageConversionResult] = {}
    completed = 0
    for future in as_completed(futures):
        result = future.result()
        completed += 1
        _emit_parallel_completion(
            reporter, completed, total, int(result.page_number)
        )
        ordered[int(result.page_number)] = result
    return ordered


def _can_spawn_process_pool() -> bool:
    """Return True when spawning a ProcessPoolExecutor is safe on this host."""
    if os.name != "nt":
        return True
    main_mod = sys.modules.get("__main__")
    main_file = getattr(main_mod, "__file__", None)
    if not main_file or not isinstance(main_file, str):
        return False
    if main_file.startswith("<"):
        return False
    return Path(main_file).is_file()


def _convert_pages_parallel(
    *,
    pdf_path: Path,
    output_dir: Path,
    page_numbers: Sequence[int],
    config: PipelineConfig,
    machine: MachineProfile,
    reporter: _ProgressReporter,
    backend: str,
    n_workers: int,
    manual_overlays: Optional[List[Dict[str, Any]]] = None,
    element_overrides: Optional[Dict[Any, Any]] = None,
) -> List[PageConversionResult]:
    """Convert several pages on a pool while keeping the caller's page order."""

    total = len(page_numbers)
    payloads: List[Dict[str, Any]] = [
        {
            "pdf_path": str(pdf_path),
            "output_dir": str(output_dir),
            "page_number": int(number),
            "page_index": int(index),
            "total_selected": int(total),
            "config": config,
            "machine": machine,
            "manual_overlays": list(manual_overlays or []),
            "element_overrides": element_overrides,
        }
        for index, number in enumerate(page_numbers)
    ]
    # Announce the whole queued set at the start percent so the UI already shows
    # the requested page count while the pool ramps up.
    for index, number in enumerate(page_numbers):
        reporter.emit(
            "page_parse",
            index + 1,
            int(number),
            f"第 {index + 1}/{total} 页：并行 worker 已排队，解析 PDF 文本与矢量…",
            reporter.start,
        )

    ordered: Dict[int, PageConversionResult] = {}
    if backend == "process" and _can_spawn_process_pool():
        try:
            with ProcessPoolExecutor(max_workers=int(n_workers)) as pool:
                ordered = _collect_parallel_results(pool, payloads, reporter)
        except (
            BrokenProcessPool,
            OSError,
            MemoryError,
            EOFError,
            ImportError,
            RuntimeError,
        ) as exc:
            reporter.emit(
                "page_parse",
                0,
                0,
                f"多进程并行不可用（{type(exc).__name__}），已自动回退到多线程并行转换…",
                reporter.start,
            )
            ordered = {}
    if not ordered:
        with ThreadPoolExecutor(max_workers=int(n_workers)) as pool:
            ordered = _collect_parallel_results(pool, payloads, reporter)
    if len(ordered) != total:
        missing = [n for n in page_numbers if int(n) not in ordered]
        raise RuntimeError(f"parallel conversion returned {len(ordered)}/{total} pages; missing {missing}")
    return [ordered[int(number)] for number in page_numbers]


def _convert_single_page(
    *,
    doc: Any,
    page_number: int,
    page_index: int,
    total_selected: int,
    output_dir: Path,
    pdf_path: Path,
    config: PipelineConfig,
    machine: MachineProfile,
    handwriting: Optional[HandwritingEngine],
    vector_engine: VectorRasterEngine,
    formula_engine: FormulaEngine,
    gcode_generator: GCodeGenerator,
    reporter: _ProgressReporter,
    manual_overlays: Optional[List[Dict[str, Any]]] = None,
    element_overrides: Optional[Dict[Any, Any]] = None,
) -> PageConversionResult:
    """Convert exactly one PDF page (shared by every conversion path).

    The sequential loop, the ``ProcessPoolExecutor`` worker and the
    ``ThreadPoolExecutor`` fallback all call this function, so a page is
    byte-for-byte identical no matter which backend rendered it.

    ``doc`` must be a :class:`fitz.Document` owned by the calling thread or
    process (MuPDF documents are not thread safe).  Engines are supplied by the
    caller: long-lived in the sequential path, per-task in the parallel paths.
    """

    page = doc[page_number - 1]
    width_mm = float(page.rect.width) * PT_TO_MM
    height_mm = float(page.rect.height) * PT_TO_MM
    label = f"第 {page_index + 1}/{total_selected} 页"

    reporter.emit_page(
        "page_parse",
        page_index,
        page_number,
        f"{label}：解析 PDF 文本与矢量 / 噪音过滤…",
    )
    spans = extract_text_spans(page)
    drawings = extract_drawings(page)

    reporter.emit_page(
        "page_formula",
        page_index,
        page_number,
        f"{label}：复杂数学公式识别与原位单线化…",
    )
    formula_result = formula_engine.analyze(page, spans, drawings)

    reporter.emit_page(
        "page_handwrite",
        page_index,
        page_number,
        (
            f"{label}：原样直打——保留文档原始字形，原位单线化（不替换字体）…"
            if config.handwriting.direct_print
            else f"{label}：单线手写体排版与防溢出缩放…"
        ),
    )
    page_overrides = _resolve_page_element_overrides(
        element_overrides, page_number
    )
    text_spans = _select_text_spans(spans, formula_result, config, height_mm)
    missing_chars: Set[str] = set()
    system_chars: Set[str] = set()
    unresolved: Set[str] = set()
    fonts_used: Set[str] = set()
    if config.handwriting.direct_print:
        # 原样直打：never touch the .tfont handwriting engine.  The spans are
        # sliced out of ONE high-resolution grayscale render of the original
        # page and skeleton-traced in place, so the output reproduces the
        # document's own typography.
        exclusion_boxes = _direct_print_exclusions(page, spans, formula_result)
        text_polylines, text_elements = _render_direct_text_spans(
            page,
            text_spans,
            config,
            page_overrides=page_overrides,
            excluded_bboxes=exclusion_boxes,
        )
        text_layouts: List[Any] = []
        fonts_used.add(
            f"direct_print: original glyphs @{int(config.formula.render_dpi)}dpi "
            "(no font render)"
        )
    else:
        if handwriting is None:  # pragma: no cover - defensive
            raise RuntimeError("非直打模式需要 HandwritingEngine，但引擎未初始化")
        text_polylines, text_layouts, text_elements = _layout_text_spans(
            handwriting,
            text_spans,
            config,
            page_overrides=page_overrides,
            page_width_mm=width_mm,
        )
        for layout in text_layouts:
            missing_chars.update(layout.missing_chars)
            system_chars.update(layout.system_fallback_chars)
            unresolved.update(layout.unresolved_chars)
            fonts_used.update(layout.fonts_used)

    overlay_infos: List[Dict[str, Any]] = []
    if manual_overlays:
        if handwriting is None:  # pragma: no cover - defensive
            raise RuntimeError("补字（manual overlays）需要手写引擎，但引擎未初始化")
        overlay_polylines, overlay_infos = _layout_manual_overlays(
            handwriting,
            manual_overlays,
            page_number,
            width_mm,
            height_mm,
            config,
        )
        text_polylines.extend(overlay_polylines)
        fonts_used.add(Path(config.fonts.primary_font).name)
        for info in overlay_infos:
            missing_chars.update(info.get("missing_chars") or [])
            unresolved.update(info.get("unresolved_chars") or [])

    reporter.emit_page(
        "page_raster",
        page_index,
        page_number,
        f"{label}：嵌入 PNG/JPG 位图单线化…",
    )
    vector_polylines, vector_stats = vector_engine.build_layer(
        drawings,
        width_mm,
        height_mm,
        exclude_indices=formula_result.consumed_drawing_indices,
    )
    image_polylines, image_stats = vector_engine.build_image_layer(page, doc)

    # Apply element-level enable/disable, proportional scale, and dx/dy moves
    # for formula, vector and image elements.
    page_elements: List[Dict[str, Any]] = list(text_elements)

    formula_polylines_kept: List[Polyline] = []
    formula_transforms: Dict[int, Tuple[BBox, float, float, float]] = {}
    disabled_formula_regions: Set[int] = set()
    for f_idx, region in enumerate(formula_result.regions):
        eid = f"formula_{f_idx}"
        ov = page_overrides.get(eid, {})
        enabled = bool(ov.get("enabled", True))
        scale = _parse_positive_scale(ov.get("scale"), default=1.0)
        dx_mm, dy_mm = _parse_dx_dy(ov)
        orig_box = tuple(float(v) for v in region.bbox_mm)
        if not enabled:
            disabled_formula_regions.add(f_idx)
        else:
            formula_transforms[f_idx] = (orig_box, scale, dx_mm, dy_mm)
        new_box = _transform_bbox(orig_box, scale, dx_mm, dy_mm)
        is_mod = (
            not enabled
            or abs(scale - 1.0) > 1e-6
            or abs(dx_mm) > 1e-6
            or abs(dy_mm) > 1e-6
        )
        page_elements.append(
            {
                "id": eid,
                "kind": "formula",
                "label": f"公式块 #{f_idx + 1}",
                "text": str(region.text or "")[:80],
                "bbox_mm": [round(float(v), 3) for v in new_box],
                "original_bbox_mm": [round(float(v), 3) for v in orig_box],
                "scale": round(scale, 4),
                "dx_mm": round(dx_mm, 3),
                "dy_mm": round(dy_mm, 3),
                "polylines": int(region.polylines) if enabled else 0,
                "enabled": enabled,
                "modified": is_mod,
            }
        )
    for pl in formula_result.polylines:
        reg_no = pl.meta.get("region")
        if reg_no is not None and int(reg_no) in disabled_formula_regions:
            continue
        if reg_no is not None and int(reg_no) in formula_transforms:
            orig_box, scale, dx_mm, dy_mm = formula_transforms[int(reg_no)]
            pl = _transform_polyline(pl, orig_box, scale, dx_mm, dy_mm)
        formula_polylines_kept.append(pl)

    if vector_polylines:
        v_ov = page_overrides.get("vector_all", {})
        v_enabled = bool(v_ov.get("enabled", True))
        v_scale = _parse_positive_scale(v_ov.get("scale"), default=1.0)
        v_dx, v_dy = _parse_dx_dy(v_ov)
        v_box = bbox_of_points(
            pt for pl in vector_polylines for pt in pl.points
        )
        orig_v_box = (
            tuple(float(v) for v in v_box)
            if v_box is not None
            else (0.0, 0.0, float(width_mm), float(height_mm))
        )
        new_v_box = _transform_bbox(orig_v_box, v_scale, v_dx, v_dy)
        v_mod = (
            not v_enabled
            or abs(v_scale - 1.0) > 1e-6
            or abs(v_dx) > 1e-6
            or abs(v_dy) > 1e-6
        )
        page_elements.append(
            {
                "id": "vector_all",
                "kind": "vector",
                "label": f"矢量图形 / 表格线 ({len(vector_polylines)} 条)",
                "text": f"{len(vector_polylines)} 条矢量路径",
                "bbox_mm": [round(float(v), 3) for v in new_v_box],
                "original_bbox_mm": [round(float(v), 3) for v in orig_v_box],
                "scale": round(v_scale, 4),
                "dx_mm": round(v_dx, 3),
                "dy_mm": round(v_dy, 3),
                "polylines": len(vector_polylines) if v_enabled else 0,
                "enabled": v_enabled,
                "modified": v_mod,
            }
        )
        if not v_enabled:
            vector_polylines = []
        elif abs(v_scale - 1.0) > 1e-6 or abs(v_dx) > 1e-6 or abs(v_dy) > 1e-6:
            vector_polylines = [
                _transform_polyline(pl, orig_v_box, v_scale, v_dx, v_dy)
                for pl in vector_polylines
            ]

    disabled_images: Set[int] = set()
    image_transforms: Dict[int, Tuple[BBox, float, float, float]] = {}
    for detail in image_stats.get("details", []):
        img_idx = int(detail.get("index", 0))
        eid = f"image_{img_idx}"
        ov = page_overrides.get(eid, {})
        enabled = bool(ov.get("enabled", True))
        scale = _parse_positive_scale(ov.get("scale"), default=1.0)
        dx_mm, dy_mm = _parse_dx_dy(ov)
        raw_b = detail.get("bbox_mm", [0.0, 0.0, 0.0, 0.0])
        orig_box = (
            float(raw_b[0]),
            float(raw_b[1]),
            float(raw_b[2]),
            float(raw_b[3]),
        )
        if not enabled:
            disabled_images.add(img_idx)
        else:
            image_transforms[img_idx] = (orig_box, scale, dx_mm, dy_mm)
        new_box = _transform_bbox(orig_box, scale, dx_mm, dy_mm)
        mode_label = "线稿" if detail.get("mode") == "lineart" else "灰度图"
        is_mod = (
            not enabled
            or abs(scale - 1.0) > 1e-6
            or abs(dx_mm) > 1e-6
            or abs(dy_mm) > 1e-6
        )
        page_elements.append(
            {
                "id": eid,
                "kind": "image",
                "label": f"嵌入图片 #{img_idx + 1} ({mode_label})",
                "text": f"{detail.get('width_px', 0)}×{detail.get('height_px', 0)} px · {mode_label}",
                "bbox_mm": [round(float(v), 3) for v in new_box],
                "original_bbox_mm": [round(float(v), 3) for v in orig_box],
                "scale": round(scale, 4),
                "dx_mm": round(dx_mm, 3),
                "dy_mm": round(dy_mm, 3),
                "polylines": int(detail.get("polylines", 0)) if enabled else 0,
                "enabled": enabled,
                "modified": is_mod,
            }
        )
    if disabled_images or any(
        abs(t[1] - 1.0) > 1e-6 or abs(t[2]) > 1e-6 or abs(t[3]) > 1e-6
        for t in image_transforms.values()
    ):
        transformed_images: List[Polyline] = []
        for pl in image_polylines:
            idx = int(pl.meta.get("image_index", -1))
            if idx in disabled_images:
                continue
            if idx in image_transforms:
                orig_box, scale, dx_mm, dy_mm = image_transforms[idx]
                pl = _transform_polyline(pl, orig_box, scale, dx_mm, dy_mm)
            transformed_images.append(pl)
        image_polylines = transformed_images

    formula_fonts = {
        span.font
        for span in spans
        if span.index in formula_result.consumed_span_indices and span.font
    }
    fonts_used.update(f"{font} (formula preserved)" for font in formula_fonts)
    if config.formula.enabled and formula_polylines_kept:
        fonts_used.add(
            f"formula: original page render @{int(config.formula.render_dpi)}dpi"
        )

    reporter.emit_page(
        "page_optimize",
        page_index,
        page_number,
        f"{label}：重线去重、路径排序与生成 SVG / G-code…",
    )
    raw_layers = LayerBundle(
        vector=vector_polylines,
        text=text_polylines,
        formula=formula_polylines_kept,
        image=image_polylines,
    )
    layers, optimize_stats = _optimise_layers(raw_layers, config)

    base_name = f"page_{page_number:02d}"
    svg_path = output_dir / f"{base_name}.svg"
    gcode_path = output_dir / f"{base_name}.gcode"
    stats_path = output_dir / f"{base_name}_stats.json"

    if config.output.export_svg:
        export_svg(
            layers,
            width_mm,
            height_mm,
            svg_path,
            decimal_places=config.paths.svg_decimal_places,
        )
    else:
        svg_path = None  # type: ignore[assignment]

    warnings: List[str] = []
    if formula_result.regions and not formula_result.polylines:
        warnings.append(
            "formula region detected but produced no skeleton polylines"
        )
    if image_stats.get("image_count", 0) and not image_polylines:
        warnings.append("embedded image detected but produced no polylines")

    gcode_stats = gcode_generator.generate(
        layers,
        gcode_path,
        source_pdf=str(pdf_path),
        page_number=page_number,
        used_fonts=sorted(fonts_used),
        extra_warnings=warnings,
    )

    layers_path = save_layers_json(
        layers,
        output_dir / f"{base_name}_layers.json",
        extra={
            "page": page_number,
            "width_mm": round(width_mm, 4),
            "height_mm": round(height_mm, 4),
            "source_pdf": str(pdf_path),
        },
    )

    elements_path = output_dir / f"{base_name}_elements.json"
    with elements_path.open("w", encoding="utf-8") as handle:
        json.dump(
            {
                "page": page_number,
                "width_mm": round(width_mm, 4),
                "height_mm": round(height_mm, 4),
                "elements": page_elements,
            },
            handle,
            ensure_ascii=False,
            indent=2,
        )

    dedupe_stats = optimize_stats["vector"]["dedupe"] or {
        "before_segments": 0,
        "after_segments": 0,
        "removed_segments": 0,
    }
    stats: Dict[str, Any] = {
        "page": page_number,
        "source_pdf": str(pdf_path),
        "width_mm": round(width_mm, 4),
        "height_mm": round(height_mm, 4),
        "layers": gcode_stats["layers"],
        "layer_polylines": {
            name: len(getattr(layers, name)) for name in LayerBundle.LAYER_NAMES
        },
        "total_polylines": gcode_stats["total_polylines"],
        "total_segments": gcode_stats["total_segments"],
        "pen_down_length_mm": gcode_stats["pen_down_length_mm"],
        "travel_length_mm": gcode_stats["travel_length_mm"],
        "pen_lift_count": gcode_stats["pen_lift_count"],
        "estimated_time_sec": gcode_stats["estimated_time_sec"],
        "estimated_time_breakdown": gcode_stats["estimated_time_breakdown"],
        "bounds": gcode_stats["bounds"],
        "ink_bounds": gcode_stats.get("ink_bounds", {}),
        "out_of_bounds": gcode_stats["out_of_bounds"],
        "out_of_bounds_details": gcode_stats["out_of_bounds_details"],
        "soft_limits": gcode_stats["soft_limits"],
        "dedupe": {
            **dedupe_stats,
            "removed_segments": dedupe_stats.get("removed_segments", 0),
            "removed_ratio": round(
                dedupe_stats.get("removed_segments", 0)
                / max(1, dedupe_stats.get("before_segments", 0)),
                4,
            ),
        },
        "optimize": {
            name: {
                key: value
                for key, value in layer_info.items()
                if key != "dedupe"
            }
            for name, layer_info in optimize_stats.items()
        },
        "filter_stats": {
            "vector": vector_stats,
            "images": image_stats,
            "formula": formula_result.stats,
            "text_spans": len(text_spans),
            "skipped_spans": len(spans) - len(text_spans),
        },
        "formula_regions": len(formula_result.regions),
        "formula_polylines": len(formula_result.polylines),
        "image_count": image_stats.get("image_count", 0),
        "manual_overlays": overlay_infos,
        "manual_overlay_count": len(overlay_infos),
        "axis_status": gcode_stats.get("axis_status"),
        "page_origin": gcode_stats.get("page_origin"),
        "origin_reference": gcode_stats.get("origin_reference"),
        "origin_box": gcode_stats.get("origin_box"),
        "origin_page_xy": gcode_stats.get("origin_page_xy"),
        "flip_x": gcode_stats.get("flip_x"),
        "flip_y": gcode_stats.get("flip_y"),
        "swap_xy": gcode_stats.get("swap_xy"),
        "elements_count": len(page_elements),
        "elements_path": str(elements_path),
        "missing_chars": sorted(missing_chars),
        "system_fallback_chars": sorted(system_chars),
        "unresolved_chars": sorted(unresolved),
        "fonts_used": sorted(fonts_used),
        "warnings": gcode_stats["warnings"],
        "svg_path": str(svg_path) if svg_path else None,
        "gcode_path": str(gcode_path),
        "stats_path": str(stats_path),
        "layers_path": str(layers_path),
    }
    if config.handwriting.direct_print:
        # 原样直打 marker: no .tfont face was ever consulted for this page.
        stats["direct_print"] = True

    with stats_path.open("w", encoding="utf-8") as handle:
        json.dump(stats, handle, ensure_ascii=False, indent=2)

    return PageConversionResult(
        page_number=page_number,
        source_pdf=str(pdf_path),
        width_mm=width_mm,
        height_mm=height_mm,
        layers=layers,
        stats=stats,
        svg_path=svg_path if svg_path else None,
        gcode_path=gcode_path,
        stats_path=stats_path,
        layers_path=layers_path,
        warnings=list(gcode_stats["warnings"]),
        missing_chars=sorted(missing_chars),
        used_fonts=sorted(fonts_used),
    )


def _layout_manual_overlays(
    engine: HandwritingEngine,
    overlays: Sequence[Dict[str, Any]],
    page_number: int,
    page_width_mm: float,
    page_height_mm: float,
    config: PipelineConfig,
) -> Tuple[List[Polyline], List[Dict[str, Any]]]:
    """Render user-supplied PDF fill-in annotations into the ``text`` layer.

    Coordinates are top-left millimetres in page space; every block is wrapped
    to ``max_width_mm`` and clamped inside the page so an accidental coordinate
    can never push the pen outside the sheet.
    """
    polylines: List[Polyline] = []
    infos: List[Dict[str, Any]] = []
    for index, item in enumerate(overlays or []):
        if not isinstance(item, dict):
            continue
        try:
            overlay_page = int(item.get("page", 1))
        except (TypeError, ValueError):
            continue
        if overlay_page != int(page_number):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        try:
            x = float(item.get("x_mm", 0.0))
            y = float(item.get("y_mm", 0.0))
            font_size = float(item.get("font_size_mm", 5.0))
            line_spacing = float(item.get("line_spacing", 1.25))
        except (TypeError, ValueError):
            continue
        font_size = max(1.0, min(80.0, font_size))
        x = max(1.0, min(page_width_mm - 2.0, x))
        y = max(1.0, min(page_height_mm - 2.0, y))
        raw_max_width = item.get("max_width_mm")
        if raw_max_width in (None, ""):
            max_width = page_width_mm - x - 2.0
        else:
            try:
                max_width = float(raw_max_width)
            except (TypeError, ValueError):
                max_width = page_width_mm - x - 2.0
        max_width = max(5.0, min(page_width_mm - x - 2.0, max_width))
        align = str(item.get("align") or "left").lower()
        if align not in {"left", "center", "right"}:
            align = "left"
        line_height = font_size * max(0.8, line_spacing)
        available_height = max(1.0, page_height_mm - y - 2.0)
        max_lines = max(1, int(available_height / max(1e-6, line_height)))

        block, info = layout_text_block(
            engine,
            text,
            x_mm=x,
            top_mm=y,
            font_size_mm=font_size,
            max_width_mm=max_width,
            line_spacing=max(0.8, line_spacing),
            align=align,
            jitter_seed=int(config.handwriting.jitter_seed) + page_number * 1009 + index,
            max_lines=max_lines,
        )
        polylines.extend(block)
        infos.append(
            {
                "index": index,
                "page": overlay_page,
                "x_mm": round(x, 4),
                "y_mm": round(y, 4),
                "font_size_mm": round(font_size, 4),
                "max_width_mm": round(max_width, 4),
                "align": align,
                "text": text,
                "polylines": len(block),
                "max_lines": max_lines,
                "truncated": bool(info.get("lines", 0) >= max_lines),
                **info,
            }
        )
    return polylines, infos


def _select_text_spans(
    spans: Sequence[TextSpan],
    formula_result: Any,
    config: PipelineConfig,
    page_height: float,
) -> List[TextSpan]:
    noise = config.noise_filter
    selected: List[TextSpan] = []
    for span in spans:
        if span.index in formula_result.consumed_span_indices:
            continue
        if noise.remove_header_footer and _span_is_header_footer(
            span, page_height, noise.header_footer_margin_mm
        ):
            continue
        if _span_is_light(span, noise.text_luma_threshold):
            continue
        if noise.remove_placeholders and _span_is_placeholder(
            span, noise.placeholder_patterns
        ):
            continue
        if not span.text.strip():
            continue
        selected.append(span)
    return selected


def _parse_positive_scale(raw: Any, default: float = 1.0) -> float:
    if raw in (None, ""):
        return float(default)
    try:
        val = float(raw)
        if math.isfinite(val) and val > 0.0:
            return val
    except (TypeError, ValueError):
        pass
    return float(default)


def _parse_dx_dy(ov: Dict[str, Any]) -> Tuple[float, float]:
    try:
        dx = float(ov.get("dx_mm", 0.0) or 0.0)
        dy = float(ov.get("dy_mm", 0.0) or 0.0)
        if not (math.isfinite(dx) and math.isfinite(dy)):
            return (0.0, 0.0)
        return (dx, dy)
    except (TypeError, ValueError):
        return (0.0, 0.0)


def _transform_bbox(orig_box: BBox, scale: float, dx_mm: float, dy_mm: float) -> BBox:
    bx0, by0, bx1, by1 = (float(v) for v in orig_box)
    w = (bx1 - bx0) * scale
    h = (by1 - by0) * scale
    return (bx0 + dx_mm, by0 + dy_mm, bx0 + dx_mm + w, by0 + dy_mm + h)


def _transform_polyline(
    pl: Polyline, orig_box: BBox, scale: float, dx_mm: float, dy_mm: float
) -> Polyline:
    if abs(scale - 1.0) <= 1e-6 and abs(dx_mm) <= 1e-6 and abs(dy_mm) <= 1e-6:
        return pl
    ox, oy = float(orig_box[0]), float(orig_box[1])
    pts = [
        (ox + (float(x) - ox) * scale + dx_mm, oy + (float(y) - oy) * scale + dy_mm)
        for x, y in pl.points
    ]
    return Polyline(points=pts, closed=pl.closed, layer=pl.layer, meta=dict(pl.meta))


def _layout_text_spans(
    engine: HandwritingEngine,
    spans: Sequence[TextSpan],
    config: PipelineConfig,
    *,
    page_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    page_width_mm: Optional[float] = None,
) -> Tuple[List[Polyline], List[Any], List[Dict[str, Any]]]:
    polylines: List[Polyline] = []
    layouts: List[Any] = []
    elements: List[Dict[str, Any]] = []
    overrides = page_overrides or {}
    for span_index, span in enumerate(spans):
        eid = f"text_{span.index}"
        ov = overrides.get(eid, {})
        enabled = bool(ov.get("enabled", True))
        raw_size = ov.get("font_size_mm")
        custom_size: Optional[float] = None
        if raw_size not in (None, ""):
            try:
                val = float(raw_size)
                if math.isfinite(val) and val > 0:
                    custom_size = val
            except (TypeError, ValueError):
                custom_size = None
        raw_scale = ov.get("scale")
        has_box_scale = raw_scale not in (None, "")
        box_scale = _parse_positive_scale(raw_scale, default=1.0)
        raw_text = ov.get("text")
        override_text = str(raw_text) if raw_text is not None else None
        dx_mm, dy_mm = _parse_dx_dy(ov)

        effective_text = span.text if override_text is None else override_text
        if custom_size is not None:
            effective_size = custom_size
            effective_scale = custom_size / max(1e-6, float(span.size_mm))
        else:
            effective_scale = box_scale
            effective_size = float(span.size_mm) * box_scale

        is_modified = (
            custom_size is not None
            or (has_box_scale and abs(box_scale - 1.0) > 1e-6)
            or override_text is not None
            or abs(dx_mm) > 1e-6
            or abs(dy_mm) > 1e-6
        )

        # Always compute the unscaled rendered bbox so box-drag scaling and
        # translation match the exact on-canvas rectangle down to 0.001 mm.
        orig_rendered_bbox = tuple(float(v) for v in span.bbox_mm)
        rendered_bbox = orig_rendered_bbox
        poly_count = 0

        if enabled and effective_text.strip():
            if custom_size is not None and not has_box_scale:
                layout = engine.layout_span(
                    span,
                    span_index=span_index,
                    font_size_mm=custom_size,
                    override_text=override_text,
                    dx_mm=dx_mm,
                    dy_mm=dy_mm,
                    page_width_mm=page_width_mm,
                )
                layouts.append(layout)
                polylines.extend(layout.polylines)
                poly_count = len(layout.polylines)
                if layout.bbox is not None:
                    rendered_bbox = layout.bbox
            else:
                base_layout = engine.layout_span(
                    span,
                    span_index=span_index,
                    override_text=override_text,
                    page_width_mm=page_width_mm,
                )
                if base_layout.bbox is not None:
                    orig_rendered_bbox = tuple(float(v) for v in base_layout.bbox)
                transformed = [
                    _transform_polyline(pl, orig_rendered_bbox, box_scale, dx_mm, dy_mm)
                    for pl in base_layout.polylines
                ]
                layouts.append(base_layout)
                polylines.extend(transformed)
                poly_count = len(transformed)
                rendered_bbox = _transform_bbox(orig_rendered_bbox, box_scale, dx_mm, dy_mm)
        else:
            # Even when disabled, keep transformed bbox accurate so the user
            # can see and restore hidden boxes in their last dragged spot.
            rendered_bbox = _transform_bbox(orig_rendered_bbox, effective_scale, dx_mm, dy_mm)

        preview_text = effective_text.strip()
        short_label = preview_text[:28] + ("…" if len(preview_text) > 28 else "")
        elements.append(
            {
                "id": eid,
                "kind": "text",
                "span_index": int(span.index),
                "label": short_label or "(空文本)",
                "text": effective_text,
                "original_text": span.text,
                "bbox_mm": [round(float(v), 3) for v in rendered_bbox],
                "original_bbox_mm": [round(float(v), 3) for v in orig_rendered_bbox],
                "origin_mm": [round(float(v), 3) for v in span.origin_mm],
                "font": span.font,
                "font_size_mm": round(float(effective_size), 3),
                "original_font_size_mm": round(float(span.size_mm), 3),
                "scale": round(float(effective_scale), 4),
                "size_pt": round(float(effective_size) / PT_TO_MM, 2),
                "dx_mm": round(dx_mm, 3),
                "dy_mm": round(dy_mm, 3),
                "enabled": enabled,
                "modified": bool(is_modified or not enabled),
                "polylines": poly_count,
            }
        )
    return polylines, layouts, elements


#: Pixel cap for the single-pass direct-print render.  Mirrors the FormulaEngine
#: safety valve: an A4 page at 220 dpi is only ~4.7 M px, so this never triggers
#: in practice -- it simply bounds the worst-case allocation on a huge page.
_MAX_DIRECT_UNION_PIXELS = 25_000_000


def _direct_slice_box(
    span_box: BBox, neighbors: Sequence[BBox], pad: float, clearance: float
) -> BBox:
    """Grow ``span_box`` by ``pad`` mm, stopping short of neighbour spans.

    The tiny pad recovers anti-aliased glyph edges without ever crossing onto an
    adjacent span, so a traced span's crop never swallows its neighbour's ink.
    """
    x0, y0, x1, y1 = (float(v) for v in span_box)
    left, top, right, bottom = x0 - pad, y0 - pad, x1 + pad, y1 + pad
    for nb in neighbors:
        if nb is span_box:
            continue
        nb0, nb1, nb2, nb3 = (float(v) for v in nb)
        # Horizontal neighbours (share the vertical band) cap left / right.
        if nb3 > top and nb1 < bottom:
            if nb2 <= x0:
                left = max(left, min(x0, nb2 + clearance))
            elif nb0 >= x1:
                right = min(right, max(x1, nb0 - clearance))
        # Vertical neighbours (share the horizontal band) cap top / bottom.
        if nb2 > left and nb0 < right:
            if nb3 <= y0:
                top = max(top, min(y0, nb3 + clearance))
            elif nb1 >= y1:
                bottom = min(bottom, max(y1, nb1 - clearance))
    if right <= left or bottom <= top:
        return (x0, y0, x1, y1)
    return (left, top, right, bottom)


def _direct_print_exclusions(
    page: Any,
    spans: Sequence[TextSpan],
    formula_result: Any,
) -> List[BBox]:
    """Bboxes painted white while tracing a direct-print span.

    Every *other* text span, every detected formula region and every embedded
    image is masked out; the caller carves the current span's own box back out so
    touching characters are never clipped.  The span list intentionally includes
    the currently rendered span too -- the per-span ``included`` carve-back removes
    it from the mask.
    """
    boxes: List[BBox] = []
    for span in spans:
        boxes.append(tuple(float(v) for v in span.bbox_mm))  # type: ignore[arg-type]
    for region in getattr(formula_result, "regions", []) or []:
        boxes.append(tuple(float(v) for v in region.bbox_mm))  # type: ignore[arg-type]
    try:
        infos = page.get_image_info(xrefs=True)
    except Exception:
        infos = []
    for info in infos:
        bbox = info.get("bbox")
        if not bbox:
            continue
        box = (
            float(bbox[0]) * PT_TO_MM,
            float(bbox[1]) * PT_TO_MM,
            float(bbox[2]) * PT_TO_MM,
            float(bbox[3]) * PT_TO_MM,
        )
        if box[2] - box[0] > 0.1 and box[3] - box[1] > 0.1:
            boxes.append(box)
    return boxes


def _render_direct_text_spans(
    page: Any,
    spans: Sequence[TextSpan],
    config: PipelineConfig,
    *,
    page_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    excluded_bboxes: Optional[Sequence[BBox]] = None,
) -> Tuple[List[Polyline], List[Dict[str, Any]]]:
    """原样直打 (direct print): reproduce the page's *own* typography.

    Unlike :func:`_layout_text_spans` this path never touches the
    :class:`HandwritingEngine` / ``.tfont`` faces.  All enabled text spans are
    rasterised ONCE at ``config.formula.render_dpi`` (with a per-span fallback if
    the union would exceed :data:`_MAX_DIRECT_UNION_PIXELS`), then every span's
    own crop is skeletonised into monoline ``text`` polylines.  Neighbouring
    spans / formula regions / embedded images are painted white in each crop so
    no ink is duplicated, while the span's own box is always carved back out.

    Returns ``(polylines, elements)`` where ``elements`` uses the same schema as
    the handwriting layout path (plus ``meta.source == "direct_render"`` on every
    polyline) so the Web editor, ``page_XX_elements.json`` and the preview all
    work unchanged.
    """
    overrides = page_overrides or {}
    formula = config.formula
    dpi = int(formula.render_dpi) or 220
    zoom = dpi / 72.0
    try:
        page_rect = page.rect
    except Exception:
        page_rect = None

    polylines: List[Polyline] = []
    elements: List[Dict[str, Any]] = []

    # -- pass 1: parse overrides + build the union of enabled spans ------------
    all_boxes: List[BBox] = [tuple(float(v) for v in s.bbox_mm) for s in spans]  # type: ignore[misc]
    renderable: List[Tuple[TextSpan, Dict[str, Any], float, float, float, float, float]] = []
    for span in spans:
        eid = f"text_{span.index}"
        ov = overrides.get(eid, {})
        enabled = bool(ov.get("enabled", True))
        raw_size = ov.get("font_size_mm")
        custom_size: Optional[float] = None
        if raw_size not in (None, ""):
            try:
                val = float(raw_size)
                if math.isfinite(val) and val > 0:
                    custom_size = val
            except (TypeError, ValueError):
                custom_size = None
        box_scale = _parse_positive_scale(ov.get("scale"), default=1.0)
        dx_mm, dy_mm = _parse_dx_dy(ov)
        if custom_size is not None and span.size_mm > 0:
            effective_scale = custom_size / max(1e-6, float(span.size_mm))
        else:
            effective_scale = box_scale
        renderable.append((span, ov, enabled, effective_scale, dx_mm, dy_mm, custom_size or 0.0))

    # Union clip: only the *enabled, non-blank* spans get rasterised.
    union: Optional[fitz.Rect] = None
    for span, _ov, enabled, _scale, _dx, _dy, _cs in renderable:
        if not enabled or not str(span.text or "").strip():
            continue
        rect = fitz.Rect(
            span.bbox_mm[0] / PT_TO_MM,
            span.bbox_mm[1] / PT_TO_MM,
            span.bbox_mm[2] / PT_TO_MM,
            span.bbox_mm[3] / PT_TO_MM,
        )
        if page_rect is not None:
            rect = rect & page_rect
        if rect.is_empty:
            continue
        union = rect if union is None else (union | rect)

    union_image: Optional[np.ndarray] = None
    union_bbox: Optional[BBox] = None
    if union is not None:
        est_pixels = (union.width * zoom + 1.0) * (union.height * zoom + 1.0)
        if est_pixels <= _MAX_DIRECT_UNION_PIXELS:
            try:
                pixmap = page.get_pixmap(
                    clip=union, dpi=dpi, colorspace=fitz.csGRAY, alpha=False
                )
                samples = np.frombuffer(pixmap.samples, dtype=np.uint8)
                arr = samples.reshape(pixmap.height, pixmap.width).copy()
                ux0 = float(pixmap.x) / zoom * PT_TO_MM
                uy0 = float(pixmap.y) / zoom * PT_TO_MM
                union_image = arr
                union_bbox = (
                    ux0,
                    uy0,
                    ux0 + pixmap.width / zoom * PT_TO_MM,
                    uy0 + pixmap.height / zoom * PT_TO_MM,
                )
            except Exception:
                union_image, union_bbox = None, None

    def _slice_crop(box: BBox):
        """Return ``(image, origin_x, origin_y, pitch_x, pitch_y)`` for ``box``."""
        if union_image is not None and union_bbox is not None:
            (
                image,
                _sub_bbox,
                origin_x,
                origin_y,
                pitch_x,
                pitch_y,
            ) = FormulaEngine._slice_page_image(union_image, union_bbox, box)
            if image is None or image.size == 0:
                return None
            return (image, origin_x, origin_y, pitch_x, pitch_y)
        # Per-span fallback: render exactly this (tiny) box.
        clip = fitz.Rect(
            box[0] / PT_TO_MM,
            box[1] / PT_TO_MM,
            box[2] / PT_TO_MM,
            box[3] / PT_TO_MM,
        )
        if page_rect is not None:
            clip = clip & page_rect
        if clip.is_empty:
            return None
        try:
            pm = page.get_pixmap(
                clip=clip, dpi=dpi, colorspace=fitz.csGRAY, alpha=False
            )
            image = np.frombuffer(pm.samples, dtype=np.uint8).reshape(
                pm.height, pm.width
            ).copy()
        except Exception:
            return None
        if image.size == 0 or pm.width <= 0 or pm.height <= 0:
            return None
        pitch = PT_TO_MM / zoom
        origin_x = float(pm.x) * pitch
        origin_y = float(pm.y) * pitch
        return (image, origin_x, origin_y, pitch, pitch)

    def _slice_neighbours(span: TextSpan) -> List[BBox]:
        return [box for box in all_boxes if box != tuple(float(v) for v in span.bbox_mm)]

    # -- pass 2: crop + skeletonise each enabled span --------------------------
    for span, ov, enabled, effective_scale, dx_mm, dy_mm, custom_size in renderable:
        orig_box: BBox = tuple(float(v) for v in span.bbox_mm)  # type: ignore[assignment]
        rendered_bbox: BBox = orig_box
        poly_count = 0
        text = str(span.text or "")
        effective_size = (
            float(custom_size)
            if custom_size
            else float(span.size_mm) * effective_scale
        )

        if enabled and text.strip():
            crop_box = _direct_slice_box(orig_box, _slice_neighbours(span), pad=0.25, clearance=0.2)
            crop = _slice_crop(crop_box)
            if crop is not None:
                image, origin_x, origin_y, pitch_x, pitch_y = crop
                sub_box = (
                    origin_x,
                    origin_y,
                    origin_x + image.shape[1] * pitch_x,
                    origin_y + image.shape[0] * pitch_y,
                )
                # Mask every other text span / formula region / embedded image
                # that touches this crop; the current span's own box is carved
                # back out so touching characters inside it are never clipped.
                excluded = [
                    box
                    for box in (excluded_bboxes or ())
                    if bbox_intersection(sub_box, box) is not None
                ]
                masked = FormulaEngine._mask_excluded_pixels(
                    image,
                    sub_box,
                    excluded,
                    (orig_box,),
                )

                def to_world(
                    px: float,
                    py: float,
                    _ox: float = origin_x,
                    _oy: float = origin_y,
                    _sx: float = pitch_x,
                    _sy: float = pitch_y,
                ) -> Tuple[float, float]:
                    return (_ox + (px + 0.5) * _sx, _oy + (py + 0.5) * _sy)

                strokes = skeletonize_and_trace(
                    masked,
                    to_world,
                    dark_threshold=float(formula.binary_threshold),
                    min_component_px=2,
                    min_length_mm=min(0.35, float(formula.min_polyline_length_mm)),
                    simplify_tolerance_mm=float(formula.simplify_tolerance_mm),
                    # "原样直打" shares the formula engine's continuity knobs so the
                    # original typography comes out as silky continuous strokes too.
                    close_gaps=bool(getattr(formula, "close_hairline_gaps", False)),
                    prune_spur_px=int(getattr(formula, "prune_spur_px", 0) or 0),
                    smooth_iterations=int(getattr(formula, "smooth_iterations", 0) or 0),
                    chain_junctions=bool(getattr(formula, "chain_junctions", False)),
                    chain_max_gap_mm=float(getattr(formula, "chain_max_gap_mm", 0.35)),
                    chain_max_turn_deg=float(getattr(formula, "chain_max_turn_deg", 70.0)),
                    chain_absorb_short_mm=float(getattr(formula, "chain_absorb_short_mm", 0.0) or 0.0),
                )
                span_polylines: List[Polyline] = []
                for stroke in strokes:
                    poly = Polyline(
                        points=stroke,
                        layer="text",
                        meta={"source": "direct_render", "span_index": int(span.index)},
                    )
                    span_polylines.append(poly)
                if (
                    abs(effective_scale - 1.0) > 1e-6
                    or abs(dx_mm) > 1e-6
                    or abs(dy_mm) > 1e-6
                ):
                    span_polylines = [
                        _transform_polyline(pl, orig_box, effective_scale, dx_mm, dy_mm)
                        for pl in span_polylines
                    ]
                polylines.extend(span_polylines)
                poly_count = len(span_polylines)
                rendered_bbox = _transform_bbox(
                    orig_box, effective_scale, dx_mm, dy_mm
                )
            else:
                rendered_bbox = _transform_bbox(
                    orig_box, effective_scale, dx_mm, dy_mm
                )
        else:
            rendered_bbox = _transform_bbox(orig_box, effective_scale, dx_mm, dy_mm)

        preview_text = text.strip()
        short_label = preview_text[:28] + ("…" if len(preview_text) > 28 else "")
        is_modified = (
            bool(custom_size)
            or abs(effective_scale - 1.0) > 1e-6
            or abs(dx_mm) > 1e-6
            or abs(dy_mm) > 1e-6
        )
        elements.append(
            {
                "id": f"text_{span.index}",
                "kind": "text",
                "span_index": int(span.index),
                "label": short_label or "(空文本)",
                "text": text,
                "original_text": span.text,
                "bbox_mm": [round(float(v), 3) for v in rendered_bbox],
                "original_bbox_mm": [round(float(v), 3) for v in orig_box],
                "origin_mm": [round(float(v), 3) for v in span.origin_mm],
                "font": span.font,
                "font_size_mm": round(float(effective_size), 3),
                "original_font_size_mm": round(float(span.size_mm), 3),
                "scale": round(float(effective_scale), 4),
                "size_pt": round(float(effective_size) / PT_TO_MM, 2),
                "dx_mm": round(dx_mm, 3),
                "dy_mm": round(dy_mm, 3),
                "enabled": enabled,
                "modified": bool(is_modified or not enabled),
                "polylines": poly_count,
            }
        )
    return polylines, elements


def _optimise_layers(
    layers: LayerBundle, config: PipelineConfig
) -> Tuple[LayerBundle, Dict[str, Dict[str, Any]]]:
    optimised = LayerBundle()
    stats: Dict[str, Dict[str, Any]] = {}
    for name, polylines in layers.items():
        if name == "vector":
            result, info = optimize_layer(
                name, polylines, config.paths, dedupe=True, merge=True
            )
        elif name == "text":
            result, info = optimize_layer(
                name, polylines, config.paths, dedupe=False, merge=True
            )
        else:
            result, info = optimize_layer(
                name, polylines, config.paths, dedupe=False, merge=True
            )
        setattr(optimised, name, result)
        stats[name] = info
    return optimised, stats
