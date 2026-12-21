import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from server.api import edge as edge_api
from server.api.deps import (
    ClientUser,
    format_utc_z,
    get_current_user_optional,
    get_db,
    require_role,
)
from server.core.area import calculate_capture_area_display
from server.core.light_state import (
    build_single_installation_light_payload,
    compute_active_pin_states,
    delete_installation_light_settings,
    get_installation_channel_pins,
    get_installation_light_snapshot,
    load_light_settings_cache,
    set_individual_light_state,
    set_installation_channel_brightness,
    set_installation_channel_color,
    set_installation_channel_pin_mode,
    set_installation_channel_pins,
    set_installation_day_night_settings,
    sync_app_state_pins,
)
from server.core.rgb import resolve_capture_display_rel_path
from server.core.state import app_state
from server.core.system_status import is_rpi_online
from server.db.models import Capture, EdgeCommand, Installation, SystemSetting, User
from shared.light_cycle import normalize_hhmm, validate_day_night_window
from shared.pins import (
    DEFAULT_COLOR_HEX,
    PinMode,
    format_gpio_pins,
    normalize_hex_color,
    normalize_pin_mode,
    parse_gpio_pins,
    validate_brightness,
    validate_light_flash_disjoint,
    parse_optional_gpio_pins,
)
from shared.schedule import compute_next_capture_at

router = APIRouter(prefix="/api/installations", tags=["installations"])


class InstallationCreate(BaseModel):
    """Тело запроса POST /api/installations."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., max_length=100)
    culture_name: str = Field(..., max_length=100)
    light_gpio_pin: int | str | None = None
    flash_gpio_pin: int | str | None = None
    light_color: str | None = None
    flash_color: str | None = None
    light_pin_mode: PinMode | None = None
    flash_pin_mode: PinMode | None = None
    light_brightness: int | None = Field(default=None, ge=0, le=100)
    flash_brightness: int | None = Field(default=None, ge=0, le=100)
    aruco_size_mm: float | None = Field(default=None, gt=0)
    capture_delay_sec: float | None = Field(default=None, ge=0.0, le=30.0)

    @field_validator("name", "culture_name")
    @classmethod
    def validate_non_empty(cls, v: str, info: ValidationInfo) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"Поле {info.field_name} не может быть пустым")
        return v.strip()

    @field_validator("light_gpio_pin", "flash_gpio_pin")
    @classmethod
    def validate_pins(cls, v: Any, info: ValidationInfo) -> int | str | None:
        pins = parse_optional_gpio_pins(v, field_label=info.field_name)
        return format_gpio_pins(pins)

    @field_validator("light_color", "flash_color")
    @classmethod
    def validate_color(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return normalize_hex_color(v)

    @field_validator("light_pin_mode", "flash_pin_mode", mode="before")
    @classmethod
    def validate_pin_mode(cls, v: Any, info: ValidationInfo) -> PinMode | None:
        if v is None:
            return None
        if isinstance(v, str) and not v.strip():
            raise ValueError(f"Поле {info.field_name} не может быть пустым")
        return normalize_pin_mode(v)

    @field_validator("light_brightness", "flash_brightness", mode="before")
    @classmethod
    def validate_opt_brightness(cls, v: Any) -> int | None:
        if v is None:
            return None
        return validate_brightness(v)

    @model_validator(mode="after")
    def validate_disjoint_pins(self) -> "InstallationCreate":
        light_pins = parse_optional_gpio_pins(
            self.light_gpio_pin, field_label="light_gpio_pin"
        )
        flash_pins = parse_optional_gpio_pins(
            self.flash_gpio_pin, field_label="flash_gpio_pin"
        )
        validate_light_flash_disjoint(light_pins, flash_pins)
        return self


class InstallationPatch(BaseModel):
    """Тело запроса PATCH /api/installations/{id}."""

    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, max_length=100)
    culture_name: str | None = Field(default=None, max_length=100)
    light_gpio_pin: int | str | None = None
    flash_gpio_pin: int | str | None = None
    light_color: str | None = None
    flash_color: str | None = None
    light_pin_mode: PinMode | None = None
    flash_pin_mode: PinMode | None = None
    light_brightness: int | None = Field(default=None, ge=0, le=100)
    flash_brightness: int | None = Field(default=None, ge=0, le=100)
    aruco_size_mm: float | None = Field(default=None, gt=0)
    capture_delay_sec: float | None = Field(default=None, ge=0.0, le=30.0)
    day_night_enabled: bool | None = Field(default=None, strict=True)
    day_start: str | None = None
    day_end: str | None = None

    @field_validator("light_pin_mode", "flash_pin_mode", mode="before")
    @classmethod
    def validate_pin_mode_not_null(cls, v: Any, info: ValidationInfo) -> PinMode:
        if v is None:
            raise ValueError(f"Поле {info.field_name} не может быть null")
        if isinstance(v, str) and not v.strip():
            raise ValueError(f"Поле {info.field_name} не может быть пустым")
        return normalize_pin_mode(v)

    @field_validator("light_brightness", "flash_brightness", mode="before")
    @classmethod
    def validate_brightness_not_null(cls, v: Any, info: ValidationInfo) -> int:
        if v is None:
            raise ValueError(f"Поле {info.field_name} не может быть null")
        return validate_brightness(v)

    @field_validator("light_gpio_pin", "flash_gpio_pin")
    @classmethod
    def validate_optional_pins(cls, v: Any, info: ValidationInfo) -> int | str | None:
        pins = parse_optional_gpio_pins(v, field_label=info.field_name)
        return format_gpio_pins(pins)

    @field_validator(
        "name",
        "culture_name",
        "light_color",
        "flash_color",
        "day_night_enabled",
        "day_start",
        "day_end",
    )
    @classmethod
    def validate_not_null(cls, v: Any, info: ValidationInfo) -> Any:
        if v is None:
            raise ValueError(f"Поле {info.field_name} не может быть null")
        if info.field_name in ("name", "culture_name"):
            if not isinstance(v, str) or not v.strip():
                raise ValueError(f"Поле {info.field_name} не может быть пустым")
            return v.strip()
        if info.field_name in ("light_color", "flash_color"):
            return normalize_hex_color(v)
        if info.field_name in ("day_start", "day_end"):
            return normalize_hhmm(v, field_label=info.field_name)
        return v

    @model_validator(mode="after")
    def validate_day_night_pair(self) -> "InstallationPatch":
        if self.day_start is not None and self.day_end is not None:
            validate_day_night_window(self.day_start, self.day_end)
        return self


def _extract_capture_display_info(
    last_cap: Capture | None,
    aruco_size_mm: float | None,
    media_dir: Path,
) -> tuple[str | None, str | None]:
    """Извлекает (last_area_display, last_frame_raw_url) из объекта планового кадра."""
    if not last_cap:
        return None, None

    last_raw_url = (
        f"/{resolve_capture_display_rel_path(last_cap.raw_image_path, media_dir)}"
        if last_cap.raw_image_path
        else None
    )

    area_display = calculate_capture_area_display(
        last_cap.plant_measurements,
        last_cap.aruco_area_px,
        aruco_size_mm,
    )
    return area_display, last_raw_url


def get_installation_last_capture_info(
    inst_id: int, aruco_size_mm: float | None, db: Session
) -> tuple[str | None, str | None]:
    """Вычисляет last_area_display и last_frame_raw_url по последнему плановому кадру."""
    last_cap = (
        db.query(Capture)
        .options(joinedload(Capture.plant_measurements))
        .filter(
            Capture.installation_id == inst_id,
            Capture.is_manual.is_(False),
        )
        .order_by(Capture.captured_at.desc(), Capture.id.desc())
        .first()
    )
    return _extract_capture_display_info(
        last_cap, aruco_size_mm, edge_api.get_media_dir()
    )


def serialize_installation(
    inst: Installation,
    role: str,
    db: Session,
    warnings: list[str] | None = None,
    last_capture_info: tuple[str | None, str | None] | None = None,
    frames_count: int | None = None,
    last_any_captured_at: datetime | None = None,
    settings_cache: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Строит проекцию карточки установки в зависимости от роли клиента."""
    if last_capture_info is not None:
        area_display, last_raw_url = last_capture_info
    else:
        area_display, last_raw_url = get_installation_last_capture_info(
            inst.id, inst.aruco_size_mm, db
        )

    if frames_count is None:
        frames_count = (
            db.query(Capture).filter(Capture.installation_id == inst.id).count()
        )

    next_capture_at = None
    if not inst.is_archived:
        if last_any_captured_at is not None:
            last_time = last_any_captured_at
        elif frames_count == 0:
            last_time = None
        else:
            last_cap = (
                db.query(Capture)
                .filter(Capture.installation_id == inst.id)
                .order_by(Capture.captured_at.desc())
                .first()
            )
            last_time = last_cap.captured_at if last_cap else None

        if settings_cache is not None:
            interval_raw = settings_cache.get("capture_interval_hours")
        else:
            setting = (
                db.query(SystemSetting)
                .filter(SystemSetting.key == "capture_interval_hours")
                .first()
            )
            interval_raw = setting.value if setting else None
        interval_h = int(interval_raw) if interval_raw else 1

        # Отдельный срез настроек света/вспышки: settings_cache может содержать только capture_interval_hours
        light_snap = get_installation_light_snapshot(db, inst)
        eff_dn_enabled = bool(
            light_snap["global_day_night_enabled"] or light_snap["day_night_enabled"]
        )
        eff_day_start = (
            light_snap["global_day_start"]
            if light_snap["global_day_night_enabled"]
            else light_snap["day_start"]
        )
        eff_day_end = (
            light_snap["global_day_end"]
            if light_snap["global_day_night_enabled"]
            else light_snap["day_end"]
        )
        has_flash = bool(light_snap["flash_pins"])
        next_dt = compute_next_capture_at(
            last_time,
            interval_h,
            day_start=eff_day_start if eff_dn_enabled else None,
            day_end=eff_day_end if eff_dn_enabled else None,
            skip_night=eff_dn_enabled and not has_flash,
        )
        next_capture_at = format_utc_z(next_dt)

    data: dict[str, Any] = {
        "id": inst.id,
        "name": inst.name,
        "culture_name": inst.culture_name,
        "is_archived": inst.is_archived,
        "last_area_display": area_display,
        "last_frame_raw_url": last_raw_url,
        "last_frame_url": last_raw_url,
        "frames_count": frames_count,
        "next_capture_at": next_capture_at,
        "warnings": warnings if warnings is not None else [],
    }

    if role == "guest":
        return data

    cameras_list = []
    for c in inst.cameras:
        cam_info: dict[str, Any] = {
            "id": c.id,
            "auto_name": c.auto_name,
            "is_online": c.is_online,
        }
        if role == "developer":
            cam_info["hardware_id"] = c.hardware_id
        cameras_list.append(cam_info)

    data.update(
        {
            "aruco_size_mm": inst.aruco_size_mm,
            "created_at": format_utc_z(inst.created_at),
            "cameras": cameras_list,
            "capture_delay_sec": inst.capture_delay_sec,
        }
    )

    if role == "developer":
        light_snap = get_installation_light_snapshot(
            db, inst, settings_cache=settings_cache
        )
        data.update(
            {
                "light_gpio_pin": format_gpio_pins(light_snap["light_pins"]),
                "flash_gpio_pin": format_gpio_pins(light_snap["flash_pins"]),
                **light_snap,
            }
        )
    elif role == "biologist":
        light_snap = get_installation_light_snapshot(
            db, inst, settings_cache=settings_cache
        )
        data.update(
            {
                "light_pin_mode": light_snap["light_pin_mode"],
                "flash_pin_mode": light_snap["flash_pin_mode"],
                "light_brightness": light_snap["light_brightness"],
                "flash_brightness": light_snap["flash_brightness"],
                "light_is_rgb": light_snap["light_is_rgb"],
                "flash_is_rgb": light_snap["flash_is_rgb"],
                "light_color": light_snap["light_color"],
                "flash_color": light_snap["flash_color"],
                "light_state": light_snap["light_state"],
                "flash_state": light_snap["flash_state"],
            }
        )

    return data


def check_pin_conflicts_and_warnings(
    light_pins_raw: int | str | list[int] | None,
    flash_pins_raw: int | str | list[int] | None,
    db: Session,
    exclude_id: int | None = None,
) -> list[str]:
    """Проверяет пины внутри одной установки (строго 422 при пересечении) и собирает предупреждения о занятых пинах."""
    light_pins = parse_optional_gpio_pins(light_pins_raw, field_label="light_gpio_pin")
    flash_pins = parse_optional_gpio_pins(flash_pins_raw, field_label="flash_gpio_pin")
    try:
        validate_light_flash_disjoint(light_pins, flash_pins)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    warnings: list[str] = []

    query = db.query(Installation).filter(Installation.is_archived.is_(False))
    if exclude_id is not None:
        query = query.filter(Installation.id != exclude_id)
    active_installations = query.all()

    inst_pins_map: list[tuple[str, set[int]]] = []
    pins_cache = load_light_settings_cache(
        db, [inst.id for inst in active_installations], include_global=False
    )
    for inst in active_installations:
        used = set(
            get_installation_channel_pins(
                db, inst, is_flash=False, settings_cache=pins_cache
            )
        ) | set(
            get_installation_channel_pins(
                db, inst, is_flash=True, settings_cache=pins_cache
            )
        )
        inst_pins_map.append((inst.name, used))

    seen_pins: set[int] = set()
    for pin in light_pins + flash_pins:
        if pin in seen_pins:
            continue
        seen_pins.add(pin)
        used_by = [name for name, used in inst_pins_map if pin in used]
        if used_by:
            names_str = ", ".join(f"«{name}»" for name in used_by)
            warnings.append(f"⚠️ Пин {pin} уже занят ({names_str}). Реле будут общими.")

    return warnings


def validate_name_uniqueness(
    name: str, db: Session, exclude_id: int | None = None
) -> None:
    """Проверяет уникальность названия установки."""
    query = db.query(Installation).filter(Installation.name == name)
    if exclude_id is not None:
        query = query.filter(Installation.id != exclude_id)
    if query.first():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Имя установки '{name}' уже занято",
        )


@router.get("", response_model=list[dict[str, Any]])
def list_installations(
    client_user: Annotated[ClientUser, Depends(get_current_user_optional)],
    db: Annotated[Session, Depends(get_db)],
    include_archived: bool = Query(default=False),
) -> list[dict[str, Any]]:
    """4.2. GET /api/installations.

    Список установок с проекцией по роли пользователя.
    Для роли Гость всегда возвращаются только активные установки.
    """
    if client_user.is_guest:
        include_archived = False

    query = db.query(Installation)
    if not include_archived:
        query = query.filter(Installation.is_archived.is_(False))
    if client_user.role != "guest":
        query = query.options(joinedload(Installation.cameras))

    installations = query.order_by(Installation.id.asc()).all()
    if not installations:
        return []

    inst_ids = [inst.id for inst in installations]

    # Агрегатная статистика по кадрам (количество и дата последнего кадра) одним запросом
    stats_rows = (
        db.query(
            Capture.installation_id,
            func.count(Capture.id),
            func.max(Capture.captured_at),
        )
        .filter(Capture.installation_id.in_(inst_ids))
        .group_by(Capture.installation_id)
        .all()
    )
    counts_by_inst: dict[int, int] = {row[0]: int(row[1]) for row in stats_rows}
    last_any_by_inst: dict[int, datetime] = {
        row[0]: row[2] for row in stats_rows if row[2] is not None
    }

    # Последний плановый кадр на установку с замерами одним запросом
    ranked_subq = (
        db.query(
            Capture.id.label("cap_id"),
            func.row_number()
            .over(
                partition_by=Capture.installation_id,
                order_by=(Capture.captured_at.desc(), Capture.id.desc()),
            )
            .label("rn"),
        )
        .filter(
            Capture.installation_id.in_(inst_ids),
            Capture.is_manual.is_(False),
        )
        .subquery()
    )
    last_planned_caps = (
        db.query(Capture)
        .options(joinedload(Capture.plant_measurements))
        .join(ranked_subq, Capture.id == ranked_subq.c.cap_id)
        .filter(ranked_subq.c.rn == 1)
        .all()
    )
    planned_cap_by_inst: dict[int, Capture] = {
        cap.installation_id: cap for cap in last_planned_caps
    }

    # Единая выборка SystemSetting для интервала съёмки и настроек света на время запроса
    if client_user.role in ("developer", "biologist"):
        settings_cache = load_light_settings_cache(
            db,
            inst_ids,
            include_global=True,
            extra_keys=["capture_interval_hours"],
        )
    else:
        interval_row = (
            db.query(SystemSetting)
            .filter(SystemSetting.key == "capture_interval_hours")
            .first()
        )
        settings_cache = (
            {"capture_interval_hours": interval_row.value}
            if interval_row and interval_row.value is not None
            else {}
        )

    media_dir = edge_api.get_media_dir()
    return [
        serialize_installation(
            inst,
            client_user.role,
            db,
            last_capture_info=_extract_capture_display_info(
                planned_cap_by_inst.get(inst.id), inst.aruco_size_mm, media_dir
            ),
            frames_count=counts_by_inst.get(inst.id, 0),
            last_any_captured_at=last_any_by_inst.get(inst.id),
            settings_cache=settings_cache,
        )
        for inst in installations
    ]


@router.get("/{installation_id}", response_model=dict[str, Any])
def get_installation(
    installation_id: int,
    client_user: Annotated[ClientUser, Depends(get_current_user_optional)],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """4.2. GET /api/installations/{id}.

    Карточка установки с проекцией по роли пользователя.
    """
    inst = db.query(Installation).filter(Installation.id == installation_id).first()
    if not inst:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Установка не найдена",
        )

    return serialize_installation(inst, client_user.role, db)


@router.post(
    "",
    response_model=dict[str, Any],
    status_code=status.HTTP_201_CREATED,
)
def create_installation(
    body: InstallationCreate,
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """4.2. POST /api/installations (Developer).

    Создание новой установки с валидацией имени и пинов.
    """
    validate_name_uniqueness(body.name, db)
    light_pins = parse_optional_gpio_pins(
        body.light_gpio_pin, field_label="light_gpio_pin"
    )
    flash_pins = parse_optional_gpio_pins(
        body.flash_gpio_pin, field_label="flash_gpio_pin"
    )
    warnings = check_pin_conflicts_and_warnings(light_pins, flash_pins, db)

    inst = Installation(
        name=body.name,
        culture_name=body.culture_name,
        light_gpio_pin=light_pins[0] if light_pins else None,
        flash_gpio_pin=flash_pins[0] if flash_pins else None,
        aruco_size_mm=body.aruco_size_mm,
        capture_delay_sec=body.capture_delay_sec,
        is_archived=False,
    )
    db.add(inst)
    db.commit()
    db.refresh(inst)

    # По умолчанию индивидуальный свет включен, вспышка выключена; физика учитывает global_*_mode
    set_individual_light_state(db, inst.id, True, is_flash=False)
    set_individual_light_state(db, inst.id, False, is_flash=True)
    set_installation_channel_pins(db, inst.id, light_pins, is_flash=False)
    set_installation_channel_pins(db, inst.id, flash_pins, is_flash=True)
    set_installation_channel_color(
        db, inst.id, body.light_color or DEFAULT_COLOR_HEX, is_flash=False
    )
    set_installation_channel_color(
        db, inst.id, body.flash_color or DEFAULT_COLOR_HEX, is_flash=True
    )
    set_installation_channel_pin_mode(
        db,
        inst.id,
        body.light_pin_mode,
        is_flash=False,
        pins_count=len(light_pins),
    )
    set_installation_channel_pin_mode(
        db,
        inst.id,
        body.flash_pin_mode,
        is_flash=True,
        pins_count=len(flash_pins),
    )
    set_installation_channel_brightness(
        db,
        inst.id,
        body.light_brightness if body.light_brightness is not None else 100,
        is_flash=False,
    )
    set_installation_channel_brightness(
        db,
        inst.id,
        body.flash_brightness if body.flash_brightness is not None else 100,
        is_flash=True,
    )
    db.commit()

    light_snap = get_installation_light_snapshot(db, inst)
    for p in light_pins:
        app_state.set_pin_state(p, light_snap["light_state"])
    for p in flash_pins:
        app_state.set_pin_state(p, light_snap["flash_state"])

    return serialize_installation(inst, current_user.role, db, warnings=warnings)


@router.patch("/{installation_id}", response_model=dict[str, Any])
def patch_installation(
    installation_id: int,
    body: InstallationPatch,
    current_user: Annotated[User, Depends(require_role("biologist", "developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """4.2. PATCH /api/installations/{id}.

    Редактирование параметров установки с проверкой прав роли.
    """
    inst = db.query(Installation).filter(Installation.id == installation_id).first()
    if not inst:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Установка не найдена",
        )

    # Проверка прав: Biologist может менять name, culture_name и capture_delay_sec
    update_data = body.model_dump(exclude_unset=True)
    if current_user.role == "biologist":
        disallowed_fields = set(update_data.keys()) - {
            "name",
            "culture_name",
            "capture_delay_sec",
        }
        if disallowed_fields:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Недостаточно прав для изменения параметров оборудования",
            )

    # Валидация имени при изменении
    if "name" in update_data and update_data["name"] != inst.name:
        validate_name_uniqueness(update_data["name"], db, exclude_id=inst.id)
        inst.name = update_data["name"]

    if "culture_name" in update_data:
        inst.culture_name = update_data["culture_name"]

    warnings: list[str] = []
    target_light_pins: list[int] | None = None
    target_flash_pins: list[int] | None = None
    # Валидация пинов (только Developer)
    if "light_gpio_pin" in update_data or "flash_gpio_pin" in update_data:
        if inst.is_archived:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Установка в архиве",
            )
        cur_light_pins = get_installation_channel_pins(db, inst, is_flash=False)
        cur_flash_pins = get_installation_channel_pins(db, inst, is_flash=True)
        new_light_pins = (
            parse_optional_gpio_pins(
                update_data["light_gpio_pin"], field_label="light_gpio_pin"
            )
            if "light_gpio_pin" in update_data
            else cur_light_pins
        )
        new_flash_pins = (
            parse_optional_gpio_pins(
                update_data["flash_gpio_pin"], field_label="flash_gpio_pin"
            )
            if "flash_gpio_pin" in update_data
            else cur_flash_pins
        )
        warnings = check_pin_conflicts_and_warnings(
            new_light_pins, new_flash_pins, db, exclude_id=inst.id
        )
        inst.light_gpio_pin = new_light_pins[0] if new_light_pins else None
        inst.flash_gpio_pin = new_flash_pins[0] if new_flash_pins else None
        set_installation_channel_pins(db, inst.id, new_light_pins, is_flash=False)
        set_installation_channel_pins(db, inst.id, new_flash_pins, is_flash=True)
        target_light_pins = new_light_pins
        target_flash_pins = new_flash_pins

        # При смене числа пинов (1 <-> 3) без явного pin_mode ставим дефолт для нового типа
        if (
            "light_gpio_pin" in update_data
            and len(new_light_pins) != len(cur_light_pins)
            and "light_pin_mode" not in update_data
        ):
            set_installation_channel_pin_mode(
                db, inst.id, None, is_flash=False, pins_count=len(new_light_pins)
            )
        if (
            "flash_gpio_pin" in update_data
            and len(new_flash_pins) != len(cur_flash_pins)
            and "flash_pin_mode" not in update_data
        ):
            set_installation_channel_pin_mode(
                db, inst.id, None, is_flash=True, pins_count=len(new_flash_pins)
            )

        light_snap = get_installation_light_snapshot(db, inst)
        for p in new_light_pins:
            app_state.set_pin_state(p, light_snap["light_state"])
        for p in new_flash_pins:
            app_state.set_pin_state(p, light_snap["flash_state"])

    if "light_pin_mode" in update_data:
        pins_for_mode = (
            target_light_pins
            if target_light_pins is not None
            else get_installation_channel_pins(db, inst, is_flash=False)
        )
        set_installation_channel_pin_mode(
            db,
            inst.id,
            update_data["light_pin_mode"],
            is_flash=False,
            pins_count=len(pins_for_mode),
        )
    if "flash_pin_mode" in update_data:
        pins_for_mode = (
            target_flash_pins
            if target_flash_pins is not None
            else get_installation_channel_pins(db, inst, is_flash=True)
        )
        set_installation_channel_pin_mode(
            db,
            inst.id,
            update_data["flash_pin_mode"],
            is_flash=True,
            pins_count=len(pins_for_mode),
        )

    if "light_brightness" in update_data:
        set_installation_channel_brightness(
            db, inst.id, update_data["light_brightness"], is_flash=False
        )
    if "flash_brightness" in update_data:
        set_installation_channel_brightness(
            db, inst.id, update_data["flash_brightness"], is_flash=True
        )

    if "light_color" in update_data:
        set_installation_channel_color(
            db, inst.id, update_data["light_color"], is_flash=False
        )
    if "flash_color" in update_data:
        set_installation_channel_color(
            db, inst.id, update_data["flash_color"], is_flash=True
        )

    if "aruco_size_mm" in update_data:
        inst.aruco_size_mm = update_data["aruco_size_mm"]

    if "capture_delay_sec" in update_data:
        inst.capture_delay_sec = update_data["capture_delay_sec"]

    day_night_keys = {"day_night_enabled", "day_start", "day_end"}
    if day_night_keys & set(update_data.keys()):
        active_insts = (
            db.query(Installation)
            .filter(Installation.is_archived.is_(False))
            .order_by(Installation.id.asc())
            .all()
        )
        before_pins = compute_active_pin_states(db, active_insts)
        try:
            set_installation_day_night_settings(
                db,
                inst.id,
                enabled=update_data.get("day_night_enabled"),
                day_start=update_data.get("day_start"),
                day_end=update_data.get("day_end"),
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        db.commit()
        if not inst.is_archived:
            after_pins = compute_active_pin_states(db, active_insts)
            sync_app_state_pins(after_pins)
            snap = get_installation_light_snapshot(db, inst)
            changed = any(
                before_pins.get(p) != snap["light_state"] for p in snap["light_pins"]
            )
            if changed and is_rpi_online(db)[0]:
                cmd_payload = build_single_installation_light_payload(snap)
                db.add(
                    EdgeCommand(
                        command_type="LIGHT_MAIN",
                        installation_id=inst.id,
                        is_global=False,
                        payload=json.dumps(cmd_payload),
                        status="pending",
                    )
                )

    db.commit()
    db.refresh(inst)

    return serialize_installation(inst, current_user.role, db, warnings=warnings)


@router.post("/{installation_id}/archive", response_model=dict[str, Any])
def archive_installation(
    installation_id: int,
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """4.2. POST /api/installations/{id}/archive (Developer).

    Архивация установки и освобождение привязанных камер.
    """
    inst = db.query(Installation).filter(Installation.id == installation_id).first()
    if not inst:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Установка не найдена",
        )

    inst.is_archived = True
    for cam in inst.cameras:
        cam.installation_id = None

    db.commit()
    db.refresh(inst)

    return serialize_installation(inst, current_user.role, db)


@router.post("/{installation_id}/unarchive", response_model=dict[str, Any])
def unarchive_installation(
    installation_id: int,
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, Any]:
    """POST /api/installations/{id}/unarchive (Developer).

    Восстановление установки из архива:
    - перевод в is_archived = False;
    - свет по умолчанию ВКЛ (True), вспышка ВЫКЛ (False);
    - проверка пересечения пинов с другими активными установками и возврат warnings.
    """
    inst = db.query(Installation).filter(Installation.id == installation_id).first()
    if not inst:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Установка не найдена",
        )

    inst.is_archived = False
    set_individual_light_state(db, inst.id, True, is_flash=False)
    set_individual_light_state(db, inst.id, False, is_flash=True)
    db.commit()
    db.refresh(inst)

    light_snap = get_installation_light_snapshot(db, inst)
    for p in light_snap["light_pins"]:
        app_state.set_pin_state(p, light_snap["light_state"])
    for p in light_snap["flash_pins"]:
        app_state.set_pin_state(p, light_snap["flash_state"])

    warnings = check_pin_conflicts_and_warnings(
        light_snap["light_pins"], light_snap["flash_pins"], db, exclude_id=inst.id
    )

    return serialize_installation(inst, current_user.role, db, warnings=warnings)


@router.delete("/{installation_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_installation(
    installation_id: int,
    current_user: Annotated[User, Depends(require_role("developer"))],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    """4.2. DELETE /api/installations/{id} (Developer).

    Удаление установки без снимков (при наличии снимков -> 409, если не в архиве;
    если в архиве -> отвязка камер, каскадное удаление кадров и файлов).
    """
    inst = db.query(Installation).filter(Installation.id == installation_id).first()
    if not inst:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Установка не найдена",
        )

    captures_count = (
        db.query(Capture).filter(Capture.installation_id == installation_id).count()
    )
    if captures_count > 0:
        if not inst.is_archived:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="У установки есть снимки, используйте архивацию",
            )
        # Для архивной установки: отвязываем камеры, удаляем кадры из БД и файлы с диска
        for cam in inst.cameras:
            cam.installation_id = None

        db.query(Capture).filter(Capture.installation_id == installation_id).delete(
            synchronize_session="fetch"
        )

        media_inst_dir = edge_api.get_media_dir() / str(installation_id)
        if media_inst_dir.exists() and media_inst_dir.is_dir():
            shutil.rmtree(media_inst_dir, ignore_errors=True)
    else:
        for cam in inst.cameras:
            cam.installation_id = None

    delete_installation_light_settings(db, inst.id)
    db.delete(inst)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
