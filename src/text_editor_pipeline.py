"""Manual plain-text -> monoline handwriting -> G-code pipeline.

This is the "type / paste any text" sibling of :mod:`src.pdf_pipeline`.  It
re-uses the exact same glyph sources (374 migrated ``.tfont`` files with the
three-level fallback), jitter model, path optimiser, G-code generator and
G-code previewer, so its output is byte-for-byte structurally identical to a
PDF conversion (``page_XX.svg`` / ``.gcode`` / ``_stats.json`` / previews /
``index.html``).
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from .gcode_generator import GCodeGenerator
from .handwrite_engine import HandwritingEngine, is_cjk
from .models import (
    FontConfig,
    HandwritingConfig,
    LayerBundle,
    MachineProfile,
    PageConversionResult,
    PipelineConfig,
    Polyline,
    save_layers_json,
)
from .path_optimizer import export_svg, optimize_layer

ProgressCallback = Callable[[Dict[str, Any]], None]

# Latin runs are kept together so English words are never split mid-word.
_BREAK_CHARS = " \t\u3000"
# Punctuation that should stay glued to the previous character/word.
_TRAILING_PUNCT = "，。、；：！？）》】」』,.;:!?)]}%°"


def _resolve_font_path(value: str) -> Optional[Path]:
    """Resolve ``.tfont`` absolute path or a (partial) font name."""
    root = Path(__file__).resolve().parents[1]
    candidate = Path(value).expanduser()
    if candidate.is_file():
        return candidate.resolve()
    if candidate.is_absolute():
        return None
    for base in (root, root / "fonts_tfont"):
        direct = base / candidate
        if direct.is_file():
            return direct.resolve()
    font_dir = root / "fonts_tfont"
    if not font_dir.is_dir():
        return None
    wanted = value if value.lower().endswith(".tfont") else value + ".tfont"
    exact = font_dir / wanted
    if exact.is_file():
        return exact.resolve()
    value_cf = value.casefold()
    matches = sorted(
        (path for path in font_dir.glob("*.tfont") if value_cf in path.name.casefold()),
        key=lambda path: (len(path.name), path.name.casefold()),
    )
    return matches[0].resolve() if matches else None


def _normalise_configs(    pipeline_config: Union[PipelineConfig, Dict[str, Any], str, Path, None],
    machine_profile: Union[MachineProfile, Dict[str, Any], str, Path, None],
) -> Tuple[PipelineConfig, MachineProfile]:
    if isinstance(pipeline_config, PipelineConfig):
        config = pipeline_config
    elif isinstance(pipeline_config, dict):
        config = PipelineConfig.from_dict(pipeline_config)
    elif isinstance(pipeline_config, (str, Path)):
        config = PipelineConfig.load(pipeline_config)
    else:
        config = PipelineConfig.load()

    if isinstance(machine_profile, MachineProfile):
        machine = machine_profile
    elif isinstance(machine_profile, dict):
        machine = MachineProfile.from_dict(machine_profile)
    elif isinstance(machine_profile, (str, Path)):
        machine = MachineProfile.load(machine_profile)
    else:
        machine = MachineProfile.load()
    return config, machine


@dataclass
class TextEditorOptions:
    """All user-facing knobs of the manual text editor."""

    text: str = ""
    font_path: Optional[str] = None
    font_size_mm: float = 5.5
    line_spacing: float = 1.6
    char_spacing_factor: float = 1.15
    cjk_min_advance_ratio: float = 0.85
    align: str = "left"
    margin_left_mm: float = 15.0
    margin_right_mm: float = 15.0
    margin_top_mm: float = 15.0
    margin_bottom_mm: float = 15.0
    jitter_strength: float = 0.35
    jitter_seed: int = 20240601
    paper_width_mm: float = 210.0
    paper_height_mm: float = 297.0
    draw_ruled_lines: bool = False

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "TextEditorOptions":
        data = data or {}
        values: Dict[str, Any] = {}
        for name in cls.__dataclass_fields__:  # type: ignore[attr-defined]
            if name in data and data[name] is not None:
                values[name] = data[name]
        options = cls(**values)
        options.align = str(options.align).lower()
        if options.align not in {"left", "center", "right"}:
            options.align = "left"
        if isinstance(options.draw_ruled_lines, str):
            options.draw_ruled_lines = options.draw_ruled_lines.strip().lower() in {
                "1", "true", "yes", "on", "y",
            }
        else:
            options.draw_ruled_lines = bool(options.draw_ruled_lines)
        return options


class _Progress:
    def __init__(self, callback: Optional[ProgressCallback], total_pages: int) -> None:
        self.callback = callback
        self.total_pages = max(1, int(total_pages))
        self._last = 0.0
        self._started = time.monotonic()

    def emit(
        self,
        percent: float,
        stage: str,
        message: str,
        *,
        page_number: int = 0,
        current_page: int = 0,
    ) -> None:
        if self.callback is None:
            return
        value = max(self._last, min(100.0, float(percent)))
        self._last = value
        try:
            self.callback(
                {
                    "percent": round(value, 4),
                    "current_page": int(current_page),
                    "total_pages": int(self.total_pages),
                    "page_number": int(page_number),
                    "stage": stage,
                    "message": message,
                    "elapsed_sec": round(time.monotonic() - self._started, 3),
                }
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Measuring / wrapping
# ---------------------------------------------------------------------------
def _measure_chars(
    engine: HandwritingEngine,
    text: str,
    em: float,
    spacing_factor: float,
    cjk_ratio: float,
) -> Tuple[Dict[str, float], float, float]:
    """Return per-char advances (mm) plus the maximum ascent / descent (mm)."""
    spacing_factor = max(0.25, min(3.0, float(spacing_factor)))
    cjk_ratio = max(0.0, min(2.0, float(cjk_ratio)))
    cache: Dict[str, float] = {}
    advances: Dict[str, float] = {}
    max_ascent = 0.0
    max_descent = 0.0
    for ch in text:
        if ch in advances:
            continue
        resolved = engine.provider.get(ch)
        if resolved is None:
            # Unknown glyph is skipped by the engine; reserve a nominal advance.
            advances[ch] = max(0.35, cjk_ratio if is_cjk(ch) else 0.35) * em
            continue
        _strokes, box, advance_em, _source = resolved
        advance = advance_em * spacing_factor * em
        if is_cjk(ch):
            advance = max(advance, cjk_ratio * em)
        advances[ch] = max(0.02 * em, advance)
        max_ascent = max(max_ascent, max(0.0, -float(box[1])) * em)
        max_descent = max(max_descent, max(0.0, float(box[3])) * em)
    return advances, max_ascent, max_descent


def _tokenize(line: str) -> List[str]:
    """Split a line into unbreakable tokens (CJK per char, Latin words)."""
    tokens: List[str] = []
    buffer: List[str] = []

    def flush() -> None:
        if buffer:
            tokens.append("".join(buffer))
            buffer.clear()

    for ch in line:
        if ch in _BREAK_CHARS or is_cjk(ch):
            flush()
            if ch in _BREAK_CHARS:
                # Keep the run of spaces as its own token so indentation and
                # word gaps survive.
                if tokens and tokens[-1].isspace():
                    tokens[-1] += ch
                else:
                    tokens.append(ch)
            else:
                tokens.append(ch)
        else:
            buffer.append(ch)
    flush()
    return tokens


def _wrap_line(
    line: str, advances: Dict[str, float], max_width_mm: float
) -> List[str]:
    """Greedy token wrap that never splits Latin words unless unavoidable."""
    if not line:
        return [""]
    max_width = max(1.0, float(max_width_mm))
    tokens = _tokenize(line)
    result: List[str] = []
    current = ""
    current_width = 0.0

    def width_of(value: str) -> float:
        return sum(advances.get(ch, 0.0) for ch in value)

    def push_current() -> None:
        nonlocal current, current_width
        result.append(current)
        current = ""
        current_width = 0.0

    for token in tokens:
        token_width = width_of(token)
        if token.isspace() and not current:
            # Leading indentation: keep it even on an otherwise empty line.
            current += token
            current_width += token_width
            continue
        if current_width + token_width <= max_width + 1e-9 or not current.strip():
            # A single token wider than the line is split per character below.
            if token_width > max_width and not token.isspace():
                if current.strip():
                    push_current()
                for ch in token:
                    ch_width = advances.get(ch, 0.0)
                    if current and current_width + ch_width > max_width + 1e-9:
                        push_current()
                    current += ch
                    current_width += ch_width
                continue
            current += token
            current_width += token_width
            continue
        if token and token[0] in _TRAILING_PUNCT:
            if current_width + token_width <= max_width + 1e-9:
                current += token
                current_width += token_width
            else:
                push_current()
                current = token
                current_width = token_width
            push_current()
            continue
        push_current()
        if token.isspace():
            current = token
            current_width = token_width
        else:
            current = token
            current_width = token_width
    if current or not result:
        result.append(current)
    return result


# ---------------------------------------------------------------------------
# Reusable block layout (also used by PDF manual overlays)
# ---------------------------------------------------------------------------
def layout_text_block(
    engine: HandwritingEngine,
    text: str,
    *,
    x_mm: float,
    top_mm: float,
    font_size_mm: float,
    max_width_mm: float,
    line_spacing: float = 1.6,
    char_spacing_factor: Optional[float] = None,
    cjk_min_advance_ratio: Optional[float] = None,
    align: str = "left",
    jitter_seed: int = 20240601,
    max_lines: Optional[int] = None,
) -> Tuple[List[Polyline], Dict[str, Any]]:
    """Lay out a possibly multi-line text block at a top-left anchor.

    ``top_mm`` is the top of the first line (not the baseline).  The function
    wraps to ``max_width_mm`` and returns the generated polylines plus a small
    diagnostic dict.  It never scales glyphs, so the requested ``font_size_mm``
    is honoured exactly; only line wrapping prevents horizontal overflow.
    """
    config = engine.config
    if char_spacing_factor is not None:
        config.char_spacing_factor = max(0.25, min(3.0, float(char_spacing_factor)))
    if cjk_min_advance_ratio is not None:
        config.cjk_min_advance_ratio = max(0.0, min(2.0, float(cjk_min_advance_ratio)))
    spacing = float(config.char_spacing_factor)
    cjk_ratio = float(config.cjk_min_advance_ratio)

    em = float(font_size_mm)
    advances, ascent_mm, descent_mm = _measure_chars(
        engine, text, em, spacing, cjk_ratio
    )
    ascent_mm = ascent_mm or em * 0.86
    descent_mm = descent_mm or em * 0.24
    line_height = em * max(0.8, float(line_spacing))

    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    wrapped: List[str] = []
    for raw in raw_lines:
        wrapped.extend(_wrap_line(raw, advances, max_width_mm))
    if max_lines is not None:
        wrapped = wrapped[: max(1, int(max_lines))]

    polylines: List[Polyline] = []
    baseline = float(top_mm) + ascent_mm + 0.04 * em
    line_index = 0
    missing: set[str] = set()
    unresolved: set[str] = set()
    system_chars: set[str] = set()
    for line in wrapped:
        if align in ("center", "right"):
            layout_text = line.strip()
        else:
            layout_text = line
        if not layout_text:
            baseline += line_height
            line_index += 1
            continue
        width = sum(advances.get(ch, 0.0) for ch in layout_text)
        if align == "center":
            origin_x = float(x_mm) + max(0.0, (max_width_mm - width) / 2.0)
        elif align == "right":
            origin_x = float(x_mm) + max(0.0, max_width_mm - width)
        else:
            origin_x = float(x_mm)
        result = engine.layout_text(
            layout_text,
            origin=(origin_x, baseline),
            font_size_mm=em,
            seed=int(jitter_seed) + line_index * 7919,
            meta={"editor_line": line_index},
        )
        polylines.extend(result.polylines)
        missing.update(result.missing_chars)
        unresolved.update(result.unresolved_chars)
        system_chars.update(result.system_fallback_chars)
        baseline += line_height
        line_index += 1

    info = {
        "lines": len(wrapped),
        "line_height_mm": round(line_height, 4),
        "ascent_mm": round(ascent_mm, 4),
        "descent_mm": round(descent_mm, 4),
        "max_width_mm": round(float(max_width_mm), 4),
        "polylines": len(polylines),
        "bbox": _bbox(polylines),
        "missing_chars": sorted(missing),
        "unresolved_chars": sorted(unresolved),
        "system_fallback_chars": sorted(system_chars),
    }
    return polylines, info


def _bbox(polylines: Sequence[Polyline]) -> Optional[List[float]]:
    xs: List[float] = []
    ys: List[float] = []
    for polyline in polylines:
        for x, y in polyline.points:
            xs.append(x)
            ys.append(y)
    if not xs:
        return None
    return [round(min(xs), 4), round(min(ys), 4), round(max(xs), 4), round(max(ys), 4)]


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------
def convert_text(
    text: Optional[str] = None,
    output_dir: Union[str, Path] = "output/text",
    pipeline_config: Union[PipelineConfig, Dict[str, Any], str, Path, None] = None,
    machine_profile: Union[MachineProfile, Dict[str, Any], str, Path, None] = None,
    *,
    options: Optional[TextEditorOptions] = None,
    render_previews: bool = True,
    progress_callback: Optional[ProgressCallback] = None,
    **kwargs: Any,
) -> List[PageConversionResult]:
    """Convert plain text to paginated handwriting SVG / G-code artefacts."""
    config, machine = _normalise_configs(pipeline_config, machine_profile)
    if options is None:
        payload = dict(kwargs)
        if text is not None:
            payload["text"] = text
        options = TextEditorOptions.from_dict(payload)
    elif text is not None:
        options.text = text

    if not str(options.text or "").strip():
        raise ValueError("请输入要手写的文字内容")

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Font override -------------------------------------------------------
    if options.font_path:
        candidate = _resolve_font_path(str(options.font_path))
        if candidate is None:
            raise FileNotFoundError(f".tfont 字库不存在：{options.font_path}")
        config.fonts = FontConfig(**{
            **{name: getattr(config.fonts, name) for name in FontConfig.__dataclass_fields__},
            "primary_font": str(candidate),
        })

    config.handwriting.jitter_strength = max(
        0.0, min(1.0, float(options.jitter_strength))
    )
    config.handwriting.jitter_seed = int(options.jitter_seed)
    config.handwriting.char_spacing_factor = max(
        0.25, min(3.0, float(options.char_spacing_factor))
    )
    config.handwriting.cjk_min_advance_ratio = max(
        0.0, min(2.0, float(options.cjk_min_advance_ratio))
    )

    paper_w = max(40.0, float(options.paper_width_mm))
    paper_h = max(40.0, float(options.paper_height_mm))
    left = max(0.0, float(options.margin_left_mm))
    right = max(0.0, float(options.margin_right_mm))
    top = max(0.0, float(options.margin_top_mm))
    bottom = max(0.0, float(options.margin_bottom_mm))
    content_w = paper_w - left - right
    if content_w <= 5.0:
        raise ValueError("左右页边距过大：可用书写宽度不足 5 mm")
    content_h = paper_h - top - bottom
    if content_h <= 5.0:
        raise ValueError("上下页边距过大：可用书写高度不足 5 mm")

    em = max(1.0, float(options.font_size_mm))
    if em > content_w:
        raise ValueError(
            f"字号 {em:.1f} mm 超过可用书写宽度 {content_w:.1f} mm，请调小字号或页边距"
        )
    if top + em > paper_h - bottom + 1e-9:
        raise ValueError("字号 + 上下页边距超过纸张高度，请调小字号或页边距")
    line_height = em * max(0.8, float(options.line_spacing))

    progress = _Progress(progress_callback, 1)
    progress.emit(0.0, "init", "加载 .tfont 字库并测量字形步进…", current_page=0)

    engine = HandwritingEngine(config.handwriting, config.fonts)
    gcode_generator = GCodeGenerator(machine)
    try:
        advances, ascent_mm, descent_mm = _measure_chars(
            engine, options.text, em,
            float(config.handwriting.char_spacing_factor),
            float(config.handwriting.cjk_min_advance_ratio),
        )
        ascent_mm = ascent_mm or em * 0.86
        descent_mm = descent_mm or em * 0.24

        raw_lines = (
            options.text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        )
        wrapped: List[str] = []
        for raw in raw_lines:
            wrapped.extend(_wrap_line(raw, advances, content_w))
        if not wrapped:
            wrapped = [""]

        first_baseline = top + ascent_mm + 0.02 * em
        last_baseline = paper_h - bottom - descent_mm
        lines_per_page = max(
            1, int(math.floor((last_baseline - first_baseline) / line_height)) + 1
        )

        # Pre-split lines into pages so progress knows the real total.
        pages: List[List[str]] = [[]]
        baseline = first_baseline
        for line in wrapped:
            if baseline + descent_mm > paper_h - bottom + 1e-9 and pages[-1]:
                pages.append([])
                baseline = first_baseline
            pages[-1].append(line)
            baseline += line_height

        # Never emit a page that only contains blank lines (common with
        # trailing manual blank lines); keep at least one page.
        pages = [page for page in pages if any(line.strip() for line in page)] or [[""]]

        progress.total_pages = len(pages)
        progress.emit(
            4.0,
            "layout",
            f"排版完成：{len(wrapped)} 行，自动分为 {len(pages)} 页。",
            current_page=0,
        )

        results: List[PageConversionResult] = []
        missing_chars: set[str] = set()
        unresolved: set[str] = set()
        system_chars: set[str] = set()
        fonts_used: set[str] = set()

        for page_index, page_lines in enumerate(pages):
            text_polylines: List[Polyline] = []
            vector_polylines: List[Polyline] = []
            baseline = first_baseline
            for line_index, line in enumerate(page_lines):
                if options.align in ("center", "right"):
                    layout_text = line.strip()
                else:
                    layout_text = line
                if not layout_text:
                    baseline += line_height
                    continue
                width = sum(advances.get(ch, 0.0) for ch in layout_text)
                if options.align == "center":
                    origin_x = left + max(0.0, (content_w - width) / 2.0)
                elif options.align == "right":
                    origin_x = left + max(0.0, content_w - width)
                else:
                    origin_x = left
                layout = engine.layout_text(
                    layout_text,
                    origin=(origin_x, baseline),
                    font_size_mm=em,
                    seed=int(options.jitter_seed) + (page_index * 100003) + line_index * 7919,
                    meta={"page": page_index + 1, "editor_line": line_index},
                )
                text_polylines.extend(layout.polylines)
                missing_chars.update(layout.missing_chars)
                unresolved.update(layout.unresolved_chars)
                system_chars.update(layout.system_fallback_chars)
                fonts_used.update(layout.fonts_used)
                if options.draw_ruled_lines:
                    y_rule = min(
                        paper_h - bottom,
                        baseline + max(0.0, descent_mm) * 0.65,
                    )
                    vector_polylines.append(
                        Polyline(
                            points=[(left, y_rule), (left + content_w, y_rule)],
                            layer="vector",
                            meta={"ruled_line": True, "editor_line": line_index},
                        )
                    )
                baseline += line_height

            raw_layers = LayerBundle(
                vector=vector_polylines, text=text_polylines
            )
            layers, optimize_stats = _optimise(raw_layers, config)

            page_number = page_index + 1
            stem = f"page_{page_number:02d}"
            svg_path = output_dir / f"{stem}.svg"
            gcode_path = output_dir / f"{stem}.gcode"
            stats_path = output_dir / f"{stem}_stats.json"

            if config.output.export_svg:
                export_svg(
                    layers,
                    paper_w,
                    paper_h,
                    svg_path,
                    decimal_places=config.paths.svg_decimal_places,
                )
            else:
                svg_path = None  # type: ignore[assignment]

            gcode_stats = gcode_generator.generate(
                layers,
                gcode_path,
                source_pdf="manual text editor",
                page_number=page_number,
                used_fonts=sorted(fonts_used),
            )

            layers_path = save_layers_json(
                layers,
                output_dir / f"{stem}_layers.json",
                extra={
                    "page": page_number,
                    "width_mm": round(paper_w, 4),
                    "height_mm": round(paper_h, 4),
                    "source_pdf": "manual text editor",
                },
            )
            stats: Dict[str, Any] = {
                "page": page_number,
                "source_pdf": "manual text editor",
                "width_mm": round(paper_w, 4),
                "height_mm": round(paper_h, 4),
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
                "estimated_time_breakdown": gcode_stats[
                    "estimated_time_breakdown"
                ],
                "bounds": gcode_stats["bounds"],
                "ink_bounds": gcode_stats.get("ink_bounds", {}),
                "out_of_bounds": gcode_stats["out_of_bounds"],
                "out_of_bounds_details": gcode_stats["out_of_bounds_details"],
                "soft_limits": gcode_stats["soft_limits"],
                "axis_status": machine.axis_status,
                "page_origin": machine.page_origin,
                "flip_x": bool(machine.flip_x),
                "flip_y": bool(machine.flip_y),
                "swap_xy": bool(machine.swap_xy),
                "missing_chars": sorted(missing_chars),
                "system_fallback_chars": sorted(system_chars),
                "unresolved_chars": sorted(unresolved),
                "fonts_used": sorted(fonts_used),
                "warnings": gcode_stats["warnings"],
                "optimize": {
                    name: {
                        key: value
                        for key, value in info.items()
                        if key != "dedupe"
                    }
                    for name, info in optimize_stats.items()
                },
                "text_editor": {
                    "font_size_mm": round(em, 4),
                    "line_spacing": round(float(options.line_spacing), 4),
                    "align": options.align,
                    "lines_on_page": len(page_lines),
                    "total_lines": len(wrapped),
                    "lines_per_page": lines_per_page,
                    "draw_ruled_lines": bool(options.draw_ruled_lines),
                    "font": Path(config.fonts.primary_font).name,
                },
                "svg_path": str(svg_path) if svg_path else None,
                "gcode_path": str(gcode_path),
                "stats_path": str(stats_path),
                "layers_path": str(layers_path),
            }
            with stats_path.open("w", encoding="utf-8") as handle:
                json.dump(stats, handle, ensure_ascii=False, indent=2)

            results.append(
                PageConversionResult(
                    page_number=page_number,
                    source_pdf="manual text editor",
                    width_mm=paper_w,
                    height_mm=paper_h,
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
            )
            progress.emit(
                10.0 + 60.0 * (page_index + 1) / len(pages),
                "render",
                f"第 {page_number}/{len(pages)} 页：已生成 SVG / G-code。",
                page_number=page_number,
                current_page=page_index + 1,
            )
    finally:
        engine.close()

    # -- previews ---------------------------------------------------------
    if render_previews and results:
        # Imported lazily: ``gcode_previewer`` needs Pillow, and this module is
        # imported by ``pdf_pipeline`` which must stay importable on hosts where
        # ``PIL._imaging`` cannot be loaded (e.g. a tight Windows VM).
        from .gcode_previewer import GCodePreviewer, build_preview_index

        previewer = GCodePreviewer(machine)
        index_pages: List[Dict[str, Any]] = []
        total = len(results)
        for index, result in enumerate(results):
            stem = f"page_{result.page_number:02d}"
            progress.emit(
                72.0 + 26.0 * index / total,
                "preview",
                f"第 {index + 1}/{total} 页：渲染纸面 / 刀路 / 动态回放…",
                page_number=result.page_number,
                current_page=index + 1,
            )
            _sim, paths = previewer.preview_file(
                result.gcode_path,
                output_dir,
                stem=stem,
                page_width_mm=paper_w,
                page_height_mm=paper_h,
                write_overlay=True,
                write_html=True,
                write_stats=True,
            )
            index_pages.append(
                {"page": result.page_number, "stats": _sim.metrics}
            )
            result.stats["preview_files"] = {
                key: str(path) for key, path in paths.items()
            }
            result.stats["preview_metrics"] = dict(_sim.metrics)
            with result.stats_path.open("w", encoding="utf-8") as handle:  # type: ignore[union-attr]
                json.dump(result.stats, handle, ensure_ascii=False, indent=2)
            progress.emit(
                72.0 + 26.0 * (index + 1) / total,
                "preview",
                f"第 {index + 1}/{total} 页：G-code 预览渲染完成。",
                page_number=result.page_number,
                current_page=index + 1,
            )
        build_preview_index(
            output_dir,
            index_pages,
            source_pdf="manual text editor",
            title="Hybrid PDF Plotter · 手动文字编辑 · 写前预览总览",
        )

    progress.emit(
        100.0,
        "done",
        f"文字排版完成：共 {len(results)} 页，G-code 与预览已就绪。",
        page_number=results[-1].page_number if results else 0,
        current_page=len(results),
    )
    return results


def _optimise(
    layers: LayerBundle, config: PipelineConfig
) -> Tuple[LayerBundle, Dict[str, Dict[str, Any]]]:
    optimised = LayerBundle()
    stats: Dict[str, Dict[str, Any]] = {}
    for name, polylines in layers.items():
        if name == "vector":
            result, info = optimize_layer(
                name, polylines, config.paths, dedupe=True, merge=True
            )
        else:
            result, info = optimize_layer(
                name, polylines, config.paths, dedupe=False, merge=True
            )
        setattr(optimised, name, result)
        stats[name] = info
    return optimised, stats


__all__ = [
    "TextEditorOptions",
    "convert_text",
    "layout_text_block",
]
