/* DotWeb2PC Studio · optical enhancements only; navigation belongs to Studio. */
(() => {
  'use strict';

  const reduce = matchMedia('(prefers-reduced-motion: reduce)');
  const fine = matchMedia('(hover: hover) and (pointer: fine)');
  const isFirefox = /Firefox\//.test(navigator.userAgent);
  const MOVE_THRESHOLD = isFirefox ? 8 : 4;
  const MIN_FRAME_MS = isFirefox ? 32 : 0;
  const CLEANUP_DELAY_MS = 280;

  const compactLenses = [
    '.card', '.lg-glass', '.wb-conn-card', '.conn-mode-card', '.settings-nav',
    '.usage-kpi-card', '.skill-card', '.tool-card', '.session-bar',
    '.dot-plugin-feature', '.dot-model-card', '.dot-setup-step', '.dot-summary',
    '.pair-highlight-card', '.live-endpoint-strip', '.tut-side-card', '.tut-ep-card',
    '.prompt-card', '.tut-step-item',
    '.safety-radio-group', '.rules-mode-seg', '.dot-effort-group',
    '.settings-nav-btn', '.activity-seg-btn', '.skills-subtab-btn', '.ob-step-pill',
    '.btn', 'button[data-relay-effort]'
  ];
  // Large layout shells are skipped on Firefox to avoid full-pane gradient repaints.
  const shellLenses = isFirefox
    ? []
    : ['.top-header', '.wb-panel-card', '.ob-wizard-band', '.settings-pane',
       '.modal-card', '#remote-lock-panel', '.toast-banner'];
  const lenses = compactLenses.concat(shellLenses).join(',');

  const cleanupTimers = new WeakMap();
  let activeEl = null;
  let activeRect = null;
  let lastTarget = null;
  let lastHit = null;
  let lastX = NaN;
  let lastY = NaN;
  let lastPaintAt = 0;
  let pending = null;
  let frame = 0;

  function cancelCleanup(el) {
    const timer = cleanupTimers.get(el);
    if (timer) {
      clearTimeout(timer);
      cleanupTimers.delete(el);
    }
  }

  function deactivate(el) {
    if (!el) return;
    el.style.setProperty('--lg-hover', '0');
    cancelCleanup(el);
    const timer = setTimeout(() => {
      cleanupTimers.delete(el);
      if (el !== activeEl) {
        el.removeAttribute('data-lg-lens');
        el.style.removeProperty('--lg-hover');
        el.style.removeProperty('--lg-mx');
        el.style.removeProperty('--lg-my');
      }
    }, CLEANUP_DELAY_MS);
    cleanupTimers.set(el, timer);
  }

  function clear() {
    if (frame) cancelAnimationFrame(frame);
    frame = 0;
    pending = null;
    if (activeEl) {
      deactivate(activeEl);
      activeEl = null;
    }
    activeRect = null;
    lastTarget = null;
    lastHit = null;
    lastX = NaN;
    lastY = NaN;
  }

  function invalidateRect() {
    activeRect = null;
  }

  function percent(offset, size) {
    return Math.min(100, Math.max(0, offset * 100 / size)).toFixed(2) + '%';
  }

  function findNearestLens(target) {
    if (target === lastTarget && (!lastHit || lastHit.isConnected)) {
      return lastHit;
    }
    let el = target instanceof Element ? target : target && target.parentElement;
    let found = null;
    while (el) {
      el = el.closest(lenses);
      if (!el || !el.matches(':disabled')) {
        found = el;
        break;
      }
      el = el.parentElement;
    }
    lastTarget = target;
    lastHit = found;
    return found;
  }

  function paint(now) {
    frame = 0;
    const event = pending;
    pending = null;
    if (!event || !event.target || !event.target.isConnected) return clear();

    const { target, clientX, clientY } = event;
    const hit = findNearestLens(target);

    if (!hit) return clear();

    if (hit !== activeEl) {
      if (activeEl) deactivate(activeEl);
      cancelCleanup(hit);
      activeEl = hit;
      activeRect = null;
      lastX = NaN;
      lastY = NaN;
      hit.toggleAttribute('data-lg-lens', true);
      hit.style.setProperty('--lg-hover', '1');
    } else if (
      activeRect &&
      ((MIN_FRAME_MS && now - lastPaintAt < MIN_FRAME_MS) ||
       (Math.abs(clientX - lastX) < MOVE_THRESHOLD &&
        Math.abs(clientY - lastY) < MOVE_THRESHOLD))
    ) {
      return;
    }

    if (!activeRect) {
      const rect = hit.getBoundingClientRect();
      if (!rect.width || !rect.height) return clear();
      activeRect = rect;
    }

    lastX = clientX;
    lastY = clientY;
    lastPaintAt = now;
    hit.style.setProperty('--lg-mx', percent(clientX - activeRect.left, activeRect.width));
    hit.style.setProperty('--lg-my', percent(clientY - activeRect.top, activeRect.height));
  }

  function move(event) {
    if (event.pointerType === 'touch') return clear();
    pending = event;
    if (!frame) frame = requestAnimationFrame(paint);
  }

  function leave(event) {
    if (!event.relatedTarget || event.target === document.documentElement) {
      clear();
    } else if (event.target === activeEl) {
      clear();
    }
  }

  function onVisibilityChange() {
    if (document.hidden) clear();
  }

  function configure() {
    clear();
    const method = fine.matches && !reduce.matches ? 'addEventListener' : 'removeEventListener';
    document[method]('pointermove', move, { passive: true });
    document[method]('pointerleave', leave, { passive: true, capture: true });
    document[method]('pointercancel', clear, { passive: true });
    document[method]('visibilitychange', onVisibilityChange);
    window[method]('scroll', clear, { passive: true, capture: true });
    window[method]('resize', invalidateRect, { passive: true });
    window[method]('blur', clear);
  }

  // Studio sets style.display for dialogs and toggles class names on tabs.
  // Never delay, reverse or intercept those changes. Mark only actual exits;
  // the native discrete display transition owns the disappearing frame.
  function observePanels() {
    const tabs = '.settings-pane, .activity-pane, .skills-subview, .ob-pane, .channel-guide-pane';
    const panels = document.querySelectorAll([
      tabs, '.workbench-view', '.settings-view', '.ob-wizard-band', '.wb-conn-drawer',
      '#remote-lock-panel', '[id$="-modal"]', '[id^="usage-panel-"]'
    ].join(','));
    const visible = el => !el.hidden && el.style.display !== 'none'
      && (!el.matches(tabs) || el.classList.contains('active'))
      && (!el.matches('.wb-conn-drawer') || el.classList.contains('open'));

    // A wrapped header takes more room on phones. Freeze its inset while
    // the card is fading out, even if mounting the dashboard resizes it.
    const header = document.querySelector('.top-header');
    const lock = document.getElementById('remote-lock-panel');
    function measureHeader() {
      if (!header || !lock || !visible(lock)) return;
      const bottom = header.getBoundingClientRect().height + (parseFloat(getComputedStyle(header).top) || 0);
      lock.style.setProperty('--lg-header-bottom', Math.ceil(bottom) + 'px');
    }
    if (lock && header) {
      measureHeader();
      if (window.ResizeObserver) new ResizeObserver(measureHeader).observe(header);
    }

    const state = new WeakMap();
    const observer = new MutationObserver(records => {
      for (const { target } of records) {
        const shown = visible(target);
        if (state.get(target) === shown) continue;
        state.set(target, shown);
        target.classList.toggle('lg-closing', !shown && !reduce.matches);
        if (target === lock) {
          lock.inert = !shown;
          if (shown) measureHeader();
        }
        if (!shown) clear();
      }
    });
    for (const panel of panels) {
      state.set(panel, visible(panel));
      observer.observe(panel, { attributeFilter: ['class', 'style', 'hidden'] });
    }
  }

  function init() {
    configure();
    fine.addEventListener('change', configure);
    reduce.addEventListener('change', configure);
    observePanels();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init, { once: true });
  } else {
    init();
  }
})();
