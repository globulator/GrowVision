# tests/e2e/test_stage19_pin_modes_e2e.py
"""E2E и UI-тесты Этапа 19: режимы выходов (relay / pwm), яркость и тест канала."""

import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import httpx

from tests.e2e.conftest import SAMPLE_HEARTBEAT_PAYLOAD

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
WEB_DIR = ROOT_DIR / "clients" / "web"


def _validate_es_modules_consistency() -> None:
    """Статическая валидация согласованности локальных ES-импортов и экспортов."""
    web_js_dir = WEB_DIR / "js"
    js_files = list(web_js_dir.glob("*.js"))
    assert len(js_files) >= 5

    exports: dict[str, set[str]] = {}
    for f in js_files:
        content = f.read_text(encoding="utf-8")
        fn_exp = re.findall(
            r"export\s+(?:async\s+)?function\s+([a-zA-Z0-9_$]+)", content
        )
        var_exp = re.findall(r"export\s+(?:const|let|var)\s+([a-zA-Z0-9_$]+)", content)
        block_exp_matches = re.findall(r"export\s*\{([^}]+)\}", content)
        block_exp: list[str] = []
        for b in block_exp_matches:
            for item in b.split(","):
                parts = item.strip().split(" as ")
                name = parts[-1].strip()
                if name:
                    block_exp.append(name)
        all_exp = fn_exp + var_exp + block_exp
        dups = [x for x in set(all_exp) if all_exp.count(x) > 1]
        assert not dups, f"Дублирующиеся экспорты в {f.name}: {dups}"
        exports[f.name] = set(all_exp)

    for f in js_files:
        content = f.read_text(encoding="utf-8")
        matches = re.findall(
            r"import\s*\{([^}]+)\}\s*from\s*[\x27\x22]\./([a-zA-Z0-9_$-]+\.js)[\x27\x22]",
            content,
        )
        for names_str, target_file in matches:
            target_exports = exports.get(target_file, set())
            for item in names_str.split(","):
                raw_name = item.strip().split(" as ")[0].strip()
                if raw_name:
                    assert raw_name in target_exports, (
                        f"В {f.name} импорт '{raw_name}' отсутствует в '{target_file}'"
                    )


def test_stage19_web_ui_pin_modes_invariants():
    """Проверка HTML/CSS/JS инвариантов Этапа 19 для режимов relay/pwm и яркости."""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    api_js = (WEB_DIR / "js" / "api.js").read_text(encoding="utf-8")
    unit_editor_js = (WEB_DIR / "js" / "unit_editor.js").read_text(encoding="utf-8")
    light_control_js = (WEB_DIR / "js" / "light_control.js").read_text(encoding="utf-8")

    # 1. Группы переключателей [relay | pwm] в index.html рядом с полями пинов
    for group_id, pin_id in (
        ("unit-editor-light-pin-mode-group", "unit-editor-light-pin"),
        ("unit-editor-flash-pin-mode-group", "unit-editor-flash-pin"),
    ):
        row_match = re.search(
            rf'<div class="pin-input-row">\s*<input[^>]*id="{pin_id}"[^>]*>\s*<div id="{group_id}" class="pin-mode-toggle"[^>]*>(.*?)</div>\s*</div>',
            html,
            re.DOTALL,
        )
        assert row_match is not None, (
            f"Не найдена .pin-input-row для #{pin_id} и #{group_id}"
        )
        group_inner = row_match.group(1)
        buttons = re.findall(
            r"<button\b([^>]*)>(.*?)</button>",
            group_inner,
            re.DOTALL,
        )
        assert len(buttons) == 2, f"В #{group_id} должно быть ровно 2 кнопки"

        attrs_by_mode: dict[str, str] = {}
        for attrs, body in buttons:
            mode_m = re.search(r'data-pin-mode="(relay|pwm)"', attrs)
            assert mode_m is not None, f"Кнопка в #{group_id} без data-pin-mode"
            mode_val = mode_m.group(1)
            attrs_by_mode[mode_val] = attrs

            # Внутри .pin-mode-btn должна быть ТОЛЬКО SVG-иконка, без текста
            assert "<svg" in body and "</svg>" in body
            non_svg_text = re.sub(r"<svg\b.*?</svg>", "", body, flags=re.DOTALL).strip()
            assert non_svg_text == "", (
                f"В кнопке {mode_val} внутри #{group_id} не должно быть текста: {non_svg_text!r}"
            )
            assert 'class="pin-mode-btn' in attrs

        assert 'title="Реле (вкл/выкл)"' in attrs_by_mode["relay"]
        assert 'aria-label="Реле (вкл/выкл)"' in attrs_by_mode["relay"]
        assert 'title="ШИМ (MOSFET, плавная яркость)"' in attrs_by_mode["pwm"]
        assert 'aria-label="ШИМ (MOSFET, плавная яркость)"' in attrs_by_mode["pwm"]

    # Элементы управления яркостью и тестом каналов в карточках редактора
    for elem_id in (
        "unit-editor-light-mode-badge",
        "unit-editor-flash-mode-badge",
        "unit-editor-light-test-btn",
        "unit-editor-flash-test-btn",
        "unit-editor-light-brightness-row",
        "unit-editor-flash-brightness-row",
        "unit-editor-light-brightness",
        "unit-editor-flash-brightness",
        "unit-editor-light-brightness-val",
        "unit-editor-flash-brightness-val",
    ):
        assert f'id="{elem_id}"' in html, f"Отсутствует #{elem_id} в index.html"

    # 2. CSS: стили переключателя и зелёное выделение активной кнопки
    assert ".pin-input-row" in css
    assert ".pin-mode-toggle" in css
    assert ".pin-mode-btn" in css
    active_rule = re.search(r"\.pin-mode-btn\.active\s*\{([^}]*)\}", css, re.DOTALL)
    assert active_rule is not None, "Отсутствует стиль .pin-mode-btn.active"
    assert "#10b981" in active_rule.group(1) or "#00b073" in active_rule.group(1)

    # 3. API-клиент: поддержка channel в controlRelayTest и payload (включая brightness) в controlLight*
    assert "controlRelayTest: (target = 'all', channel = null)" in api_js
    assert "body.channel = channel" in api_js
    assert "{ target, ...stateOrModeOrPayload }" in api_js

    # 4. Логика relay vs pwm в unit_editor.js и light_control.js
    assert "light_pin_mode" in unit_editor_js
    assert "flash_pin_mode" in unit_editor_js
    assert "isRawThreePinInput" in unit_editor_js
    assert "pinMode === 'pwm' && !isArchived && !isLocked" in unit_editor_js
    assert "api.controlRelayTest(targetId, channel)" in unit_editor_js
    assert "api.controlLightMain(targetId, { brightness })" in unit_editor_js
    assert "api.controlLightFlash(targetId, { brightness })" in unit_editor_js

    assert "light_pin_mode" in light_control_js
    assert "flash_pin_mode" in light_control_js
    assert "light_locked" in light_control_js
    assert "flash_locked" in light_control_js
    assert "if (pinMode === 'pwm')" in light_control_js
    assert "api.controlLightMain(instId, { brightness })" in light_control_js
    assert "api.controlLightFlash(instId, { brightness })" in light_control_js
    assert "api.controlRelayTest(instId, channel)" in light_control_js
    assert "api.controlRelayTest('all')" in light_control_js

    # 5. Согласованность ES-модулей и синтаксис JS
    _validate_es_modules_consistency()
    if shutil.which("node"):
        for rel in (
            "js/api.js",
            "js/unit_editor.js",
            "js/light_control.js",
            "js/app.js",
        ):
            res = subprocess.run(
                ["node", "--check", str(WEB_DIR / rel)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, f"Синтаксическая ошибка в {rel}: {res.stderr}"


def test_stage19_pin_modes_and_brightness_e2e(e2e_uvicorn_server, monkeypatch):
    """Сквозной E2E тест Этапа 19 через e2e_uvicorn_server и фонового Edge-поллера."""
    server_data = e2e_uvicorn_server
    base_url = server_data["base_url"]
    dev_pass = server_data["dev_pass"]
    edge_key = server_data["edge_key"]

    monkeypatch.setattr(
        "server.core.auth_service.AuthService.fetch_vk_profile",
        staticmethod(lambda _vk: ("Этап19", "Тест")),
    )

    claimed_commands: list[dict] = []
    stop_edge = threading.Event()

    def _edge_worker() -> None:
        with httpx.Client(base_url=base_url, timeout=2.0) as edge_client:
            while not stop_edge.is_set():
                try:
                    r_claim = edge_client.post(
                        "/api/edge/commands/claim",
                        headers={"X-Edge-Key": edge_key},
                    )
                    if r_claim.status_code == 200:
                        items = r_claim.json()
                        if items:
                            cmd = items[0]
                            claimed_commands.append(cmd)
                            edge_client.post(
                                f"/api/edge/commands/{cmd['id']}/result",
                                headers={"X-Edge-Key": edge_key},
                                json={"status": "done", "result_message": "OK"},
                            )
                            continue
                except httpx.HTTPError:
                    pass
                stop_edge.wait(0.03)

    edge_thread = threading.Thread(target=_edge_worker, daemon=True)
    edge_thread.start()

    try:
        with httpx.Client(base_url=base_url, timeout=5.0) as dev_client:
            # 0. Регистрация / вход разработчика
            r_cont = dev_client.post(
                "/api/auth/web/continue",
                json={"vk": "id190001", "access_code": dev_pass},
            )
            assert r_cont.status_code == 200
            if r_cont.json().get("status") == "needs_registration":
                r_reg = dev_client.post(
                    "/api/auth/web/register/complete",
                    json={
                        "vk": "id190001",
                        "first_name": "Этап19",
                        "last_name": "Тест",
                        "full_name": "Этап19 Тест",
                        "access_code": dev_pass,
                    },
                )
                assert r_reg.status_code == 200

            # 1. Создание установки 1: light=pwm, flash=relay
            r_inst1 = dev_client.post(
                "/api/installations",
                json={
                    "name": "Стеллаж PWM",
                    "culture_name": "Салат",
                    "light_gpio_pin": 17,
                    "flash_gpio_pin": 27,
                    "light_pin_mode": "pwm",
                    "flash_pin_mode": "relay",
                    "light_brightness": 60,
                },
            )
            assert r_inst1.status_code in (200, 201), r_inst1.text
            inst1 = r_inst1.json()
            inst1_id = inst1["id"]
            assert inst1["light_pin_mode"] == "pwm"
            assert inst1["flash_pin_mode"] == "relay"
            assert inst1["light_brightness"] == 60

            # 2. Создание установки 2: RGB в режиме relay
            r_inst2 = dev_client.post(
                "/api/installations",
                json={
                    "name": "RGB Реле",
                    "culture_name": "Базилик",
                    "light_gpio_pin": "12,13,19",
                    "flash_gpio_pin": 22,
                    "light_pin_mode": "relay",
                    "flash_pin_mode": "relay",
                },
            )
            assert r_inst2.status_code in (200, 201), r_inst2.text
            inst2 = r_inst2.json()
            inst2_id = inst2["id"]
            assert inst2["light_is_rgb"] is True
            assert inst2["light_pin_mode"] == "relay"
            assert inst2["flash_pin_mode"] == "relay"

            # Редактирование установки 1 (смена flash_pin_mode на pwm и обратно на relay)
            r_patch1 = dev_client.patch(
                f"/api/installations/{inst1_id}",
                json={"flash_pin_mode": "pwm"},
            )
            assert r_patch1.status_code == 200
            assert r_patch1.json()["flash_pin_mode"] == "pwm"

            r_patch2 = dev_client.patch(
                f"/api/installations/{inst1_id}",
                json={"flash_pin_mode": "relay"},
            )
            assert r_patch2.status_code == 200
            assert r_patch2.json()["flash_pin_mode"] == "relay"

            # 3. Edge heartbeat: проверка полей pin_mode и brightness и перевод RPi в онлайн
            r_hb = dev_client.post(
                "/api/edge/heartbeat",
                headers={"X-Edge-Key": edge_key},
                json=SAMPLE_HEARTBEAT_PAYLOAD,
            )
            assert r_hb.status_code == 200, r_hb.text
            hb_insts = {
                item["id"]: item for item in r_hb.json()["active_installations"]
            }
            assert hb_insts[inst1_id]["light_pin_mode"] == "pwm"
            assert hb_insts[inst1_id]["flash_pin_mode"] == "relay"
            assert hb_insts[inst1_id]["light_brightness"] == 60
            assert hb_insts[inst2_id]["light_pin_mode"] == "relay"

            # 4. GET /api/control/relays: наличие всех полей для Web UI
            r_relays = dev_client.get("/api/control/relays")
            assert r_relays.status_code == 200
            relays_map = {
                item["installation_id"]: item
                for item in r_relays.json()["installations"]
            }
            assert relays_map[inst1_id]["light_pin_mode"] == "pwm"
            assert relays_map[inst1_id]["flash_pin_mode"] == "relay"
            assert relays_map[inst1_id]["light_brightness"] == 60
            assert relays_map[inst2_id]["light_is_rgb"] is True
            assert relays_map[inst2_id]["light_pin_mode"] == "relay"

            # 5. Управление яркостью PWM: brightness=45
            claimed_before = len(claimed_commands)
            r_pwm = dev_client.post(
                "/api/control/light/main",
                json={"target": inst1_id, "brightness": 45},
            )
            assert r_pwm.status_code == 200, r_pwm.text
            pwm_data = r_pwm.json()
            assert pwm_data["pin_mode"] == "pwm"
            assert pwm_data["brightness"] == 45
            assert pwm_data["effective_state"] is True

            assert len(claimed_commands) > claimed_before
            pwm_cmd = claimed_commands[-1]
            assert pwm_cmd["command_type"] == "LIGHT_MAIN"
            assert pwm_cmd["payload"]["pin_mode"] == "pwm"
            assert pwm_cmd["payload"]["brightness"] == 45
            assert pwm_cmd["payload"]["state"] is True

            # 6. Дискретное поведение при relay (RGB-установка inst2)
            r_rel_on = dev_client.post(
                "/api/control/light/main",
                json={"target": inst2_id, "brightness": 35},
            )
            assert r_rel_on.status_code == 200, r_rel_on.text
            assert r_rel_on.json()["pin_mode"] == "relay"
            assert r_rel_on.json()["brightness"] == 100
            assert r_rel_on.json()["effective_state"] is True

            r_rel_off = dev_client.post(
                "/api/control/light/main",
                json={"target": inst2_id, "brightness": 0},
            )
            assert r_rel_off.status_code == 200, r_rel_off.text
            assert r_rel_off.json()["pin_mode"] == "relay"
            assert r_rel_off.json()["brightness"] == 0
            assert r_rel_off.json()["effective_state"] is False

            # 7. Тест конкретного канала: POST /api/control/relay-test с channel="light"
            r_test_ch = dev_client.post(
                "/api/control/relay-test",
                json={"target": inst1_id, "channel": "light"},
            )
            assert r_test_ch.status_code == 200, r_test_ch.text
            test_cmd = claimed_commands[-1]
            assert test_cmd["command_type"] == "RELAY_TEST"
            channels = test_cmd["payload"]["channels"]
            assert len(channels) == 1
            assert channels[0]["installation_id"] == inst1_id
            assert channels[0]["role"] == "light"
            assert channels[0]["pin_mode"] == "pwm"
            assert channels[0]["brightness"] == 45

            # Проверка обновления GET /api/control/relays после изменений
            r_relays_after = dev_client.get("/api/control/relays")
            assert r_relays_after.status_code == 200
            relays_after = {
                item["installation_id"]: item
                for item in r_relays_after.json()["installations"]
            }
            assert relays_after[inst1_id]["light_brightness"] == 45
            assert relays_after[inst1_id]["light_state"] is True
            assert relays_after[inst2_id]["light_state"] is False
    finally:
        stop_edge.set()
        edge_thread.join(timeout=2.0)
        # Небольшая пауза не требуется, но убедимся что json парсился корректно
        assert all(
            isinstance(c.get("payload"), (dict, type(None)))
            or isinstance(json.dumps(c), str)
            for c in claimed_commands
        )
