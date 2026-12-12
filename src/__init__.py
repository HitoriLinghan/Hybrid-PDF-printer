"""Hybrid PDF -> monoline handwriting plotter package (Milestone 4).

Heavy / optional dependencies (Pillow for the G-code previewer, pyserial for
the GRBL sender) are imported lazily through :pep:`562` module attributes so
that importing a lightweight submodule such as ``src.formula_engine`` never
drags in Pillow.  ``from src import GCodePreviewer`` keeps working exactly as
before.
"""

from __future__ import annotations

import sys as _sys
from importlib import import_module as _import_module
from pathlib import Path as _Path

_VENDOR_CNCDRAW = _Path(__file__).resolve().parent.parent / "vendor" / "CNCDraw"
if _VENDOR_CNCDRAW.is_dir() and str(_VENDOR_CNCDRAW) not in _sys.path:
    _sys.path.insert(0, str(_VENDOR_CNCDRAW))

from .models import (
    LayerBundle,
    MachineProfile,
    PageConversionResult,
    PipelineConfig,
    Polyline,
    load_machine_profile,
    load_pipeline_config,
)

# Lazily-resolved public names -> (module, attribute).
_LAZY_ATTRS = {
    "GCodePreviewer": (".gcode_previewer", "GCodePreviewer"),
    "GCodeSimulation": (".gcode_previewer", "GCodeSimulation"),
    "simulate_gcode": (".gcode_previewer", "simulate_gcode"),
    "GrblSender": (".grbl_sender", "GrblSender"),
    "JobStatus": (".grbl_sender", "JobStatus"),
    "list_serial_ports": (".grbl_sender", "list_serial_ports"),
    "convert_docx_to_pdf": (".docx_converter", "convert_docx_to_pdf"),
    "is_docx_path": (".docx_converter", "is_docx_path"),
    "SUPPORTED_DOC_EXTENSIONS": (".docx_converter", "SUPPORTED_DOC_EXTENSIONS"),
}

__all__ = [
    "GCodePreviewer",
    "GCodeSimulation",
    "GrblSender",
    "JobStatus",
    "LayerBundle",
    "MachineProfile",
    "PageConversionResult",
    "PipelineConfig",
    "Polyline",
    "SUPPORTED_DOC_EXTENSIONS",
    "convert_docx_to_pdf",
    "is_docx_path",
    "list_serial_ports",
    "load_machine_profile",
    "load_pipeline_config",
    "simulate_gcode",
]


def __getattr__(name: str):
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    value = getattr(_import_module(module_name, __name__), attribute)
    globals()[name] = value  # cache so subsequent lookups are plain dict hits
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))


__version__ = "4.0.0"
