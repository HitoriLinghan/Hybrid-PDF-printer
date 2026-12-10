"""Milestone 7 acceptance tests: live G-code trace, 4-corner origins,
ink-only border tracing and the new default speed profile.
"""

from __future__ import annotations

import itertools
import math
import re
import shutil
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import src.web_app as web_app
from src.gcode_generator import GCodeGenerator
from src.gcode_previewer import simulate_gcode
from src.grbl_sender import MOCK_PORT, GrblSender
from src.models import (
    PAGE_ORIGINS,
    LayerBundle,
    MachineProfile,
    Polyline,
    load_machine_profile,
    save_layers_json,
)


G0_XY_RE = re.compile(r"^G0 X(-?\d+(?:\.\d+)?) Y(-?\d+(?:\.\d+)?)")


PROFILE_PATH = PROJECT_ROOT / "config" / "machine_profile.yaml"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _wait_for(predicate, timeout: float = 20.0, interval: float = 0.02) -> Any:
    deadline = time.time() + timeout
    last: Any = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s (last={last!r})")


def _copy_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile_path = tmp_path / "machine_profile.yaml"
    shutil.copy(PROFILE_PATH, profile_path)
    monkeypatch.setattr(web_app, "MACHINE_PROFILE_PATH", profile_path)
    return profile_path


def _connect_top_right(client: TestClient) -> Dict[str, Any]:
    response = client.post(
        "/api/device/connect",
        json={
            "port": MOCK_PORT,
            "baudrate": 115200,
            "page_origin": "top_right",
            "flip_x": False,
            "flip_y": False,
            "swap_xy": False,
            "mock_delay_sec": 0.0,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _ink_gcode() -> str:
    """Pen-down rectangle [30,40]-[150,200] plus an explicit (0,0) return."""

    return """G21
G90
G0 Z0.000
G0 X0.000 Y0.000 F6000.000
G0 X30.000 Y40.000 F6000.000
G1 Z2.000 F5000.000
G4 P0.060
G1 X150.000 Y40.000 F3000.000
G1 X150.000 Y200.000 F3000.000
G1 X30.000 Y200.000 F3000.000
G1 X30.000 Y40.000 F3000.000
G0 Z0.000 F5000.000
G0 X0.000 Y0.000 F6000.000
M2
"""


def _live_gcode(lines: int = 260) -> str:
    """A deliberately long page so a mid-job poll is deterministic."""

    parts = ["G21", "G90", "G0 Z0.000", "G0 X0.000 Y0.000 F6000.000"]
    for index in range(lines):
        y = 20.0 + (index % 80) * 3.0
        x0 = 20.0 + (index % 7) * 12.0
        x1 = x0 + 55.0
        parts.extend(
            [
                f"G0 X{x0:.3f} Y{y:.3f} F6000.000",
                "G1 Z2.000 F5000.000",
                f"G1 X{x1:.3f} Y{y:.3f} F3000.000",
                "G0 Z0.000 F5000.000",
            ]
        )
    parts.extend(["G0 X0.000 Y0.000 F6000.000", "M2", ""])
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 1) 4 origins x 8 flip/swap combinations: exact round-trips + delta mapping
# ---------------------------------------------------------------------------
def test_all_origin_flip_swap_combinations_round_trip():
    base = load_machine_profile()
    points = [
        (0.0, 0.0),
        (1.25, 2.5),
        (30.0, 40.0),
        (123.4, 234.5),
        (base.bed_width_mm, base.bed_height_mm),
    ]
    max_error = 0.0
    combinations = 0
    for origin, flip_x, flip_y, swap_xy in itertools.product(
        PAGE_ORIGINS, (False, True), (False, True), (False, True)
    ):
        combinations += 1
        machine = replace(
            base,
            page_origin=origin,
            flip_x=flip_x,
            flip_y=flip_y,
            swap_xy=swap_xy,
            offset_x_mm=7.5,
            offset_y_mm=-3.25,
        )
        for x, y in points:
            mx, my = machine.page_to_machine(x, y)
            rx, ry = machine.machine_to_page(mx, my)
            max_error = max(max_error, abs(rx - x), abs(ry - y))
        assert f"ORIGIN={origin.upper()}" in machine.axis_status
        assert f"FLIP: X={'ON' if flip_x else 'OFF'} Y={'ON' if flip_y else 'OFF'}" in machine.axis_status
        assert f"SWAP={'ON' if swap_xy else 'OFF'}" in machine.axis_status
    assert combinations == 32
    assert max_error < 1e-6


def test_map_delta_is_stable_across_page_origins():
    """``page_origin`` must never reverse the jog pad.

    Only the hardware direction signs (``flip_x`` / ``flip_y`` / ``swap_xy``)
    may affect a relative jog.  The differential is also exactly
    ``page_to_machine(dx,dy) - page_to_machine(0,0)``.
    """

    base = load_machine_profile()
    for flip_x, flip_y, swap_xy in itertools.product((False, True), repeat=3):
        reference = None
        for origin in PAGE_ORIGINS:
            machine = replace(
                base,
                page_origin=origin,
                flip_x=flip_x,
                flip_y=flip_y,
                swap_xy=swap_xy,
            )
            dx, dy = machine.map_delta_to_machine(10.0, -5.0)
            origin_m = machine.page_to_machine(0.0, 0.0)
            target_m = machine.page_to_machine(10.0, -5.0)
            assert (dx, dy) == pytest.approx(
                (target_m[0] - origin_m[0], target_m[1] - origin_m[1])
            )
            if reference is None:
                reference = (dx, dy)
            else:
                # Switching the paper corner changes no hardware direction.
                assert (dx, dy) == pytest.approx(reference), (
                    origin,
                    flip_x,
                    flip_y,
                    swap_xy,
                )

    # All flips off: paper +X / +Y are machine +X / +Y for every origin.
    for origin in PAGE_ORIGINS:
        machine = replace(
            base, page_origin=origin, flip_x=False, flip_y=False, swap_xy=False
        )
        assert machine.map_delta_to_machine(10.0, 0.0) == pytest.approx((10.0, 0.0))
        assert machine.map_delta_to_machine(0.0, 10.0) == pytest.approx((0.0, 10.0))

    # The user's real machine: flip_x + swap_xy => page +X drives machine -Y,
    # for all four page origins.
    for origin in PAGE_ORIGINS:
        machine = replace(
            base, page_origin=origin, flip_x=True, flip_y=False, swap_xy=True
        )
        assert machine.map_delta_to_machine(10.0, 0.0) == pytest.approx((0.0, -10.0))
        assert machine.map_delta_to_machine(0.0, 10.0) == pytest.approx((10.0, 0.0))


ORIGIN_CORNERS = {
    "top_left": (0.0, 0.0),
    "top_right": (210.0, 0.0),
    "bottom_left": (0.0, 297.0),
    "bottom_right": (210.0, 297.0),
}


def test_machine_origin_always_lands_on_selected_paper_corner(tmp_path: Path):
    """Iron law: machine (0,0) == the chosen paper corner for all 32 combos."""

    base = load_machine_profile()
    width, height = base.bed_width_mm, base.bed_height_mm
    corners = {
        "top_left": (0.0, 0.0),
        "top_right": (width, 0.0),
        "bottom_left": (0.0, height),
        "bottom_right": (width, height),
    }
    layers = LayerBundle(
        vector=[
            Polyline(
                points=[
                    (1.0, 1.0),
                    (width - 1.0, 1.0),
                    (width - 1.0, height - 1.0),
                    (1.0, height - 1.0),
                ],
                closed=True,
            )
        ]
    )
    for origin, flip_x, flip_y, swap_xy in itertools.product(
        PAGE_ORIGINS, (False, True), (False, True), (False, True)
    ):
        machine = replace(
            base,
            page_origin=origin,
            flip_x=flip_x,
            flip_y=flip_y,
            swap_xy=swap_xy,
        )
        assert machine.machine_to_page(0.0, 0.0) == pytest.approx(
            corners[origin], abs=1e-9
        ), (origin, flip_x, flip_y, swap_xy)

        path = tmp_path / f"iron_{origin}_{int(flip_x)}{int(flip_y)}{int(swap_xy)}.gcode"
        stats = GCodeGenerator(machine).generate(layers, path)
        assert stats["out_of_bounds"] is False, (origin, flip_x, flip_y, swap_xy)
        assert stats["out_of_bounds_details"] == []

        sim = simulate_gcode(path, machine)
        assert sim.metrics["out_of_bounds_segments"] == 0
        assert sim.metrics["out_of_bounds"] is False
        assert tuple(sim.metrics["origin_page_xy"]) == pytest.approx(corners[origin])
        assert len(sim.pen_segments()) == 4  # closed rectangle: 4 drawn edges
        for segment in sim.pen_segments():
            assert math.isfinite(segment.start_xy[0])
            assert math.isfinite(segment.start_xy[1])


def test_soft_limits_and_is_inside_use_page_space(tmp_path: Path):
    """Negative machine coordinates must stay valid inside the paper margin."""

    base = load_machine_profile()
    for origin, flip_x, swap_xy in itertools.product(
        PAGE_ORIGINS, (False, True), (False, True)
    ):
        machine = replace(
            base,
            page_origin=origin,
            flip_x=flip_x,
            flip_y=False,
            swap_xy=swap_xy,
            safe_margin_mm=5.0,
        )
        limits = machine.soft_limits()
        assert limits == pytest.approx(machine.limits())
        corners = [
            machine.page_to_machine(5.0, 5.0),
            machine.page_to_machine(205.0, 5.0),
            machine.page_to_machine(205.0, 292.0),
            machine.page_to_machine(5.0, 292.0),
        ]
        assert limits == pytest.approx(
            (
                min(point[0] for point in corners),
                min(point[1] for point in corners),
                max(point[0] for point in corners),
                max(point[1] for point in corners),
            )
        )
        assert machine.is_inside(*corners[0]) is True
        assert machine.is_inside(*corners[2]) is True
        # Just outside the 5 mm margin on the page must be rejected even when
        # the corresponding machine coordinate happens to be positive.
        assert machine.is_inside(*machine.page_to_machine(4.0, 50.0)) is False
        assert machine.is_inside(*machine.page_to_machine(206.0, 50.0)) is False
        assert machine.is_inside(*machine.page_to_machine(50.0, 4.0)) is False
        assert machine.is_inside(*machine.page_to_machine(50.0, 293.0)) is False

    # The user's real axes (top_left + flip_x + swap_xy) map the unsigned paper
    # onto negative machine coordinates; that envelope must not be clipped.
    user = replace(
        base,
        page_origin="top_left",
        flip_x=True,
        flip_y=False,
        swap_xy=True,
        safe_margin_mm=0.0,
    )
    assert min(user.soft_limits()) < 0
    assert user.is_inside(*user.page_to_machine(0.0, 0.0)) is True
    assert user.is_inside(*user.page_to_machine(210.0, 297.0)) is True


# ---------------------------------------------------------------------------
# 2) Live origin switch persists and affects the very next jog (no reconnect)
# ---------------------------------------------------------------------------
def test_axes_switch_to_top_right_and_immediate_jog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    profile_path = _copy_profile(tmp_path, monkeypatch)
    with TestClient(web_app.app) as client:
        _connect_top_right(client)
        mock_before = web_app._sender.mock
        assert mock_before is not None

        response = client.post(
            "/api/device/axes",
            json={
                "page_origin": "top_right",
                "flip_x": False,
                "flip_y": False,
                "swap_xy": False,
                "persist": True,
            },
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["axes"]["page_origin"] == "top_right"
        assert payload["axes"]["label"] == "ORIGIN=TOP_RIGHT | FLIP: X=OFF Y=OFF | SWAP=OFF"
        assert payload["persisted"] is True

        # Persisted to the temporary YAML copy.
        persisted = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
        assert persisted["coordinate"]["page_origin"] == "top_right"

        # Same serial connection, live mapping applied immediately.  With no
        # flips the jog direction is hardware-defined: +X page => +X machine,
        # even though the work-zero corner moved to the top-right.
        assert web_app._sender.mock is mock_before
        response = client.post("/api/device/jog", json={"dx": 10.0, "dy": 0.0})
        assert response.status_code == 200, response.text
        g1_lines = [line for line in mock_before.received_lines if line.startswith("G1 X")]
        assert g1_lines, mock_before.received_lines
        assert g1_lines[-1].startswith("G1 X10.000 Y0.000")

        # Switching back to top_left must NOT reverse the jog pad either.
        response = client.post(
            "/api/device/axes",
            json={"page_origin": "top_left", "flip_x": False, "flip_y": False, "swap_xy": False},
        )
        assert response.status_code == 200, response.text
        response = client.post("/api/device/jog", json={"dx": 10.0, "dy": 0.0})
        assert response.status_code == 200, response.text
        g1_lines = [line for line in mock_before.received_lines if line.startswith("G1 X")]
        assert g1_lines[-1].startswith("G1 X10.000 Y0.000")
        client.post("/api/device/disconnect")


# ---------------------------------------------------------------------------
# 3) ink_bounds is ink-only and border tracing uses it (page_origin aware)
# ---------------------------------------------------------------------------
def test_ink_bounds_excludes_origin_and_zero_travel(tmp_path: Path):
    gcode_path = tmp_path / "ink_bounds.gcode"
    gcode_path.write_text(_ink_gcode(), encoding="utf-8")
    machine = load_machine_profile()
    simulation = simulate_gcode(gcode_path, machine)
    ink = simulation.metrics["ink_bounds"]
    assert (ink["min_x"], ink["min_y"], ink["max_x"], ink["max_y"]) == pytest.approx(
        (30.0, 40.0, 150.0, 200.0)
    )
    assert ink["width_mm"] == pytest.approx(120.0)
    assert ink["height_mm"] == pytest.approx(160.0)
    # Legacy dimensions intentionally still include the (0,0) travel point.
    assert (simulation.metrics["bounds_xy"]["min_x"], simulation.metrics["bounds_xy"]["min_y"]) == pytest.approx(
        (0.0, 0.0)
    )

    # The generator exposes the exact same page-space ink bounds.
    stats = GCodeGenerator(machine).generate(
        LayerBundle(
            vector=[
                Polyline(
                    points=[(30.0, 40.0), (150.0, 40.0), (150.0, 200.0), (30.0, 200.0)],
                    closed=True,
                )
            ]
        ),
        tmp_path / "generator_ink.gcode",
    )
    gen_ink = stats["ink_bounds"]
    assert (gen_ink["min_x"], gen_ink["min_y"], gen_ink["max_x"], gen_ink["max_y"]) == pytest.approx(
        (30.0, 40.0, 150.0, 200.0)
    )
    assert gen_ink["width_mm"] == pytest.approx(120.0)
    assert gen_ink["height_mm"] == pytest.approx(160.0)


def test_trace_border_uses_ink_bounds_and_top_right_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _copy_profile(tmp_path, monkeypatch)
    gcode_path = tmp_path / "trace_ink.gcode"
    top_right = replace(load_machine_profile(), page_origin="top_right")
    GCodeGenerator(top_right).generate(
        LayerBundle(
            vector=[
                Polyline(
                    points=[(30.0, 40.0), (150.0, 40.0), (150.0, 200.0), (30.0, 200.0)],
                    closed=True,
                )
            ]
        ),
        gcode_path,
    )
    job_id = f"m7-{uuid.uuid4().hex[:8]}"
    web_app._register_job(
        job_id,
        [
            {
                "page": 1,
                "label": "page_01",
                "gcode_path": str(gcode_path),
            }
        ],
    )

    with TestClient(web_app.app) as client:
        _connect_top_right(client)
        mock = web_app._sender.mock
        assert mock is not None
        response = client.post(
            "/api/device/trace_border", json={"job_id": job_id, "page": 1}
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["bounds"] == pytest.approx(
            {"min_x": 30.0, "min_y": 40.0, "max_x": 150.0, "max_y": 200.0}
        )

        lines = mock.received_lines
        assert not any(line.startswith("G1") for line in lines)
        xy_commands = [line for line in lines if line.startswith("G0 X")]
        # top_right translates the work zero to page X=210: 30 -> -180,
        # 150 -> -60.  Negative machine coordinates are legal after G92.
        expected = [
            "G0 X-180.000 Y40.000",
            "G0 X-60.000 Y40.000",
            "G0 X-60.000 Y200.000",
            "G0 X-180.000 Y200.000",
            "G0 X-180.000 Y40.000",
        ]
        assert [line.rsplit(" F", 1)[0] for line in xy_commands] == expected

        # The same registered page is queryable as a historical live trace.
        response = client.get(f"/api/device/live_trace?job_id={job_id}&page=1")
        assert response.status_code == 200, response.text
        live = response.json()
        assert live["ink_bounds"] == pytest.approx(
            {
                "min_x": 30.0,
                "min_y": 40.0,
                "max_x": 150.0,
                "max_y": 200.0,
                "width_mm": 120.0,
                "height_mm": 160.0,
            }
        )
        assert live["segments"]
        assert all(len(segment) == 6 for segment in live["segments"])
        client.post("/api/device/disconnect")


def test_remap_axes_api_regenerates_gcode_and_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """POST /api/job/remap_axes rebuilds G-code + previews from page polylines."""

    monkeypatch.setattr(web_app, "WEB_OUTPUT", tmp_path)
    job_id = "remap_origin_job"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    machine = replace(
        load_machine_profile(),
        page_origin="top_left",
        flip_x=True,
        flip_y=False,
        swap_xy=True,
        feed_rate=3000.0,
        rapid_rate=6000.0,
    )
    # First pen-down point is exactly page (0,0), so the first G0 target is the
    # forward-mapped origin point.
    layers = LayerBundle(
        vector=[Polyline(points=[(0.0, 0.0), (120.0, 0.0), (120.0, 80.0)])]
    )
    layers_path = save_layers_json(
        layers,
        job_dir / "page_01_layers.json",
        extra={"page": 1, "width_mm": 210.0, "height_mm": 297.0},
    )
    gcode_path = job_dir / "page_01.gcode"
    GCodeGenerator(machine).generate(layers, gcode_path)
    web_app._register_job(
        job_id,
        [
            {
                "page": 1,
                "label": "page_01",
                "gcode_path": str(gcode_path),
                "stats_path": str(job_dir / "page_01_stats.json"),
                "layers_path": str(layers_path),
                "width_mm": 210.0,
                "height_mm": 297.0,
            }
        ],
        machine=machine,
        source_pdf="synthetic remap page",
        kind="synthetic",
    )

    expected_corners = {
        "top_left": (0.0, 0.0),
        "top_right": (210.0, 0.0),
        "bottom_left": (0.0, 297.0),
        "bottom_right": (210.0, 297.0),
    }
    with TestClient(web_app.app) as client:
        previous_version = 0
        for origin, corner in expected_corners.items():
            response = client.post(
                "/api/job/remap_axes",
                json={
                    "job_id": job_id,
                    "page_origin": origin,
                    "flip_x": True,
                    "flip_y": False,
                    "swap_xy": True,
                },
            )
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["job"] == job_id
            assert payload["page_origin"] == origin
            assert payload["axis_status"].startswith(f"ORIGIN={origin.upper()}")
            assert payload["version"] > previous_version
            previous_version = payload["version"]

            page = payload["pages"][0]
            assert page["stats"]["out_of_bounds"] is False
            assert page["stats"]["out_of_bounds_segments"] == 0
            for key in ("paper", "overlay", "toolpath", "html", "gcode", "stats"):
                assert "?v=" in page["files"][key], (key, page["files"][key])
            assert (job_dir / "page_01_preview_paper.png").is_file()
            assert (job_dir / "page_01_preview_toolpath.png").is_file()
            assert (job_dir / "page_01_preview_overlay.png").is_file()
            assert (job_dir / "page_01_stats.json").is_file()

            regenerated = machine.__class__(
                **{
                    **machine.to_dict(),
                    "page_origin": origin,
                    "flip_x": True,
                    "flip_y": False,
                    "swap_xy": True,
                }
            )
            first_g0 = next(
                line
                for line in gcode_path.read_text(encoding="utf-8").splitlines()
                if line.startswith("G0 X")
            )
            match = G0_XY_RE.match(first_g0)
            assert match is not None, first_g0
            first_target = (float(match.group(1)), float(match.group(2)))
            assert first_target == pytest.approx(
                regenerated.page_to_machine(0.0, 0.0), abs=1e-3
            )

            sim = simulate_gcode(
                gcode_path,
                regenerated,
                page_width_mm=210.0,
                page_height_mm=297.0,
            )
            # simulate_gcode reports where machine (0,0) lands on the paper.
            assert tuple(sim.metrics["origin_page_xy"]) == pytest.approx(corner)
            assert sim.metrics["out_of_bounds"] is False
            # The drawing itself stays glued to the paper at page (0,0); the
            # initial travel may start at the machine origin, but the first
            # pen-down stroke must start exactly at the page point.
            assert sim.pen_segments(), sim.segments
            assert sim.pen_segments()[0].start_xy == pytest.approx(
                (0.0, 0.0), abs=1e-3
            )
            assert sim.pen_segments()[0].start_machine == pytest.approx(
                regenerated.page_to_machine(0.0, 0.0), abs=1e-3
            )

        # The registry now serves the re-mapped G-code to the live trace too.
        connect = client.post(
            "/api/device/connect",
            json={
                "port": MOCK_PORT,
                "mock_delay_sec": 0.0,
                "page_origin": "bottom_right",
                "flip_x": True,
                "flip_y": False,
                "swap_xy": True,
            },
        )
        assert connect.status_code == 200, connect.text
        trace = client.get(f"/api/device/live_trace?job_id={job_id}&page=1")
        assert trace.status_code == 200, trace.text
        assert trace.json()["page_origin"] == "bottom_right"
        client.post("/api/device/disconnect")


# ---------------------------------------------------------------------------
# 4) Live writing trace API + HTML wiring
# ---------------------------------------------------------------------------
def test_live_trace_api_tracks_current_source_line_and_pen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _copy_profile(tmp_path, monkeypatch)
    text = _live_gcode(320)
    with TestClient(web_app.app) as client:
        response = client.post(
            "/api/device/connect",
            json={"port": MOCK_PORT, "mock_delay_sec": 0.006},
        )
        assert response.status_code == 200, response.text
        response = client.post(
            "/api/device/send",
            json={"label": "m7_live_page", "gcode_text": text},
        )
        assert response.status_code == 200, response.text

        first_ok = _wait_for(
            lambda: (
                lambda state: state
                if state.get("status") == "RUNNING" and state.get("current_source_line", 0) > 0
                else None
            )(client.get("/api/device/status").json()),
            timeout=20,
        )
        first_line = int(first_ok["current_source_line"])
        assert 0 < first_line <= int(first_ok["source_total_lines"])

        response = client.get("/api/device/live_trace")
        assert response.status_code == 200, response.text
        live = response.json()
        assert live["segments"] and all(len(segment) == 6 for segment in live["segments"])
        assert live["ink_bounds"]["width_mm"] > 0
        assert live["ink_bounds"]["height_mm"] > 0
        assert live["current_source_line"] >= first_line
        assert live["total_source_lines"] == int(first_ok["source_total_lines"])
        assert isinstance(live["pen_is_down"], bool)
        assert len(live["live_page_xy"]) == 2
        assert all(isinstance(value, (int, float)) for value in live["live_page_xy"])
        assert live["status"] == "RUNNING"
        # Every segment carries its original .gcode line number.
        assert all(segment[5] > 0 for segment in live["segments"])

        # Progress must keep increasing while the page is being written.
        second = _wait_for(
            lambda: (
                lambda state: state
                if state.get("current_source_line", 0) > first_line
                else None
            )(client.get("/api/device/status").json()),
            timeout=20,
        )
        assert int(second["current_source_line"]) > first_line

        final = _wait_for(
            lambda: (
                lambda state: state
                if state.get("status") in {"IDLE", "ERROR"}
                else None
            )(client.get("/api/device/status").json()),
            timeout=30,
        )
        assert final["status"] == "IDLE", final.get("last_error")
        client.post("/api/device/disconnect")


def test_index_html_contains_live_origin_and_preset_ui():
    with TestClient(web_app.app) as client:
        response = client.get("/")
        assert response.status_code == 200
        html = response.text
        assert "实时写字进度" in html
        assert 'id="liveStrip"' in html
        assert 'id="pageOrigin"' in html
        assert "top_right" in html
        assert "右上角 (top_right)" in html
        assert "/api/device/live_trace" in html
        assert "精细慢速 (1500/3000)" in html
        assert "标准快速 (3000/6000)" in html
        assert "极速 (6000/12000)" in html
        assert "ink_bounds" in html or "inkBounds" in html
        # The live canvas draws written / current / pending strokes.
        assert "liveCanvas" in html
        assert "已写笔画" in html
        # Instant axis re-mapping + origin crosshair on the live canvas.
        assert "/api/job/remap_axes" in html
        assert "ORIGIN (0,0)" in html
        assert "drawLiveOriginCrosshair" in html
        assert "remapCurrentJob" in html


# ---------------------------------------------------------------------------
# 5) New faster default profile and time reduction
# ---------------------------------------------------------------------------
def test_default_speed_profile_is_faster(tmp_path: Path):
    machine = load_machine_profile()
    assert machine.feed_rate == pytest.approx(3000.0)
    assert machine.rapid_rate == pytest.approx(6000.0)
    assert machine.z_speed == pytest.approx(5000.0)
    assert machine.dwell_down_sec == pytest.approx(0.06)
    assert machine.dwell_up_sec == pytest.approx(0.02)

    raw = yaml.safe_load(PROFILE_PATH.read_text(encoding="utf-8"))
    assert raw["motion"]["feed_rate"] == pytest.approx(3000.0)
    assert raw["motion"]["rapid_rate"] == pytest.approx(6000.0)
    assert raw["z_axis"]["z_speed"] == pytest.approx(5000.0)

    layers = LayerBundle(
        vector=[
            Polyline(points=[(20.0, 20.0 + index * 4.0), (180.0, 20.0 + index * 4.0)])
            for index in range(40)
        ]
    )
    old_machine = replace(
        machine,
        feed_rate=1500.0,
        rapid_rate=3000.0,
        z_speed=3000.0,
        dwell_down_sec=0.15,
        dwell_up_sec=0.05,
    )
    old_stats = GCodeGenerator(old_machine).generate(layers, tmp_path / "old.gcode")
    new_stats = GCodeGenerator(machine).generate(layers, tmp_path / "new.gcode")
    old_time = float(old_stats["estimated_time_sec"])
    new_time = float(new_stats["estimated_time_sec"])
    assert new_time < old_time
    # Doubling feed/rapid plus shorter dwell must remove a large share.
    assert new_time < old_time * 0.65
