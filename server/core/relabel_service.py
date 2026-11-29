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
from pathlib import Path
from typing import Any

from fastapi import HTTPException, status
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy.orm import Session

from server.api import edge as edge_api
from server.api.deps import format_utc_z
from server.core.area import calculate_area_display
from server.core.cv_calibration_service import (
    get_cv_weights_state,
    save_cv_weights_state,
)
from server.core.rgb import resolve_capture_display_rel_path, resolve_media_abs_path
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


def _try_inprocess_vision_relabel(
    *,
    raw_bytes: bytes,
    weights_state: dict[str, Any],
    aruco_size_mm: float | None,
    inst_name: str | None,
    culture_name: str | None,
    camera_name: str | None,
    captured_at: str | None,
    segmentation_mode: str,
) -> tuple[bytes | None, list[dict[str, Any]] | None, float | None]:
    """Пробует запустить VisionPipeline напрямую, если в текущем Python есть cv2."""
    if importlib.util.find_spec("cv2") is None:
        return None, None, None

    try:
        from edge_agent.vision.pipeline import VisionPipeline

        weights = weights_state.get("weights", {})
        init_params = inspect.signature(VisionPipeline.__init__).parameters
        kwargs: dict[str, Any] = {}
        if "cv_weights" in init_params:
            kwargs["cv_weights"] = weights
        elif "weights" in init_params:
            kwargs["weights"] = weights
        pipeline = VisionPipeline(**kwargs)
        if hasattr(pipeline, "set_cv_weights"):
            pipeline.set_cv_weights(weights)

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
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("In-process VisionPipeline relabel недоступен: %s", exc)
    return None, None, None


def _try_cli_vision_relabel(
    *,
    raw_path: Path,
    weights_state: dict[str, Any],
    aruco_size_mm: float | None,
    inst_name: str | None,
    culture_name: str | None,
    camera_name: str | None,
    captured_at: str | None,
    segmentation_mode: str,
) -> tuple[bytes | None, list[dict[str, Any]] | None, float | None]:
    """Пробует запустить edge_agent/.venv/bin/python -m edge_agent.vision.relabel_cli."""
    if not EDGE_VENV_PYTHON.is_file() or not RELABEL_CLI_PATH.is_file():
        return None, None, None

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
                "--raw",
                str(raw_path),
                "--output",
                str(out_path),
                "--weights",
                str(weights_path),
                "--segmentation-mode",
                segmentation_mode,
            ]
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
                return None, None, None

            annotated_bytes = out_path.read_bytes()
            if not annotated_bytes:
                return None, None, None

            parsed_meas: list[dict[str, Any]] | None = None
            parsed_aruco: float | None = None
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
            return annotated_bytes, parsed_meas, parsed_aruco
    except Exception as exc:  # noqa: BLE001
        logger.warning("Ошибка запуска edge_agent.vision.relabel_cli: %s", exc)
    return None, None, None


def _run_vision_relabel(
    *,
    raw_path: Path,
    weights_state: dict[str, Any],
    aruco_size_mm: float | None = None,
    inst_name: str | None = None,
    culture_name: str | None = None,
    camera_name: str | None = None,
    captured_at: str | None = None,
    segmentation_mode: str = "auto",
) -> tuple[bytes | None, list[dict[str, Any]] | None, float | None]:
    """Выполняет переразметку через VisionPipeline (cv2) или relabel_cli; при отсутствии возвращает None."""
    raw_bytes = raw_path.read_bytes()
    ann_bytes, meas, aruco_area = _try_inprocess_vision_relabel(
        raw_bytes=raw_bytes,
        weights_state=weights_state,
        aruco_size_mm=aruco_size_mm,
        inst_name=inst_name,
        culture_name=culture_name,
        camera_name=camera_name,
        captured_at=captured_at,
        segmentation_mode=segmentation_mode,
    )
    if ann_bytes is not None:
        return ann_bytes, meas, aruco_area

    return _try_cli_vision_relabel(
        raw_path=raw_path,
        weights_state=weights_state,
        aruco_size_mm=aruco_size_mm,
        inst_name=inst_name,
        culture_name=culture_name,
        camera_name=camera_name,
        captured_at=captured_at,
        segmentation_mode=segmentation_mode,
    )


def _render_pil_fallback_annotation(
    src_path: Path,
    measurements: list[dict[str, Any]],
    *,
    aruco_area_px: float | None,
    aruco_size_mm: float | None,
) -> bytes:
    """Fallback-отрисовка контуров и подписи через PIL, когда cv2 и relabel_cli недоступны."""
    with Image.open(src_path) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        draw = ImageDraw.Draw(rgb)
        font = _load_font(max(13, min(20, h // 28)))

        count = len(measurements)
        total_px = round(sum(float(m["area_px"]) for m in measurements), 1)
        if count > 0:
            cols = max(1, math.ceil(math.sqrt(count)))
            rows = max(1, math.ceil(count / cols))
            pad_x = max(16, w // 10)
            pad_y = max(36, h // 6)
            usable_w = max(40, w - 2 * pad_x)
            usable_h = max(40, h - 2 * pad_y)
            cell_w = usable_w / cols
            cell_h = usable_h / rows
            for idx, meas in enumerate(measurements):
                r_idx = idx // cols
                c_idx = idx % cols
                cx = pad_x + (c_idx + 0.5) * cell_w
                cy = pad_y + (r_idx + 0.5) * cell_h
                half_w = max(10.0, min(cell_w * 0.36, 90.0))
                half_h = max(10.0, min(cell_h * 0.36, 90.0))
                x0 = int(max(4, cx - half_w))
                y0 = int(max(30, cy - half_h))
                x1 = int(min(w - 4, cx + half_w))
                y1 = int(min(h - 4, cy + half_h))
                draw.rounded_rectangle(
                    [x0, y0, x1, y1],
                    radius=8,
                    outline=(110, 255, 140),
                    width=3,
                )
                label = f"#{idx + 1} {round(meas['area_px'])}px"
                draw.text(
                    (x0 + 4, max(4, y0 - 16)), label, fill=(140, 255, 160), font=font
                )

        area_str = (
            calculate_area_display(
                total_px if count > 0 else 0.0,
                aruco_area_px,
                aruco_size_mm,
            )
            or f"{int(total_px)} px"
        )
        header_text = f"Plants: {count} | Area: {area_str} | Relabeled"
        banner_h = max(26, min(40, h // 10))
        draw.rectangle([0, 0, w, banner_h], fill=(16, 28, 20))
        draw.text((10, 5), header_text, fill=(140, 255, 160), font=font)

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
) -> dict[str, Any]:
    """Переразмечает существующий кадр, обновляет веса CV и замеры в БД."""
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

    current_weights_state = get_cv_weights_state(db)
    new_weights_state = apply_relabel_feedback(
        current_weights_state,
        detected_count=detected_count,
        detected_area_px=detected_area_px,
        plant_count=plant_count,
        area_direction=area_direction,
        area_value=area_value,
        capture_id=cap.id,
    )
    saved_state = save_cv_weights_state(db, new_weights_state)

    db.add(
        EdgeCommand(
            command_type="SYNC_CV_WEIGHTS",
            installation_id=None,
            is_global=True,
            payload=json.dumps(saved_state, ensure_ascii=False),
            status="pending",
        )
    )

    seg_mode = "auto"
    if cap.camera is not None:
        seg_setting = (
            db.query(SystemSetting)
            .filter(SystemSetting.key == f"camera_seg_mode_{cap.camera.hardware_id}")
            .first()
        )
        if seg_setting and seg_setting.value:
            seg_mode = seg_setting.value

    annotated_bytes, cv_measurements, cv_aruco_area_px = _run_vision_relabel(
        raw_path=src_for_vision,
        weights_state=saved_state,
        aruco_size_mm=inst.aruco_size_mm,
        inst_name=inst.name,
        culture_name=inst.culture_name,
        camera_name=cap.camera.auto_name if cap.camera else None,
        captured_at=format_utc_z(cap.captured_at),
        segmentation_mode=seg_mode,
    )

    if (
        cv_aruco_area_px is not None
        and cv_aruco_area_px > 0
        and cap.aruco_area_px is None
    ):
        cap.aruco_area_px = cv_aruco_area_px

    effective_aruco_area = cap.aruco_area_px
    from_cv = cv_measurements is not None
    base_list = (
        cv_measurements
        if cv_measurements is not None
        else [_measurement_to_dict(m) for m in existing_measurements]
    )
    final_measurements = _reconcile_measurements(
        base_measurements=base_list,
        existing_area_px=detected_area_px,
        from_cv=from_cv,
        plant_count=plant_count,
        area_direction=area_direction,
        area_value=area_value,
        aruco_area_px=effective_aruco_area,
        aruco_size_mm=inst.aruco_size_mm,
    )

    if annotated_bytes is None:
        annotated_bytes = _render_pil_fallback_annotation(
            src_for_vision,
            final_measurements,
            aruco_area_px=effective_aruco_area,
            aruco_size_mm=inst.aruco_size_mm,
        )

    ann_abs.parent.mkdir(parents=True, exist_ok=True)
    ann_abs.write_bytes(annotated_bytes)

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

    db.commit()
    db.refresh(cap)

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

    meas0 = next((m for m in measurements if m.plant_index == 0), None)
    area_display = calculate_area_display(
        meas0.area_px if meas0 else None,
        cap.aruco_area_px,
        inst.aruco_size_mm,
        area_cm2=meas0.area_cm2 if meas0 else None,
    )

    return {
        "status": "ok",
        "capture_id": cap.id,
        "installation_id": cap.installation_id,
        "camera_id": cap.camera_id,
        "captured_at": format_utc_z(cap.captured_at),
        "raw_url": f"/{resolve_capture_display_rel_path(cap.raw_image_path, media_dir)}",
        "annotated_url": f"/{cap.annotated_image_path}",
        "plants_count": plants_count,
        "total_area_px": total_area_px,
        "avg_area_px": avg_area_px,
        "total_area_cm2": total_area_cm2,
        "avg_area_cm2": avg_area_cm2,
        "area_display": area_display,
        "cv_weights_status": build_cv_weights_status(saved_state),
    }
