import contextlib
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

import shared.pins as _shared_pins
from shared.logger import get_logger
from shared.pins import (
    DEFAULT_COLOR_HEX,
    hex_to_rgb01,
    normalize_hex_color,
    parse_gpio_pins,
    parse_optional_gpio_pins,
    rainbow_hex_steps,
)
from shared.schemas import DetectedCamera, HeartbeatHardware

STANDARD_CAPTURE_HEIGHT = 720


def normalize_frame_to_standard_height(
    frame,
    target_height: int = STANDARD_CAPTURE_HEIGHT,
):
    """Приводит BGR-кадр к стандартной высоте target_height с сохранением пропорций.

    - Выше стандарта (1080p, 1296p, 4K) -> уменьшает через INTER_AREA.
    - Ниже стандарта (240p, 480p) -> увеличивает через INTER_CUBIC.
    - Равно стандарту -> возвращает без изменений.
    """
    if frame is None or not hasattr(frame, "shape"):
        return frame
    fh, fw = frame.shape[:2]
    target_h = max(1, int(target_height))
    if fh <= 0 or fw <= 0 or fh == target_h:
        return frame
    import cv2  # type: ignore

    scale = float(target_h) / float(fh)
    new_w = max(1, round(fw * scale))
    interp = cv2.INTER_AREA if fh > target_h else cv2.INTER_CUBIC
    return cv2.resize(frame, (new_w, target_h), interpolation=interp)


def normalize_jpeg_to_standard_height(
    jpeg_bytes: bytes,
    target_height: int = STANDARD_CAPTURE_HEIGHT,
    jpeg_quality: int = 85,
) -> bytes:
    """Приводит JPEG-байты к стандартной высоте target_height с сохранением пропорций.

    Если кадр уже в целевой высоте или не декодируется как изображение, возвращает исходные байты.
    """
    if not jpeg_bytes:
        return jpeg_bytes
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except ImportError:
        return jpeg_bytes

    arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None:
        return jpeg_bytes
    if frame.shape[0] == max(1, int(target_height)):
        return jpeg_bytes
    resized = normalize_frame_to_standard_height(frame, target_height=target_height)
    ok, enc = cv2.imencode(
        ".jpg", resized, [int(cv2.IMWRITE_JPEG_QUALITY), int(jpeg_quality)]
    )
    if not ok:
        return jpeg_bytes
    return enc.tobytes()


logger = get_logger("edge_agent.hardware")


def _fallback_relay_rgb_cycle_steps() -> list[tuple[bool, bool, bool]]:
    """Дискретный 6-шаговый цикл смешения RGB-каналов + выкл для режима relay."""
    return [
        (True, False, False),
        (True, True, False),
        (False, True, False),
        (False, True, True),
        (False, False, True),
        (True, False, True),
        (False, False, False),
    ]


_relay_rgb_cycle_steps = getattr(
    _shared_pins, "relay_rgb_cycle_steps", _fallback_relay_rgb_cycle_steps
)


def _coerce_rgb_bool_step(step: Any) -> tuple[bool, bool, bool]:
    """Нормализует шаг цикла RGB-реле (кортеж из 3 bool или HEX-строку) к (bool, bool, bool)."""
    if isinstance(step, (tuple, list)) and len(step) == 3:
        return (bool(step[0]), bool(step[1]), bool(step[2]))
    if isinstance(step, str):
        r, g, b = hex_to_rgb01(step)
        return (r > 0.0, g > 0.0, b > 0.0)
    raise ValueError(f"Некорректный шаг дискретного RGB-цикла: {step!r}")


def _normalize_pin_mode(pin_mode: Any, pin_count: int) -> str:
    """Нормализует режим канала ('relay' или 'pwm') с дефолтом по количеству пинов."""
    default_mode = "pwm" if pin_count == 3 else "relay"
    if pin_mode is None:
        return default_mode
    raw = str(pin_mode).strip().lower()
    if raw in ("relay", "pwm"):
        return raw
    return default_mode


def _normalize_brightness(brightness: Any, default: int = 100) -> int:
    """Нормализует яркость канала в диапазон 0..100."""
    fallback = max(0, min(100, int(default)))
    if brightness is None:
        return fallback
    try:
        val = round(float(brightness))
    except (TypeError, ValueError):
        return fallback
    return max(0, min(100, val))


BOOT_TIME = time.time()

# Минимальный валидный JPEG (1x1 пиксель) для тестов и mock-режима без cv2/PIL
MOCK_JPEG_FRAME = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00"
    b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t"
    b"\x08\n\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a"
    b"\x1f\x1e\x1d\x1a\x1c\x1c $.' \",#\x1c\x1c(7),01444\x1f'9=82<.342"
    b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
    b"\xff\xc4\x00\x1f\x00\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b"
    b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xbf\x80\xff\xd9"
)


@dataclass
class CameraProfile:
    """Аппаратный профиль возможностей видеокамеры."""

    hardware_id: str
    max_width: int = 1920
    max_height: int = 1080
    pixel_format: str = "MJPG"
    has_autofocus: bool = False
    formats_summary: list[dict[str, Any]] = field(default_factory=list)

    def summary_text(self) -> str:
        af_text = "поддерживается" if self.has_autofocus else "нет"
        return f"{self.max_width}x{self.max_height} ({self.pixel_format}), автофокус: {af_text}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "hardware_id": self.hardware_id,
            "max_width": self.max_width,
            "max_height": self.max_height,
            "pixel_format": self.pixel_format,
            "has_autofocus": self.has_autofocus,
            "summary": self.summary_text(),
            "formats_summary": self.formats_summary,
        }


def probe_camera_capabilities(
    dev_path: str,
    hardware_id: str = "",
) -> CameraProfile:
    """Опрашивает возможности камеры через v4l2-ctl (--list-formats-ext, --all).

    Безопасный фолбэк на дефолты (1920x1080, MJPG) при любых ошибках.
    """
    max_width = 1920
    max_height = 1080
    pixel_format = "MJPG"
    has_autofocus = False
    formats_summary: list[dict[str, Any]] = []

    # 1. Опрос форматов и максимального разрешения
    try:
        res = subprocess.run(
            ["v4l2-ctl", "-d", dev_path, "--list-formats-ext"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            current_fmt = None
            fmt_sizes: dict[str, list[tuple[int, int]]] = {}
            for line in res.stdout.splitlines():
                fmt_match = re.search(r"\[\d+\]:\s*'([A-Z0-9]{4})'", line)
                if fmt_match:
                    current_fmt = fmt_match.group(1)
                    if current_fmt not in fmt_sizes:
                        fmt_sizes[current_fmt] = []
                    continue
                size_match = re.search(r"Size:\s+Discrete\s+(\d+)x(\d+)", line)
                if size_match and current_fmt:
                    w = int(size_match.group(1))
                    h = int(size_match.group(2))
                    fmt_sizes[current_fmt].append((w, h))

            if fmt_sizes:
                for fmt, sizes in fmt_sizes.items():
                    formats_summary.append(
                        {
                            "format": fmt,
                            "resolutions": [f"{w}x{h}" for w, h in sizes],
                        }
                    )

                # Выбираем лучший кодек: приоритет MJPG, затем YUYV, затем любой
                chosen_fmt = None
                if fmt_sizes.get("MJPG"):
                    chosen_fmt = "MJPG"
                elif fmt_sizes.get("YUYV"):
                    chosen_fmt = "YUYV"
                elif fmt_sizes:
                    chosen_fmt = next(iter(fmt_sizes.keys()))

                if chosen_fmt and fmt_sizes[chosen_fmt]:
                    pixel_format = chosen_fmt
                    best_w, best_h = max(
                        fmt_sizes[chosen_fmt], key=lambda wh: wh[0] * wh[1]
                    )
                    max_width = best_w
                    max_height = best_h
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            f"Не удалось выполнить v4l2-ctl --list-formats-ext для {dev_path}: {exc}"
        )

    # 2. Опрос автофокуса через v4l2-ctl --all
    try:
        res_ctrls = subprocess.run(
            ["v4l2-ctl", "-d", dev_path, "--all"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res_ctrls.returncode == 0 and res_ctrls.stdout:
            out_lower = res_ctrls.stdout.lower()
            if (
                "focus_auto" in out_lower
                or "focus_absolute" in out_lower
                or "focus" in out_lower
            ):
                has_autofocus = True
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"Не удалось выполнить v4l2-ctl --all для {dev_path}: {exc}")

    return CameraProfile(
        hardware_id=hardware_id,
        max_width=max_width,
        max_height=max_height,
        pixel_format=pixel_format,
        has_autofocus=has_autofocus,
        formats_summary=formats_summary,
    )


def clean_camera_name(raw_name: str, fallback_hw_id: str = "") -> str:
    """Очищает имя камеры от технических префиксов/суффиксов и дублей через двоеточие."""
    name = (raw_name or "").strip()
    if name:
        # Часто UVC отдает "HD Webcam C270: HD Webcam C270" — оставляем одну часть
        if ":" in name:
            parts = [p.strip() for p in name.split(":") if p.strip()]
            if len(parts) >= 2 and parts[0].lower() == parts[1].lower():
                name = parts[0]
            elif len(parts) >= 2 and parts[1].lower().startswith(parts[0].lower()):
                name = parts[1]
        # Убираем возможные остатки usb-...-video-index0
        name = re.sub(r"^usb-", "", name)
        name = re.sub(r"-video-index\d+$", "", name)
        name = name.strip()

    if name:
        return name

    fb = (fallback_hw_id or "").strip()
    fb = re.sub(r"^usb-", "", fb)
    fb = re.sub(r"-video-index\d+$", "", fb)
    return fb.replace("_", " ").strip() or fallback_hw_id


_SYSTEM_V4L2_MARKERS = (
    "platform-",
    "rpi-hevc",
    "pispbe",
    "pisp_be",
    "rp1-cfe",
    "bcm2835",
    "v4l2loopback",
    "metadata",
    "-codec",
    "-csi",
    "csi2",
    "unicam",
)

_SYSTEM_V4L2_ISP_RE = re.compile(r"(?<![a-z])isp(?![a-z])")


def is_system_v4l2_name(name_or_id: str) -> bool:
    """Проверяет, относится ли имя или ID V4L2-устройства к системным (ISP, кодек, CSI, metadata)."""
    lower = (name_or_id or "").strip().lower()
    if not lower:
        return False
    if any(marker in lower for marker in _SYSTEM_V4L2_MARKERS):
        return True
    return bool(_SYSTEM_V4L2_ISP_RE.search(lower))


def _extract_v4l2_caps_text(info_stdout: str) -> str:
    """Извлекает блок Device Caps (приоритетно) или Capabilities из вывода v4l2-ctl --info."""
    lines = info_stdout.splitlines()
    for header in ("Device Caps", "Capabilities"):
        collected: list[str] = []
        in_section = False
        for line in lines:
            stripped = line.strip()
            if not in_section:
                if re.match(rf"^\s*{header}\s*:", line):
                    in_section = True
                    collected.append(line)
                continue
            if re.match(r"^\s*[A-Za-z][A-Za-z0-9 _-]*\s*:", line):
                break
            if stripped:
                collected.append(stripped)
        if collected:
            return "\n".join(collected)
    return info_stdout


def _parse_v4l2_info_is_capture(info_stdout: str) -> bool:
    """Определяет по выводу v4l2-ctl --info, является ли узел реальным Video Capture устройством."""
    for field_name in ("Driver name", "Card type", "Bus info"):
        match = re.search(rf"^\s*{field_name}\s*:\s*(.+)$", info_stdout, re.MULTILINE)
        if match:
            val = match.group(1).strip()
            if field_name == "Bus info" and val.lower().startswith("platform:"):
                return False
            if is_system_v4l2_name(val):
                return False

    caps_lower = _extract_v4l2_caps_text(info_stdout).lower()
    if "memory-to-memory" in caps_lower:
        return False
    if "video output" in caps_lower:
        return False
    return "video capture" in caps_lower


def resolve_camera_name(
    cam_by_id_file: Path,
    sys_dir: Path,
    use_v4l2: bool = True,
) -> str:
    """Определяет человекочитаемое имя камеры из sysfs или v4l2-ctl."""
    hw_id = cam_by_id_file.name
    real_dev = os.path.realpath(str(cam_by_id_file))
    video_node = Path(real_dev).name

    # 1. Пробуем /sys/class/video4linux/videoX/name
    if video_node.startswith("video"):
        sys_name_file = sys_dir / "class" / "video4linux" / video_node / "name"
        if sys_name_file.exists():
            with contextlib.suppress(OSError):
                raw_sys_name = sys_name_file.read_text(
                    encoding="utf-8", errors="ignore"
                ).strip()
                if raw_sys_name:
                    return clean_camera_name(raw_sys_name, fallback_hw_id=hw_id)

    # 2. Пробуем v4l2-ctl -d <real_dev> --info (в режиме rpi)
    if use_v4l2:
        with contextlib.suppress(Exception):
            res = subprocess.run(
                ["v4l2-ctl", "-d", real_dev, "--info"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0 and res.stdout:
                m = re.search(r"Card type\s*:\s*(.+)", res.stdout)
                if m:
                    return clean_camera_name(m.group(1), fallback_hw_id=hw_id)

    return clean_camera_name("", fallback_hw_id=hw_id)


def apply_power_line_frequency_50hz(dev_path: str) -> bool:
    """Устанавливает подавление мерцания частоты сети 50 Гц (power_line_frequency=1).

    Безопасно игнорирует ошибки, если контрол не поддерживается устройством или драйвером.
    """
    try:
        res = subprocess.run(
            ["v4l2-ctl", "-d", dev_path, "-c", "power_line_frequency=1"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if res.returncode == 0:
            logger.debug(f"[CAM] Установлена частота сети 50 Гц для {dev_path}")
            return True
        logger.debug(
            f"[CAM] v4l2-ctl power_line_frequency=1 для {dev_path} код {res.returncode}: {res.stderr.strip()}"
        )
        return False
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            f"[CAM] Не удалось установить power_line_frequency=1 для {dev_path}: {exc}"
        )
        return False


class GpioBackend(ABC):
    """Абстрактный бэкенд управления GPIO-пинами и ШИМ."""

    @abstractmethod
    def set_pin(self, pin: int, state: bool) -> None:
        """Устанавливает дискретное состояние GPIO-пина."""

    @abstractmethod
    def set_pwm(self, pin: int, duty: float) -> None:
        """Устанавливает коэффициент ШИМ (0.0..1.0) для GPIO-пина."""

    @abstractmethod
    def get_pin_state(self, pin: int, default: bool | None = False) -> bool | None:
        """Возвращает текущее состояние пина или default, если пин не инициализирован."""

    @abstractmethod
    def has_pin(self, pin: int) -> bool:
        """Проверяет, инициализирован ли пин в данном бэкенде."""

    @abstractmethod
    def known_pins(self) -> set[int]:
        """Возвращает множество номеров пинов, известных бэкенду."""

    @abstractmethod
    def turn_off_pin(self, pin: int) -> None:
        """Безопасно переводит пин в выключенное состояние без закрытия устройства."""

    @abstractmethod
    def get_pwm_duty(self, pin: int, default: float = 0.0) -> float:
        """Возвращает текущий коэффициент ШИМ (0.0..1.0) для пина."""

    @abstractmethod
    def cleanup(self) -> None:
        """Освобождает и очищает ресурсы пинов и устройств."""


class RpiGpioBackend(GpioBackend):
    """Аппаратный GPIO-бэкенд для Raspberry Pi на базе gpiozero."""

    def __init__(self, relay_active_high: bool = True) -> None:
        self.relay_active_high = relay_active_high
        self._gpio_devices: dict[int, Any] = {}
        self._pwm_devices: dict[int, Any] = {}
        try:
            import gpiozero  # noqa: F401

            logger.info("Инициализирован аппаратный режим RPi (gpiozero доступен)")
        except ImportError as exc:
            # Строго без тихого отката в mock!
            raise RuntimeError(
                "В режиме HARDWARE_MODE=rpi необходима библиотека gpiozero (python3-gpiozero / python3-lgpio)."
            ) from exc

    def _get_gpio_device(self, pin: int, initial_value: bool = False) -> Any:
        """Получает или создает объект OutputDevice для указанного пина с учетом полярности."""
        if pin in self._pwm_devices:
            pwm_dev = self._pwm_devices.pop(pin)
            with contextlib.suppress(Exception):
                pwm_dev.off()
            with contextlib.suppress(Exception):
                pwm_dev.close()
        if pin not in self._gpio_devices:
            try:
                from gpiozero import OutputDevice

                self._gpio_devices[pin] = OutputDevice(
                    pin,
                    active_high=self.relay_active_high,
                    initial_value=initial_value,
                )
            except Exception as e:
                logger.error(f"Ошибка инициализации GPIO пина {pin}: {e}")
                raise
        return self._gpio_devices[pin]

    def _get_pwm_device(self, pin: int, initial_value: float = 0.0) -> Any:
        """Получает или создает объект PWMOutputDevice для указанного пина RGB-ленты."""
        if pin in self._gpio_devices:
            gpio_dev = self._gpio_devices.pop(pin)
            with contextlib.suppress(Exception):
                gpio_dev.off()
            with contextlib.suppress(Exception):
                gpio_dev.close()
        if pin not in self._pwm_devices:
            try:
                from gpiozero import PWMOutputDevice

                self._pwm_devices[pin] = PWMOutputDevice(
                    pin,
                    active_high=self.relay_active_high,
                    initial_value=max(0.0, min(1.0, float(initial_value))),
                    frequency=1000,
                )
            except Exception as e:
                logger.error(f"Ошибка инициализации PWM GPIO пина {pin}: {e}")
                raise
        return self._pwm_devices[pin]

    def set_pin(self, pin: int, state: bool) -> None:
        """Устанавливает логическое состояние GPIO-пина через OutputDevice."""
        dev = self._get_gpio_device(pin, initial_value=state)
        if dev:
            if state:
                dev.on()
            else:
                dev.off()

    def set_pwm(self, pin: int, duty: float) -> None:
        """Устанавливает коэффициент ШИМ для GPIO-пина через PWMOutputDevice."""
        norm_duty = max(0.0, min(1.0, float(duty)))
        dev = self._get_pwm_device(pin, initial_value=norm_duty)
        if dev:
            dev.value = norm_duty

    def get_pin_state(self, pin: int, default: bool | None = False) -> bool | None:
        """Читает состояние известного OutputDevice/PWMOutputDevice без создания нового объекта."""
        pwm_dev = self._pwm_devices.get(pin)
        if pwm_dev is not None:
            return float(getattr(pwm_dev, "value", 0.0)) > 0.0
        dev = self._gpio_devices.get(pin)
        if dev is not None:
            if hasattr(dev, "is_active"):
                return bool(dev.is_active)
            return bool(dev.value)
        return default

    def has_pin(self, pin: int) -> bool:
        """Проверяет наличие инициализированного OutputDevice или PWMOutputDevice для пина."""
        return pin in self._gpio_devices or pin in self._pwm_devices

    def known_pins(self) -> set[int]:
        """Возвращает множество пинов, для которых созданы GPIO/PWM устройства."""
        return set(self._gpio_devices.keys()) | set(self._pwm_devices.keys())

    def turn_off_pin(self, pin: int) -> None:
        """Выключает устройство на пине при завершении работы."""
        dev = self._pwm_devices.get(pin) or self._gpio_devices.get(pin)
        if dev is not None:
            with contextlib.suppress(Exception):
                dev.off()

    def get_pwm_duty(self, pin: int, default: float = 0.0) -> float:
        """Возвращает текущий коэффициент ШИМ для PWMOutputDevice или default."""
        pwm_dev = self._pwm_devices.get(pin)
        if pwm_dev is not None:
            return float(getattr(pwm_dev, "value", default))
        return float(default)

    def cleanup(self) -> None:
        """Закрывает и очищает все созданные GPIO и PWM устройства."""
        for dev in list(self._gpio_devices.values()) + list(self._pwm_devices.values()):
            with contextlib.suppress(Exception):
                dev.close()
        self._gpio_devices.clear()
        self._pwm_devices.clear()


class MockGpioBackend(GpioBackend):
    """Программная заглушка GPIO/PWM-бэкенда для отладки и тестирования."""

    def __init__(self) -> None:
        self._mock_pins: dict[int, bool] = {}
        self._mock_pwm: dict[int, float] = {}

    def set_pin(self, pin: int, state: bool) -> None:
        """Сохраняет дискретное состояние пина и сбрасывает его PWM-значение."""
        self._mock_pwm.pop(pin, None)
        self._mock_pins[pin] = bool(state)

    def set_pwm(self, pin: int, duty: float) -> None:
        """Сохраняет коэффициент ШИМ и соответствующее логическое состояние пина."""
        norm_duty = max(0.0, min(1.0, float(duty)))
        self._mock_pwm[pin] = norm_duty
        self._mock_pins[pin] = norm_duty > 0.0

    def get_pin_state(self, pin: int, default: bool | None = False) -> bool | None:
        """Возвращает состояние пина из mock-словарей или default."""
        if pin in self._mock_pwm:
            return float(self._mock_pwm[pin]) > 0.0
        if pin in self._mock_pins:
            return bool(self._mock_pins[pin])
        return default

    def has_pin(self, pin: int) -> bool:
        """Проверяет наличие пина в mock-словарях."""
        return pin in self._mock_pins or pin in self._mock_pwm

    def known_pins(self) -> set[int]:
        """Возвращает множество пинов из mock-словарей."""
        return set(self._mock_pins.keys()) | set(self._mock_pwm.keys())

    def turn_off_pin(self, pin: int) -> None:
        """Переводит пин в выключенное состояние в mock-словарях."""
        self._mock_pins[pin] = False
        if pin in self._mock_pwm:
            self._mock_pwm[pin] = 0.0

    def get_pwm_duty(self, pin: int, default: float = 0.0) -> float:
        """Возвращает текущий коэффициент ШИМ (0.0..1.0) для пина в mock-режиме."""
        return float(self._mock_pwm.get(pin, default))

    def cleanup(self) -> None:
        """Очищает mock-словари состояний пинов и ШИМ."""
        self._mock_pins.clear()
        self._mock_pwm.clear()


_LIBCAMERA_ID_RE = re.compile(r"^libcamera-(\d+)(?:-([a-z0-9_]+))?$", re.IGNORECASE)
_LIBCAMERA_LIST_LINE_RE = re.compile(
    r"^\s*(\d+)\s*:\s*([A-Za-z0-9_]+)\s*\[(\d+)x(\d+)[^\]]*\](?:\s*\(([^)]+)\))?"
)
_LIBCAMERA_MODE_SIZE_RE = re.compile(r"\b(\d{3,5})x(\d{3,5})\b")
_LIBCAMERA_LOCK = threading.Lock()
_LAST_LIBCAMERA_ENTRIES: list[dict[str, Any]] = []


def is_libcamera_id(camera_hardware_id: str) -> bool:
    """Проверяет, относится ли hardware_id к CSI-камере libcamera/rpicam."""
    return bool(_LIBCAMERA_ID_RE.match((camera_hardware_id or "").strip()))


def parse_libcamera_camera_index(camera_hardware_id: str) -> int | None:
    """Извлекает индекс CSI-камеры из hardware_id вида 'libcamera-0-imx708'."""
    match = _LIBCAMERA_ID_RE.match((camera_hardware_id or "").strip())
    if not match:
        return None
    return int(match.group(1))


def find_rpicam_binary(preferred: str, fallback: str) -> str | None:
    """Находит утилиту rpicam-* (или совместимый псевдоним libcamera-*)."""
    return shutil.which(preferred) or shutil.which(fallback)


def parse_libcamera_list_output(output: str) -> list[dict[str, Any]]:
    """Парсит вывод 'rpicam-hello --list-cameras', исключая USB/uvcvideo и crop-размеры."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for raw_line in (output or "").splitlines():
        match = _LIBCAMERA_LIST_LINE_RE.match(raw_line)
        if match:
            idx = int(match.group(1))
            sensor = match.group(2).strip()
            max_w = int(match.group(3))
            max_h = int(match.group(4))
            device_path = (match.group(5) or "").strip()
            path_low = device_path.lower()
            sensor_low = sensor.lower()
            if "usb@" in path_low or "uvc" in path_low or "uvc" in sensor_low:
                current = None
                continue
            current = {
                "index": idx,
                "sensor": sensor,
                "hardware_id": f"libcamera-{idx}-{sensor_low}",
                "auto_name": f"RPi CSI {sensor} (cam {idx})",
                "max_width": max_w,
                "max_height": max_h,
                "device_path": device_path,
                "modes": [],
            }
            entries.append(current)
            continue

        if current is not None:
            stripped = raw_line.strip()
            if stripped.startswith("Modes:") or (
                raw_line.startswith(" ") and "fps" in stripped.lower()
            ):
                # Вырезаем содержимое [...] чтобы не захватить размер crop-окна
                line_no_brackets = re.sub(r"\[[^\]]*\]", "", stripped)
                for size_match in _LIBCAMERA_MODE_SIZE_RE.finditer(line_no_brackets):
                    res_str = f"{int(size_match.group(1))}x{int(size_match.group(2))}"
                    if res_str not in current["modes"]:
                        current["modes"].append(res_str)
    return entries


def _pick_libcamera_capture_size(entry: dict[str, Any]) -> tuple[int, int]:
    """Выбирает нативный режим (максимальный не выше 2560 по ширине для полного FoV без лишних 12 МП)."""
    parsed: list[tuple[int, int]] = []
    for res_str in entry.get("modes") or []:
        if "x" in res_str:
            w_s, h_s = res_str.split("x", 1)
            if w_s.isdigit() and h_s.isdigit():
                parsed.append((int(w_s), int(h_s)))
    if not parsed:
        return int(entry["max_width"]), int(entry["max_height"])
    capped = [(w, h) for (w, h) in parsed if w <= 2560]
    pool = capped if capped else parsed
    return max(pool, key=lambda wh: wh[0] * wh[1])


def scan_libcamera_cameras() -> list[dict[str, Any]]:
    """Опрашивает CSI-камеры через rpicam-hello --list-cameras (fallback: libcamera-hello)."""
    bin_path = find_rpicam_binary("rpicam-hello", "libcamera-hello")
    if not bin_path:
        return []
    if not _LIBCAMERA_LOCK.acquire(blocking=False):
        return list(_LAST_LIBCAMERA_ENTRIES)
    try:
        try:
            res = subprocess.run(
                [bin_path, "--list-cameras"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[CAM] Не удалось запустить {bin_path} --list-cameras: {exc}")
            return list(_LAST_LIBCAMERA_ENTRIES)

        combined = "\n".join(part for part in (res.stdout, res.stderr) if part)
        if not combined.strip() or "no cameras available" in combined.lower():
            if res.returncode == 0 or "no cameras available" in combined.lower():
                _LAST_LIBCAMERA_ENTRIES.clear()
            return []
        entries = parse_libcamera_list_output(combined)
        if res.returncode == 0:
            _LAST_LIBCAMERA_ENTRIES[:] = entries
        return entries
    finally:
        _LIBCAMERA_LOCK.release()


def probe_libcamera_capabilities(camera_hardware_id: str) -> CameraProfile:
    """Формирует CameraProfile для CSI-камеры по данным rpicam-hello --list-cameras."""
    idx = parse_libcamera_camera_index(camera_hardware_id)
    entries = scan_libcamera_cameras()
    entry = next(
        (
            e
            for e in entries
            if e["hardware_id"].lower() == camera_hardware_id.lower()
            or (idx is not None and e["index"] == idx)
        ),
        None,
    )
    if not entry:
        return CameraProfile(hardware_id=camera_hardware_id, pixel_format="CSI-JPG")

    max_w, max_h = _pick_libcamera_capture_size(entry)
    modes = list(entry.get("modes") or [])
    if f"{max_w}x{max_h}" not in modes:
        modes.append(f"{max_w}x{max_h}")
    return CameraProfile(
        hardware_id=camera_hardware_id,
        max_width=max_w,
        max_height=max_h,
        pixel_format="CSI-JPG",
        has_autofocus="imx708" in entry["sensor"].lower(),
        formats_summary=[{"format": "JPG", "resolutions": modes}],
    )


class HardwareManager:
    """Менеджер аппаратного обеспечения (GPIO, камеры, телеметрия)."""

    def __init__(
        self,
        mode: str = "mock",
        relay_active_high: bool = True,
        v4l_by_id_dir: Path | None = None,
        sys_dir: Path | None = None,
        mock_overlay_aruco: bool = True,
        mock_cameras: bool = False,
    ):
        self.mode = mode.lower()
        if self.mode not in ("rpi", "mock"):
            raise ValueError(
                f"Недопустимый режим HARDWARE_MODE='{self.mode}'. Допустимы только 'rpi' или 'mock'."
            )

        self.relay_active_high = relay_active_high
        self.v4l_by_id_dir = v4l_by_id_dir or Path("/dev/v4l/by-id")
        self.sys_dir = sys_dir or Path("/sys")
        self.mock_overlay_aruco = mock_overlay_aruco
        self.mock_cameras = bool(mock_cameras)

        self.lock = threading.Lock()
        self._light_state_lock = threading.RLock()
        self._pin_states: dict[int, bool] = {}
        self._desired_pin_states: dict[int, bool] = {}
        self._desired_channel_colors: dict[tuple[int, ...], str] = {}
        self._channel_colors: dict[tuple[int, ...], str] = {}
        self._pin_modes: dict[int, str] = {}
        self._channel_modes: dict[tuple[int, ...], str] = {}
        self._desired_channel_brightness: dict[tuple[int, ...], int] = {}
        self._channel_brightness: dict[tuple[int, ...], int] = {}
        self._capturing_pins: dict[int, int] = {}
        self._pin_roles: dict[int, str] = {}
        self._pin_active_since: dict[int, float] = {}
        self._mock_frame_counter: int = 0
        self._camera_profiles: dict[str, CameraProfile] = {}

        self._gpio_backend: GpioBackend = (
            RpiGpioBackend(relay_active_high=self.relay_active_high)
            if self.mode == "rpi"
            else MockGpioBackend()
        )

    @property
    def _gpio_devices(self) -> dict[int, Any]:
        """Совместимый доступ к словарю GPIO-устройств бэкенда."""
        return getattr(self._gpio_backend, "_gpio_devices", {})

    @property
    def _pwm_devices(self) -> dict[int, Any]:
        """Совместимый доступ к словарю PWM-устройств бэкенда."""
        return getattr(self._gpio_backend, "_pwm_devices", {})

    @property
    def _mock_pins(self) -> dict[int, bool]:
        """Совместимый доступ к mock-словарю пинов бэкенда."""
        return getattr(self._gpio_backend, "_mock_pins", {})

    @property
    def _mock_pwm(self) -> dict[int, float]:
        """Совместимый доступ к mock-словарю ШИМ бэкенда."""
        return getattr(self._gpio_backend, "_mock_pwm", {})

    def acquire_lock(self, blocking: bool = True, timeout: float = -1.0) -> bool:
        """Захватывает аппаратный мьютекс."""
        return self.lock.acquire(blocking=blocking, timeout=timeout)

    def release_lock(self) -> None:
        """Освобождает аппаратный мьютекс."""
        if self.lock.locked():
            self.lock.release()

    def get_pin_state(self, pin: int, default: bool = False) -> bool:
        """Возвращает логическое состояние пина (True = включено, False = выключено).

        Не инициализирует неизвестный RPi-пин с initial_value=False до чтения,
        чтобы не перебить фактическое состояние реле.
        """
        backend_state = self._gpio_backend.get_pin_state(pin, default=None)
        if backend_state is not None:
            return bool(backend_state)
        if pin in self._pin_states:
            return bool(self._pin_states[pin])
        return bool(default)

    def get_mock_pwm(self, pin: int, default: float = 0.0) -> float:
        """Возвращает текущий коэффициент ШИМ (0.0..1.0) для пина в mock-режиме."""
        return self._gpio_backend.get_pwm_duty(pin, default=default)

    def _physical_level_label(self, state: bool) -> str:
        """Возвращает физический уровень сигнала (HIGH/LOW) с учётом полярности реле."""
        phys_high = bool(state) if self.relay_active_high else not bool(state)
        return "HIGH" if phys_high else "LOW"

    def _log_gpio_transition(
        self,
        pin: int,
        role: str,
        old_label: str,
        new_state: bool,
        source: str,
        duration_sec: float | None = None,
    ) -> None:
        """Логирует состояние GPIO-пина на уровне INFO в стандартизированном формате."""
        new_label = "ON" if new_state else "OFF"
        level_label = self._physical_level_label(new_state)
        if source == "shutdown" and duration_sec is not None:
            logger.info(
                f"[GPIO] BCM {pin} ({role}): {old_label} -> {new_label} "
                f"(level={level_label}, mode={self.mode}, source={source}, duration={duration_sec:.2f}s)"
            )
        else:
            logger.info(
                f"[GPIO] BCM {pin} ({role}): {old_label} -> {new_label} "
                f"(level={level_label}, mode={self.mode}, source={source})"
            )

    _TRANSIENT_GPIO_SOURCES = frozenset(
        {
            "capture_warmup",
            "capture_restore",
            "relay_test",
            "relay_test_rainbow",
            "relay_test_ramp",
            "relay_test_cycle",
        }
    )

    def get_pin_mode(self, pin: int, default: str = "relay") -> str:
        """Возвращает сохранённый режим пина ('relay' или 'pwm')."""
        with self._light_state_lock:
            return self._pin_modes.get(pin, default)

    def get_channel_mode(self, pins: int | list[int]) -> str:
        """Возвращает сохранённый режим канала ('relay' или 'pwm') с учётом дефолта."""
        pin_list = parse_gpio_pins(pins)
        key = tuple(pin_list)
        default_mode = "pwm" if len(pin_list) == 3 else "relay"
        with self._light_state_lock:
            if key in self._channel_modes:
                return self._channel_modes[key]
            if len(pin_list) == 1:
                return self._pin_modes.get(pin_list[0], default_mode)
            return default_mode

    def get_desired_channel_brightness(
        self, pins: int | list[int], default: int = 100
    ) -> int:
        """Возвращает актуальную целевую яркость канала (0..100)."""
        pin_tuple = tuple(parse_gpio_pins(pins))
        with self._light_state_lock:
            return self._desired_channel_brightness.get(pin_tuple, default)

    def set_pin(
        self,
        pin: int,
        state: bool,
        role: str = "gpio",
        source: str = "manual",
    ) -> None:
        """Устанавливает логическое состояние пина (True = ВКЛ, False = ВЫКЛ)."""
        norm_state = bool(state)
        if role != "gpio":
            self._pin_roles[pin] = role
            effective_role = role
        else:
            effective_role = self._pin_roles.setdefault(pin, "gpio")
        if source not in self._TRANSIENT_GPIO_SOURCES:
            self._pin_modes[pin] = "relay"
            self._channel_modes[(pin,)] = "relay"

        was_initialized = pin in self._pin_states
        old_state = self._pin_states.get(pin)
        old_label = ("ON" if old_state else "OFF") if was_initialized else "UNINIT"

        self._gpio_backend.set_pin(pin, norm_state)

        now_m = time.monotonic()
        if norm_state:
            if not old_state:
                self._pin_active_since[pin] = now_m
        else:
            self._pin_active_since.pop(pin, None)

        self._pin_states[pin] = norm_state

        if not was_initialized or source == "init" or old_state != norm_state:
            self._log_gpio_transition(
                pin=pin,
                role=effective_role,
                old_label=old_label,
                new_state=norm_state,
                source=source,
            )
        else:
            logger.debug(
                f"[GPIO] BCM {pin} ({effective_role}): {old_label} -> {'ON' if norm_state else 'OFF'} "
                f"(level={self._physical_level_label(norm_state)}, mode={self.mode}, source={source})"
            )

    def set_pwm(
        self,
        pin: int,
        duty: float,
        role: str = "gpio",
        source: str = "manual",
    ) -> None:
        """Устанавливает коэффициент ШИМ (0.0..1.0) для пина."""
        norm_duty = round(max(0.0, min(1.0, float(duty))), 4)
        norm_state = norm_duty > 0.0
        if role != "gpio":
            self._pin_roles[pin] = role
            effective_role = role
        else:
            effective_role = self._pin_roles.setdefault(pin, "gpio")
        if source not in self._TRANSIENT_GPIO_SOURCES:
            self._pin_modes[pin] = "pwm"
            self._channel_modes[(pin,)] = "pwm"

        was_initialized = pin in self._pin_states
        old_state = self._pin_states.get(pin)
        old_duty = self._gpio_backend.get_pwm_duty(pin, default=0.0)
        self._gpio_backend.set_pwm(pin, norm_duty)

        now_m = time.monotonic()
        if norm_state:
            if not old_state:
                self._pin_active_since[pin] = now_m
        else:
            self._pin_active_since.pop(pin, None)

        self._pin_states[pin] = norm_state

        new_pct = round(norm_duty * 100)
        if source in ("relay_test_ramp", "relay_test_rainbow"):
            logger.debug(
                f"[PWM] BCM {pin} ({effective_role}): {new_pct}% (duty={norm_duty:.2f}, "
                f"mode={self.mode}, source={source})"
            )
        elif (
            not was_initialized
            or source == "init"
            or old_state != norm_state
            or abs(old_duty - norm_duty) >= 1e-4
        ):
            old_label = f"{round(old_duty * 100)}%" if was_initialized else "UNINIT"
            logger.info(
                f"[PWM] BCM {pin} ({effective_role}): {old_label} -> {new_pct}% "
                f"(duty={norm_duty:.2f}, mode={self.mode}, source={source})"
            )
        else:
            logger.debug(
                f"[PWM] BCM {pin} ({effective_role}): {new_pct}% "
                f"(duty={norm_duty:.2f}, mode={self.mode}, source={source})"
            )

    def set_rgb_pins(
        self,
        pins: list[int],
        state: bool,
        color: str = DEFAULT_COLOR_HEX,
        role: str = "light",
        source: str = "manual",
        pin_mode: str | None = None,
        brightness: int | None = None,
    ) -> None:
        """Управляет 3-пиновой RGB-лентой в режиме PWM (с яркостью) или Relay (0/1)."""
        pin_list = parse_gpio_pins(pins)
        key = tuple(pin_list)
        if pin_mode is not None:
            eff_mode = _normalize_pin_mode(pin_mode, len(pin_list))
            if source not in self._TRANSIENT_GPIO_SOURCES:
                self._channel_modes[key] = eff_mode
                for p in pin_list:
                    self._pin_modes[p] = eff_mode
        else:
            eff_mode = self._channel_modes.get(key, "pwm")
            if source not in self._TRANSIENT_GPIO_SOURCES:
                for p in pin_list:
                    self._pin_modes[p] = eff_mode

        if brightness is not None:
            eff_brightness = _normalize_brightness(brightness)
        elif source == "relay_test_rainbow":
            eff_brightness = 100
        else:
            eff_brightness = self._desired_channel_brightness.get(key, 100)

        norm_color = normalize_hex_color(color, default=DEFAULT_COLOR_HEX)
        norm_state = bool(state)
        self._channel_colors[key] = norm_color
        self._channel_brightness[key] = eff_brightness

        if eff_mode == "relay":
            if norm_state and eff_brightness > 0:
                r, g, b = hex_to_rgb01(norm_color)
                bools = (r > 0.0, g > 0.0, b > 0.0)
            else:
                bools = (False, False, False)
            for p, pin_on in zip(pin_list, bools, strict=True):
                self.set_pin(p, pin_on, role=role, source=source)
            log_fn = (
                logger.debug
                if source in ("relay_test_rainbow", "relay_test_ramp")
                else logger.info
            )
            log_fn(
                f"[GPIO] RGB-Relay BCM {pin_list} ({role}): {'ON' if norm_state else 'OFF'} "
                f"(pins={bools}, color={norm_color}, mode={self.mode}, source={source})"
            )
            return

        scale = eff_brightness / 100.0
        rgb = (
            hex_to_rgb01(norm_color)
            if (norm_state and eff_brightness > 0)
            else (0.0, 0.0, 0.0)
        )
        scaled_rgb = tuple(round(c * scale, 4) for c in rgb)
        for p, duty in zip(pin_list, scaled_rgb, strict=True):
            self.set_pwm(p, duty, role=role, source=source)
        log_fn = (
            logger.debug
            if source in ("relay_test_rainbow", "relay_test_ramp")
            else logger.info
        )
        log_fn(
            f"[GPIO] RGB BCM {pin_list} ({role}): {'ON' if norm_state else 'OFF'} "
            f"(pwm=({scaled_rgb[0]:.2f},{scaled_rgb[1]:.2f},{scaled_rgb[2]:.2f}), "
            f"color={norm_color}, brightness={eff_brightness}%, "
            f"mode={self.mode}, source={source})"
        )

    def _apply_channel_pins(
        self,
        pin_list: list[int],
        state: bool,
        *,
        color: str = DEFAULT_COLOR_HEX,
        pin_mode: str,
        brightness: int,
        role: str,
        source: str,
    ) -> None:
        """Применяет физическое состояние на 1-пиновый или 3-пиновый канал с учётом pin_mode и brightness."""
        key = tuple(pin_list)
        norm_state = bool(state)
        eff_brightness = _normalize_brightness(brightness)
        if len(pin_list) == 3:
            if (
                pin_mode == "pwm"
                and eff_brightness == 100
                and self._channel_modes.get(key, "pwm") == "pwm"
            ):
                self.set_rgb_pins(
                    pin_list,
                    norm_state,
                    color=color,
                    role=role,
                    source=source,
                )
            else:
                self.set_rgb_pins(
                    pin_list,
                    norm_state,
                    color=color,
                    role=role,
                    source=source,
                    pin_mode=pin_mode,
                    brightness=eff_brightness,
                )
            return

        p = pin_list[0]
        self._channel_brightness[key] = eff_brightness
        if pin_mode == "pwm":
            duty = (
                round(eff_brightness / 100.0, 4)
                if (norm_state and eff_brightness > 0)
                else 0.0
            )
            self.set_pwm(p, duty, role=role, source=source)
            if source not in ("relay_test_rainbow", "relay_test_ramp"):
                logger.info(
                    f"[GPIO] PWM BCM {p} ({role}): {'ON' if duty > 0 else 'OFF'} "
                    f"(duty={duty:.2f}, brightness={eff_brightness}%, mode={self.mode}, source={source})"
                )
        else:
            discrete_state = norm_state and (eff_brightness > 0)
            self.set_pin(p, discrete_state, role=role, source=source)

    def get_desired_channel_color(
        self, pins: int | list[int], default: str = DEFAULT_COLOR_HEX
    ) -> str:
        """Возвращает актуальный целевой HEX-цвет для канала (или DEFAULT_COLOR_HEX)."""
        pin_tuple = tuple(parse_gpio_pins(pins))
        with self._light_state_lock:
            return self._desired_channel_colors.get(pin_tuple, default)

    def set_desired_channel_state(
        self,
        pins: int | list[int],
        state: bool,
        *,
        color: str | None = None,
        pin_mode: str | None = None,
        brightness: int | None = None,
        role: str = "gpio",
        apply_if_idle: bool = True,
        source: str = "manual",
    ) -> bool:
        """Обновляет целевое состояние, режим, яркость и (для RGB) цвет канала под _light_state_lock."""
        pin_list = parse_gpio_pins(pins)
        key = tuple(pin_list)
        norm_state = bool(state)
        with self._light_state_lock:
            default_mode = "pwm" if len(pin_list) == 3 else "relay"
            if pin_mode is not None:
                eff_mode = _normalize_pin_mode(pin_mode, len(pin_list))
                self._channel_modes[key] = eff_mode
                for p in pin_list:
                    self._pin_modes[p] = eff_mode
            else:
                eff_mode = self._channel_modes.get(
                    key,
                    self._pin_modes.get(pin_list[0], default_mode)
                    if len(pin_list) == 1
                    else default_mode,
                )
                self._channel_modes.setdefault(key, eff_mode)
                for p in pin_list:
                    self._pin_modes[p] = eff_mode

            if brightness is not None:
                eff_brightness = _normalize_brightness(brightness)
                self._desired_channel_brightness[key] = eff_brightness
            else:
                eff_brightness = self._desired_channel_brightness.setdefault(key, 100)

            for p in pin_list:
                if role != "gpio":
                    self._pin_roles[p] = role
                self._desired_pin_states[p] = norm_state

            target_color = DEFAULT_COLOR_HEX
            if len(pin_list) == 3:
                if color is not None:
                    self._desired_channel_colors[key] = normalize_hex_color(
                        color, default=DEFAULT_COLOR_HEX
                    )
                target_color = self._desired_channel_colors.get(key, DEFAULT_COLOR_HEX)

            is_idle = all(self._capturing_pins.get(p, 0) == 0 for p in pin_list)
            if apply_if_idle and is_idle:
                self._apply_channel_pins(
                    pin_list,
                    norm_state,
                    color=target_color,
                    pin_mode=eff_mode,
                    brightness=eff_brightness,
                    role=role,
                    source=source,
                )
                return True
            return False

    def is_pin_capturing(self, pin: int) -> bool:
        """True, если пин сейчас участвует в активном захвате кадра."""
        with self._light_state_lock:
            return self._capturing_pins.get(pin, 0) > 0

    def get_desired_pin_state(self, pin: int, default: bool = False) -> bool:
        """Возвращает актуальное целевое состояние GPIO-пина."""
        with self._light_state_lock:
            return self._desired_pin_states.get(pin, default)

    def get_all_desired_pin_states(self) -> dict[int, bool]:
        """Возвращает снимок целевых состояний всех известных пинов."""
        with self._light_state_lock:
            return dict(self._desired_pin_states)

    def set_desired_pin_state(
        self,
        pin: int,
        state: bool,
        role: str = "gpio",
        apply_if_idle: bool = True,
        source: str = "manual",
    ) -> bool:
        """Обновляет целевое состояние пина под _light_state_lock.

        Если пин сейчас не занят захватом кадра и apply_if_idle=True,
        сразу применяет физический GPIO и возвращает True.
        """
        norm_state = bool(state)
        with self._light_state_lock:
            if role != "gpio":
                self._pin_roles[pin] = role
            self._desired_pin_states[pin] = norm_state
            eff_mode = self._channel_modes.setdefault(
                (pin,), self._pin_modes.setdefault(pin, "relay")
            )
            eff_brightness = self._desired_channel_brightness.setdefault((pin,), 100)
            if apply_if_idle and self._capturing_pins.get(pin, 0) == 0:
                self._apply_channel_pins(
                    [pin],
                    norm_state,
                    pin_mode=eff_mode,
                    brightness=eff_brightness,
                    role=role,
                    source=source,
                )
                return True
            return False

    def _init_desired_channel_on_capture(
        self,
        pins: list[int],
        *,
        role: str,
        default_state: bool,
        color: str | None,
        pin_mode: str | None = None,
        brightness: int | None = None,
    ) -> None:
        key = tuple(pins)
        default_mode = _normalize_pin_mode(pin_mode, len(pins))
        self._channel_modes.setdefault(key, default_mode)
        for p in pins:
            if p not in self._desired_pin_states:
                if p in self._pin_states:
                    self._desired_pin_states[p] = bool(self._pin_states[p])
                else:
                    self._desired_pin_states[p] = default_state
            self._pin_roles.setdefault(p, role)
            self._pin_modes.setdefault(p, self._channel_modes[key])
        if brightness is not None:
            self._desired_channel_brightness.setdefault(
                key, _normalize_brightness(brightness)
            )
        else:
            self._desired_channel_brightness.setdefault(key, 100)
        if len(pins) == 3:
            if color is not None:
                self._desired_channel_colors.setdefault(
                    key, normalize_hex_color(color, default=DEFAULT_COLOR_HEX)
                )
            elif key not in self._desired_channel_colors:
                self._desired_channel_colors[key] = self._channel_colors.get(
                    key, DEFAULT_COLOR_HEX
                )

    def begin_capture_pins(
        self,
        light_pin: int | list[int] | None,
        flash_pin: int | list[int] | None,
        *,
        light_color: str | None = None,
        flash_color: str | None = None,
        light_pin_mode: str | None = None,
        flash_pin_mode: str | None = None,
        light_brightness: int | None = None,
        flash_brightness: int | None = None,
    ) -> None:
        """Фиксирует начало захвата кадра для пинов света и вспышки (каждый канал необязателен)."""
        l_pins = parse_optional_gpio_pins(light_pin)
        f_pins = parse_optional_gpio_pins(flash_pin)
        if not l_pins and not f_pins:
            return
        with self._light_state_lock:
            if l_pins:
                self._init_desired_channel_on_capture(
                    l_pins,
                    role="light",
                    default_state=True,
                    color=light_color,
                    pin_mode=light_pin_mode,
                    brightness=light_brightness,
                )
                for p in l_pins:
                    self._capturing_pins[p] = self._capturing_pins.get(p, 0) + 1

            if f_pins and set(f_pins) != set(l_pins):
                self._init_desired_channel_on_capture(
                    f_pins,
                    role="flash",
                    default_state=False,
                    color=flash_color,
                    pin_mode=flash_pin_mode,
                    brightness=flash_brightness,
                )
                for p in f_pins:
                    if p not in l_pins:
                        self._capturing_pins[p] = self._capturing_pins.get(p, 0) + 1

    def end_capture_pins(
        self,
        light_pin: int | list[int] | None,
        flash_pin: int | list[int] | None,
        *,
        light_pin_mode: str | None = None,
        flash_pin_mode: str | None = None,
        light_brightness: int | None = None,
        flash_brightness: int | None = None,
    ) -> dict[int, bool]:
        """Снимает отметку захвата и возвращает пины в актуальное целевое состояние, режим, яркость и HEX-цвет."""
        l_pins = parse_optional_gpio_pins(light_pin)
        f_pins = parse_optional_gpio_pins(flash_pin)
        applied: dict[int, bool] = {}
        if not l_pins and not f_pins:
            return applied
        with self._light_state_lock:
            if l_pins:
                for p in l_pins:
                    cnt = self._capturing_pins.get(p, 0) - 1
                    if cnt <= 0:
                        self._capturing_pins.pop(p, None)
                    else:
                        self._capturing_pins[p] = cnt

                if all(self._capturing_pins.get(p, 0) == 0 for p in l_pins):
                    l_key = tuple(l_pins)
                    target_l_state = bool(self._desired_pin_states.get(l_pins[0], True))
                    target_l_mode = self._channel_modes.get(
                        l_key, _normalize_pin_mode(light_pin_mode, len(l_pins))
                    )
                    target_l_brightness = self._desired_channel_brightness.get(
                        l_key, _normalize_brightness(light_brightness)
                    )
                    target_l_color = self._desired_channel_colors.get(
                        l_key, DEFAULT_COLOR_HEX
                    )
                    self._apply_channel_pins(
                        l_pins,
                        target_l_state,
                        color=target_l_color,
                        pin_mode=target_l_mode,
                        brightness=target_l_brightness,
                        role=self._pin_roles.get(l_pins[0], "light"),
                        source="capture_restore",
                    )
                    for p in l_pins:
                        applied[p] = target_l_state

            if f_pins and set(f_pins) != set(l_pins):
                for p in f_pins:
                    if p in l_pins:
                        continue
                    cnt = self._capturing_pins.get(p, 0) - 1
                    if cnt <= 0:
                        self._capturing_pins.pop(p, None)
                    else:
                        self._capturing_pins[p] = cnt

                if all(self._capturing_pins.get(p, 0) == 0 for p in f_pins):
                    f_key = tuple(f_pins)
                    target_f_state = bool(
                        self._desired_pin_states.get(f_pins[0], False)
                    )
                    target_f_mode = self._channel_modes.get(
                        f_key, _normalize_pin_mode(flash_pin_mode, len(f_pins))
                    )
                    target_f_brightness = self._desired_channel_brightness.get(
                        f_key, _normalize_brightness(flash_brightness)
                    )
                    target_f_color = self._desired_channel_colors.get(
                        f_key, DEFAULT_COLOR_HEX
                    )
                    self._apply_channel_pins(
                        f_pins,
                        target_f_state,
                        color=target_f_color,
                        pin_mode=target_f_mode,
                        brightness=target_f_brightness,
                        role=self._pin_roles.get(f_pins[0], "flash"),
                        source="capture_restore",
                    )
                    for p in f_pins:
                        applied[p] = target_f_state
        return applied

    def set_light(
        self,
        pin: int | list[int] | None,
        state: bool,
        source: str = "manual",
        color: str | None = None,
        pin_mode: str | None = None,
        brightness: int | None = None,
    ) -> None:
        """Управляет основным светом (1 пин, 3 пина RGB или no-op при пустом канале)."""
        pins = parse_optional_gpio_pins(pin)
        if not pins:
            return
        if source in self._TRANSIENT_GPIO_SOURCES:
            with self._light_state_lock:
                key = tuple(pins)
                default_mode = (
                    self._pin_modes.get(pins[0], "relay") if len(pins) == 1 else "pwm"
                )
                eff_mode = (
                    _normalize_pin_mode(pin_mode, len(pins))
                    if pin_mode is not None
                    else self._channel_modes.get(key, default_mode)
                )
                eff_brightness = (
                    _normalize_brightness(brightness)
                    if brightness is not None
                    else self._desired_channel_brightness.get(key, 100)
                )
                self._apply_channel_pins(
                    pins,
                    bool(state),
                    color=color or DEFAULT_COLOR_HEX,
                    pin_mode=eff_mode,
                    brightness=eff_brightness,
                    role="light",
                    source=source,
                )
        else:
            self.set_desired_channel_state(
                pins,
                state,
                color=color,
                pin_mode=pin_mode,
                brightness=brightness,
                role="light",
                apply_if_idle=True,
                source=source,
            )

    def set_flash(
        self,
        pin: int | list[int] | None,
        state: bool,
        source: str = "manual",
        color: str | None = None,
        pin_mode: str | None = None,
        brightness: int | None = None,
    ) -> None:
        """Управляет вспышкой (1 пин, 3 пина RGB или no-op при пустом канале)."""
        pins = parse_optional_gpio_pins(pin)
        if not pins:
            return
        if source in self._TRANSIENT_GPIO_SOURCES:
            with self._light_state_lock:
                key = tuple(pins)
                default_mode = (
                    self._pin_modes.get(pins[0], "relay") if len(pins) == 1 else "pwm"
                )
                eff_mode = (
                    _normalize_pin_mode(pin_mode, len(pins))
                    if pin_mode is not None
                    else self._channel_modes.get(key, default_mode)
                )
                eff_brightness = (
                    _normalize_brightness(brightness)
                    if brightness is not None
                    else self._desired_channel_brightness.get(key, 100)
                )
                self._apply_channel_pins(
                    pins,
                    bool(state),
                    color=color or DEFAULT_COLOR_HEX,
                    pin_mode=eff_mode,
                    brightness=eff_brightness,
                    role="flash",
                    source=source,
                )
        else:
            self.set_desired_channel_state(
                pins,
                state,
                color=color,
                pin_mode=pin_mode,
                brightness=brightness,
                role="flash",
                apply_if_idle=True,
                source=source,
            )

    def test_relay(
        self,
        pins: list[int],
        duration: float = 3.0,
        initial_states: dict[int, bool] | None = None,
        rgb_channels: list[list[int]] | None = None,
        initial_colors: dict[tuple[int, ...], str] | None = None,
        rainbow_steps: int = 36,
        channel_modes: dict[tuple[int, ...], str] | None = None,
        channels: list[dict[str, Any]] | None = None,
        ramp_steps: int = 20,
        initial_brightness: dict[tuple[int, ...], int] | None = None,
    ) -> dict[int, bool]:
        """Тест реле/ШИМ-каналов: дискретный тест, плавный ramp (PWM) и радуга/цикл RGB."""
        all_pins: list[int] = [int(p) for p in pins]
        norm_rgb_channels: list[list[int]] = [
            parse_gpio_pins(ch) for ch in (rgb_channels or []) if len(ch) == 3
        ]
        resolved_modes: dict[tuple[int, ...], str] = {}
        if channel_modes:
            for k, v in channel_modes.items():
                if isinstance(k, int):
                    resolved_modes[(int(k),)] = _normalize_pin_mode(v, 1)
                elif isinstance(k, (tuple, list)) and k:
                    key = tuple(int(p) for p in k)
                    resolved_modes[key] = _normalize_pin_mode(v, len(key))

        resolved_colors: dict[tuple[int, ...], str] = {}
        if initial_colors:
            for k, v in initial_colors.items():
                key = tuple(int(p) for p in k)
                resolved_colors[key] = normalize_hex_color(v, default=DEFAULT_COLOR_HEX)

        resolved_brightness: dict[tuple[int, ...], int] = {}
        if initial_brightness:
            for k, v in initial_brightness.items():
                key = (int(k),) if isinstance(k, int) else tuple(int(p) for p in k)
                resolved_brightness[key] = _normalize_brightness(v)

        merged_initial_states: dict[int, bool] = dict(initial_states or {})
        channel_roles: dict[int, str] = {}

        for ch in channels or []:
            if not isinstance(ch, dict):
                continue
            raw_ch_pins = ch.get("pins")
            if not isinstance(raw_ch_pins, list) or not raw_ch_pins:
                continue
            ch_pins = parse_gpio_pins(raw_ch_pins)
            key = tuple(ch_pins)
            all_pins.extend(ch_pins)
            if len(ch_pins) == 3 and ch_pins not in norm_rgb_channels:
                norm_rgb_channels.append(ch_pins)
            if ch.get("pin_mode") is not None:
                resolved_modes.setdefault(
                    key, _normalize_pin_mode(ch.get("pin_mode"), len(ch_pins))
                )
            if ch.get("color") is not None and len(ch_pins) == 3:
                resolved_colors.setdefault(
                    key, normalize_hex_color(ch.get("color"), default=DEFAULT_COLOR_HEX)
                )
            if ch.get("brightness") is not None:
                resolved_brightness.setdefault(
                    key, _normalize_brightness(ch.get("brightness"))
                )
            if ch.get("state") is not None:
                for p in ch_pins:
                    merged_initial_states.setdefault(p, bool(ch["state"]))
            if ch.get("role"):
                for p in ch_pins:
                    channel_roles.setdefault(p, str(ch["role"]))

        all_pins = list(dict.fromkeys(all_pins))
        rgb_pin_set = {p for ch in norm_rgb_channels for p in ch}
        single_pins = [p for p in all_pins if p not in rgb_pin_set]

        logger.info(
            f"[RELAY_TEST] Включение пинов {all_pins} (RGB={norm_rgb_channels}) на {duration} с"
        )
        prev_states: dict[int, bool] = {}
        roles_before: dict[int, str] = {}
        prev_colors: dict[tuple[int, ...], str] = {}
        prev_modes: dict[tuple[int, ...], str] = {}
        prev_brightness: dict[tuple[int, ...], int] = {}

        with self._light_state_lock:
            for pin in all_pins:
                roles_before[pin] = self._pin_roles.get(
                    pin, channel_roles.get(pin, "gpio")
                )
                if pin in self._desired_pin_states:
                    prev_states[pin] = bool(self._desired_pin_states[pin])
                elif pin in self._pin_states:
                    prev_states[pin] = bool(self._pin_states[pin])
                elif self._gpio_backend.has_pin(pin):
                    prev_states[pin] = self.get_pin_state(pin)
                elif pin in merged_initial_states:
                    prev_states[pin] = bool(merged_initial_states[pin])
                else:
                    prev_states[pin] = False

            for ch in norm_rgb_channels:
                key = tuple(ch)
                if key in self._desired_channel_colors:
                    prev_colors[key] = self._desired_channel_colors[key]
                elif key in self._channel_colors:
                    prev_colors[key] = self._channel_colors[key]
                elif key in resolved_colors:
                    prev_colors[key] = resolved_colors[key]
                else:
                    prev_colors[key] = DEFAULT_COLOR_HEX

                if key in resolved_modes:
                    prev_modes[key] = resolved_modes[key]
                elif key in self._channel_modes:
                    prev_modes[key] = self._channel_modes[key]
                else:
                    prev_modes[key] = "pwm"

                if key in self._desired_channel_brightness:
                    prev_brightness[key] = self._desired_channel_brightness[key]
                elif key in self._channel_brightness:
                    prev_brightness[key] = self._channel_brightness[key]
                elif key in resolved_brightness:
                    prev_brightness[key] = resolved_brightness[key]
                else:
                    prev_brightness[key] = 100

            for pin in single_pins:
                key = (pin,)
                if key in resolved_modes:
                    prev_modes[key] = resolved_modes[key]
                elif key in self._channel_modes:
                    prev_modes[key] = self._channel_modes[key]
                elif pin in self._pin_modes:
                    prev_modes[key] = self._pin_modes[pin]
                else:
                    prev_modes[key] = "relay"

                if key in self._desired_channel_brightness:
                    prev_brightness[key] = self._desired_channel_brightness[key]
                elif key in self._channel_brightness:
                    prev_brightness[key] = self._channel_brightness[key]
                elif key in resolved_brightness:
                    prev_brightness[key] = resolved_brightness[key]
                else:
                    prev_brightness[key] = 100

        single_relay_pins = [p for p in single_pins if prev_modes[(p,)] == "relay"]
        single_pwm_pins = [p for p in single_pins if prev_modes[(p,)] == "pwm"]
        rgb_pwm_channels = [
            ch for ch in norm_rgb_channels if prev_modes[tuple(ch)] == "pwm"
        ]
        rgb_relay_channels = [
            ch for ch in norm_rgb_channels if prev_modes[tuple(ch)] == "relay"
        ]

        restored_states: dict[int, bool] = {}
        try:
            for pin in single_relay_pins:
                self.set_pin(pin, True, role=roles_before[pin], source="relay_test")

            has_animated = bool(
                single_pwm_pins or rgb_pwm_channels or rgb_relay_channels
            )
            if has_animated:
                n_ramp = max(1, int(ramp_steps))
                pwm_ramp_values = [i / n_ramp for i in range(n_ramp + 1)] + [
                    i / n_ramp for i in range(n_ramp - 1, -1, -1)
                ]
                info_ramp_indices: set[int] = set()
                if single_pwm_pins and pwm_ramp_values:
                    for pin in single_pwm_pins:
                        logger.info(
                            f"[RELAY_TEST] BCM {pin} ({roles_before[pin]}) PWM ramp 0% -> 100% -> 0% "
                            f"(steps={len(pwm_ramp_values)}, duration={duration}s)"
                        )
                    for q in (0.0, 0.25, 0.5, 0.75, 1.0):
                        info_ramp_indices.add(round(q * n_ramp))
                        info_ramp_indices.add(n_ramp + round(q * n_ramp))
                rainbow_colors = (
                    rainbow_hex_steps(rainbow_steps) if rgb_pwm_channels else []
                )
                relay_cycle = (
                    [_coerce_rgb_bool_step(s) for s in _relay_rgb_cycle_steps()]
                    if rgb_relay_channels
                    else []
                )
                total_ticks = max(
                    len(pwm_ramp_values) if single_pwm_pins else 0,
                    len(rainbow_colors) if rgb_pwm_channels else 0,
                    len(relay_cycle) if rgb_relay_channels else 0,
                )
                step_delay = (
                    float(duration) / total_ticks
                    if duration > 0 and total_ticks > 0
                    else 0.0
                )
                last_ramp_idx = -1
                last_rainbow_idx = -1
                last_relay_idx = -1

                for tick_idx in range(total_ticks):
                    if single_pwm_pins:
                        r_idx = min(
                            len(pwm_ramp_values) - 1,
                            (tick_idx * len(pwm_ramp_values)) // total_ticks,
                        )
                        if r_idx != last_ramp_idx:
                            last_ramp_idx = r_idx
                            duty = pwm_ramp_values[r_idx]
                            pct = round(duty * 100)
                            is_key_step = r_idx in info_ramp_indices
                            for pin in single_pwm_pins:
                                self.set_pwm(
                                    pin,
                                    duty,
                                    role=roles_before[pin],
                                    source="relay_test_ramp",
                                )
                                if is_key_step:
                                    logger.info(
                                        f"[RELAY_TEST] BCM {pin} ({roles_before[pin]}) "
                                        f"PWM ramp step: {pct}% (duty={duty:.2f})"
                                    )

                    if rgb_pwm_channels and rainbow_colors:
                        rb_idx = min(
                            len(rainbow_colors) - 1,
                            (tick_idx * len(rainbow_colors)) // total_ticks,
                        )
                        if rb_idx != last_rainbow_idx:
                            last_rainbow_idx = rb_idx
                            hex_color = rainbow_colors[rb_idx]
                            for ch in rgb_pwm_channels:
                                ch_role = roles_before.get(ch[0], "light")
                                self.set_rgb_pins(
                                    ch,
                                    True,
                                    color=hex_color,
                                    role=ch_role,
                                    source="relay_test_rainbow",
                                )

                    if rgb_relay_channels and relay_cycle:
                        rc_idx = min(
                            len(relay_cycle) - 1,
                            (tick_idx * len(relay_cycle)) // total_ticks,
                        )
                        if rc_idx != last_relay_idx:
                            last_relay_idx = rc_idx
                            step_bools = relay_cycle[rc_idx]
                            for ch in rgb_relay_channels:
                                ch_role = roles_before.get(ch[0], "light")
                                for p, b_val in zip(ch, step_bools, strict=True):
                                    self.set_pin(
                                        p,
                                        b_val,
                                        role=ch_role,
                                        source="relay_test_cycle",
                                    )

                    if step_delay > 0:
                        time.sleep(step_delay)
            elif duration > 0:
                time.sleep(duration)
        finally:
            with self._light_state_lock:
                for ch in norm_rgb_channels:
                    key = tuple(ch)
                    fallback_state = prev_states.get(ch[0], False)
                    target_state = bool(
                        self._desired_pin_states.get(ch[0], fallback_state)
                    )
                    target_color = self._desired_channel_colors.get(
                        key, prev_colors.get(key, DEFAULT_COLOR_HEX)
                    )
                    target_mode = self._channel_modes.get(key, prev_modes[key])
                    target_brightness = self._desired_channel_brightness.get(
                        key, prev_brightness[key]
                    )
                    for p in ch:
                        restored_states[p] = target_state
                    if all(self._capturing_pins.get(p, 0) == 0 for p in ch):
                        ch_role = roles_before.get(ch[0], "light")
                        self._apply_channel_pins(
                            ch,
                            target_state,
                            color=target_color,
                            pin_mode=target_mode,
                            brightness=target_brightness,
                            role=ch_role,
                            source="relay_test",
                        )

                for pin in single_pins:
                    key = (pin,)
                    fallback_state = prev_states[pin]
                    target_state = bool(
                        self._desired_pin_states.get(pin, fallback_state)
                    )
                    target_mode = self._channel_modes.get(
                        key, self._pin_modes.get(pin, prev_modes[key])
                    )
                    target_brightness = self._desired_channel_brightness.get(
                        key, prev_brightness[key]
                    )
                    restored_states[pin] = target_state
                    if self._capturing_pins.get(pin, 0) == 0:
                        self._apply_channel_pins(
                            [pin],
                            target_state,
                            pin_mode=target_mode,
                            brightness=target_brightness,
                            role=roles_before[pin],
                            source="relay_test",
                        )
            logger.info(
                f"[RELAY_TEST] Пины {all_pins} возвращены в целевое состояние: {restored_states}"
            )
        return restored_states

    @property
    def use_mock_cameras(self) -> bool:
        """True, если камеры эмулируются синтетикой (только mode='mock' и mock_cameras=True)."""
        return self.mode == "mock" and self.mock_cameras

    def resolve_device_path(self, camera_hardware_id: str) -> str | None:
        """Возвращает реальный путь к видеоустройству (/dev/videoX) по hardware_id."""
        if not camera_hardware_id or is_system_v4l2_name(camera_hardware_id):
            return None
        by_id_candidate = self.v4l_by_id_dir / camera_hardware_id
        if by_id_candidate.exists():
            return os.path.realpath(str(by_id_candidate))
        by_path_candidate = self.v4l_by_id_dir.parent / "by-path" / camera_hardware_id
        if by_path_candidate.exists():
            return os.path.realpath(str(by_path_candidate))
        if camera_hardware_id.startswith("video"):
            dev_node = Path("/dev") / camera_hardware_id
            if dev_node.exists():
                return str(dev_node)
        if camera_hardware_id.startswith("/dev/") and Path(camera_hardware_id).exists():
            return camera_hardware_id
        return None

    @staticmethod
    def _is_platform_or_non_usb_sysfs_node(node_dir: Path) -> bool:
        """Проверяет по sysfs, относится ли видеоузел к platform/non-USB подсистеме."""
        subsystem_link = node_dir / "device" / "subsystem"
        if subsystem_link.exists() or subsystem_link.is_symlink():
            try:
                subsys_name = Path(os.path.realpath(str(subsystem_link))).name.lower()
                if subsys_name != "usb":
                    return True
            except OSError:
                return True

        uevent_file = node_dir / "device" / "uevent"
        if uevent_file.exists():
            with contextlib.suppress(OSError):
                uevent_text = uevent_file.read_text(encoding="utf-8", errors="ignore")
                for line in uevent_text.splitlines():
                    key, _, val = line.partition("=")
                    key_up = key.strip().upper()
                    val_low = val.strip().lower()
                    if key_up == "MODALIAS" and val_low.startswith("platform:"):
                        return True
                    if key_up == "DRIVER" and is_system_v4l2_name(val_low):
                        return True
                    if key_up in ("OF_NAME", "OF_FULLNAME") and is_system_v4l2_name(
                        val_low
                    ):
                        return True

        device_link = node_dir / "device"
        if device_link.exists() or device_link.is_symlink():
            with contextlib.suppress(OSError):
                real_dev_dir = os.path.realpath(str(device_link))
                if is_system_v4l2_name(Path(real_dev_dir).name):
                    return True
        return False

    def _is_capture_video_node(self, dev_node: str, sys_name: str) -> bool:
        """Проверяет, является ли /dev/videoX реальной камерой (Video Capture, не ISP/кодек)."""
        if is_system_v4l2_name(sys_name):
            return False
        try:
            res = subprocess.run(
                ["v4l2-ctl", "-d", dev_node, "--info"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0 and res.stdout:
                return _parse_v4l2_info_is_capture(res.stdout)
        except Exception:  # noqa: BLE001
            return True
        # Если v4l2-ctl вернул ошибку (например, тестовый touch-файл в tmp_path без реального /dev/videoX),
        # не бракуем несистемное устройство.
        return True

    def scan_cameras(
        self,
        v4l_by_id_dir: Path | None = None,
        sys_dir: Path | None = None,
    ) -> list[DetectedCamera]:
        """Сканирует подключенные USB UVC камеры через /dev/v4l/by-id (с безопасным sysfs fallback)."""
        search_dir = v4l_by_id_dir or self.v4l_by_id_dir

        # В режиме эмуляции камер при системном пути по умолчанию или пустом каталоге отдаем детерминированные моки
        if self.use_mock_cameras and (
            search_dir == Path("/dev/v4l/by-id")
            or not search_dir.exists()
            or not list(search_dir.glob("*-video-index0"))
        ):
            return [
                DetectedCamera(
                    hardware_id="mock-usb-cam-1",
                    auto_name="Mock USB Camera 1",
                ),
                DetectedCamera(
                    hardware_id="mock-csi-cam-2",
                    auto_name="Mock CSI Camera 2",
                ),
            ]

        cameras: list[DetectedCamera] = []
        seen_real_devs: set[str] = set()
        actual_sys_dir = sys_dir or self.sys_dir
        use_v4l2 = not self.use_mock_cameras

        if search_dir.exists():
            for cam_file in sorted(search_dir.glob("*-video-index0")):
                hw_id = cam_file.name
                if is_system_v4l2_name(hw_id):
                    continue

                real_dev = os.path.realpath(str(cam_file))
                if real_dev in seen_real_devs:
                    continue

                video_node = Path(real_dev).name
                raw_sys_name = ""
                if video_node.startswith("video"):
                    node_dir = actual_sys_dir / "class" / "video4linux" / video_node
                    sys_name_file = node_dir / "name"
                    if sys_name_file.exists():
                        with contextlib.suppress(OSError):
                            raw_sys_name = sys_name_file.read_text(
                                encoding="utf-8", errors="ignore"
                            ).strip()
                    if is_system_v4l2_name(raw_sys_name):
                        continue
                    if self._is_platform_or_non_usb_sysfs_node(node_dir):
                        continue

                if use_v4l2 and not self._is_capture_video_node(
                    real_dev, raw_sys_name or hw_id
                ):
                    continue

                seen_real_devs.add(real_dev)
                clean_name = (
                    clean_camera_name(raw_sys_name, fallback_hw_id=hw_id)
                    if raw_sys_name
                    else resolve_camera_name(
                        cam_file,
                        actual_sys_dir,
                        use_v4l2=use_v4l2,
                    )
                )
                cameras.append(
                    DetectedCamera(
                        hardware_id=hw_id,
                        auto_name=clean_name,
                    )
                )

        # Fallback на /sys/class/video4linux/video*, только если /dev/v4l/by-id не дал камер.
        # Отсекает любые platform/non-USB ноды (кодеки, ISP, CSI) и допускает только USB Video Capture.
        allow_sysfs_fallback = (
            use_v4l2
            and not cameras
            and (
                search_dir == Path("/dev/v4l/by-id")
                or sys_dir is not None
                or self.sys_dir != Path("/sys")
            )
        )
        if allow_sysfs_fallback:
            v4l_sys_dir = actual_sys_dir / "class" / "video4linux"
            if v4l_sys_dir.exists():
                for node_dir in sorted(v4l_sys_dir.glob("video*")):
                    index_file = node_dir / "index"
                    if index_file.exists():
                        with contextlib.suppress(OSError):
                            if index_file.read_text(encoding="utf-8").strip() != "0":
                                continue

                    raw_name = ""
                    name_file = node_dir / "name"
                    if name_file.exists():
                        with contextlib.suppress(OSError):
                            raw_name = name_file.read_text(
                                encoding="utf-8", errors="ignore"
                            ).strip()
                    if is_system_v4l2_name(raw_name):
                        continue
                    if self._is_platform_or_non_usb_sysfs_node(node_dir):
                        continue

                    dev_node = f"/dev/{node_dir.name}"
                    if actual_sys_dir != Path("/sys"):
                        test_dev_node = actual_sys_dir.parent / "dev" / node_dir.name
                        if test_dev_node.exists():
                            dev_node = str(test_dev_node)
                    elif not Path(dev_node).exists():
                        continue

                    if dev_node in seen_real_devs:
                        continue
                    if not self._is_capture_video_node(dev_node, raw_name):
                        continue

                    seen_real_devs.add(dev_node)
                    cameras.append(
                        DetectedCamera(
                            hardware_id=node_dir.name,
                            auto_name=clean_camera_name(
                                raw_name, fallback_hw_id=node_dir.name
                            ),
                        )
                    )

        is_default_scan = (
            use_v4l2
            and Path(search_dir) == Path("/dev/v4l/by-id")
            and Path(actual_sys_dir) == Path("/sys")
        )
        if is_default_scan:
            existing_ids = {c.hardware_id for c in cameras}
            for entry in scan_libcamera_cameras():
                if entry["hardware_id"] not in existing_ids:
                    cameras.append(
                        DetectedCamera(
                            hardware_id=entry["hardware_id"],
                            auto_name=entry["auto_name"],
                        )
                    )
                    existing_ids.add(entry["hardware_id"])

        return cameras

    def get_camera_profile(
        self,
        camera_hardware_id: str,
        force_refresh: bool = False,
    ) -> CameraProfile:
        """Возвращает кэшированный профиль камеры или опрашивает её возможности."""
        if not force_refresh and camera_hardware_id in self._camera_profiles:
            return self._camera_profiles[camera_hardware_id]

        if self.use_mock_cameras:
            profile = CameraProfile(
                hardware_id=camera_hardware_id,
                max_width=1920,
                max_height=1080,
                pixel_format="MJPG",
                has_autofocus=True,
                formats_summary=[
                    {
                        "format": "MJPG",
                        "resolutions": ["1920x1080", "1280x720", "640x480"],
                    },
                    {
                        "format": "YUYV",
                        "resolutions": ["1920x1080", "640x480"],
                    },
                ],
            )
            self._camera_profiles[camera_hardware_id] = profile
            return profile

        if is_libcamera_id(camera_hardware_id):
            profile = probe_libcamera_capabilities(camera_hardware_id)
            self._camera_profiles[camera_hardware_id] = profile
            return profile

        # Реальная камера (режим rpi или гибридный режим mock_cameras=False):
        real_dev_path = self.resolve_device_path(camera_hardware_id)
        if not real_dev_path:
            profile = CameraProfile(hardware_id=camera_hardware_id)
            self._camera_profiles[camera_hardware_id] = profile
            return profile

        profile = probe_camera_capabilities(
            real_dev_path, hardware_id=camera_hardware_id
        )
        self._camera_profiles[camera_hardware_id] = profile
        return profile

    def calibrate_camera(self, camera_hardware_id: str) -> CameraProfile:
        """Выполняет автокалибровку камеры, обновляет кэш и возвращает профиль."""
        if not self.use_mock_cameras:
            real_dev_path = self.resolve_device_path(camera_hardware_id)
            if real_dev_path:
                apply_power_line_frequency_50hz(real_dev_path)

        profile = self.get_camera_profile(camera_hardware_id, force_refresh=True)
        logger.info(
            f"[CAM] Автокалибровка камеры {camera_hardware_id} завершена: {profile.summary_text()}"
        )
        return profile

    def _capture_libcamera_frame(
        self,
        camera_hardware_id: str,
        timeout_ms: int = 800,
        width: int | None = None,
        height: int | None = None,
    ) -> bytes:
        """Захватывает один JPEG-кадр с CSI-камеры через rpicam-still (fallback: libcamera-still)."""
        cam_index = parse_libcamera_camera_index(camera_hardware_id)
        if cam_index is None:
            raise RuntimeError(
                f"Некорректный идентификатор libcamera-камеры: '{camera_hardware_id}'"
            )
        bin_path = find_rpicam_binary("rpicam-still", "libcamera-still")
        if not bin_path:
            raise RuntimeError(
                "Для работы CSI-камеры необходима утилита rpicam-still (или libcamera-still)."
            )

        if width is None or height is None:
            profile = self.get_camera_profile(camera_hardware_id)
            width = width or profile.max_width
            height = height or profile.max_height

        start_ts = time.time()
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
                tmp_path = Path(tmp.name)

            cmd = [
                bin_path,
                "-n",
                "--camera",
                str(cam_index),
                "-t",
                str(max(100, int(timeout_ms))),
                "--width",
                str(int(width)),
                "--height",
                str(int(height)),
                "-o",
                str(tmp_path),
            ]
            with _LIBCAMERA_LOCK:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=15.0,
                    check=False,
                )
            if (
                res.returncode != 0
                or not tmp_path.exists()
                or tmp_path.stat().st_size == 0
            ):
                err_tail = (res.stderr or res.stdout or "").strip()[-400:]
                raise RuntimeError(
                    f"Ошибка захвата CSI-камеры {camera_hardware_id} ({bin_path}, код {res.returncode}): {err_tail}"
                )
            jpeg_bytes = tmp_path.read_bytes()
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()

        elapsed = time.time() - start_ts
        actual_w, actual_h = int(width), int(height)
        luma = 0.0
        saved_w, saved_h = actual_w, actual_h
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore

            arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if frame is not None:
                actual_h, actual_w = frame.shape[:2]
                saved_w, saved_h = actual_w, actual_h
                luma = float(np.mean(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)))
                if actual_h != STANDARD_CAPTURE_HEIGHT:
                    resized = normalize_frame_to_standard_height(
                        frame, target_height=STANDARD_CAPTURE_HEIGHT
                    )
                    ok, enc = cv2.imencode(
                        ".jpg", resized, [int(cv2.IMWRITE_JPEG_QUALITY), 85]
                    )
                    if ok:
                        jpeg_bytes = enc.tobytes()
                        saved_h, saved_w = resized.shape[:2]
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                f"[SNAP] Не удалось декодировать метаданные CSI-кадра {camera_hardware_id}: {exc}"
            )

        norm_suffix = (
            f" -> {saved_w}x{saved_h}"
            if (saved_w, saved_h) != (actual_w, actual_h)
            else ""
        )
        logger.info(
            f"[SNAP] Камера: {camera_hardware_id}, Разрешение: {actual_w}x{actual_h}{norm_suffix}, "
            f"Кодек: CSI-JPG, Luma: {luma:.1f}, Время: {elapsed:.2f} с"
        )
        return jpeg_bytes

    def capture_frame(
        self,
        camera_hardware_id: str,
        warmup_frames: int = 5,
        frame_index: int | None = None,
    ) -> bytes:
        """Захватывает сырой кадр с указанной камеры (с прогревом и автоподбором качества)."""
        if self.use_mock_cameras:
            from edge_agent.synthetic import generate_synthetic_frame

            idx = frame_index if frame_index is not None else self._mock_frame_counter
            frame = generate_synthetic_frame(
                frame_index=idx,
                camera_id=camera_hardware_id,
                overlay_aruco=self.mock_overlay_aruco,
            )
            self._mock_frame_counter += 1
            return frame

        if is_libcamera_id(camera_hardware_id):
            return self._capture_libcamera_frame(camera_hardware_id)

        # Реальная камера (rpi или гибридный режим mock_cameras=False): строгая проверка OpenCV
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "В режиме HARDWARE_MODE=rpi необходима библиотека opencv-python-headless для захвата кадров."
            ) from exc

        real_dev_path = self.resolve_device_path(camera_hardware_id)
        if not real_dev_path:
            raise RuntimeError(
                f"Камера с hardware_id '{camera_hardware_id}' не найдена в {self.v4l_by_id_dir}. "
                "Откат на дефолтные устройства запрещен."
            )

        apply_power_line_frequency_50hz(real_dev_path)
        profile = self.get_camera_profile(camera_hardware_id)
        logger.debug(
            f"Открытие камеры {camera_hardware_id} по пути {real_dev_path} (профиль: {profile.summary_text()})"
        )

        # До 3 повторов открытия устройства при ошибке
        cap = None
        for attempt in range(1, 4):
            cap = cv2.VideoCapture(real_dev_path, cv2.CAP_V4L2)
            if cap.isOpened():
                break
            logger.warning(
                f"Попытка {attempt}/3 открыть видеоустройство {real_dev_path} не удалась, повтор..."
            )
            time.sleep(0.3)

        if cap is None or not cap.isOpened():
            raise RuntimeError(
                f"Не удалось открыть видеоустройство {real_dev_path} ({camera_hardware_id}) после 3 попыток"
            )

        try:
            # Настройка свойств захвата
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            if profile.pixel_format == "MJPG":
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            elif profile.pixel_format == "YUYV":
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"YUYV"))

            cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(profile.max_width))
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(profile.max_height))

            # Умный прогрев: чтение кадров до стабилизации яркости (|luma(t) - luma(t-1)| < 1.5 на 2-3 кадрах подряд)
            start_warmup = time.time()
            initial_luma: float | None = None
            final_luma: float | None = None
            stable_frames = 0
            warmup_frames_read = 0
            prev_luma: float | None = None
            target_frame = None
            warmup_timeout = 3.5

            while (time.time() - start_warmup) < warmup_timeout:
                ret, frame = cap.read()
                if not ret or frame is None:
                    continue
                warmup_frames_read += 1
                target_frame = frame

                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                curr_luma = float(np.mean(gray))

                if initial_luma is None:
                    initial_luma = curr_luma
                final_luma = curr_luma

                if prev_luma is not None:
                    diff = abs(curr_luma - prev_luma)
                    if diff < 1.5:
                        stable_frames += 1
                        if stable_frames >= 2:
                            break
                    else:
                        stable_frames = 0
                prev_luma = curr_luma

            if target_frame is None:
                ret, target_frame = cap.read()
                if not ret or target_frame is None:
                    raise RuntimeError(
                        f"Не удалось прочитать целевой кадр с камеры {camera_hardware_id}"
                    )

            actual_h, actual_w = target_frame.shape[:2]
            elapsed = time.time() - start_warmup

            # Логирование параметров в формате [SNAP]
            logger.info(
                f"[SNAP] Камера: {camera_hardware_id}, Разрешение: {actual_w}x{actual_h}, "
                f"Кодек: {profile.pixel_format}, Прогревочных кадров: {warmup_frames_read}, "
                f"Luma: {initial_luma if initial_luma is not None else 0.0:.1f} -> "
                f"{final_luma if final_luma is not None else 0.0:.1f}, Время: {elapsed:.2f} с"
            )

            if (
                target_frame is not None
                and target_frame.shape[0] != STANDARD_CAPTURE_HEIGHT
            ):
                _fh, _fw = target_frame.shape[:2]
                target_frame = normalize_frame_to_standard_height(
                    target_frame, target_height=STANDARD_CAPTURE_HEIGHT
                )
                logger.info(
                    f"[SNAP] Кадр {camera_hardware_id} нормализован: "
                    f"{_fw}x{_fh} -> {target_frame.shape[1]}x{target_frame.shape[0]}"
                )
            success, enc_frame = cv2.imencode(
                ".jpg", target_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85]
            )
            if not success:
                raise RuntimeError("Ошибка кодирования кадра в JPEG")
            return enc_frame.tobytes()
        finally:
            cap.release()

    def capture_frame_with_sequence(
        self,
        camera_hardware_id: str,
        light_pin: int | list[int] | None,
        flash_pin: int | list[int] | None,
        warmup_frames: int = 5,
        switch_delay_ms: int = 200,
        capture_delay_sec: float = 0.0,
        frame_index: int | None = None,
        light_color: str | None = None,
        flash_color: str | None = None,
        light_pin_mode: str | None = None,
        flash_pin_mode: str | None = None,
        light_brightness: int | None = None,
        flash_brightness: int | None = None,
    ) -> bytes:
        """Последовательность съемки кадра со вспышкой/светом:

        - Если light_pin == flash_pin: свет не выключается при съемке.
        - Если пины разные:
          1. Выключение основного света (light=0).
          2. Включение вспышки в нейтральный белый (#FFFFFF) с учётом режима и яркости.
          3. Базовая пауза (0.5-1.0 с) плюс capture_delay_sec.
          4. Захват кадра с автоподбором и умным прогревом.
          5. Гарантированный возврат в актуальное целевое состояние, режим, яркость и HEX-цвет в finally.
        """
        l_pins = parse_optional_gpio_pins(light_pin)
        f_pins = parse_optional_gpio_pins(flash_pin)
        has_light = bool(l_pins)
        has_flash = bool(f_pins)
        same_pins = has_light and has_flash and (set(l_pins) == set(f_pins))
        if has_light or has_flash:
            self.begin_capture_pins(
                l_pins,
                f_pins,
                light_color=light_color,
                flash_color=flash_color,
                light_pin_mode=light_pin_mode,
                flash_pin_mode=flash_pin_mode,
                light_brightness=light_brightness,
                flash_brightness=flash_brightness,
            )
        try:
            if has_light and has_flash and not same_pins:
                self.set_light(
                    l_pins,
                    False,
                    source="capture_warmup",
                    pin_mode=light_pin_mode,
                    brightness=light_brightness,
                )
                self.set_flash(
                    f_pins,
                    True,
                    source="capture_warmup",
                    color=DEFAULT_COLOR_HEX,
                    pin_mode=flash_pin_mode,
                    brightness=flash_brightness,
                )
            elif same_pins:
                self.set_light(
                    l_pins,
                    True,
                    source="capture_warmup",
                    color=DEFAULT_COLOR_HEX,
                    pin_mode=light_pin_mode,
                    brightness=light_brightness,
                )
            elif has_flash:
                self.set_flash(
                    f_pins,
                    True,
                    source="capture_warmup",
                    color=DEFAULT_COLOR_HEX,
                    pin_mode=flash_pin_mode,
                    brightness=flash_brightness,
                )
            # Если задан только свет (без вспышки) — не выключаем его; если оба пусты — GPIO не трогаем

            # В mock-режиме исключаем искусственные задержки стабилизации
            if self.mode != "mock":
                switch_pause = (
                    max(0.5, switch_delay_ms / 1000.0)
                    if (has_light and has_flash and not same_pins)
                    else (0.5 if has_flash else 0.0)
                )
                total_delay = switch_pause + max(0.0, float(capture_delay_sec))
                if total_delay > 0:
                    time.sleep(total_delay)

            effective_warmup = 0 if self.use_mock_cameras else warmup_frames
            return self.capture_frame(
                camera_hardware_id,
                warmup_frames=effective_warmup,
                frame_index=frame_index,
            )
        finally:
            if has_light or has_flash:
                self.end_capture_pins(
                    l_pins,
                    f_pins,
                    light_pin_mode=light_pin_mode,
                    flash_pin_mode=flash_pin_mode,
                    light_brightness=light_brightness,
                    flash_brightness=flash_brightness,
                )

    def cleanup(self) -> None:
        """Безопасный сброс и очистка используемых ресурсов GPIO и PWM."""
        all_pins = sorted(
            set(self._pin_states.keys()) | self._gpio_backend.known_pins()
        )
        now_m = time.monotonic()
        for pin in all_pins:
            old_state = self._pin_states.get(pin)
            if old_state is None:
                old_state = bool(self._gpio_backend.get_pin_state(pin, default=False))

            self._gpio_backend.turn_off_pin(pin)

            if old_state:
                active_since = self._pin_active_since.pop(pin, None)
                duration_sec = (
                    max(0.0, now_m - active_since) if active_since is not None else 0.0
                )
            else:
                self._pin_active_since.pop(pin, None)
                duration_sec = 0.0

            role = self._pin_roles.get(pin, "gpio")
            old_label = "ON" if old_state else "OFF"
            self._log_gpio_transition(
                pin=pin,
                role=role,
                old_label=old_label,
                new_state=False,
                source="shutdown",
                duration_sec=duration_sec,
            )

        self._gpio_backend.cleanup()
        self._pin_states.clear()
        self._desired_pin_states.clear()
        self._desired_channel_colors.clear()
        self._channel_colors.clear()
        self._pin_modes.clear()
        self._channel_modes.clear()
        self._desired_channel_brightness.clear()
        self._channel_brightness.clear()
        self._capturing_pins.clear()
        self._pin_roles.clear()
        self._pin_active_since.clear()


def get_hardware_telemetry(
    gpio_mode: str = "mock", mock_cameras: bool = False
) -> HeartbeatHardware:
    """Сбор аппаратной телеметрии хоста."""
    # 1. Модель платы
    board_model = "Raspberry Pi 5 Model B Rev 1.0 (Mock)"
    model_paths = [
        Path("/proc/device-tree/model"),
        Path("/sys/firmware/devicetree/base/model"),
    ]
    detected_model = None
    for mp in model_paths:
        if mp.exists():
            with contextlib.suppress(Exception):
                raw_model = mp.read_text(encoding="utf-8").strip("\x00\n ")
                if raw_model:
                    detected_model = raw_model
                    break

    if detected_model:
        board_model = detected_model
    elif gpio_mode == "rpi":
        board_model = f"Linux ({platform.machine()})"

    # 2. ОС
    os_info = f"{platform.system()} {platform.release()} ({platform.machine()})"

    # 3. Uptime
    uptime_path = Path("/proc/uptime")
    if uptime_path.exists():
        try:
            uptime_sec = int(float(uptime_path.read_text().split()[0]))
        except Exception:  # noqa: BLE001
            uptime_sec = int(time.time() - BOOT_TIME)
    else:
        uptime_sec = int(time.time() - BOOT_TIME)

    # 4. Температура процессора
    cpu_temp_c = 42.0
    temp_path = Path("/sys/class/thermal/thermal_zone0/temp")
    if temp_path.exists():
        with contextlib.suppress(Exception):
            raw_temp = float(temp_path.read_text().strip())
            cpu_temp_c = round(raw_temp / 1000.0, 1)

    # 5. Использование CPU (%)
    try:
        cpu_usage_percent = float(psutil.cpu_percent(interval=None))
    except Exception:  # noqa: BLE001
        cpu_usage_percent = 5.0

    # 6. RAM
    try:
        vm = psutil.virtual_memory()
        ram_used_mb = int(vm.used / (1024 * 1024))
        ram_total_mb = int(vm.total / (1024 * 1024))
    except Exception:  # noqa: BLE001
        ram_used_mb = 512
        ram_total_mb = 4096

    # 7. Диск (свободное место на корневом разделе в ГБ)
    try:
        disk = shutil.disk_usage("/")
        disk_free_gb = round(disk.free / (1024**3), 1)
    except Exception:  # noqa: BLE001
        disk_free_gb = 10.0

    return HeartbeatHardware(
        board_model=board_model,
        os_info=os_info,
        uptime_sec=uptime_sec,
        cpu_temp_c=cpu_temp_c,
        cpu_usage_percent=cpu_usage_percent,
        ram_used_mb=ram_used_mb,
        ram_total_mb=ram_total_mb,
        disk_free_gb=disk_free_gb,
        gpio_mode=gpio_mode,
        mock_cameras=mock_cameras,
    )
