import contextlib
import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from server.api.deps import (
    ClientUser,
    format_utc_z,
    get_current_user_optional,
    get_db,
    require_role,
)
from server.core.bot_info import get_telegram_bot_username
from server.core.cv_calibration_service import get_cv_weights_status, reset_cv_weights
from server.core.db_maintenance import (
    DEFAULT_DARK_BRIGHTNESS_THRESHOLD,
    CleanupScheduleMode,
    MaintenanceAction,
    cleanup_captures,
    get_db_status_payload,
    get_latest_sqlite_backup,
    preview_cleanup_captures,
    rollback_to_latest_sqlite_backup,
    run_db_maintenance,
)
from server.core.system_status import is_rpi_online
from server.db.models import Camera, SystemSetting, User
from shared.light_cycle import DEFAULT_DAY_END, DEFAULT_DAY_START
from shared.version import get_app_version

router = APIRouter(tags=["system"])


class SystemSettingsPatch(BaseModel):
    """Тело запроса PATCH /api/system/settings."""

    model_config = ConfigDict(extra="ignore")

    capture_interval_hours: int | None = Field(default=None, strict=True, ge=1)
    debug_mode: bool | None = Field(default=None, strict=True)
    capture_delay_sec: float | None = Field(default=None, ge=0.0, le=30.0)
    mock_capture_interval_sec: int | None = Field(
        default=None, strict=True, ge=1, le=86400
    )


class DbMaintenanceRequest(BaseModel):
    """Тело запроса POST /api/system/db/maintenance."""

    model_config = ConfigDict(extra="ignore")

    action: MaintenanceAction
    confirm: bool = Field(..., strict=True)


class CaptureCleanupRequest(BaseModel):
    """Тело запроса предпросмотра/удаления ночных и тёмных кадров."""

    model_config = ConfigDict(extra="ignore")

    installation_id: int | None = Field(default=None, ge=1)
    filter_night: bool = Field(default=True, strict=True)
    schedule_mode: CleanupScheduleMode = "auto"
    day_start: str = DEFAULT_DAY_START
    day_end: str = DEFAULT_DAY_END
    filter_dark: bool = Field(default=False, strict=True)
    brightness_threshold: float = Field(
        default=DEFAULT_DARK_BRIGHTNESS_THRESHOLD, ge=1.0, le=200.0
    )
    include_manual: bool = Field(default=False, strict=True)
    capture_ids: list[int] | None = None
    confirm: bool = Field(default=False, strict=True)


@router.get("/api/version", response_model=dict[str, Any])
def get_version(
    _client_user: Annotated[Any, Depends(get_current_user_optional)],
) -> dict[str, Any]:
    """4.6. GET /api/version.

    Публичный эндпоинт версии сервера для всех клиентов.
    """
    return {
        "server_version": get_app_version(),
        "bot_username": get_telegram_bot_username(),
    }


def is_raspberry_pi() -> bool:
    """Определяет, запущено ли приложение на физической плате Raspberry Pi."""
    has_model = False
    with contextlib.suppress(OSError):
        model_p = Path("/proc/device-tree/model")
        if model_p.exists():
            content = model_p.read_text(encoding="utf-8", errors="ignore").lower()
            if "raspberry pi" in content:
                has_model = True

    if not has_model:
        with contextlib.suppress(OSError):
            fw_p = Path("/sys/firmware/devicetree/base/model")
            if fw_p.exists():
                content = fw_p.read_text(encoding="utf-8", errors="ignore").lower()
                if "raspberry pi" in content:
                    has_model = True

    if not has_model:
        return False

    return importlib.util.find_spec("gpiozero") is not None


def _get_settings_dict(db: Session) -> dict[str, Any]:
    """Читает актуальные глобальные настройки системы из БД."""
    rows = (
        db.query(SystemSetting)
        .filter(
            SystemSetting.key.in_(
                [
                    "capture_interval_hours",
                    "debug_mode",
                    "capture_delay_sec",
                    "mock_capture_interval_sec",
                ]
            )
        )
        .all()
    )
    by_key = {row.key: row.value for row in rows if row.value is not None}

    raw_interval = by_key.get("capture_interval_hours")
    capture_interval_hours = (
        int(raw_interval) if raw_interval and raw_interval.isdigit() else 1
    )

    raw_debug = by_key.get("debug_mode")
    debug_mode = raw_debug.lower() == "true" if raw_debug else False

    raw_delay = by_key.get("capture_delay_sec")
    capture_delay_sec = float(raw_delay) if raw_delay else 1.5

    raw_mock_interval = by_key.get("mock_capture_interval_sec")
    mock_capture_interval_sec = (
        int(raw_mock_interval)
        if raw_mock_interval
        and raw_mock_interval.isdigit()
        and int(raw_mock_interval) >= 1
        else 10
    )

    return {
        "capture_interval_hours": capture_interval_hours,
        "debug_mode": debug_mode,
        "capture_delay_sec": capture_delay_sec,
        "mock_capture_interval_sec": mock_capture_interval_sec,
    }


@router.get("/api/system/status", response_model=dict[str, Any])
def get_system_status(
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """4.6. GET /api/system/status (Developer).

    Версия сервера, статус подключения RPi, актуальные настройки и телеметрия.
    """
    # 1. Телеметрия RPi и статус подключения
    online, hb_dt = is_rpi_online(db)
    rpi_connection = "online" if online else "offline"
    rpi_last_heartbeat_at = format_utc_z(hb_dt) if hb_dt else None

    telem_setting = (
        db.query(SystemSetting)
        .filter(SystemSetting.key == "rpi_last_telemetry")
        .first()
    )
    rpi_telemetry = None
    if telem_setting and telem_setting.value:
        try:
            rpi_telemetry = json.loads(telem_setting.value)
        except json.JSONDecodeError:
            rpi_telemetry = None

    # 2. Настройки
    settings_dict = _get_settings_dict(db)

    hw_info = rpi_telemetry.get("hardware") if isinstance(rpi_telemetry, dict) else None
    hw_mode = (
        rpi_telemetry.get("hardware_mode") if isinstance(rpi_telemetry, dict) else None
    ) or (hw_info.get("gpio_mode") if isinstance(hw_info, dict) else None)

    real_rpi = False
    if online and (
        hw_mode == "rpi"
        or (
            isinstance(rpi_telemetry, dict)
            and bool(rpi_telemetry.get("is_raspberry_pi"))
        )
        or is_raspberry_pi()
    ):
        real_rpi = True

    if (
        rpi_telemetry
        and isinstance(rpi_telemetry, dict)
        and "hardware_mode" not in rpi_telemetry
    ):
        if hw_mode:
            rpi_telemetry["hardware_mode"] = hw_mode
        else:
            rpi_telemetry["hardware_mode"] = "rpi" if real_rpi else "mock"

    # 3. Сводка по камерам
    all_cameras = db.query(Camera).all()
    cam_total = len(all_cameras)
    cam_online = sum(1 for c in all_cameras if c.is_online)
    cam_bound = sum(1 for c in all_cameras if c.installation_id is not None)
    cameras_summary = {
        "total": cam_total,
        "online": cam_online,
        "offline": cam_total - cam_online,
        "bound": cam_bound,
        "unbound": cam_total - cam_bound,
    }

    return {
        "server_version": get_app_version(),
        "rpi_connection": rpi_connection,
        "rpi_last_heartbeat_at": rpi_last_heartbeat_at,
        "is_real_rpi": real_rpi,
        "cameras_summary": cameras_summary,
        "settings": settings_dict,
        "rpi_telemetry": rpi_telemetry,
        "cv_weights_status": get_cv_weights_status(db),
    }


@router.get("/api/system/settings", response_model=dict[str, Any])
def get_system_settings(
    client_user: Annotated[ClientUser, Depends(get_current_user_optional)],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """4.6. GET /api/system/settings.

    Возвращает актуальные глобальные настройки системы.
    """
    return _get_settings_dict(db)


@router.patch("/api/system/settings", response_model=dict[str, Any])
def patch_system_settings(
    body: SystemSettingsPatch,
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """4.6. PATCH /api/system/settings (Developer).

    Изменение интервала автосъёмки, режима отладки и задержки съёмки.
    """
    now = datetime.now(UTC)
    resp: dict[str, Any] = {}

    # 1. Интервал съёмки
    interval_setting = (
        db.query(SystemSetting)
        .filter(SystemSetting.key == "capture_interval_hours")
        .first()
    )
    current_interval = (
        int(interval_setting.value)
        if interval_setting and interval_setting.value.isdigit()
        else 1
    )

    if body.capture_interval_hours is not None:
        if body.capture_interval_hours != current_interval:
            resp["warning"] = (
                f"Интервал съёмки изменён с {current_interval} на {body.capture_interval_hours} ч: "
                "шаг таймлапса станет неравномерным."
            )
        current_interval = body.capture_interval_hours
        if interval_setting:
            interval_setting.value = str(current_interval)
            interval_setting.updated_at = now
        else:
            db.add(
                SystemSetting(
                    key="capture_interval_hours",
                    value=str(current_interval),
                    updated_at=now,
                )
            )

    resp["capture_interval_hours"] = current_interval

    # 2. Режим отладки
    debug_setting = (
        db.query(SystemSetting).filter(SystemSetting.key == "debug_mode").first()
    )
    current_debug = debug_setting.value.lower() == "true" if debug_setting else False

    if body.debug_mode is not None:
        current_debug = body.debug_mode
        val_str = "true" if current_debug else "false"
        if debug_setting:
            debug_setting.value = val_str
            debug_setting.updated_at = now
        else:
            db.add(
                SystemSetting(
                    key="debug_mode",
                    value=val_str,
                    updated_at=now,
                )
            )

    resp["debug_mode"] = current_debug

    # 3. Задержка съёмки
    delay_setting = (
        db.query(SystemSetting).filter(SystemSetting.key == "capture_delay_sec").first()
    )
    current_delay = (
        float(delay_setting.value) if delay_setting and delay_setting.value else 1.5
    )

    if body.capture_delay_sec is not None:
        current_delay = round(float(body.capture_delay_sec), 2)
        val_str = str(current_delay)
        if delay_setting:
            delay_setting.value = val_str
            delay_setting.updated_at = now
        else:
            db.add(
                SystemSetting(
                    key="capture_delay_sec",
                    value=val_str,
                    updated_at=now,
                )
            )

    resp["capture_delay_sec"] = current_delay

    # 4. Интервал съёмки эмуляции (mock_capture_interval_sec)
    mock_interval_setting = (
        db.query(SystemSetting)
        .filter(SystemSetting.key == "mock_capture_interval_sec")
        .first()
    )
    current_mock_interval = (
        int(mock_interval_setting.value)
        if mock_interval_setting
        and mock_interval_setting.value
        and mock_interval_setting.value.isdigit()
        and int(mock_interval_setting.value) >= 1
        else 10
    )

    if body.mock_capture_interval_sec is not None:
        current_mock_interval = body.mock_capture_interval_sec
        val_str = str(current_mock_interval)
        if mock_interval_setting:
            mock_interval_setting.value = val_str
            mock_interval_setting.updated_at = now
        else:
            db.add(
                SystemSetting(
                    key="mock_capture_interval_sec",
                    value=val_str,
                    updated_at=now,
                )
            )

    resp["mock_capture_interval_sec"] = current_mock_interval

    db.commit()

    return resp


@router.get("/api/system/db/status", response_model=dict[str, Any])
def get_system_db_status(
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """GET /api/system/db/status (Developer): статистика таблиц БД и медиафайлов."""
    data = get_db_status_payload(db)

    data["latest_backup"] = get_latest_sqlite_backup(db)
    return data


@router.post("/api/system/db/rollback", response_model=dict[str, Any])
def db_rollback_endpoint(
    db: Annotated[Session, Depends(get_db)],
    _current_user: Annotated[User, Depends(require_role("developer"))],
) -> dict[str, Any]:
    try:
        res = rollback_to_latest_sqlite_backup(db)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    return {
        "ok": True,
        **res,
        "status": get_db_status_payload(db),
        "latest_backup": get_latest_sqlite_backup(db),
    }


@router.post("/api/system/db/maintenance", response_model=dict[str, Any])
def post_system_db_maintenance(
    body: DbMaintenanceRequest,
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """POST /api/system/db/maintenance (Developer): обслуживание и очистка БД."""
    if not body.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Необходимо подтверждение операции (confirm=true)",
        )
    return run_db_maintenance(
        db=db,
        action=body.action,
        current_user_id=current_user.id,
    )


@router.post("/api/system/db/cleanup/preview", response_model=dict[str, Any])
def post_system_db_cleanup_preview(
    body: CaptureCleanupRequest,
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """POST /api/system/db/cleanup/preview (Developer): предпросмотр очистки ночных/тёмных кадров."""
    return preview_cleanup_captures(
        db,
        installation_id=body.installation_id,
        filter_night=body.filter_night,
        schedule_mode=body.schedule_mode,
        day_start=body.day_start,
        day_end=body.day_end,
        filter_dark=body.filter_dark,
        brightness_threshold=body.brightness_threshold,
        include_manual=body.include_manual,
    )


@router.post("/api/system/db/cleanup", response_model=dict[str, Any])
def post_system_db_cleanup(
    body: CaptureCleanupRequest,
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """POST /api/system/db/cleanup (Developer): удаление ночных/тёмных кадров с автобэкапом SQLite."""
    if not body.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Необходимо подтверждение операции (confirm=true)",
        )
    return cleanup_captures(
        db,
        installation_id=body.installation_id,
        filter_night=body.filter_night,
        schedule_mode=body.schedule_mode,
        day_start=body.day_start,
        day_end=body.day_end,
        filter_dark=body.filter_dark,
        brightness_threshold=body.brightness_threshold,
        include_manual=body.include_manual,
        capture_ids=body.capture_ids,
    )


@router.get("/api/system/weights", response_model=dict[str, Any])
@router.get("/api/system/cv-weights", response_model=dict[str, Any])
def get_system_cv_weights(
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """GET /api/system/weights (Developer): статус и веса калибровки CV."""
    return get_cv_weights_status(db)


@router.post("/api/system/weights/reset", response_model=dict[str, Any])
@router.post("/api/system/cv-weights/reset", response_model=dict[str, Any])
def post_system_cv_weights_reset(
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """POST /api/system/weights/reset (Developer): сброс весов CV к заводским."""
    return reset_cv_weights(db)
