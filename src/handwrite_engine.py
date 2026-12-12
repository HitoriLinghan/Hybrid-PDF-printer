"""Monoline handwriting layout engine.

Font strategy (three levels):

1. primary handwriting ``.tfont`` (UPM 500, baseline-relative, y-down);
2. ``default_symbols.tfont`` fallback (UPM 1000);
3. on-demand rasterisation of ``msyh.ttc`` -> skeleton -> polylines (cached).

Both ``.tfont`` files store glyphs around a baseline with negative Y above it
and positive Y below it, i.e. the stored coordinate system is already y-down.
We therefore map ``page_y = baseline_y + glyph_y * em_scale`` for *both* fonts
without any extra vertical flip, and normalise each glyph horizontally around
its own bbox centre.  This keeps mixed-UPM text upright and baseline-aligned.
"""

from __future__ import annotations

import hashlib
import math
import random
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

from .models import BBox, HandwritingConfig, Point, Polyline, bbox_of_points, bbox_union
from .skeleton_utils import polyline_length, rdp, trace_skeleton

try:  # Pillow is a hard dependency of the project, but keep imports defensive
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # pragma: no cover
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    ImageFont = None  # type: ignore


# ---------------------------------------------------------------------------
# Character classes
# ---------------------------------------------------------------------------
_CJK_RANGES = (
    (0x2E80, 0x2FFF),   # CJK radicals / Kangxi
    (0x3000, 0x303F),   # CJK punctuation
    (0x3040, 0x30FF),   # kana
    (0x3400, 0x4DBF),   # CJK ext A
    (0x4E00, 0x9FFF),   # CJK unified
    (0xF900, 0xFAFF),   # compatibility ideographs
    (0xFF00, 0xFFEF),   # full-width forms
)


def is_cjk(ch: str) -> bool:
    codepoint = ord(ch)
    return any(start <= codepoint <= end for start, end in _CJK_RANGES)


# A compact line that already fills >= ~97 % (1 / 1.03) of its target span has
# no meaningful room for extra letter-spacing, so it keeps its compact rhythm.
# Widened lines are *always* hard-clamped to 100 % of the span width: 1.03 is a
# trigger tolerance for deciding whether to retract the added spacing, never an
# allowed overflow into the surrounding table cell / flowchart box.
_SPACING_FIT_TOLERANCE = 1.03


# Characters that the .tfont files may be missing while their ASCII look-alike
# is present.  The alias is only used when the original character is absent from
# *both* .tfont files, so fonts that really do provide U+2212 keep their glyph.
_ASCII_GLYPH_ALIASES: Dict[str, str] = {
    "\u2212": "-",  # MINUS SIGN
    "\u2013": "-",  # EN DASH
    "\u2014": "-",  # EM DASH
}

# ---------------------------------------------------------------------------
# Process-level font caches (thread safe)
# ---------------------------------------------------------------------------
# Parsing a .tfont is the dominant fixed cost of a conversion.  Readers are
# immutable after ``parse()`` apart from their per-glyph cache, which is guarded
# by a per-source RLock, so a single parsed source can be shared by every
# HandwritingEngine in the process.  Keys include mtime/size so editing a font
# file invalidates the cache automatically.
_FONT_CACHE_LOCK = threading.RLock()
_TFONT_SOURCE_CACHE: Dict[Tuple[Any, ...], "_TFontSource"] = {}
_RASTER_SOURCE_CACHE: Dict[Tuple[Any, ...], "_RasterSource"] = {}


# ---------------------------------------------------------------------------
# Result containers
# ---------------------------------------------------------------------------
@dataclass
class GlyphMetric:
    char: str
    char_index: int
    source: str
    baseline_mm: float
    bbox_mm: Optional[BBox]
    advance_mm: float


@dataclass
class TextLayoutResult:
    polylines: List[Polyline] = field(default_factory=list)
    bbox: Optional[BBox] = None
    width_mm: float = 0.0
    height_mm: float = 0.0
    scale: float = 1.0
    missing_chars: List[str] = field(default_factory=list)
    system_fallback_chars: List[str] = field(default_factory=list)
    unresolved_chars: List[str] = field(default_factory=list)
    fonts_used: List[str] = field(default_factory=list)
    glyph_metrics: List[GlyphMetric] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.polylines


# ---------------------------------------------------------------------------
# Font sources
# ---------------------------------------------------------------------------
class _TFontSource:
    """Normalised access to a ``.tfont`` file."""

    def __init__(self, path: Path, spacing_em: float, min_advance_em: float):
        from cncdraw.tfont import TFontReader

        self.path = path
        self.spacing_em = spacing_em
        self.min_advance_em = min_advance_em
        self._reader = TFontReader(str(path))
        self._reader.parse()
        self.name = path.name
        self.units_per_em = float(self._reader.units_per_em or 1000)
        self._cache: Dict[str, Optional[Tuple[List[List[Point]], BBox, float]]] = {}
        self._lock = threading.RLock()
        # ``True`` for instances owned by the process-level cache: their reader
        # is shared, so ``close()`` must not tear it down.
        self._is_cached = False

    def has_glyph(self, ch: str) -> bool:
        with self._lock:
            return self._reader.has_glyph(ord(ch))

    def get(self, ch: str) -> Optional[Tuple[List[List[Point]], BBox, float]]:
        with self._lock:
            if ch in self._cache:
                return self._cache[ch]
            glyph = self._reader.get_glyph(ord(ch))
            if glyph is None or not glyph.paths:
                self._cache[ch] = None
                return None
            inv = 1.0 / self.units_per_em
            raw: List[List[Point]] = []
            for glyph_path in glyph.paths:
                points = [(float(x) * inv, float(y) * inv) for x, y in glyph_path.points]
                if len(points) >= 2:
                    raw.append(points)
            if not raw:
                self._cache[ch] = None
                return None
            box = bbox_of_points(point for stroke in raw for point in stroke)
            assert box is not None
            centre_x = (box[0] + box[2]) / 2.0
            strokes = [[(x - centre_x, y) for x, y in stroke] for stroke in raw]
            normalised_box = (box[0] - centre_x, box[1], box[2] - centre_x, box[3])
            width = normalised_box[2] - normalised_box[0]
            if is_cjk(ch):
                advance = 1.0 + self.spacing_em
            else:
                advance = max(width + self.spacing_em, self.min_advance_em)
            value = (strokes, normalised_box, advance)
            self._cache[ch] = value
            return value

    def close(self, force: bool = False) -> None:
        if self._is_cached and not force:
            # Shared reader still owned by the process-level cache.
            return
        with self._lock:
            try:
                self._reader.close()
            except Exception:
                pass


class _RasterSource:
    """``msyh.ttc`` rendered locally, skeletonised and cached in em units."""

    def __init__(self, path: Path, em_px: int, spacing_em: float, min_advance_em: float):
        self.path = path
        self.em_px = max(32, int(em_px))
        self.spacing_em = spacing_em
        self.min_advance_em = min_advance_em
        self.name = f"{path.name} (raster fallback)"
        self._font = None
        self._cache: Dict[str, Optional[Tuple[List[List[Point]], BBox, float]]] = {}
        self._lock = threading.RLock()
        self._is_cached = False
        if ImageFont is not None and path.is_file():
            try:
                self._font = ImageFont.truetype(str(path), self.em_px, index=0)
            except Exception:
                self._font = None

    @property
    def available(self) -> bool:
        return self._font is not None and Image is not None

    def get(self, ch: str) -> Optional[Tuple[List[List[Point]], BBox, float]]:
        with self._lock:
            if ch in self._cache:
                return self._cache[ch]
            if not self.available:
                self._cache[ch] = None
                return None
            try:
                value = self._render(ch)
            except Exception:
                value = None
            self._cache[ch] = value
            return value

    def close(self, force: bool = False) -> None:
        if self._is_cached and not force:
            return
        with self._lock:
            self._font = None
            self._cache.clear()

    def _render(self, ch: str) -> Optional[Tuple[List[List[Point]], BBox, float]]:
        assert self._font is not None
        font = self._font
        bbox = font.getbbox(ch, anchor="ls")
        if bbox is None:
            return None
        left, top, right, bottom = [float(v) for v in bbox]
        if right - left < 0.5 or bottom - top < 0.5:
            return None
        pad = 4
        width = int(math.ceil(right - left)) + 2 * pad
        height = int(math.ceil(bottom - top)) + 2 * pad
        if width <= 0 or height <= 0 or width > 4096 or height > 4096:
            return None
        image = Image.new("L", (width, height), 0)
        draw = ImageDraw.Draw(image)
        draw_x = pad - left
        draw_y = pad - top
        draw.text((draw_x, draw_y), ch, font=font, fill=255, anchor="ls")
        mask = np.asarray(image) > 127
        if not mask.any():
            return None
        from skimage.morphology import skeletonize as sk_skeletonize

        skeleton = sk_skeletonize(mask)
        em = float(self.em_px)

        def to_em(px: float, py: float) -> Point:
            return ((px + 0.5 - draw_x) / em, (py + 0.5 - draw_y) / em)

        strokes = trace_skeleton(
            skeleton,
            to_em,
            min_length_mm=0.015,
            simplify_tolerance_mm=0.0035,
        )
        if not strokes:
            # A dot / punctuation mark can collapse to a single pixel. Rebuild a
            # tiny ring from the real glyph bbox so it remains drawable.
            if (right - left) <= 0.28 * self.em_px and (bottom - top) <= 0.28 * self.em_px:
                cx = (left + right) / 2.0
                cy = (top + bottom) / 2.0
                radius = max(0.008, min(right - left, bottom - top) / (2.0 * em))
                ring = [
                    (
                        (cx - draw_x) / em + radius * math.cos(2 * math.pi * i / 9),
                        (cy - draw_y) / em + radius * math.sin(2 * math.pi * i / 9),
                    )
                    for i in range(9)
                ]
                strokes = [ring]
            else:
                return None
        box = bbox_of_points(point for stroke in strokes for point in stroke)
        assert box is not None
        centre_x = (box[0] + box[2]) / 2.0
        strokes = [[(x - centre_x, y) for x, y in stroke] for stroke in strokes]
        normalised_box = (box[0] - centre_x, box[1], box[2] - centre_x, box[3])
        width_em = normalised_box[2] - normalised_box[0]
        if is_cjk(ch):
            advance = 1.0 + self.spacing_em
        else:
            advance = max(width_em + self.spacing_em, self.min_advance_em)
        return (strokes, normalised_box, advance)


def _font_file_key(path: Any, *extra: Any) -> Tuple[Any, ...]:
    """Cache key from the resolved path plus mtime/size (auto-invalidation)."""
    resolved = Path(path).resolve()
    try:
        stat = resolved.stat()
        mtime_ns = int(stat.st_mtime_ns)
        size = int(stat.st_size)
    except OSError:  # pragma: no cover - missing font handled by the caller
        mtime_ns = 0
        size = 0
    return (str(resolved), mtime_ns, size, *extra)


def get_tfont_source(
    path: Any, spacing_em: float, min_advance_em: float
) -> "_TFontSource":
    """Return the process-wide shared :class:`_TFontSource` for ``path``."""
    key = _font_file_key(
        path,
        round(float(spacing_em), 6),
        round(float(min_advance_em), 6),
    )
    with _FONT_CACHE_LOCK:
        source = _TFONT_SOURCE_CACHE.get(key)
        if source is None:
            source = _TFontSource(Path(path), spacing_em, min_advance_em)
            source._is_cached = True
            _TFONT_SOURCE_CACHE[key] = source
        return source


def get_raster_source(
    path: Any, em_px: int, spacing_em: float, min_advance_em: float
) -> "_RasterSource":
    """Return the process-wide shared :class:`_RasterSource` for ``path``."""
    key = (
        str(Path(path).resolve()),
        int(em_px),
        round(float(spacing_em), 6),
        round(float(min_advance_em), 6),
    )
    with _FONT_CACHE_LOCK:
        source = _RASTER_SOURCE_CACHE.get(key)
        if source is None:
            source = _RasterSource(Path(path), em_px, spacing_em, min_advance_em)
            source._is_cached = True
            _RASTER_SOURCE_CACHE[key] = source
        return source


def clear_font_cache() -> None:
    """Close and drop every process-level ``.tfont`` / raster font source."""
    with _FONT_CACHE_LOCK:
        for source in list(_TFONT_SOURCE_CACHE.values()):
            source.close(force=True)
        _TFONT_SOURCE_CACHE.clear()
        for raster in list(_RASTER_SOURCE_CACHE.values()):
            raster.close(force=True)
        _RASTER_SOURCE_CACHE.clear()


def font_cache_info() -> Dict[str, int]:
    """Small diagnostic snapshot of the process-level font caches."""
    with _FONT_CACHE_LOCK:
        return {
            "tfont_sources": len(_TFONT_SOURCE_CACHE),
            "raster_sources": len(_RASTER_SOURCE_CACHE),
            "tfont_glyphs": sum(
                len(source._cache) for source in _TFONT_SOURCE_CACHE.values()
            ),
            "raster_glyphs": sum(
                len(source._cache) for source in _RASTER_SOURCE_CACHE.values()
            ),
        }


class GlyphProvider:
    """Three-level glyph resolver with caches and missing-char accounting."""

    def __init__(self, config: HandwritingConfig, font_config: Any):
        self.config = config
        self.font_config = font_config
        # Process-level shared sources: a second HandwritingEngine reuses the
        # already parsed readers (and their glyph caches) for free.
        self.primary = get_tfont_source(
            font_config.primary_path, config.char_spacing_em, config.min_advance_em
        )
        self.fallback = get_tfont_source(
            font_config.fallback_path, config.char_spacing_em, config.min_advance_em
        )
        self.raster = get_raster_source(
            Path(font_config.system_font),
            font_config.raster_fallback_em_px,
            config.char_spacing_em,
            config.min_advance_em,
        )
        self.fonts_used: Set[str] = set()
        self.missing_from_primary: Set[str] = set()
        self.system_fallback_chars: Set[str] = set()
        self.unresolved_chars: Set[str] = set()
        self._space_width = config.space_width_em

    def _ascii_alias(self, ch: str) -> Optional[str]:
        """ASCII look-alike for a dash-like char missing from both .tfont files."""
        alias = _ASCII_GLYPH_ALIASES.get(ch)
        if alias is None:
            return None
        try:
            if self.primary.has_glyph(ch) or self.fallback.has_glyph(ch):
                return None
        except Exception:  # pragma: no cover - defensive
            return None
        return alias

    def get(self, ch: str) -> Optional[Tuple[List[List[Point]], BBox, float, str]]:
        config = self.config
        if ch.isspace():
            self.fonts_used.add("space")
            return ([], (0.0, 0.0, 0.0, 0.0), self._space_width, "space")

        # ``−`` / en- / em-dash are frequently absent from converted .tfont
        # files while the ASCII hyphen is present.  Substitute transparently so
        # inline engineering math stays on the native handwriting path instead
        # of dropping to the PIL raster fallback (or being reported missing).
        alias = self._ascii_alias(ch)
        lookup = alias if alias is not None else ch

        value = self.primary.get(lookup)
        if value is not None:
            strokes, box, advance = value
            self.fonts_used.add(self.primary.name)
            return (strokes, box, advance, self.primary.name)

        if alias is None:
            self.missing_from_primary.add(ch)
        value = self.fallback.get(lookup)
        if value is not None:
            strokes, box, advance = value
            self.fonts_used.add(self.fallback.name)
            return (strokes, box, advance, self.fallback.name)

        if self.font_config.enable_system_fallback and self.raster.available:
            value = self.raster.get(ch)
            if value is not None:
                strokes, box, advance = value
                self.system_fallback_chars.add(ch)
                self.fonts_used.add(self.raster.name)
                return (strokes, box, advance, self.raster.name)

        self.unresolved_chars.add(ch)
        return None

    def close(self) -> None:
        # Cached sources are shared and intentionally left open; their close()
        # is a no-op unless clear_font_cache() forces it.
        self.primary.close()
        self.fallback.close()


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
class HandwritingEngine:
    """Layouts text spans as monoline handwriting polylines."""

    def __init__(self, config: HandwritingConfig, font_config: Any):
        self.config = config
        self.font_config = font_config
        self.provider = GlyphProvider(config, font_config)

    # -- public API --------------------------------------------------------
    def layout_text(
        self,
        text: str,
        origin: Point,
        font_size_mm: float,
        bbox: Optional[BBox] = None,
        max_width_mm: Optional[float] = None,
        align: str = "left",
        seed: Optional[int] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> TextLayoutResult:
        """Lay out ``text`` with its baseline at ``origin``.

        Glyph size is fitted first (height / width / ``max_scale``).  The
        configured ``char_spacing_factor`` then widens only the *gaps* between
        glyphs, with a CJK floor of ``cjk_min_advance_ratio * em``.  If the
        widened line would cross the original PDF span width (table cell,
        Visio box, ...), only the added spacing is retracted (``spacing_t``)
        so the glyph size and the frame-safe fit are both preserved.  The
        historical uniform down-scale remains the final guarantee whenever the
        compact layout itself is too wide.
        """
        config = self.config
        if not text:
            return TextLayoutResult()
        em = float(font_size_mm) * float(config.font_size_scale)
        if em <= 0:
            em = 3.0
        # Global spacing multiplier and CJK floor are clamped to sane ranges so
        # a hand-edited YAML / UI value can never produce zero-width text.
        spacing_factor = float(getattr(config, "char_spacing_factor", 1.15))
        spacing_factor = max(0.25, min(3.0, spacing_factor))
        cjk_min_ratio = float(getattr(config, "cjk_min_advance_ratio", 0.85))
        cjk_min_ratio = max(0.0, min(2.0, cjk_min_ratio))
        base_seed = config.jitter_seed if seed is None else int(seed)
        text_hash = int.from_bytes(
            hashlib.sha1(text.encode("utf-8")).digest()[:4], "big"
        )
        rng = random.Random((base_seed * 1000003) ^ text_hash)

        origin_x, origin_y = float(origin[0]), float(origin[1])
        cursor = 0.0
        jitter = max(0.0, min(1.0, float(config.jitter_strength)))

        char_records: List[Dict[str, Any]] = []
        metrics: List[GlyphMetric] = []
        missing: List[str] = []
        call_missing_primary: Set[str] = set()
        call_system_fallback: Set[str] = set()
        call_unresolved: Set[str] = set()

        for char_index, ch in enumerate(text):
            if ch in "\r":
                continue
            if ch == "\n":
                # Spans normally do not contain newlines; treat as a wide space.
                cursor += em * 1.2
                continue
            resolved = self.provider.get(ch)
            if resolved is None:
                missing.append(ch)
                call_missing_primary.add(ch)
                call_unresolved.add(ch)
                continue
            strokes_em, glyph_box, advance_em, source = resolved
            if source not in (self.provider.primary.name, "space"):
                call_missing_primary.add(ch)
            if source == self.provider.raster.name:
                call_system_fallback.add(ch)

            width_scale = 1.0 + rng.uniform(-0.03, 0.03) * jitter
            height_scale = 1.0 + rng.uniform(-0.03, 0.03) * jitter
            angle = rng.uniform(-2.0, 2.0) * jitter
            baseline_offset = rng.uniform(-0.25, 0.25) * jitter

            # Layout uses the compact (original) advance.  The widened advance
            # is applied later as a pure gap offset, so it can be retracted
            # without shrinking the glyphs themselves.
            base_advance = advance_em * width_scale * em
            target_advance = advance_em * spacing_factor * width_scale * em
            if is_cjk(ch):
                target_advance = max(target_advance, cjk_min_ratio * em)
            advance = base_advance
            centre_x = cursor + advance / 2.0
            rad = math.radians(angle)
            cos_r, sin_r = math.cos(rad), math.sin(rad)

            char_points: List[List[Point]] = []
            for stroke in strokes_em:
                transformed: List[Point] = []
                for gx, gy in stroke:
                    px = gx * width_scale * em
                    py = gy * height_scale * em
                    rx = px * cos_r - py * sin_r
                    ry = px * sin_r + py * cos_r
                    transformed.append(
                        (origin_x + centre_x + rx, origin_y + baseline_offset + ry)
                    )
                if len(transformed) >= 2:
                    char_points.append(transformed)

            char_box = bbox_of_points(p for stroke in char_points for p in stroke)
            char_records.append(
                {
                    "char": ch,
                    "char_index": char_index,
                    "source": source,
                    "baseline": origin_y + baseline_offset,
                    "advance": advance,
                    "base_advance": base_advance,
                    "spacing_delta": target_advance - base_advance,
                    "box": char_box,
                    "strokes": char_points,
                }
            )
            metrics.append(
                GlyphMetric(
                    char=ch,
                    char_index=char_index,
                    source=source,
                    baseline_mm=origin_y + baseline_offset,
                    bbox_mm=char_box,
                    advance_mm=advance,
                )
            )
            cursor += advance

        natural_points = [
            point
            for record in char_records
            for stroke in record["strokes"]
            for point in stroke
        ]
        if not natural_points:
            return TextLayoutResult(
                missing_chars=sorted(call_missing_primary),
                system_fallback_chars=sorted(call_system_fallback),
                unresolved_chars=sorted(call_unresolved),
            )

        natural_box = bbox_of_points(natural_points)
        assert natural_box is not None
        natural_w = natural_box[2] - natural_box[0]
        natural_h = natural_box[3] - natural_box[1]

        pad = max(0.0, float(config.padding_mm))
        scale = 1.0
        if max_width_mm is not None and natural_w > 1e-9:
            scale = min(scale, (float(max_width_mm) - 2 * pad) / natural_w)
        if bbox is not None and config.fit_to_bbox:
            available_w = max(1e-6, (bbox[2] - bbox[0]) - 2 * pad)
            available_h = max(1e-6, (bbox[3] - bbox[1]) - 2 * pad)
            if natural_w > 1e-9:
                scale = min(scale, available_w / natural_w)
            if natural_h > 1e-9:
                scale = min(scale, available_h / natural_h)
        scale = max(0.02, min(float(config.max_scale), scale))

        # -- apply the global letter-spacing in gap space ---------------------
        # Glyphs are scaled exactly as before.  The extra advance is then added
        # as a per-character X offset, so it can be retracted later without
        # touching the glyph geometry (and therefore without shrinking text).
        scaled_records: List[Tuple[Dict[str, Any], float, List[List[Point]]]] = []
        prefix_extra = 0.0
        for record in char_records:
            extra = record["spacing_delta"] * scale
            shift = prefix_extra + extra / 2.0
            prefix_extra += extra
            scaled_strokes = [
                [
                    (
                        origin_x + (x - origin_x) * scale,
                        origin_y + (y - origin_y) * scale,
                    )
                    for x, y in stroke
                ]
                for stroke in record["strokes"]
            ]
            scaled_records.append((record, shift, scaled_strokes))

        def _box_at(spacing_t: float) -> BBox:
            points = [
                (x + spacing_t * shift, y)
                for _, shift, strokes in scaled_records
                for stroke in strokes
                for x, y in stroke
            ]
            box = bbox_of_points(points)
            assert box is not None
            return box

        width_limits: List[float] = []
        if max_width_mm is not None:
            width_limits.append(float(max_width_mm) - 2.0 * pad)
        if bbox is not None and config.fit_to_bbox:
            width_limits.append(max(1e-6, (bbox[2] - bbox[0]) - 2.0 * pad))
        width_limit = min(width_limits) if width_limits else None

        # Retract only the *added* spacing until the widened line fits.  The
        # hard cap is the original span width, so cells / flowchart boxes can
        # never be crossed; the 1.03 factor merely detects that a compact line
        # already fills the span and therefore has no room to breathe.
        spacing_t = 1.0
        if width_limit is not None and width_limit > 1e-9:
            base_box = _box_at(0.0)
            full_box = _box_at(1.0)
            base_w = base_box[2] - base_box[0]
            full_w = full_box[2] - full_box[0]
            if full_w > width_limit:
                if base_w * _SPACING_FIT_TOLERANCE >= width_limit:
                    spacing_t = 0.0
                else:
                    low, high = 0.0, 1.0
                    for _ in range(24):
                        mid = (low + high) / 2.0
                        mid_box = _box_at(mid)
                        if (mid_box[2] - mid_box[0]) <= width_limit:
                            low = mid
                        else:
                            high = mid
                    spacing_t = low

        scaled_box = _box_at(spacing_t)
        dx = 0.0
        dy = 0.0
        if bbox is not None and config.fit_to_bbox:
            target = (bbox[0] + pad, bbox[1] + pad, bbox[2] - pad, bbox[3] - pad)
            if target[2] < target[0]:
                target = (bbox[0], bbox[1], bbox[2], bbox[3])
            if align == "center":
                dx = (target[0] + target[2]) / 2.0 - (scaled_box[0] + scaled_box[2]) / 2.0
            elif align == "right":
                dx = target[2] - scaled_box[2]
            elif scale < 1.0 or scaled_box[2] > target[2]:
                dx = target[0] - scaled_box[0]
            elif scaled_box[0] < target[0]:
                dx = target[0] - scaled_box[0]
            # Never allow the scaled block to escape the target box.
            if scaled_box[0] + dx < target[0]:
                dx = target[0] - scaled_box[0]
            if scaled_box[2] + dx > target[2]:
                dx = target[2] - scaled_box[2]
            if config.baseline_clamp:
                if scaled_box[1] + dy < target[1]:
                    dy = target[1] - scaled_box[1]
                elif scaled_box[3] + dy > target[3]:
                    dy = target[3] - scaled_box[3]
        elif max_width_mm is not None and scale < 1.0:
            dx = origin_x - scaled_box[0]

        polylines: List[Polyline] = []
        base_meta = dict(meta or {})
        for record, shift, scaled_strokes in scaled_records:
            extra_x = spacing_t * shift
            for stroke_index, stroke in enumerate(scaled_strokes):
                mapped = [(x + dx + extra_x, y + dy) for x, y in stroke]
                polyline_meta = dict(base_meta)
                polyline_meta.update(
                    {
                        "char": record["char"],
                        "char_index": record["char_index"],
                        "stroke": stroke_index,
                        "source": record["source"],
                    }
                )
                polylines.append(
                    Polyline(points=mapped, layer="text", meta=polyline_meta)
                )

        final_box = bbox_of_points(p for line in polylines for p in line.points)
        for metric, (record, shift, scaled_strokes) in zip(metrics, scaled_records):
            extra_x = spacing_t * shift
            mapped_points = [
                (x + dx + extra_x, y + dy)
                for stroke in scaled_strokes
                for x, y in stroke
            ]
            metric.baseline_mm = origin_y + (metric.baseline_mm - origin_y) * scale + dy
            metric.bbox_mm = bbox_of_points(mapped_points)
            metric.advance_mm = (
                record["base_advance"] + spacing_t * record["spacing_delta"]
            ) * scale

        return TextLayoutResult(
            polylines=polylines,
            bbox=final_box,
            width_mm=(final_box[2] - final_box[0]) if final_box else 0.0,
            height_mm=(final_box[3] - final_box[1]) if final_box else 0.0,
            scale=scale,
            missing_chars=sorted(call_missing_primary),
            system_fallback_chars=sorted(call_system_fallback),
            unresolved_chars=sorted(call_unresolved),
            fonts_used=sorted(
                {metric.source for metric in metrics if metric.source not in ("space",)}
            ),
            glyph_metrics=metrics,
        )

    def layout_span(
        self,
        span: Any,
        span_index: int = 0,
        align: str = "left",
        *,
        font_size_mm: Optional[float] = None,
        override_text: Optional[str] = None,
        dx_mm: float = 0.0,
        dy_mm: float = 0.0,
        page_width_mm: Optional[float] = None,
    ) -> TextLayoutResult:
        """Layout a :class:`~src.formula_engine.TextSpan` (mm fields).

        When the caller supplies an explicit ``font_size_mm`` / ``override_text``
        / ``dx_mm`` / ``dy_mm`` override (per-element editing), ``fit_to_bbox``
        is relaxed so raising the font size visibly enlarges the element instead
        of squeezing it back into the original PDF span box, while still capping
        the width at the right margin of the page.
        """
        text = span.text if override_text is None else str(override_text)
        origin_x = float(span.origin_mm[0]) + float(dx_mm)
        origin_y = float(span.origin_mm[1]) + float(dy_mm)
        has_custom_edit = (
            font_size_mm is not None
            or override_text is not None
            or abs(float(dx_mm)) > 1e-9
            or abs(float(dy_mm)) > 1e-9
        )
        size_mm = float(font_size_mm) if font_size_mm is not None else float(span.size_mm)
        if has_custom_edit:
            max_width = (
                max(6.0, float(page_width_mm) - max(0.0, origin_x) - 2.0)
                if page_width_mm is not None
                else None
            )
            return self.layout_text(
                text,
                origin=(origin_x, origin_y),
                font_size_mm=size_mm,
                bbox=None,
                max_width_mm=max_width,
                align=align,
                meta={"span": span_index, "font": getattr(span, "font", ""), "edited": True},
            )
        result = self.layout_text(
            text,
            origin=(origin_x, origin_y),
            font_size_mm=size_mm,
            bbox=span.bbox_mm,
            align=align,
            meta={"span": span_index, "font": getattr(span, "font", "")},
        )
        return result

    def glyph_debug(self, ch: str) -> Optional[Tuple[List[List[Point]], BBox, float, str]]:
        """Return normalised glyph strokes for tests / diagnostics."""
        return self.provider.get(ch)

    def close(self) -> None:
        self.provider.close()
