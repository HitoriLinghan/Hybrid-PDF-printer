"""One-click command line interface for the hybrid PDF -> G-code plotter.

Subcommands
-----------
``convert``   PDF / DOCX -> per-page SVG / G-code / stats / previews / index.html
``preview``   reverse-parse any existing ``.gcode`` into pre-print previews
``calibrate`` generate the 60 x 60 mm GRBL Z-axis calibration card
``text``      manual plain text -> handwriting SVG / G-code / previews
``fonts``     list recommended ``.tfont`` handwriting fonts and coverage
``ports``     list USB serial ports plus the ``mock:grbl`` simulator
``send``      stream one/many pages to a GRBL writing machine (or mock)

``convert`` accepts ``.pdf`` as well as Word ``.docx``: a ``.docx`` is rendered
to a real A4 PDF first (LibreOffice / Word / WPS when present, otherwise the
built-in pure-Python OOXML renderer) and the normal pipeline takes over.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent
_VENV_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
if (
    _VENV_PYTHON.is_file()
    and os.environ.get("_HYBRID_PDF_REEXEC") != "1"
    and Path(sys.executable).resolve() != _VENV_PYTHON.resolve()
):
    env = os.environ.copy()
    env["_HYBRID_PDF_REEXEC"] = "1"
    raise SystemExit(subprocess.call([str(_VENV_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]], env=env))

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
_VENDOR_CNCDRAW = PROJECT_ROOT / "vendor" / "CNCDraw"
if _VENDOR_CNCDRAW.is_dir() and str(_VENDOR_CNCDRAW) not in sys.path:
    sys.path.insert(0, str(_VENDOR_CNCDRAW))

from src.calibration_card import build_calibration_card
from src.gcode_previewer import GCodePreviewer, build_preview_index, simulate_gcode
from src.grbl_sender import (
    MOCK_PORT,
    GrblError,
    GrblSender,
    list_serial_ports,
    page_number_from_path,
    recommended_port,
)
from src.models import (
    ORIGIN_REFERENCES,
    PAGE_ORIGINS,
    MachineProfile,
    PipelineConfig,
    load_machine_profile,
    load_pipeline_config,
    normalize_origin_reference,
    normalize_page_origin,
)
from src.docx_converter import SUPPORTED_DOC_EXTENSIONS, is_docx_path
from src.pdf_pipeline import convert_pdf, docx_source_pdf_path
from src.text_editor_pipeline import TextEditorOptions, convert_text

try:  # keep Chinese output readable in modern terminals / redirected logs
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover
    pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def parse_pages(value: Optional[str]) -> Optional[List[int]]:
    """Parse ``"1,2"`` or ``"1-3,5"`` into 1-based page numbers."""
    if not value:
        return None
    result: List[int] = []
    for token in value.replace(" ", "").split(","):
        if not token:
            continue
        if "-" in token:
            start, end = token.split("-", 1)
            a, b = int(start), int(end)
            if b < a:
                a, b = b, a
            result.extend(range(a, b + 1))
        else:
            result.append(int(token))
    if not result:
        return None
    return sorted(set(result))


def _resolve_font(value: str) -> Path:
    """Resolve a ``.tfont`` path or a (partial) font name."""
    candidate = Path(value).expanduser()
    if candidate.is_file():
        return candidate.resolve()
    font_dir = PROJECT_ROOT / "fonts_tfont"
    if not font_dir.is_dir():
        raise FileNotFoundError(f"font directory not found: {font_dir}")
    wanted = value if value.lower().endswith(".tfont") else value + ".tfont"
    exact = font_dir / wanted
    if exact.is_file():
        return exact
    value_cf = value.casefold()
    matches = sorted(
        (path for path in font_dir.glob("*.tfont") if value_cf in path.name.casefold()),
        key=lambda path: (len(path.name), path.name.casefold()),
    )
    if not matches:
        raise FileNotFoundError(f"no .tfont matching {value!r} under {font_dir}")
    return matches[0]


def _apply_axis_options(machine: MachineProfile, args: argparse.Namespace) -> None:
    """Apply ``--flip-x/--flip-y/--swap-xy/--origin``; ``None`` keeps YAML."""
    for name in ("flip_x", "flip_y", "swap_xy"):
        value = getattr(args, name, None)
        if value is not None:
            setattr(machine, name, bool(value))
    origin = getattr(args, "origin", None)
    if origin is not None:
        machine.page_origin = normalize_page_origin(origin)
    origin_ref = getattr(args, "origin_ref", None)
    if origin_ref is not None:
        machine.origin_reference = normalize_origin_reference(origin_ref)
    scale = getattr(args, "scale", None)
    if scale is not None:
        val = float(scale)
        if not math.isfinite(val) or val <= 0.0:
            raise ValueError(f"--scale 必须是有限正数，收到 {scale!r}")
        machine.content_scale = val


def _apply_speed_options(machine: MachineProfile, args: argparse.Namespace) -> None:
    """Apply ``--feed-rate/--rapid-rate/--z-speed`` with no range limits.

    Only finite positive numbers are accepted; ``rapid_rate < feed_rate`` and
    values such as ``0.5`` or ``50000`` are kept exactly as supplied.
    """

    for name in ("feed_rate", "rapid_rate", "z_speed"):
        value = getattr(args, name, None)
        if value is None:
            continue
        number = float(value)
        if not (math.isfinite(number) and number > 0):
            raise ValueError(
                f"--{name.replace('_', '-')} 必须为有限正数（收到 {value!r}）"
            )
        setattr(machine, name, number)


def _apply_convert_options(config: PipelineConfig, args: argparse.Namespace) -> None:
    if args.keep_dashed:
        config.noise_filter.remove_dashed_boxes = False
    if args.strip_placeholders:
        config.noise_filter.remove_placeholders = True
    if getattr(args, "direct_print", False):
        # 原样直打（不换字体）：保留文档原始字形，不做手写字体替换。
        config.handwriting.direct_print = True
    if args.jitter is not None:
        config.handwriting.jitter_strength = max(0.0, min(1.0, float(args.jitter)))
    if getattr(args, "char_spacing", None) is not None:
        config.handwriting.char_spacing_factor = max(
            0.25, min(3.0, float(args.char_spacing))
        )
    if getattr(args, "cjk_min_advance", None) is not None:
        config.handwriting.cjk_min_advance_ratio = max(
            0.0, min(2.0, float(args.cjk_min_advance))
        )
    if args.font:
        config.fonts.primary_font = str(_resolve_font(args.font))


class _ConvertProgressPrinter:
    """Render real conversion progress, in-place on a TTY and line-wise in CI."""

    BAR_WIDTH = 20

    def __init__(self) -> None:
        try:
            self.tty = bool(sys.stdout.isatty())
        except Exception:  # pragma: no cover - exotic stream wrappers
            self.tty = False
        self._last_message = ""
        self._last_percent = -1.0
        self._active_line = False

    def _bar(self, percent: float) -> str:
        percent = max(0.0, min(100.0, float(percent)))
        filled = int(round(percent / 100.0 * self.BAR_WIDTH))
        return "[" + "█" * filled + "░" * (self.BAR_WIDTH - filled) + "]"

    def update(self, event: Dict[str, Any]) -> None:
        percent = float(event.get("percent", 0.0))
        message = str(event.get("message") or "")
        elapsed = float(event.get("elapsed_sec", 0.0))
        if not self.tty and message == self._last_message and percent <= self._last_percent:
            return
        line = f"{self._bar(percent)} {percent:5.1f}%  {message} (已用 {elapsed:.1f}s)"
        if self.tty:
            print("\r" + line, end="", flush=True)
            self._active_line = True
        else:
            print("[convert] " + line, flush=True)
        self._last_message = message
        self._last_percent = percent

    def finish(self) -> None:
        if self.tty and self._active_line:
            print()
            self._active_line = False


def _relative_delta(generator_value: float, parsed_value: float) -> float:
    if abs(generator_value) < 1e-12:
        return 0.0 if abs(parsed_value) < 1e-12 else 100.0
    return abs(parsed_value - generator_value) / abs(generator_value) * 100.0


def _print_consistency(page: int, generator: Dict[str, Any], parsed: Dict[str, Any]) -> None:
    generator_pen = float(generator.get("pen_down_length_mm", 0.0))
    generator_travel = float(generator.get("travel_length_mm", 0.0))
    generator_lifts = int(generator.get("pen_lift_count", 0))
    parsed_pen = float(parsed.get("pen_down_mm", 0.0))
    parsed_travel = float(parsed.get("travel_mm", 0.0))
    parsed_lifts = int(parsed.get("pen_lift_count", 0))
    print(
        f"  page {page:02d}: generator pen={generator_pen:.2f}mm travel={generator_travel:.2f}mm "
        f"lifts={generator_lifts} | gcode pen={parsed_pen:.2f}mm travel={parsed_travel:.2f}mm "
        f"lifts={parsed_lifts} | delta pen={_relative_delta(generator_pen, parsed_pen):.4f}% "
        f"travel={_relative_delta(generator_travel, parsed_travel):.4f}%"
    )


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------
def cmd_convert(args: argparse.Namespace) -> int:
    source_path = Path(args.pdf_path).expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"输入文档不存在：{source_path}")
    suffix = source_path.suffix.lower()
    if suffix not in SUPPORTED_DOC_EXTENSIONS:
        raise ValueError(
            f"不支持的输入格式“{suffix or '（无扩展名）'}”："
            "convert 接受 .pdf 与 .docx（旧版 .doc 请先另存为 .docx）"
        )
    output_dir = (
        Path(args.out).expanduser().resolve()
        if args.out
        else PROJECT_ROOT / "output" / source_path.stem
    )
    output_dir.mkdir(parents=True, exist_ok=True)

    config = PipelineConfig.load(args.config) if args.config else load_pipeline_config()
    machine = MachineProfile.load(args.machine) if args.machine else load_machine_profile()
    _apply_axis_options(machine, args)
    _apply_speed_options(machine, args)
    _apply_convert_options(config, args)
    pages = parse_pages(args.pages)

    print(f"[convert] {source_path.name} -> {output_dir}")
    if is_docx_path(source_path):
        print(
            "[convert] DOCX 源文档：先渲染为标准 A4 PDF"
            "（LibreOffice / Word / WPS，缺失时用内置纯 Python 渲染器）"
        )
    print(
        f"[convert] font={Path(config.fonts.primary_font).name} pages={pages or 'all'} "
        f"preview={'off' if args.no_preview else 'on'} axes=[{machine.axis_status}]"
        f" workers={getattr(args, 'workers', None) if getattr(args, 'workers', None) is not None else 'auto'}"
    )
    if getattr(args, "direct_print", False):
        print(
            "[convert] 原样直打（不换字体）：跳过 .tfont 手写字体替换，"
            "按文档原始字形原位单线化生成 G-code"
        )

    progress = _ConvertProgressPrinter()
    started_at = time.monotonic()
    # Without previews the conversion owns 0-100%; with previews it reserves
    # 0-70% and the real per-page G-code preview rendering fills 70-100%.
    results = convert_pdf(
        source_path,
        output_dir,
        config,
        machine,
        pages=pages,
        progress_callback=progress.update,
        progress_range=(0.0, 100.0) if args.no_preview else (0.0, 70.0),
        workers=getattr(args, "workers", None),
    )
    # Previews overlay the *PDF* the pipeline actually parsed; for a .docx that
    # is the intermediate PDF written next to the outputs.
    pdf_path = (
        docx_source_pdf_path(output_dir) if is_docx_path(source_path) else source_path
    )
    previewer = GCodePreviewer(machine)
    index_pages: List[Dict[str, Any]] = []
    preview_records: List[Tuple[Any, Any, Dict[str, Path]]] = []

    if not args.no_preview and results:
        total = len(results)
        for index, result in enumerate(results):
            stem = f"page_{result.page_number:02d}"
            label = f"第 {index + 1}/{total} 页"
            progress.update(
                {
                    "percent": 70.0 + 30.0 * index / total,
                    "current_page": index + 1,
                    "total_pages": total,
                    "page_number": result.page_number,
                    "stage": "preview",
                    "message": f"{label} · 渲染 G-code 仿真预览…",
                    "elapsed_sec": time.monotonic() - started_at,
                }
            )
            sim, paths = previewer.preview_file(
                result.gcode_path,
                output_dir,
                pdf_path=pdf_path,
                pdf_page=result.page_number,
                stem=stem,
                write_overlay=True,
                write_html=True,
                write_stats=True,
            )
            preview_records.append((result, sim, paths))
            index_pages.append({"page": result.page_number, "stats": sim.metrics})
            progress.update(
                {
                    "percent": 70.0 + 30.0 * (index + 1) / total,
                    "current_page": index + 1,
                    "total_pages": total,
                    "page_number": result.page_number,
                    "stage": "preview",
                    "message": f"{label} · 预览渲染完成",
                    "elapsed_sec": time.monotonic() - started_at,
                }
            )
    progress.finish()

    for index, result in enumerate(results):
        stem = f"page_{result.page_number:02d}"
        print(
            f"[convert] {stem}: svg={result.svg_path.name if result.svg_path else '-'} "
            f"gcode={result.gcode_path.name} polylines={result.stats['total_polylines']} "
            f"pen={result.stats['pen_down_length_mm']:.2f}mm"
        )
        if args.no_preview or index >= len(preview_records):
            continue
        _result, sim, paths = preview_records[index]
        _print_consistency(result.page_number, result.stats, sim.metrics)
        print(
            f"  preview: paper={paths['paper'].name} overlay={paths['overlay'].name} "
            f"toolpath={paths['toolpath'].name} html={paths['html'].name}"
        )

    if index_pages:
        index_path = build_preview_index(
            output_dir,
            index_pages,
            source_pdf=str(pdf_path),
            title=f"Hybrid PDF Plotter · {pdf_path.name} · M3 写前预览总览",
        )
        print(f"[convert] index: {index_path}")
    print(f"[convert] done: {len(results)} page(s) in {output_dir}")
    return 0


def cmd_preview(args: argparse.Namespace) -> int:
    gcode_path = Path(args.gcode_path).expanduser().resolve()
    if not gcode_path.is_file():
        raise FileNotFoundError(f"G-code not found: {gcode_path}")
    output_dir = (
        Path(args.out).expanduser().resolve() if args.out else gcode_path.parent
    )
    machine = MachineProfile.load(args.machine) if args.machine else load_machine_profile()
    _apply_axis_options(machine, args)
    pdf_path = Path(args.pdf).expanduser().resolve() if args.pdf else None
    if pdf_path and not pdf_path.is_file():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    preview_page = int(args.page)

    previewer = GCodePreviewer(machine)
    sim, paths = previewer.preview_file(
        gcode_path,
        output_dir,
        pdf_path=pdf_path,
        pdf_page=preview_page,
        write_overlay=bool(pdf_path),
        write_html=True,
        write_stats=True,
    )
    metrics = sim.metrics
    print(f"[preview] {gcode_path.name} -> {output_dir}")
    print(
        f"[preview] pen_down={metrics['pen_down_mm']:.3f}mm travel={metrics['travel_mm']:.3f}mm "
        f"lifts={metrics['pen_lift_count']} segments={metrics['motion_segments']} "
        f"OOB={metrics['out_of_bounds_segments']} est={metrics['estimated_time_sec']:.2f}s"
    )
    print(
        f"[preview] Z: up={metrics['z_up']} down={metrics['z_down']} "
        f"threshold={metrics['z_down_threshold']} ({metrics['pen_down_rule']})"
    )
    ink = metrics.get("ink_bounds") or {}
    if ink:
        print(
            f"[preview] 文字落笔边界：({ink['min_x']:.1f}, {ink['min_y']:.1f}) -> "
            f"({ink['max_x']:.1f}, {ink['max_y']:.1f}) mm "
            f"[{ink['width_mm']:.1f} × {ink['height_mm']:.1f} mm]"
        )
    for key, path in paths.items():
        print(f"  {key}: {path}")
    if metrics["out_of_bounds_segments"]:
        print("[preview] WARNING: out-of-bounds motion detected", file=sys.stderr)
    return 0


def cmd_calibrate(args: argparse.Namespace) -> int:
    output_dir = (
        Path(args.out).expanduser().resolve()
        if args.out
        else PROJECT_ROOT / "output" / "calibration"
    )
    machine = MachineProfile.load(args.machine) if args.machine else load_machine_profile()
    _apply_axis_options(machine, args)
    _apply_speed_options(machine, args)
    print(f"[calibrate] machine={machine.name} -> {output_dir}")
    result = build_calibration_card(machine, output_dir)
    metrics = result.simulation.metrics
    print(
        f"[calibrate] G-code: {result.gcode_path.name} "
        f"pen={metrics['pen_down_mm']:.2f}mm lifts={metrics['pen_lift_count']} "
        f"est={metrics['estimated_time_sec']:.2f}s OOB={metrics['out_of_bounds_segments']}"
    )
    print(f"  paper:    {result.paper_png}")
    print(f"  toolpath: {result.toolpath_png}")
    print(f"  replay:   {result.html_path}")
    print(f"  stats:    {result.stats_path}")
    print(
        "[calibrate] dwell groups: "
        + ", ".join(f"G4 P{group['dwell_down_sec']:.2f}" for group in result.info["dwell_groups"])
    )
    return 0


def cmd_text(args: argparse.Namespace) -> int:
    """Manual plain-text -> handwriting G-code (M5 text editor)."""
    if args.file:
        text_path = Path(args.file).expanduser().resolve()
        if not text_path.is_file():
            raise FileNotFoundError(f"text file not found: {text_path}")
        text = text_path.read_text(encoding="utf-8-sig")
    else:
        text = args.text or ""
    if not text.strip():
        raise ValueError("请通过 --text 或 --file 提供要手写的文字内容")

    output_dir = (
        Path(args.out).expanduser().resolve()
        if args.out
        else PROJECT_ROOT / "output" / "manual_text"
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    config = PipelineConfig.load(args.config) if args.config else load_pipeline_config()
    machine = MachineProfile.load(args.machine) if args.machine else load_machine_profile()
    _apply_axis_options(machine, args)
    _apply_speed_options(machine, args)

    font_path = str(_resolve_font(args.font)) if args.font else None
    if args.char_spacing is not None:
        config.handwriting.char_spacing_factor = max(
            0.25, min(3.0, float(args.char_spacing))
        )
    if args.cjk_min_advance is not None:
        config.handwriting.cjk_min_advance_ratio = max(
            0.0, min(2.0, float(args.cjk_min_advance))
        )
    if args.jitter is not None:
        config.handwriting.jitter_strength = max(0.0, min(1.0, float(args.jitter)))

    options = TextEditorOptions(
        text=text,
        font_path=font_path,
        font_size_mm=float(args.font_size),
        line_spacing=float(args.line_spacing),
        char_spacing_factor=float(config.handwriting.char_spacing_factor),
        cjk_min_advance_ratio=float(config.handwriting.cjk_min_advance_ratio),
        align=str(args.align),
        margin_left_mm=float(args.margin_left),
        margin_right_mm=float(args.margin_right),
        margin_top_mm=float(args.margin_top),
        margin_bottom_mm=float(args.margin_bottom),
        jitter_strength=float(config.handwriting.jitter_strength),
        jitter_seed=int(args.jitter_seed),
        paper_width_mm=float(args.paper_width),
        paper_height_mm=float(args.paper_height),
        draw_ruled_lines=bool(args.ruled_lines),
    )

    print(f"[text] -> {output_dir}")
    print(
        f"[text] chars={len(text)} lines={len(text.splitlines())} "
        f"font={Path(font_path).name if font_path else Path(config.fonts.primary_font).name} "
        f"size={options.font_size_mm}mm align={options.align} "
        f"axes=[{machine.axis_status}]"
    )
    progress = _ConvertProgressPrinter()
    results = convert_text(
        text=text,
        output_dir=output_dir,
        pipeline_config=config,
        machine_profile=machine,
        options=options,
        render_previews=not args.no_preview,
        progress_callback=progress.update,
    )
    progress.finish()
    for result in results:
        stats = result.stats
        print(
            f"[text] page_{result.page_number:02d}: "
            f"svg={result.svg_path.name if result.svg_path else '-'} "
            f"gcode={result.gcode_path.name} "
            f"polylines={stats['total_polylines']} "
            f"pen={stats['pen_down_length_mm']:.2f}mm "
            f"OOB={int(bool(stats['out_of_bounds']))}"
        )
    if not args.no_preview and results:
        print(f"[text] index: {output_dir / 'index.html'}")
    print(f"[text] done: {len(results)} page(s) in {output_dir}")
    return 0


def cmd_fonts(args: argparse.Namespace) -> int:
    inventory_path = PROJECT_ROOT / "fonts_tfont" / "font_inventory.json"
    if not inventory_path.is_file():
        raise FileNotFoundError(f"font inventory not found: {inventory_path}")
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    details = {
        item.get("file"): item for item in inventory.get("fonts", []) if isinstance(item, dict)
    }
    recommended = inventory.get("recommended_top10_details") or []
    names = [item.get("file") for item in recommended]
    if not names:
        names = list(details.keys())
    top = max(1, int(args.top))
    print(f"Migrated .tfont fonts: {inventory.get('succeeded', len(details))} / "
          f"{inventory.get('total', len(details))} (failed {inventory.get('failed', 0)})")
    print(f"{'#':>3}  {'glyphs':>7}  {'CJK':>6}  {'ASCII':>5}  {'SYM':>4}  {'score':>6}  name")
    for rank, name in enumerate(names[:top], start=1):
        info = details.get(name, {})
        print(
            f"{rank:>3}  {int(info.get('glyph_count', 0)):>7}  "
            f"{int(info.get('cjk_common_count', 0)):>6}  "
            f"{int(info.get('ascii_coverage', 0)):>2}/{int(info.get('ascii_total', 62)):<2}  "
            f"{int(info.get('symbol_coverage', 0)):>2}/{int(info.get('symbol_total', 30)):<2}  "
            f"{float(info.get('score', 0.0)):>6.3f}  {name}"
        )
    print("\nUsage: cli.py convert <pdf> --font \"<name or partial name>\"")
    return 0


# ---------------------------------------------------------------------------
# Milestone 4: serial ports + direct GRBL sending
# ---------------------------------------------------------------------------
def cmd_ports(args: argparse.Namespace) -> int:
    """Print all serial ports, USB adapters first, plus ``mock:grbl``."""

    ports = list_serial_ports()
    print("=" * 96)
    print("本机串口（CH340 / CH341 / CP210x / FTDI / Arduino / USB Serial 自动识别并置顶）")
    print("=" * 96)
    print(f"{'端口':<12} {'类型':<10} {'推荐':<6} 描述 / 硬件 ID")
    print("-" * 96)
    for item in ports:
        if item.get("is_mock"):
            kind = "仿真"
        elif item.get("is_usb_serial"):
            kind = "USB串口"
        else:
            kind = "串口"
        mark = "★推荐" if item.get("recommended") else "-"
        description = str(item.get("description") or "")
        hwid = str(item.get("hwid") or "")
        detail = description
        if hwid and hwid not in description:
            detail = f"{description}  [{hwid}]"
        print(f"{item.get('port', ''):<12} {kind:<10} {mark:<6} {detail}")
    print("-" * 96)
    usb = [item for item in ports if item.get("is_usb_serial")]
    if usb:
        print(f"检测到 {len(usb)} 个 USB 串口：{', '.join(str(i['port']) for i in usb)}")
    else:
        print("未检测到 CH340/CH341/CP210x/FTDI 等 USB 串口。")
    print(f"默认推荐端口：{recommended_port(ports)}")
    print("无硬件时请使用 mock:grbl 完整演练点动、对零、巡边、单页/多页发送。")
    print("\n用法：.venv\\Scripts\\python.exe cli.py send <gcode 文件或目录> --port <COMx|mock:grbl>")
    return 0


def _collect_send_jobs(
    target: Path, pages_filter: Optional[List[int]]
) -> List[Tuple[int, str, Path]]:
    """Resolve a target file/directory into ``(display_page, label, path)``."""

    if target.is_file():
        if target.suffix.lower() not in {".gcode", ".nc", ".g"}:
            raise ValueError(f"不是 G-code 文件：{target}")
        number = page_number_from_path(target) or 1
        return [(number, target.stem, target)]

    if not target.is_dir():
        raise FileNotFoundError(f"目标不存在：{target}")

    candidates = sorted(target.glob("*.gcode"), key=lambda path: path.name.casefold())
    numbered = [(page_number_from_path(path), path) for path in candidates]
    numbered = [(number, path) for number, path in numbered if number is not None]
    if numbered:
        numbered.sort(key=lambda item: (item[0], item[1].name.casefold()))
    else:
        numbered = [(index + 1, path) for index, path in enumerate(candidates)]
    if not numbered:
        raise FileNotFoundError(f"目录中没有 .gcode 文件：{target}")

    if pages_filter:
        wanted = set(pages_filter)
        selected = [(number, path) for number, path in numbered if number in wanted]
        missing = sorted(wanted - {number for number, _ in numbered})
        if missing:
            print(
                f"[send] 警告：目录中不存在页码 {missing}，已跳过",
                file=sys.stderr,
            )
        numbered = selected
    if not numbered:
        raise ValueError("按 --pages 过滤后没有可发送的页面")

    return [
        (number, path.stem or f"page_{number:02d}", path)
        for number, path in numbered
    ]


def _format_progress(state: Dict[str, Any]) -> str:
    total_pages = int(state.get("total_pages") or 1)
    page = int(state.get("current_page_index", -1)) + 1
    if page <= 0:
        page = 1
    pct = float(state.get("progress_pct") or 0.0)
    line = int(state.get("current_line") or 0)
    total_lines = int(state.get("total_lines") or 0)
    elapsed = float(state.get("elapsed_sec") or 0.0)
    eta = float(state.get("eta_sec") or 0.0)
    command = str(state.get("current_command") or "")[:36]
    return (
        f"\r[send] 第 {page}/{total_pages} 页 {pct:5.1f}%  "
        f"行 {line}/{total_lines}  已用 {elapsed:5.1f}s  剩余 {eta:5.1f}s  {command}"
    )


def _pump_send_job(
    sender: GrblSender, args: argparse.Namespace
) -> Tuple[bool, Dict[str, Any]]:
    """Poll the sender until the job ends, handling WAITING_PAPER prompts."""

    last_printed = 0.0
    while True:
        state = sender.get_state()
        status = str(state.get("status"))

        if status == "WAITING_PAPER":
            print()
            message = str(
                state.get("waiting_message")
                or "本页已写完并回零，请更换纸张后继续"
            )
            if args.yes:
                print(f"[send] {message}（--yes：自动继续）")
                sender.confirm_next_page()
            else:
                try:
                    answer = input(f"[send] {message}，按 Enter 继续（输入 q 退出）：")
                except EOFError:
                    answer = "q"
                if answer.strip().lower() in {"q", "quit", "exit"}:
                    sender.cancel_job()
                    print("[send] 已取消剩余页面。")
                    return False, sender.get_state()
                sender.confirm_next_page()
            last_printed = 0.0
            continue

        if status in {"IDLE", "STOPPED", "ERROR", "DISCONNECTED"}:
            print()
            return status == "IDLE", state

        now = time.time()
        if now - last_printed >= 0.2:
            print(_format_progress(state), end="", flush=True)
            last_printed = now
        time.sleep(0.05)


def _print_send_summary(state: Dict[str, Any]) -> None:
    print(
        f"[send] 状态={state.get('status')} "
        f"页={int(state.get('current_page_index', -1)) + 1}/{state.get('total_pages')} "
        f"进度={float(state.get('progress_pct') or 0.0):.1f}% "
        f"行={state.get('overall_lines_done')}/{state.get('overall_total_lines')} "
        f"已用={float(state.get('elapsed_sec') or 0.0):.1f}s"
    )
    if state.get("last_error"):
        print(f"[send] 错误：{state['last_error']}", file=sys.stderr)


def cmd_send(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser().resolve()
    pages_filter = parse_pages(args.pages)
    try:
        jobs = _collect_send_jobs(target, pages_filter)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    machine = MachineProfile.load(args.machine) if args.machine else load_machine_profile()
    _apply_axis_options(machine, args)
    print(
        f"[send] 目标={target}  页数={len(jobs)}  端口={args.port}  "
        f"波特率={args.baud}  自动换页={'是' if args.yes else '否'}  "
        f"axes=[{machine.axis_status}]"
    )
    for number, label, path in jobs:
        print(f"  - 第 {number} 页  {label}  ({path.name})")

    sender = GrblSender(machine)
    try:
        try:
            sender.connect(
                args.port,
                baudrate=args.baud,
                mock_delay_sec=max(0.0, float(args.mock_delay)),
            )
        except GrblError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

        speed_kwargs: Dict[str, float] = {}
        for name in ("speed_scale", "feed_rate", "rapid_rate", "z_speed"):
            value = getattr(args, name, None)
            if value is not None:
                speed_kwargs[name] = float(value)
        if speed_kwargs:
            try:
                applied = sender.set_speed(**speed_kwargs)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            print(
                "[send] 实时速度（无限制）: "
                f"feed={applied['feed_rate']:g} rapid={applied['rapid_rate']:g} "
                f"z={applied['z_speed']:g} jog={applied['jog_speed']:g} "
                f"scale={applied['speed_scale']:g}"
            )

        if args.port.upper() != MOCK_PORT.upper() and not args.yes:
            try:
                answer = input(
                    f"即将向真实写字机 {args.port} 发送 {len(jobs)} 页，"
                    "请确认纸张与笔已就位。输入 y 继续："
                )
            except EOFError:
                answer = ""
            if answer.strip().lower() not in {"y", "yes"}:
                print("[send] 已取消，未发送任何指令。")
                return 1

        ok = True
        final_state: Dict[str, Any] = sender.get_state()

        if args.trace_border:
            # Trace each page border, then send that single page.  Separate
            # jobs make "trace before every page" explicit and safe.
            for index, (number, label, path) in enumerate(jobs):
                if index > 0 and not args.yes:
                    try:
                        answer = input(
                            f"[send] 第 {number} 页准备就绪，按 Enter 继续巡边并发送"
                            "（输入 q 退出）："
                        )
                    except EOFError:
                        answer = "q"
                    if answer.strip().lower() in {"q", "quit", "exit"}:
                        print("[send] 已取消剩余页面。")
                        ok = False
                        break
                simulation = simulate_gcode(path, machine)
                ink = simulation.metrics.get("ink_bounds") or {}
                if not all(key in ink for key in ("min_x", "min_y", "max_x", "max_y")):
                    raise ValueError(f"第 {number} 页缺少文字落笔边界 ink_bounds")
                ink_width = float(ink.get("width_mm", ink["max_x"] - ink["min_x"]))
                ink_height = float(ink.get("height_mm", ink["max_y"] - ink["min_y"]))
                print(
                    f"[send] 第 {number} 页抬笔走文字边框："
                    f"({ink['min_x']:.1f}, {ink['min_y']:.1f}) -> "
                    f"({ink['max_x']:.1f}, {ink['max_y']:.1f}) mm "
                    f"[{ink_width:.1f} × {ink_height:.1f} mm] "
                    f"axes=[{machine.axis_status}]"
                )
                border_state = sender.trace_border(
                    ink["min_x"],
                    ink["min_y"],
                    ink["max_x"],
                    ink["max_y"],
                )
                machine_bounds = border_state.get("trace_bounds", {})
                if machine_bounds:
                    print(
                        f"[send] 第 {number} 页机器坐标巡边："
                        f"({machine_bounds['min_x']:.1f},{machine_bounds['min_y']:.1f}) -> "
                        f"({machine_bounds['max_x']:.1f},{machine_bounds['max_y']:.1f}) mm"
                    )
                sender.start_job(
                    [{"label": label, "gcode_path": str(path)}],
                    allow_out_of_bounds=bool(args.allow_oob),
                    auto_advance_pages=True,
                    auto_zero_xyz=not bool(getattr(args, "no_auto_zero", False)),
                )
                ok, final_state = _pump_send_job(sender, args)
                if not ok:
                    break
        else:
            sender.start_job(
                [
                    {"label": label, "gcode_path": str(path)}
                    for _number, label, path in jobs
                ],
                allow_out_of_bounds=bool(args.allow_oob),
                auto_advance_pages=bool(args.yes),
                auto_zero_xyz=not bool(getattr(args, "no_auto_zero", False)),
            )
            ok, final_state = _pump_send_job(sender, args)

        _print_send_summary(final_state)
        if str(final_state.get("status")) == "ERROR":
            return 3
        if not ok or str(final_state.get("status")) == "STOPPED":
            return 1
        return 0
    except GrblError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n[send] 收到 Ctrl+C，立即急停并安全抬笔…")
        try:
            state = sender.estop()
            print(
                f"[send] 急停完成：status={state.get('status')}，"
                f"Z_up={state.get('machine_z_up')} mm"
            )
        except Exception as exc:  # pragma: no cover - hardware race
            print(f"[send] 急停指令发送失败：{exc}", file=sys.stderr)
        return 130
    finally:
        try:
            sender.disconnect()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------
def _add_axis_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the M5 X/Y flip switches (``None`` = keep the YAML default)."""
    parser.add_argument(
        "--flip-x",
        action="store_true",
        default=None,
        help="mirror the page X axis (overrides machine_profile.yaml)",
    )
    parser.add_argument(
        "--flip-y",
        action="store_true",
        default=None,
        help="mirror the page Y axis (overrides machine_profile.yaml)",
    )
    parser.add_argument(
        "--swap-xy",
        action="store_true",
        default=None,
        help="exchange the machine X/Y axes (overrides machine_profile.yaml)",
    )
    parser.add_argument(
        "--origin",
        choices=PAGE_ORIGINS,
        default=None,
        help="page origin corner: top_left / top_right / bottom_left / bottom_right "
        "(overrides machine_profile.yaml)",
    )
    parser.add_argument(
        "--origin-ref",
        choices=ORIGIN_REFERENCES,
        default=None,
        help="origin reference rectangle: page (sheet edge) or ink_bounds (tight text bounds)",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=None,
        help="proportional whole-page scaling factor (e.g. 0.8 = 80%%, 1.2 = 120%%)",
    )


def _add_speed_arguments(parser: argparse.ArgumentParser) -> None:
    """Add unlimited speed overrides (finite positive only)."""

    parser.add_argument(
        "--feed-rate",
        type=float,
        default=None,
        help="drawing feed rate in mm/min (any finite value > 0, no upper/lower bound)",
    )
    parser.add_argument(
        "--rapid-rate",
        type=float,
        default=None,
        help="travel/rapid rate in mm/min (any finite value > 0, may be < --feed-rate)",
    )
    parser.add_argument(
        "--z-speed",
        type=float,
        default=None,
        help="Z-axis speed in mm/min (any finite value > 0, no upper/lower bound)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli.py",
        description=(
            "Hybrid PDF / DOCX -> monoline handwriting -> GRBL G-code "
            "(M3 preview + M4 USB CLI)"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version="hybrid-pdf-plotter 4.0.0")
    sub = parser.add_subparsers(dest="command", required=True)

    convert = sub.add_parser(
        "convert",
        help="PDF / DOCX -> SVG/G-code/stats/previews/index",
        description=(
            "把 PDF 或 Word .docx 逐页转换为单线手写 SVG + G-code + 预览图。\n"
            ".docx 会先渲染成标准 A4 PDF（优先 LibreOffice / Word / WPS，"
            "否则使用内置纯 Python 渲染器），再走完全相同的 PDF 流程。"
        ),
    )
    convert.add_argument(
        "pdf_path",
        help="源文档路径：支持 .pdf 与 .docx（旧版 .doc 请先在 Word/WPS 中另存为 .docx）",
    )
    convert.add_argument("--pages", help="1-based pages, e.g. 1,2 or 1-3")
    convert.add_argument("--font", help=".tfont path or (partial) handwriting font name")
    convert.add_argument("--out", help="output directory (default output/<file stem>)")
    convert.add_argument("--machine", help="machine_profile.yaml path")
    convert.add_argument("--config", help="pipeline_config.yaml path")
    convert.add_argument("--keep-dashed", action="store_true", help="keep dashed boxes")
    convert.add_argument(
        "--strip-placeholders", action="store_true", help="remove placeholder text"
    )
    convert.add_argument("--jitter", type=float, default=None, help="handwriting jitter 0..1")
    convert.add_argument(
        "--direct-print",
        "--no-font-render",
        dest="direct_print",
        action="store_true",
        default=False,
        help="原样直打（不换字体）：跳过 .tfont 手写字体替换，保留 PDF / DOCX "
        "原始字形，直接原位栅格化后单线化生成 G-code",
    )
    convert.add_argument(
        "--char-spacing",
        type=float,
        default=None,
        help="global letter-spacing multiplier (default 1.15); extra gaps are "
        "retracted automatically so text never exceeds the PDF span width",
    )
    convert.add_argument(
        "--cjk-min-advance",
        type=float,
        default=None,
        help="minimum CJK advance as a fraction of font_size_mm (default 0.85)",
    )
    convert.add_argument(
        "--no-preview", action="store_true", help="skip all M3 preview artefacts"
    )
    convert.add_argument(
        "--workers",
        type=int,
        default=None,
        help="multi-page parallel workers: 0 = auto (min(4, cpu//2, pages)), "
        "1 = sequential in-process, N >= 2 = worker cap (default: config value, auto)",
    )
    _add_axis_arguments(convert)
    _add_speed_arguments(convert)
    convert.set_defaults(func=cmd_convert)

    preview = sub.add_parser("preview", help="G-code -> paper/overlay/toolpath/HTML preview")
    preview.add_argument("gcode_path")
    preview.add_argument("--pdf", help="optional source PDF for the faded overlay")
    preview.add_argument("--page", type=int, default=1, help="source PDF page (1-based)")
    preview.add_argument("--machine", help="machine_profile.yaml path")
    preview.add_argument("--out", help="output directory (default: gcode directory)")
    _add_axis_arguments(preview)
    preview.set_defaults(func=cmd_preview)

    calibrate = sub.add_parser("calibrate", help="generate the 60x60mm Z-axis calibration card")
    calibrate.add_argument("--machine", help="machine_profile.yaml path")
    calibrate.add_argument("--out", help="output directory (default output/calibration)")
    _add_axis_arguments(calibrate)
    _add_speed_arguments(calibrate)
    calibrate.set_defaults(func=cmd_calibrate)

    text = sub.add_parser("text", help="manual text -> handwriting SVG/G-code/previews")
    text.add_argument("--text", help="text to handwrite (use \\n for new lines)")
    text.add_argument("--file", help="read the text from a UTF-8 .txt file instead")
    text.add_argument("--font", help=".tfont path or (partial) handwriting font name")
    text.add_argument("--out", help="output directory (default output/manual_text)")
    text.add_argument("--machine", help="machine_profile.yaml path")
    text.add_argument("--config", help="pipeline_config.yaml path")
    text.add_argument("--font-size", type=float, default=5.5, help="font size in mm (default 5.5)")
    text.add_argument("--line-spacing", type=float, default=1.6, help="line spacing multiplier (default 1.6)")
    text.add_argument("--char-spacing", type=float, default=None, help="letter-spacing multiplier")
    text.add_argument("--cjk-min-advance", type=float, default=None, help="minimum CJK advance ratio")
    text.add_argument("--align", choices=("left", "center", "right"), default="left")
    text.add_argument("--margin-left", type=float, default=15.0)
    text.add_argument("--margin-right", type=float, default=15.0)
    text.add_argument("--margin-top", type=float, default=15.0)
    text.add_argument("--margin-bottom", type=float, default=15.0)
    text.add_argument("--jitter", type=float, default=None, help="handwriting jitter 0..1")
    text.add_argument("--jitter-seed", type=int, default=20240601)
    text.add_argument("--paper-width", type=float, default=210.0)
    text.add_argument("--paper-height", type=float, default=297.0)
    text.add_argument("--ruled-lines", action="store_true", help="draw horizontal ruled lines")
    text.add_argument("--no-preview", action="store_true", help="skip preview PNG/HTML rendering")
    _add_axis_arguments(text)
    _add_speed_arguments(text)
    text.set_defaults(func=cmd_text)

    fonts = sub.add_parser("fonts", help="list recommended .tfont handwriting fonts")
    fonts.add_argument("--top", type=int, default=20, help="number of fonts to show (default 20)")
    fonts.set_defaults(func=cmd_fonts)

    ports = sub.add_parser("ports", help="list COM ports, USB adapters and mock:grbl")
    ports.set_defaults(func=cmd_ports)

    send = sub.add_parser(
        "send",
        help="stream a .gcode file or a page_XX.gcode directory to GRBL",
    )
    send.add_argument("target", help="single .gcode file or conversion output directory")
    send.add_argument(
        "--port",
        required=True,
        help="serial port, e.g. COM5 / /dev/ttyUSB0, or mock:grbl for simulation",
    )
    send.add_argument("--baud", type=int, default=115200, help="baud rate (default 115200)")
    send.add_argument("--pages", help="1-based pages to send, e.g. 1,2 or 1-3")
    send.add_argument("--machine", help="machine_profile.yaml path")
    send.add_argument(
        "--trace-border",
        action="store_true",
        help="raise the pen and trace each page border before sending it",
    )
    send.add_argument(
        "--yes",
        action="store_true",
        help="auto continue at every paper change (non-interactive / CI)",
    )
    send.add_argument(
        "--no-auto-zero",
        action="store_true",
        help="do not send G92 X0 Y0 Z0 before streaming",
    )
    send.add_argument(
        "--allow-oob",
        action="store_true",
        help="allow G-code outside the machine envelope (dangerous)",
    )
    send.add_argument(
        "--mock-delay",
        type=float,
        default=0.0,
        help="per-line delay for mock:grbl, seconds (default 0.0 = fastest)",
    )
    send.add_argument(
        "--speed-scale",
        type=float,
        default=None,
        help="global realtime speed multiplier (any finite value > 0, no upper/lower bound)",
    )
    _add_speed_arguments(send)
    _add_axis_arguments(send)
    send.set_defaults(func=cmd_send)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
