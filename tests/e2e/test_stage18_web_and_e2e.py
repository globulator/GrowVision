# tests/e2e/test_stage18_web_and_e2e.py
"""E2E и UI-тесты Этапа 18: переразметка кадров, дообучение весов CV и их сброс."""

import io
import json
import re
import shutil
import subprocess
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

from server.db.models import Camera, Capture, PlantMeasurement

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
WEB_DIR = ROOT_DIR / "clients" / "web"


def _make_plants_jpeg_bytes() -> bytes:
    """Создаёт валидный JPEG с двумя зелёными кустами на тёмном фоне для CV-переразметки."""
    img = Image.new("RGB", (320, 240), color=(35, 35, 35))
    draw = ImageDraw.Draw(img)
    draw.ellipse((67, 92, 123, 148), fill=(40, 175, 30))
    draw.ellipse((196, 101, 244, 149), fill=(45, 185, 35))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def test_stage18_web_ui_markup_styles_and_exports():
    """Проверка HTML/CSS/JS инвариантов и ES-модулей Этапа 18."""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    api_js = (WEB_DIR / "js" / "api.js").read_text(encoding="utf-8")
    gallery_js = (WEB_DIR / "js" / "gallery.js").read_text(encoding="utf-8")
    app_js = (WEB_DIR / "js" / "app.js").read_text(encoding="utf-8")
    rpi_js = (WEB_DIR / "js" / "rpi_setup.js").read_text(encoding="utf-8")

    # 1. API-клиент: методы переразметки и калибровки весов CV
    assert "relabelCapture:" in api_js
    assert "/api/captures/${Number(captureId)}/relabel" in api_js
    assert "getCvWeights:" in api_js
    assert "/api/system/weights" in api_js
    assert "resetCvWeights:" in api_js
    assert "/api/system/weights/reset" in api_js

    # 2. HTML-разметка галереи и модалки Raspberry Pi
    for elem_id in (
        "gallery-layer-container",
        "gallery-btn-relabel",
        "gallery-relabel-panel",
        "relabel-count-toggle",
        "relabel-count-input",
        "relabel-area-toggle",
        "relabel-current-area",
        "relabel-area-dir-control",
        "relabel-area-value-input",
        "gallery-relabel-apply-btn",
        "rpi-cv-weights-section",
        "rpi-cv-weights-status",
        "rpi-btn-reset-weights",
    ):
        assert f'id="{elem_id}"' in html, f"Отсутствует элемент #{elem_id} в index.html"

    assert 'data-dir="smaller"' in html
    assert 'data-dir="larger"' in html

    # Секция весов CV размещена строго внутри #modal-rpi-setup
    rpi_modal_match = re.search(
        r'<div id="modal-rpi-setup"[^>]*>(.*?)<!-- Модалка: Ошибки',
        html,
        re.DOTALL,
    )
    assert rpi_modal_match is not None
    assert 'id="rpi-cv-weights-section"' in rpi_modal_match.group(1)
    assert 'id="rpi-btn-reset-weights"' in rpi_modal_match.group(1)

    # 3. Стили для переразметки и блока весов CV
    assert ".gallery-relabel-panel" in css
    assert ".relabel-row" in css
    assert ".rpi-cv-weights-section" in css
    assert ".rpi-cv-weights-row" in css

    # 4. Поведение галереи: доступ биолога к слою Разметка, логика переразметки и колбэк
    assert "currentRole === 'biologist' || currentRole === 'developer'" in gallery_js
    assert "currentLayer = 'raw';" in gallery_js
    assert "export function setGalleryChangedHandler" in gallery_js
    assert "api.relabelCapture" in gallery_js
    assert "decodedFrameSrcs.delete" in gallery_js
    assert "galleryCacheBuster = Date.now()" in gallery_js
    assert "renderCurrentFrame()" in gallery_js
    assert "renderGrowthChart()" in gallery_js
    assert "onGalleryChangedCallback()" in gallery_js

    # 5. Интеграция с app.js и rpi_setup.js
    assert "setGalleryChangedHandler" in app_js
    assert "loadAndRenderUnits({ bustCache: true })" in app_js
    assert "showConfirm" in rpi_js
    assert "api.getCvWeights()" in rpi_js
    assert "api.resetCvWeights()" in rpi_js
    assert "cv_weights_status" in rpi_js

    # 6. Проверка синтаксиса JS, если node установлен
    if shutil.which("node"):
        for rel in (
            "js/api.js",
            "js/gallery.js",
            "js/app.js",
            "js/rpi_setup.js",
        ):
            mod_path = WEB_DIR / rel
            res = subprocess.run(
                ["node", "--check", str(mod_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, f"Синтаксическая ошибка в {rel}: {res.stderr}"


def test_stage18_relabel_and_weights_e2e(e2e_uvicorn_server, monkeypatch):
    """E2E: загрузка кадра от Edge, переразметка биологом, права ролей, статус и сброс весов."""
    server_data = e2e_uvicorn_server
    base_url = server_data["base_url"]
    dev_pass = server_data["dev_pass"]
    bio_pass = server_data["bio_pass"]
    edge_key = server_data["edge_key"]
    media_dir: Path = server_data["media_dir"]
    session_factory = server_data["session_factory"]

    monkeypatch.setattr(
        "server.core.auth_service.AuthService.fetch_vk_profile",
        staticmethod(lambda _vk: ("Этап18", "Тест")),
    )

    def _register_and_login(client: httpx.Client, vk_id: str, code: str) -> None:
        r_cont = client.post(
            "/api/auth/web/continue",
            json={"vk": vk_id, "access_code": code},
        )
        assert r_cont.status_code == 200
        if r_cont.json().get("status") == "needs_registration":
            r_reg = client.post(
                "/api/auth/web/register/complete",
                json={
                    "vk": vk_id,
                    "first_name": "Этап18",
                    "last_name": "Тест",
                    "full_name": "Этап18 Тест",
                    "access_code": code,
                },
            )
            assert r_reg.status_code == 200

    raw_bytes = _make_plants_jpeg_bytes()
    placeholder_ann_bytes = (
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    )

    with httpx.Client(base_url=base_url) as dev_client:
        _register_and_login(dev_client, "id180001", dev_pass)

        # Создаём установку с ArUco
        r_inst = dev_client.post(
            "/api/installations",
            json={
                "name": "Стеллаж Этап 18",
                "culture_name": "Салат",
                "light_gpio_pin": 17,
                "flash_gpio_pin": 27,
                "aruco_size_mm": 50.0,
            },
        )
        assert r_inst.status_code in (200, 201)
        inst_id = r_inst.json()["id"]

        # Регистрируем камеру и привязываем к установке через API
        with session_factory() as db:
            cam = Camera(
                hardware_id="cam-stage18-01",
                auto_name="Камера Этап 18",
                is_online=True,
            )
            db.add(cam)
            db.commit()
            db.refresh(cam)
            cam_id = cam.id

        r_bind = dev_client.post(
            f"/api/cameras/{cam_id}/bind",
            json={"installation_id": inst_id},
        )
        assert r_bind.status_code == 200

        # Загружаем кадр от Edge
        meta = {
            "installation_id": inst_id,
            "camera_hardware_id": "cam-stage18-01",
            "captured_at": "2026-11-30T10:00:00Z",
            "is_manual": False,
            "aruco_area_px": 1000.0,
            "measurements": [
                {
                    "plant_index": 0,
                    "area_px": 1500.0,
                    "width_px": 45.0,
                    "height_px": 42.0,
                    "width_mm": 71.1,
                    "height_mm": 66.4,
                    "area_cm2": 37.5,
                },
            ],
        }
        r_up = dev_client.post(
            "/api/edge/captures",
            headers={"X-Edge-Key": edge_key},
            data={"metadata": json.dumps(meta)},
            files={
                "raw_image": ("raw.jpg", raw_bytes, "image/jpeg"),
                "annotated_image": ("ann.jpg", placeholder_ann_bytes, "image/jpeg"),
            },
        )
        assert r_up.status_code in (200, 201)
        capture_id = r_up.json()["capture_id"]

    # 1. Просмотр кадров в /api/timelapse/{id}/frames (доступен и гостю)
    with httpx.Client(base_url=base_url) as guest_client:
        r_frames_before = guest_client.get(f"/api/timelapse/{inst_id}/frames")
        assert r_frames_before.status_code == 200
        frames_before = r_frames_before.json()["frames"]
        assert len(frames_before) == 1
        assert frames_before[0]["capture_id"] == capture_id
        assert frames_before[0]["plants_count"] == 1

        # Попытка переразметки гостем -> 401/403
        r_guest_relabel = guest_client.post(
            f"/api/captures/{capture_id}/relabel",
            json={"plant_count": 2},
        )
        assert r_guest_relabel.status_code in (401, 403)

        # Попытка чтения/сброса весов гостем -> 401/403
        assert guest_client.get("/api/system/weights").status_code in (401, 403)
        assert guest_client.post("/api/system/weights/reset").status_code in (401, 403)

    # Проверяем исходный ann_<id>.jpg на диске
    ann_path_on_disk = media_dir / str(inst_id) / f"ann_{capture_id}.jpg"
    assert ann_path_on_disk.exists()
    assert ann_path_on_disk.read_bytes() == placeholder_ann_bytes

    # 2. Переразметка биологом (plant_count + area_direction)
    with httpx.Client(base_url=base_url) as bio_client:
        _register_and_login(bio_client, "id180002", bio_pass)

        r_relabel = bio_client.post(
            f"/api/captures/{capture_id}/relabel",
            json={"plant_count": 2, "area_direction": "larger"},
        )
        assert r_relabel.status_code == 200, r_relabel.text
        rel_data = r_relabel.json()
        assert rel_data["status"] == "ok"
        assert rel_data["capture_id"] == capture_id
        assert rel_data["plants_count"] == 2
        assert rel_data["total_area_px"] > 0
        assert rel_data["cv_weights_status"]["is_customized"] is True
        assert rel_data["cv_weights_status"]["correction_count"] >= 1

        # Перезапись ann_<id>.jpg на диске новым изображением
        assert ann_path_on_disk.exists()
        new_ann_bytes = ann_path_on_disk.read_bytes()
        assert new_ann_bytes != placeholder_ann_bytes
        assert len(new_ann_bytes) > len(placeholder_ann_bytes)

        # Отсутствие дубликата Capture и обновление PlantMeasurement в БД
        with session_factory() as db:
            captures_all = db.query(Capture).all()
            assert len(captures_all) == 1
            meas_all = (
                db.query(PlantMeasurement)
                .filter(PlantMeasurement.capture_id == capture_id)
                .order_by(PlantMeasurement.plant_index.asc())
                .all()
            )
            assert len(meas_all) >= 2
            assert sum(m.area_px for m in meas_all) == rel_data["total_area_px"]
            assert rel_data["total_area_px"] != 1500.0

        # Пересчёт /api/timelapse/{id}/frames
        r_frames_after = bio_client.get(f"/api/timelapse/{inst_id}/frames")
        assert r_frames_after.status_code == 200
        frames_after = r_frames_after.json()["frames"]
        assert len(frames_after) == 1
        assert frames_after[0]["plants_count"] == 2
        assert frames_after[0]["total_area_px"] == rel_data["total_area_px"]
        assert frames_after[0]["area_display"] == rel_data["area_display"]

        # Биолог НЕ имеет доступа к GET /api/system/weights и POST /api/system/weights/reset -> 403
        assert bio_client.get("/api/system/weights").status_code == 403
        assert bio_client.post("/api/system/weights/reset").status_code == 403

    # 3. Разработчик проверяет статус весов и сбрасывает их
    with httpx.Client(base_url=base_url) as dev_client:
        _register_and_login(dev_client, "id180001", dev_pass)

        r_w = dev_client.get("/api/system/weights")
        assert r_w.status_code == 200
        w_data = r_w.json()
        assert w_data["is_customized"] is True
        assert w_data["correction_count"] >= 1

        r_st = dev_client.get("/api/system/status")
        assert r_st.status_code == 200
        assert r_st.json()["cv_weights_status"]["is_customized"] is True

        r_reset = dev_client.post("/api/system/weights/reset")
        assert r_reset.status_code == 200
        reset_data = r_reset.json()
        assert reset_data["status"] == "ok"
        assert reset_data["is_customized"] is False
        assert reset_data["correction_count"] == 0

        r_w_after = dev_client.get("/api/system/weights")
        assert r_w_after.status_code == 200
        assert r_w_after.json()["is_customized"] is False
        assert r_w_after.json()["correction_count"] == 0
