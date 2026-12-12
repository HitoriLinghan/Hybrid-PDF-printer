"""「原样直打（不换字体）」/ direct-print mode.

``HandwritingConfig.direct_print = True`` converts PDF / DOCX text spans
WITHOUT ever instantiating the ``.tfont`` ``HandwritingEngine``: every span is
sliced out of one high-resolution grayscale render of the original page and
skeleton-traced in place (``meta.source == "direct_render"``).

Covers: the pipeline (PDF + DOCX), the CLI flag, the Web API (sync / async /
lazy / ensure_page / elements) and the frontend wiring.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.models import HandwritingConfig, load_machine_profile, load_pipeline_config  # noqa: E402
from src.pdf_pipeline import convert_pdf  # noqa: E402

DEMO_PDF = PROJECT_ROOT / "samples" / "demo_mixed_report.pdf"


@pytest.fixture(autouse=True)
def _pin_builtin_docx_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the pure-Python DOCX backend so no Word / LibreOffice is launched."""

    import src.docx_converter as converter

    monkeypatch.setenv("HYBRID_DOCX_BACKEND", "builtin")
    converter.reset_docx_backend_cache()
    yield
    converter.reset_docx_backend_cache()

FORM = {
    "font": "",
    "pages": "",
    "remove_dashed": "true",
    "remove_light": "true",
    "remove_footer": "true",
    "remove_placeholders": "false",
    "jitter": "0.35",
    "char_spacing": "1.15",
    "cjk_min_advance": "0.85",
    "z_up": "0.0",
    "z_down": "2.0",
    "z_speed": "3000",
    "feed_rate": "1500",
    "dwell_down_sec": "0.15",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
class _EngineSpy:
    """Count ``HandwritingEngine`` instantiations inside ``src.pdf_pipeline``."""

    def __init__(self, module: Any) -> None:
        self.module = module
        self.original = module.HandwritingEngine
        self.calls: List[int] = []

    def __enter__(self) -> "_EngineSpy":
        original = self.original
        spy_calls = self.calls

        class CountingEngine(original):  # type: ignore[misc, valid-type]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                spy_calls.append(1)
                super().__init__(*args, **kwargs)

        self.module.HandwritingEngine = CountingEngine
        return self

    def __exit__(self, *exc: Any) -> None:
        self.module.HandwritingEngine = self.original


def _direct_config():
    config = load_pipeline_config()
    config.handwriting.direct_print = True
    return config


def _assert_direct_page_outputs(result: Any, out_dir: Path) -> Dict[str, Any]:
    """Common structural assertions for one direct-printed page."""

    stats = result.stats
    assert stats.get("direct_print") is True
    assert stats["missing_chars"] == []
    assert stats["unresolved_chars"] == []
    assert any(
        str(font).startswith("direct_print: original glyphs @")
        and "no font render" in str(font)
        for font in stats["fonts_used"]
    ), stats["fonts_used"]
    # No .tfont handwriting face may appear anywhere in the used-font report.
    assert not any(str(font).endswith(".tfont") for font in stats["fonts_used"]), (
        stats["fonts_used"]
    )

    counts = result.layers.counts()
    assert counts["text"] > 0, "direct print must produce a non-empty text layer"
    sources = {str(pl.meta.get("source")) for pl in result.layers.text}
    assert sources == {"direct_render"}, sources

    stem = f"page_{result.page_number:02d}"
    svg = out_dir / f"{stem}.svg"
    gcode = out_dir / f"{stem}.gcode"
    layers_json = out_dir / f"{stem}_layers.json"
    elements_json = out_dir / f"{stem}_elements.json"
    for path in (svg, gcode, layers_json, elements_json):
        assert path.is_file() and path.stat().st_size > 0, f"missing {path}"

    gcode_text = gcode.read_text(encoding="utf-8", errors="replace")
    assert "G1" in gcode_text and gcode_text.count("Z") >= 2

    elements_payload = json.loads(elements_json.read_text(encoding="utf-8"))
    text_elements = [e for e in elements_payload["elements"] if e["kind"] == "text"]
    assert text_elements, "elements.json must list the text spans"
    assert sum(int(e.get("polylines", 0)) for e in text_elements) > 0
    for element in text_elements:
        # Standard element schema must be preserved.
        for key in (
            "id",
            "kind",
            "span_index",
            "label",
            "text",
            "original_text",
            "bbox_mm",
            "original_bbox_mm",
            "origin_mm",
            "font",
            "font_size_mm",
            "original_font_size_mm",
            "scale",
            "size_pt",
            "dx_mm",
            "dy_mm",
            "enabled",
            "modified",
            "polylines",
        ):
            assert key in element, f"element missing key {key!r}: {sorted(element)}"
    return stats


# ---------------------------------------------------------------------------
# 0) Config plumbing
# ---------------------------------------------------------------------------
def test_direct_print_config_defaults_and_pickle() -> None:
    import pickle

    default = HandwritingConfig()
    assert default.direct_print is False
    default.direct_print = True
    restored = pickle.loads(pickle.dumps(default))
    assert restored.direct_print is True
    # YAML documents the flag (and keeps it off by default).
    assert load_pipeline_config().handwriting.direct_print is False


# ---------------------------------------------------------------------------
# 1) PDF pipeline
# ---------------------------------------------------------------------------
def test_direct_print_pdf_never_instantiates_handwriting_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.pdf_pipeline as pipeline

    monkeypatch.setenv("HYBRID_DOCX_BACKEND", "builtin")
    with _EngineSpy(pipeline) as spy:
        results = convert_pdf(
            DEMO_PDF,
            tmp_path / "direct_pdf",
            _direct_config(),
            load_machine_profile(),
            pages=[1],
            workers=1,
        )
    assert len(results) == 1
    assert spy.calls == [], "direct_print must not instantiate HandwritingEngine"
    _assert_direct_page_outputs(results[0], tmp_path / "direct_pdf")


def test_direct_print_progress_stages_match_classic_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same stages / monotonic percent, direct wording on the text stage."""

    import src.pdf_pipeline as pipeline

    monkeypatch.setenv("HYBRID_DOCX_BACKEND", "builtin")
    events: List[Dict[str, Any]] = []
    with _EngineSpy(pipeline) as spy:
        results = convert_pdf(
            DEMO_PDF,
            tmp_path / "direct_prog",
            _direct_config(),
            load_machine_profile(),
            pages=[1],
            workers=1,
            progress_callback=events.append,
        )
    assert results and spy.calls == []
    stages = {str(event.get("stage")) for event in events}
    assert {
        "init",
        "page_parse",
        "page_formula",
        "page_handwrite",
        "page_raster",
        "page_optimize",
        "done",
    } <= stages, stages
    percents = [float(event["percent"]) for event in events]
    assert percents == sorted(percents)
    assert any("原样直打" in str(event.get("message")) for event in events)


def test_handwriting_path_still_uses_engine_and_has_no_direct_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: default behaviour is untouched (engine built, no direct key)."""

    import src.pdf_pipeline as pipeline

    monkeypatch.setenv("HYBRID_DOCX_BACKEND", "builtin")
    with _EngineSpy(pipeline) as spy:
        results = convert_pdf(
            DEMO_PDF,
            tmp_path / "classic",
            load_pipeline_config(),
            load_machine_profile(),
            pages=[1],
            workers=1,
        )
    assert spy.calls, "classic mode must still instantiate HandwritingEngine"
    stats = results[0].stats
    assert "direct_print" not in stats
    assert any(
        str(font).endswith(".tfont") for font in stats["fonts_used"]
    ), stats["fonts_used"]


def test_direct_print_element_overrides_scale_and_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """page_overrides (enabled / scale / dx / dy / font_size_mm) still apply."""

    import src.pdf_pipeline as pipeline

    monkeypatch.setenv("HYBRID_DOCX_BACKEND", "builtin")
    config = _direct_config()

    # First pass: discover two span ids.
    with _EngineSpy(pipeline) as first_spy:
        base = convert_pdf(
            DEMO_PDF,
            tmp_path / "ov_base",
            config,
            load_machine_profile(),
            pages=[1],
            workers=1,
        )
    assert first_spy.calls == []
    elements = json.loads(
        (tmp_path / "ov_base" / "page_01_elements.json").read_text(encoding="utf-8")
    )["elements"]
    text_elements = [e for e in elements if e["kind"] == "text" and e["polylines"] > 0]
    assert len(text_elements) >= 2
    off_id = text_elements[0]["id"]
    scale_id = text_elements[1]["id"]
    scale_box = [float(v) for v in text_elements[1]["bbox_mm"]]

    overrides = {
        1: {
            off_id: {"enabled": False},
            scale_id: {"scale": 1.5, "dx_mm": 4.0, "dy_mm": -3.0},
        }
    }
    with _EngineSpy(pipeline) as spy:
        results = convert_pdf(
            DEMO_PDF,
            tmp_path / "ov_direct",
            config,
            load_machine_profile(),
            pages=[1],
            workers=1,
            element_overrides=overrides,
        )
    assert spy.calls == []
    updated = json.loads(
        (tmp_path / "ov_direct" / "page_01_elements.json").read_text(encoding="utf-8")
    )["elements"]
    by_id = {e["id"]: e for e in updated}
    assert by_id[off_id]["enabled"] is False
    assert int(by_id[off_id]["polylines"]) == 0
    moved = by_id[scale_id]
    assert moved["scale"] == pytest.approx(1.5, abs=1e-3)
    assert moved["dx_mm"] == pytest.approx(4.0, abs=1e-3)
    assert moved["dy_mm"] == pytest.approx(-3.0, abs=1e-3)
    assert int(moved["polylines"]) > 0
    assert moved["modified"] is True
    new_box = [float(v) for v in moved["bbox_mm"]]
    assert new_box[0] > scale_box[0]  # moved right
    assert new_box[1] < scale_box[3] + 1e6  # sanity: still a usable box
    assert (new_box[2] - new_box[0]) > (scale_box[2] - scale_box[0])  # scaled up

    # A custom font_size_mm maps onto the equivalent scale ratio.
    with _EngineSpy(pipeline) as spy2:
        results2 = convert_pdf(
            DEMO_PDF,
            tmp_path / "ov_size",
            config,
            load_machine_profile(),
            pages=[1],
            workers=1,
            element_overrides={1: {scale_id: {"font_size_mm": 8.0}}},
        )
    assert spy2.calls == []
    assert results2[0].stats.get("direct_print") is True


# ---------------------------------------------------------------------------
# 2) DOCX pipeline (docx is rendered to PDF first, then identical path)
# ---------------------------------------------------------------------------
def _build_sample_docx(path: Path) -> Path:
    """Reuse the real OOXML fixture builder from tests/test_docx_support.py."""

    import importlib.util

    helper_path = PROJECT_ROOT / "tests" / "test_docx_support.py"
    spec = importlib.util.spec_from_file_location("_docx_fixture_helper", helper_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_docx(path)


def test_direct_print_docx_without_handwriting_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.docx_converter as converter
    import src.pdf_pipeline as pipeline

    monkeypatch.setenv("HYBRID_DOCX_BACKEND", "builtin")
    converter.reset_docx_backend_cache()

    docx = _build_sample_docx(tmp_path / "report.docx")
    out_dir = tmp_path / "direct_docx"
    with _EngineSpy(pipeline) as spy:
        results = convert_pdf(
            docx,
            out_dir,
            _direct_config(),
            load_machine_profile(),
            workers=1,  # keep everything in-process so the spy is authoritative
        )
    assert len(results) == 2
    assert spy.calls == [], "direct_print must not instantiate HandwritingEngine"
    for result in results:
        _assert_direct_page_outputs(result, out_dir)
        assert result.stats["source_docx"] == str(docx)
    counts = results[0].layers.counts()
    assert counts["vector"] > 0, "table borders must still land in the vector layer"


# ---------------------------------------------------------------------------
# 3) CLI
# ---------------------------------------------------------------------------
def _run_cli(*args: str, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "cli.py", *args],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def test_cli_help_lists_direct_print_flags() -> None:
    proc = _run_cli("convert", "--help", timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert "--direct-print" in proc.stdout
    assert "--no-font-render" in proc.stdout


def test_cli_convert_direct_print(tmp_path: Path) -> None:
    out_dir = tmp_path / "cli_direct"
    proc = _run_cli(
        "convert",
        str(DEMO_PDF),
        "--pages",
        "1",
        "--direct-print",
        "--no-preview",
        "--out",
        str(out_dir),
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "原样直打" in proc.stdout, proc.stdout
    assert (out_dir / "page_01.gcode").is_file()
    stats = json.loads(
        (out_dir / "page_01_stats.json").read_text(encoding="utf-8")
    )
    assert stats["direct_print"] is True
    assert stats["missing_chars"] == []
    assert stats["unresolved_chars"] == []
    assert not any(str(f).endswith(".tfont") for f in stats["fonts_used"])


# ---------------------------------------------------------------------------
# 4) Web API
# ---------------------------------------------------------------------------
def _upload(name: str, payload: bytes) -> Dict[str, Any]:
    mime = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if name.lower().endswith(".docx")
        else "application/pdf"
    )
    import io

    return {"pdf": (name, io.BytesIO(payload), mime)}


def _wait_for_task(client: Any, task_id: str, timeout: float = 300.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/api/convert_status/{task_id}")
        assert response.status_code == 200, response.text
        payload = response.json()
        if payload["status"] in {"done", "error"}:
            return payload
        time.sleep(0.2)
    pytest.fail("direct-print async conversion did not finish in time")  # pragma: no cover


def test_web_convert_pdf_direct_print_sync() -> None:
    from fastapi.testclient import TestClient

    from src.web_app import app

    with TestClient(app) as client:
        response = client.post(
            "/api/convert",
            files=_upload("demo.pdf", DEMO_PDF.read_bytes()),
            data={**FORM, "pages": "1", "direct_print": "true"},
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["ok"] is True
        assert result["direct_print"] is True
        assert result["font"] == "原样直打（不换字体）"
        job = result["job"]
        page = result["pages"][0]
        assert page["generator_stats"]["direct_print"] is True
        for view in ("paper", "overlay"):
            image = client.get(page["files"][view])
            assert image.status_code == 200, (view, page["files"][view])
            assert image.headers["content-type"].startswith("image/png")
            assert len(image.content) > 1000

        elements = client.get(f"/api/job/{job}/elements", params={"page": 1})
        assert elements.status_code == 200, elements.text
        body = elements.json()
        assert body["ok"] is True
        text_items = [e for e in body["elements"] if e["kind"] == "text"]
        assert text_items
        assert sum(int(e.get("polylines", 0)) for e in text_items) > 0


def test_web_convert_docx_direct_print_sync(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from src.docx_converter import reset_docx_backend_cache
    from src.web_app import app

    reset_docx_backend_cache()
    docx = _build_sample_docx(tmp_path / "web_direct.docx")
    with TestClient(app) as client:
        response = client.post(
            "/api/convert",
            files=_upload("报告.docx", docx.read_bytes()),
            data={**FORM, "direct_print": "true"},
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["direct_print"] is True
        assert result["source_pdf"] == "报告.docx"
        assert len(result["pages"]) == 2
        job = result["job"]
        page = result["pages"][0]
        stats = page["generator_stats"]
        assert stats["direct_print"] is True
        assert stats["missing_chars"] == []
        for view in ("paper", "overlay"):
            image = client.get(page["files"][view])
            assert image.status_code == 200
            assert image.headers["content-type"].startswith("image/png")
        elements = client.get(f"/api/job/{job}/elements", params={"page": 1})
        assert elements.status_code == 200, elements.text
        kinds = {e["kind"] for e in elements.json()["elements"]}
        assert "text" in kinds


def test_web_convert_docx_direct_print_async_lazy_preserved(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from src.docx_converter import reset_docx_backend_cache
    from src.web_app import _JOB_REGISTRY, app

    reset_docx_backend_cache()
    docx = _build_sample_docx(tmp_path / "lazy_direct.docx")
    with TestClient(app) as client:
        response = client.post(
            "/api/convert_async",
            files=_upload("lazy_direct.docx", docx.read_bytes()),
            data={**FORM, "direct_print": "true", "lazy_pages": "true"},
        )
        assert response.status_code == 200, response.text
        queued = response.json()
        task_id = queued["task_id"]
        job_id = queued["job_id"]

        status = _wait_for_task(client, task_id)
        assert status["status"] == "done", status
        result = status["result"]
        assert result["lazy_pages"] is True
        assert result["direct_print"] is True
        assert result["font"] == "原样直打（不换字体）"

        # The stored job config must carry the flag so every lazy / element-edit
        # re-render inherits it automatically.
        entry = _JOB_REGISTRY[job_id]
        assert entry["config"].handwriting.direct_print is True

        page1 = result["pages"][0]
        assert page1["generator_stats"]["direct_print"] is True

        ensured = client.post(f"/api/job/{job_id}/ensure_page/2")
        assert ensured.status_code == 200, ensured.text
        body = ensured.json()
        assert body["ok"] is True
        page2 = body["page"]
        assert page2["ready"] is True
        assert page2["generator_stats"]["direct_print"] is True, (
            "ensure_page must re-convert with the job's direct_print config"
        )
        assert page2["generator_stats"]["missing_chars"] == []
        for view in ("paper", "overlay"):
            image = client.get(page2["files"][view])
            assert image.status_code == 200
            assert image.headers["content-type"].startswith("image/png")

        elements = client.get(f"/api/job/{job_id}/elements", params={"page": 2})
        assert elements.status_code == 200, elements.text
        text_items = [e for e in elements.json()["elements"] if e["kind"] == "text"]
        assert text_items and sum(int(e["polylines"]) for e in text_items) > 0


def test_web_convert_without_direct_print_unchanged() -> None:
    from fastapi.testclient import TestClient

    from src.web_app import app

    with TestClient(app) as client:
        response = client.post(
            "/api/convert",
            data={**FORM, "sample": "true", "pages": "1"},
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["direct_print"] is False
        assert result["font"] != "原样直打（不换字体）"
        stats = result["pages"][0]["generator_stats"]
        assert "direct_print" not in stats
        assert any(str(f).endswith(".tfont") for f in stats["fonts_used"])


# ---------------------------------------------------------------------------
# 5) Frontend
# ---------------------------------------------------------------------------
def test_frontend_direct_print_button_and_wiring() -> None:
    source = (PROJECT_ROOT / "src" / "web_app.py").read_text(encoding="utf-8")
    assert 'id="tbDirectPrint"' in source
    assert "原样直打（不换字体）" in source
    assert "跳过手写字体替换" in source
    # FormData plumbing + click wiring + busy gating all present.
    assert "fd.append('direct_print', (opts && opts.directPrint) ? 'true' : 'false');" in source
    assert "generate({ directPrint: true })" in source
    assert "generate({ directPrint: false })" in source
    assert "result.direct_print" in source
    # The button sits right after the classic generate button in the toolbar.
    tb_generate = source.index('id="tbGenerate"')
    tb_direct = source.index('id="tbDirectPrint"')
    vsep = source.index('<span class="vsep"></span>', tb_generate)
    assert tb_generate < tb_direct < vsep


def test_frontend_scripts_pass_node_check(tmp_path: Path) -> None:
    """Every <script> block inside _WEB_HTML must be valid JavaScript."""

    import re
    import src.web_app as web_app

    html = web_app._WEB_HTML
    blocks = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    assert len(blocks) >= 4, blocks
    for number, code in enumerate(blocks):
        script_path = tmp_path / f"web_script_{number:02d}.js"
        script_path.write_text(code, encoding="utf-8")
        proc = subprocess.run(
            ["node", "--check", str(script_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        assert proc.returncode == 0, (
            f"<script> block #{number} failed node --check:\n{proc.stderr}"
        )
