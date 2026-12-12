"""Core data models and YAML configuration loaders for the hybrid PDF plotter.

All geometry handled by the pipeline lives in *page millimetre space*:
origin at the top-left corner of the page, +X to the right, +Y downwards.
:class:`MachineProfile` is the single source of truth for the page -> machine
transform; the G-code generator, previewer, sender and Web API all call the
same :meth:`MachineProfile.page_to_machine` / :meth:`machine_to_page` pair.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

import yaml

PROJECT_ROOT: Path = Path(__file__).resolve().parents[1]
CONFIG_DIR: Path = PROJECT_ROOT / "config"

Point = Tuple[float, float]
BBox = Tuple[float, float, float, float]

# Supported page-origin corners.  ``top_left`` is the historical default.
PAGE_ORIGINS: Tuple[str, ...] = (
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_right",
)

# Origin reference rectangle: ``page`` uses the physical sheet corners,
# ``ink_bounds`` uses the tight bounding box of real pen-down ink strokes.
ORIGIN_REFERENCES: Tuple[str, ...] = (
    "page",
    "ink_bounds",
)


def normalize_page_origin(value: Any) -> str:
    """Return one of :data:`PAGE_ORIGINS`, tolerant of case / dashes."""

    origin = str(value or "top_left").strip().lower().replace("-", "_")
    if origin not in PAGE_ORIGINS:
        raise ValueError(
            f"page_origin 必须是 {' / '.join(PAGE_ORIGINS)} 之一，收到 {value!r}"
        )
    return origin


def normalize_origin_reference(value: Any) -> str:
    """Return ``'page'`` or ``'ink_bounds'``, tolerant of aliases."""

    raw = str(value or "page").strip().lower().replace("-", "_")
    aliases = {
        "page": "page",
        "sheet": "page",
        "paper": "page",
        "ink": "ink_bounds",
        "text": "ink_bounds",
        "content": "ink_bounds",
        "ink_bounds": "ink_bounds",
        "text_bounds": "ink_bounds",
    }
    if raw not in aliases:
        raise ValueError(
            f"origin_reference 必须是 {' / '.join(ORIGIN_REFERENCES)} 之一，收到 {value!r}"
        )
    return aliases[raw]


# ---------------------------------------------------------------------------
# Geometry primitives
# ---------------------------------------------------------------------------
def bbox_of_points(points: Iterable[Point]) -> Optional[BBox]:
    """Return ``(x0, y0, x1, y1)`` for an iterator of points."""
    xs: List[float] = []
    ys: List[float] = []
    for x, y in points:
        xs.append(float(x))
        ys.append(float(y))
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def bbox_union(a: Optional[BBox], b: Optional[BBox]) -> Optional[BBox]:
    if a is None:
        return b
    if b is None:
        return a
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def bbox_intersection(a: BBox, b: BBox) -> Optional[BBox]:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    if x1 < x0 or y1 < y0:
        return None
    return (x0, y0, x1, y1)


def bbox_area(box: Optional[BBox]) -> float:
    if box is None:
        return 0.0
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def bbox_contains(box: BBox, point: Point, tolerance: float = 0.0) -> bool:
    x, y = point
    return (
        box[0] - tolerance <= x <= box[2] + tolerance
        and box[1] - tolerance <= y <= box[3] + tolerance
    )


def bbox_expand(box: BBox, pad: float) -> BBox:
    return (box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad)


def bbox_to_dict(box: Optional[BBox]) -> Dict[str, float]:
    """Serialise a page-space bounding box, including its physical size."""

    if box is None:
        return {
            "min_x": 0.0,
            "min_y": 0.0,
            "max_x": 0.0,
            "max_y": 0.0,
            "width_mm": 0.0,
            "height_mm": 0.0,
        }
    min_x, min_y, max_x, max_y = (float(value) for value in box)
    return {
        "min_x": round(min_x, 4),
        "min_y": round(min_y, 4),
        "max_x": round(max_x, 4),
        "max_y": round(max_y, 4),
        "width_mm": round(max(0.0, max_x - min_x), 4),
        "height_mm": round(max(0.0, max_y - min_y), 4),
    }


def bbox_is_valid(box: Optional[Dict[str, Any]]) -> bool:
    """True when a mapping carries a usable ``min_x..max_y`` rectangle."""

    if not isinstance(box, dict):
        return False
    try:
        min_x = float(box["min_x"])
        min_y = float(box["min_y"])
        max_x = float(box["max_x"])
        max_y = float(box["max_y"])
    except (KeyError, TypeError, ValueError):
        return False
    return max_x >= min_x and max_y >= min_y


def bbox_distance(a: BBox, b: BBox) -> float:
    """Euclidean distance between two axis-aligned boxes (0 if they overlap)."""
    dx = max(0.0, max(a[0], b[0]) - min(a[2], b[2]))
    dy = max(0.0, max(a[1], b[1]) - min(a[3], b[3]))
    return math.hypot(dx, dy)


@dataclass
class Polyline:
    """An ordered list of points drawn with the pen down."""

    points: List[Point] = field(default_factory=list)
    closed: bool = False
    layer: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.points = [(float(x), float(y)) for x, y in self.points]

    # -- basic properties --------------------------------------------------
    @property
    def is_empty(self) -> bool:
        return len(self.points) < 2

    def segments(self) -> Iterator[Tuple[Point, Point]]:
        for index in range(len(self.points) - 1):
            yield self.points[index], self.points[index + 1]
        if self.closed and len(self.points) > 2 and self.points[0] != self.points[-1]:
            yield self.points[-1], self.points[0]

    @property
    def length(self) -> float:
        total = 0.0
        for (x0, y0), (x1, y1) in self.segments():
            total += math.hypot(x1 - x0, y1 - y0)
        return total

    @property
    def segment_count(self) -> int:
        return max(0, len(self.points) - 1) + (
            1 if self.closed and len(self.points) > 2 and self.points[0] != self.points[-1] else 0
        )

    def bbox(self) -> Optional[BBox]:
        return bbox_of_points(self.points)

    def start(self) -> Point:
        return self.points[0]

    def end(self) -> Point:
        return self.points[-1]

    def reversed(self) -> "Polyline":
        return Polyline(
            points=list(reversed(self.points)),
            closed=self.closed,
            layer=self.layer,
            meta=dict(self.meta),
        )

    def copy(self) -> "Polyline":
        return Polyline(list(self.points), self.closed, self.layer, dict(self.meta))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "points": [[round(x, 4), round(y, 4)] for x, y in self.points],
            "closed": self.closed,
            "layer": self.layer,
            "meta": dict(self.meta),
        }


@dataclass
class LayerBundle:
    """The four semantic layers produced for one page."""

    vector: List[Polyline] = field(default_factory=list)
    text: List[Polyline] = field(default_factory=list)
    formula: List[Polyline] = field(default_factory=list)
    image: List[Polyline] = field(default_factory=list)

    LAYER_NAMES: Tuple[str, ...] = ("vector", "text", "formula", "image")

    def get(self, name: str) -> List[Polyline]:
        if name not in self.LAYER_NAMES:
            raise KeyError(f"unknown layer {name!r}")
        return getattr(self, name)

    def items(self) -> Iterator[Tuple[str, List[Polyline]]]:
        for name in self.LAYER_NAMES:
            yield name, getattr(self, name)

    def all_polylines(self) -> List[Polyline]:
        result: List[Polyline] = []
        for _, polylines in self.items():
            result.extend(polylines)
        return result

    def counts(self) -> Dict[str, int]:
        return {name: len(getattr(self, name)) for name in self.LAYER_NAMES}

    def is_empty(self) -> bool:
        return not any(getattr(self, name) for name in self.LAYER_NAMES)

    # -- lossless disk round-trip (used by the live axis re-mapping API) ----
    def to_layers_dict(self) -> Dict[str, List[Dict[str, Any]]]:
        """Serialise every page-space polyline, preserving drawing order."""

        return {
            name: [
                {
                    "points": [[round(float(x), 4), round(float(y), 4)] for x, y in poly.points],
                    "closed": bool(poly.closed),
                }
                for poly in group
                if len(poly.points) >= 2
            ]
            for name, group in self.items()
        }

    @classmethod
    def from_layers_dict(cls, data: Any) -> "LayerBundle":
        """Rebuild a :class:`LayerBundle` from :meth:`to_layers_dict` output."""

        payload = data.get("layers") if isinstance(data, dict) and isinstance(data.get("layers"), dict) else data
        if not isinstance(payload, dict):
            raise ValueError("layer payload must be a mapping of layer name -> polylines")
        built: Dict[str, List[Polyline]] = {}
        for name in cls.LAYER_NAMES:
            entries = payload.get(name) or []
            polylines: List[Polyline] = []
            for entry in entries:
                if isinstance(entry, dict):
                    raw_points = entry.get("points") or []
                    closed = bool(entry.get("closed"))
                else:
                    raw_points = entry or []
                    closed = False
                points: List[Point] = []
                for point in raw_points:
                    try:
                        px, py = point
                        points.append((float(px), float(py)))
                    except (TypeError, ValueError):
                        continue
                if len(points) >= 2:
                    polylines.append(Polyline(points=points, closed=closed, layer=name))
            built[name] = polylines
        return cls(**built)


def save_layers_json(
    layers: LayerBundle,
    path: str | Path,
    *,
    extra: Optional[Dict[str, Any]] = None,
) -> Path:
    """Persist page-space polylines as a tiny JSON file next to the SVG/G-code.

    Re-mapping the machine axes only needs these coordinates; the original PDF,
    fonts, formula raster and embedded images are never parsed again.
    """

    import json

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: Dict[str, Any] = {
        "version": 1,
        "layers": layers.to_layers_dict(),
    }
    if extra:
        payload.update(extra)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return target


def load_layers_json(path: str | Path) -> LayerBundle:
    """Load a ``*_layers.json`` file written by :func:`save_layers_json`."""

    import json

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return LayerBundle.from_layers_dict(data)


@dataclass
class PageConversionResult:
    """Everything the pipeline produced for a single PDF page."""

    page_number: int
    source_pdf: str
    width_mm: float
    height_mm: float
    layers: LayerBundle
    stats: Dict[str, Any]
    svg_path: Optional[Path] = None
    gcode_path: Optional[Path] = None
    stats_path: Optional[Path] = None
    # Lossless page-space polylines for instant re-mapping without re-parsing
    # the PDF / formula / image pipeline.
    layers_path: Optional[Path] = None
    warnings: List[str] = field(default_factory=list)
    missing_chars: List[str] = field(default_factory=list)
    used_fonts: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "page": self.page_number,
            "source_pdf": self.source_pdf,
            "width_mm": self.width_mm,
            "height_mm": self.height_mm,
            "layers": self.layers.counts(),
            "warnings": list(self.warnings),
            "missing_chars": list(self.missing_chars),
            "used_fonts": list(self.used_fonts),
            "svg_path": str(self.svg_path) if self.svg_path else None,
            "gcode_path": str(self.gcode_path) if self.gcode_path else None,
            "stats_path": str(self.stats_path) if self.stats_path else None,
            "layers_path": str(self.layers_path) if self.layers_path else None,
            "stats": dict(self.stats),
        }


# ---------------------------------------------------------------------------
# Configuration helper
# ---------------------------------------------------------------------------
def _build_dataclass(cls: Any, data: Optional[Dict[str, Any]]) -> Any:
    """Instantiate a dataclass from a dict, ignoring unknown keys."""
    if not isinstance(data, dict):
        return cls()
    kwargs: Dict[str, Any] = {}
    type_hints = _resolve_hints(cls)
    for item in fields(cls):
        if item.name not in data:
            continue
        value = data[item.name]
        target = type_hints.get(item.name, item.type)
        if is_dataclass(target) and isinstance(value, dict):
            value = _build_dataclass(target, value)
        kwargs[item.name] = value
    return cls(**kwargs)


def _resolve_hints(cls: Any) -> Dict[str, Any]:
    try:
        from typing import get_type_hints

        return get_type_hints(cls)
    except Exception:  # pragma: no cover - defensive fallback
        return {}


def _read_yaml(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"config file not found: {path}")
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"config root must be a mapping: {path}")
    return data


def resolve_project_path(path: str | Path) -> Path:
    """Resolve a possibly-relative path against the project root."""
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        return candidate
    return (PROJECT_ROOT / candidate).resolve()


# ---------------------------------------------------------------------------
# Machine profile
# ---------------------------------------------------------------------------
@dataclass
class MachineProfile:
    """GRBL + Z-axis stepper pen-plotter description."""

    name: str = "GRBL-ZStep-A4"
    description: str = ""
    bed_width_mm: float = 210.0
    bed_height_mm: float = 297.0
    safe_margin_mm: float = 0.0
    z_up: float = 0.0
    z_down: float = 2.0
    z_speed: float = 5000.0
    feed_rate: float = 3000.0
    rapid_rate: float = 6000.0
    dwell_down_sec: float = 0.06
    dwell_up_sec: float = 0.02
    page_origin: str = "top_left"
    origin_reference: str = "page"
    origin_box: Optional[BBox] = None
    flip_x: bool = False
    flip_y: bool = False
    # Swap the machine X / Y axes after the flips.  The effective soft-limit
    # envelope is swapped as well (X travel = bed_height_mm, Y = bed_width_mm).
    swap_xy: bool = False
    offset_x_mm: float = 0.0
    offset_y_mm: float = 0.0
    content_scale: float = 1.0
    strict_limits: bool = False
    decimal_places: int = 3
    include_dwell: bool = True
    include_header_comments: bool = True
    park_at_origin: bool = True

    # -- construction ------------------------------------------------------
    def __post_init__(self) -> None:
        self.page_origin = normalize_page_origin(self.page_origin)
        self.origin_reference = normalize_origin_reference(self.origin_reference)
        if self.origin_box is not None:
            bx = tuple(float(v) for v in self.origin_box)
            if len(bx) != 4:
                raise ValueError("origin_box 必须包含 4 个数值 (min_x, min_y, max_x, max_y)")
            self.origin_box = (bx[0], bx[1], bx[2], bx[3])
        self.content_scale = float(self.content_scale)
        if not math.isfinite(self.content_scale) or self.content_scale <= 0.0:
            raise ValueError(f"content_scale 必须是有限正数，收到 {self.content_scale!r}")

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MachineProfile":
        data = data or {}
        travel = data.get("travel", {}) or {}
        z_axis = data.get("z_axis", {}) or {}
        motion = data.get("motion", {}) or {}
        coordinate = data.get("coordinate", {}) or {}
        limits = data.get("limits", {}) or {}
        gcode = data.get("gcode", {}) or {}
        return cls(
            name=str(data.get("name", cls.name)),
            description=str(data.get("description", "")),
            bed_width_mm=float(travel.get("bed_width_mm", 210.0)),
            bed_height_mm=float(travel.get("bed_height_mm", 297.0)),
            safe_margin_mm=float(travel.get("safe_margin_mm", 0.0)),
            z_up=float(z_axis.get("z_up", 0.0)),
            z_down=float(z_axis.get("z_down", 2.0)),
            z_speed=float(z_axis.get("z_speed", 5000.0)),
            feed_rate=float(motion.get("feed_rate", 3000.0)),
            rapid_rate=float(motion.get("rapid_rate", 6000.0)),
            dwell_down_sec=float(motion.get("dwell_down_sec", 0.06)),
            dwell_up_sec=float(motion.get("dwell_up_sec", 0.02)),
            page_origin=normalize_page_origin(coordinate.get("page_origin", "top_left")),
            origin_reference=normalize_origin_reference(
                coordinate.get("origin_reference", "page")
            ),
            flip_x=bool(coordinate.get("flip_x", False)),
            flip_y=bool(coordinate.get("flip_y", False)),
            swap_xy=bool(coordinate.get("swap_xy", False)),
            offset_x_mm=float(coordinate.get("offset_x_mm", 0.0)),
            offset_y_mm=float(coordinate.get("offset_y_mm", 0.0)),
            content_scale=float(coordinate.get("content_scale", 1.0)),
            strict_limits=bool(limits.get("strict", False)),
            decimal_places=int(gcode.get("decimal_places", 3)),
            include_dwell=bool(gcode.get("include_dwell", True)),
            include_header_comments=bool(gcode.get("include_header_comments", True)),
            park_at_origin=bool(gcode.get("park_at_origin", True)),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> "MachineProfile":
        config_path = Path(path) if path else CONFIG_DIR / "machine_profile.yaml"
        return cls.from_dict(_read_yaml(config_path))

    def with_origin_box(self, box: Optional[BBox]) -> "MachineProfile":
        """Return a shallow copy bound to a specific page-space reference box."""

        data = {item.name: getattr(self, item.name) for item in fields(self)}
        data["origin_box"] = (
            (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
            if box is not None
            else None
        )
        return MachineProfile(**data)

    # -- geometry ----------------------------------------------------------
    def origin_offsets(self) -> Point:
        """Page-space ``(ox, oy)`` of the machine ``(0, 0)`` corner.

        When ``origin_reference == 'ink_bounds'`` and ``origin_box`` is set,
        ``(ox, oy)`` is the selected corner of the tight ink rectangle instead
        of the physical sheet edge.  Flips and the axis swap never move that
        corner -- they only change the motor direction signs.
        """

        origin = normalize_page_origin(self.page_origin)
        if self.origin_reference == "ink_bounds" and self.origin_box is not None:
            bx0, by0, bx1, by1 = self.origin_box
            ox = bx1 if origin in {"top_right", "bottom_right"} else bx0
            oy = by1 if origin in {"bottom_left", "bottom_right"} else by0
            return (float(ox), float(oy))
        ox = (
            self.bed_width_mm
            if origin in {"top_right", "bottom_right"}
            else 0.0
        )
        oy = (
            self.bed_height_mm
            if origin in {"bottom_left", "bottom_right"}
            else 0.0
        )
        return (float(ox), float(oy))

    def map_point(self, x: float, y: float) -> Point:
        """Map a page-mm point onto machine coordinates (CNC / plotter model).

        The one and only forward transform::

            ox = bed_width  if origin is a right corner  else 0
            oy = bed_height if origin is a bottom corner else 0
            rx = (x + offset_x) - ox
            ry = (y + offset_y) - oy
            mx = -rx if flip_x else rx
            my = -ry if flip_y else ry
            if swap_xy: mx, my = my, mx

        ``page_origin`` therefore only translates the work-zero corner;
        ``flip_x`` / ``flip_y`` only invert the motor direction; ``swap_xy``
        exchanges the final machine axes.  The result may legitimately be
        negative: with ``top_left`` + ``flip_x=True`` the whole sheet maps to
        ``mx in [-210, 0]``, which is perfectly valid after ``G92 X0 Y0``.
        """

        ox, oy = self.origin_offsets()
        rx = (float(x) + float(self.offset_x_mm)) - ox
        ry = (float(y) + float(self.offset_y_mm)) - oy
        mx = -rx if self.flip_x else rx
        my = -ry if self.flip_y else ry
        if self.swap_xy:
            mx, my = my, mx
        return (mx, my)

    # ``page_to_machine`` is the descriptive public alias used by docs/tests.
    def page_to_machine(self, x: float, y: float) -> Point:
        return self.map_point(x, y)

    def map_delta_to_machine(self, dx: float, dy: float) -> Point:
        """Map a *relative* jog delta through the same transform as the G-code.

        The absolute transform contains origin translations (and possibly
        flips / the axis swap), so a naive ``+dx`` would point the wrong way.
        Taking the difference of two mapped page points keeps jogging, G-code
        writing and border tracing exactly in sync::

            x0, y0 = page_to_machine(0, 0)
            x1, y1 = page_to_machine(dx, dy)
            return (x1 - x0, y1 - y0)

        Because the origin translation cancels, the result depends **only** on
        ``flip_x`` / ``flip_y`` / ``swap_xy`` -- switching ``page_origin`` can
        never reverse the jog pad.
        """

        x0, y0 = self.page_to_machine(0.0, 0.0)
        x1, y1 = self.page_to_machine(float(dx), float(dy))
        return (x1 - x0, y1 - y0)

    def machine_to_page(self, mx: float, my: float) -> Point:
        """Strict inverse of :meth:`map_point` back to physical page mm."""

        x = float(mx)
        y = float(my)
        if self.swap_xy:
            x, y = y, x
        rx = -x if self.flip_x else x
        ry = -y if self.flip_y else y
        ox, oy = self.origin_offsets()
        return (
            rx + ox - float(self.offset_x_mm),
            ry + oy - float(self.offset_y_mm),
        )

    @property
    def axis_status(self) -> str:
        """Human readable axis state, including the page-origin corner.

        Example: ``ORIGIN=TOP_RIGHT | FLIP: X=OFF Y=OFF | SWAP=OFF``.
        """

        origin = normalize_page_origin(self.page_origin).upper()
        ref = normalize_origin_reference(self.origin_reference)
        origin_tag = f"INK:{origin}" if ref == "ink_bounds" else origin
        return (
            f"ORIGIN={origin_tag} | "
            f"FLIP: X={'ON' if self.flip_x else 'OFF'} "
            f"Y={'ON' if self.flip_y else 'OFF'} | "
            f"SWAP={'ON' if self.swap_xy else 'OFF'}"
        )

    def soft_limits(self) -> Tuple[float, float, float, float]:
        """Exact machine-space envelope of the usable page rectangle.

        The paper rectangle ``(m,m) .. (W-m,H-m)`` is mapped through the *real*
        forward transform, then its axis-aligned bounding box is returned.  The
        result can legitimately contain negative coordinates (relative GRBL
        work coordinates after ``G92``); it is never clipped to ``>= 0``.
        """

        margin = max(0.0, self.safe_margin_mm)
        corners = (
            (margin, margin),
            (self.bed_width_mm - margin, margin),
            (self.bed_width_mm - margin, self.bed_height_mm - margin),
            (margin, self.bed_height_mm - margin),
        )
        mapped = [self.page_to_machine(x, y) for x, y in corners]
        xs = [point[0] for point in mapped]
        ys = [point[1] for point in mapped]
        return (min(xs), min(ys), max(xs), max(ys))

    def limits(self) -> Tuple[float, float, float, float]:
        """Backwards-compatible alias for :meth:`soft_limits`."""

        return self.soft_limits()

    def is_inside(self, mx: float, my: float, epsilon: float = 1e-6) -> bool:
        """Return whether a **machine** point lies on the usable paper area.

        Machine coordinates are not required to be positive: they are converted
        back to page millimetres with :meth:`machine_to_page` first, then
        checked against the paper rectangle
        ``margin <= px <= bed_width - margin`` /
        ``margin <= py <= bed_height - margin``.
        """

        margin = max(0.0, self.safe_margin_mm)
        px, py = self.machine_to_page(mx, my)
        return (
            margin - epsilon <= px <= self.bed_width_mm - margin + epsilon
            and margin - epsilon <= py <= self.bed_height_mm - margin + epsilon
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "bed_width_mm": self.bed_width_mm,
            "bed_height_mm": self.bed_height_mm,
            "safe_margin_mm": self.safe_margin_mm,
            "z_up": self.z_up,
            "z_down": self.z_down,
            "z_speed": self.z_speed,
            "feed_rate": self.feed_rate,
            "rapid_rate": self.rapid_rate,
            "dwell_down_sec": self.dwell_down_sec,
            "dwell_up_sec": self.dwell_up_sec,
            "flip_x": self.flip_x,
            "flip_y": self.flip_y,
            "swap_xy": self.swap_xy,
            "page_origin": self.page_origin,
            "origin_reference": self.origin_reference,
            "origin_box": (
                [round(float(v), 4) for v in self.origin_box]
                if self.origin_box is not None
                else None
            ),
            "offset_x_mm": self.offset_x_mm,
            "offset_y_mm": self.offset_y_mm,
            "content_scale": round(float(self.content_scale), 4),
            "strict_limits": self.strict_limits,
        }


# ---------------------------------------------------------------------------
# Pipeline configuration
# ---------------------------------------------------------------------------
@dataclass
class FontConfig:
    primary_font: str = "fonts_tfont/如果梦万国库_kvenjoy_如果梦.tfont"
    fallback_font: str = "fonts_fallback/default_symbols.tfont"
    system_font: str = "C:/Windows/Fonts/msyh.ttc"
    enable_system_fallback: bool = True
    raster_fallback_em_px: int = 96
    missing_chars_report_limit: int = 200

    @property
    def primary_path(self) -> Path:
        return resolve_project_path(self.primary_font)

    @property
    def fallback_path(self) -> Path:
        return resolve_project_path(self.fallback_font)


@dataclass
class NoiseFilterConfig:
    remove_dashed_boxes: bool = True
    remove_header_footer: bool = True
    header_footer_margin_mm: float = 18.0
    light_fill_luma_threshold: float = 0.78
    light_stroke_luma_threshold: float = 0.80
    text_luma_threshold: float = 0.75
    remove_placeholders: bool = False
    placeholder_patterns: List[str] = field(
        default_factory=lambda: [r"^\[\s*此处填写.*\]$", r"^\[\s*请填写.*\]$"]
    )
    dashed_min_segment_count: int = 8
    dashed_max_segment_length_mm: float = 3.0
    min_polyline_length_mm: float = 0.3


@dataclass
class VectorConfig:
    curve_flatness_mm: float = 0.1
    hatch_fills: bool = True
    hatch_spacing_mm: float = 0.35
    max_hatch_area_mm2: float = 60.0
    min_hatch_area_mm2: float = 0.15
    max_hatch_lines: int = 400
    merge_collinear_segments: bool = True


@dataclass
class ImageConfig:
    lineart_dark_threshold: float = 0.62
    lineart_white_threshold: float = 0.92
    lineart_bimodal_ratio: float = 0.72
    lineart_max_colorfulness: float = 0.12
    photo_hatch_spacing_mm: float = 0.9
    photo_hatch_angles: List[float] = field(default_factory=lambda: [45.0, 135.0])
    photo_dark_threshold: float = 0.72
    photo_sample_step_mm: float = 0.5
    min_polyline_length_mm: float = 0.6
    max_image_polylines: int = 20000


@dataclass
class FormulaConfig:
    enabled: bool = True
    render_dpi: int = 220
    # When True, short single-line inline math clusters that sit on Chinese
    # prose lines are left to the handwriting (.tfont) path instead of being
    # re-traced from a page raster.  Structural formulas (fractions, radicals,
    # matrices, display equations) are never offloaded.
    offload_simple_inline: bool = True
    # 0.74 (was 0.68): a 0.68 cut shatters anti-aliased CMMI/CMR hairlines into
    # disconnected dots *before* skeletonisation, which is the main source of
    # fragmented strokes.  0.74 recovers the faint pixels without bloating the
    # thick strokes.
    binary_threshold: float = 0.74
    cluster_pad_mm: float = 2.0
    merge_gap_mm: float = 5.0
    same_line_merge_gap_mm: float = 30.0
    include_ascii_radius_mm: float = 10.0
    math_font_keywords: List[str] = field(
        default_factory=lambda: [
            "Cambria Math",
            "CMMI",
            "CMSY",
            "CMEX",
            "STIX",
            "Symbol",
            "Euclid",
            "MT Extra",
            "Latin Modern Math",
            "XITS",
            "Asana",
            "TeX",
        ]
    )
    math_symbols: str = "∫∬∭∑∏√∞≤≥≠≈∂∇⊕⊗∈∀∃∅"
    min_region_area_mm2: float = 3.0
    # 0.35 (was 0.5): keep genuine short marks -- decimal points, accents, the
    # bars of "-" / "=" -- while ``prune_spur_px`` removes the skeleton noise.
    min_polyline_length_mm: float = 0.35
    simplify_tolerance_mm: float = 0.05
    consume_vector_pad_mm: float = 1.0
    # -- stroke continuity (anti-fragmentation) -----------------------------
    # Thin Computer Modern hairlines break into disconnected dots before they
    # even reach the skeletoniser; one gentle 1-px reconnect pass closes them
    # without fusing neighbouring glyphs.
    close_hairline_gaps: bool = True
    # Dead-end barbs of at most this many pixels are serif / stroke-thickening
    # noise: they turn a smooth degree-2 curve into a degree-3 junction and cut
    # every letter into 3-6 fragments.
    prune_spur_px: int = 3
    # Laplacian passes that flatten the 45°/90° pixel-grid staircase.
    smooth_iterations: int = 1
    # Re-chain the tangent-continuous fragments that the junction split created,
    # so one letter stroke becomes one fluid pen movement.
    chain_junctions: bool = True
    chain_max_gap_mm: float = 0.35
    chain_max_turn_deg: float = 72.0
    # Fold the residue a junction cluster leaves behind into the stroke it already
    # touches: a stub up to this long is travelled out-and-back instead of costing
    # its own pen lift, so it adds no off-glyph ink (measured 0.00 % off-skeleton
    # travel on all three samples).  0 restores strict tangent-only chaining.
    chain_absorb_short_mm: float = 2.0


@dataclass
class HandwritingConfig:
    font_size_scale: float = 1.0
    char_spacing_em: float = 0.06
    cjk_char_spacing_em: float = 0.02
    # Global letter-spacing multiplier applied on top of the per-glyph advance.
    # 1.15 opens up small (9-11 pt) Chinese body text so adjacent characters do
    # not collide under a 0.45 mm gel-pen trace.  The engine retracts only the
    # *added* spacing when a line would exceed its original PDF span width.
    char_spacing_factor: float = 1.15
    # Hard lower bound for a CJK advance as a fraction of ``font_size_mm``.
    # The converted .gfont->.tfont advance can be as narrow as 0.59 em; 0.85
    # guarantees that a Han glyph never sits on top of its neighbour.
    cjk_min_advance_ratio: float = 0.85
    space_width_em: float = 0.35
    min_advance_em: float = 0.18
    jitter_strength: float = 0.35
    jitter_seed: int = 20240601
    fit_to_bbox: bool = True
    padding_mm: float = 0.35
    baseline_clamp: bool = True
    max_scale: float = 1.0
    line_spacing: float = 1.15
    # "原样直打（不换字体）"：True 时 PDF / DOCX 的文本 span 不再经 .tfont 手写
    # 字库重排，而是直接从原始页面的高分辨率栅格中按 span 裁切字形像素、
    # 骨架化单线化（类似公式的原位单线化路径）。公式 / 表格 / 图片等其余
    # 图层与噪声过滤逻辑完全不变。默认 False：行为与旧版本逐字节一致。
    direct_print: bool = False


@dataclass
class PathConfig:
    dedupe_tolerance_mm: float = 0.08
    linemerge_tolerance_mm: float = 0.15
    simplify_tolerance_mm: float = 0.05
    text_order: str = "reading"
    vector_order: str = "shortest"
    formula_order: str = "shortest"
    image_order: str = "shortest"
    svg_decimal_places: int = 3


@dataclass
class OutputConfig:
    export_svg: bool = True
    export_gcode: bool = True
    export_stats: bool = True
    # 0 = auto (min(4, cpu//2, page_count)), 1 = sequential, >= 2 = worker cap.
    # Only used for multi-page conversions; single-page output is unchanged.
    parallel_workers: int = 0


@dataclass
class PipelineConfig:
    fonts: FontConfig = field(default_factory=FontConfig)
    noise_filter: NoiseFilterConfig = field(default_factory=NoiseFilterConfig)
    vector: VectorConfig = field(default_factory=VectorConfig)
    images: ImageConfig = field(default_factory=ImageConfig)
    formula: FormulaConfig = field(default_factory=FormulaConfig)
    handwriting: HandwritingConfig = field(default_factory=HandwritingConfig)
    paths: PathConfig = field(default_factory=PathConfig)
    output: OutputConfig = field(default_factory=OutputConfig)

    # -- letter-spacing convenience accessors ------------------------------
    # The canonical values live in the ``handwriting`` block (that is where
    # the layout engine reads them); these proxies keep
    # ``config.char_spacing_factor`` / ``config.cjk_min_advance_ratio``
    # available on the top-level config object as well.
    @property
    def char_spacing_factor(self) -> float:
        return self.handwriting.char_spacing_factor

    @char_spacing_factor.setter
    def char_spacing_factor(self, value: float) -> None:
        self.handwriting.char_spacing_factor = float(value)

    @property
    def cjk_min_advance_ratio(self) -> float:
        return self.handwriting.cjk_min_advance_ratio

    @cjk_min_advance_ratio.setter
    def cjk_min_advance_ratio(self, value: float) -> None:
        self.handwriting.cjk_min_advance_ratio = float(value)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "PipelineConfig":
        data = data or {}
        handwriting = _build_dataclass(HandwritingConfig, data.get("handwriting"))
        # Tolerate a top-level spelling of the two spacing knobs as well.
        for key in ("char_spacing_factor", "cjk_min_advance_ratio"):
            if key in data:
                setattr(handwriting, key, float(data[key]))
        return cls(
            fonts=_build_dataclass(FontConfig, data.get("fonts")),
            noise_filter=_build_dataclass(NoiseFilterConfig, data.get("noise_filter")),
            vector=_build_dataclass(VectorConfig, data.get("vector")),
            images=_build_dataclass(ImageConfig, data.get("images")),
            formula=_build_dataclass(FormulaConfig, data.get("formula")),
            handwriting=handwriting,
            paths=_build_dataclass(PathConfig, data.get("paths")),
            output=_build_dataclass(OutputConfig, data.get("output")),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> "PipelineConfig":
        config_path = Path(path) if path else CONFIG_DIR / "pipeline_config.yaml"
        return cls.from_dict(_read_yaml(config_path))


# Convenience loaders used by scripts / tests -------------------------------
def load_machine_profile(path: str | Path | None = None) -> MachineProfile:
    return MachineProfile.load(path)


def load_pipeline_config(path: str | Path | None = None) -> PipelineConfig:
    return PipelineConfig.load(path)
