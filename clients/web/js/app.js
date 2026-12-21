// clients/web/js/app.js
// Главная точка входа Web SPA GrowVision

import { api, setUnauthorizedHandler } from './api.js';
import { initNumericSteppers } from './components/numeric_stepper.js';
import { PollingCoordinator, pollingCoordinator } from './components/polling.js';
import {
  initAuth,
  openLoginModal,
  setAuthSuccessHandler,
  updateBotLinks,
} from './auth.js';
import {
  closeProfileModal,
  closeSessionsModal,
  initProfile,
  openProfileModal,
  setProfileUpdatedHandler,
  setProfileUser,
  setSelfSessionTerminatedHandler,
} from './profile.js';
import { initDialogs, showConfirm, showError, showToast } from './dialogs.js';
import {
  closeGalleryModal,
  initGallery,
  openGalleryModal,
  setGalleryChangedHandler,
  setGalleryRole,
} from './gallery.js';
import {
  closeTestSnapModal,
  initTestSnap,
  openTestSnapModal,
  setTestSnapRole,
} from './test_snap.js';
import { closeRpiModal, initRpiSetup, openRpiModal, updateRpiRole } from './rpi_setup.js';
import {
  closeClimateModal,
  initClimate,
  openClimateModal,
  updateClimateRole,
} from './climate.js';
import {
  closeLightControlModal,
  initLightControl,
  openLightControlModal,
  setLightChangedHandler,
  updateLightRole,
} from './light_control.js';
import {
  initCameras,
  updateCamerasRole,
  openCamerasModal,
  openLiveModal,
  closeCamerasModal,
  closeLiveModal,
  setCamerasChangedHandler,
  setLiveProfileSavedHandler,
} from './cameras.js';
import {
  closeDbMaintenanceModal,
  initDbMaintenance,
  openDbMaintenanceModal,
  setDbChangedHandler,
  updateDbMaintenanceRole,
} from './db_maintenance.js';
import {
  initUnits,
  loadAndRenderUnits,
  setUnitActionHandlers,
  updateUnitsRole,
} from './units.js';
import {
  closeUnitEditorModal,
  initUnitEditor,
  openUnitCreateModal,
  openUnitEditModal,
  setUnitEditorRole,
  setUnitSavedHandler,
} from './unit_editor.js';

let currentUser = null; // { authenticated: bool, role: 'guest'|'biologist'|'developer', login: string|null }
const BACKGROUND_POLL_TASK = 'app-background-sync';

// Обновление отображения роли, имени и кнопок в шапке
function updateHeaderUi() {
  const roleBadge = document.getElementById('header-role-badge');
  const userNameEl = document.getElementById('header-user-name');
  const loginBtn = document.getElementById('header-btn-login');
  const logoutBtn = document.getElementById('header-btn-logout');
  const logoutConfirm = document.getElementById('header-logout-confirm');
  const devSlot = document.getElementById('header-dev-slot');

  const role = currentUser ? currentUser.role : 'guest';
  const name = currentUser && currentUser.login ? currentUser.login : '';

  // Бейдж роли
  if (roleBadge) {
    roleBadge.className = `role-badge role-${role}`;
    if (role === 'developer') {
      roleBadge.textContent = 'Разработчик';
    } else if (role === 'biologist') {
      roleBadge.textContent = 'Биолог';
    } else {
      roleBadge.textContent = 'Гость';
    }
  }

// Имя пользователя
  if (userNameEl) {
    userNameEl.textContent = name;
    userNameEl.classList.toggle('hidden', !name || role === 'guest');
  }

  // Кнопки Вход / Выход
  if (loginBtn) {
    loginBtn.classList.toggle('hidden', role !== 'guest');
  }
  if (logoutBtn) {
    logoutBtn.classList.toggle('hidden', role === 'guest');
  }
  if (logoutConfirm) {
    logoutConfirm.classList.add('hidden');
  }

  // Слот для разработчика
  if (devSlot) {
    devSlot.classList.toggle('hidden', role !== 'developer');
  }

  // Пункты мобильного бургер-меню строго по роли
  const isAuth = role === 'biologist' || role === 'developer';
  const isDev = role === 'developer';

  const mobileProfileBtn = document.getElementById('mobile-nav-profile');
  if (mobileProfileBtn) {
    mobileProfileBtn.classList.toggle('hidden', !isAuth);
    const nameSpan = document.getElementById('mobile-nav-profile-name');
    if (nameSpan) {
      nameSpan.textContent = name ? `Профиль (${name})` : 'Профиль';
    }
  }
  const mobileLightBtn = document.getElementById('mobile-nav-light');
  if (mobileLightBtn) mobileLightBtn.classList.toggle('hidden', !isAuth);

  const mobileClimateBtn = document.getElementById('mobile-nav-climate');
  if (mobileClimateBtn) mobileClimateBtn.classList.toggle('hidden', !isAuth);

  const mobileCamerasBtn = document.getElementById('mobile-nav-cameras');
  if (mobileCamerasBtn) mobileCamerasBtn.classList.toggle('hidden', !isAuth);

  const mobileRpiBtn = document.getElementById('mobile-nav-rpi');
  if (mobileRpiBtn) mobileRpiBtn.classList.toggle('hidden', !isDev);

  const mobileDbBtn = document.getElementById('mobile-nav-db');
  if (mobileDbBtn) mobileDbBtn.classList.toggle('hidden', !isDev);

  const mobileLoginBtn = document.getElementById('mobile-nav-login');
  if (mobileLoginBtn) mobileLoginBtn.classList.toggle('hidden', isAuth);

  const mobileLogoutBtn = document.getElementById('mobile-nav-logout');
  if (mobileLogoutBtn) mobileLogoutBtn.classList.toggle('hidden', !isAuth);
}

function closeMobileNav() {
  const drawer = document.getElementById('mobile-nav-drawer');
  const burgerBtn = document.getElementById('header-burger-btn');
  if (drawer) drawer.classList.add('hidden');
  if (burgerBtn) burgerBtn.setAttribute('aria-expanded', 'false');
}

function toggleMobileNav() {
  const drawer = document.getElementById('mobile-nav-drawer');
  const burgerBtn = document.getElementById('header-burger-btn');
  if (!drawer) return;
  const willOpen = drawer.classList.contains('hidden');
  drawer.classList.toggle('hidden', !willOpen);
  if (burgerBtn) {
    burgerBtn.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
  }
}

// Применение роли ко всем компонентам
function applyRole(role) {
  updateUnitsRole(role);
  setUnitEditorRole(role);
  setGalleryRole(role);
  setTestSnapRole(role);
  updateRpiRole(role);
  updateDbMaintenanceRole(role);
  updateLightRole(role);
  updateCamerasRole(role);
  updateClimateRole(role);
  setProfileUser(currentUser);
  updateHeaderUi();
}

function closeAllModals() {
  closeMobileNav();
  closeGalleryModal();
  closeTestSnapModal();
  closeCamerasModal();
  closeLiveModal();
  closeUnitEditorModal();
  closeLightControlModal();
  closeRpiModal();
  closeDbMaintenanceModal();
  closeProfileModal();
  closeSessionsModal();
  closeClimateModal();
}

// Показ компактного inline-подтверждения выхода в шапке
function showLogoutConfirm() {
  const confirmBox = document.getElementById('header-logout-confirm');
  const logoutBtn = document.getElementById('header-btn-logout');
  if (confirmBox) confirmBox.classList.remove('hidden');
  if (logoutBtn) logoutBtn.classList.add('hidden');
}

function hideLogoutConfirm() {
  const confirmBox = document.getElementById('header-logout-confirm');
  const logoutBtn = document.getElementById('header-btn-logout');
  if (confirmBox) confirmBox.classList.add('hidden');
  if (logoutBtn && currentUser && currentUser.role !== 'guest') {
    logoutBtn.classList.remove('hidden');
  }
}

// Обработка подтверждённого выхода из системы
async function performLogout() {
  hideLogoutConfirm();
  try {
    await api.logout();
    currentUser = { authenticated: false, role: 'guest', login: null };
    applyRole('guest');
    closeAllModals();
    await loadAndRenderUnits();
    showToast('Вы вышли из системы');
  } catch (err) {
    showError(err.message, 'Ошибка выхода');
  }
}

// Обработка потери сессии (HTTP 401)
function handleSessionExpired() {
  if (currentUser && currentUser.role !== 'guest') {
    currentUser = { authenticated: false, role: 'guest', login: null };
    applyRole('guest');
    closeAllModals();
    loadAndRenderUnits();
    showError('Сессия завершена. Войдите снова.', 'Сессия');
  }
}

// Обработка принудительного завершения собственного сеанса из «Активных сессий»
async function handleSelfSessionTerminated() {
  try {
    await api.logout();
  } catch (_) {
    // Игнорируем ошибку, если сервер уже деактивировал сессию
  }
  currentUser = { authenticated: false, role: 'guest', login: null };
  applyRole('guest');
  closeAllModals();
  await loadAndRenderUnits();
  openLoginModal();
  showToast('Текущий сеанс завершён. Войдите снова.');
}

// Загрузка версии сервера для подвала и ссылки на бота
async function loadFooterVersion() {
  const footerEl = document.getElementById('footer-version');

  try {
    const v = await api.getVersion();
    if (v && v.server_version) {
      if (footerEl) {
        const cleanVersion = String(v.server_version)
          .trim()
          .replace(/^v/i, '')
          .replace(/-[0-9a-f]{7,40}$/i, '');
        footerEl.textContent = `GrowVision v${cleanVersion}`;
        footerEl.classList.remove('hidden');
        const sepEl = document.getElementById('footer-sep');
        if (sepEl) sepEl.classList.remove('hidden');
      }
    }
    if (v && v.bot_username) {
      updateBotLinks(v.bot_username);
    }
  } catch (_) {
    if (footerEl) footerEl.classList.add('hidden');
  }
}

// Первоначальная проверка сессии
async function initSession() {
  try {
    const me = await api.getMe();
    if (me && me.authenticated) {
      currentUser = me;
      if (me.bot_username) {
        updateBotLinks(me.bot_username);
      }
    } else {
      currentUser = { authenticated: false, role: 'guest', login: null };
      if (me && me.bot_username) {
        updateBotLinks(me.bot_username);
      }
    }
  } catch (_) {
    currentUser = { authenticated: false, role: 'guest', login: null };
  }
  applyRole(currentUser.role);
}

// Фоновый опрос каждые 5 с через PollingCoordinator (с паузой при открытых модалках и скрытой вкладке)
async function pollBackground() {
  if (document.hidden) return;

  // 1. Проверка сессии
  try {
    const me = await api.getMe();
    if (me) {
      if (me.bot_username) {
        updateBotLinks(me.bot_username);
      }
      const wasAuth = currentUser && currentUser.authenticated;
      const wasRole = currentUser && currentUser.role;
      const wasLogin = currentUser && currentUser.login;
      if (
        me.authenticated !== wasAuth ||
        (me.authenticated && (me.role !== wasRole || me.login !== wasLogin))
      ) {
        currentUser = me.authenticated ? me : { authenticated: false, role: 'guest', login: null };
        applyRole(currentUser.role);
      } else if (me.authenticated) {
        currentUser = { ...currentUser, ...me };
        setProfileUser(currentUser);
      }
    }
  } catch (_) {
    // Сетевая ошибка отрабатывается в api.js
  }

  // 2. Список активных установок
  try {
    await loadAndRenderUnits();
  } catch (_) {}
}

function startBackgroundPolling() {
  pollingCoordinator.register(BACKGROUND_POLL_TASK, pollBackground, 5000, {
    pauseWhenModalOpen: true,
    pauseWhenHidden: true,
    runOnResume: true,
  });
  pollingCoordinator.start(BACKGROUND_POLL_TASK);
}

// Запуск приложения
async function bootstrap() {
  initDialogs();
  initAuth();
  initProfile();
  initUnits();
  initUnitEditor();
  initGallery();
  setGalleryChangedHandler(async () => {
    await loadAndRenderUnits({ bustCache: true });
  });
  initTestSnap();
  initRpiSetup();
  initDbMaintenance();
  setDbChangedHandler(async ({ fullReset }) => {
    if (fullReset) {
      currentUser = { authenticated: false, role: 'guest', login: null };
      applyRole('guest');
      closeAllModals();
      await initSession();
      await loadAndRenderUnits({ bustCache: true });
      return;
    }
    await loadAndRenderUnits({ bustCache: true });
  });
  initLightControl();
  setLightChangedHandler(async () => {
    await loadAndRenderUnits({ bustCache: true });
  });
  initCameras();
  initClimate();
  setUnitSavedHandler(async () => {
    await loadAndRenderUnits({ bustCache: true });
  });
  setCamerasChangedHandler(async () => {
    await loadAndRenderUnits();
  });
  setLiveProfileSavedHandler(async (scope) => {
    if (scope === 'all_gallery') {
      await loadAndRenderUnits();
    }
  });

  setUnauthorizedHandler(handleSessionExpired);

  setProfileUpdatedHandler((updatedUser) => {
    if (updatedUser && currentUser && currentUser.authenticated) {
      currentUser = { ...currentUser, ...updatedUser };
      updateHeaderUi();
    }
  });
  setSelfSessionTerminatedHandler(handleSelfSessionTerminated);

  setAuthSuccessHandler(async (res) => {
    currentUser = {
      authenticated: true,
      role: res.role,
      login: res.login,
    };
    applyRole(res.role);
    await initSession();
    await loadAndRenderUnits();
  });

  setUnitActionHandlers({
    onOpenGallery: (unit) => openGalleryModal(unit),
    onOpenTestSnap: (unit) => openTestSnapModal(unit),
    onOpenLive: (unit) => {
      if (unit.cameras && unit.cameras.length > 0) {
        openLiveModal(unit.cameras[0]);
      }
    },
    onCreateUnit: () => openUnitCreateModal(),
    onEditUnit: (unit) => openUnitEditModal(unit),
  });

  const logoutBtn = document.getElementById('header-btn-logout');
  if (logoutBtn) {
    logoutBtn.addEventListener('click', showLogoutConfirm);
  }

  const confirmYesBtn = document.getElementById('header-logout-confirm-yes');
  if (confirmYesBtn) {
    confirmYesBtn.addEventListener('click', performLogout);
  }

  const confirmNoBtn = document.getElementById('header-logout-confirm-no');
  if (confirmNoBtn) {
    confirmNoBtn.addEventListener('click', hideLogoutConfirm);
  }

  initMobileNav();

  await initSession();
  await loadAndRenderUnits();
  await loadFooterVersion();

  startBackgroundPolling();
}

function initMobileNav() {
  const burgerBtn = document.getElementById('header-burger-btn');
  const drawer = document.getElementById('mobile-nav-drawer');

  if (burgerBtn) {
    burgerBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      toggleMobileNav();
    });
  }

  const bindNavAction = (id, handler) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener('click', () => {
      closeMobileNav();
      handler();
    });
  };

  bindNavAction('mobile-nav-profile', () => openProfileModal());
  bindNavAction('mobile-nav-light', () => openLightControlModal());
  bindNavAction('mobile-nav-climate', () => openClimateModal());
  bindNavAction('mobile-nav-cameras', () => openCamerasModal({ scan: true }));
  bindNavAction('mobile-nav-rpi', () => openRpiModal());
  bindNavAction('mobile-nav-db', () => openDbMaintenanceModal());
  bindNavAction('mobile-nav-login', () => openLoginModal());
  bindNavAction('mobile-nav-logout', async () => {
    const confirmed = await showConfirm(
      'Выйти из системы? Для повторного входа потребуется пароль или инвайт-код.',
      'Выход из системы',
      'Выйти',
      'Отмена'
    );
    if (confirmed) {
      await performLogout();
    }
  });

  document.addEventListener('click', (e) => {
    if (!drawer || drawer.classList.contains('hidden')) return;
    const header = document.querySelector('.app-header');
    if (header && !header.contains(e.target)) {
      closeMobileNav();
    }
  });

  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && drawer && !drawer.classList.contains('hidden')) {
      closeMobileNav();
    }
  });
}

window.addEventListener('DOMContentLoaded', () => {
  initNumericSteppers();
  bootstrap();
});

export { PollingCoordinator, pollingCoordinator };
