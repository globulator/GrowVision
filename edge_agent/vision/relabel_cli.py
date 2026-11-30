"""Лёгкий CLI-entrypoint для реальной CV-переразметки снимков через VisionPipeline."""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from edge_agent.vision.calibration import (
    build_default_cv_weights_state,
    normalize_cv_weights_state,
)
from edge_agent.vision.pipeline import VisionPipeline


def _parse_weights_arg(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.startswith("{"):
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    p = Path(text)
    if p.is_file():
        parsed = json.loads(p.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    parsed = json.loads(text)
    return parsed if isinstance(parsed, dict) else None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Переразметка кадра растений через VisionPipeline."
    )
    parser.add_argument("--raw-path", type=str, default=None, help="Путь к raw-снимку")
    parser.add_argument(
        "--out-path", type=str, default=None, help="Путь для сохранения ann-снимка"
    )
    parser.add_argument(
        "--weights-json",
        type=str,
        default=None,
        help="JSON-строка или путь к файлу с весами CV",
    )
    parser.add_argument(
        "--weights-path",
        type=str,
        default=None,
        help="Путь к персистентному файлу cv_weights.json",
    )
    parser.add_argument(
        "--model-path", type=str, default=None, help="Путь к ONNX-модели"
    )
    parser.add_argument("--plant-count", type=int, default=None)
    parser.add_argument("--area-direction", type=str, default=None)
    parser.add_argument("--area-value", type=float, default=None)
    parser.add_argument("--inst-name", type=str, default=None)
    parser.add_argument("--culture-name", type=str, default=None)
    parser.add_argument("--camera-name", type=str, default=None)
    parser.add_argument("--captured-at", type=str, default=None)
    parser.add_argument("--aruco-size-mm", type=float, default=None)
    parser.add_argument("--segmentation-mode", type=str, default=None)
    parser.add_argument("--feedback-applied", action="store_true")
    parser.add_argument("--persist", action="store_true")
    return parser


def run_relabel_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Выполняет переразметку по словарю параметров и возвращает JSON-совместимый результат."""
    raw_path = payload.get("raw_path")
    out_path = payload.get("out_path")
    image_b64 = payload.get("image_base64")

    if raw_path:
        src_path = Path(str(raw_path))
        if not src_path.is_file():
            raise FileNotFoundError(f"Файл изображения не найден: {src_path}")
        image_input: bytes | Path = src_path
    elif image_b64:
        image_input = base64.b64decode(str(image_b64))
    else:
        raise ValueError("Не указан raw_path или image_base64")

    weights_path_raw = payload.get("weights_path")
    weights_path = Path(str(weights_path_raw)) if weights_path_raw else None
    model_path_raw = payload.get("model_path")
    model_path = Path(str(model_path_raw)) if model_path_raw else None

    persist = (
        bool(payload.get("persist", True))
        if weights_path is not None
        else bool(payload.get("persist", False))
    )
    weights_state = (
        payload.get("weights_state")
        or payload.get("cv_weights")
        or payload.get("weights")
    )

    isolated_weights_state: dict[str, Any] | None = None
    if weights_path is None and not persist:
        # Не читаем локальный cv_weights.json в репозитории при одноразовом перерасчёте без --weights-path/--persist
        isolated_weights_state = (
            normalize_cv_weights_state(weights_state)
            if isinstance(weights_state, dict)
            else build_default_cv_weights_state()
        )

    pipeline = VisionPipeline(
        model_path=model_path,
        mock_mode=False,
        weights_path=weights_path,
        cv_weights=isolated_weights_state,
    )

    annotated_bytes, aruco_area, measurements, updated_state = pipeline.relabel_capture(
        image_input,
        plant_count=payload.get("plant_count"),
        area_direction=payload.get("area_direction"),
        area_value=payload.get("area_value"),
        weights_state=(
            isolated_weights_state
            if isolated_weights_state is not None
            else (weights_state if isinstance(weights_state, dict) else None)
        ),
        feedback_already_applied=bool(payload.get("feedback_already_applied", False)),
        inst_name=payload.get("inst_name"),
        culture_name=payload.get("culture_name"),
        camera_name=payload.get("camera_name"),
        captured_at=payload.get("captured_at"),
        aruco_size_mm=payload.get("aruco_size_mm"),
        segmentation_mode=str(payload.get("segmentation_mode") or "auto"),
        persist=persist,
    )

    if out_path:
        dest = Path(str(out_path))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(annotated_bytes)

    total_area_px = round(sum(float(m.area_px) for m in measurements), 2)
    cm2_values = [float(m.area_cm2) for m in measurements if m.area_cm2 is not None]
    total_area_cm2 = round(sum(cm2_values), 2) if cm2_values else None

    result: dict[str, Any] = {
        "ok": True,
        "out_path": str(out_path) if out_path else None,
        "aruco_area_px": aruco_area,
        "plants_count": len(measurements),
        "total_area_px": total_area_px,
        "total_area_cm2": total_area_cm2,
        "measurements": [m.model_dump() for m in measurements],
        "weights_state": updated_state,
        "weights": updated_state.get("weights", {}),
    }
    if not out_path:
        result["annotated_base64"] = base64.b64encode(annotated_bytes).decode("ascii")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    payload: dict[str, Any] = {}
    if not args.raw_path and sys.stdin is not None and not sys.stdin.isatty():
        stdin_text = sys.stdin.read().strip()
        if stdin_text:
            parsed_stdin = json.loads(stdin_text)
            if isinstance(parsed_stdin, dict):
                payload.update(parsed_stdin)

    cli_overrides: dict[str, Any] = {
        "raw_path": args.raw_path,
        "out_path": args.out_path,
        "weights_path": args.weights_path,
        "model_path": args.model_path,
        "plant_count": args.plant_count,
        "area_direction": args.area_direction,
        "area_value": args.area_value,
        "inst_name": args.inst_name,
        "culture_name": args.culture_name,
        "camera_name": args.camera_name,
        "captured_at": args.captured_at,
        "aruco_size_mm": args.aruco_size_mm,
        "segmentation_mode": args.segmentation_mode,
    }
    for key, val in cli_overrides.items():
        if val is not None:
            payload[key] = val

    if args.weights_json is not None:
        payload["weights_state"] = _parse_weights_arg(args.weights_json)
    if args.feedback_applied:
        payload["feedback_already_applied"] = True
    if args.persist:
        payload["persist"] = True

    try:
        result = run_relabel_from_payload(payload)
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 0
    except Exception as exc:  # noqa: BLE001
        sys.stdout.write(
            json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) + "\n"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
