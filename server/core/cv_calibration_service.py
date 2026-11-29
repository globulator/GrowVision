"""Сервис хранения, синхронизации и сброса весов CV-калибровки на сервере."""

from __future__ import annotations

import contextlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from server.db.database import upsert_system_setting
from server.db.models import EdgeCommand, SystemSetting
from shared.cv_calibration import (
    build_cv_weights_status,
    normalize_cv_weights_state,
    reset_cv_weights_state,
    save_cv_weights_file,
)

CV_CALIBRATION_WEIGHTS_KEY = "cv_calibration_weights"
DEFAULT_LOCAL_WEIGHTS_PATH = (
    Path(__file__).resolve().parents[2] / "edge_agent" / "vision" / "cv_weights.json"
)


def get_weights_file_path() -> Path | None:
    """Возвращает путь к локальному файлу весов Edge-агента (удобно мокать в тестах)."""
    return DEFAULT_LOCAL_WEIGHTS_PATH


def _sync_local_weights_file(state: dict[str, Any]) -> None:
    """Опционально синхронизирует локальный cv_weights.json, если каталог существует."""
    path = get_weights_file_path()
    if path is None:
        return
    if path == DEFAULT_LOCAL_WEIGHTS_PATH and "PYTEST_CURRENT_TEST" in os.environ:
        return
    if path.parent.is_dir():
        with contextlib.suppress(OSError):
            save_cv_weights_file(path, state)


def get_cv_weights_state(db: Session) -> dict[str, Any]:
    """Читает текущее состояние весов CV-сегментации из SystemSetting."""
    row = (
        db.query(SystemSetting)
        .filter(SystemSetting.key == CV_CALIBRATION_WEIGHTS_KEY)
        .first()
    )
    if row and row.value:
        with contextlib.suppress(Exception):
            parsed = json.loads(row.value)
            if isinstance(parsed, dict):
                return normalize_cv_weights_state(parsed)
    return reset_cv_weights_state()


def save_cv_weights_state(
    db: Session,
    state: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Нормализует и сохраняет состояние весов CV-сегментации в SystemSetting."""
    normalized = normalize_cv_weights_state(state)
    ts = now or datetime.now(UTC)
    upsert_system_setting(
        db,
        CV_CALIBRATION_WEIGHTS_KEY,
        json.dumps(normalized, ensure_ascii=False),
        ts,
    )
    _sync_local_weights_file(normalized)
    return normalized


def get_cv_weights_status(db: Session) -> dict[str, Any]:
    """Возвращает статус калибровки CV-весов для API-клиентов."""
    return build_cv_weights_status(get_cv_weights_state(db))


def reset_cv_weights(db: Session, *, enqueue_command: bool = True) -> dict[str, Any]:
    """Сбрасывает веса CV-сегментации к заводским и ставит команду сброса Edge-агенту."""
    now = datetime.now(UTC)
    state = reset_cv_weights_state()
    saved = save_cv_weights_state(db, state, now=now)
    if enqueue_command:
        db.add(
            EdgeCommand(
                command_type="RESET_CV_WEIGHTS",
                installation_id=None,
                is_global=True,
                payload=json.dumps(saved, ensure_ascii=False),
                status="pending",
            )
        )
    db.commit()
    return {
        "status": "ok",
        **build_cv_weights_status(saved),
    }
