"""Общие функции калибровки и адаптации весов CV-сегментации (чистый stdlib)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_CV_WEIGHTS: dict[str, int | float] = {
    "h_min": 30,
    "h_max": 85,
    "s_min": 80,
    "v_min": 60,
    "onnx_threshold": 0.5,
    "min_area_factor": 1.0,
    "merge_distance_px": 9,
    "watershed_factor": 0.0,
}

MAX_FEEDBACK_HISTORY = 100


def _clamp_int(val: Any, low: int, high: int, default: int) -> int:
    if isinstance(val, bool):
        return default
    try:
        num = round(float(val))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def _clamp_float(
    val: Any, low: float, high: float, default: float, digits: int = 4
) -> float:
    if isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    clamped = max(low, min(high, num))
    return round(clamped, digits)


def get_default_cv_weights() -> dict[str, int | float]:
    """Возвращает копию заводских весов CV-сегментации."""
    return dict(DEFAULT_CV_WEIGHTS)


def _normalize_weights_dict(
    raw_weights: dict[str, Any] | None,
) -> dict[str, int | float]:
    src = raw_weights if isinstance(raw_weights, dict) else {}
    h_min = _clamp_int(src.get("h_min"), 0, 179, int(DEFAULT_CV_WEIGHTS["h_min"]))
    h_max = _clamp_int(src.get("h_max"), 0, 179, int(DEFAULT_CV_WEIGHTS["h_max"]))
    h_max = max(h_max, h_min)

    s_min = _clamp_int(src.get("s_min"), 0, 255, int(DEFAULT_CV_WEIGHTS["s_min"]))
    v_min = _clamp_int(src.get("v_min"), 0, 255, int(DEFAULT_CV_WEIGHTS["v_min"]))
    onnx_threshold = _clamp_float(
        src.get("onnx_threshold"),
        0.05,
        0.95,
        float(DEFAULT_CV_WEIGHTS["onnx_threshold"]),
    )
    min_area_factor = _clamp_float(
        src.get("min_area_factor"),
        0.1,
        5.0,
        float(DEFAULT_CV_WEIGHTS["min_area_factor"]),
    )
    merge_distance_px = _clamp_int(
        src.get("merge_distance_px"),
        1,
        31,
        int(DEFAULT_CV_WEIGHTS["merge_distance_px"]),
    )
    watershed_factor = _clamp_float(
        src.get("watershed_factor"),
        0.0,
        0.9,
        float(DEFAULT_CV_WEIGHTS["watershed_factor"]),
    )
    return {
        "h_min": h_min,
        "h_max": h_max,
        "s_min": s_min,
        "v_min": v_min,
        "onnx_threshold": onnx_threshold,
        "min_area_factor": min_area_factor,
        "merge_distance_px": merge_distance_px,
        "watershed_factor": watershed_factor,
    }


def normalize_cv_weights_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Нормализует полное состояние весов CV-сегментации и клампит диапазоны."""
    if not isinstance(raw, dict):
        return reset_cv_weights_state()

    if isinstance(raw.get("weights"), dict):
        raw_weights = raw["weights"]
    elif any(k in raw for k in DEFAULT_CV_WEIGHTS):
        raw_weights = raw
    else:
        raw_weights = {}

    weights = _normalize_weights_dict(raw_weights)
    correction_count = _clamp_int(raw.get("correction_count"), 0, 1_000_000_000, 0)

    raw_history = raw.get("feedback_history")
    history: list[dict[str, Any]] = []
    if isinstance(raw_history, list):
        for item in raw_history:
            if isinstance(item, dict):
                history.append(dict(item))
    if len(history) > MAX_FEEDBACK_HISTORY:
        history = history[-MAX_FEEDBACK_HISTORY:]

    raw_updated = raw.get("updated_at")
    updated_at = (
        str(raw_updated).strip()
        if isinstance(raw_updated, str) and raw_updated.strip()
        else None
    )

    return {
        "weights": weights,
        "correction_count": correction_count,
        "feedback_history": history,
        "updated_at": updated_at,
    }


def reset_cv_weights_state() -> dict[str, Any]:
    """Возвращает сброшенное состояние с заводскими весами."""
    return {
        "weights": get_default_cv_weights(),
        "correction_count": 0,
        "feedback_history": [],
        "updated_at": None,
    }


def is_weights_customized(state: dict[str, Any]) -> bool:
    """Возвращает True, если хотя бы один вес отличается от заводского значения."""
    norm = normalize_cv_weights_state(state)
    weights = norm["weights"]
    for key, default_val in DEFAULT_CV_WEIGHTS.items():
        cur_val = weights.get(key, default_val)
        if isinstance(default_val, float):
            if abs(float(cur_val) - default_val) > 1e-6:
                return True
        elif int(cur_val) != int(default_val):
            return True
    return False


def build_cv_weights_status(state: dict[str, Any]) -> dict[str, Any]:
    """Формирует публичный статус калибровки CV-весов."""
    norm = normalize_cv_weights_state(state)
    return {
        "is_customized": is_weights_customized(norm),
        "correction_count": norm["correction_count"],
        "weights": dict(norm["weights"]),
        "defaults": get_default_cv_weights(),
        "updated_at": norm["updated_at"],
        "history_count": len(norm["feedback_history"]),
    }


def apply_relabel_feedback(
    state: dict[str, Any],
    *,
    detected_count: int,
    detected_area_px: float,
    plant_count: int | None = None,
    area_direction: str | None = None,
    area_value: float | None = None,
    capture_id: int | None = None,
) -> dict[str, Any]:
    """Корректирует CV-веса на основе ручной обратной связи пользователя."""
    norm = normalize_cv_weights_state(state)
    weights = dict(norm["weights"])

    h_min = int(weights["h_min"])
    h_max = int(weights["h_max"])
    s_min = int(weights["s_min"])
    v_min = int(weights["v_min"])
    onnx_threshold = float(weights["onnx_threshold"])
    min_area_factor = float(weights["min_area_factor"])
    merge_distance_px = int(weights["merge_distance_px"])
    watershed_factor = float(weights["watershed_factor"])

    if plant_count is not None:
        expected = max(0, int(plant_count))
        detected = max(0, int(detected_count))
        if expected > detected:
            min_area_factor -= 0.15
            merge_distance_px -= 2
            if watershed_factor <= 0.001:
                watershed_factor = 0.35
            else:
                watershed_factor = min(0.75, watershed_factor + 0.08)
        elif expected < detected:
            min_area_factor += 0.2
            merge_distance_px += 2
            watershed_factor = (
                0.0 if watershed_factor <= 0.1 else watershed_factor - 0.1
            )

    effective_direction: str | None = None
    if area_direction in ("larger", "smaller"):
        effective_direction = area_direction
    elif area_value is not None:
        if float(area_value) > float(detected_area_px):
            effective_direction = "larger"
        elif float(area_value) < float(detected_area_px):
            effective_direction = "smaller"

    if effective_direction == "larger":
        h_min -= 3
        h_max += 3
        s_min -= 10
        v_min -= 10
        onnx_threshold -= 0.05
    elif effective_direction == "smaller":
        h_min += 3
        h_max -= 3
        if h_min > h_max:
            mid = (h_min + h_max) // 2
            h_min = mid
            h_max = mid
        s_min += 10
        v_min += 10
        onnx_threshold += 0.05

    now_str = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    history = list(norm["feedback_history"])
    history.append(
        {
            "timestamp": now_str,
            "capture_id": capture_id,
            "expected_count": plant_count,
            "detected_count": int(detected_count),
            "area_direction": area_direction or effective_direction,
            "area_value": area_value,
        }
    )
    if len(history) > MAX_FEEDBACK_HISTORY:
        history = history[-MAX_FEEDBACK_HISTORY:]

    updated_raw = {
        "weights": {
            "h_min": h_min,
            "h_max": h_max,
            "s_min": s_min,
            "v_min": v_min,
            "onnx_threshold": onnx_threshold,
            "min_area_factor": min_area_factor,
            "merge_distance_px": merge_distance_px,
            "watershed_factor": watershed_factor,
        },
        "correction_count": int(norm["correction_count"]) + 1,
        "feedback_history": history,
        "updated_at": now_str,
    }
    return normalize_cv_weights_state(updated_raw)


def load_cv_weights_file(path: Path) -> dict[str, Any]:
    """Читает состояние CV-весов из JSON-файла, при отсутствии/ошибке возвращает дефолт."""
    try:
        if not path.is_file():
            return reset_cv_weights_state()
        raw = json.loads(path.read_text(encoding="utf-8"))
        return normalize_cv_weights_state(raw)
    except Exception:  # noqa: BLE001
        return reset_cv_weights_state()


def save_cv_weights_file(path: Path, state: dict[str, Any]) -> dict[str, Any]:
    """Нормализует и сохраняет состояние CV-весов в JSON-файл."""
    norm = normalize_cv_weights_state(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(norm, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return norm
