from datetime import datetime
from types import SimpleNamespace

import pytest

from edge_agent.orchestrator import EdgeOrchestrator
from shared.schemas import (
    CommandInstallation,
    CommandItem,
    HeartbeatActiveInstallation,
)


def _make_orchestrator():
    orch = object.__new__(EdgeOrchestrator)
    orch.config = SimpleNamespace(
        hardware_mode="real",
        test_capture_interval_sec=None,
    )
    orch.is_scheduled_capture_running = SimpleNamespace(
        set=lambda: None, clear=lambda: None
    )
    locks = []
    orch.hardware = SimpleNamespace(
        acquire_lock=lambda blocking=True: locks.append("acq"),
        release_lock=lambda: locks.append("rel"),
    )
    orch.last_scheduled_debug_log_line = None
    orch.trigger_async_flush = lambda: None
    orch._get_inst_capture_delay = lambda _inst: 0.0

    captured: list[tuple[int, bool]] = []

    def fake_dispatch(inst, cam_hw_id, inst_delay, is_manual, is_test, command_id=None):
        captured.append((inst.id, is_manual))
        return True, ""

    orch._process_and_dispatch_capture = fake_dispatch
    orch.client = SimpleNamespace(send_command_result=lambda *_a, **_kw: None)
    return orch, captured, locks


def _freeze_local_hour(monkeypatch: pytest.MonkeyPatch, hour: int, minute: int = 0):
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            dt = cls(2026, 12, 21, hour, minute, 0)
            return dt.replace(tzinfo=tz) if tz is not None else dt

    monkeypatch.setattr("edge_agent.orchestrator.datetime", FakeDatetime)


def test_scheduled_capture_skips_night_without_flash(monkeypatch: pytest.MonkeyPatch):
    orch, captured, locks = _make_orchestrator()
    _freeze_local_hour(monkeypatch, 2)
    orch.active_installations = [
        HeartbeatActiveInstallation(
            id=1,
            light_pins=[],
            flash_pins=[],
            camera_hardware_ids=["cam-1"],
            day_night_enabled=True,
            day_start="08:00",
            day_end="22:00",
            day_night_phase="night",
        )
    ]

    msg = orch.trigger_scheduled_capture()
    assert captured == []
    assert locks == []
    assert "skipped" in (msg or "")


def test_scheduled_capture_runs_during_day_or_with_flash_or_disabled(
    monkeypatch: pytest.MonkeyPatch,
):
    orch, captured, _ = _make_orchestrator()

    _freeze_local_hour(monkeypatch, 12)
    orch.active_installations = [
        HeartbeatActiveInstallation(
            id=1,
            flash_pins=[],
            camera_hardware_ids=["cam-1"],
            day_night_enabled=True,
            day_start="08:00",
            day_end="22:00",
        )
    ]
    orch.trigger_scheduled_capture()
    assert captured == [(1, False)]

    captured.clear()
    _freeze_local_hour(monkeypatch, 2)
    orch.active_installations = [
        HeartbeatActiveInstallation(
            id=2,
            flash_pins=[27],
            camera_hardware_ids=["cam-2"],
            day_night_enabled=True,
            day_start="08:00",
            day_end="22:00",
        ),
        HeartbeatActiveInstallation(
            id=3,
            flash_pins=[],
            camera_hardware_ids=["cam-3"],
            day_night_enabled=False,
        ),
    ]
    orch.trigger_scheduled_capture()
    assert captured == [(2, False), (3, False)]


def test_scheduled_capture_handles_midnight_crossing_window(
    monkeypatch: pytest.MonkeyPatch,
):
    orch, captured, _ = _make_orchestrator()
    inst = HeartbeatActiveInstallation(
        id=4,
        flash_pins=[],
        camera_hardware_ids=["cam-4"],
        day_night_enabled=True,
        day_start="22:00",
        day_end="06:00",
    )
    orch.active_installations = [inst]

    _freeze_local_hour(monkeypatch, 23)
    orch.trigger_scheduled_capture()
    assert captured == [(4, False)]

    captured.clear()
    _freeze_local_hour(monkeypatch, 12)
    orch.trigger_scheduled_capture()
    assert captured == []


def test_manual_snap_always_runs_at_night(monkeypatch: pytest.MonkeyPatch):
    orch, captured, _ = _make_orchestrator()
    _freeze_local_hour(monkeypatch, 2)
    orch.active_installations = [
        HeartbeatActiveInstallation(
            id=1,
            flash_pins=[],
            camera_hardware_ids=["cam-1"],
            day_night_enabled=True,
            day_start="08:00",
            day_end="22:00",
            day_night_phase="night",
        )
    ]
    cmd = CommandItem(
        id=99,
        command_type="SNAP",
        is_global=False,
        installation=CommandInstallation(
            id=1,
            camera_hardware_ids=["cam-1"],
            flash_pins=[],
            capture_delay_sec=0.0,
        ),
    )
    orch._handle_snap(cmd)
    assert captured == [(1, True)]
