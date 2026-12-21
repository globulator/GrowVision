// clients/web/js/components/numeric_stepper.js
// Универсальный компонент числового ввода: скрытые нативные стрелки + круглые кнопки «−» и «+»

const COMPACT_CLASSES = [
  'duration-input',
  'relabel-count-input',
  'relabel-aruco-size-input',
  'light-delay-input',
  'db-cleanup-num',
];

const enhancedInputs = new WeakSet();
let observerStarted = false;

function getDecimalPlaces(stepVal) {
  if (!Number.isFinite(stepVal) || stepVal <= 0) return 0;
  const s = String(stepVal).toLowerCase();
  if (s.includes('e-')) {
    const exp = parseInt(s.split('e-')[1], 10);
    return Number.isFinite(exp) ? exp : 0;
  }
  const dot = s.indexOf('.');
  return dot >= 0 ? s.length - dot - 1 : 0;
}

function parseBound(raw) {
  if (raw === null || raw === undefined || raw === '') return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
}

function getStep(input) {
  const raw = input.getAttribute('step');
  if (!raw || raw === 'any') return 1;
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 ? n : 1;
}

function formatRounded(value, decimals) {
  if (!Number.isFinite(value)) return '';
  if (decimals <= 0) return String(Math.round(value));
  return String(Number(value.toFixed(decimals)));
}

function stepInputValue(input, direction) {
  if (input.disabled || input.readOnly) return;
  const step = getStep(input);
  const decimals = Math.max(getDecimalPlaces(step), getDecimalPlaces(parseBound(input.value) ?? 0));
  const min = parseBound(input.getAttribute('min'));
  const max = parseBound(input.getAttribute('max'));
  const rawStr = (input.value || '').trim();
  const hasVal = rawStr !== '' && Number.isFinite(Number(rawStr));

  let next;
  if (!hasVal) {
    if (direction > 0) {
      if (min !== null && min > 0) next = min;
      else next = min !== null ? min + step : step;
    } else {
      next = min !== null ? min : 0;
    }
  } else {
    next = Number(rawStr) + direction * step;
  }

  if (min !== null && next < min) next = min;
  if (max !== null && next > max) next = max;

  input.value = formatRounded(next, decimals);
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.dispatchEvent(new Event('change', { bubbles: true }));
}

function isCompactInput(input) {
  if (input.dataset.stepper === 'compact') return true;
  if (input.dataset.stepper === 'block') return false;
  return COMPACT_CLASSES.some((cls) => input.classList.contains(cls));
}

function syncStepperState(input, wrapper, decBtn, incBtn) {
  const isDisabled = Boolean(input.disabled || input.readOnly);
  const min = parseBound(input.getAttribute('min'));
  const max = parseBound(input.getAttribute('max'));
  const rawStr = (input.value || '').trim();
  const hasVal = rawStr !== '' && Number.isFinite(Number(rawStr));
  const val = hasVal ? Number(rawStr) : null;

  const atMin = hasVal && min !== null && val <= min + 1e-9;
  const atMax = hasVal && max !== null && val >= max - 1e-9;

  decBtn.disabled = isDisabled || atMin;
  incBtn.disabled = isDisabled || atMax;
  wrapper.classList.toggle('is-disabled', isDisabled);
}

export function upgradeNumericInput(input) {
  if (!(input instanceof HTMLInputElement)) return null;
  if (input.type !== 'number') return null;
  if (input.dataset.noStepper === 'true') return null;
  if (enhancedInputs.has(input) || input.dataset.stepperEnhanced === '1') return null;
  if (!input.parentNode) return null;

  enhancedInputs.add(input);
  input.dataset.stepperEnhanced = '1';

  const wrapper = document.createElement('div');
  const compact = isCompactInput(input);
  wrapper.className = `numeric-stepper ${compact ? 'numeric-stepper--compact' : 'numeric-stepper--block'}`;

  const decBtn = document.createElement('button');
  decBtn.type = 'button';
  decBtn.className = 'numeric-stepper-btn numeric-stepper-dec';
  decBtn.textContent = '−';
  decBtn.setAttribute('aria-label', 'Уменьшить значение');

  const incBtn = document.createElement('button');
  incBtn.type = 'button';
  incBtn.className = 'numeric-stepper-btn numeric-stepper-inc';
  incBtn.textContent = '+';
  incBtn.setAttribute('aria-label', 'Увеличить значение');

  input.classList.add('numeric-stepper-input');

  const parent = input.parentNode;
  parent.insertBefore(wrapper, input);
  wrapper.appendChild(decBtn);
  wrapper.appendChild(input);
  wrapper.appendChild(incBtn);

  const sync = () => syncStepperState(input, wrapper, decBtn, incBtn);

  decBtn.addEventListener('click', (e) => {
    e.preventDefault();
    stepInputValue(input, -1);
    sync();
  });

  incBtn.addEventListener('click', (e) => {
    e.preventDefault();
    stepInputValue(input, 1);
    sync();
  });

  input.addEventListener('input', sync);
  input.addEventListener('change', sync);

  const attrObserver = new MutationObserver(sync);
  attrObserver.observe(input, {
    attributes: true,
    attributeFilter: ['disabled', 'readonly', 'min', 'max', 'step', 'value'],
  });

  sync();
  return wrapper;
}

export function initNumericSteppers(root = document) {
  if (!root || !root.querySelectorAll) return;
  root.querySelectorAll('input[type="number"]').forEach((el) => upgradeNumericInput(el));

  if (!observerStarted && document.body) {
    observerStarted = true;
    const domObserver = new MutationObserver((mutations) => {
      for (const m of mutations) {
        for (const node of m.addedNodes) {
          if (!(node instanceof Element)) continue;
          if (node.matches && node.matches('input[type="number"]')) {
            upgradeNumericInput(node);
          } else if (node.querySelectorAll) {
            node.querySelectorAll('input[type="number"]').forEach((el) => upgradeNumericInput(el));
          }
        }
      }
    });
    domObserver.observe(document.body, { childList: true, subtree: true });
  }
}
