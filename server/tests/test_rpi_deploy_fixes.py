"""Unit-тесты фиксов RPi-деплоя: предупреждение DEVELOPER_PASSWORD, фильтр platform-* камер и вход разработчика."""

import asyncio
import logging
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from server.api import edge as edge_api
from server.api.deps import create_session_cookie, get_db
from server.config import Settings, get_settings
from server.core import db_maintenance
from server.core.camera_calibration import (
    camera_calibration_service,
    is_system_v4l2_device,
)
from server.core.state import app_state
from server.db.database import Base
from server.db.models import (
    Camera,
    Capture,
    Installation,
    SystemSetting,
    User,
)
from server.main import app

CLIENT_KEY = "test-rpi-client-key"
EDGE_KEY = "test-rpi-edge-key"
DEV_PASSWORD = "dev-deploy-password-42"


class _ListLogHandler(logging.Handler):
    """Собирает записи лога в список для проверки без зависимости от propagate."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_rpi_deploy.db"
    engine = create_engine(
        f"sqlite:///{db_file}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(edge_api, "get_media_dir", lambda: media_dir)

    settings = get_settings()
    monkeypatch.setattr(settings, "client_api_key", CLIENT_KEY)
    monkeypatch.setattr(settings, "edge_api_key", EDGE_KEY)
    monkeypatch.setattr(settings, "developer_password", DEV_PASSWORD)

    def override_get_db() -> Generator[Session, None, None]:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app_state.clear()

    yield session_factory

    app.dependency_overrides.clear()
    app_state.clear()
    engine.dispose()


@pytest.fixture
def client(test_env) -> TestClient:
    return TestClient(app)


@pytest.mark.parametrize(
    "raw_password",
    [
        "",
        "   ",
        "...",
        "secret_developer_password",
        "generate_strong_secret_for_edge_here",
    ],
)
def test_warn_if_developer_password_missing_logs_warning(
    monkeypatch: pytest.MonkeyPatch, raw_password: str
) -> None:
    """При пустом или плейсхолдерном DEVELOPER_PASSWORD set_server_started_at() логирует warning."""
    monkeypatch.setattr(
        db_maintenance,
        "get_settings",
        lambda: Settings(DEVELOPER_PASSWORD=raw_password),
    )
    target_logger = logging.getLogger("server.main")
    handler = _ListLogHandler()
    target_logger.addHandler(handler)
    try:
        db_maintenance.set_server_started_at(datetime.now(UTC))
    finally:
        target_logger.removeHandler(handler)

    warnings = [r for r in handler.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert "DEVELOPER_PASSWORD" in msg
    assert "--set-passwords" in msg
    if raw_password.strip() and raw_password.strip() != "...":
        assert raw_password.strip() not in msg


def test_warn_if_developer_password_set_no_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При заданном DEVELOPER_PASSWORD set_server_started_at() не пишет предупреждение."""
    monkeypatch.setattr(
        db_maintenance,
        "get_settings",
        lambda: Settings(DEVELOPER_PASSWORD=DEV_PASSWORD),
    )
    target_logger = logging.getLogger("server.main")
    handler = _ListLogHandler()
    target_logger.addHandler(handler)
    try:
        db_maintenance.set_server_started_at(datetime.now(UTC))
    finally:
        target_logger.removeHandler(handler)

    warnings = [r for r in handler.records if r.levelno == logging.WARNING]
    assert warnings == []


def test_is_system_v4l2_device_classification() -> None:
    """Системные V4L2-интерфейсы отсекаются, а mock и USB камеры сохраняются."""
    assert is_system_v4l2_device("platform-1000800000.codec", "rpi-hevc-dec") is True
    assert is_system_v4l2_device("platform-1000880000.pisp_be", "pispbe-input") is True
    assert is_system_v4l2_device("platform-1f00110000.csi", "rp1-cfe-csi2_ch0") is True
    assert is_system_v4l2_device("video-meta", "metadata") is True
    assert is_system_v4l2_device("mock-usb-cam-1", "Mock USB Cam") is False
    assert is_system_v4l2_device("mock-csi-cam-2", "Mock CSI Cam") is False
    assert (
        is_system_v4l2_device("usb-046d_0825_16D5BAA0-video-index0", "HD Webcam")
        is False
    )


def test_scan_cameras_and_reconcile_clean_platform_devices(
    client: TestClient, test_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SCAN_CAMERAS и reconcile_scanned_cameras чистят непривязанные platform-*, переводят привязанные в offline и сохраняют USB."""
    session_factory = test_env
    edge_headers = {"X-Edge-Key": EDGE_KEY}

    with session_factory() as db:
        dev = User(
            client_type="web",
            external_id="vk:@dev_rpi_test",
            login="Dev Tester",
            role="developer",
            is_active=True,
            authorized_at=datetime.now(UTC),
            last_active_at=datetime.now(UTC),
        )
        inst = Installation(
            name="Секция RPi",
            culture_name="Салат",
            light_gpio_pin=17,
            flash_gpio_pin=27,
        )
        db.add_all([dev, inst])
        db.flush()

        cam_codec = Camera(
            hardware_id="platform-1000800000.codec",
            auto_name="rpi-hevc-dec",
            is_online=True,
        )
        cam_pisp = Camera(
            hardware_id="platform-1000880000.pisp_be",
            auto_name="pispbe-input",
            is_online=True,
        )
        cam_bound_csi = Camera(
            hardware_id="platform-1f00110000.csi",
            auto_name="rp1-cfe-csi2_ch0",
            is_online=True,
            installation_id=inst.id,
        )
        cam_usb = Camera(
            hardware_id="usb-046d_0825_16D5BAA0-video-index0",
            auto_name="USB Cam Old",
            is_online=False,
        )
        db.add_all([cam_codec, cam_pisp, cam_bound_csi, cam_usb])
        db.flush()

        db.add(
            Capture(
                installation_id=inst.id,
                camera_id=cam_bound_csi.id,
                captured_at=datetime.now(UTC),
                raw_image_path="raw/test.jpg",
                annotated_image_path="annotated/test.jpg",
            )
        )
        db.add(
            SystemSetting(
                key="camera_profile_platform-1000800000.codec",
                value="1280x720 (MJPG)",
            )
        )
        db.add(
            SystemSetting(
                key="camera_rgb_platform-1000880000.pisp_be",
                value='{"r": 1.0, "g": 1.0, "b": 1.0}',
            )
        )
        db.commit()
        dev_cookies = {"gv_session": create_session_cookie(dev)}

    monkeypatch.setattr("server.api.cameras.check_rpi_online", lambda db: None)
    orig_sleep = asyncio.sleep

    async def fast_poll_sleep(_delay: float) -> None:
        claim = client.post("/api/edge/commands/claim", headers=edge_headers)
        items = claim.json()
        if items:
            cmd_id = items[0]["id"]
            client.post(
                f"/api/edge/commands/{cmd_id}/result",
                headers=edge_headers,
                json={
                    "status": "done",
                    "result_message": "OK",
                    "scanned_cameras": [
                        {
                            "hardware_id": "platform-1000800000.codec",
                            "auto_name": "rpi-hevc-dec",
                        },
                        {
                            "hardware_id": "platform-1000880000.pisp_be",
                            "auto_name": "pispbe-input",
                        },
                        {
                            "hardware_id": "platform-1f00110000.csi",
                            "auto_name": "rp1-cfe-csi2_ch0",
                        },
                        {
                            "hardware_id": "usb-046d_0825_16D5BAA0-video-index0",
                            "auto_name": "Logitech Webcam",
                        },
                    ],
                },
            )
        await orig_sleep(0.01)

    monkeypatch.setattr("server.api.cameras.asyncio.sleep", fast_poll_sleep)

    resp = client.post("/api/cameras/scan", cookies=dev_cookies)
    assert resp.status_code == 200
    body = resp.json()
    assert [c["hardware_id"] for c in body["cameras"]] == [
        "usb-046d_0825_16D5BAA0-video-index0"
    ]
    assert body["cameras"][0]["is_online"] is True
    assert body["cameras"][0]["auto_name"] == "Logitech Webcam"

    with session_factory() as db:
        assert (
            db.query(Camera)
            .filter(Camera.hardware_id == "platform-1000800000.codec")
            .first()
            is None
        )
        assert (
            db.query(Camera)
            .filter(Camera.hardware_id == "platform-1000880000.pisp_be")
            .first()
            is None
        )
        assert (
            db.query(SystemSetting)
            .filter(
                SystemSetting.key.in_(
                    [
                        "camera_profile_platform-1000800000.codec",
                        "camera_rgb_platform-1000880000.pisp_be",
                    ]
                )
            )
            .count()
            == 0
        )

        bound_cam = (
            db.query(Camera)
            .filter(Camera.hardware_id == "platform-1f00110000.csi")
            .first()
        )
        assert bound_cam is not None
        assert bound_cam.is_online is False

        usb_cam = (
            db.query(Camera)
            .filter(Camera.hardware_id == "usb-046d_0825_16D5BAA0-video-index0")
            .first()
        )
        assert usb_cam is not None
        assert usb_cam.is_online is True

        # Прямой вызов reconcile_scanned_cameras тоже отфильтровывает системные устройства
        reconciled = camera_calibration_service.reconcile_scanned_cameras(
            db,
            [
                "platform-1000800000.codec",
                "platform-1f00110000.csi",
                "usb-046d_0825_16D5BAA0-video-index0",
            ],
        )
        assert [c["hardware_id"] for c in reconciled] == [
            "usb-046d_0825_16D5BAA0-video-index0"
        ]
        assert (
            db.query(Camera)
            .filter(Camera.hardware_id == "platform-1000800000.codec")
            .first()
            is None
        )
        db.refresh(bound_cam)
        assert bound_cam.is_online is False


def test_heartbeat_filters_and_cleans_system_v4l2(client: TestClient, test_env) -> None:
    """POST /api/edge/heartbeat не помечает platform-* онлайн и чистит непривязанные записи."""
    session_factory = test_env
    edge_headers = {"X-Edge-Key": EDGE_KEY}

    with session_factory() as db:
        inst = Installation(
            name="Секция HB",
            culture_name="Базилик",
            light_gpio_pin=17,
            flash_gpio_pin=27,
        )
        db.add(inst)
        db.flush()
        db.add_all(
            [
                Camera(
                    hardware_id="platform-1000800000.codec",
                    auto_name="rpi-hevc-dec",
                    is_online=True,
                ),
                Camera(
                    hardware_id="platform-1f00110000.csi",
                    auto_name="rp1-cfe-csi2_ch0",
                    is_online=True,
                    installation_id=inst.id,
                ),
                Camera(
                    hardware_id="usb-046d_0825_16D5BAA0-video-index0",
                    auto_name="USB Cam",
                    is_online=False,
                ),
            ]
        )
        db.commit()

    hb_resp = client.post(
        "/api/edge/heartbeat",
        headers=edge_headers,
        json={
            "hardware": {
                "board_model": "Raspberry Pi 5 Model B",
                "os_info": "Debian GNU/Linux 12 (bookworm)",
                "uptime_sec": 1200,
                "cpu_temp_c": 47.0,
                "cpu_usage_percent": 12.0,
                "ram_used_mb": 512,
                "ram_total_mb": 4096,
                "disk_free_gb": 16.0,
                "gpio_mode": "rpi",
                "mock_cameras": False,
            },
            "software": {
                "edge_version": "0.9.13",
                "python_version": "3.13.0",
                "model_name": "model_test.onnx",
                "available_segmentation_modes": ["hsv"],
                "onnx_available": False,
            },
            "detected_cameras": [
                {
                    "hardware_id": "platform-1000800000.codec",
                    "auto_name": "rpi-hevc-dec",
                },
                {
                    "hardware_id": "platform-1f00110000.csi",
                    "auto_name": "rp1-cfe-csi2_ch0",
                },
                {
                    "hardware_id": "usb-046d_0825_16D5BAA0-video-index0",
                    "auto_name": "Logitech C270",
                },
            ],
        },
    )
    assert hb_resp.status_code == 200

    with session_factory() as db:
        assert (
            db.query(Camera)
            .filter(Camera.hardware_id == "platform-1000800000.codec")
            .first()
            is None
        )
        bound = (
            db.query(Camera)
            .filter(Camera.hardware_id == "platform-1f00110000.csi")
            .first()
        )
        assert bound is not None
        assert bound.is_online is False

        usb = (
            db.query(Camera)
            .filter(Camera.hardware_id == "usb-046d_0825_16D5BAA0-video-index0")
            .first()
        )
        assert usb is not None
        assert usb.is_online is True
        assert usb.auto_name == "Logitech C270"


def test_developer_login_on_clean_db(
    client: TestClient, test_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """На чистой БД разработчик может войти по DEVELOPER_PASSWORD через Web и CLI, а при пустом пароле получает 401."""
    session_factory = test_env
    with session_factory() as db:
        assert db.query(User).count() == 0

    # 1. Web continue -> needs_registration -> register/complete -> роль developer и cookie
    r_cont = client.post(
        "/api/auth/web/continue",
        json={"vk": "clean_dev_user", "access_code": DEV_PASSWORD},
    )
    assert r_cont.status_code == 200
    assert r_cont.json()["status"] == "needs_registration"
    assert r_cont.json()["role"] == "developer"

    r_reg = client.post(
        "/api/auth/web/register/complete",
        json={
            "vk": "clean_dev_user",
            "full_name": "Иван Разработчик",
            "access_code": DEV_PASSWORD,
        },
    )
    assert r_reg.status_code == 200
    assert r_reg.json()["role"] == "developer"
    assert "gv_session" in r_reg.cookies

    # 2. CLI login на чистой/свежей сессии с DEVELOPER_PASSWORD
    r_cli = client.post(
        "/api/auth/login",
        headers={"X-Client-Key": CLIENT_KEY},
        json={
            "client_type": "cli",
            "external_id": "cli-clean-dev-1",
            "password": DEV_PASSWORD,
            "login": "cli-dev",
        },
    )
    assert r_cli.status_code == 200
    assert r_cli.json()["role"] == "developer"

    # 3. При пустом DEVELOPER_PASSWORD вход разработчика недоступен (401)
    monkeypatch.setattr(get_settings(), "developer_password", "")
    r_empty = client.post(
        "/api/auth/web/continue",
        json={"vk": "clean_dev_user_2", "access_code": ""},
    )
    assert r_empty.status_code in (401, 422)
