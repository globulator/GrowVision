"""Тесты этапа 17: единая БД и maintenance, ВК-авторизация, права биолога, ONNX/HSV и mock_capture_interval_sec."""

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from server.api import edge as edge_api
from server.api.deps import create_session_cookie, get_db
from server.config import get_settings
from server.core.auth_service import AuthService
from server.core.db_maintenance import mask_database_url, set_server_started_at
from server.core.rate_limit import login_limiter
from server.core.state import app_state
from server.db.database import Base, init_db
from server.db.models import (
    Camera,
    Capture,
    ClimateSensorReading,
    EdgeCommand,
    Installation,
    InviteCode,
    PeripheralLog,
    PhReading,
    PlantMeasurement,
    SystemSetting,
    TelegramContact,
    User,
)
from server.main import app

DEV_PASSWORD = "dev-secret-password"
BIO_PASSWORD = "bio-secret-password"
CLIENT_KEY = "client-secret-key"
EDGE_KEY = "edge-secret-key"


@pytest.fixture
def stage17_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Изолированное окружение БД, медиа-директории и настроек для тестов этапа 17."""
    db_file = tmp_path / "stage17.db"
    db_url = f"sqlite:///{db_file}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / ".gitkeep").write_text("", encoding="utf-8")

    settings = get_settings()
    monkeypatch.setattr(settings, "database_url", db_url)
    monkeypatch.setattr(settings, "client_api_key", CLIENT_KEY)
    monkeypatch.setattr(settings, "edge_api_key", EDGE_KEY)
    monkeypatch.setattr(settings, "developer_password", DEV_PASSWORD)
    monkeypatch.setattr(settings, "biologist_password", BIO_PASSWORD)
    monkeypatch.setattr(edge_api, "get_media_dir", lambda: media_dir)

    def override_get_db() -> Generator[Session, None, None]:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app_state.clear()
    login_limiter._attempts.clear()

    yield session_factory, engine, media_dir

    app.dependency_overrides.clear()
    app_state.clear()
    login_limiter._attempts.clear()
    engine.dispose()


@pytest.fixture
def client(stage17_env) -> TestClient:
    return TestClient(app)


def _make_web_cookies(
    session_factory,
    *,
    role: str,
    external_id: str,
    login: str,
    authorized_at: datetime | None = None,
) -> tuple[int, dict[str, str]]:
    now = authorized_at or datetime.now(UTC)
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
        cookie = create_session_cookie(u)
        return u.id, {"gv_session": cookie}


def test_init_db_adds_camera_created_at_on_legacy_schema(tmp_path: Path):
    """Мягкая миграция init_db добавляет created_at в таблицу cameras без потери строк."""
    db_file = tmp_path / "legacy.db"
    eng = create_engine(
        f"sqlite:///{db_file}", connect_args={"check_same_thread": False}
    )
    with eng.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE cameras ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "hardware_id VARCHAR(255) NOT NULL UNIQUE, "
                "auto_name VARCHAR(150) NOT NULL, "
                "installation_id INTEGER, "
                "is_online BOOLEAN NOT NULL DEFAULT 0, "
                "last_seen_at DATETIME"
                ");"
            )
        )
        conn.execute(
            text(
                "INSERT INTO cameras (hardware_id, auto_name, is_online) "
                "VALUES ('cam-old', 'Old Cam', 1);"
            )
        )

    init_db(target_engine=eng)

    with eng.connect() as conn:
        cols = {
            row[1]
            for row in conn.execute(text("PRAGMA table_info(cameras);")).fetchall()
        }
        assert "created_at" in cols
        row = conn.execute(
            text(
                "SELECT hardware_id, created_at FROM cameras WHERE hardware_id='cam-old'"
            )
        ).first()
        assert row is not None
        assert row[1] is not None
    eng.dispose()


def test_mask_database_url():
    """Маскирование пароля в DATABASE_URL не затрагивает sqlite и скрывает пароль в URL."""
    assert mask_database_url("sqlite:///./growvision.db") == "sqlite:///./growvision.db"
    assert (
        mask_database_url("postgresql://gv_user:top_secret@db.local:5432/growvision")
        == "postgresql://gv_user:***@db.local:5432/growvision"
    )


def test_db_status_and_maintenance_modes(stage17_env, client: TestClient):
    """GET /api/system/db/status и все 4 режима POST /api/system/db/maintenance."""
    session_factory, _, media_dir = stage17_env
    t_old = datetime.now(UTC) - timedelta(hours=2)
    t_start = datetime.now(UTC) - timedelta(minutes=5)
    t_new = datetime.now(UTC)
    set_server_started_at(t_start)

    dev_id, dev_cookies = _make_web_cookies(
        session_factory,
        role="developer",
        external_id="vk:@dev_maint",
        login="Dev Maint",
        authorized_at=t_old,
    )
    _, bio_cookies = _make_web_cookies(
        session_factory,
        role="biologist",
        external_id="vk:@bio_maint",
        login="Bio Maint",
        authorized_at=t_old,
    )

    # 1. Проверка прав (401 guest, 403 biologist)
    assert client.get("/api/system/db/status").status_code == 401
    assert client.get("/api/system/db/status", cookies=bio_cookies).status_code == 403
    assert (
        client.post(
            "/api/system/db/maintenance",
            cookies=bio_cookies,
            json={"action": "media_only", "confirm": True},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/system/db/maintenance",
            cookies=dev_cookies,
            json={"action": "media_only", "confirm": False},
        ).status_code
        == 400
    )

    # Наполняем старыми и новыми данными
    def _seed_sample_data() -> None:
        with session_factory() as db:
            inst_old = Installation(
                name="Old Box",
                culture_name="Basil",
                light_gpio_pin=4,
                flash_gpio_pin=5,
                created_at=t_old,
            )
            inst_new = Installation(
                name="New Box",
                culture_name="Mint",
                light_gpio_pin=6,
                flash_gpio_pin=7,
                created_at=t_new,
            )
            db.add_all([inst_old, inst_new])
            db.flush()

            cam_old = Camera(
                hardware_id="cam-old-1",
                auto_name="Cam Old",
                installation_id=inst_old.id,
                created_at=t_old,
            )
            cam_new = Camera(
                hardware_id="cam-new-1",
                auto_name="Cam New",
                installation_id=inst_new.id,
                created_at=t_new,
            )
            db.add_all([cam_old, cam_new])
            db.flush()

            (media_dir / str(inst_old.id)).mkdir(parents=True, exist_ok=True)
            (media_dir / str(inst_new.id)).mkdir(parents=True, exist_ok=True)
            (media_dir / str(inst_old.id) / "raw_1.jpg").write_bytes(b"old-raw")
            (media_dir / str(inst_old.id) / "ann_1.jpg").write_bytes(b"old-ann")
            (media_dir / str(inst_new.id) / "raw_2.jpg").write_bytes(b"new-raw-1234")
            (media_dir / str(inst_new.id) / "ann_2.jpg").write_bytes(b"new-ann-1234")

            cap_old = Capture(
                installation_id=inst_old.id,
                camera_id=cam_old.id,
                captured_at=t_old,
                raw_image_path=f"media/{inst_old.id}/raw_1.jpg",
                annotated_image_path=f"media/{inst_old.id}/ann_1.jpg",
            )
            cap_new = Capture(
                installation_id=inst_new.id,
                camera_id=cam_new.id,
                captured_at=t_new,
                raw_image_path=f"media/{inst_new.id}/raw_2.jpg",
                annotated_image_path=f"media/{inst_new.id}/ann_2.jpg",
            )
            db.add_all([cap_old, cap_new])
            db.flush()

            db.add_all(
                [
                    PlantMeasurement(
                        capture_id=cap_old.id, plant_index=0, area_px=100.0
                    ),
                    PlantMeasurement(
                        capture_id=cap_new.id, plant_index=0, area_px=200.0
                    ),
                    EdgeCommand(
                        command_type="SNAP",
                        installation_id=inst_old.id,
                        is_global=False,
                        status="done",
                        created_at=t_old,
                    ),
                    EdgeCommand(
                        command_type="SNAP",
                        installation_id=inst_new.id,
                        is_global=False,
                        status="done",
                        created_at=t_new,
                    ),
                    ClimateSensorReading(
                        recorded_at=t_new, temperature=23.5, humidity=60.0
                    ),
                    PhReading(recorded_at=t_new, level=6.1),
                    PeripheralLog(
                        recorded_at=t_new, device="water", state="on", source="manual"
                    ),
                    TelegramContact(
                        telegram_id=555111,
                        username="new_tg",
                        updated_at=t_new,
                    ),
                    SystemSetting(
                        key="camera_rgb_cam-new-1",
                        value='{"r": 1.0, "g": 1.0, "b": 1.0}',
                        updated_at=t_new,
                    ),
                    SystemSetting(
                        key="debug_mode",
                        value="true",
                        updated_at=t_new,
                    ),
                ]
            )
            db.commit()

    _seed_sample_data()

    # Проверка GET /api/system/db/status
    r_status = client.get("/api/system/db/status", cookies=dev_cookies)
    assert r_status.status_code == 200
    st = r_status.json()
    assert st["server_started_at"] is not None
    assert st["stats"]["users"] == 2
    assert st["stats"]["installations"] == 2
    assert st["stats"]["cameras"] == 2
    assert st["stats"]["captures"] == 2
    assert st["stats"]["measurements"] == 2
    assert st["stats"]["edge_commands"] == 2
    assert st["stats"]["media_files"] == 4
    assert st["stats"]["media_size_bytes"] == len(b"old-raw") + len(b"old-ann") + len(
        b"new-raw-1234"
    ) + len(b"new-ann-1234")

    # 2. Режим current_session: удаляются только записи >= server_started_at
    new_user_id, _ = _make_web_cookies(
        session_factory,
        role="biologist",
        external_id="vk:@new_bio_session",
        login="New Bio",
        authorized_at=t_new,
    )
    with session_factory() as db:
        db.add(
            InviteCode(
                code="NEWINV",
                role="biologist",
                created_by_user_id=dev_id,
                created_at=t_new,
                expires_at=t_new + timedelta(minutes=10),
            )
        )
        db.commit()

    # Проверяем также сохранение current_user, если он создан >= server_started_at
    with session_factory() as db:
        dev_u = db.query(User).filter(User.id == dev_id).first()
        dev_u.authorized_at = t_new
        db.commit()

    r_curr = client.post(
        "/api/system/db/maintenance",
        cookies=dev_cookies,
        json={"action": "current_session", "confirm": True},
    )
    assert r_curr.status_code == 200
    curr_data = r_curr.json()
    assert curr_data["action"] == "current_session"
    assert curr_data["current_user_preserved"] is True
    assert curr_data["stats"]["installations"] == 1
    assert curr_data["stats"]["cameras"] == 1
    assert curr_data["stats"]["captures"] == 1
    assert curr_data["stats"]["measurements"] == 1
    assert curr_data["stats"]["edge_commands"] == 1
    assert curr_data["stats"]["media_files"] == 2
    assert (media_dir / ".gitkeep").exists()

    with session_factory() as db:
        assert db.query(User).filter(User.id == new_user_id).first() is None
        assert db.query(User).filter(User.id == dev_id).first() is not None
        assert db.query(InviteCode).count() == 0
        assert db.query(TelegramContact).count() == 0
        assert db.query(ClimateSensorReading).count() == 0
        assert db.query(PhReading).count() == 0
        assert db.query(PeripheralLog).count() == 0
        assert (
            db.query(SystemSetting)
            .filter(SystemSetting.key == "camera_rgb_cam-new-1")
            .first()
            is None
        )
        # debug_mode сохраняется как базовая настройка
        assert (
            db.query(SystemSetting).filter(SystemSetting.key == "debug_mode").first()
            is not None
        )

    # 3. Режим media_only: очищает медиа и captures/measurements, оставляя установки и камеры
    r_media = client.post(
        "/api/system/db/maintenance",
        cookies=dev_cookies,
        json={"action": "media_only", "confirm": True},
    )
    assert r_media.status_code == 200
    m_data = r_media.json()
    assert m_data["stats"]["captures"] == 0
    assert m_data["stats"]["measurements"] == 0
    assert m_data["stats"]["media_files"] == 0
    assert m_data["stats"]["installations"] == 1
    assert m_data["stats"]["cameras"] == 1
    assert (media_dir / ".gitkeep").exists()

    # 4. Режим units_and_cameras: удаляет установки, камеры, команды и их настройки, сохраняя User
    with session_factory() as db:
        db.add_all(
            [
                SystemSetting(key="global_light_mode", value="on"),
                SystemSetting(key="rpi_last_telemetry", value="{}"),
                TelegramContact(telegram_id=777888, username="keep_tg"),
            ]
        )
        db.commit()

    r_uc = client.post(
        "/api/system/db/maintenance",
        cookies=dev_cookies,
        json={"action": "units_and_cameras", "confirm": True},
    )
    assert r_uc.status_code == 200
    uc_data = r_uc.json()
    assert uc_data["stats"]["installations"] == 0
    assert uc_data["stats"]["cameras"] == 0
    assert uc_data["stats"]["edge_commands"] == 0
    assert uc_data["stats"]["users"] == 2
    with session_factory() as db:
        assert (
            db.query(SystemSetting)
            .filter(SystemSetting.key == "global_light_mode")
            .first()
            is None
        )
        assert (
            db.query(SystemSetting)
            .filter(SystemSetting.key == "rpi_last_telemetry")
            .first()
            is None
        )
        assert db.query(TelegramContact).count() == 1

    # 5. Режим full_reset: очищает все таблицы БД и медиафайлы
    (media_dir / "leftover.jpg").write_bytes(b"123")
    r_full = client.post(
        "/api/system/db/maintenance",
        cookies=dev_cookies,
        json={"action": "full_reset", "confirm": True},
    )
    assert r_full.status_code == 200
    full_data = r_full.json()
    assert full_data["stats"] == {
        "users": 0,
        "installations": 0,
        "cameras": 0,
        "captures": 0,
        "measurements": 0,
        "edge_commands": 0,
        "media_files": 0,
        "media_size_bytes": 0,
    }
    assert (media_dir / ".gitkeep").exists()


def test_vk_normalization_and_fetch_profile(monkeypatch: pytest.MonkeyPatch):
    """Нормализация различных форматов ВК-ввода и парсинг профиля ВК."""
    assert AuthService.normalize_vk_input("https://vk.com/Durov?w=wall1") == (
        "@durov",
        "https://vk.com/durov",
    )
    assert AuthService.normalize_vk_input("http://m.vk.com/id12345/") == (
        "@id12345",
        "https://vk.com/id12345",
    )
    assert AuthService.normalize_vk_input("vk.com/ivan_bio") == (
        "@ivan_bio",
        "https://vk.com/ivan_bio",
    )
    assert AuthService.normalize_vk_input("@TestUser") == (
        "@testuser",
        "https://vk.com/testuser",
    )
    assert AuthService.normalize_vk_input("987654") == (
        "@id987654",
        "https://vk.com/id987654",
    )

    from fastapi import HTTPException

    for bad in (
        "",
        "   ",
        "ivan bio",
        "bad$handle",
        "https://example.com/durov",
        "https://vk.com/",
    ):
        with pytest.raises(HTTPException) as exc_info:
            AuthService.normalize_vk_input(bad)
        assert exc_info.value.status_code == 400

    # Успешный парсинг og:title и title (включая закрытый профиль с именем в <title>)
    def fake_get_ok(url: str, **kwargs):
        return SimpleNamespace(
            status_code=200,
            text='<html><head><meta property="og:title" content="Анна Садовая | ВКонтакте"></head></html>',
        )

    monkeypatch.setattr("server.core.auth_service.httpx.get", fake_get_ok)
    assert AuthService.fetch_vk_profile("@anna_vk") == ("Анна", "Садовая")

    def fake_get_closed_with_name(url: str, **kwargs):
        return SimpleNamespace(
            status_code=200,
            text=(
                "<html><head><title>Олег Петров | ВКонтакте</title></head>"
                "<body>Это закрытый профиль</body></html>"
            ),
        )

    monkeypatch.setattr("server.core.auth_service.httpx.get", fake_get_closed_with_name)
    assert AuthService.fetch_vk_profile("@oleg_vk") == ("Олег", "Петров")

    # Антибот-заглушка «ВКонтакте | ВКонтакте», стена входа, пустой title, коды >= 400 (кроме 404/410)
    # и сетевая ошибка/таймаут -> НЕ блокируют регистрацию, возвращают (None, None)
    for fallback_resp in (
        SimpleNamespace(
            status_code=200,
            text="<html><head><title>ВКонтакте | ВКонтакте</title></head></html>",
        ),
        SimpleNamespace(
            status_code=200,
            text="<html><head><title>Вход | ВКонтакте</title></head></html>",
        ),
        SimpleNamespace(
            status_code=200,
            text="<html><body>Закрытый профиль без title</body></html>",
        ),
        SimpleNamespace(status_code=403, text="Forbidden"),
        SimpleNamespace(status_code=503, text="Service Unavailable"),
    ):
        monkeypatch.setattr(
            "server.core.auth_service.httpx.get",
            lambda url, _r=fallback_resp, **kwargs: _r,
        )
        assert AuthService.fetch_vk_profile("@fallback_vk") == (None, None)

    def fake_get_timeout(url: str, **kwargs):
        raise httpx.ConnectTimeout("vk timeout")

    monkeypatch.setattr("server.core.auth_service.httpx.get", fake_get_timeout)
    assert AuthService.fetch_vk_profile("@timeout_vk") == (None, None)

    # 404, 410 или явный маркер удалённой/несуществующей страницы -> HTTP 400
    for deleted_resp in (
        SimpleNamespace(status_code=404, text="<html><title>404</title></html>"),
        SimpleNamespace(status_code=410, text="<html><title>410</title></html>"),
        SimpleNamespace(
            status_code=200,
            text="<html><body>Страница не найдена</body></html>",
        ),
        SimpleNamespace(
            status_code=200,
            text='<html><body class="profile_deleted">Пользователь удалён</body></html>',
        ),
        SimpleNamespace(
            status_code=200,
            text=(
                "<html><head><title>ВКонтакте | ВКонтакте</title></head>"
                "<body><div>Страница удалена</div></body></html>"
            ),
        ),
        SimpleNamespace(
            status_code=200,
            text="<html><head><title>Страница не найдена | ВКонтакте</title></head></html>",
        ),
    ):
        monkeypatch.setattr(
            "server.core.auth_service.httpx.get",
            lambda url, _r=deleted_resp, **kwargs: _r,
        )
        with pytest.raises(HTTPException) as exc_deleted:
            AuthService.fetch_vk_profile("@no_such_vk")
        assert exc_deleted.value.status_code == 400
        assert exc_deleted.value.detail == "Страница ВКонтакте не найдена"


def test_vk_deleted_markers_ignored_inside_script_and_style(
    stage17_env, client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """Маркеры удаления внутри <script>/<style> при generic title не вызывают ложный 400."""
    script_bundle_html = (
        "<html><head><title>ВКонтакте | ВКонтакте</title>"
        '<style>.deleted::after { content: "Страница удалена"; }</style></head>'
        '<body><script>var lang = {"deleted": "Страница удалена"};</script></body></html>'
    )
    monkeypatch.setattr(
        "server.core.auth_service.httpx.get",
        lambda url, **kwargs: SimpleNamespace(status_code=200, text=script_bundle_html),
    )
    assert AuthService.fetch_vk_profile("@script_bundle_vk") == (None, None)

    r_cont = client.post(
        "/api/auth/web/continue",
        json={"vk": "https://vk.com/script_bundle_vk", "access_code": BIO_PASSWORD},
    )
    assert r_cont.status_code == 200
    cont_data = r_cont.json()
    assert cont_data["status"] == "needs_registration"
    assert cont_data["action"] == "register"
    assert cont_data["vk_handle"] == "@script_bundle_vk"
    assert cont_data["first_name"] is None
    assert cont_data["last_name"] is None

    # Явный видимый текст удаления вне <script>/<style> и HTTP 404/410 по-прежнему дают 400
    for bad_resp in (
        SimpleNamespace(status_code=404, text="<html><title>404</title></html>"),
        SimpleNamespace(status_code=410, text="<html><title>410</title></html>"),
        SimpleNamespace(
            status_code=200,
            text=(
                "<html><head><title>ВКонтакте | ВКонтакте</title></head>"
                "<body><div>Страница удалена</div></body></html>"
            ),
        ),
    ):
        monkeypatch.setattr(
            "server.core.auth_service.httpx.get",
            lambda url, _r=bad_resp, **kwargs: _r,
        )
        r_bad = client.post(
            "/api/auth/web/continue",
            json={"vk": "@deleted_vk", "access_code": BIO_PASSWORD},
        )
        assert r_bad.status_code == 400
        assert r_bad.json()["detail"] == "Страница ВКонтакте не найдена"


def test_vk_continue_and_register_fallback_on_generic_title_and_network_error(
    stage17_env, client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """При антибот-заглушке ВК и таймауте /web/continue отдаёт needs_registration и даёт ввести имя вручную."""
    # 1. Антибот-заглушка «ВКонтакте | ВКонтакте» -> needs_registration с first_name=None, last_name=None
    monkeypatch.setattr(
        "server.core.auth_service.httpx.get",
        lambda url, **kwargs: SimpleNamespace(
            status_code=200,
            text="<html><head><title>ВКонтакте | ВКонтакте</title></head></html>",
        ),
    )
    r_stub = client.post(
        "/api/auth/web/continue",
        json={"vk": "https://vk.com/antibot_user", "access_code": BIO_PASSWORD},
    )
    assert r_stub.status_code == 200
    stub_data = r_stub.json()
    assert stub_data["status"] == "needs_registration"
    assert stub_data["action"] == "register"
    assert stub_data["vk_handle"] == "@antibot_user"
    assert stub_data["first_name"] is None
    assert stub_data["last_name"] is None

    # 2. Сетевая ошибка httpx.HTTPError -> needs_registration и успешное завершение регистрации вручную
    def fake_net_error(url: str, **kwargs):
        raise httpx.RequestError("network down")

    monkeypatch.setattr("server.core.auth_service.httpx.get", fake_net_error)
    r_err = client.post(
        "/api/auth/web/continue",
        json={"vk": "@manual_user", "access_code": BIO_PASSWORD},
    )
    assert r_err.status_code == 200
    err_data = r_err.json()
    assert err_data["status"] == "needs_registration"
    assert err_data["first_name"] is None
    assert err_data["last_name"] is None

    r_reg = client.post(
        "/api/auth/web/register/complete",
        json={
            "vk": "@manual_user",
            "first_name": "Иван",
            "last_name": "Ручной",
            "access_code": BIO_PASSWORD,
        },
    )
    assert r_reg.status_code == 200
    assert r_reg.json()["login"] == "Иван Ручной"
    assert r_reg.json()["vk_handle"] == "@manual_user"
    assert "gv_session" in client.cookies


def test_unified_vk_continue_register_login_and_bot_telegram_url(
    stage17_env, client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """Единый сценарий ВК (continue -> register/complete -> login), bio-pass, инвайты, 409 и TG-бот."""
    session_factory, _, _ = stage17_env

    # Мокаем запрос в ВК
    monkeypatch.setattr(
        AuthService,
        "fetch_vk_profile",
        staticmethod(lambda vk_handle: ("Мария", "Зелёная")),
    )

    # Создаём dev и одноразовый инвайт, а также сессию TG-бота
    with session_factory() as db:
        dev = User(
            client_type="cli",
            external_id="dev_cli_1",
            login="Dev CLI",
            role="developer",
            is_active=True,
        )
        tg_bot_user = User(
            client_type="telegram",
            external_id="444555666",
            login="Бот Биолог",
            role="biologist",
            is_active=True,
        )
        tg_bot_user_no_un = User(
            client_type="telegram",
            external_id="777888999",
            login="Бот Без Ника",
            role="biologist",
            is_active=True,
        )
        db.add_all(
            [
                dev,
                tg_bot_user,
                tg_bot_user_no_un,
                TelegramContact(
                    telegram_id=444555666,
                    username="bot_biologist",
                    first_name="Бот",
                    last_name="Биолог",
                ),
            ]
        )
        db.flush()
        inv = InviteCode(
            code="VKINV1",
            role="biologist",
            created_by_user_id=dev.id,
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        db.add(inv)
        db.commit()

    # 1. Неверный access_code на /web/continue -> 401 и инвайт не сжигается
    r_bad = client.post(
        "/api/auth/web/continue",
        json={"vk": "https://vk.com/maria_green", "access_code": "WRONG"},
    )
    assert r_bad.status_code == 401

    # 2. Шаг 1 для нового пользователя с инвайтом -> needs_registration, инвайт НЕ сжигается!
    r_cont_new = client.post(
        "/api/auth/web/continue",
        json={"vk": "https://vk.com/maria_green", "access_code": "VKINV1"},
    )
    assert r_cont_new.status_code == 200
    cont_data = r_cont_new.json()
    assert cont_data == {
        "status": "needs_registration",
        "action": "register",
        "role": "biologist",
        "vk_handle": "@maria_green",
        "vk_url": "https://vk.com/maria_green",
        "login": None,
        "first_name": "Мария",
        "last_name": "Зелёная",
    }
    with session_factory() as db:
        inv_db = db.query(InviteCode).filter(InviteCode.code == "VKINV1").first()
        assert inv_db.used_at is None

    # 3. Шаг 2: завершение регистрации с инвайтом
    r_reg = client.post(
        "/api/auth/web/register/complete",
        json={
            "vk": "https://vk.com/maria_green",
            "first_name": "Мария",
            "last_name": "Зелёная",
            "access_code": "VKINV1",
        },
    )
    assert r_reg.status_code == 200
    assert r_reg.json()["role"] == "biologist"
    assert r_reg.json()["vk_handle"] == "@maria_green"
    assert r_reg.json()["vk_url"] == "https://vk.com/maria_green"
    assert "gv_session" in client.cookies

    with session_factory() as db:
        inv_db = db.query(InviteCode).filter(InviteCode.code == "VKINV1").first()
        assert inv_db.used_at is not None
        u_db = (
            db.query(User)
            .filter(User.client_type == "web", User.external_id == "vk:@maria_green")
            .first()
        )
        assert u_db is not None

    # 4. Проверяем /web/me и /me
    r_wme = client.get("/api/auth/web/me")
    assert r_wme.status_code == 200
    assert r_wme.json()["vk_handle"] == "@maria_green"
    assert r_wme.json()["vk_url"] == "https://vk.com/maria_green"
    assert r_wme.json()["telegram_url"] is None

    # 5. Защита от дубля 409 при повторной регистрации с тем же ВК
    r_dup = client.post(
        "/api/auth/web/register/complete",
        json={
            "vk": "maria_green",
            "full_name": "Другой Пользователь",
            "access_code": BIO_PASSWORD,
        },
    )
    assert r_dup.status_code == 409

    # 6. Выход и мгновенный вход существующего пользователя через /web/continue с BIOLOGIST_PASSWORD
    client.post("/api/auth/web/logout")
    r_cont_login = client.post(
        "/api/auth/web/continue",
        json={"vk": "@maria_green", "access_code": BIO_PASSWORD},
    )
    assert r_cont_login.status_code == 200
    assert r_cont_login.json()["status"] == "ok"
    assert r_cont_login.json()["action"] == "login"
    assert r_cont_login.json()["role"] == "biologist"
    assert "gv_session" in client.cookies

    # 7. Разработчик через /web/continue + DEVELOPER_PASSWORD и проверка 409 на PATCH /me
    client.post("/api/auth/web/logout")
    client.post(
        "/api/auth/web/register/complete",
        json={
            "vk": "100500",
            "full_name": "Dev User",
            "access_code": DEV_PASSWORD,
        },
    )
    r_patch_conflict = client.patch(
        "/api/auth/me",
        json={"login": "Dev User", "vk": "maria_green"},
    )
    assert r_patch_conflict.status_code == 409

    # 8. Проверка GET /api/auth/sessions: VK-сессии имеют vk_url, TG-бота — telegram_url
    r_sessions = client.get("/api/auth/sessions")
    assert r_sessions.status_code == 200
    sessions = r_sessions.json()
    by_ext = {s["external_id"]: s for s in sessions}
    assert by_ext["vk:@maria_green"]["vk_url"] == "https://vk.com/maria_green"
    assert by_ext["vk:@id100500"]["vk_handle"] == "@id100500"
    assert by_ext["444555666"]["telegram_username"] == "bot_biologist"
    assert by_ext["444555666"]["telegram_url"] == "https://t.me/bot_biologist"
    assert by_ext["777888999"]["telegram_url"] == "tg://user?id=777888999"


def test_biologist_allowed_light_relays_and_day_night(stage17_env, client: TestClient):
    """Биологу разрешено чтение реле и управление day-night; гостю — 401."""
    session_factory, _, _ = stage17_env
    _, bio_cookies = _make_web_cookies(
        session_factory,
        role="biologist",
        external_id="vk:@bio_ctrl",
        login="Bio Ctrl",
    )
    with session_factory() as db:
        inst = Installation(
            name="Ctrl Box",
            culture_name="Pepper",
            light_gpio_pin=14,
            flash_gpio_pin=15,
            is_archived=False,
        )
        db.add(inst)
        db.commit()
        inst_id = inst.id

    assert client.get("/api/control/relays").status_code == 401
    assert client.get(f"/api/control/relays/{inst_id}").status_code == 401
    assert (
        client.post(
            "/api/control/day-night",
            json={"target": inst_id, "enabled": True},
        ).status_code
        == 401
    )

    assert client.get("/api/control/relays", cookies=bio_cookies).status_code == 200
    assert (
        client.get(f"/api/control/relays/{inst_id}", cookies=bio_cookies).status_code
        == 200
    )
    r_dn = client.post(
        "/api/control/day-night",
        cookies=bio_cookies,
        json={
            "target": inst_id,
            "enabled": True,
            "day_start": "07:00",
            "day_end": "21:00",
        },
    )
    assert r_dn.status_code == 200
    assert r_dn.json()["day_night_enabled"] is True


def test_segmentation_capabilities_and_mock_capture_interval(
    stage17_env, client: TestClient
):
    """Capabilities ONNX/HSV (без 'auto' наружу), 400 при недоступном ONNX и mock_capture_interval_sec."""
    session_factory, _, _ = stage17_env
    _, dev_cookies = _make_web_cookies(
        session_factory,
        role="developer",
        external_id="vk:@dev_seg",
        login="Dev Seg",
    )
    edge_headers = {"X-Edge-Key": EDGE_KEY}

    with session_factory() as db:
        inst = Installation(
            name="Seg Box",
            culture_name="Lettuce",
            light_gpio_pin=4,
            flash_gpio_pin=5,
            is_archived=False,
        )
        db.add(inst)
        db.flush()
        cam = Camera(
            hardware_id="cam-cap-17",
            auto_name="Cam 17",
            installation_id=inst.id,
            is_online=True,
        )
        db.add(cam)
        db.commit()
        cam_id = cam.id

    # 1. Дефолт mock_capture_interval_sec == 10 и изменение через PATCH /api/system/settings
    r_set_init = client.get("/api/system/settings")
    assert r_set_init.status_code == 200
    assert r_set_init.json()["mock_capture_interval_sec"] == 10

    r_set_patch = client.patch(
        "/api/system/settings",
        cookies=dev_cookies,
        json={"mock_capture_interval_sec": 25},
    )
    assert r_set_patch.status_code == 200
    assert r_set_patch.json()["mock_capture_interval_sec"] == 25

    assert (
        client.patch(
            "/api/system/settings",
            cookies=dev_cookies,
            json={"mock_capture_interval_sec": 0},
        ).status_code
        == 422
    )

    # 2. Heartbeat с onnx_available=False -> 'auto' разрешается в 'hsv', выбор 'onnx' -> 400
    hb_hsv_only = {
        "software": {
            "edge_version": "0.17.0",
            "python_version": "3.12",
            "model_name": "hsv",
            "available_segmentation_modes": ["hsv"],
            "onnx_available": False,
            "onnx_unavailable_reason": "onnxruntime не установлен",
        },
        "hardware": {
            "board_model": "Mock",
            "os_info": "Linux",
            "uptime_sec": 50,
            "cpu_temp_c": 40.0,
            "cpu_usage_percent": 10.0,
            "ram_used_mb": 200,
            "ram_total_mb": 2048,
            "disk_free_gb": 10.0,
            "gpio_mode": "mock",
            "mock_cameras": True,
        },
        "offline_queue_count": 0,
        "detected_cameras": [{"hardware_id": "cam-cap-17", "auto_name": "Cam 17"}],
    }
    r_hb1 = client.post("/api/edge/heartbeat", headers=edge_headers, json=hb_hsv_only)
    assert r_hb1.status_code == 200
    assert r_hb1.json()["mock_capture_interval_sec"] == 25
    assert r_hb1.json()["active_installations"][0]["camera_segmentation_modes"] == {
        "cam-cap-17": "hsv"
    }

    r_ctrl1 = client.get(f"/api/cameras/{cam_id}/controls", cookies=dev_cookies)
    assert r_ctrl1.status_code == 200
    assert r_ctrl1.json()["segmentation_mode"] == "hsv"
    assert r_ctrl1.json()["available_segmentation_modes"] == ["hsv"]
    assert r_ctrl1.json()["onnx_available"] is False
    assert r_ctrl1.json()["onnx_unavailable_reason"] == "onnxruntime не установлен"

    r_bad_onnx = client.patch(
        f"/api/cameras/{cam_id}/controls",
        cookies=dev_cookies,
        json={"segmentation_mode": "onnx"},
    )
    assert r_bad_onnx.status_code == 400

    # 3. Heartbeat с onnx_available=True -> 'auto' разрешается в 'onnx', live-frame получает переключение на лету
    hb_with_onnx = {
        **hb_hsv_only,
        "software": {
            "edge_version": "0.17.0",
            "python_version": "3.12",
            "model_name": "plant_seg.onnx",
            "available_segmentation_modes": ["onnx", "hsv"],
            "onnx_available": True,
            "onnx_unavailable_reason": None,
        },
    }
    r_hb2 = client.post("/api/edge/heartbeat", headers=edge_headers, json=hb_with_onnx)
    assert r_hb2.status_code == 200
    assert r_hb2.json()["active_installations"][0]["camera_segmentation_modes"] == {
        "cam-cap-17": "onnx"
    }

    r_start = client.post(f"/api/cameras/{cam_id}/live/start", cookies=dev_cookies)
    assert r_start.status_code == 200
    assert r_start.json()["segmentation_mode"] == "onnx"
    assert r_start.json()["available_segmentation_modes"] == ["onnx", "hsv"]
    assert r_start.json()["onnx_available"] is True

    client.patch(
        f"/api/cameras/{cam_id}/controls",
        cookies=dev_cookies,
        json={"segmentation_mode": "hsv"},
    )
    r_live = client.post(
        "/api/edge/cameras/cam-cap-17/live-frame",
        headers={**edge_headers, "X-Device-Online": "1"},
        content=b"",
    )
    assert r_live.status_code == 200
    assert r_live.json()["segmentation_mode"] == "hsv"
