#!/usr/bin/env python
"""Stretch the top-N most commonly used ``.tfont`` fonts so glyphs fill their
em-box grid cell cleanly in both X (width) and Y (height).

By default, this script reads the quality ranking in
``fonts_tfont/font_inventory.json``, selects the top 100 fonts, and writes the
stretched ``.tfont`` files into ``fonts_tfont_filled/`` (non-destructive).
Pass ``--in-place`` to update ``fonts_tfont/`` directly (original ``../gcodeFonts``
is NEVER touched).

Scaling strategy:
- Measure each font's median CJK body width, height, horizontal centre, and
  vertical bounds across its U+4E00..U+9FFF glyphs (excluding 1-stroke extreme
  outliers like ``一`` / ``丨``).
- Compute font-wide ``sx`` and ``sy`` so median CJK glyphs fill ``--fill-x``
  (default 0.90) x ``--fill-y`` (default 0.90) of the em-box, anchored cleanly
  above baseline ``y = 0`` (matching ``HandwritingEngine``'s y-down layout).
- Apply soft per-glyph clamping (``--max-fill 0.96``) so complex wide/tall
  glyphs never spill outside the grid cell, while naturally narrow/flat strokes
  (``一``, ``丨``, punctuation, ASCII) keep natural proportions instead of
  distorting into squares.

Usage (always with project venv):
    .venv\\Scripts\\python.exe scripts\\stretch_top_fonts.py
    .venv\\Scripts\\python.exe scripts\\stretch_top_fonts.py --top 100 --fill-x 0.90 --fill-y 0.90
    .venv\\Scripts\\python.exe scripts\\stretch_top_fonts.py --top 100 --in-place
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import math
import os
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
VENDOR_CNCDRAW = PROJECT_ROOT / "vendor" / "CNCDraw"
if str(VENDOR_CNCDRAW) not in sys.path:
    sys.path.insert(0, str(VENDOR_CNCDRAW))

DEFAULT_SOURCE_DIR = PROJECT_ROOT / "fonts_tfont"
DEFAULT_INVENTORY = DEFAULT_SOURCE_DIR / "font_inventory.json"
DEFAULT_OUT_DIR = PROJECT_ROOT / "fonts_tfont_filled"

CJK_START, CJK_END = 0x4E00, 0x9FFF
CJK_FULLWIDTH_RANGES = (
    (0x3000, 0x303F),  # CJK punctuation
    (0x3400, 0x4DBF),  # CJK ext A
    (0x4E00, 0x9FFF),  # CJK unified
    (0xF900, 0xFAFF),  # CJK compatibility
    (0xFF00, 0xFFEF),  # full-width forms
)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _is_cjk_ideograph(cp: int) -> bool:
    return CJK_START <= cp <= CJK_END


def _is_cjk_or_fullwidth(cp: int) -> bool:
    return any(lo <= cp <= hi for lo, hi in CJK_FULLWIDTH_RANGES)


def _glyph_bbox(paths: Sequence[Any]) -> Optional[Tuple[float, float, float, float]]:
    xs: List[float] = []
    ys: List[float] = []
    for path in paths:
        for pt in path.points:
            xs.append(float(pt[0]))
            ys.append(float(pt[1]))
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def select_top_fonts(
    source_dir: Path,
    inventory_path: Path,
    top_n: int,
    explicit_fonts: Optional[Sequence[str]] = None,
) -> List[Path]:
    """Return ordered list of ``.tfont`` paths to process."""
    if explicit_fonts:
        chosen: List[Path] = []
        for item in explicit_fonts:
            p = Path(item)
            if not p.is_file():
                p = source_dir / item
            if not p.is_file():
                raise FileNotFoundError(f"Font not found: {item}")
            chosen.append(p)
        return chosen

    if inventory_path.is_file():
        data = json.loads(inventory_path.read_text(encoding="utf-8"))
        entries = [
            e
            for e in (data.get("fonts") or [])
            if e.get("status") == "ok" and e.get("file")
        ]
        entries.sort(
            key=lambda e: (
                -float(e.get("score", 0.0)),
                -int(e.get("cjk_common_count", 0)),
                -int(e.get("glyph_count", 0)),
                str(e.get("file", "")),
            )
        )
        paths: List[Path] = []
        for entry in entries:
            cand = source_dir / str(entry["file"])
            if cand.is_file():
                paths.append(cand)
            if len(paths) >= top_n:
                break
        return paths

    # Fallback when inventory JSON is absent: sort by file size descending.
    all_fonts = sorted(
        source_dir.glob("*.tfont"),
        key=lambda p: (-p.stat().st_size, p.name),
    )
    return all_fonts[:top_n]


def stretch_single_font(
    src_path: Path,
    dst_path: Path,
    *,
    fill_x: float = 0.90,
    fill_y: float = 0.90,
    max_fill: float = 0.96,
    max_scale: float = 2.2,
    target_bottom_em: float = 0.02,
) -> Dict[str, Any]:
    """Stretch one ``.tfont`` so its CJK body fills ``fill_x x fill_y`` of UPM."""
    from cncdraw.tfont.format import TFontReader, TFontWriter

    t0 = time.perf_counter()
    reader = TFontReader(str(src_path))
    try:
        reader.parse()
        upm = float(reader.units_per_em or 1000)
        y_down = bool(getattr(reader, "y_down", True))
        font_name = str(reader.name or src_path.stem)
        codepoints = sorted(reader.get_available_codepoints())
        if not codepoints:
            raise ValueError(f"{src_path.name} contains zero glyphs")

        # 1. Load all glyphs and gather CJK body statistics.
        loaded: List[Tuple[int, Any, Optional[Tuple[float, float, float, float]]]] = []
        cjk_w: List[float] = []
        cjk_h: List[float] = []
        cjk_cx: List[float] = []
        cjk_y0: List[float] = []
        cjk_y1: List[float] = []

        for cp in codepoints:
            glyph = reader.get_glyph(cp)
            if glyph is None or not glyph.paths:
                continue
            box = _glyph_bbox(glyph.paths)
            loaded.append((cp, glyph, box))
            if box is not None and _is_cjk_ideograph(cp):
                bw = box[2] - box[0]
                bh = box[3] - box[1]
                # Exclude extreme 1-stroke glyphs (e.g. '一', '丨') from body median.
                if bw >= 0.28 * upm and bh >= 0.28 * upm:
                    cjk_w.append(bw)
                    cjk_h.append(bh)
                    cjk_cx.append(0.5 * (box[0] + box[2]))
                    cjk_y0.append(box[1])
                    cjk_y1.append(box[3])

        # Fallback to any non-degenerate CJK/all glyphs (handles tiny-coordinate fonts
        # whose coordinates are e.g. 0.002 * upm).
        if len(cjk_w) < 10:
            cjk_w.clear()
            cjk_h.clear()
            cjk_cx.clear()
            cjk_y0.clear()
            cjk_y1.clear()
            for cp, _, box in loaded:
                if box is None:
                    continue
                bw = box[2] - box[0]
                bh = box[3] - box[1]
                if bw > 1e-6 and bh > 1e-6 and _is_cjk_ideograph(cp):
                    cjk_w.append(bw)
                    cjk_h.append(bh)
                    cjk_cx.append(0.5 * (box[0] + box[2]))
                    cjk_y0.append(box[1])
                    cjk_y1.append(box[3])
        if len(cjk_w) < 10:
            for _, _, box in loaded:
                if box is None:
                    continue
                bw = box[2] - box[0]
                bh = box[3] - box[1]
                if bw > 1e-6 and bh > 1e-6:
                    cjk_w.append(bw)
                    cjk_h.append(bh)
                    cjk_cx.append(0.5 * (box[0] + box[2]))
                    cjk_y0.append(box[1])
                    cjk_y1.append(box[3])

        if not cjk_w:
            raise ValueError(f"{src_path.name} has no measurable glyph geometry")

        med_w = statistics.median(cjk_w)
        med_h = statistics.median(cjk_h)
        med_cx = statistics.median(cjk_cx)
        med_y0 = statistics.median(cjk_y0)
        med_y1 = statistics.median(cjk_y1)
        med_cy = 0.5 * (med_y0 + med_y1)

        eff_max_scale = max_scale if (med_w >= 0.20 * upm and med_h >= 0.20 * upm) else 1000.0
        sx_base = max(1.0, min(eff_max_scale, (fill_x * upm) / max(1e-6, med_w)))
        sy_base = max(1.0, min(eff_max_scale, (fill_y * upm) / max(1e-6, med_h)))

        # Target vertical band for CJK glyphs (y-down: negative above baseline).
        if y_down:
            target_y1 = target_bottom_em * upm
            target_y0 = target_y1 - fill_y * upm
            clamp_y0 = target_y1 - max_fill * upm
            clamp_y1 = target_y1 + 0.04 * upm
        else:
            target_y0 = -target_bottom_em * upm
            target_y1 = target_y0 + fill_y * upm
            clamp_y0 = target_y0 - 0.04 * upm
            clamp_y1 = target_y0 + max_fill * upm
        target_cy = 0.5 * (target_y0 + target_y1)
        target_cx = 0.5 * upm
        max_dim = max_fill * upm

        # 2. Write transformed glyphs via TFontWriter into an atomic temp file.
        writer = TFontWriter(name=font_name, units_per_em=int(round(upm)), y_down=y_down)
        after_w: List[float] = []
        after_h: List[float] = []

        for cp, glyph, box in loaded:
            if box is None:
                continue
            x0, y0, x1, y1 = box
            bw = x1 - x0
            bh = y1 - y0
            gcx = 0.5 * (x0 + x1)
            gcy = 0.5 * (y0 + y1)

            if _is_cjk_ideograph(cp):
                sx = sx_base
                sy = sy_base
                # Soft clamp so oversized complex glyphs stay inside the grid cell.
                if bw * sx > max_dim and bw > 1e-6:
                    sx = max_dim / bw
                if bh * sy > max_dim and bh > 1e-6:
                    sy = max_dim / bh

                def _tx_cjk(px: float, py: float) -> Tuple[float, float]:
                    nx = target_cx + (px - gcx) * sx
                    ny = target_cy + (py - med_cy) * sy
                    return (nx, ny)

                new_strokes = [
                    [_tx_cjk(float(pt[0]), float(pt[1])) for pt in path.points]
                    for path in glyph.paths
                    if len(path.points) >= 2
                ]
                # Keep the transformed glyph's vertical bounds within [clamp_y0, clamp_y1].
                if new_strokes:
                    nys = [pt[1] for s in new_strokes for pt in s]
                    ny_min, ny_max = min(nys), max(nys)
                    shift_y = 0.0
                    if ny_min < clamp_y0:
                        shift_y = clamp_y0 - ny_min
                    elif ny_max > clamp_y1:
                        shift_y = clamp_y1 - ny_max
                    if abs(shift_y) > 1e-6:
                        new_strokes = [
                            [(pt[0], pt[1] + shift_y) for pt in s] for s in new_strokes
                        ]
                new_advance = upm
            else:
                # Non-CJK (ASCII, digits, symbols, punctuation): scale gently
                # around baseline y=0 to stay balanced with enlarged CJK glyphs.
                sx = sx_base
                sy = sy_base
                if bw * sx > max_dim and bw > 1e-6:
                    sx = max_dim / bw
                if bh * sy > max_dim and bh > 1e-6:
                    sy = max_dim / bh

                new_strokes = [
                    [
                        (
                            target_cx + (float(pt[0]) - gcx) * sx,
                            float(pt[1]) * sy,
                        )
                        for pt in path.points
                    ]
                    for path in glyph.paths
                    if len(path.points) >= 2
                ]
                if _is_cjk_or_fullwidth(cp):
                    new_advance = upm
                else:
                    orig_adv = float(getattr(glyph, "advance_width", 0.0) or 0.0)
                    new_advance = max(bw * sx + 0.08 * upm, orig_adv * sx)

            if not new_strokes:
                continue

            if _is_cjk_ideograph(cp) and bw > 1e-6 and bh > 1e-6:
                nxs = [pt[0] for s in new_strokes for pt in s]
                nys = [pt[1] for s in new_strokes for pt in s]
                nw = (max(nxs) - min(nxs)) / upm
                nh = (max(nys) - min(nys)) / upm
                if nw >= 0.28 and nh >= 0.28:
                    after_w.append(nw)
                    after_h.append(nh)

            writer.add_strokes(cp, new_strokes, advance=int(round(new_advance)))

        # Close the source reader before atomic replace (Windows forbids replacing
        # an open file when --in-place sets dst_path == src_path).
        reader.close()

        dst_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".stretch_", suffix=".tfont", dir=str(dst_path.parent)
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            writer.write(str(tmp_path))
            # Verify the output .tfont parses cleanly before replacing target.
            verify = TFontReader(str(tmp_path))
            try:
                verify.parse()
                verified_count = len(verify.get_available_codepoints())
            finally:
                verify.close()
            if verified_count <= 0:
                raise ValueError("written .tfont has zero glyphs")
            os.replace(str(tmp_path), str(dst_path))
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        return {
            "file": src_path.name,
            "status": "ok",
            "units_per_em": int(round(upm)),
            "glyphs": len(loaded),
            "before_med_w": round(med_w / upm, 4),
            "before_med_h": round(med_h / upm, 4),
            "after_med_w": round(statistics.median(after_w), 4) if after_w else 0.0,
            "after_med_h": round(statistics.median(after_h), 4) if after_h else 0.0,
            "sx": round(sx_base, 3),
            "sy": round(sy_base, 3),
            "elapsed_s": round(time.perf_counter() - t0, 3),
        }
    finally:
        reader.close()


def _worker(args: Tuple[str, str, float, float, float, float, float]) -> Dict[str, Any]:
    src, dst, fill_x, fill_y, max_fill, max_scale, target_bottom_em = args
    try:
        return stretch_single_font(
            Path(src),
            Path(dst),
            fill_x=fill_x,
            fill_y=fill_y,
            max_fill=max_fill,
            max_scale=max_scale,
            target_bottom_em=target_bottom_em,
        )
    except Exception as exc:
        return {
            "file": Path(src).name,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stretch the top-N most common .tfont fonts so glyphs fill their grid cell.",
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=DEFAULT_SOURCE_DIR,
        help="Directory containing input .tfont files (default: fonts_tfont)",
    )
    parser.add_argument(
        "--inventory",
        type=Path,
        default=DEFAULT_INVENTORY,
        help="Path to font_inventory.json used for ranking top fonts",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory for stretched .tfont files (default: fonts_tfont_filled)",
    )
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="Overwrite .tfont files directly in --source-dir (use with care)",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=100,
        help="Number of top-ranked fonts to process (default: 100)",
    )
    parser.add_argument(
        "--fonts",
        nargs="*",
        default=None,
        help="Optional explicit font filenames to process instead of --top",
    )
    parser.add_argument(
        "--fill-x",
        type=float,
        default=0.90,
        help="Target CJK median width as a fraction of UPM (default: 0.90)",
    )
    parser.add_argument(
        "--fill-y",
        type=float,
        default=0.90,
        help="Target CJK median height as a fraction of UPM (default: 0.90)",
    )
    parser.add_argument(
        "--max-fill",
        type=float,
        default=0.96,
        help="Soft maximum width/height fraction inside the grid cell (default: 0.96)",
    )
    parser.add_argument(
        "--max-scale",
        type=float,
        default=2.2,
        help="Maximum scale multiplier in X or Y (default: 2.2)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, min(4, (os.cpu_count() or 2))),
        help="Parallel worker processes (default: up to 4)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)
    source_dir = args.source_dir.resolve()
    out_dir = source_dir if args.in_place else args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    fonts = select_top_fonts(source_dir, args.inventory.resolve(), args.top, args.fonts)
    if not fonts:
        print(f"No .tfont files found in {source_dir}", file=sys.stderr)
        return 1

    print(
        f"Stretching {len(fonts)} font(s): fill_x={args.fill_x:.2f}, fill_y={args.fill_y:.2f}, "
        f"max_fill={args.max_fill:.2f}, out_dir={out_dir}"
    )
    t0 = time.perf_counter()
    jobs = [
        (
            str(src),
            str(out_dir / src.name),
            float(args.fill_x),
            float(args.fill_y),
            float(args.max_fill),
            float(args.max_scale),
            0.02,
        )
        for src in fonts
    ]

    results: List[Dict[str, Any]] = []
    if args.workers <= 1 or len(jobs) == 1:
        for job in jobs:
            results.append(_worker(job))
    else:
        with cf.ProcessPoolExecutor(max_workers=int(args.workers)) as pool:
            for item in pool.map(_worker, jobs):
                results.append(item)

    ok = [r for r in results if r.get("status") == "ok"]
    failed = [r for r in results if r.get("status") != "ok"]
    elapsed = time.perf_counter() - t0

    report_path = out_dir / "stretch_report.json"
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_dir": str(source_dir),
        "output_dir": str(out_dir),
        "in_place": bool(args.in_place),
        "fill_x": float(args.fill_x),
        "fill_y": float(args.fill_y),
        "max_fill": float(args.max_fill),
        "total": len(results),
        "succeeded": len(ok),
        "failed": len(failed),
        "elapsed_s": round(elapsed, 3),
        "fonts": results,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Done in {elapsed:.2f}s: {len(ok)}/{len(results)} succeeded, {len(failed)} failed.")
    if ok:
        avg_bw = statistics.mean(r["before_med_w"] for r in ok)
        avg_bh = statistics.mean(r["before_med_h"] for r in ok)
        avg_aw = statistics.mean(r["after_med_w"] for r in ok)
        avg_ah = statistics.mean(r["after_med_h"] for r in ok)
        print(
            f"Average CJK median cell fill: "
            f"W {avg_bw:.3f} -> {avg_aw:.3f} | H {avg_bh:.3f} -> {avg_ah:.3f}"
        )
        print("Top 5 sample results:")
        for r in ok[:5]:
            print(
                f"  {r['file']:<34s} W {r['before_med_w']:.3f}->{r['after_med_w']:.3f} "
                f"H {r['before_med_h']:.3f}->{r['after_med_h']:.3f} (sx={r['sx']:.2f}, sy={r['sy']:.2f})"
            )
    if failed:
        print("Failures:", file=sys.stderr)
        for r in failed[:10]:
            print(f"  {r['file']}: {r.get('error')}", file=sys.stderr)
    print(f"Report saved: {report_path}")
    return 0 if not failed else 2


if __name__ == "__main__":
    raise SystemExit(main())
