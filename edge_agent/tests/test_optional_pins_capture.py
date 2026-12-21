from types import SimpleNamespace

import pytest

from edge_agent.hardware import HardwareManager
from edge_agent.orchestrator import EdgeOrchestrator


def _record_light_calls(hw: HardwareManager, monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, object, bool, str]] = []
    orig_light = hw.set_light
    orig_flash = hw.set_flash

    def wrap_light(pin, state, source="manual", **kwargs):
        calls.append(("light", pin, bool(state), source))
        return orig_light(pin, state, source=source, **kwargs)

    def wrap_flash(pin, state, source="manual", **kwargs):
        calls.append(("flash", pin, bool(state), source))
        return orig_flash(pin, state, source=source, **kwargs)

    monkeypatch.setattr(hw, "set_light", wrap_light)
    monkeypatch.setattr(hw, "set_flash", wrap_flash)
    return calls


@pytest.mark.parametrize("flash_pin", [None, []])
def test_capture_only_light_does_not_turn_light_off(
    mock_hardware: HardwareManager, monkeypatch: pytest.MonkeyPatch, flash_pin
):
    """Если задан только основной свет, перед кадром он не выключается."""
    mock_hardware.set_light(17, True)
    calls = _record_light_calls(mock_hardware, monkeypatch)

    frame = mock_hardware.capture_frame_with_sequence(
        camera_hardware_id="mock-usb-cam-1",
        light_pin=17,
        flash_pin=flash_pin,
        warmup_frames=0,
        switch_delay_ms=0,
    )

    assert frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9")
    assert not any(role == "flash" for role, *_ in calls)
    assert not any(
        role == "light" and not state and src == "capture_warmup"
        for role, _, state, src in calls
    )
    assert mock_hardware.get_pin_state(17) is True


@pytest.mark.parametrize("initial_flash", [False, True])
@pytest.mark.parametrize("light_pin", [None, []])
def test_capture_only_flash_toggles_and_restores_flash(
    mock_hardware: HardwareManager,
    monkeypatch: pytest.MonkeyPatch,
    light_pin,
    initial_flash: bool,
):
    """Если задана только вспышка, она включается на кадр и возвращается в исходное состояние."""
    mock_hardware.set_flash(27, initial_flash)
    calls = _record_light_calls(mock_hardware, monkeypatch)

    frame = mock_hardware.capture_frame_with_sequence(
        camera_hardware_id="mock-usb-cam-1",
        light_pin=light_pin,
        flash_pin=27,
        warmup_frames=0,
        switch_delay_ms=0,
    )

    assert frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9")
    assert not any(role == "light" for role, *_ in calls)
    assert any(
        role == "flash" and state and src == "capture_warmup"
        for role, _, state, src in calls
    )
    assert mock_hardware.get_pin_state(27) is initial_flash


@pytest.mark.parametrize(
    "light_pin,flash_pin",
    [(None, None), ([], []), (None, []), ([], None)],
)
def test_capture_no_pins_skips_gpio(
    mock_hardware: HardwareManager,
    monkeypatch: pytest.MonkeyPatch,
    light_pin,
    flash_pin,
):
    """При обоих пустых каналах GPIO и хуки захвата пинов не вызываются."""
    calls = _record_light_calls(mock_hardware, monkeypatch)
    hook_calls = 0
    orig_begin = mock_hardware.begin_capture_pins
    orig_end = mock_hardware.end_capture_pins

    def wrap_begin(*args, **kwargs):
        nonlocal hook_calls
        hook_calls += 1
        return orig_begin(*args, **kwargs)

    def wrap_end(*args, **kwargs):
        nonlocal hook_calls
        hook_calls += 1
        return orig_end(*args, **kwargs)

    monkeypatch.setattr(mock_hardware, "begin_capture_pins", wrap_begin)
    monkeypatch.setattr(mock_hardware, "end_capture_pins", wrap_end)

    frame = mock_hardware.capture_frame_with_sequence(
        camera_hardware_id="mock-usb-cam-1",
        light_pin=light_pin,
        flash_pin=flash_pin,
        warmup_frames=0,
        switch_delay_ms=0,
    )

    assert frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9")
    assert calls == []
    assert hook_calls == 0


def test_capture_same_pins_and_distinct_pins(
    mock_hardware: HardwareManager, monkeypatch: pytest.MonkeyPatch
):
    """Общий пин остаётся включённым, разные пины переключаются и восстанавливаются."""
    mock_hardware.set_light(17, True)
    calls_same = _record_light_calls(mock_hardware, monkeypatch)
    frame_same = mock_hardware.capture_frame_with_sequence(
        camera_hardware_id="mock-usb-cam-1",
        light_pin=17,
        flash_pin=17,
        warmup_frames=0,
        switch_delay_ms=0,
    )
    assert frame_same.startswith(b"\xff\xd8") and frame_same.endswith(b"\xff\xd9")
    assert not any(
        role == "light" and not state and src == "capture_warmup"
        for role, _, state, src in calls_same
    )
    assert mock_hardware.get_pin_state(17) is True

    mock_hardware.set_light(17, True)
    mock_hardware.set_flash(27, False)
    calls_diff = _record_light_calls(mock_hardware, monkeypatch)
    frame_diff = mock_hardware.capture_frame_with_sequence(
        camera_hardware_id="mock-usb-cam-1",
        light_pin=17,
        flash_pin=27,
        warmup_frames=0,
        switch_delay_ms=0,
    )
    assert frame_diff.startswith(b"\xff\xd8") and frame_diff.endswith(b"\xff\xd9")
    assert any(
        role == "light" and not state and src == "capture_warmup"
        for role, _, state, src in calls_diff
    )
    assert any(
        role == "flash" and state and src == "capture_warmup"
        for role, _, state, src in calls_diff
    )
    assert mock_hardware.get_pin_state(17) is True
    assert mock_hardware.get_pin_state(27) is False


def test_extract_channel_pins_optional_and_noop_setters(mock_hardware: HardwareManager):
    """Пустые каналы возвращают [] (без фолбэка на GPIO 4) и не трогают GPIO в set_light/set_flash."""
    assert EdgeOrchestrator._extract_channel_pins(None, is_flash=False) == []
    assert (
        EdgeOrchestrator._extract_channel_pins(
            SimpleNamespace(light_pins=[], light_gpio_pin=None), is_flash=False
        )
        == []
    )
    assert (
        EdgeOrchestrator._extract_channel_pins(
            SimpleNamespace(flash_pins=[], flash_gpio_pin=""), is_flash=True
        )
        == []
    )
    assert EdgeOrchestrator._extract_channel_pins(
        SimpleNamespace(light_pins=None, light_gpio_pin=17), is_flash=False
    ) == [17]

    mock_hardware.set_light(None, True)
    mock_hardware.set_light([], True)
    mock_hardware.set_flash(None, True)
    mock_hardware.set_flash([], True)
    assert mock_hardware.get_pin_state(4) is False
    