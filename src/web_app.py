"""Lightweight local Chinese web workbench for the hybrid PDF plotter.

FastAPI backend + one self-contained HTML page (inline CSS/JS, no CDN):

* upload a PDF / Word ``.docx`` (rendered to PDF first) or load
  ``samples/demo_mixed_report.pdf``;
* search / select among the 374 migrated ``.tfont`` handwriting fonts;
* toggle dashed-box / light-fill / footer / placeholder filters;
* tune natural jitter, page range and GRBL Z-axis parameters;
* generate per-page G-code, SVG, paper / overlay / tool-path previews and the
  interactive HTML replay, then inspect them in-page or download them;
* import a screen-only custom background (image, or PDF page 1 rendered at
  150 DPI), drag / zoom / fade it under the G-code preview for form alignment.
  This layer is deliberately never read by the conversion or G-code code.

Run with::

    .venv\\Scripts\\python.exe run_web.py
"""

from __future__ import annotations

import io
import json
import math
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import fitz
import yaml
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps, UnidentifiedImageError
from starlette.concurrency import run_in_threadpool

from .calibration_card import build_calibration_card
from .docx_converter import (
    SUPPORTED_DOC_EXTENSIONS,
    convert_docx_to_pdf,
    is_docx_path,
)
from .gcode_generator import GCodeGenerator
from .gcode_previewer import GCodePreviewer, build_preview_index, simulate_gcode
from .grbl_sender import (
    FEED_OVERRIDE_BYTES,
    MOCK_PORT,
    GCodeOutOfBoundsError,
    GrblCommandError,
    GrblConnectionError,
    GrblError,
    GrblSender,
    GrblStateError,
    list_serial_ports,
    recommended_port,
)
from .models import (
    CONFIG_DIR,
    ORIGIN_REFERENCES,
    PAGE_ORIGINS,
    MachineProfile,
    PipelineConfig,
    bbox_is_valid,
    load_layers_json,
    load_machine_profile,
    load_pipeline_config,
    normalize_origin_reference,
    normalize_page_origin,
)
from .pdf_pipeline import PT_TO_MM, convert_pdf
from .text_editor_pipeline import TextEditorOptions, convert_text

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_OUTPUT = PROJECT_ROOT / "output" / "web"
SAMPLE_PDF = PROJECT_ROOT / "samples" / "demo_mixed_report.pdf"
FONT_DIR = PROJECT_ROOT / "fonts_tfont"
INVENTORY_PATH = FONT_DIR / "font_inventory.json"
# Persisted default machine profile.  Tests monkeypatch this path so the real
# config/machine_profile.yaml is never polluted.
MACHINE_PROFILE_PATH = CONFIG_DIR / "machine_profile.yaml"

WEB_OUTPUT.mkdir(parents=True, exist_ok=True)

# Custom background images are a *screen-only* alignment aid.  Nothing in this
# block is ever imported by the PDF/text pipelines or the G-code generator.
BACKGROUND_DIRNAME = "_backgrounds"
BACKGROUND_MAX_BYTES = 30 * 1024 * 1024
BACKGROUND_PDF_DPI = 150
BACKGROUND_IMAGE_FORMATS = {"PNG", "JPEG", "WEBP", "BMP"}
BACKGROUND_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".pdf"}
BACKGROUND_FIT_MODES = {"contain", "width", "cover", "stretch", "custom"}
BACKGROUND_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _background_dir() -> Path:
    """Resolve dynamically so tests can safely monkeypatch ``WEB_OUTPUT``."""

    return Path(WEB_OUTPUT) / BACKGROUND_DIRNAME


def _background_state_path() -> Path:
    return _background_dir() / "state.json"


def _default_background_state() -> Dict[str, Any]:
    return {
        "enabled": False,
        "bg_id": "",
        "filename": "",
        "stored_name": "",
        "url": "",
        "natural_width_px": 0,
        "natural_height_px": 0,
        "opacity": 0.55,
        "offset_x_mm": 0.0,
        "offset_y_mm": 0.0,
        # ``scale`` is the legacy uniform multiplier; ``scale_x`` / ``scale_y``
        # stretch the background independently along each axis.  They are
        # relative to the baseline rendered size (paper width, aspect height).
        "scale": 1.0,
        "scale_x": 1.0,
        "scale_y": 1.0,
        "fit_mode": "width",
    }


_BACKGROUND_LOCK = threading.RLock()
_BACKGROUND_STATE: Dict[str, Any] = _default_background_state()
_BACKGROUND_LOADED_PATH: Optional[str] = None


# ---------------------------------------------------------------------------
# Global device singleton + conversion-job registry
# ---------------------------------------------------------------------------
_sender = GrblSender()
_JOB_REGISTRY: Dict[str, Dict[str, Any]] = {}
_JOB_ORDER: List[str] = []
_JOB_LOCK = threading.Lock()

# Reverse-parsed live-trace payload cache.  Keyed by gcode mtime + the active
# machine mapping so a page is only parsed once per 250 ms poll cycle.
_LIVE_TRACE_CACHE: Dict[str, Dict[str, Any]] = {}
_LIVE_TRACE_LOCK = threading.Lock()
_LIVE_TRACE_CACHE_LIMIT = 16


def _register_job(
    job_name: str,
    pages: Sequence[Dict[str, Any]],
    *,
    machine: Optional[MachineProfile] = None,
    source_pdf: str = "",
    kind: str = "",
    pdf_path: Optional[Path] = None,
    index_path: Optional[Path] = None,
    config: Optional[PipelineConfig] = None,
    manual_overlays: Optional[List[Dict[str, Any]]] = None,
    element_overrides: Optional[Dict[int, Dict[str, Dict[str, Any]]]] = None,
    lazy_pages: bool = False,
    total_pages: int = 0,
    ready_pages: Optional[Sequence[int]] = None,
    pending_pages: Optional[Sequence[int]] = None,
    page_locks: Optional[Dict[int, Any]] = None,
    payload_pages: Optional[Dict[int, Dict[str, Any]]] = None,
) -> None:
    with _JOB_LOCK:
        _JOB_REGISTRY[job_name] = {
            "job": job_name,
            "pages": list(pages),
            "created": datetime.now().isoformat(timespec="seconds"),
            "machine": _machine_profile_dict(machine) if machine is not None else None,
            "source_pdf": str(source_pdf or ""),
            "kind": str(kind or ""),
            "pdf_path": str(pdf_path) if pdf_path else "",
            "index_path": str(index_path) if index_path else "",
            "config": config,
            "manual_overlays": list(manual_overlays or []),
            "element_overrides": dict(element_overrides or {}),
            # -- first-page-first lazy mode (all optional / backwards compatible)
            "lazy_pages": bool(lazy_pages),
            "total_pages": int(total_pages or len(pages)),
            "ready_pages": [int(p) for p in (ready_pages or [])],
            "pending_pages": [int(p) for p in (pending_pages or [])],
            "page_locks": dict(page_locks or {}),
            "payload_pages": {
                int(page): dict(payload)
                for page, payload in (payload_pages or {}).items()
            },
        }
        if job_name in _JOB_ORDER:
            _JOB_ORDER.remove(job_name)
        _JOB_ORDER.append(job_name)
        while len(_JOB_ORDER) > 40:
            oldest = _JOB_ORDER.pop(0)
            _JOB_REGISTRY.pop(oldest, None)


def _get_job(job_id: str) -> Optional[Dict[str, Any]]:
    with _JOB_LOCK:
        job = _JOB_REGISTRY.get(str(job_id))
        if job is None:
            return None
        return {
            "job": job["job"],
            "created": job["created"],
            "pages": list(job["pages"]),
            "machine": dict(job["machine"]) if job.get("machine") else None,
            "source_pdf": job.get("source_pdf", ""),
            "kind": job.get("kind", ""),
            "pdf_path": job.get("pdf_path", ""),
            "index_path": job.get("index_path", ""),
            "config": job.get("config"),
            "manual_overlays": list(job.get("manual_overlays") or []),
            "element_overrides": {
                int(k): dict(v)
                for k, v in (job.get("element_overrides") or {}).items()
                if isinstance(v, dict)
            },
            "lazy_pages": bool(job.get("lazy_pages")),
            "total_pages": int(job.get("total_pages") or len(job.get("pages") or [])),
            "ready_pages": [int(p) for p in (job.get("ready_pages") or [])],
            "pending_pages": [int(p) for p in (job.get("pending_pages") or [])],
            "payload_pages": {
                int(page): dict(payload)
                for page, payload in (job.get("payload_pages") or {}).items()
            },
        }


def _update_registered_job(
    job_id: str,
    pages: Sequence[Dict[str, Any]],
    machine: MachineProfile,
    payload_pages: Optional[Sequence[Dict[str, Any]]] = None,
) -> None:
    """Replace a job's pages/machine after an in-place axis re-mapping."""

    with _JOB_LOCK:
        job = _JOB_REGISTRY.get(str(job_id))
        if job is None:
            return
        job["pages"] = list(pages)
        job["machine"] = _machine_profile_dict(machine)
        job["updated"] = datetime.now().isoformat(timespec="seconds")
        if payload_pages is not None:
            stored = {
                int(page): dict(payload)
                for page, payload in (job.get("payload_pages") or {}).items()
            }
            for item in payload_pages:
                if isinstance(item, dict) and item.get("page") is not None:
                    stored[int(item["page"])] = dict(item)
            job["payload_pages"] = stored
        # Keep the lazy readiness bookkeeping in sync with the new page list.
        ready = sorted(
            int(page.get("page", 0))
            for page in pages
            if str(page.get("gcode_path") or "").strip()
        )
        pending = sorted(
            int(page.get("page", 0))
            for page in pages
            if not str(page.get("gcode_path") or "").strip()
        )
        job["ready_pages"] = ready
        job["pending_pages"] = pending


# ---------------------------------------------------------------------------
# Async conversion task registry
# ---------------------------------------------------------------------------
_TASK_REGISTRY: Dict[str, Dict[str, Any]] = {}
_TASK_ORDER: List[str] = []
_TASK_LOCK = threading.Lock()


def _new_convert_task(job_id: str, total_pages: int) -> str:
    task_id = uuid.uuid4().hex
    with _TASK_LOCK:
        _TASK_REGISTRY[task_id] = {
            "task_id": task_id,
            "job_id": job_id,
            "status": "queued",
            "percent": 0.0,
            "current_page": 0,
            "total_pages": int(total_pages),
            "stage": "queued",
            "message": "任务已排队，等待后台线程开始转换…",
            "error": None,
            "result": None,
            "_started_at": time.monotonic(),
        }
        _TASK_ORDER.append(task_id)
        while len(_TASK_ORDER) > 60:
            oldest = _TASK_ORDER.pop(0)
            _TASK_REGISTRY.pop(oldest, None)
    return task_id


def _update_convert_task(task_id: str, **fields: Any) -> None:
    with _TASK_LOCK:
        task = _TASK_REGISTRY.get(task_id)
        if task is None:
            return
        if "percent" in fields:
            value = max(0.0, min(100.0, float(fields["percent"])))
            # Polling clients must never observe the bar moving backwards.
            value = max(float(task.get("percent") or 0.0), value)
            fields["percent"] = value
        task.update(fields)


def _snapshot_convert_task(task_id: str) -> Optional[Dict[str, Any]]:
    with _TASK_LOCK:
        task = _TASK_REGISTRY.get(task_id)
        if task is None:
            return None
        snapshot = {key: value for key, value in task.items() if not key.startswith("_")}
        snapshot["elapsed_sec"] = round(time.monotonic() - task["_started_at"], 3)
    snapshot["percent"] = round(float(snapshot.get("percent") or 0.0), 4)
    return snapshot


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Guarantee a safe pen lift + port close when the workbench exits."""

    try:
        yield
    finally:
        try:
            _sender.shutdown()
        except Exception:
            pass


app = FastAPI(
    title="Hybrid PDF Plotter · 中文工作台",
    version="4.0.0",
    lifespan=_lifespan,
)
app.mount("/outputs", StaticFiles(directory=str(WEB_OUTPUT)), name="outputs")


@app.middleware("http")
async def _deny_background_output_alias(request: Request, call_next):
    """Backgrounds have their own validated route; never expose state via /outputs."""

    path = request.url.path
    if path == "/outputs/_backgrounds" or path.startswith("/outputs/_backgrounds/"):
        return JSONResponse({"detail": "背景文件不存在"}, status_code=404)
    return await call_next(request)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _truthy(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def _is_positive_speed(value: Any) -> bool:
    """Any finite number > 0 is valid; no upper or lower speed bound exists."""

    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


def _optional_float(data: Dict[str, Any], key: str) -> Optional[float]:
    """Read an optional numeric field, treating null/blank as "not supplied"."""

    if key not in data:
        return None
    value = data.get(key)
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail=f"{key} 必须是有限正数（收到 {value!r}）"
        ) from None


def _parse_manual_overlays(value: Any) -> List[Dict[str, Any]]:
    """Accept a JSON string or an already decoded list of fill-in overlays."""
    if value in (None, "", "[]"):
        return []
    if isinstance(value, list):
        data = value
    else:
        try:
            data = json.loads(str(value))
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400, detail="manual_overlays 必须是合法的 JSON 数组"
            ) from None
    if not isinstance(data, list):
        raise HTTPException(status_code=400, detail="manual_overlays 必须是 JSON 数组")
    overlays: List[Dict[str, Any]] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            raise HTTPException(
                status_code=400, detail=f"manual_overlays[{index}] 必须是对象"
            )
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        try:
            overlay = {
                "page": max(1, int(float(item.get("page", 1)))),
                "x_mm": float(item.get("x_mm", 0.0)),
                "y_mm": float(item.get("y_mm", 0.0)),
                "text": text,
                "font_size_mm": float(item.get("font_size_mm", 5.0) or 5.0),
                "max_width_mm": float(item.get("max_width_mm", 120.0) or 120.0),
            }
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail=f"manual_overlays[{index}] 的 page/x_mm/y_mm/font_size_mm/max_width_mm 必须是数字",
            ) from None
        overlays.append(overlay)
    return overlays


def _machine_profile_dict(machine: MachineProfile) -> Dict[str, Any]:
    return {
        "name": machine.name,
        "description": machine.description,
        "bed_width_mm": machine.bed_width_mm,
        "bed_height_mm": machine.bed_height_mm,
        "safe_margin_mm": machine.safe_margin_mm,
        "z_up": machine.z_up,
        "z_down": machine.z_down,
        "z_speed": machine.z_speed,
        "feed_rate": machine.feed_rate,
        "rapid_rate": machine.rapid_rate,
        "dwell_down_sec": machine.dwell_down_sec,
        "dwell_up_sec": machine.dwell_up_sec,
        "page_origin": machine.page_origin,
        "origin_reference": machine.origin_reference,
        "flip_x": bool(machine.flip_x),
        "flip_y": bool(machine.flip_y),
        "swap_xy": bool(machine.swap_xy),
        "offset_x_mm": machine.offset_x_mm,
        "offset_y_mm": machine.offset_y_mm,
        "content_scale": round(float(machine.content_scale), 4),
        "strict_limits": machine.strict_limits,
        "decimal_places": machine.decimal_places,
        "include_dwell": machine.include_dwell,
        "include_header_comments": machine.include_header_comments,
        "park_at_origin": machine.park_at_origin,
        "axis_status": machine.axis_status,
    }


def save_machine_profile(
    machine: MachineProfile, path: Optional[Path] = None
) -> Path:
    """Persist the current machine parameters back to ``machine_profile.yaml``."""
    target = Path(path) if path else MACHINE_PROFILE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    data: Dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    data["name"] = machine.name
    data["description"] = machine.description
    data["travel"] = {
        **(data.get("travel") or {}),
        "bed_width_mm": float(machine.bed_width_mm),
        "bed_height_mm": float(machine.bed_height_mm),
        "safe_margin_mm": float(machine.safe_margin_mm),
    }
    data["z_axis"] = {
        **(data.get("z_axis") or {}),
        "z_up": float(machine.z_up),
        "z_down": float(machine.z_down),
        "z_speed": float(machine.z_speed),
    }
    data["motion"] = {
        **(data.get("motion") or {}),
        "feed_rate": float(machine.feed_rate),
        "rapid_rate": float(machine.rapid_rate),
        "dwell_down_sec": float(machine.dwell_down_sec),
        "dwell_up_sec": float(machine.dwell_up_sec),
    }
    data["coordinate"] = {
        **(data.get("coordinate") or {}),
        "page_origin": machine.page_origin,
        "origin_reference": machine.origin_reference,
        "flip_x": bool(machine.flip_x),
        "flip_y": bool(machine.flip_y),
        "swap_xy": bool(machine.swap_xy),
        "offset_x_mm": float(machine.offset_x_mm),
        "offset_y_mm": float(machine.offset_y_mm),
        "content_scale": float(machine.content_scale),
    }
    data["limits"] = {
        **(data.get("limits") or {}),
        "strict": bool(machine.strict_limits),
    }
    data["gcode"] = {
        **(data.get("gcode") or {}),
        "decimal_places": int(machine.decimal_places),
        "include_dwell": bool(machine.include_dwell),
        "include_header_comments": bool(machine.include_header_comments),
        "park_at_origin": bool(machine.park_at_origin),
    }
    target.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return target


def _parse_pages(value: Optional[str]) -> Optional[List[int]]:
    if not value or not str(value).strip():
        return None
    pages: List[int] = []
    for token in str(value).replace(" ", "").split(","):
        if not token:
            continue
        if "-" in token:
            start, end = token.split("-", 1)
            a, b = int(start), int(end)
            if b < a:
                a, b = b, a
            pages.extend(range(a, b + 1))
        else:
            pages.append(int(token))
    return sorted(set(pages)) or None


def _font_catalog() -> List[Dict[str, Any]]:
    """Load the migration inventory, recommended fonts first."""
    if not INVENTORY_PATH.is_file():
        return []
    inventory = json.loads(INVENTORY_PATH.read_text(encoding="utf-8"))
    details = {
        item.get("file"): item for item in inventory.get("fonts", []) if isinstance(item, dict)
    }
    ordered: List[str] = []
    for item in inventory.get("recommended_top10_details", []) or []:
        name = item.get("file")
        if name and name not in ordered:
            ordered.append(name)
    remaining = sorted(
        (name for name in details if name not in ordered),
        key=lambda name: (-float(details[name].get("score", 0.0)), name.casefold()),
    )
    ordered.extend(remaining)

    catalog: List[Dict[str, Any]] = []
    for rank, name in enumerate(ordered, start=1):
        info = details.get(name, {})
        catalog.append(
            {
                "file": name,
                "name": Path(name).stem,
                "rank": rank,
                "glyph_count": int(info.get("glyph_count", 0)),
                "cjk_common_count": int(info.get("cjk_common_count", 0)),
                "ascii_coverage": int(info.get("ascii_coverage", 0)),
                "ascii_total": int(info.get("ascii_total", 62)),
                "symbol_coverage": int(info.get("symbol_coverage", 0)),
                "symbol_total": int(info.get("symbol_total", 30)),
                "score": float(info.get("score", 0.0)),
                "size_kb": round(float(info.get("tfont_bytes", 0)) / 1024.0, 1),
            }
        )
    return catalog


def _resolve_font(value: str) -> Optional[Path]:
    if not value:
        return None
    candidate = Path(value).expanduser()
    if candidate.is_file():
        return candidate.resolve()
    wanted = value if value.lower().endswith(".tfont") else value + ".tfont"
    exact = FONT_DIR / wanted
    if exact.is_file():
        return exact
    value_cf = value.casefold()
    matches = sorted(
        (path for path in FONT_DIR.glob("*.tfont") if value_cf in path.name.casefold()),
        key=lambda path: (len(path.name), path.name.casefold()),
    )
    if matches:
        return matches[0]
    return None


def _job_dir(prefix: str = "job") -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    job = f"{prefix}_{stamp}_{uuid.uuid4().hex[:6]}"
    path = WEB_OUTPUT / job
    path.mkdir(parents=True, exist_ok=True)
    return path


def _file_url(job: str, path: Path) -> str:
    return f"/outputs/{job}/{path.name}"


# ---------------------------------------------------------------------------
# Custom background state (screen-only; never consumed by the converters)
# ---------------------------------------------------------------------------
def _background_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def _background_finite_float(value: Any, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{field} 必须是有限数字") from None
    if not math.isfinite(number):
        raise HTTPException(status_code=400, detail=f"{field} 必须是有限数字")
    return number


def _sanitize_background_state(raw: Any) -> Dict[str, Any]:
    state = _default_background_state()
    if not isinstance(raw, dict):
        return state
    stored_name = str(raw.get("stored_name") or "").strip()
    if (
        not BACKGROUND_SAFE_NAME.fullmatch(stored_name)
        or stored_name in {"state.json", "state.json.tmp"}
        or stored_name.endswith(".tmp")
    ):
        return state
    if not (_background_dir() / stored_name).is_file():
        return state
    state["stored_name"] = stored_name
    state["enabled"] = _background_truthy(raw.get("enabled", False))
    state["bg_id"] = str(raw.get("bg_id") or uuid.uuid4().hex)
    state["filename"] = Path(str(raw.get("filename") or stored_name)).name
    state["url"] = f"/files/_backgrounds/{stored_name}"
    try:
        width = int(raw.get("natural_width_px", 0))
        height = int(raw.get("natural_height_px", 0))
    except (TypeError, ValueError):
        width = height = 0
    if width <= 0 or height <= 0:
        return _default_background_state()
    state["natural_width_px"] = width
    state["natural_height_px"] = height
    try:
        opacity = float(raw.get("opacity", 0.55))
    except (TypeError, ValueError):
        opacity = 0.55
    state["opacity"] = min(1.0, max(0.0, opacity)) if math.isfinite(opacity) else 0.55
    for key in ("offset_x_mm", "offset_y_mm"):
        try:
            value = float(raw.get(key, 0.0))
        except (TypeError, ValueError):
            value = 0.0
        state[key] = value if math.isfinite(value) else 0.0
    try:
        scale = float(raw.get("scale", 1.0))
    except (TypeError, ValueError):
        scale = 1.0
    if not (math.isfinite(scale) and scale > 0.0):
        scale = 1.0

    def _axis_scale(key: str) -> float:
        """Read one axis multiplier, falling back to legacy ``scale``."""

        if key not in raw:
            return scale
        try:
            value = float(raw.get(key))
        except (TypeError, ValueError):
            return scale
        return value if math.isfinite(value) and value > 0.0 else scale

    state["scale_x"] = _axis_scale("scale_x")
    state["scale_y"] = _axis_scale("scale_y")
    # state.json written before the independent-axis upgrade has no
    # ``scale_x``/``scale_y``: both axes then inherit the legacy ``scale``.
    if "scale" not in raw and "scale_x" in raw:
        scale = state["scale_x"]
    state["scale"] = scale
    fit_mode = str(raw.get("fit_mode") or "width").strip().lower()
    state["fit_mode"] = fit_mode if fit_mode in BACKGROUND_FIT_MODES else "width"
    return state


def _ensure_background_state_loaded_locked() -> None:
    """Load ``state.json`` once per output directory; restore after restart."""

    global _BACKGROUND_STATE, _BACKGROUND_LOADED_PATH
    path = _background_state_path()
    path_key = str(path.resolve())
    if _BACKGROUND_LOADED_PATH == path_key:
        return
    state = _default_background_state()
    if path.is_file():
        try:
            state = _sanitize_background_state(
                json.loads(path.read_text(encoding="utf-8"))
            )
        except Exception:
            state = _default_background_state()
    _BACKGROUND_STATE = state
    _BACKGROUND_LOADED_PATH = path_key


def _persist_background_state_locked() -> None:
    path = _background_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(
            json.dumps(
                _BACKGROUND_STATE,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
                allow_nan=False,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _public_background_state_locked() -> Dict[str, Any]:
    state = dict(_BACKGROUND_STATE)
    stored_name = state.get("stored_name") or ""
    has_background = bool(stored_name) and (_background_dir() / stored_name).is_file()
    if not has_background:
        state["enabled"] = False
    return {"has_background": has_background, **state}


def _remove_stored_background_locked(stored_name: str) -> None:
    if not stored_name or not BACKGROUND_SAFE_NAME.fullmatch(stored_name):
        return
    target = (_background_dir() / stored_name).resolve()
    try:
        target.relative_to(_background_dir().resolve())
    except ValueError:
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


def _decode_background_upload(data: bytes, suffix: str) -> Tuple[bytes, int, int]:
    """Return normalized PNG bytes plus natural pixel dimensions.

    Raster uploads are validated with Pillow and normalized to PNG.  PDFs use
    only page 1, rendered at exactly 150 DPI into a PNG raster.
    """

    if suffix == ".pdf":
        try:
            doc = fitz.open(stream=data, filetype="pdf")
            try:
                if len(doc) < 1:
                    raise ValueError("PDF 没有可用页面")
                page = doc.load_page(0)
                matrix = fitz.Matrix(
                    BACKGROUND_PDF_DPI / 72.0, BACKGROUND_PDF_DPI / 72.0
                )
                pix = page.get_pixmap(matrix=matrix, alpha=False, colorspace=fitz.csRGB)
                if pix.width <= 0 or pix.height <= 0:
                    raise ValueError("PDF 首页渲染尺寸无效")
                png = pix.tobytes("png")
                return png, int(pix.width), int(pix.height)
            finally:
                doc.close()
        except HTTPException:
            raise
        except Exception as exc:
            raise ValueError(f"PDF 无法渲染为背景图: {exc}") from exc

    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(data)) as image:
            actual_format = (image.format or "").upper()
            if actual_format not in BACKGROUND_IMAGE_FORMATS:
                raise ValueError(f"不支持的图片格式: {actual_format or '未知'}")
            image = ImageOps.exif_transpose(image)
            width, height = image.size
            if width <= 0 or height <= 0:
                raise ValueError("图片像素尺寸无效")
            if width * height > 80_000_000:
                raise ValueError("图片像素过大（上限 8000 万像素）")
            rgba = image.convert("RGBA")
            output = io.BytesIO()
            rgba.save(output, format="PNG")
            return output.getvalue(), int(width), int(height)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError(f"无效的背景图片: {exc}") from exc


def _pdf_page_count(pdf_path: Path) -> int:
    """Best-effort page count so the queued status already knows 1/N."""

    try:
        doc = fitz.open(str(pdf_path))
        try:
            return len(doc)
        finally:
            doc.close()
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# .docx uploads: the workbench speaks PDF internally, so a Word document is
# rendered into ``job_dir/input.pdf`` first and every PDF feature (element
# editing, box drag / resize, batch scale, lazy pages, overlay preview, COM9
# streaming) then behaves exactly like it does for a native PDF upload.
# ---------------------------------------------------------------------------
LEGACY_DOC_HINT = "暂不支持旧版 .doc 格式，请先在 Word/WPS 中另存为 .docx 或 .pdf 后再上传"
UNSUPPORTED_UPLOAD_HINT = "仅支持 .pdf 或 .docx 文件"
DOCX_CONVERT_STAGE = "docx_convert"
DOCX_CONVERT_MESSAGE = "正在将 DOCX 文档转换为标准 A4 PDF…"


def _upload_suffix(filename: Optional[str]) -> str:
    """Validate an upload name and return its lowercase suffix (``.pdf``/``.docx``)."""

    name = (filename or "").strip().lower()
    if name.endswith(".doc"):
        raise HTTPException(status_code=400, detail=LEGACY_DOC_HINT)
    if not name.endswith(SUPPORTED_DOC_EXTENSIONS):
        raise HTTPException(status_code=400, detail=UNSUPPORTED_UPLOAD_HINT)
    return Path(name).suffix


def _render_docx_to_pdf(docx_path: Path, pdf_path: Path) -> Dict[str, Any]:
    """DOCX -> PDF for a job directory; ``ValueError`` stays visible to callers."""

    return convert_docx_to_pdf(docx_path, pdf_path)


async def _stage_upload_document(
    pdf: UploadFile, job_dir: Path
) -> Tuple[Path, Optional[Path], str]:
    """Validate + persist an upload into ``job_dir``.

    Returns ``(pdf_path, docx_path, display_name)``.  ``docx_path`` is set when
    the operator uploaded a Word document; the caller then renders it onto
    ``pdf_path`` either right away (sync API) or inside the background task.
    """

    suffix = _upload_suffix(pdf.filename)
    data = await pdf.read()
    if not data:
        raise HTTPException(status_code=400, detail="上传的文件为空")
    if len(data) > 80 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="文件超过 80 MB 限制")
    display_name = Path(pdf.filename or f"input{suffix}").name
    if is_docx_path(pdf.filename or ""):
        docx_path = job_dir / "input.docx"
        docx_path.write_bytes(data)
        return job_dir / "input.pdf", docx_path, display_name
    pdf_path = job_dir / "input.pdf"
    pdf_path.write_bytes(data)
    return pdf_path, None, display_name


def _public_pages(job: str, pages: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return pages


def _preview_result(
    job_dir: Path,
    pdf_path: Optional[Path],
    machine: MachineProfile,
    result: Any,
) -> Tuple[Any, Dict[str, Path]]:
    """Render one page's G-code previews (safe to call from any thread)."""

    previewer = GCodePreviewer(machine)
    stem = f"page_{int(result.page_number):02d}"
    return previewer.preview_file(
        result.gcode_path,
        job_dir,
        pdf_path=pdf_path,
        pdf_page=int(result.page_number),
        stem=stem,
        write_overlay=True,
        write_html=True,
        write_stats=True,
    )


def _page_records(
    job_id: str,
    result: Any,
    sim: Any,
    paths: Dict[str, Path],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build ``(registry_entry, payload_entry)`` for one converted page.

    Shared by the eager multi-page conversion, the first-page-first lazy mode
    and the on-demand single-page endpoint so all three return identical data.
    """

    number = int(result.page_number)
    stem = f"page_{number:02d}"
    registry_page = {
        "page": number,
        "label": stem,
        "gcode_path": str(result.gcode_path),
        "stats_path": str(result.stats_path) if result.stats_path else "",
        "layers_path": str(result.layers_path) if result.layers_path else "",
        "elements_path": str(result.stats.get("elements_path") or ""),
        "width_mm": round(float(result.width_mm), 4),
        "height_mm": round(float(result.height_mm), 4),
        "bounds": dict(sim.metrics.get("bounds_xy", {})),
        "ink_bounds": dict(sim.metrics.get("ink_bounds", {})),
        "estimated_sec": float(sim.metrics.get("estimated_time_sec", 0.0)),
        "ready": True,
        "status": "ready",
    }
    payload_page = {
        "page": number,
        "width_mm": result.width_mm,
        "height_mm": result.height_mm,
        "stats": sim.metrics,
        "generator_stats": result.stats,
        "ready": True,
        "status": "ready",
        "files": {
            "paper": _file_url(job_id, paths["paper"]),
            "overlay": _file_url(job_id, paths["overlay"]),
            "toolpath": _file_url(job_id, paths["toolpath"]),
            "html": _file_url(job_id, paths["html"]),
            "gcode": _file_url(job_id, result.gcode_path),
            "svg": _file_url(job_id, result.svg_path) if result.svg_path else "",
            "stats": _file_url(job_id, paths.get("stats", result.stats_path)),
        },
    }
    return registry_page, payload_page


def _pending_registry_page(
    page_number: int, width_mm: float, height_mm: float
) -> Dict[str, Any]:
    return {
        "page": int(page_number),
        "label": f"page_{int(page_number):02d}",
        "gcode_path": "",
        "stats_path": "",
        "layers_path": "",
        "elements_path": "",
        "width_mm": round(float(width_mm), 4),
        "height_mm": round(float(height_mm), 4),
        "bounds": {},
        "ink_bounds": {},
        "estimated_sec": 0.0,
        "ready": False,
        "status": "pending",
    }


def _pending_payload_page(
    job_id: str, page_number: int, width_mm: float, height_mm: float
) -> Dict[str, Any]:
    return {
        "page": int(page_number),
        "width_mm": round(float(width_mm), 4),
        "height_mm": round(float(height_mm), 4),
        "stats": {},
        "generator_stats": {},
        "ready": False,
        "status": "pending",
        "pending": True,
        "files": {},
        "job": job_id,
    }


def _pdf_page_size_mm(pdf_path: Path, page_number: int) -> Tuple[float, float]:
    """Page rect in millimetres (A4 fallback) so placeholders can be laid out."""

    try:
        doc = fitz.open(str(pdf_path))
        try:
            rect = doc[int(page_number) - 1].rect
            return (
                float(rect.width) * PT_TO_MM,
                float(rect.height) * PT_TO_MM,
            )
        finally:
            doc.close()
    except Exception:
        return 210.0, 297.0


def _resolve_target_pages(
    pdf_path: Path, pages: Optional[Sequence[int]]
) -> List[int]:
    if pages:
        return [int(number) for number in pages]
    return list(range(1, _pdf_page_count(pdf_path) + 1))


def _run_convert_job(
    job_dir: Path,
    pdf_path: Path,
    config: PipelineConfig,
    machine: MachineProfile,
    pages: Optional[Sequence[int]],
    convert_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    preview_progress: Optional[
        Callable[[int, int, int, str], None]
    ] = None,
    manual_overlays: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    # When preview rendering shares the same progress bar, reserve 0-70% for
    # the PDF conversion and 70-100% for the per-page previews.  Without a
    # preview callback the conversion alone owns the whole 0-100% track.
    convert_range: Tuple[float, float] = (0.0, 70.0) if preview_progress else (0.0, 100.0)
    results = convert_pdf(
        pdf_path,
        job_dir,
        config,
        machine,
        pages=pages,
        progress_callback=convert_progress,
        progress_range=convert_range,
        manual_overlays=manual_overlays,
    )
    payload_pages: List[Dict[str, Any]] = []
    registry_pages: List[Dict[str, Any]] = []
    index_pages: List[Dict[str, Any]] = []
    total_results = max(1, len(results))
    rendered: Dict[int, Tuple[Any, Dict[str, Path]]] = {}

    if len(results) >= 2:
        # Optimization #1: render every page preview concurrently.  Each thread
        # builds its own GCodePreviewer (cheap, stateless per call) and writes a
        # page-unique stem, so there is no shared mutable state.
        for result_index, result in enumerate(results):
            if preview_progress is not None:
                preview_progress(
                    result_index, total_results, result.page_number, "start"
                )
        done_lock = threading.Lock()
        completed = [0]

        def _emit_preview_done(page_number: int) -> None:
            with done_lock:
                completed[0] += 1
                index = completed[0] - 1
            if preview_progress is not None:
                preview_progress(index, total_results, page_number, "done")

        with ThreadPoolExecutor(max_workers=min(4, len(results))) as pool:
            futures = {
                pool.submit(_preview_result, job_dir, pdf_path, machine, result): result
                for result in results
            }
            for future in as_completed(futures):
                result = futures[future]
                rendered[int(result.page_number)] = future.result()
                _emit_preview_done(int(result.page_number))
    else:
        for result_index, result in enumerate(results):
            if preview_progress is not None:
                preview_progress(
                    result_index, total_results, result.page_number, "start"
                )
            rendered[int(result.page_number)] = _preview_result(
                job_dir, pdf_path, machine, result
            )
            if preview_progress is not None:
                preview_progress(
                    result_index, total_results, result.page_number, "done"
                )

    # Assemble the payloads strictly in the caller's page order.
    for result in results:
        sim, paths = rendered[int(result.page_number)]
        registry_page, payload_page = _page_records(job_dir.name, result, sim, paths)
        registry_pages.append(registry_page)
        payload_pages.append(payload_page)
        index_pages.append({"page": result.page_number, "stats": sim.metrics})
    index_path = build_preview_index(
        job_dir,
        index_pages,
        source_pdf=str(pdf_path),
        title=f"Hybrid PDF Plotter · {pdf_path.name} · M3 写前预览总览",
    )
    _register_job(
        job_dir.name,
        registry_pages,
        machine=machine,
        source_pdf=str(pdf_path),
        kind="pdf",
        pdf_path=pdf_path,
        index_path=index_path,
        config=config,
        manual_overlays=manual_overlays,
        lazy_pages=False,
        total_pages=len(registry_pages),
        ready_pages=[int(page["page"]) for page in registry_pages],
        payload_pages={
            int(payload["page"]): payload for payload in payload_pages
        },
    )
    return {
        "ok": True,
        "job": job_dir.name,
        "pages": payload_pages,
        "index_url": _file_url(job_dir.name, index_path),
        "source_pdf": pdf_path.name,
        "machine": machine.to_dict(),
        "lazy_pages": False,
        "direct_print": bool(config.handwriting.direct_print),
        "total_pages": len(payload_pages),
    }


# ---------------------------------------------------------------------------
# Optimization #1B: first-page-first / on-demand lazy multi-page parsing
# ---------------------------------------------------------------------------
def _job_page_lock(job_id: str, page_number: int) -> Optional[threading.Lock]:
    """Return (creating on demand) the per-page lock of a registered job."""

    with _JOB_LOCK:
        job = _JOB_REGISTRY.get(str(job_id))
        if job is None:
            return None
        locks = job.get("page_locks")
        if not isinstance(locks, dict):
            locks = {}
            job["page_locks"] = locks
        lock = locks.get(int(page_number))
        if lock is None:
            lock = threading.Lock()
            locks[int(page_number)] = lock
        return lock


def _ready_page_payload(
    job: Dict[str, Any], page_number: int
) -> Optional[Dict[str, Any]]:
    """Full payload for an already converted page, else ``None``."""

    number = int(page_number)
    if number in {int(p) for p in (job.get("pending_pages") or [])}:
        return None
    registry = next(
        (
            item
            for item in (job.get("pages") or [])
            if int(item.get("page", -1)) == number
        ),
        None,
    )
    if registry is None or not str(registry.get("gcode_path") or ""):
        return None
    payload = (job.get("payload_pages") or {}).get(number)
    if not isinstance(payload, dict) or not payload:
        return None
    payload = dict(payload)
    payload["ready"] = True
    payload["status"] = "ready"
    return payload


def _rebuild_job_index(
    job_id: str,
    job_dir: Path,
    payload_pages: Dict[int, Dict[str, Any]],
    ready_pages: Sequence[int],
    source_pdf: str,
) -> Optional[Path]:
    """Re-run ``build_preview_index`` for the pages that are ready so far."""

    index_pages = []
    for number in ready_pages:
        payload = payload_pages.get(int(number)) or {}
        index_pages.append(
            {
                "page": int(number),
                "label": f"page_{int(number):02d}",
                "stats": payload.get("stats") or {},
            }
        )
    if not index_pages:
        return None
    try:
        index_path = build_preview_index(
            job_dir,
            index_pages,
            source_pdf=source_pdf,
            title=f"Hybrid PDF Plotter · {job_id} · 写前预览总览",
        )
    except Exception:  # pragma: no cover - index regeneration is best effort
        return None
    with _JOB_LOCK:
        entry = _JOB_REGISTRY.get(str(job_id))
        if entry is not None:
            entry["index_path"] = str(index_path)
    return index_path


def _convert_job_page(
    job_id: str, job: Dict[str, Any], page_number: int
) -> Dict[str, Any]:
    """Convert + preview one page of an existing job and register the result."""

    number = int(page_number)
    pdf_path = Path(str(job.get("pdf_path") or ""))
    if not pdf_path.is_file():
        raise HTTPException(
            status_code=404, detail="源 PDF 文件不存在，无法按需解析该页"
        )
    job_dir = _job_directory(job_id)
    config = job.get("config")
    if not isinstance(config, PipelineConfig):
        config = load_pipeline_config()
    machine = _machine_from_state(job.get("machine"))
    overlays = list(job.get("manual_overlays") or [])

    results = convert_pdf(
        pdf_path,
        job_dir,
        config,
        machine,
        pages=[number],
        workers=1,
        manual_overlays=overlays or None,
    )
    if not results:
        raise HTTPException(status_code=500, detail=f"第 {number} 页按需解析未生成结果")
    result = results[0]
    sim, paths = _preview_result(job_dir, pdf_path, machine, result)
    registry_page, payload_page = _page_records(job_id, result, sim, paths)

    with _JOB_LOCK:
        entry = _JOB_REGISTRY.get(str(job_id))
        if entry is None:
            raise HTTPException(status_code=404, detail=f"任务不存在或已过期：{job_id}")
        pages = list(entry.get("pages") or [])
        replaced = False
        for index, item in enumerate(pages):
            if int(item.get("page", -1)) == number:
                pages[index] = registry_page
                replaced = True
                break
        if not replaced:
            pages.append(registry_page)
        pages.sort(key=lambda item: int(item.get("page", 0)))
        entry["pages"] = pages
        stored_payloads = dict(entry.get("payload_pages") or {})
        stored_payloads[number] = payload_page
        entry["payload_pages"] = stored_payloads
        ready = sorted(
            {int(p) for p in (entry.get("ready_pages") or [])} | {number}
        )
        entry["ready_pages"] = ready
        entry["pending_pages"] = [
            int(p) for p in (entry.get("pending_pages") or []) if int(p) != number
        ]
        entry["updated"] = datetime.now().isoformat(timespec="seconds")
        snapshot_payloads = dict(stored_payloads)
        snapshot_ready = list(ready)
        source_pdf = str(entry.get("source_pdf") or pdf_path.name)

    _rebuild_job_index(job_id, job_dir, snapshot_payloads, snapshot_ready, source_pdf)
    return payload_page


def _ensure_job_page_ready(job_id: str, page_number: int) -> Dict[str, Any]:
    """Return the full payload of one page, converting it on demand if needed.

    A per-page lock guarantees that concurrent on-demand requests and the
    background pre-conversion worker never convert the same page twice.
    """

    number = int(page_number)
    job = _get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务不存在或已过期：{job_id}")

    known = {int(item.get("page", -1)) for item in (job.get("pages") or [])}
    if number not in known:
        raise HTTPException(
            status_code=404, detail=f"任务 {job_id} 中不存在第 {number} 页"
        )

    payload = _ready_page_payload(job, number)
    if payload is not None:
        return payload

    lock = _job_page_lock(job_id, number)
    if lock is None:
        raise HTTPException(status_code=404, detail=f"任务不存在或已过期：{job_id}")
    with lock:
        current = _get_job(job_id)
        if current is None:
            raise HTTPException(
                status_code=404, detail=f"任务不存在或已过期：{job_id}"
            )
        payload = _ready_page_payload(current, number)
        if payload is not None:
            return payload
        return _convert_job_page(job_id, current, number)


async def _ensure_pending_job_page(
    job_id: str, job: Dict[str, Any], page_number: int
) -> None:
    """Make sure ``page_number`` is converted before a downstream action runs."""

    if not job.get("lazy_pages"):
        return
    pending = {int(p) for p in (job.get("pending_pages") or [])}
    if int(page_number) in pending:
        await run_in_threadpool(_ensure_job_page_ready, job_id, int(page_number))


def _prefetch_lazy_pages(job_id: str) -> None:
    """Background daemon: pre-convert remaining lazy pages concurrently."""

    failed: Set[int] = set()
    while True:
        with _JOB_LOCK:
            job = _JOB_REGISTRY.get(str(job_id))
            if job is None or not job.get("lazy_pages"):
                return
            pending = [
                int(p) for p in (job.get("pending_pages") or []) if int(p) not in failed
            ]
        if not pending:
            return
        max_workers = min(3, len(pending))

        def _work(number: int) -> None:
            with _JOB_LOCK:
                cur = _JOB_REGISTRY.get(str(job_id))
                if cur is None or not cur.get("lazy_pages"):
                    return
                still = number in {int(p) for p in (cur.get("pending_pages") or [])}
            if not still:
                return
            try:
                _ensure_job_page_ready(job_id, number)
            except HTTPException:
                failed.add(number)
            except Exception:  # pragma: no cover - never spin forever on one bad page
                failed.add(number)

        if max_workers <= 1:
            for number in pending:
                _work(number)
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                list(pool.map(_work, pending))


def _spawn_lazy_prefetch(job_id: str) -> None:
    thread = threading.Thread(
        target=_prefetch_lazy_pages,
        args=(job_id,),
        name=f"lazy-{str(job_id)[-12:]}",
        daemon=True,
    )
    thread.start()


def _run_lazy_convert_job(
    job_dir: Path,
    pdf_path: Path,
    config: PipelineConfig,
    machine: MachineProfile,
    target_pages: Sequence[int],
    convert_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    preview_progress: Optional[Callable[[int, int, int, str], None]] = None,
    manual_overlays: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Convert page 1 immediately, register the rest as pending, prefetch in background."""

    target = [int(number) for number in target_pages]
    first_page = target[0]
    remaining = target[1:]

    convert_range: Tuple[float, float] = (
        (0.0, 70.0) if preview_progress is not None else (0.0, 100.0)
    )
    results = convert_pdf(
        pdf_path,
        job_dir,
        config,
        machine,
        pages=[first_page],
        workers=1,
        progress_callback=convert_progress,
        progress_range=convert_range,
        manual_overlays=manual_overlays,
    )
    if not results:
        raise RuntimeError(f"首屏第 {first_page} 页未生成结果")
    result = results[0]
    if preview_progress is not None:
        preview_progress(0, 1, result.page_number, "start")
    sim, paths = _preview_result(job_dir, pdf_path, machine, result)
    registry_page, payload_page = _page_records(job_dir.name, result, sim, paths)
    if preview_progress is not None:
        preview_progress(0, 1, result.page_number, "done")

    registry_pages: List[Dict[str, Any]] = [registry_page]
    payload_pages: Dict[int, Dict[str, Any]] = {int(first_page): payload_page}
    for number in remaining:
        width_mm, height_mm = _pdf_page_size_mm(pdf_path, number)
        registry_pages.append(_pending_registry_page(number, width_mm, height_mm))
        payload_pages[int(number)] = _pending_payload_page(
            job_dir.name, number, width_mm, height_mm
        )

    index_path = build_preview_index(
        job_dir,
        [{"page": first_page, "stats": sim.metrics}],
        source_pdf=str(pdf_path),
        title=f"Hybrid PDF Plotter · {pdf_path.name} · 写前预览总览",
    )
    page_locks = {int(number): threading.Lock() for number in target}
    _register_job(
        job_dir.name,
        registry_pages,
        machine=machine,
        source_pdf=str(pdf_path),
        kind="pdf",
        pdf_path=pdf_path,
        index_path=index_path,
        config=config,
        manual_overlays=manual_overlays,
        lazy_pages=True,
        total_pages=len(target),
        ready_pages=[first_page],
        pending_pages=remaining,
        page_locks=page_locks,
        payload_pages=payload_pages,
    )
    _spawn_lazy_prefetch(job_dir.name)
    return {
        "ok": True,
        "job": job_dir.name,
        "pages": [payload_pages[int(number)] for number in target],
        "index_url": _file_url(job_dir.name, index_path),
        "source_pdf": pdf_path.name,
        "machine": machine.to_dict(),
        "lazy_pages": True,
        "direct_print": bool(config.handwriting.direct_print),
        "total_pages": len(target),
        "ready_pages": [first_page],
        "pending_pages": list(remaining),
    }


def _validated_page_origin(value: Optional[str]) -> Optional[str]:
    if value is None or str(value).strip() == "":
        return None
    try:
        return normalize_page_origin(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validated_origin_reference(value: Optional[str]) -> Optional[str]:
    if value is None or str(value).strip() == "":
        return None
    try:
        return normalize_origin_reference(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validate_convert_options(
    pages: str,
    z_up: float,
    z_down: float,
    z_speed: float,
    feed_rate: float,
    rapid_rate: Optional[float] = None,
) -> Optional[List[int]]:
    """Validate the conversion form shared by the sync and async endpoints.

    Speeds are only required to be finite positive numbers.  There is no
    upper limit, no lower limit and no relationship enforced between
    ``rapid_rate`` and ``feed_rate`` (``rapid_rate < feed_rate`` is legal).
    """

    try:
        page_numbers = _parse_pages(pages)
    except ValueError:
        raise HTTPException(status_code=400, detail="页码范围格式错误，请使用 1,2 或 1-3")
    if page_numbers and any(number < 1 for number in page_numbers):
        raise HTTPException(status_code=400, detail="页码必须从 1 开始")
    if not _is_positive_speed(z_speed) or not _is_positive_speed(feed_rate):
        raise HTTPException(status_code=400, detail="Z 速度与绘制进给必须为有限正数")
    if rapid_rate is not None and not _is_positive_speed(rapid_rate):
        raise HTTPException(status_code=400, detail="空跑速度必须为有限正数")
    if abs(float(z_down) - float(z_up)) < 1e-9:
        raise HTTPException(status_code=400, detail="z_up 与 z_down 不能相同")
    return page_numbers


def _build_convert_form(
    *,
    remove_dashed: str,
    remove_light: str,
    remove_footer: str,
    remove_placeholders: str,
    jitter: float,
    char_spacing: float,
    cjk_min_advance: float,
    font: str,
    z_up: float,
    z_down: float,
    z_speed: float,
    feed_rate: float,
    dwell_down_sec: float,
    direct_print: bool = False,
    rapid_rate: Optional[float] = None,
    flip_x: Optional[bool] = None,
    flip_y: Optional[bool] = None,
    swap_xy: Optional[bool] = None,
    page_origin: Optional[str] = None,
    origin_reference: Optional[str] = None,
    content_scale: Optional[float] = None,
) -> Tuple[PipelineConfig, MachineProfile, str]:
    """Build the per-request config/machine pair for both convert endpoints."""

    config = load_pipeline_config()
    machine = load_machine_profile()
    config.noise_filter.remove_dashed_boxes = _truthy(remove_dashed, True)
    config.noise_filter.remove_header_footer = _truthy(remove_footer, True)
    config.noise_filter.remove_placeholders = _truthy(remove_placeholders, False)
    if not _truthy(remove_light, True):
        config.noise_filter.light_fill_luma_threshold = 1.01
        config.noise_filter.light_stroke_luma_threshold = 1.01
    config.handwriting.jitter_strength = max(0.0, min(1.0, float(jitter)))
    config.handwriting.char_spacing_factor = max(0.25, min(3.0, float(char_spacing)))
    config.handwriting.cjk_min_advance_ratio = max(0.0, min(2.0, float(cjk_min_advance)))
    # 原样直打（不换字体）：跳过 .tfont 手写替换，直接单线化文档原始字形。
    # Stored on the config so lazy pages / ensure_page / update_elements /
    # remap_axes all inherit it automatically via ``job["config"]``.
    config.handwriting.direct_print = bool(direct_print)
    selected_font = _resolve_font(font)
    if selected_font is not None:
        config.fonts.primary_font = str(selected_font)

    machine.z_up = float(z_up)
    machine.z_down = float(z_down)
    machine.z_speed = float(z_speed)
    machine.feed_rate = float(feed_rate)
    # rapid_rate is optional for backwards compatibility.  When supplied it is
    # preserved verbatim -- no clamp and no "rapid_rate >= feed_rate" rewrite.
    if rapid_rate is not None:
        machine.rapid_rate = float(rapid_rate)
    machine.dwell_down_sec = max(0.0, float(dwell_down_sec))
    machine.dwell_up_sec = min(
        machine.dwell_up_sec, machine.dwell_down_sec or machine.dwell_up_sec
    )
    machine.flip_x = bool(flip_x) if flip_x is not None else machine.flip_x
    machine.flip_y = bool(flip_y) if flip_y is not None else machine.flip_y
    machine.swap_xy = bool(swap_xy) if swap_xy is not None else machine.swap_xy
    if page_origin is not None and str(page_origin).strip() != "":
        machine.page_origin = normalize_page_origin(page_origin)
    if origin_reference is not None and str(origin_reference).strip() != "":
        machine.origin_reference = normalize_origin_reference(origin_reference)
    if content_scale is not None:
        sc = float(content_scale)
        if not math.isfinite(sc) or sc <= 0.0:
            raise HTTPException(status_code=400, detail="等比例缩放倍率必须为有限正数")
        machine.content_scale = sc
    if config.handwriting.direct_print:
        # Direct print never applies a handwriting font: label it clearly.
        return config, machine, "原样直打（不换字体）"
    return config, machine, Path(config.fonts.primary_font).name


def _run_convert_task(
    task_id: str,
    job_dir: Path,
    pdf_path: Path,
    config: PipelineConfig,
    machine: MachineProfile,
    pages: Optional[Sequence[int]],
    font_name: str,
    manual_overlays: Optional[List[Dict[str, Any]]] = None,
    lazy_pages: bool = False,
    docx_path: Optional[Path] = None,
    source_display: Optional[str] = None,
) -> None:
    """Background thread: PDF conversion 0-70%, previews 70-100%.

    ``docx_path`` renders the uploaded Word document into ``pdf_path`` inside
    this thread (reported as the ``docx_convert`` progress stage) so the HTTP
    response returns immediately even for a ``.docx`` upload.
    """

    try:
        if docx_path is not None:
            _update_convert_task(
                task_id,
                status="running",
                percent=0.0,
                stage=DOCX_CONVERT_STAGE,
                message=DOCX_CONVERT_MESSAGE,
            )
            _render_docx_to_pdf(Path(docx_path), Path(pdf_path))
            rendered_pages = _pdf_page_count(Path(pdf_path))
            _update_convert_task(
                task_id,
                status="running",
                stage=DOCX_CONVERT_STAGE,
                **({"total_pages": rendered_pages} if rendered_pages else {}),
                message=(
                    f"DOCX 已转换为 {rendered_pages} 页标准 A4 PDF，正在解析页面元素…"
                ),
            )

        _update_convert_task(
            task_id,
            status="running",
            stage="init",
            message="后台转换已启动，正在加载 PDF 与字库…",
        )

        def on_convert(event: Dict[str, Any]) -> None:
            _update_convert_task(
                task_id,
                status="running",
                percent=float(event.get("percent", 0.0)),
                current_page=int(event.get("current_page", 0)),
                total_pages=int(event.get("total_pages", 0)),
                stage=str(event.get("stage", "")),
                message=str(event.get("message", "")),
            )

        def on_preview(
            result_index: int, total: int, page_number: int, phase: str
        ) -> None:
            total = max(1, int(total))
            finished = result_index + (1 if phase == "done" else 0)
            percent = 70.0 + 30.0 * finished / total
            if phase == "done" and finished >= total:
                # Reserve the last 0.1% for the preview index + task finalisation.
                percent = 99.9
            if phase == "start":
                message = (
                    f"第 {result_index + 1}/{total} 页 · "
                    "正在渲染 G-code 纸面与叠合预览…"
                )
            else:
                message = f"第 {result_index + 1}/{total} 页 · G-code 预览渲染完成"
            _update_convert_task(
                task_id,
                status="running",
                percent=percent,
                current_page=result_index + 1,
                total_pages=total,
                stage="preview",
                message=message,
                page_number=page_number,
            )

        target_pages = _resolve_target_pages(pdf_path, pages)
        if lazy_pages and len(target_pages) >= 2:
            # First-page-first: page 1 is converted right here (1-2 s), the rest
            # is registered as pending and pre-converted by a daemon thread.
            result = _run_lazy_convert_job(
                job_dir,
                pdf_path,
                config,
                machine,
                target_pages,
                convert_progress=on_convert,
                preview_progress=on_preview,
                manual_overlays=manual_overlays,
            )
            result["font"] = font_name
            if source_display:
                result["source_pdf"] = source_display
            first_page = int(target_pages[0])
            _update_convert_task(
                task_id,
                status="done",
                percent=100.0,
                current_page=1,
                total_pages=len(target_pages),
                stage="done",
                page_number=first_page,
                message=(
                    f"第 {first_page} 页已就绪（共 {len(target_pages)} 页）："
                    "其余页面正在后台预转换。"
                ),
                result=result,
                error=None,
            )
            return

        result = _run_convert_job(
            job_dir,
            pdf_path,
            config,
            machine,
            pages,
            convert_progress=on_convert,
            preview_progress=on_preview,
            manual_overlays=manual_overlays,
        )
        result["font"] = font_name
        if source_display:
            result["source_pdf"] = source_display
        page_total = len(result.get("pages") or [])
        _update_convert_task(
            task_id,
            status="done",
            percent=100.0,
            current_page=page_total,
            total_pages=page_total,
            stage="done",
            message=f"转换完成：共 {page_total} 页，预览已就绪。",
            result=result,
            error=None,
        )
    except Exception as exc:  # pragma: no cover - surfaced through the status API
        shutil.rmtree(job_dir, ignore_errors=True)
        _update_convert_task(
            task_id,
            status="error",
            stage="error",
            message=f"转换失败：{exc}",
            error=str(exc),
        )


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(_WEB_HTML)


@app.get("/api/health")
async def health() -> Dict[str, Any]:
    return {"ok": True, "service": "hybrid-pdf-plotter", "version": "4.0.0"}


@app.get("/api/fonts")
async def api_fonts() -> Dict[str, Any]:
    fonts = _font_catalog()
    return {
        "total": len(fonts),
        "default": fonts[0]["file"] if fonts else "",
        "fonts": fonts,
    }


# ---------------------------------------------------------------------------
# M6: custom background REST API (visual reference only, never G-code input)
# ---------------------------------------------------------------------------
@app.get("/api/background")
async def api_background_get() -> JSONResponse:
    with _BACKGROUND_LOCK:
        _ensure_background_state_loaded_locked()
        payload = _public_background_state_locked()
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.post("/api/background/upload")
async def api_background_upload(
    file: Optional[UploadFile] = File(default=None),
) -> JSONResponse:
    if file is None:
        raise HTTPException(status_code=400, detail="请选择要导入的背景图片或 PDF")
    filename = Path(str(file.filename or "")).name
    suffix = Path(filename).suffix.lower()
    if suffix not in BACKGROUND_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="仅支持 PNG / JPG / JPEG / WEBP / BMP / PDF 背景文件",
        )
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="背景文件为空")
    if len(data) > BACKGROUND_MAX_BYTES:
        raise HTTPException(status_code=400, detail="背景文件超过 30 MB 限制")
    try:
        png_bytes, natural_width, natural_height = await run_in_threadpool(
            _decode_background_upload, data, suffix
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    background_dir = _background_dir()
    background_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}.png"
    stored_path = background_dir / stored_name
    try:
        stored_path.write_bytes(png_bytes)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"背景文件保存失败: {exc}") from exc

    with _BACKGROUND_LOCK:
        _ensure_background_state_loaded_locked()
        previous = dict(_BACKGROUND_STATE)
        new_state = {
            "enabled": True,
            "bg_id": uuid.uuid4().hex,
            "filename": filename or "background.png",
            "stored_name": stored_name,
            "url": f"/files/_backgrounds/{stored_name}",
            "natural_width_px": int(natural_width),
            "natural_height_px": int(natural_height),
            "opacity": 0.55,
            "offset_x_mm": 0.0,
            "offset_y_mm": 0.0,
            # scale=1 means exactly the current paper width; offsets are
            # measured from the paper centre, so 0/0 is centred.
            "scale": 1.0,
            "scale_x": 1.0,
            "scale_y": 1.0,
            "fit_mode": "width",
        }
        _BACKGROUND_STATE.clear()
        _BACKGROUND_STATE.update(new_state)
        try:
            _persist_background_state_locked()
        except Exception as exc:
            _BACKGROUND_STATE.clear()
            _BACKGROUND_STATE.update(previous)
            _remove_stored_background_locked(stored_name)
            raise HTTPException(
                status_code=500, detail=f"背景状态保存失败: {exc}"
            ) from exc
        old_stored = previous.get("stored_name") or ""
        if old_stored and old_stored != stored_name:
            _remove_stored_background_locked(str(old_stored))
        payload = _public_background_state_locked()
    return JSONResponse(
        {"ok": True, "background": payload}, headers={"Cache-Control": "no-store"}
    )


@app.post("/api/background/transform")
async def api_background_transform(request: Request) -> JSONResponse:
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象") from None
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")

    with _BACKGROUND_LOCK:
        _ensure_background_state_loaded_locked()
        if not _public_background_state_locked()["has_background"]:
            raise HTTPException(status_code=404, detail="当前没有自定义背景")
        # Validate everything first, then commit atomically so a malformed
        # request can never half-apply a transform.
        changes: Dict[str, Any] = {}
        if "enabled" in data:
            changes["enabled"] = _background_truthy(data.get("enabled"))
        if "opacity" in data:
            opacity = _background_finite_float(data.get("opacity"), "opacity")
            if opacity < 0.0 or opacity > 1.0:
                raise HTTPException(status_code=400, detail="opacity 必须在 0.0 到 1.0 之间")
            changes["opacity"] = opacity
        for key in ("offset_x_mm", "offset_y_mm"):
            if key in data:
                changes[key] = _background_finite_float(data.get(key), key)
        has_scale_x = "scale_x" in data
        has_scale_y = "scale_y" in data
        if has_scale_x or has_scale_y:
            # Independent per-axis stretch.  No arbitrary upper bound: only
            # finite positive numbers are accepted.
            requested: Dict[str, float] = {}
            if has_scale_x:
                scale_x = _background_finite_float(data.get("scale_x"), "scale_x")
                if scale_x <= 0.0:
                    raise HTTPException(
                        status_code=400, detail="scale_x 必须为有限正数"
                    )
                requested["scale_x"] = scale_x
            if has_scale_y:
                scale_y = _background_finite_float(data.get("scale_y"), "scale_y")
                if scale_y <= 0.0:
                    raise HTTPException(
                        status_code=400, detail="scale_y 必须为有限正数"
                    )
                requested["scale_y"] = scale_y
            changes.update(requested)
            # Legacy mirror: ``scale`` always tracks ``scale_x``.
            if has_scale_x:
                changes["scale"] = requested["scale_x"]
        elif "scale" in data:
            # Backward compatible path: the old uniform ``scale`` updates the
            # compatibility field and both independent axes.
            scale = _background_finite_float(data.get("scale"), "scale")
            if scale <= 0.0:
                raise HTTPException(status_code=400, detail="scale 必须为有限正数")
            changes["scale"] = scale
            changes["scale_x"] = scale
            changes["scale_y"] = scale
        if "fit_mode" in data:
            fit_mode = str(data.get("fit_mode") or "").strip().lower()
            if fit_mode not in BACKGROUND_FIT_MODES:
                raise HTTPException(
                    status_code=400,
                    detail="fit_mode 必须是 contain / width / cover / stretch / custom",
                )
            changes["fit_mode"] = fit_mode
        _BACKGROUND_STATE.update(changes)
        try:
            _persist_background_state_locked()
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"背景状态保存失败: {exc}"
            ) from exc
        payload = _public_background_state_locked()
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.delete("/api/background")
async def api_background_delete() -> JSONResponse:
    with _BACKGROUND_LOCK:
        _ensure_background_state_loaded_locked()
        stored_name = str(_BACKGROUND_STATE.get("stored_name") or "")
        _BACKGROUND_STATE.clear()
        _BACKGROUND_STATE.update(_default_background_state())
        try:
            _persist_background_state_locked()
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"背景状态保存失败: {exc}"
            ) from exc
        _remove_stored_background_locked(stored_name)
        payload = _public_background_state_locked()
    return JSONResponse(
        {"ok": True, "deleted": True, "background": payload},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/files/_backgrounds/{stored_name}")
async def api_background_file(stored_name: str) -> FileResponse:
    """Serve one stored background with strict basename + containment checks."""

    if (
        not BACKGROUND_SAFE_NAME.fullmatch(stored_name)
        or stored_name in {"state.json", "state.json.tmp"}
        or stored_name.endswith(".tmp")
    ):
        raise HTTPException(status_code=404, detail="背景文件不存在")
    base = _background_dir().resolve()
    target = (base / stored_name).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise HTTPException(status_code=404, detail="背景文件不存在") from None
    if not target.is_file():
        raise HTTPException(status_code=404, detail="背景文件不存在")
    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(
        target,
        media_type=media_type,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@app.post("/api/convert")
async def api_convert(
    pdf: Optional[UploadFile] = File(default=None),
    sample: str = Form(default="false"),
    font: str = Form(default=""),
    pages: str = Form(default=""),
    remove_dashed: str = Form(default="true"),
    remove_light: str = Form(default="true"),
    remove_footer: str = Form(default="true"),
    remove_placeholders: str = Form(default="false"),
    jitter: float = Form(default=0.35),
    char_spacing: float = Form(default=1.15),
    cjk_min_advance: float = Form(default=0.85),
    z_up: float = Form(default=0.0),
    z_down: float = Form(default=2.0),
    z_speed: float = Form(default=5000.0),
    feed_rate: float = Form(default=3000.0),
    rapid_rate: Optional[float] = Form(default=None),
    dwell_down_sec: float = Form(default=0.06),
    flip_x: Optional[bool] = Form(default=None),
    flip_y: Optional[bool] = Form(default=None),
    swap_xy: Optional[bool] = Form(default=None),
    page_origin: Optional[str] = Form(default=None),
    origin_reference: Optional[str] = Form(default=None),
    content_scale: Optional[float] = Form(default=None),
    manual_overlays: str = Form(default=""),
    direct_print: bool = Form(default=False),
) -> JSONResponse:
    use_sample = _truthy(sample)
    if pdf is None and not use_sample:
        raise HTTPException(
            status_code=400, detail="请上传 PDF / DOCX，或勾选使用内置示例 PDF"
        )
    source_display = ""
    docx_path: Optional[Path] = None
    if not use_sample and pdf is not None:
        # Rejects legacy .doc and every other extension with a friendly 400.
        _upload_suffix(pdf.filename)
        source_display = Path(pdf.filename or "input.pdf").name

    page_numbers = _validate_convert_options(
        pages, z_up, z_down, z_speed, feed_rate, rapid_rate
    )
    page_origin = _validated_page_origin(page_origin)
    origin_reference = _validated_origin_reference(origin_reference)
    overlays = _parse_manual_overlays(manual_overlays)

    job_dir = _job_dir("job")
    try:
        if use_sample:
            if not SAMPLE_PDF.is_file():
                raise HTTPException(status_code=404, detail="内置示例 PDF 不存在")
            pdf_path = SAMPLE_PDF
            source_display = source_display or SAMPLE_PDF.name
        else:
            assert pdf is not None
            pdf_path, docx_path, source_display = await _stage_upload_document(
                pdf, job_dir
            )

        config, machine, font_name = _build_convert_form(
            remove_dashed=remove_dashed,
            remove_light=remove_light,
            remove_footer=remove_footer,
            remove_placeholders=remove_placeholders,
            jitter=jitter,
            char_spacing=char_spacing,
            cjk_min_advance=cjk_min_advance,
            font=font,
            z_up=z_up,
            z_down=z_down,
            z_speed=z_speed,
            feed_rate=feed_rate,
            rapid_rate=rapid_rate,
            dwell_down_sec=dwell_down_sec,
            direct_print=direct_print,
            flip_x=flip_x,
            flip_y=flip_y,
            swap_xy=swap_xy,
            page_origin=page_origin,
            origin_reference=origin_reference,
            content_scale=content_scale,
        )

        if docx_path is not None:
            # Synchronous API: convert now so a corrupt .docx answers 400.
            try:
                _render_docx_to_pdf(docx_path, pdf_path)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        result = await run_in_threadpool(
            _run_convert_job,
            job_dir,
            pdf_path,
            config,
            machine,
            page_numbers,
            None,
            None,
            overlays,
        )
        result["font"] = font_name
        if source_display:
            # Show the operator's original file name (e.g. ``report.docx``).
            result["source_pdf"] = source_display
        return JSONResponse(result)
    except HTTPException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except Exception as exc:  # pragma: no cover - surfaced to the UI
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"转换失败: {exc}") from exc


@app.post("/api/convert_async")
async def api_convert_async(
    pdf: Optional[UploadFile] = File(default=None),
    sample: str = Form(default="false"),
    font: str = Form(default=""),
    pages: str = Form(default=""),
    remove_dashed: str = Form(default="true"),
    remove_light: str = Form(default="true"),
    remove_footer: str = Form(default="true"),
    remove_placeholders: str = Form(default="false"),
    jitter: float = Form(default=0.35),
    char_spacing: float = Form(default=1.15),
    cjk_min_advance: float = Form(default=0.85),
    z_up: float = Form(default=0.0),
    z_down: float = Form(default=2.0),
    z_speed: float = Form(default=5000.0),
    feed_rate: float = Form(default=3000.0),
    rapid_rate: Optional[float] = Form(default=None),
    dwell_down_sec: float = Form(default=0.06),
    flip_x: Optional[bool] = Form(default=None),
    flip_y: Optional[bool] = Form(default=None),
    swap_xy: Optional[bool] = Form(default=None),
    page_origin: Optional[str] = Form(default=None),
    origin_reference: Optional[str] = Form(default=None),
    content_scale: Optional[float] = Form(default=None),
    manual_overlays: str = Form(default=""),
    lazy_pages: bool = Form(default=False),
    direct_print: bool = Form(default=False),
) -> JSONResponse:
    """Queue the exact same conversion as ``POST /api/convert`` in a thread.

    Uploads may be ``.pdf`` or ``.docx``: a Word document is rendered to
    ``job_dir/input.pdf`` inside this worker thread (progress stage
    ``docx_convert``) and every PDF feature then applies unchanged.

    The synchronous endpoint above is untouched; this one returns immediately
    with a ``task_id`` that ``GET /api/convert_status/{task_id}`` can poll.

    ``lazy_pages=true`` enables the first-page-first mode: multi-page PDFs open
    page 1 in 1-2 s while the remaining pages are pre-converted in the
    background and can be pulled on demand via
    ``POST /api/job/{job_id}/ensure_page/{page}``.

    ``direct_print=true`` enables 原样直打（不换字体）: the PDF / DOCX keeps its
    original glyphs (no ``.tfont`` handwriting substitution) and every text span
    is monolinised in place from a high-resolution render of the source page.
    """

    use_sample = _truthy(sample)
    if pdf is None and not use_sample:
        raise HTTPException(
            status_code=400, detail="请上传 PDF / DOCX，或勾选使用内置示例 PDF"
        )
    source_display = ""
    docx_path: Optional[Path] = None
    if not use_sample and pdf is not None:
        # Rejects legacy .doc and every other extension with a friendly 400.
        _upload_suffix(pdf.filename)
        source_display = Path(pdf.filename or "input.pdf").name

    page_numbers = _validate_convert_options(
        pages, z_up, z_down, z_speed, feed_rate, rapid_rate
    )
    page_origin = _validated_page_origin(page_origin)
    origin_reference = _validated_origin_reference(origin_reference)
    overlays = _parse_manual_overlays(manual_overlays)

    job_dir = _job_dir("job")
    try:
        if use_sample:
            if not SAMPLE_PDF.is_file():
                raise HTTPException(status_code=404, detail="内置示例 PDF 不存在")
            pdf_path = SAMPLE_PDF
            source_display = source_display or SAMPLE_PDF.name
        else:
            assert pdf is not None
            pdf_path, docx_path, source_display = await _stage_upload_document(
                pdf, job_dir
            )

        config, machine, font_name = _build_convert_form(
            remove_dashed=remove_dashed,
            remove_light=remove_light,
            remove_footer=remove_footer,
            remove_placeholders=remove_placeholders,
            jitter=jitter,
            char_spacing=char_spacing,
            cjk_min_advance=cjk_min_advance,
            font=font,
            z_up=z_up,
            z_down=z_down,
            z_speed=z_speed,
            feed_rate=feed_rate,
            rapid_rate=rapid_rate,
            dwell_down_sec=dwell_down_sec,
            direct_print=direct_print,
            flip_x=flip_x,
            flip_y=flip_y,
            swap_xy=swap_xy,
            page_origin=page_origin,
            origin_reference=origin_reference,
            content_scale=content_scale,
        )

        task_id = _new_convert_task(
            job_dir.name,
            len(page_numbers)
            if page_numbers
            else (0 if docx_path is not None else _pdf_page_count(pdf_path)),
        )
        thread = threading.Thread(
            target=_run_convert_task,
            args=(
                task_id,
                job_dir,
                pdf_path,
                config,
                machine,
                page_numbers,
                font_name,
                overlays,
            ),
            kwargs={
                "lazy_pages": bool(lazy_pages),
                # A .docx upload renders inside the worker thread so the HTTP
                # reply stays instant; the progress bar shows docx_convert.
                "docx_path": docx_path,
                "source_display": source_display or pdf_path.name,
            },
            name=f"convert-{task_id[:8]}",
            daemon=True,
        )
        thread.start()
        return JSONResponse(
            {"task_id": task_id, "job_id": job_dir.name, "status": "queued"}
        )
    except HTTPException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except Exception as exc:  # pragma: no cover - surfaced through the status API
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"转换任务创建失败: {exc}") from exc


@app.get("/api/convert_status/{task_id}")
async def api_convert_status(task_id: str) -> JSONResponse:
    """Return live progress for an async conversion task."""

    snapshot = _snapshot_convert_task(task_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="转换任务不存在或已过期")
    return JSONResponse(snapshot)


@app.post("/api/calibrate")
async def api_calibrate(
    z_up: float = Form(default=0.0),
    z_down: float = Form(default=2.0),
    z_speed: float = Form(default=5000.0),
    feed_rate: float = Form(default=3000.0),
    rapid_rate: Optional[float] = Form(default=None),
    dwell_down_sec: float = Form(default=0.06),
    flip_x: Optional[bool] = Form(default=None),
    flip_y: Optional[bool] = Form(default=None),
    swap_xy: Optional[bool] = Form(default=None),
    page_origin: Optional[str] = Form(default=None),
    origin_reference: Optional[str] = Form(default=None),
    content_scale: Optional[float] = Form(default=None),
) -> JSONResponse:
    if abs(float(z_down) - float(z_up)) < 1e-9:
        raise HTTPException(status_code=400, detail="z_up 与 z_down 不能相同")
    if not _is_positive_speed(z_speed) or not _is_positive_speed(feed_rate):
        raise HTTPException(status_code=400, detail="Z 速度与绘制进给必须为有限正数")
    if rapid_rate is not None and not _is_positive_speed(rapid_rate):
        raise HTTPException(status_code=400, detail="空跑速度必须为有限正数")
    job_dir = _job_dir("calibration")
    machine = load_machine_profile()
    machine.z_up = float(z_up)
    machine.z_down = float(z_down)
    machine.z_speed = float(z_speed)
    machine.feed_rate = float(feed_rate)
    if rapid_rate is not None:
        machine.rapid_rate = float(rapid_rate)
    machine.dwell_down_sec = max(0.0, float(dwell_down_sec))
    if flip_x is not None:
        machine.flip_x = bool(flip_x)
    if flip_y is not None:
        machine.flip_y = bool(flip_y)
    if swap_xy is not None:
        machine.swap_xy = bool(swap_xy)
    if page_origin is not None and str(page_origin).strip() != "":
        try:
            machine.page_origin = normalize_page_origin(page_origin)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if origin_reference is not None and str(origin_reference).strip() != "":
        try:
            machine.origin_reference = normalize_origin_reference(origin_reference)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if content_scale is not None:
        sc = float(content_scale)
        if not math.isfinite(sc) or sc <= 0.0:
            raise HTTPException(status_code=400, detail="等比例缩放倍率必须为有限正数")
        machine.content_scale = sc
    try:
        result = await run_in_threadpool(build_calibration_card, machine, job_dir)
        _register_job(
            job_dir.name,
            [
                {
                    "page": 1,
                    "label": "calibration_card",
                    "gcode_path": str(result.gcode_path),
                    "stats_path": str(result.stats_path),
                    "layers_path": str(result.layers_path) if result.layers_path else "",
                    "width_mm": round(float(result.simulation.page_width_mm), 4),
                    "height_mm": round(float(result.simulation.page_height_mm), 4),
                    "bounds": dict(result.simulation.metrics.get("bounds_xy", {})),
                    "ink_bounds": dict(result.simulation.metrics.get("ink_bounds", {})),
                    "estimated_sec": float(
                        result.simulation.metrics.get("estimated_time_sec", 0.0)
                    ),
                }
            ],
            machine=machine,
            source_pdf="calibration card",
            kind="calibration",
            index_path=job_dir / "index.html",
        )
        return JSONResponse(
            {
                "ok": True,
                "job": job_dir.name,
                "metrics": result.simulation.metrics,
                "files": {
                    "gcode": _file_url(job_dir.name, result.gcode_path),
                    "paper": _file_url(job_dir.name, result.paper_png),
                    "toolpath": _file_url(job_dir.name, result.toolpath_png),
                    "html": _file_url(job_dir.name, result.html_path),
                    "stats": _file_url(job_dir.name, result.stats_path),
                },
            }
        )
    except Exception as exc:  # pragma: no cover
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"校准卡生成失败: {exc}") from exc


# ---------------------------------------------------------------------------
# Milestone 8: instant page-space re-mapping (origin / flips / swap)
# ---------------------------------------------------------------------------
def _machine_from_state(state: Optional[Dict[str, Any]]) -> MachineProfile:
    """Rebuild a :class:`MachineProfile` from a registry snapshot."""

    machine = MachineProfile()
    if not isinstance(state, dict):
        return machine
    for field_name in machine.__dataclass_fields__:  # type: ignore[attr-defined]
        if field_name in {"page_origin", "origin_reference", "origin_box"} or field_name not in state:
            continue
        value = state[field_name]
        current = getattr(machine, field_name)
        try:
            if isinstance(current, bool):
                value = bool(value)
            elif isinstance(current, float):
                value = float(value)
            elif isinstance(current, int):
                value = int(value)
            elif isinstance(current, str):
                value = str(value)
        except (TypeError, ValueError):
            continue
        setattr(machine, field_name, value)
    origin = state.get("page_origin")
    if origin:
        machine.page_origin = normalize_page_origin(origin)
    origin_ref = state.get("origin_reference")
    if origin_ref:
        machine.origin_reference = normalize_origin_reference(origin_ref)
    return machine


def _apply_remap_payload(machine: MachineProfile, data: Dict[str, Any]) -> MachineProfile:
    """Overlay the request's axes (and optional speed/Z knobs) on ``machine``."""

    axes = _axes_payload(data)
    if axes.get("page_origin"):
        try:
            machine.page_origin = normalize_page_origin(axes["page_origin"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if axes.get("origin_reference"):
        try:
            machine.origin_reference = normalize_origin_reference(
                axes["origin_reference"]
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    machine.origin_box = None
    for key in ("flip_x", "flip_y", "swap_xy"):
        if axes.get(key) is not None:
            setattr(machine, key, bool(axes[key]))

    for key in (
        "z_up",
        "z_down",
        "z_speed",
        "feed_rate",
        "rapid_rate",
        "dwell_down_sec",
        "dwell_up_sec",
        "offset_x_mm",
        "offset_y_mm",
        "content_scale",
    ):
        value = _optional_float(data, key)
        if value is not None:
            if key == "content_scale" and (not math.isfinite(value) or value <= 0.0):
                raise HTTPException(status_code=400, detail="等比例缩放倍率必须为有限正数")
            setattr(machine, key, value)

    if abs(float(machine.z_down) - float(machine.z_up)) < 1e-9:
        raise HTTPException(status_code=400, detail="z_up 与 z_down 不能相同")
    if not (
        _is_positive_speed(machine.z_speed)
        and _is_positive_speed(machine.feed_rate)
        and _is_positive_speed(machine.rapid_rate)
    ):
        raise HTTPException(status_code=400, detail="Z 速度、绘制进给与空跑速度必须为有限正数")
    return machine


def _job_directory(job_id: str) -> Path:
    """Resolve ``output/web/<job_id>`` while refusing path traversal."""

    root = Path(WEB_OUTPUT).resolve()
    candidate = (root / str(job_id)).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail="非法任务 ID") from None
    if not candidate.is_dir():
        raise HTTPException(status_code=404, detail=f"任务输出目录不存在：{job_id}")
    return candidate


def _versioned_url(job: str, path: Path, stamp: int) -> str:
    return f"{_file_url(job, path)}?v={stamp}"


def _merge_page_stats(
    stats_path: Path,
    generator_stats: Dict[str, Any],
    *,
    layers_path: str,
) -> None:
    """Refresh geometry keys in an existing page stats JSON, keep pipeline info."""

    existing: Dict[str, Any] = {}
    if stats_path.is_file():
        try:
            loaded = json.loads(stats_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}
    existing.update(generator_stats)
    existing["layers_path"] = str(layers_path)
    stats_path.parent.mkdir(parents=True, exist_ok=True)
    stats_path.write_text(
        json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _remap_job_pages(
    job_id: str,
    job: Dict[str, Any],
    machine: MachineProfile,
) -> Dict[str, Any]:
    """Regenerate every page's G-code + previews from cached page polylines."""

    job_dir = _job_directory(job_id)
    stamp = int(time.time() * 1000)
    pages = list(job.get("pages") or [])
    if not pages:
        raise HTTPException(status_code=400, detail="该任务没有可重映射的页面")

    source_pdf_name = str(job.get("source_pdf") or "")
    pdf_path = Path(str(job.get("pdf_path"))) if job.get("pdf_path") else None
    if pdf_path is not None and not pdf_path.is_file():
        pdf_path = None
    kind = str(job.get("kind") or "")
    generator = GCodeGenerator(machine)
    previewer = GCodePreviewer(machine)

    registry_pages: List[Dict[str, Any]] = []
    payload_pages: List[Dict[str, Any]] = []
    index_pages: List[Dict[str, Any]] = []

    for page in pages:
        number = int(page.get("page", 1))
        label = str(page.get("label") or f"page_{number:02d}")
        layers_path = str(page.get("layers_path") or "").strip()
        if not layers_path:
            legacy_path = job_dir / f"{label}_layers.json"
            layers_path = str(legacy_path) if legacy_path.is_file() else ""
        if not layers_path or not Path(layers_path).is_file():
            if bool(page.get("ready", True)) is False and not str(
                page.get("gcode_path") or ""
            ):
                # Lazy pending page: keep it pending instead of failing the
                # whole axis re-map for pages the user has not opened yet.
                registry_pages.append(dict(page))
                existing = (job.get("payload_pages") or {}).get(number)
                if isinstance(existing, dict) and existing:
                    payload_pages.append(dict(existing))
                index_pages.append({"page": number, "label": label, "stats": {}})
                continue
            raise HTTPException(
                status_code=409,
                detail=(
                    f"第 {number} 页缺少页面折线缓存（{label}_layers.json），"
                    "无法即时重映射；请重新生成该任务。"
                ),
            )
        layers = load_layers_json(layers_path)

        gcode_path = Path(
            str(page.get("gcode_path") or (job_dir / f"{label}.gcode"))
        )
        stats_path = Path(
            str(page.get("stats_path") or (job_dir / f"{label}_stats.json"))
        )
        previous_stats: Dict[str, Any] = {}
        if stats_path.is_file():
            try:
                loaded = json.loads(stats_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    previous_stats = loaded
            except Exception:
                previous_stats = {}
        used_fonts = previous_stats.get("fonts_used")
        generator_stats = generator.generate(
            layers,
            gcode_path,
            source_pdf=source_pdf_name,
            page_number=number,
            used_fonts=list(used_fonts) if isinstance(used_fonts, list) else None,
        )
        _merge_page_stats(stats_path, generator_stats, layers_path=layers_path)

        width_mm = float(page.get("width_mm") or 210.0)
        height_mm = float(page.get("height_mm") or 297.0)
        sim, paths = previewer.preview_file(
            gcode_path,
            job_dir,
            pdf_path=pdf_path if kind == "pdf" else None,
            pdf_page=number if kind == "pdf" else None,
            stem=label,
            page_width_mm=width_mm,
            page_height_mm=height_mm,
            write_overlay=True,
            write_html=True,
            write_stats=True,
        )

        new_page = {
            "page": number,
            "label": label,
            "gcode_path": str(gcode_path),
            "stats_path": str(stats_path),
            "layers_path": layers_path,
            "elements_path": str(page.get("elements_path") or ""),
            "width_mm": round(width_mm, 4),
            "height_mm": round(height_mm, 4),
            "bounds": dict(sim.metrics.get("bounds_xy", {})),
            "ink_bounds": dict(sim.metrics.get("ink_bounds", {})),
            "estimated_sec": float(sim.metrics.get("estimated_time_sec", 0.0)),
        }
        registry_pages.append(new_page)

        svg_path = job_dir / f"{label}.svg"
        payload_pages.append(
            {
                "page": number,
                "width_mm": new_page["width_mm"],
                "height_mm": new_page["height_mm"],
                "stats": sim.metrics,
                "generator_stats": generator_stats,
                "files": {
                    "paper": _versioned_url(job_id, paths["paper"], stamp),
                    "overlay": _versioned_url(job_id, paths["overlay"], stamp),
                    "toolpath": _versioned_url(job_id, paths["toolpath"], stamp),
                    "html": _versioned_url(job_id, paths["html"], stamp),
                    "gcode": _versioned_url(job_id, gcode_path, stamp),
                    "svg": _versioned_url(job_id, svg_path, stamp)
                    if svg_path.is_file()
                    else "",
                    "stats": _versioned_url(job_id, paths.get("stats", stats_path), stamp),
                },
            }
        )
        index_pages.append({"page": number, "label": label, "stats": sim.metrics})

    index_path = build_preview_index(
        job_dir,
        index_pages,
        source_pdf=source_pdf_name,
        title=f"Hybrid PDF Plotter · {job_id} · 重新映射后预览",
    )
    _update_registered_job(job_id, registry_pages, machine, payload_pages)
    return {
        "ok": True,
        "job": job_id,
        "pages": payload_pages,
        "index_url": _versioned_url(job_id, index_path, stamp),
        "machine": _machine_profile_dict(machine),
        "axis_status": machine.axis_status,
        "page_origin": machine.page_origin,
        "origin_reference": machine.origin_reference,
        "flip_x": bool(machine.flip_x),
        "flip_y": bool(machine.flip_y),
        "swap_xy": bool(machine.swap_xy),
        "version": stamp,
        "message": (
            f"刀路已按新轴向即时重映射：{machine.axis_status}，"
            "G-code 与全部预览图已刷新。"
        ),
    }


@app.post("/api/job/remap_axes")
async def api_job_remap_axes(request: Request) -> JSONResponse:
    """Re-map an existing job without re-parsing the PDF / formulas / images.

    Body: ``job_id``, ``page_origin``, ``origin_reference``, ``flip_x``,
    ``flip_y``, ``swap_xy`` and optionally ``z_up`` / ``z_down`` / ``z_speed`` /
    ``feed_rate`` / ``rapid_rate`` / ``dwell_down_sec``.
    """

    data = await _request_payload(request)
    job_id = str(data.get("job_id") or "").strip()
    if not job_id:
        raise HTTPException(status_code=400, detail="job_id 不能为空")
    job = _get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务不存在或已过期：{job_id}")
    if _sender.status.value == "RUNNING":
        raise HTTPException(
            status_code=409,
            detail="作业正在运行，禁止中途重映射刀路；请先暂停或急停",
        )
    machine = _apply_remap_payload(_machine_from_state(job.get("machine")), data)
    try:
        result = await run_in_threadpool(_remap_job_pages, job_id, job, machine)
    except HTTPException:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        raise HTTPException(status_code=500, detail=f"刀路重映射失败: {exc}") from exc
    return JSONResponse(result)


def _read_page_elements(job_dir: Path, page_number: int) -> Dict[str, Any]:
    elements_path = job_dir / f"page_{int(page_number):02d}_elements.json"
    if not elements_path.is_file():
        return {"page": int(page_number), "elements": []}
    try:
        loaded = json.loads(elements_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return loaded
    except Exception:
        pass
    return {"page": int(page_number), "elements": []}


def _update_job_page_elements(
    job_id: str,
    job: Dict[str, Any],
    page_number: int,
    overrides: Dict[str, Dict[str, Any]],
    machine: MachineProfile,
) -> Dict[str, Any]:
    """Re-render one PDF page with updated per-element selection & font sizes."""

    if str(job.get("kind") or "") != "pdf":
        raise HTTPException(status_code=400, detail="仅 PDF 转换任务支持逐元素编辑")
    pdf_path = Path(str(job.get("pdf_path") or ""))
    if not pdf_path.is_file():
        raise HTTPException(status_code=404, detail="源 PDF 文件不存在，无法重新编辑元素")

    job_dir = _job_directory(job_id)
    pages = list(job.get("pages") or [])
    page_idx = next(
        (i for i, item in enumerate(pages) if int(item.get("page", -1)) == page_number),
        -1,
    )
    if page_idx < 0:
        raise HTTPException(status_code=404, detail=f"任务 {job_id} 中不存在第 {page_number} 页")

    config = job.get("config")
    if not isinstance(config, PipelineConfig):
        config = load_pipeline_config()
    manual_overlays = list(job.get("manual_overlays") or [])

    all_overrides = dict(job.get("element_overrides") or {})
    cleaned_overrides: Dict[str, Dict[str, Any]] = {}
    for eid, spec in (overrides or {}).items():
        if not isinstance(spec, dict):
            continue
        entry: Dict[str, Any] = {}
        if "enabled" in spec:
            entry["enabled"] = bool(spec["enabled"])
        if spec.get("font_size_mm") not in (None, ""):
            val = float(spec["font_size_mm"])
            if not (math.isfinite(val) and val > 0):
                raise HTTPException(status_code=400, detail=f"元素 {eid} 的字号必须为正数")
            entry["font_size_mm"] = val
        if spec.get("scale") not in (None, ""):
            sc = float(spec["scale"])
            if not (math.isfinite(sc) and sc > 0):
                raise HTTPException(status_code=400, detail=f"元素 {eid} 的缩放倍率必须为正数")
            entry["scale"] = sc
        if "text" in spec and spec["text"] is not None:
            entry["text"] = str(spec["text"])
        if spec.get("dx_mm") not in (None, ""):
            entry["dx_mm"] = float(spec["dx_mm"])
        if spec.get("dy_mm") not in (None, ""):
            entry["dy_mm"] = float(spec["dy_mm"])
        if entry:
            cleaned_overrides[str(eid)] = entry
    all_overrides[int(page_number)] = cleaned_overrides

    results = convert_pdf(
        pdf_path,
        job_dir,
        config,
        machine,
        pages=[int(page_number)],
        manual_overlays=manual_overlays,
        element_overrides=all_overrides,
    )
    if not results:
        raise HTTPException(status_code=500, detail="单页元素重算未生成页面结果")
    result = results[0]

    stamp = int(time.time() * 1000)
    stem = f"page_{result.page_number:02d}"
    previewer = GCodePreviewer(machine)
    sim, paths = previewer.preview_file(
        result.gcode_path,
        job_dir,
        pdf_path=pdf_path,
        pdf_page=result.page_number,
        stem=stem,
        write_overlay=True,
        write_html=True,
        write_stats=True,
    )

    updated_reg_page = {
        "page": int(result.page_number),
        "label": stem,
        "gcode_path": str(result.gcode_path),
        "stats_path": str(result.stats_path) if result.stats_path else "",
        "layers_path": str(result.layers_path) if result.layers_path else "",
        "elements_path": str(result.stats.get("elements_path") or ""),
        "width_mm": round(float(result.width_mm), 4),
        "height_mm": round(float(result.height_mm), 4),
        "bounds": dict(sim.metrics.get("bounds_xy", {})),
        "ink_bounds": dict(sim.metrics.get("ink_bounds", {})),
        "estimated_sec": float(sim.metrics.get("estimated_time_sec", 0.0)),
        "ready": True,
        "status": "ready",
    }
    pages[page_idx] = updated_reg_page

    with _JOB_LOCK:
        stored = _JOB_REGISTRY.get(str(job_id))
        if stored is not None:
            stored["pages"] = list(pages)
            stored["machine"] = _machine_profile_dict(machine)
            stored["element_overrides"] = all_overrides
            stored["updated"] = datetime.now().isoformat(timespec="seconds")

    index_pages: List[Dict[str, Any]] = []
    for item in pages:
        pno = int(item.get("page", 1))
        lbl = str(item.get("label") or f"page_{pno:02d}")
        if pno == int(page_number):
            p_stats = sim.metrics
        else:
            sim_json = job_dir / f"{lbl}_sim_stats.json"
            p_stats = {}
            if sim_json.is_file():
                try:
                    p_stats = json.loads(sim_json.read_text(encoding="utf-8")).get("metrics", {})
                except Exception:
                    p_stats = {}
        index_pages.append({"page": pno, "label": lbl, "stats": p_stats})
    index_path = build_preview_index(
        job_dir,
        index_pages,
        source_pdf=str(job.get("source_pdf") or pdf_path.name),
        title=f"Hybrid PDF Plotter · {job_id} · 元素编辑后预览",
    )

    page_payload = {
        "page": int(result.page_number),
        "width_mm": result.width_mm,
        "height_mm": result.height_mm,
        "stats": sim.metrics,
        "generator_stats": result.stats,
        "files": {
            "paper": _versioned_url(job_id, paths["paper"], stamp),
            "overlay": _versioned_url(job_id, paths["overlay"], stamp),
            "toolpath": _versioned_url(job_id, paths["toolpath"], stamp),
            "html": _versioned_url(job_id, paths["html"], stamp),
            "gcode": _versioned_url(job_id, result.gcode_path, stamp),
            "svg": _versioned_url(job_id, result.svg_path, stamp)
            if result.svg_path
            else "",
            "stats": _versioned_url(job_id, paths.get("stats", result.stats_path), stamp),
        },
    }
    elements_doc = _read_page_elements(job_dir, page_number)
    return {
        "ok": True,
        "job": job_id,
        "page": int(page_number),
        "page_data": page_payload,
        "elements": elements_doc.get("elements", []),
        "index_url": _versioned_url(job_id, index_path, stamp),
        "version": stamp,
        "message": f"第 {page_number} 页元素修改已生效，SVG / G-code 与预览已刷新。",
    }


@app.get("/api/job/{job_id}/elements")
async def api_job_elements(job_id: str, page: int = 1) -> JSONResponse:
    """Return all editable elements (text / formula / vector / image) for a PDF page."""

    job = _get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务不存在或已过期：{job_id}")
    # A lazily-pending page must be parsed before its elements can be listed.
    await _ensure_pending_job_page(job_id, job, int(page))
    job_dir = _job_directory(job_id)
    doc = _read_page_elements(job_dir, int(page))
    return JSONResponse(
        {
            "ok": True,
            "job": job_id,
            "kind": job.get("kind", ""),
            "page": int(page),
            "width_mm": doc.get("width_mm"),
            "height_mm": doc.get("height_mm"),
            "elements": doc.get("elements", []),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/job/{job_id}/ensure_page/{page_number}")
async def api_job_ensure_page(job_id: str, page_number: int) -> JSONResponse:
    """Convert + preview one lazily-pending page on demand (priority parse)."""

    payload = await run_in_threadpool(_ensure_job_page_ready, job_id, int(page_number))
    job = _get_job(job_id) or {}
    return JSONResponse(
        {
            "ok": True,
            "job": job_id,
            "page": payload,
            "ready_pages": [int(p) for p in (job.get("ready_pages") or [])],
            "pending_pages": [int(p) for p in (job.get("pending_pages") or [])],
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/job/{job_id}/pages_status")
async def api_job_pages_status(job_id: str) -> JSONResponse:
    """Lightweight per-page readiness so the UI can reflect background progress."""

    job = _get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务不存在或已过期：{job_id}")
    ready = [int(p) for p in (job.get("ready_pages") or [])]
    pending = [int(p) for p in (job.get("pending_pages") or [])]
    payloads = job.get("payload_pages") or {}
    pages: Dict[str, Any] = {}
    for item in job.get("pages") or []:
        number = int(item.get("page", -1))
        if number <= 0:
            continue
        if number in pending and number not in ready:
            pages[str(number)] = {
                "page": number,
                "ready": False,
                "status": "pending",
            }
            continue
        payload = payloads.get(number)
        pages[str(number)] = (
            dict(payload)
            if isinstance(payload, dict) and payload
            else {"page": number, "ready": True, "status": "ready"}
        )
    return JSONResponse(
        {
            "ok": True,
            "job": job_id,
            "total_pages": int(job.get("total_pages") or len(pages)),
            "lazy_pages": bool(job.get("lazy_pages")),
            "ready_pages": ready,
            "pending_pages": pending,
            "pages": pages,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/job/update_elements")
async def api_job_update_elements(request: Request) -> JSONResponse:
    """Apply per-element enable/disable and individual font-size edits on one PDF page."""

    data = await _request_payload(request)
    job_id = str(data.get("job_id") or "").strip()
    if not job_id:
        raise HTTPException(status_code=400, detail="job_id 不能为空")
    job = _get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务不存在或已过期：{job_id}")
    if _sender.status.value == "RUNNING":
        raise HTTPException(status_code=409, detail="作业正在运行，请先暂停或急停后再编辑元素")
    try:
        page_number = int(data.get("page", 1))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="page 必须是页码整数") from None
    overrides = data.get("overrides")
    if overrides is None:
        overrides = {}
    if not isinstance(overrides, dict):
        raise HTTPException(status_code=400, detail="overrides 必须是字典对象")
    machine = _apply_remap_payload(_machine_from_state(job.get("machine")), data)
    try:
        result = await run_in_threadpool(
            _update_job_page_elements, job_id, job, page_number, overrides, machine
        )
    except HTTPException:
        raise
    except Exception as exc:  # pragma: no cover
        raise HTTPException(status_code=500, detail=f"元素编辑重算失败: {exc}") from exc
    return JSONResponse(result)


# ---------------------------------------------------------------------------
# Milestone 5: persistent machine profile + manual text editor
# ---------------------------------------------------------------------------
@app.get("/api/machine_profile")
async def api_machine_profile_get() -> Dict[str, Any]:
    machine = MachineProfile.load(MACHINE_PROFILE_PATH)
    return {
        "ok": True,
        "profile": _machine_profile_dict(machine),
        "path": str(MACHINE_PROFILE_PATH),
    }


@app.post("/api/machine_profile")
async def api_machine_profile_post(request: Request) -> Dict[str, Any]:
    """Persist Z-axis / speed / flip settings as the new default profile.

    After the YAML write the live :data:`_sender` is refreshed as well (Z axis,
    speeds and axis mapping), so the machine settings panel is always the
    single source of truth.  A ``RUNNING`` job is never re-mapped mid-page;
    the file is still saved in that case.
    """

    data = await _request_payload(request)
    machine = _machine_from_payload(data, MACHINE_PROFILE_PATH)
    try:
        saved = await run_in_threadpool(save_machine_profile, machine, MACHINE_PROFILE_PATH)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"机器参数保存失败: {exc}") from exc

    live_synced = False
    live_state: Optional[Dict[str, Any]] = None
    if _sender.status.value != "RUNNING":
        try:
            live_state = await run_in_threadpool(_sender.sync_machine_profile, machine)
            live_synced = True
        except Exception:
            live_synced = False

    if live_synced:
        sync_text = (
            " 已实时同步到当前连接（点动/生成立即使用新轴向）。"
            if _sender.connected
            else " 已同步到发送器，连接后点动/生成即使用新轴向。"
        )
    else:
        sync_text = " 当前作业运行中，轴向映射将在停止后生效。"

    return {
        "ok": True,
        "message": "已保存为默认机器参数，重启后依然生效。" + sync_text,
        "path": str(saved),
        "profile": _machine_profile_dict(machine),
        "live_synced": live_synced,
        "axes": (live_state or {}).get("axes") or {
            "flip_x": bool(machine.flip_x),
            "flip_y": bool(machine.flip_y),
            "swap_xy": bool(machine.swap_xy),
            "page_origin": machine.page_origin,
            "origin_reference": machine.origin_reference,
            "label": machine.axis_status,
        },
    }


def _run_text_task(
    task_id: str,
    job_dir: Path,
    options: TextEditorOptions,
    config: PipelineConfig,
    machine: MachineProfile,
) -> None:
    """Background thread for ``POST /api/text_convert_async``."""
    try:
        _update_convert_task(
            task_id,
            status="running",
            stage="init",
            message="后台文字排版已启动，正在加载 .tfont 字库…",
        )

        def on_progress(event: Dict[str, Any]) -> None:
            _update_convert_task(
                task_id,
                status="running",
                percent=float(event.get("percent", 0.0)),
                current_page=int(event.get("current_page", 0)),
                total_pages=int(event.get("total_pages", 0)),
                page_number=int(event.get("page_number", 0)),
                stage=str(event.get("stage", "")),
                message=str(event.get("message", "")),
            )

        results = convert_text(
            output_dir=job_dir,
            pipeline_config=config,
            machine_profile=machine,
            options=options,
            render_previews=True,
            progress_callback=on_progress,
        )
        pages: List[Dict[str, Any]] = []
        registry_pages: List[Dict[str, Any]] = []
        for result in results:
            stats = result.stats
            preview_files = stats.get("preview_files", {})
            metrics = stats.get("preview_metrics", {})
            files = {
                "paper": _file_url(job_dir.name, Path(preview_files["paper"]))
                if "paper" in preview_files
                else "",
                "overlay": _file_url(job_dir.name, Path(preview_files["overlay"]))
                if "overlay" in preview_files
                else "",
                "toolpath": _file_url(job_dir.name, Path(preview_files["toolpath"]))
                if "toolpath" in preview_files
                else "",
                "html": _file_url(job_dir.name, Path(preview_files["html"]))
                if "html" in preview_files
                else "",
                "stats": _file_url(job_dir.name, Path(preview_files["stats"]))
                if "stats" in preview_files
                else _file_url(job_dir.name, result.stats_path),
                "gcode": _file_url(job_dir.name, result.gcode_path),
                "svg": _file_url(job_dir.name, result.svg_path)
                if result.svg_path
                else "",
            }
            pages.append(
                {
                    "page": result.page_number,
                    "width_mm": result.width_mm,
                    "height_mm": result.height_mm,
                    "stats": metrics or stats,
                    "generator_stats": stats,
                    "files": files,
                }
            )
            registry_pages.append(
                {
                    "page": int(result.page_number),
                    "label": f"page_{result.page_number:02d}",
                    "gcode_path": str(result.gcode_path),
                    "stats_path": str(result.stats_path) if result.stats_path else "",
                    "layers_path": str(result.layers_path) if result.layers_path else "",
                    "width_mm": round(float(result.width_mm), 4),
                    "height_mm": round(float(result.height_mm), 4),
                    "bounds": dict((metrics or {}).get("bounds_xy", {})),
                    "ink_bounds": dict((metrics or {}).get("ink_bounds", {})),
                    "estimated_sec": float(
                        (metrics or {}).get("estimated_time_sec", 0.0)
                    ),
                }
            )
        _register_job(
            job_dir.name,
            registry_pages,
            machine=machine,
            source_pdf="manual text editor",
            kind="text",
            index_path=job_dir / "index.html",
        )
        index_path = job_dir / "index.html"
        payload = {
            "ok": True,
            "job": job_dir.name,
            "pages": pages,
            "index_url": _file_url(job_dir.name, index_path),
            "source_pdf": "manual text editor",
            "font": Path(options.font_path).name if options.font_path else "",
            "machine": machine.to_dict(),
            "axis_status": machine.axis_status,
        }
        _update_convert_task(
            task_id,
            status="done",
            percent=100.0,
            current_page=len(pages),
            total_pages=len(pages),
            stage="done",
            message=f"文字排版完成：共 {len(pages)} 页，预览已就绪。",
            result=payload,
            error=None,
        )
    except Exception as exc:  # pragma: no cover - surfaced through status API
        shutil.rmtree(job_dir, ignore_errors=True)
        _update_convert_task(
            task_id,
            status="error",
            stage="error",
            message=f"文字排版失败：{exc}",
            error=str(exc),
        )


@app.post("/api/text_convert_async")
async def api_text_convert_async(
    text: str = Form(default=""),
    font: str = Form(default=""),
    font_size_mm: float = Form(default=5.5),
    line_spacing: float = Form(default=1.6),
    char_spacing: float = Form(default=1.15),
    cjk_min_advance: float = Form(default=0.85),
    align: str = Form(default="left"),
    margin_left_mm: float = Form(default=15.0),
    margin_right_mm: float = Form(default=15.0),
    margin_top_mm: float = Form(default=15.0),
    margin_bottom_mm: float = Form(default=15.0),
    jitter: float = Form(default=0.35),
    jitter_seed: int = Form(default=20240601),
    paper_width_mm: float = Form(default=210.0),
    paper_height_mm: float = Form(default=297.0),
    draw_ruled_lines: str = Form(default="false"),
    z_up: float = Form(default=0.0),
    z_down: float = Form(default=2.0),
    z_speed: float = Form(default=5000.0),
    feed_rate: float = Form(default=3000.0),
    rapid_rate: Optional[float] = Form(default=None),
    dwell_down_sec: float = Form(default=0.06),
    flip_x: Optional[bool] = Form(default=None),
    flip_y: Optional[bool] = Form(default=None),
    swap_xy: Optional[bool] = Form(default=None),
    page_origin: Optional[str] = Form(default=None),
    origin_reference: Optional[str] = Form(default=None),
    content_scale: Optional[float] = Form(default=None),
) -> JSONResponse:
    if not str(text or "").strip():
        raise HTTPException(status_code=400, detail="请输入要手写的文字内容")
    if abs(float(z_down) - float(z_up)) < 1e-9:
        raise HTTPException(status_code=400, detail="z_up 与 z_down 不能相同")
    if not _is_positive_speed(z_speed) or not _is_positive_speed(feed_rate):
        raise HTTPException(status_code=400, detail="Z 速度与绘制进给必须为有限正数")
    if rapid_rate is not None and not _is_positive_speed(rapid_rate):
        raise HTTPException(status_code=400, detail="空跑速度必须为有限正数")
    if str(align).lower() not in {"left", "center", "right"}:
        raise HTTPException(status_code=400, detail="align 必须是 left/center/right")

    config = load_pipeline_config()
    config.handwriting.jitter_strength = max(0.0, min(1.0, float(jitter)))
    config.handwriting.char_spacing_factor = max(
        0.25, min(3.0, float(char_spacing))
    )
    config.handwriting.cjk_min_advance_ratio = max(
        0.0, min(2.0, float(cjk_min_advance))
    )
    selected_font = _resolve_font(font)
    if selected_font is not None:
        config.fonts.primary_font = str(selected_font)
    elif font:
        raise HTTPException(status_code=400, detail=f"找不到字库：{font}")

    payload = {
        "z_up": z_up,
        "z_down": z_down,
        "z_speed": z_speed,
        "feed_rate": feed_rate,
        "rapid_rate": rapid_rate,
        "dwell_down_sec": dwell_down_sec,
        "flip_x": flip_x,
        "flip_y": flip_y,
        "swap_xy": swap_xy,
        "page_origin": page_origin,
        "origin_reference": origin_reference,
        "content_scale": content_scale,
    }
    machine = _machine_from_payload(
        {key: value for key, value in payload.items() if value is not None}
    )
    machine.dwell_down_sec = max(0.0, float(dwell_down_sec))

    options = TextEditorOptions(
        text=text,
        font_path=str(selected_font) if selected_font else None,
        font_size_mm=float(font_size_mm),
        line_spacing=float(line_spacing),
        char_spacing_factor=float(config.handwriting.char_spacing_factor),
        cjk_min_advance_ratio=float(config.handwriting.cjk_min_advance_ratio),
        align=str(align).lower(),
        margin_left_mm=float(margin_left_mm),
        margin_right_mm=float(margin_right_mm),
        margin_top_mm=float(margin_top_mm),
        margin_bottom_mm=float(margin_bottom_mm),
        jitter_strength=float(config.handwriting.jitter_strength),
        jitter_seed=int(jitter_seed),
        paper_width_mm=float(paper_width_mm),
        paper_height_mm=float(paper_height_mm),
        draw_ruled_lines=_truthy(draw_ruled_lines),
    )

    job_dir = _job_dir("text")
    task_id = _new_convert_task(job_dir.name, 1)
    thread = threading.Thread(
        target=_run_text_task,
        args=(task_id, job_dir, options, config, machine),
        name=f"text-{task_id[:8]}",
        daemon=True,
    )
    thread.start()
    return JSONResponse(
        {
            "task_id": task_id,
            "job_id": job_dir.name,
            "status": "queued",
            "axis_status": machine.axis_status,
        }
    )


# ---------------------------------------------------------------------------
# Milestone 4: USB device REST API
# ---------------------------------------------------------------------------
async def _request_payload(request: Request) -> Dict[str, Any]:
    """Accept both ``application/json`` and form-encoded request bodies."""

    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}
    try:
        form = await request.form()
        return {str(key): value for key, value in form.items()}
    except Exception:
        return {}


def _payload_bool(data: Dict[str, Any], key: str, default: bool = False) -> bool:
    if key not in data:
        return default
    value = data.get(key)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def _optional_bool(data: Dict[str, Any], key: str) -> Optional[bool]:
    """Return ``None`` when the key is absent so live setters can skip it."""

    if key not in data or data.get(key) is None:
        return None
    return _payload_bool(data, key)


def _axes_payload(data: Dict[str, Any]) -> Dict[str, Any]:
    axes: Dict[str, Any] = {
        "flip_x": _optional_bool(data, "flip_x"),
        "flip_y": _optional_bool(data, "flip_y"),
        "swap_xy": _optional_bool(data, "swap_xy"),
    }
    origin = data.get("page_origin")
    if origin is not None and str(origin).strip() != "":
        axes["page_origin"] = str(origin).strip()
    origin_ref = data.get("origin_reference")
    if origin_ref is not None and str(origin_ref).strip() != "":
        axes["origin_reference"] = str(origin_ref).strip()
    return axes


def _payload_float(data: Dict[str, Any], key: str, default: float = 0.0) -> float:
    value = data.get(key, default)
    if value is None or str(value).strip() == "":
        return float(default)
    return float(value)


def _machine_from_payload(
    data: Dict[str, Any], profile_path: Optional[Path] = None
) -> MachineProfile:
    """Build the connection-time machine profile from the current form values."""

    machine = (
        MachineProfile.load(profile_path)
        if profile_path is not None
        else load_machine_profile()
    )
    for key in (
        "z_up",
        "z_down",
        "z_speed",
        "feed_rate",
        "rapid_rate",
        "dwell_down_sec",
        "bed_width_mm",
        "bed_height_mm",
        "offset_x_mm",
        "offset_y_mm",
        "content_scale",
    ):
        if key in data and str(data.get(key)).strip() != "":
            val = float(data[key])
            if key == "content_scale" and (not math.isfinite(val) or val <= 0.0):
                raise HTTPException(status_code=400, detail="等比例缩放倍率必须为有限正数")
            setattr(machine, key, val)
    for key in ("flip_x", "flip_y", "swap_xy"):
        if key in data and data.get(key) is not None:
            setattr(machine, key, _payload_bool(data, key, bool(getattr(machine, key))))
    origin = str(data.get("page_origin") or "").strip()
    if origin:
        try:
            machine.page_origin = normalize_page_origin(origin)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    origin_ref = str(data.get("origin_reference") or "").strip()
    if origin_ref:
        try:
            machine.origin_reference = normalize_origin_reference(origin_ref)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if abs(machine.z_down - machine.z_up) < 1e-9:
        raise HTTPException(status_code=400, detail="z_up 与 z_down 不能相同")
    if not (
        _is_positive_speed(machine.z_speed)
        and _is_positive_speed(machine.feed_rate)
        and _is_positive_speed(machine.rapid_rate)
    ):
        raise HTTPException(status_code=400, detail="Z 速度、绘制进给与空跑速度必须为有限正数")
    return machine


def _require_connected() -> GrblSender:
    if not _sender.connected:
        raise HTTPException(
            status_code=400,
            detail="尚未连接写字机，请先在上方选择串口并点击【连接】",
        )
    return _sender


def _effective_speed(speed: Dict[str, Any]) -> Dict[str, float]:
    """Resolve base / override / ``speed_scale`` into the next-line F value."""

    scale = float(speed.get("speed_scale") or 1.0)

    def resolve(base_key: str, override_key: str) -> float:
        override = speed.get(override_key)
        base = override if override is not None else speed.get(base_key, 0.0)
        return float(base) * scale

    return {
        "feed_rate": resolve("feed_rate", "override_feed_rate"),
        "rapid_rate": resolve("rapid_rate", "override_rapid_rate"),
        "z_speed": resolve("z_speed", "override_z_speed"),
        "jog_speed": float(speed.get("jog_speed") or 0.0),
    }


def _grbl_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, GCodeOutOfBoundsError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, GrblConnectionError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, GrblStateError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, GrblCommandError):
        return HTTPException(status_code=502, detail=str(exc))
    if isinstance(exc, (GrblError, ValueError)):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=f"设备操作失败: {exc}")


def _resolve_trace_bounds(data: Dict[str, Any]) -> Dict[str, float]:
    """Resolve the *ink-only* page rectangle used by border tracing.

    Priority:
    1. explicit ``min_x/min_y/max_x/max_y`` (or a ``bounds`` mapping);
    2. an explicit ``ink_bounds`` mapping;
    3. the registered page's cached ``ink_bounds``;
    4. a fresh :func:`simulate_gcode` run over that page's ``.gcode``.

    ``bounds_xy`` (which intentionally includes every travel / (0,0) point) is
    never used for tracing any more.
    """

    keys = ("min_x", "min_y", "max_x", "max_y")

    def _extract(box: Any) -> Optional[Dict[str, float]]:
        if isinstance(box, dict) and bbox_is_valid(box):
            return {key: float(box[key]) for key in keys}
        return None

    if all(key in data and str(data.get(key)).strip() != "" for key in keys):
        return {key: float(data[key]) for key in keys}

    explicit = _extract(data.get("bounds")) or _extract(data.get("ink_bounds"))
    if explicit is not None:
        return explicit

    job_id = str(data.get("job_id") or "").strip()
    if not job_id:
        raise HTTPException(
            status_code=400,
            detail="请提供 min_x/min_y/max_x/max_y，或 job_id + page 以读取文字落笔边界",
        )
    job = _get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务不存在或已过期：{job_id}")
    pages = job["pages"]
    if not pages:
        raise HTTPException(status_code=400, detail="该任务没有可巡边的页面")

    page_value = data.get("page")
    target: Optional[Dict[str, Any]] = None
    if page_value is None or str(page_value).strip() == "":
        target = pages[0]
    else:
        try:
            wanted = int(float(page_value))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="page 必须是页码数字") from None
        for item in pages:
            if int(item.get("page", -1)) == wanted:
                target = item
                break
        if target is None:
            raise HTTPException(status_code=404, detail=f"任务中没有第 {wanted} 页")

    ink = _extract(target.get("ink_bounds"))
    if ink is not None:
        return ink

    # Backwards compatibility: older job registries only stored ``bounds`` and
    # the raw .gcode path.  Re-parse the actual ink motion instead of falling
    # back to the full travel bounding box.
    gcode_path = target.get("gcode_path")
    if gcode_path and Path(str(gcode_path)).is_file():
        try:
            simulation = simulate_gcode(str(gcode_path), _sender.machine)
            ink = _extract(simulation.metrics.get("ink_bounds"))
        except Exception as exc:  # pragma: no cover - corrupt gcode
            raise HTTPException(
                status_code=500, detail=f"G-code 文字边界解析失败: {exc}"
            ) from exc
        if ink is not None:
            return ink

    raise HTTPException(
        status_code=400,
        detail="该页面没有可用的文字落笔边界（ink_bounds），无法巡边",
    )


def _trace_cache_key(path: Optional[str], mtime_ns: int, machine: MachineProfile) -> str:
    return "|".join(
        [
            str(path or ""),
            str(int(mtime_ns)),
            machine.axis_status,
            f"{float(machine.bed_width_mm):g}x{float(machine.bed_height_mm):g}",
            f"{float(machine.z_up):g}/{float(machine.z_down):g}",
        ]
    )


def _simulate_gcode_for_trace(
    gcode_path: Optional[str], gcode_text: Optional[str], machine: MachineProfile
) -> Any:
    """Reverse-parse one page for the live trace, with a small mtime cache."""

    mtime_ns = 0
    cache_key = ""
    if gcode_path:
        path = Path(str(gcode_path)).expanduser()
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"G-code 文件不存在：{path}")
        mtime_ns = path.stat().st_mtime_ns
        cache_key = _trace_cache_key(str(path), mtime_ns, machine)
        with _LIVE_TRACE_LOCK:
            cached = _LIVE_TRACE_CACHE.get(cache_key)
        if cached is not None:
            return cached
        simulation = simulate_gcode(path, machine)
    elif gcode_text:
        handle = tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".gcode",
            prefix="live_trace_",
            delete=False,
            encoding="utf-8",
            newline="\n",
        )
        temp_path = Path(handle.name)
        try:
            handle.write(str(gcode_text))
            handle.close()
            simulation = simulate_gcode(temp_path, machine)
        finally:
            try:
                if not handle.closed:
                    handle.close()
            except Exception:
                pass
            try:
                os.unlink(temp_path)
            except OSError:
                pass
    else:
        raise HTTPException(status_code=400, detail="没有可解析的 G-code 路径或内容")

    static = {
        "width_mm": round(float(simulation.page_width_mm), 4),
        "height_mm": round(float(simulation.page_height_mm), 4),
        "ink_bounds": dict(simulation.metrics.get("ink_bounds", {})),
        "bounds_xy": dict(simulation.metrics.get("bounds_xy", {})),
        "origin_reference": str(simulation.metrics.get("origin_reference") or machine.origin_reference),
        "origin_box": simulation.metrics.get("origin_box"),
        "origin_page_xy": list(simulation.metrics.get("origin_page_xy") or [0.0, 0.0]),
        "total_source_lines": int(simulation.gcode_lines),
        "segments": [
            [
                round(float(segment.start_xy[0]), 4),
                round(float(segment.start_xy[1]), 4),
                round(float(segment.end_xy[0]), 4),
                round(float(segment.end_xy[1]), 4),
                1 if segment.pen_down else 0,
                int(segment.line_no),
            ]
            for segment in simulation.segments
        ],
    }
    if cache_key:
        with _LIVE_TRACE_LOCK:
            _LIVE_TRACE_CACHE[cache_key] = static
            while len(_LIVE_TRACE_CACHE) > _LIVE_TRACE_CACHE_LIMIT:
                _LIVE_TRACE_CACHE.pop(next(iter(_LIVE_TRACE_CACHE)))
    return static


def _resolve_live_trace_page(
    data: Dict[str, Any],
) -> Tuple[Dict[str, Any], str, bool]:
    """Return ``(page_descriptor, job_id, follows_sender)`` for the trace API."""

    job_id = str(data.get("job_id") or "").strip()
    page_value = data.get("page")
    sender_page = _sender.current_page_info()
    current_state = _sender.get_state()

    if job_id:
        job = _get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"任务不存在或已过期：{job_id}")
        pages = job["pages"]
        if not pages:
            raise HTTPException(status_code=400, detail="该任务没有页面")
        target: Optional[Dict[str, Any]] = None
        follows = False
        if page_value is None or str(page_value).strip() == "":
            if (
                sender_page is not None
                and str(current_state.get("current_job_id") or "") == job_id
            ):
                key = sender_page.get("page_key")
                for item in pages:
                    if item.get("page_key", item.get("page")) == key:
                        target = item
                        follows = True
                        break
            target = target or pages[0]
        else:
            try:
                wanted = int(float(page_value))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="page 必须是页码数字") from None
            for item in pages:
                if int(item.get("page", -1)) == wanted:
                    target = item
                    if (
                        sender_page is not None
                        and str(current_state.get("current_job_id") or "") == job_id
                        and int(sender_page.get("page", -1)) == wanted
                    ):
                        follows = True
                    break
            if target is None:
                raise HTTPException(status_code=404, detail=f"任务中没有第 {wanted} 页")
        return {
            "page": int(target.get("page", 1)),
            "page_key": target.get("page_key", target.get("page", 1)),
            "label": str(target.get("label") or ""),
            "gcode_path": target.get("gcode_path"),
            "gcode_text": target.get("gcode_text"),
            "job_id": job_id,
        }, job_id, follows

    if sender_page is not None:
        if page_value is not None and str(page_value).strip() != "":
            try:
                if int(float(page_value)) != int(sender_page.get("page", 1)):
                    # A page number without job_id can only refer to the
                    # sender's retained current/last page.
                    raise HTTPException(
                        status_code=404,
                        detail="未指定 job_id 时只能查询当前/最近一次发送页",
                    )
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="page 必须是页码数字") from None
        return sender_page, str(current_state.get("current_job_id") or ""), True

    if page_value is not None and str(page_value).strip() != "":
        raise HTTPException(
            status_code=404,
            detail="尚未发送任何页面，且未提供 job_id；无法解析实时字迹",
        )
    raise HTTPException(
        status_code=404,
        detail="尚未发送任何页面；请先发送当前页/校准卡，或传入 job_id + page",
    )


def _build_live_trace_payload(data: Dict[str, Any]) -> Dict[str, Any]:
    page, job_id, follows_sender = _resolve_live_trace_page(data)
    state = _sender.get_state()
    static = _simulate_gcode_for_trace(
        page.get("gcode_path"), page.get("gcode_text"), _sender.machine
    )
    if page.get("width_mm"):
        static = dict(static)
        static["width_mm"] = round(float(page["width_mm"]), 4)
    if page.get("height_mm"):
        static = dict(static)
        static["height_mm"] = round(float(page["height_mm"]), 4)

    if follows_sender:
        current_source_line = int(state.get("current_source_line") or 0)
        pen_is_down = bool(state.get("pen_is_down"))
        live_page_xy = list(state.get("live_page_xy") or [0.0, 0.0])
        status = str(state.get("status") or "IDLE")
    else:
        # A historical page is treated as fully written / idle.
        current_source_line = int(static["total_source_lines"])
        pen_is_down = False
        live_page_xy = [0.0, 0.0]
        status = "IDLE"

    return {
        "ok": True,
        "job_id": job_id,
        "page": int(page.get("page", 1)),
        "page_key": page.get("page_key", page.get("page", 1)),
        "label": page.get("label", ""),
        "width_mm": float(static["width_mm"]),
        "height_mm": float(static["height_mm"]),
        "ink_bounds": dict(static["ink_bounds"]),
        "bounds_xy": dict(static["bounds_xy"]),
        "segments": static["segments"],
        "total_source_lines": int(static["total_source_lines"]),
        "current_source_line": current_source_line,
        "pen_is_down": pen_is_down,
        "live_page_xy": [round(float(v), 4) for v in live_page_xy],
        "status": status,
        "page_origin": _sender.machine.page_origin,
        "origin_reference": str(static.get("origin_reference") or _sender.machine.origin_reference),
        "origin_box": static.get("origin_box"),
        "origin_page_xy": list(static.get("origin_page_xy") or [0.0, 0.0]),
        "axis_status": _sender.machine.axis_status,
        "flip_x": bool(_sender.machine.flip_x),
        "flip_y": bool(_sender.machine.flip_y),
        "swap_xy": bool(_sender.machine.swap_xy),
        "progress_pct": float(state.get("progress_pct") or 0.0),
        "current_page_index": int(state.get("current_page_index") or 0),
        "total_pages": int(state.get("total_pages") or 0),
        "current_line": int(state.get("current_line") or 0),
        "total_lines": int(state.get("total_lines") or 0),
        "current_command": str(state.get("current_command") or ""),
        "current_job_id": str(state.get("current_job_id") or ""),
        "is_current": bool(follows_sender),
        "source_gcode": page.get("gcode_path") or page.get("label") or "",
    }



def _select_job_pages(
    job_pages: Sequence[Dict[str, Any]], spec: Any
) -> List[Dict[str, Any]]:
    if spec is None or str(spec).strip() == "" or str(spec).strip().lower() == "all":
        return list(job_pages)
    if isinstance(spec, list):
        wanted = {int(float(value)) for value in spec}
    else:
        parsed = _parse_pages(str(spec))
        if not parsed:
            return list(job_pages)
        wanted = set(parsed)
    selected = [item for item in job_pages if int(item.get("page", -1)) in wanted]
    if not selected:
        raise HTTPException(
            status_code=400,
            detail=f"指定页 {sorted(wanted)} 不在该任务中",
        )
    return selected


@app.get("/api/device/ports")
async def api_device_ports() -> Dict[str, Any]:
    ports = await run_in_threadpool(list_serial_ports)
    return {
        "ok": True,
        "ports": ports,
        "recommended": recommended_port(ports),
        "mock_port": MOCK_PORT,
    }


@app.get("/api/device/status")
async def api_device_status() -> Dict[str, Any]:
    return {"ok": True, **_sender.get_state()}


@app.get("/api/device/live_trace")
async def api_device_live_trace(request: Request) -> Dict[str, Any]:
    """Return the lightweight paper-space trace of the current sent page.

    Query parameters (all optional): ``job_id`` and ``page``.  Without them the
    sender's current / most-recent page is used.  The trace is always parsed
    from the *same* ``.gcode`` file that is being streamed, so the browser sees
    exactly what the machine executes.
    """

    data = {key: value for key, value in request.query_params.items()}
    try:
        return await run_in_threadpool(_build_live_trace_payload, data)
    except HTTPException:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        raise HTTPException(status_code=500, detail=f"实时字迹解析失败: {exc}") from exc


@app.post("/api/device/connect")
async def api_device_connect(request: Request) -> Dict[str, Any]:
    data = await _request_payload(request)
    port = str(data.get("port") or "").strip()
    if not port:
        raise HTTPException(status_code=400, detail="请选择串口（COMx 或 mock:grbl）")
    try:
        baudrate = int(float(data.get("baudrate") or 115200))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="波特率必须是数字") from None
    try:
        mock_delay = max(0.0, min(1.0, _payload_float(data, "mock_delay_sec", 0.002)))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="mock_delay_sec 必须是数字") from None
    machine = _machine_from_payload(data)
    try:
        state = await run_in_threadpool(
            lambda: _sender.connect(
                port,
                baudrate=baudrate,
                machine_profile=machine,
                mock_delay_sec=mock_delay,
            )
        )
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    return {
        "ok": True,
        "message": f"已连接 {port}"
        + ("（无硬件仿真）" if port == MOCK_PORT else ""),
        **state,
    }


@app.get("/api/device/speed")
async def api_device_speed_get() -> Dict[str, Any]:
    """Return the machine-profile defaults plus the live, unlimited speed state."""

    speed = _sender.get_speed()
    try:
        profile_machine = MachineProfile.load(MACHINE_PROFILE_PATH)
        profile = _machine_profile_dict(profile_machine)
        profile_path = str(MACHINE_PROFILE_PATH)
    except Exception:  # pragma: no cover - missing / broken YAML
        profile = _machine_profile_dict(_sender.machine)
        profile_path = str(MACHINE_PROFILE_PATH)
    state = _sender.get_state()
    return {
        "ok": True,
        "connected": bool(state.get("connected")),
        "status": state.get("status"),
        "speed": speed,
        "effective_speed": _effective_speed(speed),
        "machine_profile": profile,
        "machine_profile_path": profile_path,
        "machine": _sender.machine.to_dict(),
    }


@app.post("/api/device/speed")
async def api_device_speed_post(request: Request) -> Dict[str, Any]:
    """Apply any finite positive speed, live (works while ``RUNNING``).

    No upper/lower bound, no clamp and no ``rapid_rate >= feed_rate`` rewrite.
    Set ``persist=true`` to write ``feed_rate`` / ``rapid_rate`` / ``z_speed``
    back into ``config/machine_profile.yaml``.
    """

    data = await _request_payload(request)
    try:
        speed = _sender.set_speed(
            feed_rate=_optional_float(data, "feed_rate"),
            rapid_rate=_optional_float(data, "rapid_rate"),
            z_speed=_optional_float(data, "z_speed"),
            jog_speed=_optional_float(data, "jog_speed"),
            speed_scale=_optional_float(data, "speed_scale"),
            override_feed_rate=_optional_float(data, "override_feed_rate"),
            override_rapid_rate=_optional_float(data, "override_rapid_rate"),
            override_z_speed=_optional_float(data, "override_z_speed"),
            clear_overrides=_payload_bool(data, "clear_overrides", False),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    persist = _payload_bool(data, "persist", False)
    persisted_path: Optional[str] = None
    if persist:
        try:
            persisted_machine = MachineProfile.load(MACHINE_PROFILE_PATH)
            persisted_machine.feed_rate = float(speed["feed_rate"])
            persisted_machine.rapid_rate = float(speed["rapid_rate"])
            persisted_machine.z_speed = float(speed["z_speed"])
            saved = await run_in_threadpool(
                save_machine_profile, persisted_machine, MACHINE_PROFILE_PATH
            )
            persisted_path = str(saved)
            profile_machine = MachineProfile.load(MACHINE_PROFILE_PATH)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"速度保存失败: {exc}") from exc
    else:
        try:
            profile_machine = MachineProfile.load(MACHINE_PROFILE_PATH)
        except Exception:  # pragma: no cover - missing / broken YAML
            profile_machine = _sender.machine

    state = _sender.get_state()
    return {
        "ok": True,
        "message": (
            "速度已实时生效（无上下限限制）"
            + ("，并已写回 machine_profile.yaml" if persist else "")
        ),
        "persisted": bool(persist),
        "persist_path": persisted_path,
        "effective_speed": _effective_speed(speed),
        "machine_profile": _machine_profile_dict(profile_machine),
        **state,
        "speed": speed,
        "machine": _sender.machine.to_dict(),
    }


@app.post("/api/device/axes")
async def api_device_axes(request: Request) -> Dict[str, Any]:
    """Apply ``flip_x`` / ``flip_y`` / ``swap_xy`` live — no reconnect needed.

    The very next ``POST /api/device/jog`` already uses the new mapping.  A
    ``RUNNING`` job is refused with 409 so a page can never be mirrored halfway
    through.  Pass ``persist=true`` to also write
    ``config/machine_profile.yaml``.
    """

    data = await _request_payload(request)
    axes = _axes_payload(data)
    try:
        state = await run_in_threadpool(lambda: _sender.set_axes(**axes))
    except Exception as exc:
        raise _grbl_http_error(exc) from exc

    persist = _payload_bool(data, "persist", False)
    persisted_path: Optional[str] = None
    if persist:
        try:
            machine = MachineProfile.load(MACHINE_PROFILE_PATH)
            for key in ("flip_x", "flip_y", "swap_xy"):
                if axes.get(key) is not None:
                    setattr(machine, key, bool(axes[key]))
            if axes.get("page_origin"):
                machine.page_origin = str(axes["page_origin"])
            if axes.get("origin_reference"):
                machine.origin_reference = normalize_origin_reference(
                    axes["origin_reference"]
                )
            saved = await run_in_threadpool(
                save_machine_profile, machine, MACHINE_PROFILE_PATH
            )
            persisted_path = str(saved)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"轴向映射保存失败: {exc}") from exc

    label = state.get("axes", {}).get("label") or _sender.machine.axis_status
    payload = dict(state)
    payload.pop("message", None)
    return {
        "ok": True,
        **payload,
        "message": f"轴向映射已更新：{label}，点动与后续生成立即生效"
        + ("，并已写回 machine_profile.yaml" if persist else ""),
        "persisted": bool(persist),
        "persist_path": persisted_path,
        "changed": state.get("changed", []),
    }


@app.post("/api/device/feed_override")
async def api_device_feed_override(request: Request) -> Dict[str, Any]:
    """Send a GRBL 1.1 native realtime feed-override byte (0x90..0x94)."""

    _require_connected()
    data = await _request_payload(request)
    action = str(data.get("action") or "").strip().lower()
    if action not in FEED_OVERRIDE_BYTES:
        raise HTTPException(
            status_code=400,
            detail="action 必须是 reset / inc10 / dec10 / inc1 / dec1",
        )
    try:
        state = await run_in_threadpool(
            lambda: _sender.send_feed_override(action)
        )
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    return {
        "ok": True,
        "message": f"已发送 GRBL 实时进给倍率字节 {action}",
        "action": action,
        "byte": f"0x{FEED_OVERRIDE_BYTES[action]:02X}",
        **state,
    }


@app.post("/api/device/disconnect")
async def api_device_disconnect() -> Dict[str, Any]:
    try:
        state = await run_in_threadpool(_sender.disconnect)
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    return {"ok": True, "message": "串口已断开", **state}


@app.post("/api/device/jog")
async def api_device_jog(request: Request) -> Dict[str, Any]:
    _require_connected()
    data = await _request_payload(request)
    try:
        dx = _payload_float(data, "dx", 0.0)
        dy = _payload_float(data, "dy", 0.0)
        dz = _payload_float(data, "dz", 0.0)
        feed_value = data.get("feed")
        feed = None if feed_value in (None, "") else float(feed_value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="点动距离/进给必须是数字") from None
    try:
        state = await run_in_threadpool(lambda: _sender.jog(dx, dy, dz, feed))
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    jog_info = state.get("last_jog") or {}
    machine_delta = jog_info.get("machine") or {}
    message = f"点动完成 dx={dx} dy={dy} dz={dz}"
    if machine_delta:
        message += (
            f" · 机器指令 X{machine_delta.get('dx', 0.0):.3f} "
            f"Y{machine_delta.get('dy', 0.0):.3f} Z{machine_delta.get('dz', 0.0):.3f}"
            f" [{state.get('axes', {}).get('label', '')}]"
        )
    return {"ok": True, "message": message, **state}


@app.post("/api/device/zero")
async def api_device_zero(request: Request) -> Dict[str, Any]:
    _require_connected()
    data = await _request_payload(request)
    axes = str(data.get("axes") or "XYZ").upper()
    try:
        state = await run_in_threadpool(lambda: _sender.set_zero(axes))
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    return {"ok": True, "message": f"当前位置已设为原点 G92 {axes}", **state}


@app.post("/api/device/pen")
async def api_device_pen(request: Request) -> Dict[str, Any]:
    _require_connected()
    data = await _request_payload(request)
    action = str(data.get("action") or "").strip().lower()
    if action not in {"up", "down"}:
        raise HTTPException(status_code=400, detail="action 必须是 up 或 down")
    try:
        if action == "up":
            state = await run_in_threadpool(_sender.pen_up)
            message = "测试抬笔完成"
        else:
            state = await run_in_threadpool(_sender.pen_down)
            message = "测试落笔完成"
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    return {"ok": True, "message": message, **state}


@app.post("/api/device/home")
async def api_device_home() -> Dict[str, Any]:
    _require_connected()
    try:
        state = await run_in_threadpool(_sender.go_home)
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    return {"ok": True, "message": "已安全抬笔并回到原点", **state}


@app.post("/api/device/unlock")
async def api_device_unlock() -> Dict[str, Any]:
    _require_connected()
    try:
        state = await run_in_threadpool(_sender.unlock)
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    return {"ok": True, "message": "已发送 $X 解除 Alarm", **state}


@app.post("/api/device/command")
async def api_device_command(request: Request) -> Dict[str, Any]:
    _require_connected()
    data = await _request_payload(request)
    command = str(data.get("command") or "").strip()
    if not command:
        raise HTTPException(status_code=400, detail="自定义指令不能为空")
    try:
        reply = await run_in_threadpool(lambda: _sender.send_raw_command(command))
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    return {
        "ok": True,
        "message": f"已发送 {command}",
        "reply": reply,
        **_sender.get_state(),
    }


@app.post("/api/device/trace_border")
async def api_device_trace_border(request: Request) -> Dict[str, Any]:
    _require_connected()
    data = await _request_payload(request)
    bounds = _resolve_trace_bounds(data)
    try:
        state = await run_in_threadpool(
            lambda: _sender.trace_border(
                bounds["min_x"],
                bounds["min_y"],
                bounds["max_x"],
                bounds["max_y"],
            )
        )
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    width = max(0.0, bounds["max_x"] - bounds["min_x"])
    height = max(0.0, bounds["max_y"] - bounds["min_y"])
    return {
        "ok": True,
        "message": (
            "抬笔走文字边框完成："
            f"({bounds['min_x']:.1f},{bounds['min_y']:.1f}) -> "
            f"({bounds['max_x']:.1f},{bounds['max_y']:.1f}) mm "
            f"[{width:.1f} × {height:.1f} mm]"
        ),
        "bounds": bounds,
        "ink_bounds": {
            **bounds,
            "width_mm": round(width, 4),
            "height_mm": round(height, 4),
        },
        **state,
    }


@app.post("/api/device/send")
async def api_device_send(request: Request) -> Dict[str, Any]:
    _require_connected()
    data = await _request_payload(request)
    allow_out_of_bounds = _payload_bool(data, "allow_out_of_bounds", False)
    auto_advance = _payload_bool(data, "auto_advance_pages", False)
    auto_zero_xyz = _payload_bool(data, "auto_zero_xyz", True)
    target = str(data.get("target") or "").strip().lower()
    send_job_id = ""

    pages: List[Dict[str, Any]] = []
    if target == "calibration":
        job_dir = _job_dir("send_calibration")
        send_job_id = job_dir.name
        machine = _sender.machine

        def _build() -> Any:
            return build_calibration_card(machine, job_dir)

        try:
            result = await run_in_threadpool(_build)
        except Exception as exc:  # pragma: no cover - generation failure
            shutil.rmtree(job_dir, ignore_errors=True)
            raise HTTPException(
                status_code=500, detail=f"校准卡生成失败: {exc}"
            ) from exc
        _register_job(
            job_dir.name,
            [
                {
                    "page": 1,
                    "label": "calibration_card",
                    "gcode_path": str(result.gcode_path),
                    "stats_path": str(result.stats_path),
                    "layers_path": str(result.layers_path) if result.layers_path else "",
                    "width_mm": round(float(result.simulation.page_width_mm), 4),
                    "height_mm": round(float(result.simulation.page_height_mm), 4),
                    "bounds": dict(result.simulation.metrics.get("bounds_xy", {})),
                    "ink_bounds": dict(result.simulation.metrics.get("ink_bounds", {})),
                    "estimated_sec": float(
                        result.simulation.metrics.get("estimated_time_sec", 0.0)
                    ),
                }
            ],
            machine=machine,
            source_pdf="calibration card",
            kind="calibration",
            index_path=job_dir / "index.html",
        )
        pages = [
            {
                "label": "calibration_card",
                "page": 1,
                "page_key": 1,
                "job_id": send_job_id,
                "width_mm": round(float(result.simulation.page_width_mm), 4),
                "height_mm": round(float(result.simulation.page_height_mm), 4),
                "gcode_path": str(result.gcode_path),
            }
        ]
    else:
        pages_spec = data.get("pages")
        if (
            isinstance(pages_spec, list)
            and pages_spec
            and isinstance(pages_spec[0], dict)
        ):
            pages = list(pages_spec)
        else:
            job_id = str(data.get("job_id") or "").strip()
            send_job_id = job_id
            if job_id:
                job = _get_job(job_id)
                if job is None:
                    raise HTTPException(
                        status_code=404, detail=f"任务不存在或已过期：{job_id}"
                    )
                selected = _select_job_pages(job["pages"], pages_spec)
                # Lazily-pending pages must exist on disk before G-code streams.
                waiting = [
                    int(item.get("page"))
                    for item in selected
                    if item.get("ready") is False
                    or not str(item.get("gcode_path") or "").strip()
                ]
                if waiting:
                    for number in dict.fromkeys(waiting):
                        await run_in_threadpool(
                            _ensure_job_page_ready, job_id, int(number)
                        )
                    refreshed = _get_job(job_id) or job
                    selected = _select_job_pages(refreshed["pages"], pages_spec)
                pages = [
                    {
                        "label": item["label"],
                        "page": item.get("page"),
                        "page_key": item.get("page_key", item.get("page")),
                        "job_id": job_id,
                        "width_mm": item.get("width_mm"),
                        "height_mm": item.get("height_mm"),
                        "gcode_path": item["gcode_path"],
                    }
                    for item in selected
                ]
            elif data.get("gcode_path") or data.get("gcode_text"):
                pages = [
                    {
                        "label": str(data.get("label") or "manual_page"),
                        "width_mm": data.get("width_mm"),
                        "height_mm": data.get("height_mm"),
                        "gcode_path": data.get("gcode_path"),
                        "gcode_text": data.get("gcode_text"),
                    }
                ]
            else:
                raise HTTPException(
                    status_code=400,
                    detail="请提供 job_id + pages、gcode_path / gcode_text，或 target=calibration",
                )

    if not pages:
        raise HTTPException(status_code=400, detail="没有可发送的页面")

    try:
        state = await run_in_threadpool(
            lambda: _sender.start_job(
                pages,
                allow_out_of_bounds=allow_out_of_bounds,
                auto_advance_pages=auto_advance,
                job_id=send_job_id,
                auto_zero_xyz=auto_zero_xyz,
            )
        )
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    return {
        "ok": True,
        "message": (
            f"已自动将当前位置设为 XYZ 起始原点 (G92) 并开始发送 {len(pages)} 页"
            if auto_zero_xyz
            else f"已开始发送 {len(pages)} 页"
        ),
        "job_id": send_job_id,
        "allow_out_of_bounds": allow_out_of_bounds,
        "auto_advance_pages": auto_advance,
        "auto_zero_xyz": auto_zero_xyz,
        **state,
    }


@app.post("/api/device/pause")
async def api_device_pause() -> Dict[str, Any]:
    _require_connected()
    try:
        changed = _sender.pause()
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    if not changed:
        raise HTTPException(status_code=409, detail="当前状态无法暂停（仅 RUNNING 可暂停）")
    return {"ok": True, "message": "已发送 ! Feed Hold", **_sender.get_state()}


@app.post("/api/device/resume")
async def api_device_resume() -> Dict[str, Any]:
    _require_connected()
    try:
        changed = _sender.resume()
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    if not changed:
        raise HTTPException(status_code=409, detail="当前状态无法继续（仅 PAUSED 可继续）")
    return {"ok": True, "message": "已发送 ~ Cycle Start", **_sender.get_state()}


@app.post("/api/device/next_page")
async def api_device_next_page() -> Dict[str, Any]:
    _require_connected()
    changed = _sender.confirm_next_page()
    if not changed:
        raise HTTPException(status_code=409, detail="当前不在等待换纸状态")
    return {"ok": True, "message": "已确认换纸，继续下一页", **_sender.get_state()}


@app.post("/api/device/estop")
async def api_device_estop() -> Dict[str, Any]:
    _require_connected()
    try:
        state = await run_in_threadpool(_sender.estop)
    except Exception as exc:
        raise _grbl_http_error(exc) from exc
    return {
        "ok": True,
        "message": "急停完成：已 Soft Reset、$X 解锁并安全抬笔",
        **state,
    }


# ---------------------------------------------------------------------------
# Inline front-end
# ---------------------------------------------------------------------------
_WEB_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hybrid PDF Plotter · 中文工作台</title>
<style>
/* ============================================================
   Hybrid PDF Plotter · 中文工作台 —— 桌面控制台样式
   风格：专业科技（冷灰蓝 / 高信息密度 / 数字等宽对齐）
   ============================================================ */
:root{
  --color-bg:#F4F6FA;
  --color-canvas:#EDF1F7;
  --color-surface:#FFFFFF;
  --color-surface-2:#F2F5FA;
  --color-surface-3:#E8EDF5;
  --color-text:#0F172A;
  --color-text-2:#334155;
  --color-muted:#55657D;
  --color-line:#E3E8F0;
  --color-line-strong:#CBD5E1;
  --color-primary:#2457F5;
  --color-primary-hover:#1E49D6;
  --color-primary-soft:rgba(36,87,245,.08);
  --color-primary-soft-2:rgba(36,87,245,.16);
  --color-on-primary:#FFFFFF;
  --color-accent:#0F8F8E;
  --color-success:#0B7A4B;
  --color-warning:#B45309;
  --color-danger:#C0362C;
  --color-danger-soft:rgba(192,54,44,.09);

  --font-sans:"PingFang SC","HarmonyOS Sans SC","MiSans","Microsoft YaHei",system-ui,sans-serif;
  --font-mono:ui-monospace,"Cascadia Mono",Consolas,"SF Mono",Menlo,monospace;

  --fs-11:12px; --fs-12:12px; --fs-13:13px; --fs-15:15px; --fs-18:18px; --fs-22:22px;

  --r-1:5px; --r-2:7px; --r-3:9px; --r-pill:999px;
  --ctl-h:30px;

  --shadow-sm:0 1px 2px rgba(15,23,42,.06);
  --shadow-md:0 1px 2px rgba(15,23,42,.05),0 10px 24px -8px rgba(15,23,42,.14);
  --shadow-lg:0 2px 6px rgba(15,23,42,.06),0 28px 56px -16px rgba(15,23,42,.28);
  --ring:0 0 0 3px rgba(36,87,245,.14);

  --dur-fast:120ms; --dur:200ms; --dur-sheet:320ms;
  --ease:cubic-bezier(.22,1,.36,1);
  --ease-sheet:cubic-bezier(.32,.72,0,1);
}

/* ---------- 暗夜模式（只覆盖设计变量，布局与功能不变） ---------- */
:root[data-theme="dark"]{
  color-scheme:dark;
  --color-bg:#0F141B;
  --color-canvas:#0A0F15;
  --color-surface:#151C25;
  --color-surface-2:#1B2430;
  --color-surface-3:#232F3E;
  --color-text:#E8EEF7;
  --color-text-2:#C3CFDF;
  --color-muted:#93A3B8;
  --color-line:#26303D;
  --color-line-strong:#3A4759;
  --color-primary:#5B8CFF;
  --color-primary-hover:#7AA4FF;
  --color-primary-soft:rgba(76,125,245,.16);
  --color-primary-soft-2:rgba(76,125,245,.24);
  --color-on-primary:#FFFFFF;
  --color-accent:#2ED3C6;
  --color-success:#3ED598;
  --color-warning:#F0B25A;
  --color-danger:#FF8578;
  --color-danger-soft:rgba(255,133,120,.14);
  --shadow-sm:0 1px 2px rgba(0,0,0,.45);
  --shadow-md:0 1px 2px rgba(0,0,0,.4),0 12px 26px -10px rgba(0,0,0,.6);
  --shadow-lg:0 2px 8px rgba(0,0,0,.5),0 30px 60px -20px rgba(0,0,0,.72);
  --ring:0 0 0 3px rgba(76,125,245,.32);
}
:root[data-theme="dark"] body{background:var(--color-bg)}
:root[data-theme="dark"] .titlebar{background:var(--color-surface-2)}
:root[data-theme="dark"] .devlog,
:root[data-theme="dark"] .devcmdline,
:root[data-theme="dark"] .live-hud,
:root[data-theme="dark"] .live-msg{background:#0A1119;border-color:#22304A;color:#D6E4FF}
:root[data-theme="dark"] .pill.ok,
:root[data-theme="dark"] .badge.ok{background:rgba(62,213,152,.13);border-color:rgba(62,213,152,.3)}
:root[data-theme="dark"] .pill.warn{background:rgba(240,178,90,.13);border-color:rgba(240,178,90,.32)}
:root[data-theme="dark"] .badge.bad{background:rgba(255,133,120,.14);border-color:rgba(255,133,120,.32)}
:root[data-theme="dark"] .bghint.warn,
:root[data-theme="dark"] .dev-wait{background:rgba(240,178,90,.12);border-color:rgba(240,178,90,.34);color:#F5C877}
:root[data-theme="dark"] .paper-stage,
:root[data-theme="dark"] .live-canvas-box{background:#fff}
:root[data-theme="dark"] .btn.danger{background:#C0392B;border-color:#C0392B;color:#fff}
:root[data-theme="dark"] .btn.danger:hover{background:#D0453A;border-color:#D0453A}
:root[data-theme="dark"] .btn.primary{background:#3D68E0;border-color:#3D68E0;color:#fff}
:root[data-theme="dark"] .btn.primary:hover{background:#456FE4;border-color:#456FE4}

/* ---------- 主题切换按钮（纯 UI） ---------- */
.btn.icon{width:30px;min-width:30px;padding:0;gap:0}
.btn.icon svg{width:15px;height:15px}
.btn.icon .i-sun{display:none}
:root[data-theme="dark"] .btn.icon .i-moon{display:none}
:root[data-theme="dark"] .btn.icon .i-sun{display:block}

*{box-sizing:border-box}
html,body{height:100%}
body{
  margin:0;overflow:hidden;background:var(--color-bg);color:var(--color-text);
  font:400 var(--fs-13)/1.5 var(--font-sans);
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;
  font-variant-numeric:tabular-nums;
}
button{font:inherit;color:inherit}
a{color:inherit;text-decoration:none}
img{max-width:100%}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-thumb{background:rgba(15,23,42,.16);border-radius:99px;border:2px solid transparent;background-clip:content-box}
::-webkit-scrollbar-thumb:hover{background:rgba(15,23,42,.28);background-clip:content-box}
::-webkit-scrollbar-track{background:transparent}
:focus-visible{outline:none;box-shadow:var(--ring)}

/* ---------- 应用外壳 ---------- */
.app{height:calc(100vh - 26px);display:flex;flex-direction:column;overflow:hidden}

.titlebar{
  flex:0 0 34px;height:34px;display:flex;align-items:center;gap:9px;padding:0 0 0 80px;
  background:var(--color-surface);border-bottom:1px solid var(--color-line);position:relative;
}
.tb-brand{display:flex;align-items:center;gap:8px;min-width:0}
.brand-icon{width:16px;height:16px;color:var(--color-primary);flex:0 0 auto}
.product{font-size:var(--fs-12);font-weight:600;letter-spacing:.01em;white-space:nowrap}
.tb-divider{width:1px;height:12px;background:var(--color-line);flex:0 0 auto}
.doc{font-size:var(--fs-12);color:var(--color-muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:520px}
.titlebar::after{content:"";position:absolute;right:0;top:0;width:138px;height:34px;pointer-events:none}
.tb-caption{position:absolute;right:0;top:0;height:34px;display:flex;align-items:center;gap:2px;padding-right:146px;pointer-events:none}
.tb-caption .ver{font-size:var(--fs-11);color:var(--color-muted);white-space:nowrap}

.toolbar{
  flex:0 0 52px;height:52px;display:flex;align-items:center;gap:8px;padding:0 14px;
  background:var(--color-surface);border-bottom:1px solid var(--color-line);
}
.tb-left{display:flex;align-items:center;gap:8px;min-width:0}
.tb-right{margin-left:auto;display:flex;align-items:center;gap:8px}
.vsep{width:1px;height:20px;background:var(--color-line);margin:0 4px;flex:0 0 auto}

.workspace{flex:1;min-height:0;display:grid;grid-template-columns:376px minmax(0,1fr)}
.workspace[hidden]{display:none!important}

/* ---------- 状态栏 ---------- */
.statusbar{
  flex:0 0 26px;height:26px;display:flex;align-items:center;gap:14px;padding:0 12px;
  background:var(--color-surface);border-top:1px solid var(--color-line);
  font-size:var(--fs-11);color:var(--color-muted);
}
.statusbar .sb-item{display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.statusbar .sb-right{margin-left:auto;display:inline-flex;align-items:center;gap:14px}
.statusbar b{font-weight:600;color:var(--color-text-2)}
.sb-dot{width:6px;height:6px;border-radius:50%;background:var(--color-success);flex:0 0 auto}

/* ---------- 按钮 ---------- */
.btn{
  height:var(--ctl-h);display:inline-flex;align-items:center;justify-content:center;gap:6px;
  padding:0 11px;border:1px solid var(--color-line);border-radius:var(--r-2);
  background:var(--color-surface);color:var(--color-text-2);
  font-size:var(--fs-12);font-weight:500;white-space:nowrap;cursor:pointer;
  transition:background var(--dur-fast) var(--ease),border-color var(--dur-fast) var(--ease),transform var(--dur-fast) var(--ease);
}
.btn:hover{background:var(--color-surface-2);border-color:var(--color-line-strong)}
.btn:active{transform:scale(.98)}
.btn:disabled{opacity:.45;cursor:not-allowed;transform:none}
.btn svg{width:14px;height:14px;flex:0 0 auto}
.btn .ic{width:14px;height:14px;flex:0 0 auto}
.btn.primary,.btn.ghost.primary{
  background:var(--color-primary);border-color:var(--color-primary);color:var(--color-on-primary);font-weight:600;
}
.btn.primary:hover,.btn.ghost.primary:hover{background:var(--color-primary-hover);border-color:var(--color-primary-hover)}
.btn.ghost:not(.primary){background:var(--color-surface)}
.btn.ghost:not(.primary):hover{background:var(--color-surface-2)}
.btn.big{width:100%;height:36px;font-size:var(--fs-13)}
.btn.sm{height:26px;padding:0 9px;font-size:var(--fs-11)}
.btn.icon{width:30px;padding:0}
.btn.danger{background:var(--color-danger);border-color:var(--color-danger);color:#fff;font-weight:600}
.btn.danger:hover{background:#A82F26;border-color:#A82F26}

/* ---------- 分段 / 标签 / 胶囊 ---------- */
.seg{display:inline-flex;align-items:center;gap:2px;padding:2px;background:var(--color-surface-2);border:1px solid var(--color-line);border-radius:var(--r-2)}
.seg button,.seg .modetab{
  height:24px;padding:0 11px;border:0;border-radius:5px;background:transparent;
  color:var(--color-muted);font-size:var(--fs-12);font-weight:500;cursor:pointer;white-space:nowrap;
  transition:background var(--dur-fast) var(--ease),color var(--dur-fast) var(--ease);
}
.seg button:hover,.seg .modetab:hover{color:var(--color-text)}
.seg button.active,.seg .modetab.active{
  background:var(--color-surface);color:var(--color-text);font-weight:600;box-shadow:var(--shadow-sm);
}
.pill{display:inline-flex;align-items:center;gap:6px;height:24px;padding:0 10px;border-radius:var(--r-pill);
  background:var(--color-surface-2);border:1px solid var(--color-line);font-size:var(--fs-11);color:var(--color-muted);white-space:nowrap}
.pill .dot{width:6px;height:6px;border-radius:50%;background:var(--color-muted);flex:0 0 auto}
.pill.ok{background:rgba(11,122,75,.08);border-color:rgba(11,122,75,.22);color:var(--color-success)}
.pill.ok .dot{background:var(--color-success)}
.pill.warn{background:rgba(180,83,9,.08);border-color:rgba(180,83,9,.24);color:var(--color-warning)}
.pill.warn .dot{background:var(--color-warning)}
.chip{display:inline-flex;align-items:center;gap:5px;height:24px;padding:0 9px;border-radius:var(--r-pill);
  background:var(--color-surface-2);border:1px solid var(--color-line);font-size:var(--fs-11);color:var(--color-muted);white-space:nowrap}
.chip b{font-weight:600;color:var(--color-text-2);font-variant-numeric:tabular-nums}

/* ---------- 表单基础 ---------- */
label.f{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:10px 0 5px;
  font-size:var(--fs-11);font-weight:500;color:var(--color-muted)}
label.f b,.field-val{font-size:var(--fs-11);font-weight:600;color:var(--color-text);font-variant-numeric:tabular-nums}
input[type=text],input[type=number],select,textarea{
  width:100%;height:var(--ctl-h);padding:0 9px;border:1px solid var(--color-line);border-radius:var(--r-2);
  background:var(--color-surface);color:var(--color-text);font:inherit;font-size:var(--fs-12);
  transition:border-color var(--dur-fast),box-shadow var(--dur-fast);
}
input[type=number]{font-variant-numeric:tabular-nums}
input::placeholder,textarea::placeholder{color:#8A97AB}
input:hover,select:hover,textarea:hover{border-color:var(--color-line-strong)}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--color-primary);box-shadow:var(--ring)}
select{appearance:none;padding-right:26px;cursor:pointer;
  background-image:linear-gradient(45deg,transparent 50%,var(--color-text-3) 50%),linear-gradient(135deg,var(--color-text-3) 50%,transparent 50%);
  background-repeat:no-repeat;background-position:calc(100% - 14px) calc(50% - 2px),calc(100% - 9px) calc(50% - 2px);
  background-size:5px 5px,5px 5px}
textarea{height:auto;min-height:150px;padding:9px 10px;line-height:1.7;resize:vertical}
input[type=range]{
  -webkit-appearance:none;appearance:none;width:100%;height:24px;margin:0;background:transparent;cursor:pointer;
}
input[type=range]::-webkit-slider-runnable-track{height:3px;border-radius:99px;background:var(--color-surface-3)}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:12px;height:12px;margin-top:-4.5px;border-radius:50%;
  background:var(--color-surface);border:2px solid var(--color-primary);box-shadow:0 1px 2px rgba(15,23,42,.25)}
input[type=range]::-moz-range-track{height:3px;border-radius:99px;background:var(--color-surface-3)}
input[type=range]::-moz-range-thumb{width:10px;height:10px;border-radius:50%;background:#fff;border:2px solid var(--color-primary)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:0 10px}
.grid3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:0 10px}
.row{display:flex;gap:8px;margin-top:8px;align-items:center}
.row .btn{flex:1}
.hint{font-size:var(--fs-11);color:var(--color-muted);line-height:1.6;margin-top:6px}
.hint b{color:var(--color-text-2);font-weight:600}

.switch{display:flex;align-items:center;justify-content:space-between;gap:10px;height:30px;
  font-size:var(--fs-12);color:var(--color-text-2);border-bottom:1px solid var(--color-line)}
.switch:last-of-type{border-bottom:none}
.toggle{position:relative;width:32px;height:18px;flex:0 0 auto}
.toggle input{position:absolute;inset:0;opacity:0;margin:0;cursor:pointer;z-index:2}
.toggle span{position:absolute;inset:0;border-radius:99px;background:var(--color-surface-3);
  transition:background var(--dur) var(--ease)}
.toggle span:after{content:"";position:absolute;left:2px;top:2px;width:14px;height:14px;border-radius:50%;
  background:#fff;box-shadow:0 1px 2px rgba(15,23,42,.3);transition:transform var(--dur) var(--ease)}
.toggle input:checked+span{background:var(--color-primary)}
.toggle input:checked+span:after{transform:translateX(14px)}
.toggle input:focus-visible+span{box-shadow:var(--ring)}

.chk{position:relative;display:inline-flex;align-items:center;min-height:26px;padding:2px 8px 2px 24px;
  font-size:var(--fs-11);font-weight:500;color:var(--color-text-2);border:1px solid var(--color-line);
  border-radius:var(--r-1);background:var(--color-surface);cursor:pointer;white-space:nowrap}
.chk:hover{background:var(--color-surface-2)}
.chk input{position:absolute;left:0;top:50%;transform:translateY(-50%);width:24px;height:24px;margin:0;
  opacity:0;cursor:pointer;z-index:2}
.chk::before{content:"";position:absolute;left:5px;top:50%;transform:translateY(-50%);width:13px;height:13px;
  border:1px solid var(--color-line-strong);border-radius:3px;background:var(--color-surface);
  transition:background var(--dur-fast),border-color var(--dur-fast)}
.chk:has(input:checked)::before{background-color:var(--color-primary);border-color:var(--color-primary)}
.chk:has(input:checked)::after{content:"\2713";position:absolute;left:5px;top:calc(50% - 7px);width:13px;height:13px;display:grid;place-items:center;color:#fff;font-size:10px;font-weight:700;line-height:1;pointer-events:none}


.chk:has(input:focus-visible)::before{box-shadow:var(--ring)}

/* ---------- 左栏（表单） ---------- */
.form{
  display:flex;flex-direction:column;min-height:0;overflow:hidden;
  background:var(--color-surface);border-right:1px solid var(--color-line);
}
.form-scroll{flex:1;min-height:0;overflow:auto;padding:12px 14px 10px}
.form-scroll>.modebar{margin-bottom:12px}
.form-foot{flex:0 0 auto;padding:10px 14px 12px;border-top:1px solid var(--color-line);background:var(--color-surface)}

h2.sec{display:flex;align-items:center;gap:8px;margin:18px 0 4px;font-size:var(--fs-12);font-weight:600;color:var(--color-text)}
h2.sec:first-child{margin-top:2px}
h2.sec .step{width:18px;height:18px;border-radius:5px;background:var(--color-primary-soft);color:var(--color-primary);
  font-size:var(--fs-11);font-weight:700;display:grid;place-items:center;flex:0 0 auto}
h2.sec .meta{margin-left:auto;font-size:var(--fs-11);font-weight:400;color:var(--color-muted)}
h2.sec.passive .step{background:var(--color-surface-2);color:var(--color-muted)}

.drop{border:1px dashed var(--color-line-strong);border-radius:var(--r-2);padding:11px 12px;text-align:left;
  background:var(--color-surface-2);cursor:pointer;transition:.16s;position:relative;
  display:flex;align-items:center;gap:10px}
.drop:hover,.drop.over{border-color:var(--color-primary);background:var(--color-primary-soft)}
.drop input{position:absolute;inset:0;opacity:0;cursor:pointer}
.drop .big{font-size:18px;line-height:1;flex:0 0 auto;width:30px;height:30px;border-radius:var(--r-2);
  background:var(--color-surface);border:1px solid var(--color-line);display:grid;place-items:center}
.drop b{display:block;font-size:var(--fs-12);font-weight:600;color:var(--color-text)}
.drop small{display:block;margin-top:1px;font-size:var(--fs-11);color:var(--color-muted)}
.drop>div:last-child{min-width:0}
.fontinfo{font-size:var(--fs-11);color:var(--color-muted);margin-top:6px;min-height:15px}

/* ---------- 转换进度 ---------- */
.convert-progress{display:none;margin-top:10px;padding:9px 11px;border:1px solid var(--color-line);
  border-radius:var(--r-2);background:var(--color-surface)}
.convert-progress.on{display:block}
.convert-progress.main{display:none;margin:0;border:0;border-radius:0;background:var(--color-surface-2);
  border-bottom:1px solid var(--color-line);padding:6px 12px}
.convert-progress.main.on{display:block}
.convert-progress.err{border-color:rgba(192,54,44,.35);background:var(--color-danger-soft)}
.cp-head{display:flex;justify-content:space-between;align-items:baseline;gap:10px;margin-bottom:5px;
  font-size:var(--fs-11);font-weight:600;color:var(--color-muted)}
.cp-head .pct{font-size:var(--fs-15);font-weight:700;color:var(--color-text)}
.convert-progress.main .cp-head{margin-bottom:3px;font-size:var(--fs-11)}
.convert-progress.main .cp-head .pct{font-size:var(--fs-12)}
.convert-progress.main .cp-meta{margin-top:3px}
.cp-bar{height:4px;border-radius:99px;background:var(--color-surface-3);overflow:hidden}
.convert-progress.main .cp-bar{height:3px}
.cp-bar>div{height:100%;width:0;border-radius:99px;background:var(--color-primary);transition:width .3s var(--ease)}
.convert-progress.err .cp-bar>div{background:var(--color-danger)}
.cp-meta{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-top:5px;
  font-size:var(--fs-11);color:var(--color-muted);line-height:1.5}
.cp-meta .stage{flex:1;min-width:120px;font-weight:500;color:var(--color-text-2)}
.cp-meta .page,.cp-meta .time{font-variant-numeric:tabular-nums;white-space:nowrap}

/* ---------- 右栏（舞台） ---------- */
.results{
  display:flex;flex-direction:column;min-width:0;min-height:0;position:relative;
  background:var(--color-canvas);
}
#content{flex:1;min-height:0;display:none;flex-direction:column}
#content[style*="display: block"],#content[style*="display:block"]{display:flex!important}

.pagebar{flex:0 0 42px;height:42px;display:flex;align-items:center;gap:10px;padding:0 12px;
  background:var(--color-surface);border-bottom:1px solid var(--color-line);flex-wrap:nowrap;overflow:hidden}
.pagebar h3{display:none}
.tabs{display:flex;gap:4px;margin:0}
.tab{height:26px;padding:0 10px;border-radius:var(--r-1);background:transparent;border:1px solid transparent;
  color:var(--color-muted);font-size:var(--fs-12);font-weight:500;cursor:pointer;white-space:nowrap;
  transition:background var(--dur-fast),color var(--dur-fast)}
.tab:hover{background:var(--color-surface-2);color:var(--color-text)}
.tab.active{background:var(--color-primary);border-color:var(--color-primary);color:var(--color-on-primary);font-weight:600}
.badges{display:flex;gap:4px;margin-left:auto;overflow:hidden}
.badge{height:22px;display:inline-flex;align-items:center;padding:0 8px;border-radius:var(--r-1);
  background:var(--color-surface-2);border:1px solid var(--color-line);color:var(--color-muted);
  font-size:var(--fs-11);white-space:nowrap}
.badge.ok{background:rgba(11,122,75,.07);border-color:rgba(11,122,75,.18);color:var(--color-success)}
.badge.bad{background:var(--color-danger-soft);border-color:rgba(192,54,44,.2);color:var(--color-danger)}

.viewtabs{flex:0 0 38px;height:38px;display:flex;align-items:center;gap:2px;padding:0 8px;
  background:var(--color-surface);border-bottom:1px solid var(--color-line);overflow:hidden}
.viewtab{height:26px;padding:0 10px;border:0;border-radius:var(--r-1);background:transparent;
  color:var(--color-muted);font-size:var(--fs-12);font-weight:500;cursor:pointer;white-space:nowrap;
  transition:background var(--dur-fast),color var(--dur-fast)}
.viewtab:hover{background:var(--color-surface-2);color:var(--color-text)}
.viewtab.active{background:var(--color-primary-soft);color:var(--color-primary);font-weight:600}
.viewtab.live-tab.active{background:var(--color-danger-soft);color:var(--color-danger)}
.viewtab.writing{border-color:var(--color-danger);color:var(--color-danger);background:var(--color-danger-soft)}

.scalebar{flex:0 0 34px;height:34px;display:flex;align-items:center;gap:8px;padding:0 12px;margin:0;
  border:0;border-bottom:1px solid var(--color-line);background:var(--color-surface);font-size:var(--fs-11)}
.scalebar .sclabel{font-weight:500;color:var(--color-muted);white-space:nowrap}
.scalebar input[type=number]{width:64px;height:24px;padding:0 7px;font-size:var(--fs-11)}
.scalebar input[type=range]{flex:1 1 120px;min-width:80px;max-width:220px}
.scalebar .btn{height:22px;padding:0 8px;font-size:var(--fs-11)}
.scalebar .btn:not(:last-child){border-color:transparent;background:transparent;color:var(--color-muted)}
.scalebar .btn:not(:last-child):hover{background:var(--color-surface-2);color:var(--color-text)}

.elemtoolbar{flex:0 0 auto;border:0;border-bottom:1px solid var(--color-line);border-radius:0;
  background:var(--color-surface-2);padding:6px 12px;margin:0;display:flex;flex-direction:column;gap:5px}
.elemtoolbar .etrow{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.elemtoolbar .btn{height:24px;padding:0 8px;font-size:var(--fs-11)}
.elemtoolbar .chk{min-height:24px;padding:0 7px;font-size:var(--fs-11)}
.elemtoolbar .etinfo{flex:1 1 200px;font-size:var(--fs-11);color:var(--color-muted);display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.elemtoolbar .etpill{font-size:var(--fs-11);font-weight:600;color:var(--color-primary);background:var(--color-primary-soft);
  border:1px solid var(--color-primary-soft-2);border-radius:var(--r-pill);padding:1px 8px;white-space:nowrap}

.viewbox{flex:1;min-height:0;overflow:auto;display:flex;align-items:center;justify-content:center;padding:18px;
  background-color:var(--color-canvas);
  background-image:radial-gradient(rgba(15,23,42,.055) 1px,transparent 1px);
  background-size:16px 16px;border:0;border-radius:0}
.viewbox iframe{width:100%;height:100%;border:none;background:#fff;border-radius:var(--r-2)}
.paper-stage{position:relative;flex:0 0 auto;overflow: hidden;background:#fff;border:1px solid var(--color-line-strong);
  border-radius:2px;isolation:isolate;
  box-shadow:0 1px 2px rgba(15,23,42,.08),0 24px 48px -20px rgba(15,23,42,.35)}
.paper-stage img{display:block;max-width:none;max-height:none}
.paper-stage .bg-layer{position:absolute;left:50%;top:50%;z-index:1;object-fit: fill;pointer-events:none;
  transform-origin:center center;will-change:transform,width,height;backface-visibility:hidden}
.paper-stage .bg-box{position:absolute;left:50%;top:50%;z-index:3;display:none;box-sizing:border-box;
  border:1.5px dashed var(--color-primary);background:rgba(36,87,245,.05);pointer-events:none;
  transform-origin:center center;will-change:transform,width,height}
.paper-stage.bg-drag .bg-box{display:block}
.paper-stage .bg-handle{position:absolute;width:12px;height:12px;box-sizing:border-box;background:#fff;
  border:2px solid var(--color-primary);border-radius:3px;pointer-events:auto;touch-action:none;z-index:4;
  box-shadow:0 1px 4px rgba(15,23,42,.25)}
.paper-stage .bg-handle[data-handle="n"]{left:50%;top:-6px;transform:translateX(-50%);cursor:ns-resize}
.paper-stage .bg-handle[data-handle="s"]{left:50%;bottom:-6px;transform:translateX(-50%);cursor:ns-resize}
.paper-stage .bg-handle[data-handle="e"]{top:50%;right:-6px;transform:translateY(-50%);cursor:ew-resize}
.paper-stage .bg-handle[data-handle="w"]{top:50%;left:-6px;transform:translateY(-50%);cursor:ew-resize}
.paper-stage .bg-handle[data-handle="ne"]{top:-6px;right:-6px;cursor:nesw-resize}
.paper-stage .bg-handle[data-handle="nw"]{top:-6px;left:-6px;cursor:nwse-resize}
.paper-stage .bg-handle[data-handle="se"]{bottom:-6px;right:-6px;cursor:nwse-resize}
.paper-stage .bg-handle[data-handle="sw"]{bottom:-6px;left:-6px;cursor:nesw-resize}
.paper-stage.drag-ready{touch-action:none;cursor:grab}
.paper-stage.drag-ready.dragging{cursor:grabbing}
.paper-stage.pick-ready{cursor:crosshair}
.paper-stage .gcode-layer{position:absolute;inset:0;z-index:2;width:100%;height:100%;object-fit: fill;background:#fff}
.paper-stage.bg-composite .gcode-layer{mix-blend-mode: multiply}

.statgrid{flex:0 0 56px;height:56px;display:flex;align-items:center;gap:8px;padding:0 12px;margin:0;
  background:var(--color-surface);border-top:1px solid var(--color-line);overflow-x:auto;overflow-y:hidden}
.stat{flex:0 0 auto;min-width:132px;padding:5px 10px;background:var(--color-surface-2);
  border:1px solid var(--color-line);border-radius:var(--r-1)}
.stat .k{font-size:var(--fs-11);color:var(--color-muted);line-height:1.35;white-space:nowrap}
.stat .v{font-size:var(--fs-12);font-weight:600;line-height:1.35;white-space:nowrap;font-variant-numeric:tabular-nums}

.actions{flex:0 0 44px;height:44px;display:flex;align-items:center;gap:8px;padding:0 12px;margin:0;
  background:var(--color-surface);border-top:1px solid var(--color-line);overflow-x:auto}
.actions .btn{height:28px}

.msg{display:none;margin:8px 12px 0;padding:9px 11px;border-radius:var(--r-2);font-size:var(--fs-12)}
.msg.err{display:block;background:var(--color-danger-soft);color:#8F1D15;border:1px solid rgba(192,54,44,.28)}
.msg.ok{display:block;background:rgba(11,122,75,.07);color:#075E37;border:1px solid rgba(11,122,75,.22)}

.empty{flex:1;min-height:0;display:flex;flex-direction:column;align-items:center;justify-content:center;
  gap:12px;padding:24px;text-align:center;color:var(--color-muted)}
.empty .glyph{width:52px;height:52px;border-radius:14px;display:grid;place-items:center;
  background:var(--color-surface);border:1px solid var(--color-line);box-shadow:var(--shadow-sm);
  font-size:22px;color:var(--color-primary)}
.empty h3{margin:2px 0 0;font-size:var(--fs-15);font-weight:600;color:var(--color-text)}
.empty p{margin:0;font-size:var(--fs-12);line-height:1.75;max-width:400px}

.loading{position:absolute;inset:0;z-index:10;display:flex;flex-direction:column;align-items:center;justify-content:center;
  gap:14px;background:rgba(244,246,250,.86);backdrop-filter:blur(4px)}
.loading .spinner{width:34px;height:34px;border-radius:50%;border:3px solid var(--color-surface-3);
  border-top-color:var(--color-primary);animation:spin .9s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.loading b{font-size:var(--fs-13)}
.loading small{font-size:var(--fs-11);color:var(--color-muted)}

/* ---------- 背景套打面板（左栏） ---------- */
.bgpanel{margin:14px 0 0;border:1px solid var(--color-line);border-radius:var(--r-2);background:var(--color-surface);overflow:hidden}
.bgpanel>summary{cursor:pointer;list-style:none;padding:9px 11px;font-size:var(--fs-12);font-weight:600;color:var(--color-text-2);
  display:flex;align-items:center;gap:7px;flex-wrap:wrap;background:var(--color-surface-2);border-bottom:1px solid transparent}
.bgpanel[open]>summary{border-bottom-color:var(--color-line)}
.bgpanel>summary::-webkit-details-marker{display:none}
.bgpanel>summary:before{content:"";width:6px;height:6px;border-right:1.6px solid var(--color-muted);
  border-bottom:1.6px solid var(--color-muted);transform:rotate(-45deg);transition:transform var(--dur) var(--ease);flex:0 0 auto}
.bgpanel[open]>summary:before{transform:rotate(45deg)}
.bgsum{font-size:var(--fs-11);font-weight:500;color:var(--color-muted);background:var(--color-surface);
  border:1px solid var(--color-line);border-radius:var(--r-pill);padding:2px 8px;margin-left:auto}
.bgbody{padding:10px 11px 12px}
.bgrow{display:flex;gap:6px;flex-wrap:wrap;align-items:center;min-width:0}
.bgrow>*{min-width:0;max-width:100%}
.bgrow .btn{flex:0 0 auto;height:26px;font-size:var(--fs-11);padding:0 9px}
.bgrow .chk{min-height:26px;font-size:var(--fs-11)}
.bgmodebar{display:flex;gap:2px;margin-top:9px;background:var(--color-surface-2);border:1px solid var(--color-line);padding:2px;border-radius:var(--r-2)}
.bgmode{flex:1 1 0;min-width:0;border:0;border-radius:5px;padding:5px 8px;font:inherit;font-size:var(--fs-11);font-weight:500;
  cursor:pointer;background:transparent;color:var(--color-muted);transition:.15s}
.bgmode.active{background:var(--color-surface);color:var(--color-primary);font-weight:600;box-shadow:var(--shadow-sm)}
.bgmode:disabled{opacity:.45;cursor:not-allowed}
.bghint{font-size:var(--fs-11);color:var(--color-muted);line-height:1.55;margin-top:6px;min-height:15px;
  overflow-wrap:anywhere;white-space:normal}
.bghint.warn{color:#8A4B00;background:#FFF6E6;border:1px solid #F3D19A;border-radius:var(--r-1);padding:5px 8px}
.bggrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px 8px;margin-top:8px}
.bggrid label{display:block;font-size:var(--fs-11);color:var(--color-muted);margin-bottom:3px}
.bggrid input{height:26px;font-size:var(--fs-11);min-width:0;width:100%}
.bgaxis{margin-top:8px;display:flex;flex-direction:column;gap:6px}
.bgaxisrow{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.bgaxisrow .bgaxislabel{flex:0 0 64px;font-size:var(--fs-11);font-weight:500;color:var(--color-muted)}
.bgaxisrow input[type=number]{width:70px;height:26px;font-size:var(--fs-11)}
.bgaxisrow input[type=range]{flex:1 1 110px;min-width:90px}
.bgaxisrow .live{flex:0 0 48px;text-align:right;font-size:var(--fs-11);color:var(--color-muted);font-weight:600}
.bgratio{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:8px}
.bgratio .chk{min-height:26px;font-size:var(--fs-11)}
.bgratio .bghint{margin:0;padding:0;flex:1 1 200px}
.bgquick{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.bgquick .btn{flex:1;min-width:96px;height:26px;font-size:var(--fs-11);padding:0 8px}
.bgzoom{display:flex;align-items:center;gap:8px;margin-top:8px}

/* ---------- 元素编辑覆盖层 ---------- */
.paper-stage .elem-overlay{position:absolute;inset:0;z-index:5;pointer-events:none;touch-action:none}
.paper-stage.elem-pick .elem-overlay{pointer-events:auto}
.paper-stage .elem-box{position:absolute;box-sizing:border-box;border:1.5px dashed rgba(36,87,245,.55);
  background:rgba(36,87,245,.04);border-radius:2px;pointer-events:auto;cursor:move;touch-action:none;user-select:none}
.paper-stage .elem-box:hover{border-color:var(--color-primary);background:rgba(36,87,245,.11)}
.paper-stage .elem-box.active{border:2px solid var(--color-danger);background:rgba(192,54,44,.09);
  box-shadow:0 0 0 2px rgba(192,54,44,.16);z-index:8}
.paper-stage .elem-box.dragging{border-style:solid;background:rgba(192,54,44,.14);z-index:10}
.paper-stage .elem-box.off{border-style:dotted;border-color:rgba(120,130,145,.65);background:rgba(120,130,145,.09)}
.paper-stage .elem-box .elem-tag{position:absolute;left:0;top:-20px;font-size:10px;line-height:15px;padding:1px 6px;
  border-radius:4px;background:var(--color-primary);color:#fff;white-space:nowrap;display:none;pointer-events:auto;
  align-items:center;gap:5px;box-shadow:0 2px 6px rgba(15,23,42,.2)}
.paper-stage .elem-box.active .elem-tag,.paper-stage .elem-box:hover .elem-tag,.paper-stage .elem-box.dragging .elem-tag{display:inline-flex}
.paper-stage .elem-box.active .elem-tag,.paper-stage .elem-box.dragging .elem-tag{background:var(--color-danger)}
.paper-stage .elem-hide-btn{border:none;background:rgba(255,255,255,.22);color:#fff;border-radius:3px;
  font-size:10px;line-height:13px;padding:0 4px;cursor:pointer;font-weight:600}
.paper-stage .elem-hide-btn:hover{background:rgba(255,255,255,.4)}
.paper-stage .elem-handle{position:absolute;width:11px;height:11px;box-sizing:border-box;background:#fff;
  border:2px solid var(--color-danger);border-radius:2px;pointer-events:auto;touch-action:none;z-index:11;
  box-shadow:0 1px 4px rgba(15,23,42,.28)}
.paper-stage .elem-handle[data-ehandle="nw"]{left:-6px;top:-6px;cursor:nwse-resize}
.paper-stage .elem-handle[data-ehandle="ne"]{right:-6px;top:-6px;cursor:nesw-resize}
.paper-stage .elem-handle[data-ehandle="sw"]{left:-6px;bottom:-6px;cursor:nesw-resize}
.paper-stage .elem-handle[data-ehandle="se"]{right:-6px;bottom:-6px;cursor:nwse-resize}
.paper-stage .elem-group-box{position:absolute;box-sizing:border-box;border:2px dashed #7C3AED;
  background:rgba(124,58,237,.05);border-radius:3px;z-index:9;pointer-events:none}
.paper-stage .elem-group-box .elem-group-tag{position:absolute;left:0;top:-22px;font-size:10px;line-height:16px;
  padding:1px 7px;border-radius:4px;background:#7C3AED;color:#fff;white-space:nowrap;box-shadow:0 2px 6px rgba(15,23,42,.2)}
.paper-stage .elem-group-box .elem-handle{border-color:#7C3AED;pointer-events:auto}
.paper-stage .elem-marquee{position:absolute;box-sizing:border-box;border:1.5px solid var(--color-primary);
  background:rgba(36,87,245,.12);border-radius:2px;pointer-events:none;z-index:12}
.elemkind{font-size:var(--fs-11);font-weight:600;padding:1px 7px;border-radius:var(--r-pill);
  background:var(--color-primary-soft);color:var(--color-primary);white-space:nowrap}
.elemkind.formula{background:rgba(124,58,237,.1);color:#7E22CE}
.elemkind.vector{background:rgba(11,122,75,.09);color:var(--color-success)}
.elemkind.image{background:rgba(180,83,9,.1);color:var(--color-warning)}
.elembatchbar{display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding-top:5px;border-top:1px solid var(--color-line)}
.elembatchbar input[type=number]{width:62px;height:24px;font-size:var(--fs-11)}

/* ---------- 设备控制台 ---------- */
.view-device{flex:1;min-height:0;overflow:auto;padding:14px;background:var(--color-bg)}
.view-device[hidden]{display:none!important}
.device{padding:0}
.devhead{display:flex;align-items:center;gap:10px;margin:0 0 10px;flex-wrap:wrap}
.devhead h2{margin:0;font-size:var(--fs-13);font-weight:600;display:flex;align-items:center;gap:8px;color:var(--color-text)}
.devhead h2 .step{width:18px;height:18px;border-radius:5px;background:var(--color-primary-soft);color:var(--color-primary);
  font-size:var(--fs-11);font-weight:700;display:grid;place-items:center;flex:0 0 auto}
.devbadge{margin-left:auto;font-size:var(--fs-11);font-weight:600;padding:3px 10px;border-radius:var(--r-pill);
  background:var(--color-surface-2);color:var(--color-muted);border:1px solid var(--color-line);white-space:nowrap}
.devbadge.on{background:rgba(11,122,75,.08);color:var(--color-success);border-color:rgba(11,122,75,.22)}
.devbadge.busy{background:rgba(180,83,9,.08);color:var(--color-warning);border-color:rgba(180,83,9,.24)}
.devbadge.err{background:var(--color-danger-soft);color:var(--color-danger);border-color:rgba(192,54,44,.24)}
.devgrid{display:grid;grid-template-columns:300px minmax(0,1fr) 320px;gap:12px;align-items:start}
.devcol{background:var(--color-surface);border:1px solid var(--color-line);border-radius:var(--r-3);
  padding:12px 13px;min-width:0}
.devcol h3{margin:0 0 8px;font-size:var(--fs-12);font-weight:600;color:var(--color-text);
  display:flex;align-items:center;gap:6px}
.devcol h3:not(:first-child){margin-top:14px;padding-top:12px;border-top:1px solid var(--color-line)}
/* 点动矩阵：3 列（X/Y/Z）× 2 行（正向/反向）
   X+  Y+  Z+
   X-  Y-  Z- */
.jogpad{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));grid-template-rows:repeat(2,44px);gap:6px;margin-top:8px}
.jogpad .btn{height:44px;min-height:44px;padding:0;gap:1px;font-size:14px;font-weight:600;letter-spacing:.2px;
  font-variant-numeric:tabular-nums;border-radius:var(--r-2)}
.jogpad .btn span{font-size:var(--fs-11);font-weight:600;color:var(--color-muted);line-height:1}
.jogpad .btn:hover span{color:var(--color-primary)}
.jogpad .btn:active{transform:translateY(1px)}
.jogpad .jog[data-jog="x+"]{grid-area:1/1}
.jogpad .jog[data-jog="y+"]{grid-area:1/2}
.jogpad .jog[data-jog="z+"]{grid-area:1/3}
.jogpad .jog[data-jog="x-"]{grid-area:2/1}
.jogpad .jog[data-jog="y-"]{grid-area:2/2}
.jogpad .jog[data-jog="z-"]{grid-area:2/3}
.jog-hint{margin-top:6px}
.machsettings{margin-top:8px;padding:10px;border:1px solid var(--color-line);border-radius:var(--r-2);
  background:var(--color-surface-2)}
.machsettings .grid3{margin-top:0}
.axisbar{margin-top:8px;padding:7px 9px;border:1px solid var(--color-primary-soft-2);border-radius:var(--r-1);
  background:var(--color-primary-soft);color:var(--color-primary);font-size:var(--fs-11);font-weight:500;
  line-height:1.55;cursor:pointer;transition:.15s}
.axisbar:hover{border-color:var(--color-primary);box-shadow:var(--ring)}
.axisbar .arrow{float:right;font-weight:700}
.devbtns{display:grid;grid-template-columns:1fr 1fr;gap:5px;margin-top:8px}
.devbtns .btn{font-size:var(--fs-11);height:28px;padding:0 6px}
.speedgrid{display:grid;grid-template-columns:repeat(5,1fr);gap:0 10px}
.speedgrid input{font-variant-numeric:tabular-nums}
.speed-actions{display:flex;gap:7px;flex-wrap:wrap;margin-top:9px}
.speed-actions .btn{flex:1;min-width:140px}
.speed-live{font-size:var(--fs-11);color:var(--color-text-2);background:var(--color-surface-2);
  border:1px solid var(--color-line);border-radius:var(--r-1);padding:6px 9px;margin-top:8px;line-height:1.6}
.presetbar{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:8px}
.presetbar .presetlabel{font-size:var(--fs-11);color:var(--color-muted);font-weight:500}
.presetbar .btn{height:24px;font-size:var(--fs-11);padding:0 8px}
.inkbadge{display:inline-block;margin:0 0 8px;padding:4px 9px;border-radius:var(--r-pill);
  background:rgba(11,122,75,.08);color:var(--color-success);border:1px solid rgba(11,122,75,.2);
  font-size:var(--fs-11);font-weight:600}
.progresswrap{margin-top:10px}
.progressbar{height:5px;border-radius:99px;background:var(--color-surface-3);overflow:hidden}
.progressbar>div{height:100%;width:0;border-radius:99px;background:var(--color-primary);transition:width .2s var(--ease)}
.progressmeta{display:flex;justify-content:space-between;gap:8px;font-size:var(--fs-11);color:var(--color-muted);margin-top:5px}
.devcmdline{font-family:var(--font-mono);font-size:var(--fs-11);background:#0F172A;color:#D6E4FF;padding:7px 9px;
  border-radius:var(--r-1);margin-top:8px;min-height:30px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.waitbanner{display:none;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;
  background:#FFF7E8;border:1px solid #F3D19A;border-radius:var(--r-2);padding:9px 11px;margin-top:10px}
.waitbanner.on{display:flex}
.waitbanner b{font-size:var(--fs-11);color:#8A4B00;line-height:1.55;font-weight:500}
.devlog{height:210px;overflow:auto;background:#0F172A;border-radius:var(--r-2);padding:8px 10px;
  font-family:var(--font-mono);font-size:var(--fs-11);line-height:1.7;color:#C9D6EA}
.devlog .ln{white-space:pre-wrap;word-break:break-all}
.devlog .tx{color:#7FC4FF}
.devlog .rx{color:#9FE6B8}
.devlog .warn{color:#FFD68A}
.devlog .error{color:#FF9B93}
.devmeta{font-size:var(--fs-11);color:var(--color-muted);margin-top:7px;line-height:1.8}

/* ---------- 实时书写 ---------- */
.live-wrap{flex:1;min-height:0;background:#0D1726;border-radius:var(--r-3);padding:10px;display:flex;flex-direction:column;gap:8px}
.live-hud{background:#101F35;color:#DBE7FF;border:1px solid #29456E;border-radius:var(--r-1);padding:7px 11px;
  font-size:var(--fs-11);line-height:1.6;display:flex;flex-wrap:wrap;gap:6px 16px;align-items:center}
.live-hud b{color:#fff}
.live-hud .live-dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#FF3B30;
  box-shadow:0 0 0 4px rgba(255,59,48,.16);animation:livePulse 1.1s infinite}
@keyframes livePulse{0%,100%{opacity:1}50%{opacity:.25}}
.live-canvas-box{position:relative;flex:1;min-height:0;background:#fff;border-radius:var(--r-1);overflow:auto;
  display:flex;justify-content:center;align-items:flex-start;padding:10px}
.live-canvas-box canvas{display:block;border:1px solid var(--color-line-strong);border-radius:2px;
  box-shadow:var(--shadow-md);background:#fff;max-width:100%}
.live-legend{display:flex;gap:14px;flex-wrap:wrap;font-size:var(--fs-11);color:#9FB6D8;padding:0 4px}
.live-legend i{display:inline-block;width:16px;height:0;border-top:2px solid;vertical-align:middle;margin-right:5px}
.live-msg{color:#C9D7F1;font-size:var(--fs-11);padding:9px;background:#101F35;border-radius:var(--r-1)}

/* ---------- 旧模式条（左栏顶部） ---------- */
.modebar{display:flex;gap:2px;padding:2px;background:var(--color-surface-2);border:1px solid var(--color-line);
  border-radius:var(--r-2);margin-bottom:12px}
.modetab{flex:1;border:0;border-radius:5px;padding:6px 8px;font:inherit;font-weight:500;font-size:var(--fs-11);
  cursor:pointer;background:transparent;color:var(--color-muted);transition:background var(--dur-fast),color var(--dur-fast)}
.modetab:hover{color:var(--color-text)}
.modetab.active{background:var(--color-surface);color:var(--color-primary);font-weight:600;box-shadow:var(--shadow-sm)}

/* ---------- 补字条目 ---------- */
.ovlist{display:flex;flex-direction:column;gap:6px;margin-top:8px}
.ovrow{border:1px solid var(--color-line);border-radius:var(--r-2);padding:8px;background:var(--color-surface-2);position:relative}
.ovrow.active{border-color:var(--color-primary);box-shadow:var(--ring)}
.ovhead{display:flex;align-items:center;justify-content:space-between;gap:6px;
  font-size:var(--fs-11);color:var(--color-text-2);font-weight:600;margin-bottom:5px}
.ovrow .grid3{gap:0 6px}
.ovrow input{height:26px;font-size:var(--fs-11);padding:0 7px}
.ovrow .ovtext{width:100%;height:26px;font-size:var(--fs-11);padding:0 8px;border:1px solid var(--color-line);
  border-radius:var(--r-1);margin-top:4px;background:var(--color-surface)}
.ovdel{border:0;background:var(--color-danger-soft);color:var(--color-danger);border-radius:var(--r-1);
  font-size:var(--fs-11);padding:2px 7px;cursor:pointer;font-weight:600}
.ovpick{border:0;background:rgba(11,122,75,.09);color:var(--color-success);border-radius:var(--r-1);
  font-size:var(--fs-11);padding:2px 7px;cursor:pointer;font-weight:600}

@media(max-width:1080px){
  .workspace{grid-template-columns:1fr}
  .form{display:none}
  .devgrid{grid-template-columns:1fr}
  .speedgrid{grid-template-columns:repeat(2,1fr)}
}

/* ---------- 左栏步骤面板（5 步切换，不滚动） ---------- */
.form{display:flex;flex-direction:column;min-height:0;overflow:hidden}
.form > .form-body{
  display:flex;flex-direction:column;gap:8px;padding:10px 14px 12px;
  flex:1 1 auto;min-height:0;overflow:auto;
}
.stepper{
  display:flex;gap:3px;padding:3px;flex:0 0 auto;
  background:var(--color-surface-2);border:1px solid var(--color-line);border-radius:var(--r-2);
}
.stepper button{
  flex:1 1 0;min-width:0;height:26px;padding:0;border:0;border-radius:var(--r-1);
  background:transparent;color:var(--color-muted);font-size:var(--fs-12);font-weight:500;
  white-space:nowrap;cursor:pointer;transition:background var(--dur-fast) var(--ease),color var(--dur-fast) var(--ease);
}
.stepper button:hover{color:var(--color-text)}
.stepper button.on{background:var(--color-surface);color:var(--color-text);font-weight:600;box-shadow:var(--shadow-sm)}
.form-body > .step{display:none;min-height:0}
.form-body > .step.active{display:block;animation:fadein var(--dur-fast) var(--ease)}
.step h2.sec .step{display:none}
.step h2.sec:first-child{margin-top:0}
.step .hint{margin-top:6px}
@keyframes fadein{from{opacity:0;transform:translateY(2px)}to{opacity:1;transform:translateY(0)}}

/* devgrid 四列：每列不超过 688 视口，整块不再压到状态栏 */
.devgrid{grid-template-columns:minmax(0,1.05fr) minmax(0,1.15fr) minmax(0,1.35fr) minmax(0,1.05fr);grid-template-rows:minmax(0,1fr);
  gap:10px;height:100%;align-items:stretch}
.devgrid > .devcol{min-height:0;overflow:auto;padding:12px}
.devcol h3:not(:first-child){margin-top:10px;padding-top:10px}
.devcol .devlog{height:auto;flex:1 1 auto;min-height:96px}
.devgrid .speedgrid{grid-template-columns:1fr 1fr}
.devgrid .speed-actions .btn{min-width:0;flex:1 1 auto}
.devgrid .jogpad{margin-top:6px}

/* 设备视图改成定高 flex 列，devgrid 才能拿到确切高度 */
.view-device{display:flex;flex-direction:column;overflow:hidden}
#devicePanel{flex:1 1 auto;min-height:0;display:flex;flex-direction:column;padding:0}
.view-device .devhead{flex:0 0 auto;padding:12px 14px 0}
#devicePanel > .devgrid{flex:1 1 auto;min-height:0;height:auto;padding:10px 14px 14px;overflow:hidden}

/* 设备列宽随窗口收缩，避免窄屏挤压换行 */
.devgrid .devcol h3{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.devgrid .devcol .btn{white-space:normal;line-height:1.25;height:auto;min-height:26px;padding-top:4px;padding-bottom:4px}
.devgrid .devcol .row input,.devgrid .devcol input[type="text"],.devgrid .devcol select{min-width:0}
.devgrid .devcol input[type="text"]{flex:1 1 auto;min-width:96px}
.devgrid .machsettings .grid3{grid-template-columns:repeat(3,minmax(0,1fr))}
.devgrid .machsettings .chk{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
@media (max-width:1120px){
  .devgrid .machsettings .grid3{grid-template-columns:1fr 1fr}
  .devgrid .speedgrid{grid-template-columns:1fr 1fr}
}

/* 小窗兜底：设备视图改为整页纵向滚动，不再被 774 视口裁切 */
#devRefresh,#devSendCmd{white-space:nowrap;flex:0 0 auto}
@media (max-width:1120px){
  .app:has(#viewDevice:not([hidden])){height:auto;min-height:calc(100vh - 26px);overflow:visible}
  .app:has(#viewDevice:not([hidden])) .view-device{overflow:visible}
  .app:has(#viewDevice:not([hidden])) #devicePanel{flex:none;min-height:0}
  .app:has(#viewDevice:not([hidden])) #devicePanel > .devgrid{flex:none;height:auto;overflow:visible}
  .app:has(#viewDevice:not([hidden])) .devgrid > .devcol{height:auto;min-height:0;overflow:visible}
  .app:has(#viewDevice:not([hidden])) .devbtns{grid-template-columns:1fr}
}

/* 矮窗（<790 高，如 1366x768）：设备页整页滚动，列不再被裁 */
@media (max-height:790px){
  .app:has(#viewDevice:not([hidden])){height:auto;min-height:calc(100vh - 26px);overflow:visible}
  .app:has(#viewDevice:not([hidden])) .view-device{overflow:visible}
  .app:has(#viewDevice:not([hidden])) #devicePanel{flex:none;min-height:0}
  .app:has(#viewDevice:not([hidden])) #devicePanel > .devgrid{flex:none;height:auto;overflow:visible;grid-template-rows:auto}
  .app:has(#viewDevice:not([hidden])) .devgrid > .devcol{height:auto;min-height:0;overflow:visible}
}

/* ===== 第 3 轮：设备页整合实时进度 + 机器设置弹层 + 悬浮控制条 + 点动十字 ===== */

/* 设备页三列：串口+点动 | 发送+日志 | 实时调速 */
.devgrid{grid-template-columns:minmax(0,304px) minmax(0,1fr) minmax(0,318px);grid-template-rows:minmax(0,1fr)}
.devgrid .devbtns{margin-top:8px}

/* 点动十字：3×3 中间留空，Z 轴独占右侧一列 */
.jogpad{grid-template-columns:repeat(3,minmax(0,1fr)) minmax(0,.86fr);grid-template-rows:repeat(3,40px);gap:6px}
.jogpad .btn{height:40px;min-height:40px;font-size:13px}
.jogpad .jog[data-jog="y-"]{grid-area:1/2}
.jogpad .jog[data-jog="x-"]{grid-area:2/1}
.jogpad .jog[data-jog="x+"]{grid-area:2/3}
.jogpad .jog[data-jog="y+"]{grid-area:3/2}
.jog-center{font-size:var(--fs-12);grid-area:2/2;display:grid;place-items:center;border:1px dashed var(--color-line-strong);border-radius:var(--r-1);color:var(--color-faint);letter-spacing:.1em;user-select:none}
.jog-z{grid-column:4;grid-row:1/span 3;display:flex;flex-direction:column;justify-content:center;gap:6px;padding-left:6px;border-left:1px solid var(--color-line)}
.jog-z .btn{flex:0 0 40px}

/* 机器设置弹出层 */
.tb-item{position:relative;display:flex}
.popover{position:absolute;top:calc(100% + 8px);right:0;width:min(468px,calc(100vw - 32px));max-height:calc(100vh - 132px);overflow:auto;
  background:var(--color-surface);border:1px solid var(--color-line);border-radius:var(--r-3);box-shadow:var(--shadow-lg);padding:12px;z-index:50}
.pop-head{display:flex;align-items:center;gap:8px;padding-bottom:9px;margin-bottom:10px;border-bottom:1px solid var(--color-line)}
.pop-head b{font-size:var(--fs-13);font-weight:700}
.pop-sub{font-size:var(--fs-11);color:var(--color-muted)}
.pop-head .btn{margin-left:auto}
.pop-body .machsettings{margin:0}
.pop-body .machsettings .grid3{grid-template-columns:repeat(3,minmax(0,1fr))}

/* 底部实时写字进度条 */
.live-strip{flex:0 0 auto;margin:0 14px 14px;border:1px solid var(--color-line);border-radius:var(--r-3);
  background:var(--color-surface);display:flex;flex-direction:column;overflow:hidden}
.live-strip-head{display:flex;align-items:center;gap:8px;height:42px;flex:0 0 42px;padding:0 12px}
.live-strip-head b{font-size:var(--fs-12);font-weight:700}
.live-strip-msg{font-size:var(--fs-11);color:var(--color-muted)}
.live-strip-hint{margin-left:auto;font-size:var(--fs-11);color:var(--color-faint)}
.live-strip-head .live-dot{width:8px;height:8px;border-radius:50%;background:var(--color-line-strong);flex:0 0 auto}
.live-strip.open .live-dot{background:var(--color-danger);box-shadow:0 0 0 3px rgba(199,58,42,.14)}
.live-strip-body{flex:0 0 270px;min-height:0;display:flex;padding:0 10px 10px}
.live-strip .live-wrap{flex:1;min-height:0;display:grid;grid-template-columns:minmax(0,1fr) 264px;grid-template-rows:auto minmax(0,1fr) auto;gap:8px;padding:10px;border-radius:var(--r-2)}
.live-strip .live-hud{grid-column:1/-1}
.live-strip .live-canvas-box{grid-column:1;grid-row:2/4;min-height:0}
.live-strip .live-legend{grid-column:2;grid-row:2;flex-direction:column;align-items:flex-start;gap:5px;align-content:flex-start}
.live-strip .live-msg{grid-column:2;grid-row:3}

/* 悬浮控制条 */
.float-pad{position:fixed;right:24px;bottom:48px;z-index:60;width:198px;background:var(--color-surface);
  border:1px solid var(--color-line);border-radius:var(--r-3);box-shadow:var(--shadow-lg);user-select:none;touch-action:none}
.float-pad.dragging{box-shadow:var(--shadow-lg),0 0 0 3px var(--color-primary-soft);cursor:grabbing}
.fp-head{display:flex;align-items:center;gap:6px;height:28px;padding:0 10px;border-bottom:1px solid var(--color-line);
  color:var(--color-muted);font-size:var(--fs-11);font-weight:600;letter-spacing:.04em;cursor:grab}
.fp-head svg{width:13px;height:13px;flex:0 0 auto;color:var(--color-faint)}
.float-pad.dragging .fp-head{cursor:grabbing}
.fp-row{display:grid;grid-template-columns:1.16fr 1fr 1fr;gap:6px;padding:8px}
.fp-row .btn{height:32px;padding:0 6px;font-size:var(--fs-12)}
.fp-row .btn:disabled{opacity:.45}

:root[data-theme="dark"] .float-pad{background:var(--color-surface);border-color:var(--color-line-strong)}
:root[data-theme="dark"] .popover{background:var(--color-surface);border-color:var(--color-line-strong)}
:root[data-theme="dark"] .live-strip{background:var(--color-surface)}
:root[data-theme="dark"] .jog-center{border-color:#33415A;color:#7F8FA8}


.live-strip-body[hidden]{display:none}
/* 设备三列紧凑化：点动命令两列排、卡片内边距收紧 */
#devicePanel .devbtns{grid-template-columns:repeat(2,minmax(0,1fr));gap:6px}
#devicePanel .devbtns .btn{height:auto;min-height:28px;padding-top:5px;padding-bottom:5px;line-height:1.3}
#devicePanel .devcol{padding:12px}
#devicePanel .devcol h3{margin:2px 0 8px}
#devicePanel .devcol .hint{margin-top:6px}

/* 设备页折叠区（笔与原点命令） */
#devicePanel .dev-more{border:1px solid var(--color-line);border-radius:var(--r-2);background:var(--color-surface-2);margin-top:8px}
#devicePanel .dev-more summary{cursor:pointer;list-style:none;padding:7px 10px;font-size:var(--fs-12);font-weight:700;color:var(--color-muted)}
#devicePanel .dev-more summary::-webkit-details-marker{display:none}
#devicePanel .dev-more summary::before{content:"▸";display:inline-block;margin-right:6px;transition:transform var(--dur) var(--ease)}
#devicePanel .dev-more[open] summary::before{transform:rotate(90deg)}
#devicePanel .dev-more[open] summary{border-bottom:1px solid var(--color-line)}
#devicePanel .dev-more .devbtns{padding:8px;margin-top:0}

/* 设备页高度链：面板不撑高，三列各自内部滚动，实时条固定在下 */
#viewDevice{min-height:0}
#devicePanel{flex:1 1 auto;min-height:0;overflow:hidden}
#devicePanel > .devgrid{flex:1 1 0;height:auto;min-height:0;overflow:hidden}
#devicePanel .devgrid > .devcol{min-height:0;overflow:auto}
#devicePanel .live-strip{flex:0 0 auto}

/* 实时进度条内画布按高度自适应（避免内层滚动条） */
.live-strip-body{flex:0 0 300px}
.live-strip .live-canvas-box{overflow:hidden;align-items:center}
.live-strip .live-canvas-box canvas{max-height:100%;max-width:100%;width:auto;height:auto}

@media (max-width:1120px){
  .devgrid{grid-template-columns:1fr}
  .live-strip-body{flex:0 0 auto;height:300px}
  .live-strip .live-wrap{grid-template-columns:1fr;grid-template-rows:auto minmax(180px,1fr) auto auto}
  .live-strip .live-canvas-box{grid-column:1;grid-row:2}
  .live-strip .live-legend{grid-column:1;grid-row:3;flex-direction:row;flex-wrap:wrap;column-gap:12px}
  .live-strip .live-msg{grid-column:1;grid-row:4}
}

/* ===== 第 4 轮：设备页三栏（串口点动 | 发送与命令 | 常驻实时进度）+ 调速弹层 ===== */
.devgrid{grid-template-columns:minmax(0,330px) minmax(0,1fr) minmax(0,352px)}
#devicePanel .devbtns{grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}
#devicePanel .devcol > h3 .live-strip-hint{margin-left:auto;font-weight:400;font-size:var(--fs-11);color:var(--color-muted)}
.pop-body .speedgrid{grid-template-columns:1fr 1fr}
.pop-body .presetbar{flex-wrap:wrap;gap:6px}
.pop-body .speed-actions{flex-wrap:wrap;gap:6px}
.pop-body .speed-live{margin-top:8px}
.pop-body .speed-live + .hint{margin-top:6px}
.live-col{display:flex;flex-direction:column;min-height:0;overflow:hidden}
.live-col > h3{flex:0 0 auto;display:flex;align-items:center;gap:6px}
.live-col .live-strip-msg{flex:0 0 auto;font-size:var(--fs-12);color:var(--color-muted);margin:2px 0 8px}
.live-col #liveBox{flex:1 1 auto;min-height:0;display:block;overflow:hidden}
.live-col .live-wrap{height:100%;display:flex;flex-direction:column;min-height:0}
.live-col .live-canvas-box{flex:1 1 auto;min-height:0;display:flex;align-items:center;justify-content:center}
.live-col .live-canvas-box canvas{max-height:100%;max-width:100%;width:auto;height:auto}
/* 设备页第一列高度微调：串口 + 点动对零必须一屏全展示 */
#devicePanel > .devcol:first-child h3{margin:12px 0 8px}
#devicePanel > .devcol:first-child .grid2{gap:6px 8px}
#devicePanel > .devcol:first-child .row{gap:6px}
#devicePanel .jogpad{grid-template-rows:repeat(2,34px);gap:5px}
#devicePanel .jogpad .btn{height:34px;font-size:var(--fs-14)}

/* ===== 第 4 轮：预览窗格回归 A4 比例（右侧信息栏 + 中间纸面） ===== */
.paper-stage{max-width:100%;max-height:100%}
@media (min-width:1200px){
  #content[style*="display: block"],#content[style*="display:block"]{display:grid!important;grid-template-columns:minmax(0,1fr) 300px;column-gap:14px;align-items:start;padding:0 14px 10px}
  #viewbox{grid-column:1;grid-row:1/span 8;height:100%;min-height:0;padding:8px 0 0;overflow:hidden}
  #pagebar,#viewTabs,#scaleBar,#elemPanel,#statgrid,#pageActions{grid-column:2;width:auto;margin:0;padding-left:0;padding-right:0}
  #pagebar{padding-top:6px;border-bottom:1px solid var(--color-line)}
  #viewTabs,#scaleBar{margin-top:4px}
  #elemPanel{max-height:190px;overflow:auto}
  #statgrid{height:auto;flex:0 0 auto;flex-wrap:wrap;gap:2px 10px;align-content:flex-start;padding:6px 0}
  #pageActions{height:auto;flex:0 0 auto;flex-wrap:wrap;gap:6px;padding:6px 0}
}
@media(max-width:1080px){
  .workspace{grid-template-columns:1fr;overflow:visible}
  .app{height:auto;min-height:calc(100vh - 26px);overflow:visible}
  .form{display:flex;max-height:44vh;border-right:0;border-bottom:1px solid var(--color-line)}
  .results{min-height:460px}
}
@media (min-width:1200px){
  #statgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:3px 10px;align-items:center}
  #statgrid .stat{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  #pageActions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px}
}
@media (min-width:1200px){
  #statgrid .stat{min-width:0;padding:2px 8px;display:flex;align-items:baseline;justify-content:space-between;gap:8px}
  #statgrid .stat .v{overflow:hidden;text-overflow:ellipsis}
}

/* ===== 第 5 轮：实时调速回到设备页（发送控制右侧），四栏 ===== */
.devgrid{grid-template-columns:minmax(0,318px) minmax(0,1fr) minmax(0,252px) minmax(0,296px)}
#devicePanel .speed-col{display:flex;flex-direction:column;gap:8px;overflow:hidden}
#devicePanel .speed-col > h3{margin:0 0 2px}
#devicePanel .speed-col #btnSpeed,#devicePanel .speed-col .pop-head,#devicePanel .speed-col #speedPopClose{display:none}
#devicePanel .speed-col .popover{position:static;display:block!important;border:0;box-shadow:none;padding:0;background:none;width:auto;max-width:none}
#devicePanel .speed-col .speedgrid{grid-template-columns:1fr 1fr;gap:6px 8px}
#devicePanel .speed-col .presetbar{display:flex;flex-wrap:wrap;gap:4px}
#devicePanel .speed-col .presetbar .btn{height:24px;font-size:11px;padding:0 6px}
#devicePanel .speed-col .speed-actions{display:grid;grid-template-columns:1fr 1fr;gap:4px}
#devicePanel .speed-col .speed-actions .btn{height:26px;font-size:11px;padding:0 4px}
#devicePanel .speed-col .speed-actions .btn.primary{grid-column:1/-1}
#devicePanel .speed-col .speed-live{font-size:11px;line-height:1.4;color:var(--color-muted)}
#devicePanel .speed-col .hint{font-size:11px;line-height:1.35}

/* ===== 设计检查 28 项：截断 / 重叠 / 对比度 / 点击区 ===== */
#scaleBar .btn{height:24px;min-height:24px}
.bgrow{flex-wrap:wrap}
.bgrow .btn,.bgmodebar .btn{height:auto;min-height:26px;white-space:normal;line-height:1.3;padding-top:4px;padding-bottom:4px}
.bggrid label,.bggrid .f{white-space:normal;line-height:1.3}
#statgrid .stat{display:block;min-width:0}
#statgrid{max-height:200px;overflow:auto}
#elemBatchBar{flex-wrap:wrap;gap:4px 6px}
#elemBatchBar span,#elemBatchBar .k,#elemBatchBar .v{white-space:normal;line-height:1.35}
#step1,#step2,#step3,#step4,#step5{overflow:auto;min-height:0}
:root[data-theme="dark"] #msg{color:#5FE3AE}
:root[data-theme="dark"] #pageTabs .tab.active{background:#3D68E0;border-color:#3D68E0;color:#fff}
:root[data-theme="dark"] #elemBatchBar span{color:#C9D6E8}
:root[data-theme="dark"] #axisHintLeft,:root[data-theme="dark"] #axisHintLeft span{color:#8FB0FF}
:root[data-theme="dark"] #viewTabs .viewtab{color:#B7C6DD}
:root[data-theme="dark"] #viewTabs .viewtab.active{color:#fff;background:#2C4C86;border-color:#2C4C86}
/* 第 5 轮修正：字号 ≥12px、窄屏回落单列、命令按钮不折行 */
#devicePanel .speed-col .hint,#devicePanel .speed-col .speed-live{font-size:var(--fs-12)}
#devicePanel .speed-col .presetbar .btn,#devicePanel .speed-col .speed-actions .btn{font-size:var(--fs-12)}
#devicePanel .speed-col .presetbar .btn{height:26px}
#devicePanel .speed-col .speed-actions .btn{height:28px}
#devicePanel .devbtns{grid-template-columns:repeat(2,minmax(0,1fr))}
#devicePanel .devbtns .btn{white-space:nowrap;font-size:var(--fs-12);padding-left:6px;padding-right:6px}
#devicePanel .devsend .btn,#devicePanel #devOpenLive,#devicePanel #devProgressText{white-space:nowrap}
@media(max-width:1080px){
  .devgrid{grid-template-columns:1fr}
  #devicePanel .devcol{overflow:visible}
}

/* ===== 第 6 轮：结果区不裁切、统计卡不重叠 ===== */
#pageBadges{flex-wrap:wrap;overflow:visible;row-gap:4px}
#pageBadges .badge{max-width:none;white-space:normal;overflow:visible;text-overflow:clip;flex:0 0 auto}
#viewTabs{flex-wrap:wrap;overflow:visible;row-gap:4px}
#viewTabs .viewtab{white-space:nowrap;flex:0 0 auto}
#scaleBar{flex-wrap:wrap;overflow:visible;row-gap:4px}
#scaleBar .btn{min-width:46px;white-space:nowrap}
#statgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(168px,1fr));grid-auto-rows:min-content;align-content:start;gap:6px 10px;overflow:auto;max-height:212px;padding-right:2px}
#statgrid .stat{display:flex;flex-direction:column;gap:1px;min-width:0;overflow:hidden;padding:4px 6px;border-radius:6px}
#statgrid .stat .k,#statgrid .stat .v{min-width:0;overflow-wrap:anywhere;word-break:break-word;line-height:1.3;white-space:normal}
#elemBatchBar{flex-wrap:wrap;overflow:visible;row-gap:4px}
#elemBatchBar > span{white-space:normal;overflow:visible}
:root[data-theme="dark"] #elemBatchBar > span,:root[data-theme="dark"] #elemBatchBar .k{color:#C9D6E8}
:root[data-theme="dark"] #elemBatchBar .v{color:#9FB2CC}

/* 第 6 轮修正：右侧信息栏显式分行，编辑栏不再压住统计卡 */
@media (min-width:1200px){
  #content[style*="display: block"],#content[style*="display:block"]{grid-template-rows:auto auto auto auto auto auto;grid-auto-flow:row;row-gap:6px}
  #viewbox{grid-column:1;grid-row:1/7}
  #pagebar{grid-row:1}
  #viewTabs{grid-row:2}
  #scaleBar{grid-row:3}
  #elemPanel{grid-row:4;position:static!important;max-height:none!important;overflow:visible!important}
  #statgrid{grid-row:5;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:4px 8px;max-height:150px;overflow:auto;align-content:start}
  #statgrid .stat{display:flex;align-items:baseline;justify-content:space-between;gap:6px;min-width:0;overflow:hidden;padding:2px 8px}
  #statgrid .stat .k{flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  #statgrid .stat .v{flex:0 0 auto;max-width:62%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:right}
  #pageActions{grid-row:6}
}

/* 第 7 轮：设备页四模块等宽 */
.devgrid{grid-template-columns:repeat(4,minmax(0,1fr))}
#devicePanel .devsend .btn,#devicePanel #devOpenLive,#devicePanel #devProgressText{white-space:normal;line-height:1.25;min-height:28px}
#devicePanel .speed-col .speed-actions .btn,#devicePanel .speed-col .presetbar .btn{white-space:normal;height:auto;min-height:26px;line-height:1.2;text-align:center}
/* 第 7 轮：批量缩放栏文字改用类，随主题换色（原先写死 inline #24508f / #5b7195） */
#elemBatchBar .batch-k{color:#24508f}
#elemBatchBar .batch-v{color:#5b7195}
:root[data-theme="dark"] #elemBatchBar .batch-k{color:#C9D6E8}
:root[data-theme="dark"] #elemBatchBar .batch-v{color:#A8BAD2}

/* ===== 第 8 轮：仿真参数调节 UI 收进右侧边栏 ===== */
@media (min-width:1200px){
  #content[style*="display: block"],#content[style*="display:block"]{grid-template-columns:minmax(0,1fr) 326px;column-gap:0;padding:0 0 8px}
  #viewbox{grid-column:1;grid-row:1;height:100%;min-height:0;padding:8px 12px 0;overflow:hidden}
  .side-rail{grid-column:2;grid-row:1;height:100%;min-height:0;overflow:auto;display:flex;flex-direction:column;gap:10px;padding:8px 12px 12px;border-left:1px solid var(--color-line);background:var(--color-surface)}
  .side-rail > *{width:100%;margin:0;padding-left:0;padding-right:0;flex:0 0 auto}
  .side-rail #pagebar{padding-top:2px}
  .side-rail #elemPanel{border:1px solid var(--color-line);border-radius:10px;padding:8px;background:var(--color-surface-2)}
  .side-rail #elemPanel .etrow{display:grid;grid-template-columns:1fr 1fr;gap:6px;align-items:center}
  .side-rail #elemPanel .etinfo{grid-column:1/-1;flex:1 1 auto;font-size:var(--fs-11)}
  .side-rail #elemPanel .etrow .btn{width:100%}
  .side-rail #elemPanel .etrow .chk{min-height:26px;padding-left:2px}
  .side-rail #elemBatchBar{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;align-items:center}
  .side-rail #elemBatchBar .batch-k,.side-rail #elemBatchBar .batch-v{grid-column:1/-1;margin:0}
  .side-rail #elemBatchBar input{width:100%}
  .side-rail #statgrid{max-height:none;overflow:visible;grid-template-columns:1fr}
  .side-rail #pageActions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px}
  .side-rail #scaleBar{margin-top:0}
}
@media (max-width:1199px){ .side-rail{padding:6px 14px;display:flex;flex-direction:column;gap:8px} }

/* ===== 第 9 轮：网页缩放/窄视口时参数栏不挤扁，改为框内折叠 + 滚轮浏览 ===== */
.side-rail{overflow:auto;overscroll-behavior:contain;scrollbar-gutter:stable}
.side-rail > *{flex:0 0 auto;min-width:0}
.side-rail #elemPanel .etrow{grid-template-columns:repeat(auto-fit,minmax(132px,1fr))}
.side-rail #elemPanel .etrow .btn{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;padding-left:4px;padding-right:4px}
.side-rail #elemBatchBar{grid-template-columns:repeat(auto-fit,minmax(62px,1fr))}
.side-rail #elemBatchBar .btn{white-space:nowrap;min-width:0;padding-left:4px;padding-right:4px}
.side-rail #elemPanel .etrow .chk{white-space:normal;line-height:1.25}
@media (max-width:1199px){
  #content[style*="display: block"],#content[style*="display:block"]{grid-template-columns:minmax(0,1fr)!important;grid-template-rows:auto!important}
  .side-rail{max-height:min(46vh,420px);margin:0 14px 10px;padding:8px 10px;border:1px solid var(--color-line);border-radius:10px;background:var(--color-surface);flex:0 0 auto;display:flex;flex-direction:column;gap:8px}
  .side-rail #elemPanel .etrow{grid-template-columns:repeat(auto-fit,minmax(120px,1fr))}
}

/* 第 9 轮修正：参数栏按钮保底宽度，批量缩放按钮不缩字 */
.side-rail #elemPanel .etrow .btn{min-width:68px;min-height:26px}
.side-rail #elemBatchBar{grid-template-columns:repeat(auto-fill,minmax(72px,1fr))}
.side-rail #elemBatchBar .btn{min-width:64px;min-height:24px}
.side-rail #elemBatchBar #elemBatchScaleApply,.side-rail #elemBatchBar .chk{grid-column:1/-1}
.side-rail #elemBatchBar #elemBatchScalePct{grid-column:span 2}

/* 第 9 轮修正：边栏与纸面预览同高，铺满内容区 */
@media (min-width:1200px){
  #content[style*="display: block"],#content[style*="display:block"]{grid-template-rows:minmax(0,1fr)!important;align-items:stretch}
  .side-rail{height:100%!important;align-self:stretch}
}

/* 第 9 轮修正：窄视口（≈160% 缩放）设备页不折行、不叠字 */
#devicePanel .jogpad{grid-template-columns:repeat(3,minmax(0,1fr));grid-template-rows:repeat(2,34px)}
#devicePanel .jog-z{min-width:0;display:flex;flex-direction:column;gap:5px}
#devicePanel .jogpad .btn,#devicePanel .jog-z .btn{min-width:44px;min-height:34px;height:34px}
#devicePanel .speed-col .hint,#devicePanel .speed-col .chk{position:static;margin:0}
#devicePanel .speed-col .pop-body{display:flex;flex-direction:column;gap:6px;min-height:0}
@media (max-width:900px){
  #devicePanel .devsend{display:flex;flex-direction:column;gap:6px}
  #devicePanel .devsend .btn{white-space:nowrap;text-align:left;min-height:26px}
  #devicePanel #devProgressText{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  #devicePanel .devcol .grid2 label.f{white-space:nowrap}
}

/* 第 9 轮修正 2：调速字段网格分行，窄屏长按钮不折行 */
#speedPop .pop-body{display:flex;flex-direction:column;gap:8px;min-width:0}
#speedPop .speedgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));grid-auto-rows:min-content;gap:6px 8px;min-width:0}
#speedPop .speedgrid > .presetbar,#speedPop .speedgrid > .speed-actions{grid-column:1/-1}
#speedPop .presetbar{display:flex;flex-wrap:wrap;gap:4px}
#speedPop .presetlabel{flex:0 0 100%}
#speedPop .hint{grid-column:1/-1}
@media (max-width:900px){
  #devSendAll,#devSendCal,#devSpeedApply,#devSpeedReset,#devProgressText{white-space:nowrap}
}

/* 第 9 轮修正 3：窄屏调速按钮单行，长说明让位 */
#devicePanel #devSpeedApply,#devicePanel #devSpeedReset,#devicePanel #devSendAll,#devicePanel #devSendCal,#devicePanel #devProgressText{white-space:nowrap}
@media (max-width:1200px){
  #devicePanel .speed-col #speedPop .pop-body > .hint{display:none}
  #devicePanel .speed-col .speedgrid{grid-auto-rows:min-content}
}

/* 第 9 轮修正 4：调速面板在设备页为静态流式，绝不浮到别列上面 */
#devicePanel #speedPop{position:static!important;left:auto!important;right:auto!important;top:auto!important;bottom:auto!important;width:auto!important;max-width:none!important;transform:none!important}
#devicePanel .speed-col .speedgrid{grid-template-columns:repeat(2,minmax(0,1fr))}

/* 第 9 轮修正 5：单列堆叠时各列按内容增高，不再溢出压住下一列 */
@media (max-width:1080px){
  #devicePanel .devgrid{grid-template-columns:1fr;height:auto!important;min-height:0}
  #devicePanel .devcol{height:auto!important;max-height:none!important;overflow:visible!important}
  #devicePanel .devcol > *{min-width:0}
}

/* 第 9 轮修正 6：实时速度状态行允许换行，避免超长单行 */
#devicePanel #devSpeedLive{white-space:normal;overflow-wrap:anywhere;word-break:break-word;line-height:1.35}

/* 第 9 轮修正 7：窄屏状态行限宽，主动折成两行 */
@media (max-width:1200px){ #devicePanel #devSpeedLive{max-width:44ch} }

/* ===== 第 10 轮：边栏内页签条/徽标不再裁切、参数栏不压缩放条 ===== */
.side-rail > *{margin-top:0!important;margin-bottom:0!important}
.side-rail #pagebar{height:auto!important;flex:0 0 auto!important;flex-wrap:wrap;align-items:flex-start;gap:6px;padding:4px 0}
.side-rail #pageTabs{width:100%;flex-wrap:wrap;gap:4px}
.side-rail #pageBadges{margin-left:0;overflow:visible;flex-wrap:wrap;gap:4px;width:100%}
.side-rail #pageBadges .badge{max-width:100%;height:auto;white-space:normal;overflow:visible;text-overflow:clip;overflow-wrap:anywhere;line-height:1.3}
.side-rail #elemPanel{position:static!important;flex:0 0 auto;top:auto!important}
.side-rail #scaleBar{flex-wrap:wrap;gap:4px}

/* ===== 第 11 轮：左栏两个父级折叠（转换设置 / 预览与信息）；原右侧边栏并入左栏 ===== */
.form-body > .step{display:block!important;padding:0 12px 10px;border:0;background:none}
.form-body > .step + .step{border-top:1px dashed var(--color-line);padding-top:10px;margin-top:2px}
.form-body > .step:first-of-type{padding-top:8px}
.form-body.steps-hidden > .step{display:none!important}
.acc-head{display:flex;align-items:center;gap:8px;width:100%;height:38px;margin:0;padding:0 12px;border:0;border-radius:0;
  background:var(--color-surface-2);color:var(--color-text);font:600 13px/1 var(--font-sans);text-align:left;cursor:pointer}
.acc-head:hover{background:var(--color-surface-3)}
.acc-head .acc-sub{margin-left:auto;font-weight:400;font-size:var(--fs-11);color:var(--color-muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.acc-head::before{content:"▾";flex:0 0 auto;width:10px;font-size:10px;color:var(--color-muted)}
.acc-head:not(.on)::before{content:"▸"}
.acc-head.on{border-bottom:1px solid var(--color-line)}
#sideRail.acc-hidden{display:none}
.form-body #sideRail{display:flex;flex-direction:column;gap:10px;height:auto;max-height:none;overflow:visible;
  border:0;border-radius:0;padding:10px 12px 12px;background:none}
.form-body #sideRail > *{width:100%;min-width:0;margin:0;padding-left:0;padding-right:0}
#content{grid-template-columns:minmax(0,1fr)}
.form-body #pageBadges .badge{font-size:var(--fs-11);padding:2px 7px}
.form-body #statgrid{grid-template-columns:repeat(2,minmax(0,1fr))}

/* 第 11 轮修正：左栏父级不被 flex 压缩 */
.form-body > .step,.form-body > .acc-head,.form-body > #sideRail{flex:0 0 auto!important;min-height:0}
.form-body{overflow-y:auto!important}

/* 第 11 轮修正 2：步骤不再各自滚动（整栏滚动），机器设置浮层压住设备页 */
.form-body > .step{max-height:none!important;overflow:visible!important;height:auto!important}
.toolbar{position:relative;z-index:800}
#tbMachineWrap{position:relative;z-index:810}
#machinePop{z-index:820}

/* 第 11 轮修正 3：背景图面板收起时内容真正隐藏，不再溢出压住生成按钮/预览信息 */
#bgPanel{height:auto!important;max-height:none!important;overflow:visible!important}
#bgPanel:not([open]) > .bgbody{display:none!important}
#bgPanel[open] > .bgbody{display:block}

/* 第 11 轮修正 4：窄屏堆叠时状态栏回到文档流末尾，避免盖住滚动内容 */
@media (max-width:1180px){
  .statusbar{position:static!important}
  .app{height:auto!important;min-height:auto!important}
}

/* 第 11 轮修正 5：状态栏常驻文档流末尾（各面板自身滚动，不需要悬浮） */
.statusbar{position:static!important}

/* 第 12 轮：左栏内视图页签 / 缩放条换行后高度自适应，不再压到下一条 */
#viewTabs{height:auto!important;flex:0 0 auto!important;min-height:34px;padding:4px 0;align-items:center}
#viewTabs .viewtab{height:26px}
#scaleBar{height:auto!important;flex:0 0 auto!important;min-height:34px;padding:2px 0}

/* 第 13 轮：参数/预览区实测问题修正
   1) 预览与信息整组移到左栏顶部（紧邻画布），转换设置在下
   2) 页签条在左栏内高度自适应（3 页页签换行不再被裁）
   3) 统计卡数值不再被 83px 的列宽裁掉
   4) 组标题吸顶 */
.form-body{display:flex;flex-direction:column}
.form-body > #accPreviewHead{order:-4}
.form-body > #sideRail{order:-3}
.form-body > #accConvertHead{order:-2}
.form-body > .step{order:-1}
.acc-head{position:sticky;top:0;z-index:5;box-shadow:0 1px 0 var(--color-line)}
#sideRail .pagebar,.form-body .pagebar{height:auto!important;flex:0 0 auto!important;flex-wrap:wrap;align-items:center;padding:4px 0;overflow:visible}
#sideRail .pagebar .tabs{flex-wrap:wrap;gap:4px}
.form-body #statgrid{grid-template-columns:repeat(2,minmax(0,1fr))}
.form-body #statgrid .stat{min-width:0;padding:6px 8px}
.form-body #statgrid .stat .v{font-size:12px;line-height:1.3;white-space:normal;overflow-wrap:anywhere;word-break:break-word}
.form-body #statgrid .stat .k{font-size:var(--fs-11);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

/* 第 13 轮修正：窄屏堆叠时左栏不再内部滚动（内容全部展开，随文档滚动），
   避免被裁掉的内容与状态栏区域产生矩形相交 */
@media (max-width:1180px){
  .panel.form{height:auto!important;max-height:none!important}
  .form-body{overflow:visible!important;max-height:none!important;height:auto!important}
}

/* 第 14 轮：左栏取消内部滚动（随文档滚动），彻底消除"内容滚出容器后压住标题栏/状态栏"的矩形相交；
   徽标与统计卡改为高度自适应（不再按单行高度裁切） */
.panel.form{height:auto!important;max-height:none!important;overflow:visible!important}
.form-body{overflow:visible!important;max-height:none!important;height:auto!important}
.workspace{align-items:flex-start}
.acc-head{position:static!important;box-shadow:none}
.form-body #pageBadges .badge{height:auto!important;min-height:22px;line-height:1.35;padding:2px 8px;display:inline-flex;align-items:center;white-space:normal;overflow:visible;max-width:100%}
.form-body #statgrid .stat{height:auto!important;align-content:start;row-gap:2px}
.form-body #statgrid .stat .v{white-space:normal}

/* 第 14 轮修正：整页随内容增长（不再用视口高度裁切左栏），文档自身滚动 */
.app{height:auto!important;min-height:100vh}
.workspace{height:auto!important;overflow:visible!important;align-items:flex-start}
.panel.results{min-height:596px;height:auto}

/* 第 15 轮：整页滚动方案下把「预览与信息」提到左栏最上（画布不再沉到 1300px 处），设置在其下 */
.form-body{display:flex;flex-direction:column}
.form-body > #accPreviewHead{order:-6}
.form-body > #sideRail{order:-5}
.form-body > #accConvertHead{order:-4}

/* ===== 第 16 轮：复选框文字不再被方框压住 + 预览滚轮缩放 ===== */
.side-rail #elemPanel .etrow .chk,
.side-rail #elemBatchBar .chk,
.elemtoolbar .chk{padding-left:24px!important;padding-right:8px!important;min-height:26px;display:inline-flex;align-items:center}
.side-rail #elemPanel .etrow .chk{justify-content:flex-start;white-space:nowrap}
.side-rail #elemBatchBar .chk{justify-content:flex-start;white-space:nowrap}
.vzoom-hint{margin-left:auto;display:inline-flex;align-items:center;gap:4px;font-size:var(--fs-11);color:var(--color-muted);white-space:nowrap}
.vzoom-hint b{font-weight:600;color:var(--color-text);font-variant-numeric:tabular-nums}
.viewbox.zoomed{align-items:flex-start;justify-content:flex-start;padding:12px}
#content[style*="display: block"] #viewbox,#content[style*="display:block"] #viewbox,#viewbox.zoomed{overflow:auto!important}

/* 第 16 轮修正：批量缩放栏里 input{width:100%} 把复选框也拉宽了（319px 的白色块压住文字），只让数字输入占满 */
.side-rail #elemBatchBar input[type="checkbox"]{width:24px!important;height:24px!important;min-width:24px!important;
  left:0!important;top:50%!important;transform:translateY(-50%)!important;margin:0!important}
.side-rail #elemBatchBar input[type="number"]{width:100%}

/* ===== 第 17 轮：整页可滚动（body 原本 overflow:hidden 把下方内容锁死）+ 模式切换吸附置顶 ===== */
html,body{height:auto!important;overflow-y:auto!important;overflow-x:hidden!important}
body{min-height:100vh}
.app{overflow:visible!important;height:auto!important}
.workspace{overflow:visible!important}
.form-body > .modebar-top{order:-9;position:sticky;top:0;z-index:30;margin:0 0 2px;flex:0 0 auto;
  background:var(--color-surface);border:1px solid var(--color-line);border-radius:var(--r-2);
  box-shadow:0 4px 10px -6px rgba(15,23,42,.35)}
.form-body > .modebar-top .modetab{height:30px}

/* ===== 第 18 轮：滚动容器归到 html（body 也 auto 时 sticky 不生效） ===== */
html{overflow-y:auto!important;overflow-x:hidden!important;height:auto!important}
body{overflow:visible!important;height:auto!important;min-height:100vh}

/* ===== 第 19 轮：PDF / 手动输入 整段切换；右侧预览随滚动保持可见 ===== */
#stepText .sec{margin-top:0}
#stepText textarea{min-height:170px}
.panel.results{position:sticky;top:12px;align-self:start;max-height:calc(100vh - 24px);overflow:auto}

/* 第 19 轮修正：4604 行的 .form-body>.step{display:block!important} 会压过 inline style，
   整段切换必须用同权重+!important 的类规则 */
.form-body > #stepText{display:none!important}
.form-body.text-mode > #stepText{display:block!important}
.form-body.text-mode > #step1,
.form-body.text-mode > #step4{display:none!important}
</style>
</head>
<body>
<div class="app">
<header class="titlebar">
  <div class="tb-brand">
    <svg class="brand-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19l7-7 3 3-7 7-3-3z"/><path d="M18 13l-1.5-7.5L2 2l3.5 14.5L13 18l5-5z"/><path d="M2 2l7.586 7.586"/><circle cx="11" cy="11" r="2"/></svg>
    <span class="product">Hybrid PDF Plotter</span>
  </div>
  <span class="tb-divider"></span>
  <span class="doc">中文工作台 · 单线手写体 → GRBL 写字机</span>
  <div class="tb-caption"><span class="ver">v1.0</span></div>
</header>
<div class="toolbar">
  <div class="tb-left">
    <button class="btn ghost" id="tbImport" type="button">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M4 20h16"/></svg>
      导入 PDF / DOCX
    </button>
    <button class="btn ghost" id="tbSample" type="button">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 4h9l7 7v9H4z"/><path d="M13 4v7h7"/></svg>
      内置示例
    </button>
    <button class="btn primary" id="tbGenerate" type="button">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v4"/><path d="M12 17v4"/><path d="M3 12h4"/><path d="M17 12h4"/><circle cx="12" cy="12" r="3.2"/></svg>
      生成并仿真预览
    </button>
    <button class="btn ghost" id="tbDirectPrint" type="button" title="跳过手写字体替换，保留 PDF / DOCX 原始字形直接单线化生成 G-code">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 6 2 18 2 18 9"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="8"/></svg>
      原样直打（不换字体）
    </button>
    <span class="vsep"></span>
    <div class="seg" id="viewSeg" role="tablist" aria-label="视图切换">
      <button class="active" data-view="convert" role="tab" aria-selected="true" type="button">转换工作台</button>
      <button data-view="device" role="tab" aria-selected="false" type="button">设备控制台</button>
    </div>
  </div>
  <div class="tb-right">
    <span class="pill" id="tbStatus"><span class="dot"></span>设备未连接</span>
    <button class="btn ghost" id="tbConnect" type="button">连接设备</button>
    <div class="tb-item" id="tbMachineWrap">
      <button class="btn ghost" id="btnMachine" type="button" aria-haspopup="dialog" aria-expanded="false" title="展开机器设置（轴向映射与默认参数）">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h10"/><path d="M18 7h2"/><circle cx="16" cy="7" r="2"/><path d="M4 17h6"/><path d="M14 17h6"/><circle cx="12" cy="17" r="2"/></svg>
        机器设置
      </button>
      <div class="popover" id="machinePop" role="dialog" aria-label="机器设置" hidden>
        <div class="pop-head"><b>机器设置</b><span class="pop-sub">轴向映射与默认参数</span>
          <button class="btn ghost icon" id="machinePopClose" type="button" aria-label="收起机器设置">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12"/><path d="M18 6 6 18"/></svg>
          </button>
        </div>
        <div class="pop-body">
          <div class="machsettings">

          <div class="grid3">
            <label class="chk"><input type="checkbox" id="flipX"> 翻转 X 轴</label>
            <label class="chk"><input type="checkbox" id="flipY"> 翻转 Y 轴</label>
            <label class="chk"><input type="checkbox" id="swapXY"> 交换 X/Y</label>
          </div>
          <div class="grid2" style="margin-top:9px">
            <div>
              <label class="f" for="pageOrigin">原点位置（四角）</label>
              <select id="pageOrigin">
                <option value="top_left" selected>左上角 (top_left)</option>
                <option value="top_right">右上角 (top_right)</option>
                <option value="bottom_left">左下角 (bottom_left)</option>
                <option value="bottom_right">右下角 (bottom_right)</option>
              </select>
            </div>
            <div>
              <label class="f" for="originReference">原点参照基准</label>
              <select id="originReference">
                <option value="page" selected>页面边界四角 (page)</option>
                <option value="ink_bounds">字边界四角 (ink_bounds)</option>
              </select>
            </div>
          </div>
          <div class="hint">「页面边界」以整张纸四角为 (0,0)；「字边界」以文字紧致外接框四角为 (0,0)（例如对笔尖放在写字区左上角时选「左上角 + 字边界」）。</div>
          <div class="hint" id="axisHint">当前轴向：ORIGIN=TOP_LEFT | FLIP: X=OFF Y=OFF | SWAP=OFF</div>
          <div class="hint">勾选/取消后<b>立即实时生效</b>（不断串口、无需先保存）：马上点上面的 X+ / Y+ 即可验证方向。</div>
          <button class="btn ghost big" id="saveProfile" type="button" style="margin-top:9px">💾 保存为默认机器参数</button>
          <div class="hint" id="profileHint">保存 Z 轴、速度与轴向翻转，写回 config/machine_profile.yaml，重启后依然生效。</div>
          <div class="hint" id="axesLiveHint">轴向实时同步：等待操作…</div>
        
          </div>
        </div>
      </div>
    </div>
    <button class="btn ghost icon" id="themeToggle" type="button" aria-label="切换暗夜/白天模式" aria-pressed="false" title="切换到暗夜模式">
      <svg class="i-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3c.132 0 .263 0 .393 0a7.5 7.5 0 0 0 7.92 12.446a9 9 0 1 1 -8.313 -12.454z"/></svg>
      <svg class="i-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="M4.93 4.93l1.41 1.41"/><path d="M17.66 17.66l1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="M6.34 17.66l-1.41 1.41"/><path d="M19.07 4.93l-1.41 1.41"/></svg>
    </button>
  </div>
</div>
<main class="workspace" id="viewConvert">
  <section class="panel form">
    <div class="form-body">
    <div class="modebar modebar-top">
      <button class="modetab active" data-mode="pdf" type="button">PDF / DOCX 混合转换</button>
      <button class="modetab" data-mode="text" type="button">手动输入文字</button>
    </div>
    <button class="acc-head on" id="accConvertHead" type="button" aria-expanded="true"><span class="acc-t">转换设置</span><span class="acc-sub">文档 · 字库 · 参数 · 过滤 · 输出</span></button>
    <div class="step active" id="step1" role="tabpanel">

    <div id="pdfSourceBlock">
      <h2 class="sec"><span class="step">1</span>选择源文档</h2>
      <div class="drop" id="drop">
        <input type="file" id="pdfFile" accept="application/pdf,.pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document,.docx">
        <div class="big"><svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M9 13h6M9 17h4"/></svg></div>
        <b>点击或拖拽 PDF / DOCX 文件到此处</b>
        <small id="fileLabel">尚未选择文件</small>
      </div>
      <div class="row">
        <button class="btn ghost" id="useSample" type="button"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 5l11 7-11 7z"/></svg>加载内置示例 PDF</button>
      </div>
      <div class="hint">示例文件：samples/demo_mixed_report.pdf（3 页，含流程图 / 表格 / 公式 / 嵌入图）。<br>
      上传 Word 文档（.docx）会先自动渲染成标准 A4 PDF，再走完全相同的转换流程；旧版 .doc 请先另存为 .docx。</div>
    </div>

    </div>
    <div class="step" id="stepText" style="display:none">
      <h2 class="sec"><span class="step">1</span>手动输入文字</h2>
      <textarea id="editorText" placeholder="在此输入或粘贴任意文字，支持多段落、换行、中英数混合与符号…"></textarea>
      <div class="row">
        <button class="btn ghost" id="fillSampleText" type="button">填入示例文本</button>
        <button class="btn ghost" id="clearText" type="button">清空</button>
      </div>
      <div class="hint" id="textStats">0 字 · 0 行</div>
      <div class="grid2">
        <div><label class="f">字号 (mm)</label><input type="number" id="fontSize" value="5.5" step="0.1" min="1"></div>
        <div><label class="f">行距倍率</label><input type="number" id="lineSpacing" value="1.6" step="0.05" min="0.8"></div>
      </div>
      <div class="grid2">
        <div><label class="f">对齐方式</label>
          <select id="align"><option value="left" selected>左对齐</option><option value="center">居中</option><option value="right">右对齐</option></select>
        </div>
        <div><label class="f">纸张</label>
          <select id="paperSize"><option value="210x297" selected>A4 210×297</option><option value="148x210">A5 148×210</option><option value="216x279">Letter 216×279</option></select>
        </div>
      </div>
      <div class="grid2">
        <div><label class="f">左边距 (mm)</label><input type="number" id="marginLeft" value="15" step="1" min="0"></div>
        <div><label class="f">右边距 (mm)</label><input type="number" id="marginRight" value="15" step="1" min="0"></div>
        <div><label class="f">上边距 (mm)</label><input type="number" id="marginTop" value="15" step="1" min="0"></div>
        <div><label class="f">下边距 (mm)</label><input type="number" id="marginBottom" value="15" step="1" min="0"></div>
      </div>
      <label class="chk" style="margin-top:9px"><input type="checkbox" id="drawRuledLines"> 绘制横格线</label>
    </div>
    <div class="step" id="step2" role="tabpanel">
    <h2 class="sec"><span class="step">2</span>手写字库</h2>
    <label class="f">搜索字库</label>
    <input type="text" id="fontSearch" placeholder="输入关键词筛选，例如 如果梦 / 真迹 / xiongzai">
    <label class="f">选择字库（默认推荐第 1 名）</label>
    <select id="fontSelect"></select>
    <div class="fontinfo" id="fontInfo">正在读取字库清单…</div>

    </div>
    <div class="step" id="step3" role="tabpanel">
    <h2 class="sec"><span class="step">3</span>书写参数</h2>
    <label class="f">手写自然抖动 <b id="jitterVal">0.35</b></label>
    <input type="range" id="jitter" min="0" max="1" step="0.01" value="0.35">
    <label class="f">字距倍率 <b id="charSpacingVal">1.15</b></label>
    <input type="range" id="charSpacing" min="0.80" max="1.60" step="0.01" value="1.15">
    <div class="hint">放宽汉字间距；若超过行宽会自动回调，绝不压出表格 / 流程图框。</div>
    <label class="f">汉字最小步进（em 比例） <b id="cjkMinVal">0.85</b></label>
    <input type="range" id="cjkMin" min="0.50" max="1.20" step="0.01" value="0.85">

    </div>
    <div class="step" id="step4" role="tabpanel">
    <h2 class="sec">文本过滤</h2>
    <div id="pdfFilterBlock">
      <div class="switch"><span>去除虚线框</span><label class="toggle"><input type="checkbox" id="removeDashed" checked><span></span></label></div>
      <div class="switch"><span>去除浅底纹</span><label class="toggle"><input type="checkbox" id="removeLight" checked><span></span></label></div>
      <div class="switch"><span>去除页脚</span><label class="toggle"><input type="checkbox" id="removeFooter" checked><span></span></label></div>
      <div class="switch"><span>移除留白占位符</span><label class="toggle"><input type="checkbox" id="removePlaceholders"><span></span></label></div>
      <label class="f">页码范围（留空 = 全部）</label>
      <input type="text" id="pages" placeholder="例如 1,2 或 1-3">

      <h2 class="sec passive">✍ 手动补字 / 填空标注</h2>
      <div class="hint">开启“移除留白占位符”后，在下方添加实测数据；生成后切到
        <b>原 PDF 叠合图</b>，用鼠标点击即可自动填入当前页精确 X/Y 坐标。</div>
      <div class="ovlist" id="overlayList"></div>
      <div class="row">
        <button class="btn ghost" id="overlayAdd" type="button">＋ 添加补字条目</button>
        <button class="btn ghost" id="overlayClear" type="button">清空补字</button>
      </div>
    </div>


    </div>
    <div class="step" id="step5" role="tabpanel">
    <h2 class="sec"><span class="step">4</span>GRBL Z 轴与速度参数</h2>
    <div class="grid2">
      <div><label class="f">z_up (mm)</label><input type="number" id="zUp" value="0" step="0.1"></div>
      <div><label class="f">z_down (mm)</label><input type="number" id="zDown" value="2" step="0.1"></div>
      <div><label class="f">z_speed (mm/min)</label><input type="number" id="zSpeed" value="5000" step="100"></div>
      <div><label class="f">feed_rate (mm/min)</label><input type="number" id="feedRate" value="3000" step="100"></div>
      <div><label class="f">rapid_rate (mm/min)</label><input type="number" id="rapidRate" value="6000" step="100"></div>
      <div><label class="f">dwell_down (s)</label><input type="number" id="dwellDown" value="0.06" step="0.01"></div>
    </div>
    <div class="presetbar" id="leftSpeedPresets">
      <span class="presetlabel">一键速度预设：</span>
      <button class="btn ghost" data-speed-preset="fine" type="button">精细慢速 (1500/3000)</button>
      <button class="btn ghost" data-speed-preset="standard" type="button">标准快速 (3000/6000)</button>
      <button class="btn ghost" data-speed-preset="turbo" type="button">极速 (6000/12000)</button>
    </div>
    <div class="axisbar" id="axisHintLeft" role="button" tabindex="0"
         title="点击平滑滚动到下方「USB 写字机连接与机器设置 · 机器设置（轴向映射与默认参数）」">
      机器轴向：ORIGIN=TOP_LEFT | FLIP: X=OFF Y=OFF | SWAP=OFF（前往下方「机器设置」调整并点动测试）
      <span class="arrow">↓</span>
    </div>
    <div class="hint">勾选下方的翻转/交换后<b>立即实时生效</b>：点动测试、走框巡边、校准卡与 PDF/文字生成共用同一套轴向映射。</div>

    <details class="bgpanel" id="bgPanel">
      <summary>自定义背景（套打参考，不写入 G-code）
        <span class="bgsum" id="bgSummary">未导入背景</span>
      </summary>
      <div class="bgbody">
        <div class="bgrow">
          <button class="btn ghost primary" id="bgUploadBtn" type="button">导入背景图 / PDF</button>
          <input type="file" id="bgFile" accept=".png,.jpg,.jpeg,.webp,.bmp,.pdf,image/png,image/jpeg,image/webp,image/bmp,application/pdf" style="display:none">
          <label class="chk"><input type="checkbox" id="bgEnabled"> 显示背景</label>
          <button class="btn ghost" id="bgClear" type="button">清除背景</button>
        </div>
        <div class="bgmodebar">
          <button class="bgmode" id="bgDragMode" type="button" aria-pressed="false" disabled title="拖动背景模式：拖动 8 个手柄自由拉伸，拖动选框内部平移">拖动/拉伸背景模式</button>
          <button class="bgmode active" id="bgPickMode" type="button" aria-pressed="true">点图取坐标补字</button>
        </div>
        <div class="bghint" id="bgTip">导入作业本纸、实验报告空白表单的图片或 PDF 第 1 页，作为屏幕套打参考；背景不会进入 .gcode 落笔路径。</div>
        <div class="bggrid">
          <div><label for="bgOffsetX">X 偏移 (mm)</label><input type="number" id="bgOffsetX" value="0" step="0.1" disabled></div>
          <div><label for="bgOffsetY">Y 偏移 (mm)</label><input type="number" id="bgOffsetY" value="0" step="0.1" disabled></div>
          <div><label for="bgScalePct">统一等比 (%)</label><input type="number" id="bgScalePct" value="100" step="1" min="0.01" disabled></div>
          <div><label for="bgOpacityPct">不透明度 (%)</label><input type="number" id="bgOpacityPct" value="55" step="1" min="0" max="100" disabled></div>
        </div>
        <div class="bgaxis">
          <div class="bgaxisrow">
            <span class="bgaxislabel">X 拉伸 (%)</span>
            <input type="number" id="bgScaleXPct" value="100" step="1" min="0.01" disabled>
            <input type="range" id="bgScaleXRange" min="1" max="500" step="1" value="100" disabled>
            <span class="live" id="bgScaleXLive">100%</span>
          </div>
          <div class="bgaxisrow">
            <span class="bgaxislabel">Y 拉伸 (%)</span>
            <input type="number" id="bgScaleYPct" value="100" step="1" min="0.01" disabled>
            <input type="range" id="bgScaleYRange" min="1" max="500" step="1" value="100" disabled>
            <span class="live" id="bgScaleYLive">100%</span>
          </div>
        </div>
        <div class="bgratio">
          <label class="chk"><input type="checkbox" id="bgLockAspect"> 锁定宽高比</label>
          <div class="bghint">不勾选即可沿 X / Y 轴独立自由拉伸；勾选或按住 Shift 拖角手柄时等比联动。</div>
        </div>
        <div class="bgquick">
          <button class="btn ghost" id="bgStretchFill" type="button" disabled>↔ 拉伸铺满纸张</button>
          <button class="btn ghost" id="bgFitWidth" type="button" disabled>适应纸宽</button>
          <button class="btn ghost" id="bgCover" type="button" disabled>居中铺满</button>
          <button class="btn ghost" id="bgReset" type="button" disabled>重置位置</button>
        </div>
      </div>
    </details>

      <button class="btn primary big" id="generate" type="button" hidden>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v4"/><path d="M12 17v4"/><path d="M3 12h4"/><path d="M17 12h4"/><circle cx="12" cy="12" r="3.2"/></svg>
        生成并仿真预览
      </button>
    <div class="convert-progress" id="cpLeft" aria-live="polite">
      <div class="cp-head"><span>实时转换进度</span><span class="pct" id="cpLeftPct">0.0%</span></div>
      <div class="cp-bar"><div id="cpLeftFill"></div></div>
      <div class="cp-meta">
        <span class="stage" id="cpLeftStage">等待开始…</span>
        <span class="page" id="cpLeftPage">—</span>
        <span class="time" id="cpLeftTime">已用 0.0s</span>
      </div>
    </div>
    <button class="btn ghost big" id="calibrate" type="button" style="margin-top:9px">生成 Z 轴校准卡</button>
    <div class="hint">转换在本地完成，不会上传到任何服务器；3 页通常需要数秒。</div>
    </div>
    <button class="acc-head on" id="accPreviewHead" type="button" aria-expanded="true"><span class="acc-t">预览与信息</span><span class="acc-sub">页面 · 视图 · 缩放 · 统计</span></button>
    <div class="side-rail" id="sideRail">
        <div class="pagebar">
          <div class="tabs" id="pageTabs"></div>
          <div class="badges" id="pageBadges"></div>
        </div>
        <div class="viewtabs" id="viewTabs">
          <button class="viewtab active" data-view="paper">纸面成稿图</button>
          <button class="viewtab" data-view="overlay">原 PDF 叠合图</button>
          <button class="viewtab" data-view="toolpath">刀路诊断图</button>
          <button class="viewtab" data-view="html">交互式书写回放</button>
        </div>
        <div class="scalebar" id="scaleBar">
          <span class="sclabel">📐 整页等比例缩放 (%)</span>
          <input type="number" id="contentScalePct" value="100" step="1" min="1" title="整页内容等比例缩放百分比，修改后立即重算 G-code 与预览">
          <input type="range" id="contentScaleRange" min="10" max="250" step="1" value="100">
          <button class="btn ghost" type="button" data-scale-preset="50">50%</button>
          <button class="btn ghost" type="button" data-scale-preset="75">75%</button>
          <button class="btn ghost" type="button" data-scale-preset="100">100%</button>
          <button class="btn ghost" type="button" data-scale-preset="125">125%</button>
          <button class="btn ghost" type="button" data-scale-preset="150">150%</button>
          <span class="vzoom-hint" id="vzoomHint" title="在预览上滚动鼠标滚轮缩放；双击空白处恢复 100%">🖱 滚轮缩放 · 双击复位 <b id="vzoomPct">100%</b></span>
        </div>
        <div class="elemtoolbar" id="elemPanel" style="display:none">
          <div class="etrow">
            <button class="btn ghost primary" id="elemPickToggle" type="button" aria-pressed="true">🧩 框选拖拽元素：开</button>
            <div class="etinfo" id="elemActiveInfo">空白处拉框批量多选，或按住 Shift/Ctrl 点击多选；拖动框内平移，拖动四角手柄等比例缩放。</div>
            <span class="bgsum" id="elemSummary">0 个元素</span>
          </div>
          <div class="etrow">
            <button class="btn ghost" id="elemSelectTexts" type="button" title="一键选中本页全部文本元素">全选文字</button>
            <button class="btn ghost" id="elemSelectAll" type="button" title="一键选中本页全部可见元素">全选全部</button>
            <button class="btn ghost" id="elemClearSel" type="button" disabled>取消选区</button>
            <button class="btn ghost" id="elemToggleHide" type="button" disabled>👁 隐藏/恢复选中</button>
            <button class="btn ghost" id="elemResetOne" type="button" disabled>↺ 重置选中</button>
            <button class="btn primary" id="elemApply" type="button">✓ 应用修改重绘</button>
            <button class="btn ghost" id="elemReset" type="button">↺ 重置本页全部</button>
            <label class="chk"><input type="checkbox" id="elemAutoApply" checked> 松手自动重绘</label>
            <label class="chk"><input type="checkbox" id="elemShowHidden"> 显示已隐藏框</label>
          </div>
          <div class="elembatchbar" id="elemBatchBar">
            <span class="batch-k" style="font-size:12px;font-weight:700">🔍 批量缩放选中项：</span>
            <button class="btn ghost" type="button" data-batch-mul="0.9" disabled>−10%</button>
            <button class="btn ghost" type="button" data-batch-mul="1.1" disabled>+10%</button>
            <button class="btn ghost" type="button" data-batch-mul="1.2" disabled>+20%</button>
            <button class="btn ghost" type="button" data-batch-mul="1.5" disabled>+50%</button>
            <span class="batch-v" style="font-size:12px;margin-left:4px">设为倍率(%)</span>
            <input type="number" id="elemBatchScalePct" value="120" step="5" min="15" max="800" disabled>
            <button class="btn ghost primary" id="elemBatchScaleApply" type="button" disabled>✓ 批量缩放</button>
            <label class="chk" title="勾选时以选区联合框左上角为锚点同步放大间距，避免多行放大后重叠；取消勾选时每个元素在各自原地缩放"><input type="checkbox" id="elemBatchGroupAnchor" checked> 整体间距联动</label>
          </div>
        </div>
        <div class="statgrid" id="statgrid"></div>
        <div class="actions" id="pageActions"></div>
      </div>
    </div>
  </section>

  <section class="panel results" id="results">
    <div class="convert-progress main" id="cpMain" aria-live="polite">
      <div class="cp-head"><span>PDF / DOCX → 单线手写体 → G-code 预览</span><span class="pct" id="cpMainPct">0.0%</span></div>
      <div class="cp-bar"><div id="cpMainFill"></div></div>
      <div class="cp-meta">
        <span class="stage" id="cpMainStage">等待开始…</span>
        <span class="page" id="cpMainPage">—</span>
        <span class="time" id="cpMainTime">已用 0.0s</span>
      </div>
    </div>



    <div class="empty" id="empty">
      <div class="glyph"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg></div>
      <h3>等待生成</h3>
      <p>上传 PDF / DOCX 或加载内置示例，选择字库与参数后点击“生成并仿真预览”。<br>
      每页会产出纸面成稿图、原 PDF 叠合图、刀路诊断图与可交互的书写回放。</p>
    </div>
    <div id="content" style="display:none">
      <div id="msg" class="msg"></div>
              <div class="viewbox" id="viewbox"></div>

    </div>
    <div class="loading" id="loading" style="display:none">
      <div class="spinner"></div>
      <b>正在转换并反解析 G-code…</b>
      <small>首次加载字库可能稍慢，请稍候</small>
    </div>
  </section>

</main>

<aside class="view-device" id="viewDevice" hidden>
  <section class="panel device devgrid-4col" id="devicePanel">
    <div class="devhead">
      <h2 class="sec"><span class="step">5</span>USB 写字机连接与机器设置（轴向映射 · 直发控制）</h2>
      <span class="devbadge" id="devBadge">未连接</span>
    </div>
    <div class="devgrid">
      <div class="devcol">
        <h3>串口连接</h3>
        <label class="f" title="USB / CH340 自动置顶；mock:grbl 为无硬件仿真">串口设备</label>
        <div class="row">
          <select id="devPort"></select>
          <button class="btn ghost" id="devRefresh" type="button" title="刷新串口列表">⟳ 刷新</button>
        </div>
        <div class="grid2">
          <div><label class="f">波特率</label>
            <select id="devBaud"><option>115200</option><option>250000</option><option>57600</option><option>9600</option></select>
          </div>
          <div><label class="f">仿真行延时 (s)</label>
            <input type="number" id="devMockDelay" value="0.002" step="0.001" min="0" max="1">
          </div>
        </div>
        <div class="row">
          <button class="btn primary" id="devConnect" type="button" title="真实机器连接前请先关闭奎享雕刻 / Candle 等占用串口的软件；首次调试建议先用 mock:grbl 演练">连接</button>
          <button class="btn ghost" id="devDisconnect" type="button" disabled>断开</button>
        </div>
        <div class="hint" id="devPortHint">正在读取串口…</div>

        <h3>点动对零</h3>
        <div class="grid2">
          <div><label class="f">XY 步长 (mm)</label>
            <select id="devStepXY"><option>0.5</option><option selected>1</option><option>5</option><option>10</option><option>25</option></select>
          </div>
          <div><label class="f">Z 步长 (mm)</label>
            <select id="devStepZ"><option>0.2</option><option selected>0.5</option><option>1</option><option>2</option></select>
          </div>
        </div>
        <div class="jogpad" role="group" aria-label="手动点动：XY 十字排列，Z 轴在右侧上下" title="X− 左 / X+ 右 / Y− 上 / Y+ 下；Z 在右侧（Z+ 抬笔、Z− 落笔）">
          <button class="btn ghost jog" data-jog="y-" type="button" aria-label="Y 轴负方向点动">Y<span>−</span></button>
          <button class="btn ghost jog" data-jog="x-" type="button" aria-label="X 轴负方向点动">X<span>−</span></button>
          <span class="jog-center" aria-hidden="true">XY</span>
          <button class="btn ghost jog" data-jog="x+" type="button" aria-label="X 轴正方向点动">X<span>+</span></button>
          <button class="btn ghost jog" data-jog="y+" type="button" aria-label="Y 轴正方向点动">Y<span>+</span></button>
          <div class="jog-z">
            <button class="btn ghost jog" data-jog="z+" type="button" aria-label="Z 轴正方向点动（抬笔）">Z<span>+</span></button>
            <button class="btn ghost jog" data-jog="z-" type="button" aria-label="Z 轴负方向点动（落笔）">Z<span>−</span></button>
          </div>
        </div>

        <h3>笔与原点命令</h3>
        <div class="devbtns">
          <button class="btn ghost" data-devcmd="pen_up" type="button">测试抬笔</button>
          <button class="btn ghost" data-devcmd="pen_down" type="button">测试落笔</button>
          <button class="btn ghost" data-devcmd="zero" type="button">设为原点 G92 (XYZ)</button>
          <button class="btn ghost" data-devcmd="zero_z" type="button">仅设 Z0 (G92 Z0)</button>
          <button class="btn ghost" data-devcmd="home" type="button">抬笔回原点</button>
          <button class="btn ghost" data-devcmd="unlock" type="button">解锁 $X</button>
          <button class="btn ghost" data-devcmd="trace" type="button">抬笔走框巡边</button>
        </div>
      </div>

      <div class="devcol">
        <h3>发送控制</h3>
        <label class="chk" style="margin-bottom:9px" title="点击发送预览页时，自动先发送 G92 X0 Y0 Z0 将当前笔尖位置设为起始原点">
          <input type="checkbox" id="devAutoZero" checked> 发送前自动设当前位置为 XYZ 原点 (G92)
        </label>
        <button class="btn primary" id="devSendPage" type="button" disabled>发送当前预览页</button>
        <button class="btn ghost" id="devSendAll" type="button" style="margin-top:8px" disabled>批量发送全部页（换纸暂停）</button>
        <button class="btn ghost" id="devSendCal" type="button" style="margin-top:8px" disabled>发送 Z 轴校准卡（60×60）</button>
        <button class="btn ghost" id="devOpenLive" type="button" style="margin-top:8px">查看实时写字进度</button>
        <div class="waitbanner" id="devWaitBanner">
          <b id="devWaitText">第 1 页已写完并回零，请换好纸后点击【继续写下一页】</b>
          <button class="btn primary" id="devNextPage" type="button">继续写下一页</button>
        </div>
        <div class="progresswrap">
          <div class="progressbar"><div id="devProgressFill"></div></div>
          <div class="progressmeta">
            <span id="devProgressText">未开始</span>
            <span id="devTimeText">0.0s / 0.0s</span>
          </div>
        </div>
        <div class="devcmdline" id="devCurrentCmd">等待发送…</div>
        <div class="row">
          <button class="btn ghost" id="devPause" type="button" disabled>暂停</button>
          <button class="btn ghost" id="devResume" type="button" disabled>继续</button>
        </div>
        <button class="btn danger big" id="devEstop" type="button" disabled>■ 急停 (E-Stop)</button>
        <div class="hint">急停会写入 GRBL Soft Reset (0x18)，随后自动 $X 解锁并抬笔。换纸后请确认纸张已固定再继续。</div>
        <h3>串口收发日志</h3>
        <div class="devlog" id="devLog"><div class="ln">尚未连接。</div></div>
        <label class="f">手动发送单行 G-code</label>
        <div class="row">
          <input type="text" id="devCommand" placeholder="例如 G0 Z5 / $X / ?">
          <button class="btn ghost" id="devSendCmd" type="button">发送</button>
        </div>
        <div class="hint" id="devCmdReply">未连接时不可发送。</div>
        <div class="devmeta" id="devMeta"></div>
      </div>

        <div class="devcol speed-col" id="tbSpeedWrap">
        <button class="btn ghost" id="btnSpeed" hidden type="button" aria-haspopup="dialog" aria-expanded="false" title="展开实时调速">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 17a8 8 0 0 1 16 0"/><path d="M12 17 16 10"/><circle cx="12" cy="17" r="1.6"/></svg>
          实时调速
        </button>
        <div class="popover" id="speedPop" role="dialog" aria-label="实时调速">
          <h3>实时调速</h3>
          <div class="pop-head" hidden><b>实时调速</b><span class="pop-sub">运行中可调，不设上下限</span>
            <button class="btn ghost icon" id="speedPopClose" type="button" aria-label="收起实时调速">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12"/><path d="M18 6 6 18"/></svg>
            </button>
          </div>
          <div class="pop-body">
          <div class="hint">所有速度字段都<b>不设任何上下限</b>，也不强制 rapid_rate ≥ feed_rate；
            仅要求是有限正数。点击【立即应用速度】后，下一行 G-code 立刻使用新 F 值（运行中同样生效）。</div>
          <div class="speedgrid">
            <div><label class="f">绘制速度 feed_rate</label><input type="number" id="spFeed" value="3000" step="100" placeholder="任意正数"></div>
            <div><label class="f">空跑速度 rapid_rate</label><input type="number" id="spRapid" value="6000" step="100" placeholder="任意正数"></div>
            <div><label class="f">Z 轴速度 z_speed</label><input type="number" id="spZ" value="5000" step="100" placeholder="任意正数"></div>
            <div><label class="f">点动速度 jog_speed</label><input type="number" id="spJog" value="6000" step="100" placeholder="任意正数"></div>
            <div><label class="f">实时倍率 speed_scale</label><input type="number" id="spScale" value="1.0" step="0.1" placeholder="任意正数"></div>
          </div>
          <div class="presetbar" id="liveSpeedPresets">
            <span class="presetlabel">一键速度预设：</span>
            <button class="btn ghost" data-speed-preset="fine" type="button">精细慢速 (1500/3000)</button>
            <button class="btn ghost" data-speed-preset="standard" type="button">标准快速 (3000/6000)</button>
            <button class="btn ghost" data-speed-preset="turbo" type="button">极速 (6000/12000)</button>
          </div>
          <div class="speed-actions">
            <button class="btn primary" id="devSpeedApply" type="button">立即应用速度（运行中可调）</button>
            <button class="btn ghost" id="devSpeedReset" type="button">重置倍率 1.0x</button>
            <button class="btn ghost" data-feed-override="dec10" type="button">−10%</button>
            <button class="btn ghost" data-feed-override="reset" type="button">100%</button>
            <button class="btn ghost" data-feed-override="inc10" type="button">+10%</button>
          </div>
          <div class="speed-live" id="devSpeedLive">实时速度：等待连接…</div>
          <div class="hint" id="traceInkHint">当前页文字边界：生成预览后显示（巡边严格按 ink_bounds 走文字紧致外接框）</div>
          </div>
        </div>
      </div>

        <div class="devcol live-col" id="liveStrip" aria-label="实时写字进度">
          <h3><span class="live-dot" id="liveStripDot"></span>实时写字进度<span class="live-strip-hint">每 1.2 s 刷新</span></h3>
          <div class="live-strip-msg" id="liveStripMsg">未开始 · 发送后自动回放</div>
          <div class="live-strip-body" id="liveBox"></div>
        </div>
      </div>
  </section>
</aside>
<footer class="statusbar">
  <span class="sb-item"><span class="sb-dot"></span>本地服务 · 127.0.0.1</span>
  <span class="sb-item">字库 <b>374</b></span>
  <span class="sb-item">预览由 .gcode 反解析</span>
  <span class="sb-right"><span class="sb-item">零 CDN · 离线可用</span><span class="sb-item">v1.0</span></span>
</footer>
</div>

<div class="float-pad" id="floatPad" role="group" aria-label="急停、暂停与继续">
  <div class="fp-head" id="fpHead" title="按住可拖到任意位置">
    <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="9" cy="6" r="1.4"/><circle cx="15" cy="6" r="1.4"/><circle cx="9" cy="12" r="1.4"/><circle cx="15" cy="12" r="1.4"/><circle cx="9" cy="18" r="1.4"/><circle cx="15" cy="18" r="1.4"/></svg>
    <span>书写控制</span>
  </div>
  <div class="fp-row">
    <button class="btn danger" id="fpEstop" type="button" title="Soft Reset、解锁并抬笔">急停</button>
    <button class="btn ghost" id="fpPause" type="button" disabled>暂停</button>
    <button class="btn ghost" id="fpResume" type="button" disabled>继续</button>
  </div>
</div>
<script>window.__errs=[];window.addEventListener("error",function(e){__errs.push(String(e.message)+" @"+e.lineno+":"+e.colno)});</script>
<script>
(function(){
  "use strict";
  const $ = (id) => document.getElementById(id);
  let FONTS = [], DEFAULT_FONT = "", selected = [], pageIndex = 0, viewName = "paper";
  let usingSample = true, uploadFile = null;
  let CURRENT_JOB = "", DEV_STATE = null, DEV_PORTS = [], DEV_POLLING = false;
  let CONVERT_BUSY = false, CONVERT_TASK_ID = "";
  let MODE = "pdf";
  let OVERLAYS = [], ACTIVE_OVERLAY = 0, MACHINE_PROFILE = null;
  let LIVE_JOB_ID = "", LIVE_PAGE = null, LIVE_TRACE = null, LIVE_TIMER = 0, LIVE_ON = false;
  let LIVE_FETCHING = false, LIVE_IMAGE = null, LIVE_IMAGE_URL = "";
  const SPEED_PRESETS = {
    fine:     {feed: 1500, rapid: 3000},
    standard: {feed: 3000, rapid: 6000},
    turbo:    {feed: 6000, rapid: 12000}
  };
  let BG_STATE = {
    has_background: false, enabled: false, bg_id: "", filename: "", stored_name: "",
    url: "", natural_width_px: 0, natural_height_px: 0, opacity: 0.55,
    offset_x_mm: 0, offset_y_mm: 0, scale: 1, scale_x: 1, scale_y: 1,
    fit_mode: "width"
  };
  let BG_HAS_BACKGROUND = false, BG_DRAG_MODE = false, BG_PICK_MODE = true;
  let BG_LOCK_ASPECT = false;
  let BG_ASPECT_WARNING = "", BG_PERSIST_TIMER = null, BG_SAVE_CHAIN = Promise.resolve();
  let BG_DRAG = null, BG_APPLY_RAF = 0;
  const BG_HANDLES = ['n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw'];
  let PAGE_ELEMENTS = [], ELEM_OVERRIDES = {}, ELEM_SELECTED_ID = "", ELEM_SELECTED_IDS = [];
  let ELEM_PICK_MODE = true, ELEM_BUSY = false, CURRENT_JOB_KIND = "pdf";
  let ELEM_LOAD_SEQ = 0, ELEM_DRAG = null, SCALE_REMAP_TIMER = 0;

  function api(path, options){
    return fetch(path, options).then(async (res) => {
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || ("HTTP " + res.status));
      return data;
    });
  }

  function setMsg(text, kind){
    const el = $('msg');
    el.className = "msg" + (kind ? " " + kind : "");
    el.textContent = text || "";
    if (!text) el.className = "msg";
  }

  function filteredFonts(){
    const q = $('fontSearch').value.trim().toLowerCase();
    return FONTS.filter((f) => !q || f.file.toLowerCase().includes(q) ||
      f.name.toLowerCase().includes(q));
  }

  function renderFontOptions(){
    const select = $('fontSelect');
    const current = select.value;
    const list = filteredFonts();
    select.innerHTML = "";
    list.forEach((f) => {
      const opt = document.createElement('option');
      opt.value = f.file;
      opt.textContent = "#" + f.rank + " · " + f.name + "  (" + f.glyph_count + " 字形, " +
        f.cjk_common_count + " 汉字)";
      select.appendChild(opt);
    });
    if (current && list.some((f) => f.file === current)) select.value = current;
    else if (list.length) select.value = (DEFAULT_FONT && list.some(f=>f.file===DEFAULT_FONT)) ? DEFAULT_FONT : list[0].file;
    updateFontInfo();
  }

  function updateFontInfo(){
    const f = FONTS.find((item) => item.file === $('fontSelect').value);
    if (!f){ $('fontInfo').textContent = "没有匹配的字库"; return; }
    $('fontInfo').textContent = "字形 " + f.glyph_count + " · 常用汉字 " + f.cjk_common_count +
      " · ASCII " + f.ascii_coverage + "/" + f.ascii_total + " · 符号 " +
      f.symbol_coverage + "/" + f.symbol_total + " · 推荐分 " + f.score.toFixed(3);
  }

  function escAttr(value){
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function originLabel(value){
    return String(value || "top_left").toUpperCase();
  }

  function originRefValue(){
    const el = $('originReference');
    return (el && el.value === "ink_bounds") ? "ink_bounds" : "page";
  }

  function contentScaleValue(){
    const el = $('contentScalePct');
    const pct = el ? parseFloat(el.value) : 100;
    if (!Number.isFinite(pct) || pct <= 0) return 1.0;
    return Math.round((pct / 100) * 10000) / 10000;
  }

  function setContentScalePct(pct, triggerRemap){
    if (!Number.isFinite(pct) || pct <= 0) return;
    const rounded = Math.round(pct * 100) / 100;
    if ($('contentScalePct') && document.activeElement !== $('contentScalePct')){
      $('contentScalePct').value = String(rounded);
    }
    if ($('contentScaleRange')){
      const max = Math.max(250, Math.ceil(rounded));
      $('contentScaleRange').max = String(max);
      $('contentScaleRange').value = String(Math.max(10, Math.min(max, Math.round(rounded))));
    }
    if (triggerRemap && CURRENT_JOB && selected.length){
      if (SCALE_REMAP_TIMER) clearTimeout(SCALE_REMAP_TIMER);
      SCALE_REMAP_TIMER = setTimeout(function(){
        SCALE_REMAP_TIMER = 0;
        remapCurrentJob();
      }, 180);
    }
  }

  function originRefTag(ref, corner){
    const c = originLabel(corner);
    return (String(ref || "page").toLowerCase() === "ink_bounds") ? ("INK:" + c) : c;
  }

  function axisStatus(){
    return "ORIGIN=" + originRefTag(originRefValue(), $('pageOrigin') ? $('pageOrigin').value : "top_left") +
      " | FLIP: X=" + ($('flipX').checked ? "ON" : "OFF") +
      " Y=" + ($('flipY').checked ? "ON" : "OFF") +
      " | SWAP=" + ($('swapXY').checked ? "ON" : "OFF");
  }

  function axesText(axes){
    if (!axes) return axisStatus();
    const ref = axes.origin_reference || originRefValue();
    const refCn = ref === "ink_bounds" ? "字边界" : "页面";
    return "原点 " + originRefTag(ref, axes.page_origin) + " (" + refCn + ")" +
      " · FLIP X=" + (axes.flip_x ? "ON" : "OFF") +
      " Y=" + (axes.flip_y ? "ON" : "OFF") +
      " · SWAP=" + (axes.swap_xy ? "ON" : "OFF");
  }

  function applyAxesToUI(axes){
    if (!axes) return;
    if (axes.flip_x !== undefined) $('flipX').checked = !!axes.flip_x;
    if (axes.flip_y !== undefined) $('flipY').checked = !!axes.flip_y;
    if (axes.swap_xy !== undefined) $('swapXY').checked = !!axes.swap_xy;
    if (axes.page_origin !== undefined && $('pageOrigin')) {
      $('pageOrigin').value = String(axes.page_origin);
    }
    if (axes.origin_reference !== undefined && $('originReference')) {
      $('originReference').value = String(axes.origin_reference) === "ink_bounds" ? "ink_bounds" : "page";
    }
    updateAxisHint();
  }

  function updateAxisHint(){
    const text = axesText({
      page_origin: $('pageOrigin') ? $('pageOrigin').value : "top_left",
      origin_reference: originRefValue(),
      flip_x: $('flipX').checked, flip_y: $('flipY').checked, swap_xy: $('swapXY').checked
    });
    const el = $('axisHint');
    if (el) el.textContent = "当前轴向：" + text +
      "（勾选/切换即实时生效；点动 / 巡边 / 校准卡 / PDF 与文字生成统一使用）";
    const left = $('axisHintLeft');
    if (left) left.innerHTML = "机器轴向：" + text +
      "（前往下方「机器设置」调整并点动测试）<span class='arrow'>↓</span>";
  }

  let AXES_SYNC_SEQ = 0;
  async function revertAxesFromServer(){
    try {
      const state = await devApi('/api/device/status');
      if (state && state.axes) applyAxesToUI(state.axes);
    } catch (err) {
      // Status polling will correct the hint on the next tick.
    }
  }

  let REMAP_BUSY = false;
  async function remapCurrentJob(seq){
    // Rebuild the current preview task's .gcode + all preview images from its
    // cached page polylines, so the tool-path image and the ORIGIN crosshair
    // jump to the newly selected paper corner immediately.
    if (!CURRENT_JOB || CONVERT_BUSY || REMAP_BUSY) return null;
    if (DEV_STATE && DEV_STATE.status === "RUNNING") return null;
    REMAP_BUSY = true;
    const live = $('axesLiveHint');
    try {
      if (live) live.textContent = "轴向已切换：正在按新原点重映射刀路与 G-code…";
      const payload = {
        job_id: CURRENT_JOB,
        page_origin: $('pageOrigin') ? $('pageOrigin').value : "top_left",
        origin_reference: originRefValue(),
        content_scale: contentScaleValue(),
        flip_x: $('flipX').checked,
        flip_y: $('flipY').checked,
        swap_xy: $('swapXY').checked,
        z_up: parseFloat($('zUp').value),
        z_down: parseFloat($('zDown').value),
        z_speed: parseFloat($('zSpeed').value),
        feed_rate: parseFloat($('feedRate').value),
        rapid_rate: parseFloat($('rapidRate').value),
        dwell_down_sec: parseFloat($('dwellDown').value)
      };
      const data = await api('/api/job/remap_axes', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload)
      });
      if (seq !== undefined && seq !== AXES_SYNC_SEQ) return data;
      if (data.job && data.job !== CURRENT_JOB) return data;
      const activePage = (selected[pageIndex] && selected[pageIndex].page) || null;
      selected = data.pages || [];
      if (!selected.length) return data;
      const found = selected.findIndex(function(p){ return p.page === activePage; });
      pageIndex = found >= 0 ? found : 0;
      LIVE_TRACE = null;
      if (LIVE_ON) renderLiveView();
      else renderPage();
      const text = "刀路已按新轴向即时重映射：" + (data.axis_status || axisStatus()) +
        " · G-code 与预览图已刷新";
      setMsg(text, "ok");
      devReply(text);
      if (live) live.textContent = text;
      return data;
    } catch (err) {
      if (seq === undefined || seq === AXES_SYNC_SEQ) {
        const reason = "轴向已切换，但刀路即时刷新失败：" + err.message;
        setMsg(reason, "err");
        devReply(reason);
        if (live) live.textContent = reason;
      }
      return null;
    } finally {
      REMAP_BUSY = false;
    }
  }

  async function syncAxes(){
    updateAxisHint();
    const seq = ++AXES_SYNC_SEQ;
    const payload = {
      flip_x: $('flipX').checked,
      flip_y: $('flipY').checked,
      swap_xy: $('swapXY').checked,
      page_origin: $('pageOrigin') ? $('pageOrigin').value : "top_left",
      origin_reference: originRefValue(),
      persist: false
    };
    const live = $('axesLiveHint');
    if (live) live.textContent = "轴向实时同步：正在应用…";
    try {
      const data = await devApi('/api/device/axes', payload);
      if (seq !== AXES_SYNC_SEQ) return data;
      MACHINE_PROFILE = data.machine || MACHINE_PROFILE;
      const text = axesText(data.axes);
      if (live) live.textContent = "轴向实时同步：" + text + " · 点动与后续生成立即生效";
      setMsg("轴向映射已更新：" + text + "，点动与后续生成立即生效", "ok");
      devReply("轴向映射已更新：" + text + "，点动与后续生成立即生效");
      await remapCurrentJob(seq);
      return data;
    } catch (err) {
      if (seq === AXES_SYNC_SEQ) {
        if (live) live.textContent = "轴向实时同步失败：" + err.message;
        setMsg("轴向映射更新失败：" + err.message, "err");
        devReply("轴向映射更新失败：" + err.message);
        await revertAxesFromServer();
      }
      return null;
    }
  }

  function setMode(mode){
    MODE = mode === "text" ? "text" : "pdf";
    document.querySelectorAll('.modetab').forEach(function(btn){
      btn.classList.toggle('active', btn.dataset.mode === MODE);
    });
    var fb = document.querySelector('.form-body');
    if (fb) fb.classList.toggle('text-mode', MODE === 'text');
    var srcBlock = $('pdfSourceBlock'), filtBlock = $('pdfFilterBlock'), txtMode = $('textMode');
    if (srcBlock) srcBlock.style.display = 'block';
    if (filtBlock) filtBlock.style.display = 'block';
    if (txtMode) txtMode.style.display = 'block';
    $('generate').textContent = MODE === 'text' ? '✍ 生成手写文字并预览' : '⚙ 生成并仿真预览';
    // 原样直打只适用于 PDF / DOCX 导入：文字模式下隐藏工具栏按钮。
    var tbDirect = $('tbDirectPrint');
    if (tbDirect){
      tbDirect.style.display = MODE === 'text' ? 'none' : '';
      tbDirect.disabled = CONVERT_BUSY || MODE === 'text';
    }
    const h3 = $('empty').querySelector('h3');
    const p = $('empty').querySelector('p');
    if (h3) h3.textContent = MODE === 'text' ? '等待手动文字排版' : '等待生成';
    if (p) p.innerHTML = MODE === 'text'
      ? '在左侧输入或粘贴任意文字，选择字库与排版参数后点击“生成手写文字并预览”。<br>每页同样产出 SVG / G-code / 纸面图 / 刀路图 / 动态回放。'
      : '上传 PDF / DOCX 或加载内置示例，选择字库与参数后点击“生成并仿真预览”。<br>每页会产出纸面成稿图、原 PDF 叠合图、刀路诊断图与可交互的书写回放。';
    updateTextStats();
  }

  function updateTextStats(){
    const value = $('editorText') ? $('editorText').value : "";
    const chars = Array.from(value).length;
    const lines = value.length ? value.split(/\r?\n/).length : 0;
    $('textStats').textContent = chars + " 字 · " + lines + " 行 · 自动按" +
      (parseFloat($('fontSize').value) || 5.5) + "mm 字号换行分页";
  }

  function renderOverlays(){
    const list = $('overlayList');
    if (!OVERLAYS.length){
      list.innerHTML = "<div class='hint'>暂无补字条目。可先点击【添加补字条目】，生成后在“原 PDF 叠合图”上点选坐标。</div>";
      return;
    }
    list.innerHTML = OVERLAYS.map(function(item, index){
      return "<div class='ovrow " + (index === ACTIVE_OVERLAY ? "active" : "") +
        "' data-row='" + index + "'>" +
        "<div class='ovhead'><span>补字 #" + (index + 1) + "</span><span>" +
        "<button class='ovpick' type='button' data-action='pick' data-index='" + index + "'>定位</button> " +
        "<button class='ovdel' type='button' data-action='del' data-index='" + index + "'>删除</button>" +
        "</span></div>" +
        "<div class='grid3'>" +
        "<div><label class='f'>页</label><input type='number' min='1' step='1' data-field='page' data-index='" + index + "' value='" + item.page + "'></div>" +
        "<div><label class='f'>X (mm)</label><input type='number' step='0.1' data-field='x_mm' data-index='" + index + "' value='" + Number(item.x_mm).toFixed(1) + "'></div>" +
        "<div><label class='f'>Y (mm)</label><input type='number' step='0.1' data-field='y_mm' data-index='" + index + "' value='" + Number(item.y_mm).toFixed(1) + "'></div>" +
        "</div>" +
        "<div class='grid2'>" +
        "<div><label class='f'>字号 (mm)</label><input type='number' min='1' step='0.1' data-field='font_size_mm' data-index='" + index + "' value='" + item.font_size_mm + "'></div>" +
        "<div><label class='f'>最大宽度 (mm)</label><input type='number' min='5' step='1' data-field='max_width_mm' data-index='" + index + "' value='" + item.max_width_mm + "'></div>" +
        "</div>" +
        "<input class='ovtext' type='text' data-field='text' data-index='" + index + "' value='" + escAttr(item.text) + "' placeholder='例如 J1=15°, J2=-30°'>" +
        "</div>";
    }).join("");
  }

  function addOverlay(partial){
    const page = selected.length ? selected[Math.min(pageIndex, selected.length - 1)].page : 1;
    const item = Object.assign({
      page: page, x_mm: 20, y_mm: 30, text: "",
      font_size_mm: 4.0, max_width_mm: 120
    }, partial || {});
    OVERLAYS.push(item);
    ACTIVE_OVERLAY = OVERLAYS.length - 1;
    renderOverlays();
  }

  async function loadMachineProfile(){
    try {
      const data = await api('/api/machine_profile');
      const p = data.profile || {};
      MACHINE_PROFILE = p;
      if (p.z_up !== undefined) $('zUp').value = p.z_up;
      if (p.z_down !== undefined) $('zDown').value = p.z_down;
      if (p.z_speed !== undefined) $('zSpeed').value = p.z_speed;
      if (p.feed_rate !== undefined) $('feedRate').value = p.feed_rate;
      if (p.rapid_rate !== undefined) $('rapidRate').value = p.rapid_rate;
      if (p.dwell_down_sec !== undefined) $('dwellDown').value = p.dwell_down_sec;
      // Seed the unlimited realtime speed panel from the persisted defaults.
      if (p.feed_rate !== undefined) $('spFeed').value = p.feed_rate;
      if (p.rapid_rate !== undefined) $('spRapid').value = p.rapid_rate;
      if (p.z_speed !== undefined) $('spZ').value = p.z_speed;
      if (p.rapid_rate !== undefined) $('spJog').value = p.rapid_rate;
      if (p.flip_x !== undefined) $('flipX').checked = !!p.flip_x;
      $('flipY').checked = !!p.flip_y;
      $('swapXY').checked = !!p.swap_xy;
      if (p.page_origin !== undefined && $('pageOrigin')) {
        $('pageOrigin').value = String(p.page_origin);
      }
      if (p.origin_reference !== undefined && $('originReference')) {
        $('originReference').value = String(p.origin_reference) === "ink_bounds" ? "ink_bounds" : "page";
      }
      if (p.content_scale !== undefined && Number(p.content_scale) > 0) {
        setContentScalePct(Number(p.content_scale) * 100, false);
      }
      updateAxisHint();
      $('axesLiveHint').textContent =
        "默认机身轴向：" + axesText(p) + " · 修改后立即实时同步，无需断开串口";
      $('profileHint').textContent = "已载入默认机器参数：" + (data.path || "machine_profile.yaml");
    } catch (err) {
      $('profileHint').textContent = "默认机器参数读取失败：" + err.message;
      updateAxisHint();
    }
  }

  async function saveProfile(){
    $('profileHint').textContent = "正在写入 machine_profile.yaml…";
    try {
      const data = await api('/api/machine_profile', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          z_up: parseFloat($('zUp').value),
          z_down: parseFloat($('zDown').value),
          z_speed: parseFloat($('zSpeed').value),
          feed_rate: parseFloat($('feedRate').value),
          rapid_rate: parseFloat($('rapidRate').value),
          dwell_down_sec: parseFloat($('dwellDown').value),
          flip_x: $('flipX').checked,
          flip_y: $('flipY').checked,
          swap_xy: $('swapXY').checked,
          page_origin: $('pageOrigin') ? $('pageOrigin').value : "top_left",
          origin_reference: originRefValue(),
          content_scale: contentScaleValue()
        })
      });
      MACHINE_PROFILE = data.profile || MACHINE_PROFILE;
      $('profileHint').textContent = (data.message || "已保存") + " · " + (data.path || "");
      if (data.axes) {
        applyAxesToUI(data.axes);
        $('axesLiveHint').textContent = "轴向实时同步：" + axesText(data.axes) +
          (data.live_synced ? " · 已同步到当前连接" : " · 当前作业运行中，停止后生效");
      }
      setMsg("机器参数已保存为默认值：" + axisStatus(), "ok");
    } catch (err) {
      $('profileHint').textContent = "保存失败：" + err.message;
    }
  }

  async function loadFonts(){
    try {
      const data = await api('/api/fonts');
      FONTS = data.fonts || [];
      DEFAULT_FONT = data.default || (FONTS[0] && FONTS[0].file) || "";
      $('fontInfo').textContent = "已载入 " + FONTS.length + " 个手写字库";
      renderFontOptions();
    } catch (err) {
      $('fontInfo').textContent = "字库清单加载失败：" + err.message;
    }
  }

  function setSample(flag){
    usingSample = flag;
    if (flag){
      uploadFile = null;
      $('pdfFile').value = "";
      $('fileLabel').textContent = "使用内置示例：demo_mixed_report.pdf（3 页）";
      $('useSample').classList.add('primary');
    } else {
      $('useSample').classList.remove('primary');
    }
  }

  // 源文档既支持 PDF，也支持 Word .docx（后端会先渲染成 A4 PDF）。
  const DOC_OK = /\.(pdf|docx)$/i;
  function pickDocument(file){
    if (!file) return false;
    const name = file.name || "";
    if (/\.doc$/i.test(name)){
      $('fileLabel').textContent = "暂不支持旧版 .doc：请在 Word/WPS 中另存为 .docx 或 .pdf 后重试";
      setMsg("已拒绝 .doc 文件：" + name + "，请另存为 .docx 或 .pdf", "err");
      return false;
    }
    if (!DOC_OK.test(name)){
      $('fileLabel').textContent = "仅支持 .pdf 或 .docx 文件：" + name;
      setMsg("已拒绝不支持的文件类型：" + name, "err");
      return false;
    }
    uploadFile = file;
    usingSample = false;
    const tag = /\.docx$/i.test(name) ? " · DOCX 将自动转为 PDF" : "";
    $('fileLabel').textContent = name + tag + "  (" + (file.size/1024).toFixed(0) + " KB)";
    $('useSample').classList.remove('primary');
    return true;
  }

  $('pdfFile').addEventListener('change', function(){
    if (this.files && this.files[0]) pickDocument(this.files[0]);
  });
  const drop = $('drop');
  ['dragenter','dragover'].forEach((name) => drop.addEventListener(name, (event) => {
    event.preventDefault(); drop.classList.add('over');
  }));
  ['dragleave','drop'].forEach((name) => drop.addEventListener(name, (event) => {
    event.preventDefault(); drop.classList.remove('over');
  }));
  drop.addEventListener('drop', (event) => {
    const file = event.dataTransfer.files && event.dataTransfer.files[0];
    if (file) pickDocument(file);
  });
  $('useSample').addEventListener('click', () => setSample(true));
  $('fontSearch').addEventListener('input', renderFontOptions);
  $('fontSelect').addEventListener('change', updateFontInfo);
  $('jitter').addEventListener('input', () => { $('jitterVal').textContent = $('jitter').value; });
  $('charSpacing').addEventListener('input', () => { $('charSpacingVal').textContent = $('charSpacing').value; });
  $('cjkMin').addEventListener('input', () => { $('cjkMinVal').textContent = $('cjkMin').value; });

  document.querySelectorAll('.modetab').forEach(function(btn){
    btn.addEventListener('click', function(){ setMode(btn.dataset.mode); });
  });
  $('editorText').addEventListener('input', updateTextStats);
  $('fontSize').addEventListener('input', updateTextStats);
  $('fillSampleText').addEventListener('click', function(){
    $('editorText').value =
      "工业机器人关节结构与示教操作实验\n\n" +
      "一、实验目的\n掌握六自由度工业机器人关节坐标系的定义，熟悉示教器 DEADMAN 使能开关、COORD 坐标系切换与 SHIFT 组合键的操作流程。\n\n" +
      "二、实测数据\nJ1 = 15°，J2 = -30°，J3 = 45°，J4 = 0°，J5 = -90°，J6 = 180°。\n\n" +
      "三、结论\nRobotics Lab 2024 · sample report · OK!";
    updateTextStats();
  });
  $('clearText').addEventListener('click', function(){
    $('editorText').value = ""; updateTextStats();
  });
  $('flipX').addEventListener('change', syncAxes);
  $('flipY').addEventListener('change', syncAxes);
  $('swapXY').addEventListener('change', syncAxes);
  $('pageOrigin').addEventListener('change', syncAxes);
  if ($('originReference')) $('originReference').addEventListener('change', syncAxes);
  $('axisHintLeft').addEventListener('click', function(ev){
    // 机器设置已收进上边栏的弹出层：优先就地展开，找不到再退回滚动定位。
    if (typeof window.setMachinePopover === 'function') {
      window.setMachinePopover(true);
      // 阻止冒泡到 document，否则弹层会被「点外面关闭」逻辑立刻收起。
      ev.stopPropagation();
      return;
    }
    const target = $('machineSettings') || $('devicePanel');
    if (target && target.scrollIntoView) {
      target.scrollIntoView({behavior: 'smooth', block: 'center'});
    }
  });
  $('axisHintLeft').addEventListener('keydown', function(event){
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      this.click();
    }
  });
  $('saveProfile').addEventListener('click', saveProfile);

  // Custom background controls: upload / visibility / drag vs point-pick.
  $('bgUploadBtn').addEventListener('click', function(){ $('bgFile').click(); });
  $('bgFile').addEventListener('change', function(){
    if (this.files && this.files[0]) uploadBackground(this.files[0]);
  });
  $('bgEnabled').addEventListener('change', function(){
    if (!BG_HAS_BACKGROUND){ this.checked = false; return; }
    BG_STATE.enabled = this.checked;
    if (!this.checked && BG_DRAG_MODE){
      BG_DRAG_MODE = false;
      BG_PICK_MODE = true;
    }
    updateBgUI();
    scheduleBgApply();
    scheduleBgPersist(160);
  });
  $('bgClear').addEventListener('click', clearBackground);
  $('bgDragMode').addEventListener('click', function(){
    setBgInteractMode(BG_DRAG_MODE ? 'pick' : 'drag');
  });
  $('bgPickMode').addEventListener('click', function(){ setBgInteractMode('pick'); });
  $('bgFitWidth').addEventListener('click', bgFitWidth);
  $('bgCover').addEventListener('click', bgCover);
  $('bgStretchFill').addEventListener('click', bgStretchFill);
  $('bgReset').addEventListener('click', bgResetPosition);
  $('bgLockAspect').addEventListener('change', function(){
    BG_LOCK_ASPECT = !!this.checked;
    updateBgUI();
  });
  bindBgNumberInput('bgOffsetX', function(value){
    BG_STATE.offset_x_mm = value; return true;
  }, true);
  bindBgNumberInput('bgOffsetY', function(value){
    BG_STATE.offset_y_mm = value; return true;
  }, true);
  bindBgNumberInput('bgScaleXPct', function(value){
    return setBgAxisScale('x', value);
  }, true);
  bindBgNumberInput('bgScaleYPct', function(value){
    return setBgAxisScale('y', value);
  }, true);
  bindBgPercentSlider('bgScaleXRange', 'x');
  bindBgPercentSlider('bgScaleYRange', 'y');
  bindBgNumberInput('bgScalePct', function(value){
    if (!(value > 0)) return false;
    const uniform = value / 100;
    BG_STATE.scale = uniform;
    BG_STATE.scale_x = uniform;
    BG_STATE.scale_y = uniform;
    return true;
  }, true);
  bindBgNumberInput('bgOpacityPct', function(value){
    if (value < 0 || value > 100) return false;
    BG_STATE.opacity = value / 100;
    scheduleBgApply();
    return true;
  }, false);
  window.addEventListener('resize', function(){
    if (viewName === 'live') drawLiveTrace();
    else if (selected.length) fitPaperStage();
  });

  $('overlayAdd').addEventListener('click', function(){ addOverlay(); });
  $('overlayClear').addEventListener('click', function(){
    OVERLAYS = []; ACTIVE_OVERLAY = 0; renderOverlays();
  });
  $('overlayList').addEventListener('click', function(event){
    const action = event.target.dataset.action;
    const index = parseInt(event.target.dataset.index, 10);
    if (action === 'del' && !isNaN(index)){
      OVERLAYS.splice(index, 1);
      ACTIVE_OVERLAY = Math.max(0, Math.min(ACTIVE_OVERLAY, OVERLAYS.length - 1));
      renderOverlays();
    } else if (action === 'pick' && !isNaN(index)){
      ACTIVE_OVERLAY = index;
      renderOverlays();
      if (viewName !== 'overlay'){
        viewName = 'overlay'; renderView();
      }
      setMsg("已选中补字 #" + (index + 1) + "：点击原 PDF 叠合图上的位置即可填入坐标。", "ok");
    }
  });
  $('overlayList').addEventListener('input', function(event){
    const field = event.target.dataset.field;
    const index = parseInt(event.target.dataset.index, 10);
    if (!field || isNaN(index) || !OVERLAYS[index]) return;
    if (field === 'text'){
      OVERLAYS[index].text = event.target.value;
    } else {
      const value = parseFloat(event.target.value);
      if (!isNaN(value)) OVERLAYS[index][field] = value;
    }
  });

  function formData(opts){
    const fd = new FormData();
    if (!usingSample && uploadFile) fd.append('pdf', uploadFile);
    fd.append('sample', usingSample ? 'true' : 'false');
    fd.append('font', $('fontSelect').value || '');
    fd.append('pages', $('pages').value || '');
    fd.append('remove_dashed', $('removeDashed').checked ? 'true' : 'false');
    fd.append('remove_light', $('removeLight').checked ? 'true' : 'false');
    fd.append('remove_footer', $('removeFooter').checked ? 'true' : 'false');
    fd.append('remove_placeholders', $('removePlaceholders').checked ? 'true' : 'false');
    fd.append('jitter', $('jitter').value);
    fd.append('char_spacing', $('charSpacing').value);
    fd.append('cjk_min_advance', $('cjkMin').value);
    fd.append('z_up', $('zUp').value);
    fd.append('z_down', $('zDown').value);
    fd.append('z_speed', $('zSpeed').value);
    fd.append('feed_rate', $('feedRate').value);
    fd.append('rapid_rate', $('rapidRate').value);
    fd.append('dwell_down_sec', $('dwellDown').value);
    fd.append('flip_x', $('flipX').checked ? 'true' : 'false');
    fd.append('flip_y', $('flipY').checked ? 'true' : 'false');
    fd.append('swap_xy', $('swapXY').checked ? 'true' : 'false');
    fd.append('page_origin', $('pageOrigin') ? $('pageOrigin').value : 'top_left');
    fd.append('origin_reference', originRefValue());
    fd.append('content_scale', String(contentScaleValue()));
    fd.append('manual_overlays', JSON.stringify(OVERLAYS));
    fd.append('lazy_pages', 'true');
    fd.append('direct_print', (opts && opts.directPrint) ? 'true' : 'false');
    return fd;
  }

  function textFormData(){
    const fd = new FormData();
    const size = ($('paperSize').value || '210x297').split('x');
    fd.append('text', $('editorText').value || '');
    fd.append('font', $('fontSelect').value || '');
    fd.append('font_size_mm', $('fontSize').value);
    fd.append('line_spacing', $('lineSpacing').value);
    fd.append('char_spacing', $('charSpacing').value);
    fd.append('cjk_min_advance', $('cjkMin').value);
    fd.append('align', $('align').value);
    fd.append('margin_left_mm', $('marginLeft').value);
    fd.append('margin_right_mm', $('marginRight').value);
    fd.append('margin_top_mm', $('marginTop').value);
    fd.append('margin_bottom_mm', $('marginBottom').value);
    fd.append('jitter', $('jitter').value);
    fd.append('paper_width_mm', size[0] || '210');
    fd.append('paper_height_mm', size[1] || '297');
    fd.append('draw_ruled_lines', $('drawRuledLines').checked ? 'true' : 'false');
    fd.append('z_up', $('zUp').value);
    fd.append('z_down', $('zDown').value);
    fd.append('z_speed', $('zSpeed').value);
    fd.append('feed_rate', $('feedRate').value);
    fd.append('rapid_rate', $('rapidRate').value);
    fd.append('dwell_down_sec', $('dwellDown').value);
    fd.append('flip_x', $('flipX').checked ? 'true' : 'false');
    fd.append('flip_y', $('flipY').checked ? 'true' : 'false');
    fd.append('swap_xy', $('swapXY').checked ? 'true' : 'false');
    fd.append('page_origin', $('pageOrigin') ? $('pageOrigin').value : 'top_left');
    fd.append('origin_reference', originRefValue());
    fd.append('content_scale', String(contentScaleValue()));
    return fd;
  }

  function showLoading(flag){
    $('loading').style.display = flag ? 'flex' : 'none';
    $('generate').disabled = flag;
    $('calibrate').disabled = flag;
  }

  function setConvertProgressVisible(visible){
    $('cpLeft').classList.toggle('on', !!visible);
    $('cpMain').classList.toggle('on', !!visible);
  }

  function setConvertProgressError(isError){
    $('cpLeft').classList.toggle('err', !!isError);
    $('cpMain').classList.toggle('err', !!isError);
  }

  function resetConvertProgress(){
    setConvertProgressError(false);
    ['cpLeft','cpMain'].forEach(function(prefix){
      $(prefix + 'Fill').style.width = '0%';
      $(prefix + 'Pct').textContent = '0.0%';
      $(prefix + 'Stage').textContent = '正在创建后台转换任务…';
      $(prefix + 'Page').textContent = '—';
      $(prefix + 'Time').textContent = '已用 0.0s';
    });
  }

  function renderConvertProgress(data){
    const pct = Math.max(0, Math.min(100, Number(data.percent || 0)));
    const total = Number(data.total_pages || 0);
    const current = Number(data.current_page || 0);
    const pageText = total > 0
      ? ('第 ' + Math.max(1, current) + '/' + total + ' 页')
      : '准备中';
    const stageText = data.message || ('阶段：' + (data.stage || '处理中'));
    const timeText = '已用 ' + Number(data.elapsed_sec || 0).toFixed(1) + 's';
    ['cpLeft','cpMain'].forEach(function(prefix){
      $(prefix + 'Fill').style.width = pct.toFixed(2) + '%';
      $(prefix + 'Pct').textContent = pct.toFixed(1) + '%';
      $(prefix + 'Stage').textContent = stageText;
      $(prefix + 'Page').textContent = pageText;
      $(prefix + 'Time').textContent = timeText;
    });
  }

  function showConvertBusy(flag){
    $('generate').disabled = flag;
    $('calibrate').disabled = flag;
    $('generate').textContent = flag
      ? '⏳ 正在转换…'
      : (MODE === 'text' ? '✍ 生成手写文字并预览' : '⚙ 生成并仿真预览');
    const tbDirectBusy = $('tbDirectPrint');
    if (tbDirectBusy) tbDirectBusy.disabled = !!flag || MODE === 'text';
    if (flag) $('loading').style.display = 'none';
  }

  function sleep(ms){
    return new Promise(function(resolve){ setTimeout(resolve, ms); });
  }

  let LAZY_POLL_TIMER = null;
  let LAZY_ENSURING_PAGE = null;

  function stopLazyPagesPoll(){
    if (LAZY_POLL_TIMER){
      clearInterval(LAZY_POLL_TIMER);
      LAZY_POLL_TIMER = null;
    }
  }

  function refreshPageTabsOnly(){
    const tabs = $('pageTabs');
    if (!tabs || !selected.length) return;
    tabs.innerHTML = selected.map((p, i) => {
      const pending = (p && p.ready === false);
      const label = "第 " + p.page + " 页" + (pending ? " · 解析中…" : "");
      return "<button class='tab " + (i===pageIndex?"active":"") +
        (pending ? " pending" : "") + "' data-page='" + i + "'>" + label + "</button>";
    }).join("");
    tabs.querySelectorAll('.tab').forEach((btn) => btn.addEventListener('click', () => {
      const targetIdx = parseInt(btn.dataset.page, 10);
      if (isNaN(targetIdx) || !selected[targetIdx]) return;
      pageIndex = targetIdx;
      LIVE_JOB_ID = ""; LIVE_PAGE = null; LIVE_TRACE = null;
      if (selected[targetIdx].ready === false){
        ensurePageReady(targetIdx);
      } else {
        renderPage();
      }
    }));
  }

  async function ensurePageReady(targetIdx){
    const target = selected[targetIdx];
    if (!target || !CURRENT_JOB) return;
    if (target.ready !== false){
      renderPage();
      return;
    }
    const pageNum = target.page;
    LAZY_ENSURING_PAGE = pageNum;
    refreshPageTabsOnly();
    setMsg("⏳ 正在优先解析第 " + pageNum + " 页…", "ok");
    try {
      const resp = await api(
        '/api/job/' + encodeURIComponent(CURRENT_JOB) + '/ensure_page/' + encodeURIComponent(pageNum),
        {method: 'POST'}
      );
      if (resp && resp.page && selected[targetIdx] && selected[targetIdx].page === pageNum){
        selected[targetIdx] = Object.assign({ready: true, status: 'ready'}, resp.page);
      }
      if (LAZY_ENSURING_PAGE === pageNum){
        LAZY_ENSURING_PAGE = null;
      }
      const pendingCount = Array.isArray(resp && resp.pending_pages) ? resp.pending_pages.length : 0;
      if (pendingCount === 0){
        stopLazyPagesPoll();
        setMsg("全部 " + selected.length + " 页解析完成。", "ok");
      } else {
        setMsg("第 " + pageNum + " 页已就绪（其余 " + pendingCount + " 页后台预解析中）。", "ok");
      }
      if (pageIndex === targetIdx){
        renderPage();
      } else {
        refreshPageTabsOnly();
      }
    } catch (err){
      if (LAZY_ENSURING_PAGE === pageNum) LAZY_ENSURING_PAGE = null;
      setMsg("第 " + pageNum + " 页解析失败：" + ((err && err.message) ? err.message : String(err)), "err");
      refreshPageTabsOnly();
    }
  }

  function startLazyPagesPoll(jobId){
    stopLazyPagesPoll();
    if (!jobId) return;
    LAZY_POLL_TIMER = setInterval(async function(){
      if (!CURRENT_JOB || CURRENT_JOB !== jobId){
        stopLazyPagesPoll();
        return;
      }
      const hasPending = selected.some((p) => p && p.ready === false);
      if (!hasPending){
        stopLazyPagesPoll();
        return;
      }
      try {
        const data = await api('/api/job/' + encodeURIComponent(jobId) + '/pages_status');
        if (!data || !data.ok || CURRENT_JOB !== jobId) return;
        const map = data.pages || {};
        let changed = false;
        for (let i = 0; i < selected.length; i++){
          const cur = selected[i];
          if (!cur) continue;
          const fresh = map[String(cur.page)];
          if (fresh && fresh.ready !== false && cur.ready === false){
            selected[i] = Object.assign({ready: true, status: 'ready'}, fresh);
            changed = true;
          }
        }
        const pendingCount = Array.isArray(data.pending_pages) ? data.pending_pages.length : 0;
        if (changed){
          if (selected[pageIndex] && selected[pageIndex].ready !== false && LAZY_ENSURING_PAGE === selected[pageIndex].page){
            LAZY_ENSURING_PAGE = null;
            renderPage();
          } else {
            refreshPageTabsOnly();
          }
        }
        if (pendingCount === 0){
          stopLazyPagesPoll();
          setMsg("全部 " + selected.length + " 页解析完成。", "ok");
        }
      } catch (_err){
        // Ignore transient poll errors while background prefetch runs.
      }
    }, 1500);
  }

  async function pollConvertStatus(taskId){
    while (CONVERT_BUSY && CONVERT_TASK_ID === taskId){
      const data = await api('/api/convert_status/' + encodeURIComponent(taskId));
      renderConvertProgress(data);
      if (data.status === 'done'){
        stopLazyPagesPoll();
        const result = data.result || {};
        selected = result.pages || [];
        CURRENT_JOB = result.job || CURRENT_JOB;
        CURRENT_JOB_KIND = result.kind || (MODE === 'text' ? 'text' : 'pdf');
        PAGE_ELEMENTS = [];
        ELEM_OVERRIDES = {};
        ELEM_SELECTED_ID = "";
        ELEM_SELECTED_IDS = [];
        if (CURRENT_JOB_KIND === 'pdf'){
          ELEM_PICK_MODE = true;
          BG_DRAG_MODE = false;
          BG_PICK_MODE = false;
        }
        if (!selected.length) throw new Error("没有生成任何页面");
        pageIndex = 0;
        viewName = "paper";
        $('empty').style.display = 'none';
        $('content').style.display = 'block';
        const pendingPages = Array.isArray(result.pending_pages) ? result.pending_pages : [];
        const dpNote = result.direct_print
          ? "原样直打（不换字体）就绪：未替换手写字体，"
          : "";
        if (result.lazy_pages && pendingPages.length > 0){
          setMsg(dpNote + "第 " + selected[0].page + " 页已就绪（共 " + selected.length +
            " 页，其余 " + pendingPages.length + " 页后台预解析中，点击任意页可优先解析） · " +
            (result.direct_print ? "字形「" + (result.font || '原样直打（不换字体）') + "」"
              : "字库「" + (result.font || '') + "」"), "ok");
          startLazyPagesPoll(CURRENT_JOB);
        } else {
          setMsg(dpNote + "生成完成：" + selected.length + " 页" +
            (result.direct_print ? "（保留文档原始字形）" : "，字库「" + (result.font || '') + "」") +
            " · " + (result.axis_status || axisStatus()), "ok");
        }
        renderPage();
        return;
      }
      if (data.status === 'error'){
        throw new Error(data.error || data.message || "转换失败");
      }
      await sleep(250);
    }
  }

  async function runConvert(url, body, pendingMessage){
    if (CONVERT_BUSY) return;
    setMsg('');
    CONVERT_BUSY = true;
    CONVERT_TASK_ID = "";
    showConvertBusy(true);
    setConvertProgressVisible(true);
    resetConvertProgress();
    try {
      const data = await api(url, {method:'POST', body:body});
      CONVERT_TASK_ID = data.task_id;
      CURRENT_JOB = data.job_id || "";
      renderConvertProgress({percent:0, current_page:0, total_pages:0,
        message: pendingMessage || "任务已排队，等待后台处理…", elapsed_sec:0});
      await pollConvertStatus(CONVERT_TASK_ID);
    } catch (err) {
      const reason = (err && err.message) ? err.message : String(err);
      setConvertProgressError(true);
      ['cpLeft','cpMain'].forEach(function(prefix){
        $(prefix + 'Stage').textContent = '转换失败：' + reason;
      });
      setMsg("生成失败：" + reason, "err");
      $('empty').style.display = selected.length ? 'none' : 'flex';
      $('content').style.display = selected.length ? 'block' : 'none';
    } finally {
      CONVERT_BUSY = false;
      CONVERT_TASK_ID = "";
      showConvertBusy(false);
      $('loading').style.display = 'none';
    }
  }

  async function generate(opts){
    if (MODE === 'text'){
      if (opts && opts.directPrint){
        setMsg("“原样直打（不换字体）”只作用于 PDF / DOCX 导入：请先切回“PDF / DOCX 导入”模式。", "err");
        return;
      }
      if (!($('editorText').value || '').trim()){
        setMsg("请先在“手动输入文字”模式中输入要手写的内容。", "err");
        return;
      }
      return runConvert('/api/text_convert_async', textFormData(),
        "手写文字排版任务已排队…");
    }
    return runConvert('/api/convert_async', formData(opts),
      (opts && opts.directPrint)
        ? "原样直打任务已排队（保留文档原始字形，不替换手写字体）…"
        : "PDF 转换任务已排队…");
  }

  function fmtTime(sec){
    sec = Math.max(0, sec||0);
    const m = Math.floor(sec/60), s = sec - m*60;
    return m + "m" + (s<10?"0":"") + s.toFixed(1) + "s";
  }

  // -----------------------------------------------------------------
  // M6: custom background upload / draggable overlay / zoom
  // -----------------------------------------------------------------
  function bgNumber(value, fallback){
    const number = Number(value);
    return Number.isFinite(number) ? number : fallback;
  }

  function bgPositive(value, fallback){
    const number = Number(value);
    if (!Number.isFinite(number) || number <= 0) return fallback;
    return number;
  }

  function normalizeBgState(raw){
    const data = raw || {};
    const width = Math.max(0, bgNumber(data.natural_width_px, 0));
    const height = Math.max(0, bgNumber(data.natural_height_px, 0));
    const scale = bgPositive(data.scale, 1);
    const scaleX = data.scale_x === undefined || data.scale_x === null
      ? scale : bgPositive(data.scale_x, scale);
    const scaleY = data.scale_y === undefined || data.scale_y === null
      ? scale : bgPositive(data.scale_y, scale);
    const opacity = bgNumber(data.opacity, 0.55);
    const fitMode = ["contain","width","cover","stretch","custom"].includes(data.fit_mode)
      ? data.fit_mode : "width";
    return {
      has_background: !!(data.has_background && data.stored_name),
      enabled: !!data.enabled,
      bg_id: data.bg_id || "",
      filename: data.filename || "",
      stored_name: data.stored_name || "",
      url: data.url || "",
      natural_width_px: Math.round(width),
      natural_height_px: Math.round(height),
      opacity: Math.max(0, Math.min(1, opacity)),
      offset_x_mm: bgNumber(data.offset_x_mm, 0),
      offset_y_mm: bgNumber(data.offset_y_mm, 0),
      scale: scale,
      scale_x: scaleX,
      scale_y: scaleY,
      fit_mode: fitMode
    };
  }

  function currentPaper(){
    if (selected.length && selected[pageIndex]){
      const page = selected[pageIndex];
      const width = bgNumber(page.width_mm, 0);
      const height = bgNumber(page.height_mm, 0);
      if (width > 0 && height > 0) return {width_mm: width, height_mm: height};
    }
    if (MODE === 'text'){
      const size = ($('paperSize').value || '210x297').split('x');
      return {width_mm: bgNumber(size[0], 210), height_mm: bgNumber(size[1], 297)};
    }
    return {width_mm: 210, height_mm: 297};
  }

  function bgAspectMismatch(){
    if (!BG_HAS_BACKGROUND || !BG_STATE.natural_width_px || !BG_STATE.natural_height_px) return false;
    const paper = currentPaper();
    const imageAspect = BG_STATE.natural_width_px / BG_STATE.natural_height_px;
    const paperAspect = paper.width_mm / paper.height_mm;
    return Math.abs(imageAspect - paperAspect) / paperAspect > 0.08;
  }

  function setBgInput(id, value){
    const el = $(id);
    if (el && document.activeElement !== el) el.value = value;
  }

  function bgPercent(value){
    return Math.round(value * 10000) / 100;
  }

  function updateBgRange(id, pct){
    const range = $(id);
    if (!range) return;
    const max = Math.max(500, Math.ceil(pct));
    range.max = String(max);
    range.min = "1";
    range.value = String(Math.max(1, Math.min(max, Math.round(pct))));
  }

  function updateBgUI(){
    const has = BG_HAS_BACKGROUND;
    const shown = has && !!BG_STATE.enabled;
    const scaleXPct = has ? bgPercent(bgPositive(BG_STATE.scale_x, 1)) : 100;
    const scaleYPct = has ? bgPercent(bgPositive(BG_STATE.scale_y, 1)) : 100;
    const uniformPct = has ? bgPercent(bgPositive(BG_STATE.scale_x, 1)) : 100;
    const opacityPct = has ? Math.round(BG_STATE.opacity * 100) : 55;
    $('bgSummary').textContent = has
      ? (BG_STATE.filename + " · " + BG_STATE.natural_width_px + "×" +
         BG_STATE.natural_height_px + " px · X " + scaleXPct.toFixed(2) + "% / Y " +
         scaleYPct.toFixed(2) + "% · " + (shown ? "显示中" : "已隐藏"))
      : "未导入背景";
    $('bgEnabled').checked = shown;
    $('bgEnabled').disabled = !has;
    $('bgClear').disabled = !has;
    $('bgDragMode').disabled = !has;
    $('bgDragMode').classList.toggle('active', has && BG_DRAG_MODE);
    $('bgDragMode').setAttribute('aria-pressed', (has && BG_DRAG_MODE) ? 'true' : 'false');
    $('bgPickMode').classList.toggle('active', BG_PICK_MODE);
    $('bgPickMode').setAttribute('aria-pressed', BG_PICK_MODE ? 'true' : 'false');
    ['bgOffsetX','bgOffsetY','bgScalePct','bgOpacityPct',
     'bgScaleXPct','bgScaleYPct','bgScaleXRange','bgScaleYRange',
     'bgFitWidth','bgCover','bgStretchFill','bgReset'].forEach(function(id){ $(id).disabled = !has; });
    $('bgLockAspect').disabled = !has;
    $('bgLockAspect').checked = BG_LOCK_ASPECT;
    setBgInput('bgOffsetX', (Math.round(BG_STATE.offset_x_mm * 100) / 100).toFixed(2));
    setBgInput('bgOffsetY', (Math.round(BG_STATE.offset_y_mm * 100) / 100).toFixed(2));
    setBgInput('bgScaleXPct', String(scaleXPct));
    setBgInput('bgScaleYPct', String(scaleYPct));
    setBgInput('bgScalePct', String(uniformPct));
    setBgInput('bgOpacityPct', String(opacityPct));
    updateBgRange('bgScaleXRange', scaleXPct);
    updateBgRange('bgScaleYRange', scaleYPct);
    $('bgScaleXLive').textContent = scaleXPct.toFixed(2) + "%";
    $('bgScaleYLive').textContent = scaleYPct.toFixed(2) + "%";
    let tip = "导入作业本纸、实验报告空白表单的图片或 PDF 第 1 页，作为屏幕套打参考；背景不会进入 .gcode 落笔路径。";
    let warn = false;
    if (!has){
      tip = "尚未导入背景。支持 PNG / JPG / JPEG / WEBP / BMP，以及自动渲染第 1 页的 PDF。";
    } else if (BG_ASPECT_WARNING){
      tip = BG_ASPECT_WARNING;
      warn = BG_ASPECT_WARNING.indexOf("失败") !== -1;
    } else {
      tip = "背景已就绪：可独立调节 X / Y 拉伸；开启「拖动背景模式」后拖动 8 个手柄即可沿单轴或双轴自由拉伸，拖动选框内部平移，纸框外自动裁切。";
    }
    const tipEl = $('bgTip');
    tipEl.textContent = tip;
    tipEl.className = "bghint" + (warn ? " warn" : "");
    scheduleBgApply();
  }

  function fitPaperStage(){
    const box = $('viewbox');
    if (!box || !selected.length) return;
    const stage = box.querySelector('.paper-stage');
    if (!stage) return;
    const page = currentPaper();
    const availableWidth = Math.max(180, (box.clientWidth || 820) - 32);
    const availableHeight = Math.max(200, (box.clientHeight || 520) - 24);
    const factor = Math.min(availableWidth / page.width_mm, availableHeight / page.height_mm);
    stage.style.width = Math.max(1, Math.round(page.width_mm * factor)) + "px";
    stage.style.height = Math.max(1, Math.round(page.height_mm * factor)) + "px";
    applyBackgroundToStage();
  }

  function bgStageMetrics(){
    const stage = $('paperStage');
    if (!stage) return null;
    if (!BG_HAS_BACKGROUND || !BG_STATE.natural_width_px || !BG_STATE.natural_height_px) return null;
    const rect = stage.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    const page = currentPaper();
    const baseW = rect.width;
    // Baseline height = aspect-preserving height at paper width.  scale_y=1
    // therefore shows the image undistorted; the "stretch fill" button
    // changes scale_y so the image exactly meets the paper height.
    const baseH = rect.width * BG_STATE.natural_height_px / BG_STATE.natural_width_px;
    const ppm = rect.width / page.width_mm;
    return {stage: stage, rect: rect, page: page, baseW: baseW, baseH: baseH, ppm: ppm};
  }

  function bgDrawGeometry(m, scaleX, scaleY, offsetX, offsetY){
    const width = m.baseW * bgPositive(scaleX, 1);
    const height = m.baseH * bgPositive(scaleY, 1);
    const centerX = m.rect.width / 2 + bgNumber(offsetX, 0) * m.ppm;
    const centerY = m.rect.height / 2 + bgNumber(offsetY, 0) * m.ppm;
    return {
      left: centerX - width / 2, top: centerY - height / 2,
      width: width, height: height, centerX: centerX, centerY: centerY
    };
  }

  function applyBackgroundToStage(){
    const stage = $('paperStage');
    if (!stage) return;
    const bg = stage.querySelector('.bg-layer');
    const box = stage.querySelector('.bg-box');
    const shown = BG_HAS_BACKGROUND && !!BG_STATE.enabled;
    stage.classList.toggle('bg-composite', shown);
    stage.classList.toggle('drag-ready', shown && BG_DRAG_MODE);
    stage.classList.toggle('bg-drag', shown && BG_DRAG_MODE);
    stage.classList.toggle('pick-ready',
      !BG_DRAG_MODE && BG_PICK_MODE && viewName === 'overlay' && MODE === 'pdf');
    if (bg) bg.style.display = shown ? 'block' : 'none';
    if (!shown){
      if (box) box.style.display = 'none';
      return;
    }
    const m = bgStageMetrics();
    if (!m || !bg){
      if (box) box.style.display = 'none';
      return;
    }
    const g = bgDrawGeometry(m, BG_STATE.scale_x, BG_STATE.scale_y,
      BG_STATE.offset_x_mm, BG_STATE.offset_y_mm);
    const translateX = g.centerX - m.rect.width / 2;
    const translateY = g.centerY - m.rect.height / 2;
    bg.style.width = g.width.toFixed(3) + "px";
    bg.style.height = g.height.toFixed(3) + "px";
    bg.style.opacity = String(BG_STATE.opacity);
    bg.style.transform = "translate(calc(-50% + " + translateX.toFixed(3) +
      "px), calc(-50% + " + translateY.toFixed(3) + "px))";
    if (box){
      box.style.width = g.width.toFixed(3) + "px";
      box.style.height = g.height.toFixed(3) + "px";
      box.style.transform = "translate(calc(-50% + " + translateX.toFixed(3) +
        "px), calc(-50% + " + translateY.toFixed(3) + "px))";
      box.style.display = "";
    }
  }

  function scheduleBgApply(){
    if (BG_APPLY_RAF) return;
    BG_APPLY_RAF = requestAnimationFrame(function(){
      BG_APPLY_RAF = 0;
      applyBackgroundToStage();
    });
  }

  function bgTransformPayload(){
    const scaleX = Math.max(0.0001, bgPositive(BG_STATE.scale_x, 1));
    const scaleY = Math.max(0.0001, bgPositive(BG_STATE.scale_y, 1));
    return {
      enabled: !!BG_STATE.enabled,
      opacity: Math.max(0, Math.min(1, bgNumber(BG_STATE.opacity, 0.55))),
      offset_x_mm: bgNumber(BG_STATE.offset_x_mm, 0),
      offset_y_mm: bgNumber(BG_STATE.offset_y_mm, 0),
      // ``scale`` stays as the legacy compatibility mirror of ``scale_x``.
      scale: scaleX,
      scale_x: scaleX,
      scale_y: scaleY,
      fit_mode: BG_STATE.fit_mode
    };
  }

  function scheduleBgPersist(delay){
    if (!BG_HAS_BACKGROUND) return;
    if (BG_PERSIST_TIMER) clearTimeout(BG_PERSIST_TIMER);
    BG_PERSIST_TIMER = setTimeout(function(){
      BG_PERSIST_TIMER = null;
      const payload = bgTransformPayload();
      const signature = JSON.stringify(payload);
      BG_SAVE_CHAIN = BG_SAVE_CHAIN.then(async function(){
        try {
          const data = await api('/api/background/transform', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload)
          });
          if (JSON.stringify(bgTransformPayload()) === signature){
            BG_STATE = normalizeBgState(Object.assign({}, data, {has_background: true}));
            BG_HAS_BACKGROUND = !!BG_STATE.has_background;
            updateBgUI();
          }
        } catch (err) {
          BG_ASPECT_WARNING = "背景位置保存失败：" + err.message;
          updateBgUI();
        }
      }).catch(function(){});
    }, Math.max(0, Number(delay) || 0));
  }

  function zoomBackgroundAt(clientX, clientY, factor, stage, rect){
    if (!stage || !rect || !rect.width || !(factor > 0)) return;
    const m = bgStageMetrics();
    if (!m) return;
    const sx = bgPositive(BG_STATE.scale_x, 1);
    const sy = bgPositive(BG_STATE.scale_y, 1);
    const g = bgDrawGeometry(m, sx, sy, BG_STATE.offset_x_mm, BG_STATE.offset_y_mm);
    if (!(g.width > 0) || !(g.height > 0)) return;
    const newSx = sx * factor;
    const newSy = sy * factor;
    if (!(Number.isFinite(newSx) && newSx > 0 &&
          Number.isFinite(newSy) && newSy > 0)) return;
    const u = (clientX - rect.left - g.left) / g.width;
    const v = (clientY - rect.top - g.top) / g.height;
    const newWidth = m.baseW * newSx;
    const newHeight = m.baseH * newSy;
    const newLeft = (clientX - rect.left) - u * newWidth;
    const newTop = (clientY - rect.top) - v * newHeight;
    BG_STATE.scale_x = Math.round(newSx * 1000000) / 1000000;
    BG_STATE.scale_y = Math.round(newSy * 1000000) / 1000000;
    BG_STATE.scale = BG_STATE.scale_x;
    BG_STATE.offset_x_mm = Math.round(((newLeft + newWidth / 2) -
      rect.width / 2) / m.ppm * 1000) / 1000;
    BG_STATE.offset_y_mm = Math.round(((newTop + newHeight / 2) -
      rect.height / 2) / m.ppm * 1000) / 1000;
    BG_STATE.fit_mode = 'custom';
    updateBgUI();
    scheduleBgApply();
  }

  function bgHandleFromEvent(event){
    const target = event.target;
    if (target && target.closest){
      const handle = target.closest('[data-handle]');
      if (handle) return handle.dataset.handle || '';
    }
    return '';
  }

  function bgPointerDown(event){
    if (!BG_DRAG_MODE || !BG_HAS_BACKGROUND || !BG_STATE.enabled) return;
    if (event.button !== undefined && event.button !== 0) return;
    const stage = event.currentTarget;
    const m = bgStageMetrics();
    if (!m) return;
    const sx = bgPositive(BG_STATE.scale_x, 1);
    const sy = bgPositive(BG_STATE.scale_y, 1);
    const g = bgDrawGeometry(m, sx, sy, BG_STATE.offset_x_mm, BG_STATE.offset_y_mm);
    BG_DRAG = {
      stage: stage, pointerId: event.pointerId,
      startX: event.clientX, startY: event.clientY,
      baseOffsetX: bgNumber(BG_STATE.offset_x_mm, 0),
      baseOffsetY: bgNumber(BG_STATE.offset_y_mm, 0),
      baseScaleX: sx, baseScaleY: sy,
      baseLeft: g.left, baseTop: g.top,
      baseWidth: g.width, baseHeight: g.height,
      rectW: m.rect.width, rectH: m.rect.height,
      baseW: m.baseW, baseH: m.baseH, ppm: m.ppm,
      handle: bgHandleFromEvent(event)
    };
    try { stage.setPointerCapture(event.pointerId); } catch (err) {}
    stage.classList.add('dragging');
    event.preventDefault();
  }

  function bgApplyDrag(clientX, clientY, shiftKey){
    const d = BG_DRAG;
    if (!d) return;
    const dx = clientX - d.startX;
    const dy = clientY - d.startY;
    const handle = d.handle || '';
    if (!handle){
      // Drag inside the selection: free translation, both axes.
      BG_STATE.offset_x_mm = Math.round((d.baseOffsetX + dx / d.ppm) * 100) / 100;
      BG_STATE.offset_y_mm = Math.round((d.baseOffsetY + dy / d.ppm) * 100) / 100;
      BG_STATE.fit_mode = 'custom';
      setBgInput('bgOffsetX', BG_STATE.offset_x_mm.toFixed(2));
      setBgInput('bgOffsetY', BG_STATE.offset_y_mm.toFixed(2));
      scheduleBgApply();
      return;
    }
    const east = handle.indexOf('e') !== -1;
    const west = handle.indexOf('w') !== -1;
    const north = handle.indexOf('n') !== -1;
    const south = handle.indexOf('s') !== -1;
    let sx = d.baseScaleX;
    let sy = d.baseScaleY;
    // Edge handles only touch their own axis; the opposite edge is anchored.
    if (east || west){
      const width = Math.max(8, d.baseWidth + (east ? dx : -dx));
      sx = width / d.baseW;
    }
    if (north || south){
      const height = Math.max(8, d.baseHeight + (south ? dy : -dy));
      sy = height / d.baseH;
    }
    const lock = BG_LOCK_ASPECT || !!shiftKey;
    if (lock && (east || west) && (north || south)){
      // Corner + locked aspect: pick the dominant pointer axis, keep ratio.
      const fsx = sx / d.baseScaleX;
      const fsy = sy / d.baseScaleY;
      const factor = Math.max(0.001,
        Math.abs(fsx - 1) >= Math.abs(fsy - 1) ? fsx : fsy);
      sx = d.baseScaleX * factor;
      sy = d.baseScaleY * factor;
    } else if (lock && (east || west)){
      sy = d.baseScaleY * (sx / d.baseScaleX);
    } else if (lock && (north || south)){
      sx = d.baseScaleX * (sy / d.baseScaleY);
    }
    sx = Math.max(0.0001, sx);
    sy = Math.max(0.0001, sy);
    const width = d.baseW * sx;
    const height = d.baseH * sy;
    let left;
    let top;
    if (west) left = d.baseLeft + d.baseWidth - width;
    else if (east) left = d.baseLeft;
    else left = d.baseLeft + d.baseWidth / 2 - width / 2;
    if (north) top = d.baseTop + d.baseHeight - height;
    else if (south) top = d.baseTop;
    else top = d.baseTop + d.baseHeight / 2 - height / 2;
    BG_STATE.scale_x = Math.round(sx * 1000000) / 1000000;
    BG_STATE.scale_y = Math.round(sy * 1000000) / 1000000;
    BG_STATE.scale = BG_STATE.scale_x;
    BG_STATE.offset_x_mm = Math.round(((left + width / 2) -
      d.rectW / 2) / d.ppm * 1000) / 1000;
    BG_STATE.offset_y_mm = Math.round(((top + height / 2) -
      d.rectH / 2) / d.ppm * 1000) / 1000;
    BG_STATE.fit_mode = 'custom';
    setBgInput('bgScaleXPct', bgPercent(BG_STATE.scale_x).toFixed(2));
    setBgInput('bgScaleYPct', bgPercent(BG_STATE.scale_y).toFixed(2));
    setBgInput('bgOffsetX', BG_STATE.offset_x_mm.toFixed(2));
    setBgInput('bgOffsetY', BG_STATE.offset_y_mm.toFixed(2));
    scheduleBgApply();
  }

  function bgPointerMove(event){
    if (!BG_DRAG || event.pointerId !== BG_DRAG.pointerId) return;
    bgApplyDrag(event.clientX, event.clientY, event.shiftKey);
    event.preventDefault();
  }

  function bgPointerUp(event){
    if (!BG_DRAG || (event.pointerId !== undefined && event.pointerId !== BG_DRAG.pointerId)) return;
    const stage = BG_DRAG.stage;
    try { stage.releasePointerCapture(event.pointerId); } catch (err) {}
    stage.classList.remove('dragging');
    BG_DRAG = null;
    BG_STATE.fit_mode = 'custom';
    updateBgUI();
    // Debounced persistence: one POST after the pointer settles.
    scheduleBgPersist(220);
    event.preventDefault();
  }

  function bgWheel(event){
    if (!BG_DRAG_MODE || !BG_HAS_BACKGROUND || !BG_STATE.enabled) return;
    event.preventDefault();
    const stage = event.currentTarget;
    const rect = stage.getBoundingClientRect();
    if (!rect.width) return;
    const direction = event.deltaY < 0 ? 1 : -1;
    zoomBackgroundAt(event.clientX, event.clientY, Math.pow(1.12, direction), stage, rect);
    scheduleBgPersist(320);
  }

  async function uploadBackground(file){
    if (!file) return;
    if (!/\.(png|jpe?g|webp|bmp|pdf)$/i.test(file.name || "")){
      BG_ASPECT_WARNING = "背景导入失败：仅支持 PNG / JPG / JPEG / WEBP / BMP / PDF";
      updateBgUI();
      return;
    }
    const button = $('bgUploadBtn');
    const original = button.textContent;
    button.disabled = true;
    button.textContent = "正在导入背景…";
    try {
      const fd = new FormData();
      fd.append('file', file, file.name);
      const data = await api('/api/background/upload', {method: 'POST', body: fd});
      BG_STATE = normalizeBgState(Object.assign({}, data.background || {},
        {has_background: true}));
      BG_HAS_BACKGROUND = !!BG_STATE.has_background;
      BG_DRAG_MODE = false;
      BG_PICK_MODE = true;
      BG_ASPECT_WARNING = bgAspectMismatch()
        ? "尺寸比例与纸张不同，可用 X/Y 独立拉伸或拖动 8 个手柄对齐。"
        : "";
      updateBgUI();
      if (selected.length){
        if (viewName === 'html') viewName = 'paper';
        renderView();
      }
    } catch (err) {
      BG_ASPECT_WARNING = "背景导入失败：" + err.message;
      updateBgUI();
    } finally {
      button.disabled = false;
      button.textContent = original;
      $('bgFile').value = "";
    }
  }

  async function clearBackground(){
    if (!BG_HAS_BACKGROUND) return;
    try {
      const data = await api('/api/background', {method: 'DELETE'});
      BG_STATE = normalizeBgState(data.background || {});
      BG_HAS_BACKGROUND = false;
      BG_DRAG_MODE = false;
      BG_PICK_MODE = true;
      BG_ASPECT_WARNING = "";
      updateBgUI();
      if (selected.length) renderView();
    } catch (err) {
      BG_ASPECT_WARNING = "背景清除失败：" + err.message;
      updateBgUI();
    }
  }

  async function loadBackground(){
    try {
      const data = await api('/api/background');
      BG_STATE = normalizeBgState(data);
      BG_HAS_BACKGROUND = !!BG_STATE.has_background;
      BG_ASPECT_WARNING = bgAspectMismatch()
        ? "尺寸比例与纸张不同，可用 X/Y 独立拉伸或拖动 8 个手柄对齐。"
        : "";
      updateBgUI();
      if (selected.length) renderView();
    } catch (err) {
      BG_ASPECT_WARNING = "背景状态读取失败：" + err.message;
      updateBgUI();
    }
  }

  function setBgInteractMode(mode){
    if (ELEM_PICK_MODE){
      ELEM_PICK_MODE = false;
      updateElemPickUI();
    }
    if (mode === 'drag'){
      if (!BG_HAS_BACKGROUND){
        BG_ASPECT_WARNING = "请先导入一张背景图或 PDF，再开启拖动背景模式。";
        updateBgUI();
        return;
      }
      BG_DRAG_MODE = true;
      BG_PICK_MODE = false;
      if (!BG_STATE.enabled){
        BG_STATE.enabled = true;
        scheduleBgPersist(80);
      }
      if (selected.length && viewName === 'html'){
        viewName = 'paper';
        renderView();
      } else {
        updateBgUI();
      }
    } else {
      BG_DRAG_MODE = false;
      BG_PICK_MODE = true;
      if (selected.length && MODE === 'pdf' && viewName !== 'html'){
        viewName = 'overlay';
        renderView();
      } else {
        updateBgUI();
      }
    }
  }

  function bgFitWidth(){
    if (!BG_HAS_BACKGROUND) return;
    BG_STATE.enabled = true;
    BG_STATE.scale_x = 1;
    BG_STATE.scale_y = 1;
    BG_STATE.scale = 1;
    BG_STATE.offset_x_mm = 0;
    BG_STATE.offset_y_mm = 0;
    BG_STATE.fit_mode = 'width';
    updateBgUI();
    scheduleBgPersist(80);
  }

  function bgCover(){
    if (!BG_HAS_BACKGROUND) return;
    const paper = currentPaper();
    const aspect = BG_STATE.natural_width_px / BG_STATE.natural_height_px;
    const factor = Math.max(1, paper.height_mm * aspect / paper.width_mm);
    BG_STATE.enabled = true;
    BG_STATE.scale_x = factor;
    BG_STATE.scale_y = factor;
    BG_STATE.scale = factor;
    BG_STATE.offset_x_mm = 0;
    BG_STATE.offset_y_mm = 0;
    BG_STATE.fit_mode = 'cover';
    updateBgUI();
    scheduleBgPersist(80);
  }

  function bgStretchFill(){
    if (!BG_HAS_BACKGROUND) return;
    const paper = currentPaper();
    const aspect = BG_STATE.natural_width_px / BG_STATE.natural_height_px;
    // Baseline width is the paper width (scale_x=1); only Y has to be
    // stretched so the baseline (aspect-preserving) height meets the paper.
    const scaleY = paper.height_mm * aspect / paper.width_mm;
    BG_STATE.enabled = true;
    BG_STATE.scale_x = 1;
    BG_STATE.scale_y = Math.max(0.0001, scaleY);
    BG_STATE.scale = 1;
    BG_STATE.offset_x_mm = 0;
    BG_STATE.offset_y_mm = 0;
    BG_STATE.fit_mode = 'stretch';
    updateBgUI();
    scheduleBgPersist(80);
  }

  function bgResetPosition(){
    if (!BG_HAS_BACKGROUND) return;
    BG_STATE.offset_x_mm = 0;
    BG_STATE.offset_y_mm = 0;
    updateBgUI();
    scheduleBgApply();
    scheduleBgPersist(80);
  }

  function setBgAxisScale(axis, percent){
    if (!(Number.isFinite(percent) && percent > 0)) return false;
    const sx = bgPositive(BG_STATE.scale_x, 1);
    const sy = bgPositive(BG_STATE.scale_y, 1);
    if (axis === 'x'){
      BG_STATE.scale_x = percent / 100;
      if (BG_LOCK_ASPECT) BG_STATE.scale_y = BG_STATE.scale_x * (sy / sx);
    } else {
      BG_STATE.scale_y = percent / 100;
      if (BG_LOCK_ASPECT) BG_STATE.scale_x = BG_STATE.scale_y * (sx / sy);
    }
    BG_STATE.scale = BG_STATE.scale_x;
    return true;
  }

  function bindBgPercentSlider(id, axis){
    const el = $(id);
    if (!el) return;
    el.addEventListener('input', function(){
      const value = parseFloat(el.value);
      if (!Number.isFinite(value) || value <= 0) return;
      if (!setBgAxisScale(axis, value)) return;
      BG_STATE.fit_mode = 'custom';
      updateBgUI();
      scheduleBgPersist(300);
    });
  }

  function bindBgNumberInput(id, applyValue, resetsFit){
    const el = $(id);
    if (!el) return;
    el.addEventListener('input', function(){
      const value = parseFloat(el.value);
      if (!Number.isFinite(value)) return;
      if (!applyValue(value)) return;
      if (resetsFit) BG_STATE.fit_mode = 'custom';
      scheduleBgApply();
      scheduleBgPersist(300);
    });
    el.addEventListener('change', function(){
      const value = parseFloat(el.value);
      if (!Number.isFinite(value) || !applyValue(value)) updateBgUI();
      else updateBgUI();
    });
  }

  function renderPage(){
    if (!selected.length) return;
    const page = selected[pageIndex];
    refreshPageTabsOnly();
    if (!page || page.ready === false || !page.stats || !page.files){
      if (page && page.ready === false && LAZY_ENSURING_PAGE !== page.page){
        ensurePageReady(pageIndex);
      }
      return;
    }
    const stats = page.stats;
    // badges
    const oob = stats.out_of_bounds_segments > 0;
    const axis = stats.axis_status || axisStatus();
    const ink = stats.ink_bounds || (page.generator_stats && page.generator_stats.ink_bounds) || {};
    const inkText = (ink && ink.width_mm !== undefined)
      ? "文字边界：" + Number(ink.width_mm).toFixed(1) + " × " + Number(ink.height_mm).toFixed(1) + " mm"
      : "文字边界：—";
    const traceHint = $('traceInkHint');
    if (traceHint){
      traceHint.textContent = "当前页 " + inkText.replace("文字边界：", "") +
        (ink && ink.min_x !== undefined
          ? " · (" + Number(ink.min_x).toFixed(1) + ", " + Number(ink.min_y).toFixed(1) +
            ") → (" + Number(ink.max_x).toFixed(1) + ", " + Number(ink.max_y).toFixed(1) + ") mm"
          : "");
    }
    $('pageBadges').innerHTML =
      "<span class='badge'>" + page.width_mm.toFixed(0) + " × " + page.height_mm.toFixed(0) + " mm</span>" +
      "<span class='badge ok'>" + inkText + "</span>" +
      "<span class='badge " + (oob ? "bad" : "ok") + "'>" + (oob ? "越界 " + stats.out_of_bounds_segments + " 段" : "边界正常") + "</span>" +
      "<span class='badge'>抬笔 " + stats.pen_lift_count + " 次</span>" +
      "<span class='badge " + ((stats.flip_x || stats.flip_y || stats.swap_xy) ? "bad" : "") + "'>" + axis + "</span>";
    renderView();
    renderStats(stats);
    // download actions
    const files = page.files;
    $('pageActions').innerHTML =
      "<a class='btn primary' href='" + files.html + "' target='_blank'>▶ 新窗口打开回放</a>" +
      "<a class='btn ghost' href='" + files.gcode + "' download>下载 .gcode</a>" +
      "<a class='btn ghost' href='" + files.svg + "' download>下载 .svg</a>" +
      "<a class='btn ghost' href='" + files.stats + "' download>预览统计 JSON</a>";
    loadPageElements();
  }

  // -----------------------------------------------------------------
  // Milestone 8/9: PDF interactive element box drag & proportional resize
  // -----------------------------------------------------------------
  function elemKindLabel(kind){
    if (kind === 'text') return '文本';
    if (kind === 'formula') return '公式';
    if (kind === 'vector') return '矢量';
    if (kind === 'image') return '图片';
    return String(kind || '元素');
  }

  function updateElemPickUI(){
    const btn = $('elemPickToggle');
    if (btn){
      btn.textContent = ELEM_PICK_MODE ? '🧩 框选拖拽元素：开' : '🧩 框选拖拽元素：关';
      btn.classList.toggle('primary', ELEM_PICK_MODE);
      btn.setAttribute('aria-pressed', ELEM_PICK_MODE ? 'true' : 'false');
    }
    const stage = $('paperStage');
    if (stage){
      stage.classList.toggle('elem-pick', ELEM_PICK_MODE);
    }
    renderElementToolbar();
    renderElementOverlay();
  }

  function setElemPickMode(flag){
    ELEM_PICK_MODE = !!flag;
    if (ELEM_PICK_MODE){
      BG_DRAG_MODE = false;
      BG_PICK_MODE = false;
      updateBgUI();
      if (selected.length && (viewName === 'html' || viewName === 'live')){
        viewName = 'paper';
        renderView();
      }
    }
    updateElemPickUI();
  }

  function elemOrigBox(el){
    const raw = Array.isArray(el.original_bbox_mm) && el.original_bbox_mm.length >= 4
      ? el.original_bbox_mm
      : (Array.isArray(el.bbox_mm) && el.bbox_mm.length >= 4 ? el.bbox_mm : [0, 0, 10, 5]);
    return [Number(raw[0]) || 0, Number(raw[1]) || 0, Number(raw[2]) || 0, Number(raw[3]) || 0];
  }

  function elemDraft(el){
    const ov = ELEM_OVERRIDES[el.id] || {};
    const enabled = ov.enabled !== undefined ? !!ov.enabled : !!el.enabled;
    const scale = (ov.scale !== undefined && Number(ov.scale) > 0)
      ? Number(ov.scale)
      : (Number(el.scale) > 0 ? Number(el.scale) : 1.0);
    const dx_mm = ov.dx_mm !== undefined ? Number(ov.dx_mm) : Number(el.dx_mm || 0);
    const dy_mm = ov.dy_mm !== undefined ? Number(ov.dy_mm) : Number(el.dy_mm || 0);
    const baseSize = Number(el.original_font_size_mm || el.font_size_mm || 0);
    const font_size_mm = ov.font_size_mm !== undefined
      ? Number(ov.font_size_mm)
      : (baseSize > 0 ? baseSize * scale : Number(el.font_size_mm || 0));
    const text = ov.text !== undefined ? String(ov.text) : String(el.text || "");
    return {enabled: enabled, scale: scale, dx_mm: dx_mm, dy_mm: dy_mm, font_size_mm: font_size_mm, text: text};
  }

  function elemCurrentPageBox(el){
    const d = elemDraft(el);
    const ob = elemOrigBox(el);
    const w = Math.max(1.0, (ob[2] - ob[0]) * d.scale);
    const h = Math.max(1.0, (ob[3] - ob[1]) * d.scale);
    const x0 = ob[0] + d.dx_mm;
    const y0 = ob[1] + d.dy_mm;
    return [x0, y0, x0 + w, y0 + h];
  }

  function pageAnchorForWholeScale(){
    const page = selected[pageIndex];
    const pw = (page && Number(page.width_mm)) || 210;
    const ph = (page && Number(page.height_mm)) || 297;
    const corner = $('pageOrigin') ? $('pageOrigin').value : 'top_left';
    const ref = originRefValue();
    if (ref === 'ink_bounds' && page && page.stats && Array.isArray(page.stats.origin_page_xy)){
      return [Number(page.stats.origin_page_xy[0]) || 0, Number(page.stats.origin_page_xy[1]) || 0];
    }
    return [
      (corner === 'top_right' || corner === 'bottom_right') ? pw : 0,
      (corner === 'bottom_left' || corner === 'bottom_right') ? ph : 0
    ];
  }

  function boxToDisplayMm(box){
    const cs = contentScaleValue();
    if (Math.abs(cs - 1.0) <= 1e-6) return box;
    const a = pageAnchorForWholeScale();
    return [
      a[0] + (box[0] - a[0]) * cs,
      a[1] + (box[1] - a[1]) * cs,
      a[0] + (box[2] - a[0]) * cs,
      a[1] + (box[3] - a[1]) * cs
    ];
  }

  function setElemDraft(id, patch){
    const base = PAGE_ELEMENTS.find(function(item){ return item.id === id; });
    if (!base) return;
    const cur = Object.assign({}, ELEM_OVERRIDES[id] || {});
    Object.assign(cur, patch);
    ELEM_OVERRIDES[id] = cur;
  }

  function syncElemOverridesFromServer(elements){
    const next = {};
    (elements || []).forEach(function(el){
      const entry = {};
      if (el.enabled === false) entry.enabled = false;
      const sc = Number(el.scale || 1.0);
      if (Number.isFinite(sc) && sc > 0 && Math.abs(sc - 1.0) > 1e-3){
        entry.scale = Number(sc.toFixed(4));
      }
      const dx = Number(el.dx_mm || 0);
      const dy = Number(el.dy_mm || 0);
      if (Math.abs(dx) > 1e-3) entry.dx_mm = Number(dx.toFixed(3));
      if (Math.abs(dy) > 1e-3) entry.dy_mm = Number(dy.toFixed(3));
      if (el.kind === 'text' && el.original_text !== undefined && String(el.text) !== String(el.original_text)){
        entry.text = String(el.text);
      }
      if (Object.keys(entry).length) next[el.id] = entry;
    });
    ELEM_OVERRIDES = next;
  }

  async function loadPageElements(skipFetchIfLoaded){
    const panel = $('elemPanel');
    if (!panel) return;
    if (!CURRENT_JOB || !selected.length || CURRENT_JOB_KIND !== 'pdf'){
      panel.style.display = 'none';
      PAGE_ELEMENTS = [];
      renderElementOverlay();
      return;
    }
    if (skipFetchIfLoaded && PAGE_ELEMENTS.length){
      panel.style.display = 'flex';
      renderElementToolbar();
      renderElementOverlay();
      return;
    }
    const page = selected[pageIndex];
    const seq = ++ELEM_LOAD_SEQ;
    try {
      const data = await api('/api/job/' + encodeURIComponent(CURRENT_JOB) +
        '/elements?page=' + encodeURIComponent(page.page));
      if (seq !== ELEM_LOAD_SEQ) return;
      if (data.kind && data.kind !== 'pdf'){
        CURRENT_JOB_KIND = data.kind;
        panel.style.display = 'none';
        PAGE_ELEMENTS = [];
        renderElementOverlay();
        return;
      }
      PAGE_ELEMENTS = data.elements || [];
      syncElemOverridesFromServer(PAGE_ELEMENTS);
      const validIds = {};
      PAGE_ELEMENTS.forEach(function(e){ validIds[e.id] = true; });
      ELEM_SELECTED_IDS = ELEM_SELECTED_IDS.filter(function(id){ return !!validIds[id]; });
      ELEM_SELECTED_ID = ELEM_SELECTED_IDS.length ? ELEM_SELECTED_IDS[ELEM_SELECTED_IDS.length - 1] : "";
      panel.style.display = PAGE_ELEMENTS.length ? 'flex' : 'none';
      renderElementToolbar();
      renderElementOverlay();
    } catch (err) {
      if (seq === ELEM_LOAD_SEQ){
        panel.style.display = 'none';
        PAGE_ELEMENTS = [];
      }
    }
  }

  function isElemSelected(id){
    return ELEM_SELECTED_IDS.indexOf(id) !== -1;
  }

  function selectedElems(){
    const idSet = {};
    ELEM_SELECTED_IDS.forEach(function(id){ idSet[id] = true; });
    return PAGE_ELEMENTS.filter(function(el){ return !!idSet[el.id]; });
  }

  function setElemSelection(ids){
    const seen = {};
    const next = [];
    (ids || []).forEach(function(id){
      if (id && !seen[id]){
        seen[id] = true;
        next.push(id);
      }
    });
    ELEM_SELECTED_IDS = next;
    ELEM_SELECTED_ID = next.length ? next[next.length - 1] : "";
    renderElementToolbar();
    renderElementOverlay();
  }

  function unionPageBox(elems){
    if (!elems || !elems.length) return null;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    elems.forEach(function(el){
      const b = elemCurrentPageBox(el);
      if (b[0] < x0) x0 = b[0];
      if (b[1] < y0) y0 = b[1];
      if (b[2] > x1) x1 = b[2];
      if (b[3] > y1) y1 = b[3];
    });
    return isFinite(x0) ? [x0, y0, x1, y1] : null;
  }

  function batchScaleSelected(mode, value){
    // mode === 'mul': multiply each selected element's scale by value (e.g. 1.1 = +10%)
    // mode === 'set': set each selected element's scale to value (e.g. 1.3 = 130%)
    const items = selectedElems();
    if (!items.length || !Number.isFinite(value) || value <= 0) return;
    const groupAnchor = !!($('elemBatchGroupAnchor') && $('elemBatchGroupAnchor').checked);
    const ubox = (groupAnchor && items.length >= 2) ? unionPageBox(items) : null;
    const ax = ubox ? ubox[0] : 0;
    const ay = ubox ? ubox[1] : 0;

    items.forEach(function(el){
      const d = elemDraft(el);
      const ob = elemOrigBox(el);
      const curBox = elemCurrentPageBox(el);
      const targetScale = mode === 'mul' ? (d.scale * value) : value;
      const newScale = Math.max(0.15, Math.min(8.0, Math.round(targetScale * 10000) / 10000));
      const ratio = newScale / Math.max(1e-6, d.scale);
      let newDx = d.dx_mm;
      let newDy = d.dy_mm;
      if (ubox){
        const newX0 = ax + (curBox[0] - ax) * ratio;
        const newY0 = ay + (curBox[1] - ay) * ratio;
        newDx = Math.round((newX0 - ob[0]) * 100) / 100;
        newDy = Math.round((newY0 - ob[1]) * 100) / 100;
      }
      setElemDraft(el.id, {scale: newScale, dx_mm: newDx, dy_mm: newDy});
    });
    renderElementToolbar();
    renderElementOverlay();
    if ($('elemAutoApply') && $('elemAutoApply').checked){
      submitElementOverrides(
        buildElementOverridesPayload(),
        "已批量缩放 " + items.length + " 个元素并重绘当前页。"
      );
    }
  }

  function renderElementToolbar(){
    const summary = $('elemSummary');
    const info = $('elemActiveInfo');
    const hideBtn = $('elemToggleHide');
    const resetOneBtn = $('elemResetOne');
    const clearBtn = $('elemClearSel');
    const batchPct = $('elemBatchScalePct');
    const batchApply = $('elemBatchScaleApply');
    const total = PAGE_ELEMENTS.length;
    let enabledCount = 0;
    let modifiedCount = 0;
    PAGE_ELEMENTS.forEach(function(el){
      const d = elemDraft(el);
      if (d.enabled) enabledCount++;
      if (ELEM_OVERRIDES[el.id] && Object.keys(ELEM_OVERRIDES[el.id]).length) modifiedCount++;
    });
    if (summary){
      summary.textContent = "已启 " + enabledCount + "/" + total +
        (ELEM_SELECTED_IDS.length ? (" · 已选 " + ELEM_SELECTED_IDS.length) : "") +
        (modifiedCount ? (" · 已改 " + modifiedCount + " 项") : "");
    }
    const selList = selectedElems();
    const hasSel = selList.length > 0;
    if (clearBtn) clearBtn.disabled = !hasSel;
    if (resetOneBtn){
      resetOneBtn.disabled = !hasSel;
      resetOneBtn.textContent = selList.length > 1 ? ("↺ 重置选中 (" + selList.length + ")") : "↺ 重置选中";
    }
    if (hideBtn){
      hideBtn.disabled = !hasSel;
      if (hasSel){
        const anyEnabled = selList.some(function(e){ return elemDraft(e).enabled; });
        hideBtn.textContent = selList.length > 1
          ? (anyEnabled ? ("👁 批量隐藏 (" + selList.length + ")") : ("👁 批量恢复 (" + selList.length + ")"))
          : (anyEnabled ? "👁 隐藏选中元素" : "👁 恢复显示元素");
      } else {
        hideBtn.textContent = "👁 隐藏/恢复选中";
      }
    }
    document.querySelectorAll('[data-batch-mul]').forEach(function(b){ b.disabled = !hasSel; });
    if (batchPct) batchPct.disabled = !hasSel;
    if (batchApply) batchApply.disabled = !hasSel;
    if (!info) return;
    if (!hasSel){
      info.innerHTML = "<span>在空白处<b>拉框批量多选</b>，或按住 <b>Shift/Ctrl 点击多选</b>；拖动框内平移，拖动四角手柄等比例缩放。</span>";
      return;
    }
    if (selList.length > 1){
      const avgScale = selList.reduce(function(acc, el){ return acc + elemDraft(el).scale; }, 0) / selList.length;
      info.innerHTML =
        "<span class='etpill' style='background:#f3e8ff;color:#6d28d9;border-color:#d8b4fe'>批量已选 " + selList.length + " 个元素</span>" +
        "<span class='etpill'>平均倍率 " + Math.round(avgScale * 100) + "%</span>" +
        "<span>可直接拖动紫色联合框四角<b>批量等比放大/缩小</b>，或使用下方一键批量倍率。</span>";
      return;
    }
    const activeEl = selList[0];
    const d = elemDraft(activeEl);
    const pct = Math.round(d.scale * 100);
    const sizePill = activeEl.kind === 'text'
      ? "<span class='etpill'>字号 " + Number(d.font_size_mm || 0).toFixed(1) + " mm</span>"
      : "";
    info.innerHTML =
      "<span class='elemkind " + escAttr(activeEl.kind) + "'>" + escHtml(elemKindLabel(activeEl.kind)) + "</span>" +
      "<b>" + escHtml(activeEl.label || activeEl.id) + "</b>" +
      "<span class='etpill'>缩放 " + pct + "%</span>" +
      sizePill +
      "<span class='etpill'>偏移 (" + (d.dx_mm >= 0 ? "+" : "") + d.dx_mm.toFixed(1) + ", " +
        (d.dy_mm >= 0 ? "+" : "") + d.dy_mm.toFixed(1) + ") mm</span>" +
      (!d.enabled ? "<span class='etpill' style='background:#fde8e7;color:#b42318;border-color:#f5c2be'>已隐藏</span>" : "");
  }

  function elemTagText(el, d){
    const pct = Math.round(d.scale * 100) + "%";
    const sizePart = el.kind === 'text' ? (" · " + Number(d.font_size_mm || 0).toFixed(1) + "mm") : "";
    const movePart = (Math.abs(d.dx_mm) > 0.05 || Math.abs(d.dy_mm) > 0.05)
      ? (" · " + (d.dx_mm >= 0 ? "+" : "") + d.dx_mm.toFixed(1) + "," + (d.dy_mm >= 0 ? "+" : "") + d.dy_mm.toFixed(1))
      : "";
    return elemKindLabel(el.kind) + " " + pct + sizePart + movePart + (!d.enabled ? " [隐藏]" : "");
  }

  function renderElementOverlay(){
    const stage = $('paperStage');
    if (!stage) return;
    const overlay = stage.querySelector('.elem-overlay');
    if (!overlay) return;
    if (!selected.length || CURRENT_JOB_KIND !== 'pdf' || !PAGE_ELEMENTS.length || !ELEM_PICK_MODE){
      overlay.innerHTML = "";
      return;
    }
    const page = selected[pageIndex];
    const pw = Math.max(1, Number(page.width_mm) || 210);
    const ph = Math.max(1, Number(page.height_mm) || 297);
    const showHidden = !!($('elemShowHidden') && $('elemShowHidden').checked);
    const selList = selectedElems();
    const multi = selList.length > 1;

    const boxesHtml = PAGE_ELEMENTS.map(function(el){
      const d = elemDraft(el);
      const active = isElemSelected(el.id);
      if (!d.enabled && !showHidden && !active) return "";
      const b = boxToDisplayMm(elemCurrentPageBox(el));
      const x0 = Math.max(-pw * 0.2, Math.min(pw * 1.2, b[0]));
      const y0 = Math.max(-ph * 0.2, Math.min(ph * 1.2, b[1]));
      const w = Math.max(1.2, b[2] - b[0]);
      const h = Math.max(1.2, b[3] - b[1]);
      const cls = "elem-box" + (active ? " active" : "") + (d.enabled ? "" : " off");
      const handles = (active && !multi)
        ? "<span class='elem-handle' data-ehandle='nw'></span>" +
          "<span class='elem-handle' data-ehandle='ne'></span>" +
          "<span class='elem-handle' data-ehandle='sw'></span>" +
          "<span class='elem-handle' data-ehandle='se'></span>"
        : "";
      return "<div class='" + cls + "' data-elem-pick='" + escAttr(el.id) + "' style='" +
        "left:" + (x0 / pw * 100).toFixed(3) + "%;" +
        "top:" + (y0 / ph * 100).toFixed(3) + "%;" +
        "width:" + (w / pw * 100).toFixed(3) + "%;" +
        "height:" + (h / ph * 100).toFixed(3) + "%;'>" +
        "<span class='elem-tag'><span class='elem-tag-txt'>" + escHtml(elemTagText(el, d)) + "</span>" +
        "<button type='button' class='elem-hide-btn' data-elem-hide='" + escAttr(el.id) + "' title='" +
        (d.enabled ? "隐藏此元素" : "恢复此元素") + "'>" + (d.enabled ? "×" : "↺") + "</button></span>" +
        handles +
      "</div>";
    }).join("");

    let groupHtml = "";
    if (multi){
      const u = unionPageBox(selList);
      if (u){
        const gd = boxToDisplayMm(u);
        const gx0 = gd[0], gy0 = gd[1];
        const gw = Math.max(1.6, gd[2] - gd[0]);
        const gh = Math.max(1.6, gd[3] - gd[1]);
        groupHtml =
          "<div class='elem-group-box' id='elemGroupBox' style='" +
          "left:" + (gx0 / pw * 100).toFixed(3) + "%;" +
          "top:" + (gy0 / ph * 100).toFixed(3) + "%;" +
          "width:" + (gw / pw * 100).toFixed(3) + "%;" +
          "height:" + (gh / ph * 100).toFixed(3) + "%;'>" +
          "<span class='elem-group-tag' id='elemGroupTag'>批量选区 · " + selList.length + " 个元素（拖角等比放大）</span>" +
          "<span class='elem-handle' data-ghandle='nw'></span>" +
          "<span class='elem-handle' data-ghandle='ne'></span>" +
          "<span class='elem-handle' data-ghandle='sw'></span>" +
          "<span class='elem-handle' data-ghandle='se'></span>" +
          "</div>";
      }
    }
    overlay.innerHTML = boxesHtml + groupHtml;
  }

  function selectElement(id){
    setElemSelection(id ? [id] : []);
  }

  function elemPointerDown(event){
    if (!ELEM_PICK_MODE || !selected.length || CURRENT_JOB_KIND !== 'pdf') return;
    const hideBtn = event.target.closest ? event.target.closest('.elem-hide-btn') : null;
    if (hideBtn && hideBtn.dataset.elemHide){
      event.preventDefault();
      event.stopPropagation();
      const hid = hideBtn.dataset.elemHide;
      const targetEl = PAGE_ELEMENTS.find(function(e){ return e.id === hid; });
      if (targetEl){
        const cur = elemDraft(targetEl);
        setElemDraft(hid, {enabled: !cur.enabled});
        setElemSelection([hid]);
        if ($('elemAutoApply') && $('elemAutoApply').checked){
          submitElementOverrides(buildElementOverridesPayload());
        }
      }
      return;
    }

    const stage = $('paperStage');
    const rect = stage ? stage.getBoundingClientRect() : null;
    if (!rect || !rect.width || !rect.height) return;
    const page = selected[pageIndex];
    const pw = Math.max(1, Number(page.width_mm) || 210);
    const ph = Math.max(1, Number(page.height_mm) || 297);
    const cs = Math.max(1e-4, contentScaleValue());
    const ov = $('elemOverlay');

    // Case 1: Dragging one of the 4 corner handles on the multi-select group box!
    const gHandle = event.target.closest ? event.target.closest('[data-ghandle]') : null;
    if (gHandle && gHandle.dataset.ghandle && ELEM_SELECTED_IDS.length >= 2){
      event.preventDefault();
      event.stopPropagation();
      const items = selectedElems();
      const ubox = unionPageBox(items);
      if (!ubox) return;
      ELEM_DRAG = {
        mode: 'group-resize',
        handle: gHandle.dataset.ghandle,
        pointerId: event.pointerId,
        startClientX: event.clientX,
        startClientY: event.clientY,
        rect: rect, pw: pw, ph: ph, cs: cs,
        startGroupBox: ubox,
        items: items.map(function(el){
          const d = elemDraft(el);
          return {
            id: el.id, el: el,
            origBox: elemOrigBox(el),
            startBox: elemCurrentPageBox(el),
            startScale: d.scale, startDx: d.dx_mm, startDy: d.dy_mm
          };
        }),
        moved: false
      };
      if (ov && ov.setPointerCapture){
        try { ov.setPointerCapture(event.pointerId); } catch (e) {}
      }
      return;
    }

    const handleEl = event.target.closest ? event.target.closest('[data-ehandle]') : null;
    const boxEl = event.target.closest ? event.target.closest('.elem-box') : null;

    // Case 2: Pointerdown on empty canvas space -> Rubber-band Marquee multi-select!
    if (!boxEl || !boxEl.dataset.elemPick){
      event.preventDefault();
      event.stopPropagation();
      const additive = !!(event.shiftKey || event.ctrlKey || event.metaKey);
      const startX = Math.max(0, Math.min(rect.width, event.clientX - rect.left));
      const startY = Math.max(0, Math.min(rect.height, event.clientY - rect.top));
      const mq = document.createElement('div');
      mq.className = 'elem-marquee';
      mq.style.left = startX + 'px';
      mq.style.top = startY + 'px';
      mq.style.width = '0px';
      mq.style.height = '0px';
      if (ov) ov.appendChild(mq);
      ELEM_DRAG = {
        mode: 'marquee',
        pointerId: event.pointerId,
        startClientX: event.clientX,
        startClientY: event.clientY,
        startX: startX, startY: startY,
        rect: rect, pw: pw, ph: ph, cs: cs,
        additive: additive,
        baseSelection: additive ? ELEM_SELECTED_IDS.slice() : [],
        marqueeEl: mq,
        moved: false
      };
      if (ov && ov.setPointerCapture){
        try { ov.setPointerCapture(event.pointerId); } catch (e) {}
      }
      return;
    }

    // Case 3: Clicking / dragging an element box (or single-box corner handle).
    event.preventDefault();
    event.stopPropagation();
    const id = boxEl.dataset.elemPick;
    const el = PAGE_ELEMENTS.find(function(item){ return item.id === id; });
    if (!el) return;

    const additive = !!(event.shiftKey || event.ctrlKey || event.metaKey);
    if (additive && !handleEl){
      if (isElemSelected(id)){
        setElemSelection(ELEM_SELECTED_IDS.filter(function(x){ return x !== id; }));
      } else {
        setElemSelection(ELEM_SELECTED_IDS.concat([id]));
      }
      return;
    }

    if (!isElemSelected(id)){
      setElemSelection([id]);
    }
    const items = selectedElems();
    if (!items.length) return;

    if (handleEl && items.length === 1){
      const freshBox = ov ? ov.querySelector('.elem-box.active') : boxEl;
      const d = elemDraft(el);
      ELEM_DRAG = {
        mode: 'resize',
        handle: handleEl.dataset.ehandle,
        id: id, el: el, boxEl: freshBox || boxEl,
        pointerId: event.pointerId,
        startClientX: event.clientX,
        startClientY: event.clientY,
        rect: rect, pw: pw, ph: ph, cs: cs,
        origBox: elemOrigBox(el),
        startBox: elemCurrentPageBox(el),
        startScale: d.scale, startDx: d.dx_mm, startDy: d.dy_mm,
        moved: false
      };
      if (ELEM_DRAG.boxEl) ELEM_DRAG.boxEl.classList.add('dragging');
    } else {
      // Move 1 OR multiple selected elements together!
      ELEM_DRAG = {
        mode: 'move-multi',
        pointerId: event.pointerId,
        startClientX: event.clientX,
        startClientY: event.clientY,
        rect: rect, pw: pw, ph: ph, cs: cs,
        items: items.map(function(item){
          const d = elemDraft(item);
          return {
            id: item.id, el: item,
            origBox: elemOrigBox(item),
            startBox: elemCurrentPageBox(item),
            startScale: d.scale, startDx: d.dx_mm, startDy: d.dy_mm
          };
        }),
        moved: false
      };
    }
    if (ov && ov.setPointerCapture){
      try { ov.setPointerCapture(event.pointerId); } catch (e) {}
    }
  }

  function updateOverlayBoxesLive(items, pw, ph){
    const ov = $('elemOverlay');
    if (!ov) return;
    items.forEach(function(it){
      const node = ov.querySelector(".elem-box[data-elem-pick='" + it.id.replace(/'/g, "\\'") + "']");
      if (!node) return;
      const d = elemDraft(it.el);
      const disp = boxToDisplayMm(elemCurrentPageBox(it.el));
      node.style.left = (disp[0] / pw * 100).toFixed(3) + "%";
      node.style.top = (disp[1] / ph * 100).toFixed(3) + "%";
      node.style.width = (Math.max(1.2, disp[2] - disp[0]) / pw * 100).toFixed(3) + "%";
      node.style.height = (Math.max(1.2, disp[3] - disp[1]) / ph * 100).toFixed(3) + "%";
      const txt = node.querySelector('.elem-tag-txt');
      if (txt) txt.textContent = elemTagText(it.el, d);
    });
    const gBox = $('elemGroupBox');
    if (gBox && items.length >= 2){
      const u = unionPageBox(items.map(function(it){ return it.el; }));
      if (u){
        const gd = boxToDisplayMm(u);
        gBox.style.left = (gd[0] / pw * 100).toFixed(3) + "%";
        gBox.style.top = (gd[1] / ph * 100).toFixed(3) + "%";
        gBox.style.width = (Math.max(1.6, gd[2] - gd[0]) / pw * 100).toFixed(3) + "%";
        gBox.style.height = (Math.max(1.6, gd[3] - gd[1]) / ph * 100).toFixed(3) + "%";
      }
    }
  }

  function elemPointerMove(event){
    if (!ELEM_DRAG || event.pointerId !== ELEM_DRAG.pointerId) return;
    event.preventDefault();
    const st = ELEM_DRAG;
    const dxPx = event.clientX - st.startClientX;
    const dyPx = event.clientY - st.startClientY;
    if (Math.abs(dxPx) > 3 || Math.abs(dyPx) > 3) st.moved = true;

    if (st.mode === 'marquee'){
      const curX = Math.max(0, Math.min(st.rect.width, event.clientX - st.rect.left));
      const curY = Math.max(0, Math.min(st.rect.height, event.clientY - st.rect.top));
      const x0 = Math.min(st.startX, curX), y0 = Math.min(st.startY, curY);
      const x1 = Math.max(st.startX, curX), y1 = Math.max(st.startY, curY);
      if (st.marqueeEl){
        st.marqueeEl.style.left = x0 + 'px';
        st.marqueeEl.style.top = y0 + 'px';
        st.marqueeEl.style.width = (x1 - x0) + 'px';
        st.marqueeEl.style.height = (y1 - y0) + 'px';
      }
      if (st.moved){
        const mx0 = (x0 / st.rect.width) * st.pw;
        const my0 = (y0 / st.rect.height) * st.ph;
        const mx1 = (x1 / st.rect.width) * st.pw;
        const my1 = (y1 / st.rect.height) * st.ph;
        const showHidden = !!($('elemShowHidden') && $('elemShowHidden').checked);
        const hits = st.baseSelection.slice();
        PAGE_ELEMENTS.forEach(function(el){
          const d = elemDraft(el);
          if (!d.enabled && !showHidden) return;
          const b = boxToDisplayMm(elemCurrentPageBox(el));
          if (b[2] >= mx0 && b[0] <= mx1 && b[3] >= my0 && b[1] <= my1){
            if (hits.indexOf(el.id) === -1) hits.push(el.id);
          }
        });
        st.hitIds = hits;
        // Highlight intersecting boxes visually during rubber-band drag.
        const ov = $('elemOverlay');
        if (ov){
          ov.querySelectorAll('.elem-box').forEach(function(node){
            node.classList.toggle('active', hits.indexOf(node.dataset.elemPick) !== -1);
          });
        }
      }
      return;
    }

    const dxPageMm = (dxPx / st.rect.width) * st.pw / st.cs;
    const dyPageMm = (dyPx / st.rect.height) * st.ph / st.cs;

    if (st.mode === 'move-multi'){
      st.items.forEach(function(it){
        const newDx = Math.round((it.startDx + dxPageMm) * 100) / 100;
        const newDy = Math.round((it.startDy + dyPageMm) * 100) / 100;
        setElemDraft(it.id, {dx_mm: newDx, dy_mm: newDy});
      });
      updateOverlayBoxesLive(st.items, st.pw, st.ph);
      renderElementToolbar();
      return;
    }

    if (st.mode === 'group-resize'){
      const gb = st.startGroupBox;
      const gw = Math.max(1.0, gb[2] - gb[0]);
      const gh = Math.max(1.0, gb[3] - gb[1]);
      const h = st.handle;
      const sx = (h === 'nw' || h === 'sw') ? -1 : 1;
      const sy = (h === 'nw' || h === 'ne') ? -1 : 1;
      const ax = sx < 0 ? gb[2] : gb[0];
      const ay = sy < 0 ? gb[3] : gb[1];
      const cx = (sx < 0 ? gb[0] : gb[2]) + dxPageMm;
      const cy = (sy < 0 ? gb[1] : gb[3]) + dyPageMm;
      const vx = sx * gw, vy = sy * gh;
      const denom = Math.max(1e-6, vx * vx + vy * vy);
      const ratio = Math.max(0.15, Math.min(8.0, ((cx - ax) * vx + (cy - ay) * vy) / denom));

      st.items.forEach(function(it){
        const newScale = Math.max(0.15, Math.min(8.0, Math.round(it.startScale * ratio * 10000) / 10000));
        const actualRatio = newScale / Math.max(1e-6, it.startScale);
        const newX0 = ax + (it.startBox[0] - ax) * actualRatio;
        const newY0 = ay + (it.startBox[1] - ay) * actualRatio;
        const newDx = Math.round((newX0 - it.origBox[0]) * 100) / 100;
        const newDy = Math.round((newY0 - it.origBox[1]) * 100) / 100;
        setElemDraft(it.id, {scale: newScale, dx_mm: newDx, dy_mm: newDy});
      });
      updateOverlayBoxesLive(st.items, st.pw, st.ph);
      const gtag = $('elemGroupTag');
      if (gtag){
        gtag.textContent = "批量缩放 ×" + Math.round(ratio * 100) + "% · " + st.items.length + " 个元素";
      }
      renderElementToolbar();
      return;
    }

    // Single-element proportional resize
    const sb = st.startBox;
    const sw = Math.max(1.0, sb[2] - sb[0]);
    const sh = Math.max(1.0, sb[3] - sb[1]);
    const h = st.handle;
    const sx = (h === 'nw' || h === 'sw') ? -1 : 1;
    const sy = (h === 'nw' || h === 'ne') ? -1 : 1;
    const ax = sx < 0 ? sb[2] : sb[0];
    const ay = sy < 0 ? sb[3] : sb[1];
    const cx = (sx < 0 ? sb[0] : sb[2]) + dxPageMm;
    const cy = (sy < 0 ? sb[1] : sb[3]) + dyPageMm;
    const vx = sx * sw, vy = sy * sh;
    const denom = Math.max(1e-6, vx * vx + vy * vy);
    const ratio = Math.max(0.15, Math.min(8.0, ((cx - ax) * vx + (cy - ay) * vy) / denom));
    const newScale = Math.max(0.15, Math.min(8.0, Math.round(st.startScale * ratio * 10000) / 10000));
    const actualRatio = newScale / Math.max(1e-6, st.startScale);
    const newW = sw * actualRatio;
    const newH = sh * actualRatio;
    const newX0 = sx < 0 ? (ax - newW) : ax;
    const newY0 = sy < 0 ? (ay - newH) : ay;
    const newDx = Math.round((newX0 - st.origBox[0]) * 100) / 100;
    const newDy = Math.round((newY0 - st.origBox[1]) * 100) / 100;
    setElemDraft(st.id, {scale: newScale, dx_mm: newDx, dy_mm: newDy});

    const d = elemDraft(st.el);
    const disp = boxToDisplayMm(elemCurrentPageBox(st.el));
    if (st.boxEl){
      st.boxEl.style.left = (disp[0] / st.pw * 100).toFixed(3) + "%";
      st.boxEl.style.top = (disp[1] / st.ph * 100).toFixed(3) + "%";
      st.boxEl.style.width = (Math.max(1.2, disp[2] - disp[0]) / st.pw * 100).toFixed(3) + "%";
      st.boxEl.style.height = (Math.max(1.2, disp[3] - disp[1]) / st.ph * 100).toFixed(3) + "%";
      const txt = st.boxEl.querySelector('.elem-tag-txt');
      if (txt) txt.textContent = elemTagText(st.el, d);
    }
    renderElementToolbar();
  }

  function elemPointerUp(event){
    if (!ELEM_DRAG || event.pointerId !== ELEM_DRAG.pointerId) return;
    const st = ELEM_DRAG;
    ELEM_DRAG = null;
    if (st.boxEl) st.boxEl.classList.remove('dragging');
    const ov = $('elemOverlay');
    if (ov && ov.releasePointerCapture){
      try { ov.releasePointerCapture(event.pointerId); } catch (e) {}
    }
    if (st.mode === 'marquee'){
      if (st.marqueeEl && st.marqueeEl.parentNode) st.marqueeEl.parentNode.removeChild(st.marqueeEl);
      if (st.moved){
        setElemSelection(st.hitIds || st.baseSelection || []);
      } else if (!st.additive){
        setElemSelection([]);
      }
      return;
    }
    if (st.moved && $('elemAutoApply') && $('elemAutoApply').checked){
      submitElementOverrides(buildElementOverridesPayload());
    } else {
      renderElementOverlay();
    }
  }

  function buildElementOverridesPayload(){
    const payload = {};
    PAGE_ELEMENTS.forEach(function(el){
      const d = elemDraft(el);
      const entry = {};
      if (!d.enabled) entry.enabled = false;
      if (Number.isFinite(d.scale) && d.scale > 0 && Math.abs(d.scale - 1.0) > 1e-3){
        entry.scale = Number(d.scale.toFixed(4));
      }
      if (Math.abs(d.dx_mm) > 1e-3) entry.dx_mm = Number(d.dx_mm.toFixed(3));
      if (Math.abs(d.dy_mm) > 1e-3) entry.dy_mm = Number(d.dy_mm.toFixed(3));
      if (el.kind === 'text'){
        const origText = el.original_text !== undefined ? String(el.original_text) : String(el.text || "");
        if (d.text !== origText) entry.text = d.text;
      }
      if (Object.keys(entry).length){
        payload[el.id] = entry;
      }
    });
    return payload;
  }

  async function submitElementOverrides(overrides, okPrefix){
    if (!CURRENT_JOB || !selected.length || ELEM_BUSY) return;
    ELEM_BUSY = true;
    const applyBtn = $('elemApply');
    const resetBtn = $('elemReset');
    if (applyBtn) applyBtn.disabled = true;
    if (resetBtn) resetBtn.disabled = true;
    try {
      const page = selected[pageIndex];
      const data = await api('/api/job/update_elements', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          job_id: CURRENT_JOB,
          page: page.page,
          overrides: overrides,
          page_origin: $('pageOrigin') ? $('pageOrigin').value : "top_left",
          origin_reference: originRefValue(),
          content_scale: contentScaleValue(),
          flip_x: $('flipX').checked,
          flip_y: $('flipY').checked,
          swap_xy: $('swapXY').checked,
          z_up: parseFloat($('zUp').value),
          z_down: parseFloat($('zDown').value),
          z_speed: parseFloat($('zSpeed').value),
          feed_rate: parseFloat($('feedRate').value),
          rapid_rate: parseFloat($('rapidRate').value),
          dwell_down_sec: parseFloat($('dwellDown').value)
        })
      });
      if (data.page_data){
        selected[pageIndex] = data.page_data;
      }
      PAGE_ELEMENTS = data.elements || PAGE_ELEMENTS;
      syncElemOverridesFromServer(PAGE_ELEMENTS);
      LIVE_TRACE = null;
      renderPage();
      setMsg(okPrefix || data.message || "元素修改已生效，当前页预览与 G-code 已更新。", "ok");
    } catch (err) {
      setMsg("元素修改失败：" + err.message, "err");
    } finally {
      ELEM_BUSY = false;
      if (applyBtn) applyBtn.disabled = false;
      if (resetBtn) resetBtn.disabled = false;
    }
  }

  // -----------------------------------------------------------------
  // Milestone 7: live G-code writing trace canvas
  // -----------------------------------------------------------------
  function liveQueryString(){
    const currentJob = (DEV_STATE && DEV_STATE.current_job_id) || "";
    // Follow the sender while it is writing the same job (including automatic
    // page changes in a batch).  Only an explicitly different historical job
    // pins the query to job_id + page.
    if (!LIVE_JOB_ID || LIVE_JOB_ID === currentJob) return "";
    let query = "?job_id=" + encodeURIComponent(LIVE_JOB_ID);
    if (LIVE_PAGE !== null && LIVE_PAGE !== undefined && LIVE_PAGE !== ""){
      query += "&page=" + encodeURIComponent(LIVE_PAGE);
    }
    return query;
  }

  function setLiveOpen(open){
    // 实时进度常驻设备页第三列，不再折叠；open=true 时把它滚进视野。
    const strip = $('liveStrip');
    if (open && strip && strip.scrollIntoView) {
      strip.scrollIntoView({behavior: 'smooth', block: 'nearest'});
    }
    if (!open) { LIVE_ON = false; stopLivePolling(); }
  }

  function openLiveView(jobId, page){
    LIVE_JOB_ID = jobId || "";
    LIVE_PAGE = (page === undefined ? null : page);
    LIVE_TRACE = null;
    LIVE_ON = true;
    if (window.setView) window.setView("device");
    setLiveOpen(true);
    renderLiveView();
  }

  let LIVE_POLL_TIMER = 0;
  function stopLivePolling(){
    if (LIVE_POLL_TIMER){ clearTimeout(LIVE_POLL_TIMER); LIVE_POLL_TIMER = 0; }
  }

  function scheduleLivePolling(){
    stopLivePolling();
    if (!LIVE_ON) return;
    const running = !!(
      (DEV_STATE && DEV_STATE.status === "RUNNING") ||
      (LIVE_TRACE && LIVE_TRACE.status === "RUNNING")
    );
    LIVE_POLL_TIMER = setTimeout(async function(){
      LIVE_POLL_TIMER = 0;
      await refreshLiveTrace();
      scheduleLivePolling();
    }, running ? 250 : 1000);
  }

  async function refreshLiveTrace(){
    if (LIVE_FETCHING) return;
    LIVE_FETCHING = true;
    try {
      const data = await devApi('/api/device/live_trace' + liveQueryString());
      LIVE_TRACE = data;
      if (viewName === 'live'){
        drawLiveTrace();
        updateLiveHud();
      }
    } catch (err) {
      if (viewName === 'live'){
        const msg = $('liveMsg');
        if (msg){
          msg.style.display = 'block';
          msg.textContent = "实时字迹等待中：" + err.message +
            "（发送当前页或校准卡后自动开始）";
        }
      }
    } finally {
      LIVE_FETCHING = false;
    }
  }

  function liveCanvasMetrics(){
    const box = $('viewbox');
    const data = LIVE_TRACE;
    const widthMm = data ? Number(data.width_mm) || 210 : 210;
    const heightMm = data ? Number(data.height_mm) || 297 : 297;
    const availableWidth = Math.max(280, (box && box.clientWidth ? box.clientWidth : 900) - 44);
    const availableHeight = Math.max(300, Math.min(window.innerHeight * 0.72, 900));
    const scale = Math.min(availableWidth / widthMm, availableHeight / heightMm);
    return {
      widthMm: widthMm, heightMm: heightMm, scale: scale,
      width: Math.max(1, Math.round(widthMm * scale)),
      height: Math.max(1, Math.round(heightMm * scale))
    };
  }

  function ensureLiveImage(){
    if (!BG_HAS_BACKGROUND || !BG_STATE.enabled || !BG_STATE.url) return;
    if (LIVE_IMAGE_URL === BG_STATE.url && LIVE_IMAGE) return;
    LIVE_IMAGE_URL = BG_STATE.url;
    const image = new Image();
    image.onload = function(){ if (viewName === 'live') drawLiveTrace(); };
    image.src = BG_STATE.url;
    LIVE_IMAGE = image;
  }

  function drawLiveOriginCrosshair(ctx, m, origin, originPageXY){
    // The machine work-zero (G92 X0 Y0) is either one physical paper corner or
    // one ink-bounds corner (when origin_reference === "ink_bounds").
    const key = String(origin || "top_left").toLowerCase();
    const right = key === "top_right" || key === "bottom_right";
    const bottom = key === "bottom_left" || key === "bottom_right";
    let cx = right ? m.width : 0;
    let cy = bottom ? m.height : 0;
    if (Array.isArray(originPageXY) && originPageXY.length >= 2 &&
        Number.isFinite(Number(originPageXY[0])) && Number.isFinite(Number(originPageXY[1]))){
      cx = Math.max(0, Math.min(m.width, Number(originPageXY[0]) * m.scale));
      cy = Math.max(0, Math.min(m.height, Number(originPageXY[1]) * m.scale));
    }
    const arm = Math.max(24, Math.min(52, m.scale * 7));
    const x0 = Math.max(0, cx - arm), x1 = Math.min(m.width, cx + arm);
    const y0 = Math.max(0, cy - arm), y1 = Math.min(m.height, cy + arm);
    ctx.save();
    ctx.lineCap = "round";
    // White halo keeps the marker visible on top of ink and backgrounds.
    ctx.strokeStyle = "rgba(255,255,255,.95)";
    ctx.lineWidth = 7;
    ctx.beginPath();
    ctx.moveTo(x0, cy); ctx.lineTo(x1, cy);
    ctx.moveTo(cx, y0); ctx.lineTo(cx, y1);
    ctx.stroke();
    ctx.strokeStyle = "#d61e1e";
    ctx.lineWidth = 3;
    ctx.beginPath();
    ctx.moveTo(x0, cy); ctx.lineTo(x1, cy);
    ctx.moveTo(cx, y0); ctx.lineTo(cx, y1);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(cx, cy, 5.5, 0, Math.PI * 2);
    ctx.fillStyle = "#ffffff";
    ctx.fill();
    ctx.strokeStyle = "#d61e1e";
    ctx.lineWidth = 2.2;
    ctx.stroke();
    // Label points towards the page interior, then is clamped inside the canvas.
    const label = "ORIGIN (0,0)";
    ctx.font = "bold 14px 'Microsoft YaHei', Arial, sans-serif";
    const tw = ctx.measureText(label).width;
    const pad = 7, bw = tw + pad * 2, bh = 22;
    let lx = right ? cx - arm - 10 - bw : cx + arm + 10;
    let ly = bottom ? cy - arm - 10 - bh : cy + arm + 10;
    lx = Math.max(3, Math.min(m.width - bw - 3, lx));
    ly = Math.max(3, Math.min(m.height - bh - 3, ly));
    ctx.fillStyle = "rgba(255,255,255,.94)";
    ctx.fillRect(lx, ly, bw, bh);
    ctx.strokeStyle = "#d61e1e";
    ctx.lineWidth = 1.5;
    ctx.strokeRect(lx + 0.75, ly + 0.75, bw - 1.5, bh - 1.5);
    ctx.fillStyle = "#b41616";
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillText(label, lx + pad, ly + bh / 2 + 0.5);
    ctx.restore();
  }

  function drawLiveTrace(){
    const canvas = $('liveCanvas');
    if (!canvas) return;
    const m = liveCanvasMetrics();
    const dpr = Math.max(1, Math.min(3, window.devicePixelRatio || 1));
    canvas.width = Math.round(m.width * dpr);
    canvas.height = Math.round(m.height * dpr);
    canvas.style.width = m.width + "px";
    canvas.style.height = m.height + "px";
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, m.width, m.height);
    // White paper.
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, m.width, m.height);

    // Optional screen-only custom background (same scale/offset as the preview).
    ensureLiveImage();
    if (BG_HAS_BACKGROUND && BG_STATE.enabled && LIVE_IMAGE && LIVE_IMAGE.complete &&
        LIVE_IMAGE.naturalWidth){
      const baseW = m.width;
      const baseH = baseW * (LIVE_IMAGE.naturalHeight / LIVE_IMAGE.naturalWidth);
      const bgW = baseW * (Number(BG_STATE.scale_x) || 1);
      const bgH = baseH * (Number(BG_STATE.scale_y) || 1);
      const centerX = m.width / 2 + (Number(BG_STATE.offset_x_mm) || 0) * m.scale;
      const centerY = m.height / 2 + (Number(BG_STATE.offset_y_mm) || 0) * m.scale;
      ctx.save();
      ctx.globalAlpha = Math.max(0, Math.min(1, Number(BG_STATE.opacity) || 0.55));
      ctx.drawImage(LIVE_IMAGE, centerX - bgW / 2, centerY - bgH / 2, bgW, bgH);
      ctx.restore();
    }

    // Paper grid: 10 mm minor, 50 mm major.
    ctx.lineWidth = 1;
    for (let x = 0; x <= m.widthMm + 0.001; x += 10){
      const px = x * m.scale;
      ctx.strokeStyle = (Math.round(x) % 50 === 0) ? "rgba(70,100,140,.20)" : "rgba(70,100,140,.08)";
      ctx.beginPath(); ctx.moveTo(px, 0); ctx.lineTo(px, m.height); ctx.stroke();
    }
    for (let y = 0; y <= m.heightMm + 0.001; y += 10){
      const py = y * m.scale;
      ctx.strokeStyle = (Math.round(y) % 50 === 0) ? "rgba(70,100,140,.20)" : "rgba(70,100,140,.08)";
      ctx.beginPath(); ctx.moveTo(0, py); ctx.lineTo(m.width, py); ctx.stroke();
    }

    // Machine origin (0,0): jumps to the selected paper corner on every remap.
    // Prefer the sent page's actual mapping, fall back to the live selector.
    const originCorner = (LIVE_TRACE && LIVE_TRACE.page_origin) ||
      ($('pageOrigin') ? $('pageOrigin').value : "top_left");
    const originXY = (LIVE_TRACE && Array.isArray(LIVE_TRACE.origin_page_xy))
      ? LIVE_TRACE.origin_page_xy : null;
    drawLiveOriginCrosshair(ctx, m, originCorner, originXY);

    if (!LIVE_TRACE) return;
    const data = LIVE_TRACE;
    const currentLine = Number(data.current_source_line) || 0;
    const segments = data.segments || [];

    // Ink bounding box (green dashed).
    const ink = data.ink_bounds || {};
    if (Number.isFinite(Number(ink.min_x)) && Number(ink.max_x) > Number(ink.min_x)){
      const x0 = Number(ink.min_x) * m.scale;
      const x1 = Number(ink.max_x) * m.scale;
      const y0 = Number(ink.min_y) * m.scale;
      const y1 = Number(ink.max_y) * m.scale;
      ctx.save();
      ctx.strokeStyle = "#18a058";
      ctx.lineWidth = 1.5;
      ctx.setLineDash([6, 5]);
      ctx.strokeRect(x0, y0, x1 - x0, y1 - y0);
      ctx.setLineDash([]);
      ctx.fillStyle = "rgba(24,160,88,.06)";
      ctx.fillRect(x0, y0, x1 - x0, y1 - y0);
      ctx.restore();
    }

    function lineOf(seg){ return Number(seg[5]) || 0; }
    function isDown(seg){ return !!seg[4]; }

    // Not-written ink: faint grey outline of the whole page.
    ctx.lineWidth = 1;
    ctx.strokeStyle = "rgba(90,105,125,.22)";
    ctx.beginPath();
    for (let i = 0; i < segments.length; i++){
      const seg = segments[i];
      if (!isDown(seg) || lineOf(seg) <= currentLine) continue;
      ctx.moveTo(seg[0] * m.scale, seg[1] * m.scale);
      ctx.lineTo(seg[2] * m.scale, seg[3] * m.scale);
    }
    ctx.stroke();

    // Written ink: deep blue.
    ctx.lineWidth = 1.7;
    ctx.lineCap = "round";
    ctx.strokeStyle = "#123f8f";
    ctx.beginPath();
    for (let i = 0; i < segments.length; i++){
      const seg = segments[i];
      if (!isDown(seg) || lineOf(seg) > currentLine) continue;
      ctx.moveTo(seg[0] * m.scale, seg[1] * m.scale);
      ctx.lineTo(seg[2] * m.scale, seg[3] * m.scale);
    }
    ctx.stroke();

    // Current stroke(s): bright red.
    ctx.lineWidth = 2.6;
    ctx.strokeStyle = "#ff3b30";
    ctx.beginPath();
    for (let i = 0; i < segments.length; i++){
      const seg = segments[i];
      if (!isDown(seg) || lineOf(seg) !== currentLine) continue;
      ctx.moveTo(seg[0] * m.scale, seg[1] * m.scale);
      ctx.lineTo(seg[2] * m.scale, seg[3] * m.scale);
    }
    ctx.stroke();

    // Pen tip crosshair.
    const xy = data.live_page_xy || [];
    const px = Number(xy[0]);
    const py = Number(xy[1]);
    if (Number.isFinite(px) && Number.isFinite(py)){
      const cx = px * m.scale;
      const cy = py * m.scale;
      if (data.pen_is_down){
        ctx.beginPath();
        ctx.fillStyle = "#e11900";
        ctx.arc(cx, cy, 4.8, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = "rgba(225,25,0,.35)";
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.arc(cx, cy, 8.5, 0, Math.PI * 2);
        ctx.stroke();
      } else {
        // Pen-up travel: hollow circle + faded red dashed travel line.
        ctx.save();
        ctx.setLineDash([4, 4]);
        ctx.strokeStyle = "rgba(255,59,48,.55)";
        ctx.lineWidth = 1.3;
        ctx.beginPath();
        let travelStart = null;
        for (let i = 0; i < segments.length; i++){
          const seg = segments[i];
          if (lineOf(seg) === currentLine && !isDown(seg)){
            travelStart = [seg[0] * m.scale, seg[1] * m.scale];
          }
        }
        if (travelStart){
          ctx.moveTo(travelStart[0], travelStart[1]);
          ctx.lineTo(cx, cy);
          ctx.stroke();
        }
        ctx.restore();
        ctx.beginPath();
        ctx.fillStyle = "#ffffff";
        ctx.arc(cx, cy, 4.8, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = "#ff3b30";
        ctx.lineWidth = 2;
        ctx.stroke();
      }
    }
  }

  function updateLiveHud(){
    const hud = $('liveHud');
    if (!hud) return;
    const data = LIVE_TRACE;
    if (!data){
      hud.innerHTML = "<span class='live-dot'></span><b>实时写字进度</b><span>等待发送…</span>";
      return;
    }
    const pageNo = Math.max(1, (Number(data.current_page_index) || 0) + 1);
    const totalPages = Math.max(1, Number(data.total_pages) || 1);
    const pct = Math.max(0, Math.min(100, Number(data.progress_pct) || 0));
    const line = Number(data.current_source_line) || 0;
    const totalLines = Number(data.total_source_lines) || 0;
    const xy = data.live_page_xy || [0, 0];
    const pen = data.pen_is_down ? "落笔" : "抬笔";
    const cmd = String(data.current_command || "").slice(0, 46);
    hud.innerHTML =
      "<span class='live-dot'></span><b>第 " + pageNo + "/" + totalPages + " 页</b>" +
      "<span>已写 <b>" + pct.toFixed(1) + "%</b></span>" +
      "<span>行 <b>" + line + "/" + totalLines + "</b></span>" +
      "<span>笔尖 (<b>" + Number(xy[0] || 0).toFixed(1) + ", " +
      Number(xy[1] || 0).toFixed(1) + " mm</b>)</span>" +
      "<span>" + pen + "</span>" +
      (cmd ? "<span>当前指令 <code>" + escHtml(cmd) + "</code></span>" : "");
  }

  function renderLiveView(){
    const box = $('liveBox');
    if (!box) return;
    LIVE_ON = true;
    const sm = $('liveStripMsg');
    if (sm) sm.textContent = "正在读取轨迹…";
    box.innerHTML =
      "<div class='live-wrap'>" +
        "<div class='live-hud' id='liveHud'>" +
          "<span class='live-dot'></span><b>实时写字进度</b><span>正在读取轨迹…</span>" +
        "</div>" +
        "<div class='live-canvas-box' id='liveCanvasBox'><canvas id='liveCanvas'></canvas></div>" +
        "<div class='live-legend'>" +
          "<span><i style='border-color:#123f8f'></i>已写笔画（深蓝）</span>" +
          "<span><i style='border-color:#ff3b30'></i>当前笔画 / 笔尖</span>" +
          "<span><i style='border-color:rgba(90,105,125,.45)'></i>未写笔画（淡灰）</span>" +
          "<span><i style='border-color:#18a058;border-top-style:dashed'></i>文字紧致边界 ink_bounds</span>" +
          "<span><i style='border-color:#d61e1e'></i>机器原点 ORIGIN (0,0)</span>" +
        "</div>" +
        "<div class='live-msg' id='liveMsg' style='display:none'></div>" +
      "</div>";
    updateLiveHud();
    drawLiveTrace();
    requestAnimationFrame(drawLiveTrace);
    refreshLiveTrace().then(scheduleLivePolling);
  }

  function renderView(){
    stopLivePolling();
    const page = selected[pageIndex];
    if (!page) return;
    const files = page.files;
    $('viewTabs').querySelectorAll('.viewtab').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.view === viewName);
    });
    const box = $('viewbox');
    if (viewName === 'html'){
      box.innerHTML = "<iframe title='G-code 书写回放' src='" + files.html + "'></iframe>";
    } else {
      const src = files[viewName];
      const label = {paper:"纸面成稿图",overlay:"原 PDF 叠合图",toolpath:"刀路诊断图"}[viewName] || "";
      const showBg = BG_HAS_BACKGROUND && !!BG_STATE.enabled;
      const bgImg = BG_HAS_BACKGROUND
        ? "<img class='bg-layer' alt='自定义背景' draggable='false' src='" +
          escAttr(BG_STATE.url) + "'>"
        : "";
      const bgBox = BG_HAS_BACKGROUND
        ? '<div class="bg-box" id="bgBox">' +
          '<span class="bg-handle" data-handle="n"></span>' +
          '<span class="bg-handle" data-handle="s"></span>' +
          '<span class="bg-handle" data-handle="e"></span>' +
          '<span class="bg-handle" data-handle="w"></span>' +
          '<span class="bg-handle" data-handle="ne"></span>' +
          '<span class="bg-handle" data-handle="nw"></span>' +
          '<span class="bg-handle" data-handle="se"></span>' +
          '<span class="bg-handle" data-handle="sw"></span>' +
          '</div>'
        : "";
      box.innerHTML =
        "<div class='paper-stage" + (showBg ? " bg-composite" : "") + (ELEM_PICK_MODE ? " elem-pick" : "") + "' id='paperStage'>" +
        bgImg +
        bgBox +
        "<img class='gcode-layer' alt='" + escAttr(label) + "' draggable='false' src='" +
        escAttr(src) + "'>" +
        "<div class='elem-overlay' id='elemOverlay'></div>" +
        "</div>";
      const stage = $('paperStage');
      const elemOv = $('elemOverlay');
      if (elemOv){
        elemOv.addEventListener('pointerdown', elemPointerDown);
        elemOv.addEventListener('pointermove', elemPointerMove);
        elemOv.addEventListener('pointerup', elemPointerUp);
        elemOv.addEventListener('pointercancel', elemPointerUp);
      }
      stage.addEventListener('pointerdown', bgPointerDown);
      stage.addEventListener('pointermove', bgPointerMove);
      stage.addEventListener('pointerup', bgPointerUp);
      stage.addEventListener('pointercancel', bgPointerUp);
      stage.addEventListener('wheel', bgWheel, {passive:false});
      stage.addEventListener('click', function(event){
        if (ELEM_PICK_MODE || BG_DRAG_MODE || !BG_PICK_MODE) return;
        if (viewName !== 'overlay' || MODE !== 'pdf') return;
        const currentPage = selected[pageIndex];
        const rect = stage.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        const x = (event.clientX - rect.left) / rect.width * currentPage.width_mm;
        const y = (event.clientY - rect.top) / rect.height * currentPage.height_mm;
        if (!OVERLAYS.length) addOverlay();
        ACTIVE_OVERLAY = Math.min(ACTIVE_OVERLAY, OVERLAYS.length - 1);
        const item = OVERLAYS[ACTIVE_OVERLAY];
        item.page = currentPage.page;
        item.x_mm = Math.round(Math.max(0, Math.min(currentPage.width_mm, x)) * 10) / 10;
        item.y_mm = Math.round(Math.max(0, Math.min(currentPage.height_mm, y)) * 10) / 10;
        renderOverlays();
        setMsg("已填入第 " + currentPage.page + " 页坐标 X=" + item.x_mm.toFixed(1) +
          " mm, Y=" + item.y_mm.toFixed(1) + " mm", "ok");
      });
      fitPaperStage();
      renderElementOverlay();
    }
    if (BG_HAS_BACKGROUND){
      if (bgAspectMismatch()){
        BG_ASPECT_WARNING = "尺寸比例与纸张不同，可用 X/Y 独立拉伸或拖动 8 个手柄对齐。";
      } else if (BG_ASPECT_WARNING.indexOf("尺寸比例") === 0){
        BG_ASPECT_WARNING = "";
      }
    }
    updateBgUI();
  }

  function renderStats(stats){
    const ink = stats.ink_bounds || {};
    const inkText = (ink && ink.width_mm !== undefined)
      ? Number(ink.width_mm).toFixed(2) + " × " + Number(ink.height_mm).toFixed(2) + " mm"
      : "—";
    const items = [
      ["文字边界 (ink_bounds)", inkText],
      ["落笔长度", stats.pen_down_mm.toFixed(2) + " mm"],
      ["空跑长度", stats.travel_mm.toFixed(2) + " mm"],
      ["抬笔次数", String(stats.pen_lift_count)],
      ["预计耗时", fmtTime(stats.estimated_time_sec)],
      ["落笔段 / 空跑段", stats.pen_down_segments + " / " + stats.travel_segments],
      ["落笔阈值", stats.z_down_threshold.toFixed(3) + " mm"],
      ["纸张范围", stats.bounds_xy.min_x.toFixed(1) + "," + stats.bounds_xy.min_y.toFixed(1) +
        " → " + stats.bounds_xy.max_x.toFixed(1) + "," + stats.bounds_xy.max_y.toFixed(1) + " mm"],
      ["轴向状态", stats.axis_status || axisStatus()],
      ["Z 范围", stats.bounds_z.min_z.toFixed(2) + " … " + stats.bounds_z.max_z.toFixed(2) + " mm"]
    ];
    $('statgrid').innerHTML = items.map((it) =>
      "<div class='stat'><div class='k'>" + it[0] + "</div><div class='v'>" + it[1] + "</div></div>"
    ).join("");
  }

  $('viewTabs').querySelectorAll('.viewtab').forEach((btn) => btn.addEventListener('click', () => {
    viewName = btn.dataset.view;
    renderView();
  }));

  $('generate').addEventListener('click', function(){ generate({ directPrint: false }); });
  (function(){
    /* 原样直打（不换字体）：与“生成并仿真预览”共用转换通道，仅 direct_print 不同。 */
    const tbDirect = $('tbDirectPrint');
    if (!tbDirect) return;
    tbDirect.addEventListener('click', function(){
      if (CONVERT_BUSY) return;
      if (MODE === 'text'){
        setMsg("“原样直打（不换字体）”只作用于 PDF / DOCX 导入：请先切回“PDF / DOCX 导入”模式。", "err");
        return;
      }
      generate({ directPrint: true });
    });
  })();
  $('calibrate').addEventListener('click', async function(){
    setMsg('');
    showLoading(true);
    try {
      const fd = new FormData();
      fd.append('z_up', $('zUp').value);
      fd.append('z_down', $('zDown').value);
      fd.append('z_speed', $('zSpeed').value);
      fd.append('feed_rate', $('feedRate').value);
    fd.append('rapid_rate', $('rapidRate').value);
      fd.append('dwell_down_sec', $('dwellDown').value);
      fd.append('flip_x', $('flipX').checked ? 'true' : 'false');
      fd.append('flip_y', $('flipY').checked ? 'true' : 'false');
      fd.append('swap_xy', $('swapXY').checked ? 'true' : 'false');
      fd.append('page_origin', $('pageOrigin') ? $('pageOrigin').value : 'top_left');
      fd.append('origin_reference', originRefValue());
      fd.append('content_scale', String(contentScaleValue()));
      const data = await api('/api/calibrate', {method:'POST', body:fd});
      const win = window.open(data.files.html, '_blank');
      if (!win){
        setMsg("校准卡已生成（浏览器拦截了新窗口）：" + data.files.html, "ok");
      } else {
        setMsg("校准卡已生成：60 × 60 mm，含 4 组 G4 延时与示范汉字。", "ok");
      }
    } catch (err) {
      setMsg("校准卡生成失败：" + err.message, "err");
    } finally {
      showLoading(false);
    }
  });

  // -----------------------------------------------------------------
  // Milestone 4: USB device console
  // -----------------------------------------------------------------
  const DEV_LABELS = {
    DISCONNECTED: "未连接", IDLE: "空闲", RUNNING: "运行中", PAUSED: "已暂停",
    WAITING_PAPER: "等待换纸", STOPPED: "已停止", ERROR: "错误"
  };

  function escHtml(value){
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  async function devApi(path, body){
    const options = body === undefined ? {} : {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body)
    };
    const res = await fetch(path, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || ("HTTP " + res.status));
    return data;
  }

  function devReply(text){
    $('devCmdReply').textContent = text || "";
  }

  function renderDevice(state){
    if (!state) return;
    DEV_STATE = state;
    const status = state.status || "DISCONNECTED";
    const connected = !!state.connected;
    const active = status === "RUNNING" || status === "PAUSED" || status === "WAITING_PAPER";

    const badge = $('devBadge');
    badge.textContent = (connected ? (state.port || "已连接") + " · " : "") +
      (DEV_LABELS[status] || status);
    const liveTab = document.querySelector(".viewtab[data-view='live']");
    if (liveTab) liveTab.classList.toggle("writing", status === "RUNNING");
    let badgeClass = "devbadge";
    if (status === "ERROR") badgeClass += " err";
    else if (active) badgeClass += " busy";
    else if (connected) badgeClass += " on";
    badge.className = badgeClass;

    // Axis mapping is live-editable except mid-job; the backend also returns
    // 409 for a RUNNING job, this just prevents a pointless round-trip.
    const axesLocked = status === "RUNNING";
    ['flipX', 'flipY', 'swapXY', 'pageOrigin', 'originReference'].forEach(function(id){
      if ($(id)) $(id).disabled = axesLocked;
    });
    if (state.axes) {
      $('axesLiveHint').textContent = "实时轴向：" + axesText(state.axes) +
        (axesLocked ? " · 运行中不可翻转（暂停/急停后可改）" :
          " · 勾选即实时生效，无需断开串口");
    }

    $('devConnect').disabled = connected;
    $('devDisconnect').disabled = !connected;
    $('devRefresh').disabled = connected;
    $('devSendPage').disabled = !connected || active || !selected.length;
    $('devSendAll').disabled = !connected || active || !selected.length;
    $('devSendCal').disabled = !connected || active;
    $('devSendCmd').disabled = !connected;
    $('devPause').disabled = !connected || status !== "RUNNING";
    $('devResume').disabled = !connected || status !== "PAUSED";
    $('devNextPage').disabled = !connected || status !== "WAITING_PAPER";
    $('devEstop').disabled = !connected;

    const pct = Math.max(0, Math.min(100, Number(state.progress_pct || 0)));
    $('devProgressFill').style.width = pct.toFixed(2) + "%";
    const totalPages = Number(state.total_pages || 0);
    const pageNo = Number(state.current_page_index || -1) + 1;
    let progressLabel;
    if (status === "IDLE" && totalPages > 0 && pct >= 100) {
      progressLabel = "已完成 " + totalPages + " 页 · 100%";
    } else if (totalPages > 0) {
      progressLabel = "第 " + Math.max(1, pageNo) + "/" + totalPages + " 页 · " +
        pct.toFixed(1) + "% · 行 " + Number(state.current_line || 0) + "/" +
        Number(state.total_lines || 0);
    } else if (connected) {
      progressLabel = "已连接 · 空闲";
    } else {
      progressLabel = "未连接";
    }
    $('devProgressText').textContent = progressLabel;
    $('devTimeText').textContent = "已用 " + Number(state.elapsed_sec || 0).toFixed(1) +
      "s · 剩余 " + Number(state.eta_sec || 0).toFixed(1) + "s";

    $('devCurrentCmd').textContent = state.current_command ||
      (connected ? "空闲，等待发送指令" : "等待连接");

    const banner = $('devWaitBanner');
    if (status === "WAITING_PAPER") {
      banner.classList.add('on');
      $('devWaitText').textContent = state.waiting_message ||
        "本页已写完并回零，请换好纸后点击【继续写下一页】";
    } else {
      banner.classList.remove('on');
    }

    const pos = state.position || {};
    $('devMeta').innerHTML =
      "端口 " + escHtml(state.port || "-") + " · 波特率 " + escHtml(state.baudrate || "-") +
      "<br>Z up " + Number(state.machine_z_up || 0).toFixed(2) +
      " / down " + Number(state.machine_z_down || 0).toFixed(2) + " mm" +
      "<br>估算坐标 X " + Number(pos.x || 0).toFixed(2) +
      " · Y " + Number(pos.y || 0).toFixed(2) +
      " · Z " + Number(pos.z || 0).toFixed(2) + " mm";

    renderSpeedLive(state.speed);

    const logs = state.logs || [];
    const box = $('devLog');
    box.innerHTML = logs.slice(-70).map(function(item){
      const level = String(item.level || "info");
      return "<div class='ln " + escHtml(level) + "'>[" + escHtml(item.time || "") + "] " +
        escHtml(item.message || "") + "</div>";
    }).join("") || "<div class='ln'>暂无日志。</div>";
    box.scrollTop = box.scrollHeight;
  }

  async function pollDevice(){
    try {
      const data = await devApi('/api/device/status');
      renderDevice(data);
    } catch (err) {
      // The status poll must never disturb PDF conversion / preview work.
    }
    setTimeout(pollDevice, 700);
  }

  async function loadPorts(){
    try {
      const data = await devApi('/api/device/ports');
      DEV_PORTS = data.ports || [];
      const select = $('devPort');
      const previous = select.value;
      select.innerHTML = "";
      DEV_PORTS.forEach(function(item){
        const option = document.createElement('option');
        option.value = item.port;
        const prefix = item.is_mock ? "[仿真] " : (item.is_usb_serial ? "[USB推荐] " : "");
        option.textContent = prefix + item.port + " · " + (item.description || "");
        select.appendChild(option);
      });
      const pick = (previous && DEV_PORTS.some(function(p){ return p.port === previous; }))
        ? previous
        : (data.recommended || (DEV_PORTS[0] && DEV_PORTS[0].port) || "mock:grbl");
      select.value = pick;
      const chosen = DEV_PORTS.find(function(p){ return p.port === select.value; });
      $('devPortHint').textContent = chosen
        ? ((chosen.is_mock ? "无硬件仿真演练：" : (chosen.is_usb_serial ? "USB 串口推荐：" : "")) +
           (chosen.description || "") + (chosen.hwid ? " · " + chosen.hwid : ""))
        : "";
    } catch (err) {
      $('devPortHint').textContent = "串口读取失败：" + err.message;
    }
  }

  async function devPost(path, payload, successText){
    devReply("通信中…");
    try {
      const data = await devApi(path, payload);
      renderDevice(data);
      devReply(successText || data.message || "完成");
      return data;
    } catch (err) {
      devReply("失败：" + err.message);
      return null;
    }
  }

  // -----------------------------------------------------------------
  // Realtime unlimited speed console
  // -----------------------------------------------------------------
  const SPEED_FIELDS = [
    ["feed_rate", "spFeed"],
    ["rapid_rate", "spRapid"],
    ["z_speed", "spZ"],
    ["jog_speed", "spJog"],
    ["speed_scale", "spScale"]
  ];

  function collectSpeed(){
    const payload = {};
    SPEED_FIELDS.forEach(function(pair){
      const raw = ($(pair[1]).value || "").trim();
      if (!raw) return;
      const value = parseFloat(raw);
      if (!isFinite(value)) throw new Error(pair[0] + " 必须是有限正数");
      payload[pair[0]] = value;
    });
    return payload;
  }

  function applySpeedPreset(name){
    const preset = SPEED_PRESETS[name];
    if (!preset) return;
    // Fill both the generation form (④) and the unlimited live panel.  The
    // user can still freely edit any number afterwards -- no upper bound.
    $('feedRate').value = preset.feed;
    $('rapidRate').value = preset.rapid;
    $('spFeed').value = preset.feed;
    $('spRapid').value = preset.rapid;
    const label = name === "fine" ? "精细慢速" : (name === "turbo" ? "极速" : "标准快速");
    devReply("已填入" + label + "预设：feed=" + preset.feed + " / rapid=" + preset.rapid +
      " mm/min（可继续手动修改，无上限）");
  }

  function renderSpeedLive(speed){    if (!speed) return;
    const scale = Number(speed.speed_scale);
    const fmt = function(value){ return Number(value || 0).toFixed(3); };
    const effectiveFeed = (speed.override_feed_rate != null ? Number(speed.override_feed_rate) : Number(speed.feed_rate)) * (isFinite(scale) ? scale : 1);
    const effectiveRapid = (speed.override_rapid_rate != null ? Number(speed.override_rapid_rate) : Number(speed.rapid_rate)) * (isFinite(scale) ? scale : 1);
    const effectiveZ = (speed.override_z_speed != null ? Number(speed.override_z_speed) : Number(speed.z_speed)) * (isFinite(scale) ? scale : 1);
    const overrideText = [speed.override_feed_rate, speed.override_rapid_rate, speed.override_z_speed]
      .map(function(value){ return value == null ? "—" : fmt(value); }).join(", ");
    $('devSpeedLive').textContent =
      "实时速度：feed " + fmt(speed.feed_rate) + " · rapid " + fmt(speed.rapid_rate) +
      " · z " + fmt(speed.z_speed) + " · jog " + fmt(speed.jog_speed) +
      " · 倍率 " + (isFinite(scale) ? scale : 1).toFixed(3) + "x" +
      " → 下一行生效 feed " + fmt(effectiveFeed) + " / rapid " + fmt(effectiveRapid) +
      " / z " + fmt(effectiveZ) +
      " · override(" + overrideText + ")";
  }

  async function applySpeed(){
    let payload;
    try {
      payload = collectSpeed();
    } catch (err) {
      devReply("速度无效：" + err.message);
      return;
    }
    // A base value also becomes the absolute live override, so the very next
    // G-code line already uses the new F value even mid-job.
    if (payload.feed_rate != null) payload.override_feed_rate = payload.feed_rate;
    if (payload.rapid_rate != null) payload.override_rapid_rate = payload.rapid_rate;
    if (payload.z_speed != null) payload.override_z_speed = payload.z_speed;
    payload.clear_overrides = false;
    payload.persist = false;
    const data = await devPost('/api/device/speed', payload,
      "速度已实时生效（无限制），下一行 G-code 立即使用新 F 值");
    if (data && data.speed) renderSpeedLive(data.speed);
  }

  async function resetSpeedScale(){
    const data = await devPost('/api/device/speed', {
      speed_scale: 1.0,
      clear_overrides: true,
      persist: false
    }, "已重置实时倍率 1.0x 并清除绝对速度覆写");
    if (data && data.speed) renderSpeedLive(data.speed);
  }

  async function feedOverride(action){
    await devPost('/api/device/feed_override', {action: action},
      "已下发 GRBL 实时进给倍率字节：" + action);
  }

  async function devConnect(){
    const port = $('devPort').value;
    if (!port) { devReply("请选择串口。"); return; }
    devReply("正在连接 " + port + " …");
    try {
      const data = await devApi('/api/device/connect', {
        port: port,
        baudrate: parseInt($('devBaud').value, 10) || 115200,
        z_up: parseFloat($('zUp').value),
        z_down: parseFloat($('zDown').value),
        z_speed: parseFloat($('zSpeed').value),
        feed_rate: parseFloat($('feedRate').value),
        rapid_rate: parseFloat($('rapidRate').value),
        mock_delay_sec: parseFloat($('devMockDelay').value) || 0,
        flip_x: $('flipX').checked,
        flip_y: $('flipY').checked,
        swap_xy: $('swapXY').checked,
        page_origin: $('pageOrigin') ? $('pageOrigin').value : "top_left",
        origin_reference: originRefValue(),
        content_scale: contentScaleValue()
      });
      renderDevice(data);
      devReply("已连接 " + port + "。建议先点【测试抬笔】和 XY 点动确认方向。");
    } catch (err) {
      devReply("连接失败：" + err.message);
    }
  }

  function devJog(direction){
    const xy = parseFloat($('devStepXY').value) || 1;
    const z = parseFloat($('devStepZ').value) || 0.5;
    let dx = 0, dy = 0, dz = 0;
    if (direction === "x+") dx = xy;
    else if (direction === "x-") dx = -xy;
    else if (direction === "y+") dy = xy;
    else if (direction === "y-") dy = -xy;
    else if (direction === "z+") dz = z;
    else if (direction === "z-") dz = -z;
    return devPost('/api/device/jog', {dx: dx, dy: dy, dz: dz},
      "点动完成：X" + dx + " Y" + dy + " Z" + dz + " mm");
  }

  function devShortcut(name){
    if (name === "pen_up") return devPost('/api/device/pen', {action: "up"}, "测试抬笔完成");
    if (name === "pen_down") return devPost('/api/device/pen', {action: "down"}, "测试落笔完成");
    if (name === "zero") return devPost('/api/device/zero', {axes: "XYZ"}, "当前位置已设为 G92 原点 (XYZ)");
    if (name === "zero_z") return devPost('/api/device/zero', {axes: "Z"}, "当前高度已设为抬笔基准 Z0");
    if (name === "home") return devPost('/api/device/home', {}, "已抬笔回原点");
    if (name === "unlock") return devPost('/api/device/unlock', {}, "已发送 $X 解锁");
    if (name === "trace") {
      if (!CURRENT_JOB || !selected.length) {
        devReply("请先生成 PDF 预览页，再按当前页边界巡边。");
        return null;
      }
      return devPost('/api/device/trace_border',
        {job_id: CURRENT_JOB, page: selected[pageIndex].page}, "抬笔巡边完成");
    }
    return null;
  }

  $('devRefresh').addEventListener('click', loadPorts);
  $('devConnect').addEventListener('click', devConnect);
  $('devDisconnect').addEventListener('click', function(){
    devPost('/api/device/disconnect', {}, "串口已断开");
  });
  document.querySelectorAll('[data-jog]').forEach(function(button){
    button.addEventListener('click', function(){ devJog(button.dataset.jog); });
  });
  document.querySelectorAll('[data-devcmd]').forEach(function(button){
    button.addEventListener('click', function(){ devShortcut(button.dataset.devcmd); });
  });
  $('devSendPage').addEventListener('click', async function(){
    if (!selected.length) { devReply("请先生成预览页。"); return; }
    const autoZero = $('devAutoZero') ? $('devAutoZero').checked : true;
    const data = await devPost('/api/device/send', {
      job_id: CURRENT_JOB,
      pages: [selected[pageIndex].page],
      allow_out_of_bounds: false,
      auto_advance_pages: false,
      auto_zero_xyz: autoZero
    }, autoZero ? "已自动设当前位置为 XYZ 起始原点 (G92) 并开始发送当前预览页" : "已开始发送当前预览页");
    if (data){
      openLiveView(data.current_job_id || CURRENT_JOB,
        data.current_page_key !== undefined && data.current_page_key !== null
          ? data.current_page_key : selected[pageIndex].page);
    }
  });
  $('devSendAll').addEventListener('click', async function(){
    if (!selected.length) { devReply("请先生成预览页。"); return; }
    const autoZero = $('devAutoZero') ? $('devAutoZero').checked : true;
    const data = await devPost('/api/device/send', {
      job_id: CURRENT_JOB,
      pages: "all",
      allow_out_of_bounds: false,
      auto_advance_pages: false,
      auto_zero_xyz: autoZero
    }, autoZero ? "已自动设当前位置为 XYZ 原点 (G92) 并开始批量发送" : "已开始批量发送，写完一页会停在等待换纸");
    if (data){
      openLiveView(data.current_job_id || CURRENT_JOB,
        data.current_page_key !== undefined && data.current_page_key !== null
          ? data.current_page_key : (selected[0] && selected[0].page));
    }
  });
  $('devSendCal').addEventListener('click', async function(){
    const autoZero = $('devAutoZero') ? $('devAutoZero').checked : true;
    const data = await devPost('/api/device/send', {target: "calibration", auto_zero_xyz: autoZero},
      autoZero ? "已自动设 XYZ 原点 (G92) 并开始发送 60×60 校准卡" : "已开始发送 60×60 校准卡");
    if (data){
      openLiveView(data.current_job_id || data.job_id || "",
        data.current_page_key !== undefined && data.current_page_key !== null
          ? data.current_page_key : 1);
    }
  });
  $('devOpenLive').addEventListener('click', function(){
    openLiveView(LIVE_JOB_ID || (DEV_STATE && DEV_STATE.current_job_id) || "",
      LIVE_PAGE !== null ? LIVE_PAGE
        : ((DEV_STATE && DEV_STATE.current_page_key) || (selected[pageIndex] && selected[pageIndex].page) || null));
  });
  $('devPause').addEventListener('click', function(){
    devPost('/api/device/pause', {}, "已发送 ! 暂停");
  });
  $('devResume').addEventListener('click', function(){
    devPost('/api/device/resume', {}, "已发送 ~ 继续");
  });
  $('devNextPage').addEventListener('click', function(){
    devPost('/api/device/next_page', {}, "已确认换纸，继续下一页");
  });
  $('devEstop').addEventListener('click', function(){
    devPost('/api/device/estop', {}, "急停完成：已 Soft Reset、解锁并抬笔");
  });
  $('devSpeedApply').addEventListener('click', applySpeed);
  $('devSpeedReset').addEventListener('click', resetSpeedScale);
  document.querySelectorAll('[data-speed-preset]').forEach(function(button){
    button.addEventListener('click', function(){ applySpeedPreset(button.dataset.speedPreset); });
  });
  document.querySelectorAll('[data-feed-override]').forEach(function(button){
    button.addEventListener('click', function(){ feedOverride(button.dataset.feedOverride); });
  });
  $('devSendCmd').addEventListener('click', async function(){
    const command = $('devCommand').value.trim();
    if (!command) { devReply("请输入一行 G-code 或 $ 指令。"); return; }
    devReply("发送中…");
    try {
      const data = await devApi('/api/device/command', {command: command});
      const reply = data.reply && data.reply.responses ? data.reply.responses.join(" | ") : "";
      devReply("已发送 " + command + (reply ? " · GRBL: " + reply : ""));
      renderDevice(data);
    } catch (err) {
      devReply("发送失败：" + err.message);
    }
  });

  if ($('contentScalePct')){
    $('contentScalePct').addEventListener('input', function(){
      const v = parseFloat(this.value);
      if (Number.isFinite(v) && v > 0) setContentScalePct(v, true);
    });
    $('contentScalePct').addEventListener('change', function(){
      const v = parseFloat(this.value);
      if (!Number.isFinite(v) || v <= 0) setContentScalePct(100, true);
      else setContentScalePct(v, true);
    });
  }
  if ($('contentScaleRange')){
    $('contentScaleRange').addEventListener('input', function(){
      const v = parseFloat(this.value);
      if (Number.isFinite(v) && v > 0){
        if ($('contentScalePct')) $('contentScalePct').value = String(v);
        setContentScalePct(v, true);
      }
    });
  }
  document.querySelectorAll('[data-scale-preset]').forEach(function(btn){
    btn.addEventListener('click', function(){
      const pct = parseFloat(btn.dataset.scalePreset);
      if ($('contentScalePct')) $('contentScalePct').value = String(pct);
      setContentScalePct(pct, true);
    });
  });

  $('elemPickToggle').addEventListener('click', function(){
    setElemPickMode(!ELEM_PICK_MODE);
  });
  $('elemSelectTexts').addEventListener('click', function(){
    const showHidden = !!($('elemShowHidden') && $('elemShowHidden').checked);
    const ids = PAGE_ELEMENTS
      .filter(function(el){ return el.kind === 'text' && (elemDraft(el).enabled || showHidden); })
      .map(function(el){ return el.id; });
    if (!ELEM_PICK_MODE) setElemPickMode(true);
    setElemSelection(ids);
  });
  $('elemSelectAll').addEventListener('click', function(){
    const showHidden = !!($('elemShowHidden') && $('elemShowHidden').checked);
    const ids = PAGE_ELEMENTS
      .filter(function(el){ return elemDraft(el).enabled || showHidden; })
      .map(function(el){ return el.id; });
    if (!ELEM_PICK_MODE) setElemPickMode(true);
    setElemSelection(ids);
  });
  $('elemClearSel').addEventListener('click', function(){
    setElemSelection([]);
  });
  document.querySelectorAll('[data-batch-mul]').forEach(function(btn){
    btn.addEventListener('click', function(){
      const mul = parseFloat(btn.dataset.batchMul);
      if (Number.isFinite(mul) && mul > 0) batchScaleSelected('mul', mul);
    });
  });
  if ($('elemBatchScaleApply')){
    $('elemBatchScaleApply').addEventListener('click', function(){
      const pct = parseFloat($('elemBatchScalePct').value);
      if (!Number.isFinite(pct) || pct <= 0) return;
      batchScaleSelected('set', pct / 100);
    });
  }
  $('elemToggleHide').addEventListener('click', function(){
    const items = selectedElems();
    if (!items.length) return;
    const anyEnabled = items.some(function(e){ return elemDraft(e).enabled; });
    items.forEach(function(el){ setElemDraft(el.id, {enabled: !anyEnabled}); });
    renderElementToolbar();
    renderElementOverlay();
    if ($('elemAutoApply') && $('elemAutoApply').checked){
      submitElementOverrides(buildElementOverridesPayload());
    }
  });
  $('elemResetOne').addEventListener('click', function(){
    const items = selectedElems();
    if (!items.length) return;
    items.forEach(function(el){ delete ELEM_OVERRIDES[el.id]; });
    renderElementToolbar();
    renderElementOverlay();
    if ($('elemAutoApply') && $('elemAutoApply').checked){
      submitElementOverrides(
        buildElementOverridesPayload(),
        "已重置选中的 " + items.length + " 个元素为原始位置与大小。"
      );
    }
  });
  $('elemShowHidden').addEventListener('change', renderElementOverlay);
  $('elemApply').addEventListener('click', function(){
    submitElementOverrides(buildElementOverridesPayload());
  });
  $('elemReset').addEventListener('click', function(){
    ELEM_OVERRIDES = {};
    submitElementOverrides({}, "已重置当前页所有元素为原始位置与大小。");
  });
  document.addEventListener('keydown', function(event){
    if (!ELEM_PICK_MODE || !ELEM_SELECTED_IDS.length || CURRENT_JOB_KIND !== 'pdf') return;
    const tag = (event.target && event.target.tagName) ? event.target.tagName.toUpperCase() : "";
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
    if (event.key === 'Escape'){
      event.preventDefault();
      setElemSelection([]);
      return;
    }
    const items = selectedElems();
    if (!items.length) return;
    if (event.key === 'Delete' || event.key === 'Backspace'){
      event.preventDefault();
      const anyEnabled = items.some(function(e){ return elemDraft(e).enabled; });
      items.forEach(function(el){ setElemDraft(el.id, {enabled: !anyEnabled}); });
      renderElementToolbar();
      renderElementOverlay();
      if ($('elemAutoApply') && $('elemAutoApply').checked){
        submitElementOverrides(buildElementOverridesPayload());
      }
      return;
    }
    const step = event.shiftKey ? 2.0 : 0.5;
    let ddx = 0, ddy = 0;
    if (event.key === 'ArrowLeft') ddx = -step;
    else if (event.key === 'ArrowRight') ddx = step;
    else if (event.key === 'ArrowUp') ddy = -step;
    else if (event.key === 'ArrowDown') ddy = step;
    else return;
    event.preventDefault();
    items.forEach(function(el){
      const cur = elemDraft(el);
      setElemDraft(el.id, {
        dx_mm: Math.round((cur.dx_mm + ddx) * 100) / 100,
        dy_mm: Math.round((cur.dy_mm + ddy) * 100) / 100
      });
    });
    renderElementToolbar();
    renderElementOverlay();
    if ($('elemAutoApply') && $('elemAutoApply').checked){
      submitElementOverrides(buildElementOverridesPayload());
    }
  });

  loadFonts();
  loadMachineProfile();
  setSample(true);
  setMode('pdf');
  renderOverlays();
  updateTextStats();
  updateBgUI();
  loadBackground();
  loadPorts();
  pollDevice();

  // 机器设置弹出层（只做显示切换，所有输入仍在原位）
  (function initMachinePopover(){
    var wrap = $("tbMachineWrap"), btn = $("btnMachine"), pop = $("machinePop");
    if (!wrap || !btn || !pop) return;
    var close = $("machinePopClose");
    function setOpen(open){
      pop.hidden = !open;
      btn.setAttribute("aria-expanded", open ? "true" : "false");
      wrap.classList.toggle("open", open);
    }
    window.setMachinePopover = setOpen;
    btn.addEventListener("click", function(ev){
      ev.stopPropagation();
      setOpen(pop.hidden);
    });
    if (close) close.addEventListener("click", function(){ setOpen(false); btn.focus(); });
    document.addEventListener("click", function(ev){
      if (pop.hidden) return;
      if (!wrap.contains(ev.target)) setOpen(false);
    });
    document.addEventListener("keydown", function(ev){
      if (ev.key === "Escape" && !pop.hidden) setOpen(false);
    });
  })();


  // 悬浮控制条：急停 / 暂停 / 继续，可拖到任意位置
  (function initSpeedPopover(){
    var wrap = $("tbSpeedWrap"), btn = $("btnSpeed"), pop = $("speedPop");
    if (!wrap || !btn || !pop) return;
    var close = $("speedPopClose");
    // 第 5 轮：实时调速已移入设备页常驻列，弹层开关只保留空实现
    function setOpen(open){
      pop.hidden = false;
      btn.setAttribute("aria-expanded", "false");
      wrap.classList.remove("open");
    }
    btn.addEventListener("click", function(ev){ ev.stopPropagation(); setOpen(pop.hidden); });
    if (close) close.addEventListener("click", function(){ setOpen(false); btn.focus(); });
    document.addEventListener("click", function(ev){
      if (pop.hidden) return;
      if (!wrap.contains(ev.target)) setOpen(false);
    });
    document.addEventListener("keydown", function(ev){
      if (ev.key === "Escape" && !pop.hidden) setOpen(false);
    });
  })();

  (function initFloatPad(){
    var pad = $("floatPad"), head = $("fpHead");
    if (!pad || !head) return;
    var POS_KEY = "hybrid-float-pad-pos";
    function clamp(v, lo, hi){ return Math.max(lo, Math.min(hi, v)); }
    function place(x, y){
      var w = pad.offsetWidth || 196, h = pad.offsetHeight || 74;
      x = clamp(x, 8, Math.max(8, window.innerWidth - w - 8));
      y = clamp(y, 8, Math.max(8, window.innerHeight - h - 8));
      pad.style.left = x + "px";
      pad.style.top = y + "px";
      pad.style.right = "auto";
      pad.style.bottom = "auto";
    }
    try {
      var saved = JSON.parse(localStorage.getItem(POS_KEY) || "null");
      if (saved && typeof saved.x === "number") place(saved.x, saved.y);
    } catch (e) {}
    var drag = null;
    head.addEventListener("pointerdown", function(ev){
      if (ev.button !== 0) return;
      var r = pad.getBoundingClientRect();
      drag = {dx: ev.clientX - r.left, dy: ev.clientY - r.top};
      pad.classList.add("dragging");
      try { head.setPointerCapture(ev.pointerId); } catch (e) {}
      ev.preventDefault();
    });
    head.addEventListener("pointermove", function(ev){
      if (!drag) return;
      place(ev.clientX - drag.dx, ev.clientY - drag.dy);
    });
    function endDrag(){
      if (!drag) return;
      drag = null;
      pad.classList.remove("dragging");
      var r = pad.getBoundingClientRect();
      try { localStorage.setItem(POS_KEY, JSON.stringify({x: Math.round(r.left), y: Math.round(r.top)})); } catch (e) {}
    }
    head.addEventListener("pointerup", endDrag);
    head.addEventListener("pointercancel", endDrag);
    window.addEventListener("resize", function(){
      if (!pad.style.left) return;
      var r = pad.getBoundingClientRect();
      place(r.left, r.top);
    });
    [["fpEstop", "devEstop"], ["fpPause", "devPause"], ["fpResume", "devResume"]].forEach(function(pair){
      var dst = $(pair[0]), src2 = $(pair[1]);
      if (!dst || !src2) return;
      var sync = function(){
        if (pair[0] !== "fpEstop") dst.disabled = src2.disabled;
        if (src2.title) dst.title = src2.title;
      };
      sync();
      if (window.MutationObserver) new MutationObserver(sync).observe(src2, {attributes: true, attributeFilter: ["disabled"]});
      dst.addEventListener("click", function(){ if (!src2.disabled) src2.click(); });
    });
  })();
})();
</script>
<script>
(function(){
  "use strict";
  const q = (sel) => document.querySelector(sel);
  const viewConvert = document.getElementById("viewConvert");
  const viewDevice = document.getElementById("viewDevice");
  function setView(name){
    const dev = name === "device";
    if (viewConvert) viewConvert.hidden = dev;
    if (viewDevice) viewDevice.hidden = !dev;
    document.querySelectorAll("#viewSeg button").forEach((b) => {
      const on = b.dataset.view === name;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
  }
  window.setView = setView;

  // 主题：暗夜 / 白天（只影响样式，不改任何功能）
  var THEME_KEY = "hybrid-theme";
  function applyTheme(t) {
    document.documentElement.dataset.theme = t === "dark" ? "dark" : "light";
    var btn = document.getElementById("themeToggle");
    if (btn) {
      var dark = t === "dark";
      btn.setAttribute("aria-pressed", dark ? "true" : "false");
      btn.title = dark ? "切换到白天模式" : "切换到暗夜模式";
    }
  }
  (function initTheme() {
    var saved = null;
    try { saved = localStorage.getItem(THEME_KEY); } catch (e) {}
    if (saved !== "dark" && saved !== "light") {
      saved = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    }
    applyTheme(saved);
    var btn = document.getElementById("themeToggle");
    if (btn) btn.addEventListener("click", function () {
      var next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      try { localStorage.setItem(THEME_KEY, next); } catch (e) {}
      applyTheme(next);
    });
  })();

  document.querySelectorAll("#viewSeg button").forEach((b) => {
    b.addEventListener("click", () => setView(b.dataset.view));
  });
  const tbImport = document.getElementById("tbImport");
  if (tbImport) tbImport.addEventListener("click", () => {
    setView("convert");
    const f = document.getElementById("pdfFile");
    if (f) f.click();
  });
  const tbSample = document.getElementById("tbSample");
  if (tbSample) tbSample.addEventListener("click", () => {
    setView("convert");
    const s = document.querySelector("[data-sample]") || document.getElementById("useSample");
    if (s) s.click();
  });
  const tbConnect = document.getElementById("tbConnect");
  if (tbConnect) tbConnect.addEventListener("click", () => {
    setView("device");
    const c = document.getElementById("devConnect");
    if (c) c.click();
  });
  const badge = document.querySelector(".devbadge") || document.getElementById("devBadge");
  const pill = document.getElementById("tbStatus");
  function syncStatus(){
    if (!badge || !pill) return;
    const txt = (badge.textContent || "").replace(/\s+/g, " ").trim() || "设备未连接";
    let cls = "pill";
    if (badge.classList.contains("on")) cls += " ok";
    else if (badge.classList.contains("err")) cls += " warn";
    pill.className = cls;
    pill.innerHTML = '<span class="dot"></span>';
    pill.appendChild(document.createTextNode(txt));
  }
  if (badge && typeof MutationObserver !== "undefined") {
    new MutationObserver(syncStatus).observe(badge, {childList:true, subtree:true, characterData:true, attributes:true});
    syncStatus();
  }
})();
</script>
<script>
(function(){
  const fb=document.querySelector('.form-body');
  const h1=document.getElementById('accConvertHead'), h2=document.getElementById('accPreviewHead');
  const rail=document.getElementById('sideRail');
  const setA=(open)=>{ if(fb) fb.classList.toggle('steps-hidden',!open); if(h1){h1.classList.toggle('on',open);h1.setAttribute('aria-expanded',open?'true':'false');} };
  const setB=(open)=>{ if(rail) rail.classList.toggle('acc-hidden',!open); if(h2){h2.classList.toggle('on',open);h2.setAttribute('aria-expanded',open?'true':'false');} };
  if(h1) h1.addEventListener('click',()=>setA(h1.getAttribute('aria-expanded')!=='true'));
  if(h2) h2.addEventListener('click',()=>setB(h2.getAttribute('aria-expanded')!=='true'));
  setA(true); setB(true);
  const tm=document.getElementById('textMode'), s1=document.getElementById('step1');
  if(tm&&s1) s1.insertBefore(tm, s1.firstChild);
  const tg=document.getElementById('tbGenerate'), g=document.getElementById('generate');
  if(tg&&g) tg.addEventListener('click',()=>g.click());
  const sv=new URLSearchParams(location.search).get('view');
  if(sv==='device'&&typeof window.setView==='function') window.setView('device');
})();
</script>
<script>
/* VIEW-ZOOM：预览视图缩放（只影响显示，不改 contentScalePct 的整页内容缩放，也不重算 G-code） */
(function(){
  var box = document.getElementById('viewbox');
  if(!box) return;
  var z = 1, MIN = 0.25, MAX = 6;
  var pctEl = document.getElementById('vzoomPct');
  function stage(){ return box.querySelector('.paper-stage'); }
  function sync(){ if(pctEl) pctEl.textContent = Math.round(z*100) + '%'; }
  function apply(nz, ax, ay){
    nz = Math.min(MAX, Math.max(MIN, nz));
    var st = stage();
    if(!st || Math.abs(nz - z) < 0.002){ return; }
    var r = nz / z;
    var cx = (ax == null) ? box.clientWidth / 2 : ax;
    var cy = (ay == null) ? box.clientHeight / 2 : ay;
    var sx = box.scrollLeft + cx, sy = box.scrollTop + cy;
    z = nz;
    st.style.zoom = z;
    box.classList.toggle('zoomed', z > 1.001);
    requestAnimationFrame(function(){
      box.scrollLeft = sx * r - cx;
      box.scrollTop  = sy * r - cy;
    });
    sync();
  }
  function reset(){ z = 1; var st = stage(); if(st) st.style.zoom = 1; box.classList.remove('zoomed'); box.scrollLeft = 0; box.scrollTop = 0; sync(); }
  box.addEventListener('wheel', function(ev){
    if(!stage()) return;
    if(ev.target && ev.target.tagName === 'IFRAME') return;
    ev.preventDefault();
    var rect = box.getBoundingClientRect();
    var step = ev.deltaY < 0 ? 1.12 : 1/1.12;
    if(ev.shiftKey) step = ev.deltaY < 0 ? 1.03 : 1/1.03;
    apply(z * step, ev.clientX - rect.left, ev.clientY - rect.top);
  }, {passive:false});
  box.addEventListener('dblclick', function(ev){ if(ev.target && ev.target.closest('.paper-stage')) return; reset(); });
  /* 切换页面/视图后（#viewbox 重新渲染）重新套用缩放 */
  new MutationObserver(function(){
    var st = stage(); if(!st) return;
    if(Math.abs(parseFloat(st.style.zoom || '1') - z) > 0.002){ st.style.zoom = z; box.classList.toggle('zoomed', z > 1.001); }
  }).observe(box, {childList:true});
  window.__viewZoom = {get: function(){return z;}, set: apply, reset: reset};
  sync();
})();
</script>

</body>
</html>
"""


__all__ = ["app", "WEB_OUTPUT"]
