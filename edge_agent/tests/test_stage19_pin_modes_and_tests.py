"""Тесты этапа 19: режимы пинов/каналов relay и pwm, яркость и обновлённый RELAY_TEST."""

import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from edge_agent.config import EdgeConfig
from edge_agent.hardware import MOCK_JPEG_FRAME, HardwareManager
from edge_agent.orchestrator import EdgeOrchestrator
from shared.pins import hex_to_rgb01
from shared.schemas import CommandInstallation, CommandItem, HeartbeatResponse


def _make_config(tmp_path: Path) -> EdgeConfig:
    return EdgeConfig(
        server_url="http://127.0.0.1:8000",
        edge_api_key="test-key",
        hardware_mode="mock",
        mock_cameras=True,
        offline_queue_dir=tmp_path / "queue",
    )


def test_relay_mode_discrete_single_and_rgb(monkeypatch: pytest.MonkeyPatch):
    """Режим relay управляет одиночным пином и 3-пиновым RGB строго дискретно через set_pin без set_pwm."""
    hw = HardwareManager(mode="mock", mock_cameras=True)
    pwm_calls: list[tuple[int, float]] = []
    orig_set_pwm = hw.set_pwm

    def spy_set_pwm(pin, duty, role="gpio", source="manual"):
        pwm_calls.append((pin, duty))
        return orig_set_pwm(pin, duty, role=role, source=source)

    monkeypatch.setattr(hw, "set_pwm", spy_set_pwm)

    # 1. Одиночный пин в режиме relay: яркость 30% -> 1 (True), яркость 0% -> 0 (False)
    hw.set_light(17, True, source="manual", pin_mode="relay", brightness=30)
    assert hw.get_pin_state(17) is True
    assert hw.get_mock_pwm(17) == 0.0
    assert hw.get_channel_mode(17) == "relay"
    assert hw.get_desired_channel_brightness(17) == 30
    assert pwm_calls == []

    hw.set_light(17, True, source="manual", pin_mode="relay", brightness=0)
    assert hw.get_pin_state(17) is False
    assert pwm_calls == []

    # 2. 3-пиновый RGB в режиме relay: #FF8000 -> R=1, G=1, B=0 строго через set_pin
    hw.set_light(
        [5, 6, 13],
        True,
        source="manual",
        color="#FF8000",
        pin_mode="relay",
        brightness=45,
    )
    assert hw.get_pin_state(5) is True
    assert hw.get_pin_state(6) is True
    assert hw.get_pin_state(13) is False
    assert hw.get_channel_mode([5, 6, 13]) == "relay"
    assert pwm_calls == []

    # Выключение RGB в режиме relay -> все пины False, set_pwm не вызывался
    hw.set_light([5, 6, 13], False, source="manual")
    assert (hw.get_pin_state(5), hw.get_pin_state(6), hw.get_pin_state(13)) == (
        False,
        False,
        False,
    )
    assert pwm_calls == []
    hw.cleanup()


def test_pwm_mode_single_and_rgb_with_brightness():
    """Режим pwm управляет одиночным пином и RGB с пропорциональной яркостью 0..100."""
    hw = HardwareManager(mode="mock", mock_cameras=True)

    # 1. Одиночный пин в режиме pwm с яркостью 50% -> duty == 0.5
    hw.set_light(18, True, source="manual", pin_mode="pwm", brightness=50)
    assert hw.get_pin_state(18) is True
    assert hw.get_mock_pwm(18) == pytest.approx(0.5, abs=1e-4)
    assert hw.get_channel_mode(18) == "pwm"
    assert hw.get_desired_channel_brightness(18) == 50

    # Выключение переводит duty в 0.0, но запоминает яркость 50%
    hw.set_light(18, False, source="manual")
    assert hw.get_pin_state(18) is False
    assert hw.get_mock_pwm(18) == 0.0
    assert hw.get_desired_channel_brightness(18) == 50

    # Повторное включение без передачи brightness возвращает duty == 0.5
    hw.set_light(18, True, source="manual")
    assert hw.get_mock_pwm(18) == pytest.approx(0.5, abs=1e-4)

    # 2. 3-пиновый RGB в режиме pwm с цветом #FF8000 и яркостью 50%
    hw.set_light(
        [17, 27, 22],
        True,
        source="manual",
        color="#FF8000",
        pin_mode="pwm",
        brightness=50,
    )
    r0, g0, b0 = hex_to_rgb01("#FF8000")
    assert hw.get_mock_pwm(17) == pytest.approx(r0 * 0.5, abs=1e-3)
    assert hw.get_mock_pwm(27) == pytest.approx(g0 * 0.5, abs=1e-3)
    assert hw.get_mock_pwm(22) == pytest.approx(b0 * 0.5, abs=1e-3)

    hw.set_light([17, 27, 22], False, source="manual")
    assert (hw.get_mock_pwm(17), hw.get_mock_pwm(27), hw.get_mock_pwm(22)) == (
        0.0,
        0.0,
        0.0,
    )
    hw.cleanup()


def test_pin_mode_switching_relay_pwm_no_leaks(monkeypatch: pytest.MonkeyPatch):
    """Переключение пина relay <-> pwm корректно закрывает старые устройства без утечек."""
    events: list[tuple[str, str, int]] = []

    class FakeOutputDevice:
        def __init__(self, pin, active_high=True, initial_value=False):
            self.pin = pin
            self.is_active = bool(initial_value)
            events.append(("create", "output", pin))

        def on(self):
            self.is_active = True

        def off(self):
            self.is_active = False
            events.append(("off", "output", self.pin))

        def close(self):
            events.append(("close", "output", self.pin))

    class FakePWMOutputDevice:
        def __init__(self, pin, active_high=True, initial_value=0.0, frequency=1000):
            assert frequency == 1000
            self.pin = pin
            self.value = float(initial_value)
            events.append(("create", "pwm", pin))

        def off(self):
            self.value = 0.0
            events.append(("off", "pwm", self.pin))

        def close(self):
            events.append(("close", "pwm", self.pin))

    fake_gpiozero = types.ModuleType("gpiozero")
    fake_gpiozero.OutputDevice = FakeOutputDevice
    fake_gpiozero.PWMOutputDevice = FakePWMOutputDevice
    monkeypatch.setitem(sys.modules, "gpiozero", fake_gpiozero)

    rpi_hw = HardwareManager(mode="rpi", relay_active_high=True)
    rpi_hw.set_light(17, True, source="manual", pin_mode="relay")
    assert 17 in rpi_hw._gpio_devices
    assert 17 not in rpi_hw._pwm_devices

    # Переключаем 17 с relay на pwm: OutputDevice должен закрыться ДО создания PWMOutputDevice
    rpi_hw.set_light(17, True, source="manual", pin_mode="pwm", brightness=60)
    assert 17 not in rpi_hw._gpio_devices
    assert 17 in rpi_hw._pwm_devices
    assert rpi_hw._pwm_devices[17].value == pytest.approx(0.6, abs=1e-4)
    assert events.index(("close", "output", 17)) < events.index(("create", "pwm", 17))

    # Переключаем обратно с pwm на relay: PWMOutputDevice закрывается ДО нового OutputDevice
    events.clear()
    rpi_hw.set_light(17, True, source="manual", pin_mode="relay")
    assert 17 in rpi_hw._gpio_devices
    assert 17 not in rpi_hw._pwm_devices
    assert events.index(("close", "pwm", 17)) < events.index(("create", "output", 17))
    rpi_hw.cleanup()

    # Проверка MockGpioBackend: переключение pwm -> relay удаляет запись из _mock_pwm
    mock_hw = HardwareManager(mode="mock", mock_cameras=True)
    mock_hw.set_light(17, True, source="manual", pin_mode="pwm", brightness=75)
    assert 17 in mock_hw._mock_pwm
    mock_hw.set_light(17, True, source="manual", pin_mode="relay")
    assert 17 not in mock_hw._mock_pwm
    assert mock_hw.get_mock_pwm(17) == 0.0
    assert mock_hw.get_pin_state(17) is True
    mock_hw.cleanup()


def test_relay_test_single_relay_and_pwm_ramp(monkeypatch: pytest.MonkeyPatch):
    """Тест одиночного канала: relay держит включённым, pwm делает плавный ramp 0->1->0 и возвращает яркость."""
    hw = HardwareManager(mode="mock", mock_cameras=True)
    sleeps: list[float] = []
    monkeypatch.setattr("edge_agent.hardware.time.sleep", lambda s: sleeps.append(s))

    # 1. Одиночный relay (был выключен -> включается на duration -> возвращается в False)
    hw.set_light(17, False, source="manual", pin_mode="relay")
    pin_calls: list[tuple[int, bool, str]] = []
    orig_set_pin = hw.set_pin

    def spy_set_pin(pin, state, role="gpio", source="manual"):
        pin_calls.append((pin, state, source))
        return orig_set_pin(pin, state, role=role, source=source)

    monkeypatch.setattr(hw, "set_pin", spy_set_pin)
    restored = hw.test_relay([17], duration=2.5, channel_modes={(17,): "relay"})
    assert restored == {17: False}
    assert (17, True, "relay_test") in pin_calls
    assert pin_calls[-1] == (17, False, "relay_test")
    assert sum(sleeps) == pytest.approx(2.5, abs=1e-4)
    assert hw.get_pin_state(17) is False

    # 2. Одиночный pwm: яркость до теста 40% (duty=0.4), ramp 0->1->0, восстановление в 0.4
    sleeps.clear()
    hw.set_light(18, True, source="manual", pin_mode="pwm", brightness=40)
    ramp_duties: list[float] = []
    orig_set_pwm = hw.set_pwm

    def spy_set_pwm(pin, duty, role="gpio", source="manual"):
        if pin == 18 and source == "relay_test_ramp":
            ramp_duties.append(duty)
        return orig_set_pwm(pin, duty, role=role, source=source)

    monkeypatch.setattr(hw, "set_pwm", spy_set_pwm)
    restored_pwm = hw.test_relay(
        [18],
        duration=3.0,
        channel_modes={(18,): "pwm"},
        ramp_steps=10,
    )
    assert restored_pwm == {18: True}
    assert len(ramp_duties) == 21
    assert ramp_duties[0] == 0.0
    assert ramp_duties[10] == 1.0
    assert ramp_duties[-1] == 0.0
    assert sum(sleeps) == pytest.approx(3.0, abs=1e-4)
    assert hw.get_pin_state(18) is True
    assert hw.get_mock_pwm(18) == pytest.approx(0.4, abs=1e-4)
    hw.cleanup()


def test_relay_test_rgb_pwm_and_rgb_relay_6_steps_and_mixed(
    monkeypatch: pytest.MonkeyPatch,
):
    """Тест RGB pwm (радуга), RGB relay (ровно 6 шагов смешения + Выкл через set_pin) и смешанного набора без умножения duration."""
    hw = HardwareManager(mode="mock", mock_cameras=True)
    sleeps: list[float] = []
    monkeypatch.setattr("edge_agent.hardware.time.sleep", lambda s: sleeps.append(s))

    # Настраиваем все 4 типа каналов:
    # - 26: одиночный relay (OFF)
    # - 18: одиночный pwm (ON, brightness=70)
    # - [5, 6, 13]: RGB relay (ON, color=#FF0000)
    # - [17, 27, 22]: RGB pwm (ON, color=#2288FF, brightness=50)
    hw.set_flash(26, False, source="manual", pin_mode="relay")
    hw.set_light(18, True, source="manual", pin_mode="pwm", brightness=70)
    hw.set_light([5, 6, 13], True, source="manual", color="#FF0000", pin_mode="relay")
    hw.set_light(
        [17, 27, 22],
        True,
        source="manual",
        color="#2288FF",
        pin_mode="pwm",
        brightness=50,
    )

    rgb_relay_steps_seen: list[tuple[bool, bool, bool]] = []
    pwm_pins_used: set[int] = set()
    rainbow_colors_seen: list[str] = []

    orig_set_pin = hw.set_pin
    orig_set_pwm = hw.set_pwm
    orig_set_rgb = hw.set_rgb_pins

    def spy_set_pin(pin, state, role="gpio", source="manual"):
        orig_set_pin(pin, state, role=role, source=source)
        if pin == 13 and source == "relay_test_cycle":
            rgb_relay_steps_seen.append(
                (hw.get_pin_state(5), hw.get_pin_state(6), hw.get_pin_state(13))
            )

    def spy_set_pwm(pin, duty, role="gpio", source="manual"):
        if source in ("relay_test_ramp", "relay_test_rainbow"):
            pwm_pins_used.add(pin)
        return orig_set_pwm(pin, duty, role=role, source=source)

    def spy_set_rgb(
        pins, state, color="#FFFFFF", role="light", source="manual", **kwargs
    ):
        if source == "relay_test_rainbow":
            rainbow_colors_seen.append(color)
        return orig_set_rgb(
            pins, state, color=color, role=role, source=source, **kwargs
        )

    monkeypatch.setattr(hw, "set_pin", spy_set_pin)
    monkeypatch.setattr(hw, "set_pwm", spy_set_pwm)
    monkeypatch.setattr(hw, "set_rgb_pins", spy_set_rgb)

    restored = hw.test_relay(
        [26, 18, 5, 6, 13, 17, 27, 22],
        duration=3.0,
        rgb_channels=[[5, 6, 13], [17, 27, 22]],
        channel_modes={
            (26,): "relay",
            (18,): "pwm",
            (5, 6, 13): "relay",
            (17, 27, 22): "pwm",
        },
        ramp_steps=10,
        rainbow_steps=24,
    )

    # Общая длительность не перемножается
    assert sum(sleeps) == pytest.approx(3.0, abs=1e-4)

    # RGB relay прошёл ровно 6 цветовых шагов + Выкл без использования set_pwm
    expected_cycle = [
        (True, False, False),
        (True, True, False),
        (False, True, False),
        (False, True, True),
        (False, False, True),
        (True, False, True),
        (False, False, False),
    ]
    assert rgb_relay_steps_seen == expected_cycle
    assert 5 not in pwm_pins_used
    assert 6 not in pwm_pins_used
    assert 13 not in pwm_pins_used
    assert 26 not in pwm_pins_used

    # RGB pwm проиграл радугу, одиночный pwm был на ramp
    assert len(rainbow_colors_seen) == 24
    assert rainbow_colors_seen[0] == "#FF0000"
    assert rainbow_colors_seen[-1] == "#FF00FF"
    assert {18, 17, 27, 22}.issubset(pwm_pins_used)

    # Все каналы восстановлены в исходные состояния, цвета и яркости
    assert restored[26] is False
    assert hw.get_pin_state(26) is False
    assert hw.get_mock_pwm(18) == pytest.approx(0.7, abs=1e-4)
    assert (hw.get_pin_state(5), hw.get_pin_state(6), hw.get_pin_state(13)) == (
        True,
        False,
        False,
    )
    r, g, b = hex_to_rgb01("#2288FF")
    assert hw.get_mock_pwm(17) == pytest.approx(r * 0.5, abs=1e-3)
    assert hw.get_mock_pwm(27) == pytest.approx(g * 0.5, abs=1e-3)
    assert hw.get_mock_pwm(22) == pytest.approx(b * 0.5, abs=1e-3)
    hw.cleanup()


def test_orchestrator_pin_modes_heartbeat_light_relay_test_and_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """EdgeOrchestrator применяет light/flash_pin_mode и brightness в heartbeat, LIGHT_*, RELAY_TEST и съёмке."""
    cfg = _make_config(tmp_path)
    hw = HardwareManager(mode="mock", mock_cameras=True)
    client = MagicMock()
    orch = EdgeOrchestrator(config=cfg, client=client, hardware=hw)

    # 1. Инициализация и синхронизация через Heartbeat (используем объект с атрибутами Stage 19)
    inst_hb = SimpleNamespace(
        id=1,
        light_gpio_pin=18,
        flash_gpio_pin="5,6,13",
        light_pins=[18],
        flash_pins=[5, 6, 13],
        light_color="#FFFFFF",
        flash_color="#FF00FF",
        light_pin_mode="pwm",
        flash_pin_mode="pwm",
        light_brightness=45,
        flash_brightness=80,
        camera_hardware_ids=["mock-usb-cam-1"],
        capture_delay_sec=0.0,
        camera_rgb={},
        camera_segmentation_modes={},
        light_state=True,
        flash_state=False,
    )
    client.send_heartbeat.return_value = HeartbeatResponse(
        capture_interval_hours=1,
        debug_mode=False,
        active_installations=[],
    )
    orch.active_installations = [inst_hb]
    orch.init_installations_light()

    assert hw.get_channel_mode(18) == "pwm"
    assert hw.get_mock_pwm(18) == pytest.approx(0.45, abs=1e-4)
    assert hw.get_channel_mode([5, 6, 13]) == "pwm"
    assert hw.get_desired_channel_brightness([5, 6, 13]) == 80
    assert hw.get_pin_state(5) is False

    # Смена яркости и режима по heartbeat_sync
    inst_hb_updated = SimpleNamespace(
        **{
            **inst_hb.__dict__,
            "light_brightness": 65,
            "flash_pin_mode": "relay",
        }
    )
    orch.active_installations = [inst_hb_updated]
    orch.sync_installations_light_from_heartbeat()
    assert hw.get_mock_pwm(18) == pytest.approx(0.65, abs=1e-4)
    assert hw.get_channel_mode([5, 6, 13]) == "relay"

    # 2. Команда LIGHT_MAIN с pin_mode и brightness в payload
    cmd_light = CommandItem(
        id=101,
        command_type="LIGHT_MAIN",
        is_global=False,
        installation=CommandInstallation(
            id=1,
            light_gpio_pin=18,
            flash_gpio_pin="5,6,13",
            light_pins=[18],
            flash_pins=[5, 6, 13],
        ),
        payload={"state": True, "pin_mode": "pwm", "brightness": 35},
    )
    orch._handle_light(cmd_light, is_flash=False)
    assert hw.get_mock_pwm(18) == pytest.approx(0.35, abs=1e-4)
    assert client.send_command_result.call_args.args[1].status == "done"

    # 3. Команда LIGHT_FLASH в режиме relay с цветом #00FF00 -> дискретные 0/1
    cmd_flash = CommandItem(
        id=102,
        command_type="LIGHT_FLASH",
        is_global=False,
        installation=CommandInstallation(
            id=1,
            light_gpio_pin=18,
            flash_gpio_pin="5,6,13",
            light_pins=[18],
            flash_pins=[5, 6, 13],
        ),
        payload={
            "state": True,
            "color": "#00FF00",
            "pin_mode": "relay",
            "brightness": 50,
        },
    )
    orch._handle_light(cmd_flash, is_flash=True)
    assert (hw.get_pin_state(5), hw.get_pin_state(6), hw.get_pin_state(13)) == (
        False,
        True,
        False,
    )
    assert hw.get_mock_pwm(6) == 0.0

    # Выключаем вспышку перед съёмкой в pwm с яркостью 80%
    orch._handle_light(
        CommandItem(
            id=103,
            command_type="LIGHT_FLASH",
            is_global=False,
            installation=cmd_flash.installation,
            payload={
                "state": False,
                "color": "#FF00FF",
                "pin_mode": "pwm",
                "brightness": 80,
            },
        ),
        is_flash=True,
    )

    # 4. Съёмка с pwm-вспышкой (целевая яркость 80% и #FFFFFF) и восстановлением света 35%
    observed: dict[str, tuple[float, ...]] = {}

    def spy_capture(cam_hw_id: str, **kwargs) -> bytes:
        observed["light"] = (hw.get_mock_pwm(18),)
        observed["flash"] = (
            hw.get_mock_pwm(5),
            hw.get_mock_pwm(6),
            hw.get_mock_pwm(13),
        )
        return MOCK_JPEG_FRAME

    hw.capture_frame = spy_capture  # type: ignore[method-assign]
    inst_for_capture = SimpleNamespace(
        id=1,
        light_gpio_pin=18,
        flash_gpio_pin="5,6,13",
        light_pins=[18],
        flash_pins=[5, 6, 13],
        light_color="#FFFFFF",
        flash_color="#FF00FF",
        light_pin_mode="pwm",
        flash_pin_mode="pwm",
        light_brightness=35,
        flash_brightness=80,
    )
    frame = orch._call_capture_sequence(
        inst=inst_for_capture,
        cam_hw_id="mock-usb-cam-1",
        warmup_frames=0,
        switch_delay_ms=0,
        capture_delay_sec=0.0,
        frame_index=0,
    )
    assert frame == MOCK_JPEG_FRAME
    assert observed["light"] == (0.0,)
    assert observed["flash"] == (
        pytest.approx(0.8, abs=1e-4),
        pytest.approx(0.8, abs=1e-4),
        pytest.approx(0.8, abs=1e-4),
    )
    # После съёмки: свет 35% (0.35), вспышка OFF, её яркость 80% и цвет #FF00FF сохранены
    assert hw.get_mock_pwm(18) == pytest.approx(0.35, abs=1e-4)
    assert hw.get_pin_state(5) is False
    assert hw.get_desired_channel_brightness([5, 6, 13]) == 80
    assert hw.get_desired_channel_color([5, 6, 13]) == "#FF00FF"

    # 5. Команда RELAY_TEST с передачей channel_modes из payload["channels"]
    rgb_relay_steps: list[tuple[bool, bool, bool]] = []
    orig_set_pin = hw.set_pin

    def spy_pin(pin, state, role="gpio", source="manual"):
        orig_set_pin(pin, state, role=role, source=source)
        if pin == 13 and source == "relay_test_cycle":
            rgb_relay_steps.append(
                (hw.get_pin_state(5), hw.get_pin_state(6), hw.get_pin_state(13))
            )

    monkeypatch.setattr(hw, "set_pin", spy_pin)
    cmd_test = CommandItem(
        id=104,
        command_type="RELAY_TEST",
        is_global=False,
        installation=cmd_flash.installation,
        payload={
            "channels": [
                {
                    "installation_id": 1,
                    "role": "light",
                    "pins": [18],
                    "state": True,
                    "pin_mode": "pwm",
                    "brightness": 35,
                },
                {
                    "installation_id": 1,
                    "role": "flash",
                    "pins": [5, 6, 13],
                    "state": False,
                    "color": "#00FF00",
                    "pin_mode": "relay",
                    "brightness": 100,
                },
            ]
        },
    )
    orch._handle_relay_test(cmd_test, duration=0.0)
    assert rgb_relay_steps == [
        (True, False, False),
        (True, True, False),
        (False, True, False),
        (False, True, True),
        (False, False, True),
        (True, False, True),
        (False, False, False),
    ]
    assert hw.get_mock_pwm(18) == pytest.approx(0.35, abs=1e-4)
    assert hw.get_pin_state(5) is False
    hw.cleanup()


def test_relay_test_single_pwm_logs_ramp_and_orchestrator_single_channel_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Одиночный PWM-канал в RELAY_TEST логирует плавный ramp 0% -> 100% -> 0% и тестируется изолированно при выборе одного канала."""
    monkeypatch.setattr("edge_agent.hardware.time.sleep", lambda _s: None)

    cfg = _make_config(tmp_path).model_copy(
        update={"cv_weights_path": tmp_path / "cv_weights.json"}
    )
    hw = HardwareManager(mode="mock", mock_cameras=True)
    client = MagicMock()
    orch = EdgeOrchestrator(config=cfg, client=client, hardware=hw)

    # Исходное состояние обоих каналов: свет 17 (relay, ON), вспышка 27 (pwm, OFF, яркость 60%)
    hw.set_light(17, True, source="manual", pin_mode="relay")
    hw.set_flash(27, False, source="manual", pin_mode="pwm", brightness=60)

    ramp_duties: list[float] = []
    touched_17_during_test: list[str] = []
    orig_set_pwm = hw.set_pwm
    orig_set_pin = hw.set_pin

    def spy_set_pwm(pin, duty, role="gpio", source="manual"):
        if pin == 27 and source == "relay_test_ramp":
            ramp_duties.append(duty)
        if pin == 17 and source.startswith("relay_test"):
            touched_17_during_test.append(source)
        return orig_set_pwm(pin, duty, role=role, source=source)

    def spy_set_pin(pin, state, role="gpio", source="manual"):
        if pin == 17 and source.startswith("relay_test"):
            touched_17_during_test.append(source)
        return orig_set_pin(pin, state, role=role, source=source)

    monkeypatch.setattr(hw, "set_pwm", spy_set_pwm)
    monkeypatch.setattr(hw, "set_pin", spy_set_pin)

    # Передаём в payload["channels"] ТОЛЬКО канал flash (пин 27, режим pwm), хотя у installation есть оба пина 17 и 27
    cmd_single_flash = CommandItem(
        id=201,
        command_type="RELAY_TEST",
        is_global=False,
        installation=CommandInstallation(
            id=1,
            light_gpio_pin=17,
            flash_gpio_pin=27,
            light_pins=[17],
            flash_pins=[27],
            light_pin_mode="relay",
            flash_pin_mode="pwm",
            flash_brightness=60,
        ),
        payload={
            "channels": [
                {
                    "installation_id": 1,
                    "role": "flash",
                    "pins": [27],
                    "state": False,
                    "pin_mode": "pwm",
                    "brightness": 60,
                }
            ]
        },
    )

    caplog.clear()
    with caplog.at_level("INFO"):
        orch._handle_relay_test(cmd_single_flash, duration=1.0)

    # 1. Канал 17 (light) не подмешан и не трогался тестом
    assert touched_17_during_test == []
    assert hw.get_pin_state(17) is True
    res = client.send_command_result.call_args.args[1]
    assert res.status == "done"
    assert res.data == {"pin_states": {"27": False}}

    # 2. Плавный ramp реально прошёл 0.0 -> 1.0 -> 0.0 и вернулся в выключенное состояние
    assert len(ramp_duties) == 41
    assert ramp_duties[0] == 0.0
    assert max(ramp_duties) == 1.0
    assert ramp_duties[-1] == 0.0
    assert hw.get_pin_state(27) is False
    assert hw.get_mock_pwm(27) == 0.0
    assert hw.get_desired_channel_brightness(27) == 60

    # 3. В INFO-логах отчётливо виден старт и плавная смена яркости 0% -> 100% -> 0%
    info_messages = [r.message for r in caplog.records]
    assert any(
        "[RELAY_TEST] BCM 27 (flash) PWM ramp 0% -> 100% -> 0%" in msg
        for msg in info_messages
    )
    step_msgs = [msg for msg in info_messages if "BCM 27 (flash) PWM ramp step:" in msg]
    assert any("0%" in m for m in step_msgs)
    assert any("50%" in m for m in step_msgs)
    assert any("100%" in m for m in step_msgs)
    assert step_msgs[0].endswith("0% (duty=0.00)")
    assert step_msgs[-1].endswith("0% (duty=0.00)")

    # Если до теста flash был включён (brightness=60), после ramp возвращается в 0.6
    hw.set_flash(27, True, source="manual", pin_mode="pwm", brightness=60)
    cmd_single_flash.payload["channels"][0]["state"] = True
    orch._handle_relay_test(cmd_single_flash, duration=0.0)
    assert hw.get_pin_state(27) is True
    assert hw.get_mock_pwm(27) == pytest.approx(0.6, abs=1e-4)
    hw.cleanup()
