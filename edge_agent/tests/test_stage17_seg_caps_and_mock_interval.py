import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from edge_agent.config import EdgeConfig
from edge_agent.live_stream import LiveStreamManager
from edge_agent.orchestrator import EdgeOrchestrator
from edge_agent.vision import VisionPipeline
from shared.schemas import (
    CommandInstallation,
    CommandItem,
    HeartbeatActiveInstallation,
    HeartbeatResponse,
    HeartbeatSoftware,
)


def test_vision_get_segmentation_capabilities_cases(tmp_path: Path):
    """VisionPipeline.get_segmentation_capabilities() отражает ORT, файл модели и ошибку загрузки."""
    model_file = tmp_path / "plant_seg.onnx"
    model_file.write_bytes(b"fake-onnx")

    # 1. ONNX полностью доступен
    with (
        patch("edge_agent.vision.ORT_AVAILABLE", True),
        patch("edge_agent.vision.ort", MagicMock()),
    ):
        vp_ok = VisionPipeline(model_path=model_file, mock_mode=True)
        caps_ok = vp_ok.get_segmentation_capabilities()
        assert caps_ok == {
            "available_modes": ["onnx", "hsv"],
            "onnx_available": True,
            "hsv_available": True,
            "onnx_unavailable_reason": None,
        }

    # 2. onnxruntime не установлен
    with (
        patch("edge_agent.vision.ORT_AVAILABLE", False),
        patch("edge_agent.vision.ort", None),
    ):
        vp_no_ort = VisionPipeline(model_path=model_file, mock_mode=True)
        caps_no_ort = vp_no_ort.get_segmentation_capabilities()
        assert caps_no_ort["available_modes"] == ["hsv"]
        assert caps_no_ort["onnx_available"] is False
        assert caps_no_ort["hsv_available"] is True
        assert caps_no_ort["onnx_unavailable_reason"] == "onnxruntime не установлен"

    # 3. Файл модели отсутствует
    with (
        patch("edge_agent.vision.ORT_AVAILABLE", True),
        patch("edge_agent.vision.ort", MagicMock()),
    ):
        vp_no_file = VisionPipeline(
            model_path=tmp_path / "missing.onnx", mock_mode=False
        )
        caps_no_file = vp_no_file.get_segmentation_capabilities()
        assert caps_no_file["available_modes"] == ["hsv"]
        assert caps_no_file["onnx_available"] is False
        assert caps_no_file["hsv_available"] is True
        assert caps_no_file["onnx_unavailable_reason"] == "Файл ONNX-модели не найден"

    # 4. Фатальная ошибка загрузки модели
    with (
        patch("edge_agent.vision.ORT_AVAILABLE", True),
        patch("edge_agent.vision.ort") as mock_ort,
    ):
        mock_ort.InferenceSession.side_effect = RuntimeError("broken onnx")
        vp_fail = VisionPipeline(model_path=model_file, mock_mode=False)
        assert vp_fail._ensure_session() is None
        caps_fail = vp_fail.get_segmentation_capabilities()
        assert caps_fail["available_modes"] == ["hsv"]
        assert caps_fail["onnx_available"] is False
        assert (
            caps_fail["onnx_unavailable_reason"] == "Не удалось загрузить ONNX-модель"
        )


def test_orchestrator_heartbeat_sends_segmentation_capabilities(tmp_path: Path):
    """EdgeOrchestrator снимает capabilities у vision и безопасно передаёт их в HeartbeatSoftware."""
    model_file = tmp_path / "plant_seg.onnx"
    model_file.write_bytes(b"fake-onnx")

    cfg = EdgeConfig(
        edge_api_key="k",
        hardware_mode="mock",
        mock_cameras=True,
        offline_queue_dir=tmp_path / "queue",
        model_path=model_file,
    )
    mock_client = MagicMock()
    mock_client.send_heartbeat.return_value = HeartbeatResponse(
        capture_interval_hours=1,
        debug_mode=False,
        active_installations=[],
    )

    with (
        patch("edge_agent.vision.ORT_AVAILABLE", True),
        patch("edge_agent.vision.ort", MagicMock()),
    ):
        orch = EdgeOrchestrator(config=cfg, client=mock_client)
        orch.perform_heartbeat()

    req = mock_client.send_heartbeat.call_args[0][0]
    sw = req.software
    assert sw.model_name == "plant_seg.onnx"
    if "available_segmentation_modes" in HeartbeatSoftware.model_fields:
        assert sw.available_segmentation_modes == ["onnx", "hsv"]
    if "onnx_available" in HeartbeatSoftware.model_fields:
        assert sw.onnx_available is True
    if "onnx_unavailable_reason" in HeartbeatSoftware.model_fields:
        assert sw.onnx_unavailable_reason is None


def test_live_stream_segmentation_mode_on_the_fly_and_fallback(tmp_path: Path, caplog):
    """LiveStreamManager переключает segmentation_mode на лету (onnx <-> hsv), сохраняет его при start и делает фолбэк."""
    model_file = tmp_path / "plant_seg.onnx"
    model_file.write_bytes(b"fake-onnx")

    # 1. При недоступном ONNX set_segmentation_mode('onnx') делает фолбэк в 'hsv' с warning
    with (
        patch("edge_agent.vision.ORT_AVAILABLE", False),
        patch("edge_agent.vision.ort", None),
    ):
        vp_no_onnx = VisionPipeline(model_path=model_file, mock_mode=True)
        mgr_fb = LiveStreamManager(
            mode="mock", mock_cameras=True, client=MagicMock(), vision=vp_no_onnx
        )
        assert mgr_fb.segmentation_mode == "hsv"
        with caplog.at_level("WARNING"):
            mgr_fb.set_segmentation_mode("onnx")
        assert mgr_fb.segmentation_mode == "hsv"
        assert any("недоступен" in r.message for r in caplog.records)

    # 2. В _push_loop ответ send_live_frame немедленно меняет segmentation_mode на следующем же кадре без перезапуска
    with (
        patch("edge_agent.vision.ORT_AVAILABLE", True),
        patch("edge_agent.vision.ort", MagicMock()),
    ):
        vp_ok = VisionPipeline(model_path=model_file, mock_mode=True)
        seen_modes: list[str] = []

        def fake_process_capture(image_bytes, **kwargs):
            seen_modes.append(kwargs.get("segmentation_mode"))
            return image_bytes, None, []

        vp_ok.process_capture = fake_process_capture  # type: ignore[method-assign]

        responses = iter(
            [
                {
                    "mode": "annotated",
                    "segmentation_mode": "hsv",
                    "active_subscribers": 1,
                },
                {
                    "mode": "annotated",
                    "segmentation_mode": "onnx",
                    "active_subscribers": 1,
                },
                {
                    "mode": "annotated",
                    "segmentation_mode": "hsv",
                    "active_subscribers": 1,
                },
            ]
        )
        stop_after = threading.Event()

        mock_client = MagicMock()

        def fake_send_live_frame(**_kwargs):
            try:
                return next(responses)
            except StopIteration:
                stop_after.set()
                return {
                    "mode": "annotated",
                    "segmentation_mode": "hsv",
                    "active_subscribers": 1,
                }

        mock_client.send_live_frame.side_effect = fake_send_live_frame

        mgr = LiveStreamManager(
            mode="mock", mock_cameras=True, client=mock_client, vision=vp_ok
        )
        # Предварительно выставленный режим НЕ сбрасывается в start()
        mgr.set_segmentation_mode("onnx")
        assert mgr.start("cam-live-seg") is True
        try:
            assert mgr.segmentation_mode == "onnx"
            assert stop_after.wait(timeout=3.0)
        finally:
            mgr.stop()

        # Кадры после ответов send_live_frame получили 'hsv', затем 'onnx' без перезапуска стрима
        assert "hsv" in seen_modes
        assert "onnx" in seen_modes
        assert seen_modes.index("hsv") < seen_modes.index("onnx")


def test_orchestrator_bidirectional_seg_sync_and_start_live_preserves_mode(
    tmp_path: Path,
):
    """Смена режима из send_live_frame синхронизируется в оркестратор, START_LIVE не сбрасывает, а старый heartbeat не затирает."""
    model_file = tmp_path / "plant_seg.onnx"
    model_file.write_bytes(b"fake-onnx")

    cfg = EdgeConfig(
        edge_api_key="k",
        hardware_mode="mock",
        mock_cameras=True,
        offline_queue_dir=tmp_path / "queue",
        model_path=model_file,
    )
    mock_client = MagicMock()
    mock_client.upload_capture.return_value = (201, {"capture_id": 1})

    with (
        patch("edge_agent.vision.ORT_AVAILABLE", True),
        patch("edge_agent.vision.ort", MagicMock()),
    ):
        orch = EdgeOrchestrator(config=cfg, client=mock_client)

        # START_LIVE сразу передаёт segmentation_mode из payload до запуска _push_thread
        with patch.object(orch.live_stream, "_push_loop", lambda: None):
            orch.handle_command(
                CommandItem(
                    id=1,
                    command_type="START_LIVE",
                    payload={
                        "camera_hardware_id": "cam-1",
                        "segmentation_mode": "hsv",
                    },
                )
            )
            assert orch.live_stream.segmentation_mode == "hsv"
            assert orch._camera_segmentation_modes["cam-1"] == "hsv"

            # Имитация ответа send_live_frame -> переключение на onnx в LiveStreamManager
            orch.live_stream.set_segmentation_mode("onnx")
            assert orch._camera_segmentation_modes["cam-1"] == "onnx"

            # После STOP_LIVE и последующем SNAP используется актуальный 'onnx'
            orch.handle_command(CommandItem(id=2, command_type="STOP_LIVE"))
            with patch.object(
                orch.vision,
                "process_capture",
                return_value=(b"\xff\xd8\xff\xd9", None, []),
            ) as mock_pc:
                orch.handle_command(
                    CommandItem(
                        id=3,
                        command_type="SNAP",
                        installation=CommandInstallation(
                            id=1,
                            light_gpio_pin=4,
                            flash_gpio_pin=5,
                            camera_hardware_ids=["cam-1"],
                        ),
                    )
                )
                assert mock_pc.call_args.kwargs["segmentation_mode"] == "onnx"

        # Имитация гонки: heartbeat начался ДО смены режима, а ответ пришёл ПОСЛЕ со старым 'hsv'
        def slow_heartbeat(_req):
            # Пока heartbeat "летит", сменили режим на 'onnx'
            orch.live_stream.active_camera_id = "cam-1"
            orch.live_stream.is_running = True
            orch.live_stream.set_segmentation_mode("onnx")
            return HeartbeatResponse(
                capture_interval_hours=1,
                debug_mode=False,
                active_installations=[
                    HeartbeatActiveInstallation(
                        id=1,
                        light_gpio_pin=4,
                        flash_gpio_pin=5,
                        camera_hardware_ids=["cam-1"],
                        camera_segmentation_modes={"cam-1": "hsv"},
                    )
                ],
            )

        mock_client.send_heartbeat.side_effect = slow_heartbeat
        orch.perform_heartbeat()
        # Устаревший heartbeat не должен затереть свежий режим 'onnx'
        assert orch.live_stream.segmentation_mode == "onnx"
        assert orch._camera_segmentation_modes["cam-1"] == "onnx"


def test_mock_capture_interval_dynamic_and_rpi_ignores(tmp_path: Path):
    """В режиме mock _scheduler_loop применяет динамический mock_capture_interval_sec ко всем камерам, а в rpi игнорирует."""
    # 1. Mock-режим: чтение mock_capture_interval_sec из HeartbeatResponse и запуск для всех камер
    cfg_mock = EdgeConfig(
        edge_api_key="k",
        hardware_mode="mock",
        mock_cameras=True,
        offline_queue_dir=tmp_path / "queue_mock",
    )
    mock_client = MagicMock()
    mock_client.upload_capture.return_value = (201, {"capture_id": 1})
    hb_inst = HeartbeatActiveInstallation(
        id=7,
        light_gpio_pin=4,
        flash_gpio_pin=5,
        camera_hardware_ids=["mock-cam-1", "real-usb-cam-2"],
    )
    # Имитируем ответ сервера с динамическим mock_capture_interval_sec=2 (и после обновления =1)
    mock_client.send_heartbeat.return_value = SimpleNamespace(
        capture_interval_hours=6,
        debug_mode=False,
        active_installations=[hb_inst],
        capture_delay_sec=0.0,
        global_light_mode="default",
        global_flash_mode="default",
        mock_capture_interval_sec=2,
    )

    orch_mock = EdgeOrchestrator(config=cfg_mock, client=mock_client)
    assert orch_mock.mock_capture_interval_sec == 10
    orch_mock.perform_heartbeat()
    assert orch_mock.mock_capture_interval_sec == 2

    # Обновляем динамически на 1 сек и прогоняем _scheduler_loop с ускоренным временем
    mock_client.send_heartbeat.return_value.mock_capture_interval_sec = 1
    orch_mock.perform_heartbeat()
    assert orch_mock.mock_capture_interval_sec == 1

    captured_cams: list[str] = []

    def fake_capture_frame_with_sequence(**kwargs):
        captured_cams.append(kwargs["camera_hardware_id"])
        return b"\xff\xd8\xff\xd9"

    orch_mock.hardware.capture_frame_with_sequence = fake_capture_frame_with_sequence  # type: ignore[method-assign]
    orch_mock.vision.process_capture = lambda b, **_kw: (b, None, [])  # type: ignore[method-assign]

    fake_clock = [100.0]

    def fake_sleep(_sec):
        fake_clock[0] += 0.6
        if fake_clock[0] >= 102.5:
            orch_mock.running.clear()

    with (
        patch(
            "edge_agent.orchestrator.time.monotonic", side_effect=lambda: fake_clock[0]
        ),
        patch("edge_agent.orchestrator.time.sleep", side_effect=fake_sleep),
    ):
        orch_mock.running.set()
        orch_mock._scheduler_loop()

    # Сработал минимум 2 раза по 1 с, и снял обе камеры (и эмулируемую, и реальную)
    assert captured_cams.count("mock-cam-1") >= 2
    assert captured_cams.count("real-usb-cam-2") >= 2

    # 2. RPi-режим: mock_capture_interval_sec полностью игнорируется, работает часовое расписание
    cfg_rpi = EdgeConfig(
        edge_api_key="k",
        hardware_mode="rpi",
        mock_cameras=False,
        capture_interval_hours=1,
        offline_queue_dir=tmp_path / "queue_rpi",
    )
    with patch("edge_agent.orchestrator.HardwareManager", return_value=MagicMock()):
        orch_rpi = EdgeOrchestrator(config=cfg_rpi, client=mock_client)

    orch_rpi.perform_heartbeat()
    # В RPi mock_capture_interval_sec из ответа не должен менять поведение часового планировщика
    trigger_calls: list[bool] = []
    orch_rpi.trigger_scheduled_capture = lambda: trigger_calls.append(True) or "ok"  # type: ignore[method-assign]

    sleep_ticks = [0]

    def rpi_sleep(_sec):
        sleep_ticks[0] += 1
        if sleep_ticks[0] >= 2:
            orch_rpi.running.clear()

    # Фиксируем минуту != 0, чтобы часовой слот не сработал, а секундный mock-цикл точно не запускался
    from datetime import UTC, datetime

    fixed_dt = datetime(2026, 11, 30, 12, 35, 0, tzinfo=UTC)
    with (
        patch("edge_agent.orchestrator.time.sleep", side_effect=rpi_sleep),
        patch("edge_agent.orchestrator.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = fixed_dt
        orch_rpi.running.set()
        orch_rpi._scheduler_loop()

    assert trigger_calls == []
    # Защита от неиспользуемой переменной времени в тесте
    assert isinstance(time.monotonic(), float)


def test_mock_mode_ignores_test_capture_interval_and_applies_heartbeat_mock_interval(
    tmp_path: Path, caplog
):
    """В mock-режиме при test_capture_interval_sec=10 HeartbeatResponse(mock_capture_interval_sec=30) меняет интервал на 30 и пишет [MOCK_INTERVAL=30s]."""
    cfg = EdgeConfig(
        edge_api_key="k",
        hardware_mode="mock",
        mock_cameras=True,
        test_capture_interval_sec=10,
        offline_queue_dir=tmp_path / "queue",
        cv_weights_path=tmp_path / "cv_weights.json",
    )
    inst = HeartbeatActiveInstallation(
        id=1,
        light_gpio_pin=4,
        flash_gpio_pin=5,
        camera_hardware_ids=["mock-cam-1"],
    )
    mock_client = MagicMock()
    mock_client.upload_capture.return_value = (201, {"capture_id": 1})
    mock_client.send_heartbeat.return_value = HeartbeatResponse(
        capture_interval_hours=1,
        debug_mode=False,
        active_installations=[inst],
        mock_capture_interval_sec=30,
    )

    orch = EdgeOrchestrator(config=cfg, client=mock_client)
    orch.hardware.capture_frame_with_sequence = lambda **_kw: b"\xff\xd8\xff\xd9"  # type: ignore[method-assign]
    orch.vision.process_capture = lambda b, **_kw: (b, None, [])  # type: ignore[method-assign]

    with caplog.at_level("INFO"):
        orch.perform_heartbeat()
    assert orch.mock_capture_interval_sec == 30

    # Проверяем старт: нет пугающего WARNING про тестовый интервал, есть лог про mock_capture_interval_sec
    caplog.clear()
    with (
        caplog.at_level("INFO"),
        patch.object(orch, "_heartbeat_loop", lambda: None),
        patch.object(orch, "_command_poll_loop", lambda: None),
        patch.object(orch, "_scheduler_loop", lambda: None),
    ):
        orch.start()
        orch.stop()

    assert not any("ТЕСТОВЫЙ ИНТЕРВАЛ СЪЁМКИ" in r.message for r in caplog.records)
    assert any("mock_capture_interval_sec" in r.message for r in caplog.records)

    # Проверяем реальный период срабатывания _scheduler_loop: 10с и 20с не срабатывают, 30с срабатывает
    fake_clock = [1000.0]
    captured_at: list[float] = []

    orig_trigger = orch.trigger_scheduled_capture

    def spy_trigger():
        captured_at.append(fake_clock[0])
        return orig_trigger()

    orch.trigger_scheduled_capture = spy_trigger  # type: ignore[method-assign]

    def fake_sleep(_sec):
        fake_clock[0] += 5.0
        if fake_clock[0] > 1032.0:
            orch.running.clear()

    with (
        patch(
            "edge_agent.orchestrator.time.monotonic", side_effect=lambda: fake_clock[0]
        ),
        patch("edge_agent.orchestrator.time.sleep", side_effect=fake_sleep),
    ):
        orch.running.set()
        orch._scheduler_loop()

    assert captured_at == [1030.0]
    assert orch.last_scheduled_debug_log_line is not None
    assert "[MOCK_INTERVAL=30s]" in orch.last_scheduled_debug_log_line
    assert "[TEST_INTERVAL=" not in orch.last_scheduled_debug_log_line
