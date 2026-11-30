from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def _get_meas_field(item: Any, name: str) -> float | None:
    """Извлекает числовое поле замера из dict или ORM/Pydantic-объекта."""
    raw = item.get(name) if isinstance(item, dict) else getattr(item, name, None)
    return float(raw) if raw is not None else None


def _format_cm2(value: float) -> str:
    rounded = round(float(value), 1)
    if rounded == 0:
        rounded = 0.0
    return f"{rounded:.1f} см²"


def calculate_area_display(
    area_px: float | None,
    aruco_area_px: float | None,
    aruco_size_mm: float | None,
    area_cm2: float | None = None,
) -> str | None:
    """Рассчитывает отображаемое значение площади растения по DB_SCHEMA.md п. 4.5.

    - При наличии маркера и размера маркера (или точной перспективной area_cm2): '{area_cm2} см²'
    - Без маркера или без размера: '{round(area_px)} px'
    - При отсутствии замера: None
    """
    if area_px is None:
        return None

    if (
        aruco_area_px is not None
        and aruco_size_mm is not None
        and float(aruco_area_px) > 0
        and float(aruco_size_mm) > 0
    ):
        if area_cm2 is not None:
            return _format_cm2(area_cm2)
        scale = (float(aruco_size_mm) / 10.0) ** 2
        calc_cm2 = float(area_px) * scale / float(aruco_area_px)
        return _format_cm2(calc_cm2)

    return f"{round(float(area_px))} px"


def calculate_capture_area_display(
    measurements: Iterable[Any] | None,
    aruco_area_px: float | None,
    aruco_size_mm: float | None,
) -> str | None:
    """Рассчитывает суммарную отображаемую площадь всех растений на кадре.

    Соответствует подписи в углу аннотированного кадра (annotation.py):
    - при пустом списке замеров возвращает None;
    - с ArUco: сумма area_cm2 (если задана у всех) или пересчёт по total_area_px -> '{cm2:.1f} см²';
    - без ArUco: '{round(total_area_px)} px'.
    """
    items = list(measurements or [])
    if not items:
        return None

    px_values = [_get_meas_field(item, "area_px") for item in items]
    if all(v is None for v in px_values):
        return None
    total_area_px = sum(float(v) for v in px_values if v is not None)

    if (
        aruco_area_px is not None
        and aruco_size_mm is not None
        and float(aruco_area_px) > 0
        and float(aruco_size_mm) > 0
    ):
        cm2_values = [_get_meas_field(item, "area_cm2") for item in items]
        if all(v is not None for v in cm2_values):
            total_cm2 = sum(float(v) for v in cm2_values if v is not None)
        else:
            scale = (float(aruco_size_mm) / 10.0) ** 2
            total_cm2 = total_area_px * scale / float(aruco_area_px)
        return _format_cm2(total_cm2)

    return f"{round(total_area_px)} px"
