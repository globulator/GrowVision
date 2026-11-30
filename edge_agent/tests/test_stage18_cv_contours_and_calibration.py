import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import cv2
import numpy as np

from edge_agent.config import DEFAULT_CV_WEIGHTS_PATH, REPO_ROOT, load_config
from edge_agent.live_stream import LiveStreamManager
from edge_agent.orchestrator import EdgeOrchestrator
from edge_agent.vision import (
    COLOR_LIGHT_GREEN_CONTOUR,
    DEFAULT_CV_WEIGHTS,
    VisionPipeline,
    draw_cv_annotations,
)
from edge_agent.vision.relabel_cli import main as relabel_cli_main
from shared.schemas import CommandItem, HeartbeatSoftware


def _encode_jpg(img: np.ndarray) -> bytes:
    ok, enc = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 95])
    assert ok
    return enc.tobytes()


def _make_touching_circles_scene(
    width: int = 360,
    height: int = 240,
    bgr_color: tuple[int, int, int] = (35, 190, 45),
    radius: int = 42,
    center_dx: int = 62,
) -> np.ndarray:
    """Создаёт сцену с двумя соприкасающимися/перекрывающимися круглыми кустами."""
    img = np.full((height, width, 3), (20, 20, 20), dtype=np.uint8)
    cx1 = width // 2 - center_dx // 2
    cx2 = width // 2 + center_dx // 2
    cy = height // 2
    cv2.circle(img, (cx1, cy), radius, bgr_color, -1)
    cv2.circle(img, (cx2, cy), radius, bgr_color, -1)
    return img


def _has_light_green_contour_pixels(img_bgr: np.ndarray, tol: int = 22) -> bool:
    """Проверяет наличие светло-зелёной обводки (140, 255, 120) в BGR с учётом JPEG-сжатия."""
    target = np.array(COLOR_LIGHT_GREEN_CONTOUR, dtype=np.int16)
    diff = np.abs(img_bgr.astype(np.int16) - target)
    mask = (diff[:, :, 0] <= tol) & (diff[:, :, 1] <= tol) & (diff[:, :, 2] <= tol)
    return int(np.sum(mask)) >= 15


def _make_orchestrator(tmp_path: Path) -> tuple[EdgeOrchestrator, MagicMock]:
    env_file = tmp_path / ".env"
    env_file.write_text("EDGE_API_KEY=test-key\nHARDWARE_MODE=mock\n", encoding="utf-8")
    cfg = load_config(env_file)
    cfg = cfg.model_copy(
        update={
            "offline_queue_dir": tmp_path / "queue",
            "cv_weights_path": tmp_path / "cv_weights.json",
        }
    )
    mock_client = MagicMock()
    mock_client.send_heartbeat.return_value = None
    mock_client.claim_command.return_value = []
    orch = EdgeOrchestrator(config=cfg, client=mock_client)
    return orch, mock_client


def test_light_green_contour_drawn_in_annotation_hsv_onnx_and_live(tmp_path: Path):
    """Светло-зелёная обводка (140, 255, 120) рисуется в annotation, HSV, ONNX и Live."""
    assert COLOR_LIGHT_GREEN_CONTOUR == (140, 255, 120)

    # 1. Прямая проверка draw_cv_annotations на точном BGR-цвете
    canvas = np.zeros((200, 200, 3), dtype=np.uint8)
    cnt = np.array([[[50, 50]], [[150, 50]], [[150, 150]], [[50, 150]]], dtype=np.int32)
    ann_direct = draw_cv_annotations(canvas, [(cnt, 10000.0)])
    exact_matches = np.all(
        ann_direct == np.array([140, 255, 120], dtype=np.uint8), axis=2
    )
    assert int(np.sum(exact_matches)) > 50

    # 2. HSV через process_capture
    scene = np.full((240, 320, 3), (20, 20, 20), dtype=np.uint8)
    cv2.circle(scene, (160, 120), 45, (30, 190, 40), -1)
    raw_bytes = _encode_jpg(scene)

    vp_hsv = VisionPipeline(
        mock_mode=True,
        weights_path=tmp_path / "w_hsv.json",
    )
    ann_hsv_bytes, _, meas_hsv = vp_hsv.process_capture(
        raw_bytes, segmentation_mode="hsv"
    )
    assert len(meas_hsv) == 1
    ann_hsv = cv2.imdecode(np.frombuffer(ann_hsv_bytes, np.uint8), cv2.IMREAD_COLOR)
    assert ann_hsv is not None
    assert _has_light_green_contour_pixels(ann_hsv)

    # 3. ONNX с мок-сессией
    model_file = tmp_path / "plant_seg.onnx"
    model_file.write_bytes(b"fake-onnx")
    fake_input = MagicMock()
    fake_input.name = "images"
    fake_input.shape = [1, 3, 120, 160]
    pred = np.full((1, 1, 120, 160), -6.0, dtype=np.float32)
    pred[0, 0, 30:90, 50:110] = 6.0
    fake_session = MagicMock()
    fake_session.get_inputs.return_value = [fake_input]
    fake_session.run.return_value = [pred]

    with (
        patch("edge_agent.vision.ORT_AVAILABLE", True),
        patch("edge_agent.vision.ort") as mock_ort,
    ):
        mock_ort.InferenceSession.return_value = fake_session
        vp_onnx = VisionPipeline(
            model_path=model_file,
            mock_mode=False,
            weights_path=tmp_path / "w_onnx.json",
        )
        ann_onnx_bytes, _, meas_onnx = vp_onnx.process_capture(
            raw_bytes, segmentation_mode="onnx"
        )
    assert len(meas_onnx) == 1
    ann_onnx = cv2.imdecode(np.frombuffer(ann_onnx_bytes, np.uint8), cv2.IMREAD_COLOR)
    assert ann_onnx is not None
    assert _has_light_green_contour_pixels(ann_onnx)

    # 4. LiveStreamManager._annotate_frame
    live = LiveStreamManager(mode="mock", vision=vp_hsv)
    live.active_camera_id = "mock_cam_0"
    live.segmentation_mode = "hsv"
    ann_live_bytes = live._annotate_frame(raw_bytes)
    ann_live = cv2.imdecode(np.frombuffer(ann_live_bytes, np.uint8), cv2.IMREAD_COLOR)
    assert ann_live is not None
    assert _has_light_green_contour_pixels(ann_live)


def test_watershed_splits_touching_plants_and_keeps_single_plant(tmp_path: Path):
    """При watershed_factor > 0 два соприкасающихся круга разделяются, а одиночный круг остаётся целым."""
    touching_scene = _make_touching_circles_scene(radius=42, center_dx=62)
    touching_bytes = _encode_jpg(touching_scene)

    vp = VisionPipeline(mock_mode=True, weights_path=tmp_path / "cv_weights.json")
    _, meas_merged = vp.segment_plants(touching_bytes, segmentation_mode="hsv")
    assert len(meas_merged) == 1

    vp.set_weights_state({"watershed_factor": 0.55})
    ann_split_bytes, meas_split = vp.segment_plants(
        touching_bytes, segmentation_mode="hsv"
    )
    assert len(meas_split) == 2

    ann_split = cv2.imdecode(np.frombuffer(ann_split_bytes, np.uint8), cv2.IMREAD_COLOR)
    assert ann_split is not None
    assert _has_light_green_contour_pixels(ann_split)

    # Одиночный круг при том же watershed_factor не должен дробиться
    single_scene = np.full((240, 320, 3), (20, 20, 20), dtype=np.uint8)
    cv2.circle(single_scene, (160, 120), 42, (35, 190, 45), -1)
    _, meas_single = vp.segment_plants(single_scene, segmentation_mode="hsv")
    assert len(meas_single) == 1

    # ONNX-ветка также применяет watershed_factor
    model_file = tmp_path / "plant_seg.onnx"
    model_file.write_bytes(b"fake-onnx")
    fake_input = MagicMock()
    fake_input.name = "images"
    fake_input.shape = [1, 3, 240, 360]

    mask_2_circles = np.zeros((240, 360), dtype=np.uint8)
    cv2.circle(mask_2_circles, (149, 120), 42, 255, -1)
    cv2.circle(mask_2_circles, (211, 120), 42, 255, -1)
    logits = np.where(mask_2_circles > 0, 5.0, -5.0).astype(np.float32)[
        np.newaxis, np.newaxis, :, :
    ]

    fake_session = MagicMock()
    fake_session.get_inputs.return_value = [fake_input]
    fake_session.run.return_value = [logits]

    with (
        patch("edge_agent.vision.ORT_AVAILABLE", True),
        patch("edge_agent.vision.ort") as mock_ort,
    ):
        mock_ort.InferenceSession.return_value = fake_session
        vp_onnx = VisionPipeline(
            model_path=model_file,
            mock_mode=False,
            weights_path=tmp_path / "cv_weights_onnx.json",
        )
        _, meas_onnx_1 = vp_onnx.segment_plants(
            touching_bytes, segmentation_mode="onnx"
        )
        assert len(meas_onnx_1) == 1

        vp_onnx.set_weights_state({"watershed_factor": 0.55})
        _, meas_onnx_2 = vp_onnx.segment_plants(
            touching_bytes, segmentation_mode="onnx"
        )
        assert len(meas_onnx_2) == 2


def test_adaptive_weights_thresholds_persistence_and_reset(tmp_path: Path):
    """Смещение s_min, min_area_factor и onnx_threshold меняет сегментацию; веса сохраняются и сбрасываются."""
    weights_file = tmp_path / "cv_weights.json"

    # 1. Влияние s_min и min_area_factor в HSV
    # Бледно-зелёный куст (BGR -> умеренная насыщенность S ≈ 115)
    pale_green = np.full((240, 320, 3), (20, 20, 20), dtype=np.uint8)
    cv2.circle(pale_green, (160, 120), 30, (95, 170, 95), -1)

    vp = VisionPipeline(mock_mode=True, weights_path=weights_file)
    assert vp.is_weights_customized() is False

    _, meas_default = vp.segment_plants(pale_green, segmentation_mode="hsv")
    assert len(meas_default) == 1

    # Высокий порог s_min отсеивает слабонасыщенный объект
    vp.set_weights_state({"s_min": 180})
    assert vp.is_weights_customized() is True
    _, meas_high_s = vp.segment_plants(pale_green, segmentation_mode="hsv")
    assert len(meas_high_s) == 0

    # Сброс к s_min=80, но высокий min_area_factor отсеивает круг площадью ~2800 px
    vp.set_weights_state({"s_min": 80, "min_area_factor": 10.0})
    _, meas_high_area = vp.segment_plants(pale_green, segmentation_mode="hsv")
    assert len(meas_high_area) == 0

    # Проверка персистентности на диске и загрузки новым экземпляром
    assert weights_file.is_file()
    saved_json = json.loads(weights_file.read_text(encoding="utf-8"))
    assert saved_json["weights"]["min_area_factor"] == 10.0

    vp_reloaded = VisionPipeline(mock_mode=True, weights_path=weights_file)
    assert vp_reloaded.get_weights()["min_area_factor"] == 10.0

    # reset_weights() возвращает заводские значения
    reset_state = vp_reloaded.reset_weights()
    assert reset_state["weights"] == DEFAULT_CV_WEIGHTS
    assert vp_reloaded.is_weights_customized() is False
    _, meas_after_reset = vp_reloaded.segment_plants(
        pale_green, segmentation_mode="hsv"
    )
    assert len(meas_after_reset) == 1

    # 2. Влияние onnx_threshold
    model_file = tmp_path / "plant_seg.onnx"
    model_file.write_bytes(b"fake-onnx")
    fake_input = MagicMock()
    fake_input.name = "images"
    fake_input.shape = [1, 3, 120, 160]
    # Вероятность внутри квадрата = 0.65 (проходит при threshold=0.5, не проходит при 0.8)
    probs = np.full((1, 1, 120, 160), 0.1, dtype=np.float32)
    probs[0, 0, 30:90, 50:110] = 0.65
    fake_session = MagicMock()
    fake_session.get_inputs.return_value = [fake_input]
    fake_session.run.return_value = [probs]

    with (
        patch("edge_agent.vision.ORT_AVAILABLE", True),
        patch("edge_agent.vision.ort") as mock_ort,
    ):
        mock_ort.InferenceSession.return_value = fake_session
        vp_onnx = VisionPipeline(
            model_path=model_file,
            mock_mode=False,
            weights_path=tmp_path / "onnx_weights.json",
        )
        _, meas_thr_low = vp_onnx.segment_plants(pale_green, segmentation_mode="onnx")
        assert len(meas_thr_low) == 1

        vp_onnx.set_weights_state({"onnx_threshold": 0.8})
        _, meas_thr_high = vp_onnx.segment_plants(pale_green, segmentation_mode="onnx")
        assert len(meas_thr_high) == 0


def test_relabel_capture_and_relabel_cli(tmp_path: Path):
    """relabel_capture и relabel_cli выполняют реальную CV-переразметку и обновляют веса."""
    scene = _make_touching_circles_scene(radius=42, center_dx=62)
    raw_path = tmp_path / "raw.jpg"
    weights_path = tmp_path / "cv_weights.json"
    raw_path.write_bytes(_encode_jpg(scene))

    vp = VisionPipeline(mock_mode=True, weights_path=weights_path)
    ann_bytes, _, meas, updated_state = vp.relabel_capture(
        raw_path,
        plant_count=2,
        segmentation_mode="hsv",
    )
    assert len(meas) == 2
    assert updated_state["correction_count"] == 1
    assert updated_state["weights"]["watershed_factor"] > 0.0
    assert weights_path.is_file()

    ann_img = cv2.imdecode(np.frombuffer(ann_bytes, np.uint8), cv2.IMREAD_COLOR)
    assert ann_img is not None
    assert _has_light_green_contour_pixels(ann_img)

    # Проверка вызова relabel_cli через main() с аргументами командной строки
    out_cli_path = tmp_path / "cli_out.jpg"
    exit_code = relabel_cli_main(
        [
            "--raw-path",
            str(raw_path),
            "--out-path",
            str(out_cli_path),
            "--plant-count",
            "2",
            "--segmentation-mode",
            "hsv",
            "--inst-name",
            "Стеллаж-1",
            "--culture-name",
            "Базилик",
        ]
    )
    assert exit_code == 0
    assert out_cli_path.is_file()

    # Проверка запуска как отдельного процесса с JSON по stdin (как это делает сервер)
    stdin_payload = json.dumps(
        {
            "raw_path": str(raw_path),
            "out_path": str(tmp_path / "cli_stdin_out.jpg"),
            "plant_count": 2,
            "segmentation_mode": "hsv",
            "weights_state": {"watershed_factor": 0.55},
            "feedback_already_applied": True,
        }
    )
    proc = subprocess.run(
        [sys.executable, "-m", "edge_agent.vision.relabel_cli"],
        input=stdin_payload,
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_res = json.loads(proc.stdout.strip())
    assert cli_res["ok"] is True
    assert cli_res["plants_count"] == 2
    assert len(cli_res["measurements"]) == 2
    assert (tmp_path / "cli_stdin_out.jpg").is_file()


def test_orchestrator_sync_reset_commands_and_heartbeat(tmp_path: Path):
    """EdgeOrchestrator обрабатывает SYNC_CV_WEIGHTS, RESET_CV_WEIGHTS и HeartbeatResponse.cv_weights."""
    orch, mock_client = _make_orchestrator(tmp_path)

    # Отдельный pipeline у live_stream должен синхронизироваться вместе с self.vision
    live_vision = VisionPipeline(
        mock_mode=True, weights_path=tmp_path / "live_unused.json"
    )
    orch.live_stream.vision = live_vision

    # 1. Команда SYNC_CV_WEIGHTS
    sync_cmd = CommandItem(
        id=101,
        command_type="SYNC_CV_WEIGHTS",
        payload={
            "weights": {
                "s_min": 115,
                "watershed_factor": 0.5,
                "onnx_threshold": 0.42,
            },
            "correction_count": 3,
        },
    )
    orch.handle_command(sync_cmd)

    assert mock_client.send_command_result.call_count == 1
    _, sync_res = mock_client.send_command_result.call_args[0]
    assert sync_res.status == "done"
    assert orch.vision.get_weights()["s_min"] == 115
    assert orch.vision.get_weights()["watershed_factor"] == 0.5
    assert live_vision.get_weights()["s_min"] == 115
    assert orch.config.cv_weights_path.is_file()

    # Невалидный SYNC_CV_WEIGHTS с пустым payload -> error
    bad_sync_cmd = CommandItem(id=102, command_type="SYNC_CV_WEIGHTS", payload={})
    orch.handle_command(bad_sync_cmd)
    _, bad_res = mock_client.send_command_result.call_args[0]
    assert bad_res.status == "error"

    # 2. Команда RESET_CV_WEIGHTS
    reset_cmd = CommandItem(id=103, command_type="RESET_CV_WEIGHTS", payload={})
    orch.handle_command(reset_cmd)
    _, reset_res = mock_client.send_command_result.call_args[0]
    assert reset_res.status == "done"
    assert orch.vision.get_weights() == DEFAULT_CV_WEIGHTS
    assert live_vision.get_weights() == DEFAULT_CV_WEIGHTS
    assert orch.vision.is_weights_customized() is False

    # 3. HeartbeatResponse.cv_weights обновляет self.vision, live_stream.vision и сохраняет JSON
    hb_resp = SimpleNamespace(
        capture_interval_hours=2,
        debug_mode=False,
        active_installations=[],
        capture_delay_sec=1.5,
        mock_capture_interval_sec=10,
        global_light_mode="default",
        global_flash_mode="default",
        cv_weights={
            "weights": {"h_min": 25, "watershed_factor": 0.65},
            "correction_count": 4,
        },
    )
    mock_client.send_heartbeat.return_value = hb_resp
    orch.perform_heartbeat()

    assert orch.vision.get_weights()["h_min"] == 25
    assert orch.vision.get_weights()["watershed_factor"] == 0.65
    assert live_vision.get_weights()["watershed_factor"] == 0.65
    persisted = json.loads(orch.config.cv_weights_path.read_text(encoding="utf-8"))
    assert persisted["weights"]["watershed_factor"] == 0.65
    assert persisted["correction_count"] == 4

    # Следующий heartbeat проверяет передачу cv_weights_customized / cv_correction_count
    orch.perform_heartbeat()
    hb_req = mock_client.send_heartbeat.call_args[0][0]
    sw_fields = HeartbeatSoftware.model_fields
    if "cv_weights_customized" in sw_fields:
        assert hb_req.software.cv_weights_customized is True
    if "cv_correction_count" in sw_fields:
        assert hb_req.software.cv_correction_count == 4


def test_config_cv_weights_path(tmp_path: Path, monkeypatch):
    """EdgeConfig корректно читает CV_WEIGHTS_PATH и задаёт путь по умолчанию."""
    env_file = tmp_path / ".env"
    env_file.write_text("EDGE_API_KEY=test-key\n", encoding="utf-8")
    monkeypatch.delenv("CV_WEIGHTS_PATH", raising=False)

    cfg_default = load_config(env_file)
    assert cfg_default.cv_weights_path == DEFAULT_CV_WEIGHTS_PATH

    monkeypatch.setenv("CV_WEIGHTS_PATH", "edge_agent/vision/custom_weights.json")
    cfg_custom = load_config(env_file)
    assert (
        cfg_custom.cv_weights_path
        == (REPO_ROOT / "edge_agent" / "vision" / "custom_weights.json").resolve()
    )


def test_relabel_cli_isolated_without_weights_path_and_area_value_consistency(
    tmp_path: Path, capsys
):
    """relabel_cli без --weights-path/--persist не пишет в repo cv_weights.json, а --area-value согласуется с разметкой."""
    scene = np.full((240, 320, 3), (20, 20, 20), dtype=np.uint8)
    # Ядро высокой насыщенности + бледно-зелёная кайма вокруг, чтобы порог влиял на площадь
    cv2.circle(scene, (160, 120), 42, (90, 175, 90), -1)
    cv2.circle(scene, (160, 120), 26, (25, 195, 35), -1)
    raw_path = tmp_path / "raw_area.jpg"
    out_path = tmp_path / "ann_area.jpg"
    raw_path.write_bytes(_encode_jpg(scene))

    weights_existed_before = DEFAULT_CV_WEIGHTS_PATH.exists()
    mtime_before = (
        DEFAULT_CV_WEIGHTS_PATH.stat().st_mtime if weights_existed_before else None
    )

    exit_code = relabel_cli_main(
        [
            "--raw-path",
            str(raw_path),
            "--out-path",
            str(out_path),
            "--plant-count",
            "1",
            "--area-value",
            "5400",
            "--feedback-applied",
            "--segmentation-mode",
            "hsv",
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    cli_res = json.loads(captured.out.strip())
    assert cli_res["ok"] is True
    assert cli_res["plants_count"] == 1
    assert out_path.is_file()

    # Проверка консистентности total_area_px в CLI и суммы по measurements
    meas_sum_px = round(sum(float(m["area_px"]) for m in cli_res["measurements"]), 2)
    assert cli_res["total_area_px"] == meas_sum_px
    assert cli_res["total_area_px"] > 3500

    # Проверка отсутствия записи в DEFAULT_CV_WEIGHTS_PATH в репозитории
    if weights_existed_before:
        assert DEFAULT_CV_WEIGHTS_PATH.stat().st_mtime == mtime_before
    else:
        assert not DEFAULT_CV_WEIGHTS_PATH.exists()
