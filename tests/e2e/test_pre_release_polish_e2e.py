# tests/e2e/test_pre_release_polish_e2e.py
"""E2E и UI-инвариант тесты предрелизной полировки (auth без ВК, GPIO regex/порядок, RGB relay/pwm, галерея)."""

import io
import json
import re
import threading
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

from tests.e2e.conftest import SAMPLE_HEARTBEAT_PAYLOAD
from tests.e2e.test_stage19_pin_modes_e2e import _validate_es_modules_consistency

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
WEB_DIR = ROOT_DIR / "clients" / "web"


def _make_tiny_jpeg() -> bytes:
    """JPEG с зелёными кустами для E2E-тестов галереи и переразметки."""
    img = Image.new("RGB", (320, 240), color=(35, 35, 35))
    draw = ImageDraw.Draw(img)
    draw.ellipse((67, 92, 123, 148), fill=(40, 175, 30))
    draw.ellipse((196, 101, 244, 149), fill=(45, 185, 35))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def test_pre_release_web_ui_invariants():
    """Проверка HTML/CSS/JS инвариантов всех 4 задач предрелизной полировки."""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    auth_js = (WEB_DIR / "js" / "auth.js").read_text(encoding="utf-8")
    profile_js = (WEB_DIR / "js" / "profile.js").read_text(encoding="utf-8")
    unit_editor_js = (WEB_DIR / "js" / "unit_editor.js").read_text(encoding="utf-8")
    light_control_js = (WEB_DIR / "js" / "light_control.js").read_text(encoding="utf-8")
    gallery_js = (WEB_DIR / "js" / "gallery.js").read_text(encoding="utf-8")

    # 1. Авторизация и регистрация без обязательного ВК + префиксы VK:/TG: в сессиях
    vk_input_match = re.search(r'<input[^>]*id="login-vk"[^>]*>', html)
    assert vk_input_match is not None
    assert "required" not in vk_input_match.group(0)
    assert "необязательно" in html.lower()

    assert "Не удалось автоматически получить имя из ВКонтакте" not in auth_js
    assert "hasVkName" not in auth_js
    assert "vk: vk || null" in auth_js
    assert "Контакт не указан" in auth_js
    assert "removeAttribute('href')" in auth_js

    assert "VK: " in profile_js
    assert "TG: " in profile_js
    assert "Не указан" in profile_js

    # 2. Редактор установок: порядок полей GPIO, placeholder, regex-парсер и RGB relay vs pwm
    grid_match = re.search(
        r'<div class="unit-editor-grid">(.*?)</div>\s*<div id="unit-editor-error"',
        html,
        re.DOTALL,
    )
    assert grid_match is not None
    grid_html = grid_match.group(1)
    assert (
        grid_html.index('id="unit-editor-light-card"')
        < grid_html.index('id="unit-editor-flash-card"')
        < grid_html.index('id="unit-editor-color-panel"')
        < grid_html.index('id="unit-editor-day-night-card"')
        < grid_html.index('id="unit-editor-light-pin"')
        < grid_html.index('id="unit-editor-flash-pin"')
        < grid_html.index('id="unit-editor-interval"')
        < grid_html.index('id="unit-editor-camera"')
    )
    assert 'placeholder="17 или 17, 27, 22"' in html

    for elem_id in (
        "unit-color-panel-body",
        "unit-color-relay-body",
        "unit-color-relay-r",
        "unit-color-relay-g",
        "unit-color-relay-b",
        "unit-color-relay-preview",
        "unit-color-relay-hex",
    ):
        assert f'id="{elem_id}"' in html

    assert "PIN_ALLOWED_CHARS_RE" in unit_editor_js
    assert "syncColorPanelMode" in unit_editor_js
    assert "unit-color-relay-body" in unit_editor_js
    assert "unit-color-panel-body" in unit_editor_js

    assert "light-inst-rgb-relay-row" in light_control_js
    assert "rgb-relay-mini-btn" in light_control_js
    assert "color-picker" not in light_control_js
    assert ".unit-color-relay-body" in css
    assert ".light-inst-rgb-relay-row" in css

    # 3. Галерея: сохранение выбранного кадра при переключении слоя
    assert "preserveSelection = false" in gallery_js
    assert "loadCameraFrames({ preserveSelection: true })" in gallery_js
    assert "prevCaptureId" in gallery_js

    _validate_es_modules_consistency()


def test_pre_release_auth_without_vk_and_sessions_e2e(e2e_uvicorn_server):
    """E2E: веб-регистрация без контакта ВК, очистка ВК в профиле и сессии с VK/TG/web."""
    server_data = e2e_uvicorn_server
    base_url = server_data["base_url"]
    dev_pass = server_data["dev_pass"]
    bio_pass = server_data["bio_pass"]
    client_key = server_data["client_key"]

    # 1. Веб-регистрация биолога БЕЗ контакта ВК (vk=None)
    with httpx.Client(base_url=base_url) as bio_client:
        r_cont = bio_client.post(
            "/api/auth/web/continue",
            json={"vk": None, "access_code": bio_pass},
        )
        assert r_cont.status_code == 200, r_cont.text
        cont = r_cont.json()
        assert cont["status"] == "needs_registration"
        assert cont["action"] == "register"
        assert cont["role"] == "biologist"
        assert cont["vk_handle"] is None
        assert cont["vk_url"] is None
        assert cont["first_name"] is None
        assert cont["last_name"] is None

        r_reg = bio_client.post(
            "/api/auth/web/register/complete",
            json={
                "vk": None,
                "first_name": "Алиса",
                "last_name": "БезВК",
                "full_name": "Алиса БезВК",
                "access_code": bio_pass,
            },
        )
        assert r_reg.status_code == 200, r_reg.text
        reg = r_reg.json()
        assert reg["role"] == "biologist"
        assert reg["login"] == "Алиса БезВК"
        assert reg["vk_handle"] is None
        assert reg["vk_url"] is None

        r_me = bio_client.get("/api/auth/me")
        assert r_me.status_code == 200
        me = r_me.json()
        assert me["external_id"].startswith("web:")
        assert me["vk_handle"] is None
        assert me["vk_url"] is None

    # 2. Telegram-пользователь для проверки префикса TG в списке сессий
    with httpx.Client(base_url=base_url) as cli_client:
        cli_client.post(
            "/api/auth/telegram/contact",
            headers={"X-Client-Key": client_key},
            json={
                "telegram_id": 77112233,
                "username": "tg_polish_user",
                "first_name": "Илья",
                "last_name": "ТГ",
            },
        )
        cli_client.post(
            "/api/auth/login",
            headers={"X-Client-Key": client_key},
            json={
                "client_type": "telegram",
                "external_id": "77112233",
                "password": bio_pass,
                "login": "Илья ТГ",
            },
        )

    # 3. Разработчик с ВК, проверка очистки ВК в профиле и списка сессий
    with httpx.Client(base_url=base_url) as dev_client:
        r_dev_reg = dev_client.post(
            "/api/auth/web/register/complete",
            json={
                "vk": "https://vk.com/dev_polish",
                "first_name": "Дев",
                "last_name": "Полиш",
                "full_name": "Дев Полиш",
                "access_code": dev_pass,
            },
        )
        assert r_dev_reg.status_code == 200, r_dev_reg.text
        assert r_dev_reg.json()["vk_handle"] == "@dev_polish"

        r_sess = dev_client.get("/api/auth/sessions")
        assert r_sess.status_code == 200
        sessions = r_sess.json()
        assert any(
            s["client_type"] == "web"
            and s["external_id"].startswith("web:")
            and s["vk_handle"] is None
            for s in sessions
        )
        assert any(
            s["client_type"] == "web"
            and s["vk_handle"] == "@dev_polish"
            and s["vk_url"] == "https://vk.com/dev_polish"
            for s in sessions
        )
        assert any(
            s["client_type"] == "telegram"
            and s["telegram_username"] == "tg_polish_user"
            and s["telegram_url"] == "https://t.me/tg_polish_user"
            for s in sessions
        )

        # Очистка контакта ВК в профиле переводит external_id в web:<uuid>
        r_patch = dev_client.patch(
            "/api/auth/me",
            json={
                "login": "Дев Полиш",
                "first_name": "Дев",
                "last_name": "Полиш",
                "vk": "",
            },
        )
        assert r_patch.status_code == 200, r_patch.text
        patched = r_patch.json()
        assert patched["external_id"].startswith("web:")
        assert patched["vk_handle"] is None
        assert patched["vk_url"] is None


def test_pre_release_pins_rgb_relay_and_gallery_e2e(e2e_uvicorn_server):
    """E2E: ввод пинов с пробелами/разделителями, RGB в режиме relay vs pwm, и кадры/переразметка галереи."""
    server_data = e2e_uvicorn_server
    base_url = server_data["base_url"]
    dev_pass = server_data["dev_pass"]
    edge_key = server_data["edge_key"]
    session_factory = server_data["session_factory"]

    stop_edge = threading.Event()

    def _edge_worker() -> None:
        with httpx.Client(base_url=base_url, timeout=2.0) as edge_client:
            while not stop_edge.is_set():
                try:
                    r_claim = edge_client.post(
                        "/api/edge/commands/claim",
                        headers={"X-Edge-Key": edge_key},
                    )
                    if r_claim.status_code == 200 and r_claim.json():
                        cmd = r_claim.json()[0]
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
        with httpx.Client(base_url=base_url) as dev_client:
            r_reg = dev_client.post(
                "/api/auth/web/register/complete",
                json={
                    "vk": None,
                    "first_name": "Тестер",
                    "last_name": "Установок",
                    "full_name": "Тестер Установок",
                    "access_code": dev_pass,
                },
            )
            assert r_reg.status_code == 200, r_reg.text

            # 1. Создание установки с пинами через пробелы и смешанные разделители
            r_inst = dev_client.post(
                "/api/installations",
                json={
                    "name": "Полиш RGB",
                    "culture_name": "Руккола",
                    "light_gpio_pin": "17 27 22",
                    "flash_gpio_pin": "12, 13  19",
                    "light_pin_mode": "relay",
                    "flash_pin_mode": "pwm",
                },
            )
            assert r_inst.status_code in (200, 201), r_inst.text
            inst = r_inst.json()
            inst_id = inst["id"]
            assert inst["light_gpio_pin"] == "17,27,22"
            assert inst["flash_gpio_pin"] == "12,13,19"
            assert inst["light_is_rgb"] is True
            assert inst["flash_is_rgb"] is True
            assert inst["light_pin_mode"] == "relay"
            assert inst["flash_pin_mode"] == "pwm"

            # Невалидные пины отклоняются
            for bad_pins in ("-1 2 3", "17,abc,22", "17 17 22"):
                r_bad = dev_client.post(
                    "/api/installations",
                    json={
                        "name": "Плохая",
                        "culture_name": "Тест",
                        "light_gpio_pin": bad_pins,
                        "flash_gpio_pin": 5,
                    },
                )
                assert r_bad.status_code == 422

            # Переводим RPi в онлайн через heartbeat
            r_hb = dev_client.post(
                "/api/edge/heartbeat",
                headers={"X-Edge-Key": edge_key},
                json=SAMPLE_HEARTBEAT_PAYLOAD,
            )
            assert r_hb.status_code == 200, r_hb.text

            # 2. Управление RGB в режиме relay цветами 0/255 и переключение на pwm
            for hex_color in ("#FF00FF", "#00FF00", "#000000"):
                r_col = dev_client.post(
                    "/api/control/light/main",
                    json={"target": inst_id, "color": hex_color},
                )
                assert r_col.status_code == 200, r_col.text
                assert r_col.json()["color"] == hex_color

            r_pwm = dev_client.patch(
                f"/api/installations/{inst_id}",
                json={"light_pin_mode": "pwm"},
            )
            assert r_pwm.status_code == 200
            assert r_pwm.json()["light_pin_mode"] == "pwm"

            # 3. Кадры галереи и переразметка с обновлением area_display
            from server.db.models import Camera

            with session_factory() as db:
                cam = Camera(
                    hardware_id="cam-polish-01",
                    auto_name="Камера Полиш",
                    installation_id=inst_id,
                    is_online=True,
                )
                db.add(cam)
                db.commit()

            jpeg = _make_tiny_jpeg()
            capture_ids = []
            for idx in range(3):
                meta = {
                    "installation_id": inst_id,
                    "camera_hardware_id": "cam-polish-01",
                    "captured_at": f"2026-11-30T1{idx}:00:00Z",
                    "is_manual": False,
                    "aruco_area_px": 1000.0,
                    "measurements": [
                        {
                            "plant_index": 0,
                            "area_px": 1000.0 * (idx + 1),
                            "width_px": 40.0,
                            "height_px": 40.0,
                            "width_mm": 63.2,
                            "height_mm": 63.2,
                            "area_cm2": 10.0 * (idx + 1),
                        }
                    ],
                }
                r_up = dev_client.post(
                    "/api/edge/captures",
                    headers={"X-Edge-Key": edge_key},
                    data={"metadata": json.dumps(meta)},
                    files={
                        "raw_image": (f"raw_{idx}.jpg", jpeg, "image/jpeg"),
                        "annotated_image": (f"ann_{idx}.jpg", jpeg, "image/jpeg"),
                    },
                )
                assert r_up.status_code in (200, 201), r_up.text
                capture_ids.append(r_up.json()["capture_id"])

            r_frames = dev_client.get(f"/api/timelapse/{inst_id}/frames?limit=50")
            assert r_frames.status_code == 200
            frames = r_frames.json()["frames"]
            assert len(frames) == 3
            assert [f["capture_id"] for f in frames] == capture_ids
            assert all(f["raw_url"] and f["annotated_url"] for f in frames)

            # Переразметка первого кадра (не последнего) обновляет area_display
            first_cid = capture_ids[0]
            r_relabel = dev_client.post(
                f"/api/captures/{first_cid}/relabel",
                json={"plant_count": 2, "area_value": 42.5},
            )
            assert r_relabel.status_code == 200, r_relabel.text
            rel_data = r_relabel.json()
            assert rel_data["plants_count"] == 2
            assert rel_data["area_display"]

            r_frames_after = dev_client.get(f"/api/timelapse/{inst_id}/frames?limit=50")
            assert r_frames_after.status_code == 200
            first_after = next(
                f
                for f in r_frames_after.json()["frames"]
                if f["capture_id"] == first_cid
            )
            assert first_after["area_display"] == rel_data["area_display"]
    finally:
        stop_edge.set()
        edge_thread.join(timeout=2.0)
