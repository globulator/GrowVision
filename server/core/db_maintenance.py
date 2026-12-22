"""Сервис статистики БД и обслуживания (очистка медиа, текущей сессии, установок и полный сброс)."""

import contextlib
import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from server.api import edge as edge_api
from server.api.deps import format_utc_z
from server.config import get_settings
from server.core.light_state import (
    compute_active_pin_states,
    get_global_day_night_settings,
    get_installation_light_snapshot,
    sync_app_state_pins,
)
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
from shared.light_cycle import (
    DEFAULT_DAY_END,
    DEFAULT_DAY_START,
    is_day_phase,
    validate_day_night_window,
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


def _move_or_unlink_media_file(
    abs_path: Path,
    media_root_resolved: Path,
    backup_media_root: Path | None,
    moved_rel_paths: list[str] | None,
) -> bool:
    """Переносит файл в корзину-бэкап (если задана) либо удаляет с диска."""
    try:
        if backup_media_root is not None and moved_rel_paths is not None:
            rel = abs_path.resolve().relative_to(media_root_resolved)
            dst = backup_media_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(abs_path), str(dst))
            moved_rel_paths.append(rel.as_posix())
            return True
        abs_path.unlink()
        return True
    except (OSError, ValueError) as exc:
        logger.warning("Не удалось переместить/удалить медиафайл %s: %s", abs_path, exc)
        return False


def _clear_media_directory(
    media_dir: Path,
    *,
    backup_media_root: Path | None = None,
    moved_rel_paths: list[str] | None = None,
) -> int:
    """Удаляет или переносит в бэкап все файлы в media_dir, сохраняя .gitkeep."""
    if not media_dir.exists():
        return 0
    removed_files = 0
    media_root_resolved = media_dir.resolve()
    for item in list(media_dir.rglob("*")):
        if item.is_file() and item.name != ".gitkeep":  # noqa: SIM102
            if _move_or_unlink_media_file(
                item, media_root_resolved, backup_media_root, moved_rel_paths
            ):
                removed_files += 1
    for item in sorted(
        (p for p in media_dir.rglob("*") if p.is_dir()),
        key=lambda p: len(p.parts),
        reverse=True,
    ):
        with contextlib.suppress(OSError):
            if not any(item.iterdir()):
                item.rmdir()
    return removed_files


def _remove_capture_files(
    cap: Capture,
    media_dir: Path,
    *,
    backup_media_root: Path | None = None,
    moved_rel_paths: list[str] | None = None,
) -> int:
    """Удаляет или переносит в бэкап файлы конкретного кадра (raw, annotated, rgb) и пустые папки."""
    removed = 0
    rel_paths = [cap.raw_image_path, cap.annotated_image_path]
    if cap.raw_image_path:
        rel_paths.append(get_rgb_variant_rel_path(cap.raw_image_path))

    media_root_resolved = media_dir.resolve()
    seen: set[Path] = set()
    for rel in rel_paths:
        if not rel:
            continue
        abs_path = resolve_media_abs_path(rel, media_dir)
        if abs_path is None or abs_path in seen:
            continue
        seen.add(abs_path)
        if abs_path.is_file():
            if _move_or_unlink_media_file(
                abs_path, media_root_resolved, backup_media_root, moved_rel_paths
            ):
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
    backup_path = _create_sqlite_backup(db, label=action)
    deleted: dict[str, int] = {}
    current_user_preserved = False

    media_bak_dir = _prepare_media_backup_dir(db, backup_path)
    moved_media_rels: list[str] = []
    try:
        if action == "media_only":
            deleted["media_files"] = _clear_media_directory(
                target_media_dir,
                backup_media_root=media_bak_dir,
                moved_rel_paths=moved_media_rels,
            )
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
                    (
                        (dt := _ensure_utc(cap.captured_at)) is not None
                        and dt >= started_at
                    )
                    or cap.installation_id in inst_ids_to_del
                )
            ]
            cap_ids_to_del = {cap.id for cap in caps_to_del}

            removed_files = 0
            for cap in caps_to_del:
                removed_files += _remove_capture_files(
                    cap,
                    target_media_dir,
                    backup_media_root=media_bak_dir,
                    moved_rel_paths=moved_media_rels,
                )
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
                    (
                        (dt := _ensure_utc(cmd.created_at)) is not None
                        and dt >= started_at
                    )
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
                    (
                        (dt := _ensure_utc(inv.created_at)) is not None
                        and dt >= started_at
                    )
                    or inv.created_by_user_id in user_ids_to_del
                )
            }
            if user_ids_to_del:
                (
                    db.query(InviteCode)
                    .filter(InviteCode.used_by_user_id.in_(user_ids_to_del))
                    .update(
                        {InviteCode.used_by_user_id: None}, synchronize_session=False
                    )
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
                    if (dt := _ensure_utc(r.recorded_at)) is not None
                    and dt >= started_at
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
            deleted["media_files"] = _clear_media_directory(
                target_media_dir,
                backup_media_root=media_bak_dir,
                moved_rel_paths=moved_media_rels,
            )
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
            deleted["media_files"] = _clear_media_directory(
                target_media_dir,
                backup_media_root=media_bak_dir,
                moved_rel_paths=moved_media_rels,
            )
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
            deleted["invite_codes"] = db.query(InviteCode).delete(
                synchronize_session=False
            )
            deleted["telegram_contacts"] = db.query(TelegramContact).delete(
                synchronize_session=False
            )
            deleted["climate_sensors"] = db.query(ClimateSensorReading).delete(
                synchronize_session=False
            )
            deleted["ph_readings"] = db.query(PhReading).delete(
                synchronize_session=False
            )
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

    finally:
        _finalize_media_backup_manifest(
            media_bak_dir, backup_path, target_media_dir, moved_media_rels
        )

    status_after = get_db_status_payload(db, media_dir=target_media_dir)
    return {
        "status": "ok",
        "action": action,
        "deleted": deleted,
        "current_user_preserved": current_user_preserved,
        "backup_path": backup_path,
        "latest_backup": get_latest_sqlite_backup(db),
        **status_after,
    }


CleanupScheduleMode = Literal["auto", "custom"]
DEFAULT_DARK_BRIGHTNESS_THRESHOLD = 25.0


def _compute_capture_media_info(cap: Capture, media_dir: Path) -> tuple[int, int]:
    """Подсчитывает число файлов и суммарный размер в байтах для одного кадра."""
    rel_paths = [cap.raw_image_path, cap.annotated_image_path]
    if cap.raw_image_path:
        rel_paths.append(get_rgb_variant_rel_path(cap.raw_image_path))
    seen: set[Path] = set()
    files_count = 0
    total_bytes = 0
    for rel in rel_paths:
        if not rel:
            continue
        abs_path = resolve_media_abs_path(rel, media_dir)
        if abs_path is None or abs_path in seen:
            continue
        seen.add(abs_path)
        if abs_path.is_file():
            files_count += 1
            with contextlib.suppress(OSError):
                total_bytes += abs_path.stat().st_size
    return files_count, total_bytes


def _measure_image_mean_brightness(abs_path: Path) -> float | None:
    """Вычисляет среднюю яркость кадра (0..255) через Pillow ImageStat."""
    if not abs_path.is_file():
        return None
    try:
        from PIL import Image, ImageStat

        with Image.open(abs_path) as im:
            gray = im.convert("L")
            gray.thumbnail((160, 160))
            if gray.width == 0 or gray.height == 0:
                return None
            return round(float(ImageStat.Stat(gray).mean[0]), 2)
    except Exception:  # noqa: BLE001
        return None


def _get_sqlite_db_path(db: Session) -> Path | None:
    """Возвращает путь к файлу SQLite БД или None для :memory:/не-SQLite."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "sqlite":
        return None
    db_file = bind.url.database
    if not db_file or db_file == ":memory:" or db_file.startswith("file::memory:"):
        return None
    return Path(db_file).resolve()


def _get_sqlite_backup_dir(src_path: Path) -> Path:
    parent = src_path.parent
    return (
        parent.parent
        if (parent / ".git").exists() and os.access(parent.parent, os.W_OK)
        else parent
    )


def _get_media_backup_dir(db_path: Path) -> Path:
    return _get_sqlite_backup_dir(db_path) / f"{db_path.name}.media-bak"


def _clear_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _prepare_media_backup_dir(db: Session, backup_path: str | None) -> Path | None:
    if not backup_path:
        return None
    db_path = _get_sqlite_db_path(db)
    if db_path is None:
        return None
    bak_dir = _get_media_backup_dir(db_path)
    _clear_dir(bak_dir)
    bak_dir.mkdir(parents=True, exist_ok=True)
    return bak_dir


def _finalize_media_backup_manifest(
    bak_dir: Path | None,
    backup_path: str | None,
    media_dir: Path,
    moved_rel_paths: list[str],
) -> None:
    if bak_dir is None or not backup_path:
        return
    if not moved_rel_paths:
        _clear_dir(bak_dir)
        return
    manifest = {
        "backup_filename": Path(backup_path).name,
        "media_dir": str(media_dir.resolve()),
        "files": moved_rel_paths,
        "files_count": len(moved_rel_paths),
    }
    (bak_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )


def _read_media_backup_info(
    db_path: Path, latest_filename: str
) -> dict[str, Any] | None:
    bak_dir = _get_media_backup_dir(db_path)
    manifest_path = bak_dir / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    if data.get("backup_filename") != latest_filename:
        return None
    files = data.get("files")
    if not isinstance(files, list):
        return None
    return data


def _prune_old_sqlite_backups(
    src_path: Path, backup_dir: Path, keep_path: Path
) -> None:
    """Удаляет все предыдущие бэкапы SQLite, оставляя только keep_path."""
    keep_resolved = keep_path.resolve()
    for candidate in backup_dir.glob(f"{src_path.name}.bak-*"):
        try:
            if candidate.is_file() and candidate.resolve() != keep_resolved:
                candidate.unlink()
        except OSError:
            pass


def get_latest_sqlite_backup(db: Session) -> dict[str, Any] | None:
    """Возвращает метаданные самого свежего бэкапа SQLite и привязанных медиафайлов."""
    db_path = _get_sqlite_db_path(db)
    if db_path is None:
        return None
    backup_dir = _get_sqlite_backup_dir(db_path)
    candidates = sorted(
        (p for p in backup_dir.glob(f"{db_path.name}.bak-*") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return None
    latest = candidates[0]
    st = latest.stat()
    media_info = _read_media_backup_info(db_path, latest.name)
    media_files_count = (
        len(media_info.get("files") or []) if isinstance(media_info, dict) else 0
    )
    return {
        "path": str(latest),
        "filename": latest.name,
        "size_bytes": int(st.st_size),
        "created_at": datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(),
        "media_files_count": media_files_count,
        "has_media_backup": media_files_count > 0,
    }


def rollback_to_latest_sqlite_backup(
    db: Session,
    *,
    media_dir: Path | None = None,
) -> dict[str, Any]:
    """Восстанавливает SQLite БД и привязанные медиафайлы из последнего бэкапа."""
    db_path = _get_sqlite_db_path(db)
    if db_path is None:
        raise ValueError("Откат доступен только для файловой базы SQLite.")
    latest = get_latest_sqlite_backup(db)
    if not latest:
        raise FileNotFoundError("Резервная копия базы данных не найдена.")
    backup_path = Path(latest["path"])
    if not backup_path.is_file():
        raise FileNotFoundError("Файл резервной копии базы данных недоступен.")

    bind = db.get_bind()
    db.close()
    if bind is not None:
        with contextlib.suppress(Exception):
            bind.dispose()

    src = sqlite3.connect(str(backup_path), timeout=30.0)
    dst = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        src.backup(dst)
        with contextlib.suppress(sqlite3.Error):
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        dst.commit()
    finally:
        dst.close()
        src.close()

    if bind is not None:
        with contextlib.suppress(Exception):
            bind.dispose()

    restored_media_files = 0
    media_info = _read_media_backup_info(db_path, backup_path.name)
    if media_info is not None:
        bak_dir = _get_media_backup_dir(db_path)
        bak_root = bak_dir.resolve()
        target_media_dir = (media_dir or edge_api.get_media_dir()).resolve()
        for rel in media_info.get("files") or []:
            if not isinstance(rel, str) or not rel:
                continue
            try:
                src_file = (bak_dir / rel).resolve()
                dst_file = (target_media_dir / rel).resolve()
                if not src_file.is_file() or not src_file.is_relative_to(bak_root):
                    continue
                if not dst_file.is_relative_to(target_media_dir):
                    continue
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src_file), str(dst_file))
                restored_media_files += 1
            except (OSError, ValueError) as exc:
                logger.warning("Не удалось восстановить медиафайл %s: %s", rel, exc)
        _clear_dir(bak_dir)

    return {
        "restored_from": str(backup_path),
        "restored_filename": backup_path.name,
        "restored_media_files": restored_media_files,
    }


def _create_sqlite_backup(db: Session, *, label: str = "cleanup") -> str | None:
    """Создаёт согласованную резервную копию файловой SQLite БД через Connection.backup()."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "sqlite":
        return None
    db_file = bind.url.database
    if not db_file or db_file == ":memory:" or db_file.startswith("file::memory:"):
        return None
    src_path = Path(db_file).resolve()
    if not src_path.is_file():
        return None

    parent = src_path.parent
    backup_dir = (
        parent.parent
        if (parent / ".git").exists() and os.access(parent.parent, os.W_OK)
        else parent
    )
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = backup_dir / f"{src_path.name}.bak-{label}-{ts}"
    suffix = 1
    while backup_path.exists():
        backup_path = backup_dir / f"{src_path.name}.bak-{label}-{ts}-{suffix}"
        suffix += 1

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(src_path), timeout=30.0)
        dst_conn = sqlite3.connect(str(backup_path), timeout=30.0)
        src_conn.backup(dst_conn)
        _prune_old_sqlite_backups(src_path, backup_dir, backup_path)
    except Exception as exc:
        if backup_path.exists():
            with contextlib.suppress(OSError):
                backup_path.unlink()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Не удалось создать резервную копию SQLite перед очисткой: {exc}",
        ) from exc
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    return str(backup_path)


def _resolve_cleanup_candidates(
    db: Session,
    *,
    installation_id: int | None = None,
    filter_night: bool = True,
    schedule_mode: CleanupScheduleMode = "auto",
    day_start: str = DEFAULT_DAY_START,
    day_end: str = DEFAULT_DAY_END,
    filter_dark: bool = False,
    brightness_threshold: float = DEFAULT_DARK_BRIGHTNESS_THRESHOLD,
    include_manual: bool = False,
    capture_ids: list[int] | None = None,
    media_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Подбирает снимки для очистки по ночному расписанию и/или низкой яркости."""
    if not filter_night and not filter_dark:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Включите хотя бы один фильтр: ночное время или низкая яркость",
        )

    try:
        norm_start, norm_end = validate_day_night_window(day_start, day_end)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    target_media_dir = media_dir or edge_api.get_media_dir()
    global_dn = get_global_day_night_settings(db)
    insts = db.query(Installation).all()
    inst_map = {inst.id: inst for inst in insts}
    inst_windows: dict[int, tuple[str, str, str]] = {}
    for inst in insts:
        snap = get_installation_light_snapshot(db, inst, global_day_night=global_dn)
        if schedule_mode == "auto" and snap["global_day_night_enabled"]:
            inst_windows[inst.id] = (
                snap["global_day_start"],
                snap["global_day_end"],
                "global",
            )
        elif schedule_mode == "auto" and snap["day_night_enabled"]:
            inst_windows[inst.id] = (
                snap["day_start"],
                snap["day_end"],
                "unit",
            )
        else:
            inst_windows[inst.id] = (norm_start, norm_end, "fallback")

    query = db.query(Capture)
    if installation_id is not None:
        query = query.filter(Capture.installation_id == installation_id)
    if not include_manual:
        query = query.filter(Capture.is_manual.is_(False))
    if capture_ids is not None:
        if not capture_ids:
            return [], {
                "total_scanned": 0,
                "matched_captures": 0,
                "matched_measurements": 0,
                "matched_media_files": 0,
                "matched_media_bytes": 0,
                "by_reason": {"night": 0, "dark": 0, "night_and_dark": 0},
                "earliest_at": None,
                "latest_at": None,
                "samples": [],
                "fallback_window": f"{norm_start}–{norm_end}",
            }
        query = query.filter(Capture.id.in_(capture_ids))

    captures = query.order_by(Capture.captured_at.asc(), Capture.id.asc()).all()
    matched: list[dict[str, Any]] = []
    reason_counts = {"night": 0, "dark": 0, "night_and_dark": 0}
    total_meas = 0
    total_files = 0
    total_bytes = 0

    for cap in captures:
        dt_utc = _ensure_utc(cap.captured_at)
        local_dt = dt_utc.astimezone() if dt_utc is not None else None
        win_start, win_end, win_src = inst_windows.get(
            cap.installation_id, (norm_start, norm_end, "fallback")
        )

        is_night_match = False
        if filter_night and local_dt is not None:
            is_night_match = not is_day_phase(
                win_start, win_end, now_time=local_dt.time()
            )

        is_dark_match = False
        brightness: float | None = None
        if filter_dark and cap.raw_image_path:
            raw_abs = resolve_media_abs_path(cap.raw_image_path, target_media_dir)
            if raw_abs is not None:
                brightness = _measure_image_mean_brightness(raw_abs)
                if brightness is not None and brightness < float(brightness_threshold):
                    is_dark_match = True

        if not (is_night_match or is_dark_match):
            continue

        if is_night_match and is_dark_match:
            reason = "night_and_dark"
        elif is_night_match:
            reason = "night"
        else:
            reason = "dark"
        reason_counts[reason] += 1

        meas_count = len(cap.plant_measurements or [])
        files_count, files_bytes = _compute_capture_media_info(cap, target_media_dir)
        total_meas += meas_count
        total_files += files_count
        total_bytes += files_bytes

        inst = inst_map.get(cap.installation_id)
        matched.append(
            {
                "capture": cap,
                "capture_id": cap.id,
                "installation_id": cap.installation_id,
                "installation_name": inst.name if inst else f"#{cap.installation_id}",
                "captured_at": format_utc_z(cap.captured_at),
                "captured_at_local": (
                    local_dt.strftime("%d.%m.%Y, %H:%M:%S") if local_dt else "—"
                ),
                "is_manual": bool(cap.is_manual),
                "reason": reason,
                "window": f"{win_start}–{win_end}",
                "window_source": win_src,
                "brightness": brightness,
                "measurements_count": meas_count,
                "media_bytes": files_bytes,
            }
        )

    samples = [
        {k: v for k, v in item.items() if k != "capture"} for item in matched[:8]
    ]
    summary = {
        "total_scanned": len(captures),
        "matched_captures": len(matched),
        "matched_measurements": total_meas,
        "matched_media_files": total_files,
        "matched_media_bytes": total_bytes,
        "by_reason": reason_counts,
        "earliest_at": matched[0]["captured_at"] if matched else None,
        "latest_at": matched[-1]["captured_at"] if matched else None,
        "capture_ids": [item["capture_id"] for item in matched],
        "samples": samples,
        "fallback_window": f"{norm_start}–{norm_end}",
        "schedule_mode": schedule_mode,
        "filter_night": filter_night,
        "filter_dark": filter_dark,
        "brightness_threshold": float(brightness_threshold),
        "include_manual": include_manual,
    }
    return matched, summary


def preview_cleanup_captures(
    db: Session,
    *,
    installation_id: int | None = None,
    filter_night: bool = True,
    schedule_mode: CleanupScheduleMode = "auto",
    day_start: str = DEFAULT_DAY_START,
    day_end: str = DEFAULT_DAY_END,
    filter_dark: bool = False,
    brightness_threshold: float = DEFAULT_DARK_BRIGHTNESS_THRESHOLD,
    include_manual: bool = False,
    media_dir: Path | None = None,
) -> dict[str, Any]:
    """Предпросмотр кадров, подлежащих очистке по расписанию и/или яркости."""
    _, summary = _resolve_cleanup_candidates(
        db,
        installation_id=installation_id,
        filter_night=filter_night,
        schedule_mode=schedule_mode,
        day_start=day_start,
        day_end=day_end,
        filter_dark=filter_dark,
        brightness_threshold=brightness_threshold,
        include_manual=include_manual,
        media_dir=media_dir,
    )
    return summary


def cleanup_captures(
    db: Session,
    *,
    installation_id: int | None = None,
    filter_night: bool = True,
    schedule_mode: CleanupScheduleMode = "auto",
    day_start: str = DEFAULT_DAY_START,
    day_end: str = DEFAULT_DAY_END,
    filter_dark: bool = False,
    brightness_threshold: float = DEFAULT_DARK_BRIGHTNESS_THRESHOLD,
    include_manual: bool = False,
    capture_ids: list[int] | None = None,
    media_dir: Path | None = None,
) -> dict[str, Any]:
    """Удаляет подобранные ночные/тёмные кадры после автоматического бэкапа SQLite."""
    target_media_dir = media_dir or edge_api.get_media_dir()
    matched, summary = _resolve_cleanup_candidates(
        db,
        installation_id=installation_id,
        filter_night=filter_night,
        schedule_mode=schedule_mode,
        day_start=day_start,
        day_end=day_end,
        filter_dark=filter_dark,
        brightness_threshold=brightness_threshold,
        include_manual=include_manual,
        capture_ids=capture_ids,
        media_dir=target_media_dir,
    )
    if not matched:
        status_payload = get_db_status_payload(db, media_dir=target_media_dir)
        return {
            "status": "ok",
            "backup_path": None,
            "deleted": {"captures": 0, "measurements": 0, "media_files": 0},
            "preview": summary,
            **status_payload,
        }

    backup_path = _create_sqlite_backup(db, label="cleanup")
    cap_ids_to_del = [item["capture_id"] for item in matched]
    media_bak_dir = _prepare_media_backup_dir(db, backup_path)
    moved_media_rels: list[str] = []
    removed_files = 0
    try:
        for item in matched:
            removed_files += _remove_capture_files(
                item["capture"],
                target_media_dir,
                backup_media_root=media_bak_dir,
                moved_rel_paths=moved_media_rels,
            )

        deleted_meas = (
            db.query(PlantMeasurement)
            .filter(PlantMeasurement.capture_id.in_(cap_ids_to_del))
            .delete(synchronize_session=False)
        )
        deleted_caps = (
            db.query(Capture)
            .filter(Capture.id.in_(cap_ids_to_del))
            .delete(synchronize_session=False)
        )
        db.commit()
    finally:
        _finalize_media_backup_manifest(
            media_bak_dir, backup_path, target_media_dir, moved_media_rels
        )

    status_payload = get_db_status_payload(db, media_dir=target_media_dir)
    return {
        "status": "ok",
        "backup_path": backup_path,
        "latest_backup": get_latest_sqlite_backup(db),
        "deleted": {
            "captures": deleted_caps,
            "measurements": deleted_meas,
            "media_files": removed_files,
        },
        "preview": summary,
        **status_payload,
    }
