// clients/web/js/auth.js
// Единое двухшаговое модальное окно «Вход / Регистрация» через ВКонтакте

import { api } from './api.js';
import { Modal, showToast } from './dialogs.js';

let authSuccessCallback = null;
let loginModalCtrl = null;
let pendingRegistration = null; // { vk, access_code, vk_handle, vk_url, role }

const EYE_OPEN_SVG = `<svg class="icon-svg icon-eye" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2">
  <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/>
  <circle cx="12" cy="12" r="3"/>
</svg>`;

const EYE_OFF_SVG = `<svg class="icon-svg icon-eye-off" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2">
  <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/>
  <line x1="1" y1="1" x2="23" y2="23"/>
</svg>`;

export function setAuthSuccessHandler(fn) {
  authSuccessCallback = fn;
}

export function updateBotLinks(_botUsername) {
  // Оставлено для обратной совместимости с app.js.
}

function setInlineError(elementId, msg) {
  const el = document.getElementById(elementId);
  if (!el) return;
  if (msg) {
    el.textContent = msg;
    el.classList.remove('hidden');
  } else {
    el.textContent = '';
    el.classList.add('hidden');
  }
}

function resetPasswordToggle() {
  const pwdInput = document.getElementById('login-password');
  const toggleBtn = document.getElementById('login-password-toggle');
  if (pwdInput) {
    pwdInput.type = 'password';
  }
  if (toggleBtn) {
    toggleBtn.classList.remove('active');
    toggleBtn.setAttribute('aria-pressed', 'false');
    toggleBtn.innerHTML = EYE_OPEN_SVG;
  }
}

function setAuthStep(step) {
  const step1 = document.getElementById('login-step-1');
  const step2 = document.getElementById('login-step-2');
  const titleEl = document.getElementById('login-modal-title');

  if (step === 2) {
    if (step1) step1.classList.add('hidden');
    if (step2) step2.classList.remove('hidden');
    if (titleEl) titleEl.textContent = 'Завершение регистрации';
  } else {
    if (step2) step2.classList.add('hidden');
    if (step1) step1.classList.remove('hidden');
    if (titleEl) titleEl.textContent = 'Вход / Регистрация';
  }
}

function getLoginModalCtrl() {
  if (!loginModalCtrl) {
    loginModalCtrl = new Modal('modal-login', {
      closeBtn: 'modal-login-close',
      onClose: () => {
        pendingRegistration = null;
        setInlineError('login-form-error', '');
        setInlineError('reg-form-error', '');
        setAuthStep(1);
        resetPasswordToggle();
      },
    });
  }
  return loginModalCtrl;
}

export function openLoginModal() {
  const modalCtrl = getLoginModalCtrl();
  const modal = modalCtrl.getElement();
  if (!modal) return;

  pendingRegistration = null;
  const loginForm = document.getElementById('login-form');
  const regForm = document.getElementById('register-complete-form');
  if (loginForm) loginForm.reset();
  if (regForm) regForm.reset();

  setInlineError('login-form-error', '');
  setInlineError('reg-form-error', '');
  const fnInput = document.getElementById('reg-first-name');
  const lnInput = document.getElementById('reg-last-name');
  const nameHint = document.getElementById('reg-name-hint');
  if (fnInput) {
    fnInput.disabled = false;
    fnInput.readOnly = false;
  }
  if (lnInput) {
    lnInput.disabled = false;
    lnInput.readOnly = false;
  }
  if (nameHint) {
    nameHint.textContent = '';
  }
  resetPasswordToggle();
  setAuthStep(1);

  modalCtrl.open();

  const vkInput = document.getElementById('login-vk');
  if (vkInput) {
    setTimeout(() => vkInput.focus(), 50);
  }
}

export function closeLoginModal() {
  getLoginModalCtrl().close();
}

function togglePasswordVisibility(inputEl, btnEl) {
  if (!inputEl) return;
  const showPlain = inputEl.type === 'password';
  inputEl.type = showPlain ? 'text' : 'password';
  if (btnEl) {
    btnEl.classList.toggle('active', showPlain);
    btnEl.setAttribute('aria-pressed', showPlain ? 'true' : 'false');
    btnEl.innerHTML = showPlain ? EYE_OFF_SVG : EYE_OPEN_SVG;
  }
}

function formatRoleTitle(role) {
  if (role === 'developer') return 'Разработчик';
  if (role === 'biologist') return 'Биолог';
  return role || '';
}

async function handleContinueSubmit(e) {
  if (e) e.preventDefault();
  setInlineError('login-form-error', '');

  const vkInput = document.getElementById('login-vk');
  const pwdInput = document.getElementById('login-password');
  const btn = document.getElementById('login-submit-btn');

  const vk = vkInput ? vkInput.value.trim() : '';
  const accessCode = pwdInput ? pwdInput.value.trim() : '';

  if (!accessCode) {
    setInlineError('login-form-error', 'Укажите пароль доступа или одноразовый код');
    return;
  }

  if (btn) btn.disabled = true;
  try {
    const res = await api.webContinue({ vk: vk || null, access_code: accessCode });
    if (res && res.status === 'needs_registration') {
      pendingRegistration = {
        vk: vk || null,
        access_code: accessCode,
        vk_handle: res.vk_handle || '',
        vk_url: res.vk_url || '',
        role: res.role || 'biologist',
      };

      const vkLink = document.getElementById('reg-vk-link');
      const roleHint = document.getElementById('reg-role-hint');
      const nameHint = document.getElementById('reg-name-hint');
      const fnInput = document.getElementById('reg-first-name');
      const lnInput = document.getElementById('reg-last-name');

      if (vkLink) {
        if (pendingRegistration.vk_handle && pendingRegistration.vk_url) {
          vkLink.textContent = pendingRegistration.vk_handle;
          vkLink.setAttribute('href', pendingRegistration.vk_url);
          vkLink.setAttribute('target', '_blank');
          vkLink.setAttribute('rel', 'noopener noreferrer');
          vkLink.className = 'profile-tg-link';
        } else {
          vkLink.textContent = 'Контакт не указан';
          vkLink.removeAttribute('href');
          vkLink.removeAttribute('target');
          vkLink.removeAttribute('rel');
          vkLink.className = 'reg-vk-none';
        }
      }
      if (roleHint) {
        roleHint.textContent = formatRoleTitle(pendingRegistration.role);
      }
      if (fnInput) {
        fnInput.disabled = false;
        fnInput.readOnly = false;
        fnInput.value = '';
      }
      if (lnInput) {
        lnInput.disabled = false;
        lnInput.readOnly = false;
        lnInput.value = '';
      }
      if (nameHint) {
        nameHint.textContent = 'Введите ваши Имя и Фамилию';
      }

      setInlineError('reg-form-error', '');
      setAuthStep(2);
      if (fnInput) {
        setTimeout(() => fnInput.focus(), 50);
      }
      return;
    }

    closeLoginModal();
    showToast(`Успешный вход: ${(res && res.login) || (res && res.vk_handle) || 'пользователь'}`);
    if (typeof authSuccessCallback === 'function') {
      authSuccessCallback(res);
    }
  } catch (err) {
    setInlineError('login-form-error', err.message || 'Ошибка входа');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function handleRegisterCompleteSubmit(e) {
  if (e) e.preventDefault();
  setInlineError('reg-form-error', '');

  if (!pendingRegistration) {
    setAuthStep(1);
    return;
  }

  const fnInput = document.getElementById('reg-first-name');
  const lnInput = document.getElementById('reg-last-name');
  const btn = document.getElementById('reg-submit-btn');

  const firstName = fnInput ? fnInput.value.trim() : '';
  const lastName = lnInput ? lnInput.value.trim() : '';

  if (!firstName) {
    setInlineError('reg-form-error', 'Введите ваше Имя');
    return;
  }

  const fullName = [firstName, lastName].filter(Boolean).join(' ');
  if (fullName.length > 64) {
    setInlineError('reg-form-error', 'Имя и фамилия не должны превышать 64 символа');
    return;
  }

  if (btn) btn.disabled = true;
  try {
    const res = await api.registerComplete({
      vk: pendingRegistration.vk || null,
      first_name: firstName,
      last_name: lastName || null,
      full_name: fullName,
      access_code: pendingRegistration.access_code,
    });

    closeLoginModal();
    showToast(`Добро пожаловать, ${(res && res.login) || fullName}!`);
    if (typeof authSuccessCallback === 'function') {
      authSuccessCallback(res);
    }
  } catch (err) {
    setInlineError('reg-form-error', err.message || 'Ошибка завершения регистрации');
  } finally {
    if (btn) btn.disabled = false;
  }
}

export function initAuth() {
  const headerLoginBtn = document.getElementById('header-btn-login');
  if (headerLoginBtn) {
    headerLoginBtn.addEventListener('click', openLoginModal);
  }

  getLoginModalCtrl().bind();

  const loginForm = document.getElementById('login-form');
  if (loginForm) {
    loginForm.addEventListener('submit', handleContinueSubmit);
  }

  const registerCompleteForm = document.getElementById('register-complete-form');
  if (registerCompleteForm) {
    registerCompleteForm.addEventListener('submit', handleRegisterCompleteSubmit);
  }

  const backBtn = document.getElementById('reg-back-btn');
  if (backBtn) {
    backBtn.addEventListener('click', () => {
      setInlineError('reg-form-error', '');
      setAuthStep(1);
    });
  }

  const toggleLoginPwd = document.getElementById('login-password-toggle');
  const loginPwdInput = document.getElementById('login-password');
  if (toggleLoginPwd && loginPwdInput) {
    toggleLoginPwd.addEventListener('click', () =>
      togglePasswordVisibility(loginPwdInput, toggleLoginPwd)
    );
  }
}
