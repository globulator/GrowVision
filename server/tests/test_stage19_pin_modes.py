"""Тесты этапа 19: режимы пинов (relay/pwm), яркость (0..100) и канал RELAY_TEST."""

import json
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from server.api.deps import get_db
from server.config import get_settings
from server.core.state import app_state
from server.db.database import Base
from server.db.models import EdgeCommand, Installation, User
from server.main import app
from shared.pins import (
    DEFAULT_RGB_PIN_MODE,
    DEFAULT_SINGLE_PIN_MODE,
    clamp_brightness,
    normalize_pin_mode,
    relay_rgb_cycle_steps,
    validate_brightness,
)
from shared.schemas import CommandInstallation, HeartbeatActiveInstallation

CLIENT_KEY = "test-client-key-stage19"
EDGE_KEY = "test-edge-key-stage19"


@pytest.fixture
def test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_stage19.db"
    engine = create_engine(
        f"sqlite:///{db_file}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    settings = get_settings()
    monkeypatch.setattr(settings, "client_api_key", CLIENT_KEY)
    monkeypatch.setattr(settings, "edge_api_key", EDGE_KEY)

    def override_get_db() -> Generator[Session, None, None]:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app_state.clear()

    yield session_factory, engine

    app.dependency_overrides.clear()
    app_state.clear()
    engine.dispose()


@pytest.fixture
def client(test_env) -> TestClient:
    return TestClient(app)


def _create_user_headers(
    session_factory, role: str = "developer", external_id: str = "dev-19"
) -> dict[str, str]:
    db = session_factory()
    db.add(
        User(
            client_type="telegram",
            external_id=external_id,
            login=f"User-{external_id}",
            role=role,
            is_active=True,
        )
    )
    db.commit()
    db.close()
    return {
        "X-Client-Key": CLIENT_KEY,
        "X-Client-Type": "telegram",
        "X-External-Id": external_id,
    }


def test_shared_pins_modes_brightness_and_cycle():
    """shared/pins.py: normalize_pin_mode, clamp_brightness, validate_brightness, relay_rgb_cycle_steps."""
    assert DEFAULT_SINGLE_PIN_MODE == "relay"
    assert DEFAULT_RGB_PIN_MODE == "pwm"

    assert normalize_pin_mode("RELAY") == "relay"
    assert normalize_pin_mode("  Pwm ") == "pwm"
    assert normalize_pin_mode(None, pins_count=1) == "relay"
    assert normalize_pin_mode(None, pins_count=3) == "pwm"
    assert normalize_pin_mode("", pins_count=3) == "pwm"
    assert normalize_pin_mode("", pins_count=1, default="pwm") == "pwm"

    for bad_mode in ("analog", "triac", 123, True):
        with pytest.raises((ValueError, TypeError)):
            normalize_pin_mode(bad_mode)

    assert clamp_brightness(None, default=80) == 80
    assert clamp_brightness(-15) == 0
    assert clamp_brightness(150) == 100
    assert clamp_brightness("42") == 42
    assert clamp_brightness("invalid", default=55) == 55
    assert clamp_brightness(True, default=60) == 60

    assert validate_brightness(0) == 0
    assert validate_brightness(100) == 100
    for bad_b in (-1, 101, True, "50", 50.5):
        with pytest.raises((ValueError, TypeError)):
            validate_brightness(bad_b)

    steps = relay_rgb_cycle_steps()
    assert steps == [
        (True, False, False),
        (True, True, False),
        (False, True, False),
        (False, True, True),
        (False, False, True),
        (True, False, True),
        (False, False, False),
    ]


def test_schemas_pin_mode_and_brightness_normalization():
    """HeartbeatActiveInstallation и CommandInstallation нормализуют pin_mode и brightness."""
    hb_inst = HeartbeatActiveInstallation(
        id=1,
        light_gpio_pin=17,
        flash_gpio_pin="5,6,13",
    )
    assert hb_inst.light_pin_mode == "relay"
    assert hb_inst.flash_pin_mode == "pwm"
    assert hb_inst.light_brightness == 100
    assert hb_inst.flash_brightness == 100

    cmd_inst = CommandInstallation(
        id=2,
        light_gpio_pin="17,27,22",
        flash_gpio_pin=18,
        light_pin_mode="RELAY",
        flash_pin_mode="pwm",
        light_brightness=45,
        flash_brightness=0,
    )
    assert cmd_inst.light_pin_mode == "relay"
    assert cmd_inst.flash_pin_mode == "pwm"
    assert cmd_inst.light_brightness == 45
    assert cmd_inst.flash_brightness == 0

    with pytest.raises(ValidationError):
        HeartbeatActiveInstallation(
            id=3,
            light_gpio_pin=17,
            flash_gpio_pin=18,
            light_brightness=120,
        )


def test_installations_pin_modes_and_backward_compatibility(
    client: TestClient, test_env
):
    """POST/PATCH/GET /api/installations сохраняют режимы/яркость и дают дефолты старым записям."""
    session_factory, _ = test_env
    dev_hdrs = _create_user_headers(session_factory, "developer", "dev-inst-19")
    bio_hdrs = _create_user_headers(session_factory, "biologist", "bio-inst-19")

    # 1. Старая запись в БД без ключей SystemSetting -> обратная совместимость
    db = session_factory()
    legacy = Installation(
        name="Legacy",
        culture_name="Салат",
        light_gpio_pin=4,
        flash_gpio_pin=5,
        is_archived=False,
    )
    db.add(legacy)
    db.commit()
    legacy_id = legacy.id
    db.close()

    r_legacy_dev = client.get(f"/api/installations/{legacy_id}", headers=dev_hdrs)
    assert r_legacy_dev.status_code == 200
    legacy_data = r_legacy_dev.json()
    assert legacy_data["light_pin_mode"] == "relay"
    assert legacy_data["flash_pin_mode"] == "relay"
    assert legacy_data["light_brightness"] == 100
    assert legacy_data["flash_brightness"] == 100

    # 2. Создание установки: 1 пин по умолчанию relay, 3 пина по умолчанию pwm
    r_create = client.post(
        "/api/installations",
        headers=dev_hdrs,
        json={
            "name": "Смешанный бокс",
            "culture_name": "Базилик",
            "light_gpio_pin": 17,
            "flash_gpio_pin": "5,6,13",
            "light_brightness": 80,
            "flash_brightness": 65,
        },
    )
    assert r_create.status_code == 201
    created = r_create.json()
    assert created["light_pin_mode"] == "relay"
    assert created["flash_pin_mode"] == "pwm"
    assert created["light_brightness"] == 80
    assert created["flash_brightness"] == 65
    inst_id = created["id"]

    # 3. Biologist в GET /api/installations получает метаданные режимов/яркости без GPIO-пинов
    r_bio_get = client.get(f"/api/installations/{inst_id}", headers=bio_hdrs)
    assert r_bio_get.status_code == 200
    bio_data = r_bio_get.json()
    assert "light_gpio_pin" not in bio_data
    assert bio_data["light_pin_mode"] == "relay"
    assert bio_data["flash_pin_mode"] == "pwm"
    assert bio_data["light_brightness"] == 80
    assert bio_data["flash_brightness"] == 65

    # Biologist не может менять pin_mode / brightness через PATCH -> 403
    r_bio_patch = client.patch(
        f"/api/installations/{inst_id}",
        headers=bio_hdrs,
        json={"light_pin_mode": "pwm"},
    )
    assert r_bio_patch.status_code == 403

    # 4. PATCH: null запрещён (422), явная смена режима работает, смена числа пинов сбрасывает дефолт
    r_null = client.patch(
        f"/api/installations/{inst_id}",
        headers=dev_hdrs,
        json={"light_pin_mode": None},
    )
    assert r_null.status_code == 422

    r_null_b = client.patch(
        f"/api/installations/{inst_id}",
        headers=dev_hdrs,
        json={"light_brightness": None},
    )
    assert r_null_b.status_code == 422

    # Переключаем 1-пиновый свет на PWM и меняем яркость
    r_pwm = client.patch(
        f"/api/installations/{inst_id}",
        headers=dev_hdrs,
        json={"light_pin_mode": "PWM", "light_brightness": 40},
    )
    assert r_pwm.status_code == 200
    assert r_pwm.json()["light_pin_mode"] == "pwm"
    assert r_pwm.json()["light_brightness"] == 40

    # Меняем число пинов вспышки с 3 на 1 без явного flash_pin_mode -> автосброс в "relay"
    r_switch = client.patch(
        f"/api/installations/{inst_id}",
        headers=dev_hdrs,
        json={"flash_gpio_pin": 26},
    )
    assert r_switch.status_code == 200
    assert r_switch.json()["flash_pin_mode"] == "relay"

    # Меняем число пинов света с 1 на 3 без явного light_pin_mode -> автосброс в "pwm"
    r_switch_rgb = client.patch(
        f"/api/installations/{inst_id}",
        headers=dev_hdrs,
        json={"light_gpio_pin": "17,27,22"},
    )
    assert r_switch_rgb.status_code == 200
    assert r_switch_rgb.json()["light_pin_mode"] == "pwm"


def test_edge_heartbeat_relays_brightness_and_relay_test_channel(
    client: TestClient, test_env, monkeypatch: pytest.MonkeyPatch
):
    """Heartbeat, /relays, PWM/Relay яркость в /control/light/* и channel в /control/relay-test."""
    session_factory, _ = test_env
    dev_hdrs = _create_user_headers(session_factory, "developer", "dev-ctrl-19")
    monkeypatch.setattr("server.api.control.check_rpi_online", lambda db: None)

    created_cmds: list[tuple[str, dict]] = []

    async def fake_wait_command(cmd_id, timeout_sec, db):
        cmd = db.get(EdgeCommand, cmd_id)
        payload = json.loads(cmd.payload) if cmd.payload else {}
        created_cmds.append((cmd.command_type, payload))
        cmd.status = "done"
        cmd.result_message = "OK"
        db.commit()
        return cmd

    monkeypatch.setattr("server.api.control.wait_command_result", fake_wait_command)

    r_create = client.post(
        "/api/installations",
        headers=dev_hdrs,
        json={
            "name": "PWM & Relay",
            "culture_name": "Томат",
            "light_gpio_pin": "17,27,22",
            "flash_gpio_pin": 18,
            "light_pin_mode": "pwm",
            "flash_pin_mode": "relay",
            "light_brightness": 70,
            "flash_brightness": 100,
        },
    )
    assert r_create.status_code == 201
    inst_id = r_create.json()["id"]

    # 1. /api/edge/heartbeat отдаёт pin_mode и brightness
    r_hb = client.post(
        "/api/edge/heartbeat",
        headers={"X-Edge-Key": EDGE_KEY},
        json={
            "software": {
                "edge_version": "1.0.0",
                "python_version": "3.12",
                "model_name": "mock",
            },
            "hardware": {
                "board_model": "Mock",
                "os_info": "Linux",
                "uptime_sec": 10,
                "cpu_temp_c": 40.0,
                "cpu_usage_percent": 5.0,
                "ram_used_mb": 100,
                "ram_total_mb": 1000,
                "disk_free_gb": 10.0,
                "gpio_mode": "mock",
            },
        },
    )
    assert r_hb.status_code == 200
    hb_inst = r_hb.json()["active_installations"][0]
    assert hb_inst["light_pin_mode"] == "pwm"
    assert hb_inst["flash_pin_mode"] == "relay"
    assert hb_inst["light_brightness"] == 70
    assert hb_inst["flash_brightness"] == 100

    # 2. /api/control/relays и /relays/{id} отдают pin_mode и brightness
    r_relays = client.get("/api/control/relays", headers=dev_hdrs)
    assert r_relays.status_code == 200
    rel_item = r_relays.json()["installations"][0]
    assert rel_item["light_pin_mode"] == "pwm"
    assert rel_item["flash_pin_mode"] == "relay"
    assert rel_item["light_brightness"] == 70
    assert rel_item["flash_brightness"] == 100

    # 3. Запрос яркости для target="all" запрещён (422)
    r_all_b = client.post(
        "/api/control/light/main",
        headers=dev_hdrs,
        json={"target": "all", "brightness": 50},
    )
    assert r_all_b.status_code == 422

    # 4. PWM: изменение только brightness=45 -> state=True, сохранение 45 в БД и payload
    r_pwm_45 = client.post(
        "/api/control/light/main",
        headers=dev_hdrs,
        json={"target": inst_id, "brightness": 45},
    )
    assert r_pwm_45.status_code == 200
    d45 = r_pwm_45.json()
    assert d45["pin_mode"] == "pwm"
    assert d45["brightness"] == 45
    assert d45["effective_state"] is True
    assert created_cmds[-1][0] == "LIGHT_MAIN"
    assert created_cmds[-1][1]["pin_mode"] == "pwm"
    assert created_cmds[-1][1]["brightness"] == 45
    assert created_cmds[-1][1]["state"] is True

    # 5. PWM: brightness=0 -> state=False, brightness=0
    r_pwm_0 = client.post(
        "/api/control/light/main",
        headers=dev_hdrs,
        json={"target": inst_id, "brightness": 0},
    )
    assert r_pwm_0.status_code == 200
    d0 = r_pwm_0.json()
    assert d0["brightness"] == 0
    assert d0["effective_state"] is False
    assert created_cmds[-1][1]["brightness"] == 0
    assert created_cmds[-1][1]["state"] is False

    # 6. PWM: state=True при сохранённой яркости 0 поднимает яркость до 100!
    r_pwm_on = client.post(
        "/api/control/light/main",
        headers=dev_hdrs,
        json={"target": inst_id, "state": True},
    )
    assert r_pwm_on.status_code == 200
    d_on = r_pwm_on.json()
    assert d_on["brightness"] == 100
    assert d_on["effective_state"] is True
    assert created_cmds[-1][1]["brightness"] == 100
    assert created_cmds[-1][1]["state"] is True

    # 7. Relay: дискретная обработка brightness (35 -> state=True, brightness=100; 0 -> False, 0)
    r_rel_35 = client.post(
        "/api/control/light/flash",
        headers=dev_hdrs,
        json={"target": inst_id, "brightness": 35},
    )
    assert r_rel_35.status_code == 200
    assert r_rel_35.json()["pin_mode"] == "relay"
    assert r_rel_35.json()["brightness"] == 100
    assert r_rel_35.json()["effective_state"] is True
    assert created_cmds[-1][0] == "LIGHT_FLASH"
    assert created_cmds[-1][1]["pin_mode"] == "relay"
    assert created_cmds[-1][1]["brightness"] == 100
    assert created_cmds[-1][1]["state"] is True

    r_rel_0 = client.post(
        "/api/control/light/flash",
        headers=dev_hdrs,
        json={"target": inst_id, "brightness": 0},
    )
    assert r_rel_0.status_code == 200
    assert r_rel_0.json()["brightness"] == 0
    assert r_rel_0.json()["effective_state"] is False
    assert created_cmds[-1][1]["brightness"] == 0
    assert created_cmds[-1][1]["state"] is False

    # 8. RELAY_TEST с channel="light", channel="flash" и без channel ("all")
    r_test_light = client.post(
        "/api/control/relay-test",
        headers=dev_hdrs,
        json={"target": inst_id, "channel": "light"},
    )
    assert r_test_light.status_code == 200
    channels_l = created_cmds[-1][1]["channels"]
    assert len(channels_l) == 1
    assert channels_l[0]["role"] == "light"
    assert channels_l[0]["pin_mode"] == "pwm"
    assert channels_l[0]["brightness"] == 100

    r_test_flash = client.post(
        "/api/control/relay-test",
        headers=dev_hdrs,
        json={"target": inst_id, "channel": "flash"},
    )
    assert r_test_flash.status_code == 200
    channels_f = created_cmds[-1][1]["channels"]
    assert len(channels_f) == 1
    assert channels_f[0]["role"] == "flash"
    assert channels_f[0]["pin_mode"] == "relay"
    assert channels_f[0]["brightness"] == 0

    r_test_all = client.post(
        "/api/control/relay-test",
        headers=dev_hdrs,
        json={"target": inst_id},
    )
    assert r_test_all.status_code == 200
    channels_all = created_cmds[-1][1]["channels"]
    assert len(channels_all) == 2

    # 9. /api/edge/commands/claim отдаёт light_pin_mode, flash_pin_mode, light_brightness, flash_brightness
    db = session_factory()
    db.add(
        EdgeCommand(
            command_type="SNAP",
            installation_id=inst_id,
            is_global=False,
            payload=None,
            status="pending",
        )
    )
    db.commit()
    db.close()

    r_claim = client.post(
        "/api/edge/commands/claim",
        headers={"X-Edge-Key": EDGE_KEY},
    )
    assert r_claim.status_code == 200
    claimed_inst = r_claim.json()[0]["installation"]
    assert claimed_inst["light_pin_mode"] == "pwm"
    assert claimed_inst["flash_pin_mode"] == "relay"
    assert claimed_inst["light_brightness"] == 100
    assert claimed_inst["flash_brightness"] == 0
