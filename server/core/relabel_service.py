"""Сервис переразметки снимка с пересчётом замеров и адаптацией CV-весов."""

from __future__ import annotations

import contextlib
import importlib.util
import inspect
import io
import json
import math
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException, status
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy.orm import Session

from server.api import edge as edge_api
from server.api.deps import format_utc_z
from server.core.area import calculate_capture_area_display
from server.core.cv_calibration_service import (
    get_cv_weights_state,
    save_cv_weights_state,
)
from server.core.rgb import (
    build_versioned_media_url,
    resolve_capture_display_rel_path,
    resolve_media_abs_path,
)
from server.db.models import (
    Capture,
    EdgeCommand,
    Installation,
    PlantMeasurement,
    SystemSetting,
)
from shared.cv_calibration import apply_relabel_feedback, build_cv_weights_status
from shared.logger import get_logger

logger = get_logger("server.relabel")

REPO_ROOT = Path(__file__).resolve().parents[2]
EDGE_VENV_PYTHON = REPO_ROOT / "edge_agent" / ".venv" / "bin" / "python"
RELABEL_CLI_PATH = REPO_ROOT / "edge_agent" / "vision" / "relabel_cli.py"

CANDIDATE_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)


def _load_font(size: int = 16) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for font_path in CANDIDATE_FONTS:
        if Path(font_path).is_file():
            with contextlib.suppress(Exception):
                return ImageFont.truetype(font_path, size)
    return ImageFont.load_default()


def _measurement_to_dict(m: Any) -> dict[str, Any]:
    if isinstance(m, dict):
        return {
            "plant_index": int(m.get("plant_index", 0)),
            "area_px": max(0.0, float(m.get("area_px", 0.0))),
            "width_px": float(m["width_px"]) if m.get("width_px") is not None else None,
            "height_px": float(m["height_px"])
            if m.get("height_px") is not None
            else None,
            "width_mm": float(m["width_mm"]) if m.get("width_mm") is not None else None,
            "height_mm": float(m["height_mm"])
            if m.get("height_mm") is not None
            else None,
            "area_cm2": float(m["area_cm2"]) if m.get("area_cm2") is not None else None,
        }
    return {
        "plant_index": int(getattr(m, "plant_index", 0)),
        "area_px": max(0.0, float(getattr(m, "area_px", 0.0))),
        "width_px": float(m.width_px)
        if getattr(m, "width_px", None) is not None
        else None,
        "height_px": float(m.height_px)
        if getattr(m, "height_px", None) is not None
        else None,
        "width_mm": float(m.width_mm)
        if getattr(m, "width_mm", None) is not None
        else None,
        "height_mm": float(m.height_mm)
        if getattr(m, "height_mm", None) is not None
        else None,
        "area_cm2": float(m.area_cm2)
        if getattr(m, "area_cm2", None) is not None
        else None,
    }


def _has_inprocess_cv2() -> bool:
    """Проверяет, доступны ли cv2 и numpy в текущем интерпретаторе."""
    try:
        return (
            importlib.util.find_spec("cv2") is not None
            and importlib.util.find_spec("numpy") is not None
        )
    except (ImportError, ValueError):
        return False


def _try_inprocess_vision_relabel(
    *,
    raw_bytes: bytes,
    weights_state: dict[str, Any],
    plant_count: int | None = None,
    area_direction: str | None = None,
    area_value: float | None = None,
    aruco_size_mm: float | None,
    inst_name: str | None,
    culture_name: str | None,
    camera_name: str | None,
    captured_at: str | None,
    segmentation_mode: str,
) -> tuple[
    bytes | None, list[dict[str, Any]] | None, float | None, dict[str, Any] | None
]:
    """Пробует запустить VisionPipeline напрямую, если в текущем Python есть cv2."""
    if not _has_inprocess_cv2():
        return None, None, None, None

    try:
        from edge_agent.vision.pipeline import VisionPipeline

        weights = weights_state.get("weights", {})
        init_params = inspect.signature(VisionPipeline.__init__).parameters
        kwargs: dict[str, Any] = {}
        if "cv_weights" in init_params:
            kwargs["cv_weights"] = weights
        elif "weights" in init_params:
            kwargs["weights"] = weights
        if "mock_mode" in init_params:
            kwargs["mock_mode"] = False
        pipeline = VisionPipeline(**kwargs)
        if hasattr(pipeline, "set_weights_state"):
            pipeline.set_weights_state(weights_state, persist=False)
        elif hasattr(pipeline, "set_cv_weights"):
            pipeline.set_cv_weights(weights)

        if hasattr(pipeline, "relabel_capture"):
            rel_params = inspect.signature(pipeline.relabel_capture).parameters
            rel_kwargs: dict[str, Any] = {
                "plant_count": plant_count,
                "area_direction": area_direction,
                "area_value": area_value,
                "weights_state": weights_state,
                "feedback_already_applied": True,
                "inst_name": inst_name,
                "culture_name": culture_name,
                "camera_name": camera_name,
                "captured_at": captured_at,
                "aruco_size_mm": aruco_size_mm,
                "segmentation_mode": segmentation_mode,
                "persist": False,
            }
            if not any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in rel_params.values()
            ):
                rel_kwargs = {k: v for k, v in rel_kwargs.items() if k in rel_params}
            annotated_bytes, aruco_area, measurements, updated_state = (
                pipeline.relabel_capture(raw_bytes, **rel_kwargs)
            )
            if annotated_bytes:
                return (
                    bytes(annotated_bytes),
                    [_measurement_to_dict(m) for m in (measurements or [])],
                    float(aruco_area) if aruco_area is not None else None,
                    updated_state if isinstance(updated_state, dict) else None,
                )

        proc_params = inspect.signature(pipeline.process_capture).parameters
        proc_kwargs: dict[str, Any] = {
            "inst_name": inst_name,
            "culture_name": culture_name,
            "camera_name": camera_name,
            "captured_at": captured_at,
            "aruco_size_mm": aruco_size_mm,
            "segmentation_mode": segmentation_mode,
        }
        if "cv_weights" in proc_params:
            proc_kwargs["cv_weights"] = weights
        annotated_bytes, aruco_area, measurements = pipeline.process_capture(
            raw_bytes,
            **proc_kwargs,
        )
        if annotated_bytes:
            return (
                bytes(annotated_bytes),
                [_measurement_to_dict(m) for m in (measurements or [])],
                float(aruco_area) if aruco_area is not None else None,
                None,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("In-process VisionPipeline relabel недоступен: %s", exc)
    return None, None, None, None


def _try_cli_vision_relabel(
    *,
    raw_path: Path,
    weights_state: dict[str, Any],
    plant_count: int | None = None,
    area_direction: str | None = None,
    area_value: float | None = None,
    aruco_size_mm: float | None,
    inst_name: str | None,
    culture_name: str | None,
    camera_name: str | None,
    captured_at: str | None,
    segmentation_mode: str,
) -> tuple[
    bytes | None, list[dict[str, Any]] | None, float | None, dict[str, Any] | None
]:
    """Пробует запустить edge_agent/.venv/bin/python -m edge_agent.vision.relabel_cli."""
    if not EDGE_VENV_PYTHON.is_file() or not RELABEL_CLI_PATH.is_file():
        return None, None, None, None

    try:
        with tempfile.TemporaryDirectory() as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            out_path = tmp_dir / "annotated.jpg"
            weights_path = tmp_dir / "weights.json"
            weights_path.write_text(
                json.dumps(weights_state, ensure_ascii=False),
                encoding="utf-8",
            )
            cmd = [
                str(EDGE_VENV_PYTHON),
                "-m",
                "edge_agent.vision.relabel_cli",
                "--raw-path",
                str(raw_path),
                "--out-path",
                str(out_path),
                "--weights-json",
                str(weights_path),
                "--segmentation-mode",
                segmentation_mode,
                "--feedback-applied",
            ]
            if plant_count is not None:
                cmd.extend(["--plant-count", str(plant_count)])
            if area_direction:
                cmd.extend(["--area-direction", area_direction])
            if area_value is not None:
                cmd.extend(["--area-value", str(area_value)])
            if aruco_size_mm is not None:
                cmd.extend(["--aruco-size-mm", str(aruco_size_mm)])
            if inst_name:
                cmd.extend(["--inst-name", inst_name])
            if culture_name:
                cmd.extend(["--culture-name", culture_name])
            if camera_name:
                cmd.extend(["--camera-name", camera_name])
            if captured_at:
                cmd.extend(["--captured-at", captured_at])

            proc = subprocess.run(
                cmd,
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0 or not out_path.is_file():
                logger.warning(
                    "relabel_cli завершился с кодом %s: %s",
                    proc.returncode,
                    proc.stderr.strip(),
                )
                return None, None, None, None

            annotated_bytes = out_path.read_bytes()
            if not annotated_bytes:
                return None, None, None, None

            parsed_meas: list[dict[str, Any]] | None = None
            parsed_aruco: float | None = None
            parsed_weights_state: dict[str, Any] | None = None
            stdout_txt = proc.stdout.strip()
            if stdout_txt:
                with contextlib.suppress(Exception):
                    last_line = stdout_txt.splitlines()[-1]
                    payload = json.loads(last_line)
                    if isinstance(payload, dict):
                        if isinstance(payload.get("measurements"), list):
                            parsed_meas = [
                                _measurement_to_dict(m) for m in payload["measurements"]
                            ]
                        if payload.get("aruco_area_px") is not None:
                            parsed_aruco = float(payload["aruco_area_px"])
                        if isinstance(payload.get("weights_state"), dict):
                            parsed_weights_state = payload["weights_state"]
            return annotated_bytes, parsed_meas, parsed_aruco, parsed_weights_state
    except Exception as exc:  # noqa: BLE001
        logger.warning("Ошибка запуска edge_agent.vision.relabel_cli: %s", exc)
    return None, None, None, None


def _run_vision_relabel(
    *,
    raw_path: Path,
    weights_state: dict[str, Any],
    plant_count: int | None = None,
    area_direction: str | None = None,
    area_value: float | None = None,
    aruco_size_mm: float | None = None,
    inst_name: str | None = None,
    culture_name: str | None = None,
    camera_name: str | None = None,
    captured_at: str | None = None,
    segmentation_mode: str = "auto",
) -> tuple[
    bytes | None, list[dict[str, Any]] | None, float | None, dict[str, Any] | None
]:
    """Выполняет переразметку через VisionPipeline (cv2) или relabel_cli; при отсутствии возвращает None."""
    raw_bytes = raw_path.read_bytes()
    ann_bytes, meas, aruco_area, updated_state = _try_inprocess_vision_relabel(
        raw_bytes=raw_bytes,
        weights_state=weights_state,
        plant_count=plant_count,
        area_direction=area_direction,
        area_value=area_value,
        aruco_size_mm=aruco_size_mm,
        inst_name=inst_name,
        culture_name=culture_name,
        camera_name=camera_name,
        captured_at=captured_at,
        segmentation_mode=segmentation_mode,
    )
    if ann_bytes is not None:
        return ann_bytes, meas, aruco_area, updated_state

    return _try_cli_vision_relabel(
        raw_path=raw_path,
        weights_state=weights_state,
        plant_count=plant_count,
        area_direction=area_direction,
        area_value=area_value,
        aruco_size_mm=aruco_size_mm,
        inst_name=inst_name,
        culture_name=culture_name,
        camera_name=camera_name,
        captured_at=captured_at,
        segmentation_mode=segmentation_mode,
    )


def _run_batch_vision_relabel(
    items: list[dict[str, Any]],
    *,
    weights_state: dict[str, Any],
) -> list[dict[str, Any]] | None:
    """Пакетный пересчёт ArUco/аннотации одним экземпляром VisionPipeline (in-process или relabel_batch_cli)."""
    if not items:
        return []

    # 1. Пробуем in-process только если cv2 и numpy реально доступны в текущем venv
    if _has_inprocess_cv2():
        try:
            from edge_agent.vision import pipeline as pipeline_mod

            v_mod = getattr(pipeline_mod, "_v", None)
            if v_mod is not None and not getattr(v_mod, "CV2_AVAILABLE", False):
                raise RuntimeError("OpenCV недоступен в текущем окружении")

            pipeline = pipeline_mod.VisionPipeline(
                mock_mode=False,
                weights_path=None,
                cv_weights=weights_state,
            )
            results: list[dict[str, Any]] = []
            for item in items:
                try:
                    ann_bytes, aruco_area, measurements, _ = pipeline.relabel_capture(
                        Path(item["raw_path"]),
                        plant_count=None,
                        area_direction=None,
                        area_value=None,
                        weights_state=weights_state,
                        feedback_already_applied=True,
                        inst_name=item.get("inst_name"),
                        culture_name=item.get("culture_name"),
                        camera_name=item.get("camera_name"),
                        captured_at=item.get("captured_at"),
                        aruco_size_mm=item.get("aruco_size_mm"),
                        segmentation_mode=str(item.get("segmentation_mode") or "auto"),
                        persist=False,
                    )
                    if not ann_bytes:
                        raise RuntimeError("Пустой результат аннотации")
                    dest = Path(item["out_path"])
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(ann_bytes)
                    results.append(
                        {
                            "capture_id": item["capture_id"],
                            "ok": True,
                            "out_path": str(dest),
                            "aruco_area_px": aruco_area,
                            "measurements": [
                                _measurement_to_dict(m) for m in measurements
                            ],
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    results.append(
                        {
                            "capture_id": item["capture_id"],
                            "ok": False,
                            "error": str(exc),
                        }
                    )
            return results
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "In-process batch VisionPipeline relabel недоступен: %s", exc
            )

    # 2. Fallback: edge_agent/.venv/bin/python -m edge_agent.vision.relabel_batch_cli
    batch_cli = REPO_ROOT / "edge_agent" / "vision" / "relabel_batch_cli.py"
    if not EDGE_VENV_PYTHON.is_file() or not batch_cli.is_file():
        return None

    try:
        with tempfile.TemporaryDirectory() as tmp_dir_str:
            payload_path = Path(tmp_dir_str) / "batch.json"
            payload_path.write_text(
                json.dumps(
                    {"items": items, "weights_state": weights_state},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            timeout_sec = min(600, max(60, 15 * len(items)))
            proc = subprocess.run(
                [
                    str(EDGE_VENV_PYTHON),
                    "-m",
                    "edge_agent.vision.relabel_batch_cli",
                    "--payload-json",
                    str(payload_path),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
            if proc.returncode != 0:
                logger.warning(
                    "relabel_batch_cli завершился с кодом %s: %s",
                    proc.returncode,
                    proc.stderr.strip(),
                )
                return None
            stdout_txt = proc.stdout.strip()
            if not stdout_txt:
                return None
            parsed = json.loads(stdout_txt.splitlines()[-1])
            if isinstance(parsed, dict) and isinstance(parsed.get("results"), list):
                return parsed["results"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Ошибка запуска edge_agent.vision.relabel_batch_cli: %s", exc)
    return None


def _clear_metric_fields(measurements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Сбрасывает метрические поля (мм/см²) у списка замеров."""
    out: list[dict[str, Any]] = []
    for item in measurements:
        copy_item = dict(item)
        copy_item["width_mm"] = None
        copy_item["height_mm"] = None
        copy_item["area_cm2"] = None
        out.append(copy_item)
    return out


def _build_capture_relabel_summary(
    cap: Capture,
    inst: Installation,
    media_dir: Path,
) -> dict[str, Any]:
    """Формирует компактную сводку параметров кадра после переразметки/пересчёта ArUco."""
    measurements = list(cap.plant_measurements or [])
    plants_count = len(measurements)
    total_area_px = round(sum(float(m.area_px) for m in measurements), 1)
    avg_area_px = round(total_area_px / plants_count, 1) if plants_count > 0 else 0.0

    has_aruco_marker = cap.aruco_area_px is not None and float(cap.aruco_area_px) > 0
    has_persp_cm2 = plants_count > 0 and all(
        m.area_cm2 is not None for m in measurements
    )
    has_ratio_cal = inst.aruco_size_mm is not None and float(inst.aruco_size_mm) > 0
    has_aruco = bool(has_aruco_marker and (has_persp_cm2 or has_ratio_cal))

    total_area_cm2: float | None = None
    avg_area_cm2: float | None = None
    if has_aruco:
        if plants_count == 0:
            total_area_cm2 = 0.0
            avg_area_cm2 = 0.0
        elif has_persp_cm2:
            total_area_cm2 = round(
                sum(float(m.area_cm2) for m in measurements if m.area_cm2 is not None),
                2,
            )
            avg_area_cm2 = round(total_area_cm2 / plants_count, 2)
        else:
            scale = (float(inst.aruco_size_mm) / 10.0) ** 2
            total_area_cm2 = round(total_area_px * scale / float(cap.aruco_area_px), 2)
            avg_area_cm2 = round(total_area_cm2 / plants_count, 2)

    area_display = calculate_capture_area_display(
        measurements,
        cap.aruco_area_px,
        inst.aruco_size_mm,
    )
    return {
        "capture_id": cap.id,
        "installation_id": cap.installation_id,
        "camera_id": cap.camera_id,
        "captured_at": format_utc_z(cap.captured_at),
        "raw_url": build_versioned_media_url(
            resolve_capture_display_rel_path(cap.raw_image_path, media_dir),
            media_dir,
        ),
        "annotated_url": build_versioned_media_url(cap.annotated_image_path, media_dir),
        "aruco_area_px": (
            float(cap.aruco_area_px) if cap.aruco_area_px is not None else None
        ),
        "aruco_size_mm": (
            float(inst.aruco_size_mm) if inst.aruco_size_mm is not None else None
        ),
        "plants_count": plants_count,
        "total_area_px": total_area_px,
        "avg_area_px": avg_area_px,
        "total_area_cm2": total_area_cm2,
        "avg_area_cm2": avg_area_cm2,
        "area_display": area_display,
    }


def _apply_measurements_to_capture(
    db: Session,
    cap: Capture,
    final_measurements: list[dict[str, Any]],
) -> None:
    """Полностью заменяет замеры кадра в БД."""
    cap.plant_measurements.clear()
    db.flush()
    for item in final_measurements:
        cap.plant_measurements.append(
            PlantMeasurement(
                capture_id=cap.id,
                plant_index=item["plant_index"],
                area_px=item["area_px"],
                width_px=item["width_px"],
                height_px=item["height_px"],
                width_mm=item["width_mm"],
                height_mm=item["height_mm"],
                area_cm2=item["area_cm2"],
            )
        )


def _draw_bottom_hud(
    draw: ImageDraw.ImageDraw,
    w: int,
    h: int,
    *,
    plants_count: int,
    area_str: str,
) -> None:
    """Рисует нижний HUD ('Обнаружено кустов' и 'Площадь') в стиле annotation.py."""
    scale_ref = min(w, h)
    font_size = max(13, round(scale_ref / 45.0))
    stroke_w = max(1, round(font_size / 10.0))
    main_font = _load_font(font_size)
    margin = max(12, round(scale_ref * 0.025))

    rgb_white = (255, 255, 255)
    rgb_yellow = (235, 235, 0)
    rgb_dark = (15, 15, 15)

    plants_count_str = f"Обнаружено кустов: {plants_count}"
    bbox_cnt = draw.textbbox(
        (0, 0), plants_count_str, font=main_font, stroke_width=stroke_w
    )
    th_cnt = bbox_cnt[3] - bbox_cnt[1]
    draw.text(
        (margin, h - margin - th_cnt),
        plants_count_str,
        font=main_font,
        fill=rgb_white,
        stroke_width=stroke_w,
        stroke_fill=rgb_dark,
    )

    text_area = f"Площадь: {area_str}"
    bbox_area = draw.textbbox((0, 0), text_area, font=main_font, stroke_width=stroke_w)
    tw_area = bbox_area[2] - bbox_area[0]
    th_area = bbox_area[3] - bbox_area[1]
    draw.text(
        (w - margin - tw_area, h - margin - th_area),
        text_area,
        font=main_font,
        fill=rgb_yellow,
        stroke_width=stroke_w,
        stroke_fill=rgb_dark,
    )


def _draw_top_hud(
    draw: ImageDraw.ImageDraw,
    w: int,
    h: int,
    *,
    inst_name: str | None = None,
    culture_name: str | None = None,
    camera_name: str | None = None,
    captured_at: str | None = None,
) -> None:
    """Рисует верхние углы HUD (Установка/Культура и Камера/Время) в стиле annotation.py."""
    scale_ref = min(w, h)
    font_size = max(13, round(scale_ref / 45.0))
    stroke_w = max(1, round(font_size / 10.0))
    main_font = _load_font(font_size)
    margin = max(12, round(scale_ref * 0.025))
    line_h = font_size + max(4, round(font_size * 0.3))
    rgb_white = (255, 255, 255)
    rgb_dark = (15, 15, 15)

    cur_y = margin
    if inst_name:
        draw.text(
            (margin, cur_y),
            f"Установка: {inst_name}",
            font=main_font,
            fill=rgb_white,
            stroke_width=stroke_w,
            stroke_fill=rgb_dark,
        )
        cur_y += line_h
    if culture_name:
        draw.text(
            (margin, cur_y),
            f"Культура: {culture_name}",
            font=main_font,
            fill=rgb_white,
            stroke_width=stroke_w,
            stroke_fill=rgb_dark,
        )

    cur_y = margin
    if camera_name:
        text_cam = f"Камера: {camera_name}"
        bbox = draw.textbbox((0, 0), text_cam, font=main_font, stroke_width=stroke_w)
        tw = bbox[2] - bbox[0]
        draw.text(
            (w - margin - tw, cur_y),
            text_cam,
            font=main_font,
            fill=rgb_white,
            stroke_width=stroke_w,
            stroke_fill=rgb_dark,
        )
        cur_y += line_h
    if captured_at:
        text_time = f"Время: {_format_local_timestamp(captured_at)}"
        bbox = draw.textbbox((0, 0), text_time, font=main_font, stroke_width=stroke_w)
        tw = bbox[2] - bbox[0]
        draw.text(
            (w - margin - tw, cur_y),
            text_time,
            font=main_font,
            fill=rgb_white,
            stroke_width=stroke_w,
            stroke_fill=rgb_dark,
        )


def _format_local_timestamp(captured_at: str | None) -> str:
    """Преобразует ISO-метку времени (UTC) в локальное время системы для подписи на кадре."""
    if not captured_at:
        return ""
    raw = str(captured_at).strip()
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        local_dt = dt.astimezone()
        tz_label = local_dt.tzname() or ""
        return f"{local_dt.strftime('%Y-%m-%d %H:%M:%S')} {tz_label}".strip()
    except ValueError:
        return raw


def _needs_hud_resync(
    *,
    cv_measurements: list[dict[str, Any]] | None,
    final_measurements: list[dict[str, Any]],
    aruco_area_px: float | None,
    aruco_size_mm: float | None,
) -> bool:
    """Проверяет, разошлись ли замеры CV и итоговые замеры после _reconcile_measurements."""
    if cv_measurements is None:
        return False
    if len(cv_measurements) != len(final_measurements):
        return True
    cv_px = sum(float(m["area_px"]) for m in cv_measurements)
    final_px = sum(float(m["area_px"]) for m in final_measurements)
    if abs(cv_px - final_px) > 0.5:
        return True
    cv_disp = calculate_capture_area_display(
        cv_measurements, aruco_area_px, aruco_size_mm
    )
    final_disp = calculate_capture_area_display(
        final_measurements, aruco_area_px, aruco_size_mm
    )
    return cv_disp != final_disp


def _sync_annotated_hud(
    annotated_bytes: bytes,
    src_path: Path,
    measurements: list[dict[str, Any]],
    *,
    aruco_area_px: float | None,
    aruco_size_mm: float | None,
) -> bytes:
    """Обновляет нижний HUD на аннотированном кадре, чтобы площадь и счётчик совпадали с БД."""
    with Image.open(io.BytesIO(annotated_bytes)) as ann_raw:
        ann_img = ann_raw.convert("RGB")
    w, h = ann_img.size

    scale_ref = min(w, h)
    font_size = max(13, round(scale_ref / 45.0))
    stroke_w = max(1, round(font_size / 10.0))
    margin = max(12, round(scale_ref * 0.025))
    band_top = max(0, h - margin - font_size - stroke_w * 2 - 12)

    with Image.open(src_path) as src_raw:
        src_img = src_raw.convert("RGB")
        if src_img.size == (w, h):
            # Восстанавливаем исходный фон в нижних углах, чтобы стереть старый текст HUD без следов
            left_crop = src_img.crop((0, band_top, w // 2, h))
            right_crop = src_img.crop((w // 2, band_top, w, h))
            ann_img.paste(left_crop, (0, band_top))
            ann_img.paste(right_crop, (w // 2, band_top))

    area_str = (
        calculate_capture_area_display(measurements, aruco_area_px, aruco_size_mm)
        or "0 px"
    )
    draw = ImageDraw.Draw(ann_img)
    _draw_bottom_hud(
        draw,
        w,
        h,
        plants_count=len(measurements),
        area_str=area_str,
    )

    out = io.BytesIO()
    ann_img.save(out, format="JPEG", quality=92)
    return out.getvalue()


def _render_pil_fallback_annotation(
    src_path: Path,
    measurements: list[dict[str, Any]],
    *,
    aruco_area_px: float | None,
    aruco_size_mm: float | None,
    inst_name: str | None = None,
    culture_name: str | None = None,
    camera_name: str | None = None,
    captured_at: str | None = None,
) -> bytes:
    """Fallback-отрисовка HUD в стиле annotation.py, когда cv2 и relabel_cli недоступны."""
    with Image.open(src_path) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        draw = ImageDraw.Draw(rgb)

        _draw_top_hud(
            draw,
            w,
            h,
            inst_name=inst_name,
            culture_name=culture_name,
            camera_name=camera_name,
            captured_at=captured_at,
        )
        area_str = (
            calculate_capture_area_display(measurements, aruco_area_px, aruco_size_mm)
            or "0 px"
        )
        _draw_bottom_hud(
            draw,
            w,
            h,
            plants_count=len(measurements),
            area_str=area_str,
        )

        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=92)
        return out.getvalue()


def _reconcile_measurements(
    *,
    base_measurements: list[dict[str, Any]],
    existing_area_px: float,
    from_cv: bool,
    plant_count: int | None,
    area_direction: str | None,
    area_value: float | None,
    aruco_area_px: float | None,
    aruco_size_mm: float | None,
) -> list[dict[str, Any]]:
    """Приводит список замеров в соответствие с ручными поправками и пересчитывает area_cm2."""
    items = [_measurement_to_dict(m) for m in base_measurements]
    target_count = int(plant_count) if plant_count is not None else len(items)

    count_adjusted = plant_count is not None and len(items) != target_count
    if target_count <= 0:
        items = []
    elif len(items) == 0:
        if area_value is not None:
            seed_total = float(area_value)
        elif existing_area_px > 0:
            seed_total = float(existing_area_px)
        else:
            seed_total = 1200.0 * target_count
        each = round(seed_total / target_count, 1)
        side = round(math.sqrt(max(1.0, each)), 1)
        items = [
            {
                "plant_index": idx,
                "area_px": each,
                "width_px": side,
                "height_px": side,
                "width_mm": None,
                "height_mm": None,
                "area_cm2": None,
            }
            for idx in range(target_count)
        ]
    elif len(items) > target_count:
        items.sort(key=lambda m: float(m["area_px"]), reverse=True)
        items = items[:target_count]
    elif len(items) < target_count:
        while len(items) < target_count:
            max_idx = max(range(len(items)), key=lambda i: float(items[i]["area_px"]))
            src = items[max_idx]
            area_val = float(src["area_px"])
            half_a = round(area_val / 2.0, 1)
            rem_a = round(max(0.0, area_val - half_a), 1)
            inv_sqrt2 = 1.0 / math.sqrt(2.0)
            w_val = (
                round(float(src["width_px"]) * inv_sqrt2, 1)
                if src.get("width_px") is not None
                else None
            )
            h_val = (
                round(float(src["height_px"]) * inv_sqrt2, 1)
                if src.get("height_px") is not None
                else None
            )
            src["area_px"] = half_a
            src["width_px"] = w_val
            src["height_px"] = h_val
            src["area_cm2"] = None
            items.append(
                {
                    "plant_index": len(items),
                    "area_px": rem_a,
                    "width_px": w_val,
                    "height_px": h_val,
                    "width_mm": None,
                    "height_mm": None,
                    "area_cm2": None,
                }
            )

    area_manually_scaled = False
    if items:
        cur_total = sum(float(m["area_px"]) for m in items)
        if area_value is not None:
            target_total = max(0.0, float(area_value))
            area_manually_scaled = True
            if cur_total > 0:
                factor = target_total / cur_total
                scale_lin = math.sqrt(max(0.0, factor))
                running = 0.0
                for idx, item in enumerate(items):
                    if idx == len(items) - 1:
                        new_a = round(max(0.0, target_total - running), 1)
                    else:
                        new_a = round(float(item["area_px"]) * factor, 1)
                        running += new_a
                    item["area_px"] = new_a
                    if item.get("width_px") is not None:
                        item["width_px"] = round(float(item["width_px"]) * scale_lin, 1)
                    if item.get("height_px") is not None:
                        item["height_px"] = round(
                            float(item["height_px"]) * scale_lin, 1
                        )
            else:
                each = round(target_total / len(items), 1)
                side = round(math.sqrt(max(1.0, each)), 1)
                for item in items:
                    item["area_px"] = each
                    item["width_px"] = side
                    item["height_px"] = side
        elif area_direction == "larger" and (
            not from_cv or cur_total <= existing_area_px + 1e-3
        ):
            area_manually_scaled = True
            factor = 1.15
            scale_lin = math.sqrt(factor)
            for item in items:
                base_a = float(item["area_px"])
                item["area_px"] = round(max(10.0, base_a * factor), 1)
                if item.get("width_px") is not None:
                    item["width_px"] = round(float(item["width_px"]) * scale_lin, 1)
                if item.get("height_px") is not None:
                    item["height_px"] = round(float(item["height_px"]) * scale_lin, 1)
        elif area_direction == "smaller" and (
            not from_cv or cur_total >= existing_area_px - 1e-3
        ):
            area_manually_scaled = True
            factor = 0.85
            scale_lin = math.sqrt(factor)
            for item in items:
                base_a = float(item["area_px"])
                item["area_px"] = round(max(10.0, base_a * factor), 1)
                if item.get("width_px") is not None:
                    item["width_px"] = round(float(item["width_px"]) * scale_lin, 1)
                if item.get("height_px") is not None:
                    item["height_px"] = round(float(item["height_px"]) * scale_lin, 1)

    has_aruco = (
        aruco_area_px is not None
        and float(aruco_area_px) > 0
        and aruco_size_mm is not None
        and float(aruco_size_mm) > 0
    )
    scale_cm2 = (
        ((float(aruco_size_mm) / 10.0) ** 2) / float(aruco_area_px)
        if has_aruco
        else None
    )
    px_per_mm = (
        math.sqrt(float(aruco_area_px)) / float(aruco_size_mm) if has_aruco else None
    )

    for idx, item in enumerate(items):
        item["plant_index"] = idx
        if has_aruco and scale_cm2 is not None:
            if area_manually_scaled or count_adjusted or item.get("area_cm2") is None:
                item["area_cm2"] = round(float(item["area_px"]) * scale_cm2, 2)
            if px_per_mm and px_per_mm > 0:
                if item.get("width_px") is not None and (
                    area_manually_scaled
                    or count_adjusted
                    or item.get("width_mm") is None
                ):
                    item["width_mm"] = round(float(item["width_px"]) / px_per_mm, 1)
                if item.get("height_px") is not None and (
                    area_manually_scaled
                    or count_adjusted
                    or item.get("height_mm") is None
                ):
                    item["height_mm"] = round(float(item["height_px"]) / px_per_mm, 1)
        else:
            item["area_cm2"] = None
            item["width_mm"] = None
            item["height_mm"] = None

    return items


def relabel_capture(
    db: Session,
    capture_id: int,
    *,
    plant_count: int | None = None,
    area_direction: str | None = None,
    area_value: float | None = None,
    aruco_action: str | None = None,
    aruco_scope: str | None = None,
    aruco_size_mm: float | None = None,
    apply_count_to_all: bool = False,
    apply_area_to_all: bool = False,
    apply_aruco_to_all: bool = False,
    apply_to_installation: bool = False,
) -> dict[str, Any]:
    """Переразмечает кадр, корректирует веса CV и/или пересчитывает/сбрасывает ArUco-маркер."""
    cap = db.query(Capture).filter(Capture.id == capture_id).first()
    if not cap:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Снимок не найден",
        )

    inst = (
        cap.installation
        or db.query(Installation).filter(Installation.id == cap.installation_id).first()
    )
    if not inst:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Установка снимка не найдена",
        )

    if aruco_action == "apply":  # noqa: SIM102
        if cap.aruco_area_px is None or float(cap.aruco_area_px) <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="На текущем кадре ArUco-маркер не найден",
            )
    source_aruco_area_px = (
        float(cap.aruco_area_px)
        if cap.aruco_area_px is not None and float(cap.aruco_area_px) > 0
        else None
    )

    aruco_size_changed = False
    if aruco_size_mm is not None:
        parsed_size = float(aruco_size_mm)
        if not math.isfinite(parsed_size) or parsed_size <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Размер маркера ArUco должен быть больше 0 мм",
            )
        prev_size = (
            float(inst.aruco_size_mm) if inst.aruco_size_mm is not None else None
        )
        if prev_size is None or abs(prev_size - parsed_size) > 1e-6:
            inst.aruco_size_mm = parsed_size
            aruco_size_changed = True

    media_dir = edge_api.get_media_dir()
    if not cap.raw_image_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Исходный файл снимка не найден",
        )
    raw_abs = resolve_media_abs_path(cap.raw_image_path, media_dir)
    if not raw_abs.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Исходный файл снимка не найден на диске",
        )

    display_rel = resolve_capture_display_rel_path(cap.raw_image_path, media_dir)
    display_abs = resolve_media_abs_path(display_rel, media_dir)
    src_for_vision = display_abs if display_abs.is_file() else raw_abs

    ann_rel = (
        cap.annotated_image_path or f"media/{cap.installation_id}/ann_{cap.id}.jpg"
    )
    ann_abs = resolve_media_abs_path(ann_rel, media_dir)
    if not cap.annotated_image_path:
        cap.annotated_image_path = ann_rel

    existing_measurements = sorted(
        cap.plant_measurements or [],
        key=lambda m: m.plant_index,
    )
    detected_count = len(existing_measurements)
    detected_area_px = sum(float(m.area_px) for m in existing_measurements)

    area_rerun_requested = area_direction == "none"
    effective_area_direction = None if area_direction == "none" else area_direction
    has_plant_feedback = (
        plant_count is not None
        or effective_area_direction is not None
        or area_value is not None
    )
    current_weights_state = get_cv_weights_state(db)
    if has_plant_feedback:
        new_weights_state = apply_relabel_feedback(
            current_weights_state,
            detected_count=detected_count,
            detected_area_px=detected_area_px,
            plant_count=plant_count,
            area_direction=effective_area_direction,
            area_value=area_value,
            capture_id=cap.id,
        )
    else:
        new_weights_state = current_weights_state

    def _get_seg_mode(target_cap: Capture) -> str:
        if target_cap.camera is None:
            return "auto"
        seg_setting = (
            db.query(SystemSetting)
            .filter(
                SystemSetting.key == f"camera_seg_mode_{target_cap.camera.hardware_id}"
            )
            .first()
        )
        return seg_setting.value if seg_setting and seg_setting.value else "auto"

    seg_mode = _get_seg_mode(cap)
    cam_name = cap.camera.auto_name if cap.camera else None
    captured_at_str = format_utc_z(cap.captured_at)

    annotated_bytes: bytes | None = None
    cv_measurements: list[dict[str, Any]] | None = None
    cv_aruco_area_px: float | None = None
    cv_weights_state: dict[str, Any] | None = None
    need_vision = (
        has_plant_feedback or area_rerun_requested or aruco_action == "redetect"
    )

    if need_vision:
        vision_res = _run_vision_relabel(
            raw_path=src_for_vision,
            weights_state=new_weights_state,
            plant_count=plant_count,
            area_direction=effective_area_direction,
            area_value=area_value,
            aruco_size_mm=inst.aruco_size_mm,
            inst_name=inst.name,
            culture_name=inst.culture_name,
            camera_name=cam_name,
            captured_at=captured_at_str,
            segmentation_mode=seg_mode,
        )
        if len(vision_res) == 4:
            annotated_bytes, cv_measurements, cv_aruco_area_px, cv_weights_state = (
                vision_res
            )
        else:
            annotated_bytes, cv_measurements, cv_aruco_area_px = vision_res
            cv_weights_state = None

        if (
            aruco_action == "redetect"
            and not has_plant_feedback
            and annotated_bytes is None
        ):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Детектор ArUco (OpenCV / edge_agent) недоступен на сервере",
            )

    if has_plant_feedback:
        final_weights_state = (
            cv_weights_state
            if isinstance(cv_weights_state, dict)
            else new_weights_state
        )
        saved_state = save_cv_weights_state(db, final_weights_state)
        db.add(
            EdgeCommand(
                command_type="SYNC_CV_WEIGHTS",
                installation_id=None,
                is_global=True,
                payload=json.dumps(saved_state, ensure_ascii=False),
                status="pending",
            )
        )
    else:
        saved_state = current_weights_state

    if aruco_action == "clear":
        cap.aruco_area_px = None
    elif aruco_action == "apply":
        cap.aruco_area_px = source_aruco_area_px
    elif aruco_action == "redetect":
        cap.aruco_area_px = (
            float(cv_aruco_area_px)
            if cv_aruco_area_px is not None and float(cv_aruco_area_px) > 0
            else None
        )
    elif (
        cv_aruco_area_px is not None
        and cv_aruco_area_px > 0
        and cap.aruco_area_px is None
    ):
        cap.aruco_area_px = cv_aruco_area_px

    effective_aruco_area = cap.aruco_area_px
    use_cv_base = (
        need_vision
        and cv_measurements is not None
        and (
            len(cv_measurements) > 0
            or not existing_measurements
            or plant_count == 0
            or aruco_action == "redetect"
        )
    )
    from_cv = use_cv_base
    base_list = (
        cv_measurements
        if use_cv_base and cv_measurements is not None
        else [_measurement_to_dict(m) for m in existing_measurements]
    )
    if (aruco_size_changed or aruco_action == "apply") and not use_cv_base:
        base_list = _clear_metric_fields(base_list)
    final_measurements = _reconcile_measurements(
        base_measurements=base_list,
        existing_area_px=detected_area_px,
        from_cv=from_cv,
        plant_count=plant_count,
        area_direction=effective_area_direction,
        area_value=area_value,
        aruco_area_px=effective_aruco_area,
        aruco_size_mm=inst.aruco_size_mm,
    )
    if effective_aruco_area is None:
        final_measurements = _clear_metric_fields(final_measurements)

    skip_current_ann_write = (
        annotated_bytes is None
        and aruco_action == "apply"
        and not has_plant_feedback
        and not aruco_size_changed
        and ann_abs.is_file()
    )
    if not skip_current_ann_write:
        if annotated_bytes is None:
            if (
                (aruco_action in ("clear", "apply") or aruco_size_changed)
                and not has_plant_feedback
                and ann_abs.is_file()
            ):
                annotated_bytes = _sync_annotated_hud(
                    ann_abs.read_bytes(),
                    src_for_vision,
                    final_measurements,
                    aruco_area_px=effective_aruco_area,
                    aruco_size_mm=inst.aruco_size_mm,
                )
            else:
                annotated_bytes = _render_pil_fallback_annotation(
                    src_for_vision,
                    final_measurements,
                    aruco_area_px=effective_aruco_area,
                    aruco_size_mm=inst.aruco_size_mm,
                    inst_name=inst.name,
                    culture_name=inst.culture_name,
                    camera_name=cam_name,
                    captured_at=captured_at_str,
                )
        elif aruco_action in ("clear", "apply") or _needs_hud_resync(
            cv_measurements=cv_measurements,
            final_measurements=final_measurements,
            aruco_area_px=effective_aruco_area,
            aruco_size_mm=inst.aruco_size_mm,
        ):
            annotated_bytes = _sync_annotated_hud(
                annotated_bytes,
                src_for_vision,
                final_measurements,
                aruco_area_px=effective_aruco_area,
                aruco_size_mm=inst.aruco_size_mm,
            )

        ann_abs.parent.mkdir(parents=True, exist_ok=True)
        ann_abs.write_bytes(annotated_bytes)

    if not skip_current_ann_write:
        _apply_measurements_to_capture(db, cap, final_measurements)

    updated_caps: list[Capture] = [cap]
    batch_skipped_count = 0
    batch_aruco_found_count = 1 if cap.aruco_area_px is not None else 0

    batch_count_active = bool(plant_count is not None and apply_count_to_all)
    batch_area_active = bool(
        (
            effective_area_direction is not None
            or area_rerun_requested
            or area_value is not None
        )
        and apply_area_to_all
    )
    batch_aruco_redetect_active = bool(
        aruco_action == "redetect"
        and (apply_aruco_to_all or apply_to_installation or aruco_scope == "all")
    )
    batch_aruco_clear_active = bool(
        aruco_action == "clear"
        and (apply_aruco_to_all or apply_to_installation or aruco_scope == "all")
    )
    effective_aruco_apply_scope: str | None = None
    if aruco_action == "apply" and source_aruco_area_px is not None:
        if aruco_scope in ("missing", "all"):
            effective_aruco_apply_scope = aruco_scope
        elif apply_aruco_to_all or apply_to_installation:
            effective_aruco_apply_scope = "all"
        else:
            effective_aruco_apply_scope = "missing"

    need_batch_vision = (
        batch_count_active or batch_area_active or batch_aruco_redetect_active
    )

    if need_batch_vision:
        other_caps = (
            db.query(Capture)
            .filter(Capture.installation_id == inst.id, Capture.id != cap.id)
            .order_by(Capture.captured_at.asc(), Capture.id.asc())
            .all()
        )
        batch_items_u: list[dict[str, Any]] = []
        cap_by_id_u: dict[int, tuple[Capture, Path, Path, bool]] = {}
        for other in other_caps:
            if not other.raw_image_path:
                batch_skipped_count += 1
                continue
            other_raw = resolve_media_abs_path(other.raw_image_path, media_dir)
            if not other_raw.is_file():
                batch_skipped_count += 1
                continue
            other_disp_rel = resolve_capture_display_rel_path(
                other.raw_image_path, media_dir
            )
            other_disp = resolve_media_abs_path(other_disp_rel, media_dir)
            other_src = other_disp if other_disp.is_file() else other_raw
            other_ann_rel = (
                other.annotated_image_path
                or f"media/{other.installation_id}/ann_{other.id}.jpg"
            )
            other_ann = resolve_media_abs_path(other_ann_rel, media_dir)
            other.annotated_image_path = other_ann_rel
            had_marker = (
                other.aruco_area_px is not None and float(other.aruco_area_px) > 0
            )
            batch_items_u.append(
                {
                    "capture_id": other.id,
                    "raw_path": str(other_src),
                    "out_path": str(other_ann),
                    "aruco_size_mm": inst.aruco_size_mm,
                    "inst_name": inst.name,
                    "culture_name": inst.culture_name,
                    "camera_name": other.camera.auto_name if other.camera else None,
                    "captured_at": format_utc_z(other.captured_at),
                    "segmentation_mode": _get_seg_mode(other),
                }
            )
            cap_by_id_u[other.id] = (other, other_src, other_ann, had_marker)

        if batch_items_u:
            batch_results_u = _run_batch_vision_relabel(
                batch_items_u, weights_state=saved_state
            )
            if batch_results_u is None:
                logger.error(
                    "Пакетный пересчёт недоступен (проверьте edge_agent/.venv); пропущено кадров: %d",
                    len(batch_items_u),
                )
                batch_skipped_count += len(batch_items_u)
            else:
                for bres in batch_results_u:
                    b_id = bres.get("capture_id")
                    entry = cap_by_id_u.get(b_id) if isinstance(b_id, int) else None
                    if entry is None or not bres.get("ok"):
                        logger.warning(
                            "Ошибка пакетной переразметки capture_id=%s: %s",
                            b_id,
                            bres.get("error"),
                        )
                        batch_skipped_count += 1
                        continue
                    other, other_src, other_ann, had_marker = entry
                    b_aruco_raw = bres.get("aruco_area_px")
                    detected_aruco = (
                        float(b_aruco_raw)
                        if b_aruco_raw is not None and float(b_aruco_raw) > 0
                        else None
                    )
                    if effective_aruco_apply_scope == "all":
                        other.aruco_area_px = source_aruco_area_px
                    elif effective_aruco_apply_scope == "missing":
                        if not had_marker:
                            other.aruco_area_px = source_aruco_area_px
                    elif batch_aruco_redetect_active:
                        other.aruco_area_px = detected_aruco
                    elif batch_aruco_clear_active:
                        other.aruco_area_px = None
                    elif other.aruco_area_px is None and detected_aruco is not None:
                        other.aruco_area_px = detected_aruco

                    if other.aruco_area_px is not None:
                        batch_aruco_found_count += 1

                    b_meas_raw = bres.get("measurements")
                    if isinstance(b_meas_raw, list):
                        raw_meas = [_measurement_to_dict(m) for m in b_meas_raw]
                    else:
                        raw_meas = [
                            _measurement_to_dict(m)
                            for m in sorted(
                                other.plant_measurements or [],
                                key=lambda m: m.plant_index,
                            )
                        ]

                    if other.aruco_area_px is None:
                        other_meas = _clear_metric_fields(raw_meas)
                    else:
                        cleaned = _clear_metric_fields(raw_meas)
                        other_meas = _reconcile_measurements(
                            base_measurements=cleaned,
                            existing_area_px=sum(float(m["area_px"]) for m in cleaned),
                            from_cv=False,
                            plant_count=None,
                            area_direction=None,
                            area_value=None,
                            aruco_area_px=other.aruco_area_px,
                            aruco_size_mm=inst.aruco_size_mm,
                        )

                    if other_ann.is_file() and (
                        other.aruco_area_px != detected_aruco
                        or _needs_hud_resync(
                            cv_measurements=raw_meas,
                            final_measurements=other_meas,
                            aruco_area_px=other.aruco_area_px,
                            aruco_size_mm=inst.aruco_size_mm,
                        )
                    ):
                        other_ann.write_bytes(
                            _sync_annotated_hud(
                                other_ann.read_bytes(),
                                other_src,
                                other_meas,
                                aruco_area_px=other.aruco_area_px,
                                aruco_size_mm=inst.aruco_size_mm,
                            )
                        )
                    _apply_measurements_to_capture(db, other, other_meas)
                    updated_caps.append(other)

    elif effective_aruco_apply_scope in ("missing", "all"):
        other_caps = (
            db.query(Capture)
            .filter(Capture.installation_id == inst.id, Capture.id != cap.id)
            .order_by(Capture.captured_at.asc(), Capture.id.asc())
            .all()
        )
        for other in other_caps:
            had_marker = (
                other.aruco_area_px is not None and float(other.aruco_area_px) > 0
            )
            if effective_aruco_apply_scope == "missing" and had_marker:
                continue
            other.aruco_area_px = source_aruco_area_px
            batch_aruco_found_count += 1
            other_base = _clear_metric_fields(
                [
                    _measurement_to_dict(m)
                    for m in sorted(
                        other.plant_measurements or [], key=lambda m: m.plant_index
                    )
                ]
            )
            other_meas = _reconcile_measurements(
                base_measurements=other_base,
                existing_area_px=sum(float(m["area_px"]) for m in other_base),
                from_cv=False,
                plant_count=None,
                area_direction=None,
                area_value=None,
                aruco_area_px=source_aruco_area_px,
                aruco_size_mm=inst.aruco_size_mm,
            )
            if other.raw_image_path:
                other_raw = resolve_media_abs_path(other.raw_image_path, media_dir)
                other_ann_rel = (
                    other.annotated_image_path
                    or f"media/{other.installation_id}/ann_{other.id}.jpg"
                )
                other_ann = resolve_media_abs_path(other_ann_rel, media_dir)
                if other_raw.is_file() and other_ann.is_file():
                    other_disp_rel = resolve_capture_display_rel_path(
                        other.raw_image_path, media_dir
                    )
                    other_disp = resolve_media_abs_path(other_disp_rel, media_dir)
                    other_src = other_disp if other_disp.is_file() else other_raw
                    other_ann.write_bytes(
                        _sync_annotated_hud(
                            other_ann.read_bytes(),
                            other_src,
                            other_meas,
                            aruco_area_px=source_aruco_area_px,
                            aruco_size_mm=inst.aruco_size_mm,
                        )
                    )
            _apply_measurements_to_capture(db, other, other_meas)
            updated_caps.append(other)

    elif apply_to_installation and aruco_action is None and aruco_size_changed:
        other_caps = (
            db.query(Capture)
            .filter(Capture.installation_id == inst.id, Capture.id != cap.id)
            .order_by(Capture.captured_at.asc(), Capture.id.asc())
            .all()
        )
        for other in other_caps:
            other_base = _clear_metric_fields(
                [
                    _measurement_to_dict(m)
                    for m in sorted(
                        other.plant_measurements or [], key=lambda m: m.plant_index
                    )
                ]
            )
            other_meas = _reconcile_measurements(
                base_measurements=other_base,
                existing_area_px=sum(float(m["area_px"]) for m in other_base),
                from_cv=False,
                plant_count=None,
                area_direction=None,
                area_value=None,
                aruco_area_px=other.aruco_area_px,
                aruco_size_mm=inst.aruco_size_mm,
            )
            if other.aruco_area_px is None:
                other_meas = _clear_metric_fields(other_meas)
            else:
                batch_aruco_found_count += 1
            if other.raw_image_path and other.annotated_image_path:
                other_raw = resolve_media_abs_path(other.raw_image_path, media_dir)
                other_ann = resolve_media_abs_path(
                    other.annotated_image_path, media_dir
                )
                if other_raw.is_file() and other_ann.is_file():
                    other_disp_rel = resolve_capture_display_rel_path(
                        other.raw_image_path, media_dir
                    )
                    other_disp = resolve_media_abs_path(other_disp_rel, media_dir)
                    other_src = other_disp if other_disp.is_file() else other_raw
                    other_ann.write_bytes(
                        _sync_annotated_hud(
                            other_ann.read_bytes(),
                            other_src,
                            other_meas,
                            aruco_area_px=other.aruco_area_px,
                            aruco_size_mm=inst.aruco_size_mm,
                        )
                    )
            _apply_measurements_to_capture(db, other, other_meas)
            updated_caps.append(other)

    elif apply_to_installation and aruco_action in ("redetect", "clear"):
        other_caps = (
            db.query(Capture)
            .filter(Capture.installation_id == inst.id, Capture.id != cap.id)
            .order_by(Capture.captured_at.asc(), Capture.id.asc())
            .all()
        )
        if aruco_action == "clear":
            for other in other_caps:
                if not other.raw_image_path:
                    batch_skipped_count += 1
                    continue
                other_raw = resolve_media_abs_path(other.raw_image_path, media_dir)
                if not other_raw.is_file():
                    batch_skipped_count += 1
                    continue
                other_disp_rel = resolve_capture_display_rel_path(
                    other.raw_image_path, media_dir
                )
                other_disp = resolve_media_abs_path(other_disp_rel, media_dir)
                other_src = other_disp if other_disp.is_file() else other_raw
                other_ann_rel = (
                    other.annotated_image_path
                    or f"media/{other.installation_id}/ann_{other.id}.jpg"
                )
                other_ann = resolve_media_abs_path(other_ann_rel, media_dir)
                other.annotated_image_path = other_ann_rel
                other.aruco_area_px = None
                other_meas = _clear_metric_fields(
                    [
                        _measurement_to_dict(m)
                        for m in sorted(
                            other.plant_measurements or [], key=lambda m: m.plant_index
                        )
                    ]
                )
                if other_ann.is_file():
                    other_ann_bytes = _sync_annotated_hud(
                        other_ann.read_bytes(),
                        other_src,
                        other_meas,
                        aruco_area_px=None,
                        aruco_size_mm=inst.aruco_size_mm,
                    )
                else:
                    other_ann_bytes = _render_pil_fallback_annotation(
                        other_src,
                        other_meas,
                        aruco_area_px=None,
                        aruco_size_mm=inst.aruco_size_mm,
                        inst_name=inst.name,
                        culture_name=inst.culture_name,
                        camera_name=other.camera.auto_name if other.camera else None,
                        captured_at=format_utc_z(other.captured_at),
                    )
                other_ann.parent.mkdir(parents=True, exist_ok=True)
                other_ann.write_bytes(other_ann_bytes)
                _apply_measurements_to_capture(db, other, other_meas)
                updated_caps.append(other)
        else:
            batch_items: list[dict[str, Any]] = []
            cap_by_id: dict[int, tuple[Capture, Path]] = {}
            for other in other_caps:
                if not other.raw_image_path:
                    batch_skipped_count += 1
                    continue
                other_raw = resolve_media_abs_path(other.raw_image_path, media_dir)
                if not other_raw.is_file():
                    batch_skipped_count += 1
                    continue
                other_disp_rel = resolve_capture_display_rel_path(
                    other.raw_image_path, media_dir
                )
                other_disp = resolve_media_abs_path(other_disp_rel, media_dir)
                other_src = other_disp if other_disp.is_file() else other_raw
                other_ann_rel = (
                    other.annotated_image_path
                    or f"media/{other.installation_id}/ann_{other.id}.jpg"
                )
                other_ann = resolve_media_abs_path(other_ann_rel, media_dir)
                other.annotated_image_path = other_ann_rel
                batch_items.append(
                    {
                        "capture_id": other.id,
                        "raw_path": str(other_src),
                        "out_path": str(other_ann),
                        "aruco_size_mm": inst.aruco_size_mm,
                        "inst_name": inst.name,
                        "culture_name": inst.culture_name,
                        "camera_name": other.camera.auto_name if other.camera else None,
                        "captured_at": format_utc_z(other.captured_at),
                        "segmentation_mode": _get_seg_mode(other),
                    }
                )
                cap_by_id[other.id] = (other, other_src)

            if batch_items:
                batch_results = _run_batch_vision_relabel(
                    batch_items, weights_state=saved_state
                )
                if batch_results is None:
                    logger.error(
                        "Пакетный пересчёт ArUco недоступен (проверьте edge_agent/.venv); пропущено кадров: %d",
                        len(batch_items),
                    )
                    batch_skipped_count += len(batch_items)
                else:
                    for bres in batch_results:
                        b_id = bres.get("capture_id")
                        pair = cap_by_id.get(b_id) if isinstance(b_id, int) else None
                        if pair is None or not bres.get("ok"):
                            logger.warning(
                                "Ошибка пакетной переразметки capture_id=%s: %s",
                                b_id,
                                bres.get("error"),
                            )
                            batch_skipped_count += 1
                            continue
                        other, other_src = pair
                        b_aruco_raw = bres.get("aruco_area_px")
                        other.aruco_area_px = (
                            float(b_aruco_raw)
                            if b_aruco_raw is not None and float(b_aruco_raw) > 0
                            else None
                        )
                        if other.aruco_area_px is not None:
                            batch_aruco_found_count += 1
                        b_meas_raw = bres.get("measurements")
                        if isinstance(b_meas_raw, list):
                            other_meas = [_measurement_to_dict(m) for m in b_meas_raw]
                        else:
                            other_meas = [
                                _measurement_to_dict(m)
                                for m in sorted(
                                    other.plant_measurements or [],
                                    key=lambda m: m.plant_index,
                                )
                            ]
                        if other.aruco_area_px is None:
                            other_meas = _clear_metric_fields(other_meas)
                        _apply_measurements_to_capture(db, other, other_meas)
                        updated_caps.append(other)

    db.commit()
    for c_obj in updated_caps:
        db.refresh(c_obj)

    primary_summary = _build_capture_relabel_summary(cap, inst, media_dir)
    updated_items = [
        _build_capture_relabel_summary(c_obj, inst, media_dir) for c_obj in updated_caps
    ]
    return {
        "status": "ok",
        **primary_summary,
        "aruco_action": aruco_action,
        "weights_updated": has_plant_feedback,
        "batch_updated_count": len(updated_caps),
        "batch_skipped_count": batch_skipped_count,
        "batch_aruco_found_count": batch_aruco_found_count,
        "updated_items": updated_items if len(updated_items) > 1 else None,
        "cv_weights_status": build_cv_weights_status(saved_state),
    }
