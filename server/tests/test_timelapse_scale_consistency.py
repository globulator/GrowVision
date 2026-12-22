"""Регрессионные тесты согласованности масштаба в /api/timelapse/{id}/frames."""

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from server.api.deps import get_db
from server.core.live_manager import live_manager
from server.core.state import app_state
from server.db.database import Base
from server.db.models import Capture, Installation, PlantMeasurement
from server.main import app


@pytest.fixture
def test_env(tmp_path: Path):
    db_file = tmp_path / "test_timelapse_scale.db"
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


def test_timelapse_never_mixes_median_aruco_across_resolutions(
    client: TestClient, test_env
):
    """Даже при большинстве high-res кадров старые 720p и новые 1296p дают согласованные см²."""
    session_factory, _ = test_env
    db: Session = session_factory()
    try:
        inst = Installation(
            name="Масштаб-тест",
            culture_name="Салат",
            aruco_size_mm=50.0,
            is_archived=False,
        )
        db.add(inst)
        db.commit()
        db.refresh(inst)

        base_t = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)
        # 1 кадр в 720p (aruco=3600, area_px=50000 -> 347.22 см²)
        # 5 кадров в 1296p (aruco=11664, area_px=162000 -> 347.22 см²)
        specs = [(3600.0, 50000.0, 347.22)] + [(11664.0, 162000.0, 347.22)] * 5
        for i, (ar_px, area_px, area_cm2) in enumerate(specs):
            cap = Capture(
                installation_id=inst.id,
                captured_at=base_t + timedelta(hours=i),
                is_manual=False,
                raw_image_path=f"media/{inst.id}/raw_{i}.jpg",
                annotated_image_path=f"media/{inst.id}/ann_{i}.jpg",
                aruco_area_px=ar_px,
            )
            db.add(cap)
            db.flush()
            db.add(
                PlantMeasurement(
                    capture_id=cap.id,
                    plant_index=1,
                    area_px=area_px,
                    area_cm2=area_cm2,
                )
            )
        db.commit()

        resp = client.get(f"/api/timelapse/{inst.id}/frames")
        assert resp.status_code == 200
        frames = resp.json()["frames"]
        assert len(frames) == 6
        for f in frames:
            assert f["total_area_cm2"] == pytest.approx(347.22, abs=0.05)
            assert f["area_display"] == "347.2 см²"
    finally:
        db.close()


def test_timelapse_uses_own_aruco_fallback_and_prefers_persp_cm2(
    client: TestClient, test_env
):
    """Без area_cm2 используется собственный aruco_area_px кадра; при наличии — сумма area_cm2."""
    session_factory, _ = test_env
    db: Session = session_factory()
    try:
        inst = Installation(
            name="Приоритет-тест",
            culture_name="Базилик",
            aruco_size_mm=50.0,
            is_archived=False,
        )
        db.add(inst)
        db.commit()
        db.refresh(inst)

        t0 = datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC)
        # Кадр 1: area_cm2=445.16 (перспективная оценка выше плоской пропорции)
        cap1 = Capture(
            installation_id=inst.id,
            captured_at=t0,
            is_manual=False,
            raw_image_path=f"media/{inst.id}/raw_p1.jpg",
            annotated_image_path=f"media/{inst.id}/ann_p1.jpg",
            aruco_area_px=11666.8,
        )
        # Кадр 2: без area_cm2 (fallback по собственному маркеру 3600, не по 11666.8)
        cap2 = Capture(
            installation_id=inst.id,
            captured_at=t0 + timedelta(hours=1),
            is_manual=False,
            raw_image_path=f"media/{inst.id}/raw_p2.jpg",
            annotated_image_path=f"media/{inst.id}/ann_p2.jpg",
            aruco_area_px=3600.0,
        )
        db.add_all([cap1, cap2])
        db.flush()
        db.add_all(
            [
                PlantMeasurement(
                    capture_id=cap1.id,
                    plant_index=1,
                    area_px=189362.0,
                    area_cm2=445.16,
                ),
                PlantMeasurement(
                    capture_id=cap2.id,
                    plant_index=1,
                    area_px=50400.0,
                    area_cm2=None,
                ),
            ]
        )
        db.commit()

        resp = client.get(f"/api/timelapse/{inst.id}/frames")
        assert resp.status_code == 200
        f1, f2 = resp.json()["frames"]
        assert f1["total_area_cm2"] == pytest.approx(445.16, abs=0.05)
        assert f1["area_display"] == "445.2 см²"
        # 50400 * 25 / 3600 = 350.0 (не искажено соседним 11666.8)
        assert f2["total_area_cm2"] == pytest.approx(350.0, abs=0.05)
        assert f2["area_display"] == "350.0 см²"
    finally:
        db.close()
