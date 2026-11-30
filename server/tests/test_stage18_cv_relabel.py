"""Тесты этапа 18: калибровка CV-весов, переразметка снимков и сброс весов."""

from __future__ import annotations

import io
import json
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from server.api import edge as edge_api
from server.api.deps import create_session_cookie, get_db
from server.config import get_settings
from server.core import cv_calibration_service, relabel_service
from server.core.rate_limit import login_limiter
from server.core.state import app_state
from server.db.database import Base
from server.db.models import (
    Camera,
    Capture,
    EdgeCommand,
    Installation,
    PlantMeasurement,
    User,
)
from server.main import app
from shared.cv_calibration import (
    DEFAULT_CV_WEIGHTS,
    apply_relabel_feedback,
    build_cv_weights_status,
    get_default_cv_weights,
    is_weights_customized,
    load_cv_weights_file,
    normalize_cv_weights_state,
    reset_cv_weights_state,
    save_cv_weights_file,
)

DEV_PASSWORD = "dev-secret-password"
BIO_PASSWORD = "bio-secret-password"
CLIENT_KEY = "client-secret-key"
EDGE_KEY = "edge-secret-key"


def _make_jpeg_bytes(
    color: tuple[int, int, int] = (40, 120, 40), size: tuple[int, int] = (160, 120)
) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


@pytest.fixture
def stage18_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Изолированное окружение БД, медиа-директории и cv_weights.json."""
    db_file = tmp_path / "stage18.db"
    db_url = f"sqlite:///{db_file}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    weights_file = tmp_path / "cv_weights.json"

    settings = get_settings()
    monkeypatch.setattr(settings, "database_url", db_url)
    monkeypatch.setattr(settings, "client_api_key", CLIENT_KEY)
    monkeypatch.setattr(settings, "edge_api_key", EDGE_KEY)
    monkeypatch.setattr(settings, "developer_password", DEV_PASSWORD)
    monkeypatch.setattr(settings, "biologist_password", BIO_PASSWORD)
    monkeypatch.setattr(edge_api, "get_media_dir", lambda: media_dir)
    monkeypatch.setattr(
        cv_calibration_service,
        "get_weights_file_path",
        lambda: weights_file,
    )

    def override_get_db() -> Generator[Session, None, None]:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app_state.clear()
    login_limiter._attempts.clear()

    yield session_factory, engine, media_dir, weights_file

    app.dependency_overrides.clear()
    app_state.clear()
    login_limiter._attempts.clear()
    engine.dispose()


@pytest.fixture
def client(stage18_env) -> TestClient:
    return TestClient(app)


def _make_web_cookies(
    session_factory,
    *,
    role: str,
    external_id: str,
    login: str,
) -> dict[str, str]:
    now = datetime.now(UTC)
    with session_factory() as db:
        u = User(
            client_type="web",
            external_id=external_id,
            login=login,
            role=role,
            is_active=True,
            authorized_at=now,
            last_active_at=now,
        )
        db.add(u)
        db.commit()
        db.refresh(u)
        cookie_val = create_session_cookie(u)
    return {"gv_session": cookie_val}


def _seed_capture(
    session_factory,
    media_dir: Path,
    *,
    suffix: str = "1",
    aruco_area_px: float | None = 1000.0,
    aruco_size_mm: float | None = 50.0,
    write_raw: bool = True,
) -> tuple[int, int, Path, Path]:
    with session_factory() as db:
        inst = Installation(
            name=f"Стеллаж {suffix}",
            culture_name="Базилик",
            light_gpio_pin=17,
            flash_gpio_pin=27,
            aruco_size_mm=aruco_size_mm,
        )
        db.add(inst)
        db.flush()

        cam = Camera(
            hardware_id=f"cam-hw-{suffix}",
            auto_name=f"Cam {suffix}",
            installation_id=inst.id,
            is_online=True,
        )
        db.add(cam)
        db.flush()

        cap = Capture(
            installation_id=inst.id,
            camera_id=cam.id,
            captured_at=datetime(2026, 11, 1, 10, 0, 0, tzinfo=UTC),
            is_manual=False,
            aruco_area_px=aruco_area_px,
            raw_image_path="",
            annotated_image_path="",
        )
        db.add(cap)
        db.flush()

        cap.raw_image_path = f"media/{inst.id}/raw_{cap.id}.jpg"
        cap.annotated_image_path = f"media/{inst.id}/ann_{cap.id}.jpg"
        inst_dir = media_dir / str(inst.id)
        inst_dir.mkdir(parents=True, exist_ok=True)
        raw_path = inst_dir / f"raw_{cap.id}.jpg"
        ann_path = inst_dir / f"ann_{cap.id}.jpg"
        if write_raw:
            raw_path.write_bytes(_make_jpeg_bytes((35, 130, 45)))
        ann_path.write_bytes(_make_jpeg_bytes((80, 80, 80)))

        db.add(
            PlantMeasurement(
                capture_id=cap.id,
                plant_index=0,
                area_px=1000.0,
                width_px=40.0,
                height_px=25.0,
                width_mm=20.0,
                height_mm=12.5,
                area_cm2=25.0,
            )
        )
        db.commit()
        return inst.id, cap.id, raw_path, ann_path


# ---------------------------------------------------------------------------
# 1. Unit-тесты shared/cv_calibration.py
# ---------------------------------------------------------------------------


def test_cv_calibration_weights_up_down_and_reset(tmp_path: Path):
    """Проверяет коррекцию весов вверх/вниз, клампинг, историю и сброс."""
    state = reset_cv_weights_state()
    assert not is_weights_customized(state)
    assert state["weights"] == get_default_cv_weights()

    # plant_count > detected_count + area_direction="larger"
    s1 = apply_relabel_feedback(
        state,
        detected_count=1,
        detected_area_px=1000.0,
        plant_count=3,
        area_direction="larger",
        capture_id=10,
    )
    assert is_weights_customized(s1)
    assert s1["correction_count"] == 1
    assert len(s1["feedback_history"]) == 1
    assert s1["weights"]["min_area_factor"] < DEFAULT_CV_WEIGHTS["min_area_factor"]
    assert s1["weights"]["merge_distance_px"] < DEFAULT_CV_WEIGHTS["merge_distance_px"]
    assert s1["weights"]["watershed_factor"] == pytest.approx(0.35)
    assert s1["weights"]["h_min"] < DEFAULT_CV_WEIGHTS["h_min"]
    assert s1["weights"]["h_max"] > DEFAULT_CV_WEIGHTS["h_max"]
    assert s1["weights"]["s_min"] < DEFAULT_CV_WEIGHTS["s_min"]
    assert s1["weights"]["v_min"] < DEFAULT_CV_WEIGHTS["v_min"]
    assert s1["weights"]["onnx_threshold"] < DEFAULT_CV_WEIGHTS["onnx_threshold"]

    # Повторное plant_count > detected_count увеличивает watershed_factor
    s2 = apply_relabel_feedback(
        s1,
        detected_count=2,
        detected_area_px=1200.0,
        plant_count=4,
        area_value=1500.0,
        capture_id=11,
    )
    assert s2["weights"]["watershed_factor"] > s1["weights"]["watershed_factor"]
    assert s2["correction_count"] == 2

    # plant_count < detected_count + area_value < detected_area_px
    s3 = apply_relabel_feedback(
        s2,
        detected_count=5,
        detected_area_px=2000.0,
        plant_count=2,
        area_value=1100.0,
        capture_id=12,
    )
    assert s3["weights"]["min_area_factor"] > s2["weights"]["min_area_factor"]
    assert s3["weights"]["merge_distance_px"] > s2["weights"]["merge_distance_px"]
    assert s3["weights"]["watershed_factor"] < s2["weights"]["watershed_factor"]
    assert s3["weights"]["h_min"] > s2["weights"]["h_min"]
    assert s3["weights"]["h_max"] < s2["weights"]["h_max"]
    assert s3["weights"]["s_min"] > s2["weights"]["s_min"]
    assert s3["weights"]["v_min"] > s2["weights"]["v_min"]
    assert s3["weights"]["onnx_threshold"] > s2["weights"]["onnx_threshold"]

    # Клампинг и лимит истории в 100 записей
    clamped = normalize_cv_weights_state(
        {
            "weights": {
                "h_min": 150,
                "h_max": 20,
                "s_min": -10,
                "v_min": 999,
                "onnx_threshold": 5.0,
                "min_area_factor": 0.01,
                "merge_distance_px": 99,
                "watershed_factor": 2.0,
            },
            "correction_count": -3,
            "feedback_history": [{"i": i} for i in range(150)],
        }
    )
    assert clamped["weights"]["h_min"] == 150
    assert clamped["weights"]["h_max"] == 150  # h_min <= h_max
    assert clamped["weights"]["s_min"] == 0
    assert clamped["weights"]["v_min"] == 255
    assert clamped["weights"]["onnx_threshold"] == 0.95
    assert clamped["weights"]["min_area_factor"] == 0.1
    assert clamped["weights"]["merge_distance_px"] == 31
    assert clamped["weights"]["watershed_factor"] == 0.9
    assert clamped["correction_count"] == 0
    assert len(clamped["feedback_history"]) == 100

    # Сохранение/загрузка файла и статус
    fpath = tmp_path / "weights.json"
    assert load_cv_weights_file(fpath) == reset_cv_weights_state()
    save_cv_weights_file(fpath, s3)
    loaded = load_cv_weights_file(fpath)
    assert loaded["correction_count"] == 3
    status_obj = build_cv_weights_status(loaded)
    assert status_obj["is_customized"] is True
    assert status_obj["history_count"] == 3
    assert status_obj["defaults"] == DEFAULT_CV_WEIGHTS


# ---------------------------------------------------------------------------
# 2. API переразметки POST /api/captures/{capture_id}/relabel
# ---------------------------------------------------------------------------


def test_capture_relabel_updates_annotated_measurements_and_timelapse(
    client: TestClient,
    stage18_env,
):
    """Переразметка перезаписывает ann_<id>.jpg, не создаёт новый Capture и обновляет таймлапс."""
    session_factory, _, media_dir, weights_file = stage18_env
    inst_id, cap_id, _, ann_path = _seed_capture(session_factory, media_dir)
    bio_cookies = _make_web_cookies(
        session_factory, role="biologist", external_id="bio-1", login="bio1"
    )
    dev_cookies = _make_web_cookies(
        session_factory, role="developer", external_id="dev-1", login="dev1"
    )

    old_ann_bytes = ann_path.read_bytes()

    # 1. Биолог переразмечает кадр: 3 растения и суммарная площадь 2000 px
    resp = client.post(
        f"/api/captures/{cap_id}/relabel",
        cookies=bio_cookies,
        json={"plant_count": 3, "area_value": 2000.0},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "ok"
    assert data["capture_id"] == cap_id
    assert data["plants_count"] == 3
    assert data["total_area_px"] == pytest.approx(2000.0)
    # 2000 px / 1000 aruco_px * (50/10)^2 = 2.0 * 25 = 50.0 см²
    assert data["total_area_cm2"] == pytest.approx(50.0, abs=0.05)
    assert data["cv_weights_status"]["is_customized"] is True
    assert data["cv_weights_status"]["correction_count"] == 1
    assert weights_file.is_file()

    # ann_<id>.jpg перезаписан валидным JPEG, количество Capture не выросло
    new_ann_bytes = ann_path.read_bytes()
    assert new_ann_bytes != old_ann_bytes
    with Image.open(io.BytesIO(new_ann_bytes)) as im:
        assert im.format == "JPEG"

    with session_factory() as db:
        assert db.query(Capture).count() == 1
        meas = (
            db.query(PlantMeasurement)
            .filter(PlantMeasurement.capture_id == cap_id)
            .order_by(PlantMeasurement.plant_index.asc())
            .all()
        )
        assert [m.plant_index for m in meas] == [0, 1, 2]
        assert sum(m.area_px for m in meas) == pytest.approx(2000.0)
        assert all(m.area_cm2 is not None and m.area_cm2 > 0 for m in meas)

        sync_cmd = (
            db.query(EdgeCommand)
            .filter(EdgeCommand.command_type == "SYNC_CV_WEIGHTS")
            .first()
        )
        assert sync_cmd is not None
        assert sync_cmd.is_global is True
        assert sync_cmd.status == "pending"

    # 2. График/таймлапс сразу отражает пересчитанные замеры
    tl_resp = client.get(f"/api/timelapse/{inst_id}/frames")
    assert tl_resp.status_code == 200
    frames = tl_resp.json()["frames"]
    assert len(frames) == 1
    assert frames[0]["plants_count"] == 3
    assert frames[0]["total_area_px"] == pytest.approx(2000.0)
    assert frames[0]["total_area_cm2"] == pytest.approx(50.0, abs=0.05)

    # 3. Разработчик также имеет доступ (area_direction="smaller")
    resp2 = client.post(
        f"/api/captures/{cap_id}/relabel",
        cookies=dev_cookies,
        json={"area_direction": "smaller"},
    )
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["plants_count"] == 3
    assert data2["total_area_px"] < 2000.0
    assert data2["cv_weights_status"]["correction_count"] == 2


def test_capture_relabel_with_mocked_vision_pipeline(
    client: TestClient,
    stage18_env,
    monkeypatch: pytest.MonkeyPatch,
):
    """Если _run_vision_relabel возвращает размеченный кадр и замеры CV, они сохраняются."""
    session_factory, _, media_dir, _ = stage18_env
    _, cap_id, _, ann_path = _seed_capture(session_factory, media_dir)
    bio_cookies = _make_web_cookies(
        session_factory, role="biologist", external_id="bio-mock", login="biomock"
    )
    custom_jpeg = _make_jpeg_bytes((15, 220, 60), size=(100, 80))

    monkeypatch.setattr(
        relabel_service,
        "_run_vision_relabel",
        lambda **kwargs: (
            custom_jpeg,
            [
                {
                    "plant_index": 0,
                    "area_px": 700.0,
                    "width_px": 30.0,
                    "height_px": 25.0,
                },
                {
                    "plant_index": 1,
                    "area_px": 500.0,
                    "width_px": 25.0,
                    "height_px": 20.0,
                },
            ],
            1000.0,
        ),
    )

    resp = client.post(
        f"/api/captures/{cap_id}/relabel",
        cookies=bio_cookies,
        json={"plant_count": 2},
    )
    assert resp.status_code == 200
    assert ann_path.read_bytes() == custom_jpeg
    assert resp.json()["plants_count"] == 2
    assert resp.json()["total_area_px"] == pytest.approx(1200.0)


def test_capture_relabel_errors_and_permissions(
    client: TestClient,
    stage18_env,
):
    """Проверяет 401 гостю, 404 без кадра/сырого файла и 422 при невалидном теле."""
    session_factory, _, media_dir, _ = stage18_env
    _, cap_id, raw_path, _ = _seed_capture(session_factory, media_dir, suffix="1")
    _, cap_no_file_id, _, _ = _seed_capture(
        session_factory, media_dir, suffix="2", write_raw=False
    )
    bio_cookies = _make_web_cookies(
        session_factory, role="biologist", external_id="bio-err", login="bioerr"
    )

    # Гость -> 401
    guest_resp = client.post(
        f"/api/captures/{cap_id}/relabel",
        json={"plant_count": 2},
    )
    assert guest_resp.status_code == 401

    # Пустое тело -> 422
    empty_resp = client.post(
        f"/api/captures/{cap_id}/relabel",
        cookies=bio_cookies,
        json={},
    )
    assert empty_resp.status_code == 422

    # Отрицательный plant_count / нулевой area_value -> 422
    bad_val_resp = client.post(
        f"/api/captures/{cap_id}/relabel",
        cookies=bio_cookies,
        json={"plant_count": -1},
    )
    assert bad_val_resp.status_code == 422

    bad_area_resp = client.post(
        f"/api/captures/{cap_id}/relabel",
        cookies=bio_cookies,
        json={"area_value": 0},
    )
    assert bad_area_resp.status_code == 422

    # Несуществующий capture -> 404
    not_found_resp = client.post(
        "/api/captures/999999/relabel",
        cookies=bio_cookies,
        json={"plant_count": 1},
    )
    assert not_found_resp.status_code == 404

    # Нет сырого файла на диске -> 404
    no_raw_resp = client.post(
        f"/api/captures/{cap_no_file_id}/relabel",
        cookies=bio_cookies,
        json={"plant_count": 1},
    )
    assert no_raw_resp.status_code == 404
    assert raw_path.is_file()


# ---------------------------------------------------------------------------
# 3. Системные эндпоинты весов, heartbeat и /api/system/status
# ---------------------------------------------------------------------------


def test_system_weights_reset_heartbeat_and_status(
    client: TestClient,
    stage18_env,
):
    """Проверяет GET/POST весов, права (dev OK, bio 403, guest 401), heartbeat и status."""
    session_factory, _, media_dir, _ = stage18_env
    _, cap_id, _, _ = _seed_capture(session_factory, media_dir)
    bio_cookies = _make_web_cookies(
        session_factory, role="biologist", external_id="bio-sys", login="biosys"
    )
    dev_cookies = _make_web_cookies(
        session_factory, role="developer", external_id="dev-sys", login="devsys"
    )

    # Права доступа
    assert client.get("/api/system/weights").status_code == 401
    assert client.post("/api/system/weights/reset").status_code == 401
    assert client.get("/api/system/weights", cookies=bio_cookies).status_code == 403
    assert (
        client.post("/api/system/weights/reset", cookies=bio_cookies).status_code == 403
    )

    # После relabel веса кастомизированы
    rel = client.post(
        f"/api/captures/{cap_id}/relabel",
        cookies=bio_cookies,
        json={"plant_count": 2, "area_direction": "larger"},
    )
    assert rel.status_code == 200

    w_resp = client.get("/api/system/weights", cookies=dev_cookies)
    assert w_resp.status_code == 200
    w_data = w_resp.json()
    assert w_data["is_customized"] is True
    assert w_data["correction_count"] == 1

    # Алиас /api/system/cv-weights
    w_alias = client.get("/api/system/cv-weights", cookies=dev_cookies)
    assert w_alias.status_code == 200
    assert w_alias.json() == w_data

    # /api/system/status включает cv_weights_status
    st_resp = client.get("/api/system/status", cookies=dev_cookies)
    assert st_resp.status_code == 200
    assert st_resp.json()["cv_weights_status"]["is_customized"] is True

    # Heartbeat передаёт актуальные cv_weights
    hb_payload = {
        "software": {
            "edge_version": "1.0.0",
            "python_version": "3.12",
            "model_name": "none",
            "cv_weights_customized": True,
            "cv_correction_count": 1,
        },
        "hardware": {
            "board_model": "Mock",
            "os_info": "Linux",
            "uptime_sec": 10,
            "cpu_temp_c": 40.0,
            "cpu_usage_percent": 10.0,
            "ram_used_mb": 100,
            "ram_total_mb": 1000,
            "disk_free_gb": 10.0,
            "gpio_mode": "mock",
        },
        "detected_cameras": [],
    }
    hb_resp = client.post(
        "/api/edge/heartbeat",
        headers={"X-Edge-Key": EDGE_KEY},
        json=hb_payload,
    )
    assert hb_resp.status_code == 200
    hb_data = hb_resp.json()
    assert hb_data["cv_weights"] is not None
    assert hb_data["cv_weights"]["correction_count"] == 1
    assert hb_data["cv_weights"]["weights"] == w_data["weights"]

    # Сброс к заводским (даже при RPi офлайн -> 200 OK и EdgeCommand RESET_CV_WEIGHTS)
    reset_resp = client.post("/api/system/weights/reset", cookies=dev_cookies)
    assert reset_resp.status_code == 200
    reset_data = reset_resp.json()
    assert reset_data["status"] == "ok"
    assert reset_data["is_customized"] is False
    assert reset_data["correction_count"] == 0
    assert reset_data["weights"] == DEFAULT_CV_WEIGHTS

    with session_factory() as db:
        reset_cmd = (
            db.query(EdgeCommand)
            .filter(EdgeCommand.command_type == "RESET_CV_WEIGHTS")
            .first()
        )
        assert reset_cmd is not None
        assert reset_cmd.is_global is True
        assert reset_cmd.status == "pending"
        assert json.loads(reset_cmd.payload)["weights"] == DEFAULT_CV_WEIGHTS

    # Алиас сброса тоже работает
    reset_alias = client.post("/api/system/cv-weights/reset", cookies=dev_cookies)
    assert reset_alias.status_code == 200
    assert reset_alias.json()["is_customized"] is False

    # В /api/system/status теперь is_customized == False
    st_after = client.get("/api/system/status", cookies=dev_cookies)
    assert st_after.status_code == 200
    assert st_after.json()["cv_weights_status"]["is_customized"] is False


def test_calculate_capture_area_display_and_multi_plant_consistency(
    client: TestClient,
    stage18_env,
):
    """Единый расчёт суммарной площади кадра (calculate_capture_area_display) во всех эндпоинтах."""
    from server.core.area import calculate_capture_area_display

    assert calculate_capture_area_display(None, 1000.0, 50.0) is None
    assert calculate_capture_area_display([], 1000.0, 50.0) is None

    # Без ArUco: суммирует и округляет через round()
    assert (
        calculate_capture_area_display(
            [{"area_px": 100.6}, {"area_px": 200.0}],
            None,
            None,
        )
        == "301 px"
    )

    # С ArUco: суммирует area_cm2 если заданы у всех
    assert (
        calculate_capture_area_display(
            [
                {"area_px": 500.0, "area_cm2": 12.5},
                {"area_px": 500.0, "area_cm2": 15.26},
            ],
            1000.0,
            50.0,
        )
        == "27.8 см²"
    )

    # С ArUco без area_cm2 у части замеров: пересчитывает по total_area_px
    assert (
        calculate_capture_area_display(
            [
                {"area_px": 600.0, "area_cm2": None},
                {"area_px": 400.0, "area_cm2": 10.0},
            ],
            1000.0,
            50.0,
        )
        == "25.0 см²"
    )

    # Проверка согласованности в БД: 2 растения -> 1000 + 600 = 1600 px -> 40.0 см²
    session_factory, _, media_dir, _ = stage18_env
    inst_id, cap_id, _, _ = _seed_capture(session_factory, media_dir, suffix="multi")
    with session_factory() as db:
        db.add(
            PlantMeasurement(
                capture_id=cap_id,
                plant_index=1,
                area_px=600.0,
                width_px=30.0,
                height_px=20.0,
                width_mm=15.0,
                height_mm=10.0,
                area_cm2=15.0,
            )
        )
        db.commit()

    # 1. Галерея / таймлапс
    tl_resp = client.get(f"/api/timelapse/{inst_id}/frames")
    assert tl_resp.status_code == 200
    assert tl_resp.json()["frames"][0]["area_display"] == "40.0 см²"

    # 2. Карточка установки (last_area_display)
    inst_resp = client.get("/api/installations")
    assert inst_resp.status_code == 200
    inst_item = next(x for x in inst_resp.json() if x["id"] == inst_id)
    assert inst_item["last_area_display"] == "40.0 см²"

    # 3. Тестовый снимок через /api/edge/captures с 2 растениями (без ArUco -> round(100.6 + 200.0) = 301 px)
    img_bytes = _make_jpeg_bytes((40, 120, 40), size=(80, 60))
    meta_payload = {
        "installation_id": inst_id,
        "camera_hardware_id": "cam-hw-multi",
        "captured_at": "2026-11-01T12:00:00Z",
        "is_test": True,
        "aruco_area_px": None,
        "measurements": [
            {"plant_index": 0, "area_px": 100.6},
            {"plant_index": 1, "area_px": 200.0},
        ],
    }
    snap_resp = client.post(
        "/api/edge/captures",
        headers={"X-Edge-Key": EDGE_KEY},
        data={"metadata": json.dumps(meta_payload)},
        files={
            "raw_image": ("raw.jpg", img_bytes, "image/jpeg"),
            "annotated_image": ("ann.jpg", img_bytes, "image/jpeg"),
        },
    )
    assert snap_resp.status_code == 201
    bio_cookies = _make_web_cookies(
        session_factory, role="biologist", external_id="bio-multi", login="biomulti"
    )
    latest_resp = client.get(
        f"/api/control/test-snapshots/latest/{inst_id}",
        cookies=bio_cookies,
    )
    assert latest_resp.status_code == 200
    assert latest_resp.json()["area_display"] == "301 px"


def test_relabel_cli_args_weights_state_and_inprocess_relabel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Проверяет точные флаги relabel_cli (без --persist), разбор weights_state и вызов Pipeline.relabel_capture."""
    raw_file = tmp_path / "raw.jpg"
    raw_file.write_bytes(_make_jpeg_bytes((30, 140, 40), size=(120, 90)))
    cli_jpeg = _make_jpeg_bytes((20, 200, 50), size=(120, 90))

    recorded_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        recorded_cmds.append(list(cmd))
        out_idx = cmd.index("--out-path") + 1
        Path(cmd[out_idx]).write_bytes(cli_jpeg)
        stdout_obj = {
            "ok": True,
            "aruco_area_px": 800.0,
            "measurements": [{"plant_index": 0, "area_px": 1500.0}],
            "weights_state": {
                "weights": {**DEFAULT_CV_WEIGHTS, "watershed_factor": 0.65},
                "correction_count": 1,
                "feedback_history": [],
            },
        }
        return type(
            "Proc",
            (),
            {"returncode": 0, "stdout": json.dumps(stdout_obj), "stderr": ""},
        )()

    monkeypatch.setattr(relabel_service.subprocess, "run", fake_run)
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: (
            True
            if self
            in (relabel_service.EDGE_VENV_PYTHON, relabel_service.RELABEL_CLI_PATH)
            else Path.exists(self)
        ),
    )

    ann, meas, aruco, w_state = relabel_service._try_cli_vision_relabel(
        raw_path=raw_file,
        weights_state=reset_cv_weights_state(),
        plant_count=2,
        area_direction="larger",
        area_value=1500.0,
        aruco_size_mm=50.0,
        inst_name="Бокс 1",
        culture_name="Салат",
        camera_name="Cam 1",
        captured_at="2026-11-01T10:00:00Z",
        segmentation_mode="hsv",
    )
    assert ann == cli_jpeg
    assert meas is not None and len(meas) == 1 and meas[0]["area_px"] == 1500.0
    assert aruco == 800.0
    assert w_state is not None and w_state["weights"]["watershed_factor"] == 0.65

    assert len(recorded_cmds) == 1
    cmd = recorded_cmds[0]
    assert "--raw-path" in cmd
    assert "--out-path" in cmd
    assert "--weights-json" in cmd
    assert "--plant-count" in cmd
    assert "--area-direction" in cmd
    assert "--area-value" in cmd
    assert "--feedback-applied" in cmd
    assert "--persist" not in cmd

    # Проверяем _try_inprocess_vision_relabel с поддельным VisionPipeline.relabel_capture
    import sys
    from types import ModuleType

    captured_calls: list[dict] = []

    class FakeVisionPipeline:
        def __init__(self, **kwargs):
            pass

        def set_weights_state(self, state, persist=True):
            pass

        def relabel_capture(self, raw_bytes, **kwargs):
            captured_calls.append(kwargs)
            return (
                cli_jpeg,
                900.0,
                [{"plant_index": 0, "area_px": 1100.0}],
                {"weights": {**DEFAULT_CV_WEIGHTS, "watershed_factor": 0.55}},
            )

    fake_pkg = ModuleType("edge_agent.vision.pipeline")
    fake_pkg.VisionPipeline = FakeVisionPipeline
    monkeypatch.setattr(
        relabel_service.importlib.util, "find_spec", lambda name: object()
    )
    monkeypatch.setitem(sys.modules, "edge_agent.vision.pipeline", fake_pkg)

    in_ann, in_meas, in_aruco, in_state = relabel_service._try_inprocess_vision_relabel(
        raw_bytes=raw_file.read_bytes(),
        weights_state=reset_cv_weights_state(),
        plant_count=1,
        area_direction="smaller",
        area_value=1100.0,
        aruco_size_mm=50.0,
        inst_name="Бокс",
        culture_name="Мята",
        camera_name="Cam",
        captured_at="2026-11-01T10:00:00Z",
        segmentation_mode="auto",
    )
    assert in_ann == cli_jpeg
    assert in_meas[0]["area_px"] == 1100.0
    assert in_aruco == 900.0
    assert in_state["weights"]["watershed_factor"] == 0.55
    assert captured_calls[0]["persist"] is False
    assert captured_calls[0]["feedback_already_applied"] is True
    assert captured_calls[0]["plant_count"] == 1
    assert captured_calls[0]["area_value"] == 1100.0


def test_relabel_syncs_hud_and_weights_state_when_adjusted(
    client: TestClient,
    stage18_env,
    monkeypatch: pytest.MonkeyPatch,
):
    """При ручной корректировке area_value/plant_count HUD на фото и weights_state синхронизируются с БД."""
    session_factory, _, media_dir, _ = stage18_env
    _, cap_id, raw_path, ann_path = _seed_capture(
        session_factory, media_dir, suffix="hud"
    )
    bio_cookies = _make_web_cookies(
        session_factory, role="biologist", external_id="bio-hud", login="biohud"
    )
    cli_jpeg = _make_jpeg_bytes((20, 210, 40), size=(160, 120))
    updated_weights = {
        "weights": {**DEFAULT_CV_WEIGHTS, "watershed_factor": 0.72},
        "correction_count": 1,
        "feedback_history": [],
    }

    monkeypatch.setattr(
        relabel_service,
        "_run_vision_relabel",
        lambda **kwargs: (
            cli_jpeg,
            [{"plant_index": 0, "area_px": 900.0, "width_px": 30.0, "height_px": 30.0}],
            1000.0,
            updated_weights,
        ),
    )

    resp = client.post(
        f"/api/captures/{cap_id}/relabel",
        cookies=bio_cookies,
        json={"plant_count": 2, "area_value": 2000.0},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["plants_count"] == 2
    assert data["total_area_px"] == pytest.approx(2000.0)
    assert data["area_display"] == "50.0 см²"
    assert data["cv_weights_status"]["weights"]["watershed_factor"] == pytest.approx(
        0.72
    )

    # Так как final_measurements (2 куста, 2000 px) отличаются от cv_measurements (1 куст, 900 px),
    # HUD на аннотированном кадре был пересинхронизирован поверх контуров cli_jpeg
    written = ann_path.read_bytes()
    assert written != cli_jpeg
    with Image.open(io.BytesIO(written)) as im:
        assert im.format == "JPEG"
        assert im.size == (160, 120)

    # Проверяем, что SYNC_CV_WEIGHTS получил обновлённый weights_state от VisionPipeline/relabel_cli
    with session_factory() as db:
        cmd = (
            db.query(EdgeCommand)
            .filter(EdgeCommand.command_type == "SYNC_CV_WEIGHTS")
            .order_by(EdgeCommand.id.desc())
            .first()
        )
        assert cmd is not None
        assert json.loads(cmd.payload)["weights"]["watershed_factor"] == pytest.approx(
            0.72
        )

    # Fallback PIL рендер также работает и отдаёт валидный JPEG с тем же размером
    fb_bytes = relabel_service._render_pil_fallback_annotation(
        raw_path,
        [{"plant_index": 0, "area_px": 2000.0, "area_cm2": 50.0}],
        aruco_area_px=1000.0,
        aruco_size_mm=50.0,
        inst_name="Стеллаж",
        culture_name="Базилик",
    )
    with Image.open(io.BytesIO(fb_bytes)) as fb_im:
        assert fb_im.format == "JPEG"
        assert fb_im.size == (160, 120)
