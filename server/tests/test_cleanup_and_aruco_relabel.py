import io
import sqlite3
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from server.api.deps import get_db
from server.config import get_settings
from server.core.rate_limit import login_limiter
from server.db.database import Base
from server.db.models import Capture, EdgeCommand, Installation, PlantMeasurement
from server.main import app

CLIENT_KEY = "test-client-secret-key"
EDGE_KEY = "test-edge-secret-key"
BIO_PASS = "bio-pass"
DEV_PASS = "dev-pass"


def _jpeg_bytes(rgb: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (120, 90), rgb).save(buf, format="JPEG")
    return buf.getvalue()


def _local_to_utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 21, hour, minute, 5).astimezone().astimezone(UTC)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_cleanup_aruco.db"
    engine = create_engine(
        f"sqlite:///{db_file}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(
        autocommit=False, autoflush=False, expire_on_commit=False, bind=engine
    )

    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("server.api.edge.get_media_dir", lambda: media_dir)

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
        yield {
            "db_file": db_file,
            "media_dir": media_dir,
            "session_factory": session_factory,
        }
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _login(
    client: TestClient,
    login: str,
    password: str,
    ext_id: str,
    *,
    client_type: str = "cli",
) -> dict[str, str]:
    r = client.post(
        "/api/auth/login",
        headers={"X-Client-Key": CLIENT_KEY},
        json={
            "client_type": client_type,
            "external_id": ext_id,
            "login": login,
            "password": password,
        },
    )
    assert r.status_code == 200, r.text
    return {
        "X-Client-Key": CLIENT_KEY,
        "X-Client-Type": client_type,
        "X-External-Id": ext_id,
    }


def _seed_capture(
    db: Session,
    media_dir: Path,
    inst_id: int,
    name: str,
    captured_at: datetime,
    *,
    rgb: tuple[int, int, int] = (200, 200, 200),
    is_manual: bool = False,
    aruco_area_px: float | None = 500.0,
) -> Capture:
    inst_dir = media_dir / str(inst_id)
    inst_dir.mkdir(parents=True, exist_ok=True)
    raw_rel = f"media/{inst_id}/{name}_raw.jpg"
    ann_rel = f"media/{inst_id}/{name}_ann.jpg"
    (inst_dir / f"{name}_raw.jpg").write_bytes(_jpeg_bytes(rgb))
    (inst_dir / f"{name}_ann.jpg").write_bytes(_jpeg_bytes(rgb))

    cap = Capture(
        installation_id=inst_id,
        captured_at=captured_at,
        is_manual=is_manual,
        aruco_area_px=aruco_area_px,
        raw_image_path=raw_rel,
        annotated_image_path=ann_rel,
    )
    db.add(cap)
    db.flush()
    db.add(
        PlantMeasurement(
            capture_id=cap.id,
            plant_index=0,
            area_px=1000.0,
            width_px=40.0,
            height_px=25.0,
            width_mm=20.0 if aruco_area_px else None,
            height_mm=12.5 if aruco_area_px else None,
            area_cm2=50.0 if aruco_area_px else None,
        )
    )
    db.commit()
    db.refresh(cap)
    return cap


def test_cleanup_preview_and_delete_with_sqlite_backup(env):
    client = TestClient(app)
    dev_h = _login(client, "developer", DEV_PASS, "dev-cleanup")
    bio_client = TestClient(app)
    bio_h = _login(bio_client, "biologist", BIO_PASS, "123456", client_type="telegram")
    sf = env["session_factory"]
    media_dir = env["media_dir"]

    with sf() as db:
        inst = Installation(
            name="Unit 1",
            culture_name="Салат",
            light_gpio_pin=None,
            flash_gpio_pin=None,
            aruco_size_mm=50.0,
        )
        db.add(inst)
        db.commit()
        db.refresh(inst)
        c_night_dark = _seed_capture(
            db, media_dir, inst.id, "n1", _local_to_utc(1), rgb=(5, 5, 5)
        )
        c_night_bright = _seed_capture(
            db, media_dir, inst.id, "n2", _local_to_utc(2), rgb=(40, 210, 140)
        )
        c_day_ok = _seed_capture(
            db, media_dir, inst.id, "d1", _local_to_utc(12), rgb=(180, 180, 180)
        )
        c_day_dark = _seed_capture(
            db, media_dir, inst.id, "d2", _local_to_utc(13), rgb=(4, 4, 4)
        )
        c_night_manual = _seed_capture(
            db,
            media_dir,
            inst.id,
            "nm",
            _local_to_utc(3),
            rgb=(5, 5, 5),
            is_manual=True,
        )

    assert (
        bio_client.post(
            "/api/system/db/cleanup/preview", headers=bio_h, json={}
        ).status_code
        == 403
    )

    r_prev_night = client.post(
        "/api/system/db/cleanup/preview",
        headers=dev_h,
        json={
            "filter_night": True,
            "filter_dark": False,
            "day_start": "08:00",
            "day_end": "22:00",
            "include_manual": False,
        },
    )
    assert r_prev_night.status_code == 200
    prev_night = r_prev_night.json()
    assert set(prev_night["capture_ids"]) == {c_night_dark.id, c_night_bright.id}

    r_prev_both = client.post(
        "/api/system/db/cleanup/preview",
        headers=dev_h,
        json={
            "filter_night": True,
            "filter_dark": True,
            "brightness_threshold": 25,
            "day_start": "08:00",
            "day_end": "22:00",
            "include_manual": False,
        },
    )
    assert r_prev_both.status_code == 200
    prev_both = r_prev_both.json()
    assert set(prev_both["capture_ids"]) == {
        c_night_dark.id,
        c_night_bright.id,
        c_day_dark.id,
    }

    assert (
        client.post(
            "/api/system/db/cleanup",
            headers=dev_h,
            json={"confirm": False, "capture_ids": prev_night["capture_ids"]},
        ).status_code
        == 400
    )

    r_del = client.post(
        "/api/system/db/cleanup",
        headers=dev_h,
        json={
            "confirm": True,
            "filter_night": True,
            "filter_dark": False,
            "day_start": "08:00",
            "day_end": "22:00",
            "include_manual": False,
            "capture_ids": prev_night["capture_ids"],
        },
    )
    assert r_del.status_code == 200
    del_data = r_del.json()
    assert del_data["deleted"]["captures"] == 2
    assert del_data["deleted"]["measurements"] == 2
    assert del_data["backup_path"] is not None
    backup_path = Path(del_data["backup_path"])
    assert backup_path.is_file()

    con = sqlite3.connect(backup_path)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert con.execute("SELECT COUNT(*) FROM captures").fetchone()[0] == 5
    con.close()

    with sf() as db:
        remaining = {c.id for c in db.query(Capture).all()}
    assert remaining == {c_day_ok.id, c_day_dark.id, c_night_manual.id}


def test_relabel_aruco_clear_redetect_and_batch(env, monkeypatch: pytest.MonkeyPatch):
    client = TestClient(app)
    dev_h = _login(client, "developer", DEV_PASS, "dev-aruco")
    sf = env["session_factory"]
    media_dir = env["media_dir"]

    with sf() as db:
        u1 = Installation(
            name="U1",
            culture_name="Салат",
            light_gpio_pin=None,
            flash_gpio_pin=None,
            aruco_size_mm=50.0,
        )
        u2 = Installation(
            name="U2",
            culture_name="Мята",
            light_gpio_pin=None,
            flash_gpio_pin=None,
            aruco_size_mm=50.0,
        )
        db.add_all([u1, u2])
        db.commit()
        db.refresh(u1)
        db.refresh(u2)
        c1 = _seed_capture(
            db, media_dir, u1.id, "a1", _local_to_utc(12), aruco_area_px=500.0
        )
        c2 = _seed_capture(
            db, media_dir, u1.id, "a2", _local_to_utc(13), aruco_area_px=600.0
        )
        c_other = _seed_capture(
            db, media_dir, u2.id, "b1", _local_to_utc(12), aruco_area_px=700.0
        )

    assert (
        client.post(
            f"/api/captures/{c1.id}/relabel", headers=dev_h, json={}
        ).status_code
        == 422
    )

    r_clear = client.post(
        f"/api/captures/{c1.id}/relabel",
        headers=dev_h,
        json={"aruco_action": "clear"},
    )
    assert r_clear.status_code == 200
    d_clear = r_clear.json()
    assert d_clear["aruco_area_px"] is None
    assert d_clear["total_area_cm2"] is None
    assert d_clear["weights_updated"] is False
    assert "px" in d_clear["area_display"]

    with sf() as db:
        assert (
            db.query(EdgeCommand)
            .filter(EdgeCommand.command_type == "SYNC_CV_WEIGHTS")
            .count()
            == 0
        )
        assert (
            db.query(Capture).filter(Capture.id == c2.id).first().aruco_area_px == 600.0
        )

    fake_jpg = _jpeg_bytes((50, 120, 50))
    monkeypatch.setattr(
        "server.core.relabel_service._run_vision_relabel",
        lambda **_kw: (
            fake_jpg,
            [
                {
                    "plant_index": 0,
                    "area_px": 1000.0,
                    "width_px": 40.0,
                    "height_px": 25.0,
                    "width_mm": 10.0,
                    "height_mm": 6.25,
                    "area_cm2": 25.0,
                }
            ],
            1000.0,
            None,
        ),
    )
    r_redetect = client.post(
        f"/api/captures/{c1.id}/relabel",
        headers=dev_h,
        json={"aruco_action": "redetect"},
    )
    assert r_redetect.status_code == 200
    d_redetect = r_redetect.json()
    assert d_redetect["aruco_area_px"] == 1000.0
    assert d_redetect["total_area_cm2"] == 25.0
    assert d_redetect["weights_updated"] is False

    r_batch_clear = client.post(
        f"/api/captures/{c1.id}/relabel",
        headers=dev_h,
        json={"aruco_action": "clear", "apply_to_installation": True},
    )
    assert r_batch_clear.status_code == 200
    assert r_batch_clear.json()["batch_updated_count"] == 2

    with sf() as db:
        assert (
            db.query(Capture).filter(Capture.id == c1.id).first().aruco_area_px is None
        )
        assert (
            db.query(Capture).filter(Capture.id == c2.id).first().aruco_area_px is None
        )
        assert (
            db.query(Capture).filter(Capture.id == c_other.id).first().aruco_area_px
            == 700.0
        )


def test_heartbeat_carries_effective_day_night_schedule(env):
    client = TestClient(app)
    sf = env["session_factory"]
    with sf() as db:
        inst = Installation(
            name="U-DN",
            culture_name="Укроп",
            light_gpio_pin=None,
            flash_gpio_pin=None,
        )
        db.add(inst)
        db.commit()
        db.refresh(inst)
        inst_id = inst.id

    dev_h = _login(client, "developer", DEV_PASS, "dev-dn")
    assert (
        client.post(
            "/api/control/day-night",
            headers=dev_h,
            json={
                "target": inst_id,
                "enabled": True,
                "day_start": "07:30",
                "day_end": "21:30",
            },
        ).status_code
        == 200
    )

    r_hb = client.post(
        "/api/edge/heartbeat",
        headers={"X-Edge-Key": EDGE_KEY},
        json={
            "software": {
                "edge_version": "0.1.0-test",
                "python_version": "3.12",
                "model_name": "mock",
            },
            "hardware": {
                "board_model": "Raspberry Pi 4",
                "os_info": "Linux",
                "uptime_sec": 10,
                "cpu_temp_c": 45.0,
                "cpu_usage_percent": 10.0,
                "ram_used_mb": 100,
                "ram_total_mb": 1024,
                "disk_free_gb": 12.5,
                "gpio_mode": "mock",
            },
        },
    )
    assert r_hb.status_code == 200, r_hb.text
    insts = r_hb.json()["active_installations"]
    target = next(i for i in insts if i["id"] == inst_id)
    assert target["day_night_enabled"] is True
    assert target["day_start"] == "07:30"
    assert target["day_end"] == "21:30"
    assert target["day_night_phase"] in ("day", "night")
