// clients/web/js/db_maintenance.js
// Модальное окно управления базой данных и медиафайлами (только для разработчика)

import { api } from './api.js';
import { Modal, showConfirm, showToast } from './dialogs.js';

let currentRole = 'guest';
let dbModalCtrl = null;
let onDbChangedCallback = null;
let isBusy = false;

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
}

function setActionButtonsDisabled(disabled) {
  const modal = document.getElementById('modal-db-maintenance');
  if (!modal) return;
  modal.querySelectorAll('[data-db-action]').forEach((btn) => {
    btn.disabled = Boolean(disabled);
  });
  const refreshBtn = document.getElementById('db-refresh-btn');
  if (refreshBtn) refreshBtn.disabled = Boolean(disabled);
}

export async function refreshDbStatus() {
  if (currentRole !== 'developer') return;
  setDbError('');
  const refreshBtn = document.getElementById('db-refresh-btn');
  if (refreshBtn) refreshBtn.disabled = true;
  try {
    const status = await api.getDbStatus();
    renderDbStatus(status);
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
}
