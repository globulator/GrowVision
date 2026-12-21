// clients/web/js/light_control.js
// Панель глобального управления светом (3-позиционный режим), вспышкой, тестом реле и задержкой прогрева

import { api } from './api.js';
import { Modal, showToast } from './dialogs.js';

let currentRole = 'guest';
let lightModalCtrl = null;
const channelBrightnessTimers = new Map();

function clearAllBrightnessTimers() {
  channelBrightnessTimers.forEach((timerId) => clearTimeout(timerId));
  channelBrightnessTimers.clear();
}

function getLightModalCtrl() {
  if (!lightModalCtrl) {
    lightModalCtrl = new Modal('modal-light-control', {
      closeBtn: 'modal-light-control-close',
      onClose: () => {
        clearAllBrightnessTimers();
        showLightError('');
      },
    });
  }
  return lightModalCtrl;
}
let activeInstallationsCount = 0;
let lastMainMode = 'default';
let lastFlashMode = 'default';
let lastDayNightEnabled = false;
let lastDayStart = '08:00';
let lastDayEnd = '22:00';
let onLightChangedCallback = null;

export function setLightChangedHandler(fn) {
  onLightChangedCallback = fn;
}

function canUseLightControl() {
  return currentRole === 'biologist' || currentRole === 'developer';
}

export function updateLightRole(role) {
  currentRole = role || 'guest';
  const btn = document.getElementById('btn-light-menu');
  const allowed = canUseLightControl();
  if (btn) {
    btn.classList.toggle('hidden', !allowed);
  }
  if (!allowed) {
    closeLightControlModal();
  }
  const modal = document.getElementById('modal-light-control');
  if (modal && !modal.classList.contains('hidden')) {
    refreshRelaysState();
  }
}

function normalizeLightMode(rawMode) {
  const norm = String(rawMode || 'default').trim().toLowerCase();
  return norm === 'on' || norm === 'off' ? norm : 'default';
}

function showLightError(msg) {
  const errEl = document.getElementById('light-control-error');
  if (!errEl) return;
  if (msg) {
    errEl.textContent = msg;
    errEl.classList.remove('hidden');
  } else {
    errEl.textContent = '';
    errEl.classList.add('hidden');
  }
}

function updatePresetHighlight(delaySec) {
  const presets = document.querySelectorAll('.light-delay-preset');
  presets.forEach((btn) => {
    const val = Number(btn.dataset.delay);
    btn.classList.toggle('active', Number.isFinite(val) && Math.abs(val - Number(delaySec)) < 0.01);
  });
}

function setSegmentedControlState(containerId, activeMode, disabled) {
  const container = document.getElementById(containerId);
  if (!container) return;
  container.querySelectorAll('.seg-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.mode === activeMode);
    btn.disabled = Boolean(disabled);
  });
}

function formatGlobalModeSub(mode, isFlash) {
  if (activeInstallationsCount === 0) {
    return 'Нет активных установок';
  }
  if (mode === 'on') {
    return isFlash ? 'Принудительно включена (все установки)' : 'Принудительно включён (все установки)';
  }
  if (mode === 'off') {
    return isFlash ? 'Принудительно выключена (все установки)' : 'Принудительно выключен (все установки)';
  }
  return 'По индивидуальным настройкам установок';
}

function hasChannelPins(item, isFlash) {
  if (!item) return false;
  const pins = isFlash ? item.flash_pins : item.light_pins;
  if (Array.isArray(pins)) return pins.length > 0;
  const raw = isFlash ? item.flash_gpio_pin : item.light_gpio_pin;
  return raw !== null && raw !== undefined && String(raw).trim() !== '';
}

function normalizePinMode(rawMode, isRgb = false) {
  const norm = String(rawMode || '').trim().toLowerCase();
  if (norm === 'pwm' || norm === 'relay') return norm;
  return isRgb ? 'pwm' : 'relay';
}

function clampBrightness(rawVal, fallback = 100) {
  const num = Number(rawVal);
  if (!Number.isFinite(num)) return fallback;
  return Math.max(0, Math.min(100, Math.round(num)));
}

function parseHexRgbChannels(rawHex) {
  const clean = String(rawHex || '#FFFFFF').trim().replace(/^#/, '');
  if (!/^[0-9a-fA-F]{6}$/.test(clean)) {
    return { r: true, g: true, b: true, hex: '#FFFFFF' };
  }
  const r = parseInt(clean.slice(0, 2), 16) >= 128;
  const g = parseInt(clean.slice(2, 4), 16) >= 128;
  const b = parseInt(clean.slice(4, 6), 16) >= 128;
  return {
    r,
    g,
    b,
    hex: `#${r ? 'FF' : '00'}${g ? 'FF' : '00'}${b ? 'FF' : '00'}`,
  };
}

async function handleChannelRelayTest(instId, channel, instName, btnEl) {
  if (!btnEl || btnEl.disabled) return;
  showLightError('');
  const origLabel = btnEl.textContent;
  btnEl.disabled = true;
  btnEl.textContent = 'Тест...';

  try {
    const res = await api.controlRelayTest(instId, channel);
    if (res && res.status === 'error') {
      throw new Error(res.result_message || 'Ошибка теста канала');
    }
    const chLabel = channel === 'flash' ? 'Вспышка' : 'Основной свет';
    showToast(
      (res && res.result_message) || `${chLabel} «${instName}»: тест выполнен`
    );
    await refreshRelaysState();
  } catch (err) {
    showLightError(err.message || 'Не удалось выполнить тест канала');
  } finally {
    if (btnEl.isConnected) {
      btnEl.textContent = origLabel;
      btnEl.disabled = false;
    }
  }
}

async function handleChannelToggle(instId, channel, checkbox, stateStrong, instName) {
  const isFlash = channel === 'flash';
  const nextState = Boolean(checkbox.checked);
  showLightError('');
  checkbox.disabled = true;

  try {
    const res = isFlash
      ? await api.controlLightFlash(instId, nextState)
      : await api.controlLightMain(instId, nextState);
    if (res && res.status === 'error') {
      throw new Error(res.result_message || 'Ошибка переключения канала');
    }
    const eff =
      res && res.effective_state !== undefined ? Boolean(res.effective_state) : nextState;
    if (stateStrong) {
      stateStrong.textContent = eff ? 'ВКЛ' : 'ВЫКЛ';
    }
    showToast(
      isFlash
        ? `Вспышка «${instName}»: ${eff ? 'включена' : 'выключена'}`
        : `Основной свет «${instName}»: ${eff ? 'включён' : 'выключен'}`
    );
    await refreshRelaysState();
    if (typeof onLightChangedCallback === 'function') {
      await onLightChangedCallback();
    }
  } catch (err) {
    checkbox.checked = !nextState;
    showLightError(
      err.message ||
        (isFlash ? 'Не удалось переключить вспышку' : 'Не удалось переключить основной свет')
    );
  } finally {
    if (checkbox.isConnected) {
      checkbox.disabled = false;
    }
  }
}

async function sendChannelBrightness(
  instId,
  channel,
  brightness,
  { refreshAfter = false, checkbox = null, stateStrong = null } = {}
) {
  const isFlash = channel === 'flash';
  showLightError('');
  try {
    const res = isFlash
      ? await api.controlLightFlash(instId, { brightness })
      : await api.controlLightMain(instId, { brightness });
    if (res && res.status === 'error') {
      throw new Error(res.result_message || 'Ошибка изменения яркости');
    }
    const eff =
      res && res.effective_state !== undefined
        ? Boolean(res.effective_state)
        : brightness > 0;
    if (checkbox) checkbox.checked = eff;
    if (stateStrong) stateStrong.textContent = eff ? 'ВКЛ' : 'ВЫКЛ';
    if (refreshAfter) {
      await refreshRelaysState();
      if (typeof onLightChangedCallback === 'function') {
        await onLightChangedCallback();
      }
    }
  } catch (err) {
    showLightError(err.message || 'Не удалось изменить яркость');
  }
}

function scheduleChannelBrightness(instId, channel, rawVal, options = {}) {
  const brightness = clampBrightness(rawVal, 100);
  const timerKey = `${instId}:${channel}`;
  if (channelBrightnessTimers.has(timerKey)) {
    clearTimeout(channelBrightnessTimers.get(timerKey));
    channelBrightnessTimers.delete(timerKey);
  }
  if (options.immediate) {
    sendChannelBrightness(instId, channel, brightness, {
      ...options,
      refreshAfter: true,
    });
    return;
  }
  const timerId = setTimeout(() => {
    channelBrightnessTimers.delete(timerKey);
    sendChannelBrightness(instId, channel, brightness, {
      ...options,
      refreshAfter: false,
    });
  }, 160);
  channelBrightnessTimers.set(timerKey, timerId);
}

function buildChannelControlRow(item, channel) {
  const instId = Number(item.installation_id ?? item.id);
  const isFlash = channel === 'flash';
  const isRgb = Boolean(isFlash ? item.flash_is_rgb : item.light_is_rgb);
  const pinMode = normalizePinMode(
    isFlash ? item.flash_pin_mode : item.light_pin_mode,
    isRgb
  );
  const gpioPin = isFlash ? item.flash_gpio_pin : item.light_gpio_pin;
  const effState = Boolean(isFlash ? item.flash_state : item.light_state);
  const indState = isFlash
    ? item.individual_flash_state !== undefined
      ? Boolean(item.individual_flash_state)
      : effState
    : item.individual_light_state !== undefined
      ? Boolean(item.individual_light_state)
      : effState;
  const isLocked = Boolean(isFlash ? item.flash_locked : item.light_locked);
  const lockReason = isFlash
    ? 'Заблокировано глобальным режимом'
    : item.light_lock_reason || 'Заблокировано';
  const brightness = clampBrightness(
    isFlash ? item.flash_brightness : item.light_brightness,
    effState ? 100 : 0
  );
  const channelTitle = isFlash ? 'Вспышка' : 'Основной свет';
  const colorHex = isFlash ? item.flash_color : item.light_color;

  const row = document.createElement('div');
  row.className = 'light-inst-channel';
  row.dataset.instId = String(instId);
  row.dataset.channel = channel;
  row.dataset.pinMode = pinMode;

  const top = document.createElement('div');
  top.className = 'light-inst-channel-top';

  const info = document.createElement('div');
  info.className = 'light-inst-channel-info';

  const titleRow = document.createElement('div');
  titleRow.className = 'light-inst-channel-title-row';

  let titleSwatch = null;
  if (isRgb) {
    titleSwatch = document.createElement('span');
    titleSwatch.className = 'unit-light-swatch';
    titleSwatch.style.backgroundColor = String(colorHex || '#FFFFFF');
    titleSwatch.title = `Цвет RGB: ${colorHex || '#FFFFFF'}`;
    titleRow.appendChild(titleSwatch);
  }

  const titleEl = document.createElement('span');
  titleEl.className = 'light-inst-channel-title';
  titleEl.textContent = channelTitle;
  titleRow.appendChild(titleEl);

  const modeBadge = document.createElement('span');
  modeBadge.className = `pin-mode-badge${pinMode === 'pwm' ? ' is-pwm' : ''}`;
  modeBadge.textContent = pinMode === 'pwm' ? 'ШИМ' : 'Реле';
  titleRow.appendChild(modeBadge);

  info.appendChild(titleRow);

  const metaEl = document.createElement('span');
  metaEl.className = 'light-inst-channel-meta';
  metaEl.appendChild(document.createTextNode(`GPIO ${gpioPin} · `));
  const stateStrong = document.createElement('strong');
  stateStrong.textContent = effState ? 'ВКЛ' : 'ВЫКЛ';
  metaEl.appendChild(stateStrong);
  info.appendChild(metaEl);

  if (isLocked) {
    const lockEl = document.createElement('span');
    lockEl.className = 'unit-light-locked-hint';
    lockEl.textContent = lockReason;
    info.appendChild(lockEl);
  }

  const controls = document.createElement('div');
  controls.className = 'light-inst-channel-controls';

  const testBtn = document.createElement('button');
  testBtn.type = 'button';
  testBtn.className = 'btn btn-secondary btn-compact light-channel-test-btn';
  testBtn.dataset.instId = String(instId);
  testBtn.dataset.channel = channel;
  testBtn.textContent = isRgb ? 'Тест RGB' : 'Тест';
  testBtn.title = `Тест канала «${channelTitle}»`;
  testBtn.addEventListener('click', () =>
    handleChannelRelayTest(instId, channel, item.name, testBtn)
  );
  controls.appendChild(testBtn);

  const toggleLabel = document.createElement('label');
  toggleLabel.className = 'toggle-switch';
  toggleLabel.setAttribute('aria-label', `${channelTitle} «${item.name}»`);
  const checkbox = document.createElement('input');
  checkbox.type = 'checkbox';
  checkbox.checked = isLocked ? effState : indState;
  checkbox.disabled = isLocked;
  checkbox.addEventListener('change', () =>
    handleChannelToggle(instId, channel, checkbox, stateStrong, item.name)
  );
  const sliderSpan = document.createElement('span');
  sliderSpan.className = 'toggle-slider';
  toggleLabel.appendChild(checkbox);
  toggleLabel.appendChild(sliderSpan);
  controls.appendChild(toggleLabel);

  top.appendChild(info);
  top.appendChild(controls);
  row.appendChild(top);

  if (pinMode === 'pwm') {
    const brRow = document.createElement('div');
    brRow.className = 'light-inst-brightness-row';

    const brLabel = document.createElement('label');
    brLabel.className = 'light-inst-brightness-label';
    const sliderId = `light-inst-${instId}-${channel}-brightness`;
    brLabel.setAttribute('for', sliderId);
    brLabel.textContent = 'Яркость';

    const brSlider = document.createElement('input');
    brSlider.type = 'range';
    brSlider.id = sliderId;
    brSlider.className = 'light-inst-brightness-slider';
    brSlider.min = '0';
    brSlider.max = '100';
    brSlider.step = '1';
    brSlider.value = String(brightness);
    brSlider.disabled = isLocked;
    brSlider.setAttribute('aria-label', `Яркость «${channelTitle}» (${item.name})`);

    const brVal = document.createElement('span');
    brVal.className = 'light-inst-brightness-val';
    brVal.textContent = `${brightness}%`;

    brSlider.addEventListener('input', (e) => {
      const val = clampBrightness(e.target.value, brightness);
      brVal.textContent = `${val}%`;
      scheduleChannelBrightness(instId, channel, val, {
        immediate: false,
        checkbox,
        stateStrong,
      });
    });
    brSlider.addEventListener('change', (e) => {
      const val = clampBrightness(e.target.value, brightness);
      brVal.textContent = `${val}%`;
      scheduleChannelBrightness(instId, channel, val, {
        immediate: true,
        checkbox,
        stateStrong,
      });
    });

    brRow.appendChild(brLabel);
    brRow.appendChild(brSlider);
    brRow.appendChild(brVal);
    row.appendChild(brRow);
  } else if (isRgb) {
    const rgbState = parseHexRgbChannels(colorHex);
    const rgbRow = document.createElement('div');
    rgbRow.className = 'light-inst-rgb-relay-row';

    const rgbLabel = document.createElement('span');
    rgbLabel.className = 'light-inst-brightness-label';
    rgbLabel.textContent = 'Каналы RGB';
    rgbRow.appendChild(rgbLabel);

    const btnGroup = document.createElement('div');
    btnGroup.className = 'rgb-relay-mini-group';

    const previewSwatch = document.createElement('span');
    previewSwatch.className = 'light-rgb-relay-swatch';
    previewSwatch.style.backgroundColor = rgbState.hex;
    previewSwatch.title = `Итоговый цвет: ${rgbState.hex}`;

    const hexBadge = document.createElement('span');
    hexBadge.className = 'light-rgb-relay-hex';
    hexBadge.textContent = rgbState.hex;

    const channelDefs = [
      { key: 'r', label: 'R', title: 'Красный канал (R)' },
      { key: 'g', label: 'G', title: 'Зелёный канал (G)' },
      { key: 'b', label: 'B', title: 'Синий канал (B)' },
    ];
    const buttons = [];

    const syncRgbRelayVisuals = () => {
      const nextHex = `#${rgbState.r ? 'FF' : '00'}${rgbState.g ? 'FF' : '00'}${rgbState.b ? 'FF' : '00'}`;
      rgbState.hex = nextHex;
      previewSwatch.style.backgroundColor = nextHex;
      previewSwatch.title = `Итоговый цвет: ${nextHex}`;
      hexBadge.textContent = nextHex;
      if (titleSwatch) {
        titleSwatch.style.backgroundColor = nextHex;
        titleSwatch.title = `Цвет RGB: ${nextHex}`;
      }
      buttons.forEach(({ btn, key }) => {
        const active = Boolean(rgbState[key]);
        btn.classList.toggle('is-on', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
      });
      return nextHex;
    };

    channelDefs.forEach(({ key, label, title }) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `rgb-relay-mini-btn rgb-${key}`;
      btn.textContent = label;
      btn.title = title;
      btn.disabled = isLocked;
      btn.classList.toggle('is-on', Boolean(rgbState[key]));
      btn.setAttribute('aria-pressed', rgbState[key] ? 'true' : 'false');

      btn.addEventListener('click', async () => {
        if (btn.disabled) return;
        const prev = { ...rgbState };
        rgbState[key] = !rgbState[key];
        const nextHex = syncRgbRelayVisuals();
        showLightError('');
        buttons.forEach(({ btn: b }) => {
          b.disabled = true;
        });
        try {
          const res = isFlash
            ? await api.controlLightFlash(instId, { color: nextHex })
            : await api.controlLightMain(instId, { color: nextHex });
          if (res && res.status === 'error') {
            throw new Error(res.result_message || 'Не удалось обновить каналы RGB');
          }
          await refreshRelaysState();
          if (typeof onLightChangedCallback === 'function') {
            await onLightChangedCallback();
          }
        } catch (err) {
          Object.assign(rgbState, prev);
          syncRgbRelayVisuals();
          showLightError(err.message || 'Не удалось обновить каналы RGB');
        } finally {
          if (btn.isConnected) {
            buttons.forEach(({ btn: b }) => {
              b.disabled = isLocked;
            });
          }
        }
      });

      buttons.push({ btn, key });
      btnGroup.appendChild(btn);
    });

    const resultWrap = document.createElement('div');
    resultWrap.className = 'light-rgb-relay-result';
    resultWrap.appendChild(previewSwatch);
    resultWrap.appendChild(hexBadge);

    rgbRow.appendChild(btnGroup);
    rgbRow.appendChild(resultWrap);
    row.appendChild(rgbRow);
  }

  return row;
}

function renderRelaysState(relaysData) {
  const summaryEl = document.getElementById('light-control-summary');
  const mainLabel = document.getElementById('light-main-state-label');
  const mainLockReason = document.getElementById('light-main-lock-reason');
  const flashLabel = document.getElementById('light-flash-state-label');
  const dnToggle = document.getElementById('light-day-night-toggle');
  const dnStartInput = document.getElementById('light-day-night-start');
  const dnEndInput = document.getElementById('light-day-night-end');
  const dnPhaseEl = document.getElementById('light-day-night-phase');
  const dnSubEl = document.getElementById('light-day-night-sub');
  const delayInput = document.getElementById('light-capture-delay-input');
  const testBtn = document.getElementById('btn-light-relay-test');
  const listEl = document.getElementById('light-control-installations');

  const insts = Array.isArray(relaysData && relaysData.installations)
    ? relaysData.installations
    : [];
  const configuredInsts = insts.filter(
    (item) => hasChannelPins(item, false) || hasChannelPins(item, true)
  );
  activeInstallationsCount = configuredInsts.length;

  const mainMode = normalizeLightMode(relaysData && relaysData.global_light_mode);
  const flashMode = normalizeLightMode(relaysData && relaysData.global_flash_mode);
  const globalDnEnabled = Boolean(relaysData && relaysData.global_day_night_enabled);
  const globalDnStart = (relaysData && relaysData.global_day_start) || '08:00';
  const globalDnEnd = (relaysData && relaysData.global_day_end) || '22:00';
  const globalDnPhase =
    relaysData && relaysData.global_day_night_phase === 'night' ? 'night' : 'day';
  const mainLocked =
    Boolean(relaysData && relaysData.global_light_locked) || globalDnEnabled;

  lastMainMode = mainMode;
  lastFlashMode = flashMode;
  lastDayNightEnabled = globalDnEnabled;
  lastDayStart = globalDnStart;
  lastDayEnd = globalDnEnd;

  setSegmentedControlState(
    'light-mode-main',
    mainMode,
    activeInstallationsCount === 0 || mainLocked
  );
  setSegmentedControlState('light-mode-flash', flashMode, activeInstallationsCount === 0);

  if (mainLockReason) {
    mainLockReason.textContent =
      (relaysData && relaysData.global_light_lock_reason) || 'Цикл дня/ночи';
    mainLockReason.classList.toggle('hidden', !mainLocked);
  }

  if (dnToggle) {
    dnToggle.checked = globalDnEnabled;
    dnToggle.disabled = false;
  }
  if (dnStartInput) {
    dnStartInput.value = globalDnStart;
    dnStartInput.disabled = !globalDnEnabled;
  }
  if (dnEndInput) {
    dnEndInput.value = globalDnEnd;
    dnEndInput.disabled = !globalDnEnabled;
  }
  if (dnPhaseEl) {
    dnPhaseEl.textContent = globalDnPhase === 'day' ? 'День' : 'Ночь';
    dnPhaseEl.classList.toggle('is-night', globalDnPhase === 'night');
    dnPhaseEl.classList.toggle('is-off', !globalDnEnabled);
  }
  if (dnSubEl) {
    dnSubEl.textContent = globalDnEnabled
      ? `Активен: ${globalDnStart}–${globalDnEnd}`
      : `Выключен (${globalDnStart}–${globalDnEnd})`;
  }

  if (testBtn) {
    testBtn.disabled = activeInstallationsCount === 0;
  }

  if (mainLabel) {
    mainLabel.textContent = mainLocked
      ? `Цикл дня/ночи (${globalDnPhase === 'day' ? 'День' : 'Ночь'})`
      : formatGlobalModeSub(mainMode, false);
  }
  if (flashLabel) {
    flashLabel.textContent = formatGlobalModeSub(flashMode, true);
  }

  const isDeveloper = currentRole === 'developer';
  if (relaysData && relaysData.capture_delay_sec !== undefined && delayInput) {
    const delayVal = Number(relaysData.capture_delay_sec);
    if (Number.isFinite(delayVal)) {
      delayInput.value = String(delayVal);
      updatePresetHighlight(delayVal);
    }
  }
  if (delayInput) {
    delayInput.disabled = !isDeveloper;
  }
  document.querySelectorAll('.light-delay-preset').forEach((presetBtn) => {
    presetBtn.disabled = !isDeveloper;
  });

  if (summaryEl) {
    if (insts.length === 0) {
      summaryEl.textContent =
        'Активных установок нет. Добавьте установку для управления реле.';
    } else if (activeInstallationsCount === 0) {
      summaryEl.textContent =
        'У активных установок не заданы GPIO-пины света и вспышки. Расписание дня/ночи продолжает работать для съёмок.';
    } else {
      summaryEl.textContent = `Установок с реле/ШИМ: ${activeInstallationsCount}. Изменения применяются сразу.`;
    }
  }

  if (listEl) {
    listEl.innerHTML = '';
    configuredInsts.forEach((item) => {
      const hasLight = hasChannelPins(item, false);
      const hasFlash = hasChannelPins(item, true);
      const card = document.createElement('div');
      card.className = 'light-inst-chip';

      const header = document.createElement('div');
      header.className = 'light-inst-header';

      const nameEl = document.createElement('span');
      nameEl.className = 'light-inst-name';
      nameEl.textContent = item.name || `Установка #${item.installation_id ?? item.id}`;
      header.appendChild(nameEl);

      if (hasLight && hasFlash && item.flash_gpio_pin === item.light_gpio_pin) {
        const sharedHint = document.createElement('span');
        sharedHint.className = 'light-inst-pins';
        sharedHint.textContent = 'общий пин';
        header.appendChild(sharedHint);
      }

      card.appendChild(header);

      const channelsWrap = document.createElement('div');
      channelsWrap.className = 'light-inst-channels';
      if (hasLight) {
        channelsWrap.appendChild(buildChannelControlRow(item, 'light'));
      }
      if (hasFlash) {
        channelsWrap.appendChild(buildChannelControlRow(item, 'flash'));
      }
      card.appendChild(channelsWrap);

      listEl.appendChild(card);
    });
  }
}

async function refreshRelaysState() {
  try {
    const [relaysRes, settingsRes] = await Promise.allSettled([
      api.getRelays(),
      api.getSystemSettings(),
    ]);
    const data = relaysRes.status === 'fulfilled' && relaysRes.value ? relaysRes.value : {};
    if (
      data.capture_delay_sec === undefined &&
      settingsRes.status === 'fulfilled' &&
      settingsRes.value
    ) {
      data.capture_delay_sec = settingsRes.value.capture_delay_sec;
    }
    renderRelaysState(data);
  } catch (err) {
    showLightError(err.message || 'Не удалось загрузить состояние реле');
  }
}

export async function openLightControlModal() {
  if (!canUseLightControl()) return;
  const modalCtrl = getLightModalCtrl();
  const modal = modalCtrl.getElement();
  if (!modal) return;

  showLightError('');
  modalCtrl.open();

  await refreshRelaysState();
}

export function closeLightControlModal() {
  getLightModalCtrl().close();
}

async function handleGlobalModeSelect(modeRaw, isFlash) {
  if (activeInstallationsCount === 0) return;
  const nextMode = normalizeLightMode(modeRaw);
  const containerId = isFlash ? 'light-mode-flash' : 'light-mode-main';
  const prevMode = isFlash ? lastFlashMode : lastMainMode;

  showLightError('');
  setSegmentedControlState(containerId, nextMode, true);

  try {
    const res = isFlash
      ? await api.controlLightFlash('all', nextMode)
      : await api.controlLightMain('all', nextMode);
    if (res && res.status === 'error') {
      throw new Error(res.result_message || 'Ошибка переключения режима');
    }
    const modeLabel =
      nextMode === 'on' ? 'Вкл' : nextMode === 'off' ? 'Выкл' : 'По умолчанию';
    showToast(
      isFlash
        ? `Вспышка (все установки): ${modeLabel}`
        : `Основной свет (все установки): ${modeLabel}`
    );
    await refreshRelaysState();
    if (typeof onLightChangedCallback === 'function') {
      await onLightChangedCallback();
    }
  } catch (err) {
    setSegmentedControlState(containerId, prevMode, activeInstallationsCount === 0);
    showLightError(
      err.message ||
        (isFlash ? 'Не удалось переключить вспышку' : 'Не удалось переключить основной свет')
    );
  } finally {
    const finalMode = isFlash ? lastFlashMode : lastMainMode;
    const isLocked = !isFlash && lastDayNightEnabled;
    setSegmentedControlState(
      containerId,
      finalMode,
      activeInstallationsCount === 0 || isLocked
    );
  }
}

async function handleGlobalDayNightChange({ toggleChanged = false } = {}) {
  const dnToggle = document.getElementById('light-day-night-toggle');
  const dnStartInput = document.getElementById('light-day-night-start');
  const dnEndInput = document.getElementById('light-day-night-end');
  if (!dnToggle || !dnStartInput || !dnEndInput) return;

  const nextEnabled = Boolean(dnToggle.checked);
  const nextStart = String(dnStartInput.value || lastDayStart).trim();
  const nextEnd = String(dnEndInput.value || lastDayEnd).trim();

  if (!/^\d{2}:\d{2}$/.test(nextStart) || !/^\d{2}:\d{2}$/.test(nextEnd)) {
    showLightError('Укажите корректное время начала и окончания (ЧЧ:ММ)');
    dnStartInput.value = lastDayStart;
    dnEndInput.value = lastDayEnd;
    if (toggleChanged) dnToggle.checked = lastDayNightEnabled;
    return;
  }
  if (nextStart === nextEnd) {
    showLightError('Время начала и окончания светового дня не могут совпадать');
    dnStartInput.value = lastDayStart;
    dnEndInput.value = lastDayEnd;
    if (toggleChanged) dnToggle.checked = lastDayNightEnabled;
    return;
  }

  showLightError('');
  dnToggle.disabled = true;
  dnStartInput.disabled = true;
  dnEndInput.disabled = true;

  try {
    await api.controlDayNight({
      target: 'all',
      enabled: nextEnabled,
      day_start: nextStart,
      day_end: nextEnd,
    });
    showToast(
      nextEnabled
        ? `Световой день (все установки): включён (${nextStart}–${nextEnd})`
        : 'Световой день (все установки): выключен'
    );
    await refreshRelaysState();
    if (typeof onLightChangedCallback === 'function') {
      await onLightChangedCallback();
    }
  } catch (err) {
    dnToggle.checked = lastDayNightEnabled;
    dnStartInput.value = lastDayStart;
    dnEndInput.value = lastDayEnd;
    showLightError(err.message || 'Не удалось обновить цикл дня и ночи');
  } finally {
    dnToggle.disabled = false;
    dnStartInput.disabled = !Boolean(dnToggle.checked);
    dnEndInput.disabled = !Boolean(dnToggle.checked);
  }
}

async function handleRelayTestClick() {
  const btn = document.getElementById('btn-light-relay-test');
  if (!btn || btn.disabled) return;
  showLightError('');
  btn.disabled = true;
  const labelSpan = btn.querySelector('span');
  const origLabel = labelSpan ? labelSpan.textContent : 'Тестирование';
  if (labelSpan) labelSpan.textContent = 'Тестирование реле...';

  try {
    const res = await api.controlRelayTest('all');
    if (res && res.status === 'error') {
      throw new Error(res.result_message || 'Ошибка теста реле');
    }
    showToast((res && res.result_message) || 'Тест реле выполнен, состояния возвращены');
    await refreshRelaysState();
  } catch (err) {
    showLightError(err.message || 'Не удалось выполнить тест реле');
  } finally {
    if (labelSpan) labelSpan.textContent = origLabel;
    btn.disabled = activeInstallationsCount === 0;
  }
}

async function applyDelayChange(rawVal) {
  if (currentRole !== 'developer') return;
  const num = Number(String(rawVal).replace(',', '.'));
  if (!Number.isFinite(num) || num < 0 || num > 30) {
    showLightError('Задержка прогрева должна быть от 0 до 30 с');
    return;
  }
  const rounded = Math.round(num * 100) / 100;
  const delayInput = document.getElementById('light-capture-delay-input');
  if (delayInput) delayInput.value = String(rounded);
  updatePresetHighlight(rounded);
  showLightError('');

  try {
    await api.patchSystemSettings({ capture_delay_sec: rounded });
    showToast(`Задержка прогрева: ${rounded} с`);
  } catch (err) {
    showLightError(err.message || 'Не удалось обновить задержку прогрева');
  }
}

export function initLightControl() {
  const btnOpen = document.getElementById('btn-light-menu');
  const mainControl = document.getElementById('light-mode-main');
  const flashControl = document.getElementById('light-mode-flash');
  const testBtn = document.getElementById('btn-light-relay-test');
  const delayInput = document.getElementById('light-capture-delay-input');
  const dnToggle = document.getElementById('light-day-night-toggle');
  const dnStartInput = document.getElementById('light-day-night-start');
  const dnEndInput = document.getElementById('light-day-night-end');

  getLightModalCtrl().bind();
  if (btnOpen) btnOpen.addEventListener('click', openLightControlModal);

  if (mainControl) {
    mainControl.querySelectorAll('.seg-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (btn.disabled) return;
        handleGlobalModeSelect(btn.dataset.mode, false);
      });
    });
  }

  if (flashControl) {
    flashControl.querySelectorAll('.seg-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (btn.disabled) return;
        handleGlobalModeSelect(btn.dataset.mode, true);
      });
    });
  }

  if (testBtn) testBtn.addEventListener('click', handleRelayTestClick);
  if (dnToggle) {
    dnToggle.addEventListener('change', () =>
      handleGlobalDayNightChange({ toggleChanged: true })
    );
  }
  [dnStartInput, dnEndInput].forEach((inputEl) => {
    if (inputEl) {
      inputEl.addEventListener('change', () => handleGlobalDayNightChange());
    }
  });
  if (delayInput) {
    delayInput.addEventListener('change', (e) => applyDelayChange(e.target.value));
  }

  document.querySelectorAll('.light-delay-preset').forEach((presetBtn) => {
    presetBtn.addEventListener('click', () => {
      applyDelayChange(presetBtn.dataset.delay);
    });
  });
}
