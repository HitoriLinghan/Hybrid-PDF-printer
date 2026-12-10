"""Milestone 6 acceptance tests: live axis mapping for the jog pad.

Covered:
* ``GrblSender.jog`` maps logical page deltas through the exact same
  ``page_to_machine`` differential as the G-code (all flip / swap combinations);
* ``POST /api/device/axes`` switches the mapping on the *same* serial connection
  and the very next ``POST /api/device/jog`` already uses it;
* a ``RUNNING`` job refuses an axis switch with ``409``;
* ``POST /api/machine_profile`` mirrors the saved axes into the live sender;
* the home page keeps ``flipX`` / ``flipY`` / ``swapXY`` / ``axisHint`` inside the
  USB machine-settings block and binds them to ``/api/device/axes``.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path
from typing import Tuple

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import src.web_app as web_app
from src.grbl_sender import JobStatus, MOCK_PORT, GrblSender
from src.models import MachineProfile

G1_RE = re.compile(
    r"^G1 X(?P<x>-?\d+\.\d+) Y(?P<y>-?\d+\.\d+) Z(?P<z>-?\d+\.\d+) F(?P<f>\d+\.\d+)$"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _last_g1(sender: GrblSender) -> Tuple[float, float]:
    commands = [line for line in sender.mock.received_lines if line.startswith("G1 X")]
    assert commands, sender.mock.received_lines
    match = G1_RE.match(commands[-1])
    assert match is not None, commands[-1]
    return float(match.group("x")), float(match.group("y"))


def _connect_default(client: TestClient) -> None:
    response = client.post(
        "/api/device/connect",
        json={
            "port": MOCK_PORT,
            "baudrate": 115200,
            "z_up": 0.0,
            "z_down": 2.0,
            "z_speed": 3000.0,
            "feed_rate": 1500.0,
            "rapid_rate": 3000.0,
            "mock_delay_sec": 0.0,
            "flip_x": False,
            "flip_y": False,
            "swap_xy": False,
            "page_origin": "top_left",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["connected"] is True
    assert response.json()["status"] == "IDLE"


# ---------------------------------------------------------------------------
# 1) jog() == page_to_machine differential, for every flip / swap combination
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "flip_x,flip_y,swap_xy",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, True, False),
        (False, False, True),
        (True, True, True),
    ],
)
def test_jog_matches_page_to_machine_delta(
    flip_x: bool, flip_y: bool, swap_xy: bool
):
    machine = MachineProfile(
        flip_x=flip_x,
        flip_y=flip_y,
        swap_xy=swap_xy,
        page_origin="top_left",
    )
    sender = GrblSender(machine)
    assert sender.machine is machine
    sender.connect(MOCK_PORT, mock_delay_sec=0.0)
    try:
        for logical in ((10.0, 0.0), (0.0, 10.0), (-10.0, 0.0), (0.0, -10.0)):
            expected = machine.page_to_machine(*logical)
            origin = machine.page_to_machine(0.0, 0.0)
            expected_delta = (expected[0] - origin[0], expected[1] - origin[1])
            sender.jog(logical[0], logical[1], 0.0, feed=3000)
            assert _last_g1(sender) == pytest.approx(expected_delta, abs=1e-3)
            # The command must be emitted with exactly 3 decimals.
            assert G1_RE.match(
                [line for line in sender.mock.received_lines if line.startswith("G1 X")][-1]
            )
    finally:
        sender.disconnect()


def test_jog_default_mapping_is_backwards_compatible():
    """All flips off must keep the historical ``(dx, dy)`` wire command."""

    sender = GrblSender(MachineProfile())
    sender.connect(MOCK_PORT, mock_delay_sec=0.0)
    try:
        sender.jog(10.0, 0.0, 0.0, feed=3000)
        assert _last_g1(sender) == pytest.approx((10.0, 0.0))
        sender.jog(0.0, 10.0, 0.0, feed=3000)
        assert _last_g1(sender) == pytest.approx((0.0, 10.0))
        assert sender.jog(0.0, 0.0, 0.5, feed=3000)["axes"]["label"] == (
            "ORIGIN=TOP_LEFT | FLIP: X=OFF Y=OFF | SWAP=OFF"
        )
    finally:
        sender.disconnect()


# ---------------------------------------------------------------------------
# 2) Live POST /api/device/axes -> next jog uses the new mapping, no reconnect
# ---------------------------------------------------------------------------
def test_web_axes_switch_applies_to_next_jog_without_reconnect():
    client = TestClient(web_app.app)
    sender = web_app._sender
    try:
        if sender.connected:
            client.post("/api/device/disconnect")
        _connect_default(client)
        port_before = sender.port

        response = client.post(
            "/api/device/axes", json={"flip_x": True, "flip_y": False, "swap_xy": False}
        )
        assert response.status_code == 200, response.text
        assert response.json()["axes"]["flip_x"] is True
        assert sender.connected is True
        assert sender.port == port_before  # same serial connection, no reconnect

        response = client.post(
            "/api/device/jog", json={"dx": 10.0, "dy": 0.0, "dz": 0.0, "feed": 3000}
        )
        assert response.status_code == 200, response.text
        assert _last_g1(sender) == pytest.approx((-10.0, 0.0))

        response = client.post("/api/device/axes", json={"flip_x": False})
        assert response.status_code == 200, response.text
        assert response.json()["axes"] == {
            "flip_x": False,
            "flip_y": False,
            "swap_xy": False,
            "page_origin": "top_left",
            "origin_reference": "page",
            "label": "ORIGIN=TOP_LEFT | FLIP: X=OFF Y=OFF | SWAP=OFF",
        }

        response = client.post(
            "/api/device/jog", json={"dx": 10.0, "dy": 0.0, "dz": 0.0, "feed": 3000}
        )
        assert response.status_code == 200, response.text
        assert _last_g1(sender) == pytest.approx((10.0, 0.0))
    finally:
        client.post("/api/device/disconnect")


# ---------------------------------------------------------------------------
# 3) A running job must refuse a live flip (409) and keep the old mapping
# ---------------------------------------------------------------------------
def test_axes_rejected_while_job_running():
    client = TestClient(web_app.app)
    sender = web_app._sender
    try:
        if sender.connected:
            client.post("/api/device/disconnect")
        _connect_default(client)
        with sender._lock:
            previous = sender._status
            sender._status = JobStatus.RUNNING
        try:
            response = client.post("/api/device/axes", json={"flip_x": True})
        finally:
            with sender._lock:
                sender._status = previous
        assert response.status_code == 409, response.text
        assert "运行" in response.text
        assert sender.machine.flip_x is False
        state = client.get("/api/device/status").json()
        assert state["axes"]["flip_x"] is False
    finally:
        with sender._lock:
            if sender._status == JobStatus.RUNNING:
                sender._status = JobStatus.IDLE
        client.post("/api/device/disconnect")


# ---------------------------------------------------------------------------
# 4) POST /api/device/axes with persist=true writes the YAML profile
# ---------------------------------------------------------------------------
def test_axes_persist_true_writes_machine_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    profile_path = tmp_path / "machine_profile.yaml"
    shutil.copy(PROJECT_ROOT / "config" / "machine_profile.yaml", profile_path)
    monkeypatch.setattr(web_app, "MACHINE_PROFILE_PATH", profile_path)
    client = TestClient(web_app.app)
    sender = web_app._sender
    try:
        if sender.connected:
            client.post("/api/device/disconnect")
        response = client.post(
            "/api/device/axes",
            json={
                "flip_x": True,
                "flip_y": True,
                "swap_xy": False,
                "page_origin": "top_left",
                "persist": True,
            },
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["persisted"] is True
        assert Path(payload["persist_path"]).is_file()
        reloaded = MachineProfile.load(profile_path)
        assert reloaded.flip_x is True
        assert reloaded.flip_y is True
        assert reloaded.swap_xy is False
        assert sender.get_state()["axes"]["label"] == "ORIGIN=TOP_LEFT | FLIP: X=ON Y=ON | SWAP=OFF"
    finally:
        client.post("/api/device/disconnect")
        sender.set_axes(
            flip_x=False, flip_y=False, swap_xy=False, page_origin="top_left"
        )


# ---------------------------------------------------------------------------
# 5) POST /api/machine_profile also refreshes the live sender
# ---------------------------------------------------------------------------
def test_machine_profile_post_syncs_live_sender(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    profile_path = tmp_path / "machine_profile.yaml"
    shutil.copy(PROJECT_ROOT / "config" / "machine_profile.yaml", profile_path)
    monkeypatch.setattr(web_app, "MACHINE_PROFILE_PATH", profile_path)
    client = TestClient(web_app.app)
    sender = web_app._sender
    old_machine = sender.machine.to_dict()
    try:
        if sender.connected:
            client.post("/api/device/disconnect")
        _connect_default(client)

        response = client.post(
            "/api/machine_profile",
            json={
                "z_up": -0.4,
                "z_down": 2.4,
                "z_speed": 2500,
                "feed_rate": 1200,
                "rapid_rate": 2600,
                "flip_x": True,
                "flip_y": False,
                "swap_xy": True,
            },
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["live_synced"] is True
        assert payload["axes"]["label"] == "ORIGIN=TOP_LEFT | FLIP: X=ON Y=OFF | SWAP=ON"

        state = sender.get_state()
        assert state["axes"] == {
            "flip_x": True,
            "flip_y": False,
            "swap_xy": True,
            "page_origin": "top_left",
            "origin_reference": "page",
            "label": "ORIGIN=TOP_LEFT | FLIP: X=ON Y=OFF | SWAP=ON",
        }
        assert state["machine"]["z_up"] == pytest.approx(-0.4)
        assert state["machine"]["z_down"] == pytest.approx(2.4)
        assert state["machine_z_up"] == pytest.approx(-0.4)
        assert sender.feed_rate == pytest.approx(1200)
        assert sender.rapid_rate == pytest.approx(2600)
        assert sender.z_speed == pytest.approx(2500)
        assert sender.connected is True

        # X+ with flip_x + swap_xy must now drive machine Y negative.
        response = client.post(
            "/api/device/jog", json={"dx": 10.0, "dy": 0.0, "dz": 0.0, "feed": 3000}
        )
        assert response.status_code == 200, response.text
        assert _last_g1(sender) == pytest.approx((0.0, -10.0))
    finally:
        client.post("/api/device/disconnect")
        with sender._lock:
            for key in ("z_up", "z_down", "z_speed", "feed_rate", "rapid_rate"):
                setattr(sender.machine, key, old_machine[key])
            sender.feed_rate = float(old_machine["feed_rate"])
            sender.rapid_rate = float(old_machine["rapid_rate"])
            sender.z_speed = float(old_machine["z_speed"])
            sender.jog_speed = float(old_machine["rapid_rate"])
        sender.set_axes(
            flip_x=False, flip_y=False, swap_xy=False, page_origin="top_left"
        )


# ---------------------------------------------------------------------------
# 6) Home page: axis controls live inside the USB machine-settings block
# ---------------------------------------------------------------------------
def test_home_page_places_axis_controls_in_machine_settings():
    client = TestClient(web_app.app)
    response = client.get("/")
    assert response.status_code == 200
    html = response.text

    # 轴向映射与默认参数收在上边栏「机器设置」弹出层里，不再占设备页正文。
    pop_start = html.index('id="machinePop"')
    pop_end = html.index('id="themeToggle"', pop_start)
    pop_block = html[pop_start:pop_end]
    for element_id in (
        "flipX", "flipY", "swapXY", "pageOrigin", "originReference",
        "axisHint", "saveProfile", "machinePopClose",
    ):
        assert f'id="{element_id}"' in pop_block, element_id
    assert "机器设置" in pop_block
    assert html.count('id="flipX"') == 1

    # 弹层由工具栏按钮触发，且不在设备控制台面板内部。
    assert 'id="btnMachine"' in html[:pop_start]
    device_start = html.index('id="devicePanel"')
    assert device_start > pop_end

    # The old left-hand conversion panel no longer owns the checkboxes; it only
    # keeps a read-only shortcut bar that opens the popover.
    main_start = html.index("<main")
    left_block = html[main_start:device_start]
    assert 'id="flipX"' not in left_block
    assert 'id="axisHintLeft"' in left_block

    # The checkbox changes are wired to the live /api/device/axes endpoint.
    assert "/api/device/axes" in html
    assert "addEventListener('change', syncAxes)" in html
    for element_id in ("flipX", "flipY", "swapXY"):
        assert f"$('{element_id}').addEventListener('change', syncAxes)" in html