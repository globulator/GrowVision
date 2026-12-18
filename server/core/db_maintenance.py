"""Сервис статистики БД и обслуживания (очистка медиа, текущей сессии, установок и полный сброс)."""

import contextlib
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy.orm import Session

from server.api import edge as edge_api
from server.api.deps import format_utc_z
from server.config import get_settings
from server.core.light_state import compute_active_pin_states, sync_app_state_pins
from server.core.live_manager import live_manager
from server.core.rgb import get_rgb_variant_rel_path, resolve_media_abs_path
from server.core.state import app_state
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
from shared.logger import get_logger

logger = get_logger("server.main")

_PLACEHOLDER_PASSWORDS = {
    "",
    "...",
    "secret_developer_password",
    "generate_strong_secret_for_edge_here",
}

MaintenanceAction = Literal[
    "media_only", "current_session", "units_and_cameras", "full_reset"
]

_SERVER_STARTED_AT: datetime = datetime.now(UTC)

_PRESERVED_SESSION_SETTING_KEYS = {
    "server_started_at",
    "capture_interval_hours",
    "debug_mode",
    "capture_delay_sec",
    "mock_capture_interval_sec",
}

_UNITS_AND_CAMERAS_SETTING_PREFIXES = (
    "camera_",
    "inst_",
    "rpi_",
    "day_night_",
    "climate_",
)
_UNITS_AND_CAMERAS_SETTING_EXACT = {
    "global_light_mode",
    "global_flash_mode",
}


def _ensure_utc(dt: datetime | None) -> datetime | None:
    """Нормализует datetime к UTC-aware."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def warn_if_developer_password_missing() -> bool:
    """Логирует предупреждение, если DEVELOPER_PASSWORD не задан или является плейсхолдером."""
    pwd = (get_settings().developer_password or "").strip()
    if pwd in _PLACEHOLDER_PASSWORDS:
        logger.warning(
            "DEVELOPER_PASSWORD не задан в server/.env — вход разработчика недоступен. "
            "Задайте пароль через ./install.sh --set-passwords или в файле server/.env."
        )
        return True
    return False


def set_server_started_at(dt: datetime | None = None) -> datetime:
    """Фиксирует время старта сервера в UTC и проверяет наличие DEVELOPER_PASSWORD."""
    global _SERVER_STARTED_AT
    _SERVER_STARTED_AT = _ensure_utc(dt) or datetime.now(UTC)
    warn_if_developer_password_missing()
    return _SERVER_STARTED_AT


def get_server_started_at() -> datetime:
    """Возвращает время старта сервера в UTC."""
    return _SERVER_STARTED_AT


def mask_database_url(database_url: str) -> str:
    """Маскирует пароль в строке подключения к БД."""
    if not database_url or database_url.startswith("sqlite"):
        return database_url
    try:
        parsed = urlsplit(database_url)
        if parsed.password is None:
            return database_url
        user = parsed.username or ""
        host_part = parsed.hostname or ""
        if parsed.port is not None:
            host_part = f"{host_part}:{parsed.port}"
        netloc = f"{user}:***@{host_part}" if user else f"***@{host_part}"
        return urlunsplit(
            (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
        )
    except Exception:  # noqa: BLE001
        return database_url


def _get_media_stats(media_dir: Path) -> tuple[int, int]:
    """Подсчитывает количество файлов (без .gitkeep) и суммарный размер в байтах."""
    if not media_dir.exists():
        return 0, 0
    files_count = 0
    total_bytes = 0
    for item in media_dir.rglob("*"):
        if item.is_file() and item.name != ".gitkeep":
            files_count += 1
            with contextlib.suppress(OSError):
                total_bytes += item.stat().st_size
    return files_count, total_bytes


def get_db_status_payload(db: Session, media_dir: Path | None = None) -> dict[str, Any]:
    """Собирает статистику БД, время старта сервера и статистику медиафайлов."""
    target_media_dir = media_dir or edge_api.get_media_dir()
    media_files, media_size_bytes = _get_media_stats(target_media_dir)
    return {
        "server_started_at": format_utc_z(get_server_started_at()),
        "database_url_masked": mask_database_url(get_settings().database_url),
        "stats": {
            "users": db.query(User).count(),
            "installations": db.query(Installation).count(),
            "cameras": db.query(Camera).count(),
            "captures": db.query(Capture).count(),
            "measurements": db.query(PlantMeasurement).count(),
            "edge_commands": db.query(EdgeCommand).count(),
            "media_files": media_files,
            "media_size_bytes": media_size_bytes,
        },
    }


def _clear_media_directory(media_dir: Path) -> int:
    """Удаляет все файлы и поддиректории в media_dir, сохраняя .gitkeep."""
    if not media_dir.exists():
        return 0
    removed_files, _ = _get_media_stats(media_dir)
    for item in media_dir.iterdir():
        if item.name == ".gitkeep":
            continue
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                item.unlink()
    return removed_files


def _remove_capture_files(cap: Capture, media_dir: Path) -> int:
    """Удаляет с диска файлы конкретного кадра (raw, annotated, rgb) и пустые папки."""
    removed = 0
    rel_paths = [cap.raw_image_path, cap.annotated_image_path]
    if cap.raw_image_path:
        rel_paths.append(get_rgb_variant_rel_path(cap.raw_image_path))

    seen: set[Path] = set()
    for rel in rel_paths:
        if not rel:
            continue
        abs_path = resolve_media_abs_path(rel, media_dir)
        if abs_path is None or abs_path in seen:
            continue
        seen.add(abs_path)
        if abs_path.is_file():
            with contextlib.suppress(OSError):
                abs_path.unlink()
                removed += 1
            parent = abs_path.parent
            if parent != media_dir and parent.exists():
                with contextlib.suppress(OSError):
                    if not any(parent.iterdir()):
                        parent.rmdir()
    return removed


def _is_units_cameras_setting_key(key: str) -> bool:
    """Проверяет, относится ли ключ SystemSetting к установкам, камерам, свету или климату."""
    if key in _UNITS_AND_CAMERAS_SETTING_EXACT:
        return True
    return any(key.startswith(prefix) for prefix in _UNITS_AND_CAMERAS_SETTING_PREFIXES)


def run_db_maintenance(
    db: Session,
    action: MaintenanceAction,
    current_user_id: int | None = None,
    media_dir: Path | None = None,
) -> dict[str, Any]:
    """Выполняет выбранный режим очистки БД и медиафайлов."""
    target_media_dir = media_dir or edge_api.get_media_dir()
    deleted: dict[str, int] = {}
    current_user_preserved = False

    if action == "media_only":
        deleted["media_files"] = _clear_media_directory(target_media_dir)
        deleted["measurements"] = db.query(PlantMeasurement).delete(
            synchronize_session=False
        )
        deleted["captures"] = db.query(Capture).delete(synchronize_session=False)
        db.commit()

    elif action == "current_session":
        started_at = get_server_started_at()

        all_insts = db.query(Installation).all()
        inst_ids_to_del = {
            inst.id
            for inst in all_insts
            if (dt := _ensure_utc(inst.created_at)) is not None and dt >= started_at
        }

        all_cams = db.query(Camera).all()
        cams_to_del = [
            cam
            for cam in all_cams
            if (dt := _ensure_utc(cam.created_at)) is not None and dt >= started_at
        ]
        cam_ids_to_del = {cam.id for cam in cams_to_del}
        cam_hw_to_del = {cam.hardware_id for cam in cams_to_del}

        all_caps = db.query(Capture).all()
        caps_to_del = [
            cap
            for cap in all_caps
            if (
                ((dt := _ensure_utc(cap.captured_at)) is not None and dt >= started_at)
                or cap.installation_id in inst_ids_to_del
            )
        ]
        cap_ids_to_del = {cap.id for cap in caps_to_del}

        removed_files = 0
        for cap in caps_to_del:
            removed_files += _remove_capture_files(cap, target_media_dir)
        deleted["media_files"] = removed_files

        if cap_ids_to_del:
            deleted["measurements"] = (
                db.query(PlantMeasurement)
                .filter(PlantMeasurement.capture_id.in_(cap_ids_to_del))
                .delete(synchronize_session=False)
            )
            deleted["captures"] = (
                db.query(Capture)
                .filter(Capture.id.in_(cap_ids_to_del))
                .delete(synchronize_session=False)
            )
        else:
            deleted["measurements"] = 0
            deleted["captures"] = 0

        if cam_ids_to_del:
            (
                db.query(Capture)
                .filter(Capture.camera_id.in_(cam_ids_to_del))
                .update({Capture.camera_id: None}, synchronize_session=False)
            )
            for hw_id in cam_hw_to_del:
                live_manager.stop(hw_id)

        if inst_ids_to_del:
            (
                db.query(Camera)
                .filter(Camera.installation_id.in_(inst_ids_to_del))
                .update({Camera.installation_id: None}, synchronize_session=False)
            )

        all_cmds = db.query(EdgeCommand).all()
        cmd_ids_to_del = {
            cmd.id
            for cmd in all_cmds
            if (
                ((dt := _ensure_utc(cmd.created_at)) is not None and dt >= started_at)
                or (
                    cmd.installation_id is not None
                    and cmd.installation_id in inst_ids_to_del
                )
            )
        }
        deleted["edge_commands"] = (
            db.query(EdgeCommand)
            .filter(EdgeCommand.id.in_(cmd_ids_to_del))
            .delete(synchronize_session=False)
            if cmd_ids_to_del
            else 0
        )

        deleted["cameras"] = (
            db.query(Camera)
            .filter(Camera.id.in_(cam_ids_to_del))
            .delete(synchronize_session=False)
            if cam_ids_to_del
            else 0
        )
        deleted["installations"] = (
            db.query(Installation)
            .filter(Installation.id.in_(inst_ids_to_del))
            .delete(synchronize_session=False)
            if inst_ids_to_del
            else 0
        )

        all_users = db.query(User).all()
        user_ids_to_del: set[int] = set()
        for u in all_users:
            dt = _ensure_utc(u.authorized_at)
            if dt is not None and dt >= started_at:
                if current_user_id is not None and u.id == current_user_id:
                    current_user_preserved = True
                else:
                    user_ids_to_del.add(u.id)

        all_invites = db.query(InviteCode).all()
        invite_ids_to_del = {
            inv.id
            for inv in all_invites
            if (
                ((dt := _ensure_utc(inv.created_at)) is not None and dt >= started_at)
                or inv.created_by_user_id in user_ids_to_del
            )
        }
        if user_ids_to_del:
            (
                db.query(InviteCode)
                .filter(InviteCode.used_by_user_id.in_(user_ids_to_del))
                .update({InviteCode.used_by_user_id: None}, synchronize_session=False)
            )
        deleted["invite_codes"] = (
            db.query(InviteCode)
            .filter(InviteCode.id.in_(invite_ids_to_del))
            .delete(synchronize_session=False)
            if invite_ids_to_del
            else 0
        )
        deleted["users"] = (
            db.query(User)
            .filter(User.id.in_(user_ids_to_del))
            .delete(synchronize_session=False)
            if user_ids_to_del
            else 0
        )

        all_contacts = db.query(TelegramContact).all()
        contact_ids_to_del = {
            c.id
            for c in all_contacts
            if (dt := _ensure_utc(c.updated_at)) is not None and dt >= started_at
        }
        deleted["telegram_contacts"] = (
            db.query(TelegramContact)
            .filter(TelegramContact.id.in_(contact_ids_to_del))
            .delete(synchronize_session=False)
            if contact_ids_to_del
            else 0
        )

        for model, key_name in (
            (ClimateSensorReading, "climate_sensors"),
            (PhReading, "ph_readings"),
            (PeripheralLog, "peripheral_logs"),
        ):
            rows = db.query(model).all()
            ids_to_del = {
                r.id
                for r in rows
                if (dt := _ensure_utc(r.recorded_at)) is not None and dt >= started_at
            }
            deleted[key_name] = (
                db.query(model)
                .filter(model.id.in_(ids_to_del))
                .delete(synchronize_session=False)
                if ids_to_del
                else 0
            )

        all_settings = db.query(SystemSetting).all()
        setting_keys_to_del = [
            s.key
            for s in all_settings
            if s.key not in _PRESERVED_SESSION_SETTING_KEYS
            and (dt := _ensure_utc(s.updated_at)) is not None
            and dt >= started_at
        ]
        deleted["system_settings"] = (
            db.query(SystemSetting)
            .filter(SystemSetting.key.in_(setting_keys_to_del))
            .delete(synchronize_session=False)
            if setting_keys_to_del
            else 0
        )

        db.commit()
        remaining_active = (
            db.query(Installation).filter(Installation.is_archived.is_(False)).all()
        )
        sync_app_state_pins(compute_active_pin_states(db, remaining_active))

    elif action == "units_and_cameras":
        deleted["media_files"] = _clear_media_directory(target_media_dir)
        deleted["measurements"] = db.query(PlantMeasurement).delete(
            synchronize_session=False
        )
        deleted["captures"] = db.query(Capture).delete(synchronize_session=False)
        deleted["edge_commands"] = db.query(EdgeCommand).delete(
            synchronize_session=False
        )
        deleted["cameras"] = db.query(Camera).delete(synchronize_session=False)
        deleted["installations"] = db.query(Installation).delete(
            synchronize_session=False
        )

        all_settings = db.query(SystemSetting).all()
        keys_to_del = [
            s.key for s in all_settings if _is_units_cameras_setting_key(s.key)
        ]
        deleted["system_settings"] = (
            db.query(SystemSetting)
            .filter(SystemSetting.key.in_(keys_to_del))
            .delete(synchronize_session=False)
            if keys_to_del
            else 0
        )
        db.commit()
        live_manager.stop_all()
        sync_app_state_pins({})

    elif action == "full_reset":
        deleted["media_files"] = _clear_media_directory(target_media_dir)
        deleted["measurements"] = db.query(PlantMeasurement).delete(
            synchronize_session=False
        )
        deleted["captures"] = db.query(Capture).delete(synchronize_session=False)
        deleted["edge_commands"] = db.query(EdgeCommand).delete(
            synchronize_session=False
        )
        deleted["cameras"] = db.query(Camera).delete(synchronize_session=False)
        deleted["installations"] = db.query(Installation).delete(
            synchronize_session=False
        )
        deleted["invite_codes"] = db.query(InviteCode).delete(synchronize_session=False)
        deleted["telegram_contacts"] = db.query(TelegramContact).delete(
            synchronize_session=False
        )
        deleted["climate_sensors"] = db.query(ClimateSensorReading).delete(
            synchronize_session=False
        )
        deleted["ph_readings"] = db.query(PhReading).delete(synchronize_session=False)
        deleted["peripheral_logs"] = db.query(PeripheralLog).delete(
            synchronize_session=False
        )
        deleted["system_settings"] = db.query(SystemSetting).delete(
            synchronize_session=False
        )
        deleted["users"] = db.query(User).delete(synchronize_session=False)
        db.commit()
        live_manager.stop_all()
        app_state.clear()

    status_after = get_db_status_payload(db, media_dir=target_media_dir)
    return {
        "status": "ok",
        "action": action,
        "deleted": deleted,
        "current_user_preserved": current_user_preserved,
        **status_after,
    }
