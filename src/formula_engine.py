"""Complex-formula detection and in-place monoline skeletonisation.

Short inline expressions (``J5 = -90°``, ``+%``, ``X, Y, Z``) stay on the
handwriting path.  Genuinely complex formulas are detected from math font
names / math glyphs / superscript-subscript structure, clustered into a bbox,
and re-traced from a high-resolution local render of the *original* page so
the glyph shapes and their positions are preserved exactly.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

from .models import (
    BBox,
    FormulaConfig,
    Point,
    Polyline,
    bbox_contains,
    bbox_distance,
    bbox_expand,
    bbox_intersection,
    bbox_of_points,
    bbox_union,
)
from .skeleton_utils import skeletonize_and_trace
from .vector_raster_engine import DrawingPath, PT_TO_MM

_CJK_PATTERN = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")

# Characters that a ``.tfont`` handwriting engine can draw reliably as plain
# inline prose math.  Everything outside this set (Greek letters, integrals,
# sums, radicals, arrows, ...) keeps the original vector/raster formula path.
_SAFE_INLINE_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789"
    "=+-−<>()[]{}.,/:;|!%°'"
)

# Above this many pixels a single-pass page render is not worth the memory and
# the engine falls back to one small pixmap per formula region.  A full A4 page
# at 220 dpi is only ~1819 x 2573 = 4.7 M px, so this is a pure safety valve.
_MAX_UNION_PIXELS = 25_000_000


def _has_cjk(text: str) -> bool:
    return bool(_CJK_PATTERN.search(text))


@dataclass
class TextSpan:
    """A text span in page-millimetre coordinates."""

    index: int
    text: str
    bbox_mm: BBox
    origin_mm: Point
    font: str = ""
    size_pt: float = 0.0
    size_mm: float = 0.0
    color: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    flags: int = 0

    @property
    def is_blank(self) -> bool:
        return not self.text.strip()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "text": self.text,
            "bbox_mm": [round(value, 3) for value in self.bbox_mm],
            "font": self.font,
            "size_mm": round(self.size_mm, 3),
        }


@dataclass
class FormulaRegion:
    bbox_mm: BBox
    span_indices: List[int] = field(default_factory=list)
    drawing_indices: List[int] = field(default_factory=list)
    polylines: int = 0
    text: str = ""


@dataclass
class FormulaResult:
    polylines: List[Polyline] = field(default_factory=list)
    consumed_span_indices: Set[int] = field(default_factory=set)
    consumed_drawing_indices: Set[int] = field(default_factory=set)
    regions: List[FormulaRegion] = field(default_factory=list)
    stats: Dict[str, Any] = field(default_factory=dict)


def _as_bbox(value: Any) -> BBox:
    """Return a plain ``(x0, y0, x1, y1)`` tuple from a box or a span/drawing."""
    box = getattr(value, "bbox_mm", None)
    if box is None:
        box = getattr(value, "rect_mm", None)
    if box is None:
        box = value
    return (float(box[0]), float(box[1]), float(box[2]), float(box[3]))


def _same_line(a: Any, b: Any, min_overlap_ratio: float = 0.25) -> bool:
    """True when two boxes share enough vertical overlap to sit on one line."""
    a = _as_bbox(a)
    b = _as_bbox(b)
    overlap_y = min(a[3], b[3]) - max(a[1], b[1])
    if overlap_y <= 0.0:
        return False
    min_height = min(a[3] - a[1], b[3] - b[1])
    if min_height <= 0.0:
        return False
    return overlap_y >= min_overlap_ratio * min_height


def _box_hits_barrier(box: Any, barriers: Sequence[Any]) -> bool:
    """True when ``box`` swallows a CJK barrier span.

    A barrier is hit when its centre is inside the box or when the box covers at
    least 15% of the barrier's own area.  This is the invariant that keeps
    Chinese prose out of formula regions.
    """
    box = _as_bbox(box)
    for barrier in barriers or ():
        bb = _as_bbox(barrier)
        bar_w = bb[2] - bb[0]
        bar_h = bb[3] - bb[1]
        if bar_w <= 0.0 or bar_h <= 0.0:
            continue
        centre = ((bb[0] + bb[2]) / 2.0, (bb[1] + bb[3]) / 2.0)
        if bbox_contains(box, centre):
            return True
        intersection = bbox_intersection(box, bb)
        if intersection is None:
            continue
        inter_area = max(0.0, intersection[2] - intersection[0]) * max(
            0.0, intersection[3] - intersection[1]
        )
        if inter_area >= 0.15 * bar_w * bar_h:
            return True
    return False


def _span_is_on_cjk_line(span: Any, cjk_spans: Sequence[Any]) -> bool:
    """True when ``span`` shares a horizontal line with any CJK barrier span."""
    span_box = _as_bbox(span)
    return any(_same_line(span_box, _as_bbox(cjk)) for cjk in cjk_spans or ())


def _color_tuple(raw: Any) -> Tuple[float, float, float]:
    try:
        value = int(raw)
    except Exception:
        return (0.0, 0.0, 0.0)
    return (
        ((value >> 16) & 0xFF) / 255.0,
        ((value >> 8) & 0xFF) / 255.0,
        (value & 0xFF) / 255.0,
    )


def extract_text_spans(page: Any) -> List[TextSpan]:
    """Extract text spans from a PyMuPDF page into page-mm coordinates."""
    spans: List[TextSpan] = []
    try:
        data = page.get_text("dict", sort=True)
    except Exception:
        return spans
    index = 0
    for block in data.get("blocks", []):
        if block.get("type", 0) != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                text = (
                    str(span.get("text", ""))
                    .replace("\xa0", " ")
                    .replace("\u200b", "")
                    .replace("\r", "")
                )
                if not text.strip():
                    continue
                bbox = tuple(float(value) * PT_TO_MM for value in span.get("bbox", (0, 0, 0, 0)))
                origin = span.get("origin") or (bbox[0], bbox[3])
                origin_mm = (float(origin[0]) * PT_TO_MM, float(origin[1]) * PT_TO_MM)
                size_pt = float(span.get("size", 0.0))
                spans.append(
                    TextSpan(
                        index=index,
                        text=text,
                        bbox_mm=(bbox[0], bbox[1], bbox[2], bbox[3]),
                        origin_mm=origin_mm,
                        font=str(span.get("font", "")),
                        size_pt=size_pt,
                        size_mm=size_pt * PT_TO_MM,
                        color=_color_tuple(span.get("color", 0)),
                        flags=int(span.get("flags", 0)),
                    )
                )
                index += 1
    return spans


class FormulaEngine:
    def __init__(self, config: FormulaConfig):
        self.config = config
        # Clusters dropped by the ``offload_simple_inline`` optimisation on the
        # last ``_cluster``/``analyze`` call (used for reporting only).
        self.last_offloaded: List[Dict[str, Any]] = []

    # -- classification ----------------------------------------------------
    def is_math_span(self, span: TextSpan) -> bool:
        if not self.config.enabled:
            return False
        text = span.text
        if any(ch in self.config.math_symbols for ch in text):
            return True
        font_lower = span.font.lower().replace(" ", "")
        for keyword in self.config.math_font_keywords:
            key = keyword.lower().replace(" ", "")
            if key and key in font_lower:
                return True
        # Structural hint: explicit exponents / subscripts with a math-ish body.
        if re.search(r"[A-Za-z0-9]\s*[\^_]\s*[-+0-9A-Za-z]", text):
            return True
        # PyMuPDF text flag bit 0 marks superscript runs.
        if span.flags & 1:
            return True
        return False

    def _should_merge(self, a: BBox, b: BBox) -> bool:
        gap = float(self.config.merge_gap_mm)
        if bbox_distance(a, b) <= gap:
            return True
        overlap_y = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
        min_height = max(1e-6, min(a[3] - a[1], b[3] - b[1]))
        if overlap_y >= 0.30 * min_height:
            horizontal_gap = max(0.0, max(a[0], b[0]) - min(a[2], b[2]))
            if horizontal_gap <= float(self.config.same_line_merge_gap_mm):
                return True
        return False

    # -- barrier-aware geometry helpers ------------------------------------
    _same_line = staticmethod(_same_line)
    _box_hits_barrier = staticmethod(_box_hits_barrier)
    _span_is_on_cjk_line = staticmethod(_span_is_on_cjk_line)

    def _cjk_barriers(self, spans: Sequence[TextSpan]) -> List[TextSpan]:
        """Chinese prose spans that a formula cluster must never swallow."""
        return [
            span for span in spans if _has_cjk(span.text) and not self.is_math_span(span)
        ]

    def _glyph_boxes(self, spans: Sequence[TextSpan]) -> Dict[int, BBox]:
        """Clustering geometry per span, immune to bogus TeX font metrics.

        PyMuPDF reports the *font* bounding box.  Some TeX symbol fonts (for
        example ``CMSY10``) advertise a full em-box descender, so a binary minus
        claims to be ~9 mm tall and used to drag regions across the next line.
        When such an over-tall span shares a baseline with ordinary text, it is
        clamped to that line's text band.  Genuine tall display glyphs (large
        integrals, delimiters) have no baseline companions and keep their real
        box, and the *render* clip always uses the raw boxes, so no ink is ever
        clipped.
        """
        boxes: Dict[int, BBox] = {}
        for span in spans:
            x0, y0, x1, y1 = span.bbox_mm
            height = y1 - y0
            size = span.size_mm if span.size_mm > 0 else height
            if size <= 0.0 or height <= 1.5 * size:
                boxes[span.index] = span.bbox_mm
                continue
            band: Optional[BBox] = None
            for other in spans:
                if other.index == span.index:
                    continue
                other_height = other.bbox_mm[3] - other.bbox_mm[1]
                other_size = other.size_mm if other.size_mm > 0 else other_height
                # Other over-tall (em-box) spans would re-inflate the band.
                if other_size > 0 and other_height > 1.5 * other_size:
                    continue
                tolerance = 0.35 * max(size, other_size)
                if abs(other.origin_mm[1] - span.origin_mm[1]) > tolerance:
                    continue
                band = bbox_union(band, other.bbox_mm)
            if band is None:
                boxes[span.index] = span.bbox_mm
                continue
            clamped = (x0, max(y0, band[1]), x1, min(y1, band[3]))
            boxes[span.index] = (
                clamped if clamped[3] > clamped[1] else span.bbox_mm
            )
        return boxes

    def _barrier_between(
        self, a: Any, b: Any, cjk_spans: Sequence[TextSpan]
    ) -> bool:
        """True when a CJK barrier sits horizontally between two boxes."""
        a = _as_bbox(a)
        b = _as_bbox(b)
        low = min(a[2], b[2])
        high = max(a[0], b[0])
        if low >= high:
            # Boxes overlap horizontally: nothing can sit strictly between.
            return False
        for cjk in cjk_spans or ():
            cb = _as_bbox(cjk)
            if not _same_line(cb, a) or not _same_line(cb, b):
                continue
            centre_x = (cb[0] + cb[2]) / 2.0
            if low < centre_x < high:
                return True
        return False

    def _cluster_on_cjk_lines(
        self,
        cluster: Dict[str, Any],
        cjk_spans: Sequence[TextSpan],
        by_index: Dict[int, TextSpan],
    ) -> bool:
        """True when every span of the cluster sits on a Chinese prose line."""
        indices = [index for index in cluster["indices"] if index in by_index]
        if not indices:
            return False
        return all(
            _span_is_on_cjk_line(by_index[index], cjk_spans) for index in indices
        )

    def _clusters_may_merge(
        self,
        a: Dict[str, Any],
        b: Dict[str, Any],
        cjk_spans: Sequence[TextSpan],
        by_index: Dict[int, TextSpan],
        median_size: float,
    ) -> bool:
        """Structural guard: never fuse two clusters across Chinese prose."""
        if _box_hits_barrier(bbox_union(a["bbox"], b["bbox"]), cjk_spans):
            return False
        if _same_line(a["bbox"], b["bbox"]):
            return not self._barrier_between(a["bbox"], b["bbox"], cjk_spans)
        # Different lines.  Inline fragments living on Chinese prose lines may
        # only stack when they are horizontally aligned and practically
        # touching (fraction / limits / superscript), never across two
        # unrelated prose lines several millimetres apart.
        if self._cluster_on_cjk_lines(a, cjk_spans, by_index) or self._cluster_on_cjk_lines(
            b, cjk_spans, by_index
        ):
            overlap_x = min(a["bbox"][2], b["bbox"][2]) - max(a["bbox"][0], b["bbox"][0])
            vertical_gap = max(
                0.0, max(a["bbox"][1], b["bbox"][1]) - min(a["bbox"][3], b["bbox"][3])
            )
            tight = min(float(self.config.merge_gap_mm), max(median_size * 0.9, 3.0))
            if overlap_x <= 0.0 or vertical_gap > tight:
                return False
        return True

    def _can_absorb(
        self,
        cluster: Dict[str, Any],
        span: TextSpan,
        cjk_spans: Sequence[TextSpan],
        by_index: Dict[int, TextSpan],
        median_size: float,
        boxes: Dict[int, BBox],
    ) -> bool:
        """Constrained ASCII growth: may ``span`` join ``cluster``?"""
        box = cluster["bbox"]
        sb = boxes.get(span.index, span.bbox_mm)
        radius = float(self.config.include_ascii_radius_mm)
        if _box_hits_barrier(bbox_union(box, sb), cjk_spans):
            return False
        if _same_line(box, sb):
            on_cjk_line = _span_is_on_cjk_line(span, cjk_spans)
            gap_limit = (
                min(radius, max(median_size * 1.4, 4.0)) if on_cjk_line else radius
            )
            horizontal_gap = max(0.0, max(box[0], sb[0]) - min(box[2], sb[2]))
            if horizontal_gap > gap_limit:
                return False
            if self._barrier_between(box, sb, cjk_spans):
                return False
            return True
        # Vertical neighbours (fraction numerator/denominator, limits, matrix
        # rows, superscripts).  Standalone digits or words on Chinese prose
        # lines must never jump into a formula from another line.
        if _span_is_on_cjk_line(span, cjk_spans):
            return False
        if not cluster.get("drawings") and self._cluster_on_cjk_lines(
            cluster, cjk_spans, by_index
        ):
            return False
        if not bbox_contains(
            bbox_expand(box, radius),
            ((sb[0] + sb[2]) / 2.0, (sb[1] + sb[3]) / 2.0),
        ):
            return False
        overlap_x = min(box[2], sb[2]) - max(box[0], sb[0])
        if overlap_x > 0.0:
            return True
        return bbox_distance(box, sb) <= min(radius, max(median_size * 2.0, 6.0))

    def _grow_cluster(
        self,
        cluster: Dict[str, Any],
        spans: Sequence[TextSpan],
        cjk_spans: Sequence[TextSpan],
        by_index: Dict[int, TextSpan],
        median_size: float,
        max_size: float,
        passes: int,
        boxes: Dict[int, BBox],
        assigned: Set[int],
    ) -> None:
        for _ in range(passes):
            changed = False
            for span in spans:
                if span.index in assigned:
                    continue
                if _has_cjk(span.text):
                    continue
                if span.size_mm > max_size:
                    continue
                if not self._can_absorb(
                    cluster, span, cjk_spans, by_index, median_size, boxes
                ):
                    continue
                cluster["indices"].add(span.index)
                cluster["bbox"] = bbox_union(
                    cluster["bbox"], boxes.get(span.index, span.bbox_mm)
                )
                cluster["raw_bbox"] = bbox_union(cluster["raw_bbox"], span.bbox_mm)
                assigned.add(span.index)
                changed = True
            if not changed:
                break

    def _attach_drawings(
        self,
        cluster: Dict[str, Any],
        drawings: Sequence[DrawingPath],
        cjk_spans: Sequence[TextSpan],
        by_index: Dict[int, TextSpan],
    ) -> None:
        """Attach fraction bars / radical overbars / matrix brackets."""
        pure_display = not self._cluster_on_cjk_lines(cluster, cjk_spans, by_index)
        limit = 12.0 if pure_display else 6.0
        attached = cluster.setdefault("drawings", set())
        for path in drawings:
            if path.index in attached:
                continue
            if not self._is_structural(path):
                continue
            union = bbox_union(cluster["bbox"], path.rect_mm)
            if _box_hits_barrier(union, cjk_spans):
                continue
            if bbox_distance(cluster["bbox"], path.rect_mm) <= limit:
                attached.add(path.index)
                cluster["bbox"] = union
                cluster["raw_bbox"] = bbox_union(
                    cluster.get("raw_bbox", union), path.rect_mm
                )

    def _merge_overlapping(
        self,
        clusters: List[Dict[str, Any]],
        cjk_spans: Optional[Sequence[TextSpan]] = None,
        by_index: Optional[Dict[int, TextSpan]] = None,
        median_size: float = 3.0,
    ) -> List[Dict[str, Any]]:
        """Merge clusters whose (already grown) boxes overlap or touch.

        Every merge is additionally gated by the CJK barrier guard so that a
        formula block can never grow across Chinese prose.
        """
        cjk_spans = list(cjk_spans or ())
        by_index = dict(by_index or {})
        merged = True
        while merged:
            merged = False
            for first in range(len(clusters)):
                for second in range(first + 1, len(clusters)):
                    a = clusters[first]["bbox"]
                    b = clusters[second]["bbox"]
                    overlaps = not (
                        a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1]
                    )
                    if not (
                        overlaps
                        or bbox_distance(a, b) <= self.config.merge_gap_mm
                        or self._should_merge(a, b)
                    ):
                        continue
                    if not self._clusters_may_merge(
                        clusters[first], clusters[second], cjk_spans, by_index, median_size
                    ):
                        continue
                    clusters[first]["indices"] |= clusters[second]["indices"]
                    clusters[first]["drawings"] = (
                        set(clusters[first].get("drawings", set()))
                        | set(clusters[second].get("drawings", set()))
                    )
                    clusters[first]["bbox"] = bbox_union(a, b)
                    clusters[first]["raw_bbox"] = bbox_union(
                        clusters[first].get("raw_bbox", a),
                        clusters[second].get("raw_bbox", b),
                    )
                    del clusters[second]
                    merged = True
                    break
                if merged:
                    break
        return clusters

    def _padded_bbox(
        self,
        box: BBox,
        consumed: Set[int],
        boxes: Dict[int, BBox],
    ) -> BBox:
        """``cluster_pad_mm`` padding that never creeps onto neighbouring text.

        Every side stops ~0.2 mm short of the nearest non-consumed span, and the
        result never shrinks below ``box`` itself.
        """
        pad = max(0.0, float(self.config.cluster_pad_mm))
        if pad <= 0.0:
            return box
        clearance = 0.2
        x0, y0, x1, y1 = box
        padded = [x0 - pad, y0 - pad, x1 + pad, y1 + pad]
        for index, nb in boxes.items():
            if index in consumed:
                continue
            # Vertical band of the padded box limits left/right growth.
            if nb[3] > padded[1] and nb[1] < padded[3]:
                if nb[2] <= x0:
                    padded[0] = min(x0, max(padded[0], nb[2] + clearance))
                elif nb[0] >= x1:
                    padded[2] = max(x1, min(padded[2], nb[0] - clearance))
            # Horizontal band of the padded box limits top/bottom growth.
            if nb[2] > padded[0] and nb[0] < padded[2]:
                if nb[3] <= y0:
                    padded[1] = min(y0, max(padded[1], nb[3] + clearance))
                elif nb[1] >= y1:
                    padded[3] = max(y1, min(padded[3], nb[1] - clearance))
        return (padded[0], padded[1], padded[2], padded[3])

    def _is_simple_inline_cluster(
        self,
        cluster: Dict[str, Any],
        by_index: Dict[int, TextSpan],
        glyph_boxes: Dict[int, BBox],
        cjk_barriers: Sequence[TextSpan],
        drawings: Sequence[DrawingPath],
    ) -> bool:
        """True when a formula cluster can be handed to the handwriting engine.

        This is *only* an optimisation for plain printable inline math that is
        embedded in Chinese prose (``U_A = U_B = 0V``, ``V3 - V1 = 0.7V``).  Four
        independent guards must all pass:

        1. no structural drawings (fraction bar / radical / matrix bracket) in
           or within 2 mm of the cluster;
        2. at least one span shares a line with a CJK prose span (so centred
           display equations and standalone formula paragraphs stay here);
        3. single row: no two horizontally overlapping spans are vertically
           stacked, and the base line band plus one ordinary sub/superscript row
           fits the natural line height;
        4. only safe printable ASCII-ish characters (no Greek, no big operators).
        """
        indices = [index for index in cluster["indices"] if index in by_index]
        if not indices:
            return False

        # (a) structural drawings -- fractions / radicals / overbars / matrices.
        if cluster.get("drawings"):
            return False
        box = cluster["bbox"]
        for path in drawings:
            if self._is_structural(path) and bbox_distance(box, path.rect_mm) <= 2.0:
                return False

        # (b) inline on a CJK prose line.
        if not any(
            _span_is_on_cjk_line(by_index[index], cjk_barriers) for index in indices
        ):
            return False

        boxes = [glyph_boxes.get(index, by_index[index].bbox_mm) for index in indices]
        sizes = [
            by_index[index].size_mm
            if by_index[index].size_mm > 0.0
            else boxes[pos][3] - boxes[pos][1]
            for pos, index in enumerate(indices)
        ]
        max_size = max(sizes) if sizes else 0.0
        if max_size <= 0.0:
            return False
        limit = max(max_size * 1.85, 7.0)

        # (c) single row: no stacked numerator/denominator or array rows.
        for first in range(len(boxes)):
            for second in range(first + 1, len(boxes)):
                a = boxes[first]
                b = boxes[second]
                overlap_x = min(a[2], b[2]) - max(a[0], b[0])
                if overlap_x <= 0.2:
                    continue
                overlap_y = min(a[3], b[3]) - max(a[1], b[1])
                if overlap_y <= 0.1:
                    return False
        # The main line band (all spans at full size) must fit a single line ...
        base_boxes = [
            box_
            for box_, size in zip(boxes, sizes)
            if size >= 0.85 * max_size
        ] or boxes
        band_top = min(box_[1] for box_ in base_boxes)
        band_bottom = max(box_[3] for box_ in base_boxes)
        if band_bottom - band_top > limit:
            return False
        # ... and the whole cluster may add at most one normal sub/superscript
        # row below/above that band (allowed explicitly by the single-line rule,
        # which is why the strict 1.85 em bound is extended by ~1.2 em here; with
        # no tiny sub/superscript spans ``band`` is the whole cluster and the
        # strict bound applies as-is).
        if (box[3] - box[1]) > limit + max_size * 1.2:
            return False

        # (d) safe printable characters only.
        for index in indices:
            for ch in by_index[index].text:
                if ch.isspace():
                    continue
                if ch not in _SAFE_INLINE_CHARS:
                    return False
        return True

    def _cluster(
        self, spans: List[TextSpan], drawings: List[DrawingPath]
    ) -> List[Dict[str, Any]]:
        self.last_offloaded = []
        if not spans:
            return []
        sizes = sorted(span.size_mm for span in spans if span.size_mm > 0)
        median_size = sizes[len(sizes) // 2] if sizes else 3.0
        seeds = [span.index for span in spans if self.is_math_span(span)]
        if not seeds:
            return []
        by_index = {span.index: span for span in spans}
        cjk_spans = self._cjk_barriers(spans)
        max_size = max(median_size * 2.2, 1.0)
        boxes = self._glyph_boxes(spans)
        raw_boxes = {span.index: span.bbox_mm for span in spans}

        clusters: List[Dict[str, Any]] = [
            {
                "indices": {index},
                "bbox": boxes.get(index, by_index[index].bbox_mm),
                "raw_bbox": by_index[index].bbox_mm,
            }
            for index in seeds
        ]
        assigned: Set[int] = set(seeds)

        merged = True
        while merged:
            merged = False
            for first in range(len(clusters)):
                for second in range(first + 1, len(clusters)):
                    if not self._should_merge(
                        clusters[first]["bbox"], clusters[second]["bbox"]
                    ):
                        continue
                    if not self._clusters_may_merge(
                        clusters[first],
                        clusters[second],
                        cjk_spans,
                        by_index,
                        median_size,
                    ):
                        continue
                    clusters[first]["indices"] |= clusters[second]["indices"]
                    clusters[first]["bbox"] = bbox_union(
                        clusters[first]["bbox"], clusters[second]["bbox"]
                    )
                    clusters[first]["raw_bbox"] = bbox_union(
                        clusters[first]["raw_bbox"], clusters[second]["raw_bbox"]
                    )
                    clusters[first]["drawings"] = set(
                        clusters[first].get("drawings", set())
                    ) | set(clusters[second].get("drawings", set()))
                    del clusters[second]
                    merged = True
                    break
                if merged:
                    break

        # Grow each cluster over nearby non-CJK spans (matrix entries, limits,
        # sub/superscripts) under the barrier-aware constraints.  CJK body text
        # is never swallowed and every span belongs to at most one region.
        for cluster in clusters:
            self._grow_cluster(
                cluster,
                spans,
                cjk_spans,
                by_index,
                median_size,
                max_size,
                passes=4,
                boxes=boxes,
                assigned=assigned,
            )

        # Attach vector structural elements (fraction bars, radical overbars,
        # matrix brackets) that sit close to the text cluster.
        for cluster in clusters:
            self._attach_drawings(cluster, drawings, cjk_spans, by_index)

        # Clusters that grew into each other belong to the same formula block.
        clusters = self._merge_overlapping(clusters, cjk_spans, by_index, median_size)

        # Re-attach structure and re-grow after merging, so bracket-attached
        # matrix cells are pulled into the final single region.
        for cluster in clusters:
            self._attach_drawings(cluster, drawings, cjk_spans, by_index)
            self._grow_cluster(
                cluster,
                spans,
                cjk_spans,
                by_index,
                median_size,
                max_size,
                passes=2,
                boxes=boxes,
                assigned=assigned,
            )
        clusters = self._merge_overlapping(clusters, cjk_spans, by_index, median_size)

        result = []
        for cluster in clusters:
            region_box = self._padded_bbox(
                cluster["bbox"], cluster["indices"], boxes
            )
            clip_box = self._padded_bbox(
                cluster["raw_bbox"], cluster["indices"], raw_boxes
            )
            if (region_box[2] - region_box[0]) * (region_box[3] - region_box[1]) < self.config.min_region_area_mm2:
                continue
            cluster["bbox"] = region_box
            cluster["clip"] = clip_box
            # Simple inline math embedded in Chinese prose is left unconsumed so
            # the handwriting engine draws it natively from ``.tfont``.
            if self.config.offload_simple_inline and self._is_simple_inline_cluster(
                cluster, by_index, boxes, cjk_spans, drawings
            ):
                self.last_offloaded.append(cluster)
                continue
            result.append(cluster)
        return result

    def _is_structural(self, path: DrawingPath) -> bool:
        if path.dashes and "[" in path.dashes:
            numbers = re.findall(r"-?\d+(?:\.\d+)?", path.dashes)
            if any(abs(float(value)) > 1e-6 for value in numbers if value):
                return False
        if path.stroke_luma is None:
            return False
        if path.stroke_luma > 0.55:
            return False
        x0, y0, x1, y1 = path.rect_mm
        width = x1 - x0
        height = y1 - y0
        # tall matrix / bracket strokes
        if width <= 4.0 and 6.0 <= height <= 60.0:
            return True
        # fraction bars and radical overbars
        if height <= 1.2 and 3.0 <= width <= 140.0:
            return True
        return False

    # -- main --------------------------------------------------------------
    def analyze(
        self,
        page: Any,
        spans: List[TextSpan],
        drawings: List[DrawingPath],
    ) -> FormulaResult:
        result = FormulaResult()
        if not self.config.enabled:
            result.stats = {"enabled": False, "regions": 0, "polylines": 0}
            return result
        clusters = self._cluster(spans, drawings)
        if not clusters:
            result.stats = {
                "enabled": True,
                "regions": 0,
                "polylines": 0,
                "consumed_spans": 0,
                "consumed_drawings": 0,
            }
            return result

        by_index = {span.index: span for span in spans}
        drawings_by_index = {path.index: path for path in drawings}
        glyph_boxes = self._glyph_boxes(spans)
        # Single-pass rasterisation: pages with two or more formula regions are
        # rendered once over the union of their clip boxes and every region then
        # slices its own sub-array (O(1) NumPy view) instead of rasterising the
        # page N times.  Falls back to per-region pixmaps on any failure.
        page_image, page_image_bbox = (None, None)
        if len(clusters) >= 2:
            page_image, page_image_bbox = self._render_union_page_image(page, clusters)
        for region_number, cluster in enumerate(clusters):
            clip_box = cluster.get("clip", cluster["bbox"])
            region = FormulaRegion(
                bbox_mm=clip_box,
                span_indices=sorted(cluster["indices"]),
                text=" ".join(by_index[index].text for index in sorted(cluster["indices"])),
            )
            region.drawing_indices = sorted(cluster.get("drawings", set()))
            # Consume every dark vector path that lies inside the formula box:
            # otherwise the fraction bar / brackets would be drawn twice.
            pad = self.config.consume_vector_pad_mm
            expanded = bbox_expand(clip_box, pad)
            for path in drawings:
                if path.has_stroke and path.stroke_luma is not None and path.stroke_luma > 0.6:
                    continue
                if path.index in result.consumed_drawing_indices:
                    continue
                intersection = bbox_intersection(expanded, path.rect_mm)
                if intersection is None:
                    continue
                path_area = max(1e-9, (path.rect_mm[2] - path.rect_mm[0]) * (path.rect_mm[3] - path.rect_mm[1]))
                inter_area = (intersection[2] - intersection[0]) * (intersection[3] - intersection[1])
                if inter_area / path_area >= 0.55 or (
                    path.rect_mm[0] >= expanded[0]
                    and path.rect_mm[1] >= expanded[1]
                    and path.rect_mm[2] <= expanded[2]
                    and path.rect_mm[3] <= expanded[3]
                ):
                    region.drawing_indices.append(path.index)
                    result.consumed_drawing_indices.add(path.index)
            region.drawing_indices = sorted(set(region.drawing_indices))

            # Defence in depth: the region raster must not re-trace text that
            # stays on the handwriting path.  Every non-consumed span touching
            # the clip box is whited out (see ``_render_region``).
            region_span_set = set(region.span_indices)
            excluded_bboxes = [
                span.bbox_mm
                for span in spans
                if span.index not in region_span_set
                and bbox_intersection(clip_box, span.bbox_mm) is not None
            ]
            included_bboxes = [
                glyph_boxes.get(index, by_index[index].bbox_mm)
                for index in region.span_indices
                if index in by_index
            ] + [
                drawings_by_index[index].rect_mm
                for index in region.drawing_indices
                if index in drawings_by_index
            ]

            polylines = self._render_region(
                page,
                clip_box,
                region_number,
                excluded_bboxes=excluded_bboxes,
                included_bboxes=included_bboxes,
                page_image=page_image,
                page_image_bbox=page_image_bbox,
            )
            # Report a tight box around the actual rendered ink: it never
            # covers neighbouring prose and it ignores the inflated font-metric
            # boxes that TeX symbol fonts report.
            ink_box = bbox_of_points(
                point for polyline in polylines for point in polyline.points
            )
            if ink_box is not None:
                region.bbox_mm = ink_box
            region.polylines = len(polylines)
            result.polylines.extend(polylines)
            result.regions.append(region)
            result.consumed_span_indices.update(region.span_indices)

        result.stats = {
            "enabled": True,
            "regions": len(result.regions),
            "polylines": len(result.polylines),
            "consumed_spans": len(result.consumed_span_indices),
            "consumed_drawings": len(result.consumed_drawing_indices),
            "render_dpi": self.config.render_dpi,
            "offloaded_inline": len(self.last_offloaded),
            "page_render_passes": 1 if page_image is not None else len(result.regions),
            "regions_detail": [
                {
                    "bbox_mm": [round(value, 3) for value in region.bbox_mm],
                    "spans": len(region.span_indices),
                    "drawings": len(region.drawing_indices),
                    "polylines": region.polylines,
                    "text": region.text[:120],
                }
                for region in result.regions
            ],
        }
        return result

    def _render_union_page_image(
        self,
        page: Any,
        clusters: Sequence[Dict[str, Any]],
    ) -> Tuple[Optional[np.ndarray], Optional[BBox]]:
        """Rasterise the union of all formula clips once at ``render_dpi``.

        Returns ``(grayscale_image, bbox_mm)`` where ``bbox_mm`` is the exact
        device-space extent covered by the pixmap (MuPDF rounds the clip edges
        outward), or ``(None, None)`` when the render is not possible / would be
        too large and the caller must use per-region pixmaps.
        """
        try:
            import fitz
        except Exception:  # pragma: no cover
            return None, None
        dpi = int(self.config.render_dpi)
        if dpi <= 0:
            return None, None
        try:
            page_rect = page.rect
        except Exception:
            return None, None
        union = None
        for cluster in clusters:
            clip_box = cluster.get("clip", cluster["bbox"])
            try:
                rect = fitz.Rect(
                    float(clip_box[0]) / PT_TO_MM,
                    float(clip_box[1]) / PT_TO_MM,
                    float(clip_box[2]) / PT_TO_MM,
                    float(clip_box[3]) / PT_TO_MM,
                ) & page_rect
            except Exception:
                return None, None
            if rect.is_empty:
                continue
            union = rect if union is None else (union | rect)
        if union is None or union.is_empty:
            return None, None
        zoom = dpi / 72.0
        estimated_pixels = (union.width * zoom + 1.0) * (union.height * zoom + 1.0)
        if estimated_pixels > _MAX_UNION_PIXELS:
            # Safety valve: never allocate a huge page bitmap.
            return None, None
        try:
            pixmap = page.get_pixmap(
                clip=union,
                dpi=dpi,
                colorspace=fitz.csGRAY,
                alpha=False,
            )
            samples = np.frombuffer(pixmap.samples, dtype=np.uint8)
            image = samples.reshape(pixmap.height, pixmap.width).copy()
        except Exception:
            return None, None
        if image.size == 0 or pixmap.width <= 0 or pixmap.height <= 0:
            return None, None
        origin_x = float(pixmap.x) / zoom * PT_TO_MM
        origin_y = float(pixmap.y) / zoom * PT_TO_MM
        return image, (
            origin_x,
            origin_y,
            origin_x + pixmap.width / zoom * PT_TO_MM,
            origin_y + pixmap.height / zoom * PT_TO_MM,
        )

    def _render_region(
        self,
        page: Any,
        bbox: BBox,
        region_number: int,
        excluded_bboxes: Optional[Sequence[BBox]] = None,
        included_bboxes: Optional[Sequence[BBox]] = None,
        page_image: Optional[np.ndarray] = None,
        page_image_bbox: Optional[BBox] = None,
    ) -> List[Polyline]:
        try:
            import fitz
        except Exception:  # pragma: no cover
            return []
        x0, y0, x1, y1 = (float(value) for value in bbox)
        if x1 - x0 <= 0.2 or y1 - y0 <= 0.2:
            return []

        if (
            page_image is not None
            and page_image_bbox is not None
            and getattr(page_image, "size", 0)
        ):
            # Slice the already-rendered page bitmap: O(1) view, no MuPDF call.
            image, image_bbox, origin_x, origin_y, pitch_x, pitch_y = (
                self._slice_page_image(page_image, page_image_bbox, (x0, y0, x1, y1))
            )
            if image is None:
                return []
        else:
            clip = fitz.Rect(
                x0 / PT_TO_MM,
                y0 / PT_TO_MM,
                x1 / PT_TO_MM,
                y1 / PT_TO_MM,
            )
            dpi = int(self.config.render_dpi)
            try:
                pixmap = page.get_pixmap(
                    clip=clip,
                    dpi=dpi,
                    colorspace=fitz.csGRAY,
                    alpha=False,
                )
                samples = np.frombuffer(pixmap.samples, dtype=np.uint8)
                image = samples.reshape(pixmap.height, pixmap.width).copy()
            except Exception:
                return []
            if image.size == 0 or pixmap.width <= 0 or pixmap.height <= 0:
                return []
            # Map pixels through device space: MuPDF rounds the clip outward, so
            # the pixmap origin is not exactly ``clip.x0``.  Using the device
            # origin keeps pixel->world identical between the single-pass and
            # the per-region render.
            zoom = dpi / 72.0
            pitch_x = pitch_y = PT_TO_MM / zoom
            origin_x = float(pixmap.x) * pitch_x
            origin_y = float(pixmap.y) * pitch_y
            image_bbox = (
                origin_x,
                origin_y,
                origin_x + pixmap.width * pitch_x,
                origin_y + pixmap.height * pitch_y,
            )

        if image.size == 0:
            return []

        if excluded_bboxes:
            image = self._mask_excluded_pixels(
                image,
                image_bbox,
                excluded_bboxes,
                included_bboxes or (),
            )

        def to_world(px: float, py: float) -> Point:
            return (
                origin_x + (px + 0.5) * pitch_x,
                origin_y + (py + 0.5) * pitch_y,
            )

        strokes = skeletonize_and_trace(
            image,
            to_world,
            dark_threshold=self.config.binary_threshold,
            min_component_px=2,
            min_length_mm=self.config.min_polyline_length_mm,
            simplify_tolerance_mm=self.config.simplify_tolerance_mm,
            close_gaps=bool(getattr(self.config, "close_hairline_gaps", False)),
            prune_spur_px=int(getattr(self.config, "prune_spur_px", 0) or 0),
            smooth_iterations=int(getattr(self.config, "smooth_iterations", 0) or 0),
            chain_junctions=bool(getattr(self.config, "chain_junctions", False)),
            chain_max_gap_mm=float(getattr(self.config, "chain_max_gap_mm", 0.35)),
            chain_max_turn_deg=float(getattr(self.config, "chain_max_turn_deg", 70.0)),
            chain_absorb_short_mm=float(getattr(self.config, "chain_absorb_short_mm", 0.0) or 0.0),
        )
        return [
            Polyline(
                points=stroke,
                layer="formula",
                meta={"source": "formula_skeleton", "region": region_number},
            )
            for stroke in strokes
        ]

    @staticmethod
    def _slice_page_image(
        page_image: np.ndarray,
        page_image_bbox: BBox,
        bbox: BBox,
    ) -> Tuple[
        Optional[np.ndarray],
        Optional[BBox],
        float,
        float,
        float,
        float,
    ]:
        """Cut ``bbox`` out of a pre-rendered page bitmap.

        Returns ``(image, image_bbox, origin_x, origin_y, pitch_x, pitch_y)``.
        ``origin_x/origin_y`` are the world-mm coordinates of the top-left pixel
        *centre offset* (i.e. ``to_world(0, 0) - half a pixel``), so the sub-slice
        origin and the pixel pitch reproduce the parent render exactly.
        """
        if page_image is None or page_image.ndim < 2:
            return None, None, 0.0, 0.0, 0.0, 0.0
        image_h, image_w = page_image.shape[0], page_image.shape[1]
        if image_h <= 0 or image_w <= 0:
            return None, None, 0.0, 0.0, 0.0, 0.0
        ux0, uy0, ux1, uy1 = (float(value) for value in page_image_bbox)
        if ux1 <= ux0 or uy1 <= uy0:
            return None, None, 0.0, 0.0, 0.0, 0.0
        pitch_x = (ux1 - ux0) / image_w
        pitch_y = (uy1 - uy0) / image_h
        x0, y0, x1, y1 = (float(value) for value in bbox)
        col0 = max(0, min(image_w, int(math.floor((x0 - ux0) / pitch_x))))
        col1 = max(0, min(image_w, int(math.ceil((x1 - ux0) / pitch_x))))
        row0 = max(0, min(image_h, int(math.floor((y0 - uy0) / pitch_y))))
        row1 = max(0, min(image_h, int(math.ceil((y1 - uy0) / pitch_y))))
        if col1 - col0 <= 0 or row1 - row0 <= 0:
            return None, None, 0.0, 0.0, 0.0, 0.0
        sub = np.ascontiguousarray(page_image[row0:row1, col0:col1])
        origin_x = ux0 + col0 * pitch_x
        origin_y = uy0 + row0 * pitch_y
        sub_bbox = (
            origin_x,
            origin_y,
            ux0 + col1 * pitch_x,
            uy0 + row1 * pitch_y,
        )
        return sub, sub_bbox, origin_x, origin_y, pitch_x, pitch_y

    @staticmethod
    def _mask_excluded_pixels(
        image: np.ndarray,
        bbox: BBox,
        excluded_bboxes: Sequence[BBox],
        included_bboxes: Sequence[BBox],
        fringe_mm: float = 0.15,
    ) -> np.ndarray:
        """White out pixels belonging to spans kept on the handwriting path.

        ``excluded_bboxes`` are expanded by ``fringe_mm`` so anti-aliased glyph
        edges disappear too; ``included_bboxes`` (the consumed spans and the
        attached drawings) are then carved back out, so a formula glyph that
        overlaps a neighbouring span's metric box is never erased.
        """
        height, width = image.shape
        x0, y0, x1, y1 = bbox
        width_mm = max(1e-9, x1 - x0)
        height_mm = max(1e-9, y1 - y0)
        cols = x0 + (np.arange(width, dtype=np.float64) + 0.5) / width * width_mm
        rows = y0 + (np.arange(height, dtype=np.float64) + 0.5) / height * height_mm
        col_mask = cols[None, :]
        row_mask = rows[:, None]

        mask = np.zeros((height, width), dtype=bool)
        for raw in excluded_bboxes:
            bx0, by0, bx1, by1 = _as_bbox(raw)
            hit = (
                (col_mask >= bx0 - fringe_mm)
                & (col_mask <= bx1 + fringe_mm)
                & (row_mask >= by0 - fringe_mm)
                & (row_mask <= by1 + fringe_mm)
            )
            mask |= hit
        if not mask.any():
            return image
        for raw in included_bboxes:
            bx0, by0, bx1, by1 = _as_bbox(raw)
            keep = (
                (col_mask >= bx0)
                & (col_mask <= bx1)
                & (row_mask >= by0)
                & (row_mask <= by1)
            )
            mask &= ~keep
        if not mask.any():
            return image
        masked = image.copy()
        masked[mask] = 255
        return masked
