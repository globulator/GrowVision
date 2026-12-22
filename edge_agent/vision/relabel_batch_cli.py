"""Пакетная переразметка кадров с однократной инициализацией VisionPipeline (для массового пересчёта ArUco)."""

from __future__ import annotations

import argparse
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


def run_relabel_batch(payload: dict[str, Any]) -> dict[str, Any]:
    """Пересчитывает список кадров одним экземпляром VisionPipeline без изменения весов CV."""
    items = payload.get("items")
    if not isinstance(items, list):
        raise ValueError("Ожидается список items")  # noqa: TRY004

    model_path_raw = payload.get("model_path")
    model_path = Path(str(model_path_raw)) if model_path_raw else None
    weights_state_raw = (
        payload.get("weights_state")
        or payload.get("cv_weights")
        or payload.get("weights")
    )
    isolated_state = (
        normalize_cv_weights_state(weights_state_raw)
        if isinstance(weights_state_raw, dict)
        else build_default_cv_weights_state()
    )

    from edge_agent.vision import pipeline as pipeline_mod

    v_mod = getattr(pipeline_mod, "_v", None)
    if v_mod is not None and not getattr(v_mod, "CV2_AVAILABLE", False):
        raise RuntimeError("OpenCV недоступен в окружении edge_agent")

    pipeline = VisionPipeline(
        model_path=model_path,
        mock_mode=False,
        weights_path=None,
        cv_weights=isolated_state,
    )

    results: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        cap_id = item.get("capture_id")
        raw_path_str = item.get("raw_path")
        out_path_str = item.get("out_path")
        if not raw_path_str or not out_path_str:
            results.append(
                {
                    "capture_id": cap_id,
                    "ok": False,
                    "error": "Не указан raw_path или out_path",
                }
            )
            continue
        try:
            src_path = Path(str(raw_path_str))
            if not src_path.is_file():
                results.append(
                    {
                        "capture_id": cap_id,
                        "ok": False,
                        "error": f"Файл не найден: {src_path}",
                    }
                )
                continue
            annotated_bytes, aruco_area, measurements, _ = pipeline.relabel_capture(
                src_path,
                plant_count=None,
                area_direction=None,
                area_value=None,
                weights_state=isolated_state,
                feedback_already_applied=True,
                inst_name=item.get("inst_name"),
                culture_name=item.get("culture_name"),
                camera_name=item.get("camera_name"),
                captured_at=item.get("captured_at"),
                aruco_size_mm=item.get("aruco_size_mm"),
                segmentation_mode=str(item.get("segmentation_mode") or "auto"),
                persist=False,
            )
            if not annotated_bytes:
                raise RuntimeError("Пустой результат аннотации кадра")
            dest = Path(str(out_path_str))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(annotated_bytes)
            results.append(
                {
                    "capture_id": cap_id,
                    "ok": True,
                    "out_path": str(dest),
                    "aruco_area_px": aruco_area,
                    "measurements": [
                        m.model_dump() if hasattr(m, "model_dump") else dict(m)
                        for m in measurements
                    ],
                }
            )
        except Exception as exc:  # noqa: BLE001
            results.append(
                {
                    "capture_id": cap_id,
                    "ok": False,
                    "error": str(exc),
                }
            )

    return {"ok": True, "results": results}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Пакетный пересчёт ArUco/разметки кадров GrowVision"
    )
    parser.add_argument(
        "--payload-json",
        dest="payload_json",
        required=True,
        help="Путь к JSON-файлу с параметрами пакета",
    )
    args = parser.parse_args(argv)
    payload_path = Path(args.payload_json)
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    out = run_relabel_batch(payload)
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
