# tests/e2e/test_stage17_web_and_e2e.py
"""E2E и UI-тесты Этапа 17: шапка и бургер, права ролей, БД, ВК-вход, офлайн ESP, ONNX/HSV и интервал mock."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
WEB_DIR = ROOT_DIR / "clients" / "web"


def test_stage17_web_ui_markup_styles_and_roles():
    """Проверка HTML/CSS/JS инвариантов Этапа 17 (шапка, бургер, роли, БД, ВК, ESP, Live, mock)."""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    app_js = (WEB_DIR / "js" / "app.js").read_text(encoding="utf-8")
    api_js = (WEB_DIR / "js" / "api.js").read_text(encoding="utf-8")
    auth_js = (WEB_DIR / "js" / "auth.js").read_text(encoding="utf-8")
    profile_js = (WEB_DIR / "js" / "profile.js").read_text(encoding="utf-8")
    light_js = (WEB_DIR / "js" / "light_control.js").read_text(encoding="utf-8")
    climate_js = (WEB_DIR / "js" / "climate.js").read_text(encoding="utf-8")
    db_js = (WEB_DIR / "js" / "db_maintenance.js").read_text(encoding="utf-8")
    rpi_js = (WEB_DIR / "js" / "rpi_setup.js").read_text(encoding="utf-8")
    live_js = (WEB_DIR / "js" / "cameras" / "camera_live.js").read_text(
        encoding="utf-8"
    )

    # 1. Шапка, .header-inner и мобильное бургер-меню
    assert 'class="header-inner"' in html
    assert 'id="header-burger-btn"' in html
    assert 'id="mobile-nav-drawer"' in html
    for nav_id in (
        "mobile-nav-profile",
        "mobile-nav-light",
        "mobile-nav-climate",
        "mobile-nav-cameras",
        "mobile-nav-rpi",
        "mobile-nav-db",
        "mobile-nav-login",
        "mobile-nav-logout",
    ):
        assert f'id="{nav_id}"' in html

    assert ".header-inner" in css
    assert "@media (max-width: 768px)" in css
    assert ".header-burger-btn" in css
    assert ".mobile-nav-drawer" in css
    assert "toggleMobileNav" in app_js
    assert "closeMobileNav" in app_js

    # CSS-инвариант бургер-меню: десктопное скрытие имеет специфичность выше .btn-icon,
    # а внутри @media (max-width: 768px) бургер показывается с той же/высшей специфичностью.
    desktop_css, _, mobile_tail = css.partition("@media (max-width: 768px)")
    assert re.search(
        r"(?:\.btn-icon\.header-burger-btn|#header-burger-btn)\s*\{[^}]*display:\s*none\s*;",
        desktop_css,
    ), "Десктопное скрытие бургера должно иметь специфичность выше .btn-icon"
    mobile_768_block = mobile_tail.split("@media", 1)[0]
    assert re.search(
        r"(?:\.btn-icon\.header-burger-btn|#header-burger-btn)\s*\{[^}]*display:\s*inline-flex\s*;",
        mobile_768_block,
    ), "Мобильное правило @media (max-width: 768px) должно показывать бургер"
    assert re.search(
        r"\.mobile-nav-drawer\.hidden[^{]*\{[^}]*display:\s*none\s*!important\s*;",
        css,
    ), ".mobile-nav-drawer.hidden должно быть скрыто с !important"

    # 2. Права ролей и вынос #btn-light-menu из #header-dev-slot
    dev_slot_match = re.search(
        r'<div id="header-dev-slot"[^>]*>(.*?)</div>', html, re.DOTALL
    )
    assert dev_slot_match is not None
    dev_slot_html = dev_slot_match.group(1)
    assert 'id="btn-rpi-setup"' in dev_slot_html
    assert 'id="btn-db-menu"' in dev_slot_html
    assert 'id="btn-light-menu"' not in dev_slot_html
    assert 'id="btn-light-menu"' in html
    assert "canUseLightControl" in light_js
    assert "currentRole === 'biologist' || currentRole === 'developer'" in light_js
    assert "btn-climate-menu" in climate_js

    # 3. Отдельная кнопка и модалка БД (вне модалки RPi)
    rpi_modal_match = re.search(
        r'<div id="modal-rpi-setup"[^>]*>(.*?)<!-- Модалка: Ошибки',
        html,
        re.DOTALL,
    )
    assert rpi_modal_match is not None
    assert 'id="btn-db-menu"' not in rpi_modal_match.group(1)
    assert 'id="modal-db-maintenance"' in html
    for action in ("media_only", "current_session", "units_and_cameras", "full_reset"):
        assert f'data-db-action="{action}"' in html
    assert "showConfirm(" in db_js
    assert "/api/system/db/status" in api_js
    assert "/api/system/db/maintenance" in api_js

    # 4. Единый ВК-вход/регистрация + профиль и сессии
    assert 'id="modal-register"' not in html
    assert 'id="login-vk"' in html
    assert 'id="login-password"' in html
    assert 'id="login-password-toggle"' in html
    assert 'id="login-step-1"' in html
    assert 'id="login-step-2"' in html
    assert 'id="reg-vk-link"' in html
    assert 'id="reg-name-hint"' in html
    assert 'id="reg-first-name"' in html
    assert 'id="reg-last-name"' in html
    assert 'id="reg-back-btn"' in html
    assert "/api/auth/web/continue" in api_js
    assert "/api/auth/web/register/complete" in api_js
    assert "webContinue" in auth_js
    assert "aria-pressed" in auth_js
    assert "disabled = false" in auth_js
    assert "readOnly = false" in auth_js
    assert "Имя и фамилия подтянуты из ВКонтакте (можно изменить)" in auth_js
    assert (
        "Не удалось автоматически получить имя из ВКонтакте — введите вручную"
        in auth_js
    )
    assert 'id="profile-vk-input"' in html
    assert "vk_handle" in profile_js
    assert "vk_url" in profile_js
    assert "telegram_url" in profile_js
    assert "noopener noreferrer" in profile_js

    # 5. Офлайн-состояние ESP в Web UI
    assert 'id="climate-esp-offline-banner"' in html
    assert ".climate-esp-offline-banner" in css
    assert "climate-esp-offline-banner" in climate_js
    assert "roleAllowed && online" in climate_js
    assert "lastEspOnline" in climate_js

    # 6. Переключатель сегментации в Live без auto
    assert 'id="live-seg-mode-auto"' not in html
    assert 'data-seg-mode="auto"' not in html
    assert 'id="live-seg-mode-onnx"' in html
    assert 'id="live-seg-mode-hsv"' in html
    assert "available_segmentation_modes" in live_js
    assert "onnx_available" in live_js
    assert "onnx_unavailable_reason" in live_js

    # 7. Интервал съёмки эмуляции (mock) во вкладке RPi, но не в карточках/расписании/галерее
    assert 'id="rpi-mock-interval-section"' in html
    assert 'id="rpi-mock-interval-input"' in html
    assert 'id="rpi-mock-interval-save-btn"' in html
    assert "mock_capture_interval_sec" in rpi_js
    assert "hwMode === 'mock'" in rpi_js
    for mod_name in ("units.js", "unit_editor.js", "gallery.js"):
        mod_text = (WEB_DIR / "js" / mod_name).read_text(encoding="utf-8")
        assert "mock_capture_interval_sec" not in mod_text

    # 8. Node.js проверка синтаксиса ES-модулей, если node установлен
    if shutil.which("node"):
        for rel in (
            "js/api.js",
            "js/db_maintenance.js",
            "js/auth.js",
            "js/profile.js",
            "js/climate.js",
            "js/light_control.js",
            "js/rpi_setup.js",
            "js/cameras/camera_live.js",
            "js/app.js",
        ):
            mod_path = WEB_DIR / rel
            res = subprocess.run(
                ["node", "--check", str(mod_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, f"Синтаксическая ошибка в {rel}: {res.stderr}"


def test_stage17_vk_auth_roles_and_sessions_e2e(e2e_uvicorn_server, monkeypatch):
    """E2E проверка единого ВК-входа/регистрации, bio-pass, инвайтов, профиля, сессий и прав ролей."""
    server_data = e2e_uvicorn_server
    base_url = server_data["base_url"]
    dev_pass = server_data["dev_pass"]
    bio_pass = server_data["bio_pass"]
    client_key = server_data["client_key"]

    def fake_fetch_vk(vk_handle: str):
        if "unknown_404" in vk_handle:
            from fastapi import HTTPException

            raise HTTPException(status_code=400, detail="Страница ВКонтакте не найдена")
        return ("Мария", "Гроувижн")

    monkeypatch.setattr(
        "server.core.auth_service.AuthService.fetch_vk_profile",
        staticmethod(fake_fetch_vk),
    )

    with httpx.Client(base_url=base_url) as bio_client:
        # 1. Шаг 1 ВК-входа с bio-pass (новый пользователь) -> needs_registration
        r_cont = bio_client.post(
            "/api/auth/web/continue",
            json={"vk": "https://vk.com/id555001", "access_code": bio_pass},
        )
        assert r_cont.status_code == 200
        cont_data = r_cont.json()
        assert cont_data["status"] == "needs_registration"
        assert cont_data["action"] == "register"
        assert cont_data["role"] == "biologist"
        assert cont_data["vk_handle"] == "@id555001"
        assert cont_data["vk_url"] == "https://vk.com/id555001"
        assert cont_data["first_name"] == "Мария"
        assert cont_data["last_name"] == "Гроувижн"

        # 2. Шаг 2: завершение регистрации (пользователь может отредактировать фамилию)
        r_reg = bio_client.post(
            "/api/auth/web/register/complete",
            json={
                "vk": "https://vk.com/id555001",
                "first_name": "Мария",
                "last_name": "Полевая",
                "full_name": "Мария Полевая",
                "access_code": bio_pass,
            },
        )
        assert r_reg.status_code == 200
        reg_data = r_reg.json()
        assert reg_data["role"] == "biologist"
        assert reg_data["login"] == "Мария Полевая"
        assert reg_data["vk_handle"] == "@id555001"
        assert reg_data["vk_url"] == "https://vk.com/id555001"
        assert "gv_session" in bio_client.cookies

        # 3. Проверка /web/me и /me
        r_me = bio_client.get("/api/auth/web/me")
        assert r_me.status_code == 200
        me_data = r_me.json()
        assert me_data["authenticated"] is True
        assert me_data["vk_handle"] == "@id555001"
        assert me_data["vk_url"] == "https://vk.com/id555001"

        # 4. Обновление профиля (включая ВК) через PATCH /api/auth/me
        r_patch = bio_client.patch(
            "/api/auth/me",
            json={
                "login": "Мария Новая",
                "first_name": "Мария",
                "last_name": "Новая",
                "vk": "https://vk.com/maria_new",
            },
        )
        assert r_patch.status_code == 200
        patched = r_patch.json()
        assert patched["login"] == "Мария Новая"
        assert patched["vk_handle"] == "@maria_new"
        assert patched["vk_url"] == "https://vk.com/maria_new"

        # 5. Выход и повторный вход тем же ВК -> сразу status=ok, action=login
        bio_client.post("/api/auth/web/logout")
        r_relogin = bio_client.post(
            "/api/auth/web/continue",
            json={"vk": "@maria_new", "access_code": bio_pass},
        )
        assert r_relogin.status_code == 200
        relogin_data = r_relogin.json()
        assert relogin_data["status"] == "ok"
        assert relogin_data["action"] == "login"
        assert relogin_data["role"] == "biologist"
        assert relogin_data["vk_handle"] == "@maria_new"

        # 6. Права ролей биолога: свет/реле доступны (не 403), БД/system-status запрещены (403)
        assert bio_client.get("/api/control/relays").status_code == 200
        assert (
            bio_client.post(
                "/api/control/day-night",
                json={
                    "target": "all",
                    "enabled": False,
                    "day_start": "08:00",
                    "day_end": "22:00",
                },
            ).status_code
            == 200
        )
        assert bio_client.get("/api/system/db/status").status_code == 403
        assert (
            bio_client.post(
                "/api/system/db/maintenance",
                json={"action": "media_only", "confirm": True},
            ).status_code
            == 403
        )
        assert bio_client.get("/api/system/status").status_code == 403
        assert (
            bio_client.patch(
                "/api/system/settings",
                json={"mock_capture_interval_sec": 15},
            ).status_code
            == 403
        )

    # 7. Telegram-сессия + инвайт-код + список сессий разработчика
    with httpx.Client(base_url=base_url) as cli_client:
        cli_client.post(
            "/api/auth/telegram/contact",
            headers={"X-Client-Key": client_key},
            json={
                "telegram_id": 88001122,
                "username": "tg_bio_user",
                "first_name": "Олег",
                "last_name": "Ботаник",
            },
        )
        cli_client.post(
            "/api/auth/login",
            headers={"X-Client-Key": client_key},
            json={
                "client_type": "telegram",
                "external_id": "88001122",
                "password": bio_pass,
                "login": "Олег Ботаник",
            },
        )

    with httpx.Client(base_url=base_url) as dev_client:
        # Вход разработчика через ВК
        r_dev_cont = dev_client.post(
            "/api/auth/web/continue",
            json={"vk": "id1", "access_code": dev_pass},
        )
        assert r_dev_cont.status_code == 200
        assert r_dev_cont.json()["status"] == "needs_registration"
        r_dev_reg = dev_client.post(
            "/api/auth/web/register/complete",
            json={
                "vk": "id1",
                "first_name": "Девелопер",
                "last_name": "Тест",
                "full_name": "Девелопер Тест",
                "access_code": dev_pass,
            },
        )
        assert r_dev_reg.status_code == 200
        assert r_dev_reg.json()["role"] == "developer"

        # Проверка инвайта для нового ВК-пользователя
        r_inv = dev_client.post("/api/auth/invites")
        assert r_inv.status_code == 200
        invite_code = r_inv.json()["code"]

        with httpx.Client(base_url=base_url) as inv_client:
            r_inv_cont = inv_client.post(
                "/api/auth/web/continue",
                json={"vk": "https://vk.com/bio_invite", "access_code": invite_code},
            )
            assert r_inv_cont.status_code == 200
            assert r_inv_cont.json()["status"] == "needs_registration"
            r_inv_reg = inv_client.post(
                "/api/auth/web/register/complete",
                json={
                    "vk": "https://vk.com/bio_invite",
                    "first_name": "Инвайт",
                    "last_name": "Биолог",
                    "full_name": "Инвайт Биолог",
                    "access_code": invite_code,
                },
            )
            assert r_inv_reg.status_code == 200
            assert r_inv_reg.json()["role"] == "biologist"

        # Список сессий содержит vk_handle/vk_url для web и telegram_url для telegram
        r_sess = dev_client.get("/api/auth/sessions")
        assert r_sess.status_code == 200
        sessions = r_sess.json()
        web_sessions = [s for s in sessions if s["client_type"] == "web"]
        tg_sessions = [s for s in sessions if s["client_type"] == "telegram"]
        assert any(
            s["vk_handle"] == "@maria_new" and s["vk_url"] == "https://vk.com/maria_new"
            for s in web_sessions
        )
        assert any(
            s["telegram_url"] == "https://t.me/tg_bio_user"
            and s["telegram_username"] == "tg_bio_user"
            for s in tg_sessions
        )


def test_stage17_db_maintenance_and_mock_interval_e2e(e2e_uvicorn_server, monkeypatch):
    """E2E проверка 4 режимов обслуживания БД и настройки mock_capture_interval_sec."""
    server_data = e2e_uvicorn_server
    base_url = server_data["base_url"]
    dev_pass = server_data["dev_pass"]
    edge_key = server_data["edge_key"]
    session_factory = server_data["session_factory"]

    monkeypatch.setattr(
        "server.core.auth_service.AuthService.fetch_vk_profile",
        staticmethod(lambda _vk: ("Админ", "Тест")),
    )

    from server.db.models import Camera, Installation

    with session_factory() as db:
        inst = Installation(
            name="БД Тест Установка",
            culture_name="Базилик",
            light_gpio_pin=17,
            flash_gpio_pin=27,
            is_archived=False,
        )
        db.add(inst)
        db.flush()
        cam = Camera(
            hardware_id="cam-db-17",
            auto_name="Камера БД 17",
            installation_id=inst.id,
            is_online=True,
        )
        db.add(cam)
        db.commit()
        inst_id = inst.id

    with httpx.Client(base_url=base_url) as client:
        # Вход разработчика
        client.post(
            "/api/auth/web/continue",
            json={"vk": "id777", "access_code": dev_pass},
        )
        r_reg = client.post(
            "/api/auth/web/register/complete",
            json={
                "vk": "id777",
                "first_name": "Админ",
                "last_name": "Тест",
                "full_name": "Админ Тест",
                "access_code": dev_pass,
            },
        )
        assert r_reg.status_code == 200

        # Проверка mock_capture_interval_sec в /api/system/status и PATCH /api/system/settings
        r_sys = client.get("/api/system/status")
        assert r_sys.status_code == 200
        assert r_sys.json()["settings"]["mock_capture_interval_sec"] == 10

        r_patch_sys = client.patch(
            "/api/system/settings",
            json={"mock_capture_interval_sec": 30},
        )
        assert r_patch_sys.status_code == 200
        assert r_patch_sys.json()["mock_capture_interval_sec"] == 30

        # Загружаем кадр от Edge (в изолированный media_dir)
        img_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xdb"
        meta = {
            "installation_id": inst_id,
            "camera_hardware_id": "cam-db-17",
            "captured_at": "2026-11-29T10:00:00Z",
            "is_manual": False,
        }
        r_up = client.post(
            "/api/edge/captures",
            headers={"X-Edge-Key": edge_key},
            data={"metadata": json.dumps(meta)},
            files={
                "raw_image": ("raw.jpg", img_bytes, "image/jpeg"),
                "annotated_image": ("ann.jpg", img_bytes, "image/jpeg"),
            },
        )
        assert r_up.status_code in (200, 201)

        # Статус БД
        r_db_st = client.get("/api/system/db/status")
        assert r_db_st.status_code == 200
        st_payload = r_db_st.json()
        assert "server_started_at" in st_payload
        assert "database_url_masked" in st_payload
        assert st_payload["stats"]["users"] >= 1
        assert st_payload["stats"]["installations"] == 1
        assert st_payload["stats"]["cameras"] == 1
        assert st_payload["stats"]["captures"] == 1
        assert st_payload["stats"]["media_files"] >= 2

        # Без confirm=true -> 400
        r_no_conf = client.post(
            "/api/system/db/maintenance",
            json={"action": "media_only", "confirm": False},
        )
        assert r_no_conf.status_code == 400

        # 1. media_only
        r_m1 = client.post(
            "/api/system/db/maintenance",
            json={"action": "media_only", "confirm": True},
        )
        assert r_m1.status_code == 200
        m1 = r_m1.json()
        assert m1["status"] == "ok"
        assert m1["stats"]["captures"] == 0
        assert m1["stats"]["media_files"] == 0
        assert m1["stats"]["installations"] == 1

        # 2. current_session
        r_m2 = client.post(
            "/api/system/db/maintenance",
            json={"action": "current_session", "confirm": True},
        )
        assert r_m2.status_code == 200
        assert r_m2.json()["status"] == "ok"
        assert r_m2.json()["current_user_preserved"] is True

        # 3. units_and_cameras
        r_m3 = client.post(
            "/api/system/db/maintenance",
            json={"action": "units_and_cameras", "confirm": True},
        )
        assert r_m3.status_code == 200
        m3 = r_m3.json()
        assert m3["stats"]["installations"] == 0
        assert m3["stats"]["cameras"] == 0
        assert m3["stats"]["users"] >= 1

        # 4. full_reset -> сбрасывает и пользователей
        r_m4 = client.post(
            "/api/system/db/maintenance",
            json={"action": "full_reset", "confirm": True},
        )
        assert r_m4.status_code == 200
        m4 = r_m4.json()
        assert m4["current_user_preserved"] is False
        assert m4["stats"]["users"] == 0

        # После full_reset сессия превращается в Гостя
        r_me_after = client.get("/api/auth/web/me")
        assert r_me_after.status_code == 200
        assert r_me_after.json()["authenticated"] is False
        assert r_me_after.json()["role"] == "guest"


def test_stage17_live_segmentation_capabilities_e2e(e2e_uvicorn_server, monkeypatch):
    """E2E проверка полей segmentation_mode, available_segmentation_modes, onnx_available и onnx_unavailable_reason."""
    server_data = e2e_uvicorn_server
    base_url = server_data["base_url"]
    dev_pass = server_data["dev_pass"]
    edge_key = server_data["edge_key"]
    session_factory = server_data["session_factory"]

    monkeypatch.setattr(
        "server.core.auth_service.AuthService.fetch_vk_profile",
        staticmethod(lambda _vk: ("Live", "Dev")),
    )

    from server.db.models import Camera

    with session_factory() as db:
        cam = Camera(
            hardware_id="cam-live-17",
            auto_name="Камера Live 17",
            is_online=True,
        )
        db.add(cam)
        db.commit()
        cam_id = cam.id

    with httpx.Client(base_url=base_url) as client:
        # Heartbeat с явным onnx_available=False
        hb = {
            "software": {
                "edge_version": "0.1.0",
                "python_version": "3.12.0",
                "model_name": "none",
                "onnx_available": False,
                "onnx_unavailable_reason": "Модель ONNX не найдена на устройстве",
                "available_segmentation_modes": ["hsv"],
            },
            "hardware": {
                "board_model": "Mock",
                "os_info": "Linux",
                "uptime_sec": 60,
                "cpu_temp_c": 42.0,
                "cpu_usage_percent": 5.0,
                "ram_used_mb": 256,
                "ram_total_mb": 4096,
                "disk_free_gb": 12.0,
                "gpio_mode": "mock",
            },
            "hardware_mode": "mock",
            "offline_queue_count": 0,
            "detected_cameras": [
                {"hardware_id": "cam-live-17", "auto_name": "Камера Live 17"}
            ],
        }
        r_hb = client.post(
            "/api/edge/heartbeat",
            headers={"X-Edge-Key": edge_key},
            json=hb,
        )
        assert r_hb.status_code == 200

        client.post(
            "/api/auth/web/continue",
            json={"vk": "id900", "access_code": dev_pass},
        )
        client.post(
            "/api/auth/web/register/complete",
            json={
                "vk": "id900",
                "first_name": "Live",
                "last_name": "Dev",
                "full_name": "Live Dev",
                "access_code": dev_pass,
            },
        )

        # GET /api/cameras/{id}/live/status возвращает capabilities
        r_status = client.get(f"/api/cameras/{cam_id}/live/status")
        assert r_status.status_code == 200
        st = r_status.json()
        assert st["segmentation_mode"] == "hsv"
        assert st["available_segmentation_modes"] == ["hsv"]
        assert st["onnx_available"] is False
        assert st["onnx_unavailable_reason"] == "Модель ONNX не найдена на устройстве"
