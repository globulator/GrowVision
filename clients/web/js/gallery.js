// clients/web/js/gallery.js
// Модальное окно «Галерея и таймлапс»: чистый плеер, клиентский GIF-экспорт, жесты и горячие клавиши

import { api } from './api.js';
import { Modal, showConfirm, showError, showToast } from './dialogs.js';
import { encodeGifFromImages } from './gif_encoder.js';
import {
  getLoadingSpinnerHTML,
  getPlaceholderHTML,
  getRandomGifPhrase,
  getRandomRelabelPhrase,
} from './placeholders.js';
import { renderSvgLineChart } from './components/svg_chart.js';

let currentUnit = null;
let currentRole = 'guest';
let galleryModalCtrl = null;

// Загруженные метаданные кадров с сервера
let allRawFrames = [];
let currentCameraFrames = [];
let availableCameras = [];
let selectedCameraIndex = 0; // индекс в availableCameras
let currentLayer = 'raw'; // 'raw' или 'ann'
let isChartOpen = false;
let chartMode = 'cm2'; // 'cm2' | 'px'
let isRelabelOpen = false;
let isRelabelSubmitting = false;
let relabelAreaDir = 'none'; // 'smaller' | 'none' | 'larger'
let relabelCountScope = 'current'; // 'current' | 'all'
let relabelAreaScope = 'current'; // 'current' | 'all'
let relabelArucoAction = 'redetect'; // 'redetect' | 'apply'
let relabelArucoScope = 'missing'; // 'missing' | 'all'
let activeTaskOverlayCancel = null;
let taskOverlayEscapeBound = false;
let lastRenderedRelabelFrameKey = null;
let onGalleryChangedCallback = null;

// Кеш загруженных изображений для текущей выборки
let loadedImages = []; // Array of Image objects
let currentFrameIndex = 0;
let isPlaying = false;
let playTimer = null;
let playbackSessionId = 0;
let currentLoadId = 0;
let isEncodingGif = false;
let framesLoadPromise = null;
let galleryCacheBuster = Date.now();
let renderRequestId = 0;
let galleryFrontImg = null;
let galleryBackImg = null;
const decodedFrameSrcs = new Set();
const activePreloadImages = new Set();
const PRELOAD_WINDOW_AHEAD = 6;

// Жесты: дабл-тап и свайпы
let lastTapTime = 0;
let touchStartX = 0;
let touchStartY = 0;

function resetGalleryModalState() {
  // Отменяем воспроизведение и инкрементируем loadId для отмены параллельных загрузок
  isPlaying = false;
  playbackSessionId++;
  clearTimeout(playTimer);
  clearInterval(playTimer);
  playTimer = null;
  currentLoadId++;
  renderRequestId++;
  cancelActivePreloads();
  galleryFrontImg = null;
  galleryBackImg = null;
  decodedFrameSrcs.clear();

  // Очищаем кеш изображений для освобождения памяти
  loadedImages.forEach((img) => {
    img.src = '';
  });
  loadedImages = [];
  allRawFrames = [];
  currentCameraFrames = [];
  isChartOpen = false;
  chartMode = 'cm2';
  updateChartPanelUi();
  isRelabelOpen = false;
  isRelabelSubmitting = false;
  lastRenderedRelabelFrameKey = null;
  resetRelabelFormState();
  updateRelabelUi();
  currentUnit = null;
}

function getGalleryModalCtrl() {
  if (!galleryModalCtrl) {
    galleryModalCtrl = new Modal('modal-gallery', {
      closeBtn: 'modal-gallery-close',
      ignoreEscapeWhenInput: true,
      onClose: resetGalleryModalState,
    });
  }
  return galleryModalCtrl;
}

export function setGalleryChangedHandler(fn) {
  onGalleryChangedCallback = fn;
}

export function setGalleryRole(role) {
  currentRole = role;
  updateLayerVisibility();
  const modal = document.getElementById('modal-gallery');
  if (
    role !== 'biologist' &&
    role !== 'developer' &&
    modal &&
    !modal.classList.contains('hidden') &&
    currentUnit
  ) {
    loadCameraFrames();
  }
  updateRelabelUi();
}

export async function openGalleryModal(unit) {
  currentUnit = unit;
  currentLayer = 'raw';
  isPlaying = false;
  playbackSessionId++;
  isChartOpen = false;
  chartMode = 'cm2';
  isRelabelOpen = false;
  isRelabelSubmitting = false;
  lastRenderedRelabelFrameKey = null;
  galleryCacheBuster = Date.now();
  clearTimeout(playTimer);
  clearInterval(playTimer);
  playTimer = null;
  cancelActivePreloads();
  updateChartPanelUi();
  resetRelabelFormState();

  const modalCtrl = getGalleryModalCtrl();
  const modal = modalCtrl.getElement();
  if (!modal) return;

  const titleEl = document.getElementById('gallery-title');
  if (titleEl) {
    titleEl.textContent = `Галерея: ${unit.name}`;
  }

  // Слой «Разметка» доступен биологу и разработчику (скрыт только для гостя)
  updateLayerVisibility();
  updateRelabelUi();

  modalCtrl.open();

  // Блокируем управление на время первоначальной загрузки метаданных
  setControlsDisabled(true);
  showLoadingPlaceholder();

  try {
    const framesResp = await api.getInstallationFrames(unit.id, 500);
    const frames = Array.isArray(framesResp) ? framesResp : (framesResp?.frames || []);
    if (!frames || frames.length === 0) {
      allRawFrames = [];
      loadedImages = [];
      setControlsDisabled(true);
      const box = document.getElementById('gallery-image-box');
      if (box) {
        box.innerHTML = getPlaceholderHTML('A');
      }
      const metaBox = document.getElementById('gallery-meta');
      if (metaBox) metaBox.textContent = 'Кадры отсутствуют';
      updateFpsAndWarnings(0);
      updateRelabelUi();
      return;
    }

    allRawFrames = frames;
    detectCameras(frames);
    selectedCameraIndex = 0;

    updateCameraSwitcherUi();
    await loadCameraFrames();
  } catch (err) {
    setControlsDisabled(true);
    const box = document.getElementById('gallery-image-box');
    if (box) {
      box.innerHTML = getPlaceholderHTML('C');
    }
    const metaBox = document.getElementById('gallery-meta');
    if (metaBox) metaBox.textContent = 'Связь с сервером временно оборвалась';
    updateFpsAndWarnings(0);
    updateRelabelUi();
  }
}

export function closeGalleryModal() {
  getGalleryModalCtrl().close();
}

// Определение камер с порогом 10 минут
function detectCameras(frames) {
  const camIds = new Set();
  frames.forEach((f) => {
    if (f.camera_id) camIds.add(f.camera_id);
  });

  const sortedCamIds = Array.from(camIds).sort((a, b) => a - b);
  if (sortedCamIds.length <= 1) {
    availableCameras = sortedCamIds;
    return;
  }

  // Проверяем, есть ли съемка с разницей <= 10 мин
  const thresholdMs = 10 * 60 * 1000;
  let hasPairs = false;

  const sortedByTime = [...frames].sort(
    (a, b) => new Date(a.captured_at) - new Date(b.captured_at)
  );

  for (let i = 0; i < sortedByTime.length - 1; i++) {
    const f1 = sortedByTime[i];
    const f2 = sortedByTime[i + 1];
    if (f1.camera_id !== f2.camera_id) {
      const diff = Math.abs(new Date(f2.captured_at) - new Date(f1.captured_at));
      if (diff <= thresholdMs) {
        hasPairs = true;
        break;
      }
    }
  }

  availableCameras = hasPairs ? sortedCamIds : (sortedCamIds.length > 0 ? [sortedCamIds[0]] : []);
}

function updateCameraSwitcherUi() {
  const camBtn = document.getElementById('gallery-btn-camera-switch');
  const camText = document.getElementById('gallery-camera-label');
  if (!camBtn) return;

  if (availableCameras.length > 1) {
    camBtn.classList.remove('hidden');
    const curCamId = availableCameras[selectedCameraIndex];
    if (camText) camText.textContent = `Камера ${selectedCameraIndex + 1}`;
  } else {
    camBtn.classList.add('hidden');
  }
}

// Загрузка изображений для текущей камеры и слоя
async function loadCameraFrames({ preserveSelection = false } = {}) {
  const prevFrame = preserveSelection ? currentCameraFrames[currentFrameIndex] : null;
  const prevCaptureId = prevFrame ? (prevFrame.capture_id ?? prevFrame.id ?? null) : null;
  const prevIndex = preserveSelection ? currentFrameIndex : null;

  const thisLoadId = ++currentLoadId;
  renderRequestId++;
  galleryFrontImg = null;
  galleryBackImg = null;
  decodedFrameSrcs.clear();
  pausePlayback();
  setControlsDisabled(true);
  showLoadingPlaceholder();

  const targetCamId = availableCameras[selectedCameraIndex];
  // Фильтруем кадры для выбранной камеры и сортируем хронологически от старых к новым
  let filtered = allRawFrames.filter((f) => {
    if (!targetCamId) return true;
    return f.camera_id === targetCamId;
  });

  filtered.sort((a, b) => new Date(a.captured_at) - new Date(b.captured_at));

  if (filtered.length === 0) {
    filtered = [...allRawFrames].sort(
      (a, b) => new Date(a.captured_at) - new Date(b.captured_at)
    );
  }
  currentCameraFrames = filtered;
  if (isChartOpen) {
    chartMode = resolveDefaultGrowthChartMode(currentCameraFrames);
    renderGrowthChart();
  }

  framesLoadPromise = null;
  if (filtered.length === 0) {
    loadedImages = [];
    updateFpsAndWarnings(0);
    setControlsDisabled(false);
    updatePlaybackUi();
    updateRelabelUi();
    return;
  }

  const frameUrls = filtered.map((frame) => {
    const rawUrl = frame.raw_url || frame.raw_image_url || '';
    const annUrl = frame.annotated_url || frame.annotated_image_url || '';
    const url = currentLayer === 'ann' && annUrl ? annUrl : (rawUrl || annUrl);
    if (!url) return '';
    const sep = url.includes('?') ? '&' : '?';
    return `${url}${sep}t=${galleryCacheBuster}`;
  });

  // Сразу готовим слоты с метаданными, чтобы открыть целевой кадр без ожидания всей пачки
  const images = filtered.map((frame, idx) => {
    const img = new Image();
    img.crossOrigin = 'anonymous';
    img.dataset.capturedAt = frame.captured_at || '';
    img.dataset.areaDisplay = frame.area_display || '—';
    img.dataset.targetSrc = frameUrls[idx];
    img.dataset.loaded = 'false';
    return img;
  });
  loadedImages = images;

  const totalCount = images.length;
  const durInput = document.getElementById('gallery-duration-input');
  if (durInput) {
    durInput.min = '1';
    durInput.step = '1';
    const recommendedSec = Math.max(1, Math.round(totalCount / 15));
    durInput.value = String(recommendedSec);
  }
  updateFpsAndWarnings(totalCount);

  // Определяем целевой кадр (последний или сохранённый при смене слоя)
  let targetFrameIndex = Math.max(0, totalCount - 1);
  if (preserveSelection && totalCount > 0) {
    if (prevCaptureId !== null && prevCaptureId !== undefined) {
      const matchedIdx = filtered.findIndex(
        (f) => (f.capture_id ?? f.id) === prevCaptureId
      );
      if (matchedIdx !== -1 && matchedIdx < totalCount) {
        targetFrameIndex = matchedIdx;
      } else if (prevIndex !== null && prevIndex >= 0) {
        targetFrameIndex = Math.min(prevIndex, totalCount - 1);
      }
    } else if (prevIndex !== null && prevIndex >= 0) {
      targetFrameIndex = Math.min(prevIndex, totalCount - 1);
    }
  }

  const loadPromises = new Map();
  function loadOne(idx) {
    if (thisLoadId !== currentLoadId) return Promise.resolve(null);
    if (loadPromises.has(idx)) return loadPromises.get(idx);

    const frame = filtered[idx];
    const targetSrc = frameUrls[idx];
    const promise = new Promise((resolve) => {
      let attempts = 0;
      function tryLoad() {
        if (thisLoadId !== currentLoadId) {
          resolve(null);
          return;
        }
        const img = new Image();
        img.crossOrigin = 'anonymous';
        img.dataset.capturedAt = frame.captured_at || '';
        img.dataset.areaDisplay = frame.area_display || '—';
        img.dataset.targetSrc = targetSrc;
        img.onload = () => {
          const finalize = () => {
            if (thisLoadId !== currentLoadId) {
              resolve(null);
              return;
            }
            img.dataset.loaded = 'true';
            decodedFrameSrcs.add(img.src || targetSrc);
            images[idx] = img;
            resolve(img);
          };
          if (typeof img.decode === 'function') {
            img.decode().then(finalize, finalize);
          } else {
            finalize();
          }
        };
        img.onerror = () => {
          attempts++;
          if (attempts < 2) {
            setTimeout(tryLoad, 300);
          } else {
            img.dataset.broken = 'true';
            img.dataset.loaded = 'false';
            images[idx] = img;
            resolve(img);
          }
        };
        img.src = targetSrc;
      }
      tryLoad();
    });
    loadPromises.set(idx, promise);
    return promise;
  }

  // 1. Загружаем и показываем целевой кадр первым
  await loadOne(targetFrameIndex);
  if (thisLoadId !== currentLoadId) return;

  currentFrameIndex = targetFrameIndex;
  await renderCurrentFrame();
  if (thisLoadId !== currentLoadId) return;
  setControlsDisabled(false);
  updatePlaybackUi();
  updateRelabelUi();

  // 2. Остальные кадры догружаем в фоне (до 6 параллельно), начиная с индекса 0 для Play
  const queue = [];
  for (let i = 0; i < totalCount; i++) {
    if (i !== targetFrameIndex) queue.push(i);
  }
  const concurrency = 6;
  let cursor = 0;

  async function worker() {
    while (cursor < queue.length) {
      if (thisLoadId !== currentLoadId) break;
      const idx = queue[cursor++];
      await loadOne(idx);
    }
  }

  const workers = [];
  for (let w = 0; w < Math.min(concurrency, queue.length); w++) {
    workers.push(worker());
  }
  const bgPromise = Promise.all(workers).then(() => {
    if (thisLoadId === currentLoadId && framesLoadPromise === bgPromise) {
      framesLoadPromise = null;
    }
  });
  framesLoadPromise = bgPromise;
}

function showLoadingPlaceholder() {
  const box = document.getElementById('gallery-image-box');
  if (box) {
    box.innerHTML = `
      <div class="gallery-skeleton-placeholder plant-lifecycle-spinner">
        <svg viewBox="0 0 64 64" width="56" height="56" class="plant-cycle-svg" aria-hidden="true">
          <path class="plant-ground" d="M12 52 H52" stroke="#334155" stroke-width="2" stroke-linecap="round"/>
          <ellipse class="plant-seed" cx="32" cy="50" rx="4" ry="3" fill="#10b981"/>
          <path class="plant-stem" d="M32 50 Q32 36 32 24" fill="none" stroke="#10b981" stroke-width="2.5" stroke-linecap="round"/>
          <path class="plant-sprout-left" d="M32 38 Q22 36 20 28 Q28 28 32 36" fill="#10b981"/>
          <path class="plant-leaf-right" d="M32 30 Q44 26 44 16 Q34 18 32 26" fill="#059669"/>
          <path class="plant-top-leaf" d="M32 24 Q32 10 32 8 Q36 14 32 24" fill="#34d399"/>
        </svg>
        <span class="placeholder-text">Растение растёт, кадры загружаются...</span>
      </div>
    `;
  }
}

function updateFpsAndWarnings(framesCount) {
  const durInput = document.getElementById('gallery-duration-input');
  const fpsValEl = document.getElementById('gallery-fps-value');
  const fpsWarnEl = document.getElementById('gallery-fps-warning');
  const durErrEl = document.getElementById('gallery-duration-error');
  const downloadBtn = document.getElementById('gallery-btn-download');

  if (!durInput || !fpsValEl) return false;

  const rawVal = durInput.value.trim();
  const val = Number(rawVal);

  if (!rawVal || isNaN(val) || val < 1 || !Number.isInteger(val)) {
    if (durErrEl) {
      durErrEl.textContent = 'Минимум 1 с';
      durErrEl.classList.remove('hidden');
    }
    if (fpsWarnEl) fpsWarnEl.classList.add('hidden');
    fpsValEl.textContent = '— fps';
    if (downloadBtn) downloadBtn.disabled = true;
    return false;
  }

  if (durErrEl) {
    durErrEl.textContent = '';
    durErrEl.classList.add('hidden');
  }
  if (downloadBtn) downloadBtn.disabled = false;

  if (framesCount <= 0) {
    fpsValEl.textContent = '— fps';
    if (fpsWarnEl) fpsWarnEl.classList.add('hidden');
    return true;
  }

  const fps = framesCount / val;
  fpsValEl.textContent = `${fps.toFixed(1)} fps`;

  if (fps > 30) {
    if (fpsWarnEl) {
      fpsWarnEl.textContent = 'Макс. 30 FPS';
      fpsWarnEl.classList.remove('hidden');
    }
  } else if (val > framesCount) {
    if (fpsWarnEl) {
      fpsWarnEl.textContent = 'Каждый кадр удерживается дольше 1 с';
      fpsWarnEl.classList.remove('hidden');
    }
  } else {
    if (fpsWarnEl) fpsWarnEl.classList.add('hidden');
  }

  return true;
}

function waitForImageReady(imgEl, srcUrl) {
  return new Promise((resolve) => {
    if (!srcUrl) {
      resolve(false);
      return;
    }
    const finish = () => {
      if (typeof imgEl.decode === 'function') {
        imgEl.decode().then(() => resolve(true), () => resolve(true));
      } else {
        resolve(true);
      }
    };
    if ((imgEl.src === srcUrl || imgEl.getAttribute('src') === srcUrl) && imgEl.complete) {
      if (imgEl.naturalWidth > 0) {
        finish();
      } else {
        resolve(false);
      }
      return;
    }
    imgEl.onload = () => finish();
    imgEl.onerror = () => resolve(false);
    imgEl.src = srcUrl;
  });
}

function cancelActivePreloads() {
  activePreloadImages.forEach((img) => {
    img.onload = null;
    img.onerror = null;
    img.src = '';
  });
  activePreloadImages.clear();
}

function preloadFrameWindow(centerIndex, lookAhead = PRELOAD_WINDOW_AHEAD) {
  if (!loadedImages.length) return;
  const sessionToken = playbackSessionId;
  const indices = [];
  for (let step = 1; step <= lookAhead; step++) {
    const nextIdx = centerIndex + step;
    if (nextIdx < loadedImages.length) indices.push(nextIdx);
  }
  if (centerIndex - 1 >= 0) {
    indices.push(centerIndex - 1);
  }
  indices.forEach((idx) => {
    if (sessionToken !== playbackSessionId) return;
    const target = loadedImages[idx];
    if (!target || target.dataset.broken === 'true' || !target.src) return;
    if (decodedFrameSrcs.has(target.src)) return;
    const hiddenPreload = new Image();
    hiddenPreload.crossOrigin = 'anonymous';
    activePreloadImages.add(hiddenPreload);
    waitForImageReady(hiddenPreload, target.src).then((ok) => {
      activePreloadImages.delete(hiddenPreload);
      if (sessionToken !== playbackSessionId) return;
      if (ok) decodedFrameSrcs.add(target.src);
    });
  });
}

function ensureDoubleBufferImgs(box) {
  if (
    galleryFrontImg &&
    galleryBackImg &&
    galleryFrontImg.parentElement === box &&
    galleryBackImg.parentElement === box
  ) {
    return { front: galleryFrontImg, back: galleryBackImg };
  }
  const hasPlaceholder = box.querySelector('.snap-loading-placeholder') !== null;
  if (!hasPlaceholder) {
    box.innerHTML = '';
  }
  const front = document.createElement('img');
  front.className = 'gallery-main-img gallery-buffer-hidden';
  front.alt = '';
  front.crossOrigin = 'anonymous';

  const back = document.createElement('img');
  back.className = 'gallery-main-img gallery-buffer-hidden';
  back.alt = '';
  back.crossOrigin = 'anonymous';

  box.appendChild(front);
  box.appendChild(back);
  galleryFrontImg = front;
  galleryBackImg = back;
  return { front, back };
}

async function renderCurrentFrame() {
  const box = document.getElementById('gallery-image-box');
  const metaBox = document.getElementById('gallery-meta');
  const slider = document.getElementById('gallery-slider');
  if (!box || loadedImages.length === 0) return;

  const frameIdx = currentFrameIndex;
  const img = loadedImages[frameIdx];
  if (!img) return;

  // Обновление ползунка
  if (slider) {
    slider.min = '0';
    slider.max = String(loadedImages.length - 1);
    slider.value = String(frameIdx);
  }

  // Метаданные: Кадр X из N | Время (локальное браузера) | Площадь
  if (metaBox) {
    const total = loadedImages.length;
    let timeStr = '—';
    if (img.dataset.capturedAt) {
      const dt = new Date(img.dataset.capturedAt);
      timeStr = `${dt.toLocaleString('ru-RU')} (местное время)`;
    }
    const areaStr =
      (currentCameraFrames[frameIdx] && currentCameraFrames[frameIdx].area_display) ||
      img.dataset.areaDisplay ||
      '—';
    metaBox.textContent = `Кадр ${frameIdx + 1} из ${total} | ${timeStr} | Площадь: ${areaStr}`;
  }

  updatePlaybackUi();
  syncRelabelOnFrameChange();
  preloadFrameWindow(frameIdx, PRELOAD_WINDOW_AHEAD);

  const reqId = ++renderRequestId;
  if (img.dataset.broken === 'true') {
    galleryFrontImg = null;
    galleryBackImg = null;
    box.innerHTML = getPlaceholderHTML('D');
    return;
  }

  const { front, back } = ensureDoubleBufferImgs(box);
  back.alt = `Кадр ${frameIdx + 1}`;
  const srcUrl = img.dataset.targetSrc || img.src;
  const ok = await waitForImageReady(back, srcUrl);
  if (reqId !== renderRequestId || !currentUnit) return;

  if (!ok) {
    galleryFrontImg = null;
    galleryBackImg = null;
    box.innerHTML = getPlaceholderHTML('D');
    return;
  }

  box.querySelectorAll('.snap-loading-placeholder').forEach((el) => el.remove());
  decodedFrameSrcs.add(back.src || srcUrl);
  back.classList.remove('gallery-buffer-hidden');
  front.classList.add('gallery-buffer-hidden');
  galleryFrontImg = back;
  galleryBackImg = front;
}

// Блокировка/разблокировка кнопок управления
function setControlsDisabled(disabled) {
  const btnFirst = document.getElementById('gallery-btn-first');
  const btnPrev = document.getElementById('gallery-btn-prev');
  const btnPlay = document.getElementById('gallery-btn-play');
  const btnNext = document.getElementById('gallery-btn-next');
  const btnLast = document.getElementById('gallery-btn-last');
  const slider = document.getElementById('gallery-slider');
  const durInput = document.getElementById('gallery-duration-input');
  const downloadBtn = document.getElementById('gallery-btn-download');
  const chartBtn = document.getElementById('gallery-btn-chart');
  const relabelBtn = document.getElementById('gallery-btn-relabel');

  const btns = [btnFirst, btnPrev, btnPlay, btnNext, btnLast, slider, durInput, downloadBtn, chartBtn, relabelBtn];
  btns.forEach((b) => {
    if (b) b.disabled = disabled;
  });
}

// Обновление доступности 5 кнопок по правилам первого/последнего кадра
function updatePlaybackUi() {
  const total = loadedImages.length;
  const btnFirst = document.getElementById('gallery-btn-first');
  const btnPrev = document.getElementById('gallery-btn-prev');
  const btnPlay = document.getElementById('gallery-btn-play');
  const btnNext = document.getElementById('gallery-btn-next');
  const btnLast = document.getElementById('gallery-btn-last');
  const slider = document.getElementById('gallery-slider');
  const durInput = document.getElementById('gallery-duration-input');

  if (total <= 1) {
    if (btnFirst) btnFirst.disabled = true;
    if (btnPrev) btnPrev.disabled = true;
    if (btnPlay) btnPlay.disabled = true;
    if (btnNext) btnNext.disabled = true;
    if (btnLast) btnLast.disabled = true;
    if (slider) slider.disabled = true;
    if (durInput) durInput.disabled = true;
    return;
  }

  // Если выбран 1-й кадр: «В начало» и «Предыдущий» disabled
  if (btnFirst) btnFirst.disabled = currentFrameIndex === 0;
  if (btnPrev) btnPrev.disabled = currentFrameIndex === 0;

  // Если выбран последний кадр: «Следующий» и «В конец» disabled
  if (btnNext) btnNext.disabled = currentFrameIndex === total - 1;
  if (btnLast) btnLast.disabled = currentFrameIndex === total - 1;

  // Иконка Play / Pause (обновляем DOM только при смене состояния, чтобы не срывать клик по кнопке)
  if (btnPlay) {
    btnPlay.disabled = false;
    const nextState = isPlaying ? 'playing' : 'paused';
    if (btnPlay.dataset.playState !== nextState) {
      btnPlay.dataset.playState = nextState;
      btnPlay.innerHTML = isPlaying
        ? `<svg class="icon-svg" viewBox="0 0 24 24" width="20" height="20" fill="currentColor"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>`
        : `<svg class="icon-svg" viewBox="0 0 24 24" width="20" height="20" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg>`;
    }
    const label = isPlaying ? 'Пауза' : 'Воспроизвести';
    btnPlay.title = label;
    btnPlay.setAttribute('aria-label', label);
  }
}

function scheduleNextPlaybackTick(sessionId, playStartTime, startFrameIndex, totalDurationMs) {
  if (!isPlaying || sessionId !== playbackSessionId) return;
  const lastIndex = loadedImages.length - 1;
  const remainingFrames = lastIndex - startFrameIndex;
  if (remainingFrames <= 0) {
    pausePlayback();
    return;
  }
  const frameIntervalMs = totalDurationMs / remainingFrames;
  const nextSequential = currentFrameIndex + 1;
  const targetElapsed = (nextSequential - startFrameIndex) * frameIntervalMs;
  const delay = Math.max(0, playStartTime + targetElapsed - performance.now());

  playTimer = setTimeout(async () => {
    playTimer = null;
    if (!isPlaying || sessionId !== playbackSessionId) return;
    if (currentFrameIndex >= lastIndex) {
      pausePlayback();
      return;
    }

    const elapsedNow = performance.now() - playStartTime;
    const nextIdx = currentFrameIndex + 1;
    const nextImg = loadedImages[nextIdx];
    const desiredIndex =
      nextImg && nextImg.dataset.loaded !== 'true'
        ? nextIdx
        : Math.min(
            lastIndex,
            Math.max(nextIdx, startFrameIndex + Math.floor((elapsedNow + 2) / frameIntervalMs))
          );

    const targetImg = loadedImages[desiredIndex];
    const wasLoaded = Boolean(targetImg && targetImg.dataset.loaded === 'true');
    const renderStarted = performance.now();

    currentFrameIndex = desiredIndex;
    await renderCurrentFrame();
    if (!isPlaying || sessionId !== playbackSessionId) return;

    const adjustedStart = wasLoaded
      ? playStartTime
      : playStartTime + (performance.now() - renderStarted);

    if (currentFrameIndex < lastIndex) {
      scheduleNextPlaybackTick(sessionId, adjustedStart, startFrameIndex, totalDurationMs);
    } else {
      // Завершение одного прохода до последнего кадра
      pausePlayback();
    }
  }, delay);
}

function startPlayback() {
  if (loadedImages.length <= 1) return;

  // Если нажали Play на последнем кадре — начинаем с 1-го кадра
  if (currentFrameIndex >= loadedImages.length - 1) {
    currentFrameIndex = 0;
  }

  clearTimeout(playTimer);
  clearInterval(playTimer);
  playTimer = null;
  const sessionId = ++playbackSessionId;
  const startFrameIndex = currentFrameIndex;
  isPlaying = true;
  updatePlaybackUi();
  preloadFrameWindow(currentFrameIndex, PRELOAD_WINDOW_AHEAD);

  const durInput = document.getElementById('gallery-duration-input');
  let durationSec = parseFloat(durInput ? durInput.value : '3') || 3;
  durationSec = Math.max(1, Math.min(loadedImages.length, durationSec));
  const totalIntervals = loadedImages.length - 1;
  const remainingDurationMs =
    totalIntervals > 0
      ? durationSec * 1000 * ((totalIntervals - startFrameIndex) / totalIntervals)
      : 0;

  renderCurrentFrame().then(() => {
    if (!isPlaying || sessionId !== playbackSessionId) return;
    const playStartTime = performance.now();
    scheduleNextPlaybackTick(sessionId, playStartTime, startFrameIndex, remainingDurationMs);
  });
}

function pausePlayback() {
  isPlaying = false;
  playbackSessionId++;
  clearTimeout(playTimer);
  clearInterval(playTimer);
  playTimer = null;
  renderRequestId++;
  cancelActivePreloads();
  updatePlaybackUi();
}

function togglePlayback() {
  if (isPlaying) {
    pausePlayback();
  } else {
    startPlayback();
  }
}

// Навигация
function goToFirstFrame() {
  pausePlayback();
  currentFrameIndex = 0;
  renderCurrentFrame();
}

function goToPrevFrame() {
  pausePlayback();
  if (currentFrameIndex > 0) {
    currentFrameIndex--;
    renderCurrentFrame();
  }
}

function goToNextFrame() {
  pausePlayback();
  if (currentFrameIndex < loadedImages.length - 1) {
    currentFrameIndex++;
    renderCurrentFrame();
  }
}

function goToLastFrame() {
  pausePlayback();
  currentFrameIndex = loadedImages.length - 1;
  renderCurrentFrame();
}

function waitForNextPaint() {
  return new Promise((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(resolve));
  });
}

function ensureTaskOverlayBindings() {
  const overlay = document.getElementById('task-loading-overlay');
  if (overlay && !overlay.dataset.bound) {
    overlay.dataset.bound = '1';
    overlay.addEventListener('click', (e) => {
      if (e.target === overlay && typeof activeTaskOverlayCancel === 'function') {
        activeTaskOverlayCancel();
      }
    });
  }
  if (!taskOverlayEscapeBound) {
    taskOverlayEscapeBound = true;
    window.addEventListener(
      'keydown',
      (e) => {
        if (e.key !== 'Escape') return;
        const ov = document.getElementById('task-loading-overlay');
        if (!ov || ov.classList.contains('hidden')) return;
        e.preventDefault();
        e.stopPropagation();
        if (typeof activeTaskOverlayCancel === 'function') {
          activeTaskOverlayCancel();
        }
      },
      true
    );
  }
}

function showTaskOverlay({ phrase, hint = '', cancelable = false, onCancel = null }) {
  ensureTaskOverlayBindings();
  const overlay = document.getElementById('task-loading-overlay');
  const host = document.getElementById('task-loading-spinner-host');
  const hintEl = document.getElementById('task-loading-hint');
  activeTaskOverlayCancel = cancelable && typeof onCancel === 'function' ? onCancel : null;
  if (host) {
    host.innerHTML = getLoadingSpinnerHTML(phrase);
  }
  if (hintEl) {
    if (hint) {
      hintEl.textContent = hint;
      hintEl.classList.remove('hidden');
    } else {
      hintEl.textContent = '';
      hintEl.classList.add('hidden');
    }
  }
  if (overlay) {
    overlay.classList.toggle('is-cancelable', Boolean(activeTaskOverlayCancel));
    overlay.classList.remove('hidden');
  }
}

function updateTaskOverlayHint(hint) {
  const hintEl = document.getElementById('task-loading-hint');
  if (!hintEl) return;
  if (hint) {
    hintEl.textContent = hint;
    hintEl.classList.remove('hidden');
  } else {
    hintEl.textContent = '';
    hintEl.classList.add('hidden');
  }
}

function hideTaskOverlay() {
  const overlay = document.getElementById('task-loading-overlay');
  activeTaskOverlayCancel = null;
  if (overlay) {
    overlay.classList.remove('is-cancelable');
    overlay.classList.add('hidden');
  }
}

// Экспорт GIF (клиентский) или PNG (при 1 кадре)
async function handleDownload() {
  if (loadedImages.length === 0 || !currentUnit) return;
  if (!updateFpsAndWarnings(loadedImages.length)) return;

  const btn = document.getElementById('gallery-btn-download');
  const now = new Date();
  const datePart = now.toISOString().slice(0, 10);
  const timePart = `${String(now.getHours()).padStart(2, '0')}-${String(now.getMinutes()).padStart(2, '0')}`;
  const safeName = (currentUnit.name || 'unit').replace(/[^a-zA-Z0-9а-яА-Я_-]/g, '_');

  // Если 1 кадр -> скачиваем PNG через централизованный api.downloadFile
  if (loadedImages.length === 1) {
    try {
      const img = loadedImages[0];
      await api.downloadFile(img.src, `growvision_${safeName}_${datePart}_${timePart}.png`);
      showToast('Кадр успешно сохранён как PNG');
    } catch (err) {
      showError('Ошибка скачивания PNG: ' + err.message, 'Скачивание');
    }
    return;
  }

  // N >= 2 кадров -> формируем GIF в браузере на клиенте
  if (isEncodingGif) return;
  isEncodingGif = true;
  const abortCtrl = new AbortController();

  if (btn) {
    btn.disabled = true;
  }
  showTaskOverlay({
    phrase: getRandomGifPhrase(),
    hint: `Подготовка кадров · Нажмите на фон, чтобы прервать сборку`,
    cancelable: true,
    onCancel: () => {
      if (!abortCtrl.signal.aborted) {
        updateTaskOverlayHint('Отмена сборки...');
        abortCtrl.abort();
      }
    },
  });

  try {
    await waitForNextPaint();
    if (abortCtrl.signal.aborted) {
      throw new DOMException('Сборка GIF отменена', 'AbortError');
    }
    if (framesLoadPromise) {
      updateTaskOverlayHint('Загрузка кадров · Нажмите на фон, чтобы прервать');
      await new Promise((resolve, reject) => {
        const onAbort = () => reject(new DOMException('Сборка GIF отменена', 'AbortError'));
        if (abortCtrl.signal.aborted) {
          onAbort();
          return;
        }
        abortCtrl.signal.addEventListener('abort', onAbort, { once: true });
        framesLoadPromise.then(
          () => {
            abortCtrl.signal.removeEventListener('abort', onAbort);
            resolve();
          },
          () => {
            abortCtrl.signal.removeEventListener('abort', onAbort);
            resolve();
          }
        );
      });
    }
    if (!currentUnit || abortCtrl.signal.aborted) {
      throw new DOMException('Сборка GIF отменена', 'AbortError');
    }
    const durInput = document.getElementById('gallery-duration-input');
    let durSec = parseFloat(durInput ? durInput.value : '3') || 3;
    durSec = Math.max(1, Math.min(loadedImages.length, durSec));

    const gifBlob = await encodeGifFromImages(loadedImages, durSec, 720, {
      signal: abortCtrl.signal,
      onProgress: ({ phase, current, total }) => {
        if (abortCtrl.signal.aborted) return;
        const label =
          phase === 'prepare'
            ? `Подготовка: ${current} из ${total}`
            : phase === 'palette'
              ? `Палитра: ${current} из ${total}`
              : `Кадр ${current} из ${total}`;
        updateTaskOverlayHint(`${label} · Нажмите на фон, чтобы прервать`);
      },
    });
    if (abortCtrl.signal.aborted) {
      throw new DOMException('Сборка GIF отменена', 'AbortError');
    }
    const link = document.createElement('a');
    link.href = URL.createObjectURL(gifBlob);
    link.download = `growvision_${safeName}_${datePart}_${timePart}.gif`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 2000);
    showToast('GIF-таймлапс успешно создан и скачан');
  } catch (err) {
    if (err && err.name === 'AbortError') {
      showToast('Сборка GIF отменена');
    } else {
      showError('Ошибка генерации GIF: ' + (err?.message || String(err)), 'Экспорт GIF');
    }
  } finally {
    hideTaskOverlay();
    isEncodingGif = false;
    if (btn) {
      btn.disabled = false;
    }
  }
}

// Мобильные свайпы и дабл-тапы
function setupGestures() {
  const box = document.getElementById('gallery-image-box');
  if (!box) return;

  box.addEventListener(
    'touchstart',
    (e) => {
      if (e.touches.length === 1) {
        touchStartX = e.touches[0].clientX;
        touchStartY = e.touches[0].clientY;
      }
    },
    { passive: true }
  );

  box.addEventListener(
    'touchend',
    (e) => {
      if (e.changedTouches.length !== 1) return;
      const endX = e.changedTouches[0].clientX;
      const endY = e.changedTouches[0].clientY;
      const diffX = endX - touchStartX;
      const diffY = endY - touchStartY;

      const now = Date.now();
      const isDoubleTap = now - lastTapTime < 300 && Math.abs(diffX) < 15 && Math.abs(diffY) < 15;
      lastTapTime = now;

      if (isDoubleTap) {
        // Двойной тап по левой или правой половине
        const rect = box.getBoundingClientRect();
        const tapX = endX - rect.left;
        if (tapX < rect.width / 2) {
          goToFirstFrame();
        } else {
          goToLastFrame();
        }
        return;
      }

      // Горизонтальный свайп с порогом > 40 px
      if (Math.abs(diffX) > 40 && Math.abs(diffX) > Math.abs(diffY) * 1.5) {
        if (diffX < 0) {
          goToNextFrame();
        } else {
          goToPrevFrame();
        }
      }
    },
    { passive: true }
  );
}

// Выбор режима графика по умолчанию: 'cm2', если есть хотя бы 1 калиброванный кадр, иначе 'px'
export function resolveDefaultGrowthChartMode(frames) {
  const list = Array.isArray(frames) ? frames : [];
  const hasAnyCalibrated = list.some(
    (f) => f && f.total_area_cm2 !== null && f.total_area_cm2 !== undefined
  );
  return hasAnyCalibrated ? 'cm2' : 'px';
}

// Подготовка единого ряда данных графика без скачков единиц измерения (см² vs px)
export function prepareGrowthChartSeries(frames, mode = null) {
  const list = Array.isArray(frames) ? frames : [];
  if (list.length === 0) {
    return { unit: 'px', unitLabel: 'px', points: [] };
  }

  const resolvedMode =
    mode === 'cm2' || mode === 'px' ? mode : resolveDefaultGrowthChartMode(list);
  let targetUnit = resolvedMode;
  let sourceFrames = list;

  if (resolvedMode === 'cm2') {
    targetUnit = 'cm2';
    sourceFrames = list.filter(
      (f) => f && f.total_area_cm2 !== null && f.total_area_cm2 !== undefined
    );
  } else {
    targetUnit = 'px';
    sourceFrames = list;
  }

  const points = sourceFrames.map((f) => {
    const origIdx = list.indexOf(f);
    const totalVal =
      targetUnit === 'cm2'
        ? Number(f.total_area_cm2 || 0)
        : Number(f.total_area_px || 0);
    const avgVal =
      targetUnit === 'cm2'
        ? Number(f.avg_area_cm2 || 0)
        : Number(f.avg_area_px || 0);
    return {
      frameIndex: origIdx >= 0 ? origIdx : 0,
      capturedAt: f.captured_at || '',
      plantsCount: Number(f.plants_count || 0),
      total: totalVal,
      avg: avgVal,
    };
  });

  return {
    unit: targetUnit,
    unitLabel: targetUnit === 'cm2' ? 'см²' : 'px',
    points,
  };
}

function escapeCsvCell(value) {
  if (value === null || value === undefined) return '';
  const str = String(value);
  if (/[",\r\n]/.test(str)) {
    return `"${str.replace(/"/g, '""')}"`;
  }
  return str;
}

function fmtCsvNum(value) {
  if (value === null || value === undefined || value === '') return '';
  return String(value);
}

// Генерация CSV-отчёта по замерам графика роста (с UTF-8 BOM для Excel/LibreOffice)
export function buildGrowthChartCsv(frames, _unitName = '') {
  const list = Array.isArray(frames) ? frames : [];
  const headers = [
    'Дата и время',
    'Количество кустов',
    'Общая площадь (см²)',
    'Средняя площадь (см²)',
    'Общая площадь (px)',
    'Средняя площадь (px)',
    'Ширина (мм)',
    'Высота (мм)',
    'Ширина (px)',
    'Высота (px)',
    'Калибровка ArUco',
  ];

  const rows = [headers.map(escapeCsvCell).join(',')];
  for (const f of list) {
    if (!f) continue;
    const isCalibrated = Boolean(f.aruco_calibrated ?? f.has_aruco);
    const row = [
      f.captured_at || '',
      f.plants_count ?? 0,
      fmtCsvNum(f.total_area_cm2),
      fmtCsvNum(f.avg_area_cm2),
      fmtCsvNum(f.total_area_px),
      fmtCsvNum(f.avg_area_px),
      fmtCsvNum(f.width_mm),
      fmtCsvNum(f.height_mm),
      fmtCsvNum(f.width_px),
      fmtCsvNum(f.height_px),
      isCalibrated ? 'Да' : 'Нет',
    ];
    rows.push(row.map(escapeCsvCell).join(','));
  }

  return `\uFEFF${rows.join('\r\n')}\r\n`;
}

function handleExportGrowthCsv() {
  if (!currentCameraFrames || currentCameraFrames.length === 0) {
    showToast('Нет данных для экспорта', 'info');
    return;
  }
  const unitName = (currentUnit && currentUnit.name) || 'installation';
  const csvContent = buildGrowthChartCsv(currentCameraFrames, unitName);
  const safeName =
    String(unitName)
      .trim()
      .replace(/[^\p{L}\p{N}_-]+/gu, '_')
      .replace(/^_+|_+$/g, '') || 'installation';
  const blob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `growvision_${safeName}_growth.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function updateChartPanelUi() {
  const panel = document.getElementById('gallery-chart-panel');
  const btn = document.getElementById('gallery-btn-chart');
  const exportBtn = document.getElementById('gallery-chart-export-csv');
  if (panel) {
    panel.classList.toggle('hidden', !isChartOpen);
  }
  if (btn) {
    btn.classList.toggle('active', isChartOpen);
  }
  if (exportBtn) {
    exportBtn.disabled = !currentCameraFrames || currentCameraFrames.length === 0;
  }
  const modeBtns = document.querySelectorAll('#gallery-chart-mode-control .seg-btn');
  modeBtns.forEach((b) => {
    b.classList.toggle('active', b.dataset.chartMode === chartMode);
  });
}

function formatChartShortTime(isoStr) {
  if (!isoStr) return '—';
  const d = new Date(isoStr);
  if (isNaN(d.getTime())) return '—';
  return d.toLocaleString('ru-RU', {
    day: '2-digit',
    month: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function renderGrowthChart() {
  updateChartPanelUi();
  const svg = document.getElementById('gallery-chart-svg');
  const emptyEl = document.getElementById('gallery-chart-empty');
  const unitBadge = document.getElementById('gallery-chart-unit-badge');
  const tooltip = document.getElementById('gallery-chart-tooltip');
  if (!svg) return;

  if (tooltip) tooltip.classList.add('hidden');

  const { unit, unitLabel, points } = prepareGrowthChartSeries(
    currentCameraFrames,
    chartMode
  );
  if (unitBadge) {
    unitBadge.textContent = `Единицы: ${unitLabel}`;
  }

  if (!points || points.length === 0) {
    svg.innerHTML = '';
    svg.classList.add('hidden');
    if (emptyEl) {
      emptyEl.textContent =
        chartMode === 'cm2'
          ? 'Нет кадров с ArUco-калибровкой'
          : 'Нет данных для построения графика';
      emptyEl.classList.remove('hidden');
    }
    return;
  }

  svg.classList.remove('hidden');
  if (emptyEl) emptyEl.classList.add('hidden');

  const W = 760;
  const H = 230;
  const maxRaw = Math.max(
    1,
    ...points.map((p) => Math.max(p.total, p.avg))
  );
  const yMax = maxRaw * 1.12;
  const labelIndices =
    points.length === 1
      ? [0]
      : points.length === 2
        ? [0, 1]
        : [0, Math.floor((points.length - 1) / 2), points.length - 1];

  renderSvgLineChart(svg, {
    width: W,
    height: H,
    padL: 62,
    padR: 20,
    padT: 16,
    padB: 34,
    yAxis: {
      steps: 4,
      minValue: 0,
      maxValue: yMax,
      paddingRatio: 0,
      labelOffset: 8,
      labelDy: 4,
      fontSize: 11,
      fontFamily: 'monospace',
      gridStroke: 'rgba(148,163,184,0.22)',
      formatLabel: (val) => (unit === 'cm2' ? val.toFixed(1) : String(Math.round(val))),
    },
    xAxis: {
      indices: labelIndices,
      totalCount: points.length,
      bottomOffset: 8,
      fontSize: 11,
      formatLabel: (idx) => formatChartShortTime(points[idx].capturedAt),
    },
    series: [
      {
        color: '#10b981',
        strokeWidth: 2.5,
        pointRadius: 4.5,
        pointClass: 'chart-point chart-point-total',
        pointStroke: '#0f172a',
        pointStrokeWidth: 1.5,
        pointDatasetIdx: true,
        points: points.map((p) => ({ ...p, y: p.total })),
      },
      {
        color: '#38bdf8',
        strokeWidth: 2.2,
        dasharray: '5 3',
        pointRadius: 4,
        pointClass: 'chart-point chart-point-avg',
        pointStroke: '#0f172a',
        pointStrokeWidth: 1.5,
        pointDatasetIdx: true,
        points: points.map((p) => ({ ...p, y: p.avg })),
      },
    ],
    onPointElement: (circle, { point, cx, cy }) => {
      circle.addEventListener('mouseenter', () => {
        if (!tooltip) return;
        const fmtTotal = unit === 'cm2' ? point.total.toFixed(2) : String(Math.round(point.total));
        const fmtAvg = unit === 'cm2' ? point.avg.toFixed(2) : String(Math.round(point.avg));
        tooltip.innerHTML = `
          <div class="tooltip-time">${formatChartShortTime(point.capturedAt)}</div>
          <div>Кустов: <strong>${point.plantsCount}</strong></div>
          <div class="tooltip-total">Общая: <strong>${fmtTotal} ${unitLabel}</strong></div>
          <div class="tooltip-avg">Средняя: <strong>${fmtAvg} ${unitLabel}</strong></div>
        `;
        tooltip.style.left = `${Math.min(82, Math.max(8, (cx / W) * 100))}%`;
        tooltip.style.top = `${Math.max(6, (cy / H) * 100 - 16)}%`;
        tooltip.classList.remove('hidden');
      });
      circle.addEventListener('mouseleave', () => {
        if (tooltip) tooltip.classList.add('hidden');
      });
      circle.addEventListener('click', () => {
        if (point.frameIndex >= 0 && point.frameIndex < loadedImages.length) {
          pausePlayback();
          currentFrameIndex = point.frameIndex;
          renderCurrentFrame();
        }
      });
    },
  });
}

function syncLayerButtonsUi() {
  const layerRaw = document.getElementById('gallery-layer-raw');
  const layerAnn = document.getElementById('gallery-layer-ann');
  if (layerRaw) layerRaw.classList.toggle('active', currentLayer === 'raw');
  if (layerAnn) layerAnn.classList.toggle('active', currentLayer === 'ann');
}

function updateLayerVisibility() {
  const layerContainer = document.getElementById('gallery-layer-container');
  const canSeeAnn = currentRole === 'biologist' || currentRole === 'developer';
  if (layerContainer) {
    layerContainer.classList.toggle('hidden', !canSeeAnn);
  }
  if (!canSeeAnn) {
    currentLayer = 'raw';
  }
  syncLayerButtonsUi();
}

function getCurrentFrame() {
  if (!Array.isArray(currentCameraFrames) || currentCameraFrames.length === 0) {
    return null;
  }
  return currentCameraFrames[currentFrameIndex] || null;
}

function getRelabelFrameKey(frame) {
  if (!frame) return null;
  return `${frame.capture_id ?? frame.id ?? currentFrameIndex}:${frame.captured_at ?? ''}`;
}

function setRelabelError(message) {
  const errEl = document.getElementById('gallery-relabel-error');
  if (!errEl) return;
  if (message) {
    errEl.textContent = message;
    errEl.classList.remove('hidden');
  } else {
    errEl.textContent = '';
    errEl.classList.add('hidden');
  }
}

function doesFrameHaveArucoMarker(frame) {
  if (!frame) return false;
  if (typeof frame.has_aruco_marker === 'boolean') return frame.has_aruco_marker;
  if (frame.aruco_area_px !== null && frame.aruco_area_px !== undefined) {
    const val = Number(frame.aruco_area_px);
    if (Number.isFinite(val)) return val > 0;
  }
  return Boolean(frame.has_aruco ?? frame.aruco_calibrated);
}

function updateRelabelSummaryText() {
  const summaryEl = document.getElementById('relabel-apply-summary');
  if (!summaryEl) return;
  const countChecked = Boolean(document.getElementById('relabel-count-toggle')?.checked);
  const areaChecked = Boolean(document.getElementById('relabel-area-toggle')?.checked);
  const arucoChecked = Boolean(document.getElementById('relabel-aruco-toggle')?.checked);
  const parts = [];
  if (countChecked) {
    parts.push(relabelCountScope === 'all' ? 'кусты (все кадры)' : 'кусты (текущий)');
  }
  if (areaChecked) {
    const dirLabel =
      relabelAreaDir === 'smaller'
        ? 'площадь −'
        : relabelAreaDir === 'larger'
          ? 'площадь +'
          : 'переразметка по весам';
    parts.push(relabelAreaScope === 'all' ? `${dirLabel} (все кадры)` : `${dirLabel} (текущий)`);
  }
  if (arucoChecked) {
    if (relabelArucoAction === 'apply') {
      parts.push(
        relabelArucoScope === 'all'
          ? 'ArUco (применить ко всем)'
          : 'ArUco (к кадрам без маркера)'
      );
    } else {
      parts.push('ArUco (найти на текущем)');
    }
  }
  summaryEl.textContent = parts.length > 0 ? `Изменится: ${parts.join(', ')}` : 'Выберите параметры выше';
  summaryEl.classList.toggle('is-active', parts.length > 0);
}

function syncRelabelFormFromCurrentFrame() {
  const frame = getCurrentFrame();
  const countToggle = document.getElementById('relabel-count-toggle');
  const countInput = document.getElementById('relabel-count-input');
  const currentAreaEl = document.getElementById('relabel-current-area');
  const statusBadge = document.getElementById('relabel-aruco-status-badge');

  if (countInput && (!countToggle || !countToggle.checked)) {
    const countVal = frame && frame.plants_count !== null && frame.plants_count !== undefined
      ? Number(frame.plants_count)
      : 0;
    countInput.value = String(Number.isFinite(countVal) && countVal >= 0 ? countVal : 0);
  }

  if (currentAreaEl) {
    currentAreaEl.textContent = (frame && frame.area_display) || '—';
  }

  const hasMarker = doesFrameHaveArucoMarker(frame);
  if (statusBadge) {
    statusBadge.textContent = hasMarker ? 'Найден' : 'Не найден';
    statusBadge.classList.toggle('is-found', hasMarker);
    statusBadge.classList.toggle('is-missing', !hasMarker);
    statusBadge.title = hasMarker && frame?.aruco_area_px
      ? `Площадь маркера: ${Math.round(Number(frame.aruco_area_px))} px²`
      : 'На текущем кадре ArUco-маркер не обнаружен';
  }
  if (!hasMarker && relabelArucoAction === 'apply') {
    relabelArucoAction = 'redetect';
  }

  const arucoSizeInput = document.getElementById('relabel-aruco-size-input');
  const arucoToggle = document.getElementById('relabel-aruco-toggle');
  if (arucoSizeInput && (!arucoToggle || !arucoToggle.checked)) {
    const rawMm =
      frame && frame.aruco_size_mm !== null && frame.aruco_size_mm !== undefined
        ? frame.aruco_size_mm
        : currentUnit?.aruco_size_mm;
    const mm = rawMm !== null && rawMm !== undefined && rawMm !== '' ? Number(rawMm) : NaN;
    arucoSizeInput.value = Number.isFinite(mm) && mm > 0 ? String(Number(mm.toFixed(2))) : '';
  }
}

function ensureRelabelArucoBindings() {
  document.querySelectorAll('#relabel-count-scope-control .seg-btn').forEach((btn) => {
    if (btn.dataset.scopeBound) return;
    btn.dataset.scopeBound = '1';
    btn.addEventListener('click', () => {
      const sc = btn.dataset.scope;
      if (sc === 'current' || sc === 'all') {
        relabelCountScope = sc;
        syncRelabelRowControlsState();
      }
    });
  });

  document.querySelectorAll('#relabel-area-scope-control .seg-btn').forEach((btn) => {
    if (btn.dataset.scopeBound) return;
    btn.dataset.scopeBound = '1';
    btn.addEventListener('click', () => {
      const sc = btn.dataset.scope;
      if (sc === 'current' || sc === 'all') {
        relabelAreaScope = sc;
        syncRelabelRowControlsState();
      }
    });
  });

  const arucoToggle = document.getElementById('relabel-aruco-toggle');
  if (arucoToggle && !arucoToggle.dataset.arucoBound) {
    arucoToggle.dataset.arucoBound = '1';
    arucoToggle.addEventListener('change', () => {
      if (arucoToggle.checked && !relabelArucoAction) {
        relabelArucoAction = 'redetect';
      }
      setRelabelError('');
      syncRelabelRowControlsState();
    });
  }

  document.querySelectorAll('#relabel-aruco-action-control .seg-btn').forEach((btn) => {
    if (btn.dataset.arucoBound) return;
    btn.dataset.arucoBound = '1';
    btn.addEventListener('click', () => {
      if (btn.disabled) return;
      const act = btn.dataset.arucoAction;
      if (act === 'redetect' || act === 'apply') {
        if (act === 'apply' && !doesFrameHaveArucoMarker(getCurrentFrame())) return;
        relabelArucoAction = act;
        setRelabelError('');
        syncRelabelRowControlsState();
      }
    });
  });

  document.querySelectorAll('#relabel-aruco-apply-scope-control .seg-btn').forEach((btn) => {
    if (btn.dataset.arucoBound) return;
    btn.dataset.arucoBound = '1';
    btn.addEventListener('click', () => {
      const sc = btn.dataset.arucoScope;
      if (sc === 'missing' || sc === 'all') {
        relabelArucoScope = sc;
        syncRelabelRowControlsState();
      }
    });
  });

  const arucoSizeInput = document.getElementById('relabel-aruco-size-input');
  if (arucoSizeInput && !arucoSizeInput.dataset.arucoBound) {
    arucoSizeInput.dataset.arucoBound = '1';
    arucoSizeInput.addEventListener('input', () => setRelabelError(''));
  }
}

function syncRelabelRowControlsState() {
  const frame = getCurrentFrame();
  const hasMarker = doesFrameHaveArucoMarker(frame);
  if (!hasMarker && relabelArucoAction === 'apply') {
    relabelArucoAction = 'redetect';
  }

  const countToggle = document.getElementById('relabel-count-toggle');
  const countInput = document.getElementById('relabel-count-input');
  const countScopeBtns = document.querySelectorAll('#relabel-count-scope-control .seg-btn');
  const areaToggle = document.getElementById('relabel-area-toggle');
  const areaDirBtns = document.querySelectorAll('#relabel-area-dir-control .seg-btn');
  const areaScopeBtns = document.querySelectorAll('#relabel-area-scope-control .seg-btn');
  const arucoToggle = document.getElementById('relabel-aruco-toggle');
  const arucoSizeInput = document.getElementById('relabel-aruco-size-input');
  const arucoActionBtns = document.querySelectorAll('#relabel-aruco-action-control .seg-btn');
  const arucoApplyScopeWrap = document.getElementById('relabel-aruco-apply-scope-control');
  const arucoApplyScopeBtns = document.querySelectorAll('#relabel-aruco-apply-scope-control .seg-btn');
  const applyBtn = document.getElementById('gallery-relabel-apply-btn');

  const countChecked = Boolean(countToggle && countToggle.checked);
  const areaChecked = Boolean(areaToggle && areaToggle.checked);
  const arucoChecked = Boolean(arucoToggle && arucoToggle.checked);
  const countEnabled = countChecked && !isRelabelSubmitting;
  const areaEnabled = areaChecked && !isRelabelSubmitting;
  const arucoEnabled = arucoChecked && !isRelabelSubmitting;

  if (countToggle) countToggle.disabled = isRelabelSubmitting;
  if (areaToggle) areaToggle.disabled = isRelabelSubmitting;
  if (arucoToggle) arucoToggle.disabled = isRelabelSubmitting;

  if (countInput) countInput.disabled = !countEnabled;
  countScopeBtns.forEach((btn) => {
    btn.disabled = !countEnabled;
    btn.classList.toggle('active', btn.dataset.scope === relabelCountScope);
  });

  areaDirBtns.forEach((btn) => {
    btn.disabled = !areaEnabled;
    btn.classList.toggle('active', btn.dataset.dir === relabelAreaDir);
  });
  areaScopeBtns.forEach((btn) => {
    btn.disabled = !areaEnabled;
    btn.classList.toggle('active', btn.dataset.scope === relabelAreaScope);
  });

  if (arucoSizeInput) {
    arucoSizeInput.disabled = !arucoEnabled;
  }
  arucoActionBtns.forEach((btn) => {
    const act = btn.dataset.arucoAction;
    const isApplyDisabled = act === 'apply' && !hasMarker;
    btn.disabled = !arucoEnabled || isApplyDisabled;
    btn.classList.toggle('active', act === relabelArucoAction);
    if (act === 'apply') {
      btn.title = hasMarker
        ? 'Применить найденный маркер текущего кадра к другим снимкам'
        : 'На текущем кадре маркер не найден — сначала нажмите «Найти»';
    } else {
      btn.title = 'Заново найти ArUco-маркер на текущем кадре';
    }
  });

  const showApplyScope = relabelArucoAction === 'apply' && hasMarker;
  if (arucoApplyScopeWrap) {
    arucoApplyScopeWrap.classList.toggle('hidden', !showApplyScope);
  }
  arucoApplyScopeBtns.forEach((btn) => {
    btn.disabled = !arucoEnabled || !showApplyScope;
    btn.classList.toggle('active', btn.dataset.arucoScope === relabelArucoScope);
  });

  if (applyBtn) {
    applyBtn.disabled = isRelabelSubmitting || (!countChecked && !areaChecked && !arucoChecked);
    applyBtn.textContent = isRelabelSubmitting ? 'Применяется...' : 'Применить';
  }
  updateRelabelSummaryText();
}

function resetRelabelFormState() {
  const countToggle = document.getElementById('relabel-count-toggle');
  const areaToggle = document.getElementById('relabel-area-toggle');
  const arucoToggle = document.getElementById('relabel-aruco-toggle');

  if (countToggle) countToggle.checked = false;
  if (areaToggle) areaToggle.checked = false;
  if (arucoToggle) arucoToggle.checked = false;
  relabelAreaDir = 'none';
  relabelCountScope = 'current';
  relabelAreaScope = 'current';
  relabelArucoAction = 'redetect';
  relabelArucoScope = 'missing';
  setRelabelError('');
  syncRelabelFormFromCurrentFrame();
  syncRelabelRowControlsState();
}

function syncRelabelOnFrameChange() {
  const frame = getCurrentFrame();
  const nextKey = getRelabelFrameKey(frame);
  if (nextKey !== lastRenderedRelabelFrameKey) {
    lastRenderedRelabelFrameKey = nextKey;
    resetRelabelFormState();
  } else {
    syncRelabelFormFromCurrentFrame();
    syncRelabelRowControlsState();
  }
}

function updateRelabelUi() {
  const btn = document.getElementById('gallery-btn-relabel');
  const panel = document.getElementById('gallery-relabel-panel');
  const canRelabel =
    (currentRole === 'biologist' || currentRole === 'developer') &&
    currentLayer === 'ann' &&
    currentCameraFrames.length > 0 &&
    loadedImages.length > 0;

  if (!canRelabel) {
    isRelabelOpen = false;
  }

  if (btn) {
    btn.classList.toggle('hidden', !canRelabel);
    btn.classList.toggle('active', canRelabel && isRelabelOpen);
  }
  if (panel) {
    panel.classList.toggle('hidden', !(canRelabel && isRelabelOpen));
  }

  ensureRelabelArucoBindings();
  syncRelabelFormFromCurrentFrame();
  syncRelabelRowControlsState();
}

function applyRelabeledFields(targetFrame, res) {
  if (!targetFrame || !res) return;
  const fields = [
    'plants_count',
    'area_display',
    'total_area_px',
    'avg_area_px',
    'total_area_cm2',
    'avg_area_cm2',
    'aruco_area_px',
    'aruco_size_mm',
    'annotated_url',
  ];
  fields.forEach((field) => {
    if (res[field] !== undefined) {
      targetFrame[field] = res[field];
    }
  });
  if (res.aruco_area_px !== undefined) {
    const markerOk =
      res.aruco_area_px !== null && Number.isFinite(Number(res.aruco_area_px)) && Number(res.aruco_area_px) > 0;
    targetFrame.has_aruco_marker = markerOk;
    const sizeVal =
      targetFrame.aruco_size_mm !== null && targetFrame.aruco_size_mm !== undefined
        ? Number(targetFrame.aruco_size_mm)
        : Number(currentUnit?.aruco_size_mm);
    const calibrated = markerOk && Number.isFinite(sizeVal) && sizeVal > 0;
    targetFrame.has_aruco = calibrated;
    targetFrame.aruco_calibrated = calibrated;
  }
}

async function handleRelabelApply() {
  if (isRelabelSubmitting) return;
  if (currentRole !== 'biologist' && currentRole !== 'developer') return;
  if (currentLayer !== 'ann') return;

  const frameIdx = currentFrameIndex;
  const frame = currentCameraFrames[frameIdx];
  const img = loadedImages[frameIdx];
  if (!frame) return;

  const captureId = frame.capture_id ?? frame.id;
  if (!captureId) {
    setRelabelError('Не найден идентификатор кадра для переразметки');
    return;
  }

  const countToggle = document.getElementById('relabel-count-toggle');
  const countInput = document.getElementById('relabel-count-input');
  const areaToggle = document.getElementById('relabel-area-toggle');
  const arucoToggle = document.getElementById('relabel-aruco-toggle');
  const arucoSizeInput = document.getElementById('relabel-aruco-size-input');

  const useCount = Boolean(countToggle && countToggle.checked);
  const useArea = Boolean(areaToggle && areaToggle.checked);
  const useAruco = Boolean(arucoToggle && arucoToggle.checked);
  if (!useCount && !useArea && !useAruco) {
    setRelabelError('Включите хотя бы один параметр корректировки');
    return;
  }

  const payload = {};
  if (useAruco) {
    if (relabelArucoAction === 'apply') {
      if (!doesFrameHaveArucoMarker(frame)) {
        setRelabelError('На текущем кадре маркер не найден — сначала нажмите «Найти»');
        return;
      }
      payload.aruco_action = 'apply';
      payload.aruco_scope = relabelArucoScope === 'all' ? 'all' : 'missing';
      payload.apply_aruco_to_all = payload.aruco_scope === 'all';
    } else {
      payload.aruco_action = 'redetect';
      payload.aruco_scope = 'current';
    }

    if (arucoSizeInput) {
      const rawSize = arucoSizeInput.value.trim();
      if (rawSize !== '') {
        const parsedSize = Number(rawSize);
        if (!Number.isFinite(parsedSize) || parsedSize <= 0) {
          setRelabelError('Сторона маркера ArUco должна быть больше 0 мм');
          return;
        }
        const curRawMm =
          frame.aruco_size_mm !== null && frame.aruco_size_mm !== undefined
            ? frame.aruco_size_mm
            : currentUnit?.aruco_size_mm;
        const curMm =
          curRawMm !== null && curRawMm !== undefined && curRawMm !== '' ? Number(curRawMm) : NaN;
        if (!Number.isFinite(curMm) || Math.abs(curMm - parsedSize) > 1e-6) {
          payload.aruco_size_mm = parsedSize;
        }
      } else if (payload.aruco_action === 'apply') {
        const fallbackMm =
          frame.aruco_size_mm !== null && frame.aruco_size_mm !== undefined
            ? frame.aruco_size_mm
            : currentUnit?.aruco_size_mm;
        if (!Number.isFinite(Number(fallbackMm)) || Number(fallbackMm) <= 0) {
          setRelabelError('Укажите сторону маркера ArUco в мм');
          return;
        }
      }
    }
  }

  if (useCount) {
    const rawCount = countInput ? countInput.value.trim() : '';
    const parsedCount = Number(rawCount);
    if (rawCount === '' || !Number.isInteger(parsedCount) || parsedCount < 0) {
      setRelabelError('Количество кустов должно быть целым числом от 0');
      return;
    }
    payload.plant_count = parsedCount;
    if (relabelCountScope === 'all') {
      payload.apply_count_to_all = true;
    }
  }

  if (useArea) {
    payload.area_direction =
      relabelAreaDir === 'smaller' || relabelAreaDir === 'larger'
        ? relabelAreaDir
        : 'none';
    if (relabelAreaScope === 'all') {
      payload.apply_area_to_all = true;
    }
  }

  const isBatchCv = Boolean(payload.apply_count_to_all || payload.apply_area_to_all);
  const isBatchAruco = payload.aruco_action === 'apply';
  if (isBatchCv || isBatchAruco) {
    const totalFrames = allRawFrames.length || currentCameraFrames.length;
    const otherFrames = Math.max(0, totalFrames - 1);
    const missingCount = allRawFrames.filter((f) => !doesFrameHaveArucoMarker(f)).length;
    const msgParts = [];
    if (isBatchCv) {
      const weightsPhrase =
        payload.area_direction === 'none' && payload.plant_count === undefined
          ? 'с текущими весами'
          : 'с новыми весами';
      msgParts.push(
        `Пересчитать разметку на всех кадрах установки (≈ ${totalFrames} шт.) ${weightsPhrase}? Это может занять некоторое время.`
      );
    }
    if (isBatchAruco) {
      if (payload.aruco_scope === 'all') {
        msgParts.push(`Применить масштаб текущего кадра ко всем другим кадрам (${otherFrames} шт.)?`);
      } else {
        msgParts.push(`Применить масштаб текущего кадра к снимкам без маркера (${missingCount} шт.)?`);
      }
    }
    const ok = await showConfirm(
      msgParts.join(' '),
      'Подтверждение переразметки',
      'Выполнить',
      'Отмена'
    );
    if (!ok) return;
  }

  setRelabelError('');
  isRelabelSubmitting = true;
  syncRelabelRowControlsState();
  showTaskOverlay({
    phrase: getRandomRelabelPhrase(),
    hint: isBatchCv
      ? 'Пересчитываются все кадры установки — это может занять пару минут'
      : isBatchAruco
        ? 'Применяем масштаб к выбранным кадрам...'
        : 'Обновляем разметку текущего кадра...',
    cancelable: false,
  });

  try {
    const res = await api.relabelCapture(captureId, payload);

    applyRelabeledFields(frame, res);
    if (res && res.aruco_size_mm !== undefined) {
      if (currentUnit) {
        currentUnit.aruco_size_mm = res.aruco_size_mm;
      }
      if (payload.aruco_size_mm !== undefined) {
        allRawFrames.forEach((rawFrame) => {
          rawFrame.aruco_size_mm = res.aruco_size_mm;
        });
        currentCameraFrames.forEach((cf) => {
          cf.aruco_size_mm = res.aruco_size_mm;
        });
      }
    }
    if (res && Array.isArray(res.updated_items) && res.updated_items.length > 0) {
      galleryCacheBuster = Date.now();
      const byId = new Map();
      res.updated_items.forEach((it) => {
        const id = it.capture_id ?? it.id;
        if (id !== undefined && id !== null) byId.set(id, it);
      });
      allRawFrames.forEach((rawFrame) => {
        const id = rawFrame.capture_id ?? rawFrame.id;
        if (byId.has(id)) applyRelabeledFields(rawFrame, byId.get(id));
      });
      currentCameraFrames.forEach((cf) => {
        const id = cf.capture_id ?? cf.id;
        if (byId.has(id)) applyRelabeledFields(cf, byId.get(id));
      });
      if (isChartOpen) {
        renderGrowthChart();
      }
    }
    allRawFrames.forEach((rawFrame) => {
      if ((rawFrame.capture_id ?? rawFrame.id) === captureId) {
        applyRelabeledFields(rawFrame, res);
      }
    });

    galleryCacheBuster = Date.now();
    const updatedAnnUrl =
      res?.annotated_url || frame.annotated_url || frame.annotated_image_url || '';
    const sep = updatedAnnUrl.includes('?') ? '&' : '?';
    const bustedAnnUrl = updatedAnnUrl ? `${updatedAnnUrl}${sep}t=${galleryCacheBuster}` : '';

    if (Array.isArray(res?.updated_items) && res.updated_items.length > 0) {
      const updatedMap = new Map();
      res.updated_items.forEach((item) => {
        if (item && item.capture_id !== undefined) {
          updatedMap.set(item.capture_id, item);
        }
      });
      allRawFrames.forEach((rawFrame) => {
        const hit = updatedMap.get(rawFrame.capture_id ?? rawFrame.id);
        if (hit) applyRelabeledFields(rawFrame, hit);
      });
      currentCameraFrames.forEach((cf, idx) => {
        const hit = updatedMap.get(cf.capture_id ?? cf.id);
        if (!hit) return;
        applyRelabeledFields(cf, hit);
        const targetImg = loadedImages[idx];
        if (targetImg) {
          if (targetImg.src) decodedFrameSrcs.delete(targetImg.src);
          delete targetImg.dataset.broken;
          targetImg.dataset.areaDisplay = cf.area_display || '—';
          const u = hit.annotated_url || cf.annotated_url || '';
          if (u) {
            const s = u.includes('?') ? '&' : '?';
            targetImg.src = `${u}${s}t=${galleryCacheBuster}`;
          }
        }
      });
    } else if (img) {
      if (img.src) {
        decodedFrameSrcs.delete(img.src);
      }
      delete img.dataset.broken;
      img.dataset.areaDisplay = frame.area_display || '—';
      if (bustedAnnUrl) {
        img.src = bustedAnnUrl;
      }
    }

    await renderCurrentFrame();
    if (isChartOpen) {
      renderGrowthChart();
    }
    resetRelabelFormState();
    updateRelabelUi();

    if (typeof onGalleryChangedCallback === 'function') {
      Promise.resolve(onGalleryChangedCallback()).catch(() => {});
    }

    const countText = res?.plants_count ?? frame.plants_count ?? 0;
    const areaText = res?.area_display || frame.area_display || '—';
    const weightsUpdated = res?.weights_updated !== false;
    const batchCount = Number(res?.batch_updated_count || 1);
    const skippedCount = Number(res?.batch_skipped_count || 0);
    if (!weightsUpdated && useAruco) {
      const actionLabel =
        payload.aruco_action === 'apply'
          ? 'Масштаб ArUco применён'
          : 'Поиск ArUco завершён';
      const batchHint =
        batchCount > 1
          ? ` (обновлено кадров: ${batchCount})`
          : payload.aruco_action === 'apply'
            ? ' (подходящих кадров не нашлось)'
            : '';
      const skipHint = skippedCount > 0 ? `, пропущено: ${skippedCount}` : '';
      const foundHint =
        payload.aruco_action === 'redetect'
          ? doesFrameHaveArucoMarker(frame)
            ? ' — маркер найден'
            : ' — маркер не найден'
          : '';
      const toastType = skippedCount > 0 && batchCount <= 1 ? 'error' : 'info';
      showToast(`${actionLabel}${foundHint}${batchHint}${skipHint}: ${areaText}`, toastType);
    } else if (batchCount > 1 || skippedCount > 0) {
      const skipHint = skippedCount > 0 ? `, пропущено: ${skippedCount}` : '';
      showToast(`Обновлено кадров: ${batchCount}${skipHint}`);
    } else {
      const corrCount = res?.cv_weights_status?.correction_count;
      const weightsHint =
        typeof corrCount === 'number'
          ? ` · веса CV скорректированы (поправок: ${corrCount})`
          : ' · веса CV скорректированы';
      showToast(`Переразметка применена: кустов ${countText}, площадь ${areaText}${weightsHint}`);
    }
  } catch (err) {
    const msg = err?.message || 'Не удалось переразметить кадр';
    setRelabelError(msg);
    showError(msg, 'Переразметка кадра');
  } finally {
    hideTaskOverlay();
    isRelabelSubmitting = false;
    syncRelabelRowControlsState();
  }
}

// Инициализация событий галереи
export function initGallery() {
  const modalCtrl = getGalleryModalCtrl();
  const modal = modalCtrl.getElement();
  if (!modal) return;
  modalCtrl.bind();

  // 5 кнопок навигации
  const btnFirst = document.getElementById('gallery-btn-first');
  const btnPrev = document.getElementById('gallery-btn-prev');
  const btnPlay = document.getElementById('gallery-btn-play');
  const btnNext = document.getElementById('gallery-btn-next');
  const btnLast = document.getElementById('gallery-btn-last');

  if (btnFirst) btnFirst.addEventListener('click', goToFirstFrame);
  if (btnPrev) btnPrev.addEventListener('click', goToPrevFrame);
  if (btnPlay) btnPlay.addEventListener('click', togglePlayback);
  if (btnNext) btnNext.addEventListener('click', goToNextFrame);
  if (btnLast) btnLast.addEventListener('click', goToLastFrame);

  // Ползунок
  const slider = document.getElementById('gallery-slider');
  if (slider) {
    slider.addEventListener('input', () => {
      pausePlayback();
      currentFrameIndex = parseInt(slider.value, 10);
      renderCurrentFrame();
    });
  }

  // Кнопка переключения камер (циклическая)
  const camBtn = document.getElementById('gallery-btn-camera-switch');
  if (camBtn) {
    camBtn.addEventListener('click', () => {
      if (availableCameras.length > 1) {
        selectedCameraIndex = (selectedCameraIndex + 1) % availableCameras.length;
        updateCameraSwitcherUi();
        loadCameraFrames();
      }
    });
  }

  // Переключатель слоя (для биолога и разработчика)
  const layerRaw = document.getElementById('gallery-layer-raw');
  const layerAnn = document.getElementById('gallery-layer-ann');
  if (layerRaw && layerAnn) {
    layerRaw.addEventListener('click', () => {
      if (currentLayer !== 'raw') {
        currentLayer = 'raw';
        isRelabelOpen = false;
        syncLayerButtonsUi();
        updateRelabelUi();
        loadCameraFrames({ preserveSelection: true });
      }
    });
    layerAnn.addEventListener('click', () => {
      if (currentRole !== 'biologist' && currentRole !== 'developer') return;
      if (currentLayer !== 'ann') {
        currentLayer = 'ann';
        syncLayerButtonsUi();
        updateRelabelUi();
        loadCameraFrames({ preserveSelection: true });
      }
    });
  }

  // Кнопка и панель «Переразметить»
  const relabelBtn = document.getElementById('gallery-btn-relabel');
  if (relabelBtn) {
    relabelBtn.addEventListener('click', () => {
      if (currentRole !== 'biologist' && currentRole !== 'developer') return;
      if (currentLayer !== 'ann' || currentCameraFrames.length === 0) return;
      pausePlayback();
      isRelabelOpen = !isRelabelOpen;
      if (isRelabelOpen) {
        syncRelabelFormFromCurrentFrame();
      }
      updateRelabelUi();
    });
  }

  const countToggle = document.getElementById('relabel-count-toggle');
  const countInput = document.getElementById('relabel-count-input');
  const areaToggle = document.getElementById('relabel-area-toggle');
  const areaDirControl = document.getElementById('relabel-area-dir-control');
  const relabelApplyBtn = document.getElementById('gallery-relabel-apply-btn');

  ensureTaskOverlayBindings();

  if (countToggle) {
    countToggle.addEventListener('change', () => {
      setRelabelError('');
      syncRelabelRowControlsState();
    });
  }

  if (countInput) {
    countInput.addEventListener('input', () => setRelabelError(''));
  }

  if (areaToggle) {
    areaToggle.addEventListener('change', () => {
      setRelabelError('');
      syncRelabelRowControlsState();
    });
  }

  if (areaDirControl) {
    areaDirControl.querySelectorAll('.seg-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (!areaToggle || !areaToggle.checked || isRelabelSubmitting) return;
        const dir = btn.dataset.dir;
        if (dir !== 'smaller' && dir !== 'larger' && dir !== 'none') return;
        relabelAreaDir = dir === 'none' || relabelAreaDir === dir ? 'none' : dir;
        setRelabelError('');
        syncRelabelRowControlsState();
      });
    });
  }

  if (relabelApplyBtn) {
    relabelApplyBtn.addEventListener('click', handleRelabelApply);
  }

  // Кнопка скачать
  const downloadBtn = document.getElementById('gallery-btn-download');
  if (downloadBtn) downloadBtn.addEventListener('click', handleDownload);

  // Кнопка «График роста» и переключатель режимов графика
  const chartBtn = document.getElementById('gallery-btn-chart');
  if (chartBtn) {
    chartBtn.addEventListener('click', () => {
      isChartOpen = !isChartOpen;
      if (isChartOpen) {
        chartMode = resolveDefaultGrowthChartMode(currentCameraFrames);
        renderGrowthChart();
      } else {
        updateChartPanelUi();
      }
    });
  }
  const chartModeControl = document.getElementById('gallery-chart-mode-control');
  if (chartModeControl) {
    chartModeControl.querySelectorAll('.seg-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextMode = btn.dataset.chartMode;
        if (nextMode && nextMode !== chartMode) {
          chartMode = nextMode;
          renderGrowthChart();
        }
      });
    });
  }

  const exportCsvBtn = document.getElementById('gallery-chart-export-csv');
  if (exportCsvBtn) {
    exportCsvBtn.addEventListener('click', handleExportGrowthCsv);
  }

  // Валидация поля длительности и динамический расчет FPS
  const durInput = document.getElementById('gallery-duration-input');
  if (durInput) {
    durInput.addEventListener('input', () => {
      updateFpsAndWarnings(loadedImages.length);
    });
  }

  // Жесты
  setupGestures();

  // Горячие клавиши плеера (Escape обрабатывается в Modal)
  window.addEventListener('keydown', (e) => {
    if (modal.classList.contains('hidden')) return;

    // Не перехватываем клавиши, если фокус в input
    if (e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA')) {
      return;
    }

    if (e.key === ' ' || e.code === 'Space') {
      e.preventDefault();
      togglePlayback();
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      goToPrevFrame();
    } else if (e.key === 'ArrowRight') {
      e.preventDefault();
      goToNextFrame();
    } else if (e.key === 'Home') {
      e.preventDefault();
      goToFirstFrame();
    } else if (e.key === 'End') {
      e.preventDefault();
      goToLastFrame();
    }
  });
}
