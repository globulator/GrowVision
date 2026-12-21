"""Утилиты парсинга GPIO-пинов (1 пин или 3 уникальных пина RGB) и работы с HEX/HSV цветами."""

from __future__ import annotations

import colorsys
import re
from typing import Any, Literal

DEFAULT_COLOR_HEX = "#FFFFFF"
PinMode = Literal["relay", "pwm"]
DEFAULT_SINGLE_PIN_MODE: PinMode = "relay"
DEFAULT_RGB_PIN_MODE: PinMode = "pwm"

_HEX_RE = re.compile(r"^[0-9a-fA-F]{6}$")
_PIN_ALLOWED_CHARS_RE = re.compile(r"^[\d\s,;|/]+$")
_PIN_TRAILING_OR_EMPTY_SEP_RE = re.compile(r"(^\s*[,;|/]|[,;|/]\s*$|[,;|/]\s*[,;|/])")


def parse_gpio_pins(
    value: Any,
    *,
    field_label: str = "GPIO пин",
) -> list[int]:
    """Парсит 1 пин (0..53) или ровно 3 уникальных пина (0..53) через пробел, запятую или ';'.

    Возвращает список из 1 или 3 целых чисел.
    """
    if isinstance(value, bool):
        raise TypeError(f"{field_label} должен быть целым числом от 0 до 53")

    if isinstance(value, int):
        if not (0 <= value <= 53):
            raise ValueError(f"{field_label} должен быть от 0 до 53")
        return [value]

    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError(
                f"{field_label}: укажите 1 пин (0..53) или 3 уникальных пина"
            )
        if re.search(r"-\s*\d", raw) or not _PIN_ALLOWED_CHARS_RE.match(raw):
            raise ValueError(
                f"{field_label}: '{raw}' — некорректное значение. Ожидается 1 или 3 целых числа от 0 до 53"
            )
        if _PIN_TRAILING_OR_EMPTY_SEP_RE.search(raw):
            raise ValueError(
                f"{field_label}: некорректный формат списка пинов (уберите лишние разделители)"
            )
        parts = re.findall(r"\d+", raw)
        if len(parts) not in (1, 3):
            raise ValueError(
                f"{field_label}: укажите 1 пин (для белой лампы) или ровно 3 уникальных пина (для RGB-ленты)"
            )
        pins: list[int] = []
        for part in parts:
            num = int(part)
            if not (0 <= num <= 53):
                raise ValueError(
                    f"{field_label}: пин {num} вне диапазона. Ожидается целое число от 0 до 53 или последовательность из 3 чисел от 0 до 53"
                )
            pins.append(num)
        if len(pins) == 3 and len(set(pins)) != 3:
            raise ValueError(
                f"{field_label}: пины RGB-ленты не должны повторяться (укажите 3 уникальных пина)"
            )
        return pins

    if isinstance(value, (list, tuple)):
        if len(value) not in (1, 3):
            raise ValueError(
                f"{field_label}: укажите 1 пин или ровно 3 уникальных пина"
            )
        pins_seq: list[int] = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int):
                raise TypeError(
                    f"{field_label}: каждый пин должен быть целым от 0 до 53"
                )
            if not (0 <= item <= 53):
                raise ValueError(
                    f"{field_label}: пин {item} вне допустимого диапазона от 0 до 53"
                )
            pins_seq.append(item)
        if len(pins_seq) == 3 and len(set(pins_seq)) != 3:
            raise ValueError(
                f"{field_label}: пины RGB-ленты не должны повторяться (укажите 3 уникальных пина)"
            )
        return pins_seq

    raise ValueError(
        f"{field_label}: ожидается целое число (0..53) или строка из 3 пинов через запятую"
    )


def parse_optional_gpio_pins(
    value: Any,
    *,
    field_label: str = "GPIO пин",
) -> list[int]:
    """Парсит необязательные GPIO-пины: пустое значение -> [], иначе 1 или 3 уникальных пина."""
    if value is None:
        return []
    if isinstance(value, str) and not value.strip():
        return []
    if isinstance(value, (list, tuple)) and len(value) == 0:
        return []
    return parse_gpio_pins(value, field_label=field_label)


def format_gpio_pins(pins: list[int] | int | str | None) -> int | str | None:
    """Форматирует пины для API-ответа: None если пусто, int если 1 пин, 'R,G,B' если 3 пина."""
    parsed = parse_optional_gpio_pins(pins)
    if not parsed:
        return None
    if len(parsed) == 1:
        return parsed[0]
    return ",".join(str(p) for p in parsed)


def serialize_pins_setting(pins: list[int] | None) -> str:
    """Сериализует список пинов для SystemSetting (пустой список -> '')."""
    parsed = parse_optional_gpio_pins(pins)
    if not parsed:
        return ""
    return ",".join(str(p) for p in parsed)


def parse_pins_setting(raw: str | None, fallback_pin: int | None) -> list[int]:
    """Читает список пинов из SystemSetting; пустая строка означает явно очищенный канал."""
    if raw is not None:
        stripped = str(raw).strip()
        if not stripped:
            return []
        try:
            return parse_gpio_pins(stripped)
        except ValueError:
            pass
    if fallback_pin is None:
        return []
    return [int(fallback_pin)]


def validate_light_flash_disjoint(light_pins: list[int], flash_pins: list[int]) -> None:
    """Проверяет отсутствие пересечения между пинами света и вспышки одной установки."""
    overlap = sorted(set(light_pins) & set(flash_pins))
    if overlap:
        overlap_str = ", ".join(str(p) for p in overlap)
        raise ValueError(
            f"Пины основного света и вспышки не должны пересекаться (совпадают: {overlap_str})"
        )


def normalize_hex_color(value: Any, *, default: str | None = None) -> str:
    """Нормализует HEX-цвет к формату '#RRGGBB'. Поддерживает ввод с '#' и без '#'."""
    if value is None:
        if default is not None:
            return normalize_hex_color(default)
        raise ValueError("HEX-цвет не может быть пустым")
    if not isinstance(value, str):
        raise TypeError("HEX-цвет должен быть строкой формата #RRGGBB")
    cleaned = value.strip().removeprefix("#")
    if not _HEX_RE.match(cleaned):
        raise ValueError(
            "Некорректный HEX-цвет. Используйте формат #RRGGBB (например, #FF8800)"
        )
    return f"#{cleaned.upper()}"


def hex_to_rgb255(hex_color: str) -> tuple[int, int, int]:
    """Конвертирует '#RRGGBB' в кортеж целых (R, G, B) в диапазоне 0..255."""
    norm = normalize_hex_color(hex_color)
    return (
        int(norm[1:3], 16),
        int(norm[3:5], 16),
        int(norm[5:7], 16),
    )


def hex_to_rgb01(hex_color: str) -> tuple[float, float, float]:
    """Конвертирует '#RRGGBB' в кортеж (r, g, b) в диапазоне [0.0, 1.0]."""
    r, g, b = hex_to_rgb255(hex_color)
    return (round(r / 255.0, 4), round(g / 255.0, 4), round(b / 255.0, 4))


def rgb01_to_hex(r: float, g: float, b: float) -> str:
    """Конвертирует (r, g, b) в диапазоне [0.0, 1.0] в '#RRGGBB'."""
    ri = round(max(0.0, min(1.0, float(r))) * 255)
    gi = round(max(0.0, min(1.0, float(g))) * 255)
    bi = round(max(0.0, min(1.0, float(b))) * 255)
    return f"#{ri:02X}{gi:02X}{bi:02X}"


def hsv_to_rgb01(
    h: float, s: float = 1.0, v: float = 1.0
) -> tuple[float, float, float]:
    """Конвертирует HSV (h, s, v в [0.0, 1.0]) в (r, g, b) в [0.0, 1.0]."""
    hh = float(h) % 1.0
    ss = max(0.0, min(1.0, float(s)))
    vv = max(0.0, min(1.0, float(v)))
    r, g, b = colorsys.hsv_to_rgb(hh, ss, vv)
    return (round(r, 4), round(g, 4), round(b, 4))


def hsv_to_hex(h: float, s: float = 1.0, v: float = 1.0) -> str:
    """Конвертирует HSV (h, s, v в [0.0, 1.0]) в '#RRGGBB'."""
    r, g, b = hsv_to_rgb01(h, s, v)
    return rgb01_to_hex(r, g, b)


def rainbow_hex_steps(steps: int = 36) -> list[str]:
    """Генерирует плавный спектр радуги от красного через оранжевый/жёлтый/зелёный/голубой/синий до фиолетового."""
    count = max(1, int(steps))
    if count == 1:
        return ["#FF0000"]
    # H от 0° (красный) до 300° (фиолетовый/пурпурный)
    max_hue = 300.0 / 360.0
    return [hsv_to_hex((i / (count - 1)) * max_hue, 1.0, 1.0) for i in range(count)]


def normalize_pin_mode(
    value: Any,
    *,
    pins_count: int = 1,
    default: str | None = None,
) -> PinMode:
    """Нормализует режим работы GPIO-пинов ('relay' или 'pwm') с фолбэком по числу пинов."""
    fallback: PinMode = (
        normalize_pin_mode(default, pins_count=pins_count)
        if default is not None
        else (DEFAULT_RGB_PIN_MODE if pins_count == 3 else DEFAULT_SINGLE_PIN_MODE)
    )
    if value is None:
        return fallback
    if not isinstance(value, str):
        raise TypeError(
            f"Некорректный режим пинов: {value!r}. Ожидается 'relay' или 'pwm'"
        )
    norm = value.strip().lower()
    if not norm:
        return fallback
    if norm == "relay":
        return "relay"
    if norm == "pwm":
        return "pwm"
    raise ValueError(
        f"Некорректный режим пинов: '{value}'. Допустимые значения: 'relay', 'pwm'"
    )


def clamp_brightness(value: Any, default: int = 100) -> int:
    """Ограничивает яркость целым числом в диапазоне 0..100 с безопасным фолбэком."""
    safe_default = max(0, min(100, int(default)))
    if value is None or isinstance(value, bool):
        return safe_default
    try:
        numeric = round(float(value))
    except (TypeError, ValueError):
        return safe_default
    return max(0, min(100, numeric))


def validate_brightness(value: Any) -> int:
    """Строго валидирует яркость для API: целое число от 0 до 100."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("Яркость должна быть целым числом от 0 до 100")
    if not (0 <= value <= 100):
        raise ValueError("Яркость должна быть в диапазоне от 0 до 100")
    return value


def relay_rgb_cycle_steps() -> list[tuple[bool, bool, bool]]:
    """Возвращает 6 цветных шагов RGB-цикла для реле и финальный шаг Выкл."""
    return [
        (True, False, False),
        (True, True, False),
        (False, True, False),
        (False, True, True),
        (False, False, True),
        (True, False, True),
        (False, False, False),
    ]
