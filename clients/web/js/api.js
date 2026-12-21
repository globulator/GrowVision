// clients/web/js/api.js
// Модуль взаимодействия с сервером GrowVision через fetch

let onUnauthorizedCallback = null;

export function setUnauthorizedHandler(fn) {
  onUnauthorizedCallback = fn;
}

async function requestRaw(url, options = {}, defaultHeaders = {}) {
  const mergedOptions = {
    ...options,
    credentials: 'same-origin',
    headers: {
      ...defaultHeaders,
      ...(options.headers || {}),
    },
  };

  try {
    const response = await fetch(url, mergedOptions);

    // Успешный сетевой ответ: скрываем плашку недоступности сервера
    const offlineBanner = document.getElementById('server-offline-banner');
    if (offlineBanner) {
      offlineBanner.classList.add('hidden');
    }

    if (response.status === 401) {
      // Игнорируем 401 для эндпоинтов проверки сессии, входа и регистрации
      if (
        !url.includes('/api/auth/web/me') &&
        !url.includes('/api/auth/web/login') &&
        !url.includes('/api/auth/web/continue') &&
        !url.includes('/api/auth/web/register')
      ) {
        if (typeof onUnauthorizedCallback === 'function') {
          onUnauthorizedCallback();
        }
      }
    }

    if (!response.ok) {
      if (response.status >= 502 && response.status <= 504) {
        const offlineBanner = document.getElementById('server-offline-banner');
        if (offlineBanner) {
          offlineBanner.classList.remove('hidden');
        }
      }
      let detail = `Ошибка HTTP ${response.status}`;
      try {
        const errJson = await response.json();
        if (errJson && errJson.detail) {
          detail = errJson.detail;
        }
      } catch (_) {
        // если не JSON
      }
      const error = new Error(detail);
      error.status = response.status;
      throw error;
    }

    return response;
  } catch (err) {
    if (
      err.name === 'TypeError' ||
      (typeof err.message === 'string' &&
        (err.message.includes('fetch') || err.message.includes('NetworkError')))
    ) {
      const offlineBanner = document.getElementById('server-offline-banner');
      if (offlineBanner) {
        offlineBanner.classList.remove('hidden');
      }
      const netError = new Error('Сервер GrowVision недоступен. Проверьте сетевое соединение.');
      netError.status = 0;
      throw netError;
    }
    throw err;
  }
}

async function request(url, options = {}) {
  const defaultHeaders = {
    'Accept': 'application/json',
  };

  if (options.body && typeof options.body === 'string') {
    defaultHeaders['Content-Type'] = 'application/json';
  }

  const response = await requestRaw(url, options, defaultHeaders);

  if (response.status === 204) {
    return null;
  }

  return await response.json();
}

async function fetchBlob(url, options = {}) {
  const response = await requestRaw(url, options, {
    'Accept': '*/*',
  });
  return await response.blob();
}

async function downloadFile(url, filename, options = {}) {
  const blob = await fetchBlob(url, options);
  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = objectUrl;
  link.download = filename || 'download';
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(objectUrl), 1500);
  return blob;
}

export const api = {
  // Скачивание файлов с централизованной обработкой 401/ошибок/credentials
  fetchBlob,
  downloadFile,

  // Информация о сессии и профиле
  getMe: () => request('/api/auth/web/me'),
  getProfile: () => request('/api/auth/me'),
  updateProfile: (payload) =>
    request('/api/auth/me', {
      method: 'PATCH',
      body: JSON.stringify(typeof payload === 'string' ? { login: payload } : payload),
    }),
  getSessions: () => request('/api/auth/sessions'),
  terminateSession: (sessionId) =>
    request(`/api/auth/sessions/${Number(sessionId)}/terminate`, {
      method: 'POST',
    }),

  // Единый вход и регистрация в Web SPA через ВКонтакте
  webContinue: ({ vk, access_code }) =>
    request('/api/auth/web/continue', {
      method: 'POST',
      body: JSON.stringify({ vk, access_code }),
    }),

  registerComplete: ({ vk, telegram, first_name, last_name, full_name, access_code, password }) =>
    request('/api/auth/web/register/complete', {
      method: 'POST',
      body: JSON.stringify({
        vk: vk || null,
        telegram: telegram || null,
        first_name: first_name || null,
        last_name: last_name || null,
        full_name: full_name || null,
        access_code: access_code || password,
      }),
    }),

  // Вход и выход
  login: ({ vk, telegram, code, password }) =>
    request('/api/auth/web/login', {
      method: 'POST',
      body: JSON.stringify({ vk: vk || null, telegram: telegram || null, code: code || password }),
    }),

  logout: () =>
    request('/api/auth/web/logout', {
      method: 'POST',
    }),

  // Установки
  getInstallations: (includeArchived = false) =>
    request(includeArchived ? '/api/installations?include_archived=true' : '/api/installations'),
  getInstallation: (instId) => request(`/api/installations/${Number(instId)}`),
  createInstallation: (payload) =>
    request('/api/installations', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  patchInstallation: (instId, payload) =>
    request(`/api/installations/${Number(instId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  archiveInstallation: (instId) =>
    request(`/api/installations/${Number(instId)}/archive`, {
      method: 'POST',
    }),
  unarchiveInstallation: (instId) =>
    request(`/api/installations/${Number(instId)}/unarchive`, {
      method: 'POST',
    }),
  deleteInstallation: (instId) =>
    request(`/api/installations/${Number(instId)}`, {
      method: 'DELETE',
    }),

  // Настройки системы и управление светом/реле
  getSystemSettings: () => request('/api/system/settings'),
  patchSystemSettings: (payload) =>
    request('/api/system/settings', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  getRelays: () => request('/api/control/relays'),
  controlLightMain: (target, stateOrModeOrPayload) => {
    const body =
      stateOrModeOrPayload !== null && typeof stateOrModeOrPayload === 'object'
        ? { target, ...stateOrModeOrPayload }
        : typeof stateOrModeOrPayload === 'string'
          ? { target, mode: stateOrModeOrPayload }
          : { target, state: Boolean(stateOrModeOrPayload) };
    return request('/api/control/light/main', {
      method: 'POST',
      body: JSON.stringify(body),
    });
  },
  controlLightFlash: (target, stateOrModeOrPayload) => {
    const body =
      stateOrModeOrPayload !== null && typeof stateOrModeOrPayload === 'object'
        ? { target, ...stateOrModeOrPayload }
        : typeof stateOrModeOrPayload === 'string'
          ? { target, mode: stateOrModeOrPayload }
          : { target, state: Boolean(stateOrModeOrPayload) };
    return request('/api/control/light/flash', {
      method: 'POST',
      body: JSON.stringify(body),
    });
  },
  controlRelayTest: (target = 'all', channel = null) => {
    const body = { target };
    if (channel) {
      body.channel = channel;
    }
    return request('/api/control/relay-test', {
      method: 'POST',
      body: JSON.stringify(body),
    });
  },
  controlDayNight: (payload) =>
    request('/api/control/day-night', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  // Кадры установки (исправлен 404 URL)
  getInstallationFrames: (instId, limit = 500) =>
    request(`/api/timelapse/${Number(instId)}/frames?limit=${encodeURIComponent(limit)}`),

  // Тестовый снимок (target строго Number(instId))
  snap: (instId) =>
    request('/api/control/snap', {
      method: 'POST',
      body: JSON.stringify({ target: Number(instId) }),
    }),

  // Версия системы
  getVersion: () => request('/api/version'),

  // Системный статус, обслуживание БД и калибровка весов CV (для разработчика)
  getSystemStatus: () => request('/api/system/status'),
  getCvWeights: () => request('/api/system/weights'),
  resetCvWeights: () =>
    request('/api/system/weights/reset', {
      method: 'POST',
    }),
  getDbStatus: () => request('/api/system/db/status'),
  rollbackDb: () =>
    request('/api/system/db/rollback', {
      method: 'POST',
      body: JSON.stringify({ confirm: true }),
    }),
  runDbMaintenance: (action) =>
    request('/api/system/db/maintenance', {
      method: 'POST',
      body: JSON.stringify({ action, confirm: true }),
    }),
  previewCleanupCaptures: (payload) =>
    request('/api/system/db/cleanup/preview', {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    }),
  cleanupCaptures: (payload) =>
    request('/api/system/db/cleanup', {
      method: 'POST',
      body: JSON.stringify({ ...(payload || {}), confirm: true }),
    }),

  // Ручная переразметка кадра (биолог / разработчик)
  relabelCapture: (captureId, payload) =>
    request(`/api/captures/${Number(captureId)}/relabel`, {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    }),

  // Помощник настройки Edge-агента (Raspberry Pi)
  getEdgeSetupDefaults: () => request('/api/edge/setup/defaults'),
  createEdgeSetupToken: ({ server_url, netbird_setup_key, hardware_mode }) =>
    request('/api/edge/setup/token', {
      method: 'POST',
      body: JSON.stringify({ server_url, netbird_setup_key, hardware_mode }),
    }),

  // Автокалибровка камеры (для разработчика)
  autocalibrateCamera: (cameraId) =>
    request(`/api/cameras/${cameraId}/autocalibrate`, { method: 'POST' }),

  // Камеры и Live-режим
  getCameras: () => request('/api/cameras'),
  scanCameras: () => request('/api/cameras/scan', { method: 'POST' }),
  bindCamera: (cameraId, installationId) =>
    request(`/api/cameras/${Number(cameraId)}/bind`, {
      method: 'POST',
      body: JSON.stringify({
        installation_id:
          installationId === null || installationId === undefined || installationId === ''
            ? null
            : Number(installationId),
      }),
    }),
  startLive: (cameraId) =>
    request(`/api/cameras/${Number(cameraId)}/live/start`, { method: 'POST' }),
  stopLive: (cameraId) =>
    request(`/api/cameras/${Number(cameraId)}/live/stop`, { method: 'POST' }),
  getLiveStatus: (cameraId) =>
    request(`/api/cameras/${Number(cameraId)}/live/status`),
  setLiveMode: (cameraId, mode) =>
    request(`/api/cameras/${Number(cameraId)}/live/mode`, {
      method: 'POST',
      body: JSON.stringify({ mode }),
    }),
  getCameraControls: (cameraId, options = {}) => {
    const qs = options && options.refresh ? '?refresh=1' : '';
    return request(`/api/cameras/${Number(cameraId)}/controls${qs}`);
  },
  updateCameraControls: (cameraId, payload) =>
    request(`/api/cameras/${Number(cameraId)}/controls`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  saveCameraControls: (cameraId, payload) =>
    request(`/api/cameras/${Number(cameraId)}/controls/save`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  autoColorCalibrate: (cameraId, options = {}) =>
    request(`/api/cameras/${Number(cameraId)}/auto-color-calibrate`, {
      method: 'POST',
      body: JSON.stringify({ preview: Boolean(options && options.preview) }),
    }),

  // Климат, полив, вентиляция и pH (ESP)
  getClimateSummary: () => request('/api/climate/summary'),
  getClimateHistory: (period = '24h') =>
    request(`/api/climate/history?period=${encodeURIComponent(period)}`),
  setClimateMode: (mode) =>
    request('/api/climate/mode', {
      method: 'POST',
      body: JSON.stringify({ mode }),
    }),
  controlClimate: (device, action) =>
    request('/api/climate/control', {
      method: 'POST',
      body: JSON.stringify({ device, action }),
    }),
  updateClimateSchedule: (payload) =>
    request('/api/climate/schedule', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  addPhReading: (level) =>
    request('/api/climate/ph', {
      method: 'POST',
      body: JSON.stringify({ level: Number(level) }),
    }),
};
