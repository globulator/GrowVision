from __future__ import annotations

import copy
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import edge_agent.vision as _v

DEFAULT_CV_WEIGHTS_PATH = Path(__file__).resolve().parent / "cv_weights.json"

_FALLBACK_DEFAULT_CV_WEIGHTS: dict[str, Any] = {
    "h_min": 30,
    "h_max": 85,
    "s_min": 80,
    "v_min": 60,
    "onnx_threshold": 0.5,
    "min_area_factor": 1.0,
    "merge_distance_px": 9,
    "watershed_factor": 0.0,
}

try:
    import shared.cv_calibration as _shared_cal  # type: ignore[import-not-found]

    DEFAULT_CV_WEIGHTS: dict[str, Any] = {
        **_FALLBACK_DEFAULT_CV_WEIGHTS,
        **dict(getattr(_shared_cal, "DEFAULT_CV_WEIGHTS", {})),
    }
except ImportError:
    _shared_cal = None  # type: ignore[assignment]
    DEFAULT_CV_WEIGHTS = dict(_FALLBACK_DEFAULT_CV_WEIGHTS)


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        parsed = round(float(val))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    if math.isnan(parsed):
        return default
    return round(max(lo, min(hi, parsed)), 4)


def normalize_cv_weights(raw_weights: dict[str, Any] | None = None) -> dict[str, Any]:
    """Нормализует словарь весов CV к допустимым типам и диапазонам."""
    src = raw_weights if isinstance(raw_weights, dict) else {}
    h_min = _clamp_int(src.get("h_min"), int(DEFAULT_CV_WEIGHTS["h_min"]), 0, 179)
    h_max = _clamp_int(src.get("h_max"), int(DEFAULT_CV_WEIGHTS["h_max"]), 0, 179)
    h_max = max(h_max, h_min)

    return {
        "h_min": h_min,
        "h_max": h_max,
        "s_min": _clamp_int(src.get("s_min"), int(DEFAULT_CV_WEIGHTS["s_min"]), 0, 255),
        "v_min": _clamp_int(src.get("v_min"), int(DEFAULT_CV_WEIGHTS["v_min"]), 0, 255),
        "onnx_threshold": _clamp_float(
            src.get("onnx_threshold"),
            float(DEFAULT_CV_WEIGHTS["onnx_threshold"]),
            0.05,
            0.95,
        ),
        "min_area_factor": _clamp_float(
            src.get("min_area_factor"),
            float(DEFAULT_CV_WEIGHTS["min_area_factor"]),
            0.1,
            10.0,
        ),
        "merge_distance_px": _clamp_int(
            src.get("merge_distance_px"),
            int(DEFAULT_CV_WEIGHTS["merge_distance_px"]),
            1,
            51,
        ),
        "watershed_factor": _clamp_float(
            src.get("watershed_factor"),
            float(DEFAULT_CV_WEIGHTS["watershed_factor"]),
            0.0,
            0.95,
        ),
    }


def build_default_cv_weights_state() -> dict[str, Any]:
    """Возвращает заводское состояние калибровки весов CV."""
    return {
        "weights": dict(DEFAULT_CV_WEIGHTS),
        "correction_count": 0,
        "feedback_history": [],
        "updated_at": None,
    }


def normalize_cv_weights_state(
    raw_state: dict[str, Any] | None,
    base_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Приводит произвольный payload (full state, cv_weights или плоский dict) к каноническому состоянию."""
    base = (
        copy.deepcopy(base_state)
        if isinstance(base_state, dict) and "weights" in base_state
        else build_default_cv_weights_state()
    )
    if not isinstance(raw_state, dict) or not raw_state:
        base["weights"] = normalize_cv_weights(base.get("weights"))
        return base

    # Поддержка обёртки {"cv_weights": ...}
    if "cv_weights" in raw_state and isinstance(raw_state["cv_weights"], dict):
        raw_state = raw_state["cv_weights"]

    if "weights" in raw_state and isinstance(raw_state["weights"], dict):
        merged_weights = {**base.get("weights", {}), **raw_state["weights"]}
        weights = normalize_cv_weights(merged_weights)
        try:
            correction_count = max(0, int(raw_state.get("correction_count", 0) or 0))
        except (TypeError, ValueError):
            correction_count = 0
        history = raw_state.get("feedback_history")
        feedback_history = list(history) if isinstance(history, list) else []
        updated_at = raw_state.get("updated_at")
        return {
            "weights": weights,
            "correction_count": correction_count,
            "feedback_history": feedback_history,
            "updated_at": str(updated_at) if updated_at is not None else None,
        }

    # Плоский словарь весов (например {"s_min": 100, "watershed_factor": 0.4})
    merged_weights = {**base.get("weights", {}), **raw_state}
    weights = normalize_cv_weights(merged_weights)
    try:
        correction_count = max(
            0,
            int(
                raw_state.get("correction_count", base.get("correction_count", 0)) or 0
            ),
        )
    except (TypeError, ValueError):
        correction_count = int(base.get("correction_count", 0) or 0)

    return {
        "weights": weights,
        "correction_count": correction_count,
        "feedback_history": list(base.get("feedback_history", [])),
        "updated_at": base.get("updated_at")
        or datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


def is_cv_weights_customized(state: dict[str, Any] | None) -> bool:
    """Возвращает True, если веса отличаются от заводских или есть поправки."""
    if not isinstance(state, dict):
        return False
    norm = normalize_cv_weights_state(state)
    if int(norm.get("correction_count", 0) or 0) > 0:
        return True
    weights = norm.get("weights", {})
    for key, def_val in DEFAULT_CV_WEIGHTS.items():
        cur_val = weights.get(key, def_val)
        if isinstance(def_val, float):
            if abs(float(cur_val) - float(def_val)) > 1e-6:
                return True
        elif int(cur_val) != int(def_val):
            return True
    return False


def load_cv_weights_state(path: Path | str | None) -> dict[str, Any]:
    """Загружает состояние калибровки CV из JSON-файла, при ошибке возвращает заводское."""
    if path is None:
        return build_default_cv_weights_state()
    target = Path(path)
    if not target.is_file():
        return build_default_cv_weights_state()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return normalize_cv_weights_state(raw)
    except Exception as exc:  # noqa: BLE001
        _v.logger.warning(f"Не удалось прочитать веса CV из {target}: {exc}")
        return build_default_cv_weights_state()


def save_cv_weights_state(path: Path | str | None, state: dict[str, Any]) -> None:
    """Сохраняет состояние калибровки CV в JSON-файл."""
    if path is None:
        return
    target = Path(path)
    norm = normalize_cv_weights_state(state)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_suffix(target.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(norm, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp_path.replace(target)
    except Exception as exc:  # noqa: BLE001
        _v.logger.warning(f"Не удалось сохранить веса CV в {target}: {exc}")


def _normalize_area_direction(direction: str | None) -> str | None:
    if not direction:
        return None
    norm = str(direction).strip().lower()
    if norm in (
        "increase",
        "larger",
        "bigger",
        "more",
        "too_small",
        "under",
        "expand",
        "+",
        "up",
    ):
        return "increase"
    if norm in (
        "decrease",
        "smaller",
        "less",
        "too_large",
        "over",
        "shrink",
        "-",
        "down",
    ):
        return "decrease"
    return None


def apply_cv_feedback(
    state: dict[str, Any] | None,
    *,
    plant_count: int | None = None,
    area_direction: str | None = None,
    area_value: float | None = None,
    detected_count: int | None = None,
    detected_area_px: float | None = None,
    detected_area_cm2: float | None = None,
) -> dict[str, Any]:
    """Обновляет веса CV на основании пользовательской поправки."""
    cur_state = normalize_cv_weights_state(state)
    w = dict(cur_state["weights"])
    changed = False

    # 1. Поправка по количеству кустов
    if plant_count is not None and plant_count >= 0:
        if detected_count is not None:
            if detected_count < plant_count:
                # Кусты слиплись или не прошли порог -> усиливаем watershed, уменьшаем merge и пороги
                cur_ws = float(w["watershed_factor"])
                w["watershed_factor"] = max(0.35, min(0.85, cur_ws + 0.25))
                w["merge_distance_px"] = max(1, int(w["merge_distance_px"]) - 2)
                w["min_area_factor"] = max(0.25, float(w["min_area_factor"]) * 0.8)
                w["s_min"] = max(20, int(w["s_min"]) - 8)
                w["v_min"] = max(20, int(w["v_min"]) - 6)
                w["onnx_threshold"] = max(0.2, float(w["onnx_threshold"]) - 0.05)
                changed = True
            elif detected_count > plant_count:
                # Лишний шум или разорванные фрагменты -> повышаем порог площади и насыщенности
                w["min_area_factor"] = min(5.0, float(w["min_area_factor"]) * 1.25)
                w["s_min"] = min(200, int(w["s_min"]) + 8)
                w["v_min"] = min(200, int(w["v_min"]) + 6)
                w["onnx_threshold"] = min(0.85, float(w["onnx_threshold"]) + 0.05)
                if float(w["watershed_factor"]) > 0.0:
                    w["watershed_factor"] = max(
                        0.0, float(w["watershed_factor"]) - 0.15
                    )
                else:
                    w["merge_distance_px"] = min(25, int(w["merge_distance_px"]) + 2)
                changed = True
        elif plant_count > 1 and float(w["watershed_factor"]) <= 0.0:
            w["watershed_factor"] = 0.35
            changed = True

    # 2. Поправка по площади
    norm_dir = _normalize_area_direction(area_direction)
    if norm_dir is None and area_value is not None and area_value > 0:
        ref = (
            detected_area_cm2
            if detected_area_cm2 is not None and detected_area_cm2 > 0
            else detected_area_px
        )
        if ref is not None and ref > 0:
            if area_value > ref * 1.05:
                norm_dir = "increase"
            elif area_value < ref * 0.95:
                norm_dir = "decrease"

    if norm_dir == "increase":
        w["onnx_threshold"] = max(0.15, float(w["onnx_threshold"]) - 0.06)
        w["s_min"] = max(15, int(w["s_min"]) - 10)
        w["v_min"] = max(15, int(w["v_min"]) - 10)
        w["h_min"] = max(10, int(w["h_min"]) - 2)
        w["h_max"] = min(105, int(w["h_max"]) + 2)
        w["merge_distance_px"] = min(25, int(w["merge_distance_px"]) + 2)
        changed = True
    elif norm_dir == "decrease":
        w["onnx_threshold"] = min(0.85, float(w["onnx_threshold"]) + 0.06)
        w["s_min"] = min(200, int(w["s_min"]) + 10)
        w["v_min"] = min(200, int(w["v_min"]) + 10)
        w["h_min"] = min(int(w["h_max"]) - 5, int(w["h_min"]) + 2)
        w["h_max"] = max(int(w["h_min"]) + 5, int(w["h_max"]) - 2)
        changed = True

    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    history = list(cur_state.get("feedback_history", []))
    correction_count = int(cur_state.get("correction_count", 0) or 0)

    if (
        changed
        or plant_count is not None
        or norm_dir is not None
        or area_value is not None
    ):
        correction_count += 1
        history.append(
            {
                "timestamp": now_iso,
                "plant_count": plant_count,
                "area_direction": area_direction,
                "area_value": area_value,
                "detected_count": detected_count,
            }
        )
        # Ограничиваем историю разумным размером, чтобы JSON не раздувался
        if len(history) > 100:
            history = history[-100:]

    return {
        "weights": normalize_cv_weights(w),
        "correction_count": correction_count,
        "feedback_history": history,
        "updated_at": now_iso,
    }
