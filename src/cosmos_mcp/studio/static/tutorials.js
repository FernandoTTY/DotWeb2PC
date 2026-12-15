/* DotWeb2PC · ChatGPT Dot Work guide. Settings and connection tests live in
 * Studio. This page stores only the IDs of manually checked steps. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const progressKey = "dotweb2pc_work_guide_v1";
  const links = Array.from(document.querySelectorAll("#tut-side-nav a"));
  const cards = links.map((link) => $(link.hash.slice(1)));
  const checks = cards.map((card) => card.querySelector(".tut-step-chk"));
  const header = document.querySelector(".tut-header");
  const reset = $("reset-progress-btn");
  let toastTimer;

  function toast(message, failed = false) {
    const banner = $("toast-banner");
    banner.textContent = message;
    banner.className = "toast-banner visible " + (failed ? "err" : "ok");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => banner.classList.remove("visible"), 2800);
  }

  function renderProgress(save) {
    const done = checks.filter((check) => check.checked).map((check) => check.dataset.stepId);
    links.forEach((link, i) => link.classList.toggle("done", checks[i].checked));
    $("tut-progress-text").textContent = done.length + " / " + checks.length;
    const progressEl = $("tut-progress-fill");
    progressEl.max = checks.length;
    progressEl.value = done.length;
    reset.disabled = !done.length;
    if (!save) return;
    try {
      localStorage.setItem(progressKey, JSON.stringify(done));
    } catch (_) {
      $("tut-progress-note").textContent = "仅本页有效";
    }
  }

  function restoreProgress() {
    try {
      const done = JSON.parse(localStorage.getItem(progressKey) || "[]");
      if (Array.isArray(done)) {
        checks.forEach((check) => { check.checked = done.includes(check.dataset.stepId); });
      }
    } catch (_) {
      $("tut-progress-note").textContent = "仅本页有效";
    }
    renderProgress(false);
  }

  // The compact toolbar can wrap when the user switches languages or zooms.
  function measureHeader() {
    const offset = Math.ceil(header.getBoundingClientRect().height) + 24;
    document.documentElement.style.setProperty("--tut-offset", offset + "px");
    highlightStep();
  }

  function highlightStep() {
    const threshold = header.getBoundingClientRect().bottom + 36;
    let current = 0;
    cards.forEach((card, i) => {
      if (card.getBoundingClientRect().top <= threshold) current = i;
    });
    if (window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2) {
      const target = links.findIndex((link) => link.hash === window.location.hash);
      current = target >= current ? target : cards.length - 1;
    }
    links.forEach((link, i) => {
      link.classList.toggle("active", i === current);
      if (i === current) link.setAttribute("aria-current", "step");
      else link.removeAttribute("aria-current");
    });
  }

  async function copyExample() {
    const text = $("tut-wake-text").textContent.trim();
    let copied = false;
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
    } catch (_) {
      const field = document.createElement("textarea");
      field.value = text;
      field.readOnly = true;
      field.style.cssText = "position:fixed;top:0;left:0;opacity:0;pointer-events:none;";
      document.body.appendChild(field);
      try {
        field.select();
        copied = document.execCommand("copy");
      } catch (_) {
        copied = false;
      } finally {
        field.remove();
        $("copy-dot-wake-btn").focus({ preventScroll: true });
      }
    }
    toast(copied ? "已复制示例首句" : "无法复制，请手动选择上方示例。", !copied);
  }

  checks.forEach((check) => check.addEventListener("change", () => renderProgress(true)));
  reset.addEventListener("click", () => {
    checks.forEach((check) => { check.checked = false; });
    renderProgress(true);
    toast("已重置教程进度");
  });
  $("copy-dot-wake-btn").addEventListener("click", copyExample);
  $("theme-toggle-btn").addEventListener("click", () => {
    const brand = window.DotWeb2PCBrand || window.WebAI2PCBrand;
    if (brand) return brand.setTheme("toggle");
    const root = document.documentElement;
    root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
    $("theme-toggle-btn").textContent = root.dataset.theme === "dark" ? "浅色模式" : "深色模式";
  });

  restoreProgress();
  measureHeader();
  if (typeof ResizeObserver !== "undefined") {
    const observer = new ResizeObserver(measureHeader);
    observer.observe(header);
  }
  let pending = false;
  function scheduleHighlight() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => {
      pending = false;
      highlightStep();
    });
  }
  window.addEventListener("resize", measureHeader);
  window.addEventListener("hashchange", scheduleHighlight);
  window.addEventListener("scroll", scheduleHighlight, { passive: true });
  document.addEventListener("toggle", scheduleHighlight, true);
})();
