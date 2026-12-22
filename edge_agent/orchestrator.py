import base64
import logging
import os
import platform
import threading
import time
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import Any

from edge_agent.client import EdgeAPIClient
from edge_agent.config import EdgeConfig
from edge_agent.hardware import HardwareManager, get_hardware_telemetry
from edge_agent.live_stream import LiveStreamManager
from edge_agent.offline_queue import flush_queue, get_queue_count, save_to_queue
from edge_agent.vision import (
    VisionPipeline,
    apply_rgb_to_jpeg_bytes,
    normalize_cv_weights_state,
)
from shared.pins import (
    DEFAULT_COLOR_HEX,
    normalize_hex_color,
    parse_optional_gpio_pins,
)
from shared.schemas import (
    CaptureMeta,
    CommandItem,
    CommandResult,
    HeartbeatActiveInstallation,
    HeartbeatRequest,
    HeartbeatSoftware,
)
from shared.version import get_app_version

logger = logging.getLogger("edge_agent.orchestrator")


class BaseCommandHandler(ABC):
    """Базовый обработчик команды оркестратора со стандартизированной обвязкой."""

    requires_lock: bool = True

    def execute(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        """Выполняет команду с захватом аппаратного мьютекса (при необходимости) и обработкой ошибок."""
        if self.requires_lock:
            # Захват аппаратного мьютекса (с ожиданием до 10.0 с на случай плановой съёмки)
            acquired = orchestrator.hardware.acquire_lock(blocking=True, timeout=10.0)
            if not acquired:
                logger.warning(
                    f"Аппаратный мьютекс занят. Отклонение команды #{cmd.id}"
                )
                orchestrator.client.send_command_result(
                    cmd.id,
                    CommandResult(
                        status="error",
                        result_message="Камера недоступна, попробуйте позже",
                    ),
                )
                return

        try:
            self._run(orchestrator, cmd)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Ошибка при выполнении команды #{cmd.id}: {exc}")
            orchestrator.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message=f"Внутренняя ошибка выполнения: {exc}",
                ),
            )
        finally:
            if self.requires_lock:
                orchestrator.hardware.release_lock()

    @abstractmethod
    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        """Непосредственное выполнение логики конкретной команды."""


class LightCommandHandler(BaseCommandHandler):
    """Обработчик команд управления светом и вспышкой без ожидания мьютекса съёмки."""

    # Команды управления светом/вспышкой не ждут аппаратного мьютекса съёмки:
    # они обновляют целевые состояния под _light_state_lock и пропускают снимаемые пины.
    requires_lock = False

    def __init__(self, is_flash: bool) -> None:
        self.is_flash = is_flash

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_light(cmd, is_flash=self.is_flash)


class RelayTestCommandHandler(BaseCommandHandler):
    """Обработчик команды тестирования реле и RGB-подсветки."""

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_relay_test(cmd)


class ScanCamerasCommandHandler(BaseCommandHandler):
    """Обработчик команды сканирования подключённых камер."""

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_scan_cameras(cmd)


class AutocalibrateCameraCommandHandler(BaseCommandHandler):
    """Обработчик команды автокалибровки камеры."""

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_autocalibrate_camera(cmd)


class SnapCommandHandler(BaseCommandHandler):
    """Обработчик команд одиночного и тестового снимка (SNAP / CAPTURE_TEST)."""

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_snap(cmd)


class StartLiveCommandHandler(BaseCommandHandler):
    """Обработчик команды запуска live-трансляции."""

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_start_live(cmd)


class StopLiveCommandHandler(BaseCommandHandler):
    """Обработчик команды остановки live-трансляции."""

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_stop_live(cmd)


class GetCameraControlsCommandHandler(BaseCommandHandler):
    """Обработчик команды чтения UVC-настроек камеры."""

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_get_camera_controls(cmd)


class SetCameraControlsCommandHandler(BaseCommandHandler):
    """Обработчик команды применения UVC-настроек камеры."""

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_set_camera_controls(cmd)


class AutoColorCalibrateCommandHandler(BaseCommandHandler):
    """Обработчик команды автокалибровки цвета по цветовому маркеру."""

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_auto_color_calibrate(cmd)


class SyncCvWeightsCommandHandler(BaseCommandHandler):
    """Обработчик команды синхронизации весов CV без блокировки съёмки."""

    requires_lock = False

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_sync_cv_weights(cmd)


class ResetCvWeightsCommandHandler(BaseCommandHandler):
    """Обработчик команды сброса весов CV к заводским без блокировки съёмки."""

    requires_lock = False

    def _run(self, orchestrator: "EdgeOrchestrator", cmd: CommandItem) -> None:
        orchestrator._handle_reset_cv_weights(cmd)


class EdgeOrchestrator:
    """Главный оркестратор фоновых циклов Edge-агента."""

    def __init__(
        self,
        config: EdgeConfig,
        client: EdgeAPIClient | None = None,
        hardware: HardwareManager | None = None,
        vision: VisionPipeline | None = None,
    ):
        self.config = config
        self.client = client or EdgeAPIClient(
            base_url=config.server_url,
            api_key=config.edge_api_key,
            upload_timeout=config.upload_timeout_sec,
        )
        self.hardware = hardware or HardwareManager(
            mode=config.hardware_mode,
            relay_active_high=config.relay_active_high,
            v4l_by_id_dir=config.v4l_by_id_dir,
            sys_dir=config.sys_dir,
            mock_overlay_aruco=config.mock_overlay_aruco,
            mock_cameras=config.mock_cameras,
        )
        self.vision = vision or VisionPipeline(
            model_path=config.model_path,
            mock_mode=(config.hardware_mode == "mock"),
            weights_path=config.cv_weights_path,
        )
        self.live_stream = LiveStreamManager(
            mode=config.hardware_mode,
            v4l_by_id_dir=config.v4l_by_id_dir,
            client=self.client,
            mock_cameras=config.mock_cameras,
            vision=self.vision,
            on_segmentation_mode_changed=self._on_live_segmentation_mode_changed,
        )

        self.running = threading.Event()
        self.is_scheduled_capture_running = threading.Event()
        self._flush_lock = threading.Lock()
        self._stopped = False

        # Динамические настройки, получаемые от сервера
        self.capture_interval_hours = config.capture_interval_hours
        self.mock_capture_interval_sec: int = (
            int(config.test_capture_interval_sec)
            if config.test_capture_interval_sec is not None
            else 10
        )
        self.debug_mode = config.debug_mode
        self.global_capture_delay_sec: float = 1.5
        self.active_installations: list[HeartbeatActiveInstallation] = []
        self._initialized_installations: set[tuple[int, int | str, int | str]] = set()
        self._frame_indices: dict[tuple[int, str], int] = {}

        self._heartbeat_thread: threading.Thread | None = None
        self._command_thread: threading.Thread | None = None
        self._scheduler_thread: threading.Thread | None = None

        self._last_scheduled_hour: tuple[int, int, int, int] | None = None
        self.last_scheduled_debug_log_line: str | None = None
        self._camera_rgb: dict[str, tuple[float, float, float]] = {}
        self._last_server_rgb: dict[str, tuple[float, float, float]] = {}
        self._camera_segmentation_modes: dict[str, str] = {}
        self._last_server_segmentation_modes: dict[str, str] = {}
        self._seg_mode_updated_at: dict[str, float] = {}
        self._last_server_light_states: dict[
            int, tuple[bool, bool, str, str, str, str, int, int]
        ] = {}
        self._last_server_global_light_modes: tuple[str, str] | None = None
        snap_handler = SnapCommandHandler()
        self._command_handlers: dict[str, BaseCommandHandler] = {
            "LIGHT_MAIN": LightCommandHandler(is_flash=False),
            "LIGHT_FLASH": LightCommandHandler(is_flash=True),
            "RELAY_TEST": RelayTestCommandHandler(),
            "SCAN_CAMERAS": ScanCamerasCommandHandler(),
            "AUTOCALIBRATE_CAMERA": AutocalibrateCameraCommandHandler(),
            "SNAP": snap_handler,
            "CAPTURE_TEST": snap_handler,
            "START_LIVE": StartLiveCommandHandler(),
            "STOP_LIVE": StopLiveCommandHandler(),
            "GET_CAMERA_CONTROLS": GetCameraControlsCommandHandler(),
            "SET_CAMERA_CONTROLS": SetCameraControlsCommandHandler(),
            "AUTO_COLOR_CALIBRATE": AutoColorCalibrateCommandHandler(),
            "SYNC_CV_WEIGHTS": SyncCvWeightsCommandHandler(),
            "RESET_CV_WEIGHTS": ResetCvWeightsCommandHandler(),
        }

    def start(self) -> None:
        """Запускает фоновые потоки оркестратора."""
        logger.info("Запуск Edge-агента GrowVision...")
        if self.config.hardware_mode == "mock":
            logger.info(
                f"Режим эмуляции: используется динамический mock_capture_interval_sec "
                f"(стартово {self.mock_capture_interval_sec} с)"
            )
        elif self.config.test_capture_interval_sec is not None:
            logger.warning(
                f"ТЕСТОВЫЙ ИНТЕРВАЛ СЪЁМКИ: {self.config.test_capture_interval_sec} с"
            )
        self._stopped = False
        self.running.set()

        # Первичный Heartbeat перед запуском потоков
        self.perform_heartbeat()

        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            name="HeartbeatLoop",
            daemon=True,
        )
        self._command_thread = threading.Thread(
            target=self._command_poll_loop,
            name="CommandPollLoop",
            daemon=True,
        )
        self._scheduler_thread = threading.Thread(
            target=self._scheduler_loop,
            name="SchedulerLoop",
            daemon=True,
        )

        self._heartbeat_thread.start()
        self._command_thread.start()
        self._scheduler_thread.start()
        logger.info("Все фоновые циклы успешно запущены")

    def stop(self) -> None:
        """Останавливает оркестратор и фоновые потоки (идемпотентно)."""
        if self._stopped:
            return
        self._stopped = True
        logger.info("Остановка Edge-агента...")
        self.running.clear()
        if self._heartbeat_thread and self._heartbeat_thread.is_alive():
            self._heartbeat_thread.join(timeout=2.0)
        if self._command_thread and self._command_thread.is_alive():
            self._command_thread.join(timeout=2.0)
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            self._scheduler_thread.join(timeout=2.0)
        self.live_stream.stop()
        self.hardware.cleanup()
        close_fn = getattr(self.client, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"Ошибка при закрытии HTTP-клиента: {exc}")
        logger.info("Edge-агент остановлен")

    @staticmethod
    def _extract_channel_pins(inst: Any, *, is_flash: bool) -> list[int]:
        if inst is None:
            return []
        pins = getattr(inst, "flash_pins" if is_flash else "light_pins", None)
        if isinstance(pins, list) and pins:
            return [int(p) for p in pins]
        raw_pin = getattr(
            inst, "flash_gpio_pin" if is_flash else "light_gpio_pin", None
        )
        return parse_optional_gpio_pins(raw_pin)

    @staticmethod
    def _extract_channel_color(inst: Any, *, is_flash: bool) -> str:
        if inst is None:
            return DEFAULT_COLOR_HEX
        raw_color = getattr(inst, "flash_color" if is_flash else "light_color", None)
        return normalize_hex_color(raw_color, default=DEFAULT_COLOR_HEX)

    @staticmethod
    def _extract_channel_pin_mode(
        inst: Any, *, is_flash: bool, pins: list[int] | None = None
    ) -> str:
        pin_list = (
            pins
            if pins is not None
            else EdgeOrchestrator._extract_channel_pins(inst, is_flash=is_flash)
        )
        default_mode = "pwm" if len(pin_list) == 3 else "relay"
        if inst is None:
            return default_mode
        raw_mode = getattr(
            inst, "flash_pin_mode" if is_flash else "light_pin_mode", None
        )
        if raw_mode is None:
            return default_mode
        norm = str(raw_mode).strip().lower()
        return norm if norm in ("relay", "pwm") else default_mode

    @staticmethod
    def _parse_brightness_or_none(raw_val: Any) -> int | None:
        if raw_val is None:
            return None
        try:
            return max(0, min(100, round(float(raw_val))))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _extract_channel_brightness(inst: Any, *, is_flash: bool) -> int:
        if inst is None:
            return 100
        raw_val = getattr(
            inst, "flash_brightness" if is_flash else "light_brightness", None
        )
        parsed = EdgeOrchestrator._parse_brightness_or_none(raw_val)
        return 100 if parsed is None else parsed

    def init_installations_light(self) -> None:
        """Инициализирует целевые состояния света и вспышки новых установок под аппаратным мьютексом."""
        new_insts = [
            inst
            for inst in self.active_installations
            if (inst.id, inst.light_gpio_pin, inst.flash_gpio_pin)
            not in self._initialized_installations
        ]
        if not new_insts:
            return

        if not self.hardware.acquire_lock(blocking=False):
            logger.debug(
                "Аппаратный мьютекс занят, инициализация света установок отложена до следующего heartbeat"
            )
            return

        try:
            for inst in new_insts:
                l_pins = self._extract_channel_pins(inst, is_flash=False)
                f_pins = self._extract_channel_pins(inst, is_flash=True)
                l_color = self._extract_channel_color(inst, is_flash=False)
                f_color = self._extract_channel_color(inst, is_flash=True)
                l_mode = self._extract_channel_pin_mode(
                    inst, is_flash=False, pins=l_pins
                )
                f_mode = self._extract_channel_pin_mode(
                    inst, is_flash=True, pins=f_pins
                )
                l_brightness = self._extract_channel_brightness(inst, is_flash=False)
                f_brightness = self._extract_channel_brightness(inst, is_flash=True)
                srv_light = bool(getattr(inst, "light_state", True))
                srv_flash = bool(getattr(inst, "flash_state", False))

                if l_pins:
                    l_arg: int | list[int] = l_pins[0] if len(l_pins) == 1 else l_pins
                    self.hardware.set_light(
                        l_arg,
                        srv_light,
                        source="init",
                        color=l_color,
                        pin_mode=l_mode,
                        brightness=l_brightness,
                    )

                if f_pins and set(f_pins) != set(l_pins):
                    f_arg: int | list[int] = f_pins[0] if len(f_pins) == 1 else f_pins
                    self.hardware.set_flash(
                        f_arg,
                        srv_flash,
                        source="init",
                        color=f_color,
                        pin_mode=f_mode,
                        brightness=f_brightness,
                    )

                self._last_server_light_states[inst.id] = (
                    srv_light,
                    srv_flash,
                    l_color,
                    f_color,
                    l_mode,
                    f_mode,
                    l_brightness,
                    f_brightness,
                )
                self._initialized_installations.add(
                    (inst.id, inst.light_gpio_pin, inst.flash_gpio_pin)
                )
            logger.info(
                f"Инициализирован свет для {len(new_insts)} новых установок: {[i.id for i in new_insts]}"
            )
        finally:
            self.hardware.release_lock()

    def sync_installations_light_from_heartbeat(
        self,
        global_light_mode: str = "default",
        global_flash_mode: str = "default",
    ) -> None:
        """Синхронизирует изменившиеся целевые состояния уже инициализированных установок.

        Не блокируется на аппаратном мьютексе и не трогает пины, занятые захватом кадра.
        """
        current_global_modes = (str(global_light_mode), str(global_flash_mode))
        global_modes_changed = (
            self._last_server_global_light_modes is not None
            and self._last_server_global_light_modes != current_global_modes
        )
        self._last_server_global_light_modes = current_global_modes

        ch_setter = getattr(self.hardware, "set_desired_channel_state", None)
        pin_setter = getattr(self.hardware, "set_desired_pin_state", None)
        for inst in self.active_installations:
            l_pins = self._extract_channel_pins(inst, is_flash=False)
            f_pins = self._extract_channel_pins(inst, is_flash=True)
            l_color = self._extract_channel_color(inst, is_flash=False)
            f_color = self._extract_channel_color(inst, is_flash=True)
            l_mode = self._extract_channel_pin_mode(inst, is_flash=False, pins=l_pins)
            f_mode = self._extract_channel_pin_mode(inst, is_flash=True, pins=f_pins)
            l_brightness = self._extract_channel_brightness(inst, is_flash=False)
            f_brightness = self._extract_channel_brightness(inst, is_flash=True)
            key = (inst.id, inst.light_gpio_pin, inst.flash_gpio_pin)
            if key not in self._initialized_installations:
                continue
            srv_light = bool(getattr(inst, "light_state", True))
            srv_flash = bool(getattr(inst, "flash_state", False))
            next_tuple = (
                srv_light,
                srv_flash,
                l_color,
                f_color,
                l_mode,
                f_mode,
                l_brightness,
                f_brightness,
            )
            if (
                not global_modes_changed
                and self._last_server_light_states.get(inst.id) == next_tuple
            ):
                continue
            self._last_server_light_states[inst.id] = next_tuple
            if callable(ch_setter):
                if l_pins:
                    ch_setter(
                        l_pins,
                        srv_light,
                        color=l_color,
                        pin_mode=l_mode,
                        brightness=l_brightness,
                        role="light",
                        apply_if_idle=True,
                        source="heartbeat_sync",
                    )
                if f_pins and set(f_pins) != set(l_pins):
                    ch_setter(
                        f_pins,
                        srv_flash,
                        color=f_color,
                        pin_mode=f_mode,
                        brightness=f_brightness,
                        role="flash",
                        apply_if_idle=True,
                        source="heartbeat_sync",
                    )
            elif callable(pin_setter):
                for p in l_pins:
                    pin_setter(
                        p,
                        srv_light,
                        role="light",
                        apply_if_idle=True,
                        source="heartbeat_sync",
                    )
                if f_pins and set(f_pins) != set(l_pins):
                    for p in f_pins:
                        pin_setter(
                            p,
                            srv_flash,
                            role="flash",
                            apply_if_idle=True,
                            source="heartbeat_sync",
                        )
            else:
                l_arg: int | list[int] = l_pins[0] if len(l_pins) == 1 else l_pins
                self.hardware.set_light(
                    l_arg,
                    srv_light,
                    source="heartbeat_sync",
                    color=l_color,
                    pin_mode=l_mode,
                    brightness=l_brightness,
                )
                if set(f_pins) != set(l_pins):
                    f_arg: int | list[int] = f_pins[0] if len(f_pins) == 1 else f_pins
                    self.hardware.set_flash(
                        f_arg,
                        srv_flash,
                        source="heartbeat_sync",
                        color=f_color,
                        pin_mode=f_mode,
                        brightness=f_brightness,
                    )

    def trigger_async_flush(self) -> None:
        """Запускает выгрузку офлайн-очереди в отдельном потоке под замком (до 10 пакетов)."""

        def _worker():
            if not self._flush_lock.acquire(blocking=False):
                logger.debug("Сброс очереди уже выполняется в другом потоке")
                return
            try:
                sent, skipped, failed = flush_queue(
                    self.config.offline_queue_dir,
                    self.client.upload_capture,
                    max_batch_size=10,
                )
                if sent > 0 or failed > 0:
                    logger.info(
                        f"Сброс офлайн-очереди (поток): отправлено={sent}, оставлено={skipped}, ошибок={failed}"
                    )
            finally:
                self._flush_lock.release()

        threading.Thread(target=_worker, name="QueueFlushWorker", daemon=True).start()

    def _get_vision_capabilities(self) -> dict[str, Any] | None:
        """Безопасно получает capabilities режимов сегментации у VisionPipeline."""
        caps_fn = getattr(self.vision, "get_segmentation_capabilities", None)
        if not callable(caps_fn):
            return None
        caps = caps_fn()
        return caps if isinstance(caps, dict) else None

    def _get_cv_weights_meta(self) -> tuple[bool, int]:
        """Возвращает (cv_weights_customized, cv_correction_count) у активного VisionPipeline."""
        customized = False
        cust_fn = getattr(self.vision, "is_weights_customized", None)
        if callable(cust_fn):
            try:
                customized = bool(cust_fn())
            except Exception:  # noqa: BLE001
                customized = False

        correction_count = 0
        state_fn = getattr(self.vision, "get_weights_state", None)
        if callable(state_fn):
            try:
                state = state_fn()
                if isinstance(state, dict):
                    correction_count = max(
                        0, int(state.get("correction_count", 0) or 0)
                    )
            except Exception:  # noqa: BLE001
                correction_count = 0
        return customized, correction_count

    def _apply_cv_weights_state(
        self,
        raw_weights: dict[str, Any],
        persist: bool = True,
    ) -> dict[str, Any]:
        """Применяет веса/состояние CV к self.vision и live_stream.vision (если создана)."""
        setter = getattr(self.vision, "set_weights_state", None)
        if callable(setter):
            updated_state = setter(raw_weights, persist=persist)
        else:
            updated_state = normalize_cv_weights_state(raw_weights)

        live_vision = getattr(self.live_stream, "vision", None)
        if live_vision is not None and live_vision is not self.vision:
            live_setter = getattr(live_vision, "set_weights_state", None)
            if callable(live_setter):
                live_setter(updated_state, persist=False)
        return updated_state

    def _reset_cv_weights_in_pipelines(self, persist: bool = True) -> dict[str, Any]:
        """Сбрасывает веса CV к заводским в self.vision и live_stream.vision (если создана)."""
        resetter = getattr(self.vision, "reset_weights", None)
        if callable(resetter):
            updated_state = resetter(persist=persist)
        else:
            updated_state = normalize_cv_weights_state(None)

        live_vision = getattr(self.live_stream, "vision", None)
        if live_vision is not None and live_vision is not self.vision:
            live_resetter = getattr(live_vision, "reset_weights", None)
            if callable(live_resetter):
                live_resetter(persist=False)
        return updated_state

    def _sync_cv_weights_from_heartbeat(self, raw_weights: dict[str, Any]) -> None:
        """Применяет веса CV из HeartbeatResponse при изменении относительно локальных."""
        state_fn = getattr(self.vision, "get_weights_state", None)
        if callable(state_fn):
            cur_state = state_fn()
            if isinstance(cur_state, dict):
                target = normalize_cv_weights_state(raw_weights, base_state=cur_state)
                if target.get("weights") == cur_state.get("weights") and int(
                    target.get("correction_count", 0) or 0
                ) == int(cur_state.get("correction_count", 0) or 0):
                    return
        self._apply_cv_weights_state(raw_weights, persist=True)

    def perform_heartbeat(self) -> None:
        """Выполняет одну итерацию отправки Heartbeat и применения конфигурации."""
        hb_started_at = time.monotonic()
        software_kwargs: dict[str, Any] = {
            "edge_version": get_app_version(),
            "python_version": platform.python_version(),
            "model_name": self.vision.get_model_name(),
        }
        caps = self._get_vision_capabilities()
        if caps is not None:
            raw_modes = caps.get("available_modes")
            avail_modes = (
                [m for m in raw_modes if m in ("onnx", "hsv")]
                if isinstance(raw_modes, list)
                else []
            )
            if not avail_modes:
                avail_modes = ["hsv"]
            onnx_avail = bool(caps.get("onnx_available", False))
            onnx_reason = caps.get("onnx_unavailable_reason")
        else:
            avail_modes = ["hsv"]
            onnx_avail = False
            onnx_reason = None

        sw_fields = getattr(HeartbeatSoftware, "model_fields", {}) or {}
        if "available_segmentation_modes" in sw_fields:
            software_kwargs["available_segmentation_modes"] = avail_modes
        if "onnx_available" in sw_fields:
            software_kwargs["onnx_available"] = onnx_avail
        if "onnx_unavailable_reason" in sw_fields:
            software_kwargs["onnx_unavailable_reason"] = onnx_reason
        cv_customized, cv_correction_count = self._get_cv_weights_meta()
        if "cv_weights_customized" in sw_fields:
            software_kwargs["cv_weights_customized"] = cv_customized
        if "cv_correction_count" in sw_fields:
            software_kwargs["cv_correction_count"] = cv_correction_count
        software_info = HeartbeatSoftware(**software_kwargs)

        hardware_info = get_hardware_telemetry(
            gpio_mode=self.config.hardware_mode,
            mock_cameras=self.config.mock_cameras,
        )
        queue_count = get_queue_count(self.config.offline_queue_dir)
        detected_cams = self.hardware.scan_cameras(
            v4l_by_id_dir=self.config.v4l_by_id_dir,
            sys_dir=self.config.sys_dir,
        )

        req = HeartbeatRequest(
            software=software_info,
            hardware=hardware_info,
            offline_queue_count=queue_count,
            detected_cameras=detected_cams,
        )

        resp = self.client.send_heartbeat(req)
        if resp is not None:
            self.capture_interval_hours = resp.capture_interval_hours
            self.debug_mode = resp.debug_mode
            self.active_installations = resp.active_installations
            if getattr(resp, "capture_delay_sec", None) is not None:
                self.global_capture_delay_sec = float(resp.capture_delay_sec)
            if self.config.hardware_mode == "mock":
                raw_mock_interval = getattr(resp, "mock_capture_interval_sec", None)
                if raw_mock_interval is not None:
                    try:
                        self.mock_capture_interval_sec = max(1, int(raw_mock_interval))
                    except (TypeError, ValueError):
                        pass
            logger.debug(
                f"Конфигурация обновлена: интервал={self.capture_interval_hours}ч, "
                f"установок={len(self.active_installations)}, "
                f"задержка_съёмки={self.global_capture_delay_sec}с"
            )

            # Переводим реле активных установок в актуальное целевое состояние
            self.init_installations_light()
            self.sync_installations_light_from_heartbeat(
                global_light_mode=getattr(resp, "global_light_mode", "default"),
                global_flash_mode=getattr(resp, "global_flash_mode", "default"),
            )
            self._sync_rgb_from_installations(self.active_installations)
            self._sync_segmentation_modes_from_installations(
                self.active_installations,
                hb_started_at=hb_started_at,
            )
            resp_cv_weights = getattr(resp, "cv_weights", None)
            if isinstance(resp_cv_weights, dict) and resp_cv_weights:
                self._sync_cv_weights_from_heartbeat(resp_cv_weights)

            if getattr(self.live_stream, "is_running", False) and getattr(
                self.live_stream, "active_camera_id", None
            ):
                self._update_live_camera_context(self.live_stream.active_camera_id)

            # Если в очереди есть неотправленные пакеты, запускаем асинхронный сброс
            if queue_count > 0:
                self.trigger_async_flush()

    def _get_and_inc_frame_index(self, inst_id: int, camera_hw_id: str) -> int:
        """Возвращает текущий frame_index для пары (installation_id, camera_id) и инкрементирует его."""
        idx = self._frame_indices.get((inst_id, camera_hw_id), 0)
        self._frame_indices[(inst_id, camera_hw_id)] = idx + 1
        return idx

    def _heartbeat_loop(self) -> None:
        """Периодический цикл отправки Heartbeat."""
        while self.running.is_set():
            sleep_sec = (
                min(self.config.heartbeat_interval_sec, 5.0)
                if self.config.hardware_mode == "mock"
                else self.config.heartbeat_interval_sec
            )
            time.sleep(sleep_sec)
            if not self.running.is_set():
                break
            try:
                self.perform_heartbeat()
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Исключение в цикле Heartbeat: {exc}")

    def _command_poll_loop(self) -> None:
        """Периодический цикл опроса команд."""
        next_delay = self.config.command_poll_interval_sec
        while self.running.is_set():
            time.sleep(next_delay)
            if not self.running.is_set():
                break
            next_delay = self.config.command_poll_interval_sec
            try:
                commands = self.client.claim_command()
                for cmd in commands:
                    self.handle_command(cmd)
                if commands:
                    next_delay = min(0.05, self.config.command_poll_interval_sec)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Исключение в цикле опроса команд: {exc}")

    def handle_command(self, cmd: CommandItem) -> None:
        """Обрабатывает одну полученную команду."""
        logger.info(f"Получена команда #{cmd.id}: {cmd.command_type}")
        cmd_type = cmd.command_type.upper()

        handler = self._command_handlers.get(cmd_type)
        if handler is None:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message=f"Неизвестная команда: {cmd.command_type}",
                ),
            )
            return

        handler.execute(self, cmd)

    def _handle_light(self, cmd: CommandItem, is_flash: bool) -> None:
        """Обработка команд LIGHT_MAIN и LIGHT_FLASH без блокировки на захвате кадра."""
        payload = cmd.payload if isinstance(cmd.payload, dict) else {}
        fallback_state = True
        if payload.get("state") is not None:
            fallback_state = bool(payload.get("state"))
        elif payload.get("mode") in ("on", "off"):
            fallback_state = payload.get("mode") == "on"

        raw_pin_states = (
            payload.get("pin_states")
            if isinstance(payload.get("pin_states"), dict)
            else None
        )
        raw_inst_states = (
            payload.get("installation_states")
            if isinstance(payload.get("installation_states"), dict)
            else None
        )

        targets = []
        if cmd.is_global and cmd.installations:
            targets = cmd.installations
        elif cmd.installation:
            targets = [cmd.installation]

        target_name = "вспышка" if is_flash else "основной свет"
        if not targets:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message=f"Нет установок для управления ({target_name})",
                ),
            )
            return

        ch_setter = getattr(self.hardware, "set_desired_channel_state", None)
        desired_setter = getattr(self.hardware, "set_desired_pin_state", None)
        applied_values: list[bool] = []
        pin_results: dict[str, bool] = {}
        deferred_pins: list[int] = []
        payload_pins = (
            payload.get("pins") if isinstance(payload.get("pins"), list) else None
        )
        payload_color = payload.get("color")
        payload_pin_mode = payload.get("pin_mode")
        payload_brightness = payload.get("brightness")

        for inst in targets:
            inst_pins = (
                [int(p) for p in payload_pins]
                if payload_pins and not cmd.is_global
                else self._extract_channel_pins(inst, is_flash=is_flash)
            )
            if not inst_pins:
                continue
            l_pins = self._extract_channel_pins(inst, is_flash=False)
            f_pins = self._extract_channel_pins(inst, is_flash=True)
            if (
                is_flash
                and l_pins
                and set(f_pins) == set(l_pins)
                and raw_pin_states is not None
                and not any(str(p) in raw_pin_states for p in inst_pins)
            ):
                continue

            if raw_pin_states is not None and any(
                str(p) in raw_pin_states for p in inst_pins
            ):
                first_present = next(
                    str(p) for p in inst_pins if str(p) in raw_pin_states
                )
                target_state = bool(raw_pin_states[first_present])
            elif raw_inst_states is not None and str(inst.id) in raw_inst_states:
                inst_entry = raw_inst_states[str(inst.id)]
                key = "flash_state" if is_flash else "light_state"
                if isinstance(inst_entry, dict) and key in inst_entry:
                    target_state = bool(inst_entry[key])
                else:
                    target_state = fallback_state
            else:
                target_state = fallback_state

            target_color: str | None = None
            if payload_color is not None and not cmd.is_global:
                target_color = normalize_hex_color(
                    payload_color, default=DEFAULT_COLOR_HEX
                )
            elif raw_inst_states is not None and str(inst.id) in raw_inst_states:
                inst_entry = raw_inst_states[str(inst.id)]
                c_key = "flash_color" if is_flash else "light_color"
                if isinstance(inst_entry, dict) and inst_entry.get(c_key):
                    target_color = normalize_hex_color(
                        inst_entry[c_key], default=DEFAULT_COLOR_HEX
                    )
            if target_color is None:
                target_color = self._extract_channel_color(inst, is_flash=is_flash)

            target_pin_mode: str | None = None
            if payload_pin_mode is not None and not cmd.is_global:
                raw_pm = str(payload_pin_mode).strip().lower()
                if raw_pm in ("relay", "pwm"):
                    target_pin_mode = raw_pm
            elif raw_inst_states is not None and str(inst.id) in raw_inst_states:
                inst_entry = raw_inst_states[str(inst.id)]
                pm_key = "flash_pin_mode" if is_flash else "light_pin_mode"
                if isinstance(inst_entry, dict) and inst_entry.get(pm_key):
                    raw_pm = str(inst_entry[pm_key]).strip().lower()
                    if raw_pm in ("relay", "pwm"):
                        target_pin_mode = raw_pm
            if target_pin_mode is None:
                target_pin_mode = self._extract_channel_pin_mode(
                    inst, is_flash=is_flash, pins=inst_pins
                )

            target_brightness: int | None = None
            if payload_brightness is not None and not cmd.is_global:
                target_brightness = self._parse_brightness_or_none(payload_brightness)
            elif raw_inst_states is not None and str(inst.id) in raw_inst_states:
                inst_entry = raw_inst_states[str(inst.id)]
                br_key = "flash_brightness" if is_flash else "light_brightness"
                if isinstance(inst_entry, dict) and inst_entry.get(br_key) is not None:
                    target_brightness = self._parse_brightness_or_none(
                        inst_entry[br_key]
                    )
            if target_brightness is None:
                target_brightness = self._extract_channel_brightness(
                    inst, is_flash=is_flash
                )

            role = "flash" if is_flash else "light"
            if callable(ch_setter):
                applied_now = ch_setter(
                    inst_pins,
                    target_state,
                    color=target_color,
                    pin_mode=target_pin_mode,
                    brightness=target_brightness,
                    role=role,
                    apply_if_idle=True,
                    source="manual",
                )
                if not applied_now:
                    deferred_pins.extend(inst_pins)
            elif callable(desired_setter):
                for pin in inst_pins:
                    applied_now = desired_setter(
                        pin,
                        target_state,
                        role=role,
                        apply_if_idle=True,
                        source="manual",
                    )
                    if not applied_now:
                        deferred_pins.append(pin)
            elif is_flash:
                arg: int | list[int] = (
                    inst_pins[0] if len(inst_pins) == 1 else inst_pins
                )
                self.hardware.set_flash(
                    arg,
                    target_state,
                    source="manual",
                    color=target_color,
                    pin_mode=target_pin_mode,
                    brightness=target_brightness,
                )
            else:
                arg = inst_pins[0] if len(inst_pins) == 1 else inst_pins
                self.hardware.set_light(
                    arg,
                    target_state,
                    source="manual",
                    color=target_color,
                    pin_mode=target_pin_mode,
                    brightness=target_brightness,
                )

            applied_values.append(target_state)
            for pin in inst_pins:
                pin_results[str(pin)] = target_state

        if applied_values and all(v is True for v in applied_values):
            msg = f"{target_name.capitalize()} успешно включен на {len(targets)} установках"
        elif applied_values and all(v is False for v in applied_values):
            msg = f"{target_name.capitalize()} успешно выключен на {len(targets)} установках"
        else:
            msg = f"{target_name.capitalize()} переведен в режим «По умолчанию» на {len(targets)} установках"

        deferred_note = f", deferred={deferred_pins}" if deferred_pins else ""
        self.client.send_command_result(
            cmd.id,
            CommandResult(
                status="done",
                result_message=msg,
                data={"pin_states": pin_results},
                debug_log_line=(
                    f"[GPIO] {target_name} -> {pin_results} for {[t.id for t in targets]}{deferred_note}"
                ),
            ),
        )

    def _handle_relay_test(self, cmd: CommandItem, duration: float = 3.0) -> None:
        """Обработка команды RELAY_TEST (с плавной радугой для RGB-лент, длительность параметризована)."""
        targets = []
        if cmd.is_global and cmd.installations:
            targets = cmd.installations
        elif cmd.installation:
            targets = [cmd.installation]

        payload_initial: dict[int, bool] = {}
        payload_channels: list[dict[str, Any]] = []
        if cmd.payload and isinstance(cmd.payload, dict):
            raw_initial = cmd.payload.get("initial_states")
            if isinstance(raw_initial, dict):
                for raw_pin, raw_val in raw_initial.items():
                    try:
                        payload_initial[int(raw_pin)] = bool(raw_val)
                    except (TypeError, ValueError):
                        continue
            if isinstance(cmd.payload.get("channels"), list):
                payload_channels = cmd.payload["channels"]

        pins: list[int] = []
        initial_states: dict[int, bool] = {}
        rgb_channels: list[list[int]] = []
        initial_colors: dict[tuple[int, ...], str] = {}
        channel_modes: dict[tuple[int, ...], str] = {}
        initial_brightness: dict[tuple[int, ...], int] = {}
        pin_roles = getattr(self.hardware, "_pin_roles", None)

        for ch in payload_channels:
            if not isinstance(ch, dict):
                continue
            ch_pins = ch.get("pins")
            if not isinstance(ch_pins, list) or not ch_pins:
                continue
            norm_pins = [int(p) for p in ch_pins]
            ch_key = tuple(norm_pins)
            pins.extend(norm_pins)
            ch_role = str(ch.get("role") or "gpio")
            ch_state = ch.get("state")
            for p in norm_pins:
                if isinstance(pin_roles, dict) and (
                    p not in pin_roles or (ch_role != "gpio" and pin_roles[p] == "gpio")
                ):
                    pin_roles[p] = ch_role
                if ch_state is not None:
                    initial_states[p] = bool(ch_state)
                elif p in payload_initial:
                    initial_states[p] = payload_initial[p]
            if ch.get("pin_mode") is not None:
                raw_pm = str(ch["pin_mode"]).strip().lower()
                if raw_pm in ("relay", "pwm"):
                    channel_modes[ch_key] = raw_pm
            if ch.get("brightness") is not None:
                parsed_br = self._parse_brightness_or_none(ch["brightness"])
                if parsed_br is not None:
                    initial_brightness[ch_key] = parsed_br
            if len(norm_pins) == 3:
                if norm_pins not in rgb_channels:
                    rgb_channels.append(norm_pins)
                initial_colors[ch_key] = normalize_hex_color(
                    ch.get("color"), default=DEFAULT_COLOR_HEX
                )

        if not payload_channels:
            for inst in targets:
                l_pins = self._extract_channel_pins(inst, is_flash=False)
                f_pins = self._extract_channel_pins(inst, is_flash=True)
                pins.extend(l_pins + f_pins)

                l_mode = self._extract_channel_pin_mode(
                    inst, is_flash=False, pins=l_pins
                )
                f_mode = self._extract_channel_pin_mode(
                    inst, is_flash=True, pins=f_pins
                )
                l_br = self._extract_channel_brightness(inst, is_flash=False)
                f_br = self._extract_channel_brightness(inst, is_flash=True)
                if l_pins:
                    channel_modes.setdefault(tuple(l_pins), l_mode)
                    initial_brightness.setdefault(tuple(l_pins), l_br)

                    for p in l_pins:
                        if isinstance(pin_roles, dict) and p not in pin_roles:
                            pin_roles[p] = "light"
                        if p in payload_initial:
                            initial_states[p] = payload_initial[p]
                        else:
                            initial_states.setdefault(
                                p, bool(getattr(inst, "light_state", True))
                            )

                if f_pins and set(f_pins) != set(l_pins):
                    channel_modes.setdefault(tuple(f_pins), f_mode)
                    initial_brightness.setdefault(tuple(f_pins), f_br)
                    for p in f_pins:
                        if isinstance(pin_roles, dict) and p not in pin_roles:
                            pin_roles[p] = "flash"
                        if p in payload_initial:
                            initial_states[p] = payload_initial[p]
                        else:
                            initial_states.setdefault(
                                p, bool(getattr(inst, "flash_state", False))
                            )

                if len(l_pins) == 3 and l_pins not in rgb_channels:
                    rgb_channels.append(l_pins)
                    initial_colors.setdefault(
                        tuple(l_pins),
                        self._extract_channel_color(inst, is_flash=False),
                    )
                if len(f_pins) == 3 and f_pins not in rgb_channels:
                    rgb_channels.append(f_pins)
                    initial_colors.setdefault(
                        tuple(f_pins),
                        self._extract_channel_color(inst, is_flash=True),
                    )

        pins = list(dict.fromkeys(pins))

        if not pins:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message="Нет пинов для тестирования реле",
                ),
            )
            return

        ch_setter = getattr(self.hardware, "set_desired_channel_state", None)
        desired_setter = getattr(self.hardware, "set_desired_pin_state", None)
        desired_getter = getattr(self.hardware, "get_desired_pin_state", None)
        if callable(ch_setter):
            for ch_key, ch_mode in channel_modes.items():
                ch_list = list(ch_key)
                ch_role = (
                    pin_roles.get(ch_list[0], "light")
                    if isinstance(pin_roles, dict)
                    else "light"
                )
                ch_desired = (
                    initial_states[ch_list[0]]
                    if ch_list[0] in initial_states
                    else (
                        desired_getter(ch_list[0], False)
                        if callable(desired_getter)
                        else False
                    )
                )
                ch_setter(
                    ch_list,
                    ch_desired,
                    color=initial_colors.get(ch_key, DEFAULT_COLOR_HEX)
                    if len(ch_list) == 3
                    else None,
                    pin_mode=ch_mode,
                    brightness=initial_brightness.get(ch_key),
                    role=ch_role,
                    apply_if_idle=False,
                    source="sync",
                )
            for ch in rgb_channels:
                ch_key = tuple(ch)
                if ch_key in channel_modes:
                    continue
                ch_role = (
                    pin_roles.get(ch[0], "light")
                    if isinstance(pin_roles, dict)
                    else "light"
                )
                ch_desired = (
                    initial_states[ch[0]]
                    if ch[0] in initial_states
                    else (
                        desired_getter(ch[0], False)
                        if callable(desired_getter)
                        else False
                    )
                )
                ch_setter(
                    ch,
                    ch_desired,
                    color=initial_colors.get(ch_key, DEFAULT_COLOR_HEX),
                    brightness=initial_brightness.get(ch_key),
                    role=ch_role,
                    apply_if_idle=False,
                    source="sync",
                )
        if callable(desired_setter):
            for pin in pins:
                if pin in payload_initial:
                    role = (
                        pin_roles.get(pin, "gpio")
                        if isinstance(pin_roles, dict)
                        else "gpio"
                    )
                    desired_setter(
                        pin,
                        payload_initial[pin],
                        role=role,
                        apply_if_idle=False,
                        source="sync",
                    )

        test_kwargs: dict[str, Any] = {
            "duration": duration,
            "initial_states": initial_states,
        }
        if rgb_channels:
            test_kwargs["rgb_channels"] = rgb_channels
        if initial_colors:
            test_kwargs["initial_colors"] = initial_colors
        if channel_modes:
            test_kwargs["channel_modes"] = channel_modes
        if initial_brightness:
            test_kwargs["initial_brightness"] = initial_brightness

        restored = self.hardware.test_relay(pins, **test_kwargs)
        if not isinstance(restored, dict):
            restored = {pin: self.hardware.get_pin_state(pin) for pin in pins}
        self.client.send_command_result(
            cmd.id,
            CommandResult(
                status="done",
                result_message=f"Тест реле успешно завершен для пинов {pins}",
                data={"pin_states": {str(p): bool(v) for p, v in restored.items()}},
                debug_log_line=f"[GPIO] RELAY_TEST done for pins {pins}: {restored}",
            ),
        )

    def _handle_scan_cameras(self, cmd: CommandItem) -> None:
        """Обработка команды SCAN_CAMERAS."""
        scanned = self.hardware.scan_cameras(
            v4l_by_id_dir=self.config.v4l_by_id_dir,
            sys_dir=self.config.sys_dir,
        )
        hw_ids = [c.hardware_id for c in scanned]
        self.client.send_command_result(
            cmd.id,
            CommandResult(
                status="done",
                result_message=f"Обнаружено камер: {len(scanned)}",
                scanned_cameras=scanned,
                debug_log_line=f"[CAM] scan_cameras -> found {len(scanned)}: {hw_ids}",
            ),
        )

    def _handle_autocalibrate_camera(self, cmd: CommandItem) -> None:
        """Обработка команды AUTOCALIBRATE_CAMERA."""
        cam_hw_id = None
        if cmd.payload and isinstance(cmd.payload, dict):
            cam_hw_id = cmd.payload.get("camera_hardware_id")

        if not cam_hw_id and cmd.installation and cmd.installation.camera_hardware_ids:
            cam_hw_id = cmd.installation.camera_hardware_ids[0]

        if not cam_hw_id:
            detected = self.hardware.scan_cameras(
                v4l_by_id_dir=self.config.v4l_by_id_dir,
                sys_dir=self.config.sys_dir,
            )
            if detected:
                cam_hw_id = detected[0].hardware_id

        if not cam_hw_id:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message="Камера для калибровки не найдена или не указана",
                ),
            )
            return

        profile = self.hardware.calibrate_camera(cam_hw_id)
        msg = profile.summary_text()
        self._sync_camera_controls_to_server(
            cam_hw_id,
            current_format=profile.pixel_format,
            current_resolution=f"{profile.max_width}x{profile.max_height}",
        )
        self.client.send_command_result(
            cmd.id,
            CommandResult(
                status="done",
                result_message=msg,
                debug_log_line=f"[CAM] AUTOCALIBRATE_CAMERA {cam_hw_id} -> {profile.summary_text()}",
            ),
        )

    def _resolve_camera_dev_path(self, hw_id: str | None) -> str:
        """Возвращает реальный путь к /dev/videoX для указанного hardware_id."""
        if not hw_id:
            return "/dev/video0"
        resolver = getattr(self.hardware, "resolve_device_path", None)
        if callable(resolver):
            resolved = resolver(hw_id)
            if resolved:
                return resolved
        candidate = self.config.v4l_by_id_dir / hw_id
        if candidate.exists():
            return os.path.realpath(str(candidate))
        return f"/dev/v4l/by-id/{hw_id}"

    @property
    def _use_mock_cameras(self) -> bool:
        return self.config.hardware_mode == "mock" and self.config.mock_cameras

    def _query_and_sync_controls(
        self,
        hw_id: str,
        current_format: str | None = None,
        current_resolution: str | None = None,
        sync_to_server: bool = True,
    ) -> tuple[list[dict], list[dict]]:
        """Опрашивает форматы и V4L2-контролы камеры и при необходимости отправляет их на сервер."""
        from edge_agent.camera_controls import (
            query_camera_controls,
            query_camera_formats_and_sizes,
        )

        is_mock = self._use_mock_cameras
        dev_path = self._resolve_camera_dev_path(hw_id)
        formats = query_camera_formats_and_sizes(dev_path, mock_mode=is_mock)
        controls = query_camera_controls(dev_path, mock_mode=is_mock)
        if sync_to_server and (
            is_mock or formats or controls or current_format or current_resolution
        ):
            self.client.send_camera_controls_state(
                hardware_id=hw_id,
                formats=formats,
                controls=controls,
                current_format=current_format,
                current_resolution=current_resolution,
            )
        return formats, controls

    def _sync_camera_controls_to_server(
        self,
        hw_id: str,
        current_format: str | None = None,
        current_resolution: str | None = None,
    ) -> None:
        """Безопасно синхронизирует форматы и контролы камеры с сервером."""
        try:
            self._query_and_sync_controls(
                hw_id,
                current_format=current_format,
                current_resolution=current_resolution,
                sync_to_server=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Не удалось синхронизировать контролы {hw_id}: {exc}")

    def _update_live_camera_context(self, hw_id: str, inst: Any = None) -> None:
        """Передаёт в LiveStreamManager данные установки для CV-разметки."""
        setter = getattr(self.live_stream, "set_camera_context", None)
        if not callable(setter):
            return
        target_inst = inst
        if target_inst is None:
            for item in self.active_installations:
                if hw_id in (getattr(item, "camera_hardware_ids", None) or []):
                    target_inst = item
                    break
        if target_inst is not None:
            setter(
                inst_name=getattr(target_inst, "name", None),
                culture_name=getattr(target_inst, "culture_name", None),
                aruco_size_mm=getattr(target_inst, "aruco_size_mm", None),
            )
        else:
            setter()

    def _capture_via_live_snapshot(
        self, inst: Any, cam_hw_id: str, inst_delay: float
    ) -> bytes | None:
        """Пробует захватить кадр через /snapshot работающего ustreamer без паузы стрима."""
        snapshot_fn = getattr(self.live_stream, "capture_ustreamer_snapshot", None)
        if not callable(snapshot_fn):
            return None

        # Быстрая предварительная проверка доступности ustreamer /snapshot до переключения реле
        if getattr(self.live_stream, "process", None) is None:
            return None

        # Изоляция разрешения Live от сохраняемых снимков: при Live ниже 720p
        # (когда камера умеет выше) или с другими пропорциями уходим в нативный захват.
        if not getattr(self.hardware, "use_mock_cameras", False):
            from edge_agent.hardware import STANDARD_CAPTURE_HEIGHT

            live_w = getattr(self.live_stream, "current_width", None)
            live_h = getattr(self.live_stream, "current_height", None)
            if isinstance(live_h, int) and live_h > 0:
                prof_w: int | None = None
                prof_h: int | None = None
                try:
                    prof = self.hardware.get_camera_profile(cam_hw_id)
                    pw = getattr(prof, "max_width", None)
                    ph = getattr(prof, "max_height", None)
                    if isinstance(pw, int) and pw > 0:
                        prof_w = pw
                    if isinstance(ph, int) and ph > 0:
                        prof_h = ph
                except Exception:  # noqa: BLE001
                    prof_w = None
                    prof_h = None

                if (
                    live_h < STANDARD_CAPTURE_HEIGHT
                    and prof_h is not None
                    and prof_h > live_h
                ):
                    logger.info(
                        f"[SNAP] Live {cam_hw_id} в {live_h}p (< {STANDARD_CAPTURE_HEIGHT}p), "
                        f"штатный режим {prof_h}p — fallback на нативный захват"
                    )
                    return None

                if (
                    isinstance(live_w, int)
                    and live_w > 0
                    and prof_w is not None
                    and prof_h is not None
                    and abs((live_w / float(live_h)) - (prof_w / float(prof_h))) > 0.08
                ):
                    logger.info(
                        f"[SNAP] Пропорции Live {live_w}x{live_h} отличаются "
                        f"от штатного {prof_w}x{prof_h} — fallback на нативный захват"
                    )
                    return None

        l_pins = self._extract_channel_pins(inst, is_flash=False)
        f_pins = self._extract_channel_pins(inst, is_flash=True)
        has_light = bool(l_pins)
        has_flash = bool(f_pins)
        l_color = self._extract_channel_color(inst, is_flash=False)
        f_color = self._extract_channel_color(inst, is_flash=True)
        l_mode = self._extract_channel_pin_mode(inst, is_flash=False, pins=l_pins)
        f_mode = self._extract_channel_pin_mode(inst, is_flash=True, pins=f_pins)
        l_brightness = self._extract_channel_brightness(inst, is_flash=False)
        f_brightness = self._extract_channel_brightness(inst, is_flash=True)
        light_arg: int | list[int] | None = (
            (l_pins[0] if len(l_pins) == 1 else l_pins) if has_light else None
        )
        flash_arg: int | list[int] | None = (
            (f_pins[0] if len(f_pins) == 1 else f_pins) if has_flash else None
        )
        same_pins = has_light and has_flash and (set(l_pins) == set(f_pins))
        begin_fn = getattr(self.hardware, "begin_capture_pins", None)
        end_fn = getattr(self.hardware, "end_capture_pins", None)
        prev_light_state: bool | None = None
        prev_flash_state: bool | None = None
        if has_flash and not callable(end_fn):
            for reader_name in ("get_desired_pin_state", "get_pin_state"):
                state_reader = getattr(self.hardware, reader_name, None)
                if not callable(state_reader):
                    continue
                if has_light and prev_light_state is None:
                    val = state_reader(l_pins[0])
                    if isinstance(val, bool):
                        prev_light_state = val
                if not same_pins and prev_flash_state is None:
                    val = state_reader(f_pins[0])
                    if isinstance(val, bool):
                        prev_flash_state = val

            if has_light and prev_light_state is None:
                if bool(getattr(inst, "day_night_enabled", False)):
                    day_start = getattr(inst, "day_start", None)
                    day_end = getattr(inst, "day_end", None)
                    if day_start and day_end:
                        try:
                            from shared.light_cycle import is_day_phase

                            prev_light_state = is_day_phase(
                                str(day_start),
                                str(day_end),
                                now_time=datetime.now().time(),
                            )
                        except (TypeError, ValueError):
                            prev_light_state = (
                                getattr(inst, "day_night_phase", None) != "night"
                            )
                    else:
                        prev_light_state = (
                            getattr(inst, "day_night_phase", None) != "night"
                        )
                else:
                    prev_light_state = True

            if not same_pins and prev_flash_state is None:
                prev_flash_state = False
        if (has_light or has_flash) and callable(begin_fn):
            begin_fn(
                light_arg,
                flash_arg,
                light_color=l_color,
                flash_color=f_color,
                light_pin_mode=l_mode,
                flash_pin_mode=f_mode,
                light_brightness=l_brightness,
                flash_brightness=f_brightness,
            )
        try:
            if has_light and has_flash and not same_pins:
                self.hardware.set_light(
                    light_arg,
                    False,
                    source="capture_warmup",
                    pin_mode=l_mode,
                    brightness=l_brightness,
                )
                self.hardware.set_flash(
                    flash_arg,
                    True,
                    source="capture_warmup",
                    color=DEFAULT_COLOR_HEX,
                    pin_mode=f_mode,
                    brightness=f_brightness,
                )
            elif same_pins:
                self.hardware.set_light(
                    light_arg,
                    True,
                    source="capture_warmup",
                    color=DEFAULT_COLOR_HEX,
                    pin_mode=l_mode,
                    brightness=l_brightness,
                )
            elif has_flash:
                self.hardware.set_flash(
                    flash_arg,
                    True,
                    source="capture_warmup",
                    color=DEFAULT_COLOR_HEX,
                    pin_mode=f_mode,
                    brightness=f_brightness,
                )
            # Если задан только свет (без вспышки) — не выключаем его; если оба пусты — GPIO не трогаем

            if self.config.hardware_mode != "mock":
                switch_pause = (
                    max(0.5, self.config.relay_switch_delay_ms / 1000.0)
                    if (has_light and has_flash and not same_pins)
                    else (0.5 if has_flash else 0.0)
                )
                total_delay = switch_pause + max(0.0, float(inst_delay))
                if total_delay > 0:
                    time.sleep(total_delay)

            snap = snapshot_fn(cam_hw_id)
            if isinstance(snap, (bytes, bytearray)) and len(snap) > 0:
                return bytes(snap)
            return None
        finally:
            if has_light or has_flash:
                if callable(end_fn):
                    end_fn(
                        light_arg,
                        flash_arg,
                        light_pin_mode=l_mode,
                        flash_pin_mode=f_mode,
                        light_brightness=l_brightness,
                        flash_brightness=f_brightness,
                    )
                else:
                    if same_pins:
                        self.hardware.set_light(
                            light_arg,
                            bool(prev_light_state),
                            source="capture_warmup",
                            color=l_color or DEFAULT_COLOR_HEX,
                            pin_mode=l_mode,
                            brightness=l_brightness,
                        )
                    else:
                        if has_flash:
                            flash_restore_kwargs: dict[str, Any] = {
                                "source": "capture_warmup",
                                "pin_mode": f_mode,
                                "brightness": f_brightness,
                            }
                            if f_color:
                                flash_restore_kwargs["color"] = f_color
                            self.hardware.set_flash(
                                flash_arg,
                                bool(prev_flash_state),
                                **flash_restore_kwargs,
                            )
                        if has_light and has_flash:
                            self.hardware.set_light(
                                light_arg,
                                bool(prev_light_state),
                                source="capture_warmup",
                                pin_mode=l_mode,
                                brightness=l_brightness,
                            )

    def _call_capture_sequence(
        self,
        *,
        inst: Any,
        cam_hw_id: str,
        warmup_frames: int,
        switch_delay_ms: int,
        capture_delay_sec: float,
        frame_index: int,
    ) -> bytes:
        l_pins = self._extract_channel_pins(inst, is_flash=False)
        f_pins = self._extract_channel_pins(inst, is_flash=True)
        l_color = self._extract_channel_color(inst, is_flash=False)
        f_color = self._extract_channel_color(inst, is_flash=True)
        l_mode = self._extract_channel_pin_mode(inst, is_flash=False, pins=l_pins)
        f_mode = self._extract_channel_pin_mode(inst, is_flash=True, pins=f_pins)
        l_brightness = self._extract_channel_brightness(inst, is_flash=False)
        f_brightness = self._extract_channel_brightness(inst, is_flash=True)
        light_arg: int | list[int] | None = (
            (l_pins[0] if len(l_pins) == 1 else l_pins) if l_pins else None
        )
        flash_arg: int | list[int] | None = (
            (f_pins[0] if len(f_pins) == 1 else f_pins) if f_pins else None
        )
        return self.hardware.capture_frame_with_sequence(
            camera_hardware_id=cam_hw_id,
            light_pin=light_arg,
            flash_pin=flash_arg,
            warmup_frames=warmup_frames,
            switch_delay_ms=switch_delay_ms,
            capture_delay_sec=capture_delay_sec,
            frame_index=frame_index,
            light_color=l_color,
            flash_color=f_color,
            light_pin_mode=l_mode,
            flash_pin_mode=f_mode,
            light_brightness=l_brightness,
            flash_brightness=f_brightness,
        )

    def _capture_frame_for_camera(
        self, inst: Any, cam_hw_id: str, inst_delay: float, frame_idx: int
    ) -> bytes:
        """Захватывает кадр для камеры: через /snapshot без паузы Live или с паузой в fallback."""
        is_live_for_cam = bool(
            getattr(self.live_stream, "is_running", False)
            and getattr(self.live_stream, "active_camera_id", None) == cam_hw_id
        )
        if is_live_for_cam:
            snap_bytes = self._capture_via_live_snapshot(inst, cam_hw_id, inst_delay)
            if snap_bytes is not None:
                from edge_agent.hardware import normalize_jpeg_to_standard_height

                snap_bytes = normalize_jpeg_to_standard_height(snap_bytes)
                logger.info(
                    f"[SNAP] Кадр {cam_hw_id} получен через ustreamer /snapshot без паузы Live"
                )
                return snap_bytes

            self.live_stream.set_paused(True)
            try:
                return self._call_capture_sequence(
                    inst=inst,
                    cam_hw_id=cam_hw_id,
                    warmup_frames=self.config.camera_warmup_frames,
                    switch_delay_ms=self.config.relay_switch_delay_ms,
                    capture_delay_sec=inst_delay,
                    frame_index=frame_idx,
                )
            finally:
                self.live_stream.set_paused(False)

        return self._call_capture_sequence(
            inst=inst,
            cam_hw_id=cam_hw_id,
            warmup_frames=self.config.camera_warmup_frames,
            switch_delay_ms=self.config.relay_switch_delay_ms,
            capture_delay_sec=inst_delay,
            frame_index=frame_idx,
        )

    @staticmethod
    def _normalize_rgb_tuple(raw_rgb: Any) -> tuple[float, float, float]:
        """Преобразует словарь/кортеж RGB в нормализованный кортеж (r, g, b) в [0.0, 1.0]."""
        if isinstance(raw_rgb, dict):
            vals = (raw_rgb.get("r", 1.0), raw_rgb.get("g", 1.0), raw_rgb.get("b", 1.0))
        elif isinstance(raw_rgb, (tuple, list)) and len(raw_rgb) == 3:
            vals = (raw_rgb[0], raw_rgb[1], raw_rgb[2])
        else:
            return (1.0, 1.0, 1.0)
        res = []
        for v in vals:
            try:
                num = float(v)
            except (TypeError, ValueError):
                num = 1.0
            res.append(round(max(0.0, min(1.0, num)), 4))
        return (res[0], res[1], res[2])

    def _sync_rgb_from_installations(self, installations: list[Any]) -> None:
        """Синхронизирует сохранённые RGB-коэффициенты камер из ответа сервера."""
        for inst in installations:
            cam_rgb_map = getattr(inst, "camera_rgb", None)
            if not isinstance(cam_rgb_map, dict):
                continue
            for hw_id, raw_rgb in cam_rgb_map.items():
                norm = self._normalize_rgb_tuple(raw_rgb)
                if self._last_server_rgb.get(hw_id) != norm:
                    self._last_server_rgb[hw_id] = norm
                    self._camera_rgb[hw_id] = norm
                    if (
                        getattr(self.live_stream, "is_running", False)
                        and getattr(self.live_stream, "active_camera_id", None) == hw_id
                    ):
                        self.live_stream.set_rgb_gains(*norm)

    def _get_camera_rgb(self, inst: Any, cam_hw_id: str) -> tuple[float, float, float]:
        """Возвращает актуальные RGB-коэффициенты для указанной камеры."""
        if (
            getattr(self.live_stream, "is_running", False)
            and getattr(self.live_stream, "active_camera_id", None) == cam_hw_id
        ):
            live_gains = getattr(self.live_stream, "rgb_gains", None)
            if isinstance(live_gains, (tuple, list)) and len(live_gains) == 3:
                return self._normalize_rgb_tuple(live_gains)
        if cam_hw_id in self._camera_rgb:
            return self._camera_rgb[cam_hw_id]
        cam_rgb_map = getattr(inst, "camera_rgb", None)
        if isinstance(cam_rgb_map, dict) and cam_hw_id in cam_rgb_map:
            norm = self._normalize_rgb_tuple(cam_rgb_map[cam_hw_id])
            self._camera_rgb[cam_hw_id] = norm
            return norm
        return (1.0, 1.0, 1.0)

    def _normalize_segmentation_mode(self, raw_mode: Any) -> str:
        """Разрешает режим сегментации к конкретному ('onnx' или 'hsv')."""
        raw = str(raw_mode or "auto").strip().lower()
        if raw == "hsv":
            return "hsv"
        caps = self._get_vision_capabilities()
        if raw == "onnx":
            if caps is not None and not caps.get("onnx_available", False):
                reason = caps.get("onnx_unavailable_reason") or "ONNX недоступен"
                logger.warning(
                    f"Режим сегментации 'onnx' недоступен ({reason}). Используется HSV-пайплайн."
                )
                return "hsv"
            return "onnx"
        if caps is not None:
            return "onnx" if caps.get("onnx_available") else "hsv"
        return "hsv"

    def _on_live_segmentation_mode_changed(self, hw_id: str, seg_mode: str) -> None:
        """Синхронизирует актуальный режим сегментации из LiveStreamManager в кэш оркестратора."""
        if not hw_id:
            return
        norm = self._normalize_segmentation_mode(seg_mode)
        self._camera_segmentation_modes[hw_id] = norm
        self._seg_mode_updated_at[hw_id] = time.monotonic()

    def _sync_segmentation_modes_from_installations(
        self,
        installations: list[Any],
        hb_started_at: float | None = None,
    ) -> None:
        """Синхронизирует сохранённые режимы сегментации камер из ответа сервера."""
        for inst in installations:
            modes_map = getattr(inst, "camera_segmentation_modes", None)
            if not isinstance(modes_map, dict):
                continue
            for hw_id, raw_mode in modes_map.items():
                server_raw = str(raw_mode or "").strip().lower()
                if (
                    hb_started_at is not None
                    and self._seg_mode_updated_at.get(hw_id, 0.0) > hb_started_at
                ):
                    continue
                if self._last_server_segmentation_modes.get(hw_id) != server_raw:
                    norm = self._normalize_segmentation_mode(raw_mode)
                    self._last_server_segmentation_modes[hw_id] = server_raw
                    self._camera_segmentation_modes[hw_id] = norm
                    if (
                        getattr(self.live_stream, "is_running", False)
                        and getattr(self.live_stream, "active_camera_id", None) == hw_id
                        and hasattr(self.live_stream, "set_segmentation_mode")
                    ):
                        self.live_stream.set_segmentation_mode(norm)

    def _get_camera_segmentation_mode(self, inst: Any, cam_hw_id: str) -> str:
        """Возвращает актуальный режим сегментации для указанной камеры."""
        if (
            getattr(self.live_stream, "is_running", False)
            and getattr(self.live_stream, "active_camera_id", None) == cam_hw_id
        ):
            live_mode = getattr(self.live_stream, "segmentation_mode", None)
            if isinstance(live_mode, str) and live_mode in ("auto", "onnx", "hsv"):
                norm_live = self._normalize_segmentation_mode(live_mode)
                self._camera_segmentation_modes[cam_hw_id] = norm_live
                return norm_live
        if cam_hw_id in self._camera_segmentation_modes:
            return self._normalize_segmentation_mode(
                self._camera_segmentation_modes[cam_hw_id]
            )
        modes_map = getattr(inst, "camera_segmentation_modes", None)
        if isinstance(modes_map, dict) and cam_hw_id in modes_map:
            norm = self._normalize_segmentation_mode(modes_map[cam_hw_id])
            self._camera_segmentation_modes[cam_hw_id] = norm
            return norm
        return self._normalize_segmentation_mode("auto")

    def _prepare_capture_rgb(
        self, inst: Any, cam_hw_id: str, raw_bytes: bytes
    ) -> tuple[bytes, bool]:
        """Применяет программную RGB-коррекцию к кадру до CV-пайплайна и загрузки на сервер."""
        r, g, b = self._get_camera_rgb(inst, cam_hw_id)
        if abs(r - 1.0) < 1e-4 and abs(g - 1.0) < 1e-4 and abs(b - 1.0) < 1e-4:
            return raw_bytes, False
        corrected = apply_rgb_to_jpeg_bytes(raw_bytes, r=r, g=g, b=b)
        return corrected, True

    def _handle_start_live(self, cmd: CommandItem) -> None:
        """Обработка команды START_LIVE."""
        payload = cmd.payload or {}
        hw_id = payload.get("camera_hardware_id")
        w = int(payload.get("width", 1280))
        h = int(payload.get("height", 720))
        fmt = payload.get("pixel_format", "MJPG")
        if not hw_id:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message="Не указан camera_hardware_id",
                ),
            )
            return

        self._update_live_camera_context(hw_id, inst=cmd.installation)

        raw_seg = payload.get("segmentation_mode")
        inst_seg_map = (
            getattr(cmd.installation, "camera_segmentation_modes", None)
            if cmd.installation is not None
            else None
        )
        chosen_raw_seg: Any = None
        if raw_seg is not None:
            chosen_raw_seg = raw_seg
        elif isinstance(inst_seg_map, dict) and hw_id in inst_seg_map:
            chosen_raw_seg = inst_seg_map[hw_id]
        elif hw_id in self._camera_segmentation_modes:
            chosen_raw_seg = self._camera_segmentation_modes[hw_id]
        else:
            for item in self.active_installations:
                m_map = getattr(item, "camera_segmentation_modes", None)
                if isinstance(m_map, dict) and hw_id in m_map:
                    chosen_raw_seg = m_map[hw_id]
                    break

        if chosen_raw_seg is not None:
            norm_seg = self._normalize_segmentation_mode(chosen_raw_seg)
            self._camera_segmentation_modes[hw_id] = norm_seg
            if raw_seg is not None or (
                isinstance(inst_seg_map, dict) and hw_id in inst_seg_map
            ):
                self._last_server_segmentation_modes[hw_id] = (
                    str(chosen_raw_seg).strip().lower()
                )
            self._seg_mode_updated_at[hw_id] = time.monotonic()
            success = self.live_stream.start(
                hw_id,
                width=w,
                height=h,
                pixel_format=fmt,
                segmentation_mode=norm_seg,
            )
        else:
            success = self.live_stream.start(hw_id, width=w, height=h, pixel_format=fmt)

        raw_rgb = payload.get("rgb")
        if isinstance(raw_rgb, dict):
            norm_rgb = self._normalize_rgb_tuple(raw_rgb)
            self._camera_rgb[hw_id] = norm_rgb
            self._last_server_rgb[hw_id] = norm_rgb
            self.live_stream.set_rgb_gains(*norm_rgb)
        elif (
            cmd.installation
            and isinstance(getattr(cmd.installation, "camera_rgb", None), dict)
            and hw_id in cmd.installation.camera_rgb
        ):
            norm_rgb = self._normalize_rgb_tuple(cmd.installation.camera_rgb[hw_id])
            self._camera_rgb[hw_id] = norm_rgb
            self._last_server_rgb[hw_id] = norm_rgb
            self.live_stream.set_rgb_gains(*norm_rgb)
        elif hw_id in self._camera_rgb:
            self.live_stream.set_rgb_gains(*self._camera_rgb[hw_id])

        st = "done" if success else "error"
        msg = (
            f"Live-стрим запущен для {hw_id}"
            if success
            else "Ошибка запуска Live-стрима"
        )
        data: dict[str, str] | None = None
        stream_url = getattr(self.live_stream, "stream_url", None)
        actual_w = getattr(self.live_stream, "current_width", w)
        actual_h = getattr(self.live_stream, "current_height", h)
        actual_res = (
            f"{actual_w}x{actual_h}"
            if isinstance(actual_w, int) and isinstance(actual_h, int)
            else f"{w}x{h}"
        )
        if success:
            data = {"resolution": actual_res}
            if isinstance(stream_url, str) and stream_url:
                data["stream_url"] = stream_url
            self._sync_camera_controls_to_server(
                hw_id,
                current_format=fmt,
                current_resolution=actual_res,
            )
        self.client.send_command_result(
            cmd.id,
            CommandResult(status=st, result_message=msg, data=data),
        )

    def _handle_stop_live(self, cmd: CommandItem) -> None:
        """Обработка команды STOP_LIVE."""
        active_cam = getattr(self.live_stream, "active_camera_id", None)
        live_seg = getattr(self.live_stream, "segmentation_mode", None)
        if active_cam and isinstance(live_seg, str) and live_seg in ("onnx", "hsv"):
            self._camera_segmentation_modes[active_cam] = (
                self._normalize_segmentation_mode(live_seg)
            )
        self.live_stream.stop()
        self.client.send_command_result(
            cmd.id,
            CommandResult(status="done", result_message="Live-стрим остановлен"),
        )

    def _handle_get_camera_controls(self, cmd: CommandItem) -> None:
        """Обработка команды GET_CAMERA_CONTROLS: опрос реальных форматов и контролов."""
        payload = cmd.payload or {}
        hw_id = payload.get("camera_hardware_id")
        if not hw_id:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message="Не указан camera_hardware_id",
                ),
            )
            return

        formats, controls = self._query_and_sync_controls(hw_id, sync_to_server=True)
        self.client.send_command_result(
            cmd.id,
            CommandResult(
                status="done",
                result_message=f"Получено контролов: {len(controls)}",
                data={"formats": formats, "controls": controls},
            ),
        )

    def _handle_set_camera_controls(self, cmd: CommandItem) -> None:
        """Обработка команды SET_CAMERA_CONTROLS."""
        payload = cmd.payload or {}
        hw_id = payload.get("camera_hardware_id")
        controls = payload.get("controls") or {}
        fmt = payload.get("format")
        res = payload.get("resolution")
        rgb = payload.get("rgb")

        if rgb and isinstance(rgb, dict):
            r = float(rgb.get("r", 1.0))
            g = float(rgb.get("g", 1.0))
            b = float(rgb.get("b", 1.0))
            if hw_id:
                norm_rgb = self._normalize_rgb_tuple({"r": r, "g": g, "b": b})
                self._camera_rgb[hw_id] = norm_rgb
                self._last_server_rgb[hw_id] = norm_rgb
            self.live_stream.set_rgb_gains(r, g, b)

        seg_mode_raw = payload.get("segmentation_mode")
        if seg_mode_raw is not None:
            norm_seg = self._normalize_segmentation_mode(seg_mode_raw)
            if hw_id:
                self._camera_segmentation_modes[hw_id] = norm_seg
                self._last_server_segmentation_modes[hw_id] = (
                    str(seg_mode_raw).strip().lower()
                )
                self._seg_mode_updated_at[hw_id] = time.monotonic()
            if (
                not hw_id
                or getattr(self.live_stream, "active_camera_id", None) in (None, hw_id)
            ) and hasattr(self.live_stream, "set_segmentation_mode"):
                self.live_stream.set_segmentation_mode(norm_seg)

        from edge_agent.camera_controls import set_v4l2_control

        dev_path = self._resolve_camera_dev_path(hw_id)
        is_mock = self._use_mock_cameras
        for cname, cval in controls.items():
            set_v4l2_control(dev_path, cname, cval, mock_mode=is_mock)

        if (
            (fmt or res)
            and self.live_stream.is_running
            and self.live_stream.active_camera_id == hw_id
        ):
            w, h = self.live_stream.current_width, self.live_stream.current_height
            if res and "x" in res:
                parts = res.split("x")
                w, h = int(parts[0]), int(parts[1])
            cur_fmt = fmt or self.live_stream.current_format
            self.live_stream.start(hw_id, width=w, height=h, pixel_format=cur_fmt)

        if hw_id and not is_mock and (controls or fmt or res):
            # Перечитываем реальные контролы камеры (чтобы обновить flags=inactive для зависимых пар)
            self._sync_camera_controls_to_server(
                hw_id,
                current_format=fmt if isinstance(fmt, str) else None,
                current_resolution=res if isinstance(res, str) else None,
            )

        self.client.send_command_result(
            cmd.id,
            CommandResult(
                status="done",
                result_message="Настройки камеры успешно применены",
            ),
        )

    def _handle_auto_color_calibrate(self, cmd: CommandItem) -> None:
        """Обработка команды AUTO_COLOR_CALIBRATE по исходному кадру без RGB-искажений."""
        payload = cmd.payload or {}
        hw_id = payload.get("camera_hardware_id")
        if (
            not hw_id
            and cmd.installation
            and getattr(cmd.installation, "camera_hardware_ids", None)
        ):
            hw_id = cmd.installation.camera_hardware_ids[0]
        if not hw_id:
            hw_id = getattr(self.live_stream, "active_camera_id", None)

        if not hw_id:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message="Не указан camera_hardware_id",
                ),
            )
            return

        # 1. Получаем свежий исходный кадр с камеры БЕЗ применения предыдущих коэффициентов RGB
        raw_frame: bytes | None = None
        cal_getter = getattr(self.live_stream, "get_raw_frame_for_calibration", None)
        if callable(cal_getter):
            raw_frame = cal_getter(hw_id)

        if not raw_frame:
            is_live_for_cam = bool(
                getattr(self.live_stream, "is_running", False)
                and getattr(self.live_stream, "active_camera_id", None) == hw_id
            )
            inst = cmd.installation
            if is_live_for_cam:
                self.live_stream.set_paused(True)
            try:
                raw_frame = self._call_capture_sequence(
                    inst=inst,
                    cam_hw_id=hw_id,
                    warmup_frames=1,
                    switch_delay_ms=0,
                    capture_delay_sec=0.0,
                    frame_index=0,
                )
            finally:
                if is_live_for_cam:
                    self.live_stream.set_paused(False)

        if not raw_frame:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message="Не удалось получить кадр с камеры для калибровки цвета",
                ),
            )
            return

        preview = bool(payload.get("preview", False))
        roi_bytes: bytes | None = None
        detect_with_roi = getattr(self.vision, "detect_color_marker_with_roi", None)
        if callable(detect_with_roi):
            _, gains, roi_bytes = detect_with_roi(raw_frame)
        else:
            gains = self.vision.calibrate_color_from_marker(raw_frame)
        if gains is None:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message="Цветовой маркер не обнаружен в кадре",
                ),
            )
            return

        norm = self._normalize_rgb_tuple(gains)
        if not preview:
            self._camera_rgb[hw_id] = norm
            self._last_server_rgb[hw_id] = norm
            if (
                getattr(self.live_stream, "is_running", False)
                and getattr(self.live_stream, "active_camera_id", None) == hw_id
            ):
                self.live_stream.set_rgb_gains(*norm)

        rgb_dict = {"r": norm[0], "g": norm[1], "b": norm[2]}
        result_data: dict[str, Any] = {
            "rgb": rgb_dict,
            "recommended_rgb": rgb_dict,
            "preview": preview,
        }
        if isinstance(roi_bytes, (bytes, bytearray)) and len(roi_bytes) > 0:
            result_data["roi_image_base64"] = base64.b64encode(bytes(roi_bytes)).decode(
                "ascii"
            )

        msg_prefix = (
            "Предпросмотр автоцветокоррекции" if preview else "Автоцветокоррекция"
        )
        self.client.send_command_result(
            cmd.id,
            CommandResult(
                status="done",
                result_message=(
                    f"{msg_prefix}: R={norm[0]:.2f}, G={norm[1]:.2f}, B={norm[2]:.2f}"
                ),
                data=result_data,
                debug_log_line=(
                    f"[COLOR] AUTO_COLOR_CALIBRATE preview={preview} {hw_id} -> {rgb_dict}"
                ),
            ),
        )

    def _handle_sync_cv_weights(self, cmd: CommandItem) -> None:
        """Применяет веса CV из payload команды и сохраняет их в cv_weights.json."""
        payload = cmd.payload if isinstance(cmd.payload, dict) else None
        if not payload:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message="Отсутствуют веса CV в payload команды SYNC_CV_WEIGHTS",
                ),
            )
            return

        updated_state = self._apply_cv_weights_state(payload, persist=True)
        self.client.send_command_result(
            cmd.id,
            CommandResult(
                status="done",
                result_message="Веса CV синхронизированы",
                data={"cv_weights": updated_state},
                debug_log_line=(
                    f"[CV] SYNC_CV_WEIGHTS -> correction_count={updated_state.get('correction_count', 0)}"
                ),
            ),
        )

    def _handle_reset_cv_weights(self, cmd: CommandItem) -> None:
        """Сбрасывает веса CV к заводским значениям и сохраняет их в cv_weights.json."""
        updated_state = self._reset_cv_weights_in_pipelines(persist=True)
        self.client.send_command_result(
            cmd.id,
            CommandResult(
                status="done",
                result_message="Веса CV сброшены к заводским",
                data={"cv_weights": updated_state},
                debug_log_line="[CV] RESET_CV_WEIGHTS -> defaults",
            ),
        )

    def _get_inst_capture_delay(self, inst: Any) -> float:
        """Возвращает задержку съёмки для установки с фолбэком на глобальную настройку."""
        delay = getattr(inst, "capture_delay_sec", None)
        return (
            float(delay) if delay is not None else float(self.global_capture_delay_sec)
        )

    def _process_and_dispatch_capture(
        self,
        inst: Any,
        cam_hw_id: str,
        inst_delay: float,
        is_manual: bool,
        is_test: bool,
        command_id: int | None = None,
    ) -> tuple[bool, str]:
        """Единый пайплайн захвата кадра, CV-обработки, отправки и буферизации в offline_queue."""
        frame_idx = self._get_and_inc_frame_index(inst.id, cam_hw_id)
        # 1. Захват кадра (через /snapshot без паузы Live, либо через реле + capture_frame_with_sequence)
        raw_bytes = self._capture_frame_for_camera(
            inst, cam_hw_id, inst_delay, frame_idx
        )
        prepared_raw_bytes, rgb_applied = self._prepare_capture_rgb(
            inst, cam_hw_id, raw_bytes
        )

        now_str = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        seg_mode = self._get_camera_segmentation_mode(inst, cam_hw_id)
        # 2. Компьютерное зрение по скорректированному кадру
        ann_bytes, aruco_area, measurements = self.vision.process_capture(
            prepared_raw_bytes,
            inst_name=getattr(inst, "name", None),
            culture_name=getattr(inst, "culture_name", None),
            camera_name=cam_hw_id,
            captured_at=now_str,
            aruco_size_mm=getattr(inst, "aruco_size_mm", None),
            segmentation_mode=seg_mode,
        )

        # 3. Метаданные (тестовый кадр не сохраняется в БД/media сервера)
        meta = CaptureMeta(
            installation_id=inst.id,
            camera_hardware_id=cam_hw_id,
            captured_at=now_str,
            is_manual=is_manual,
            is_test=is_test,
            aruco_area_px=aruco_area,
            command_id=command_id,
            rgb_applied=rgb_applied,
            measurements=measurements,
        )

        # 4. Загрузка кадра на сервер
        try:
            status_code, resp_body = self.client.upload_capture(
                meta,
                prepared_raw_bytes,
                ann_bytes,
            )
        except Exception as exc:  # noqa: BLE001
            status_code, resp_body = 0, {"error": str(exc)}

        if status_code in (200, 201):
            return True, ""

        if not is_test:
            logger.warning(
                f"Кадр для установки {inst.id} ({cam_hw_id}) не загружен ({status_code}). Сохранение в очередь."
            )
            save_to_queue(
                self.config.offline_queue_dir,
                meta,
                prepared_raw_bytes,
                ann_bytes,
            )

        if status_code == 0:
            err_msg = (
                "Ошибка сети при отправке тестового кадра"
                if is_test
                else "Ошибка сети при отправке кадра"
            )
            return False, err_msg

        detail = (
            resp_body.get("detail", f"Код сервера {status_code}")
            if isinstance(resp_body, dict)
            else f"Код сервера {status_code}"
        )
        return False, f"Ошибка загрузки кадра: {detail}"

    def _handle_snap(self, cmd: CommandItem) -> None:
        """Обработка команды SNAP (все камеры установки, последовательность реле, загрузка кадра перед result)."""
        snap_start = time.perf_counter()
        targets = []
        if cmd.is_global and cmd.installations:
            targets = cmd.installations
        elif cmd.installation:
            targets = [cmd.installation]

        if not targets:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message="Установка не найдена",
                ),
            )
            return

        success_count = 0
        last_error_message = ""
        debug_log_lines: list[str] = []

        for inst in targets:
            cam_ids = inst.camera_hardware_ids
            if not cam_ids:
                last_error_message = f"У установки #{inst.id} нет привязанных камер"
                continue

            inst_captured_count = 0
            inst_delay = self._get_inst_capture_delay(inst)

            # Снимаем ВСЕ привязанные камеры данной установки
            for cam_hw_id in cam_ids:
                try:
                    ok, err_msg = self._process_and_dispatch_capture(
                        inst,
                        cam_hw_id,
                        inst_delay,
                        is_manual=True,
                        is_test=True,
                        command_id=cmd.id,
                    )
                    if ok:
                        success_count += 1
                        inst_captured_count += 1
                    elif err_msg:
                        last_error_message = err_msg

                except Exception as e:  # noqa: BLE001
                    logger.error(
                        f"Ошибка при захвате кадра {cam_hw_id} (установка #{inst.id}): {e}"
                    )
                    last_error_message = str(e)

            debug_log_lines.append(
                f"[GPIO] Inst#{inst.id}: light=0, flash=1 -> captured {inst_captured_count} frames"
            )

        elapsed_sec = time.perf_counter() - snap_start
        logger.info(
            f"[SNAP] Команда #{cmd.id} выполнена за {elapsed_sec:.2f} с "
            f"(успешно: {success_count} кадр., режим: {self.config.hardware_mode})"
        )
        debug_log_lines.append(f"[SNAP] elapsed={elapsed_sec:.2f}s")
        combined_debug_log = "; ".join(debug_log_lines)

        if success_count > 0:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="done",
                    result_message=f"Снимок выполнен успешно ({success_count} кадр.)",
                    debug_log_line=combined_debug_log,
                ),
            )
        else:
            self.client.send_command_result(
                cmd.id,
                CommandResult(
                    status="error",
                    result_message=last_error_message or "Не удалось выполнить снимок",
                    debug_log_line=combined_debug_log,
                ),
            )

    def _should_skip_scheduled_night_capture(self, inst: Any) -> tuple[bool, str]:
        """Возвращает (True, причина), если плановую съёмку нужно пропустить из-за ночной фазы без вспышки."""
        if not bool(getattr(inst, "day_night_enabled", False)):
            return False, ""
        if self._extract_channel_pins(inst, is_flash=True):
            return False, ""

        from shared.light_cycle import is_day_phase

        day_start = getattr(inst, "day_start", None)
        day_end = getattr(inst, "day_end", None)
        is_night = False
        window_desc = ""
        if day_start and day_end:
            try:
                is_night = not is_day_phase(
                    str(day_start), str(day_end), now_time=datetime.now().time()
                )
                window_desc = f" (свет {day_start}–{day_end})"
            except (TypeError, ValueError):
                is_night = getattr(inst, "day_night_phase", None) == "night"
        else:
            is_night = getattr(inst, "day_night_phase", None) == "night"

        if not is_night:
            return False, ""
        return (
            True,
            f"Пропуск плановой съёмки установки #{inst.id}: ночная фаза{window_desc}, вспышка не настроена",
        )

    def trigger_scheduled_capture(self) -> str | None:
        """Запускает разовую плановую автосъемку по всем активным установкам."""
        if not self.active_installations:
            logger.debug("Нет активных установок для плановой съемки")
            return None

        insts_to_capture: list[Any] = []
        skipped_night = 0
        for inst in self.active_installations:
            skip_night, skip_reason = self._should_skip_scheduled_night_capture(inst)
            if skip_night:
                skipped_night += 1
                logger.info(skip_reason)
                continue
            insts_to_capture.append(inst)

        if not insts_to_capture:
            debug_log = f"Scheduled capture skipped (night phase, {skipped_night} installations)"
            self.last_scheduled_debug_log_line = debug_log
            return debug_log

        logger.info(
            f"Старт плановой автосъемки для {len(insts_to_capture)} установок"
            + (f" (пропущено ночью: {skipped_night})" if skipped_night else "")
        )
        self.is_scheduled_capture_running.set()
        self.hardware.acquire_lock(blocking=True)
        total_captured = 0

        try:
            for inst in insts_to_capture:
                inst_delay = self._get_inst_capture_delay(inst)
                for cam_hw_id in inst.camera_hardware_ids:
                    try:
                        ok, _ = self._process_and_dispatch_capture(
                            inst,
                            cam_hw_id,
                            inst_delay,
                            is_manual=False,
                            is_test=False,
                            command_id=None,
                        )
                        if ok:
                            total_captured += 1
                    except Exception as exc:  # noqa: BLE001
                        logger.error(
                            f"Сбой при плановой съемке установки {inst.id}: {exc}"
                        )
        finally:
            self.hardware.release_lock()
            self.is_scheduled_capture_running.clear()

        debug_lines = []
        if self.config.hardware_mode == "mock":
            debug_lines.append(f"[MOCK_INTERVAL={self.mock_capture_interval_sec}s]")
        elif self.config.test_capture_interval_sec is not None:
            debug_lines.append(
                f"[TEST_INTERVAL={self.config.test_capture_interval_sec}s]"
            )
        suffix = f", skipped_night={skipped_night}" if skipped_night else ""
        debug_lines.append(
            f"Scheduled capture completed for {len(insts_to_capture)} installations ({total_captured} frames{suffix})"
        )
        debug_log = " ".join(debug_lines)
        self.last_scheduled_debug_log_line = debug_log
        logger.info(f"Плановая автосъемка завершена: {debug_log}")

        self.trigger_async_flush()
        return debug_log

    def _run_interval_scheduler_loop(self, *, use_mock_interval: bool) -> None:
        """Выполняет периодическую автосъемку по интервалу в секундах."""
        last_run = time.monotonic()
        err_label = "режима эмуляции" if use_mock_interval else "по тестовому интервалу"
        while self.running.is_set():
            time.sleep(0.5)
            if not self.running.is_set():
                break
            raw_interval = (
                self.mock_capture_interval_sec
                if use_mock_interval
                else (self.config.test_capture_interval_sec or 10)
            )
            interval_sec = float(max(1, raw_interval))
            now_t = time.monotonic()
            if now_t - last_run >= interval_sec:
                last_run = now_t
                try:
                    self.trigger_scheduled_capture()
                except Exception as exc:  # noqa: BLE001
                    logger.error(f"Исключение в автосъемке {err_label}: {exc}")

    def _scheduler_loop(self) -> None:
        """Фоновый цикл плановой автосъемки: интервал эмуляции/теста в секундах или часовая сетка UTC."""
        if self.config.hardware_mode == "mock":
            self._run_interval_scheduler_loop(use_mock_interval=True)
            return

        if self.config.test_capture_interval_sec is not None:
            self._run_interval_scheduler_loop(use_mock_interval=False)
            return

        while self.running.is_set():
            time.sleep(1.0)
            if not self.running.is_set():
                break

            now = datetime.now(UTC)
            n_hours = max(1, self.capture_interval_hours)

            # Срабатывание в начале каждого N-го часа UTC (HH % N == 0, MM == 0)
            if now.hour % n_hours == 0 and now.minute == 0:
                current_slot = (now.year, now.month, now.day, now.hour)
                if self._last_scheduled_hour != current_slot:
                    self._last_scheduled_hour = current_slot
                    try:
                        self.trigger_scheduled_capture()
                    except Exception as exc:  # noqa: BLE001
                        logger.error(f"Исключение в автосъемке по расписанию: {exc}")
