// clients/web/js/db_maintenance.js
// Модальное окно управления базой данных и медиафайлами (только для разработчика)

import { api } from './api.js';
import { Modal, showConfirm, showToast } from './dialogs.js';

let currentRole = 'guest';
let dbModalCtrl = null;
let onDbChangedCallback = null;
let isBusy = false;
let lastCleanupPreview = null;
let lastLatestBackup = null;

const DB_ACTIONS = {
  media_only: {
    title: 'Очистка медиафайлов',
    confirmMessage:
      'Удалить все сохранённые снимки и медиафайлы с диска? Пользователи, установки и камеры сохранятся.',
    confirmBtn: 'Очистить медиа',
    successToast: 'Медиафайлы и записи снимков очищены',
  },
  current_session: {
    title: 'Очистка текущей сессии запуска',
    confirmMessage:
      'Удалить снимки, замеры и команды Edge, созданные после последнего старта сервера?',
    confirmBtn: 'Очистить сессию',
    successToast: 'Данные текущей сессии запуска очищены',
  },
  units_and_cameras: {
    title: 'Сброс установок и камер',
    confirmMessage:
      'Удалить все установки, камеры, снимки, замеры и медиафайлы? Учётные записи пользователей будут сохранены.',
    confirmBtn: 'Сбросить установки',
    successToast: 'Установки, камеры и связанные медиафайлы сброшены',
  },
  full_reset: {
    title: 'Полный сброс БД и медиа',
    confirmMessage:
      'ВНИМАНИЕ: будут безвозвратно удалены ВСЕ данные БД (пользователи, сессии, установки, камеры, замеры) и все медиафайлы. Текущая сессия будет завершена. Продолжить?',
    confirmBtn: 'Выполнить полный сброс',
    successToast: 'База данных и медиафайлы полностью сброшены',
  },
};

function getDbModalCtrl() {
  if (!dbModalCtrl) {
    dbModalCtrl = new Modal('modal-db-maintenance', {
      closeBtn: 'modal-db-maintenance-close',
      onClose: () => {
        setDbError('');
      },
    });
  }
  return dbModalCtrl;
}

export function setDbChangedHandler(fn) {
  onDbChangedCallback = fn;
}

export function updateDbMaintenanceRole(role) {
  currentRole = role || 'guest';
  const btn = document.getElementById('btn-db-menu');
  if (btn) {
    btn.classList.toggle('hidden', currentRole !== 'developer');
  }
  if (currentRole !== 'developer') {
    closeDbMaintenanceModal();
  }
}

function setDbError(msg) {
  const errEl = document.getElementById('db-maintenance-error');
  if (!errEl) return;
  if (msg) {
    errEl.textContent = msg;
    errEl.classList.remove('hidden');
  } else {
    errEl.textContent = '';
    errEl.classList.add('hidden');
  }
}

function formatDateTime(isoStr) {
  if (!isoStr) return '—';
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return String(isoStr);
  return d.toLocaleString('ru-RU');
}

function formatBytes(rawBytes) {
  const bytes = Number(rawBytes || 0);
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 Б';
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} КБ`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} МБ`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} ГБ`;
}

function renderDbStatus(data) {
  if (!data) return;
  const startedEl = document.getElementById('db-server-started-at');
  const urlEl = document.getElementById('db-database-url');
  const stats = data.stats || {};

  if (startedEl) startedEl.textContent = formatDateTime(data.server_started_at);
  if (urlEl) urlEl.textContent = data.database_url_masked || '—';

  const mapping = {
    'db-stat-users': stats.users,
    'db-stat-installations': stats.installations,
    'db-stat-cameras': stats.cameras,
    'db-stat-captures': stats.captures,
    'db-stat-measurements': stats.measurements,
    'db-stat-edge-commands': stats.edge_commands,
  };
  Object.entries(mapping).forEach(([id, val]) => {
    const el = document.getElementById(id);
    if (el) {
      el.textContent = val !== undefined && val !== null ? String(val) : '0';
    }
  });

  const mediaEl = document.getElementById('db-stat-media');
  if (mediaEl) {
    const filesCount = stats.media_files !== undefined ? Number(stats.media_files) : 0;
    const sizeText = formatBytes(stats.media_size_bytes);
    mediaEl.textContent = `${filesCount} шт. (${sizeText})`;
  }
  if (Object.prototype.hasOwnProperty.call(data, 'latest_backup')) {
    updateRollbackButtonState(data.latest_backup);
  }
}

function setActionButtonsDisabled(disabled) {
  const modal = document.getElementById('modal-db-maintenance');
  if (!modal) return;
  modal.querySelectorAll('[data-db-action]').forEach((btn) => {
    btn.disabled = Boolean(disabled);
  });
  const refreshBtn = document.getElementById('db-refresh-btn');
  if (refreshBtn) refreshBtn.disabled = Boolean(disabled);
  const previewBtn = document.getElementById('db-cleanup-preview-btn');
  if (previewBtn) previewBtn.disabled = Boolean(disabled);
  const applyBtn = document.getElementById('db-cleanup-apply-btn');
  if (applyBtn) {
    applyBtn.disabled =
      Boolean(disabled) ||
      !lastCleanupPreview ||
      Number(lastCleanupPreview.matched_captures || 0) <= 0;
  }
  const rollbackBtn = document.getElementById('db-rollback-btn');
  if (rollbackBtn) {
    const hasBackup = Boolean(lastLatestBackup && lastLatestBackup.filename);
    rollbackBtn.disabled = Boolean(disabled) || !hasBackup;
  }
}

function updateRollbackButtonState(latestBackup) {
  lastLatestBackup = latestBackup || null;
  const btn = document.getElementById('db-rollback-btn');
  const badge = document.getElementById('db-rollback-badge');
  const hint = document.getElementById('db-rollback-hint');
  const meta = document.getElementById('db-rollback-meta');
  const hasBackup = Boolean(lastLatestBackup && lastLatestBackup.filename);
  const mediaCount = Number(lastLatestBackup?.media_files_count || 0);
  const hasMedia = hasBackup && Boolean(lastLatestBackup?.has_media_backup || mediaCount > 0);
  const dateText = hasBackup ? formatDateTime(lastLatestBackup.created_at) : 'Не создан';

  if (btn) {
    btn.disabled = !hasBackup || isBusy;
    btn.title = !hasBackup
      ? 'Резервная копия ещё не создана'
      : hasMedia
        ? `Восстановит БД и ${mediaCount} медиафайлов из бэкапа от ${dateText}`
        : `Восстановит записи SQLite от ${dateText} (без копии медиафайлов)`;
  }
  if (badge) {
    badge.classList.toggle('is-empty', !hasBackup);
    badge.title = hasBackup
      ? lastLatestBackup.filename
      : 'Резервная копия ещё не создана';
  }
  if (hint) {
    hint.textContent = dateText;
  }
  if (meta) {
    if (!hasBackup) {
      meta.textContent = '';
      meta.classList.add('hidden');
    } else if (hasMedia) {
      meta.textContent = `· медиа: ${mediaCount} шт.`;
      meta.classList.remove('hidden');
    } else {
      meta.textContent = '· только БД';
      meta.classList.remove('hidden');
    }
  }
}

async function handleDbRollback() {
  if (currentRole !== 'developer' || isBusy) return;
  const hasBackup = Boolean(lastLatestBackup && lastLatestBackup.filename);
  if (!hasBackup) return;

  const dateText = formatDateTime(lastLatestBackup.created_at);
  const mediaCount = Number(lastLatestBackup.media_files_count || 0);
  const hasMedia = Boolean(lastLatestBackup.has_media_backup || mediaCount > 0);
  const confirmMsg = hasMedia
    ? `Восстановить базу данных и ${mediaCount} удалённых медиафайлов из бэкапа от ${dateText}? Все изменения после этого момента будут отменены.`
    : `Восстановить записи SQLite из бэкапа от ${dateText}? Все изменения БД после этого момента будут отменены (резервная копия JPEG для этого бэкапа отсутствует).`;

  const confirmed = await showConfirm(
    confirmMsg,
    'Откат к последнему бэкапу',
    'Откатить',
    'Отмена'
  );
  if (!confirmed) return;

  isBusy = true;
  setActionButtonsDisabled(true);
  setDbError('');
  try {
    const res = await api.rollbackDb();
    invalidateCleanupPreview();
    if (res && res.status) renderDbStatus(res.status);
    updateRollbackButtonState(res ? res.latest_backup : null);
    const restoredMedia = Number(res?.restored_media_files || 0);
    const toastMsg = restoredMedia > 0
      ? `Восстановлены БД и ${restoredMedia} медиафайлов`
      : 'База данных восстановлена из последнего бэкапа';
    showToast(toastMsg, 'success');
    await refreshDbStatus();
    if (typeof onDbChangedCallback === 'function') {
      await onDbChangedCallback({ action: 'rollback', fullReset: false, result: res });
    }
  } catch (err) {
    setDbError(err.message || 'Не удалось откатить базу данных');
  } finally {
    isBusy = false;
    setActionButtonsDisabled(false);
    syncCleanupInputsState();
  }
}

function getCleanupFilterPayload() {
  const filterNight = Boolean(document.getElementById('db-cleanup-filter-night')?.checked);
  const scheduleMode = document.getElementById('db-cleanup-schedule-mode')?.value || 'auto';
  const dayStart = document.getElementById('db-cleanup-day-start')?.value || '08:00';
  const dayEnd = document.getElementById('db-cleanup-day-end')?.value || '22:00';
  const filterDark = Boolean(document.getElementById('db-cleanup-filter-dark')?.checked);
  const brightnessRaw = Number(document.getElementById('db-cleanup-brightness')?.value || 25);
  const keepManual = Boolean(document.getElementById('db-cleanup-keep-manual')?.checked);
  return {
    filter_night: filterNight,
    schedule_mode: scheduleMode,
    day_start: dayStart,
    day_end: dayEnd,
    filter_dark: filterDark,
    brightness_threshold: Number.isFinite(brightnessRaw)
      ? Math.min(200, Math.max(1, brightnessRaw))
      : 25,
    include_manual: !keepManual,
  };
}

function syncCleanupInputsState() {
  const filterNight = Boolean(document.getElementById('db-cleanup-filter-night')?.checked);
  const scheduleMode = document.getElementById('db-cleanup-schedule-mode')?.value || 'auto';
  const timeDisabled = !filterNight || scheduleMode !== 'custom' || isBusy;
  const dayStartInput = document.getElementById('db-cleanup-day-start');
  const dayEndInput = document.getElementById('db-cleanup-day-end');
  if (dayStartInput) dayStartInput.disabled = timeDisabled;
  if (dayEndInput) dayEndInput.disabled = timeDisabled;

  const filterDark = Boolean(document.getElementById('db-cleanup-filter-dark')?.checked);
  const brightInput = document.getElementById('db-cleanup-brightness');
  if (brightInput) brightInput.disabled = !filterDark || isBusy;
  const applyBtn = document.getElementById('db-cleanup-apply-btn');
  if (applyBtn) {
    const count = Number(lastCleanupPreview?.matched_captures || 0);
    applyBtn.disabled = isBusy || count <= 0;
    applyBtn.textContent = count > 0 ? `Удалить найденные (${count})` : 'Удалить найденные';
  }
}

function invalidateCleanupPreview() {
  lastCleanupPreview = null;
  const box = document.getElementById('db-cleanup-preview-box');
  if (box) {
    box.textContent = '';
    box.classList.add('hidden');
  }
  syncCleanupInputsState();
}

function renderCleanupPreview(preview) {
  const box = document.getElementById('db-cleanup-preview-box');
  if (!box) return;
  box.textContent = '';
  if (!preview) {
    box.classList.add('hidden');
    return;
  }

  const matched = Number(preview.matched_captures || 0);
  const summaryLine = document.createElement('div');
  summaryLine.className = 'db-cleanup-summary-line';
  if (matched === 0) {
    summaryLine.textContent = `Подходящих кадров не найдено (проверено: ${preview.total_scanned || 0}).`;
  } else {
    const byReason = preview.by_reason || {};
    summaryLine.textContent =
      `Найдено: ${matched} снимк., ${preview.matched_measurements || 0} замеров, ` +
      `${preview.matched_media_files || 0} файлов (${formatBytes(preview.matched_media_bytes)}). ` +
      `По расписанию: ${byReason.night || 0}, по яркости: ${byReason.dark || 0}, оба: ${byReason.night_and_dark || 0}.`;
  }
  box.appendChild(summaryLine);

  if (matched > 0 && preview.earliest_at && preview.latest_at) {
    const rangeLine = document.createElement('div');
    rangeLine.className = 'db-cleanup-range';
    rangeLine.textContent = `Период: ${formatDateTime(preview.earliest_at)} — ${formatDateTime(preview.latest_at)}`;
    box.appendChild(rangeLine);
  }

  const samples = Array.isArray(preview.samples) ? preview.samples : [];
  if (samples.length > 0) {
    const list = document.createElement('ul');
    list.className = 'db-cleanup-samples';
    samples.forEach((s) => {
      const li = document.createElement('li');
      const reasonText =
        s.reason === 'night_and_dark'
          ? 'ночь+тёмный'
          : s.reason === 'night'
            ? `ночь (${s.window})`
            : `яркость ${s.brightness}`;
      const manualTag = s.is_manual ? ' [ручной]' : '';
      li.textContent = `${s.installation_name} · ${s.captured_at_local}${manualTag} · ${reasonText}`;
      list.appendChild(li);
    });
    box.appendChild(list);
  }

  box.classList.remove('hidden');
}

async function handleCleanupPreview() {
  if (currentRole !== 'developer' || isBusy) return;
  isBusy = true;
  setDbError('');
  setActionButtonsDisabled(true);
  try {
    const res = await api.previewCleanupCaptures(getCleanupFilterPayload());
    lastCleanupPreview = res;
    renderCleanupPreview(res);
  } catch (err) {
    invalidateCleanupPreview();
    setDbError(err.message || 'Не удалось построить предпросмотр очистки');
  } finally {
    isBusy = false;
    setActionButtonsDisabled(false);
    syncCleanupInputsState();
  }
}

async function handleCleanupApply() {
  if (currentRole !== 'developer' || isBusy || !lastCleanupPreview) return;
  const count = Number(lastCleanupPreview.matched_captures || 0);
  if (count <= 0) return;

  const confirmed = await showConfirm(
    `Удалить ${count} снимк. (${formatBytes(lastCleanupPreview.matched_media_bytes)}) и связанные замеры? Перед удалением будет создана резервная копия SQLite.`,
    'Очистка ночных / тёмных кадров',
    `Удалить (${count})`,
    'Отмена'
  );
  if (!confirmed) return;

  isBusy = true;
  setDbError('');
  setActionButtonsDisabled(true);
  try {
    const payload = {
      ...getCleanupFilterPayload(),
      capture_ids: Array.isArray(lastCleanupPreview.capture_ids)
        ? lastCleanupPreview.capture_ids
        : undefined,
    };
    const res = await api.cleanupCaptures(payload);
    invalidateCleanupPreview();
    if (res && res.stats) {
      renderDbStatus(res);
    } else {
      await refreshDbStatus();
    }
    const delCaps = res?.deleted?.captures ?? count;
    const bakHint = res?.backup_path ? ' · бэкап создан' : '';
    showToast(`Удалено снимков: ${delCaps}${bakHint}`);
    if (typeof onDbChangedCallback === 'function') {
      await onDbChangedCallback({ action: 'cleanup_captures', fullReset: false, result: res });
    }
  } catch (err) {
    setDbError(err.message || 'Ошибка очистки ночных / тёмных кадров');
  } finally {
    isBusy = false;
    setActionButtonsDisabled(false);
    syncCleanupInputsState();
  }
}

export async function refreshDbStatus() {
  if (currentRole !== 'developer') return;
  setDbError('');
  const refreshBtn = document.getElementById('db-refresh-btn');
  if (refreshBtn) refreshBtn.disabled = true;
  try {
    const status = await api.getDbStatus();
    renderDbStatus(status);
    updateRollbackButtonState(status ? status.latest_backup : null);
  } catch (err) {
    setDbError(err.message || 'Не удалось загрузить статистику БД');
  } finally {
    if (refreshBtn && !isBusy) refreshBtn.disabled = false;
  }
}

export async function openDbMaintenanceModal() {
  if (currentRole !== 'developer') return;
  const modalCtrl = getDbModalCtrl();
  if (!modalCtrl.getElement()) return;
  setDbError('');
  modalCtrl.open();
  await refreshDbStatus();
}

export function closeDbMaintenanceModal() {
  getDbModalCtrl().close();
}

async function handleDbAction(action) {
  if (currentRole !== 'developer' || isBusy) return;
  const meta = DB_ACTIONS[action];
  if (!meta) return;

  const confirmed = await showConfirm(meta.confirmMessage, meta.title, meta.confirmBtn, 'Отмена');
  if (!confirmed) return;

  isBusy = true;
  setDbError('');
  setActionButtonsDisabled(true);

  try {
    const res = await api.runDbMaintenance(action);
    const isFullReset = action === 'full_reset';
    if (!isFullReset) {
      if (res && res.stats) {
        renderDbStatus(res);
      } else if (res && res.status_after) {
        renderDbStatus(res.status_after);
      } else {
        await refreshDbStatus();
      }
    }

    showToast(meta.successToast);

    if (typeof onDbChangedCallback === 'function') {
      await onDbChangedCallback({ action, fullReset: isFullReset, result: res });
    }
  } catch (err) {
    setDbError(err.message || 'Ошибка выполнения операции с БД');
  } finally {
    isBusy = false;
    setActionButtonsDisabled(false);
  }
}

export function initDbMaintenance() {
  const btnOpen = document.getElementById('btn-db-menu');
  const refreshBtn = document.getElementById('db-refresh-btn');
  const modal = document.getElementById('modal-db-maintenance');

  getDbModalCtrl().bind();

  if (btnOpen) {
    btnOpen.addEventListener('click', openDbMaintenanceModal);
  }
  if (refreshBtn) {
    refreshBtn.addEventListener('click', refreshDbStatus);
  }
  if (modal) {
    modal.querySelectorAll('[data-db-action]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const action = btn.dataset.dbAction;
        if (action) handleDbAction(action);
      });
    });
  }

  const cleanupToggleBtn = document.getElementById('db-cleanup-toggle');
  const cleanupPanel = document.getElementById('db-cleanup-panel');
  const cleanupBody = document.getElementById('db-cleanup-body');
  if (cleanupToggleBtn && cleanupPanel && cleanupBody) {
    cleanupToggleBtn.addEventListener('click', () => {
      const isOpen = cleanupPanel.classList.toggle('is-open');
      cleanupBody.classList.toggle('hidden', !isOpen);
      cleanupToggleBtn.setAttribute('aria-expanded', String(isOpen));
    });
  }

  const cleanupPreviewBtn = document.getElementById('db-cleanup-preview-btn');
  const cleanupApplyBtn = document.getElementById('db-cleanup-apply-btn');
  const rollbackBtn = document.getElementById('db-rollback-btn');
  if (rollbackBtn) rollbackBtn.addEventListener('click', handleDbRollback);
  if (cleanupPreviewBtn) cleanupPreviewBtn.addEventListener('click', handleCleanupPreview);
  if (cleanupApplyBtn) cleanupApplyBtn.addEventListener('click', handleCleanupApply);
  [
    'db-cleanup-filter-night',
    'db-cleanup-schedule-mode',
    'db-cleanup-day-start',
    'db-cleanup-day-end',
    'db-cleanup-filter-dark',
    'db-cleanup-brightness',
    'db-cleanup-keep-manual',
  ].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.addEventListener('change', () => {
        invalidateCleanupPreview();
        syncCleanupInputsState();
      });
      if (el.type === 'number' || el.type === 'time') {
        el.addEventListener('input', () => {
          invalidateCleanupPreview();
          syncCleanupInputsState();
        });
      }
    }
  });
  syncCleanupInputsState();
}
