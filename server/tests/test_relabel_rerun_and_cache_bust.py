"""Тесты cache-busting ?v=<mtime_ns> и переразметки с area_direction='none'."""

import json
import os
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from server.api import control as control_api
from server.api import edge as edge_api
from server.api.deps import get_db
from server.core import relabel_service
from server.core.live_manager import live_manager
from server.core.state import app_state
from server.db.database import Base
from server.db.models import (
    Capture,
    EdgeCommand,
    Installation,
    PlantMeasurement,
    SystemSetting,
)
from server.main import app


@pytest.fixture
def test_env(tmp_path: Path):
    db_file = tmp_path / "test_relabel_rerun.db"
    engine = create_engine(
        f"sqlite:///{db_file}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db() -> Generator[Session, None, None]:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app_state.clear()
    live_manager.clear()

    try:
        yield session_factory, engine
    finally:
        app.dependency_overrides.pop(get_db, None)
        app_state.clear()
        live_manager.clear()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture
def client(test_env) -> TestClient:
    return TestClient(app)


def _patch_media_dir(monkeypatch: pytest.MonkeyPatch, media_dir: Path) -> None:
    monkeypatch.setattr(edge_api, "get_media_dir", lambda: media_dir)
    monkeypatch.setattr("server.api.timelapse.get_media_dir", lambda: media_dir)
    if hasattr(relabel_service, "get_media_dir"):
        monkeypatch.setattr(relabel_service, "get_media_dir", lambda: media_dir)


def test_capture_relabel_request_accepts_none_and_rejects_empty():
    req = control_api.CaptureRelabelRequest(area_direction="none")
    assert req.area_direction == "none"

    with pytest.raises(ValidationError):
        control_api.CaptureRelabelRequest()

    with pytest.raises(ValidationError):
        control_api.CaptureRelabelRequest(area_direction="invalid")  # type: ignore[arg-type]


def test_timelapse_urls_include_mtime_version_and_update_on_overwrite(
    client: TestClient, test_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    media_dir = tmp_path / "media"
    _patch_media_dir(monkeypatch, media_dir)

    session_factory, _ = test_env
    db: Session = session_factory()
    try:
        inst = Installation(name="CacheTest", culture_name="Салат", aruco_size_mm=50.0)
        db.add(inst)
        db.commit()
        db.refresh(inst)

        raw_path = media_dir / str(inst.id) / "raw_1.jpg"
        ann_path = media_dir / str(inst.id) / "ann_1.jpg"
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_bytes(b"raw-bytes")
        ann_path.write_bytes(b"ann-v1")
        os.utime(ann_path, (1_700_000_000, 1_700_000_000))

        cap = Capture(
            installation_id=inst.id,
            captured_at=datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC),
            is_manual=False,
            raw_image_path=f"media/{inst.id}/raw_1.jpg",
            annotated_image_path=f"media/{inst.id}/ann_1.jpg",
            aruco_area_px=4000.0,
        )
        db.add(cap)
        db.commit()

        r1 = client.get(f"/api/timelapse/{inst.id}/frames")
        assert r1.status_code == 200
        f1 = r1.json()["frames"][0]
        assert f1["raw_url"].startswith(f"/media/{inst.id}/raw_1.jpg?v=")
        assert f1["annotated_url"].startswith(f"/media/{inst.id}/ann_1.jpg?v=")

        ann_path.write_bytes(b"ann-v2")
        os.utime(ann_path, (1_700_000_010, 1_700_000_010))

        r2 = client.get(f"/api/timelapse/{inst.id}/frames")
        assert r2.status_code == 200
        f2 = r2.json()["frames"][0]
        assert f2["annotated_url"] != f1["annotated_url"]
        assert f2["annotated_url"].startswith(f"/media/{inst.id}/ann_1.jpg?v=")
    finally:
        db.close()


def test_relabel_area_none_reruns_single_and_batch_without_shifting_weights(
    test_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    media_dir = tmp_path / "media"
    _patch_media_dir(monkeypatch, media_dir)

    session_factory, _ = test_env
    db: Session = session_factory()
    try:
        initial_weights = {
            "weights": {
                "h_min": 28,
                "h_max": 86,
                "s_min": 70,
                "v_min": 50,
                "onnx_threshold": 0.5,
                "min_area_factor": 1.0,
                "merge_distance_px": 9,
                "watershed_factor": 0.0,
            },
            "correction_count": 3,
            "feedback_history": [],
        }
        db.add(
            SystemSetting(
                key="cv_calibration_weights",
                value=json.dumps(initial_weights, ensure_ascii=False),
            )
        )
        inst = Installation(
            name="RerunTest", culture_name="Базилик", aruco_size_mm=50.0
        )
        db.add(inst)
        db.commit()
        db.refresh(inst)

        caps: list[Capture] = []
        t0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)
        for i in range(1, 3):
            raw_p = media_dir / str(inst.id) / f"raw_{i}.jpg"
            ann_p = media_dir / str(inst.id) / f"ann_{i}.jpg"
            raw_p.parent.mkdir(parents=True, exist_ok=True)
            raw_p.write_bytes(b"raw")
            ann_p.write_bytes(b"ann-old")
            cap = Capture(
                installation_id=inst.id,
                captured_at=t0 + timedelta(hours=i),
                is_manual=False,
                raw_image_path=f"media/{inst.id}/raw_{i}.jpg",
                annotated_image_path=f"media/{inst.id}/ann_{i}.jpg",
                aruco_area_px=4000.0,
            )
            db.add(cap)
            db.flush()
            db.add(
                PlantMeasurement(
                    capture_id=cap.id,
                    plant_index=0,
                    area_px=10000.0,
                    area_cm2=62.5,
                )
            )
            caps.append(cap)
        db.commit()

        single_calls: list[dict] = []
        batch_calls: list[list[dict]] = []

        def fake_vision(**kwargs):
            single_calls.append(kwargs)
            return (
                b"ann-new-single",
                [{"plant_index": 0, "area_px": 16000.0, "area_cm2": 100.0}],
                4000.0,
                kwargs["weights_state"],
            )

        def fake_batch(items, *, weights_state):
            batch_calls.append(items)
            out = []
            for it in items:
                Path(it["out_path"]).write_bytes(b"ann-new-batch")
                out.append(
                    {
                        "capture_id": it["capture_id"],
                        "ok": True,
                        "aruco_area_px": 4000.0,
                        "measurements": [
                            {"plant_index": 0, "area_px": 12000.0, "area_cm2": 75.0}
                        ],
                    }
                )
            return out

        monkeypatch.setattr(relabel_service, "_run_vision_relabel", fake_vision)
        monkeypatch.setattr(relabel_service, "_run_batch_vision_relabel", fake_batch)

        res_single = relabel_service.relabel_capture(
            db, caps[0].id, area_direction="none"
        )
        assert len(single_calls) == 1
        assert single_calls[0]["area_direction"] is None
        assert res_single["annotated_url"].startswith(f"/media/{inst.id}/ann_1.jpg?v=")
        assert res_single["total_area_cm2"] == pytest.approx(100.0, abs=0.05)

        stored_after_single = json.loads(
            db.query(SystemSetting)
            .filter(SystemSetting.key == "cv_calibration_weights")
            .first()
            .value
        )
        assert stored_after_single["weights"] == initial_weights["weights"]
        assert stored_after_single["correction_count"] == 3
        assert (
            db.query(EdgeCommand)
            .filter(EdgeCommand.command_type == "SYNC_CV_WEIGHTS")
            .count()
            == 0
        )

        res_batch = relabel_service.relabel_capture(
            db, caps[0].id, area_direction="none", apply_area_to_all=True
        )
        assert len(batch_calls) == 1
        assert len(batch_calls[0]) == 1
        assert batch_calls[0][0]["capture_id"] == caps[1].id
        assert res_batch["batch_updated_count"] == 2
        stored_after_batch = json.loads(
            db.query(SystemSetting)
            .filter(SystemSetting.key == "cv_calibration_weights")
            .first()
            .value
        )
        assert stored_after_batch["weights"] == initial_weights["weights"]
        assert stored_after_batch["correction_count"] == 3
        assert (
            db.query(EdgeCommand)
            .filter(EdgeCommand.command_type == "SYNC_CV_WEIGHTS")
            .count()
            == 0
        )
    finally:
        db.close()
