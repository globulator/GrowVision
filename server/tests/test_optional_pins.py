import sqlite3
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from server.api.deps import get_db
from server.config import get_settings
from server.core.rate_limit import login_limiter
from server.db.database import Base, create_db_engine, init_db
from server.db.models import Installation
from server.main import app

CLIENT_KEY = "test-client-secret-key"
EDGE_KEY = "test-edge-secret-key"
BIO_PASS = "bio-pass"
DEV_PASS = "dev-pass"


@pytest.fixture
def test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Изолирует БД, настройки и лимитер для тестов необязательных GPIO-пинов."""
    db_file = tmp_path / "test_optional_pins.db"
    engine = create_engine(
        f"sqlite:///{db_file}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    test_media_dir = tmp_path / "media"
    test_media_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("server.api.edge.get_media_dir", lambda: test_media_dir)

    settings = get_settings()
    monkeypatch.setattr(settings, "client_api_key", CLIENT_KEY)
    monkeypatch.setattr(settings, "edge_api_key", EDGE_KEY)
    monkeypatch.setattr(settings, "biologist_password", BIO_PASS)
    monkeypatch.setattr(settings, "developer_password", DEV_PASS)

    login_limiter.clear()

    def override_get_db() -> Generator[Session, None, None]:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield {"session_factory": session_factory}
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _dev_headers(client: TestClient) -> dict[str, str]:
    r_login = client.post(
        "/api/auth/login",
        headers={"X-Client-Key": CLIENT_KEY},
        json={
            "client_type": "cli",
            "external_id": "dev-opt-pins",
            "login": "developer",
            "password": DEV_PASS,
        },
    )
    assert r_login.status_code == 200
    return {
        "X-Client-Key": CLIENT_KEY,
        "X-Client-Type": "cli",
        "X-External-Id": "dev-opt-pins",
    }


def test_create_and_clear_optional_gpio_pins(test_env):
    """Создание без пинов и очистка пинов через null/'' без отката на старое значение."""
    client = TestClient(app)
    headers = _dev_headers(client)
    session_factory = test_env["session_factory"]

    r_empty = client.post(
        "/api/installations",
        headers=headers,
        json={
            "name": "No Pins Box",
            "culture_name": "Салат",
            "light_gpio_pin": None,
            "flash_gpio_pin": None,
        },
    )
    assert r_empty.status_code == 201
    empty_data = r_empty.json()
    assert empty_data["light_gpio_pin"] is None
    assert empty_data["flash_gpio_pin"] is None
    assert empty_data["light_pins"] == []
    assert empty_data["flash_pins"] == []

    r_with_pins = client.post(
        "/api/installations",
        headers=headers,
        json={
            "name": "Clear Box",
            "culture_name": "Базилик",
            "light_gpio_pin": 17,
            "flash_gpio_pin": 27,
        },
    )
    assert r_with_pins.status_code == 201
    inst_id = r_with_pins.json()["id"]

    r_clear_flash = client.patch(
        f"/api/installations/{inst_id}",
        headers=headers,
        json={"flash_gpio_pin": None},
    )
    assert r_clear_flash.status_code == 200
    assert r_clear_flash.json()["light_gpio_pin"] == 17
    assert r_clear_flash.json()["light_pins"] == [17]
    assert r_clear_flash.json()["flash_gpio_pin"] is None
    assert r_clear_flash.json()["flash_pins"] == []

    r_clear_light = client.patch(
        f"/api/installations/{inst_id}",
        headers=headers,
        json={"light_gpio_pin": ""},
    )
    assert r_clear_light.status_code == 200
    assert r_clear_light.json()["light_gpio_pin"] is None
    assert r_clear_light.json()["light_pins"] == []
    assert r_clear_light.json()["flash_gpio_pin"] is None
    assert r_clear_light.json()["flash_pins"] == []

    with session_factory() as db:
        inst_db = db.query(Installation).filter(Installation.id == inst_id).first()
        assert inst_db is not None
        assert inst_db.light_gpio_pin is None
        assert inst_db.flash_gpio_pin is None

    r_relays = client.get("/api/control/relays", headers=headers)
    assert r_relays.status_code == 200
    items = {i["installation_id"]: i for i in r_relays.json()["installations"]}
    assert items[inst_id]["light_gpio_pin"] is None
    assert items[inst_id]["flash_gpio_pin"] is None
    assert items[inst_id]["light_pins"] == []
    assert items[inst_id]["flash_pins"] == []


def test_controls_and_day_night_with_empty_pins(
    test_env, monkeypatch: pytest.MonkeyPatch
):
    """Пустые каналы дают 422 на ручном управлении и тесте, но сохраняют световой день."""
    monkeypatch.setattr("server.api.control.check_rpi_online", lambda _db: None)
    client = TestClient(app)
    headers = _dev_headers(client)

    r_create = client.post(
        "/api/installations",
        headers=headers,
        json={
            "name": "Schedule Only",
            "culture_name": "Мята",
            "light_gpio_pin": None,
            "flash_gpio_pin": None,
        },
    )
    assert r_create.status_code == 201
    inst_id = r_create.json()["id"]

    assert (
        client.post(
            "/api/control/light/main",
            headers=headers,
            json={"target": inst_id, "state": True},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/control/light/flash",
            headers=headers,
            json={"target": inst_id, "state": True},
        ).status_code
        == 422
    )
    for ch in ("light", "flash", "all"):
        assert (
            client.post(
                "/api/control/relay-test",
                headers=headers,
                json={"target": inst_id, "channel": ch},
            ).status_code
            == 422
        )

    r_dn = client.post(
        "/api/control/day-night",
        headers=headers,
        json={
            "target": inst_id,
            "enabled": True,
            "day_start": "08:00",
            "day_end": "20:00",
        },
    )
    assert r_dn.status_code == 200

    r_relays = client.get("/api/control/relays", headers=headers)
    assert r_relays.status_code == 200
    items = {i["installation_id"]: i for i in r_relays.json()["installations"]}
    assert items[inst_id]["day_night_enabled"] is True
    assert items[inst_id]["day_start"] == "08:00"
    assert items[inst_id]["day_end"] == "20:00"


def test_sqlite_legacy_migration_preserves_fk_and_allows_nulls(tmp_path: Path):
    """Миграция старой NOT NULL таблицы сохраняет связи FK, sequence и разрешает NULL."""
    db_file = tmp_path / "legacy_fk.db"
    con = sqlite3.connect(db_file)
    con.execute("PRAGMA foreign_keys = ON;")
    con.execute(
        """
        CREATE TABLE installations (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(100) NOT NULL UNIQUE,
            culture_name VARCHAR(100) NOT NULL,
            light_gpio_pin INTEGER NOT NULL,
            flash_gpio_pin INTEGER NOT NULL,
            aruco_size_mm FLOAT,
            is_archived BOOLEAN NOT NULL DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
            CONSTRAINT ck_installations_aruco_size_positive CHECK (aruco_size_mm > 0)
        );
        """
    )
    con.execute(
        """
        CREATE TABLE cameras (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            hardware_id VARCHAR(100) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL,
            installation_id INTEGER,
            FOREIGN KEY (installation_id) REFERENCES installations(id) ON DELETE CASCADE
        );
        """
    )
    con.execute(
        "INSERT INTO installations (id, name, culture_name, light_gpio_pin, flash_gpio_pin) "
        "VALUES (1, 'U1', 'Салат', 17, 27);"
    )
    con.execute(
        "INSERT INTO cameras (hardware_id, name, installation_id) VALUES ('cam-1', 'Cam 1', 1);"
    )
    con.commit()
    con.close()

    eng = create_db_engine(f"sqlite:///{db_file}")
    init_db(eng)
    eng.dispose()

    con = sqlite3.connect(db_file)
    con.execute("PRAGMA foreign_keys = ON;")
    info = {
        r[1]: r[3] for r in con.execute("PRAGMA table_info(installations)").fetchall()
    }
    assert info["light_gpio_pin"] == 0 and info["flash_gpio_pin"] == 0

    con.execute(
        "INSERT INTO installations (name, culture_name, light_gpio_pin, flash_gpio_pin) "
        "VALUES ('U2', 'Мята', NULL, NULL);"
    )
    inst_rows = con.execute(
        "SELECT id, name, light_gpio_pin, flash_gpio_pin FROM installations ORDER BY id"
    ).fetchall()
    cam_rows = con.execute(
        "SELECT hardware_id, installation_id FROM cameras"
    ).fetchall()
    fk_issues = con.execute("PRAGMA foreign_key_check").fetchall()
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()

    assert inst_rows == [(1, "U1", 17, 27), (2, "U2", None, None)]
    assert cam_rows == [("cam-1", 1)]
    assert fk_issues == []
    assert integrity == "ok"
