// Multi-account pool & automatic quota-limit failover UI for DotWeb2PC Studio.
// Mounted above #dot-summary-open-btn on the main workbench; styled via liquid-glass.css.
(function () {
  "use strict";

  const API_BASE = "/api/studio/dot-pool";
  const BB_API_BASE = "/api/studio/builtin-browser";
  const BROWSERS = [
    { value: "api", label: "直连 API", optionLabel: "直连 API（免浏览器 · 推荐）", isolated: true, group: "recommended" },
    { value: "builtin", label: "内置浏览器", optionLabel: "内置浏览器（推荐）", isolated: true, group: "recommended" },
    { value: "firefox", label: "Firefox", optionLabel: "Firefox（独立隔离）", isolated: true, group: "local" },
    { value: "chrome", label: "Chrome", optionLabel: "Chrome（独立隔离）", isolated: true, group: "local" },
    { value: "edge", label: "Edge", optionLabel: "Edge（独立隔离）", isolated: true, group: "local" },
    { value: "safari", label: "Safari", optionLabel: "Safari（描述文件隔离 · macOS 14+）", isolated: true, group: "local" },
  ];

  const BROWSER_MAP = Object.fromEntries(BROWSERS.map(b => [b.value, b]));

  const STATUS_META = {
    active: { label: "使用中", cls: "tag tag-ok", rowCls: "is-active" },
    ready: { label: "待命", cls: "tag tag-muted", rowCls: "is-ready" },
    cooldown: { label: "冷却中", cls: "tag tag-warn", rowCls: "is-cooldown" },
    disabled: { label: "已禁用", cls: "tag tag-danger", rowCls: "is-disabled" },
  };

  const SESSION_STATE_META = {
    saved: { label: "已保存登录态", cls: "tag tag-ok dot-pool-session-tag" },
    not_logged_in: { label: "未登录", cls: "tag tag-muted dot-pool-session-tag" },
    managed_by_safari: { label: "Safari 托管", cls: "tag tag-muted dot-pool-session-tag" },
  };

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function browserDisplayName(browser) {
    const key = String(browser || "builtin").toLowerCase();
    return (BROWSER_MAP[key] && BROWSER_MAP[key].label) || key;
  }

  function isIsolationSupported(acc) {
    if (acc && acc.isolation_supported === false) return false;
    const key = String((acc && acc.browser) || "builtin").toLowerCase();
    return BROWSER_MAP[key] ? BROWSER_MAP[key].isolated : true;
  }

  function isSafariBrowser(browser) {
    return String(browser || "").toLowerCase() === "safari";
  }

  function isApiBrowser(browser) {
    return String(browser || "").toLowerCase() === "api";
  }

  function canAutoExtractToken(acc) {
    if (!acc) return false;
    if (acc.can_auto_extract_token === false) return false;
    if (acc.can_auto_extract_token === true) return true;
    const key = String(acc.browser || "").toLowerCase();
    return key === "builtin" || key === "firefox";
  }

  function hasApiAuthBrowser(acc) {
    if (!acc) return false;
    const authBrowser = String(acc.auth_browser || "").toLowerCase();
    return authBrowser === "builtin" || authBrowser === "firefox" || authBrowser === "chrome" || authBrowser === "edge";
  }

  function canApiAutoRefresh(acc) {
    if (!acc) return false;
    if (acc.can_auto_extract_token === false) return false;
    if (acc.can_auto_extract_token === true) return true;
    return hasApiAuthBrowser(acc);
  }

  function sanitizeErrorDisplay(raw) {
    const text = String(raw || "").trim();
    if (!text) return "";
    return text
      .replace(/Bearer\s+[A-Za-z0-9._~+/=-]+/gi, "Bearer [REDACTED]")
      .replace(/\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*/g, "[REDACTED_JWT]")
      .slice(0, 120);
  }

  function formatShortTime(isoStr) {
    if (!isoStr || typeof isoStr !== "string") return "";
    const ts = Date.parse(isoStr);
    if (!Number.isFinite(ts)) return "";
    const d = new Date(ts);
    const mo = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    return mo + "-" + dd + " " + hh + ":" + mm;
  }

  function formatLeadMinutes(mins) {
    const n = Number(mins);
    const val = Number.isFinite(n) && n > 0 ? Math.round(n) : 720;
    if (val >= 60 && val % 60 === 0) {
      return "提前 " + (val / 60) + " 小时";
    }
    return "提前 " + val + " 分钟";
  }

  function truncateRoomId(roomId) {
    const text = String(roomId || "").trim();
    if (!text) return "";
    if (text.length <= 24) return text;
    return text.slice(0, 14) + "…" + text.slice(-6);
  }

  function getApiCredentialMeta(acc) {
    if (!acc) {
      return { key: "missing", label: "未导入凭据", cls: "tag tag-muted dot-pool-session-tag" };
    }
    const rawStatus = String(acc.credential_status || acc.api_credential_status || "").toLowerCase();
    if (rawStatus === "missing" || rawStatus === "none" || rawStatus === "unconfigured") {
      return { key: "missing", label: "未导入凭据", cls: "tag tag-muted dot-pool-session-tag" };
    }
    if (rawStatus === "expired") {
      return { key: "expired", label: "凭据已过期", cls: "tag tag-warn dot-pool-session-tag" };
    }
    const hasCred =
      rawStatus === "valid" ||
      rawStatus === "ok" ||
      rawStatus === "active" ||
      rawStatus === "unknown" ||
      acc.has_credentials === true ||
      acc.credentials_configured === true ||
      acc.session_state === "saved" ||
      acc.session_persisted === true;
    if (!hasCred) {
      return { key: "missing", label: "未导入凭据", cls: "tag tag-muted dot-pool-session-tag" };
    }
    if (acc.token_expiry_unknown === true || rawStatus === "unknown") {
      return { key: "unknown", label: "到期时间未知", cls: "tag tag-warn dot-pool-session-tag" };
    }
    if (acc.token_expired === true || acc.session_ready === false) {
      return { key: "expired", label: "凭据已过期", cls: "tag tag-warn dot-pool-session-tag" };
    }
    const exp = acc.token_expires_at || acc.api_token_expires_at || "";
    if (exp) {
      const ts = Date.parse(exp);
      if (Number.isFinite(ts) && ts <= Date.now()) {
        return { key: "expired", label: "凭据已过期", cls: "tag tag-warn dot-pool-session-tag" };
      }
    }
    return { key: "valid", label: "凭据有效", cls: "tag tag-ok dot-pool-session-tag" };
  }

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs && typeof attrs === "object") {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === undefined || v === null || v === false) continue;
        if (k === "className") node.className = String(v);
        else if (k === "textContent") node.textContent = String(v);
        else if (k === "dataset" && typeof v === "object") {
          for (const [dk, dv] of Object.entries(v)) {
            if (dv !== undefined && dv !== null) node.dataset[dk] = String(dv);
          }
        } else if (k === "style" && typeof v === "object") {
          Object.assign(node.style, v);
        } else if (k.startsWith("on") && typeof v === "function") {
          node.addEventListener(k.slice(2).toLowerCase(), v);
        } else if (v === true) {
          node.setAttribute(k, "");
        } else {
          node.setAttribute(k, String(v));
        }
      }
    }
    if (Array.isArray(children)) {
      for (const child of children) {
        if (child === undefined || child === null || child === false) continue;
        node.append(typeof child === "string" ? document.createTextNode(child) : child);
      }
    } else if (typeof children === "string") {
      node.textContent = children;
    } else if (children instanceof Node) {
      node.append(children);
    }
    return node;
  }

  function formatCooldownInfo(isoStr) {
    if (!isoStr || typeof isoStr !== "string") return "";
    const ts = Date.parse(isoStr);
    if (!Number.isFinite(ts)) return "";
    const diffMs = ts - Date.now();
    const d = new Date(ts);
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    const cutoff = hh + ":" + mm;
    if (diffMs <= 0) return "即将恢复";
    const mins = Math.ceil(diffMs / 60000);
    if (mins >= 60) {
      const h = Math.floor(mins / 60);
      const m = mins % 60;
      return "剩余 " + h + "h" + (m ? m + "m" : "") + " · 至 " + cutoff;
    }
    return "剩余 " + mins + " 分钟 · 至 " + cutoff;
  }

  function findMountTarget() {
    const summaryBtn = document.getElementById("dot-summary-open-btn");
    if (summaryBtn) return { mode: "before", node: summaryBtn };
    const main = document.getElementById("studio-main-content");
    if (main) return { mode: "append", node: main };
    return { mode: "append", node: document.body };
  }

  function studioContext() {
    if (window.__cosmosStudioNav && typeof window.__cosmosStudioNav.dotContext === "function") {
      return window.__cosmosStudioNav.dotContext();
    }
    let boot = {};
    try {
      const node = document.getElementById("studio-boot-data");
      boot = JSON.parse((node && node.textContent) || "{}");
    } catch (_) {}
    return { locked: !!boot.locked, local: boot.is_loopback !== false };
  }

  function notify(message, isError) {
    const box = document.getElementById("toast-banner");
    if (!box) return;
    clearTimeout(box._hideTimer);
    box.textContent = String(message || "");
    box.className = "toast-banner visible " + (isError ? "err" : "ok");
    box.scrollTop = 0;
    box._hideTimer = setTimeout(() => {
      box.className = "toast-banner";
    }, isError ? 6000 : 4000);
  }

  async function tryCopyText(text) {
    if (!text) return false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (_) {}
    return false;
  }

  async function studioJsonRequest(baseUrl, method, subPath, body) {
    const ctx = studioContext();
    if (ctx.locked || ctx.local === false) {
      throw new Error(ctx.locked ? "请先解锁 Studio" : "仅限本机控制台管理号池");
    }
    const csrfMeta = document.querySelector('meta[name="studio-csrf"]');
    const csrf = (csrfMeta && csrfMeta.content) || "";
    const headers = { Accept: "application/json", "X-Studio-CSRF": csrf };
    const opts = {
      method,
      headers,
      credentials: "same-origin",
      mode: "same-origin",
      cache: "no-store",
      redirect: "error",
    };
    if (body !== undefined && body !== null) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(baseUrl + (subPath || ""), opts);
    } catch (_) {
      throw new Error("无法连接 Studio，请检查本地服务");
    }
    const data = await res.json().catch(() => null);
    if ((data && (data.locked || data.need_unlock)) || res.status === 401 || res.status === 403) {
      throw new Error("请先解锁 Studio 或刷新页面后重试");
    }
    if (!res.ok || !data || data.ok !== true) {
      const reason = data && (data.error || data.message);
      const err = new Error(
        typeof reason === "string" && reason ? reason.slice(0, 240) : "请求失败（HTTP " + res.status + "）"
      );
      err.data = data;
      err.status = res.status;
      throw err;
    }
    return data;
  }

  function apiRequest(method, subPath, body) {
    return studioJsonRequest(API_BASE, method, subPath, body);
  }

  function bbApiRequest(method, subPath, body) {
    return studioJsonRequest(BB_API_BASE, method, subPath, body);
  }

  function init() {
    if (document.getElementById("dot-account-pool-card")) return;
    const mount = findMountTarget();
    if (!mount || !mount.node) return;

    let poolState = null;
    let bbState = null;
    let bbBusy = false;
    let bbPollTimer = null;
    let bbPollActive = false;
    let bbPollInFlight = false;
    let bbPollToken = 0;
    let bbReqSeq = 0;
    let bbPollFailCount = 0;
    let apiLoginWatchTimer = null;
    let apiLoginWatchAccountId = null;
    let apiLoginWatchLabel = "";
    let apiLoginWatchSeenRunning = false;
    let apiLoginWatchInFlight = false;
    let apiLoginWatchToken = 0;
    let apiLoginWatchDeadline = 0;
    let apiLoginWatchStartedAt = 0;
    let busyCount = 0;
    let poolReqSeq = 0;
    let pendingPoolRead = null;
    let twoStageEdit = null;
    let editingInitial = null;
    let editingId = null;
    let editingSlotUid = "";
    let editingCredVersion = null;
    let editSessionSeq = 0;
    let credSessionSeq = 0;
    let formFileReadSeq = 0;
    let credFileReadSeq = 0;
    let formFileReadPending = false;
    let credFileReadPending = false;
    let formVisible = false;

    // Header: title + count + compact status badges
    const statusPill = el("span", { className: "tab-count-pill", id: "dot-pool-status-pill", role: "status" }, "待获取");
    const activeBadge = el("span", { className: "tag tag-muted dot-pool-summary-chip", id: "dot-pool-active-badge" }, "无活跃号");
    const readyBadge = el("span", { className: "dot-pool-stat-chip", id: "dot-pool-ready-badge" }, "待命 0");
    const cooldownBadge = el("span", { className: "dot-pool-stat-chip", id: "dot-pool-cooldown-badge" }, "冷却 0");
    const savedBadge = el("span", { className: "dot-pool-stat-chip", id: "dot-pool-saved-badge" }, "已保存登录态 0/0");

    // Header: compact right-side controls
    const autoSwitchInput = el("input", {
      type: "checkbox",
      className: "apple-switch apple-switch-sm",
      id: "dot-pool-auto-switch",
      role: "switch",
      "aria-label": "限额时自动切换下一个可用号",
    });
    const autoRestoreInput = el("input", {
      type: "checkbox",
      className: "apple-switch apple-switch-sm",
      id: "dot-pool-auto-restore",
      role: "switch",
      "aria-label": "服务启动时自动恢复活跃窗口",
    });
    const autoMinimizeInput = el("input", {
      type: "checkbox",
      className: "apple-switch apple-switch-sm",
      id: "dot-pool-auto-minimize",
      role: "switch",
      "aria-label": "启动后自动最小化",
    });
    const keepOnlyActiveInput = el("input", {
      type: "checkbox",
      className: "apple-switch apple-switch-sm",
      id: "dot-pool-keep-only-active",
      role: "switch",
      "aria-label": "仅保留当前账号常驻（省内存）",
    });
    const autoRefreshTokensInput = el("input", {
      type: "checkbox",
      className: "apple-switch apple-switch-sm",
      id: "dot-pool-auto-refresh-tokens",
      role: "switch",
      "aria-label": "Token 到期前自动隐藏续期",
    });
    const refreshLeadHint = el(
      "span",
      {
        className: "dot-pool-stat-chip",
        id: "dot-pool-refresh-lead-hint",
        title: "API 槽位绑定内置浏览器/Firefox 登录态后，将在到期前自动使用隐藏浏览器续期",
      },
      "提前 12 小时"
    );
    const cooldownInput = el("input", {
      type: "number",
      className: "dot-pool-cooldown-input",
      id: "dot-pool-default-cooldown",
      min: "1",
      max: "43200",
      value: "300",
      "aria-label": "默认冷却分钟数",
    });
    const saveSettingsBtn = el(
      "button",
      { type: "button", className: "btn btn-ghost btn-sm dot-pool-cooldown-save", id: "dot-pool-save-settings-btn" },
      "保存"
    );
    const solverInput = el("input", {
      type: "text",
      className: "dot-pool-cooldown-input dot-pool-solver-input",
      id: "dot-pool-flaresolverr-url",
      placeholder: "http://127.0.0.1:8191",
      spellcheck: "false",
      autocomplete: "off",
      "aria-label": "FlareSolverr 地址",
    });
    const saveSolverBtn = el(
      "button",
      { type: "button", className: "btn btn-ghost btn-sm dot-pool-cooldown-save", id: "dot-pool-save-solver-btn" },
      "保存"
    );
    const restoreActiveBtn = el(
      "button",
      {
        type: "button",
        className: "btn btn-tonal btn-sm",
        id: "dot-pool-restore-active-btn",
        title: "使用本地已保存的登录态恢复活跃账号自动化窗口",
      },
      "恢复活跃窗口"
    );
    const refreshBtn = el("button", { type: "button", className: "btn btn-ghost btn-sm", id: "dot-pool-refresh-btn" }, "刷新");
    const addBtn = el("button", { type: "button", className: "btn btn-primary btn-sm", id: "dot-pool-add-btn" }, "+ 添加账号");

    const headerEl = el("div", { className: "dot-pool-head" }, [
      el("div", { className: "dot-pool-head-top" }, [
        el("div", { className: "dot-pool-head-left" }, [
          el("div", { className: "dot-pool-title-group" }, [
            el("h2", { className: "card-title", id: "dot-pool-title" }, "多号池"),
            statusPill,
          ]),
          el("div", { className: "dot-pool-summary-bar" }, [
            activeBadge,
            readyBadge,
            cooldownBadge,
            savedBadge,
          ]),
        ]),
        el("div", { className: "dot-pool-head-actions" }, [
          restoreActiveBtn,
          refreshBtn,
          addBtn,
        ]),
      ]),
      el("div", { className: "dot-pool-settings-bar", role: "group", "aria-label": "多号池自动策略" }, [
        el("label", { className: "chk-inline dot-pool-switch-label" }, [
          autoSwitchInput,
          el("span", {}, "自动切号"),
        ]),
        el("label", { className: "chk-inline dot-pool-switch-label", title: "服务启动时自动使用已保存登录态恢复活跃窗口" }, [
          autoRestoreInput,
          el("span", {}, "服务启动时自动恢复活跃窗口"),
        ]),
        el("label", { className: "chk-inline dot-pool-switch-label", title: "自动化模式启动浏览器后自动最小化窗口（登录窗口不最小化）" }, [
          autoMinimizeInput,
          el("span", {}, "启动后自动最小化"),
        ]),
        el("label", { className: "chk-inline dot-pool-switch-label", title: "切号或启动活跃账号时自动关闭其他非激活自动化窗口（不关闭登录窗口）" }, [
          keepOnlyActiveInput,
          el("span", {}, "仅保留当前账号常驻（省内存）"),
        ]),
        el("label", { className: "chk-inline dot-pool-switch-label", title: "在 Access Token 到期前自动用隐藏浏览器从已保存登录态续期" }, [
          autoRefreshTokensInput,
          el("span", {}, "Token 到期前自动隐藏续期"),
          refreshLeadHint,
        ]),
        el("div", { className: "dot-pool-cooldown-group", title: "触发限额后的默认冷却时长（分钟）" }, [
          el("span", { className: "dot-pool-cooldown-label" }, "冷却"),
          cooldownInput,
          el("span", { className: "dot-pool-cooldown-unit" }, "分"),
          saveSettingsBtn,
        ]),
        el(
          "div",
          {
            className: "dot-pool-cooldown-group",
            title:
              "续期被 Cloudflare 拦截时，交给这个 FlareSolverr（或兼容服务）在无头浏览器里取会话，不再弹出浏览器窗口。" +
              "会把该账号的 Cookie 发给这个地址，只填你自己的服务；留空表示不用。",
          },
          [el("span", { className: "dot-pool-cooldown-label" }, "FlareSolverr"), solverInput, saveSolverBtn]
        ),
      ]),
    ]);

    // Built-in browser status row
    const bbStatusText = el("span", { className: "dot-pool-bb-status", id: "dot-bb-status-text" }, "内置浏览器：检查中…");
    const bbSubText = el("span", { className: "dot-pool-bb-sub", id: "dot-bb-sub-text", hidden: true }, "");
    const bbProgressFill = el("div", { className: "dot-pool-bb-progress-fill", id: "dot-bb-progress-fill" });
    const bbProgressBar = el(
      "div",
      {
        className: "dot-pool-bb-progress",
        id: "dot-bb-progress",
        role: "progressbar",
        "aria-valuemin": "0",
        "aria-valuemax": "100",
        "aria-valuenow": "0",
        hidden: true,
      },
      [bbProgressFill]
    );
    const bbInstallBtn = el(
      "button",
      { type: "button", className: "btn btn-primary btn-sm", id: "dot-bb-install-btn", hidden: true },
      "安装内置浏览器"
    );
    const bbCheckUpdateBtn = el(
      "button",
      { type: "button", className: "btn btn-ghost btn-sm", id: "dot-bb-check-update-btn", hidden: true },
      "检查更新"
    );
    const bbUninstallBtn = el(
      "button",
      { type: "button", className: "btn btn-ghost btn-sm dot-pool-btn-danger-ghost", id: "dot-bb-uninstall-btn", hidden: true },
      "卸载"
    );
    const bbBar = el(
      "div",
      { className: "dot-pool-bb-bar", id: "dot-pool-bb-bar", role: "region", "aria-label": "内置浏览器状态" },
      [
        el("div", { className: "dot-pool-bb-left" }, [bbStatusText, bbProgressBar, bbSubText]),
        el("div", { className: "dot-pool-bb-actions" }, [bbInstallBtn, bbCheckUpdateBtn, bbUninstallBtn]),
      ]
    );

    // Inline Add / Edit Form
    const formTitle = el("strong", { className: "dot-pool-form-title" }, "添加账号槽位");
    const inputLabel = el("input", {
      type: "text",
      className: "flex-input",
      id: "dot-pool-f-label",
      maxlength: "64",
      placeholder: "例如：主力号 / 备用号 1",
      required: true,
    });
    const localBrowserGroup = el(
      "optgroup",
      { label: "本机浏览器" },
      BROWSERS.filter(b => b.group === "local").map(b => el("option", { value: b.value }, b.optionLabel))
    );
    const inputBrowser = el(
      "select",
      { className: "flex-input", id: "dot-pool-f-browser" },
      [
        ...BROWSERS.filter(b => b.group === "recommended").map(b => el("option", { value: b.value }, b.optionLabel)),
        localBrowserGroup,
      ]
    );
    const inputPort = el("input", {
      type: "number",
      className: "flex-input",
      id: "dot-pool-f-port",
      min: "1024",
      max: "65535",
      placeholder: "9333",
    });
    const inputPriority = el("input", {
      type: "number",
      className: "flex-input",
      id: "dot-pool-f-priority",
      min: "0",
      max: "9999",
      value: "10",
    });
    const cooldownStatusOption = el("option", { value: "cooldown", hidden: true, disabled: true }, "冷却中 (cooldown)");
    const inputStatus = el("select", { className: "flex-input", id: "dot-pool-f-status" }, [
      el("option", { value: "ready" }, "待命 (ready)"),
      el("option", { value: "active" }, "使用中 (active)"),
      cooldownStatusOption,
      el("option", { value: "disabled" }, "已禁用 (disabled)"),
    ]);
    const inputProfile = el("input", {
      type: "text",
      className: "flex-input",
      id: "dot-pool-f-profile",
      placeholder: "留空将自动创建独立隔离目录（支持无限多号），也可手填自定义路径",
      spellcheck: "false",
      autocomplete: "off",
    });
    const inputSafariProfile = el("input", {
      type: "text",
      className: "flex-input",
      id: "dot-pool-f-safari-profile",
      maxlength: "64",
      placeholder: "例如：工作号 / ChatGPT-1（与 Safari 设置里的描述文件同名）",
      autocomplete: "off",
    });
    const dotUrlLabel = el(
      "label",
      { className: "field-label", for: "dot-pool-f-dot-url" },
      "Dot 页面地址（可选，内置浏览器 / Firefox 关闭登录窗口后自动识别）"
    );
    const inputDotUrl = el("input", {
      type: "url",
      className: "flex-input",
      id: "dot-pool-f-dot-url",
      maxlength: "512",
      placeholder: "https://chatgpt.com/dots/...",
      spellcheck: "false",
      autocomplete: "off",
    });
    const portField = el("div", { className: "dot-pool-field", id: "dot-pool-field-port" }, [
      el("label", { className: "field-label", for: "dot-pool-f-port" }, "调试端口"),
      inputPort,
    ]);
    const safariProfileField = el(
      "div",
      { className: "dot-pool-field", id: "dot-pool-field-safari-profile", hidden: true },
      [
        el("label", { className: "field-label", for: "dot-pool-f-safari-profile" }, "Safari 描述文件名称"),
        inputSafariProfile,
      ]
    );
    const profileField = el(
      "div",
      { className: "dot-pool-field dot-pool-field-wide", id: "dot-pool-field-profile" },
      [
        el("label", { className: "field-label", for: "dot-pool-f-profile" }, "独立浏览器 Profile 目录"),
        inputProfile,
      ]
    );
    const dotUrlField = el(
      "div",
      { className: "dot-pool-field dot-pool-field-wide", id: "dot-pool-field-dot-url" },
      [dotUrlLabel, inputDotUrl]
    );
    const inputRoomId = el("input", {
      type: "text",
      className: "flex-input dot-pool-mono",
      id: "dot-pool-f-room-id",
      maxlength: "128",
      placeholder: "留空则在导入凭据时自动发现，也可手动填写 room_id",
      spellcheck: "false",
      autocomplete: "off",
    });
    const roomIdField = el(
      "div",
      { className: "dot-pool-field dot-pool-field-wide", id: "dot-pool-field-room-id", hidden: true },
      [
        el("label", { className: "field-label", for: "dot-pool-f-room-id" }, "Dot Room ID（可选，留空导入凭据时自动发现）"),
        inputRoomId,
      ]
    );
    const inputAuthBrowser = el(
      "select",
      { className: "flex-input", id: "dot-pool-f-auth-browser" },
      [
        el("option", { value: "builtin" }, "内置浏览器（推荐 · 支持自动提取与隐藏续期）"),
        el("option", { value: "firefox" }, "Firefox（独立 Profile · 支持自动提取与隐藏续期）"),
        el("option", { value: "" }, "不绑定（仅手动粘贴凭据）"),
      ]
    );
    const authBrowserField = el(
      "div",
      { className: "dot-pool-field dot-pool-field-wide", id: "dot-pool-field-auth-browser", hidden: true },
      [
        el("label", { className: "field-label", for: "dot-pool-f-auth-browser" }, "登录态浏览器（用于自动提取 Token 与隐藏续期）"),
        inputAuthBrowser,
      ]
    );
    function inspectCredentialPreview(rawText) {
      const text = String(rawText || "").trim();
      if (!text) return null;
      let token = "";
      let email = "";
      let expires = "";
      const tryDecodeJwt = jwt => {
        const parts = String(jwt || "").trim().split(".");
        if (parts.length < 2 || !parts[1]) return null;
        try {
          const b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
          const pad = b64 + "=".repeat((4 - (b64.length % 4)) % 4);
          const jsonStr = decodeURIComponent(
            atob(pad)
              .split("")
              .map(c => "%" + ("00" + c.charCodeAt(0).toString(16)).slice(-2))
              .join("")
          );
          const obj = JSON.parse(jsonStr);
          return obj && typeof obj === "object" ? obj : null;
        } catch (_) {
          return null;
        }
      };
      const firstBrace = text.indexOf("{");
      const lastBrace = text.lastIndexOf("}");
      if (firstBrace >= 0 && lastBrace > firstBrace) {
        try {
          const obj = JSON.parse(text.slice(firstBrace, lastBrace + 1));
          if (obj && typeof obj === "object") {
            token = String(obj.accessToken || obj.access_token || "").trim();
            email = String((obj.user && obj.user.email) || obj.email || "").trim();
            expires = String(obj.expires_at || obj.expiresAt || obj.expires || "").trim();
          }
        } catch (_) {}
      }
      if (!token) {
        const m = text.match(/\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*/);
        if (m) token = m[0];
      }
      if (token) {
        const payload = tryDecodeJwt(token);
        if (payload) {
          const profile = payload["https://api.openai.com/profile"];
          if (!email && profile && profile.email) email = String(profile.email).trim();
          if (!email && payload.email) email = String(payload.email).trim();
          let expLabel = "";
          if (typeof payload.exp === "number" && Number.isFinite(payload.exp)) {
            const d = new Date(payload.exp * 1000);
            if (!Number.isNaN(d.getTime())) {
              expLabel = d.toLocaleString();
            }
          } else if (expires) {
            expLabel = expires;
          }
          const parts = ["已自动提取有效 accessToken"];
          if (email) parts.push("账号：" + email);
          if (expLabel) parts.push("有效期至 " + expLabel);
          return { ok: true, message: "✓ " + parts.join(" · ") };
        }
      }
      if (text.includes("=") && !text.startsWith("{")) {
        return { ok: true, message: "✓ 已识别 Cookie 字符串，保存后将尝试自动换取 Token" };
      }
      return {
        ok: false,
        message: "未检测到有效 accessToken，请先登录 ChatGPT 后访问 chatgpt.com/api/auth/session 并全选复制整页内容",
      };
    }

    function bindCredentialPreview(textarea, statusNode) {
      const update = () => {
        const res = inspectCredentialPreview(textarea.value);
        if (!res) {
          statusNode.hidden = true;
          statusNode.textContent = "";
          return;
        }
        statusNode.hidden = false;
        statusNode.textContent = res.message;
        statusNode.style.color = res.ok ? "var(--ok, #16a34a)" : "var(--warn, #d97706)";
      };
      textarea.addEventListener("input", update);
      textarea.addEventListener("paste", () => setTimeout(update, 0));
      return update;
    }

    const inputCredentials = el("textarea", {
      className: "flex-input dot-pool-mono",
      id: "dot-pool-f-credentials",
      rows: "4",
      placeholder: "全选复制 https://chatgpt.com/api/auth/session 整页内容直接粘贴到这里即可，系统会自动提取 accessToken（留空可稍后导入）",
      spellcheck: "false",
      autocomplete: "off",
      style: { width: "100%", minHeight: "88px", resize: "vertical", fontSize: "12px", lineHeight: "1.45" },
    });
    const formCredPreview = el("div", {
      className: "setting-row-sub",
      id: "dot-pool-f-cred-preview",
      hidden: true,
      style: { marginTop: "4px", fontSize: "12px" },
    });
    const updateFormCredPreview = bindCredentialPreview(inputCredentials, formCredPreview);
    inputCredentials.addEventListener("input", () => {
      formFileReadSeq += 1;
      if (formFileReadPending) {
        formFileReadPending = false;
        applyBusyState();
      }
    });
    inputCredentials.addEventListener("paste", () => {
      formFileReadSeq += 1;
      if (formFileReadPending) {
        formFileReadPending = false;
        applyBusyState();
      }
    });
    const formCredFileInput = el("input", {
      type: "file",
      accept: ".json,application/json,text/plain",
      hidden: true,
      id: "dot-pool-f-cred-file",
    });
    const formCredFileBtn = el(
      "button",
      {
        type: "button",
        className: "btn btn-ghost btn-sm",
        id: "dot-pool-f-cred-file-btn",
        onClick: () => formCredFileInput.click(),
      },
      "选择 JSON 文件"
    );
    formCredFileInput.addEventListener("change", () => {
      const file = formCredFileInput.files && formCredFileInput.files[0];
      if (!file) return;
      const seq = editSessionSeq;
      const readSeq = ++formFileReadSeq;
      const targetId = editingId;
      const targetUid = editingSlotUid;
      formFileReadPending = true;
      applyBusyState();
      const reader = new FileReader();
      reader.onload = () => {
        if (
          seq !== editSessionSeq ||
          readSeq !== formFileReadSeq ||
          !formVisible ||
          editingId !== targetId ||
          editingSlotUid !== targetUid
        ) return;
        formFileReadPending = false;
        applyBusyState();
        inputCredentials.value = String(reader.result || "").trim();
        updateFormCredPreview();
        notify("已载入凭据文件：" + file.name, false);
      };
      reader.onerror = () => {
        if (
          seq !== editSessionSeq ||
          readSeq !== formFileReadSeq ||
          !formVisible ||
          editingId !== targetId ||
          editingSlotUid !== targetUid
        ) return;
        formFileReadPending = false;
        applyBusyState();
        notify("读取凭据文件失败", true);
      };
      reader.readAsText(file, "utf-8");
      formCredFileInput.value = "";
    });
    function buildCredGuideBox() {
      return el(
        "div",
        {
          className: "dot-pool-cred-guide",
          style: {
            fontSize: "12px",
            lineHeight: "1.6",
            color: "var(--muted)",
            marginBottom: "6px",
            padding: "8px 10px",
            borderRadius: "8px",
            border: "1px solid var(--lg-line)",
            background: "var(--lg-sheet)",
          },
        },
        [
          "推荐：直接保存「直连 API」槽位后点「登录获取凭据」，在弹出的内置浏览器中登录 ChatGPT、打开 Dot 并配置好 @DotWeb2PC MCP 后关闭浏览器，系统将自动提取 Access Token 并填入（手动粘贴下方 JSON 仅作兜底）：",
          el("br"),
          "1. 先在浏览器登录 ChatGPT，然后点击打开 ",
          el(
            "a",
            {
              href: "https://chatgpt.com/api/auth/session",
              target: "_blank",
              rel: "noopener noreferrer",
              style: { color: "var(--accent, #2563eb)", textDecoration: "underline", wordBreak: "break-all" },
            },
            "https://chatgpt.com/api/auth/session"
          ),
          " ，按 Ctrl+A / Cmd+A 全选复制整页内容直接粘贴到下方。",
          el("br"),
          "2. 无需手动截取中间的 Token——整页（含浏览器「美化打印 / Pretty-print」字样）粘贴进来后，系统会自动提取有效的 accessToken 与账号信息。",
          el("br"),
          "3. 保存后经本地 crypto_box（优先 AES-256-GCM，缺少 cryptography 时回退标准库 Encrypt-then-MAC 认证加密，由系统/本地密钥保护）加密存入 vault，重启电脑或服务后可直接连通，无需再开浏览器过 Cloudflare。",
        ]
      );
    }
    const credField = el(
      "div",
      { className: "dot-pool-field dot-pool-field-wide", id: "dot-pool-field-credentials", hidden: true },
      [
        el(
          "div",
          {
            style: {
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: "8px",
              marginBottom: "4px",
            },
          },
          [
            el("label", { className: "field-label", for: "dot-pool-f-credentials", style: { margin: "0" } }, "会话凭据导入（整页粘贴自动提取 Token）"),
            formCredFileBtn,
          ]
        ),
        formCredFileInput,
        buildCredGuideBox(),
        inputCredentials,
        formCredPreview,
      ]
    );
    const formHint = el(
      "span",
      { className: "dot-pool-form-hint", id: "dot-pool-form-hint" },
      "仅存 Profile 路径、描述文件名称与端口，绝不存密码或 Cookie"
    );
    const formSubmitBtn = el("button", { type: "submit", className: "btn btn-primary btn-sm", id: "dot-pool-f-submit" }, "保存槽位");
    const formCancelBtn = el("button", { type: "button", className: "btn btn-ghost btn-sm", id: "dot-pool-f-cancel" }, "取消");

    const formEl = el(
      "form",
      { className: "dot-pool-form", id: "dot-pool-form", hidden: true },
      [
        el("div", { className: "dot-pool-form-head" }, [formTitle]),
        el("div", { className: "dot-pool-form-grid" }, [
          el("div", { className: "dot-pool-field" }, [
            el("label", { className: "field-label", for: "dot-pool-f-label" }, "账号别名"),
            inputLabel,
          ]),
          el("div", { className: "dot-pool-field" }, [
            el("label", { className: "field-label", for: "dot-pool-f-browser" }, "浏览器 / 驱动"),
            inputBrowser,
          ]),
          safariProfileField,
          portField,
          el("div", { className: "dot-pool-field" }, [
            el("label", { className: "field-label", for: "dot-pool-f-priority" }, "优先级（越小越先）"),
            inputPriority,
          ]),
          el("div", { className: "dot-pool-field" }, [
            el("label", { className: "field-label", for: "dot-pool-f-status" }, "状态"),
            inputStatus,
          ]),
          profileField,
          dotUrlField,
          authBrowserField,
          roomIdField,
          credField,
        ]),
        el("div", { className: "dot-pool-form-footer" }, [
          formHint,
          el("div", { className: "dot-pool-form-actions" }, [formCancelBtn, formSubmitBtn]),
        ]),
      ]
    );

    // Standalone credential import/update panel for existing API slots
    let credTargetAccount = null;
    const credPanelTitle = el("strong", { className: "dot-pool-form-title" }, "导入 / 更新会话凭据");
    const credPanelCloseBtn = el(
      "button",
      { type: "button", className: "btn btn-ghost btn-sm", id: "dot-pool-cred-close-btn" },
      "关闭"
    );
    const credPanelRoomInput = el("input", {
      type: "text",
      className: "flex-input dot-pool-mono",
      id: "dot-pool-cred-room-id",
      maxlength: "128",
      placeholder: "留空则在导入凭据时自动发现",
      spellcheck: "false",
      autocomplete: "off",
    });
    const credPanelTextarea = el("textarea", {
      className: "flex-input dot-pool-mono",
      id: "dot-pool-cred-input",
      rows: "5",
      placeholder: "全选复制 https://chatgpt.com/api/auth/session 整页内容直接粘贴到这里即可，系统会自动提取 accessToken",
      spellcheck: "false",
      autocomplete: "off",
      required: true,
      style: { width: "100%", minHeight: "100px", resize: "vertical", fontSize: "12px", lineHeight: "1.45" },
    });
    const credPanelPreview = el("div", {
      className: "setting-row-sub",
      id: "dot-pool-cred-preview",
      hidden: true,
      style: { marginTop: "4px", fontSize: "12px" },
    });
    const updateCredPanelPreview = bindCredentialPreview(credPanelTextarea, credPanelPreview);
    credPanelTextarea.addEventListener("input", () => {
      credFileReadSeq += 1;
      if (credFileReadPending) {
        credFileReadPending = false;
        applyBusyState();
      }
    });
    credPanelTextarea.addEventListener("paste", () => {
      credFileReadSeq += 1;
      if (credFileReadPending) {
        credFileReadPending = false;
        applyBusyState();
      }
    });
    const credPanelFileInput = el("input", {
      type: "file",
      accept: ".json,application/json,text/plain",
      hidden: true,
      id: "dot-pool-cred-file",
    });
    const credPanelFileBtn = el(
      "button",
      {
        type: "button",
        className: "btn btn-ghost btn-sm",
        id: "dot-pool-cred-file-btn",
        onClick: () => credPanelFileInput.click(),
      },
      "选择 JSON 文件"
    );
    credPanelFileInput.addEventListener("change", () => {
      const file = credPanelFileInput.files && credPanelFileInput.files[0];
      if (!file) return;
      const seq = credSessionSeq;
      const readSeq = ++credFileReadSeq;
      const targetId = credTargetAccount ? credTargetAccount.id : null;
      const targetUid = credTargetAccount ? String(credTargetAccount.slot_uid || "") : "";
      credFileReadPending = true;
      applyBusyState();
      const reader = new FileReader();
      reader.onload = () => {
        if (
          seq !== credSessionSeq ||
          readSeq !== credFileReadSeq ||
          !credTargetAccount ||
          credTargetAccount.id !== targetId ||
          String(credTargetAccount.slot_uid || "") !== targetUid
        ) return;
        credFileReadPending = false;
        applyBusyState();
        credPanelTextarea.value = String(reader.result || "").trim();
        updateCredPanelPreview();
        notify("已载入凭据文件：" + file.name, false);
      };
      reader.onerror = () => {
        if (
          seq !== credSessionSeq ||
          readSeq !== credFileReadSeq ||
          !credTargetAccount ||
          credTargetAccount.id !== targetId ||
          String(credTargetAccount.slot_uid || "") !== targetUid
        ) return;
        credFileReadPending = false;
        applyBusyState();
        notify("读取凭据文件失败", true);
      };
      reader.readAsText(file, "utf-8");
      credPanelFileInput.value = "";
    });
    const credPanelCancelBtn = el(
      "button",
      { type: "button", className: "btn btn-ghost btn-sm", id: "dot-pool-cred-cancel-btn" },
      "取消"
    );
    const credPanelSubmitBtn = el(
      "button",
      { type: "submit", className: "btn btn-primary btn-sm", id: "dot-pool-cred-submit-btn" },
      "加密保存并导入"
    );
    const credPanelEl = el(
      "form",
      {
        className: "dot-pool-form dot-pool-cred-panel",
        id: "dot-pool-cred-panel",
        hidden: true,
        role: "region",
        "aria-label": "导入会话凭据",
      },
      [
        el(
          "div",
          {
            className: "dot-pool-form-head",
            style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px" },
          },
          [credPanelTitle, credPanelCloseBtn]
        ),
        buildCredGuideBox(),
        el("div", { className: "dot-pool-form-grid" }, [
          el("div", { className: "dot-pool-field dot-pool-field-wide" }, [
            el("label", { className: "field-label", for: "dot-pool-cred-room-id" }, "Dot Room ID（可选，留空自动发现）"),
            credPanelRoomInput,
          ]),
          el("div", { className: "dot-pool-field dot-pool-field-wide" }, [
            el(
              "div",
              {
                style: {
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: "8px",
                  marginBottom: "4px",
                },
              },
              [
                el("label", { className: "field-label", for: "dot-pool-cred-input", style: { margin: "0" } }, "会话凭据 JSON"),
                credPanelFileBtn,
              ]
            ),
            credPanelFileInput,
            credPanelTextarea,
            credPanelPreview,
          ]),
        ]),
        el("div", { className: "dot-pool-form-footer" }, [
          el("span", { className: "dot-pool-form-hint" }, "凭据经本地 crypto_box（优先 AES-256-GCM，缺少 cryptography 时回退标准库 Encrypt-then-MAC 认证加密，由系统/本地密钥保护）加密写入 vault，界面与接口绝不回显明文"),
          el("div", { className: "dot-pool-form-actions" }, [credPanelCancelBtn, credPanelSubmitBtn]),
        ]),
      ]
    );

    const manualGuideTitle = el("strong", { className: "dot-pool-form-title" }, "Safari 登录与配置步骤");
    const manualGuideCloseBtn = el(
      "button",
      { type: "button", className: "btn btn-ghost btn-sm", id: "dot-pool-manual-close-btn" },
      "关闭"
    );
    const manualGuideList = el("ol", {
      className: "dot-pool-manual-steps",
      style: { margin: "8px 0 0 18px", padding: "0", lineHeight: "1.6", fontSize: "13px" },
    });
    const manualGuideEl = el(
      "div",
      {
        className: "dot-pool-form dot-pool-manual-guide",
        id: "dot-pool-manual-guide",
        hidden: true,
        role: "region",
        "aria-label": "Safari 登录操作步骤",
      },
      [
        el(
          "div",
          {
            className: "dot-pool-form-head",
            style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px" },
          },
          [manualGuideTitle, manualGuideCloseBtn]
        ),
        manualGuideList,
      ]
    );

    const LOGIN_GUIDE_STEPS = [
      "点槽位的「登录」打开登录窗口（不带调试端口），在里面登录这个 ChatGPT 账号。",
      "在同一个窗口把这个号的 Dot 页面打开一次（新号会先让你给 Dot 起名）；窗口关闭后，内置浏览器 / Firefox 槽位会自动记下「Dot 页面地址」。",
      "还在这个窗口里创建并授权插件：亲自粘贴本地 Agent 给的连接指令，从 @ 列表选中 Plugin Creator 再发送（自动化写入的 @ 不算数）。Business / Team 工作区只有所有者或管理员能创建，否则到 Plugins → + → Add custom MCP server 手动添加。每个号的插件名都必须一样（默认 DotWeb2PC）。",
      "授权后让 Dot 调用 get_status 工具（默认 pc_get_status）确认能连上电脑，然后关闭这个窗口；之后由 dotctl 以自动化模式重新打开。",
    ];
    const loginGuideEl = el(
      "details",
      {
        className: "dot-pool-login-guide",
        id: "dot-pool-login-guide",
        style: {
          padding: "8px 12px",
          borderRadius: "10px",
          border: "1px solid var(--lg-line)",
          background: "var(--lg-sheet)",
          fontSize: "13px",
          lineHeight: "1.6",
        },
      },
      [
        el("summary", { style: { cursor: "pointer", fontWeight: "600" } }, "登录窗口怎么用（每个号做一次）"),
        el(
          "ol",
          { className: "dot-pool-login-steps", style: { margin: "6px 0 0 18px", padding: "0" } },
          LOGIN_GUIDE_STEPS.map(step => el("li", { style: { marginBottom: "4px" } }, step))
        ),
        el(
          "p",
          { className: "dot-pool-login-note", style: { margin: "6px 0 0", color: "var(--muted)" } },
          "「运行中（自动化）」的窗口只给 dotctl 用，不要在里面登录或授权插件：Cloudflare 会一直验证，授权回调回不到 ChatGPT。需要重新授权时先点「关闭窗口」，再点「登录」。"
        ),
      ]
    );

    const listEl = el("div", { className: "dot-pool-list", id: "dot-pool-list", role: "list" });

    const card = el(
      "section",
      {
        className: "card dot-pool-card",
        id: "dot-account-pool-card",
        "aria-labelledby": "dot-pool-title",
      },
      [headerEl, bbBar, loginGuideEl, formEl, credPanelEl, manualGuideEl, listEl]
    );

    if (mount.mode === "before") mount.node.before(card);
    else if (mount.mode === "after") mount.node.after(card);
    else mount.node.append(card);

    function isBusy() {
      return busyCount > 0;
    }

    function applyBusyState() {
      const ctx = studioContext();
      const disabled = isBusy() || ctx.locked || ctx.local === false;
      [
        addBtn,
        refreshBtn,
        restoreActiveBtn,
        autoSwitchInput,
        autoRestoreInput,
        autoMinimizeInput,
        keepOnlyActiveInput,
        autoRefreshTokensInput,
        cooldownInput,
        saveSettingsBtn,
        solverInput,
        saveSolverBtn,
        formCredFileBtn,
        credPanelFileBtn,
      ].forEach(node => {
        node.disabled = disabled;
      });
      formSubmitBtn.disabled = disabled || formFileReadPending;
      credPanelSubmitBtn.disabled = disabled || credFileReadPending;
      listEl.querySelectorAll("button").forEach(btn => {
        if (btn.dataset.alwaysDisabled === "true") {
          btn.disabled = true;
        } else {
          btn.disabled = disabled;
        }
      });
    }

    function beginBusy() {
      busyCount += 1;
      applyBusyState();
    }

    function endBusy() {
      busyCount = Math.max(0, busyCount - 1);
      applyBusyState();
    }

    function syncBrowserFields() {
      const browser = inputBrowser.value;
      const safari = isSafariBrowser(browser);
      const api = isApiBrowser(browser);
      safariProfileField.hidden = !safari;
      inputSafariProfile.required = safari;
      portField.hidden = safari || api;
      profileField.hidden = safari || api;
      dotUrlField.hidden = api;
      authBrowserField.hidden = !api;
      roomIdField.hidden = !api;
      credField.hidden = !api;
      dotUrlLabel.textContent = safari
        ? "Dot 页面地址（多个 Safari 号时必填，用于区分标签页）"
        : "Dot 页面地址（可选，内置浏览器 / Firefox 关闭登录窗口后自动识别）";
      formHint.textContent = api
        ? "会话凭据经本地 crypto_box（优先 AES-256-GCM，缺少 cryptography 时回退标准库 Encrypt-then-MAC 认证加密，由系统/本地密钥保护）加密存储，重启电脑/服务可直接连通，绝不以明文落盘"
        : "仅存 Profile 路径、描述文件名称与端口，绝不存密码或 Cookie";
    }

    function showManualSteps(acc, steps) {
      const items = Array.isArray(steps) && steps.length ? steps : (acc && acc.manual_steps) || [];
      if (!items.length) return;
      const profileSuffix = acc && acc.safari_profile ? " · 描述文件「" + acc.safari_profile + "」" : "";
      manualGuideTitle.textContent = "Safari 登录步骤 · " + (acc ? acc.label : "") + profileSuffix;
      manualGuideList.replaceChildren(...items.map(step => el("li", { style: { marginBottom: "4px" } }, String(step))));
      manualGuideEl.hidden = false;
    }

    function closeManualSteps() {
      manualGuideEl.hidden = true;
    }

    function openCredPanel(acc) {
      if (!acc) return;
      if (formVisible) closeForm();
      credSessionSeq += 1;
      credFileReadSeq += 1;
      credFileReadPending = false;
      credTargetAccount = acc;
      credPanelTitle.textContent = "导入 / 更新会话凭据 · " + acc.label;
      credPanelRoomInput.value = acc.room_id || "";
      credPanelTextarea.value = "";
      updateCredPanelPreview();
      credPanelEl.hidden = false;
      applyBusyState();
      credPanelTextarea.focus({ preventScroll: true });
    }

    function closeCredPanel() {
      credSessionSeq += 1;
      credFileReadSeq += 1;
      credFileReadPending = false;
      credTargetAccount = null;
      credPanelTextarea.value = "";
      updateCredPanelPreview();
      credPanelEl.hidden = true;
      applyBusyState();
    }

    function formatCredentialImportToast(label, credRes) {
      let msg = "已导入「" + label + "」的加密凭据";
      if (credRes && credRes.room_auto_bound) {
        const boundRoom = credRes.account && credRes.account.room_id ? "（Room: " + truncateRoomId(credRes.account.room_id) + "）" : "（已自动发现 Room）";
        msg += boundRoom;
      }
      if (credRes && credRes.warning) {
        msg += " · 提示：" + credRes.warning;
      }
      return msg;
    }

    async function verifyAccountApi(acc) {
      if (isBusy() || !acc) return;
      beginBusy();
      try {
        const res = await apiRequest("POST", "/accounts/" + encodeURIComponent(acc.id) + "/verify", {});
        if (res.connected) {
          const parts = ["「" + acc.label + "」直连 API 连通正常"];
          if (res.room_id) parts.push("Room: " + truncateRoomId(res.room_id));
          if (Array.isArray(res.dots) && res.dots.length > 0) parts.push("发现 " + res.dots.length + " 个 Dot");
          notify(parts.join(" · "), false);
        } else {
          const reason = res.error || res.error_code || "凭据无效或已过期，请重新导入";
          notify("「" + acc.label + "」连通检测失败：" + reason, true);
        }
        await loadPool(true);
      } catch (err) {
        const detail =
          (err && err.data && (err.data.error || err.data.error_code)) ||
          (err && err.message) ||
          "连通检测失败，请重试";
        notify("「" + acc.label + "」连通检测失败：" + detail, true);
      } finally {
        endBusy();
      }
    }

    async function extractAccountToken(acc, switchToApi) {
      if (isBusy() || !acc) return;
      beginBusy();
      try {
        const startPoolReqSeq = poolReqSeq;
        const res = await apiRequest(
          "POST",
          "/accounts/" + encodeURIComponent(acc.id) + "/extract-token",
          { hidden: true, switch_to_api: !!switchToApi }
        );
        if (res.pool) {
          renderMutationPool(res.pool, startPoolReqSeq);
        } else {
          await loadPool(true);
        }
        const parts = [
          switchToApi
            ? "已为「" + acc.label + "」提取 Token 并切入直连 API 模式"
            : "已为「" + acc.label + "」完成隐藏浏览器续期",
        ];
        if (res.room_id) parts.push("Room: " + truncateRoomId(res.room_id));
        notify(parts.join(" · "), false);
      } catch (err) {
        const rawDetail =
          (err && err.data && (err.data.error || err.data.error_code)) ||
          (err && err.message) ||
          "自动提取失败，请先打开登录窗口确认登录态";
        const detail = sanitizeErrorDisplay(rawDetail);
        notify(
          (switchToApi ? "提取 Token 转 API 失败：" : "隐藏续期 Token 失败：") + detail,
          true
        );
      } finally {
        endBusy();
      }
    }

    function openForm(account) {
      closeCredPanel();
      editSessionSeq += 1;
      formFileReadSeq += 1;
      formFileReadPending = false;
      formVisible = true;
      formEl.hidden = false;
      editingInitial = account;
      if (account) {
        editingId = account.id;
        editingSlotUid = String(account.slot_uid || "");
        editingCredVersion = slotVersion(account);
        formTitle.textContent = "编辑账号槽位 · " + account.label;
        inputLabel.value = account.label || "";
        inputBrowser.value = account.browser || "builtin";
        inputPort.value = account.debug_port != null ? String(account.debug_port) : "";
        inputPriority.value = account.priority != null ? String(account.priority) : "10";
        const isCooldown = account.status === "cooldown";
        cooldownStatusOption.hidden = !isCooldown;
        cooldownStatusOption.disabled = !isCooldown;
        inputStatus.value = account.status || "ready";
        inputProfile.value = account.profile_dir || "";
        inputSafariProfile.value = account.safari_profile || "";
        inputDotUrl.value = account.dot_url || "";
        inputAuthBrowser.value = account.auth_browser || "";
        inputRoomId.value = account.room_id || "";
        inputCredentials.value = "";
        inputCredentials.placeholder = isApiBrowser(account.browser)
          ? (
              account.has_credentials
                ? "留空保持现有加密凭据不变；粘贴新的 session JSON 可更新凭据"
                : "留空保存后点「登录获取凭据」，在内置浏览器登录 ChatGPT、打开 Dot 并配置好 MCP 后关闭浏览器即可自动提取填入（手动粘贴 JSON 仅作兜底）"
            )
          : "留空保存后点「登录获取凭据」，在内置浏览器登录 ChatGPT、打开 Dot 并配置好 MCP 后关闭浏览器即可自动提取填入（手动粘贴 JSON 仅作兜底）";
      } else {
        editingId = null;
        editingSlotUid = "";
        editingCredVersion = null;
        formTitle.textContent = "添加账号槽位";
        inputLabel.value = "";
        inputBrowser.value = "api";
        const suggested = poolState && poolState.next_suggested_port ? poolState.next_suggested_port : 9333;
        inputPort.value = String(suggested);
        inputPriority.value = "10";
        cooldownStatusOption.hidden = true;
        cooldownStatusOption.disabled = true;
        inputStatus.value = (poolState && poolState.active_account) ? "ready" : "active";
        inputProfile.value = "";
        inputSafariProfile.value = "";
        inputDotUrl.value = "";
        inputAuthBrowser.value = "builtin";
        inputRoomId.value = "";
        inputCredentials.value = "";
        inputCredentials.placeholder = "留空保存后点「登录获取凭据」，在内置浏览器登录 ChatGPT、打开 Dot 并配置好 MCP 后关闭浏览器即可自动提取填入（手动粘贴 JSON 仅作兜底）";
      }
      syncBrowserFields();
      updateFormCredPreview();
      applyBusyState();
      inputLabel.focus({ preventScroll: true });
    }

    function closeForm() {
      editSessionSeq += 1;
      formFileReadSeq += 1;
      formFileReadPending = false;
      formVisible = false;
      editingInitial = null;
      editingId = null;
      editingSlotUid = "";
      editingCredVersion = null;
      inputCredentials.value = "";
      updateFormCredPreview();
      formEl.hidden = true;
      applyBusyState();
    }

    async function launchAccountWindow(acc) {
      if (isBusy()) return;
      if (!isIsolationSupported(acc)) {
        notify((acc && acc.launch_warning) || "当前浏览器暂不支持隔离启动", true);
        return;
      }
      beginBusy();
      try {
        const startPoolReqSeq = poolReqSeq;
        const res = await apiRequest("POST", "/launch", { account_id: acc.id, mode: "login" });
        if (res.pool) {
          renderMutationPool(res.pool, startPoolReqSeq);
        }
        if (Array.isArray(res.manual_steps) && res.manual_steps.length > 0) {
          showManualSteps(acc, res.manual_steps);
          notify(res.message || "请按展开的步骤在 Safari 对应描述文件窗口中登录", false);
        } else if (res.launched === false && res.launch_command) {
          const copied = await tryCopyText(res.launch_command);
          notify(
            (res.message || "未能直接拉起窗口") +
              (copied ? "，已复制启动命令到剪贴板" : "，请手动执行：" + res.launch_command),
            !copied
          );
        } else {
          if (res.launched) loginGuideEl.open = true;
          notify(
            res.message || "在弹出的登录窗口里登录 ChatGPT、打开 Dot 页面一次，并在这里创建和授权插件，完成后关闭窗口；之后 dotctl 会以自动化模式重新打开它",
            false
          );
        }
      } catch (err) {
        const cmd = err && err.data && err.data.launch_command;
        if (cmd) {
          const copied = await tryCopyText(cmd);
          notify(
            (err.message || "拉起登录窗口失败") +
              (copied ? "（已复制手动启动命令到剪贴板）" : "（手动命令：" + cmd + "）"),
            true
          );
        } else {
          notify(err && err.message ? err.message : "拉起登录窗口失败，请重试", true);
        }
      } finally {
        endBusy();
      }
    }

    function stopApiLoginWatch() {
      apiLoginWatchToken += 1;
      apiLoginWatchAccountId = null;
      apiLoginWatchLabel = "";
      apiLoginWatchSeenRunning = false;
      apiLoginWatchInFlight = false;
      apiLoginWatchDeadline = 0;
      apiLoginWatchStartedAt = 0;
      if (apiLoginWatchTimer !== null) {
        clearTimeout(apiLoginWatchTimer);
        apiLoginWatchTimer = null;
      }
    }

    function scheduleApiLoginWatch() {
      if (!apiLoginWatchAccountId || document.hidden) return;
      if (apiLoginWatchTimer !== null) {
        clearTimeout(apiLoginWatchTimer);
        apiLoginWatchTimer = null;
      }
      const tok = apiLoginWatchToken;
      apiLoginWatchTimer = setTimeout(() => {
        apiLoginWatchTimer = null;
        runApiLoginWatchOnce(tok);
      }, 2500);
    }

    function startApiLoginWatch(accountId, label, seenRunning) {
      stopApiLoginWatch();
      if (!accountId) return;
      apiLoginWatchAccountId = accountId;
      apiLoginWatchLabel = String(label || "");
      apiLoginWatchSeenRunning = !!seenRunning;
      apiLoginWatchStartedAt = Date.now();
      apiLoginWatchDeadline = apiLoginWatchStartedAt + 10 * 60 * 1000;
      scheduleApiLoginWatch();
    }

    async function runApiLoginWatchOnce(tok) {
      if (tok !== apiLoginWatchToken || !apiLoginWatchAccountId || document.hidden) return;
      if (Date.now() > apiLoginWatchDeadline) {
        stopApiLoginWatch();
        return;
      }
      if (apiLoginWatchInFlight || isBusy()) {
        scheduleApiLoginWatch();
        return;
      }
      const watchId = apiLoginWatchAccountId;
      const watchLabel = apiLoginWatchLabel;
      const startSeq = poolReqSeq;
      apiLoginWatchInFlight = true;
      try {
        const data = await apiRequest("GET", "");
        if (tok !== apiLoginWatchToken || apiLoginWatchAccountId !== watchId) return;
        renderMutationPool(data, startSeq);
        const accounts = Array.isArray(data.accounts) ? data.accounts : [];
        const matched = accounts.find(a => a && a.id === watchId);
        if (!matched || !isApiBrowser(matched.browser)) {
          stopApiLoginWatch();
          return;
        }
        if (matched.auth_window_running) {
          apiLoginWatchSeenRunning = true;
          scheduleApiLoginWatch();
          return;
        }
        const elapsedMs = apiLoginWatchStartedAt > 0 ? (Date.now() - apiLoginWatchStartedAt) : 0;
        const hiddenFallbackReady =
          !apiLoginWatchSeenRunning &&
          Boolean(matched.can_auto_extract_token) &&
          elapsedMs >= 5000;
        if (apiLoginWatchSeenRunning || hiddenFallbackReady) {
          stopApiLoginWatch();
          notify("检测到「" + (matched.label || watchLabel) + "」登录窗口已关闭，正在自动提取加密凭据…", false);
          extractAccountToken(matched, false);
          return;
        }
        scheduleApiLoginWatch();
      } catch (_) {
        if (tok !== apiLoginWatchToken || apiLoginWatchAccountId !== watchId) return;
        const ctx = studioContext();
        if (ctx.locked || ctx.local === false) {
          stopApiLoginWatch();
          return;
        }
        scheduleApiLoginWatch();
      } finally {
        apiLoginWatchInFlight = false;
      }
    }

    async function launchApiAuthWindow(acc) {
      if (isBusy() || !acc) return;
      beginBusy();
      try {
        const startPoolReqSeq = poolReqSeq;
        const res = await apiRequest("POST", "/launch", {
          account_id: acc.id,
          mode: "login",
          use_auth_browser: true,
        });
        if (res.pool) {
          renderMutationPool(res.pool, startPoolReqSeq);
        } else {
          await loadPool(true);
        }
        if (res.launched === false && res.launch_command) {
          const copied = await tryCopyText(res.launch_command);
          notify(
            (res.message || "未能直接拉起登录窗口") +
              (copied ? "，已复制启动命令到剪贴板" : "，请手动执行：" + res.launch_command),
            !copied
          );
        } else {
          if (res.launched) loginGuideEl.open = true;
          const initialSeenRunning = !!(
            res.already_running ||
            (res.account && res.account.auth_window_running)
          );
          startApiLoginWatch(acc.id, acc.label, initialSeenRunning);
          notify(
            res.message || "已在内置浏览器中打开 ChatGPT，请登录 ChatGPT、打开 Dot 并配置好 MCP 后关闭浏览器（或点「关闭并提取 Token」），系统将自动提取 Access Token 并填入（手动粘贴 JSON 仅作兜底）",
            false
          );
        }
      } catch (err) {
        const cmd = err && err.data && err.data.launch_command;
        if (cmd) {
          const copied = await tryCopyText(cmd);
          notify(
            (err.message || "拉起登录窗口失败") +
              (copied ? "（已复制手动启动命令到剪贴板）" : "（手动命令：" + cmd + "）"),
            true
          );
        } else {
          notify(err && err.message ? err.message : "拉起登录窗口失败，请重试", true);
        }
      } finally {
        endBusy();
      }
    }

    async function stopAndExtractApiToken(acc) {
      if (isBusy() || !acc) return;
      stopApiLoginWatch();
      beginBusy();
      try {
        const stopRes = await apiRequest("POST", "/accounts/" + encodeURIComponent(acc.id) + "/stop", {});
        if (!stopRes.stopped && stopRes.was_running !== false) {
          notify(
            stopRes.message || "优雅关闭超时，窗口锁尚未释放，请手动关闭登录窗口后再提取凭据",
            true
          );
          await loadPool(true);
          return;
        }
        const startPoolReqSeq = poolReqSeq;
        const res = await apiRequest(
          "POST",
          "/accounts/" + encodeURIComponent(acc.id) + "/extract-token",
          { hidden: true, switch_to_api: false }
        );
        if (res.pool) {
          renderMutationPool(res.pool, startPoolReqSeq);
        } else {
          await loadPool(true);
        }
        const parts = ["已关闭登录窗口并为「" + acc.label + "」自动提取加密凭据"];
        if (res.room_id) parts.push("Room: " + truncateRoomId(res.room_id));
        notify(parts.join(" · "), false);
      } catch (err) {
        const rawDetail =
          (err && err.data && (err.data.error || err.data.error_code)) ||
          (err && err.message) ||
          "自动提取失败，请确认已在登录窗口完成 ChatGPT 登录";
        notify("提取 Token 失败：" + sanitizeErrorDisplay(rawDetail), true);
        await loadPool(true);
      } finally {
        endBusy();
      }
    }

    async function stopAccountWindow(acc) {
      if (isBusy()) return;
      if (acc && apiLoginWatchAccountId === acc.id) stopApiLoginWatch();
      beginBusy();
      try {
        const res = await apiRequest("POST", "/accounts/" + encodeURIComponent(acc.id) + "/stop", {});
        if (res.stopped && res.graceful) {
          notify(res.message || "已优雅关闭「" + acc.label + "」并保存登录态", false);
        } else if (res.stopped) {
          notify(res.message || "已关闭「" + acc.label + "」的浏览器窗口", false);
        } else if (res.was_running === false) {
          notify(res.message || "「" + acc.label + "」当前没有运行中的窗口", false);
        } else {
          notify(res.message || "优雅关闭超时，窗口锁尚未释放，为保护登录态未强杀，请稍后重试", true);
        }
        await loadPool(true);
      } catch (err) {
        notify(err && err.message ? err.message : "关闭窗口失败，请重试", true);
      } finally {
        endBusy();
      }
    }

    function appendNote(baseMsg, note) {
      const text = String(baseMsg || "").trim();
      const extra = String(note || "").trim();
      if (!extra) return text;
      if (!text) return extra;
      return text + "（" + extra + "）";
    }

    async function toggleAccountWindow(acc, action) {
      if (isBusy()) return;
      beginBusy();
      try {
        const startPoolReqSeq = poolReqSeq;
        const res = await apiRequest("POST", "/accounts/" + encodeURIComponent(acc.id) + "/window", { action });
        if (res.pool) {
          renderMutationPool(res.pool, startPoolReqSeq);
        } else {
          await loadPool(true);
        }
        const fallback =
          action === "hide"
            ? "已隐藏「" + acc.label + "」的自动化窗口"
            : "已显示「" + acc.label + "」的自动化窗口";
        notify(appendNote(res.message || fallback, res.note), false);
      } catch (err) {
        const note = err && err.data && err.data.note;
        const msg = err && err.message ? err.message : "切换窗口显示状态失败，请重试";
        notify(appendNote(msg, note), true);
      } finally {
        endBusy();
      }
    }

    async function restoreActiveWindow() {
      if (isBusy()) return;
      beginBusy();
      try {
        const res = await apiRequest("POST", "/restore-active", {});
        if (Array.isArray(res.manual_steps) && res.manual_steps.length > 0) {
          showManualSteps(res.account || null, res.manual_steps);
          notify(res.message || "请在 Safari 中打开对应描述文件窗口", false);
        } else if (res.needs_login) {
          notify(res.message || "活跃账号尚未保存登录态，请先点击「登录」打开登录窗口", true);
        } else if (res.already_running) {
          notify(res.message || "活跃账号窗口已在运行，无需重复恢复", false);
        } else if (res.restored || res.launched) {
          notify(appendNote(res.message || "已带本地登录态恢复活跃账号窗口", res.note), false);
        } else if (res.launch_command) {
          const copied = await tryCopyText(res.launch_command);
          notify(
            (res.message || "未能直接拉起窗口") +
              (copied ? "，已复制启动命令到剪贴板" : "，请手动执行：" + res.launch_command),
            !copied
          );
        } else {
          notify(res.message || "号池中暂无可恢复的活跃账号", false);
        }
        await loadPool(true);
      } catch (err) {
        notify(err && err.message ? err.message : "恢复活跃窗口失败，请重试", true);
      } finally {
        endBusy();
      }
    }

    function slotVersion(account) {
      return Number.isInteger(account.cred_version) ? account.cred_version : 0;
    }

    function targetChanged(account, uid, version) {
      return !account || String(uid || "") !== String(account.slot_uid || "") || version !== slotVersion(account);
    }

    function renderMutationPool(data, startPoolReqSeq) {
      // A newer reload owns the list, even if this mutation finishes later.
      if (startPoolReqSeq !== poolReqSeq) return;
      poolReqSeq += 1;
      renderPool(data);
    }

    function refreshAfterSave(editedId) {
      // A racing GET can still predate the commit. Let it finish before deciding
      // whether to re-read; never resurrect a slot that the GET already removed.
      if (pendingPoolRead) {
        pendingPoolRead.recheckId = editedId;
      } else if (!editedId || !poolState || (poolState.accounts || []).some(a => a.id === editedId)) {
        loadPool(true);
      }
    }

    function awaitingOwnVersion(account) {
      const save = twoStageEdit;
      if (!save || save.session !== editSessionSeq || !account ||
          String(account.slot_uid || "") !== editingSlotUid) return false;
      const version = slotVersion(account);
      if (save.committedVersion !== undefined) return version === save.committedVersion;
      if (version <= editingCredVersion) return false;
      // A GET may observe stage one before its response. Only that response may
      // authorize stage two, never the observed version by itself.
      save.observedVersion = Math.max(save.observedVersion || 0, version);
      return true;
    }

    function renderPool(data) {
      poolState = data;
      const summary = data.summary || { total: 0, active: 0, ready: 0, cooldown: 0, disabled: 0 };
      const settings = data.settings || { auto_switch: true, default_cooldown_minutes: 300 };
      const accounts = Array.isArray(data.accounts) ? data.accounts : [];
      if (formVisible && editingId) {
        const matchedEdit = accounts.find(a => a && a.id === editingId);
        if (targetChanged(matchedEdit, editingSlotUid, editingCredVersion) && !awaitingOwnVersion(matchedEdit)) {
          closeForm();
          notify("槽位已删除或更新，旧表单已关闭，请重新选择。", true);
        }
      }
      if (credTargetAccount) {
        const matchedCred = accounts.find(a => a && a.id === credTargetAccount.id);
        if (targetChanged(matchedCred, credTargetAccount.slot_uid, slotVersion(credTargetAccount))) {
          closeCredPanel();
          notify("槽位已删除或更新，旧凭据面板已关闭，请重新选择。", true);
        }
      }

      statusPill.textContent = "共 " + summary.total + " 个";
      if (data.active_account) {
        activeBadge.className = "tag tag-ok dot-pool-summary-chip";
        const activeIsApi = isApiBrowser(data.active_account.browser);
        const activeIsSafari = isSafariBrowser(data.active_account.browser);
        const activeTarget = activeIsApi
          ? "直连 API · 免浏览器"
          : activeIsSafari
            ? "Safari" + (data.active_account.safari_profile ? " · " + data.active_account.safari_profile : "")
            : browserDisplayName(data.active_account.browser) + " :" + data.active_account.debug_port;
        activeBadge.textContent = "活跃：" + data.active_account.label + " · " + activeTarget;
      } else {
        activeBadge.className = "tag tag-muted dot-pool-summary-chip";
        activeBadge.textContent = "无活跃号";
      }

      readyBadge.textContent = "待命 " + summary.ready;
      readyBadge.className = "dot-pool-stat-chip" + (summary.ready > 0 ? " is-ready" : "");
      cooldownBadge.textContent = "冷却 " + summary.cooldown;
      cooldownBadge.className = "dot-pool-stat-chip" + (summary.cooldown > 0 ? " is-warn" : "");

      const ps = data.persistence_summary || {};
      const savedCount = Number.isFinite(ps.saved)
        ? ps.saved
        : accounts.filter(a => a && a.session_state === "saved").length;
      const totalCount = Number.isFinite(ps.total) ? ps.total : summary.total;
      savedBadge.textContent = "已保存登录态 " + savedCount + "/" + totalCount;
      savedBadge.className = "dot-pool-stat-chip" + (savedCount > 0 ? " is-ready" : "");

      autoSwitchInput.checked = settings.auto_switch !== false;
      autoRestoreInput.checked = settings.auto_launch_active_on_start === true;
      autoMinimizeInput.checked =
        settings.auto_minimize_automation !== undefined
          ? settings.auto_minimize_automation !== false
          : data.auto_minimize_automation !== false;
      keepOnlyActiveInput.checked =
        settings.keep_only_active_running !== undefined
          ? settings.keep_only_active_running !== false
          : data.keep_only_active_running !== false;
      autoRefreshTokensInput.checked =
        settings.auto_refresh_tokens !== undefined
          ? settings.auto_refresh_tokens !== false
          : true;
      refreshLeadHint.textContent = formatLeadMinutes(settings.token_refresh_lead_minutes);
      cooldownInput.value = String(settings.default_cooldown_minutes || 300);
      if (document.activeElement !== solverInput) {
        solverInput.value = settings.flaresolverr_url || "";
      }

      listEl.replaceChildren();
      if (accounts.length === 0) {
        const emptyAddBtn = el(
          "button",
          {
            type: "button",
            className: "btn btn-tonal btn-sm",
            id: "dot-pool-empty-add-btn",
            onClick: () => openForm(null),
          },
          "+ 添加第一个账号"
        );
        listEl.append(
          el("div", { className: "dot-pool-empty" }, [
            el(
              "span",
              { className: "dot-pool-empty-text" },
              "尚未配置账号槽位 · 每个槽位独立浏览器 Profile，可突破单浏览器 2 号上限"
            ),
            emptyAddBtn,
          ])
        );
        applyBusyState();
        return;
      }

      for (const acc of accounts) {
        const meta = STATUS_META[acc.status] || STATUS_META.ready;
        let badgeText = meta.label;
        if (acc.status === "cooldown") {
          const cd = formatCooldownInfo(acc.cooldown_until);
          if (cd) badgeText += " · " + cd;
        }

        const apiSlot = isApiBrowser(acc.browser);
        const safariSlot = isSafariBrowser(acc.browser);
        const browserChipText = apiSlot
          ? "直连 API"
          : safariSlot
            ? browserDisplayName(acc.browser) + (acc.safari_profile ? " · " + acc.safari_profile : "")
            : browserDisplayName(acc.browser) + " :" + acc.debug_port;

        const headChildren = [
          el("span", { className: "dot-pool-dot", "aria-hidden": "true" }),
          el("strong", { className: "dot-pool-row-name" }, acc.label),
          el("span", { className: meta.cls + " dot-pool-status-tag" }, badgeText),
          el("span", { className: "dot-pool-chip dot-pool-mono" }, browserChipText),
          el(
            "span",
            { className: "dot-pool-chip dot-pool-mono" },
            "P" + (acc.priority != null ? acc.priority : 10)
          ),
        ];
        const apiCredMeta = apiSlot ? getApiCredentialMeta(acc) : null;
        if (apiSlot) {
          headChildren.push(
            el(
              "span",
              {
                className: apiCredMeta.cls,
                dataset: { credentialStatus: apiCredMeta.key },
                title: acc.token_expires_at ? "凭据过期时间：" + acc.token_expires_at : "",
              },
              apiCredMeta.label
            )
          );
          if (acc.auth_window_running) {
            headChildren.push(
              el(
                "span",
                {
                  className: "tag tag-warn dot-pool-running-tag",
                  title: "在弹出窗口登录 ChatGPT 后关闭窗口即可自动提取凭据，或点击「关闭并提取 Token」",
                },
                "登录窗口已打开"
              )
            );
          }
        } else {
          const sessionKey = acc.session_state || (safariSlot ? "managed_by_safari" : (acc.session_persisted ? "saved" : "not_logged_in"));
          const sessionMeta = SESSION_STATE_META[sessionKey];
          if (sessionMeta) {
            headChildren.push(
              el("span", { className: sessionMeta.cls, dataset: { sessionState: sessionKey } }, sessionMeta.label)
            );
          }
          if (acc.window_running) {
            if (acc.automation_ready) {
              headChildren.push(
                el(
                  "span",
                  {
                    className: "tag tag-ok dot-pool-running-tag",
                    title: "自动化窗口只给 dotctl 用：不要在这里登录或授权插件。需要时先点「关闭窗口」，再点「登录」",
                  },
                  "运行中（自动化）"
                )
              );
              if (acc.window_state === "minimized") {
                headChildren.push(
                  el(
                    "span",
                    {
                      className: "tag tag-muted dot-pool-window-state-tag",
                      title: "自动化窗口当前已最小化在后台运行",
                    },
                    "已隐藏"
                  )
                );
              }
            } else {
              headChildren.push(
                el(
                  "span",
                  {
                    className: "tag tag-warn dot-pool-running-tag",
                    title: "在这个窗口登录、打开 Dot 页面一次并创建 / 授权插件，完成后关闭它",
                  },
                  "登录窗口已打开"
                )
              );
            }
          }
        }
        const head = el("div", { className: "dot-pool-row-head" }, headChildren);

        const metaParts = [];
        if (apiSlot) {
          const fullRoomId = String(acc.room_id || "").trim();
          metaParts.push(
            el(
              "span",
              {
                className: "dot-pool-profile-path dot-pool-mono",
                title: fullRoomId ? "Dot Room ID：" + fullRoomId : "未绑定 Room，导入凭据时将自动发现",
              },
              fullRoomId ? "Room: " + truncateRoomId(fullRoomId) : "Room: 未绑定"
            )
          );
          const email = String(acc.account_email || acc.email || "").trim();
          if (email) {
            metaParts.push(el("span", { className: "dot-pool-meta-sep", "aria-hidden": "true" }, "·"));
            metaParts.push(
              el(
                "span",
                { className: "dot-pool-meta-item dot-pool-mono", title: email },
                email
              )
            );
          }
          if (acc.auth_browser) {
            metaParts.push(el("span", { className: "dot-pool-meta-sep", "aria-hidden": "true" }, "·"));
            metaParts.push(
              el(
                "span",
                { className: "dot-pool-meta-item", title: "绑定的登录态浏览器：" + browserDisplayName(acc.auth_browser) },
                "登录态：" + browserDisplayName(acc.auth_browser)
              )
            );
          }
        } else if (safariSlot) {
          metaParts.push(
            el(
              "span",
              {
                className: "dot-pool-profile-path",
                title: "Safari 描述文件名称：" + (acc.safari_profile || "未填写"),
              },
              "描述文件：" + (acc.safari_profile || "未填写")
            )
          );
          if (acc.dot_url) {
            metaParts.push(el("span", { className: "dot-pool-meta-sep", "aria-hidden": "true" }, "·"));
            metaParts.push(
              el(
                "span",
                { className: "dot-pool-profile-path dot-pool-mono", title: acc.dot_url },
                acc.dot_url
              )
            );
          } else {
            metaParts.push(el("span", { className: "dot-pool-meta-sep", "aria-hidden": "true" }, "·"));
            metaParts.push(el("span", { className: "dot-pool-meta-item" }, "未填 Dot 页面地址"));
          }
        } else {
          const profileText = acc.profile_dir || "自动隔离目录";
          metaParts.push(
            el(
              "span",
              {
                className: "dot-pool-profile-path dot-pool-mono",
                title: acc.profile_dir ? "Profile 目录：" + acc.profile_dir : "首次拉起或保存时自动创建独立隔离目录",
              },
              profileText
            )
          );
          if (acc.dot_url) {
            metaParts.push(el("span", { className: "dot-pool-meta-sep", "aria-hidden": "true" }, "·"));
            metaParts.push(
              el(
                "span",
                { className: "dot-pool-profile-path dot-pool-mono", title: acc.dot_url },
                acc.dot_url
              )
            );
          }
        }
        if (acc.last_token_refresh_at) {
          const refreshedAt = formatShortTime(acc.last_token_refresh_at);
          if (refreshedAt) {
            metaParts.push(el("span", { className: "dot-pool-meta-sep", "aria-hidden": "true" }, "·"));
            metaParts.push(
              el(
                "span",
                { className: "dot-pool-meta-item", title: "最近一次自动续期：" + acc.last_token_refresh_at },
                "上次续期：" + refreshedAt
              )
            );
          }
        }
        if (acc.last_token_refresh_error) {
          const safeErr = sanitizeErrorDisplay(acc.last_token_refresh_error);
          if (safeErr) {
            metaParts.push(el("span", { className: "dot-pool-meta-sep", "aria-hidden": "true" }, "·"));
            metaParts.push(
              el(
                "span",
                { className: "dot-pool-meta-reason", title: safeErr },
                "续期异常：" + safeErr
              )
            );
          }
        }
        if (acc.limit_hit_count > 0) {
          metaParts.push(el("span", { className: "dot-pool-meta-sep", "aria-hidden": "true" }, "·"));
          metaParts.push(el("span", { className: "dot-pool-meta-item" }, "限额 " + acc.limit_hit_count + " 次"));
        }
        if (acc.limit_reason) {
          metaParts.push(el("span", { className: "dot-pool-meta-sep", "aria-hidden": "true" }, "·"));
          metaParts.push(
            el(
              "span",
              { className: "dot-pool-meta-reason", title: acc.limit_reason },
              acc.limit_reason
            )
          );
        }

        const actions = [];
        if (apiSlot) {
          const canExtract = canApiAutoRefresh(acc);
          if (acc.auth_window_running) {
            actions.push(
              el("button", {
                type: "button",
                className: "btn btn-sm dot-pool-btn-launch",
                dataset: { action: "stop-and-extract" },
                title: "优雅关闭登录窗口并自动从已保存登录态提取加密凭据",
                onClick: () => stopAndExtractApiToken(acc),
              }, "关闭并提取 Token")
            );
            actions.push(
              el("button", {
                type: "button",
                className: "btn btn-ghost btn-sm dot-pool-btn-stop",
                title: "优雅关闭登录窗口并刷盘保存登录态",
                onClick: () => stopAccountWindow(acc),
              }, "关闭窗口")
            );
          } else if (apiCredMeta && apiCredMeta.key === "missing") {
            actions.push(
              el("button", {
                type: "button",
                className: "btn btn-sm dot-pool-btn-launch",
                dataset: { action: "api-login" },
                title: "弹出内置浏览器登录 ChatGPT、打开 Dot 并配置好 MCP，完成后关闭窗口即可自动提取加密凭据",
                onClick: () => launchApiAuthWindow(acc),
              }, "登录获取凭据")
            );
            if (canExtract) {
              actions.push(
                el("button", {
                  type: "button",
                  className: "btn btn-tonal btn-sm",
                  dataset: { action: "extract-refresh" },
                  title: "使用隐藏浏览器从已保存登录态提取 Access Token",
                  onClick: () => extractAccountToken(acc, false),
                }, "提取凭据")
              );
            }
          } else {
            if (canExtract) {
              actions.push(
                el("button", {
                  type: "button",
                  className: "btn btn-sm dot-pool-btn-launch",
                  dataset: { action: "extract-refresh" },
                  title: "使用隐藏浏览器从已保存登录态重新提取并续期 Access Token",
                  onClick: () => extractAccountToken(acc, false),
                }, "隐藏续期 Token")
              );
            }
            actions.push(
              el("button", {
                type: "button",
                className: canExtract ? "btn btn-ghost btn-sm" : "btn btn-sm dot-pool-btn-launch",
                dataset: { action: "api-login" },
                title: "打开隔离登录窗口重新登录 ChatGPT（例如登录态失效或需要过验证时）",
                onClick: () => launchApiAuthWindow(acc),
              }, "登录窗口")
            );
          }
          actions.push(
            el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              title: "粘贴或上传 https://chatgpt.com/api/auth/session JSON 导入加密凭据（兜底方式）",
              onClick: () => openCredPanel(acc),
            }, "导入凭据")
          );
          actions.push(
            el("button", {
              type: "button",
              className: "btn btn-tonal btn-sm",
              title: "使用已保存的加密凭据检测 ChatGPT Dot API 连通性",
              onClick: () => verifyAccountApi(acc),
            }, "检测连通")
          );
          if (acc.status !== "active" && acc.status !== "disabled") {
            actions.push(
              el("button", {
                type: "button",
                className: "btn btn-tonal btn-sm",
                onClick: () =>
                  runAction(
                    () => apiRequest("POST", "/activate", { account_id: acc.id }),
                    "已切换到「" + acc.label + "」"
                  ),
              }, "设为激活")
            );
          }
          if (acc.status === "cooldown" || acc.status === "disabled") {
            actions.push(
              el("button", {
                type: "button",
                className: acc.status === "disabled" ? "btn btn-tonal btn-sm" : "btn btn-ghost btn-sm",
                onClick: () =>
                  runAction(
                    () => apiRequest("POST", "/recover", { account_id: acc.id }),
                    "已将「" + acc.label + "」恢复为待命"
                  ),
              }, "恢复")
            );
          }
          if (acc.status === "active" || acc.status === "ready") {
            actions.push(
              el("button", {
                type: "button",
                className: "btn btn-ghost btn-sm",
                title: "标记此槽位触发限额并切换到下一个可用号",
                onClick: () =>
                  runAction(
                    () => apiRequest("POST", "/report-limit", { account_id: acc.id, reason: "手动标记限额" }),
                    null
                  ),
              }, "标限切号")
            );
          }
          actions.push(
            el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              onClick: () => openForm(acc),
            }, "编辑")
          );
        } else {
          const canIsolate = isIsolationSupported(acc);
          actions.push(
            el("button", {
              type: "button",
              className: "btn btn-sm dot-pool-btn-launch",
              disabled: !canIsolate,
              dataset: canIsolate ? {} : { alwaysDisabled: "true" },
              title: safariSlot
                ? "查看在 Safari 对应描述文件窗口中登录与配置的步骤"
                : canIsolate
                  ? "打开登录窗口：在里面登录 ChatGPT、打开 Dot 页面一次，并在这里创建和授权插件，完成后关闭窗口；之后 dotctl 会以自动化模式重新打开它。不要在自动化窗口里登录或授权"
                  : acc.launch_warning || "当前浏览器暂不支持隔离启动",
              onClick: () => launchAccountWindow(acc),
            }, "登录")
          );

          if (canAutoExtractToken(acc)) {
            actions.push(
              el("button", {
                type: "button",
                className: "btn btn-tonal btn-sm",
                dataset: { action: "extract-switch-api" },
                title: "使用隐藏浏览器从该槽位登录态自动提取 Access Token 并切入直连 API 模式",
                onClick: () => extractAccountToken(acc, true),
              }, "提取 Token 转 API")
            );
          }

          if (acc.window_running && acc.automation_ready && !safariSlot) {
            const isMinimized = acc.window_state === "minimized";
            const nextAction = isMinimized ? "show" : "hide";
            actions.push(
              el("button", {
                type: "button",
                className: "btn btn-ghost btn-sm dot-pool-btn-window",
                dataset: { windowAction: nextAction },
                title: isMinimized
                  ? "恢复显示该账号的自动化浏览器窗口"
                  : "最小化隐藏该账号的自动化浏览器窗口",
                onClick: () => toggleAccountWindow(acc, nextAction),
              }, isMinimized ? "显示窗口" : "隐藏窗口")
            );
          }

          if (acc.window_running && !safariSlot) {
            actions.push(
              el("button", {
                type: "button",
                className: "btn btn-ghost btn-sm dot-pool-btn-stop",
                title: "优雅关闭浏览器窗口并刷盘保存登录态",
                onClick: () => stopAccountWindow(acc),
              }, "关闭窗口")
            );
          }

          if (acc.status !== "active" && acc.status !== "disabled") {
            actions.push(
              el("button", {
                type: "button",
                className: "btn btn-tonal btn-sm",
                onClick: () =>
                  runAction(
                    () => apiRequest("POST", "/activate", { account_id: acc.id }),
                    "已切换到「" + acc.label + "」"
                  ),
              }, "设为当前")
            );
          }
          if (acc.status === "cooldown" || acc.status === "disabled") {
            actions.push(
              el("button", {
                type: "button",
                className: acc.status === "disabled" ? "btn btn-tonal btn-sm" : "btn btn-ghost btn-sm",
                onClick: () =>
                  runAction(
                    () => apiRequest("POST", "/recover", { account_id: acc.id }),
                    "已将「" + acc.label + "」恢复为待命"
                  ),
              }, "恢复待命")
            );
          }
          if (acc.status === "active" || acc.status === "ready") {
            actions.push(
              el("button", {
                type: "button",
                className: "btn btn-ghost btn-sm",
                title: "标记此槽位触发限额并切换到下一个可用号",
                onClick: () =>
                  runAction(
                    () => apiRequest("POST", "/report-limit", { account_id: acc.id, reason: "手动标记限额" }),
                    null
                  ),
              }, "标限切号")
            );
          }
          actions.push(
            el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              onClick: () => openForm(acc),
            }, "编辑")
          );
        }
        let pendingDeletePath = "";
        const deleteBtn = el("button", {
          type: "button",
          className: "btn btn-ghost btn-sm dot-pool-btn-danger-ghost",
          onClick: () => {
            if (!pendingDeletePath) {
              pendingDeletePath = "/accounts/" + encodeURIComponent(acc.id) +
                "?expected_slot_uid=" + encodeURIComponent(String(acc.slot_uid || "")) +
                "&expected_cred_version=" + slotVersion(acc);
              deleteBtn.textContent = "确认删除?";
              clearTimeout(deleteBtn._confirmTimer);
              deleteBtn._confirmTimer = setTimeout(() => {
                pendingDeletePath = "";
                deleteBtn.textContent = "删除";
              }, 3000);
              return;
            }
            clearTimeout(deleteBtn._confirmTimer);
            const path = pendingDeletePath;
            pendingDeletePath = "";
            deleteBtn.textContent = "删除";
            runAction(
              action => {
                action.editedId = acc.id;
                return apiRequest("DELETE", path);
              },
              "已删除槽位「" + acc.label + "」",
              err => {
                if (!isStaleSave(err)) return;
                loadPool(true);
                return "槽位已变更或删除，本次未删除，请重新确认。";
              }
            );
          },
        }, "删除");
        actions.push(deleteBtn);

        const row = el(
          "div",
          {
            className: "dot-pool-row " + meta.rowCls,
            role: "listitem",
            dataset: { accountId: acc.id, status: acc.status || "ready" },
          },
          [
            el("div", { className: "dot-pool-row-main" }, [
              head,
              el("div", { className: "dot-pool-row-meta" }, metaParts),
            ]),
            el("div", { className: "dot-pool-row-actions" }, actions),
          ]
        );
        listEl.append(row);
      }
      applyBusyState();
    }

    function isStaleSave(err) {
      const code = err && err.data && err.data.error_code;
      if (code) return code === "ACCOUNT_STALE" || code === "ACCOUNT_DELETED";
      return err && (err.status === 409 || err.status === 404);
    }

    function refreshStaleSave(err, startPoolReqSeq, sameSession, close) {
      if (!isStaleSave(err)) return;
      if (sameSession) close();
      // Cancellation is not a reload. Only skip if a newer snapshot already invalidated the target.
      if (sameSession || startPoolReqSeq === poolReqSeq) loadPool(true);
    }

    async function runAction(fn, okToast, onError) {
      if (isBusy()) {
        if (typeof onError === "function") onError();
        return;
      }
      const action = { poolSeq: poolReqSeq };
      beginBusy();
      try {
        const res = await fn(action);
        const nextPool = res.pool || (res.accounts ? res : null);
        if (action.editedId !== undefined && action.poolSeq !== poolReqSeq && !res.skipReload) {
          refreshAfterSave(action.editedId);
        } else if (nextPool) {
          renderMutationPool(nextPool, action.poolSeq);
        } else if (action.poolSeq === poolReqSeq && !res.skipReload) {
          await loadPool(true);
        }
        const msg = appendNote(okToast || res.message, res.note);
        if (msg) notify(msg, false);
      } catch (err) {
        const hint = typeof onError === "function" && onError(err, action.poolSeq);
        notify(hint || (err && err.message) || "操作失败，请重试", true);
      } finally {
        if (twoStageEdit === action) {
          twoStageEdit = null;
          if (action.session === editSessionSeq && action.observedVersion !== undefined &&
              action.committedVersion === undefined) closeForm();
        }
        endBusy();
      }
    }

    function getBbJob(data) {
      return (data && (data.job || data.install_job)) || { status: "idle" };
    }

    function getBbJobStatus(job) {
      return (job && (job.status || job.state)) || "idle";
    }

    function isBbJobActive(job) {
      const st = getBbJobStatus(job);
      return ["resolving", "downloading", "verifying", "extracting"].includes(st);
    }

    function stopBbPoll() {
      bbPollActive = false;
      bbPollFailCount = 0;
      bbPollToken += 1;
      if (bbPollTimer !== null) {
        clearTimeout(bbPollTimer);
        bbPollTimer = null;
      }
    }

    function scheduleBbPoll() {
      if (!bbPollActive || document.hidden || bbPollTimer !== null || bbPollInFlight) return;
      bbPollTimer = setTimeout(runBbPollOnce, 1000);
    }

    async function runBbPollOnce() {
      bbPollTimer = null;
      if (!bbPollActive || document.hidden || bbPollInFlight) return;
      const token = ++bbPollToken;
      const seq = ++bbReqSeq;
      bbPollInFlight = true;
      try {
        const data = await bbApiRequest("GET", "");
        if (token !== bbPollToken || !bbPollActive || seq !== bbReqSeq) return;
        bbPollFailCount = 0;
        const wasActive = isBbJobActive(getBbJob(bbState));
        const job = getBbJob(data);
        const jobStatus = getBbJobStatus(job);
        renderBuiltinBrowser(data);
        if (!isBbJobActive(job)) {
          stopBbPoll();
          if (wasActive && jobStatus === "done") {
            notify("内置浏览器安装完成（Firefox ESR " + (data.version || "") + "）", false);
            loadPool(true);
          } else if (wasActive && jobStatus === "error") {
            notify("内置浏览器安装失败：" + (job.error || job.message || "未知错误"), true);
          }
        }
      } catch (_) {
        if (token === bbPollToken && bbPollActive && seq === bbReqSeq) {
          bbPollFailCount += 1;
          if (bbPollFailCount >= 4) {
            stopBbPoll();
            notify("状态刷新失败，请点刷新", true);
          }
        }
      } finally {
        bbPollInFlight = false;
        if (bbPollActive && !document.hidden) {
          scheduleBbPoll();
        }
      }
    }

    function startBbPoll() {
      bbPollActive = true;
      bbPollFailCount = 0;
      if (!document.hidden) {
        scheduleBbPoll();
      }
    }

    function renderBuiltinBrowser(data) {
      bbState = data;
      const ctx = studioContext();
      const lockedOrRemote = ctx.locked || ctx.local === false;
      const job = getBbJob(data);
      const jobStatus = getBbJobStatus(job);
      const active = isBbJobActive(job);

      bbProgressBar.hidden = !active;
      if (!active) {
        bbProgressBar.setAttribute("aria-valuenow", "0");
        bbProgressFill.style.width = "0%";
      }
      bbSubText.hidden = true;
      bbSubText.textContent = "";

      if (data && data.supported === false) {
        stopBbPoll();
        bbStatusText.textContent = "内置浏览器：当前平台不支持";
        if (data.unsupported_reason) {
          bbSubText.textContent = String(data.unsupported_reason).slice(0, 120);
          bbSubText.hidden = false;
        }
        bbInstallBtn.hidden = true;
        bbInstallBtn.textContent = "安装内置浏览器";
        bbInstallBtn.disabled = true;
        bbCheckUpdateBtn.hidden = true;
        bbUninstallBtn.hidden = true;
        return;
      }

      if (active) {
        const pct = Number.isFinite(job.percent) ? Math.max(0, Math.min(100, Math.round(job.percent))) : 0;
        let label = "内置浏览器：准备下载…";
        if (jobStatus === "downloading") {
          label = "内置浏览器：正在下载 " + pct + "%";
        } else if (jobStatus === "verifying") {
          label = "内置浏览器：正在校验 SHA256…";
        } else if (jobStatus === "extracting") {
          label = "内置浏览器：正在解压安装…";
        }
        bbStatusText.textContent = label;
        bbProgressBar.setAttribute("aria-valuenow", String(pct));
        bbProgressFill.style.width = (jobStatus === "downloading" ? pct : 100) + "%";
        if (job.version) {
          bbSubText.textContent = "Firefox ESR " + job.version;
          bbSubText.hidden = false;
        }
        bbInstallBtn.hidden = false;
        bbInstallBtn.textContent = "安装中…";
        bbInstallBtn.disabled = true;
        bbCheckUpdateBtn.hidden = true;
        bbUninstallBtn.hidden = true;
        startBbPoll();
        return;
      }

      stopBbPoll();

      if (data && data.installed) {
        bbStatusText.textContent = "内置浏览器：Firefox ESR " + (data.version || "");
        if (data.update_available && data.latest_version) {
          bbSubText.textContent = "有新版本 " + data.latest_version;
          bbSubText.hidden = false;
          bbInstallBtn.hidden = false;
          bbInstallBtn.textContent = "升级到 " + data.latest_version;
          bbInstallBtn.disabled = bbBusy || lockedOrRemote;
        } else {
          bbInstallBtn.hidden = true;
          bbInstallBtn.textContent = "安装内置浏览器";
          bbInstallBtn.disabled = false;
        }
        bbCheckUpdateBtn.hidden = false;
        bbCheckUpdateBtn.disabled = bbBusy || lockedOrRemote;
        bbUninstallBtn.hidden = false;
        bbUninstallBtn.disabled = bbBusy || lockedOrRemote;
      } else {
        bbStatusText.textContent = "内置浏览器：未安装";
        if (jobStatus === "error" && (job.error || job.message)) {
          bbSubText.textContent = "上次失败：" + String(job.error || job.message).slice(0, 120);
          bbSubText.hidden = false;
        }
        bbInstallBtn.hidden = false;
        bbInstallBtn.textContent = jobStatus === "error" ? "重试安装" : "安装内置浏览器";
        bbInstallBtn.disabled = bbBusy || lockedOrRemote;
        bbCheckUpdateBtn.hidden = true;
        bbUninstallBtn.hidden = true;
      }
    }

    async function loadBuiltinBrowser(silent) {
      const ctx = studioContext();
      if (ctx.locked || ctx.local === false) {
        bbReqSeq += 1;
        bbStatusText.textContent = "内置浏览器：" + (ctx.locked ? "请先解锁" : "仅限本机");
        bbSubText.hidden = true;
        bbSubText.textContent = "";
        bbInstallBtn.hidden = true;
        bbInstallBtn.textContent = "安装内置浏览器";
        bbInstallBtn.disabled = true;
        bbCheckUpdateBtn.hidden = true;
        bbUninstallBtn.hidden = true;
        bbProgressBar.hidden = true;
        stopBbPoll();
        return;
      }
      const seq = ++bbReqSeq;
      try {
        const data = await bbApiRequest("GET", "");
        if (seq !== bbReqSeq) return;
        renderBuiltinBrowser(data);
      } catch (err) {
        if (seq !== bbReqSeq) return;
        bbStatusText.textContent = "内置浏览器：状态读取失败";
        if (!silent) notify(err && err.message ? err.message : "读取内置浏览器状态失败", true);
      }
    }

    bbInstallBtn.addEventListener("click", async () => {
      if (bbBusy) return;
      bbBusy = true;
      bbInstallBtn.disabled = true;
      const seq = ++bbReqSeq;
      try {
        const data = await bbApiRequest("POST", "/install", {});
        const nextJob = data.job || getBbJob(bbState);
        const nextJobStatus = getBbJobStatus(nextJob);
        if (seq !== bbReqSeq) {
          if (isBbJobActive(nextJob)) {
            await loadBuiltinBrowser(true);
          }
          return;
        }
        if (isBbJobActive(nextJob)) {
          renderBuiltinBrowser(Object.assign({}, bbState || {}, { job: nextJob }));
          notify(data.message || "开始下载内置浏览器（Firefox ESR）…", false);
        } else {
          await loadBuiltinBrowser(true);
          if (nextJobStatus === "done") {
            const ver = (bbState && bbState.version) || nextJob.version || "";
            notify("内置浏览器安装完成（Firefox ESR " + ver + "）", false);
            loadPool(true);
          } else if (nextJobStatus === "error") {
            notify("内置浏览器安装失败：" + (nextJob.error || nextJob.message || "未知错误"), true);
          } else if (data.message) {
            notify(data.message, false);
          }
        }
      } catch (err) {
        if (seq !== bbReqSeq) return;
        notify(err && err.message ? err.message : "启动安装失败", true);
      } finally {
        bbBusy = false;
        const curCtx = studioContext();
        if (bbState && !curCtx.locked && curCtx.local !== false && !isBbJobActive(getBbJob(bbState))) {
          renderBuiltinBrowser(bbState);
        }
      }
    });

    bbCheckUpdateBtn.addEventListener("click", async () => {
      if (bbBusy) return;
      bbBusy = true;
      bbCheckUpdateBtn.disabled = true;
      const seq = ++bbReqSeq;
      try {
        const data = await bbApiRequest("POST", "/check-update", {});
        if (seq !== bbReqSeq) return;
        renderBuiltinBrowser(
          Object.assign({}, bbState || {}, {
            installed: data.installed,
            version: data.current_version || (bbState && bbState.version) || "",
            update_available: !!data.update_available,
            latest_version: data.latest_version || "",
          })
        );
        if (data.update_available && data.latest_version) {
          notify("发现新版本：Firefox ESR " + data.latest_version, false);
        } else {
          notify(data.message || "当前已是最新 Firefox ESR 版本", false);
        }
      } catch (err) {
        if (seq !== bbReqSeq) return;
        notify(err && err.message ? err.message : "检查更新失败", true);
      } finally {
        bbBusy = false;
        const curCtx = studioContext();
        if (bbState && !curCtx.locked && curCtx.local !== false) {
          renderBuiltinBrowser(bbState);
        }
      }
    });

    bbUninstallBtn.addEventListener("click", async () => {
      if (bbBusy) return;
      if (bbUninstallBtn.dataset.confirmUninstall !== "1") {
        bbUninstallBtn.dataset.confirmUninstall = "1";
        bbUninstallBtn.textContent = "确认卸载?";
        clearTimeout(bbUninstallBtn._confirmTimer);
        bbUninstallBtn._confirmTimer = setTimeout(() => {
          bbUninstallBtn.dataset.confirmUninstall = "";
          bbUninstallBtn.textContent = "卸载";
        }, 3000);
        return;
      }
      clearTimeout(bbUninstallBtn._confirmTimer);
      bbUninstallBtn.dataset.confirmUninstall = "";
      bbUninstallBtn.textContent = "卸载";
      bbBusy = true;
      bbUninstallBtn.disabled = true;
      const seq = ++bbReqSeq;
      try {
        await bbApiRequest("POST", "/uninstall", {});
        if (seq !== bbReqSeq) return;
        await loadBuiltinBrowser(true);
        notify("已卸载内置浏览器", false);
        loadPool(true);
      } catch (err) {
        if (seq !== bbReqSeq) return;
        notify(err && err.message ? err.message : "卸载内置浏览器失败", true);
      } finally {
        bbBusy = false;
        const curCtx = studioContext();
        if (bbState && !curCtx.locked && curCtx.local !== false) {
          renderBuiltinBrowser(bbState);
        }
      }
    });

    async function loadPool(silent) {
      const ctx = studioContext();
      if (ctx.locked || ctx.local === false) {
        poolReqSeq += 1;
        statusPill.textContent = ctx.locked ? "请先解锁" : "仅限本机";
        applyBusyState();
        loadBuiltinBrowser(true);
        return;
      }
      const reqSeq = ++poolReqSeq;
      const read = {};
      pendingPoolRead = read;
      beginBusy();
      try {
        const [data] = await Promise.all([apiRequest("GET", ""), loadBuiltinBrowser(true)]);
        if (reqSeq !== poolReqSeq) return;
        renderPool(data);
      } catch (err) {
        if (reqSeq !== poolReqSeq) return;
        statusPill.textContent = "读取失败";
        if (!silent) notify(err && err.message ? err.message : "读取号池状态失败", true);
      } finally {
        if (pendingPoolRead === read) {
          pendingPoolRead = null;
          if (reqSeq === poolReqSeq && read.recheckId !== undefined) refreshAfterSave(read.recheckId);
        }
        endBusy();
      }
    }

    addBtn.addEventListener("click", () => {
      if (formVisible && !editingId) closeForm();
      else openForm(null);
    });
    refreshBtn.addEventListener("click", () => loadPool(false));
    restoreActiveBtn.addEventListener("click", restoreActiveWindow);
    formCancelBtn.addEventListener("click", closeForm);
    credPanelCloseBtn.addEventListener("click", closeCredPanel);
    credPanelCancelBtn.addEventListener("click", closeCredPanel);
    manualGuideCloseBtn.addEventListener("click", closeManualSteps);
    inputBrowser.addEventListener("change", syncBrowserFields);

    credPanelEl.addEventListener("submit", e => {
      e.preventDefault();
      if (!credTargetAccount) return;
      if (credFileReadPending) {
        notify("正在读取凭据文件，请稍候", true);
        return;
      }
      const rawCred = credPanelTextarea.value.trim();
      if (!rawCred) {
        notify("请粘贴 session JSON 或选择凭据文件", true);
        credPanelTextarea.focus({ preventScroll: true });
        return;
      }
      const seq = credSessionSeq;
      const target = credTargetAccount;
      const roomId = credPanelRoomInput.value.trim();
      const credBody = {
        credential_input: rawCred, room_id: roomId, skip_probe: false,
        expected_slot_uid: String(target.slot_uid || ""),
        expected_cred_version: slotVersion(target),
      };
      runAction(async action => {
        action.editedId = target.id;
        const res = await apiRequest(
          "POST",
          "/accounts/" + encodeURIComponent(target.id) + "/credentials",
          credBody
        );
        if (seq === credSessionSeq) closeCredPanel();
        return Object.assign({}, res, { message: formatCredentialImportToast(target.label, res) });
      }, null, (err, startSeq) => refreshStaleSave(err, startSeq, seq === credSessionSeq, closeCredPanel));
    });

    autoSwitchInput.addEventListener("change", () => {
      const target = autoSwitchInput.checked;
      runAction(
        () => apiRequest("POST", "/settings", { auto_switch: target }),
        target ? "已开启限额自动切号" : "已关闭限额自动切号",
        () => {
          const settings = (poolState && poolState.settings) || {};
          autoSwitchInput.checked = settings.auto_switch !== false;
        }
      );
    });

    autoRestoreInput.addEventListener("change", () => {
      const target = autoRestoreInput.checked;
      runAction(
        () => apiRequest("POST", "/settings", { auto_launch_active_on_start: target }),
        target ? "已开启服务启动时自动恢复活跃窗口" : "已关闭服务启动时自动恢复活跃窗口",
        () => {
          const settings = (poolState && poolState.settings) || {};
          autoRestoreInput.checked = settings.auto_launch_active_on_start === true;
        }
      );
    });

    autoMinimizeInput.addEventListener("change", () => {
      const target = autoMinimizeInput.checked;
      runAction(
        () => apiRequest("POST", "/settings", { auto_minimize_automation: target }),
        target ? "已开启启动后自动最小化" : "已关闭启动后自动最小化",
        () => {
          const settings = (poolState && poolState.settings) || {};
          autoMinimizeInput.checked = settings.auto_minimize_automation !== false;
        }
      );
    });

    keepOnlyActiveInput.addEventListener("change", () => {
      const target = keepOnlyActiveInput.checked;
      runAction(
        () => apiRequest("POST", "/settings", { keep_only_active_running: target }),
        target ? "已开启仅保留当前账号常驻（省内存）" : "已关闭仅保留当前账号常驻",
        () => {
          const settings = (poolState && poolState.settings) || {};
          keepOnlyActiveInput.checked = settings.keep_only_active_running !== false;
        }
      );
    });

    autoRefreshTokensInput.addEventListener("change", () => {
      const target = autoRefreshTokensInput.checked;
      runAction(
        () => apiRequest("POST", "/settings", { auto_refresh_tokens: target }),
        target ? "已开启 Token 到期前自动隐藏续期" : "已关闭 Token 到期前自动隐藏续期",
        () => {
          const settings = (poolState && poolState.settings) || {};
          autoRefreshTokensInput.checked = settings.auto_refresh_tokens !== false;
        }
      );
    });

    saveSolverBtn.addEventListener("click", () => {
      const url = solverInput.value.trim();
      runAction(
        () => apiRequest("POST", "/settings", { flaresolverr_url: url }),
        url ? "已保存 FlareSolverr 地址：" + url : "已关闭 FlareSolverr"
      );
    });

    saveSettingsBtn.addEventListener("click", () => {
      const mins = Number(cooldownInput.value);
      if (!Number.isInteger(mins) || mins < 1 || mins > 43200) {
        notify("冷却分钟数请填写 1-43200 之间的整数", true);
        return;
      }
      runAction(
        () => apiRequest("POST", "/settings", { default_cooldown_minutes: mins }),
        "已保存默认冷却时长：" + mins + " 分钟"
      );
    });

    formEl.addEventListener("submit", e => {
      e.preventDefault();
      if (!formVisible) return;
      if (formFileReadPending) {
        notify("正在读取凭据文件，请稍候", true);
        return;
      }
      const label = inputLabel.value.trim();
      if (!label) {
        notify("请填写账号别名", true);
        inputLabel.focus({ preventScroll: true });
        return;
      }
      const browser = inputBrowser.value || "builtin";
      const safari = isSafariBrowser(browser);
      const api = isApiBrowser(browser);
      const safariProfile = inputSafariProfile.value.trim();
      if (safari && !safariProfile) {
        notify("请填写 Safari 描述文件名称", true);
        inputSafariProfile.focus({ preventScroll: true });
        return;
      }
      const roomId = api ? inputRoomId.value.trim() : "";
      const rawCred = api ? inputCredentials.value.trim() : "";
      const authBrowser = api ? String(inputAuthBrowser.value || "").trim().toLowerCase() : "";
      const payload = {
        label,
        browser,
        safari_profile: safari ? safariProfile : "",
        dot_url: api ? "" : inputDotUrl.value.trim(),
        priority: Number(inputPriority.value || 10),
        status: inputStatus.value || "ready",
      };
      if (!api) {
        payload.profile_dir = safari ? "" : inputProfile.value.trim();
      } else {
        payload.room_id = roomId;
        payload.auth_browser = authBrowser;
      }
      const seq = editSessionSeq;
      const capturedTargetId = editingId;
      const capturedSlotUid = editingSlotUid;
      const capturedCredVersion = editingCredVersion;
      if (capturedTargetId) {
        payload.id = capturedTargetId;
        payload.require_existing = true;
        payload.expected_slot_uid = capturedSlotUid;
        payload.expected_cred_version = capturedCredVersion;
      } else {
        payload.require_new = true;
      }
      const rawPort = inputPort.value.trim();
      if (!safari && !api && rawPort !== "") {
        const port = Number(rawPort);
        if (!Number.isInteger(port) || port < 1024 || port > 65535) {
          notify("调试端口必须是 1024-65535 之间的整数", true);
          inputPort.focus({ preventScroll: true });
          return;
        }
        payload.debug_port = port;
      }
      // Partial updates must not write back unchanged fields from an older editor.
      if (editingInitial && browser === editingInitial.browser) {
        for (const key of ["debug_port", "priority", "dot_url"]) {
          if (payload[key] === editingInitial[key]) delete payload[key];
        }
      }
      const wasEditing = !!capturedTargetId;
      runAction(async action => {
        action.editedId = capturedTargetId;
        if (api && rawCred) {
          action.session = seq;
          twoStageEdit = action;
        }
        const res = await apiRequest("POST", "/accounts", payload);
        const targetId = capturedTargetId || (res.account && res.account.id) || res.id || "";
        if (api && rawCred && targetId) {
          if (seq !== editSessionSeq) {
            return { message: "账号状态已更新，已取消过时的凭据写入", skipReload: true };
          }
          const stage2Body = {
            credential_input: rawCred, room_id: roomId, skip_probe: false,
            expected_slot_uid: res.account && res.account.slot_uid != null
              ? String(res.account.slot_uid) : capturedSlotUid,
            expected_cred_version: res.account && Number.isInteger(res.account.cred_version)
              ? res.account.cred_version : (capturedCredVersion || 0),
          };
          if ((capturedTargetId && (stage2Body.expected_slot_uid !== capturedSlotUid ||
              (res.account && res.account.id && res.account.id !== capturedTargetId))) ||
              (action.observedVersion !== undefined && action.observedVersion !== stage2Body.expected_cred_version)) {
            throw Object.assign(new Error("槽位已变更，已取消过时的凭据写入。"), {
              status: 409, data: { error_code: "ACCOUNT_STALE" },
            });
          }
          action.committedVersion = stage2Body.expected_cred_version;
          // Use a fresh fence for stage two only. On failure, the stage-one
          // response is still older than any intervening GET.
          const firstPoolSeq = action.poolSeq;
          if (!pendingPoolRead) action.poolSeq = poolReqSeq;
          try {
            const credRes = await apiRequest(
              "POST",
              "/accounts/" + encodeURIComponent(targetId) + "/credentials",
              stage2Body
            );
            if (seq === editSessionSeq) closeForm();
            return Object.assign({}, credRes, { message: formatCredentialImportToast(label, credRes) });
          } catch (credErr) {
            if (!isStaleSave(credErr)) {
              // The first stage committed. Keep a retry bound to that generation before rendering it.
              if (seq === editSessionSeq) {
                editingId = targetId;
                editingInitial = res.account || null;
                editingSlotUid = stage2Body.expected_slot_uid;
                editingCredVersion = stage2Body.expected_cred_version;
                formTitle.textContent = "编辑账号槽位 · " + label;
              }
              if (firstPoolSeq !== poolReqSeq) refreshAfterSave(capturedTargetId);
              else if (res.pool) renderMutationPool(res.pool, firstPoolSeq);
            }
            const detail = credErr && credErr.message ? credErr.message : "凭据格式无效";
            throw Object.assign(new Error("账号槽位已保存，但凭据导入失败：" + detail), {
              status: credErr && credErr.status, data: credErr && credErr.data,
            });
          }
        }
        if (seq === editSessionSeq) closeForm();
        return Object.assign({}, res, { message: wasEditing ? "已更新账号槽位" : "已添加账号槽位" });
      }, null, (err, startSeq) => refreshStaleSave(err, startSeq, seq === editSessionSeq, closeForm));
    });

    window.addEventListener("pagehide", () => {
      stopBbPoll();
      stopApiLoginWatch();
    });
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        bbPollToken += 1;
        if (bbPollTimer !== null) {
          clearTimeout(bbPollTimer);
          bbPollTimer = null;
        }
        apiLoginWatchToken += 1;
        if (apiLoginWatchTimer !== null) {
          clearTimeout(apiLoginWatchTimer);
          apiLoginWatchTimer = null;
        }
      } else {
        if (bbPollActive) {
          if (!bbPollInFlight) runBbPollOnce();
          else scheduleBbPoll();
        }
        if (apiLoginWatchAccountId) {
          const tok = apiLoginWatchToken;
          if (!apiLoginWatchInFlight) runApiLoginWatchOnce(tok);
          else scheduleApiLoginWatch();
        }
      }
    });

    document.addEventListener("dot:studio-state", () => loadPool(true));
    const tabBtn = document.querySelector('[data-settings-tab="claude-dot"]');
    if (tabBtn) tabBtn.addEventListener("click", () => loadPool(true));
    const summaryBtn = document.getElementById("dot-summary-open-btn");
    if (summaryBtn) summaryBtn.addEventListener("click", () => loadPool(true));

    if (typeof globalThis !== "undefined") {
      globalThis.__dotPoolUI = {
        escapeHtml,
        formatCooldownInfo,
        getApiCredentialMeta,
        sanitizeErrorDisplay,
        reload: () => loadPool(true),
      };
    }

    loadPool(true);
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init, { once: true });
    } else {
      init();
    }
  }
})();
