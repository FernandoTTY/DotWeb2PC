(function (global) {
  "use strict";

  var STORAGE_KEYS = {
    theme: "cosmos_studio_theme",
    legacyTheme: "webai2pc_theme",
    stylePack: "webai2pc_style_pack",
    ipPack: "webai2pc_ip_pack",
    pose: "webai2pc_ip_pose"
  };

  var OPENAI_BLOSSOM_PATH =
    "M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z";

  var STYLE_PACKS = [
    {
      id: "warm-paper",
      name: "雾蓝玻璃",
      desc: "雾蓝与银灰玻璃，搭配海蓝色重点提示",
      swatches: ["#E2EBF4", "#165EA9", "#8DC5FF"]
    },
    {
      id: "obsidian-emerald",
      name: "黑曜石翠绿",
      desc: "深邃暗曜基底配翡翠绿与电光青强调",
      swatches: ["#080D16", "#10B981", "#38BDF8"]
    },
    {
      id: "cupertino-frost",
      name: "清冽原生",
      desc: "通透磨砂浅灰配原生系统蓝与暖橙光标",
      swatches: ["#F5F5F7", "#0066CC", "#FF9F0A"]
    },
    {
      id: "graphite-mono",
      name: "极简石墨",
      desc: "克制单色石墨层级配冷冽金属灰调",
      swatches: ["#F4F4F5", "#27272A", "#71717A"]
    }
  ];

  var BUILTIN_STYLE_TOKENS = {
    "warm-paper": {
      light: {
        "--bg": "#E2EBF4",
        "--surface": "#FFFFFF",
        "--surface-glass": "rgba(247, 246, 242, 0.90)",
        "--surface-alt": "#FAF9F5",
        "--surface-inset": "#EFECE4",
        "--secondary-btn": "#EAE6DC",
        "--secondary-btn-soft": "#F1EFE7",
        "--secondary-btn-hover": "#DFDBD0",
        "--segmented-track": "#EAE6DC",
        "--border": "#E2DFD5",
        "--border-strong": "#CFCBC0",
        "--text": "#152236",
        "--text-secondary": "#354A61",
        "--muted": "#53657B",
        "--primary": "#165EA9",
        "--primary-hover": "#0A4C94",
        "--on-primary": "#FFFFFF",
        "--link-accent": "#15599E",
        "--primary-soft": "rgba(18, 103, 192, 0.09)",
        "--primary-ring": "rgba(18, 103, 192, 0.25)",
        "--brand": "#165EA9",
        "--accent-bridge": "#E9A820",
        "--bridge-amber": "#E9A820",
        "--bridge-amber-soft": "rgba(233, 168, 32, 0.15)",
        "--ip-ring": "#B8B1A0",
        "--ip-eye": "#FFFFFF",
        "--ip-visor": "rgba(12, 20, 24, 0.20)",
        "--term-bg": "#14181F",
        "--term-fg": "#F0F6FC"
      },
      dark: {
        "--bg": "#0F1723",
        "--surface": "#161B22",
        "--surface-glass": "rgba(14, 17, 22, 0.90)",
        "--surface-alt": "#1C2129",
        "--surface-inset": "#0B0E13",
        "--secondary-btn": "#21262D",
        "--secondary-btn-soft": "#1B2027",
        "--secondary-btn-hover": "#292F38",
        "--segmented-track": "#0B0E13",
        "--border": "#262C36",
        "--border-strong": "#363E4B",
        "--text": "#EFF5FB",
        "--text-secondary": "#CFDAEA",
        "--muted": "#B0BFD2",
        "--primary": "#8DC5FF",
        "--primary-hover": "#B7DAFF",
        "--on-primary": "#092448",
        "--link-accent": "#9ACAEE",
        "--primary-soft": "rgba(110, 177, 255, 0.16)",
        "--primary-ring": "rgba(117, 187, 255, 0.30)",
        "--brand": "#8DC5FF",
        "--accent-bridge": "#F4BE4F",
        "--bridge-amber": "#F4BE4F",
        "--bridge-amber-soft": "rgba(244, 190, 79, 0.16)",
        "--ip-ring": "#6E7681",
        "--ip-eye": "#FFFFFF",
        "--ip-visor": "rgba(6, 14, 12, 0.44)",
        "--term-bg": "#090C10",
        "--term-fg": "#E6EDF3"
      }
    },
    "obsidian-emerald": {
      light: {
        "--bg": "#F2F7F5",
        "--surface": "#FFFFFF",
        "--surface-glass": "rgba(242, 247, 245, 0.90)",
        "--surface-alt": "#F7FBF9",
        "--surface-inset": "#E5EFEA",
        "--secondary-btn": "#DCE9E3",
        "--secondary-btn-soft": "#EAF2EE",
        "--secondary-btn-hover": "#CFE0D9",
        "--segmented-track": "#DCE9E3",
        "--border": "#CEDFD8",
        "--border-strong": "#B6CEC4",
        "--text": "#0B1320",
        "--text-secondary": "#334155",
        "--muted": "#52656E",
        "--primary": "#009E68",
        "--primary-hover": "#047857",
        "--on-primary": "#02130C",
        "--link-accent": "#059669",
        "--primary-soft": "rgba(5, 150, 105, 0.10)",
        "--primary-ring": "rgba(5, 150, 105, 0.22)",
        "--brand": "#059669",
        "--accent-bridge": "#0284C7",
        "--bridge-amber": "#0284C7",
        "--bridge-amber-soft": "rgba(2, 132, 199, 0.14)",
        "--ip-ring": "#8FA3B8",
        "--ip-eye": "#FFFFFF",
        "--ip-visor": "rgba(6, 20, 28, 0.38)",
        "--term-bg": "#0B1320",
        "--term-fg": "#F2F6FA"
      },
      dark: {
        "--bg": "#080D16",
        "--surface": "#0F1726",
        "--surface-glass": "rgba(8, 13, 22, 0.90)",
        "--surface-alt": "#141E30",
        "--surface-inset": "#05080F",
        "--secondary-btn": "#192338",
        "--secondary-btn-soft": "#131C2E",
        "--secondary-btn-hover": "#22304A",
        "--segmented-track": "#05080F",
        "--border": "#1E293B",
        "--border-strong": "#334155",
        "--text": "#F2F6FA",
        "--text-secondary": "#CBD5E1",
        "--muted": "#94A3B8",
        "--primary": "#00E5A3",
        "--primary-hover": "#2BF0B5",
        "--on-primary": "#031610",
        "--link-accent": "#34D399",
        "--primary-soft": "rgba(16, 185, 129, 0.15)",
        "--primary-ring": "rgba(16, 185, 129, 0.28)",
        "--brand": "#00E5A3",
        "--accent-bridge": "#38BDF8",
        "--bridge-amber": "#38BDF8",
        "--bridge-amber-soft": "rgba(56, 189, 248, 0.16)",
        "--ip-ring": "#64748B",
        "--ip-eye": "#FFFFFF",
        "--ip-visor": "rgba(5, 12, 22, 0.48)",
        "--term-bg": "#05080F",
        "--term-fg": "#F8FAFC"
      }
    },
    "cupertino-frost": {
      light: {
        "--bg": "#F5F5F7",
        "--surface": "#FFFFFF",
        "--surface-glass": "rgba(245, 245, 247, 0.88)",
        "--surface-alt": "#FAFAFC",
        "--surface-inset": "#E8E8ED",
        "--secondary-btn": "#E5E5EA",
        "--secondary-btn-soft": "#EFEFF4",
        "--secondary-btn-hover": "#D8D8DF",
        "--segmented-track": "#E5E5EA",
        "--border": "#D2D2D7",
        "--border-strong": "#BCBCC4",
        "--text": "#1D1D1F",
        "--text-secondary": "#3A3A3C",
        "--muted": "#6E6E73",
        "--primary": "#0066CC",
        "--primary-hover": "#0052A3",
        "--on-primary": "#FFFFFF",
        "--link-accent": "#0066CC",
        "--primary-soft": "rgba(0, 102, 204, 0.10)",
        "--primary-ring": "rgba(0, 102, 204, 0.22)",
        "--brand": "#0066CC",
        "--accent-bridge": "#FF9F0A",
        "--bridge-amber": "#FF9F0A",
        "--bridge-amber-soft": "rgba(255, 159, 10, 0.16)",
        "--ip-ring": "#8E8E93",
        "--ip-eye": "#FFFFFF",
        "--ip-visor": "rgba(8, 18, 38, 0.36)",
        "--term-bg": "#1C1C1E",
        "--term-fg": "#F5F5F7"
      },
      dark: {
        "--bg": "#090A0D",
        "--surface": "#16171B",
        "--surface-glass": "rgba(14, 15, 19, 0.88)",
        "--surface-alt": "#1E2026",
        "--surface-inset": "#050608",
        "--secondary-btn": "#262830",
        "--secondary-btn-soft": "#1E2028",
        "--secondary-btn-hover": "#31343E",
        "--segmented-track": "#050608",
        "--border": "#2C2E36",
        "--border-strong": "#3E414C",
        "--text": "#F5F5F7",
        "--text-secondary": "#D1D1D6",
        "--muted": "#98989D",
        "--primary": "#2997FF",
        "--primary-hover": "#52ACFF",
        "--on-primary": "#031122",
        "--link-accent": "#47A8FF",
        "--primary-soft": "rgba(41, 151, 255, 0.16)",
        "--primary-ring": "rgba(41, 151, 255, 0.28)",
        "--brand": "#2997FF",
        "--accent-bridge": "#FFB340",
        "--bridge-amber": "#FFB340",
        "--bridge-amber-soft": "rgba(255, 179, 64, 0.16)",
        "--ip-ring": "#6C6C72",
        "--ip-eye": "#FFFFFF",
        "--ip-visor": "rgba(5, 14, 28, 0.44)",
        "--term-bg": "#050608",
        "--term-fg": "#F5F5F7"
      }
    },
    "graphite-mono": {
      light: {
        "--bg": "#F4F4F5",
        "--surface": "#FFFFFF",
        "--surface-glass": "rgba(244, 244, 245, 0.90)",
        "--surface-alt": "#FAFAFA",
        "--surface-inset": "#E4E4E7",
        "--secondary-btn": "#E4E4E7",
        "--secondary-btn-soft": "#EFEFF1",
        "--secondary-btn-hover": "#D4D4D8",
        "--segmented-track": "#E4E4E7",
        "--border": "#D4D4D8",
        "--border-strong": "#B8B8BE",
        "--text": "#18181B",
        "--text-secondary": "#3F3F46",
        "--muted": "#65656D",
        "--primary": "#27272A",
        "--primary-hover": "#18181B",
        "--on-primary": "#FFFFFF",
        "--link-accent": "#27272A",
        "--primary-soft": "rgba(39, 39, 42, 0.08)",
        "--primary-ring": "rgba(39, 39, 42, 0.20)",
        "--brand": "#27272A",
        "--accent-bridge": "#71717A",
        "--bridge-amber": "#71717A",
        "--bridge-amber-soft": "rgba(113, 113, 122, 0.15)",
        "--ip-ring": "#A1A1AA",
        "--ip-eye": "#FFFFFF",
        "--ip-visor": "rgba(0, 0, 0, 0.36)",
        "--term-bg": "#18181B",
        "--term-fg": "#FAFAFA"
      },
      dark: {
        "--bg": "#09090B",
        "--surface": "#141417",
        "--surface-glass": "rgba(9, 9, 11, 0.90)",
        "--surface-alt": "#1C1C20",
        "--surface-inset": "#050507",
        "--secondary-btn": "#222227",
        "--secondary-btn-soft": "#1A1A1E",
        "--secondary-btn-hover": "#2C2C33",
        "--segmented-track": "#050507",
        "--border": "#27272A",
        "--border-strong": "#3F3F46",
        "--text": "#FAFAFA",
        "--text-secondary": "#D4D4D8",
        "--muted": "#A1A1AA",
        "--primary": "#52525B",
        "--primary-hover": "#71717A",
        "--on-primary": "#FFFFFF",
        "--link-accent": "#D4D4D8",
        "--primary-soft": "rgba(161, 161, 170, 0.14)",
        "--primary-ring": "rgba(161, 161, 170, 0.26)",
        "--brand": "#52525B",
        "--accent-bridge": "#A1A1AA",
        "--bridge-amber": "#A1A1AA",
        "--bridge-amber-soft": "rgba(161, 161, 170, 0.18)",
        "--ip-ring": "#71717A",
        "--ip-eye": "#FFFFFF",
        "--ip-visor": "rgba(9, 9, 11, 0.50)",
        "--term-bg": "#050507",
        "--term-fg": "#F4F4F5"
      }
    }
  };

  var IP_PACKS = [
    {
      id: "orbit-turn",
      name: "星环小代理 · 3/4 转向",
      desc: "3/4 转头凝视右侧本地终端，支持四态视线与专注神态",
      supportsPose: true
    },
    {
      id: "orbit-v2-mask",
      name: "等线星环 · V2 镂空",
      desc: "对齐 V2 标准等线宽星环与 4.5u 净空遮罩箭头版",
      supportsPose: false
    },
    {
      id: "obsidian-peel",
      name: "网页折角 · 双层揭开",
      desc: "左上网页 AI 层折角翻开，露出右下本地终端内核",
      supportsPose: false
    },
    {
      id: "minimal-bridge",
      name: "几何桥接 · 极简工具",
      desc: "去拟人化纯几何符号与本地终端桥接，严肃冷静",
      supportsPose: false
    }
  ];

  var POSES = [
    { id: "turn-right", label: "向右看终端" },
    { id: "front", label: "正视用户" },
    { id: "turn-left", label: "向左回望" },
    { id: "working", label: "专注执行" }
  ];

  var customStyleSpecs = {};
  var customIpRenderers = {};
  var customIpCssVars = {};
  var uidCounter = 0;
  var listenersBound = false;
  var themeObserver = null;
  var applyingDomAttrs = false;
  var activePopoverCloseFn = null;

  var state = {
    theme: "light",
    stylePack: "warm-paper",
    ipPack: "orbit-turn",
    pose: "turn-right"
  };

  function nextUid(prefix) {
    uidCounter = (uidCounter + 1) % 999999;
    return (prefix || "w2p") + "-" + uidCounter;
  }

  function findById(arr, id) {
    for (var i = 0; i < arr.length; i++) {
      if (arr[i] && arr[i].id === id) return arr[i];
    }
    return null;
  }

  function escapeAttr(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/"/g, "&quot;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");
  }

  function safeStorageGet(key) {
    try {
      if (global.localStorage) {
        return global.localStorage.getItem(key);
      }
    } catch (e) {}
    return null;
  }

  function safeStorageSet(key, val) {
    try {
      if (global.localStorage) {
        global.localStorage.setItem(key, String(val));
      }
    } catch (e) {}
  }

  function serializeCssVars(varsObj) {
    if (!varsObj || typeof varsObj !== "object") return "";
    var out = [];
    var keys = Object.keys(varsObj);
    for (var i = 0; i < keys.length; i++) {
      var k = keys[i];
      var prop = k.indexOf("--") === 0 ? k : "--" + k;
      var val = String(varsObj[k]).replace(/[;{}]/g, "");
      out.push(prop + ":" + val + ";");
    }
    return out.join("");
  }

  function buildBuiltinCssText() {
    var rules = [];
    rules.push(
      ":where(:root){" +
        "--brand:var(--primary,#1F6E58);" +
        "--ip-eye:#FFFFFF;" +
        "--ip-visor:rgba(12,20,24,0.22);" +
        "--ip-gaze-x:0px;" +
        "--ip-gaze-y:0px;" +
        "--ip-ease:cubic-bezier(0.23,1,0.32,1);" +
      "}" +
      ":root,[data-style-pack],[data-theme]{" +
        "--accent-bridge:var(--ip-bridge,var(--bridge-amber,#E9A820));" +
        "--ip-ring:var(--ip-orbit,#94A3B8);" +
      "}"
    );
    var packIds = Object.keys(BUILTIN_STYLE_TOKENS);
    for (var i = 0; i < packIds.length; i++) {
      var pid = packIds[i];
      var spec = BUILTIN_STYLE_TOKENS[pid];
      if (spec.light) {
        rules.push(
          ':where(html[data-style-pack="' + pid + '"]),' +
          ':where(html[data-style-pack="' + pid + '"][data-theme="light"]){' +
            serializeCssVars(spec.light) +
            "--ip-bridge:" + (spec.light["--accent-bridge"] || "#E9A820") + ";" +
            "--ip-orbit:" + (spec.light["--ip-ring"] || "#94A3B8") + ";" +
          "}"
        );
      }
      if (spec.dark) {
        rules.push(
          ':where(html[data-style-pack="' + pid + '"][data-theme="dark"]){' +
            serializeCssVars(spec.dark) +
            "--ip-bridge:" + (spec.dark["--accent-bridge"] || "#F4BE4F") + ";" +
            "--ip-orbit:" + (spec.dark["--ip-ring"] || "#64748B") + ";" +
          "}"
        );
      }
    }

    rules.push(
      ".ip-gaze-layer{" +
        "transform:translate(var(--ip-gaze-x,0px),var(--ip-gaze-y,0px));" +
        "transition:transform 180ms cubic-bezier(0.23,1,0.32,1);" +
        "will-change:transform;" +
      "}" +
      ".ip-visor-track{" +
        "transform:translate(calc(var(--ip-gaze-x,0px)*0.55),calc(var(--ip-gaze-y,0px)*0.45));" +
        "transition:transform 180ms cubic-bezier(0.23,1,0.32,1);" +
      "}" +
      "@keyframes w2pCursorPulse{" +
        "0%,48%{opacity:1;}50%,100%{opacity:0.2;}" +
      "}" +
      "@keyframes w2pWorkingPulse{" +
        "0%,100%{opacity:1;transform:scaleX(1);}50%{opacity:0.35;transform:scaleX(0.86);}" +
      "}" +
      ".brand-mark-svg .cursor-blink,.w2p-svg .cursor-blink{" +
        "animation:w2pCursorPulse 1.15s infinite;" +
      "}" +
      ".brand-mark-svg .cursor-working,.w2p-svg .cursor-working{" +
        "animation:w2pWorkingPulse 0.68s ease-in-out infinite;" +
        "transform-box:fill-box;transform-origin:center;" +
      "}" +
      "@media (prefers-reduced-motion:reduce){" +
        ".ip-gaze-layer,.ip-visor-track,.brand-mark-svg .cursor-blink,.w2p-svg .cursor-blink,.brand-mark-svg .cursor-working,.w2p-svg .cursor-working{" +
          "transition:none !important;animation:none !important;" +
        "}" +
      "}"
    );

    // Compact High-Density Appearance Switcher Popover Styles
    rules.push(
      ".w2p-sw-wrap{position:relative;display:inline-flex;align-items:center;}" +
      ".w2p-sw-trigger{" +
        "display:inline-flex;align-items:center;gap:6px;height:32px;padding:0 10px;" +
        "border-radius:7px;border:1px solid var(--border,#E2DFD5);" +
        "background:var(--surface,#FFFFFF);color:var(--text,#14181F);" +
        "font:600 12.5px/1 var(--font-sans,system-ui,sans-serif);cursor:pointer;" +
        "transition:background-color 120ms ease,border-color 120ms ease;" +
      "}" +
      ".w2p-sw-trigger:hover{background:var(--secondary-btn-soft,#F1EFE7);border-color:var(--border-strong,#CFCBC0);}" +
      ".w2p-sw-trigger:active{transform:scale(0.98);}" +
      ".w2p-sw-dots{display:inline-flex;align-items:center;gap:3px;}" +
      ".w2p-sw-dot{width:8px;height:8px;border-radius:50%;border:1px solid rgba(128,128,128,0.28);}" +
      ".w2p-sw-popover{" +
        "position:absolute;top:calc(100% + 7px);right:0;z-index:1200;" +
        "width:336px;max-width:calc(100vw - 24px);padding:12px;" +
        "border-radius:12px;border:1px solid var(--border-strong,#CFCBC0);" +
        "background:var(--lg-floating,var(--surface,#FFFFFF));" +
        "background:color-mix(in srgb,var(--lg-floating,var(--surface)) 25%,var(--surface));color:var(--text,#14181F);" +
        "-webkit-backdrop-filter:var(--lg-filter,none);backdrop-filter:var(--lg-filter,none);" +
        "box-shadow:var(--lg-depth,0 10px 30px rgba(15,20,28,0.16));" +
        "display:none;flex-direction:column;gap:10px;text-align:left;" +
      "}" +
      ".w2p-sw-popover.open{display:flex;}" +
      ".w2p-sw-sec-hd{display:flex;align-items:center;justify-content:space-between;font-size:11.5px;font-weight:700;color:var(--muted,#5F6775);margin-bottom:5px;}" +
      ".w2p-sw-seg{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:4px;background:var(--lg-rail,var(--segmented-track,#EAE6DC));padding:3px;border-radius:8px;}" +
      ".w2p-sw-seg4{grid-template-columns:repeat(4,minmax(0,1fr));}" +
      ".w2p-sw-seg-btn{" +
        "border:none;border-radius:6px;padding:5px 4px;background:transparent;" +
        "color:var(--text-secondary,#3E4552);font:600 11.5px/1.2 var(--font-sans,system-ui,sans-serif);" +
        "cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" +
      "}" +
      ".w2p-sw-seg-btn.active{background:var(--surface,#FFFFFF);color:var(--text,#14181F);box-shadow:0 1px 2px rgba(0,0,0,0.1);}" +
      ".w2p-sw-seg-btn:disabled{opacity:0.45;cursor:not-allowed;}" +
      ".w2p-sw-grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;}" +
      ".w2p-sw-card{" +
        "display:flex;flex-direction:column;align-items:flex-start;gap:4px;padding:7px 8px;" +
        "border-radius:8px;border:1px solid var(--border,#E2DFD5);" +
        "background:var(--lg-sheet,var(--surface-alt,var(--surface,#FFFFFF)));color:var(--text,#14181F);" +
        "cursor:pointer;text-align:left;transition:border-color 120ms ease,background-color 120ms ease;" +
      "}" +
      ".w2p-sw-card:hover{border-color:var(--brand,#1F6E58);}" +
      ".w2p-sw-card.active{border-color:var(--brand,#1F6E58);background:var(--primary-soft,rgba(31,110,88,0.09));box-shadow:inset 0 0 0 1px var(--brand,#1F6E58);}" +
      ".w2p-sw-card-top{display:flex;align-items:center;justify-content:space-between;width:100%;gap:4px;}" +
      ".w2p-sw-card-title{font-size:12px;font-weight:700;line-height:1.2;}" +
      ".w2p-sw-card-sub{font-size:10.5px;color:var(--muted,#5F6775);line-height:1.25;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;}" +
      ".w2p-sw-ip-preview{width:100%;height:26px;display:flex;align-items:center;justify-content:center;background:var(--surface,#FFFFFF);border-radius:5px;border:1px solid var(--border,#E2DFD5);padding:2px 4px;}" +
      ".w2p-sw-ip-preview svg{height:21px;width:auto;display:block;}" +
      ".w2p-sw-foot{display:flex;align-items:center;justify-content:space-between;gap:8px;padding-top:8px;border-top:1px solid var(--border,#E2DFD5);}" +
      ".w2p-sw-copy-btn{" +
        "width:100%;padding:6px 10px;border-radius:7px;border:1px solid var(--border,#E2DFD5);" +
        "background:var(--secondary-btn,#EAE6DC);color:var(--text,#14181F);" +
        "font:600 11.5px/1.2 var(--font-mono,monospace);cursor:pointer;" +
      "}" +
      ".w2p-sw-copy-btn:hover{background:var(--secondary-btn-hover,#DFDBD0);}" +
      ".w2p-sw-hint{font-size:10.5px;color:var(--muted,#5F6775);margin-top:3px;}"
    );
    return rules.join("\n");
  }

  function ensureBaseStylesInjected() {
    if (typeof document === "undefined" || !document.head) return;
    var existing = document.getElementById("webai2pc-brand-packs-css");
    if (!existing) {
      existing = document.createElement("style");
      existing.id = "webai2pc-brand-packs-css";
      existing.textContent = buildBuiltinCssText();
      document.head.appendChild(existing);
    }
  }

  function rebuildCustomPackStyles() {
    if (typeof document === "undefined" || !document.head) return;
    var chunks = [];
    var sIds = Object.keys(customStyleSpecs);
    for (var i = 0; i < sIds.length; i++) {
      var sid = sIds[i];
      var sp = customStyleSpecs[sid];
      if (!sp) continue;
      var lightVars = sp.light || sp.cssVars || sp.variables || null;
      var darkVars = sp.dark || sp.darkCssVars || null;
      if (lightVars) {
        chunks.push(
          'html[data-style-pack="' + escapeAttr(sid) + '"],' +
          'html[data-style-pack="' + escapeAttr(sid) + '"][data-theme="light"]{' +
            serializeCssVars(lightVars) +
          "}"
        );
      }
      if (darkVars) {
        chunks.push(
          'html[data-style-pack="' + escapeAttr(sid) + '"][data-theme="dark"]{' +
            serializeCssVars(darkVars) +
          "}"
        );
      }
    }
    var ipIds = Object.keys(customIpCssVars);
    for (var j = 0; j < ipIds.length; j++) {
      var iid = ipIds[j];
      var ivars = customIpCssVars[iid];
      if (ivars) {
        chunks.push(
          'html[data-ip-pack="' + escapeAttr(iid) + '"]{' +
            serializeCssVars(ivars) +
          "}"
        );
      }
    }
    var el = document.getElementById("webai2pc-custom-pack-css");
    if (!chunks.length) {
      if (el && el.parentNode) el.parentNode.removeChild(el);
      return;
    }
    if (!el) {
      el = document.createElement("style");
      el.id = "webai2pc-custom-pack-css";
      document.head.appendChild(el);
    }
    el.textContent = chunks.join("\n");
  }

  // --- SVG Primitive Helpers ---
  function renderDot(cx, cy, radius) {
    return (
      '<g transform="translate(' + cx + ' ' + cy + ') scale(' + radius + ')">' +
        '<circle r="1" fill="var(--link-accent, #165EA9)"/>' +
        '<circle r=".63" fill="#A4EEFF"/>' +
        '<circle cx="-.15" cy="-.21" r=".28" fill="#F3FFFE"/>' +
      '</g>'
    );
  }

  function renderCompactGptKnot(cx, cy, radius, color) {
    var s = (radius / 10).toFixed(3);
    var col = color || "#10A37F";
    var petals = "";
    for (var a = 0; a < 360; a += 60) {
      petals +=
        '<rect x="-3.4" y="-8.2" width="6.8" height="9.2" rx="3.4" fill="none" stroke="#FFFFFF" stroke-width="1.75" transform="rotate(' +
        a +
        ')"/>';
    }
    return (
      '<g transform="translate(' + cx + "," + cy + ") scale(" + s + ')">' +
        '<circle cx="0" cy="0" r="10.8" fill="' + col + '"/>' +
        '<g transform="scale(0.84)">' + petals + "</g>" +
        '<circle cx="0" cy="0" r="2.2" fill="' + col + '"/>' +
      "</g>"
    );
  }

  function renderFullOpenAiBlossom(cx, cy, radius, color) {
    var s = (radius * 2) / 24;
    var tx = (cx - radius).toFixed(2);
    var ty = (cy - radius).toFixed(2);
    return (
      '<g transform="translate(' + tx + " " + ty + ") scale(" + s.toFixed(3) + ')">' +
        '<path d="' + OPENAI_BLOSSOM_PATH + '" fill="' + (color || "#10A37F") + '"/>' +
      "</g>"
    );
  }

  function renderWordmark580(yPos) {
    var y = yPos || 324;
    return (
      '<text x="290" y="' + y + '" text-anchor="middle" fill="var(--text, #14181F)" ' +
        'font-family="-apple-system, BlinkMacSystemFont, SF Pro Display, system-ui, sans-serif" ' +
        'font-size="84" font-weight="600" letter-spacing="-2.2">DotWeb2PC' +
      "</text>"
    );
  }

  // --- Pack 1: orbit-turn (3/4 Turn System with 4 poses) ---
  function renderOrbitTurnHead186(pose, uid, useDetailedBlossom) {
    var p = pose || "turn-right";
    var maskId = uid + "-head-m";
    var orbitMaskId = uid + "-orb-m";

    var headX = p === "working" ? 24 : 23;
    var visorMarkup = "";
    var earsMarkup = "";
    var eyesMarkup = "";

    if (p === "front") {
      earsMarkup =
        '<rect x="19.2" y="31" width="4.2" height="10" rx="2.1" fill="var(--ip-ring, #94A3B8)"/>' +
        '<rect x="68.6" y="31" width="4.2" height="10" rx="2.1" fill="var(--ip-ring, #94A3B8)"/>';
      visorMarkup =
        '<rect class="ip-visor-track" x="28" y="23.5" width="36" height="24.5" rx="8" fill="var(--ip-visor, rgba(12, 20, 24, 0.20))"/>';
      eyesMarkup =
        '<ellipse cx="39.5" cy="35.6" rx="4.1" ry="5.1" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<circle cx="40.3" cy="33.4" r="1.1" fill="var(--brand, #1F6E58)" opacity="0.30"/>' +
        '<ellipse cx="52.5" cy="35.6" rx="4.1" ry="5.1" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<circle cx="53.3" cy="33.4" r="1.1" fill="var(--brand, #1F6E58)" opacity="0.30"/>';
    } else if (p === "turn-left") {
      earsMarkup =
        '<rect x="67.5" y="30.2" width="5.6" height="11.4" rx="2.6" fill="var(--accent-bridge, #E9A820)"/>' +
        '<circle cx="71.2" cy="26.2" r="1.7" fill="var(--ip-ring, #94A3B8)"/>';
      visorMarkup =
        '<rect class="ip-visor-track" x="26.2" y="23.5" width="34.5" height="24.5" rx="8" fill="var(--ip-visor, rgba(12, 20, 24, 0.20))"/>';
      eyesMarkup =
        '<ellipse cx="36.0" cy="35.6" rx="4.7" ry="5.4" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<circle cx="34.5" cy="33.2" r="1.2" fill="var(--brand, #1F6E58)" opacity="0.32"/>' +
        '<ellipse cx="49.4" cy="35.6" rx="3.3" ry="5.0" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<circle cx="48.3" cy="33.3" r="1.0" fill="var(--brand, #1F6E58)" opacity="0.32"/>';
    } else if (p === "working") {
      earsMarkup =
        '<rect x="19.6" y="30.2" width="5.6" height="11.4" rx="2.6" fill="var(--accent-bridge, #E9A820)"/>' +
        '<circle cx="21.5" cy="26.0" r="1.8" fill="var(--accent-bridge, #E9A820)"/>';
      visorMarkup =
        '<rect class="ip-visor-track" x="32.2" y="23.5" width="34.5" height="24.5" rx="8" fill="var(--ip-visor, rgba(12, 20, 24, 0.24))"/>';
      eyesMarkup =
        '<path d="M39.8 32.5L45.0 35.6L39.8 38.7" stroke="var(--ip-eye, #FFFFFF)" stroke-width="2.7" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
        '<path d="M51.8 31.8L58.6 35.6L51.8 39.4" stroke="var(--ip-eye, #FFFFFF)" stroke-width="3.1" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
        '<circle cx="62.2" cy="30.0" r="1.6" fill="var(--accent-bridge, #E9A820)"/>';
    } else {
      // Default: turn-right (3/4 perspective toward right terminal)
      earsMarkup =
        '<rect x="18.8" y="30.2" width="5.6" height="11.4" rx="2.6" fill="var(--accent-bridge, #E9A820)"/>' +
        '<circle cx="20.6" cy="26.2" r="1.7" fill="var(--ip-ring, #94A3B8)"/>';
      visorMarkup =
        '<rect class="ip-visor-track" x="31.3" y="23.5" width="34.5" height="24.5" rx="8" fill="var(--ip-visor, rgba(12, 20, 24, 0.20))"/>';
      eyesMarkup =
        '<ellipse cx="42.6" cy="35.6" rx="3.3" ry="5.0" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<circle cx="43.7" cy="33.3" r="1.0" fill="var(--brand, #1F6E58)" opacity="0.32"/>' +
        '<ellipse cx="56.0" cy="35.6" rx="4.7" ry="5.4" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<circle cx="57.5" cy="33.2" r="1.2" fill="var(--brand, #1F6E58)" opacity="0.32"/>';
    }

    return (
      "<defs>" +
        '<mask id="' + orbitMaskId + '">' +
          '<rect x="-10" y="-10" width="210" height="96" fill="white"/>' +
          '<circle cx="15.5" cy="19.5" r="11.2" fill="black"/>' +
          '<circle cx="78" cy="24" r="11.2" fill="black"/>' +
        "</mask>" +
        '<mask id="' + maskId + '">' +
          '<rect x="-10" y="-10" width="210" height="96" fill="white"/>' +
          '<path d="M84 23.5 A40 15.5 -21 0 1 9 48.5" stroke="black" stroke-width="6.4" stroke-linecap="round" fill="none"/>' +
          '<circle cx="78" cy="24" r="10.8" fill="black"/>' +
        "</mask>" +
      "</defs>" +
      '<g mask="url(#' + orbitMaskId + ')" opacity="0.58">' +
        '<path d="M9 48.5 A40 15.5 -21 0 1 84 23.5" stroke="var(--ip-ring, #94A3B8)" stroke-width="3.1" stroke-linecap="round" fill="none"/>' +
      "</g>" +
      '<g mask="url(#' + maskId + ')">' +
        earsMarkup +
        '<rect x="' + headX + '" y="18.5" width="46" height="35" rx="11.5" fill="var(--brand, #1F6E58)"/>' +
        visorMarkup +
        '<g class="ip-gaze-layer">' + eyesMarkup + "</g>" +
      "</g>" +
      '<g mask="url(#' + orbitMaskId + ')">' +
        '<path d="M84 23.5 A40 15.5 -21 0 1 9 48.5" stroke="var(--ip-ring, #94A3B8)" stroke-width="3.1" stroke-linecap="round" fill="none"/>' +
      "</g>" +
      renderDot(15.5, 19.5, 9.2) +
      (useDetailedBlossom ? renderFullOpenAiBlossom(78, 24, 9.2, "#10A37F") : renderCompactGptKnot(78, 24, 8.6, "#10A37F"))
    );
  }

  function renderBridgeAndTerminal186(pose) {
    var isWorking = pose === "working";
    var cursorCls = isWorking ? "cursor-blink cursor-working" : "cursor-blink";
    var sightTicks =
      pose === "turn-left"
        ? '<line x1="88" y1="36" x2="90.5" y2="36" stroke="var(--ip-ring, #94A3B8)" stroke-width="2" stroke-linecap="round" opacity="0.45"/>'
        : '<line x1="87.5" y1="36" x2="90.5" y2="36" stroke="var(--accent-bridge, #E9A820)" stroke-width="2.2" stroke-linecap="round" opacity="0.85"/>' +
          '<line x1="112" y1="36" x2="115.5" y2="36" stroke="var(--accent-bridge, #E9A820)" stroke-width="2.2" stroke-linecap="round" opacity="0.85"/>';

    return (
      sightTicks +
      '<rect x="92" y="26" width="18" height="20" rx="5.5" fill="var(--accent-bridge, #E9A820)"/>' +
      '<text x="101" y="40.2" text-anchor="middle" fill="#FFFFFF" font-family="ui-monospace, \'Cascadia Mono\', monospace" font-weight="800" font-size="12.5">2</text>' +
      '<rect x="118" y="15" width="54" height="42" rx="10" fill="var(--ip-term-bg, var(--brand, #1F6E58))"/>' +
      '<circle cx="128" cy="24" r="1.9" fill="#EF4444"/>' +
      '<circle cx="134.5" cy="24" r="1.9" fill="#F59E0B"/>' +
      '<circle cx="141" cy="24" r="1.9" fill="#10B981"/>' +
      '<path d="M130 34L139 40.5L130 47" stroke="var(--ip-term-fg, #FFFFFF)" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
      '<line class="' + cursorCls + '" x1="144" y1="47" x2="158" y2="47" stroke="var(--accent-bridge, #E9A820)" stroke-width="3.2" stroke-linecap="round"/>' +
      '<rect x="172" y="26" width="5.5" height="20" rx="2.2" fill="var(--accent-bridge, #E9A820)"/>'
    );
  }

  function renderOrbitTurnAppIcon64(pose, uid) {
    var p = pose || "turn-right";
    var orbM = uid + "-sq-orb";
    var headM = uid + "-sq-hd";
    var ear = "";
    var visor = "";
    var eyes = "";

    if (p === "front") {
      ear =
        '<rect x="9.5" y="23.5" width="3" height="7" rx="1.5" fill="var(--ip-ring, #94A3B8)"/>' +
        '<rect x="43.5" y="23.5" width="3" height="7" rx="1.5" fill="var(--ip-ring, #94A3B8)"/>';
      visor = '<rect class="ip-visor-track" x="15.5" y="18.5" width="25" height="17" rx="5.5" fill="var(--ip-visor, rgba(12,20,24,0.20))"/>';
      eyes =
        '<ellipse cx="23.5" cy="27" rx="2.8" ry="3.6" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<ellipse cx="32.5" cy="27" rx="2.8" ry="3.6" fill="var(--ip-eye, #FFFFFF)"/>';
    } else if (p === "turn-left") {
      ear = '<rect x="43" y="23" width="4" height="8" rx="2" fill="var(--accent-bridge, #E9A820)"/>';
      visor = '<rect class="ip-visor-track" x="14.2" y="18.5" width="24" height="17" rx="5.5" fill="var(--ip-visor, rgba(12,20,24,0.20))"/>';
      eyes =
        '<ellipse cx="21.0" cy="27" rx="3.2" ry="3.8" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<ellipse cx="30.5" cy="27" rx="2.2" ry="3.5" fill="var(--ip-eye, #FFFFFF)"/>';
    } else if (p === "working") {
      ear = '<rect x="9" y="23" width="4" height="8" rx="2" fill="var(--accent-bridge, #E9A820)"/>';
      visor = '<rect class="ip-visor-track" x="18" y="18.5" width="24" height="17" rx="5.5" fill="var(--ip-visor, rgba(12,20,24,0.24))"/>';
      eyes =
        '<path d="M23 24.8L26.8 27L23 29.2" stroke="var(--ip-eye, #FFFFFF)" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
        '<path d="M31.2 24.2L35.8 27L31.2 29.8" stroke="var(--ip-eye, #FFFFFF)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" fill="none"/>';
    } else {
      ear = '<rect x="9" y="23" width="4" height="8" rx="2" fill="var(--accent-bridge, #E9A820)"/>';
      visor = '<rect class="ip-visor-track" x="17.8" y="18.5" width="24" height="17" rx="5.5" fill="var(--ip-visor, rgba(12,20,24,0.20))"/>';
      eyes =
        '<ellipse cx="25.5" cy="27" rx="2.3" ry="3.5" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<circle cx="26.3" cy="25.4" r="0.75" fill="var(--brand, #1F6E58)" opacity="0.32"/>' +
        '<ellipse cx="34.8" cy="27" rx="3.3" ry="3.8" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<circle cx="35.8" cy="25.3" r="0.85" fill="var(--brand, #1F6E58)" opacity="0.32"/>';
    }

    var curCls = p === "working" ? "cursor-blink cursor-working" : "cursor-blink";
    return (
      "<defs>" +
        '<mask id="' + orbM + '">' +
          '<rect width="64" height="64" fill="white"/>' +
          '<circle cx="11" cy="13" r="7.5" fill="black"/>' +
          '<circle cx="49" cy="17" r="7.5" fill="black"/>' +
        "</mask>" +
        '<mask id="' + headM + '">' +
          '<rect width="64" height="64" fill="white"/>' +
          '<path d="M53 16 A26 10 -22 0 1 5 36" stroke="black" stroke-width="4.6" stroke-linecap="round" fill="none"/>' +
        "</mask>" +
      "</defs>" +
      '<rect x="2" y="2" width="60" height="60" rx="14.5" fill="var(--surface, #FFFFFF)" stroke="var(--border, #E2DFD5)" stroke-width="1.5"/>' +
      '<g mask="url(#' + orbM + ')" opacity="0.56">' +
        '<path d="M5 36 A26 10 -22 0 1 53 16" stroke="var(--ip-ring, #94A3B8)" stroke-width="2.4" stroke-linecap="round" fill="none"/>' +
      "</g>" +
      '<g mask="url(#' + headM + ')">' +
        ear +
        '<rect x="12" y="14.5" width="32" height="25" rx="8.5" fill="var(--brand, #1F6E58)"/>' +
        visor +
        '<g class="ip-gaze-layer">' + eyes + "</g>" +
      "</g>" +
      '<g mask="url(#' + orbM + ')">' +
        '<path d="M53 16 A26 10 -22 0 1 5 36" stroke="var(--ip-ring, #94A3B8)" stroke-width="2.4" stroke-linecap="round" fill="none"/>' +
      "</g>" +
      renderDot(11, 13, 6.2) +
      renderCompactGptKnot(49, 17, 5.8, "#10A37F") +
      '<rect x="33.5" y="35.5" width="24.5" height="20" rx="6" fill="var(--term-bg, #14181F)" stroke="var(--surface, #FFFFFF)" stroke-width="2"/>' +
      '<path d="M39.5 42L44.5 45.8L39.5 49.6" stroke="#FFFFFF" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
      '<line class="' + curCls + '" x1="47.2" y1="49.6" x2="53.5" y2="49.6" stroke="var(--accent-bridge, #E9A820)" stroke-width="2.4" stroke-linecap="round"/>'
    );
  }

  // --- Pack 2: orbit-v2-mask (V2 unified 4.5u clearance equal-stroke ring + arrow) ---
  function renderOrbitV2Mask186(uid) {
    var hm = uid + "-v2-hm";
    var om = uid + "-v2-om";
    return (
      "<defs>" +
        '<mask id="' + hm + '">' +
          '<rect x="-10" y="-10" width="210" height="96" fill="white"/>' +
          '<g transform="translate(46 36) rotate(-38)">' +
            '<path d="M 42,0 A 42,15 0 0,1 -42,0" stroke="black" stroke-width="6.8" stroke-linecap="round" fill="none"/>' +
          "</g>" +
          '<circle cx="33" cy="58" r="9.5" fill="black"/>' +
        "</mask>" +
        '<mask id="' + om + '">' +
          '<rect x="-10" y="-10" width="210" height="96" fill="white"/>' +
          '<circle cx="60" cy="11" r="9.2" fill="black"/>' +
          '<circle cx="33" cy="58" r="9.5" fill="black"/>' +
        "</mask>" +
      "</defs>" +
      '<g mask="url(#' + om + ')" opacity="0.48">' +
        '<g transform="translate(46 36) rotate(-38)">' +
          '<path d="M -42,0 A 42,15 0 0,1 42,0" stroke="var(--brand, #1F6E58)" stroke-width="3.2" stroke-linecap="round" fill="none"/>' +
        "</g>" +
      "</g>" +
      '<g mask="url(#' + hm + ')">' +
        '<rect x="22" y="18" width="48" height="36" rx="11.5" fill="var(--brand, #1F6E58)"/>' +
        '<ellipse cx="38" cy="36" rx="3.4" ry="4.2" fill="var(--ip-eye, #FFFFFF)"/>' +
        '<ellipse cx="54" cy="36" rx="3.4" ry="4.2" fill="var(--ip-eye, #FFFFFF)"/>' +
      "</g>" +
      '<g mask="url(#' + om + ')">' +
        '<g transform="translate(46 36) rotate(-38)">' +
          '<path d="M 42,0 A 42,15 0 0,1 -42,0" stroke="var(--brand, #1F6E58)" stroke-width="3.2" stroke-linecap="round" fill="none"/>' +
        "</g>" +
      "</g>" +
      renderDot(60, 11, 7.2) +
      renderFullOpenAiBlossom(33, 58, 7.8, "#10A37F") +
      '<g stroke="var(--brand, #1F6E58)" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round" fill="none">' +
        '<line x1="85" y1="36" x2="108" y2="36"/>' +
        '<polyline points="100.5,28.5 108.5,36 100.5,43.5"/>' +
      "</g>" +
      '<rect x="118" y="15" width="56" height="42" rx="10" fill="var(--brand, #1F6E58)"/>' +
      '<polyline points="130,27.5 139,36 130,44.5" fill="none" stroke="var(--ip-eye, #FFFFFF)" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"/>' +
      '<rect class="cursor-blink" x="144" y="41.5" width="15" height="3.4" rx="1.7" fill="var(--accent-bridge, #E9A820)"/>'
    );
  }

  function renderOrbitV2Mask64(uid) {
    var hm = uid + "-v2sq-hm";
    var om = uid + "-v2sq-om";
    return (
      "<defs>" +
        '<mask id="' + hm + '">' +
          '<rect width="64" height="64" fill="white"/>' +
          '<g transform="translate(32 32) rotate(-40)">' +
            '<path d="M 27,0 A 27,9.8 0 0,1 -27,0" stroke="black" stroke-width="5.2" fill="none"/>' +
          "</g>" +
          '<circle cx="24" cy="49.5" r="6.8" fill="black"/>' +
        "</mask>" +
        '<mask id="' + om + '">' +
          '<rect width="64" height="64" fill="white"/>' +
          '<circle cx="42.5" cy="13" r="6.5" fill="black"/>' +
          '<circle cx="24" cy="49.5" r="6.8" fill="black"/>' +
        "</mask>" +
      "</defs>" +
      '<rect x="2" y="2" width="60" height="60" rx="14.5" fill="var(--surface, #FFFFFF)" stroke="var(--border, #E2DFD5)" stroke-width="1.5"/>' +
      '<g mask="url(#' + om + ')" opacity="0.48">' +
        '<g transform="translate(32 32) rotate(-40)">' +
          '<path d="M -27,0 A 27,9.8 0 0,1 27,0" stroke="var(--brand, #1F6E58)" stroke-width="2.4" stroke-linecap="round" fill="none"/>' +
        "</g>" +
      "</g>" +
      '<g mask="url(#' + hm + ')">' +
        '<rect x="16" y="18" width="32" height="28" rx="8" fill="var(--brand, #1F6E58)"/>' +
        '<polyline points="23.5,26.5 29,32 23.5,37.5" fill="none" stroke="var(--ip-eye, #FFFFFF)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>' +
        '<rect class="cursor-blink" x="32" y="35.2" width="9.5" height="2.5" rx="1.25" fill="var(--accent-bridge, #E9A820)"/>' +
      "</g>" +
      '<g mask="url(#' + om + ')">' +
        '<g transform="translate(32 32) rotate(-40)">' +
          '<path d="M 27,0 A 27,9.8 0 0,1 -27,0" stroke="var(--brand, #1F6E58)" stroke-width="2.4" stroke-linecap="round" fill="none"/>' +
        "</g>" +
      "</g>" +
      renderDot(42.5, 13, 5.2) +
      renderFullOpenAiBlossom(24, 49.5, 5.4, "#10A37F")
    );
  }

  // --- Pack 3: obsidian-peel (DotWeb2PC Corner Peel Revealing Terminal) ---
  function renderObsidianPeelCard(x, y, size, uid) {
    var clipCard = uid + "-peel-card";
    var clipWeb = uid + "-peel-web";
    var gradCurl = uid + "-peel-curl";
    var s = (size / 172).toFixed(4);
    return (
      '<g transform="translate(' + x + " " + y + ") scale(" + s + ')">' +
        "<defs>" +
          '<clipPath id="' + clipCard + '"><rect x="0" y="0" width="172" height="172" rx="34"/></clipPath>' +
          '<clipPath id="' + clipWeb + '"><path d="M 0,0 L 172,0 L 172,26 C 152,46 70,128 28,172 L 0,172 Z"/></clipPath>' +
          '<linearGradient id="' + gradCurl + '" x1="32" y1="154" x2="168" y2="20" gradientUnits="userSpaceOnUse">' +
            '<stop offset="0%" stop-color="var(--brand, #1F6E58)"/>' +
            '<stop offset="55%" stop-color="#7BB4DE"/>' +
            '<stop offset="100%" stop-color="#D8EBF9"/>' +
          "</linearGradient>" +
        "</defs>" +
        '<g clip-path="url(#' + clipCard + ')">' +
          '<rect x="0" y="0" width="172" height="172" rx="34" fill="var(--term-bg, #0B1320)"/>' +
          '<polyline points="86,94 112,118 86,142" fill="none" stroke="#F8FAFC" stroke-width="11" stroke-linecap="round" stroke-linejoin="round"/>' +
          '<rect class="cursor-blink" x="122" y="132" width="36" height="10" rx="5" fill="var(--accent-bridge, #E9A820)"/>' +
          '<g clip-path="url(#' + clipWeb + ')">' +
            '<rect x="0" y="0" width="172" height="172" rx="34" fill="#F4F7FB"/>' +
            '<line x1="0" y1="38" x2="172" y2="38" stroke="#CBD5E1" stroke-width="2"/>' +
            '<circle cx="28" cy="21" r="6.2" fill="var(--brand, #10B981)"/>' +
            '<circle cx="48" cy="21" r="6.2" fill="#94A3B8"/>' +
            '<circle cx="68" cy="21" r="6.2" fill="#CBD5E1"/>' +
            '<rect x="16" y="50" width="96" height="56" rx="14" fill="#DCE7F5" opacity="0.85"/>' +
            renderDot(42, 78, 14) +
            renderFullOpenAiBlossom(82, 78, 14, "#059669") +
          "</g>" +
          '<path d="M 26,172 C 68,128 150,46 172,24 L 172,40 C 146,62 72,136 40,172 Z" fill="#000000" opacity="0.35"/>' +
          '<path d="M 26,172 C 60,132 134,60 162,12 C 169,20 172,30 172,40 C 152,34 132,56 100,88 C 70,118 46,146 32,172 Z" fill="url(#' + gradCurl + ')"/>' +
        "</g>" +
        '<rect x="1" y="1" width="170" height="170" rx="33" stroke="var(--ip-ring, #64748B)" stroke-width="2.5" opacity="0.55" fill="none"/>' +
      "</g>"
    );
  }

  function renderObsidianPeel186(uid) {
    return (
      renderObsidianPeelCard(22, 11, 50, uid) +
      '<rect x="88" y="26" width="18" height="20" rx="5.5" fill="var(--accent-bridge, #E9A820)"/>' +
      '<text x="97" y="40.2" text-anchor="middle" fill="#FFFFFF" font-family="ui-monospace, \'Cascadia Mono\', monospace" font-weight="800" font-size="12.5">2</text>' +
      '<rect x="116" y="15" width="56" height="42" rx="10" fill="var(--term-bg, #0E1726)" stroke="var(--brand, #1F6E58)" stroke-width="2"/>' +
      '<circle cx="126.5" cy="24" r="1.9" fill="#EF4444"/>' +
      '<circle cx="133" cy="24" r="1.9" fill="#F59E0B"/>' +
      '<circle cx="139.5" cy="24" r="1.9" fill="#10B981"/>' +
      '<path d="M128.5 34L137.5 40.5L128.5 47" stroke="#FFFFFF" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
      '<line class="cursor-blink" x1="143" y1="47" x2="158" y2="47" stroke="var(--accent-bridge, #E9A820)" stroke-width="3.2" stroke-linecap="round"/>'
    );
  }

  function renderObsidianPeel64(uid) {
    return (
      '<rect x="2" y="2" width="60" height="60" rx="14.5" fill="var(--term-bg, #0B1320)" stroke="var(--border-strong, #334155)" stroke-width="1.5"/>' +
      renderObsidianPeelCard(8, 8, 48, uid)
    );
  }

  // --- Pack 4: minimal-bridge (Non-anthropomorphic Pure Geometric Bridge) ---
  function renderMinimalBridge186() {
    return (
      '<rect x="18" y="16" width="50" height="40" rx="11" fill="none" stroke="var(--brand, #1F6E58)" stroke-width="3"/>' +
      '<circle cx="35" cy="36" r="8" fill="none" stroke="#3B82F6" stroke-width="2.6"/>' +
      '<circle cx="51" cy="36" r="8" fill="none" stroke="#10A37F" stroke-width="2.6"/>' +
      '<circle cx="43" cy="36" r="2.6" fill="var(--accent-bridge, #E9A820)"/>' +
      '<line x1="74" y1="36" x2="88" y2="36" stroke="var(--ip-ring, #94A3B8)" stroke-width="2.6" stroke-linecap="round"/>' +
      '<rect x="90" y="26" width="18" height="20" rx="5" fill="var(--accent-bridge, #E9A820)"/>' +
      '<text x="99" y="40.2" text-anchor="middle" fill="#FFFFFF" font-family="ui-monospace, \'Cascadia Mono\', monospace" font-weight="800" font-size="12.5">2</text>' +
      '<line x1="110" y1="36" x2="118" y2="36" stroke="var(--ip-ring, #94A3B8)" stroke-width="2.6" stroke-linecap="round"/>' +
      '<rect x="120" y="16" width="52" height="40" rx="10" fill="var(--brand, #1F6E58)"/>' +
      '<path d="M132 30L141 36.5L132 43" stroke="var(--ip-eye, #FFFFFF)" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
      '<line class="cursor-blink" x1="146" y1="43" x2="160" y2="43" stroke="var(--accent-bridge, #E9A820)" stroke-width="3" stroke-linecap="round"/>'
    );
  }

  function renderMinimalBridge64() {
    return (
      '<rect x="2" y="2" width="60" height="60" rx="14.5" fill="var(--surface, #FFFFFF)" stroke="var(--border, #E2DFD5)" stroke-width="1.5"/>' +
      '<rect x="10" y="12" width="24" height="20" rx="6" fill="none" stroke="var(--brand, #1F6E58)" stroke-width="2.4"/>' +
      '<circle cx="19" cy="22" r="4" stroke="#3B82F6" stroke-width="2" fill="none"/>' +
      '<circle cx="25" cy="22" r="4" stroke="#10A37F" stroke-width="2" fill="none"/>' +
      '<path d="M22 35V42H30" stroke="var(--accent-bridge, #E9A820)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
      '<rect x="30" y="31" width="24" height="21" rx="6" fill="var(--brand, #1F6E58)"/>' +
      '<path d="M36 38L41 41.8L36 45.6" stroke="var(--ip-eye, #FFFFFF)" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
      '<line class="cursor-blink" x1="43.5" y1="45.6" x2="49" y2="45.6" stroke="var(--accent-bridge, #E9A820)" stroke-width="2.3" stroke-linecap="round"/>'
    );
  }

  // --- 32x32 Favicon Renderer ---
  function renderFavicon32(ipPack, pose) {
    if (ipPack === "minimal-bridge") {
      return (
        '<rect x="1.5" y="1.5" width="29" height="29" rx="7" fill="var(--brand, #1F6E58)"/>' +
        '<circle cx="10.5" cy="11.5" r="4" stroke="#60A5FA" stroke-width="2" fill="none"/>' +
        '<path d="M13 18.5L17.5 22L13 25.5" stroke="#FFFFFF" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
        '<line x1="20" y1="25.5" x2="25.5" y2="25.5" stroke="var(--accent-bridge, #E9A820)" stroke-width="2.4" stroke-linecap="round"/>'
      );
    }
    var isLeft = ipPack === "orbit-turn" && pose === "turn-left";
    var eyeLeftCx = isLeft ? "9.5" : "11.2";
    var eyeLeftRx = isLeft ? "2.0" : "1.4";
    var eyeRightCx = isLeft ? "14.5" : "16.0";
    var eyeRightRx = isLeft ? "1.4" : "2.0";
    return (
      '<rect x="1" y="1" width="30" height="30" rx="7.5" fill="#132A23" stroke="var(--brand, #2B8A6E)" stroke-width="1.2"/>' +
      renderDot(6.2, 6.2, 3.8) +
      '<rect x="2.2" y="12.2" width="2.8" height="5.4" rx="1.4" fill="var(--accent-bridge, #E9A820)"/>' +
      '<rect x="4.2" y="8" width="16.5" height="13.5" rx="4.8" fill="var(--brand, #1F6E58)"/>' +
      '<rect x="7.4" y="10.2" width="11.8" height="9.2" rx="3" fill="rgba(8, 18, 15, 0.45)"/>' +
      '<ellipse cx="' + eyeLeftCx + '" cy="14.8" rx="' + eyeLeftRx + '" ry="2.3" fill="var(--ip-eye, #FFFFFF)"/>' +
      '<ellipse cx="' + eyeRightCx + '" cy="14.8" rx="' + eyeRightRx + '" ry="2.5" fill="var(--ip-eye, #FFFFFF)"/>' +
      '<rect x="16.2" y="16.5" width="14.2" height="13" rx="3.8" fill="#0B1017" stroke="var(--accent-bridge, #E9A820)" stroke-width="1.5"/>' +
      '<path d="M19.4 20.4L22.6 23L19.4 25.6" stroke="#FFFFFF" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" fill="none"/>' +
      '<line x1="24.4" y1="25.6" x2="28" y2="25.6" stroke="var(--accent-bridge, #E9A820)" stroke-width="2.2" stroke-linecap="round"/>'
    );
  }

  function renderWideInner(ipPack, pose, uid, isHero) {
    if (ipPack === "orbit-v2-mask") return renderOrbitV2Mask186(uid);
    if (ipPack === "obsidian-peel") return renderObsidianPeel186(uid);
    if (ipPack === "minimal-bridge") return renderMinimalBridge186();
    return renderOrbitTurnHead186(pose, uid, Boolean(isHero)) + renderBridgeAndTerminal186(pose);
  }

  function renderMark(slotType, opts) {
    var options = opts || {};
    var slot = slotType || "header-mark";
    var ipPack = options.ipPack || state.ipPack || "orbit-turn";
    var pose = options.pose || state.pose || "turn-right";
    var uid = options.idPrefix ? String(options.idPrefix) : nextUid("w2p");

    // Check custom IP pack renderer first
    if (customIpRenderers[ipPack] && typeof customIpRenderers[ipPack] === "function") {
      var customOut = customIpRenderers[ipPack](slot, {
        ipPack: ipPack,
        pose: pose,
        theme: options.theme || state.theme,
        stylePack: options.stylePack || state.stylePack,
        uid: uid
      });
      if (typeof customOut === "string" && customOut.indexOf("<svg") !== -1) {
        return customOut;
      }
    }

    var viewBox = "0 0 186 72";
    var clsList = ["w2p-svg"];
    if (slot === "header-mark") {
      clsList.push("brand-mark-svg");
      viewBox = "0 0 186 72";
    } else if (slot === "consent-mark") {
      clsList.push("brand-mark-svg", "consent-mark-svg");
      viewBox = "0 0 186 72";
    } else if (slot === "hero-logo") {
      clsList.push("hero-logo-svg");
      viewBox = "0 0 580 360";
    } else if (slot === "app-icon") {
      clsList.push("app-icon-svg");
      viewBox = "0 0 64 64";
    } else if (slot === "favicon") {
      clsList.push("favicon-svg");
      viewBox = "0 0 32 32";
    }
    if (options.className) {
      clsList.push(String(options.className));
    }

    var inlineStyleParts = [];
    if (options.gazeX !== undefined && options.gazeX !== null) {
      inlineStyleParts.push("--ip-gaze-x:" + (typeof options.gazeX === "number" ? options.gazeX + "px" : String(options.gazeX)));
    }
    if (options.gazeY !== undefined && options.gazeY !== null) {
      inlineStyleParts.push("--ip-gaze-y:" + (typeof options.gazeY === "number" ? options.gazeY + "px" : String(options.gazeY)));
    }
    var styleAttr = inlineStyleParts.length ? ' style="' + escapeAttr(inlineStyleParts.join(";")) + '"' : "";
    var sizeAttrs = "";
    if (options.width) sizeAttrs += ' width="' + escapeAttr(options.width) + '"';
    if (options.height) sizeAttrs += ' height="' + escapeAttr(options.height) + '"';

    var body = "";
    if (slot === "favicon") {
      body = renderFavicon32(ipPack, pose);
    } else if (slot === "app-icon") {
      if (ipPack === "orbit-v2-mask") body = renderOrbitV2Mask64(uid);
      else if (ipPack === "obsidian-peel") body = renderObsidianPeel64(uid);
      else if (ipPack === "minimal-bridge") body = renderMinimalBridge64();
      else body = renderOrbitTurnAppIcon64(pose, uid);
    } else if (slot === "hero-logo") {
      body =
        '<g transform="translate(26 16) scale(2.84)">' +
          renderWideInner(ipPack, pose, uid, true) +
        "</g>" +
        renderWordmark580(324);
    } else {
      body = renderWideInner(ipPack, pose, uid);
    }

    return (
      '<svg xmlns="http://www.w3.org/2000/svg" class="' +
      escapeAttr(clsList.join(" ")) +
      '" viewBox="' +
      viewBox +
      '"' +
      sizeAttrs +
      styleAttr +
      ' fill="none" data-rendered-ip="' +
      escapeAttr(ipPack) +
      '" data-rendered-pose="' +
      escapeAttr(pose) +
      '" aria-hidden="true">' +
      body +
      "</svg>"
    );
  }

  // --- State & DOM Synchronization ---
  function getState() {
    return {
      theme: state.theme,
      stylePack: state.stylePack,
      ipPack: state.ipPack,
      pose: state.pose
    };
  }

  function syncRootAttributes() {
    if (typeof document === "undefined" || !document.documentElement) return;
    applyingDomAttrs = true;
    try {
      var root = document.documentElement;
      root.setAttribute("data-theme", state.theme);
      root.setAttribute("data-style-pack", state.stylePack);
      root.setAttribute("data-ip-pack", state.ipPack);
      root.setAttribute("data-ip-pose", state.pose);
      var legacyBtn = document.getElementById("theme-toggle-btn");
      if (legacyBtn) {
        legacyBtn.textContent = state.theme === "dark" ? "浅色模式" : "深色模式";
      }
    } finally {
      applyingDomAttrs = false;
    }
  }

  function persistAll() {
    safeStorageSet(STORAGE_KEYS.theme, state.theme);
    safeStorageSet(STORAGE_KEYS.legacyTheme, state.theme);
    safeStorageSet(STORAGE_KEYS.stylePack, state.stylePack);
    safeStorageSet(STORAGE_KEYS.ipPack, state.ipPack);
    safeStorageSet(STORAGE_KEYS.pose, state.pose);
  }

  function dispatchAppearanceChange() {
    if (typeof global.dispatchEvent !== "function" || typeof global.CustomEvent !== "function") return;
    global.dispatchEvent(
      new global.CustomEvent("webai2pc:appearance-change", {
        detail: getState()
      })
    );
  }

  function refreshAllMountedSwitchers() {
    if (typeof document === "undefined") return;
    var wrappers = document.querySelectorAll(".w2p-sw-wrap");
    for (var i = 0; i < wrappers.length; i++) {
      if (typeof wrappers[i]._w2pRefresh === "function") {
        wrappers[i]._w2pRefresh();
      }
    }
  }

  function applyMutationAndBroadcast() {
    syncRootAttributes();
    persistAll();
    if (typeof document !== "undefined") {
      mountAll(document);
      refreshAllMountedSwitchers();
    }
    dispatchAppearanceChange();
    return getState();
  }

  function setTheme(mode) {
    var next = mode === "toggle" ? (state.theme === "dark" ? "light" : "dark") : mode === "dark" ? "dark" : "light";
    state.theme = next;
    return applyMutationAndBroadcast();
  }

  function setStylePack(packId) {
    if (findById(STYLE_PACKS, packId)) {
      state.stylePack = packId;
    }
    return applyMutationAndBroadcast();
  }

  function setIpPack(ipId) {
    if (findById(IP_PACKS, ipId)) {
      state.ipPack = ipId;
    }
    return applyMutationAndBroadcast();
  }

  function setPose(poseId) {
    if (findById(POSES, poseId)) {
      state.pose = poseId;
    }
    return applyMutationAndBroadcast();
  }

  // --- Extensible Registration API ---
  function registerStylePack(id, spec) {
    if (!id || typeof id !== "string" || !spec || typeof spec !== "object") return false;
    var cleanId = id.trim();
    if (!cleanId) return false;
    var entry = {
      id: cleanId,
      name: String(spec.name || cleanId),
      desc: String(spec.desc || ""),
      swatches: Array.isArray(spec.swatches) && spec.swatches.length >= 3
        ? spec.swatches.slice(0, 3)
        : ["#F7F6F2", "#1F6E58", "#E9A820"]
    };
    var existingIdx = -1;
    for (var i = 0; i < STYLE_PACKS.length; i++) {
      if (STYLE_PACKS[i].id === cleanId) {
        existingIdx = i;
        break;
      }
    }
    if (existingIdx >= 0) STYLE_PACKS[existingIdx] = entry;
    else STYLE_PACKS.push(entry);

    customStyleSpecs[cleanId] = spec;
    ensureBaseStylesInjected();
    rebuildCustomPackStyles();
    refreshAllMountedSwitchers();
    return true;
  }

  function registerIpPack(id, spec) {
    if (!id || typeof id !== "string" || !spec || typeof spec !== "object") return false;
    var cleanId = id.trim();
    if (!cleanId) return false;
    var entry = {
      id: cleanId,
      name: String(spec.name || cleanId),
      desc: String(spec.desc || ""),
      supportsPose: Boolean(spec.supportsPose)
    };
    var existingIdx = -1;
    for (var i = 0; i < IP_PACKS.length; i++) {
      if (IP_PACKS[i].id === cleanId) {
        existingIdx = i;
        break;
      }
    }
    if (existingIdx >= 0) IP_PACKS[existingIdx] = entry;
    else IP_PACKS.push(entry);

    if (typeof spec.render === "function") {
      customIpRenderers[cleanId] = spec.render;
    } else if (spec.svgMap && typeof spec.svgMap === "object") {
      customIpRenderers[cleanId] = function (slotType) {
        return spec.svgMap[slotType] || spec.svgMap["header-mark"] || "";
      };
    }
    if (spec.cssVars || spec.variables) {
      customIpCssVars[cleanId] = spec.cssVars || spec.variables;
    }
    ensureBaseStylesInjected();
    rebuildCustomPackStyles();
    if (state.ipPack === cleanId && typeof document !== "undefined") {
      mountAll(document);
    }
    refreshAllMountedSwitchers();
    return true;
  }

  // --- Promo Video Pipeline StylePack Exporter ---
  function resolvePackTokens(packId, mode) {
    var builtin = BUILTIN_STYLE_TOKENS[packId] || BUILTIN_STYLE_TOKENS["warm-paper"];
    var custom = customStyleSpecs[packId];
    var base = Object.assign({}, builtin[mode] || builtin.light);
    if (custom) {
      var extra = mode === "dark" ? (custom.dark || custom.darkCssVars) : (custom.light || custom.cssVars || custom.variables);
      if (extra && typeof extra === "object") {
        Object.assign(base, extra);
      }
    }
    return base;
  }

  function exportPromoStylePack() {
    var styleEntry = findById(STYLE_PACKS, state.stylePack) || STYLE_PACKS[0];
    var ipEntry = findById(IP_PACKS, state.ipPack) || IP_PACKS[0];
    var lightTokens = resolvePackTokens(styleEntry.id, "light");
    var darkTokens = resolvePackTokens(styleEntry.id, "dark");
    var activeTokens = state.theme === "dark" ? darkTokens : lightTokens;

    return {
      schemaVersion: "1.0",
      product: "DotWeb2PC",
      stylePack: {
        id: styleEntry.id,
        name: styleEntry.name,
        desc: styleEntry.desc,
        swatches: styleEntry.swatches.slice()
      },
      activeTheme: state.theme,
      palettes: {
        light: {
          canvas: lightTokens["--bg"],
          surface: lightTokens["--surface"],
          surfaceInset: lightTokens["--surface-inset"],
          border: lightTokens["--border"],
          text: lightTokens["--text"],
          muted: lightTokens["--muted"],
          brand: lightTokens["--brand"],
          accentBridge: lightTokens["--accent-bridge"],
          ipRing: lightTokens["--ip-ring"],
          ipEye: lightTokens["--ip-eye"],
          terminalBg: lightTokens["--term-bg"],
          terminalFg: lightTokens["--term-fg"],
          hostDot: lightTokens["--link-accent"],
          hostChatGPT: "#10A37F"
        },
        dark: {
          canvas: darkTokens["--bg"],
          surface: darkTokens["--surface"],
          surfaceInset: darkTokens["--surface-inset"],
          border: darkTokens["--border"],
          text: darkTokens["--text"],
          muted: darkTokens["--muted"],
          brand: darkTokens["--brand"],
          accentBridge: darkTokens["--accent-bridge"],
          ipRing: darkTokens["--ip-ring"],
          ipEye: darkTokens["--ip-eye"],
          terminalBg: darkTokens["--term-bg"],
          terminalFg: darkTokens["--term-fg"],
          hostDot: darkTokens["--link-accent"],
          hostChatGPT: "#10A37F"
        }
      },
      activeTokens: activeTokens,
      radii: {
        modal: 14,
        card: 12,
        inner: 8,
        control: 7,
        pill: 999
      },
      motion: {
        gazeDurationMs: 180,
        easing: "cubic-bezier(0.23, 1, 0.32, 1)",
        cubicBezier: [0.23, 1, 0.32, 1],
        highFreqSwitchMs: 120,
        cursorBlinkMs: 1150,
        reducedMotionSupported: true
      },
      ipConfig: {
        ipPack: ipEntry.id,
        name: ipEntry.name,
        supportsPose: ipEntry.supportsPose,
        pose: state.pose,
        viewBoxes: {
          headerMark: "0 0 186 72",
          consentMark: "0 0 186 72",
          heroLogo: "0 0 580 360",
          appIcon: "0 0 64 64",
          favicon: "0 0 32 32"
        }
      }
    };
  }

  // --- Slot & Switcher Mounting ---
  function mountAll(root) {
    if (typeof document === "undefined") return 0;
    var scope = root || document;
    var nodes = [];
    if (scope.nodeType === 1 && scope.hasAttribute && scope.hasAttribute("data-brand-slot")) {
      nodes.push(scope);
    }
    if (scope.querySelectorAll) {
      var found = scope.querySelectorAll("[data-brand-slot]");
      for (var i = 0; i < found.length; i++) {
        nodes.push(found[i]);
      }
    }
    for (var j = 0; j < nodes.length; j++) {
      var el = nodes[j];
      if (el.getAttribute("data-brand-locked") === "v2") continue;
      var slotType = el.getAttribute("data-brand-slot") || "header-mark";
      var slotIp = el.getAttribute("data-slot-ip") || undefined;
      var slotPose = el.getAttribute("data-slot-pose") || undefined;
      var slotCls = el.getAttribute("data-slot-class") || undefined;
      el.innerHTML = renderMark(slotType, {
        ipPack: slotIp,
        pose: slotPose,
        className: slotCls
      });
    }

    if (scope.querySelectorAll) {
      var swContainers = scope.querySelectorAll("[data-appearance-switcher]");
      for (var k = 0; k < swContainers.length; k++) {
        if (!swContainers[k].querySelector(".w2p-sw-wrap")) {
          mountSwitcher(swContainers[k]);
        }
      }
    }
    return nodes.length;
  }

  function bindGlobalPopoverListeners() {
    if (listenersBound || typeof document === "undefined") return;
    listenersBound = true;

    document.addEventListener("click", function (ev) {
      if (!activePopoverCloseFn) return;
      // A selection re-renders the menu before this event bubbles to document.
      if (ev.composedPath && ev.composedPath().some(function (node) {
        return node.classList && node.classList.contains("w2p-sw-wrap");
      })) return;
      var target = ev.target;
      if (target && target.closest && target.closest(".w2p-sw-wrap")) return;
      activePopoverCloseFn(false);
    });

    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && activePopoverCloseFn) {
        activePopoverCloseFn(true);
      }
    });

    if (document.documentElement && typeof MutationObserver === "function" && !themeObserver) {
      themeObserver = new MutationObserver(function () {
        if (applyingDomAttrs) return;
        var domTheme = document.documentElement.getAttribute("data-theme");
        if ((domTheme === "light" || domTheme === "dark") && domTheme !== state.theme) {
          state.theme = domTheme;
          safeStorageSet(STORAGE_KEYS.theme, state.theme);
          safeStorageSet(STORAGE_KEYS.legacyTheme, state.theme);
          refreshAllMountedSwitchers();
          dispatchAppearanceChange();
        }
      });
      themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["data-theme"]
      });
    }
  }

  function copyJsonText(text, onDone) {
    if (global.navigator && global.navigator.clipboard && typeof global.navigator.clipboard.writeText === "function") {
      global.navigator.clipboard.writeText(text).then(
        function () { onDone(true); },
        function () { fallbackCopy(text, onDone); }
      );
      return;
    }
    fallbackCopy(text, onDone);
  }

  function fallbackCopy(text, onDone) {
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "readonly");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      ta.style.pointerEvents = "none";
      document.body.appendChild(ta);
      ta.select();
      var ok = document.execCommand("copy");
      document.body.removeChild(ta);
      onDone(Boolean(ok));
    } catch (e) {
      onDone(false);
    }
  }

  function mountSwitcher(containerEl, opts) {
    if (typeof document === "undefined") return null;
    var host = typeof containerEl === "string" ? document.querySelector(containerEl) : containerEl;
    if (!host) return null;

    ensureBaseStylesInjected();
    bindGlobalPopoverListeners();

    var options = opts || {};
    var isInline = Boolean(options.inline || host.getAttribute("data-appearance-inline") === "1");
    host.innerHTML = "";

    var wrap = document.createElement("div");
    wrap.className = isInline ? "w2p-sw-wrap w2p-sw-inline-wrap" : "w2p-sw-wrap";

    var trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "w2p-sw-trigger btn btn-sm";
    trigger.setAttribute("aria-haspopup", "dialog");
    trigger.setAttribute("aria-expanded", "false");
    trigger.title = options.title || "切换外观风格、IP 图标包与转向姿态";

    var popover = document.createElement("div");
    popover.className = isInline ? "w2p-sw-inline-panel" : "w2p-sw-popover";
    if (!isInline) {
      popover.setAttribute("role", "dialog");
      popover.setAttribute("aria-label", "外观风格与品牌图标设置");
    }

    function closePopover(restoreFocus) {
      popover.classList.remove("open");
      trigger.setAttribute("aria-expanded", "false");
      if (activePopoverCloseFn === closePopover) {
        activePopoverCloseFn = null;
      }
      if (restoreFocus) {
        try { trigger.focus({ preventScroll: true }); } catch (e) {}
      }
    }

    trigger.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var isOpen = popover.classList.contains("open");
      if (activePopoverCloseFn && activePopoverCloseFn !== closePopover) {
        activePopoverCloseFn(false);
      }
      if (isOpen) {
        closePopover(false);
      } else {
        renderPopoverContents();
        popover.classList.add("open");
        trigger.setAttribute("aria-expanded", "true");
        activePopoverCloseFn = closePopover;
      }
    });

    function renderTriggerContents() {
      var curStyle = findById(STYLE_PACKS, state.stylePack) || STYLE_PACKS[0];
      var sw = curStyle.swatches || ["#F7F6F2", "#1F6E58", "#E9A820"];
      var labelText = options.compactLabel || host.hasAttribute("data-appearance-compact") ? "外观" : ("外观 · " + curStyle.name);
      trigger.innerHTML =
        '<span class="w2p-sw-dots" aria-hidden="true">' +
          '<span class="w2p-sw-dot" style="background:' + escapeAttr(sw[1]) + '"></span>' +
          '<span class="w2p-sw-dot" style="background:' + escapeAttr(sw[2]) + '"></span>' +
        "</span>" +
        "<span>" + escapeAttr(labelText) + "</span>";
    }

    function renderPopoverContents() {
      var curIp = findById(IP_PACKS, state.ipPack) || IP_PACKS[0];
      var html = "";

      // 1. Theme Mode
      html +=
        "<div>" +
          '<div class="w2p-sw-sec-hd"><span>明暗主题</span><span>' + (state.theme === "dark" ? "深色工作台" : "浅色工作台") + "</span></div>" +
          '<div class="w2p-sw-seg">' +
            '<button type="button" class="w2p-sw-seg-btn' + (state.theme === "light" ? " active" : "") + '" data-w2p-theme="light">浅色模式</button>' +
            '<button type="button" class="w2p-sw-seg-btn' + (state.theme === "dark" ? " active" : "") + '" data-w2p-theme="dark">深色模式</button>' +
          "</div>" +
        "</div>";

      // 2. Style Packs
      html += '<div><div class="w2p-sw-sec-hd"><span>外观风格包</span><span>' + STYLE_PACKS.length + " 套</span></div><div class=\"w2p-sw-grid2\">";
      for (var i = 0; i < STYLE_PACKS.length; i++) {
        var sp = STYLE_PACKS[i];
        var sw = sp.swatches || ["#F7F6F2", "#1F6E58", "#E9A820"];
        html +=
          '<button type="button" class="w2p-sw-card' + (state.stylePack === sp.id ? " active" : "") + '" data-w2p-style="' + escapeAttr(sp.id) + '">' +
            '<div class="w2p-sw-card-top">' +
              '<span class="w2p-sw-card-title">' + escapeAttr(sp.name) + "</span>" +
              '<span class="w2p-sw-dots">' +
                '<span class="w2p-sw-dot" style="background:' + escapeAttr(sw[0]) + '"></span>' +
                '<span class="w2p-sw-dot" style="background:' + escapeAttr(sw[1]) + '"></span>' +
                '<span class="w2p-sw-dot" style="background:' + escapeAttr(sw[2]) + '"></span>' +
              "</span>" +
            "</div>" +
            '<span class="w2p-sw-card-sub">' + escapeAttr(sp.desc) + "</span>" +
          "</button>";
      }
      html += "</div></div>";

      // 3. IP Packs
      html += '<div><div class="w2p-sw-sec-hd"><span>IP 图标包</span><span>' + IP_PACKS.length + ' 款可选</span></div><div class="w2p-sw-grid2">';
      for (var j = 0; j < IP_PACKS.length; j++) {
        var ip = IP_PACKS[j];
        html +=
          '<button type="button" class="w2p-sw-card' + (state.ipPack === ip.id ? " active" : "") + '" data-w2p-ip="' + escapeAttr(ip.id) + '">' +
            '<div class="w2p-sw-ip-preview">' + renderMark("header-mark", { ipPack: ip.id, pose: state.pose }) + "</div>" +
            '<span class="w2p-sw-card-title">' + escapeAttr(ip.name) + "</span>" +
          "</button>";
      }
      html += "</div></div>";

      // 4. Poses
      html +=
        "<div>" +
          '<div class="w2p-sw-sec-hd"><span>IP 转向姿态</span><span>' + (curIp.supportsPose ? "实时联动" : "仅转向包生效") + "</span></div>" +
          '<div class="w2p-sw-seg w2p-sw-seg4">';
      for (var k = 0; k < POSES.length; k++) {
        var pz = POSES[k];
        html +=
          '<button type="button" class="w2p-sw-seg-btn' +
          (state.pose === pz.id ? " active" : "") +
          '" data-w2p-pose="' +
          escapeAttr(pz.id) +
          '"' +
          (!curIp.supportsPose ? " disabled" : "") +
          ">" +
          escapeAttr(pz.label) +
          "</button>";
      }
      html += "</div>";
      if (!curIp.supportsPose) {
        html += '<div class="w2p-sw-hint">切换至「星环小代理 · 3/4 转向」可调节 4 种视线姿态</div>';
      }
      html += "</div>";

      // 5. Promo StylePack JSON Copy (debug=1 only)
      var showDebugPromo = Boolean(
        global.location && String(global.location.search || "").indexOf("debug=1") !== -1
      );
      if (showDebugPromo) {
        html +=
          '<div class="w2p-sw-foot">' +
            '<button type="button" class="w2p-sw-copy-btn" data-w2p-copy-promo="1">复制宣传片 StylePack JSON</button>' +
          "</div>";
      }

      popover.innerHTML = html;
    }

    popover.addEventListener("click", function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest("button") : null;
      if (!btn) return;
      if (btn.hasAttribute("data-w2p-theme")) {
        setTheme(btn.getAttribute("data-w2p-theme"));
      } else if (btn.hasAttribute("data-w2p-style")) {
        setStylePack(btn.getAttribute("data-w2p-style"));
      } else if (btn.hasAttribute("data-w2p-ip")) {
        setIpPack(btn.getAttribute("data-w2p-ip"));
      } else if (btn.hasAttribute("data-w2p-pose") && !btn.disabled) {
        setPose(btn.getAttribute("data-w2p-pose"));
      } else if (btn.hasAttribute("data-w2p-copy-promo")) {
        var jsonPayload = JSON.stringify(exportPromoStylePack(), null, 2);
        copyJsonText(jsonPayload, function (ok) {
          btn.textContent = ok ? "已复制 StylePack JSON ✓" : "复制失败，请重试";
          setTimeout(function () {
            if (btn.isConnected) btn.textContent = "复制宣传片 StylePack JSON";
          }, 1600);
        });
      }
    });

    wrap._w2pRefresh = function () {
      if (isInline) {
        renderPopoverContents();
        return;
      }
      renderTriggerContents();
      if (popover.classList.contains("open")) {
        renderPopoverContents();
      }
    };

    if (isInline) {
      renderPopoverContents();
      wrap.appendChild(popover);
    } else {
      renderTriggerContents();
      wrap.appendChild(trigger);
      wrap.appendChild(popover);
    }
    host.appendChild(wrap);
    return wrap;
  }

  function hydrateInitialState() {
    var savedTheme = safeStorageGet(STORAGE_KEYS.theme) || safeStorageGet(STORAGE_KEYS.legacyTheme);
    var savedStyle = safeStorageGet(STORAGE_KEYS.stylePack);
    var savedIp = safeStorageGet(STORAGE_KEYS.ipPack);
    var savedPose = safeStorageGet(STORAGE_KEYS.pose);

    if (savedTheme === "dark" || savedTheme === "light") state.theme = savedTheme;
    if (savedStyle && findById(STYLE_PACKS, savedStyle)) state.stylePack = savedStyle;
    if (savedIp && findById(IP_PACKS, savedIp)) state.ipPack = savedIp;
    if (savedPose && findById(POSES, savedPose)) state.pose = savedPose;

    try {
      if (global.location && global.location.search && typeof URLSearchParams === "function") {
        var params = new URLSearchParams(global.location.search);
        var qTheme = params.get("theme");
        var qStyle = params.get("style");
        var qIp = params.get("ip");
        var qPose = params.get("pose");
        if (qTheme === "dark" || qTheme === "light") state.theme = qTheme;
        if (qStyle && findById(STYLE_PACKS, qStyle)) state.stylePack = qStyle;
        if (qIp && findById(IP_PACKS, qIp)) state.ipPack = qIp;
        if (qPose && findById(POSES, qPose)) state.pose = qPose;
      }
    } catch (e) {}
  }

  function init() {
    hydrateInitialState();
    ensureBaseStylesInjected();
    rebuildCustomPackStyles();
    syncRootAttributes();
    persistAll();
    bindGlobalPopoverListeners();
    if (typeof document !== "undefined" && document.body) {
      mountAll(document);
      refreshAllMountedSwitchers();
    }
    return getState();
  }

  // Zero-FOUC early paint bootstrap before body finishes parsing
  if (typeof document !== "undefined" && document.documentElement) {
    hydrateInitialState();
    ensureBaseStylesInjected();
    syncRootAttributes();
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () {
        init();
      });
    } else {
      init();
    }
  }

  var api = {
    STYLE_PACKS: STYLE_PACKS,
    IP_PACKS: IP_PACKS,
    POSES: POSES,
    getState: getState,
    setTheme: setTheme,
    setStylePack: setStylePack,
    setIpPack: setIpPack,
    setPose: setPose,
    registerStylePack: registerStylePack,
    registerIpPack: registerIpPack,
    exportPromoStylePack: exportPromoStylePack,
    renderMark: renderMark,
    mountAll: mountAll,
    mountSwitcher: mountSwitcher,
    init: init
  };

  global.DotWeb2PCBrand = global.WebAI2PCBrand = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof window !== "undefined" ? window : globalThis);

/* ==========================================================================
   DotWeb2PC Shared Bilingual i18n Engine (ZH / EN)
   Default: "zh" (preserves canonical Chinese DOM verbatim)
   Toggle:  #lang-toggle-btn in top header (persisted in localStorage)
   ========================================================================== */
(function (global) {
  "use strict";
  if (typeof document === "undefined" || typeof window === "undefined") return;

  var STORAGE_KEY = "webai2pc_lang";
  var ZH_TO_EN = {
    "DotWeb2PC · 本地控制台": "DotWeb2PC · Local Console",
    "DotWeb2PC · ChatGPT Dot Work 实战指南": "DotWeb2PC · ChatGPT Dot Work Guide",
    "在线": "Online",
    "离线": "Offline",
    "连接中": "Connecting",
    "工作区开发": "Workspace Dev",
    "全盘开发": "Full-Disk Dev",
    "仅改文件": "Edit Files Only",
    "只读": "Read-Only",
    "一键只读": "Read-Only",
    "恢复开发": "Resume Dev",
    "实战教程": "Guides",
    "设置": "Settings",
    "← 返回主控台": "← Back to Console",
    "返回 Studio 控制台": "Back to Console",
    "深色模式": "Dark Mode",
    "浅色模式": "Light Mode",
    "离线示例预览": "Offline Preview",
    "正在检测本地 Studio 服务连接状态…": "Checking local Studio service status…",
    "输入本机连接口令解锁本地应急开关": "Enter Local Passcode to Unlock Controls",
    "安全控制面板默认仅开放本机": "This console defaults to local loopback",
    "访问（公网网关自动拦截外部管理请求）；本机会话失效时可输入口令重新验证本地应急开关。": "access only (public gateways block external admin requests). Re-enter your passcode if the local session expires.",
    "显示": "Show",
    "隐藏": "Hide",
    "验证并解锁": "Verify & Unlock",
    "本机直连已自动授权": "Local loopback auto-authorized",
    "解锁会话": "Unlock Session",
    "复制 /mcp 地址": "Copy /mcp URL",
    "网页版 ChatGPT": "Web ChatGPT",
    "已连": "Connected",
    "复制连接地址": "Copy MCP URL",
    "复制 ChatGPT 连接地址": "Copy ChatGPT MCP URL",
    "已复制": "Copied",
    "详情与配对 ▾": "Details & Pairing ▾",
    "收起详情 ▴": "Hide Details ▴",
    "接入向导": "Setup Wizard",
    "首次接入向导": "Quick Setup",
    "我有 Cloudflare 账号（或愿用 Google 快捷登录）": "I have a Cloudflare account (or can sign in with Google)",
    "粘贴一次令牌，3 秒自动部署免费专属网关（": "Paste a token once to deploy a free permanent gateway (",
    "），关机重启永不变址。": ") in 3s — URL never changes across reboots.",
    "我有自己的云服务器（VPS）或自有固定域名": "I have my own cloud server (VPS) or custom HTTPS domain",
    "一键在云服务器部署 24 小时常驻主站，或接入已有 HTTPS 反代与隧道域名。": "Deploy a 24/7 VPS relay in one click or attach an existing HTTPS domain/tunnel.",
    "未勾选额外资源：将使用「免登录直连固定通道」，零注册直接生成连接网址。": "No extra accounts checked: using Instant No-Login Direct Tunnel out of the box.",
    "未勾选额外资源：默认调用系统内置 OpenSSH 免登录直连，零注册直接生成固定连接网址。": "No extra accounts checked: using built-in OS OpenSSH direct connect out of the box with a fixed URL.",
    "未勾选额外资源：默认调用系统内置 OpenSSH 免登录直连（本机 Ed25519 密钥 + SSHv2 / HTTPS 加密），零注册直接生成固定连接网址。": "No extra accounts checked: uses built-in OS OpenSSH direct connect (local Ed25519 key + SSHv2 / HTTPS encryption) for a zero-signup fixed URL.",
    "已选 Cloudflare 账号：下一步将引导你 3 秒自动部署终身固定网址（*.workers.dev）。": "Cloudflare selected: Step 2 will deploy your permanent *.workers.dev gateway in 3 seconds.",
    "已选自有云服务器 / 域名：下一步将引导你一键部署 24h 主站或绑定自有 HTTPS 域名。": "VPS / Domain selected: Step 2 will set up your 24/7 VPS relay or custom HTTPS domain.",
    "已勾选两项资源：下一步默认优先使用更省心的「Cloudflare 3 秒固定网关」，也可一键切到自有服务器。": "Both checked: defaulting to Cloudflare 3s Fixed Gateway (easiest), with a 1-click switch to your VPS.",
    "所有设置后续随时可在右上角「设置」中更改": "You can change any of these anytime in Settings",
    "下一步：生成连接网址 →": "Next: Generate MCP URL →",
    "你同时勾选了两项资源，当前使用：": "Both assets checked — active route:",
    "Cloudflare 3 秒固定网关（省心推荐）": "Cloudflare 3s Fixed Gateway (Recommended)",
    "自有云服务器 / 域名": "My Cloud Server / Domain",
    "部署 Cloudflare 专属固定网关": "Deploy Cloudflare Fixed Gateway",
    "令牌仅用于本次部署，完成后立即销毁": "Token is used once and wiped immediately after deploy",
    "① 打开 Cloudflare 预填令牌页": "① Open Cloudflare Token Page",
    "② 粘贴生成的 Cloudflare API 令牌": "② Paste Cloudflare API Token",
    "选填：自定义域名（无则留空）": "Optional: Custom domain (leave blank if none)",
    "③ 3 秒部署固定网址": "③ Deploy in 3s",
    "接入自有云服务器或固定域名": "Connect Your VPS or Custom Domain",
    "云服务器一键建主站": "1-Click 24/7 VPS Relay",
    "已有 HTTPS 域名": "Existing HTTPS Domain",
    "服务器公网 IP（如 203.0.113.10）": "Server public IP (e.g. 203.0.113.10)",
    "SSH 密码（已配本机密钥可留空）": "SSH password (leave blank if using local SSH key)",
    "一键部署 24h 主站": "Deploy 24/7 Relay",
    "输入已反代本机端口的完整 HTTPS 域名（如 https://mcp.example.com）": "Full HTTPS domain forwarding to this PC (e.g. https://mcp.example.com)",
    "保存并启用此域名": "Save & Enable Domain",
    "请先完成上方 Cloudflare 3 秒部署以生成固定网址…": "Complete the 3s Cloudflare deploy above to generate your fixed URL…",
    "请先完成上方云服务器或固定域名配置…": "Complete the VPS or custom domain setup above first…",
    "复制地址并打开 ChatGPT 插件页": "Copy URL & Open ChatGPT Plugins",
    "仅复制地址": "Copy URL Only",
    "正在等待网页端完成授权连接（点完允许后此处会自动变绿打勾）…": "Waiting for web host authorization (auto-completes once you click Allow)…",
    "正在等待网页端完成授权连接（点完允许后此处会自动打勾）…": "Waiting for web host authorization (auto-completes once you click Allow)…",
    "← 上一步": "← Back",
    "下一步：选目录与发首句 →": "Next: Folder & First Prompt →",
    "1. 确认开放给 AI 的本地工作目录": "1. Confirm Local Workspace Folder",
    "换个文件夹": "Change Folder",
    "AI 默认只在此目录内读写与运行代码；每次修改自动留存快照，可在主控台右栏一键撤回。": "AI reads/writes inside this folder by default. Every file edit saves an instant undo snapshot.",
    "2. 复制第一句测试指令发给网页端 AI": "2. Send Your First Test Prompt in Web AI",
    "复制首句测试词": "Copy Test Prompt",
    "4 步连上并体验你的网页端 AI": "Connect & Try Your Web AI in 4 Steps",
    "连上后立刻体验": "Try 3 Live Demos",
    "下一步：连上后立刻体验 →": "Next: Try 3 Live Demos →",
    "直接进入主控台": "Skip to Console",
    "选一个下面的一句话案例，复制后在对话框里输入": "Pick a one-shot demo below, copy the prompt, type",
    "选中你刚命名的连接器，粘贴发送即可看效果。": "in chat to pick your connector, and paste to run.",
    "完成并进入主控台": "Finish & Enter Console",
    "通道设置": "Gateways",
    "已连上网页端 AI · 首句发送唤醒词即可开始": "Web AI connected · Send the wake word to start",
    "复制首句唤醒测试词": "Copy First Wake Prompt",
    "复制 AI 操作守则（推荐存入 Skills）": "Copy AI Rules (Save to Skills)",
    "开机自启": "Launch at Login",
    "当前未开启公网 HTTPS 通道，网页端 AI 需要公网 HTTPS 地址才能连接。": "No public HTTPS gateway is active. Web AI hosts require an HTTPS endpoint.",
    "一键开启默认连接网关": "Enable Default Gateway",
    "本机浏览器暂未直连 *.workers.dev（首次绑定提示）": "Local browser cannot reach *.workers.dev directly (first-time setup)",
    "若浏览器打开连接器授权页加载缓慢，可在代理软件临时切全局 10 秒完成绑定，或在设置页填写自定义域名。": "If the connector consent page loads slowly, switch your proxy to Global for 10s or configure a custom domain in Settings.",
    "自定义域名": "Custom Domain",
    "正在建立加密连接通道…": "Establishing encrypted tunnel…",
    "复制地址": "Copy URL",
    "复制给 Work 模式帮我连接": "Copy for ChatGPT Work Mode Setup",
    "复制给 ChatGPT 帮我连接": "Copy for ChatGPT Setup",
    "复制只读": "Copy Read-Only",
    "首次绑定步骤与唤醒词": "First-Time Setup & Wake Words",
    "复制唤醒词": "Copy Wake Word",
    "复制 AI 守则": "Copy AI Rules",
    "复制 ChatGPT 首句": "Copy ChatGPT Prompt",
    "复制 ChatGPT 守则": "Copy ChatGPT Rules",
    "图文教程": "Visual Guides",
    "配对与已连会话": "Pairing & Sessions",
    "6位码": "6-Digit Code",
    "核对": "Verify",
    "复制 6 位码": "Copy 6-Digit Code",
    "复制核对码": "Copy Verify Code",
    "20 位固定备用口令（仅回环被拦截时使用）": "20-Char Backup Passcode (only if loopback is blocked)",
    "显示口令": "Show Passcode",
    "复制备用口令": "Copy Backup Passcode",
    "已连接网页会话列表": "Connected Web Sessions",
    "全部断开": "Disconnect All",
    "开放工作目录": "Workspace Folders",
    "当前权限设置": "Permission Tier",
    "点击即生效": "Instant",
    "工作目录内读写与运行": "Read, edit & run inside workspaces",
    "不限目录读写与运行（高权限）": "Full-disk read, edit & run (elevated)",
    "仅查看与搜索，禁止改动": "View & search only, no writes",
    "仅修改文件，禁止运行命令": "Edit files only, no shell commands",
    "当前为「全盘开发（不限目录）」模式，下方列表仅作为未传路径时的默认起始目录。": "Full-Disk Dev mode is active. Folders below serve as default working directories when no path is given.",
    "添加": "Add",
    "选文件夹": "Browse…",
    "以只读参考目录添加": "Add as read-only reference",
    "浏览目录树": "Folder Tree",
    "常用目录快选 ▸": "Quick Picks ▸",
    "自动扫描的本机常见代码目录": "Detected local project directories",
    "刷新": "Refresh",
    "浏览本机盘符与文件夹": "Browse Local Drives & Folders",
    "收起": "Collapse",
    "盘符": "Drives",
    "上一级": "Up",
    "本机磁盘列表": "Local Drives",
    "添加当前目录": "Add Folder",
    "设为主目录": "Set Primary",
    "新建": "New Folder",
    "主读写目录": "Primary Read/Write",
    "只读参考目录": "Read-Only Reference",
    "读写": "Read/Write",
    "只读父目录": "Read-Only Parent",
    "移除": "Remove",
    "实时动态与撤回": "Live Activity & Undo",
    "在途任务": "Running Jobs",
    "修改撤回": "Undo Edits",
    "回收箱": "Trash",
    "调用记录": "Call Log",
    "查看后台命令输出流，可随时终止卡死进程": "Inspect background command streams and stop stuck processes anytime",
    "终止全部": "Stop All",
    "任务实时日志": "Live Job Output",
    "复制日志": "Copy Log",
    "关闭": "Close",
    "查看实时日志": "View Log",
    "写文件前自动留存快照，点「查看对比 Diff」审阅后回退": "Snapshots are saved before every edit. Review the diff and roll back in one click",
    "查看对比 Diff": "View Diff",
    "被清理的文件保存在可恢复安全回收箱，一键原位还原": "Deleted files stay in the recoverable trash for one-click restore",
    "原位还原": "Restore",
    "全部": "All",
    "仅异常": "Errors Only",
    "连接与网关": "Gateways",
    "待连": "Idle",
    "环境与系统": "Environment",
    "工具与扩展": "Tools & Packs",
    "工作区": "Workspace",
    "全盘": "Full-Disk",
    "技能管理": "Skills",
    "外观与图标": "Appearance",
    "支持多网关同时开启；点击任意通道展开配置，右上角开关可独立启停。": "Multiple gateways can run simultaneously. Click any card to configure, or toggle its switch independently.",
    "第 1 类 · 默认免配置": "Tier 1 · Zero-Config Default",
    "系统内置 OpenSSH 免登录直连": "Built-in OpenSSH Direct Connect",
    "OpenSSH 免登录直连": "OpenSSH Direct",
    "方式 1 · OpenSSH 免登录直连": "Option 1 · Built-in OpenSSH Direct",
    "直接调用系统自带 OpenSSH 建立加密反向隧道，零额外安装、零注册生成固定网址（*.srv.us），支持导出加密 PNG 恢复卡。": "Uses your OS built-in OpenSSH client for an encrypted reverse tunnel—zero extra install or signup, persistent URL (*.srv.us), and encrypted PNG recovery.",
    "调用系统自带 OpenSSH 建立加密反向隧道（本机 Ed25519 密钥 + SSHv2 ChaCha20-Poly1305 / AES-256-GCM + 公网 HTTPS/TLS + 本地 OAuth 2.1 PKCE），零注册生成固定网址（*.srv.us），支持导出 scrypt + AES-256-GCM 加密 PNG 恢复卡。": "Uses your OS built-in OpenSSH client for an encrypted reverse tunnel (local Ed25519 key + SSHv2 ChaCha20-Poly1305 / AES-256-GCM + HTTPS/TLS + local OAuth 2.1 PKCE)—zero-signup fixed URL (*.srv.us) and scrypt + AES-256-GCM encrypted PNG recovery.",
    "系统 OpenSSH 固定地址通道（srv.us 中继 · Ed25519 + SSHv2/TLS 加密）": "OS OpenSSH Fixed URL Tunnel (srv.us relay · Ed25519 + SSHv2/TLS encrypted)",
    "工作原理与依赖：": "How it works & dependencies:",
    "加密方式与前置依赖：": "Encryption & dependencies:",
    "采用本机持久 Ed25519 密钥认证（私钥留存本机）+ 系统自带 OpenSSH SSHv2 加密反向隧道（ChaCha20-Poly1305 / AES-256-GCM，出站 TCP 22，零额外二进制安装）+ 公网 HTTPS/TLS 传输（在 srv.us 边缘终结后经 SSHv2 隧道回源）+ 本地隔离垫片与 OAuth 2.1 PKCE（SHA-256）二次鉴权，恢复卡 PNG 采用 scrypt + AES-256-GCM 加密；国内家庭宽带通常可免代理直连。当 22 端口受阻切换至 *.trycloudflare.com 临时通道时，依赖官方 cloudflared 组件（未预装时首次从 GitHub Releases 自动下载，重启会换网址，单连接无在线率保障）。": "Uses local persistent Ed25519 key auth (private key stays on this PC) + OS built-in OpenSSH SSHv2 encrypted reverse tunnel (ChaCha20-Poly1305 / AES-256-GCM over outbound TCP 22, zero extra binaries) + public HTTPS/TLS (terminated at srv.us edge and forwarded over SSHv2) + local ingress shim and OAuth 2.1 PKCE (SHA-256) verification, with scrypt + AES-256-GCM encrypted PNG recovery cards; works directly without a proxy on typical home broadband. When port 22 is blocked and *.trycloudflare.com is used, it relies on official cloudflared (auto-downloaded from GitHub Releases on first use, URL changes on restart, no uptime SLA).",
    "当前为系统 OpenSSH 免登录固定网址（*.srv.us，本机 Ed25519 密钥 + SSHv2/TLS 加密，关机重启网址不变），可导出 scrypt + AES-256-GCM 加密恢复卡。": "Active OS OpenSSH fixed URL (*.srv.us, local Ed25519 key + SSHv2/TLS encrypted, persists across reboots); scrypt + AES-256-GCM encrypted recovery PNG ready.",
    "当前为免登录临时网址（*.trycloudflare.com，重启会变）；连上系统 OpenSSH 固定网址（*.srv.us）或部署 Cloudflare 网关后可导出加密恢复卡。": "Using temporary URL (*.trycloudflare.com, changes on restart); connect OS OpenSSH fixed URL (*.srv.us) or deploy a Cloudflare gateway to export an encrypted recovery PNG.",
    "当前处于临时快速通道（*.trycloudflare.com，重启会变网址）；点击下方「恢复 OpenSSH 固定网址（推荐）」可切回系统 OpenSSH 固定网址（*.srv.us），或同时开启第 2 类 Cloudflare 网关。": "Using temporary Quick Tunnel (*.trycloudflare.com, URL changes on restart); click 'Restore OpenSSH Fixed URL (Recommended)' below to return to OS OpenSSH (*.srv.us), or enable Tier 2 Cloudflare Gateway.",
    "检活测速": "Test Latency",
    "首选 · 固定地址": "Primary · Fixed URL",
    "连接中": "Connecting",
    "备用 · 重启会变": "Backup · Ephemeral",
    "临时备用通道": "Quick Backup Tunnel",
    "重连备用": "Reconnect Backup",
    "未开启（需要时打开上方开关即可同时显示两个 URL）": "Off (toggle above to show both URLs simultaneously)",
    "排查与调试": "Diagnostics & Logs",
    "查看底层引擎、降级态与脱敏实时日志": "Inspect active tunnel engine, fallback state, and redacted live logs",
    "已连接公共固定网关（节点标识：": "Connected to public fixed gateway (Node ID:",
    "），关机重启网址保持不变。": "); URL persists across reboots.",
    "调用系统自带 OpenSSH（本机 Ed25519 密钥 + SSHv2 / HTTPS 加密），零注册、零额外安装生成固定地址。": "Uses OS built-in OpenSSH (local Ed25519 key + SSHv2 / HTTPS encryption) for a zero-signup fixed URL.",
    "重连 OpenSSH": "Reconnect OpenSSH",
    "等待系统 OpenSSH（srv.us 中继）分配固定地址…": "Waiting for OS OpenSSH (srv.us relay) to assign fixed URL…",
    "系统 OpenSSH 通道暂未连通（可点击右侧重连或展开下方排查日志）": "OS OpenSSH tunnel not connected yet (click Reconnect or check logs below)",
    "开启备用（可与 OpenSSH 固定通道同时在线）": "Enable backup (runs alongside OpenSSH fixed tunnel)",
    "未开启（需要时打开上方开关即可与 OpenSSH 固定通道同时显示两个 URL）": "Off (toggle above to show both URLs alongside OpenSSH)",
    "使用 OpenSSH 直连": "Use OpenSSH Direct",
    "启用 OpenSSH 直连": "Enable OpenSSH Direct",
    "恢复 OpenSSH 固定网址（推荐）": "Restore OpenSSH Fixed URL (Recommended)",
    "重试连接 OpenSSH 固定网址": "Retry OpenSSH Fixed URL",
    "一键上手免登录直连": "Instant No-Login Direct Tunnel",
    "免登录直连": "Direct Tunnel",
    "零登录、零输入框，开箱即可复制地址连接，支持导出加密 PNG 身份恢复卡。": "No account or setup required. Copy the URL immediately and optionally export an encrypted PNG recovery card.",
    "当前使用中": "Active",
    "当前正在使用此方式": "Currently Active",
    "已连通": "Connected",
    "配置 ▾": "Configure ▾",
    "复制只读地址": "Copy Read-Only URL",
    "复制此卡地址": "Copy Card URL",
    "使用一键上手模式": "Use Direct Tunnel",
    "改用临时快速通道": "Switch to Quick Tunnel",
    "导出身份恢复卡 PNG": "Export Recovery PNG",
    "导入恢复卡 PNG": "Import Recovery PNG",
    "第 2 类 · 无服务器固定网址": "Tier 2 · Serverless Fixed URL",
    "Cloudflare 专属固定网关": "Cloudflare Fixed Gateway",
    "Cloudflare 网关": "Cloudflare Gateway",
    "支持 Google 快捷登录，粘贴一次 API 令牌 3 秒部署专属休眠网关，终身固定地址。": "Sign in with Google, paste an API token once, and deploy a permanent serverless gateway in 3 seconds.",
    "终身固定推荐": "Recommended",
    "未开启": "Off",
    "已保存固定网关网址，直接打开右上角开关即可连接，无需重填令牌。": "Saved fixed gateway URL found. Toggle the switch above to connect without re-entering a token.",
    "第 1 步：打开 Cloudflare 预填权限页（支持 Google 快捷登录）": "Step 1: Open Cloudflare pre-filled token page (Google login supported)",
    "第 2 步：粘贴 API 令牌（部署后立即销毁）": "Step 2: Paste API token (wiped immediately after deploy)",
    "选填：自定义域名（Active Zone，国内免切代理）": "Optional: Custom domain (Active Zone)",
    "检测到多个 Cloudflare 账号，请选择部署目标账号：": "Multiple Cloudflare accounts detected. Choose a target account:",
    "一键部署并开启（约 3 秒）": "Deploy & Enable (~3s)",
    "第 3 类 · 自有资产合一": "Tier 3 · Self-Hosted",
    "自有云服务器 24h 主站 或 自有固定域名": "Self-Hosted 24/7 VPS or Custom Domain",
    "自有主站": "Custom Server",
    "一键在云服务器建 24h 主站，或接入已有 Cloudflare Tunnel / Caddy / Nginx / FRP 域名。": "Deploy a 24/7 VPS relay in one click or attach your own Cloudflare Tunnel / Caddy / Nginx / FRP domain.",
    "服务器 / 域名": "VPS / Domain",
    "自有服务器建 24h 主站": "Deploy 24/7 VPS Relay",
    "自有固定域名 / 通用 HTTPS 反代": "Custom Domain / Reverse Proxy",
    "服务器公网 IP（必填）": "Server Public IP (required)",
    "SSH 密码（已配密钥可留空，不落盘）": "SSH Password (optional if key-based, never saved)",
    "使用本机默认 SSH 密钥免密登录": "Use default local SSH key",
    "高级项：SSH 私钥路径 / 端口 / 用户名 / 选填域名": "Advanced: SSH Key Path / Port / Username / Optional Domain",
    "一键部署 24h 主站并开启": "Deploy 24/7 Relay & Enable",
    "固定公网 HTTPS 域名": "Fixed Public HTTPS Domain",
    "选填：Cloudflare Named Tunnel 令牌": "Optional: Cloudflare Named Tunnel Token",
    "已有 SSH 免密反向隧道参数（可选）": "Existing SSH Reverse Tunnel Options (optional)",
    "保存并开启此网关": "Save & Enable Gateway",
    "配置默认 Python / Conda 解释器、开机与防休眠选项，以及本地后台服务控制。": "Configure the default Python/Conda runtime, startup & awake behavior, and local daemon controls.",
    "默认 Python / Conda 解释器": "Default Python / Conda Interpreter",
    "检测到的可用解释器": "Detected Interpreters",
    "自动识别项目虚拟环境或系统默认解释器": "Auto-detect project venv or system default",
    "自定义解释器路径（留空自动探测）": "Custom interpreter path (leave blank to auto-detect)",
    "保存路径": "Save Path",
    "系统运行行为": "System Behavior",
    "开机自动启动": "Launch at Login",
    "下次开机自动在后台拉起本地服务与已开启网关": "Start local service and enabled gateways automatically on login",
    "插电防自动休眠": "Prevent Sleep on AC Power",
    "外接电源时阻止系统睡眠（笔记本物理合盖仍会由硬件断网）": "Keep system awake while plugged in (closing a laptop lid still sleeps)",
    "显示系统托盘状态图标": "Show System Tray Icon",
    "在系统右下角显示在线灯，支持右键快速打开控制台或切只读": "Show status indicator in the tray with quick console and read-only actions",
    "服务控制": "Service Control",
    "确认执行后台服务操作？": "Confirm background service action?",
    "确认执行": "Confirm",
    "取消": "Cancel",
    "本地后台服务启停": "Local Daemon Lifecycle",
    "重启服务会短暂中断当前正在执行的工具调用": "Restarting briefly interrupts any in-flight tool calls",
    "锁定远程会话": "Lock Remote Sessions",
    "重启服务": "Restart Service",
    "停止服务": "Stop Service",
    "控制确认策略、可选扩展包、多机工具前缀与 16 项内置核心工具清单。": "Manage confirmation policies, optional extension packs, multi-PC tool prefixes, and the 16 built-in core tools.",
    "安全确认与扩展包": "Confirmations & Extension Packs",
    "写文件与运行命令前向宿主请求确认": "Ask host for confirmation before writes or commands",
    "只读模式自动关闭": "Auto-off in Read-Only",
    "只读模式下自动关闭": "Auto-off in Read-Only",
    "只读模式下自动开启": "Auto-on in Read-Only",
    "只读模式下自动强制开启": "Force-enabled in Read-Only",
    "只读模式下自动生效": "Always active in Read-Only",
    "关闭时配合宿主 Always allow 保持连贯开发；开启后每次写入或运行命令都会弹确认": "Turn off with Always Allow for smooth flow; turn on to confirm every write/command",
    "关闭时向宿主声明免弹窗兼容注解以支持 Always allow 连贯开发；开启后每次写入或运行命令都会弹确认": "When off, uses compatibility annotations so Always Allow runs smoothly; turn on to prompt before every write/command",
    "操作边界保护（可按需自主开关）": "Configurable Safety Boundaries",
    "允许受管浏览器访问本机开发端口、局域网与本地 HTML": "Allow managed browser to open localhost dev ports, LAN & local HTML",
    "默认开启以便预览 localhost / 127.0.0.1 / 局域网与授权目录内 HTML（自身控制端口与云元数据始终隔离）；关闭后仅访问公网网页": "On by default for localhost/LAN/local HTML previews (control plane & cloud metadata stay isolated); turn off to allow public URLs only",
    "隔离项目 .env 环境变量文件": "Isolate project .env files",
    "默认关闭以便开发时正常读写项目 .env（只读模式下自动开启隔离，自身状态目录密钥始终隔离）；开启后禁止 AI 读写任何 .env 文件": "Off by default for normal .env dev workflows (auto-on in Read-Only; control-plane secrets stay isolated); turn on to block AI access to .env",
    "隔离本机系统凭据目录（.ssh / .aws / 浏览器密码库 / 包仓库令牌）": "Isolate host credential folders (.ssh / .aws / browser vaults / package tokens)",
    "默认开启以防误读本机全局密钥（不影响读取模型权重缓存）；确需管理本机凭据文件时可关闭放行": "On by default to protect global keys (model caches remain readable); turn off if you want AI to manage credential files",
    "拦截高危直删与重置命令（引导移入可恢复回收箱）": "Block destructive delete/reset commands (guide to recoverable Trash)",
    "默认开启，拦截 rm -rf / git reset --hard / format 等不可逆操作并引导走可恢复回收箱；确需执行清理命令时可关闭放行": "On by default to intercept irreversible rm -rf / git reset --hard / format commands in favor of Trash; turn off when running cleanup scripts",
    "启用 Python 子进程沙盒审计钩子": "Enable Python subprocess audit sandbox hook",
    "默认关闭以兼容常规开发工具链（只读模式下自动强制开启）；开启后为 Python 子进程注入运行时审计拦截": "Off by default for dev toolchain compatibility (force-enabled in Read-Only); turn on to inject runtime audit hooks into Python subprocesses",
    "受管浏览器包": "Managed Browser Pack",
    "启动独立隔离浏览器完成网页查阅与截图，不触碰个人浏览器窗口": "Launch an isolated browser for web checks and screenshots without touching personal profiles",
    "默认开启，启动独立隔离浏览器完成网页查阅与截图，不触碰个人浏览器窗口": "On by default; launch an isolated browser for web checks and screenshots without touching personal profiles",
    "桌面窗口操控包": "Desktop Automation Pack",
    "提供离屏窗口画面感知与受控界面辅助，检测到键鼠活跃时自动礼让": "Off-screen window perception and guarded UI automation that yields to human input",
    "扫描本机全局技能目录（如 .claude / .codex）": "Scan global local skill folders (.claude / .codex)",
    "默认开启，只读发现本机其他编程工具全局技能；关闭后仅使用项目与受管技能库": "On by default to discover global skills read-only; turn off to use only workspace and managed skills",
    "多设备工具前缀": "Multi-Device Tool Prefix",
    "本机工具前缀（单台电脑保持默认 pc 即可；多电脑同连一个窗口时区分设备，如 desk / laptop）": "Local tool prefix (keep default 'pc' for one machine; use e.g. desk/laptop for multiple PCs)",
    "保存工具前缀": "Save Prefix",
    "默认 16 项核心工具说明": "16 Built-In Core Tools",
    "点击展开速查表": "Expand Reference",
    "开箱内置覆盖代码阅读、精准编辑、无窗口命令执行与技能管理的 16 项核心工具。": "16 built-in tools for code reading, surgical editing, windowless shell runs, and skills.",
    "修改": "Edit",
    "命令": "Run",
    "统一管理工作区与受管技能库，内置三级 AST 供应链安全体检与回收箱。": "Manage workspace and managed skills with 3-tier AST supply-chain scanning and trash recovery.",
    "刷新技能列表": "Refresh Skills",
    "正在读取本机技能库状态…": "Loading local skills…",
    "本机技能与详情": "Local Skills",
    "在线市场与体检安装": "Marketplace & Audit",
    "新建技能": "New Skill",
    "全部来源": "All Sources",
    "当前工作区": "Workspace",
    "受管技能库": "Managed Library",
    "其他本地目录": "Other Local",
    "检索": "Search",
    "点击左侧技能查看详情与 AST 体检结果": "Select a skill on the left to inspect details and AST audit results",
    "未选中技能": "No Skill Selected",
    "本地技能三级 AST 安全体检报告": "3-Tier AST Security Audit Report",
    "级别": "Level",
    "规则": "Rule",
    "文件 (file_rel)": "File (file_rel)",
    "详情说明": "Details",
    "查看已自动扫描的技能目录清单": "View scanned skill directories",
    "在线技能市场聚合检索（skills.sh / ClawHub / GitHub / MCP Registry）": "Federated Skill Search (skills.sh / ClawHub / GitHub / MCP Registry)",
    "搜索在线市场": "Search Market",
    "先体检后安装（三级 AST 供应链安全门禁）": "Audit Before Install (3-Tier AST Gate)",
    "粘贴 GitHub 仓库、ClawHub 标识或本地目录路径，先在内存中扫描再决定是否安装。": "Paste a GitHub repo, ClawHub ID, or local folder path to scan in memory before installing.",
    "主工作区项目": "Primary Workspace",
    "执行 AST 体检": "Run AST Audit",
    "规则编号": "Rule ID",
    "定位文件 (file_rel)": "File (file_rel)",
    "检测说明与修复建议": "Findings & Remediation",
    "我已逐条审阅上述 WARN 风险项与源码文件，确认继续安装": "I have reviewed the WARN items and source files and confirm installation",
    "若存在同名技能，先移入安全回收箱再覆盖": "Move any existing skill with the same name to Trash first",
    "确认安装此技能": "Install Skill",
    "新技能名称（英文/数字/连字符）": "New Skill Name (letters/digits/hyphens)",
    "保存位置范围": "Target Scope",
    "受管技能库（所有工作区共用）": "Managed Library (shared across workspaces)",
    "当前主工作区（.agents/skills/）": "Primary Workspace (.agents/skills/)",
    "填入模板": "Insert Template",
    "SKILL.md 完整内容": "Full SKILL.md Content",
    "若触发 WARN 提示，确认继续保存": "Confirm save if WARN findings occur",
    "若同名技能已存在，先移入回收箱再覆盖": "Move existing skill to Trash before overwriting",
    "安全体检并创建技能": "Audit & Create Skill",
    "移入安全回收箱的技能保留完整目录与哈希，可随时一键恢复。": "Trashed skills retain full folders and hashes for one-click restore.",
    "刷新回收箱": "Refresh Trash",
    "切换浅深模式、4 套主题风格包、4 套 IP 图标与转向姿态，偏好保存在本地浏览器。": "Switch light/dark theme, 4 style packs, and icon sets. Preferences are stored locally in your browser.",
    "节点身份恢复卡 PNG": "Node Identity Recovery Card PNG",
    "通过加密 PNG 图片备份或迁移本机固定节点身份": "Back up or migrate your fixed node identity via an encrypted PNG",
    "设置恢复卡加密口令（恢复时需输入同一口令）": "Set recovery card passphrase (required on restore)",
    "生成并下载身份恢复卡 PNG": "Generate & Download Recovery PNG",
    "选择备份的身份恢复卡 PNG 文件": "Select Recovery PNG File",
    "输入导出时设置的加密口令": "Enter the export passphrase",
    "解密并恢复固定节点身份": "Decrypt & Restore Identity",
    "文件修改前后对比 (Diff)": "File Edit Diff",
    "撤回此修改": "Revert Edit",
    "输入本机连接口令": "Enter local passcode",
    "输入或粘贴管理口令": "Enter or paste admin passcode",
    "输入或粘贴文件夹路径，回车添加": "Type or paste a folder path and press Enter",
    "新子文件夹名": "New subfolder name",
    "筛选工具名…": "Filter tools…",
    "粘贴生成的 Cloudflare API 令牌": "Paste Cloudflare API token",
    "例如 mcp.yourdomain.dpdns.org": "e.g. mcp.yourdomain.dpdns.org",
    "例如 203.0.113.10": "e.g. 203.0.113.10",
    "输入服务器 SSH 密码": "Enter server SSH password",
    "选填 SSH 私钥路径（如 ~/.ssh/id_ed25519）": "Optional SSH key path (e.g. ~/.ssh/id_ed25519)",
    "用户名 (默认 root)": "Username (default root)",
    "端口 22": "Port 22",
    "选填绑定域名（留空自动签发公网 IP 证书）": "Optional domain (leave blank for IP cert)",
    "例如 https://mcp.yourdomain.com": "e.g. https://mcp.yourdomain.com",
    "粘贴 eyJ... 令牌（已反代留空）": "Paste eyJ... token (leave blank if proxied)",
    "SSH 目标（如 root@vps.example.com）": "SSH target (e.g. root@vps.example.com)",
    "远端转发端口（默认 18096）": "Remote forward port (default 18096)",
    "公网 HTTPS 访问地址": "Public HTTPS URL",
    "填写解释器路径或项目 .venv 目录": "Enter interpreter path or project .venv",
    "默认 pc（小写字母、数字与下划线）": "Default: pc (lowercase, digits, underscore)",
    "输入名称或关键词检索技能": "Search skills by name or keyword",
    "输入关键词后按回车或点击搜索，例如 interface-design, pdf": "Type keywords and press Enter, e.g. interface-design, pdf",
    "输入 owner/repo、https://github.com/... 或本地目录路径": "Enter owner/repo, https://github.com/..., or local path",
    "例如 my-workflow-helper": "e.g. my-workflow-helper",
    "输入加密保护口令": "Enter encryption passphrase",
    "输入恢复口令": "Enter recovery passphrase",
    "暂无运行中的后台命令。": "No background jobs running.",
    "暂无待撤回的文件修改快照。": "No file edit snapshots yet.",
    "安全回收箱为空。": "Trash is empty.",
    "暂无工具调用记录。": "No tool calls recorded yet.",
    "暂无已连接网页会话。": "No connected web sessions yet.",
    // The six-step guide, its matching Studio controls and appearance popover.
    "主控台": "Console",
    "ChatGPT Dot Work 实战指南": "ChatGPT Dot Work Guide",
    "前四步完成单号接入。需要多个 ChatGPT 账号轮换时看第 5 步，第 6 步按需调整模型与插件。": "Complete single-account setup in the first four steps. See Step 5 for multi-account rotation, and Step 6 to adjust models and plugin options.",
    "打开接入向导": "Open Setup Wizard",
    "操作进度": "Progress",
    "生成提示词": "Build prompt",
    "生成部署提示词": "Build deploy prompt",
    "本地 Agent 配置": "Local Agent setup",
    "ChatGPT Work 授权": "Authorize in Work",
    "测试与首句验证": "Test & verify",
    "多号池（可选）": "Account pool (optional)",
    "模型与插件": "Models & plugin",
    "仅保存在本机": "Saved locally",
    "重置": "Reset",
    "第 1 步": "Step 1",
    "在接入向导生成 Agent 部署提示词": "Generate the Agent deployment prompt in the Setup Wizard",
    "打开主控台「接入向导」里的「懒人式 Agent 一键部署」步骤 1，按实际情况勾选并填写：": "Open “Setup Wizard” in the Console and fill in Step 1 of “One-Click Agent Deploy” based on your setup:",
    "VPS 与域名": "VPS and domain",
    "有云服务器（VPS）或自己的域名就勾选并填写；都没有也能用，会走内置 OpenSSH 网关（srv.us）或 Cloudflare Workers 网关。": "Check and fill in your VPS or domain if you have them. Neither is required—you can use the built-in OpenSSH gateway (srv.us) or Cloudflare Workers gateway.",
    "开发环境与浏览器": "Harness and browser",
    "开发环境选 Claude Code 或 Codex；Dot 自动化浏览器选内置浏览器（推荐）、Firefox、Chrome、Edge 或 Safari。": "Choose Claude Code or Codex as your harness, and the built-in browser (recommended), Firefox, Chrome, Edge, or Safari as the Dot automation browser.",
    "工作目录": "Workspace folder",
    "工作目录与认证": "Workspace and authentication",
    "选择或填写本机工作目录（只写入提示词，不会改变「开放工作目录」里的权限）。默认用 OAuth，需要专用密钥时勾选「使用专用密钥（PAT）」，密钥只填在服务端的 Secrets 里，不要发进聊天。": "Choose or enter your local workspace folder (written only to the prompt; it does not change permissions in “Allowed Workspaces”). OAuth is the default. If you select “Use a dedicated token (PAT)”, enter it only in server-side Secrets, never in chat.",
    "多号池选项（可选）": "Multi-account pool (optional)",
    "需要多个 ChatGPT 账号轮换时，勾选「启用多号池（多个 ChatGPT 账号轮换）」并填写账号数量（2–10），提示词会自动带上号池配置步骤。": "To rotate across multiple ChatGPT accounts, check “Enable multi-account pool” and set the account count (2–10). The prompt will include pool setup steps.",
    "点「生成 Agent 一键部署提示词」，核对内容后点「复制提示词」。": "Click “Generate Agent Deploy Prompt”, review the output, then click “Copy Prompt”.",
    "还没有可用的网关地址？": "No gateway URL yet?",
    "打开「连接与网关」": "Open Gateways",
    "，确认所选通道已就绪。MCP Server URL 是插件的连接地址，不要在浏览器地址栏打开。": " and make sure your channel is ready. The MCP Server URL is for the plugin, not your browser’s address bar.",
    "可用系统 OpenSSH 直连（srv.us），或使用已配置的 Cloudflare 网关（workers.dev）。直连使用本机 Ed25519 密钥和 SSHv2，加密算法可为 ChaCha20-Poly1305 或 AES-256-GCM。OAuth 授权使用 PKCE。": "Use system OpenSSH (srv.us) or a configured Cloudflare gateway (workers.dev). The direct channel uses a local Ed25519 key and SSHv2 with ChaCha20-Poly1305 or AES-256-GCM. OAuth uses PKCE.",
    "已生成并复制部署提示词": "I generated and copied the deploy prompt",
    "第 2 步": "Step 2",
    "交给本地 Agent 完成环境配置": "Hand the prompt to your local Agent",
    "把步骤 1 复制的提示词发给本地的 Claude Code 或 Codex。": "Send the prompt copied in Step 1 to your local Claude Code or Codex.",
    "Agent 会同步配套文件（dotctl.py、浏览器适配说明、工作守则、Mac / Windows 工具链桥接脚本），准备 Dot 专用的自动化浏览器窗口，部署传话子代理并核验网关。": "The Agent syncs bundled files (dotctl.py, browser adapter guide, guidelines, and Mac/Windows toolchain bridges), prepares the dedicated Dot automation browser window, deploys the relay subagent, and verifies the gateway.",
    "在 Agent 打开的「登录窗口」（不带调试端口）里登录 ChatGPT，并把你的 Dot 页面打开一次（新号先完成 Dot 起名引导）。这个窗口先别关，下一步要在里面授权插件。": "Sign in to ChatGPT in the “login window” the Agent opens (no debug port) and open your Dot page once (a new account first completes Dot’s naming step). Keep this window open: you will authorize the plugin in it next.",
    "等待 Agent 核验完成，复制它最后给出的一段「连接指令」。": "Wait for the Agent to finish verification, then copy the connection instructions it outputs at the end.",
    "本地 Agent 已完成配置并给出连接指令": "Local Agent finished setup and gave the connection instructions",
    "第 3 步": "Step 3",
    "在 ChatGPT Work 粘贴连接指令并授权插件": "Paste the connection instructions in ChatGPT Work and authorize",
    "还在这个登录窗口里，在 ChatGPT Work（Dot）新建对话，亲自粘贴 Agent 给出的连接指令，输入 @ 并从列表选中 Plugin Creator 再发送，创建仅自己可用的 DotWeb2PC 插件（名称不要改，多号池每个号都用同一个名字）。": "In the same login window, start a new chat in ChatGPT Work (Dot), paste the Agent’s connection instructions yourself, type @ and pick Plugin Creator from the list, then send to create a private DotWeb2PC plugin (keep the name; with an account pool, every account uses the same name).",
    "在授权页核对设备、域名和访问范围，确认无误后亲自授权并完成安装。": "Check the device, domain, and access scope on the consent screen, then authorize and finish installing the plugin yourself.",
    "为什么不能在自动化窗口里授权，也不能让 Agent 代发？": "Why not authorize in the automation window or let the Agent send it?",
    "自动化窗口带调试端口，Cloudflare 会一直验证，授权回调回不到 ChatGPT，插件不会真正连上；需要时先在号池点「关闭窗口」，再点「登录」重新打开登录窗口。": "The automation window has a debug port, so Cloudflare keeps challenging it and the authorization callback never reaches ChatGPT; the plugin is not really connected. If needed, click “Close Window” in the account pool, then “Login” to reopen the login window.",
    "用自动化写入的「@Plugin Creator」只是普通文字，不会弹出选择列表，Dot 会拒绝，所以这段指令必须由你自己发送。": "“@Plugin Creator” typed by automation is plain text: no picker appears and Dot refuses it, so you must send these instructions yourself.",
    "Business / Team 工作区只有所有者或管理员能创建自定义 MCP 插件。没有权限时到 Plugins → + → Add custom MCP server 手动添加：名称填 DotWeb2PC，填 MCP 地址，选 OAuth，再授权。": "In Business / Team workspaces, only the owner or an admin can create custom MCP plugins. Without that permission, add it under Plugins → + → Add custom MCP server: name it DotWeb2PC, enter the MCP URL, choose OAuth, then authorize.",
    "连接地址只供本人使用。不要分享配对码或密钥；如果误发，请在「鉴权与凭据」撤销相关授权并更换泄露的凭据。": "Keep your URL private. Never share pairing codes or tokens. If you shared one by mistake, revoke access under “Auth & Credentials” and replace the exposed credential.",
    "已安装并授权插件": "I installed and authorized the plugin",
    "第 4 步": "Step 4",
    "测试连接，再用首句唤醒验证": "Test the connection and verify with a first message",
    "回到": "Return to the ",
    "点「测试连接」，检查本机服务与网关。显示在线不代表插件已连通，还需要在新对话中发送首句：": " and select “Test Connection” to check the local service and gateway. Online status alone does not verify the plugin. Send this in a new chat:",
    "@DotWeb2PC 请调用 pc_get_status，确认电脑名称与已开放的工作目录。": "@DotWeb2PC Please call pc_get_status and confirm the computer name and accessible workspace folders.",
    "如果改过插件名或工具前缀，请用向导里的「复制首句唤醒词」。核对工具实际返回的设备和目录，两项都正确才算接通。": "If you changed the plugin name or tool prefix, use “Copy First Message” in the wizard. Check that the tool returns the correct device and folders.",
    "接通后关闭登录窗口，之后由 dotctl 以自动化模式重新打开它。": "Once connected, close the login window; dotctl then reopens it in automation mode.",
    "测试通过，但首句没有返回电脑状态？": "The test passed but the plugin did not return device status?",
    "确认当前工作区已安装插件并完成授权。刷新插件的工具列表，另开对话，输入 @ 选中实际安装的插件再试。": "Confirm you installed and authorized the plugin in this workspace. Refresh its tool list, start a new chat, type @ and select the installed plugin before retrying.",
    "连通后，可用": "Once connected, use",
    "再次查看配置说明。": "to see the setup instructions again.",
    "已核对设备和目录": "I verified the device and folders",
    "复制示例首句": "Copy sample message",
    "第 5 步": "Step 5",
    "多号池：多个 ChatGPT 账号轮换（可选）": "Multi-account pool: rotate ChatGPT accounts (optional)",
    "需要在某个账号用量到上限时自动换下一个号，可在主控台首页的「多号池」卡片配置。浏览器模式为每个槽位隔离本地 Profile（由浏览器自身保留会话与 Cookie，不保存明文密码；若导入外部 Profile 仍留于本地浏览器目录）；API 模式通过 crypto_box（有 cryptography 时用 AES-256-GCM，否则回退标准库 Encrypt-then-MAC）加密保存令牌与可选 Cookie，并保存非敏感槽位元数据（id、标签、房间/Dot ID、过期时间等），支持逐槽位删除。": "To automatically switch accounts when one hits its usage limit, configure the “Multi-Account Pool” card on the Console home page. Browser Mode isolates a local profile per slot (retaining browser session state/cookies, never plaintext passwords; imported external profiles stay under your local browser directory). API Mode encrypts tokens and optional cookies via crypto_box (AES-256-GCM when cryptography is installed, falling back to stdlib Encrypt-then-MAC) alongside non-secret slot metadata (id, label, room/dot IDs, expiry), and supports per-slot deletion.",
    "安装内置浏览器（推荐）": "Install built-in browser (recommended)",
    "在「多号池」卡片顶部点「安装内置浏览器」，Studio 会从 Mozilla 官方下载并校验安装独立的 Firefox ESR，不依赖本机浏览器，也不影响日常使用。安装完成后可随时点「检查更新」或「卸载」。": "Click “Install Built-in Browser” at the top of the “Multi-Account Pool” card. Studio downloads and verifies a standalone Firefox ESR from Mozilla—no local browser needed, and it will not affect daily browsing. Once installed, you can click “Check Updates” or “Uninstall” anytime.",
    "添加槽位与登录": "Add slots and sign in",
    "点「+ 添加账号」为每个号建一个槽位，默认选中「内置浏览器（推荐）」，也可在「本机浏览器」分组中改选 Firefox、Chrome、Edge 或 Safari。填写账号别名、调试端口、优先级（越小越先）和状态；每个槽位使用独立浏览器 Profile，登录互不影响。保存后点槽位的「登录」打开登录窗口（不带调试端口），在里面登录这个 ChatGPT 账号，并把这个号的 Dot 页面打开一次（新号先完成 Dot 起名引导）。运行中的窗口会在账号行显示「登录窗口已打开」或「运行中（自动化）」标记；自动化窗口只给 dotctl 用，不要在里面登录或授权。": "Click “+ Add Account” to create a slot for each account. “Built-in browser (recommended)” is selected by default; you can also pick Firefox, Chrome, Edge, or Safari under “Local browsers”. Fill in an alias, debug port, priority (lower runs first), and status. Each slot uses an isolated browser profile so logins do not interfere. After saving, click “Login” on the slot to open its login window (no debug port), sign in to that ChatGPT account, and open that account’s Dot page once (a new account first completes Dot’s naming step). Running windows show “Login window open” or “Running (automation)” on the account row; the automation window is only for dotctl—never sign in or authorize there.",
    "每个号都要单独授权": "Authorize each account separately",
    "每个新号都要单独接入一次：还在这个号的登录窗口里，亲自粘贴同一段连接指令并从 @ 列表选中 Plugin Creator 发送，创建这个号自己的插件并亲自授权；插件名在每个号上必须完全一致（默认 DotWeb2PC，dotctl 每条消息都用它），否则切号后 Dot 找不到插件。授权后让 Dot 调用 pc_get_status 确认，再关闭登录窗口：内置浏览器 / Firefox 槽位会自动记下这个号的「Dot 页面地址」，之后由 dotctl 以自动化模式打开它。只登录、不授权的号切过去后无法访问你的电脑。": "Every new account must be connected on its own: in that account’s login window, paste the same connection instructions yourself and pick Plugin Creator from the @ list to send them, creating and authorizing that account’s own plugin. The plugin name must be identical on every account (default DotWeb2PC, which dotctl uses in every message), or Dot cannot find the plugin after a switch. After authorizing, have Dot call pc_get_status to confirm, then close the login window: built-in browser / Firefox slots record that account’s “Dot Page URL” automatically, and dotctl then opens it in automation mode. An account that is only signed in without authorization cannot access your computer.",
    "自动切号与冷却": "Auto-switch and cooldown",
    "打开「自动切号」开关并设置「冷却」分钟数（默认 300）。dotctl 读到 Dot 回复里的用量上限提示时，会把当前号标为冷却并切到下一个可用号；也可手动点「设为当前」「标限切号」「恢复待命」。自动切号要求 dotctl 能访问本机 Studio（Agent 部署时会配置 DOTWEB2PC_STUDIO_URL）。": "Turn on “Auto-switch” and set the cooldown in minutes (default 300). When dotctl detects a usage-limit notice in Dot’s reply, it marks the current slot in cooldown and switches to the next ready account. You can also manually use “Set Active”, “Mark Limited”, or “Recover”. Auto-switch requires dotctl to reach local Studio (the Agent configures DOTWEB2PC_STUDIO_URL during setup).",
    "切号后继续任务": "Resume after switching",
    "切号后，未完成的那一轮用 dotctl retry 在新号上重发；任务上下文文档保存在本机，新号的 Dot 可以接着读取。": "After switching, resend the unfinished turn on the new account with dotctl retry. Task context files stay on your computer so Dot on the new account can pick up where it left off.",
    "在 macOS 上用 Safari 配置多号池（macOS 14+）": "Using Safari for the multi-account pool on macOS (macOS 14+)",
    "在 macOS 14（Sonoma）及以上，先在 Safari 里通过「描述文件」为每个账号建立独立描述文件。": "On macOS 14 (Sonoma) or later, create a separate Safari Profile for each account first.",
    "槽位浏览器选「Safari（描述文件隔离 · macOS 14+）」，填写「Safari 描述文件名称」和这个号的「Dot 页面地址」。": "Select “Safari (Profile isolation · macOS 14+)” as the slot browser, then fill in the “Safari Profile Name” and that account’s “Dot Page URL”.",
    "打开 Safari 设置 → 高级，勾选「显示网页开发者功能」，再在「开发」菜单勾选「允许来自 Apple 事件的 JavaScript」；首次运行时在系统弹窗里允许终端控制 Safari。Safari 的「登录」按钮不会自动开窗，而是显示操作步骤。": "Open Safari Settings → Advanced and enable “Show features for web developers”, then check “Allow JavaScript from Apple Events” under the Develop menu. Approve the macOS prompt allowing your terminal to control Safari on first run. For Safari slots, “Login” shows these steps instead of launching a window automatically.",
    "已了解或完成多号池配置": "I reviewed or finished the multi-account pool setup",
    "打开主控台多号池": "Open Account Pool in Console",
    "第 6 步": "Step 6",
    "调整开发环境、传话模型与优化插件": "Adjust your harness, relay model, and plugin options",
    "开发环境（Harness）": "Harness",
    "在「设置 → 模型与 Dot 插件」选择 Claude Code 或 Codex。主模型请在 Claude Code 的 /model 或 Codex 里自己切换，这里不再设置。": "Under Settings → Models & Dot Plugin, choose Claude Code or Codex. Switch the main model in Claude Code (/model) or Codex itself; it is no longer set here.",
    "Dot 传话模型": "Dot relay model",
    "可跟随主模型，也可单独选择并保存。按当前环境点推荐：Claude Code 用「Claude Opus 5.5 · Medium」，Codex 用「GPT 6.2 Sol · Medium」，再核对传话模型状态。": "Inherit the main model or choose and save a separate model. Apply the recommendation for your harness: “Claude Opus 5.5 · Medium” for Claude Code, “GPT 6.2 Sol · Medium” for Codex. Then check the relay status.",
    "共 7 项开关（Astra 工作守则、VPS 隧道隔离、Dot 用量归因、开发权限保持、浏览器自检、Mac 工具链桥接、Windows 工具链桥接），默认全部开启。两个工具链桥接适用于在 Linux 虚拟机里借用宿主 Mac 或 Windows 的工具链，真机使用保持开启也不影响。改完点「同步插件」将配套文件同步到本机。": "Includes 7 switches (Astra guidelines, VPS tunnel isolation, Dot usage attribution, keep development permissions, browser checks, Mac toolchain bridge, and Windows toolchain bridge), all enabled by default. The two toolchain bridges are for calling host Mac or Windows toolchains from a Linux VM; leaving them on has no effect on a physical machine. Click “Sync Plugin” to sync files locally.",
    "如何检查工作范围和撤回改动？": "How do I check access and undo changes?",
    "在主控台查看「开放工作目录」与「当前权限设置」。仅查阅时选只读。需要撤销时打开「实时动态与撤回」，先查看对比再恢复。": "Review your workspace folders and permissions in the console. For viewing only, choose read-only mode. To restore a file, first review the diff under Activity & Undo.",
    "修改快照：": "Snapshots:",
    "回收箱：": "Trash:",
    "已确认模型与插件设置": "I checked the model and plugin settings",
    "打开模型与 Dot 插件": "Open Models & Dot Plugin",
    "仅本页有效": "This page only",
    "已复制示例首句": "Sample message copied",
    "无法复制，请手动选择上方示例。": "Copy failed. Select the sample above and copy it manually.",
    "已重置教程进度": "Guide progress reset",
    "查看连接教程与排障指南": "Open the connection and troubleshooting guide",
    "打开 ChatGPT Work 三步接入向导": "Open the ChatGPT Work setup wizard",
    "连接 ChatGPT Work": "Connect ChatGPT Work",
    "收起向导": "Close Wizard",
    "可随时从主控台重新打开": "Reopen the wizard from the console at any time",
    "步骤 1": "Step 1",
    "步骤 2": "Step 2",
    "步骤 3": "Step 3",
    "生成专属提示词": "Build a custom prompt",
    "选填已有的资源。没有服务器或域名也可以使用当前网关。": "Select any resources you have. You can use your current gateway without a server or domain.",
    "我有云服务器（VPS）": "I have a VPS",
    "服务器 IP 或主机名": "Server IP or hostname",
    "我有自己的域名": "I have a domain",
    "域名": "Domain",
    "例如 mcp.example.com": "e.g. mcp.example.com",
    "选择文件夹或输入本机路径": "Choose a folder or enter a local path",
    "选择文件夹": "Choose Folder",
    "仅用于生成提示词，不会更改已开放的目录或权限。": "Only used in your prompt. This does not change access or permissions.",
    "使用专用密钥（PAT）": "Use a dedicated token (PAT)",
    "默认使用 OAuth。若使用 PAT，只在服务端的 Secrets 中填写密钥，不要发到聊天里。": "OAuth is the default. Enter a PAT only in server-side Secrets, never in chat.",
    "查看当前网关地址": "Show current gateway URL",
    "发给 ChatGPT Work 工作区": "Send to your ChatGPT Work workspace",
    "测试连接": "Test Connection",
    "授权完成后，检查通道和连接状态，再把首句唤醒词发给插件。": "After authorization, check the connection and send your first message to the plugin.",
    "复制首句唤醒词": "Copy First Message",
    "复制操作守则": "Copy Guidelines",
    "打开模型与 Dot 插件设置": "Open model and Dot plugin settings",
    "模型与 Dot 插件": "Models & Dot Plugin",
    "用量与 Token": "Usage & Tokens",
    "用量与 Token 统计": "Usage & Token Stats",
    "Dot 插件": "Dot Plugin",
    "待获取": "Pending",
    "主模型": "Main model",
    "传话模型": "Relay model",
    "思考强度": "Reasoning effort",
    "正在获取模型…": "Loading models…",
    "保存传话模型": "Save Relay Model",
    "跟随主模型": "Inherit main model",
    "Claude Opus 5.5 · 推荐": "Claude Opus 5.5 · Recommended",
    "应用推荐：Claude Opus 5.5 · Medium": "Apply: Claude Opus 5.5 · Medium",
    "推荐": "Recommended",
    "Dot Astra Agent 优化插件": "Dot Astra Agent Plugin",
    "插件默认开启。可分别调整 6 项内置优化，再同步到本机。": "Enabled by default. Adjust the six built-in options, then sync to your computer.",
    "同步插件": "Sync Plugin",
    "Astra 工作守则": "Astra guidelines",
    "VPS 隧道隔离": "VPS tunnel isolation",
    "Dot 用量归因": "Dot usage attribution",
    "开发权限保持": "Keep development permissions",
    "浏览器自检": "Browser checks",
    "Mac 工具链桥接": "Mac toolchain bridge",
    "外观": "Style",
    "明暗主题": "Theme",
    "深色工作台": "Dark",
    "浅色工作台": "Light",
    "外观风格包": "Styles",
    "4 套": "4 styles",
    "4 款可选": "4 icons",
    "切换外观风格、IP 图标包与转向姿态": "Choose style, icon and pose",
    "IP 图标包": "Icon sets",
    "IP 转向姿态": "Pose",
    "实时联动": "Live",
    "仅转向包生效": "Orbit only",
    "向右看终端": "Right",
    "正视用户": "Front",
    "向左回望": "Left",
    "专注执行": "Focus",
    "雾蓝玻璃": "Mist blue",
    "雾蓝与银灰玻璃，搭配海蓝色重点提示": "Mist and silver glass with ocean blue accents",
    "黑曜石翠绿": "Obsidian",
    "深邃暗曜基底配翡翠绿与电光青强调": "Obsidian with emerald and cyan accents",
    "清冽原生": "Frost",
    "通透磨砂浅灰配原生系统蓝与暖橙光标": "Frosted gray with blue and amber details",
    "极简石墨": "Graphite",
    "克制单色石墨层级配冷冽金属灰调": "Graphite and brushed metal grays",
    "星环小代理 · 3/4 转向": "Orbit · Turn",
    "等线星环 · V2 镂空": "Orbit · Outline",
    "网页折角 · 双层揭开": "Corner fold",
    "几何桥接 · 极简工具": "Minimal bridge",
    "切换至「星环小代理 · 3/4 转向」可调节 4 种视线姿态": "Switch to Orbit · Turn to use all four poses",
    "模型列表与 Claude Code 的": "The list mirrors Claude Code’s",
    "同步，包含已配置的第三方模型。": "and includes configured third-party models.",
    "打开": "Open",
    "仅复制只读地址": "Copy Read-Only URL Only",
    "清空": "Clear",
    "代码审查": "Code Review",
    "多机协同": "Multi-device",
    "后台任务": "Background Jobs",
    "看图核对": "Image Review",
    "办公文档": "Documents",
    "复制撤回指令": "Copy Undo Prompt",
    "工具刷新": "Refresh Tools",
    "文档保护": "Document Protection",
    "Python 环境": "Python Environment",
    "说明：": "Note:",
    "原因：": "Cause:",
    "解决：": "Fix:",
    "打开 Cloudflare 令牌页": "Open Cloudflare Tokens",
    "切换浅色与深色模式": "Toggle Light / Dark Mode",
    "快速接入与排障": "Quick Setup & Troubleshooting"
  };

  Object.assign(ZH_TO_EN, {
    // Merged origin/main showcase, ChatGPT plugins & PAT translations
    "复制地址并打开 ChatGPT 插件页": "Copy URL & Open ChatGPT Plugins",
    "复制给 ChatGPT 接入 / 排障": "Copy ChatGPT Connect / Debug Prompt",
    "仅复制地址": "Copy URL Only",
    "仅复制只读": "Copy Read-Only",
    "展开 Sites 环境变量 / CLI 专用密钥兜底 ▾": "Expand Sites Secrets / CLI Dedicated Token Fallback ▾",
    "注意：控制台复制出的连接地址与接入指令仅限填入本人登录的 AI 账号，请勿截图或粘贴发到群聊、公开帖子与 Issue。": "Security Note: Copied connection URLs and prompts are for your own signed-in AI account only. Never share them in group chats, public posts, or Issues.",
    "仅本机 127.0.0.1 可签发 · 随时一键断开": "Loopback 127.0.0.1 only · Revoke anytime",
    "仅只读（推荐 · 限 /mcp/readonly）": "Read-only (Recommended · /mcp/readonly)",
    "工作区读写（允许 /mcp）": "Workspace Read/Write (/mcp)",
    "有效期 7 天": "Valid for 7 days",
    "有效期 30 天": "Valid for 30 days",
    "有效期 90 天": "Valid for 90 days",
    "本机生成专用密钥": "Mint Dedicated Token Locally",
    "复制专用密钥": "Copy Dedicated Token",
    "关闭并擦除明文": "Close & Wipe Plaintext",
    "一句话实机效果 · 3 个零依赖 WebGL2 案例（看效果 & 一键复制提示词）": "One-Shot Live Demos · 3 Zero-Dependency WebGL2 Showcases (Copy Prompt)",
    "01 · 黑洞引力透镜仿真 (": "01 · Black Hole Gravitational Lensing (",
    "单文件原生 WebGL2 光线步进 · 三组电影机位与 4 项实时物理滑块 · 集显 60fps": "Single-file native WebGL2 raymarching · 3 cinematic cameras & 4 live physics sliders · 60fps on iGPU",
    "单文件 32 KB": "Single file 32 KB",
    "02 · 元素全息金属典藏卡 (": "02 · Holographic Metallic Element Cards (",
    "单文件 54 KB": "Single file 54 KB",
    "03 · 霓虹峡谷 3D 低空飞行 (": "03 · Neon Canyon 3D Low-Altitude Flight (",
    "5 文件本地工程 · 合成波线框峡谷 + Web Audio 实时合成音效 + 键鼠切换": "5-file local project · Synthwave wireframe canyon + Web Audio synth SFX + keyboard/mouse toggle",
    "5 文件工程": "5-file project",
    "复制提示词": "Copy Prompt",
    "全部 (9)": "All (9)",
    "3D 实机效果案例 (3)": "3D Live Showcases (3)",
    "4. 连上后可以试试看": "4. Try After Connecting",
    "第 4 步 · 连上后立刻体验": "Step 4 · Try Right Away",
    "连上电脑后，可以马上试试这些": "Connected? Try These Next",
    "更多体验案例 →": "More Examples →",
    "复制后，在对话框里输入 ": "Type ",
    " 选中你刚命名的连接器，再粘贴发送。": " to pick your connector in chat, then paste and send.",
    "3D 作品体验 (3)": "3D Demos (3)",
    "代码审查与后台运行": "Code Review & Background",
    "多电脑与备份": "Multi-PC & Backup",
    "黑洞引力透镜仿真": "Black Hole Lensing Simulation",
    "写一个纯离线 3D 黑洞网页，支持三组电影机位与物理滑块实时调节。": "Build an offline 3D black hole webpage with 3 cinematic cameras and live physics sliders.",
    "纯离线单文件生成带发光吸积盘的 3D 黑洞网页，支持三组电影机位与 4 项物理滑块。": "Single-file offline 3D black hole with glowing accretion disk, 3 cameras & 4 sliders.",
    "元素全息金属典藏卡": "Holographic Element Cards",
    "无外链生成 3 张带金属彩虹反光的 3D 元素卡，支持悬停倾角与翻转。": "Generate 3 metallic iridescent 3D element cards offline with spring tilt & flip.",
    "无外部图片生成 3 张带彩虹金属反光的 3D 元素卡，支持悬停倾角、180° 翻转与色温切换。": "Zero-image procedural 3D holographic cards with spring tilt, 180° flip & lighting modes.",
    "霓虹峡谷 3D 低空飞行": "Neon Canyon 3D Flight",
    "自动建 5 文件本地工程，生成带合成音效的 3D 飞行小游戏并本地运行。": "Create a 5-file local project for a 3D synthwave flight game with Web Audio SFX.",
    "自动新建 5 文件本地工程，写出带 Web Audio 实时合成音效的 3D 低空飞行小游戏。": "Auto-creates a 5-file offline 3D flight game with real-time Web Audio synth SFX.",
    "单文件 3D": "Single-file 3D",
    "全息 3D 卡": "3D Holo Cards",
    "查看全文": "View Full",
    "收起全文": "Hide Full",
    "查看提示词": "View Prompt",
    "收起提示词": "Hide Prompt",
    "跨目录并行代码审查": "Cross-Directory Code Review",
    "Word 保样式改稿 + Excel 填公式": "Word Styled Edit + Excel Formulas",
    "对照 PDF 需求直接看本地截图": "Inspect Local Screenshots vs PDF",
    "后台静默跑测试与打包": "Silent Background Test & Build",
    "多台电脑环境对比": "Multi-PC Environment Diff",
    "换机恢复后的状态核验": "Post-Migration Status Check",
    "第 1 类通道优选策略": "Card 1 Tunnel Strategy",
    "自动优选固定地址（受阻自动切换临时通道）": "Auto-prefer fixed srv.us (fallback to trycloudflare)",
    "锁定 srv.us 固定地址（不降级临时通道）": "Pin fixed srv.us URL (no temporary fallback)",
    "仅使用 trycloudflare 临时通道": "Use trycloudflare temporary tunnel only",
    "免令牌保存自定义域名": "Save Custom Domain (No Token)",
    "清空自定义域名": "Clear Custom Domain",
    "擦除本地 txt 明文口令文件": "Wipe Local Plaintext Password File",
    "已擦除本地 txt 明文口令": "Plaintext Password File Wiped",
    "已默认关闭（返回 404）": "Disabled by default (404)",
    "已开启（注意防外泄）": "Enabled (keep link private)",
    "开启后持有直通链接即可免 OAuth 确认调用工具（链接一旦外泄将带来免密控机风险）；建议保持默认关闭，统一走标准 OAuth 授权。": "Allows token-bearing /c/ URLs to bypass interactive OAuth consent (leaking the URL grants direct access). Keep disabled by default and use standard OAuth.",
    "版本检查与一键升级": "Update Check & One-Click Upgrade",
    "检查新版本与在线热升级": "Check for Updates & Hot Upgrade",
    "检查更新": "Check Updates",
    "一键升级": "Upgrade Now",
    "网页端免逐步弹窗兼容模式（默认开启）": "Web AI Seamless Mode (Default On)",
    "开启时支持网页端授权后顺畅连续读写与运行；关闭后切换为每次写文件或运行命令前请求逐步弹窗确认": "Allows continuous file edits and command runs after OAuth; turn off to prompt before every write/exec",
    "脱敏项目文本中的通用密钥字面量（如 sk-*）": "Redact Generic Secret Literals in Project Text (e.g. sk-*)",
    "默认关闭以保留项目源码与日志原文（本服务自身连接口令与隧道密钥始终脱敏）；开启后额外自动掩码通用 API 密钥格式": "Off by default to preserve raw source/log text (DotWeb2PC's own credentials stay redacted); turn on to mask generic API key patterns",
    "项目上下文与规范": "Project Context & Rules",
    "项目规范传递模式（AGENTS.md / AGENT.md / CLAUDE.md）": "Project Rules Mode (AGENTS.md / AGENT.md / CLAUDE.md)",
    "默认仅在首次触碰含规范文件的项目目录时单行轻量提醒路径，由 AI 按需主动读取；也可切换为首次访问直接自动附带规范全文，或在纯净盲测时完全关闭": "Defaults to a one-time lightweight path hint on first touch so AI reads rules on demand; switch to Auto-Attach Full Rules on first visit, or Off for clean blind evaluations",
    "轻量提醒，AI 主动读取（默认）": "Lightweight Hint, AI Reads On Demand (Default)",
    "首触自动附带全文": "Auto-Attach Full Rules on First Touch",
    "完全关闭（不注入也不提醒）": "Off (No Injection & No Hint)",
    "项目规范：轻量提醒（默认）": "Project Rules: Hint (Default)",
    "项目规范：自动附带全文": "Project Rules: Auto-Attach Full",
    "项目规范：已完全关闭": "Project Rules: Off",
    "前往「工具与扩展」管理项目规范模式": "Open Tools & Extensions to configure project rules mode",
    "项目规范模式已设为：轻量提醒，AI 主动读取（AGENTS.md / AGENT.md / CLAUDE.md）": "Project rules mode set to Lightweight Hint (AI reads AGENTS.md / AGENT.md / CLAUDE.md on demand)",
    "自动附带项目规范说明（AGENTS.md / AGENT.md / CLAUDE.md）": "Auto-Attach Project Rule Files (AGENTS.md / AGENT.md / CLAUDE.md)",
    "首次访问项目目录自动附带规范（同目录按序命中首个文件，子目录局部规范叠加，支持无状态 ctx_rev 跨窗口防漏）；跑纯净盲测时可关闭": "Attaches project rules on first directory access (first matched file per folder, stacking subdirectory rules, with stateless ctx_rev cross-window protection); turn off for clean blind evaluations",
    "自动注入项目目录规范文件（AGENTS.md / AGENT.md / CLAUDE.md）": "Auto-Inject Project Rule Files (AGENTS.md / AGENT.md / CLAUDE.md)",
    "默认开启，首次访问某项目目录时自动附带其规范文档（同一会话不重复注入）；需纯净无提示环境时可关闭": "On by default to attach project rule docs on first visit per window/session (deduplicated); turn off for a clean prompt-free environment",
    "项目规范：自动附带已开启": "Project Rules: Auto-Attach On",
    "项目规范：自动附带已关闭": "Project Rules: Auto-Attach Off",
    "前往「工具与扩展」管理项目规范自动附带": "Open Tools & Extensions to configure automatic project rule attachment",
    "收起目录树": "Hide Folder Tree",
    "在页内直接展开本机盘符与目录树，不弹系统窗口": "Browse local drives and folders inline without native OS popups",
    "或输入、粘贴文件夹路径，回车添加": "Or enter/paste a folder path and press Enter to add",
    "系统弹窗选目录": "System Folder Dialog",
    "备选：调用系统原生文件夹选择框": "Fallback: open native OS folder picker dialog",
    "重启后若上次为全盘开发（L4）自动回落工作区开发（L3）": "Reset Full-Disk Dev (L4) back to Workspace Dev (L3) on Reboot",
    "默认关闭以保留上次全盘开发档位；如需每次开机自动回落工作区开发（L3）可手动开启": "Off by default to keep Full-Disk Dev (L4) across reboots; turn on to auto-fallback to Workspace Dev (L3) on boot",
    "仅本次停止": "Stop Once Only",
    "停止并关闭开机自启": "Stop & Disable Autostart",
    "确认停止后台服务？可选择「仅本次停止」（保留原开机自启设置）或「停止并关闭开机自启」。": "Stop background service? Choose 'Stop Once Only' (keeps current autostart setting) or 'Stop & Disable Autostart'.",
    "已发出仅本次停止信号：在途任务与扩展包已清理（保留原开机自启设置）。": "Stop-once signal sent: active tasks and packs cleaned up (autostart setting preserved).",
    "已发出停止服务信号并关闭开机自启：在途任务已清理，下次开机不再自动拉起。": "Stop signal sent and autostart disabled: active tasks cleaned up; service will not launch on next boot.",
    "重启后全盘开发（L4）自动回落工作区开发（L3）已开启": "Auto-fallback from Full-Disk Dev (L4) to Workspace Dev (L3) on reboot enabled",
    "重启后全盘开发（L4）自动回落工作区开发（L3）已关闭": "Auto-fallback from Full-Disk Dev (L4) to Workspace Dev (L3) on reboot disabled",
    "请先添加一个子项目目录作为主读写目录，再将外层总目录设为只读参考目录。": "Please add a sub-project folder as the primary read-write folder before setting the outer folder as a read-only reference.",
    "项目目录规范文件自动注入已开启": "Auto-inject project rule files enabled (AGENTS.md / AGENT.md / CLAUDE.md)",
    "项目目录规范文件自动注入已开启（自动识别 AGENTS.md / AGENT.md / CLAUDE.md）": "Auto-inject project rule files enabled (AGENTS.md / AGENT.md / CLAUDE.md)",
    "项目目录规范文件自动注入已关闭（不自动附带 AGENTS.md / AGENT.md / CLAUDE.md）": "Auto-inject project rule files disabled (AGENTS.md / AGENT.md / CLAUDE.md will not be attached)",
    "只读模式自动开启": "Auto-enabled in Read-Only mode",
    "扫描本机其他工具全局技能库": "Scan Host Global Skill Libraries",
    "与「工具与扩展」页实时同步；开启后只读发现本机 .claude / .codex 等全局技能目录": "Synced with Tools & Extensions; discovers read-only host .claude / .codex skill directories",
    "粘贴一次令牌（部署后即刻清零销毁），3 秒自动部署免费专属网关（": "Paste a token once (wiped immediately after deploy) to deploy a free fixed gateway (",
    "，出站 443 WSS TLS + 256-bit 隧道密钥），关机重启网址不变。": ", outbound 443 WSS TLS + 256-bit tunnel secret) in 3s; URL persists across reboots.",
    "一键在自有服务器部署 24 小时常驻主站（Caddy TLS 1.3 自有终结 + 256-bit WSS / SSHv2），或接入已有 HTTPS 反代与隧道域名。": "Deploy a 24/7 VPS hub in one click (self-terminated Caddy TLS 1.3 + 256-bit WSS / SSHv2), or attach your own HTTPS proxy or tunnel domain.",
    "已勾选两项资源：下一步默认优先使用更省心的「Cloudflare 3 秒固定网关」（443 WSS TLS + 256-bit 隧道密钥 + API 令牌即刻销毁），也可一键切到自有服务器（Caddy TLS 1.3 自有终结）。": "Both checked: defaulting to Cloudflare 3s Fixed Gateway (443 WSS TLS + 256-bit tunnel secret + instant API token wipe), with a 1-click switch to your VPS (self-terminated Caddy TLS 1.3).",
    "已选 Cloudflare 账号：下一步将引导你 3 秒自动部署终身固定网址（*.workers.dev，443 WSS TLS + 256-bit 隧道密钥 + API 令牌即刻销毁）。": "Cloudflare selected: Step 2 deploys your permanent *.workers.dev gateway in 3s (443 WSS TLS + 256-bit tunnel secret + instant API token wipe).",
    "已选自有云服务器 / 域名：下一步将引导你一键部署 24h 主站（Caddy TLS 1.3 自有终结 + 256-bit WSS / SSHv2）或绑定自有 HTTPS 域名。": "VPS / Domain selected: Step 2 sets up your 24/7 VPS hub (self-terminated Caddy TLS 1.3 + 256-bit WSS / SSHv2) or custom HTTPS domain.",
    "Cloudflare 临时加密通道（trycloudflare 备用 · SHA-256 校验 cloudflared + 出站 443 TLS/HTTP2）": "Cloudflare Ephemeral Encrypted Tunnel (trycloudflare backup · SHA-256 verified cloudflared + outbound 443 TLS/HTTP2)",
    "Cloudflare 临时加密通道（trycloudflare 备用，重启换址）": "Cloudflare Ephemeral Encrypted Tunnel (trycloudflare backup, URL changes on restart)",
    "Cloudflare 临时加密通道（trycloudflare 备用）": "Cloudflare Ephemeral Encrypted Tunnel (trycloudflare backup)",
    "Cloudflare Named Tunnel 固定域名": "Cloudflare Named Tunnel Fixed Domain",
    "自有云服务器 24h 主站": "Self-Hosted 24/7 Cloud Server Hub",
    "自有云服务器 SSH 反向隧道": "Self-Hosted Cloud Server SSH Reverse Tunnel",
    "自有固定域名 HTTPS 反代": "Custom Fixed Domain HTTPS Reverse Proxy",
    "本机回环调试（未开公网通道）": "Local Loopback Debug (Public Gateway Off)",
    "采用本机持久 Ed25519 密钥认证（私钥留存本机）+ 系统自带 OpenSSH SSHv2 加密反向隧道（ChaCha20-Poly1305 / AES-256-GCM，出站 TCP 22，零额外二进制安装）+ 公网 HTTPS/TLS 传输（在 srv.us 边缘终结后经 SSHv2 隧道回源）+ 本地隔离垫片与 OAuth 2.1 PKCE（SHA-256）二次鉴权，恢复卡 PNG 采用 scrypt + AES-256-GCM 加密；国内家庭宽带通常可免代理直连。备用 *.trycloudflare.com 临时通道使用经 SHA-256 校验的官方 cloudflared 组件（未预装时首次从 GitHub Releases 或 COSMOS_CLOUDFLARED_MIRROR 自动下载）建立出站 443 TLS/HTTP2 加密隧道，公网 HTTPS/TLS 在 Cloudflare 边缘终结后经 TLS 隧道回源本机并阻断 /studio 管理面、执行本地 OAuth 2.1 PKCE（SHA-256）鉴权（重启会换网址，单连接无在线率保障）。": "Uses local persistent Ed25519 key auth (private key stays on this PC) + OS built-in OpenSSH SSHv2 encrypted reverse tunnel (ChaCha20-Poly1305 / AES-256-GCM over outbound TCP 22, zero extra binaries) + public HTTPS/TLS (terminated at srv.us edge and forwarded over SSHv2) + local ingress shim and OAuth 2.1 PKCE (SHA-256) verification, with scrypt + AES-256-GCM encrypted PNG recovery cards; works directly without a proxy on typical home broadband. The backup *.trycloudflare.com tunnel uses official SHA-256 verified cloudflared (auto-downloaded from GitHub Releases or COSMOS_CLOUDFLARED_MIRROR on first use) over an outbound 443 TLS/HTTP2 encrypted tunnel; public HTTPS/TLS terminates at Cloudflare edge, forwards over TLS to localhost, blocks /studio admin routes, and enforces local OAuth 2.1 PKCE (SHA-256) auth (URL changes on restart, single-stream with no uptime SLA).",
    "支持 Google 快捷登录，粘贴一次令牌 3 秒部署您本人 Cloudflare 账号下的专属网关（纯 Python 出站 443 WSS TLS 1.2/1.3 + 本机 256-bit 隧道密钥常量时间鉴权 + API 令牌部署后即刻全零销毁 + 本地 OAuth 2.1 PKCE），生成终身固定网址并支持 scrypt + AES-256-GCM 加密 PNG 恢复卡。": "Sign in with Google and paste a token once to deploy a dedicated gateway under your own Cloudflare account in 3s (pure Python outbound 443 WSS TLS 1.2/1.3 + local 256-bit tunnel secret with constant-time auth + instant zero-fill API token wipe + local OAuth 2.1 PKCE), with a permanent URL and scrypt + AES-256-GCM encrypted PNG recovery.",
    "加密方式与组件依赖：": "Encryption & component dependencies:",
    "纯 Python 标准库校验系统 CA 证书链建立出站 443 WSS（TLS 1.2/1.3 加密 WebSocket）多路复用长连接（零外部二进制依赖，免装 Node.js、wrangler 或 cloudflared）；本机以当前用户独占权限自动生成 256-bit 隧道密钥（workers_tunnel_secret），Worker 端 /_cosmos_tunnel 采用常量时间比对鉴权防伪造挂载；一次性最小权限 Cloudflare API 令牌在部署完成后立即全零覆写销毁（零明文落盘），支持导出 scrypt + AES-256-GCM 加密 PNG 恢复卡。公网 HTTPS/TLS 在您本人 Cloudflare 账号边缘（Worker + SQLite Hibernation Durable Object，白名单仅放行 OAuth 与 /mcp*）终结，回源后本机拦截 /studio 管理路径并执行 OAuth 2.1 + PKCE（SHA-256）及 RFC 8707 受众隔离（Workers Free 每日免费 100,000 次请求，超限返 1027，边缘默认反代读超时 125 秒）。": "Pure Python stdlib verifies the system CA chain to establish an outbound 443 WSS (TLS 1.2/1.3 encrypted WebSocket) multiplexed connection with zero external binaries (no Node.js, wrangler, or cloudflared); generates a user-only 256-bit workers_tunnel_secret verified in constant time at /_cosmos_tunnel; zero-fills and destroys the one-time Cloudflare API token immediately after deploy (zero plaintext on disk), and supports scrypt + AES-256-GCM encrypted PNG recovery cards. Public HTTPS/TLS terminates at your own Cloudflare account edge (Worker + SQLite Hibernation Durable Object allowlisting only OAuth and /mcp*), while localhost blocks /studio admin routes and enforces OAuth 2.1 + PKCE (SHA-256) and RFC 8707 audience isolation (Workers Free: 100,000 requests/day, error 1027 on quota, 125s edge read timeout).",
    "网络与代理依赖（国内必看）：": "Network & proxy requirements (Mainland China):",
    "默认 *.workers.dev 域名在中国大陆受全量 DNS 污染影响（裸连超时），未绑定自定义域名时本机使用期间需保持系统 HTTP/HTTPS 代理（如 Clash / Mihomo / v2rayN）常开且分流规则覆盖 *.workers.dev 以维持后台 443 WSS 隧道，且首次打开 /consent 授权页需浏览器代理覆盖 *.workers.dev（若配了 NO_PROXY 必须保留 127.0.0.1,localhost,::1）；若希望国内免代理直连，请在下方选填同账号下的 Cloudflare 自定义域名（Active Zone）。": "Default *.workers.dev domains face DNS poisoning in Mainland China (direct connections time out). Without a custom domain, keep your system HTTP/HTTPS proxy (e.g. Clash / Mihomo / v2rayN) active with rules covering *.workers.dev for the background 443 WSS tunnel and first-time /consent page (keep 127.0.0.1,localhost,::1 in NO_PROXY if set); for direct proxy-free access in Mainland China, enter an Active Zone custom domain under the same Cloudflare account below.",
    "一键在自有 Linux 云服务器部署 Caddy TLS 1.2/1.3 常驻 24h 主站（公网 TLS 在自有服务器终结、零第三方云平台解密，443 WSS + 256-bit 节点密钥或 OpenSSH SSHv2 隧道），或接入 Cloudflare Named Tunnel 及 Caddy / Nginx / FRP 自有 HTTPS 域名。": "Deploy a 24/7 Linux VPS hub with Caddy TLS 1.2/1.3 in one click (TLS terminates on your own server with zero third-party cloud decryption, over 443 WSS + 256-bit node secret or OpenSSH SSHv2), or attach a Cloudflare Named Tunnel or Caddy / Nginx / FRP HTTPS domain.",
    "子页签 A「自有服务器建 24h 主站」依赖开放 80/443 端口的 Linux 服务器与本机 ssh 客户端，无 Cloudflare 依赖、无单日配额与 125 秒超时限制，国内或近岸服务器可免代理直连；一键部署 Caddy v2.11+ 自动签发续期 TLS 1.2/1.3 ACME 证书（有域名签 Let's Encrypt 证书，无域名自动签公网 IP 短期证书与 sslip.io 备用证书），公网 TLS 完全在自有服务器终结、零第三方云平台过境解密，优先使用本机独立生成的 Ed25519 密钥（用户独占权限）且首次输入的 SSH 密码仅当次内存握手使用零落盘，通过出站 443 WSS（TLS 1.2/1.3）+ 256-bit 节点密钥常量时间双向鉴权（拦截外网 /studio 并剥离云端 local_api_token）或 OpenSSH SSHv2（ChaCha20-Poly1305 / AES-256-GCM）反向隧道回源，强制 OAuth 2.1 PKCE S256。": "Tab A (24/7 VPS Hub) requires a Linux server with ports 80/443 open and local ssh, with zero Cloudflare dependency, daily quota, or 125s timeout (direct proxy-free access on domestic/nearby servers); deploys Caddy v2.11+ with auto-renewed TLS 1.2/1.3 ACME certs (Let's Encrypt domain cert or short-lived public IP + sslip.io cert) so public TLS terminates solely on your own server with zero third-party cloud decryption, uses a dedicated local Ed25519 key (SSH password used in-memory once, never saved), and connects via outbound 443 WSS (TLS 1.2/1.3) + constant-time 256-bit node secret (blocking external /studio and stripping remote local_api_token) or OpenSSH SSHv2 (ChaCha20-Poly1305 / AES-256-GCM) reverse tunnel with OAuth 2.1 PKCE S256.",
    "子页签 B（自有固定域名 / 反代）：": "Tab B (Custom Domain / Reverse Proxy):",
    "填入 Cloudflare Named Tunnel 令牌时，经 SHA-256 校验的官方 cloudflared 建立出站 443 TLS/HTTP2 加密隧道（令牌按用户独占权限保存并在日志脱敏，TLS 在您自己的 Cloudflare Zero Trust 边缘终结，需后台指向 http://127.0.0.1:8096 转发并关闭 Bot Fight Mode）；使用自建 Caddy / Nginx / FRP 反代时，公网 HTTPS / TLS 1.2/1.3 在您自控网关终结（或经 FRP TLS SNI 透传），本机校验受信任 Host 白名单（未知域名返 421）、阻断 /studio 并执行 OAuth 2.1 PKCE S256 鉴权。": "With a Cloudflare Named Tunnel token, SHA-256 verified cloudflared establishes an outbound 443 TLS/HTTP2 encrypted tunnel (token saved with user-only permissions and redacted in logs; TLS terminates at your Cloudflare Zero Trust edge forwarding to http://127.0.0.1:8096 with Bot Fight Mode off). With a self-managed Caddy / Nginx / FRP reverse proxy, public HTTPS / TLS 1.2/1.3 terminates at your proxy (or passes through FRP TLS SNI), while localhost enforces the trusted Host allowlist (HTTP 421 on unknown hosts), blocks /studio, and requires OAuth 2.1 PKCE S256.",
    "用 Google 快捷登录贴一次令牌（部署后清零销毁），纯 Python 443 WSS TLS + 256-bit 隧道密钥，3 秒生成终身固定网址。": "Sign in with Google and paste a token once (wiped after deploy); pure Python 443 WSS TLS + 256-bit tunnel secret generates a permanent URL in 3s.",
    "一键部署 Caddy TLS 1.3 自有终结 24h 主站（443 WSS / SSHv2 加密），或接入 Named Tunnel / 自有反代域名。": "Deploy a 24/7 hub with self-terminated Caddy TLS 1.3 (443 WSS / SSHv2 encrypted) in one click, or attach a Named Tunnel or custom proxy domain.",
    "加密方式与组件依赖": "Encryption & Component Dependencies",
    "通道 1 首选：系统内置": "Channel 1 Primary: OS Built-in",
    "通道 1 备用：Cloudflare 临时加密通道": "Channel 1 Backup: Cloudflare Ephemeral Encrypted Tunnel",
    "通道 3A 主推：自有云服务器 24h 主站": "Channel 3A Primary: Self-Hosted 24/7 Cloud Server Hub",
    "通道 3B 子项：自有固定域名 /": "Channel 3B Option: Custom Fixed Domain /",
    "/ 通用反代": "/ Generic Reverse Proxy",
    "公网 TLS 完全在自有服务器终结、零第三方云平台解密": "public TLS terminates solely on your own server with zero third-party cloud decryption",
    "公网 TLS 完全在自有服务器终结": "public TLS terminates solely on your own server",
    "推荐方案 ①：系统内置 OpenSSH 免登录直连（经": "Option 1: OS Built-in OpenSSH Login-Free Direct (",
    "中继生成固定地址 ·": "relay fixed URL ·",
    "加密鉴权）与": "encrypted auth) &",
    "临时加密备用": "ephemeral encrypted backup",
    "推荐方案 ②：Cloudflare 专属固定网关（纯 Python 443 WSS TLS + 256-bit 隧道密钥 · 令牌即刻全零销毁）": "Option 2: Cloudflare Dedicated Fixed Gateway (Pure Python 443 WSS TLS + 256-bit Secret · Instant Token Wipe)",
    "推荐方案 ③：自有云服务器 24 小时常驻主站（Caddy TLS 自有终结）与 Named Tunnel / 自有反代": "Option 3: Self-Hosted 24/7 Cloud Server Hub (Self-Terminated Caddy TLS) & Named Tunnel / Custom Proxy",
    "自有服务器建 24h 主站（": "24/7 Cloud Server Hub (",
    "· 公网 TLS 自有终结 · 零第三方云解密）": "· self-terminated TLS · zero third-party cloud decryption)",
    "自有固定域名 / Named Tunnel / 通用 HTTPS 反代（": "Custom Fixed Domain / Named Tunnel / Generic HTTPS Reverse Proxy (",
    "部署完成后本机立即全零覆写销毁 API 令牌（": "API token is zero-filled and destroyed immediately after deploy (",
    "），磁盘零明文留存": "), leaving zero plaintext on disk",
    "恢复全部 16 项核心工具": "Restore All 16 Core Tools",
    "当前有部分核心工具被单独禁用。": "Some core tools are individually disabled.",
    "已单独禁用": "Individually Disabled",
    "随当前档位停用": "Disabled by Current Tier",
    "恢复启用": "Re-enable",
    "单独禁用": "Disable",
    "已恢复全部 16 项核心工具": "All 16 core tools restored",
    "已恢复全部 16 项核心工具。": "All 16 core tools restored.",
    "当前核心工具禁用列表已由启动环境变量锁定。": "Core tool disable list is locked by a startup environment variable.",
    "更新核心工具状态失败": "Failed to update core tool status",
    "恢复核心工具失败": "Failed to restore core tools",
    "思考工作台与跨会话协同": "Thinking Workbench & Multi-Session Collaboration",
    "思考模式与跨窗口协同预设": "Thinking & Collaboration Mode Preset",
    "关闭（纯净模式）": "Off (Clean Mode)",
    "单人慢思考（默认）": "Solo Deep Thinking (Default)",
    "多会话协同": "Multi-Session Collaboration",
    "隐藏思考与黑板工具及 session_id 参数，零额外上下文开销": "Hides think & blackboard tools and session_id parameters with zero extra context overhead",
    "开启 think 原地认知槽位，自动兜底会话 ID，按工作目录隔离，单人零打扰": "Enables in-place think slot with automatic session ID fallback and per-workspace isolation",
    "开启 think + blackboard 跨会话黑板与全工具顺路收信，支持多窗口协同与人工批注": "Enables think + blackboard cross-session board and all-tool message piggybacking with human annotations",
    "高级协同与 MCP 策略": "Advanced Collaboration & MCP Policy",
    "点击展开六维策略": "Click to configure policy",
    "会话 ID 注入策略": "Session ID Injection Policy",
    "自动兜底": "Auto Fallback",
    "自动兜底（默认）": "Auto Fallback (Default)",
    "软引导建议": "Nudge Explicit ID",
    "软引导建议 ID": "Nudge Explicit ID",
    "强制持久 ID · 首调直通": "Persistent ID · Zero-Wait",
    "强制持久 ID · 严格握手": "Persistent ID · Strict",
    "写操作强制要求显式 ID": "Require ID on Writes",
    "新领号会话默认只读（防换号越界写）": "New Sessions Default to Read-Only (Prevent ID-Swap Writes)",
    "开启后新签发的会话默认仅限只读浏览，需在下方会话雷达中手动放开或绑定目录后才可写入与运行": "Newly issued sessions start in read-only mode until unlocked or bound to a folder in the radar below",
    "仅允许预建令牌（拒铸临时新号）": "Preset Tokens Only (Refuse Auto-Minting)",
    "开启后未命中预锁令牌时直接报错引导回填指定 caller，不再签发临时 sid 会话": "Reject unregistered callers without minting temporary sid-* tokens and instruct the model to pass its pre-assigned caller token",
    "复制预锁会话词": "Copy Locked Session Prompt",
    "为当前工作目录预建锁定会话 ID 并复制首句唤醒词": "Mint a directory-locked session ID for this workspace and copy its wake prompt",
    "预建锁定会话失败": "Failed to mint locked session",
    "已预建锁定会话并复制唤醒词": "Minted locked session and copied wake prompt",
    "未锁定": "Unlocked",
    "写锁死": "Write Fence",
    "读写全锁": "Full Jail",
    "仅只读": "Read-Only",
    "人工预锁会话": "Preset Locked Session",
    "已领号会话": "Minted Session",
    "会话备注名": "Session label",
    "目录锁定模式": "Directory lock mode",
    "不限（跟随全局）": "Unrestricted (Follow Global)",
    "读放开·写锁死此目录": "Write Fence (Read Any, Write Here)",
    "读写全锁死此目录": "Full Jail (Read & Write Here Only)",
    "快捷选择工作目录": "Quick-pick workspace folder",
    "快捷选目录…": "Quick-pick folder…",
    "锁定或默认目录路径": "Locked or default folder path",
    "禁原生 Shell": "Disable Native Shell",
    "保存锁定": "Save Lock",
    "保存会话锁定设置失败": "Failed to save session lock policy",
    "已保存会话目录锁定设置": "Session directory lock policy saved",
    "启用目录锁定时请先选择或填写目标目录路径": "Please select or enter a target folder path when enabling directory lock",
    "已更新会话 ID 策略；若连接器已绑定，建议在 ChatGPT 连接器页点一次刷新/同步工具使必填参数立即生效": "Session ID policy updated; if your connector is already linked, click Refresh/Sync Tools in ChatGPT connectors so the required parameter takes effect immediately",
    "黑板隔离范围": "Blackboard Isolation Scope",
    "按工作目录隔离": "Per Workspace",
    "全机跨目录互通": "Global Across Workspaces",
    "慢思考引导强度": "Thinking Guidance Intensity",
    "不注入总提示词": "Off (No Prompt Injection)",
    "复杂跨模块按需触发": "On Demand for Complex Tasks",
    "动刀前先思考": "Proactive Before Edits",
    "顺路收信范围": "Piggyback Inbox Delivery",
    "调用任意工具顺路收信": "Piggyback on All Tools",
    "仅思考与黑板工具收信": "Mindboard Tools Only",
    "关闭自动捎带": "Off (Manual Poll Only)",
    "单次顺路收信字数上限": "Max Piggyback Characters",
    "范围 256–32000 字符，防止单次捎带消息过长挤占上下文": "Range 256–32000 chars to prevent oversized piggyback payloads",
    "保存上限": "Save Cap",
    "允许只读连接器（/mcp/readonly）使用思考与黑板留言": "Allow Read-Only Connector (/mcp/readonly) to Use Think & Blackboard",
    "开启后个人只读连接器也可记录思考轨迹与跨窗口留言（仍严禁修改工作区文件或执行命令）": "Allows read-only connectors to log thoughts and post blackboard notes without file/exec access",
    "锁定初始责任域（禁止子会话自行扩大范围）": "Lock Initial Responsibility Scope (Prevent Sub-Session Scope Creep)",
    "开启后锁死会话首次声明的责任域范围，确需跨界时由人工批注一键解锁": "Locks each session to its initial declared scope until unlocked via human annotation",
    "活跃会话雷达与人工批注": "Active Session Radar & Human Annotation",
    "点击展开雷达与批注": "Click to inspect & annotate",
    "按当前隔离策略展示近期思考会话与公开黑板动态": "Shows recent thinking sessions and public blackboard posts under current isolation scope",
    "刷新会话雷达": "Refresh Radar",
    "近期活跃会话": "Recent Active Sessions",
    "最近公开黑板消息": "Recent Public Blackboard Posts",
    "暂无活跃思考会话（智能体调用思考或黑板工具后将在此实时显示）": "No active thinking sessions yet (appears once agents invoke think or blackboard)",
    "暂无公开黑板消息": "No public blackboard posts yet",
    "目标会话 ID（如 c_ab12 或点选上方会话）": "Target session_id (e.g. c_ab12 or click a session above)",
    "输入人工批注（智能体下一步调用任意工具立即顺路收到）": "Enter human annotation (delivered on the agent's next tool call)",
    "可选：同时解锁责任域": "Also unlock scope",
    "发送批注": "Send Annotation",
    "点选批注": "Select",
    "进行中": "Active",
    "阻塞待决": "Blocked",
    "已完成": "Completed",
    "空闲": "Idle",
    "人工批注": "Human Note",
    "公开黑板": "Public Board",
    "未命名会话": "Untitled Session",
    "未声明范围": "Unscoped",
    "责任域已锁定": "Scope Locked",
    "责任域已解锁": "Scope Unlocked",
    "更新思考工作台策略失败": "Failed to update Mindboard policy",
    "思考工作台策略已生效": "Mindboard policy updated",
    "会话雷达已刷新": "Session radar refreshed",
    "读取会话雷达失败": "Failed to load session radar",
    "请先填写或点选目标会话 ID": "Please enter or select a target session_id",
    "请输入批注内容": "Please enter annotation content",
    "发送人工批注失败": "Failed to send human annotation",
    "人工批注已发送": "Human annotation sent",
    "字数上限需在 256 到 32000 之间": "Max characters must be between 256 and 32000",
    "思考工作台已切换为：关闭（纯净模式）": "Mindboard mode set to: Off (Clean Mode)",
    "思考工作台已切换为：单人慢思考（默认）": "Mindboard mode set to: Solo Deep Thinking (Default)",
    "思考工作台已切换为：多会话协同": "Mindboard mode set to: Multi-Session Collaboration",
    "思考工作台与跨会话协同策略已更新": "Mindboard collaboration policy updated",
    "快照记录 (<state_root>/history/20261126_config.py)": "Snapshot (<state_root>/history/20261126_config.py)",
    "二进制快照 (<state_root>/history/20261126_项目周报.docx · 保留原段落 <w:r> 字体样式)": "Binary snapshot (<state_root>/history/20261126_weekly_report.docx · preserves original <w:r> paragraph styling)",
    "鉴权与凭据": "Auth & Credentials",
    "当前通道": "Active Gateway",
    "连接通道": "Gateways",
    "待连": "Idle",
    "就绪": "Ready",
    "工作区": "Workspace",
    "全盘": "Full Disk",
    "仅改": "Edit Only",
    "只读": "Read-Only",
    "仅读取与搜索，禁止修改与执行": "Read & search only; no edits or command execution",
    "可改工作区文件，禁止运行命令": "Edit workspace files only; command execution disabled",
    "工作目录内读写代码与运行命令": "Read, write & run commands inside workspace",
    "不限目录读写与运行（高权限）": "Unrestricted disk read, write & command execution",
    "当前生效中": "Active",
    "展开列表 ▾": "Expand ▾",
    "收起列表 ▴": "Collapse ▴",
    "当前没有正在运行或历史记录中的后台任务。": "No active or recent background jobs.",
    "暂未识别到其他常用代码目录。": "No additional common code folders detected.",
    "当前有部分核心工具被单独禁用。": "Some core tools are individually disabled.",
    "正在检查…": "Checking…",
    "正在升级…": "Upgrading…",
    "检查更新失败，请稍后重试。": "Update check failed. Please try again later.",
    "在线升级失败": "Online upgrade failed",
    "安全回收箱": "Trash",
    "安全回收箱当前为空。": "Trash is empty.",
    "扫描本机其他工具全局技能库": "Scan Global Host Skill Directories",
    "与「工具与扩展」页实时同步；开启后只读发现本机 .claude / .codex 等全局技能目录": "Synced with Tools & Extensions; discovers local .claude / .codex global skill folders in read-only mode",
    "当前本机检测到 0 项技能，可通过「在线市场与体检安装」或「新建技能」添加。": "0 local skills detected. Add skills via 'Marketplace & Audit' or 'New Skill'.",
    "未检索到匹配的本地技能。": "No matching local skills found.",
    "未搜索到匹配的公开技能。": "No matching public skills found.",
    "点击左侧任意技能查看详情与 AST 体检结果": "Select any skill on the left to inspect details and AST audit results",
    "项目工作区 (.agents/skills)": "Workspace (.agents/skills)",
    "项目工作区 (.claude/skills)": "Workspace (.claude/skills)",
    "项目工作区": "Workspace",
    "历史技能库 (只读)": "Legacy Store (Read-Only)",
    "通用 Agents 目录": "Global Agents Dir",
    "CC-Switch 技能库 (只读)": "CC-Switch Store (Read-Only)",
    "Antigravity 全局": "Antigravity Global",
    "内置技能 (只读)": "Built-in (Read-Only)",
    "本地目录": "Local Folder",
    "本地技能": "Local Skill",
    "已禁用": "Disabled",
    "无简要说明": "No description",
    "启用或禁用此技能": "Enable or disable this skill",
    "启用": "Enabled",
    "禁用": "Disabled",
    "详情": "Details",
    "移入安全回收箱": "Move to Trash",
    "强制移入安全回收箱": "Force Move to Trash",
    "启用此技能": "Enable Skill",
    "禁用此技能": "Disable Skill",
    "重新安全体检": "Re-run AST Audit",
    "一键原位恢复": "Restore",
    "(空文件)": "(Empty file)",
    "(无可预览文本)": "(No previewable text)",
    "正在检索…": "Searching…",
    "AST 体检并预览": "AST Audit & Preview",
    "MCP 服务参考": "MCP Server Ref",
    "查看配置": "View Config",
    "收起配置": "Hide Config",
    "复制连接信息": "Copy Config",
    "项目主页": "Repository",
    "已复制 MCP 服务连接信息": "Copied MCP server connection info",
    "已复制 ✓": "Copied ✓",
    "一键卸载本机服务": "One-Click Local Uninstall",
    "清理后台守护进程、开机自启、桌面快捷方式与本地凭据": "Clean up background daemon, login autostart, shortcuts, and local credentials",
    "不会触碰或删除您自己工作目录里的任何项目代码文件。也可随时双击解压文件夹内的": "Never touches or deletes any project files inside your workspace folders. You can also run",
    "（macOS/Linux 运行": " (or on macOS/Linux run",
    "）或在 Windows「设置 -> 已安装的应用」中卸载。": ") or uninstall from Windows 'Settings -> Installed apps'.",
    "同时以 0x00 字节覆写粉碎全部口令/密钥/授权令牌并清空状态目录（推荐）": "Shred all passcodes, keys, and OAuth tokens with 0x00 bytes and clear state directory (recommended)",
    "一键卸载…": "Uninstall…",
    "可选：若曾部署 Cloudflare Worker，填入一次 API 令牌可顺带删除云端脚本": "Optional: enter Cloudflare API token once to also delete deployed Worker script",
    "已连会话": "Connected",
    "暂无已连接网页端会话。": "No connected web sessions yet.",
    "异地 / 手机手动配对码（同机一键授权无需使用）": "Remote / Mobile Manual Pairing Code (not needed on this PC)",
    "重置口令": "Rotate Passcode",
    "擦除磁盘明文口令": "Wipe Plaintext Passcode",
    "高级：本地 CLI 专用密钥": "Advanced: Local CLI Access Tokens",
    "备注名称（选填，如 私有 Sites 助手 / 本地 CLI）": "Optional label (e.g. Private Sites Helper / Local CLI)",
    "热门搜索推荐：": "Popular searches:",
    "点选上方推荐词或输入关键词，一键检索 skills.sh、ClawHub、GitHub 与 MCP Registry。": "Click a recommended topic above or enter keywords to search skills.sh, ClawHub, GitHub, and MCP Registry.",
    "MCP 服务条目属于外部连接器配置参考，不支持作为 SKILL.md 技能包安装；请在上方条目点击「查看配置」复制连接参数。": "MCP Registry entries are external server references rather than SKILL.md packages. Click 'View Config' on the item above to copy its connection config.",
    "请输入要搜索的在线技能关键词": "Please enter keywords to search the marketplace",
    "请输入要体检的技能仓库地址或本地路径": "Please enter a skill repository URL/slug or local folder path",
    "在线市场搜索失败": "Marketplace search failed",
    "安全体检失败": "Security audit failed",
    "读取本地技能失败": "Failed to load local skills",
    "切换技能状态失败": "Failed to toggle skill state",
    "读取技能详情失败": "Failed to load skill details",
    "移入安全回收箱失败": "Failed to move skill to Trash",
    "恢复技能失败": "Failed to restore skill",
    "该技能存在本地修改，请点击详情栏「强制移入安全回收箱」确认移出。": "This skill has local modifications. Click 'Force Move to Trash' in the detail pane to confirm.",
    "安装未完成（请核对风险确认项或同名冲突）": "Installation incomplete (check WARN confirmation or existing skill conflict)",
    "请填写技能名称与 SKILL.md 内容。": "Please enter a skill name and SKILL.md content.",
    "创建技能未通过安全校验": "Skill creation did not pass security validation",
    "---\nname: my-workflow-helper\ndescription: 简要说明适用场景与规则\n---\n\n# 执行步骤\n1. ...": "---\nname: my-workflow-helper\ndescription: Briefly describe when to trigger and key rules\n---\n\n# Steps\n1. ...",
  });

  var PATTERNS = [
    [/^已启用 (\d+\/\d+)(.*)$/, "Enabled $1$2"],
    [/^跟随主模型 (.+)$/, "Inherit main model $1"],
    [/^待保存：(.+)$/, "Unsaved: $1"],
    [/^默认\s*(\d+)\s*项核心工具说明（已启用\s*(\d+)\s*\/\s*(\d+)\s*项）$/, "Default $1 Core Tools ($2 / $3 active)"],
    [/^默认\s*(\d+)\s*项核心工具说明$/, "Default $1 Core Tools Reference"],
    [/^当前已单独禁用\s*(\d+)\s*项核心工具：(.+)$/, "$1 core tool(s) individually disabled: $2"],
    [/^核心工具「(.+?)」已重新启用。?$/, "Core tool \"$1\" re-enabled."],
    [/^核心工具「(.+?)」已禁用。?$/, "Core tool \"$1\" disabled."],
    [/^已更新禁用核心工具（(.+?)）。?$/, "Updated disabled core tools ($1)."],
    [/^当前版本\s*v(.+?)\s*·\s*支持保留公网隧道平滑升级$/, "Current v$1 · Supports hot upgrade without dropping active tunnels"],
    [/^本机设备：(.+?)\s*·\s*版本\s*v(.+)$/, "Device: $1 · v$2"],
    [/^本机设备：(.+)$/, "Device: $1"],
    [/^已就绪\s*·\s*(.+)$/, "Ready · $1"],
    [/^已自动填入本机连接地址（已连\s*(\d+)\s*个会话）。$/, "Live MCP URLs loaded ($1 active session(s))."],
    [/^(\d+)\s*\/\s*(\d+)\s*步$/, "$1 / $2 steps"],
    [/^已连\s*(\d+)$/, "$1 connected"],
    [/^已结束（退出码\s*(-?\d+)）$/, "Finished (exit $1)"],
    [/^运行中（PID\s*(\d+)）$/, "Running (PID $1)"],
    [/^耗时\s*([\d.]+)\s*秒\s*·\s*目录：/, "Duration $1s · Dir: "],
    [/^安全回收箱\s*\((\d+)\)$/, "Trash ($1)"],
    [/(?:OpenSSH 免登录直连|免登录直连)\s*·\s*已连通$/, "OpenSSH Direct · Connected"],
    [/(?:OpenSSH 免登录直连|免登录直连)\s*·\s*连接中$/, "OpenSSH Direct · Connecting"],
    [/(?:OpenSSH 免登录直连|免登录直连)\s*·\s*异常$/, "OpenSSH Direct · Error"],
    [/(?:OpenSSH 免登录直连|免登录直连)\s*·\s*未开启$/, "OpenSSH Direct · Off"],
    [/^Cloudflare\s*固定网关\s*·\s*已连通$/, "Cloudflare Gateway · Connected"],
    [/^Cloudflare\s*网关\s*·\s*已连通$/, "Cloudflare Gateway · Connected"],
    [/^自有主站\s*·\s*已连通$/, "Custom Server · Connected"],
    [/^已连接\s*(\d+)\s*个会话$/, "$1 session(s) connected"],
    [/^已检测到网页端授权成功（已连\s*(\d+)\s*个会话）！请继续第\s*3\s*步发送首句测试词。$/, "Web host authorized ($1 session(s) connected)! Continue to Step 3 to send your first test prompt."],
    [/^已连\s*(\d+)\s*个会话$/, "$1 session(s) connected"],
    [/^共\s*(\d+)\s*条记录$/, "$1 entries"],
    [/^共\s*(\d+)\s*项$/, "$1 items"],
    [/^(\d+)\s*个活跃会话$/, "$1 active session(s)"],
    [/^待解问题\s*(\d+)$/, "Open Qs: $1"],
    [/^已向会话「(.+?)」发送人工批注（同时解锁责任域）。?$/, "Sent human annotation to session \"$1\" (scope unlocked)."],
    [/^已向会话「(.+?)」发送人工批注。?$/, "Sent human annotation to session \"$1\"."],
    [/^已选择目标会话：(.+)$/, "Selected target session: $1"],
    [/^最近调用：(.+)$/, "Last tool: $1"],
    [/^已为「(.+?)」预建锁定会话\s+(\S+)，唤醒提示词已复制（已同步开启快速强制领号以防未带号调用绕过目录锁）。?$/, "Minted locked session $2 for \"$1\", copied wake prompt, and auto-enabled fast required session IDs to prevent lock bypass."],
    [/^已为「(.+?)」预建锁定会话\s+(\S+)，唤醒提示词已复制。?$/, "Minted locked session $2 for \"$1\" and copied wake prompt."],
    [/^已保存会话「(.+?)」的目录锁定与权限设置（已同步开启快速强制领号以防未带号调用绕过目录锁）。?$/, "Saved directory lock & permission policy for session \"$1\" (auto-enabled fast required session IDs to prevent lock bypass)."],
    [/^已保存会话「(.+?)」的目录锁定与权限设置。?$/, "Saved directory lock & permission policy for session \"$1\"."],
    [/^(\d+)\s*项$/, "$1 items"],
    [/^(\d+)\s*运行$/, "$1 active"],
    [/^已结束\s*\(退出码\s*(-?\d+)\)$/, "Finished (exit $1)"],
    [/^开箱内置覆盖代码阅读、精准编辑、无窗口命令执行、公开资料检索与技能管理的\s*(\d+)\s*项核心工具。?$/, "$1 built-in core tools covering code reading, surgical editing, windowless shell execution, web research, and skills."],
    [/^发现新版本\s*v(.+?)（当前\s*v(.+?)），点击右侧「一键升级」即可自动校验并平滑更新。?$/, "New version v$1 available (current v$2). Click 'Upgrade Now' to verify and hot-upgrade."],
    [/^当前已是最新版本（v(.+?)）。?$/, "You are on the latest version (v$1)."],
    [/^升级包已就绪（目标版本\s*v(.+?)），后台工作进程正在平滑热重载…$/, "Update package ready (target v$1); hot-reloading worker…"],
    [/^检查更新失败：(.+)$/, "Update check failed: $1"],
    [/^安全体检请求异常：(.+)$/, "Security audit request error: $1"],
    [/^共\s*(\d+)\s*项技能（已启用\s*(\d+)\s*项，已禁用\s*(\d+)\s*项\s*·\s*受管技能库：(.+)）$/, "$1 skills ($2 enabled, $3 disabled · Managed store: $4)"],
    [/^共\s*(\d+)\s*项技能（当前匹配\s*(\d+)\s*项\s*·\s*已启用\s*(\d+)\s*项，已禁用\s*(\d+)\s*项）$/, "$1 skills ($2 matched · $3 enabled, $4 disabled)"],
    [/^含脚本\((\d+)\)$/, "Scripts ($1)"],
    [/^插件技能\s*\((.+)\)$/, "Plugin ($1)"],
    [/^(.+?)\s*（当前已禁用）$/, "$1 (Disabled)"],
    [/^来源：(.+?)\s*·\s*当前文件：(.+?)\s*·\s*目录：(.+)$/, function (_, sc, fl, dr) { return "Source: " + translateText(sc) + " · File: " + fl + " · Dir: " + dr; }],
    [/^来源：(.+?)\s*·\s*当前文件：(.+)$/, function (_, sc, fl) { return "Source: " + translateText(sc) + " · File: " + fl; }],
    [/^体检结论：(\S+)\s*·\s*检测脚本数：(\d+)\s*·\s*风险条目数：(\d+)$/, "Audit Verdict: $1 · Scripts: $2 · Findings: $3"],
    [/^([\s\S]+?)\s*（建议：([\s\S]+?)）$/, "$1 (Remediation: $2)"],
    [/^三级 AST 安全体检结论：(\S+)\s*·\s*技能名称：(\S+)\s*·\s*文件数：(\d+)\s*（命中高危供应链阻断规则，已禁止落盘安装）$/, "3-Tier AST Verdict: $1 · Skill: $2 · Files: $3 (Blocked by high-risk supply-chain rule; installation disabled)"],
    [/^三级 AST 安全体检结论：(\S+)\s*·\s*技能名称：(\S+)\s*·\s*文件数：(\d+)\s*（检测到需人工确认的脚本或网络行为，请核对下方文件后打开确认开关）$/, "3-Tier AST Verdict: $1 · Skill: $2 · Files: $3 (Scripts or network calls require review; inspect files below and toggle confirmation)"],
    [/^三级 AST 安全体检结论：(\S+)\s*·\s*技能名称：(\S+)\s*·\s*文件数：(\d+)\s*（未发现高危特征，可直接安装）$/, "3-Tier AST Verdict: $1 · Skill: $2 · Files: $3 (No high-risk patterns found; ready to install)"],
    [/^原位置：(.+?)\s*·\s*移入时间：(.+)$/, "Original path: $1 · Trashed at: $2"],
    [/^引用：(.+)$/, "Ref: $1"],
    [/^([\s\S]+?)\s*·\s*引用：(.+)$/, "$1 · Ref: $2"],
    [/^技能\s+(\S+)\s+已启用$/, "Skill $1 enabled"],
    [/^技能\s+(\S+)\s+已禁用$/, "Skill $1 disabled"],
    [/^技能\s+(\S+)\s+已安全移入安全回收箱$/, "Skill $1 moved to Trash"],
    [/^已原位恢复技能：(.+)$/, "Restored skill: $1"],
    [/^已通过安全门禁并成功安装技能：(.+)$/, "Passed security audit and installed skill: $1"],
    [/^已新建并校验保存技能：(.+)$/, "Validated and created skill: $1"],
    [/^检查提示词后，粘贴到自己的 ChatGPT Work 工作区并发送。Work 会自动创建 DotWeb2PC 插件。.*$/, "Check the prompt and send it in your own ChatGPT Work workspace. Work will create the DotWeb2PC plugin. Confirm authorization yourself and verify the name of any existing plugin."]
  ];

  var origText = new WeakMap();
  var origAttr = new WeakMap();
  var currentLang = "zh";
  var observer = null;
  var isApplying = false;
  var rafId = 0;

  function translateText(raw) {
    if (!raw || !/[\u4e00-\u9fff]/.test(raw)) return raw;
    var lead = raw.match(/^\s*/)[0];
    var trail = raw.match(/\s*$/)[0];
    var core = raw.trim();
    if (!core) return raw;
    if (Object.prototype.hasOwnProperty.call(ZH_TO_EN, core)) {
      return lead + ZH_TO_EN[core] + trail;
    }
    if (core.endsWith("。")) {
      var stem = core.slice(0, -1);
      if (Object.prototype.hasOwnProperty.call(ZH_TO_EN, stem)) {
        var mapped = ZH_TO_EN[stem];
        return lead + (mapped.endsWith(".") ? mapped : mapped + ".") + trail;
      }
    }
    for (var i = 0; i < PATTERNS.length; i++) {
      if (PATTERNS[i][0].test(core)) {
        return lead + core.replace(PATTERNS[i][0], PATTERNS[i][1]) + trail;
      }
    }
    return raw;
  }

  function shouldSkipElement(el) {
    if (!el || el.nodeType !== 1) return false;
    var tag = el.tagName;
    if (tag === "SCRIPT" || tag === "STYLE" || tag === "SVG" || tag === "CODE" || tag === "PRE") return true;
    if (el.id === "lang-toggle-btn" || el.id === "service-status-text") return true;
    if (el.classList && (el.classList.contains("mono-value") || el.classList.contains("lang-toggle-btn"))) return true;
    return false;
  }

  function applyToNode(root, lang) {
    if (!root) return;
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
    var node;
    while ((node = walker.nextNode())) {
      var parent = node.parentElement;
      if (!parent || shouldSkipElement(parent)) continue;
      if (parent.closest && parent.closest("script,style,svg,pre,.lang-toggle-btn,#service-status-text")) continue;
      if (lang === "en") {
        var cur = node.nodeValue;
        if (!origText.has(node)) {
          if (/[\u4e00-\u9fff]/.test(cur)) origText.set(node, cur);
        } else if (/[\u4e00-\u9fff]/.test(cur) && cur !== origText.get(node)) {
          origText.set(node, cur);
        }
        var src = origText.get(node) || cur;
        var next = translateText(src);
        if (next !== cur) node.nodeValue = next;
      } else {
        if (origText.has(node)) {
          var zh = origText.get(node);
          if (node.nodeValue !== zh) node.nodeValue = zh;
        }
      }
    }
    var els = root.querySelectorAll ? root.querySelectorAll("[placeholder],[title],optgroup[label]") : [];
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (shouldSkipElement(el)) continue;
      var saved = origAttr.get(el);
      if (!saved) {
        saved = {};
        origAttr.set(el, saved);
      }
      var attrs = el.tagName === "OPTGROUP" ? ["placeholder", "title", "label"] : ["placeholder", "title"];
      attrs.forEach(function (attr) {
        var val = el.getAttribute(attr);
        if (!val) return;
        if (lang === "en") {
          if (!saved[attr] && /[\u4e00-\u9fff]/.test(val)) saved[attr] = val;
          var tr = translateText(saved[attr] || val);
          if (tr !== val) el.setAttribute(attr, tr);
        } else if (saved[attr] && val !== saved[attr]) {
          el.setAttribute(attr, saved[attr]);
        }
      });
    }
  }

  function updateToggleButtons(lang) {
    var btns = document.querySelectorAll("#lang-toggle-btn, .lang-toggle-btn");
    var wantPressed = lang === "en" ? "true" : "false";
    for (var i = 0; i < btns.length; i++) {
      var opts = btns[i].querySelectorAll("[data-lang-opt]");
      for (var j = 0; j < opts.length; j++) {
        var wantActive = opts[j].getAttribute("data-lang-opt") === lang;
        if (opts[j].classList.contains("active") !== wantActive) {
          opts[j].classList.toggle("active", wantActive);
        }
      }
      if (btns[i].getAttribute("aria-pressed") !== wantPressed) {
        btns[i].setAttribute("aria-pressed", wantPressed);
      }
    }
  }

  function ensureObserver() {
    if (observer || typeof MutationObserver === "undefined") return;
    observer = new MutationObserver(function () {
      if (isApplying || currentLang !== "en") return;
      if (rafId) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(function () {
        rafId = 0;
        if (currentLang === "en") apply("en");
      });
    });
    if (document.body) {
      observer.observe(document.body, { childList: true, subtree: true, characterData: true });
    }
  }

  function apply(lang) {
    isApplying = true;
    try {
      currentLang = lang === "en" ? "en" : "zh";
      var nextHtmlLang = currentLang === "en" ? "en" : "zh-CN";
      if (document.documentElement.lang !== nextHtmlLang) {
        document.documentElement.lang = nextHtmlLang;
      }
      if (document.documentElement.getAttribute("data-lang") !== currentLang) {
        document.documentElement.setAttribute("data-lang", currentLang);
      }
      if (!origText.has(document)) origText.set(document, document.title);
      var nextTitle = currentLang === "en" ? translateText(origText.get(document)) : origText.get(document);
      if (document.title !== nextTitle) {
        document.title = nextTitle;
      }
      if (document.body) applyToNode(document.body, currentLang);
      updateToggleButtons(currentLang);
      if (currentLang === "en") ensureObserver();
    } finally {
      isApplying = false;
    }
  }

  function setLang(lang) {
    var next = lang === "en" ? "en" : "zh";
    try { localStorage.setItem(STORAGE_KEY, next); } catch (_) {}
    apply(next);
    return next;
  }

  function toggleLang() {
    return setLang(currentLang === "en" ? "zh" : "en");
  }

  function getLang() {
    try {
      var saved = localStorage.getItem(STORAGE_KEY);
      if (saved === "en" || saved === "zh") return saved;
    } catch (_) {}
    return "zh";
  }

  function boot() {
    var btns = document.querySelectorAll("#lang-toggle-btn, .lang-toggle-btn");
    for (var i = 0; i < btns.length; i++) {
      if (btns[i].dataset.i18nBound) continue;
      btns[i].dataset.i18nBound = "1";
      btns[i].addEventListener("click", function () { toggleLang(); });
    }
    var initial = getLang();
    updateToggleButtons(initial);
    if (initial === "en") apply("en");
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }

  global.DotWeb2PCI18n = global.WebAI2PCI18n = {
    getLang: getLang,
    setLang: setLang,
    toggleLang: toggleLang,
    apply: apply,
    ZH_TO_EN: ZH_TO_EN
  };
})(typeof window !== "undefined" ? window : globalThis);
