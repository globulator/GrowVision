import copy
import threading
from pathlib import Path
from typing import Any

import edge_agent.vision as _v
from edge_agent.vision.calibration import (
    DEFAULT_CV_WEIGHTS_PATH,
    apply_cv_feedback,
    build_default_cv_weights_state,
    is_cv_weights_customized,
    load_cv_weights_state,
    normalize_cv_weights,
    normalize_cv_weights_state,
    save_cv_weights_state,
)
from shared.schemas import PlantMeasurementMeta


def apply_rgb_gains_to_bgr(
    img: Any, r: float = 1.0, g: float = 1.0, b: float = 1.0
) -> Any:
    """Применяет программные коэффициенты R/G/B (0.0..1.0+) к OpenCV BGR-изображению."""
    if img is None or not _v.CV2_AVAILABLE:
        return img
    rg = max(0.0, float(r))
    gg = max(0.0, float(g))
    bg = max(0.0, float(b))
    if abs(rg - 1.0) < 1e-4 and abs(gg - 1.0) < 1e-4 and abs(bg - 1.0) < 1e-4:
        return img
    out = img.copy()
    if abs(bg - 1.0) >= 1e-4:
        out[:, :, 0] = _v.np.clip(
            out[:, :, 0].astype(_v.np.float32) * bg, 0, 255
        ).astype(_v.np.uint8)
    if abs(gg - 1.0) >= 1e-4:
        out[:, :, 1] = _v.np.clip(
            out[:, :, 1].astype(_v.np.float32) * gg, 0, 255
        ).astype(_v.np.uint8)
    if abs(rg - 1.0) >= 1e-4:
        out[:, :, 2] = _v.np.clip(
            out[:, :, 2].astype(_v.np.float32) * rg, 0, 255
        ).astype(_v.np.uint8)
    return out


def apply_rgb_to_jpeg_bytes(
    image_bytes: bytes, r: float = 1.0, g: float = 1.0, b: float = 1.0
) -> bytes:
    """Применяет программные коэффициенты R/G/B к JPEG-байтам до CV-анализа."""
    rg = max(0.0, float(r))
    gg = max(0.0, float(g))
    bg = max(0.0, float(b))
    if abs(rg - 1.0) < 1e-4 and abs(gg - 1.0) < 1e-4 and abs(bg - 1.0) < 1e-4:
        return image_bytes
    if not _v.CV2_AVAILABLE:
        return image_bytes
    nparr = _v.np.frombuffer(image_bytes, _v.np.uint8)
    img = _v.cv2.imdecode(nparr, _v.cv2.IMREAD_COLOR)
    if img is None:
        return image_bytes
    corrected = apply_rgb_gains_to_bgr(img, r=rg, g=gg, b=bg)
    ok, enc = _v.cv2.imencode(".jpg", corrected, [_v.cv2.IMWRITE_JPEG_QUALITY, 92])
    return enc.tobytes() if ok else image_bytes


def _is_ndarray(image_input: Any) -> bool:
    """Проверяет, является ли вход готовым BGR-массивом numpy.ndarray."""
    return (
        _v.CV2_AVAILABLE
        and _v.np is not None
        and isinstance(image_input, _v.np.ndarray)
    )


def _decode_bgr_input(image_input: bytes | Any) -> Any:
    """Декодирует байты изображения в BGR np.ndarray или возвращает переданный np.ndarray."""
    if not _v.CV2_AVAILABLE or image_input is None:
        return None
    if _is_ndarray(image_input):
        return image_input if image_input.size > 0 else None
    if not image_input:
        return None
    nparr = _v.np.frombuffer(image_input, _v.np.uint8)
    return _v.cv2.imdecode(nparr, _v.cv2.IMREAD_COLOR)


def _ensure_jpeg_bytes(image_input: bytes | Any) -> bytes:
    """Гарантирует возврат bytes (кодирует np.ndarray в JPEG только при фолбэке)."""
    if isinstance(image_input, (bytes, bytearray)):
        return bytes(image_input)
    if _is_ndarray(image_input) and image_input.size > 0:
        ok, enc = _v.cv2.imencode(".jpg", image_input)
        return enc.tobytes() if ok else b""
    return b""


def _resolve_onnx_input_size(input_shape: Any) -> tuple[int, int, str]:
    """Определяет (target_h, target_w, layout) из формы входа ONNX, фолбэк (256, 256, 'NCHW')."""

    def _valid_dim(val: Any) -> int | None:
        if isinstance(val, bool):
            return None
        if isinstance(val, int) and val > 0:
            return int(val)
        if _v.np is not None and isinstance(val, _v.np.integer) and int(val) > 0:
            return int(val)
        return None

    if not isinstance(input_shape, (list, tuple)):
        return 256, 256, "NCHW"

    if len(input_shape) == 4:
        c1 = _valid_dim(input_shape[1])
        c3 = _valid_dim(input_shape[3])
        if c3 in (1, 3) and c1 not in (1, 3):
            h_val = _valid_dim(input_shape[1]) or 256
            w_val = _valid_dim(input_shape[2]) or 256
            return h_val, w_val, "NHWC"
        h_val = _valid_dim(input_shape[2]) or 256
        w_val = _valid_dim(input_shape[3]) or 256
        return h_val, w_val, "NCHW"

    if len(input_shape) == 3:
        c0 = _valid_dim(input_shape[0])
        c2 = _valid_dim(input_shape[2])
        if c2 in (1, 3) and c0 not in (1, 3):
            h_val = _valid_dim(input_shape[0]) or 256
            w_val = _valid_dim(input_shape[1]) or 256
            return h_val, w_val, "NHWC"
        h_val = _valid_dim(input_shape[1]) or 256
        w_val = _valid_dim(input_shape[2]) or 256
        return h_val, w_val, "NCHW"

    return 256, 256, "NCHW"


def _postprocess_onnx_mask(
    raw_output: Any,
    orig_w: int,
    orig_h: int,
    threshold: float = 0.5,
) -> Any:
    """Преобразует выход ONNX-модели в бинарную очищенную маску размера (orig_h, orig_w)."""
    arr = _v.np.asarray(raw_output, dtype=_v.np.float32)

    if arr.ndim == 4:
        # (1, C, H, W) или (1, H, W, C)
        if arr.shape[1] in (1, 2):
            arr = arr[0]
        elif arr.shape[3] in (1, 2):
            arr = _v.np.transpose(arr[0], (2, 0, 1))
        else:
            arr = arr[0]

    if arr.ndim == 3:
        if arr.shape[0] == 2:
            # 2 канала: фон (0) и растение (1) -> softmax, если это логиты
            min_v = float(_v.np.min(arr))
            max_v = float(_v.np.max(arr))
            chan_sum = _v.np.sum(arr, axis=0)
            is_probs = (
                min_v >= -1e-4
                and max_v <= 1.0 + 1e-4
                and bool(_v.np.allclose(chan_sum, 1.0, atol=1e-2))
            )
            if is_probs:
                prob_mask = arr[1]
            else:
                shifted = arr - _v.np.max(arr, axis=0, keepdims=True)
                exp_vals = _v.np.exp(_v.np.clip(shifted, -60.0, 60.0))
                probs = exp_vals / _v.np.sum(exp_vals, axis=0, keepdims=True)
                prob_mask = probs[1]
        elif arr.shape[0] == 1:
            prob_mask = arr[0]
        elif arr.shape[2] == 1:
            prob_mask = arr[:, :, 0]
        elif arr.shape[2] == 2:
            logits = _v.np.transpose(arr, (2, 0, 1))
            shifted = logits - _v.np.max(logits, axis=0, keepdims=True)
            exp_vals = _v.np.exp(_v.np.clip(shifted, -60.0, 60.0))
            probs = exp_vals / _v.np.sum(exp_vals, axis=0, keepdims=True)
            prob_mask = probs[1]
        else:
            prob_mask = arr[0]
    elif arr.ndim == 2:
        prob_mask = arr
    else:
        prob_mask = _v.np.squeeze(arr)

    # Для одноканальных логитов вне [0, 1] применяем сигмоиду
    if (arr.ndim != 3 or arr.shape[0] != 2) and (
        float(_v.np.min(prob_mask)) < 0.0 or float(_v.np.max(prob_mask)) > 1.0
    ):
        prob_mask = 1.0 / (1.0 + _v.np.exp(-_v.np.clip(prob_mask, -60.0, 60.0)))

    prob_full = _v.cv2.resize(
        prob_mask.astype(_v.np.float32),
        (orig_w, orig_h),
        interpolation=_v.cv2.INTER_LINEAR,
    )
    thr = max(0.05, min(0.95, float(threshold)))
    bin_mask_full = (prob_full > thr).astype(_v.np.uint8) * 255

    kernel_open = _v.cv2.getStructuringElement(_v.cv2.MORPH_ELLIPSE, (5, 5))
    kernel_close = _v.cv2.getStructuringElement(_v.cv2.MORPH_ELLIPSE, (5, 5))
    bin_mask_full = _v.cv2.morphologyEx(
        bin_mask_full, _v.cv2.MORPH_OPEN, kernel_open, iterations=1
    )
    bin_mask_full = _v.cv2.morphologyEx(
        bin_mask_full, _v.cv2.MORPH_CLOSE, kernel_close, iterations=1
    )
    return bin_mask_full


def _find_distance_peaks(
    dist: Any,
    roi_mask: Any,
    eff_factor: float,
    max_dist: float,
) -> list[tuple[int, int, float]]:
    """Находит локальные максимумы карты расстояний для разделения слипшихся кустов."""
    dist_smooth = _v.cv2.GaussianBlur(dist, (5, 5), 0)
    nms_radius = max(4, round(max_dist * max(0.28, 1.05 - 0.70 * eff_factor)))
    ksize = 2 * nms_radius + 1
    kernel_nms = _v.cv2.getStructuringElement(_v.cv2.MORPH_ELLIPSE, (ksize, ksize))
    dil = _v.cv2.dilate(dist_smooth, kernel_nms)
    min_peak_val = max(2.5, max_dist * max(0.20, 0.55 - 0.35 * eff_factor))
    peaks_mask = (
        (dist_smooth >= dil - 1e-4) & (dist_smooth >= min_peak_val) & (roi_mask > 0)
    ).astype(_v.np.uint8) * 255

    n_peaks, _, p_stats, p_centroids = _v.cv2.connectedComponentsWithStats(peaks_mask)
    candidates: list[tuple[int, int, float]] = []
    for p_id in range(1, n_peaks):
        if p_stats[p_id, _v.cv2.CC_STAT_AREA] <= 0:
            continue
        px = round(float(p_centroids[p_id, 0]))
        py = round(float(p_centroids[p_id, 1]))
        px = max(0, min(roi_mask.shape[1] - 1, px))
        py = max(0, min(roi_mask.shape[0] - 1, py))
        val = float(dist[py, px])
        candidates.append((px, py, val))

    candidates.sort(key=lambda item: item[2], reverse=True)
    min_sep = max(6.0, max_dist * max(0.45, 1.15 - 0.65 * eff_factor))
    min_sep_sq = min_sep * min_sep

    selected: list[tuple[int, int, float]] = []
    for cx, cy, val in candidates:
        if all((cx - sx) ** 2 + (cy - sy) ** 2 >= min_sep_sq for sx, sy, _ in selected):
            selected.append((cx, cy, val))
    return selected


def _split_mask_watershed(
    bin_mask: Any,
    watershed_factor: float = 0.0,
    min_area: float = 150.0,
    target_plant_count: int | None = None,
    img_bgr: Any = None,
) -> Any:
    """Разделяет соприкасающиеся кусты на бинарной маске через distanceTransform + watershed."""
    if not _v.CV2_AVAILABLE or bin_mask is None:
        return bin_mask
    wf = max(0.0, min(0.95, float(watershed_factor)))
    if wf <= 0.0 and target_plant_count is None:
        return bin_mask

    num_cc, cc_labels, cc_stats, _ = _v.cv2.connectedComponentsWithStats(
        bin_mask, connectivity=8
    )
    if num_cc <= 1:
        return bin_mask

    sig_ids = [
        cc_id
        for cc_id in range(1, num_cc)
        if float(cc_stats[cc_id, _v.cv2.CC_STAT_AREA]) >= max(30.0, min_area * 0.6)
    ]
    if (
        target_plant_count is not None
        and len(sig_ids) >= target_plant_count
        and wf <= 0.0
    ):
        return bin_mask

    # Сортируем компоненты от самой крупной к меньшей — при target_plant_count делим сначала крупные
    sig_ids.sort(
        key=lambda cid: float(cc_stats[cid, _v.cv2.CC_STAT_AREA]),
        reverse=True,
    )

    h, w = bin_mask.shape[:2]
    out_mask = bin_mask.copy()
    eff_factor = wf if wf > 0.0 else 0.45
    cur_count = len(sig_ids)

    kernel_2 = _v.cv2.getStructuringElement(_v.cv2.MORPH_RECT, (2, 2))

    for cc_id in sig_ids:
        if (
            target_plant_count is not None
            and cur_count >= target_plant_count
            and wf <= 0.0
        ):
            break
        area = float(cc_stats[cc_id, _v.cv2.CC_STAT_AREA])
        if area < max(60.0, min_area * 1.15):
            continue

        x = int(cc_stats[cc_id, _v.cv2.CC_STAT_LEFT])
        y = int(cc_stats[cc_id, _v.cv2.CC_STAT_TOP])
        cw = int(cc_stats[cc_id, _v.cv2.CC_STAT_WIDTH])
        ch = int(cc_stats[cc_id, _v.cv2.CC_STAT_HEIGHT])
        x0 = max(0, x - 2)
        y0 = max(0, y - 2)
        x1 = min(w, x + cw + 2)
        y1 = min(h, y + ch + 2)

        comp_slice = cc_labels[y0:y1, x0:x1] == cc_id
        roi_mask = comp_slice.astype(_v.np.uint8) * 255

        dist = _v.cv2.distanceTransform(roi_mask, _v.cv2.DIST_L2, 5)
        max_dist = float(dist.max())
        if max_dist < 4.0:
            continue

        peaks = _find_distance_peaks(dist, roi_mask, eff_factor, max_dist)
        seed_regions: list[Any] = []

        if len(peaks) >= 2:
            if target_plant_count is not None and cur_count < target_plant_count:
                max_seeds = max(2, target_plant_count - cur_count + 1)
                peaks = peaks[:max_seeds]
            for idx, (px, py, local_d) in enumerate(peaks):
                d_other = min(
                    ((px - ox) ** 2 + (py - oy) ** 2) ** 0.5
                    for j, (ox, oy, _) in enumerate(peaks)
                    if j != idx
                )
                seed_r = min(
                    max(3, round(local_d * 0.65)),
                    max(2, round(d_other * 0.42)),
                )
                seed_m = _v.np.zeros(roi_mask.shape, dtype=_v.np.uint8)
                _v.cv2.circle(seed_m, (px, py), seed_r, 255, -1)
                seed_m[roi_mask == 0] = 0
                if _v.np.any(seed_m > 0):
                    seed_regions.append(seed_m > 0)
        else:
            fg_thresh = max(0.25, min(0.85, eff_factor)) * max_dist
            fg_mask = (dist >= fg_thresh).astype(_v.np.uint8) * 255
            n_fg, fg_labels, fg_stats, _ = _v.cv2.connectedComponentsWithStats(fg_mask)
            for fg_id in range(1, n_fg):
                if float(fg_stats[fg_id, _v.cv2.CC_STAT_AREA]) >= 4.0:
                    seed_regions.append(fg_labels == fg_id)

        if len(seed_regions) < 2:
            continue

        markers = _v.np.zeros(roi_mask.shape, dtype=_v.np.int32)
        markers[roi_mask == 0] = 1
        for seed_idx, region in enumerate(seed_regions):
            markers[region] = seed_idx + 2

        if img_bgr is not None and img_bgr.shape[:2] == (h, w):
            ws_bgr = _v.np.ascontiguousarray(img_bgr[y0:y1, x0:x1])
        else:
            ws_bgr = _v.np.full((*roi_mask.shape, 3), 128, dtype=_v.np.uint8)
        _v.cv2.watershed(ws_bgr, markers)

        boundary = ((markers == -1) & (roi_mask > 0)).astype(_v.np.uint8) * 255
        if not _v.np.any(boundary > 0):
            continue
        boundary = _v.cv2.dilate(boundary, kernel_2, iterations=1)

        roi_split = roi_mask.copy()
        roi_split[boundary > 0] = 0

        n_sub, _, sub_stats, _ = _v.cv2.connectedComponentsWithStats(
            roi_split, connectivity=8
        )
        valid_sub = sum(
            1
            for sid in range(1, n_sub)
            if float(sub_stats[sid, _v.cv2.CC_STAT_AREA]) >= max(25.0, min_area * 0.5)
        )
        if valid_sub >= 2:
            roi_out = out_mask[y0:y1, x0:x1]
            roi_out[comp_slice & (boundary > 0)] = 0
            cur_count += valid_sub - 1

    return out_mask


class VisionPipeline:
    """Пайплайн компьютерного зрения: детекция ArUco-маркеров и сегментация растений."""

    def __init__(
        self,
        model_path: Path | None = None,
        mock_mode: bool = False,
        weights_path: Path | None = None,
        cv_weights: dict[str, Any] | None = None,
    ):
        self.model_path = model_path
        self.mock_mode = mock_mode
        self.weights_path: Path = (
            Path(weights_path) if weights_path is not None else DEFAULT_CV_WEIGHTS_PATH
        )
        self._weights_lock = threading.RLock()
        self._weights_state: dict[str, Any] = load_cv_weights_state(self.weights_path)
        if cv_weights is not None:
            self._weights_state = normalize_cv_weights_state(
                cv_weights, base_state=self._weights_state
            )
        self._session: Any = None
        self._model_loaded = False
        self._session_load_failed = False
        self._last_failed_path: Path | None = None
        self._aruco_params: Any = None
        self._aruco_dicts: dict[int, Any] = {}
        self._aruco_detectors: dict[int, Any] = {}
        self._aruco_dict_entries: list[tuple[str, int]] = []
        self._aruco_module_id: int | None = None
        self._init_aruco_detectors()

    def get_weights_state(self) -> dict[str, Any]:
        """Возвращает копию текущего состояния калибровочных весов CV."""
        with self._weights_lock:
            return copy.deepcopy(self._weights_state)

    def get_weights(self) -> dict[str, Any]:
        """Возвращает копию словаря активных весов CV."""
        with self._weights_lock:
            return dict(self._weights_state["weights"])

    def is_weights_customized(self) -> bool:
        """Возвращает True, если веса отличаются от заводских или применялись поправки."""
        with self._weights_lock:
            return is_cv_weights_customized(self._weights_state)

    def set_weights_state(
        self,
        state: dict[str, Any] | None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Применяет новое состояние или словарь весов CV и при необходимости сохраняет на диск."""
        with self._weights_lock:
            self._weights_state = normalize_cv_weights_state(
                state, base_state=self._weights_state
            )
            if persist:
                save_cv_weights_state(self.weights_path, self._weights_state)
            return copy.deepcopy(self._weights_state)

    def reset_weights(self, persist: bool = True) -> dict[str, Any]:
        """Сбрасывает веса CV к заводским значениям."""
        with self._weights_lock:
            self._weights_state = build_default_cv_weights_state()
            if persist:
                save_cv_weights_state(self.weights_path, self._weights_state)
            return copy.deepcopy(self._weights_state)

    def _init_aruco_detectors(self) -> None:
        """Предсоздаёт и кэширует DetectorParameters, словари и ArucoDetector для всех ARUCO_DICTIONARY_IDS."""
        self._aruco_params = None
        self._aruco_dicts = {}
        self._aruco_detectors = {}
        self._aruco_dict_entries = []
        self._aruco_module_id = None
        if not _v.CV2_AVAILABLE or _v.cv2 is None or not hasattr(_v.cv2, "aruco"):
            return
        self._aruco_module_id = id(_v.cv2.aruco)
        params = _v._build_aruco_detector_params()
        self._aruco_params = params
        has_detector_cls = hasattr(_v.cv2.aruco, "ArucoDetector")
        for dict_name in _v.ARUCO_DICTIONARY_IDS:
            dict_id = getattr(_v.cv2.aruco, dict_name, None)
            if dict_id is None:
                continue
            aruco_dict = _v.cv2.aruco.getPredefinedDictionary(dict_id)
            self._aruco_dicts[dict_id] = aruco_dict
            self._aruco_dict_entries.append((dict_name, dict_id))
            if has_detector_cls:
                self._aruco_detectors[dict_id] = (
                    _v.cv2.aruco.ArucoDetector(aruco_dict, params)
                    if params is not None
                    else _v.cv2.aruco.ArucoDetector(aruco_dict)
                )

    def _ensure_aruco_detectors(
        self,
    ) -> tuple[list[tuple[str, int]], dict[int, Any], dict[int, Any], Any]:
        """Возвращает кэш детекторов ArUco, обновляя его при появлении или подмене cv2.aruco."""
        if not _v.CV2_AVAILABLE or _v.cv2 is None or not hasattr(_v.cv2, "aruco"):
            return [], {}, {}, None
        if id(_v.cv2.aruco) != self._aruco_module_id:
            self._init_aruco_detectors()
        return (
            self._aruco_dict_entries,
            self._aruco_dicts,
            self._aruco_detectors,
            self._aruco_params,
        )

    def _ensure_session(self, allow_in_mock: bool = False) -> Any:
        """Лениво загружает и кэширует ONNX InferenceSession с CPUExecutionProvider."""
        if self._session is not None:
            self._model_loaded = True
            return self._session
        if self.mock_mode and not allow_in_mock:
            return None
        if self._session_load_failed and self._last_failed_path == self.model_path:
            return None
        if not _v.ORT_AVAILABLE or _v.ort is None:
            self._session_load_failed = True
            self._last_failed_path = self.model_path
            _v.logger.warning(
                "onnxruntime недоступен. Для сегментации используется HSV-пайплайн."
            )
            return None
        if not self.model_path or not self.model_path.is_file():
            self._session_load_failed = True
            self._last_failed_path = self.model_path
            _v.logger.warning(
                f"Файл ONNX-модели не найден: {self.model_path}. Используется HSV-пайплайн."
            )
            return None
        try:
            self._session = _v.ort.InferenceSession(
                str(self.model_path),
                providers=["CPUExecutionProvider"],
            )
            self._model_loaded = True
            self._session_load_failed = False
            self._last_failed_path = None
            _v.logger.info(f"ONNX модель успешно загружена: {self.model_path.name}")
            return self._session
        except Exception as exc:  # noqa: BLE001
            self._session = None
            self._model_loaded = False
            self._session_load_failed = True
            self._last_failed_path = self.model_path
            _v.logger.warning(
                f"Не удалось загрузить ONNX-модель {self.model_path}: {exc}. Используется HSV-пайплайн."
            )
            return None

    def get_model_name(self) -> str:
        """Возвращает имя загруженной/доступной модели или 'none'."""
        if self.mock_mode:
            return self.model_path.name if self.model_path else "mock_model.onnx"
        if self._model_loaded and self.model_path:
            return self.model_path.name
        if (
            not self._session_load_failed
            and _v.ORT_AVAILABLE
            and self.model_path
            and self.model_path.is_file()
        ):
            return self.model_path.name
        return "none"

    def get_segmentation_capabilities(self) -> dict[str, Any]:
        """Возвращает реальную доступность режимов сегментации ('onnx' и 'hsv')."""
        hsv_available = bool((_v.CV2_AVAILABLE and _v.np is not None) or self.mock_mode)

        onnx_available = False
        onnx_unavailable_reason: str | None = None
        if not _v.ORT_AVAILABLE or _v.ort is None:
            onnx_unavailable_reason = "onnxruntime не установлен"
        elif self.model_path is None or not Path(self.model_path).is_file():
            onnx_unavailable_reason = "Файл ONNX-модели не найден"
        elif self._session_load_failed and self._last_failed_path == self.model_path:
            onnx_unavailable_reason = "Не удалось загрузить ONNX-модель"
        else:
            onnx_available = True

        available_modes: list[str] = []
        if onnx_available:
            available_modes.append("onnx")
        if hsv_available:
            available_modes.append("hsv")

        return {
            "available_modes": available_modes,
            "onnx_available": onnx_available,
            "hsv_available": hsv_available,
            "onnx_unavailable_reason": onnx_unavailable_reason,
        }

    @staticmethod
    def _extract_best_aruco_corner(
        corners: Any, ids: Any, dict_label: Any
    ) -> tuple[float | None, Any | None]:
        """Выбирает крупнейший геометрически валидный ArUco-маркер, отсеивая ложные срабатывания."""
        if ids is None or len(corners) == 0:
            return None, None

        min_area_px = 400.0
        min_side_px = 16.0
        max_side_ratio = 1.8

        ids_flat = _v.np.asarray(ids).reshape(-1)
        best_area = 0.0
        best_corners: Any | None = None
        best_id: int | None = None

        for idx, corner in enumerate(corners):
            pts = _v.np.asarray(corner, dtype=_v.np.float32).reshape(-1, 2)
            if pts.shape != (4, 2):
                continue
            if not _v.cv2.isContourConvex(pts.reshape(-1, 1, 2)):
                continue
            area = float(_v.cv2.contourArea(pts))
            if area < min_area_px:
                continue
            sides = [
                float(_v.np.linalg.norm(pts[(i + 1) % 4] - pts[i]))
                for i in range(4)
            ]
            min_side = min(sides)
            max_side = max(sides)
            if min_side < min_side_px or (max_side / min_side) > max_side_ratio:
                continue
            if area > best_area:
                best_area = area
                best_corners = pts
                best_id = int(ids_flat[idx]) if idx < len(ids_flat) else None

        if best_corners is not None:
            _v.logger.debug(
                f"ArUco маркер ({dict_label}, id={best_id}) обнаружен, площадь: {best_area:.1f} px"
            )
            return round(best_area, 1), best_corners.copy()
        return None, None

    def _detect_aruco_in_gray(
        self,
        gray_img: Any,
        params: Any = None,
        detectors: dict[Any, Any] | None = None,
    ) -> tuple[float | None, Any | None]:
        """Ищет маркер ArUco по набору поддерживаемых словарей на полутоновом кадре."""
        if detectors is not None:
            for dict_label, detector in detectors.items():
                corners, ids, _ = detector.detectMarkers(gray_img)
                area, best_corners = self._extract_best_aruco_corner(
                    corners, ids, dict_label
                )
                if area is not None:
                    return area, best_corners
            return None, None

        entries, dicts, cached_detectors, cached_params = self._ensure_aruco_detectors()
        active_params = params if params is not None else cached_params
        use_cached_detectors = params is None or params is cached_params

        for dict_name, dict_id in entries:
            detector = cached_detectors.get(dict_id) if use_cached_detectors else None
            if detector is not None:
                corners, ids, _ = detector.detectMarkers(gray_img)
            else:
                aruco_dict = dicts[dict_id]
                if hasattr(_v.cv2.aruco, "ArucoDetector"):
                    detector = (
                        _v.cv2.aruco.ArucoDetector(aruco_dict, active_params)
                        if active_params is not None
                        else _v.cv2.aruco.ArucoDetector(aruco_dict)
                    )
                    corners, ids, _ = detector.detectMarkers(gray_img)
                else:
                    corners, ids, _ = _v.cv2.aruco.detectMarkers(
                        gray_img,
                        aruco_dict,
                        parameters=active_params,
                    )

            area, best_corners = self._extract_best_aruco_corner(
                corners, ids, dict_name
            )
            if area is not None:
                return area, best_corners
        return None, None

    def detect_aruco_details(
        self,
        image_bytes: bytes | Any,
        detectors: dict[Any, Any] | None = None,
    ) -> tuple[float | None, Any | None]:
        """Обнаруживает ArUco-маркер и возвращает (площадь_px, углы_маркера)."""
        if not _v.CV2_AVAILABLE:
            return None, None

        try:
            img = _decode_bgr_input(image_bytes)
            if img is None:
                return None, None

            gray = _v.cv2.cvtColor(img, _v.cv2.COLOR_BGR2GRAY)

            area, corners = self._detect_aruco_in_gray(gray, detectors=detectors)
            if area is not None:
                return area, corners

            # Второй проход для сложных условий (блики/низкий контраст/муар экрана монитора)
            blurred = _v.cv2.GaussianBlur(gray, (3, 3), 0)
            clahe = _v.cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
            enhanced = clahe.apply(blurred)
            return self._detect_aruco_in_gray(enhanced, detectors=detectors)
        except Exception as e:  # noqa: BLE001
            _v.logger.warning(f"Ошибка при детекции ArUco маркера: {e}")
            return None, None

    def detect_aruco(self, image_bytes: bytes | Any) -> float | None:
        """Обнаруживает ArUco-маркер и вычисляет его площадь в пикселях.

        Возвращает None, если маркер не найден или если cv2 недоступен.
        """
        area, _ = self.detect_aruco_details(image_bytes)
        return area

    def detect_color_marker_details(
        self, image_bytes: bytes | Any
    ) -> tuple[Any | None, tuple[float, float, float] | None]:
        """Обнаруживает цветовой маркер в кадре и возвращает (углы_маркера, (r, g, b))."""
        if not _v.CV2_AVAILABLE or image_bytes is None:
            return None, None
        try:
            img = _decode_bgr_input(image_bytes)
            if img is None:
                return None, None
            return _v.detect_color_marker_in_bgr(img)
        except Exception as exc:  # noqa: BLE001
            _v.logger.debug(f"Ошибка при детекции цветового маркера: {exc}")
            return None, None

    def detect_color_marker_with_roi(
        self, image_bytes: bytes | Any
    ) -> tuple[Any | None, tuple[float, float, float] | None, bytes | None]:
        """Обнаруживает цветовой маркер и возвращает (углы_маркера, (r, g, b), jpeg_roi_кроп)."""
        if not _v.CV2_AVAILABLE or image_bytes is None:
            return None, None, None
        try:
            img = _decode_bgr_input(image_bytes)
            if img is None:
                return None, None, None
            corners, gains = _v.detect_color_marker_in_bgr(img)
            if corners is None or gains is None:
                return None, None, None
            roi_bytes = _v.crop_color_marker_roi_jpeg(img, corners)
            return corners, gains, roi_bytes
        except Exception as exc:  # noqa: BLE001
            _v.logger.debug(f"Ошибка при детекции цветового маркера с ROI: {exc}")
            return None, None, None

    def calibrate_color_from_marker(
        self, image_bytes: bytes | Any
    ) -> tuple[float, float, float] | None:
        """Вычисляет коэффициенты автоцветокоррекции (r, g, b) по эталонному цветовому маркеру."""
        _, gains = self.detect_color_marker_details(image_bytes)
        return gains

    @staticmethod
    def _build_measurements_and_annotate(
        img: Any,
        bin_mask_full: Any,
        raw_contours: Any,
        min_area: float,
        aruco_area_px: float | None = None,
        aruco_size_mm: float | None = None,
        inst_name: str | None = None,
        culture_name: str | None = None,
        camera_name: str | None = None,
        captured_at: str | None = None,
        aruco_corners: Any = None,
        color_marker_corners: Any = None,
    ) -> tuple[bytes, list[PlantMeasurementMeta]]:
        """Фильтрует контуры, считает пиксельные/метрические замеры и наносит CV-разметку."""
        color_poly = None
        if color_marker_corners is not None:
            c_pts = _v.np.asarray(color_marker_corners, dtype=_v.np.float32).reshape(
                -1, 2
            )
            if len(c_pts) >= 4:
                color_poly = _v.np.round(c_pts).astype(_v.np.int32)

        valid_contours_with_area: list[tuple[Any, float]] = []
        for cnt in raw_contours:
            area = float(_v.cv2.contourArea(cnt))
            if area < min_area:
                continue
            if color_poly is not None:
                m = _v.cv2.moments(cnt)
                if m["m00"] != 0:
                    cx = float(m["m10"] / m["m00"])
                    cy = float(m["m01"] / m["m00"])
                else:
                    (cx, cy), _ = _v.cv2.minEnclosingCircle(cnt)
                if (
                    _v.cv2.pointPolygonTest(color_poly, (float(cx), float(cy)), False)
                    >= 0
                ):
                    continue
            valid_contours_with_area.append((cnt, area))

        valid_contours_with_area.sort(key=lambda x: x[1], reverse=True)

        has_aruco = bool(
            aruco_corners is not None
            or (aruco_area_px is not None and float(aruco_area_px) > 0)
        )
        H_px_to_mm = None
        fallback_mm_per_px = None
        if has_aruco:
            H_px_to_mm, _, fallback_mm_per_px = _v.compute_aruco_homography(
                aruco_corners=aruco_corners,
                aruco_size_mm=aruco_size_mm,
                aruco_area_px=aruco_area_px,
            )

        measurements: list[PlantMeasurementMeta] = []
        annotated = img.copy()

        if valid_contours_with_area:
            overlay_mask = bin_mask_full.copy()
            if color_poly is not None:
                _v.cv2.fillPoly(overlay_mask, [color_poly], 0)
            color_mask = _v.np.zeros_like(img)
            color_mask[overlay_mask > 0] = (0, 255, 0)
            annotated = _v.cv2.addWeighted(annotated, 1.0, color_mask, 0.4, 0)

        for plant_idx, (cnt, _) in enumerate(valid_contours_with_area):
            metrics = _v.measure_contour_metrics(
                cnt,
                H_px_to_mm=H_px_to_mm,
                fallback_mm_per_px=fallback_mm_per_px,
            )
            measurements.append(
                PlantMeasurementMeta(
                    plant_index=plant_idx,
                    area_px=metrics["area_px"] or 0.0,
                    width_px=metrics["width_px"],
                    height_px=metrics["height_px"],
                    width_mm=metrics["width_mm"],
                    height_mm=metrics["height_mm"],
                    area_cm2=metrics["area_cm2"],
                )
            )

        annotated = _v.draw_cv_annotations(
            annotated,
            valid_contours_with_area,
            aruco_area_px=aruco_area_px,
            aruco_size_mm=aruco_size_mm,
            inst_name=inst_name,
            culture_name=culture_name,
            camera_name=camera_name,
            captured_at=captured_at,
            aruco_corners=aruco_corners,
            color_marker_corners=color_marker_corners,
            measurements=measurements,
        )

        success, enc_img = _v.cv2.imencode(".jpg", annotated)
        annotated_bytes = enc_img.tobytes() if success else b""
        return annotated_bytes, measurements

    def _normalize_segmentation_mode(self, segmentation_mode: str | None) -> str:
        """Разрешает режим сегментации в конкретный ('onnx' или 'hsv')."""
        raw = str(segmentation_mode or "auto").strip().lower()
        if raw == "hsv":
            return "hsv"

        caps = self.get_segmentation_capabilities()
        onnx_ready = bool(self._session is not None or caps.get("onnx_available"))

        if raw == "onnx":
            if onnx_ready:
                return "onnx"
            reason = caps.get("onnx_unavailable_reason") or "ONNX недоступен"
            _v.logger.warning(
                f"ONNX-сегментация недоступна ({reason}). Используется HSV-пайплайн."
            )
            return "hsv"

        # Обратная совместимость для 'auto' и неизвестных значений
        return "onnx" if onnx_ready else "hsv"

    def _resolve_active_weights(
        self, weights_override: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Возвращает нормализованные веса CV (с учётом опционального override)."""
        if weights_override is not None:
            return normalize_cv_weights({**self.get_weights(), **weights_override})
        return self.get_weights()

    def _finalize_mask_and_annotate(
        self,
        *,
        img: Any,
        bin_mask_full: Any,
        min_area: float,
        weights: dict[str, Any],
        target_plant_count: int | None = None,
        aruco_area_px: float | None = None,
        aruco_size_mm: float | None = None,
        inst_name: str | None = None,
        culture_name: str | None = None,
        camera_name: str | None = None,
        captured_at: str | None = None,
        aruco_corners: Any = None,
        color_marker_corners: Any = None,
    ) -> tuple[bytes, list[PlantMeasurementMeta]]:
        """Разделяет слипшиеся кусты на маске, находит контуры и строит аннотированный кадр."""
        ws_factor = float(weights.get("watershed_factor", 0.0))
        if ws_factor > 0.0 or target_plant_count is not None:
            bin_mask_full = _split_mask_watershed(
                bin_mask_full,
                watershed_factor=ws_factor,
                min_area=min_area,
                target_plant_count=target_plant_count,
                img_bgr=img,
            )

        raw_contours, _ = _v.cv2.findContours(
            bin_mask_full, _v.cv2.RETR_EXTERNAL, _v.cv2.CHAIN_APPROX_SIMPLE
        )
        return self._build_measurements_and_annotate(
            img=img,
            bin_mask_full=bin_mask_full,
            raw_contours=raw_contours,
            min_area=min_area,
            aruco_area_px=aruco_area_px,
            aruco_size_mm=aruco_size_mm,
            inst_name=inst_name,
            culture_name=culture_name,
            camera_name=camera_name,
            captured_at=captured_at,
            aruco_corners=aruco_corners,
            color_marker_corners=color_marker_corners,
        )

    def segment_plants(
        self,
        image_bytes: bytes | Any,
        aruco_area_px: float | None = None,
        aruco_size_mm: float | None = None,
        inst_name: str | None = None,
        culture_name: str | None = None,
        camera_name: str | None = None,
        captured_at: str | None = None,
        aruco_corners: Any = None,
        color_marker_corners: Any = None,
        segmentation_mode: str = "auto",
        weights_override: dict[str, Any] | None = None,
        target_plant_count: int | None = None,
    ) -> tuple[bytes, list[PlantMeasurementMeta]]:
        """Выполняет сегментацию растений и отрисовку маски на кадре.

        Поддерживает режимы segmentation_mode: 'onnx' (с безопасным фолбэком в HSV),
        'hsv' и 'auto' (авторазрешение в 'onnx' при доступности модели, иначе в 'hsv').
        Возвращает кортеж (annotated_image_bytes, measurements).
        """
        if not _v.CV2_AVAILABLE:
            _v.logger.error(
                "OpenCV недоступен. Сегментация невозможна, возврат сырого кадра."
            )
            return _ensure_jpeg_bytes(image_bytes), []

        mode = self._normalize_segmentation_mode(segmentation_mode)

        # 1. Явный или разрешённый HSV-режим
        if mode == "hsv":
            return self._segment_plants_hsv(
                image_bytes,
                aruco_area_px=aruco_area_px,
                aruco_size_mm=aruco_size_mm,
                inst_name=inst_name,
                culture_name=culture_name,
                camera_name=camera_name,
                captured_at=captured_at,
                aruco_corners=aruco_corners,
                color_marker_corners=color_marker_corners,
                weights_override=weights_override,
                target_plant_count=target_plant_count,
            )

        # 2. Ленивая загрузка ONNX-сессии (в mock_mode разрешаем, если ONNX доступен)
        session = self._ensure_session(allow_in_mock=True)
        if session is None:
            return self._segment_plants_hsv(
                image_bytes,
                aruco_area_px=aruco_area_px,
                aruco_size_mm=aruco_size_mm,
                inst_name=inst_name,
                culture_name=culture_name,
                camera_name=camera_name,
                captured_at=captured_at,
                aruco_corners=aruco_corners,
                color_marker_corners=color_marker_corners,
                weights_override=weights_override,
                target_plant_count=target_plant_count,
            )

        try:
            img = _decode_bgr_input(image_bytes)
            if img is None:
                return _ensure_jpeg_bytes(image_bytes), []

            h, w = img.shape[:2]
            weights = self._resolve_active_weights(weights_override)

            input_meta = session.get_inputs()[0]
            input_name = input_meta.name
            target_h, target_w, layout = _resolve_onnx_input_size(input_meta.shape)

            resized = _v.cv2.resize(
                img, (target_w, target_h), interpolation=_v.cv2.INTER_LINEAR
            )
            rgb = (
                _v.cv2.cvtColor(resized, _v.cv2.COLOR_BGR2RGB).astype(_v.np.float32)
                / 255.0
            )
            if layout == "NHWC":
                tensor = rgb[_v.np.newaxis, ...]
            else:
                tensor = _v.np.transpose(rgb, (2, 0, 1))[_v.np.newaxis, ...]

            outputs = session.run(None, {input_name: tensor})
            bin_mask_full = _postprocess_onnx_mask(
                outputs[0],
                orig_w=w,
                orig_h=h,
                threshold=float(weights["onnx_threshold"]),
            )

            # Адаптивный порог минимальной площади от разрешения кадра с учётом калибровки
            min_area = max(
                20.0,
                max(150.0, float(w * h) * 0.0005) * float(weights["min_area_factor"]),
            )
            annotated_bytes, measurements = self._finalize_mask_and_annotate(
                img=img,
                bin_mask_full=bin_mask_full,
                min_area=min_area,
                weights=weights,
                target_plant_count=target_plant_count,
                aruco_area_px=aruco_area_px,
                aruco_size_mm=aruco_size_mm,
                inst_name=inst_name,
                culture_name=culture_name,
                camera_name=camera_name,
                captured_at=captured_at,
                aruco_corners=aruco_corners,
                color_marker_corners=color_marker_corners,
            )
            return (annotated_bytes or _ensure_jpeg_bytes(image_bytes)), measurements

        except Exception as e:  # noqa: BLE001
            _v.logger.warning(
                f"Ошибка инференса ONNX-модели: {e}. Применяется fallback-сегментация по HSV."
            )
            return self._segment_plants_hsv(
                image_bytes,
                aruco_area_px=aruco_area_px,
                aruco_size_mm=aruco_size_mm,
                inst_name=inst_name,
                culture_name=culture_name,
                camera_name=camera_name,
                captured_at=captured_at,
                aruco_corners=aruco_corners,
                color_marker_corners=color_marker_corners,
                weights_override=weights_override,
                target_plant_count=target_plant_count,
            )

    def _segment_plants_hsv(
        self,
        image_bytes: bytes | Any,
        aruco_area_px: float | None = None,
        aruco_size_mm: float | None = None,
        inst_name: str | None = None,
        culture_name: str | None = None,
        camera_name: str | None = None,
        captured_at: str | None = None,
        aruco_corners: Any = None,
        color_marker_corners: Any = None,
        weights_override: dict[str, Any] | None = None,
        target_plant_count: int | None = None,
    ) -> tuple[bytes, list[PlantMeasurementMeta]]:
        """Сегментация растений в mock-режиме по цветовому порогу HSV."""
        if not _v.CV2_AVAILABLE:
            return _ensure_jpeg_bytes(image_bytes), []

        try:
            img = _decode_bgr_input(image_bytes)
            if img is None:
                return _ensure_jpeg_bytes(image_bytes), []

            h, w = img.shape[:2]
            weights = self._resolve_active_weights(weights_override)

            # Адаптивный порог минимальной площади от разрешения кадра с учётом калибровки
            min_area = max(
                20.0,
                max(350.0, float(w * h) * 0.0012) * float(weights["min_area_factor"]),
            )

            # Шумоподавление перед HSV, чтобы убрать матричный цветовой шум камеры в тёмных участках
            denoised = _v.cv2.medianBlur(img, 5)
            denoised = _v.cv2.GaussianBlur(denoised, (3, 3), 0)
            hsv = _v.cv2.cvtColor(denoised, _v.cv2.COLOR_BGR2HSV)

            lower_green = _v.np.array(
                [int(weights["h_min"]), int(weights["s_min"]), int(weights["v_min"])],
                dtype=_v.np.uint8,
            )
            upper_green = _v.np.array(
                [int(weights["h_max"]), 255, 255],
                dtype=_v.np.uint8,
            )
            mask = _v.cv2.inRange(hsv, lower_green, upper_green)

            # Морфологическая очистка: удаление мелкого шума (OPEN 3x3) и склейка разрывов внутри куста (CLOSE)
            kernel_open = _v.cv2.getStructuringElement(_v.cv2.MORPH_ELLIPSE, (5, 5))
            mask = _v.cv2.morphologyEx(
                mask, _v.cv2.MORPH_OPEN, kernel_open, iterations=1
            )
            merge_px = max(1, int(weights["merge_distance_px"]))
            if merge_px > 1:
                kernel_close = _v.cv2.getStructuringElement(
                    _v.cv2.MORPH_ELLIPSE, (merge_px, merge_px)
                )
                mask = _v.cv2.morphologyEx(
                    mask, _v.cv2.MORPH_CLOSE, kernel_close, iterations=1
                )

            annotated_bytes, measurements = self._finalize_mask_and_annotate(
                img=img,
                bin_mask_full=mask,
                min_area=min_area,
                weights=weights,
                target_plant_count=target_plant_count,
                aruco_area_px=aruco_area_px,
                aruco_size_mm=aruco_size_mm,
                inst_name=inst_name,
                culture_name=culture_name,
                camera_name=camera_name,
                captured_at=captured_at,
                aruco_corners=aruco_corners,
                color_marker_corners=color_marker_corners,
            )
            return (annotated_bytes or _ensure_jpeg_bytes(image_bytes)), measurements

        except Exception as exc:  # noqa: BLE001
            _v.logger.warning(f"Ошибка при HSV-сегментации: {exc}")
            return _ensure_jpeg_bytes(image_bytes), []

    def process_capture(
        self,
        image_bytes: bytes | Any,
        inst_name: str | None = None,
        culture_name: str | None = None,
        camera_name: str | None = None,
        captured_at: str | None = None,
        aruco_size_mm: float | None = None,
        segmentation_mode: str = "auto",
    ) -> tuple[bytes, float | None, list[PlantMeasurementMeta]]:
        """Полная обработка кадра: детекция ArUco, цветового маркера и сегментация растений."""
        # Декодируем входной кадр ровно 1 раз и переиспользуем готовый BGR np.ndarray
        img = _decode_bgr_input(image_bytes)
        cv_input = img if img is not None else image_bytes
        aruco_area, aruco_corners = self.detect_aruco_details(cv_input)
        color_corners, _ = self.detect_color_marker_details(cv_input)
        annotated_bytes, measurements = self.segment_plants(
            cv_input,
            aruco_area_px=aruco_area,
            aruco_size_mm=aruco_size_mm,
            inst_name=inst_name,
            culture_name=culture_name,
            camera_name=camera_name,
            captured_at=captured_at,
            aruco_corners=aruco_corners,
            color_marker_corners=color_corners,
            segmentation_mode=segmentation_mode,
        )
        if not annotated_bytes:
            annotated_bytes = _ensure_jpeg_bytes(image_bytes)
        return annotated_bytes, aruco_area, measurements

    def relabel_capture(
        self,
        image_input: bytes | str | Path | Any,
        *,
        plant_count: int | None = None,
        area_direction: str | None = None,
        area_value: float | None = None,
        weights_state: dict[str, Any] | None = None,
        feedback_already_applied: bool = False,
        inst_name: str | None = None,
        culture_name: str | None = None,
        camera_name: str | None = None,
        captured_at: str | None = None,
        aruco_size_mm: float | None = None,
        segmentation_mode: str = "auto",
        persist: bool = True,
    ) -> tuple[bytes, float | None, list[PlantMeasurementMeta], dict[str, Any]]:
        """Переразмечает кадр с учётом поправок пользователя, обновляет и возвращает веса CV."""
        raw_input: bytes | Any = image_input
        if isinstance(image_input, (str, Path)):
            raw_input = Path(image_input).read_bytes()

        img = _decode_bgr_input(raw_input)
        cv_input = img if img is not None else raw_input
        aruco_area, aruco_corners = self.detect_aruco_details(cv_input)
        color_corners, _ = self.detect_color_marker_details(cv_input)

        base_state = (
            normalize_cv_weights_state(
                weights_state, base_state=self.get_weights_state()
            )
            if weights_state is not None
            else self.get_weights_state()
        )
        base_weights = dict(base_state["weights"])

        has_correction = (
            plant_count is not None
            or area_direction is not None
            or area_value is not None
        )

        # Первичный замер на исходных весах для расчёта дельты feedback
        annotated_bytes, measurements = self.segment_plants(
            cv_input,
            aruco_area_px=aruco_area,
            aruco_size_mm=aruco_size_mm,
            inst_name=inst_name,
            culture_name=culture_name,
            camera_name=camera_name,
            captured_at=captured_at,
            aruco_corners=aruco_corners,
            color_marker_corners=color_corners,
            segmentation_mode=segmentation_mode,
            weights_override=base_weights,
        )

        updated_state = copy.deepcopy(base_state)
        if has_correction and not feedback_already_applied:
            det_area_px = sum(m.area_px for m in measurements)
            det_area_cm2_vals = [
                m.area_cm2 for m in measurements if m.area_cm2 is not None
            ]
            det_area_cm2 = sum(det_area_cm2_vals) if det_area_cm2_vals else None
            updated_state = apply_cv_feedback(
                base_state,
                plant_count=plant_count,
                area_direction=area_direction,
                area_value=area_value,
                detected_count=len(measurements),
                detected_area_px=det_area_px,
                detected_area_cm2=det_area_cm2,
            )

        best_weights = dict(updated_state["weights"])
        if has_correction:
            annotated_bytes, measurements = self.segment_plants(
                cv_input,
                aruco_area_px=aruco_area,
                aruco_size_mm=aruco_size_mm,
                inst_name=inst_name,
                culture_name=culture_name,
                camera_name=camera_name,
                captured_at=captured_at,
                aruco_corners=aruco_corners,
                color_marker_corners=color_corners,
                segmentation_mode=segmentation_mode,
                weights_override=best_weights,
                target_plant_count=plant_count,
            )

        # Если количество кустов всё ещё отличается от целевого — докручиваем параметры под кадр
        if (
            plant_count is not None
            and plant_count >= 0
            and len(measurements) != plant_count
        ):
            best_diff = abs(len(measurements) - plant_count)
            candidates: list[dict[str, Any]] = []
            if len(measurements) < plant_count:
                cur_ws = float(best_weights["watershed_factor"])
                for ws in (max(0.4, cur_ws), 0.55, 0.72, 0.85):
                    candidates.append(
                        {
                            **best_weights,
                            "watershed_factor": ws,
                            "merge_distance_px": max(
                                1, int(best_weights["merge_distance_px"]) - 3
                            ),
                        }
                    )
                candidates.append(
                    {
                        **best_weights,
                        "watershed_factor": 0.75,
                        "merge_distance_px": 1,
                        "min_area_factor": max(
                            0.25, float(best_weights["min_area_factor"]) * 0.55
                        ),
                    }
                )
            else:
                cur_maf = float(best_weights["min_area_factor"])
                for mul in (1.5, 2.2, 3.5):
                    candidates.append(
                        {
                            **best_weights,
                            "min_area_factor": min(8.0, cur_maf * mul),
                            "watershed_factor": 0.0,
                            "merge_distance_px": min(
                                25, int(best_weights["merge_distance_px"]) + 4
                            ),
                        }
                    )

            for cand_raw in candidates:
                cand = normalize_cv_weights(cand_raw)
                cand_ann, cand_meas = self.segment_plants(
                    cv_input,
                    aruco_area_px=aruco_area,
                    aruco_size_mm=aruco_size_mm,
                    inst_name=inst_name,
                    culture_name=culture_name,
                    camera_name=camera_name,
                    captured_at=captured_at,
                    aruco_corners=aruco_corners,
                    color_marker_corners=color_corners,
                    segmentation_mode=segmentation_mode,
                    weights_override=cand,
                    target_plant_count=plant_count,
                )
                diff = abs(len(cand_meas) - plant_count)
                if diff < best_diff:
                    best_diff = diff
                    best_weights = cand
                    annotated_bytes = cand_ann
                    measurements = cand_meas
                    if diff == 0:
                        break

        # Если указана целевая площадь, дополнительно подстраиваем пороги под реальную маску
        if area_value is not None and area_value > 0:
            target_area = float(area_value)

            def _total_area(meas_list: list[PlantMeasurementMeta]) -> float:
                cm2_vals = [
                    float(m.area_cm2) for m in meas_list if m.area_cm2 is not None
                ]
                if cm2_vals:
                    return sum(cm2_vals)
                return sum(float(m.area_px) for m in meas_list)

            cur_area = _total_area(measurements)
            best_area_diff = abs(cur_area - target_area)
            cur_count_diff = (
                abs(len(measurements) - plant_count)
                if (plant_count is not None and plant_count >= 0)
                else 0
            )
            if len(measurements) == 0 or best_area_diff > target_area * 0.05:
                area_candidates: list[dict[str, Any]] = []
                if cur_area < target_area:
                    for step in (1, 2, 3):
                        area_candidates.append(
                            {
                                **best_weights,
                                "s_min": max(
                                    15, int(best_weights["s_min"]) - 15 * step
                                ),
                                "v_min": max(
                                    15, int(best_weights["v_min"]) - 12 * step
                                ),
                                "h_min": max(10, int(best_weights["h_min"]) - 3 * step),
                                "h_max": min(
                                    105, int(best_weights["h_max"]) + 3 * step
                                ),
                                "onnx_threshold": max(
                                    0.15,
                                    float(best_weights["onnx_threshold"]) - 0.1 * step,
                                ),
                                "merge_distance_px": min(
                                    25,
                                    int(best_weights["merge_distance_px"]) + 2 * step,
                                ),
                            }
                        )
                else:
                    for step in (1, 2, 3):
                        new_h_min = int(best_weights["h_min"]) + 2 * step
                        new_h_max = int(best_weights["h_max"]) - 2 * step
                        if new_h_min >= new_h_max - 4:
                            mid = (
                                int(best_weights["h_min"]) + int(best_weights["h_max"])
                            ) // 2
                            new_h_min, new_h_max = mid - 2, mid + 2
                        area_candidates.append(
                            {
                                **best_weights,
                                "s_min": min(
                                    220, int(best_weights["s_min"]) + 18 * step
                                ),
                                "v_min": min(
                                    220, int(best_weights["v_min"]) + 15 * step
                                ),
                                "h_min": new_h_min,
                                "h_max": new_h_max,
                                "onnx_threshold": min(
                                    0.85,
                                    float(best_weights["onnx_threshold"]) + 0.1 * step,
                                ),
                            }
                        )

                for cand_raw in area_candidates:
                    cand = normalize_cv_weights(cand_raw)
                    cand_ann, cand_meas = self.segment_plants(
                        cv_input,
                        aruco_area_px=aruco_area,
                        aruco_size_mm=aruco_size_mm,
                        inst_name=inst_name,
                        culture_name=culture_name,
                        camera_name=camera_name,
                        captured_at=captured_at,
                        aruco_corners=aruco_corners,
                        color_marker_corners=color_corners,
                        segmentation_mode=segmentation_mode,
                        weights_override=cand,
                        target_plant_count=plant_count,
                    )
                    if plant_count is not None and plant_count >= 0:
                        cand_count_diff = abs(len(cand_meas) - plant_count)
                        if cand_count_diff > cur_count_diff:
                            continue
                    elif len(cand_meas) == 0:
                        continue

                    cand_area_diff = abs(_total_area(cand_meas) - target_area)
                    better_count = (
                        plant_count is not None
                        and plant_count >= 0
                        and abs(len(cand_meas) - plant_count) < cur_count_diff
                    )
                    if better_count or cand_area_diff < best_area_diff:
                        if plant_count is not None and plant_count >= 0:
                            cur_count_diff = abs(len(cand_meas) - plant_count)
                        best_area_diff = cand_area_diff
                        best_weights = cand
                        annotated_bytes = cand_ann
                        measurements = cand_meas
                        if best_area_diff <= target_area * 0.03 and cur_count_diff == 0:
                            break

        updated_state["weights"] = normalize_cv_weights(best_weights)
        saved_state = self.set_weights_state(updated_state, persist=persist)
        if not annotated_bytes:
            annotated_bytes = _ensure_jpeg_bytes(raw_input)
        return annotated_bytes, aruco_area, measurements, saved_state
