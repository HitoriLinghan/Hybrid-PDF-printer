"""Regression tests for Optimization #1: multi-page parallel PDF conversion
and Web first-page-first lazy page parsing contracts.

Designed to run without requiring Pillow (``PIL``) so core pipeline checks
stay executable even on memory-constrained hosts.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import fitz
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.models import load_machine_profile, load_pipeline_config
from src.pdf_pipeline import convert_pdf

DEMO_PDF = PROJECT_ROOT / "samples" / "demo_mixed_report.pdf"


def _make_multipage_pdf(path: Path, page_count: int = 3) -> Path:
    doc = fitz.open()
    for pno in range(1, page_count + 1):
        page = doc.new_page(width=595.28, height=841.89)
        page.insert_text((72, 90), f"Page {pno} Title: Plotter Parallel Test", fontsize=14)
        page.insert_text((72, 130), f"Line A on page {pno}: U = I * R = {pno * 5}V", fontsize=11)
        page.draw_rect(fitz.Rect(72, 160, 260, 210), color=(0, 0, 0), width=0.8)
    doc.save(str(path))
    doc.close()
    return path


def _assert_monotonic(values: List[float]) -> None:
    assert values, "expected at least one progress event"
    for prev, cur in zip(values, values[1:]):
        assert cur >= prev - 1e-9, f"progress moved backwards: {prev} -> {cur}"


def test_convert_pdf_single_page_preserves_detailed_stages(tmp_path: Path):
    pdf_path = _make_multipage_pdf(tmp_path / "one.pdf", page_count=1)
    events: List[Dict[str, Any]] = []
    results = convert_pdf(
        pdf_path,
        tmp_path / "out_one",
        load_pipeline_config(),
        load_machine_profile(),
        pages=[1],
        workers=1,
        progress_callback=events.append,
    )
    assert len(results) == 1
    assert results[0].page_number == 1
    percents = [float(e["percent"]) for e in events]
    _assert_monotonic(percents)
    assert percents[0] == pytest.approx(0.0)
    assert percents[-1] == pytest.approx(100.0)
    stages = {str(e["stage"]) for e in events}
    assert {
        "init",
        "page_parse",
        "page_formula",
        "page_handwrite",
        "page_raster",
        "page_optimize",
        "done",
    } <= stages


@pytest.mark.parametrize("backend", ["thread", "auto"])
def test_convert_pdf_parallel_matches_sequential_order_and_layers(
    tmp_path: Path, backend: str
):
    pdf_path = _make_multipage_pdf(tmp_path / "multi.pdf", page_count=3)
    cfg = load_pipeline_config()
    machine = load_machine_profile()

    seq_results = convert_pdf(
        pdf_path,
        tmp_path / "seq",
        cfg,
        machine,
        workers=1,
        parallel_backend="sequential",
    )

    events: List[Dict[str, Any]] = []
    par_results = convert_pdf(
        pdf_path,
        tmp_path / f"par_{backend}",
        cfg,
        machine,
        workers=2,
        parallel_backend=backend,
        progress_callback=events.append,
    )

    assert [r.page_number for r in par_results] == [1, 2, 3]
    assert [r.page_number for r in seq_results] == [1, 2, 3]
    for seq, par in zip(seq_results, par_results):
        assert par.layers.counts() == seq.layers.counts()
        assert par.gcode_path.is_file() and par.gcode_path.stat().st_size > 0
        assert par.svg_path is not None and par.svg_path.is_file()
        assert par.stats_path is not None and par.stats_path.is_file()
        assert par.layers_path is not None and par.layers_path.is_file()
        elem_path = Path(par.stats["elements_path"])
        assert elem_path.is_file()

    percents = [float(e["percent"]) for e in events]
    _assert_monotonic(percents)
    assert percents[0] == pytest.approx(0.0)
    assert percents[-1] == pytest.approx(100.0)


def test_convert_pdf_thread_parallel_on_demo_three_pages(tmp_path: Path):
    if not DEMO_PDF.is_file():
        pytest.skip("demo_mixed_report.pdf not present")
    cfg = load_pipeline_config()
    machine = load_machine_profile()

    seq = convert_pdf(
        DEMO_PDF,
        tmp_path / "demo_seq",
        cfg,
        machine,
        workers=1,
        parallel_backend="sequential",
    )
    par = convert_pdf(
        DEMO_PDF,
        tmp_path / "demo_par",
        cfg,
        machine,
        workers=3,
        parallel_backend="thread",
    )
    assert [r.page_number for r in par] == [1, 2, 3]
    for s, p in zip(seq, par):
        assert p.layers.counts() == s.layers.counts()


def test_cli_convert_exposes_workers_flag():
    cli_path = PROJECT_ROOT / "cli.py"
    source = cli_path.read_text(encoding="utf-8")
    ast.parse(source, filename=str(cli_path))
    assert '"--workers"' in source or "'--workers'" in source
    assert "workers=" in source


def test_web_app_lazy_page_contracts_and_ast():
    web_path = PROJECT_ROOT / "src" / "web_app.py"
    source = web_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(web_path))

    func_names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "_ensure_job_page_ready" in func_names
    assert "_prefetch_lazy_pages" in func_names
    assert "_run_lazy_convert_job" in func_names
    assert "api_job_ensure_page" in func_names
    assert "api_job_pages_status" in func_names

    # Backwards-compatible default for /api/convert_async (existing tests expect eager)
    assert "lazy_pages: bool = Form(default=False)" in source
    # Frontend sends lazy_pages=true for first-page-first Web UX
    assert "fd.append('lazy_pages', 'true');" in source
    assert "/ensure_page/" in source
    assert "/pages_status" in source
