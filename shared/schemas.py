from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from shared.pins import (
    DEFAULT_COLOR_HEX,
    PinMode,
    clamp_brightness,
    normalize_hex_color,
    normalize_pin_mode,
    parse_gpio_pins,
    parse_optional_gpio_pins,
)

SegmentationMode = Literal["auto", "onnx", "hsv"]


class DetectedCamera(BaseModel):
    """Информация об обнаруженной камере."""

    model_config = ConfigDict(extra="ignore")

    hardware_id: str
    auto_name: str


class HeartbeatSoftware(BaseModel):
    """Информация о версиях ПО на Edge-агенте."""

    model_config = ConfigDict(extra="ignore")

    edge_version: str
    python_version: str
    model_name: str
    available_segmentation_modes: list[Literal["onnx", "hsv"]] = Field(
        default_factory=lambda: ["hsv"]
    )
    onnx_available: bool = False
    onnx_unavailable_reason: str | None = None
    cv_weights_customized: bool = False
    cv_correction_count: int = 0


class HeartbeatHardware(BaseModel):
    """Аппаратная телеметрия Raspberry Pi."""

    model_config = ConfigDict(extra="ignore")

    board_model: str
    os_info: str
    uptime_sec: int
    cpu_temp_c: float
    cpu_usage_percent: float
    ram_used_mb: int
    ram_total_mb: int
    disk_free_gb: float
    gpio_mode: str
    mock_cameras: bool = False


class HeartbeatRequest(BaseModel):
    """Тело запроса POST /api/edge/heartbeat."""

    model_config = ConfigDict(extra="ignore")

    software: HeartbeatSoftware
    hardware: HeartbeatHardware
    offline_queue_count: int = 0
    detected_cameras: list[DetectedCamera] = Field(default_factory=list)


# Алиас для краткого обращения
Heartbeat = HeartbeatRequest


def _pre_normalize_pin_mode(value: Any) -> PinMode | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return normalize_pin_mode(value)


def _normalize_installation_channels(inst: Any) -> Any:
    if not inst.light_pins:
        inst.light_pins = parse_optional_gpio_pins(
            inst.light_gpio_pin, field_label="light_gpio_pin"
        )
    if not inst.flash_pins:
        inst.flash_pins = parse_optional_gpio_pins(
            inst.flash_gpio_pin, field_label="flash_gpio_pin"
        )
    inst.light_color = normalize_hex_color(inst.light_color, default=DEFAULT_COLOR_HEX)
    inst.flash_color = normalize_hex_color(inst.flash_color, default=DEFAULT_COLOR_HEX)
    inst.light_pin_mode = normalize_pin_mode(
        inst.light_pin_mode, pins_count=len(inst.light_pins)
    )
    inst.flash_pin_mode = normalize_pin_mode(
        inst.flash_pin_mode, pins_count=len(inst.flash_pins)
    )
    inst.light_brightness = clamp_brightness(inst.light_brightness, default=100)
    inst.flash_brightness = clamp_brightness(inst.flash_brightness, default=100)
    return inst


class HeartbeatActiveInstallation(BaseModel):
    """Конфигурация активной установки в ответе на heartbeat."""

    model_config = ConfigDict(extra="ignore")

    id: int
    light_gpio_pin: int | str | None = None
    flash_gpio_pin: int | str | None = None
    light_pins: list[int] = Field(default_factory=list)
    flash_pins: list[int] = Field(default_factory=list)
    light_color: str = DEFAULT_COLOR_HEX
    flash_color: str = DEFAULT_COLOR_HEX
    light_pin_mode: PinMode | None = None
    flash_pin_mode: PinMode | None = None
    light_brightness: int = Field(default=100, ge=0, le=100)
    flash_brightness: int = Field(default=100, ge=0, le=100)
    camera_hardware_ids: list[str] = Field(default_factory=list)
    capture_delay_sec: float | None = None
    name: str | None = None
    culture_name: str | None = None
    aruco_size_mm: float | None = None
    camera_rgb: dict[str, dict[str, float]] = Field(default_factory=dict)
    camera_segmentation_modes: dict[str, SegmentationMode] = Field(default_factory=dict)
    light_state: bool = True
    flash_state: bool = False
    day_night_enabled: bool = False
    day_start: str | None = None
    day_end: str | None = None
    day_night_phase: Literal["day", "night"] | None = None

    @field_validator("light_pin_mode", "flash_pin_mode", mode="before")
    @classmethod
    def _validate_pin_mode(cls, value: Any) -> PinMode | None:
        return _pre_normalize_pin_mode(value)

    @model_validator(mode="after")
    def _normalize_pins_and_colors(self) -> "HeartbeatActiveInstallation":
        return _normalize_installation_channels(self)


class HeartbeatResponse(BaseModel):
    """Тело ответа 200 OK на POST /api/edge/heartbeat."""

    model_config = ConfigDict(extra="ignore")

    capture_interval_hours: int
    debug_mode: bool
    active_installations: list[HeartbeatActiveInstallation] = Field(
        default_factory=list
    )
    capture_delay_sec: float = 1.5
    mock_capture_interval_sec: int = Field(default=10, ge=1)
    global_light_mode: Literal["on", "default", "off"] = "default"
    global_flash_mode: Literal["on", "default", "off"] = "default"
    cv_weights: dict[str, Any] | None = None


class CommandInstallation(BaseModel):
    """Параметры установки в очереди команд."""

    model_config = ConfigDict(extra="ignore")

    id: int
    light_gpio_pin: int | str | None = None
    flash_gpio_pin: int | str | None = None
    light_pins: list[int] = Field(default_factory=list)
    flash_pins: list[int] = Field(default_factory=list)
    light_color: str = DEFAULT_COLOR_HEX
    flash_color: str = DEFAULT_COLOR_HEX
    light_pin_mode: PinMode | None = None
    flash_pin_mode: PinMode | None = None
    light_brightness: int = Field(default=100, ge=0, le=100)
    flash_brightness: int = Field(default=100, ge=0, le=100)
    camera_hardware_ids: list[str] = Field(default_factory=list)
    capture_delay_sec: float | None = None
    name: str | None = None
    culture_name: str | None = None
    aruco_size_mm: float | None = None
    camera_rgb: dict[str, dict[str, float]] = Field(default_factory=dict)
    camera_segmentation_modes: dict[str, SegmentationMode] = Field(default_factory=dict)
    light_state: bool = True
    flash_state: bool = False

    @field_validator("light_pin_mode", "flash_pin_mode", mode="before")
    @classmethod
    def _validate_pin_mode(cls, value: Any) -> PinMode | None:
        return _pre_normalize_pin_mode(value)

    @model_validator(mode="after")
    def _normalize_pins_and_colors(self) -> "CommandInstallation":
        return _normalize_installation_channels(self)


class CommandItem(BaseModel):
    """Элемент массива ответа POST /api/edge/commands/claim."""

    model_config = ConfigDict(extra="ignore")

    id: int
    command_type: str
    is_global: bool = False
    installation: CommandInstallation | None = None
    installations: list[CommandInstallation] | None = None
    payload: dict[str, Any] | None = None


# Алиас для краткого обращения
Command = CommandItem


class CommandResult(BaseModel):
    """Тело запроса POST /api/edge/commands/{command_id}/result."""

    model_config = ConfigDict(extra="ignore")

    status: Literal["done", "error"]
    result_message: str
    debug_log_line: str | None = None
    scanned_cameras: list[DetectedCamera] | None = None
    data: dict[str, Any] | None = None


class PlantMeasurementMeta(BaseModel):
    """Замер площади и габаритов одного растения на кадре."""

    model_config = ConfigDict(extra="ignore")

    plant_index: int = 0
    area_px: float = Field(..., ge=0)
    width_px: float | None = Field(default=None, ge=0)
    height_px: float | None = Field(default=None, ge=0)
    width_mm: float | None = Field(default=None, ge=0)
    height_mm: float | None = Field(default=None, ge=0)
    area_cm2: float | None = Field(default=None, ge=0)


class CaptureMeta(BaseModel):
    """Метаданные снимка для POST /api/edge/captures (поле metadata)."""

    model_config = ConfigDict(extra="ignore")

    installation_id: int
    camera_hardware_id: str
    captured_at: datetime | str
    is_manual: bool = False
    is_test: bool = False
    aruco_area_px: float | None = Field(default=None, gt=0)
    command_id: int | None = None
    rgb_applied: bool = False
    measurements: list[PlantMeasurementMeta] = Field(default_factory=list)


# Алиас для совместимости
CaptureMetadata = CaptureMeta
