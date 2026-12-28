// ChatGPT Dot controls are independent of the Studio poll/render cycle.
(function () {
  "use strict";

  const containsSecret = text => /\b(?:cmcp_[\w-]{10,}|sk-[\w-]{16,}|Bearer\s+[A-Za-z0-9_.~-]{16,})/i.test(text);

  const SOURCE_LABELS = {
    domain: { zh: "目标地址来源：自有域名", en: "Endpoint source: your domain" },
    vps_host: { zh: "目标地址来源：VPS 主机", en: "Endpoint source: your VPS" },
    vps_sslip: { zh: "目标地址来源：VPS 自动域名 (sslip.io)", en: "Endpoint source: VPS auto-domain (sslip.io)" },
    mcp_url: { zh: "目标地址来源：当前活动网关", en: "Endpoint source: active gateway" },
    none: { zh: "目标地址来源：由本地 Agent 自动配置网关", en: "Endpoint source: local Agent will auto-configure the gateway" },
    private_entry: {
      zh: "目标地址来源：私密入口，请在插件安全配置页填写地址。",
      en: "Endpoint source: private entry. Enter it in the plugin's secure settings.",
    },
  };

  const STRATEGY_LABELS = {
    vps_with_domain: { zh: "VPS + 自有域名", en: "VPS + Domain" },
    vps_no_domain: { zh: "仅 VPS (sslip.io)", en: "VPS only (sslip.io)" },
    domain_no_vps: { zh: "仅自有域名", en: "Domain only" },
    zero_infra: { zh: "内置免费网关", en: "Built-in free gateway" },
  };

  function parsePort(portStr) {
    if (!portStr) return { ok: true, port: "" };
    if (!/^\d{1,5}$/.test(portStr)) return { ok: false, port: "" };
    const n = Number(portStr);
    if (!Number.isInteger(n) || n < 1 || n > 65535) return { ok: false, port: "" };
    return { ok: true, port: String(n) };
  }

  function ipv6CanonicalToSslipLabel(canon) {
    let s = String(canon || "").trim().toLowerCase();
    if (!s) return "";
    if (s.startsWith(":")) s = "0" + s;
    if (s.endsWith(":")) s = s + "0";
    return s.replace(/:/g, "-");
  }

  function normalizeHostInput(raw) {
    let s = String(raw || "").trim().replace(/^https?:\/\//i, "").replace(/\/.*$/, "");
    if (!s || /[\s@?#]/.test(s)) return "";
    if (!s.startsWith("[") && (s.match(/:/g) || []).length >= 2) {
      s = "[" + s + "]";
    }
    try {
      const u = new URL("https://" + s);
      if (u.username || u.password || !u.hostname) return "";
      return u.host.toLowerCase();
    } catch (_) {
      return "";
    }
  }

  function classifyVpsInput(raw) {
    const trimmed = String(raw || "").trim();
    if (!trimmed) return { kind: "empty", valid: false, code: "empty", error: "" };
    const s = trimmed.replace(/^https?:\/\//i, "").replace(/\/.*$/, "");
    if (!s || /[\s@?#]/.test(s)) {
      return { kind: "invalid", valid: false, code: "invalid_format", error: "服务器 IP 或主机名格式无效" };
    }

    const handleIpv6 = (ipPart, portStr) => {
      const portCheck = parsePort(portStr);
      if (!portCheck.ok) {
        return { kind: "invalid", valid: false, code: "invalid_port", error: "服务器 IP 或主机名格式无效" };
      }
      let canon;
      try {
        const u = new URL("http://[" + ipPart + "]/");
        if (!u.hostname.startsWith("[") || !u.hostname.endsWith("]")) {
          return { kind: "invalid", valid: false, code: "invalid_ip", error: "服务器 IP 或主机名格式无效" };
        }
        canon = u.hostname.slice(1, -1).toLowerCase();
      } catch (_) {
        return { kind: "invalid", valid: false, code: "invalid_ip", error: "服务器 IP 或主机名格式无效" };
      }
      if (/^::ffff:[0-9a-f]{1,4}:[0-9a-f]{1,4}$/.test(canon)) {
        return {
          kind: "invalid",
          valid: false,
          code: "ipv4_mapped",
          error: "这是 IPv4 映射地址，请直接填写 IPv4 地址。",
        };
      }
      if (canon === "::" || canon === "::1") {
        return {
          kind: "invalid",
          valid: false,
          code: "loopback",
          error: "服务器 IP 格式无效，请填写公网或可达地址。",
        };
      }
      // Mirrors the backend: anything in ::/96 (only the last 32 bits set) is a
      // deprecated IPv4-compatible address, never a reachable VPS.
      if (/^::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})?)?$/.test(canon)) {
        return {
          kind: "invalid",
          valid: false,
          code: "ipv4_mapped",
          error: "这是 IPv4 映射地址，请直接填写 IPv4 地址。",
        };
      }
      const label = ipv6CanonicalToSslipLabel(canon);
      const sslipHost = label + ".sslip.io" + (portCheck.port ? ":" + portCheck.port : "");
      return {
        kind: "ip",
        ipVersion: 6,
        valid: true,
        ip: canon,
        port: portCheck.port,
        sslipLabel: label,
        sslipHost,
      };
    };

    if (s.startsWith("[")) {
      const m = s.match(/^\[([^\]]+)\](?::(\d+))?$/);
      if (!m) {
        return { kind: "invalid", valid: false, code: "invalid_brackets", error: "服务器 IP 或主机名格式无效" };
      }
      return handleIpv6(m[1], m[2] || "");
    }

    if ((s.match(/:/g) || []).length >= 2) {
      return handleIpv6(s, "");
    }

    if (s.includes("[") || s.includes("]")) {
      return { kind: "invalid", valid: false, code: "invalid_brackets", error: "服务器 IP 或主机名格式无效" };
    }

    let hostPart = s;
    let portStr = "";
    const colonIdx = s.lastIndexOf(":");
    if (colonIdx !== -1) {
      hostPart = s.slice(0, colonIdx);
      portStr = s.slice(colonIdx + 1);
      if (hostPart.includes(":")) {
        return { kind: "invalid", valid: false, code: "invalid_format", error: "服务器 IP 或主机名格式无效" };
      }
    }
    const portCheck = parsePort(portStr);
    if (!portCheck.ok || !hostPart) {
      return { kind: "invalid", valid: false, code: "invalid_format", error: "服务器 IP 或主机名格式无效" };
    }

    if (/^\d+(?:\.\d+)*$/.test(hostPart)) {
      const parts = hostPart.split(".");
      if (parts.length !== 4 || parts.some(p => !p || p.length > 3 || Number(p) > 255)) {
        return { kind: "invalid", valid: false, code: "invalid_ip", error: "服务器 IP 或主机名格式无效" };
      }
      const octets = parts.map(Number);
      if (octets[0] === 127) {
        return {
          kind: "invalid",
          valid: false,
          code: "loopback",
          error: "服务器 IP 格式无效，请填写公网或可达地址。",
        };
      }
      const canonIp = octets.join(".");
      const label = octets.join("-");
      const sslipHost = label + ".sslip.io" + (portCheck.port ? ":" + portCheck.port : "");
      return {
        kind: "ip",
        ipVersion: 4,
        valid: true,
        ip: canonIp,
        port: portCheck.port,
        sslipLabel: label,
        sslipHost,
      };
    }

    if (hostPart.includes("..") || hostPart.startsWith(".") || hostPart.endsWith(".")) {
      return { kind: "invalid", valid: false, code: "invalid_host", error: "服务器 IP 或主机名格式无效" };
    }
    try {
      const u = new URL("https://" + hostPart + (portCheck.port ? ":" + portCheck.port : ""));
      if (u.username || u.password || !u.hostname) {
        return { kind: "invalid", valid: false, code: "invalid_host", error: "服务器 IP 或主机名格式无效" };
      }
      return {
        kind: "hostname",
        valid: true,
        host: u.host.toLowerCase(),
        hostname: u.hostname.toLowerCase(),
        port: portCheck.port,
      };
    } catch (_) {
      return { kind: "invalid", valid: false, code: "invalid_host", error: "服务器 IP 或主机名格式无效" };
    }
  }

  function toSslipHost(raw) {
    const info = classifyVpsInput(raw);
    return info.valid && info.kind === "ip" ? info.sslipHost : null;
  }

  function extractGatewayFlags(rawUrl) {
    const raw = String(rawUrl || "").trim();
    const gateway_private = /\/u\/[A-Za-z0-9]{16,64}(?:\/|$)/.test(raw);
    const gateway_readonly = /\/readonly\/?$/i.test(raw);
    // Only the bare endpoint or a public 12-hex node may enter a prompt. Match before URL normalization.
    const mcp_url = !gateway_private &&
      /^https:\/\/[A-Za-z0-9.\[\]:-]+(?:\/u\/[0-9a-fA-F]{12})?\/mcp(?:\/readonly)?\/?$/.test(raw)
      ? raw
      : "";
    return { gateway_private, gateway_readonly, mcp_url };
  }

  function computeExpectedStrategy(body) {
    const hasVps = body?.has_vps === true;
    const hasDomain = body?.has_domain === true;
    if (hasVps && hasDomain) return "vps_with_domain";
    if (hasDomain) return "domain_no_vps";
    if (hasVps) {
      const vpsInfo = classifyVpsInput(body?.vps_host || "");
      if (!vpsInfo.valid) return "";
      return vpsInfo.kind === "ip" ? "vps_no_domain" : "vps_with_domain";
    }
    return "zero_infra";
  }

  function computeExpectedEndpoint(body, opts = {}) {
    const isPrivate = opts.privateEntry === true || body?.gateway_private === true;
    const isReadonly = opts.readonly === true;
    const suffix = isReadonly ? "/mcp/readonly" : "/mcp";
    const strategy = computeExpectedStrategy(body);

    if (isPrivate) {
      return { source: "private_entry", url: "", strategy };
    }
    if (body?.has_domain && body.domain) {
      const wantHost = normalizeHostInput(body.domain);
      if (!wantHost) return { source: "invalid", url: "", strategy };
      return { source: "domain", url: "https://" + wantHost + suffix, strategy };
    }
    if (body?.has_vps && body.vps_host) {
      const vpsInfo = classifyVpsInput(body.vps_host);
      if (!vpsInfo.valid) return { source: "invalid", url: "", strategy };
      if (vpsInfo.kind === "ip") {
        return { source: "vps_sslip", url: "https://" + vpsInfo.sslipHost + suffix, strategy };
      }
      if (vpsInfo.kind === "hostname") {
        return { source: "vps_host", url: "https://" + vpsInfo.host + suffix, strategy };
      }
      return { source: "invalid", url: "", strategy };
    }
    if (body?.mcp_url) {
      try {
        const activeParsed = new URL(body.mcp_url);
        if (activeParsed.protocol !== "https:" || activeParsed.username || activeParsed.password) {
          return { source: "invalid", url: "", strategy };
        }
        const activePath = activeParsed.pathname.replace(/\/+$/, "");
        const basePath = activePath.replace(/\/readonly$/i, "");
        return {
          source: "mcp_url",
          url: activeParsed.origin + basePath + (isReadonly ? "/readonly" : ""),
          strategy,
        };
      } catch (_) {
        return { source: "invalid", url: "", strategy };
      }
    }
    return { source: "none", url: "", strategy };
  }

  function verifyPromptResponse(data, body) {
    const MISMATCH = "目标地址与当前配置不一致，请重新生成提示词。";
    const source = data?.resolved_url_source;
    if (!Object.prototype.hasOwnProperty.call(SOURCE_LABELS, source)) {
      throw new Error(MISMATCH);
    }
    if (data.harness !== body.harness || data.browser !== body.browser) {
      throw new Error(MISMATCH);
    }
    const returnedUrl = typeof data.mcp_url === "string" ? data.mcp_url.trim() : "";
    const isPrivate = data.private_entry === true;
    const isReadonly = data.readonly === true;
    const requestReadonly = body.gateway_readonly === true ||
      (typeof body.mcp_url === "string" && /\/readonly\/?$/i.test(body.mcp_url.trim()));

    if (body.gateway_private === true && !isPrivate) {
      throw new Error(MISMATCH);
    }
    if (requestReadonly && !isReadonly) {
      throw new Error(MISMATCH);
    }

    const expected = computeExpectedEndpoint(body, {
      privateEntry: isPrivate,
      readonly: isReadonly,
    });
    if (source !== expected.source) {
      throw new Error(MISMATCH);
    }
    const strategy = typeof data.network_strategy === "string" ? data.network_strategy.trim() : "";
    if (!expected.strategy || strategy !== expected.strategy) {
      throw new Error(MISMATCH);
    }

    if (expected.source === "private_entry") {
      if (returnedUrl !== "" || data.private_entry === false) throw new Error(MISMATCH);
    } else if (expected.source === "none") {
      if (returnedUrl !== "") throw new Error(MISMATCH);
    } else {
      if (!expected.url || !returnedUrl || containsSecret(returnedUrl) ||
          typeof data.prompt !== "string" || !data.prompt.includes(returnedUrl)) {
        throw new Error(MISMATCH);
      }
      let parsed;
      let expectedParsed;
      try {
        parsed = new URL(returnedUrl);
        expectedParsed = new URL(expected.url);
      } catch (_) {
        throw new Error(MISMATCH);
      }
      if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.search || parsed.hash) {
        throw new Error(MISMATCH);
      }
      const normPath = parsed.pathname.replace(/\/+$/, "");
      const expectedPath = expectedParsed.pathname.replace(/\/+$/, "");
      if (parsed.host.toLowerCase() !== expectedParsed.host.toLowerCase() || normPath !== expectedPath) {
        throw new Error(MISMATCH);
      }
      if (expected.source === "mcp_url" && typeof data.readonly === "boolean" &&
          normPath.endsWith("/readonly") !== isReadonly) {
        throw new Error(MISMATCH);
      }
    }

    const publicTarget = (source === "domain" || source === "vps_host" || source === "vps_sslip" || source === "mcp_url")
      ? returnedUrl
      : "";
    return { source, mcpUrl: publicTarget, networkStrategy: strategy, readonly: isReadonly };
  }

  function formatSyncSkippedToast(skipped, lang = "zh") {
    const code = typeof skipped === "string" ? skipped.trim() : "";
    if (!code) return "";
    const en = lang === "en";
    if (code === "unmanaged") {
      return en
        ? "Environment switched; guide files were manually modified and were not overwritten automatically"
        : "已切换环境；守则文件被手动修改过，未自动覆盖";
    }
    if (code === "changed") {
      return en
        ? "Environment switched; guide files were modified during sync, aborted without overwriting any files — please retry later"
        : "已切换环境；同步期间守则文件被修改，已中止，未覆盖任何文件，请稍后重试";
    }
    if (code === "blocked") {
      return en
        ? "Environment switched; guide file path is occupied by a directory or symlink and was not synced"
        : "已切换环境；守则文件位置被目录或符号链接占用，未同步";
    }
    return en
      ? "Environment switched; guide files were not synced automatically — check Settings"
      : "已切换环境；守则文件未自动同步，请前往设置页检查";
  }

  function safePathList(value) {
    return Array.isArray(value)
      ? value.filter(f => typeof f === "string" && f.trim() && !containsSecret(f)).map(f => f.trim())
      : [];
  }

  function formatInstalledHint(pluginData, en) {
    const info = pluginData?.installed_copies;
    if (!info || typeof info !== "object") return "";
    const outdated = Array.isArray(info.outdated) ? info.outdated.length : 0;
    const customized = Array.isArray(info.customized) ? info.customized.length : 0;
    if (outdated > 0) {
      return en
        ? "; " + outdated + " installed relay/skill copies have an update — click Sync Plugin"
        : "；已安装的 " + outdated + " 份传话/技能副本有新版本，请点击「同步插件」";
    }
    if (customized > 0) {
      return en
        ? "; " + customized + " installed copies were edited by hand and are left alone on sync"
        : "；" + customized + " 份已安装副本被手动改过，同步时不会动它";
    }
    return "";
  }

  function formatInstalledSyncNote(response, en) {
    const sep = en ? "; " : "；";
    const parts = [];
    if (typeof response?.sync?.relay_local_created === "string" && response.sync.relay_local_created) {
      parts.push(en
        ? "personal relay notes merged into the relay file were saved as RELAY-LOCAL.md"
        : "传话文件里合并的个人补充已另存为 RELAY-LOCAL.md");
    }
    const blockBackup = response?.sync?.relay_block_backup;
    if (typeof blockBackup === "string" && blockBackup.trim() && !containsSecret(blockBackup)) {
      parts.push(en
        ? "personal notes in the relay file differ from RELAY-LOCAL.md; the old file was saved to " + blockBackup.trim() + " — merge what you need into RELAY-LOCAL.md"
        : "传话文件里的个人补充与 RELAY-LOCAL.md 不一致，旧文件已备份到 " + blockBackup.trim() + "，需要的内容请并入 RELAY-LOCAL.md");
    }
    const result = response?.installed_sync;
    if (result && typeof result === "object") {
      if (typeof result.error === "string" && result.error) {
        parts.push(en ? "installed relay/skill copies could not be refreshed, try again later" : result.error);
      } else {
        const updated = Array.isArray(result.updated) ? result.updated.length : 0;
        const customized = safePathList(result.customized);
        const failed = Array.isArray(result.failed) ? result.failed.length : 0;
        if (updated) {
          parts.push(en
            ? "updated " + updated + " installed relay/skill copies (model, effort and personal notes kept, old files backed up)"
            : "已更新 " + updated + " 份已安装的传话/技能副本（模型、思考强度和个人补充保持不变，原文件已备份）");
        }
        if (customized.length) {
          parts.push(en
            ? "left hand-edited copies alone: " + customized.join(", ")
            : "这些副本被手动改过，没有动：" + customized.join("、"));
        }
        if (failed) {
          parts.push(en
            ? failed + " copies could not be written (in use, no permission, or edited meanwhile) and were left as they were"
            : failed + " 份副本没能写入（可能被占用、没有权限或正被修改），原文件未动");
        }
      }
    }
    return parts.length ? sep + parts.join(sep) : "";
  }

  function formatKitStatus(pluginData, effectiveHarness, lang = "zh") {
    if (!pluginData) return "";
    const en = lang === "en";
    if (pluginData.kit_blocked === true) {
      const files = Array.isArray(pluginData.kit_blocked_files)
        ? pluginData.kit_blocked_files
            .filter(f => typeof f === "string" && f.trim() && !containsSecret(f))
            .map(f => f.trim())
        : [];
      if (files.length > 0) {
        return en
          ? "Guide file path is occupied by a directory or symlink (" + files.join(", ") + "); please resolve manually first"
          : "守则文件位置被目录或符号链接占用（" + files.join("、") + "），请先手动处理";
      }
      return en
        ? "Guide file path is occupied by a directory or symlink; please resolve manually first"
        : "守则文件位置被目录或符号链接占用，请先手动处理";
    }
    const kit = pluginData.kit_harness ?? null;
    const kitPresent = typeof pluginData.kit_present === "boolean" ? pluginData.kit_present : kit !== null;
    if (!kitPresent) {
      return en
        ? "Guide file: not synced yet (click Sync Plugin)"
        : "守则文件：尚未同步（请点击「同步插件」）";
    }
    let base = "";
    if (kit === "claude_code") base = en ? "Guide file: synced (Claude Code)" : "守则文件：已同步 Claude Code 版";
    else if (kit === "codex") base = en ? "Guide file: synced (Codex)" : "守则文件：已同步 Codex 版";
    else if (kit === "custom") base = en ? "Guide file: customized" : "守则文件：已自定义";
    if (pluginData.kit_managed === false) {
      const unmanagedWarn = en
        ? "Guide files were manually modified and will not be overwritten on environment switch; clicking Sync Plugin will back them up first before overwriting"
        : "守则文件已被手动修改，切换环境不会覆盖；点同步插件会先备份再覆盖";
      return (base ? base + (en ? " — " : "；") + unmanagedWarn : unmanagedWarn) + formatInstalledHint(pluginData, en);
    }
    let text = base;
    if (kit !== effectiveHarness) {
      text += kit
        ? (en ? " (does not match current environment — click Sync Plugin)" : "（与当前环境不一致，请点击「同步插件」）")
        : (en ? " (click Sync Plugin)" : "（请点击「同步插件」）");
    } else if (pluginData.kit_needs_update === true) {
      text += en ? " (update available — click Sync Plugin)" : "（有新版本，请点击「同步插件」）";
    }
    return text + formatInstalledHint(pluginData, en);
  }

  function formatApiErrorMessage(reason, { path = "", ok = false, status = 0 } = {}) {
    if (typeof reason === "string" && reason && !containsSecret(reason)) {
      const maxLen = path === "dot-plugin" ? 2000 : 160;
      return reason.slice(0, maxLen);
    }
    return ok ? "服务返回了无效结果" : "请求失败（HTTP " + status + "）";
  }

  function isPluginRecoveryError(status, message) {
    if (status !== 500 || typeof message !== "string") return false;
    const text = message.trim();
    if (!text || containsSecret(text)) return false;
    return /(?:恢复目录|已保存在|未能放回原位|未能保持一致|手动放回)/.test(text);
  }

  function computeToastDuration(message, error = false) {
    const len = typeof message === "string" ? message.length : 0;
    if (len <= 80) return 4500;
    const scaled = 4500 + Math.ceil((len - 80) * 40);
    const floor = error && len > 200 ? 15000 : 4500;
    return Math.min(30000, Math.max(floor, scaled));
  }

  function formatKitRecoveryNotice(pluginData, fallbackError = "", lang = "zh") {
    if (typeof fallbackError === "string" && fallbackError.trim()) {
      const fb = fallbackError.trim();
      return containsSecret(fb) ? "" : fb.slice(0, 2000);
    }
    const rec = pluginData?.kit_recovery;
    if (!rec || typeof rec !== "object") return "";
    if (typeof rec.message === "string" && rec.message.trim()) {
      const msg = rec.message.trim();
      return containsSecret(msg) ? "" : msg.slice(0, 2000);
    }
    const dir = typeof rec.dir === "string" ? rec.dir.trim() : "";
    const savedFiles = Array.isArray(rec.saved_files)
      ? rec.saved_files.filter(f => typeof f === "string" && f.trim()).map(f => f.trim())
      : [];
    const inPlaceFiles = Array.isArray(rec.check_in_place)
      ? rec.check_in_place.filter(f => typeof f === "string" && f.trim()).map(f => f.trim())
      : [];
    if (containsSecret(dir) || savedFiles.some(containsSecret) || inPlaceFiles.some(containsSecret)) {
      return "";
    }
    if (!dir && savedFiles.length === 0 && inPlaceFiles.length === 0) return "";
    const en = lang === "en";
    let built;
    // Only claim "saved in" when files were actually saved there; files that
    // still sit at their original path are listed separately (mirrors the
    // backend wording).
    if (en) {
      built = "Guide files were modified during sync";
      if (savedFiles.length > 0) {
        built += dir
          ? "; some content was saved in: " + dir + " (files: " + savedFiles.join(", ") + ")"
          : "; some content was saved separately (files: " + savedFiles.join(", ") + ")";
      } else if (dir && inPlaceFiles.length === 0) {
        built += "; see: " + dir;
      }
      if (inPlaceFiles.length > 0) built += "; check in place: " + inPlaceFiles.join(", ");
      built += ". Please review and restore manually.";
    } else {
      built = "同步时守则文件被同时修改";
      if (savedFiles.length > 0) {
        built += dir
          ? "，部分内容已保存在：" + dir + "（文件：" + savedFiles.join("、") + "）"
          : "，部分内容已另存（文件：" + savedFiles.join("、") + "）";
      } else if (dir && inPlaceFiles.length === 0) {
        built += "，相关目录：" + dir;
      }
      if (inPlaceFiles.length > 0) built += "；需检查原位置：" + inPlaceFiles.join("、");
      built += "。请检查后手动放回。";
    }
    return containsSecret(built) ? "" : built.slice(0, 2000);
  }

  function formatWizardHarnessHint(pluginData, effectiveHarness, langOrSkipped = "zh", maybeLang) {
    const lang = typeof maybeLang === "string" ? maybeLang : langOrSkipped;
    const en = lang === "en";
    if (pluginData) {
      if (pluginData.kit_blocked === true) {
        const files = Array.isArray(pluginData.kit_blocked_files)
          ? pluginData.kit_blocked_files
              .filter(f => typeof f === "string" && f.trim() && !containsSecret(f))
              .map(f => f.trim())
          : [];
        if (files.length > 0) {
          return en
            ? "Guide file path is occupied by a directory or symlink (" + files.join(", ") + ") and cannot auto-switch; resolve it manually and sync in Settings."
            : "守则文件位置被目录或符号链接占用（" + files.join("、") + "），无法自动切换，请先手动处理后前往设置页同步。";
        }
        return en
          ? "Guide file path is occupied by a directory or symlink and cannot auto-switch; resolve it manually and sync in Settings."
          : "守则文件位置被目录或符号链接占用，无法自动切换，请先手动处理后前往设置页同步。";
      }
      const kit = pluginData.kit_harness ?? null;
      const kitPresent = typeof pluginData.kit_present === "boolean" ? pluginData.kit_present : kit !== null;
      const kitName = kit === "codex" ? "Codex" : (kit === "claude_code" ? "Claude Code" : "");
      if (kitPresent && pluginData.kit_managed === false) {
        if (kitName) {
          return en
            ? "Guide files were manually modified and were not overwritten automatically (still " + kitName + "); please handle them in Settings."
            : "守则文件被手动修改过，未自动覆盖（当前仍为 " + kitName + " 版），请前往设置页处理。";
        }
        return en
          ? "Guide files were manually modified and were not overwritten automatically; please handle them in Settings."
          : "守则文件被手动修改过，未自动覆盖，请前往设置页处理。";
      }
      if (pluginData.kit_managed === true && kit && effectiveHarness && kit !== effectiveHarness) {
        if (kitName) {
          return en
            ? "Guide files are still on the " + kitName + " version; go to Settings and click \"Sync Plugin\" to update."
            : "当前守则仍为 " + kitName + " 版，请前往设置页点击「同步插件」切换。";
        }
        return en
          ? "Guide files do not match the current environment; go to Settings and click \"Sync Plugin\"."
          : "当前守则与当前环境不一致，请前往设置页点击「同步插件」。";
      }
    }
    return en
      ? "Automatically switches the matching guide and recommended relay model."
      : "会自动切换对应工作守则与推荐传话模型。";
  }

  if (typeof globalThis !== "undefined") {
    globalThis.__dotStudioPure = {
      SOURCE_LABELS,
      STRATEGY_LABELS,
      ipv6CanonicalToSslipLabel,
      normalizeHostInput,
      classifyVpsInput,
      toSslipHost,
      extractGatewayFlags,
      computeExpectedStrategy,
      computeExpectedEndpoint,
      verifyPromptResponse,
      formatSyncSkippedToast,
      formatKitStatus,
      formatApiErrorMessage,
      isPluginRecoveryError,
      computeToastDuration,
      formatKitRecoveryNotice,
      formatWizardHarnessHint,
    };
  }

  function init() {
    const $ = id => document.getElementById(id);
    const all = selector => document.querySelectorAll(selector);
    const value = id => $(id)?.value?.trim() || "";
    const put = (id, text) => {
      const el = $(id);
      if (el && el.textContent !== text) el.textContent = text;
    };
    const on = (id, event, fn) => $(id)?.addEventListener(event, fn);
    const hasModels = !!($("dot-relay-model-select") || $("dot-summary-relay"));
    const hasPlugin = !!($("dot-plugin-master-toggle") || $("dot-plugin-features-list") ||
      $("dot-summary-plugin") || $("dot-summary-harness") || $("dot-harness-group"));
    const output = $("dot-pb-output");
    if (!hasModels && !hasPlugin && !output && !$("dot-pb-test-btn")) return;

    const EXTRA_ZH_TO_EN = {
      "懒人式 Agent 一键部署": "Lazy 1-Click Agent Setup",
      "选择你的环境并生成 Agent 部署提示词": "Choose your environment and generate the Agent setup prompt",
      "勾选已有资源与本地环境，一键生成发给本地 Agent 的部署提示词；没有服务器或域名也完全可用。": "Select your available resources and local environment to generate a setup prompt for your local Agent. Works even without a VPS or domain.",
      "开发环境（Harness）": "Dev Environment (Harness)",
      "会自动切换对应工作守则与推荐传话模型。": "Automatically switches the matching guide and recommended relay model.",
      "Dot 自动化浏览器": "Dot Automation Browser",
      "内置浏览器（Firefox ESR）：一键下载并校验安装，完全独立隔离，不依赖本机浏览器。": "Built-in browser (Firefox ESR): one-click verified install, fully isolated from your system browsers.",
      "用于自动化操作 ChatGPT Dot 网页端。": "Used to automate the ChatGPT Dot web app.",
      "Safari 提示：macOS 需在 Safari 开启「允许来自 Apple 事件的 JavaScript」，也可回退到内置浏览器或独立 Firefox / Chrome profile。": "Safari note: on macOS, enable 'Allow JavaScript from Apple Events' in Safari, or fall back to the built-in browser or an isolated Firefox / Chrome profile.",
      "候选工作目录：只写进提示词，本地 Agent 会先核实为绝对路径并确认已开放，不会因此扩大权限。": "Candidate workspace folder: written into the prompt only. Your local Agent will verify the absolute path and confirm it is already allowed without expanding permissions.",
      "启用多号池（多个 ChatGPT 账号轮换）": "Enable multi-account pool (rotate multiple ChatGPT accounts)",
      "账号数量": "Account count",
      "每个账号都要在自己的 ChatGPT Work 里单独授权插件。号池只保存浏览器 Profile 和端口，不保存密码或 Cookie。": "Each account must authorize the plugin separately in its own ChatGPT Work. The pool stores only browser profiles and ports, never passwords or cookies.",
      "账号数量请填写 2 到 10 之间的整数": "Please enter an integer between 2 and 10 for the account count",
      "插件默认开启。可分别调整 7 项内置优化，再同步到本机。": "Enabled by default. Adjust each of the 7 built-in optimizations, then sync to this machine.",
      "生成 Agent 一键部署提示词": "Generate 1-Click Agent Prompt",
      "发给你的本地 Agent 自动配置": "Send to your local Agent to auto-configure",
      "把步骤 1 生成的提示词发给你的 Claude Code / Codex，Agent 会先返回步骤清单，自动把本地通道、浏览器自动化兼容、工作守则和传话模型全部搞定，最后给出发给 ChatGPT Work 的指令。": "Send the prompt from Step 1 to your Claude Code or Codex. The Agent will reply with a step plan, configure your local tunnel, browser automation, guide, and relay model automatically, and finally give you the instruction for ChatGPT Work.",
      "发给 ChatGPT Work 授权并测试连接": "Authorize in ChatGPT Work and test connection",
      "在登录窗口（不带调试端口的普通窗口，不是自动化窗口）里亲自粘贴本地 Agent 最后给出的指令，从 @ 列表选中 Plugin Creator 后发送，并在同一窗口授权（启用多号池时，每个账号都在自己的登录窗口里各做一次，插件名保持一致），再点击测试连接并发送首句唤醒词。": "In the login window (a normal window without a debug port, not the automation window), paste the final instruction from your local Agent yourself, pick Plugin Creator from the @ list, send it, and authorize in the same window (with a multi-account pool, do this once per account in its own login window and keep the plugin name identical). Then test the connection and send the wake-up prompt.",
      "有 VPS + 有域名：走 VPS 反向隧道 / Caddy 自动 HTTPS 固定域名（最稳）。": "VPS + Domain: uses VPS reverse tunnel / Caddy auto-HTTPS fixed domain (most reliable).",
      "只有 VPS：填主机名时走 VPS 反向隧道 / Caddy 自动 HTTPS；填裸 IP 时 Agent 会自动配 sslip.io / nip.io + Caddy HTTPS，或回退内置免费网关。": "VPS only: hostnames use VPS reverse tunnel / Caddy auto-HTTPS; bare IPs use sslip.io / nip.io + Caddy HTTPS or fall back to a free built-in gateway.",
      "只有 VPS 无域名：裸 IP 无法直接签发标准 HTTPS 证书，Agent 会自动配 sslip.io / nip.io + Caddy HTTPS，或回退内置免费网关。": "VPS only (no domain): bare IPs cannot get standard HTTPS certs directly; the Agent will configure sslip.io / nip.io + Caddy HTTPS or fall back to a free built-in gateway.",
      "只有域名无 VPS：完全可用！Agent 会用 Cloudflare Tunnel 把你的域名免费绑到本机，零 VPS 固定 HTTPS。": "Domain only (no VPS): fully supported! The Agent will bind your domain via Cloudflare Tunnel for free fixed HTTPS without a VPS.",
      "无 VPS 无域名：完全可用！Agent 会直接启用内置免登录 OpenSSH 网关（srv.us）或免费 Cloudflare Workers 固定网关。": "No VPS, no domain: fully supported! The Agent will enable the built-in login-free OpenSSH gateway (srv.us) or a free Cloudflare Workers fixed gateway.",
      "当前环境": "Environment",
      "当前开发环境（Harness）": "Current Environment (Harness)",
      "开发环境": "Environment",
      "正在切换开发环境…": "Switching environment…",
      "切换 Claude Code 或 Codex 后，会自动联动工作守则、插件配置、推荐传话模型及一键部署向导。": "Switching between Claude Code and Codex automatically syncs the guide, plugin settings, recommended relay model, and setup wizard.",
      "主模型可直接在 Claude Code / Codex 中切换；此处统一管理当前开发环境、Dot 传话模型与优化插件。": "Switch your main model directly in Claude Code or Codex; manage your environment, Dot relay model, and plugin here.",
      "跟随主模型 (inherit)": "Inherit main model (inherit)",
      "推荐（随开发环境）": "Recommended (per environment)",
      "跟随主对话模型 (inherit)": "Follow main conversation model (inherit)",
      "自定义模型 ID…": "Custom model ID…",
      "自定义传话模型 ID": "Custom relay model ID",
      "例如 claude-sonnet-5-5": "e.g. claude-sonnet-5-5",
      "选「跟随主对话模型」时，主对话换模型，传话子代理也跟着换。": "With \"Follow main conversation model\", the relay subagent switches whenever the main conversation's model changes.",
      "请填写自定义传话模型 ID": "Please enter a custom relay model ID",
      "模型 ID 格式无效，只填模型 ID，例如 claude-sonnet-5-5": "Invalid model ID. Enter only the ID, e.g. claude-sonnet-5-5",
      "推荐": "Recommended",
      "Claude Opus 5.5 · 推荐": "Claude Opus 5.5 · Recommended",
      "GPT 6.2 Sol · 推荐": "GPT 6.2 Sol · Recommended",
      "应用推荐：Claude Opus 5.5 · Medium": "Apply recommended: Claude Opus 5.5 · Medium",
      "应用推荐：GPT 6.2 Sol · Medium": "Apply recommended: GPT 6.2 Sol · Medium",
      "当前推荐传话模型：Claude Opus 5.5 · Medium": "Recommended relay model: Claude Opus 5.5 · Medium",
      "当前推荐传话模型：GPT 6.2 Sol · Medium": "Recommended relay model: GPT 6.2 Sol · Medium",
      "未配置": "Not configured",
      "已暂停": "Paused",
      "请先解锁": "Unlock Studio first",
      "仅限本机控制台": "Local Studio only",
      "读取失败": "Could not load",
      "已保存 Dot 传话模型": "Dot relay model saved",
      "已同步 Dot 工具包": "Dot toolkit synced",
      "已保存 Dot 插件设置": "Dot plugin settings saved",
      "已切换开发环境": "Environment switched",
      "已切换环境；守则文件被手动修改过，未自动覆盖": "Environment switched; guide files were manually modified and were not overwritten automatically",
      "提示词已生成，请复制发给本地 Agent": "Prompt generated. Copy and send it to your local Agent.",
      "正在生成提示词…": "Generating prompt…",
      "目标地址来源：自有域名": "Endpoint source: your domain",
      "目标地址来源：VPS 主机": "Endpoint source: your VPS",
      "目标地址来源：VPS 自动域名 (sslip.io)": "Endpoint source: VPS auto-domain (sslip.io)",
      "目标地址来源：当前活动网关": "Endpoint source: active gateway",
      "目标地址来源：私密入口，请在插件安全配置页填写地址。": "Endpoint source: private entry. Enter it in the plugin's secure settings.",
      "目标地址来源：由本地 Agent 自动配置网关": "Endpoint source: local Agent will auto-configure the gateway",
      "只读端点": "Read-only endpoint",
      "配置已变化，请重新生成提示词。": "Settings changed. Generate a new prompt.",
      "活动网关已变化，请重新生成提示词。": "Active gateway changed. Generate a new prompt.",
      "目标地址与当前配置不一致，请重新生成提示词。": "Endpoint mismatch. Generate a new prompt.",
      "请填写服务器 IP 或主机名": "Please enter a server IP or hostname",
      "请填写域名": "Please enter a domain",
      "请先补充勾选的资源信息": "Please fill in the checked resource fields first",
      "这是 IPv4 映射地址，请直接填写 IPv4 地址。": "This is an IPv4-mapped address. Please enter the IPv4 address directly.",
      "服务器 IP 格式无效，请填写公网或可达地址。": "Invalid server IP format. Please enter a public or reachable address.",
      "服务器 IP 或主机名格式无效": "Invalid server IP or hostname format",
      "开发环境还在切换，请等切换完成后再保存传话模型。": "Environment switch is still in progress. Wait until it finishes before saving the relay model.",
      "守则文件：已同步 Claude Code 版": "Guide file: synced (Claude Code)",
      "守则文件：已同步 Codex 版": "Guide file: synced (Codex)",
      "守则文件：已自定义": "Guide file: customized",
      "守则文件：尚未同步": "Guide file: not synced yet",
      "守则文件已被手动修改，切换环境不会覆盖；点同步插件会先备份再覆盖": "Guide files were manually modified and will not be overwritten on environment switch; clicking Sync Plugin will back them up first before overwriting",
      "（与当前环境不一致，请点击「同步插件」）": " (does not match current environment — click Sync Plugin)",
      "（请点击「同步插件」）": " (click Sync Plugin)",
      "启用 Dot Astra Agent 优化插件": "Enable Dot Astra Agent Plugin",
      "内置优化": "Built-in optimizations",
      "生成的 Agent 部署提示词": "Generated Agent setup prompt",
      "点击复制连接地址": "Click to copy gateway URL",
      "提示词已复制": "Prompt copied",
      "未获得剪贴板权限，请手动复制提示词": "Clipboard unavailable. Please copy the prompt manually.",
      "正在检查 Studio 和网关…": "Checking Studio and the gateway…",
      "请在本机控制台生成提示词和测试连接。": "Generate a prompt and check connectivity in local Studio.",
      "复制 Dot 连接地址": "Copy Dot URL",
      "复制工作区地址": "Copy workspace URL",
      "复制只读地址": "Copy read-only URL",
      "直连 API（免浏览器 · 推荐）": "Direct API (No Browser · Recommended)",
      "内置浏览器（Firefox ESR）": "Built-in Browser (Firefox ESR)",
      "本机浏览器": "Local Browsers",
      "直连 API（免浏览器）：在内置浏览器登录并授权 MCP，关闭窗口自动提取 Access Token，日常免开浏览器、免反复过 Cloudflare。": "Direct API (no browser): sign in and authorize MCP in the built-in browser; closing the window extracts your Access Token automatically so daily use needs no browser or Cloudflare checks.",
      "Safari 提示：macOS 需在 Safari 开启「允许来自 Apple 事件的 JavaScript」，也可回退到直连 API、内置浏览器或独立 Firefox / Chrome profile。": "Safari note: on macOS, enable 'Allow JavaScript from Apple Events' in Safari, or fall back to Direct API, the built-in browser, or an isolated Firefox / Chrome profile.",
      "Dot 传话模型": "Dot Relay Model",
      "工作目录": "Workspace Folder",
      "选择文件夹或输入本机路径": "Choose a folder or enter a local path",
      "选择文件夹": "Choose Folder",
      "使用专用密钥（PAT）": "Use Personal Access Token (PAT)",
      "默认使用 OAuth。若使用 PAT，只在服务端的 Secrets 中填写密钥，不要发到聊天里。": "OAuth is used by default. If using a PAT, enter the secret only in server Secrets — never paste it into chat.",
      "每个账号都要在自己的 ChatGPT Work 里单独授权插件。浏览器模式隔离本地 Profile（由浏览器自身保留会话与 Cookie，不存明文密码；外部 Profile 仍留于本地浏览器目录）；API 模式通过 crypto_box（已装 cryptography 时用 AES-256-GCM，否则回退标准库 Encrypt-then-MAC）加密保存 Access Token 及可选会话 Cookie 并记录非敏感槽位元数据，支持逐槽位删除及卸载清理状态目录。": "Each account must authorize the plugin separately in its own ChatGPT Work. Browser mode isolates local profiles (sessions/cookies stay in the browser, no plaintext passwords); API mode encrypts Access Tokens and optional cookies via crypto_box (AES-256-GCM with cryptography, or stdlib Encrypt-then-MAC fallback) alongside non-sensitive slot metadata, with per-slot deletion and full cleanup on uninstall.",
      "查看当前网关地址": "View current gateway URL",
      "复制提示词": "Copy Prompt",
      "把步骤 1 生成的提示词发给你的 Claude Code / Codex，Agent 会先返回步骤清单，自动把本地通道、直连 API（或所选浏览器）、工作守则、传话子代理与触发 Skill 全部配好，最后给出发给 ChatGPT Work 的指令。": "Send the prompt from Step 1 to your Claude Code or Codex. The Agent will return a step plan, configure your local tunnel, Direct API (or chosen browser), guide, relay subagent, and trigger Skill automatically, and finally give you the instruction for ChatGPT Work.",
      "在登录窗口（直连 API 模式点「登录获取凭据」打开内置浏览器；浏览器模式用不带调试端口的登录窗口）里亲自粘贴本地 Agent 给出的指令，从 @ 列表选中 Plugin Creator 后发送并在同一窗口授权（多号池每个账号各做一次，插件名保持一致），测试连通后关闭窗口即可自动提取并填入 Access Token。": "In the login window (click 'Sign in for credentials' for Direct API, or use a normal window without a debug port for Browser mode), paste your local Agent's instruction, select Plugin Creator from the @ list, send it, and authorize in the same window (repeat per account for a multi-account pool with the same plugin name). Once connected, close the window to auto-extract and save your Access Token.",
      "测试连接": "Test Connection",
      "复制首句唤醒词": "Copy Wake-Up Prompt",
      "复制操作守则": "Copy Guide",
      "关闭向导": "Close Wizard",
      "版本与更新中心": "Version & Update Center",
      "服务启动时自动检查 GitHub 更新": "Automatically checks GitHub for updates on service startup",
      "GitHub 发布页": "GitHub Releases",
      "检查更新": "Check for Updates",
      "正在检查…": "Checking…",
      "一键升级": "Update Now",
      "正在升级…": "Updating…",
    };
    // Let Studio's existing language observer restore labels on EN → 中文.
    const i18n = window.DotWeb2PCI18n || window.WebAI2PCI18n;
    if (i18n?.ZH_TO_EN) Object.assign(i18n.ZH_TO_EN, EXTRA_ZH_TO_EN);

    const isEn = () => document.documentElement.dataset.lang === "en";
    const tr = zh => (isEn() ? (EXTRA_ZH_TO_EN[zh] || i18n?.ZH_TO_EN?.[zh] || zh) : zh);

    const FEATURE_I18N = {
      agent_instructions: {
        nameZh: "Astra 工作守则",
        nameEn: "Astra guidelines",
        descZh: "在 MCP 初始化和工具提示中提供精简工作守则。",
        descEn: "Provides concise agent guidelines during MCP initialization and tool prompts.",
      },
      vps_tunnel_shim: {
        nameZh: "VPS 隧道隔离",
        nameEn: "VPS tunnel isolation",
        descZh: "内置 /studio 隔离补丁；关闭提示不影响安全隔离。",
        descEn: "Built-in /studio isolation shim; turning off this hint does not weaken isolation.",
      },
      dot_usage_labeling: {
        nameZh: "Dot 用量归因",
        nameEn: "Dot usage attribution",
        descZh: "内置 ChatGPT Dot / GPT-6.3 Astra 客户端用量识别。",
        descEn: "Built-in usage attribution for ChatGPT Dot / GPT-6.3 Astra clients.",
      },
      l4_persist: {
        nameZh: "开发权限保持",
        nameEn: "Keep development permissions",
        descZh: "遵循本机 reset_l4_on_reboot 设置，不自动提升权限。",
        descEn: "Follows local reset_l4_on_reboot without elevating permissions automatically.",
      },
      browser_pack: {
        nameZh: "浏览器自检",
        nameEn: "Browser checks",
        descZh: "按本机浏览器扩展包配置提示使用 pc_browser_use。",
        descEn: "Prompts to use pc_browser_use based on your local browser pack setup.",
      },
      onmac_bridge: {
        nameZh: "Mac 工具链桥接",
        nameEn: "Mac toolchain bridge",
        descZh: "随附 onmac。在 Linux 虚拟机里使用时，可通过 SSH 调用宿主 Mac 的 Xcode、Flutter、Rust 等工具链；在真机上使用保持开启也不影响。",
        descEn: "Includes onmac. When running in a Linux VM, invokes Xcode, Flutter, Rust, and other toolchains on the host Mac over SSH; safe to leave enabled on a physical machine.",
      },
      onwin_bridge: {
        nameZh: "Windows 工具链桥接",
        nameEn: "Windows toolchain bridge",
        descZh: "随附 onwin。在 Linux 虚拟机里使用时，可通过 SSH 调用宿主 Windows 的 MSVC、.NET、PowerShell 等工具链；在真机上使用保持开启也不影响。",
        descEn: "Includes onwin. When running in a Linux VM, invokes MSVC, .NET, PowerShell, and other toolchains on the host Windows over SSH; safe to leave enabled on a physical machine.",
      },
    };

    function localizeFeature(item) {
      const en = isEn();
      const entry = FEATURE_I18N[item.id];
      if (!entry) {
        const name = item.name || item.id;
        return { name: tr(name), description: tr(item.description || "") };
      }
      const rawDesc = typeof item.description === "string" ? item.description : "";
      let desc = en ? entry.descEn : entry.descZh;
      if (item.id === "l4_persist") {
        if (rawDesc.includes("当前重启后重置 L4")) {
          desc += en ? " L4 currently resets on reboot." : " 当前重启后重置 L4。";
        } else if (rawDesc.includes("reset_l4_on_reboot=false")) {
          desc += en ? " Currently reset_l4_on_reboot=false." : " 当前 reset_l4_on_reboot=false。";
        }
      } else if (item.id === "browser_pack") {
        if (rawDesc.includes("本机已配置浏览器扩展包")) {
          desc += en ? " Browser pack is configured on this machine." : " 本机已配置浏览器扩展包。";
        } else if (rawDesc.includes("本机尚未配置浏览器扩展包")) {
          desc += en ? " Browser pack is not configured on this machine yet." : " 本机尚未配置浏览器扩展包。";
        }
      }
      return { name: en ? entry.nameEn : entry.nameZh, description: desc };
    }

    function groupLabel(builtin) {
      return isEn()
        ? (builtin ? "Built-in models" : "Custom models")
        : (builtin ? "内置模型" : "第三方自定义模型");
    }

    const jobs = new Map();
    let locked = true;
    let lockedReasonZh = "请先解锁";
    let modelState = null;
    let plugin = null;
    let currentHarness = "claude_code";
    let desiredHarness = null;
    let desiredHarnessSilent = false;
    let harnessSaving = false;
    let lastPluginRecoveryError = "";
    let prompt = "";
    let promptDraft = null;
    let lastPromptSource = null;
    let lastPromptStatusText = "";
    let workspaceEdited = !!value("dot-pb-workspace");
    const fieldErrorKeys = { vps: "", domain: "", pool: "", relay: "" };

    const DEFAULT_REC_BY_HARNESS = {
      claude_code: { model: "claude-opus-5-5", effort: "medium", label: "Claude Opus 5.5" },
      codex: { model: "gpt-6.2-sol", effort: "medium", label: "GPT 6.2 Sol" },
    };
    const EFFORT_LABELS = { low: "Low", medium: "Medium", high: "High", xhigh: "xHigh", max: "Max" };
    const efforts = ["low", "medium", "high", "xhigh", "max"];
    const validBrowsers = ["api", "builtin", "firefox", "chrome", "edge", "safari"];
    const effort = val => efforts.includes(val) ? val : "medium";
    const effortLabel = val => EFFORT_LABELS[effort(val)] || "Medium";
    const normalizeHarness = val => val === "codex" ? "codex" : "claude_code";
    const harnessLabel = h => normalizeHarness(h) === "codex" ? "Codex" : "Claude Code";

    function isHarnessSwitching() {
      if (harnessSaving) return true;
      if (desiredHarness === null) return false;
      if (!plugin) return true;
      return desiredHarness !== normalizeHarness(plugin.harness);
    }

    function getRecommended(h = currentHarness) {
      const key = normalizeHarness(h);
      const fallback = DEFAULT_REC_BY_HARNESS[key];
      const remote = modelState?.recommended_by_harness?.[key];
      if (remote && typeof remote.model === "string" && remote.model) {
        return {
          model: remote.model,
          effort: effort(remote.effort),
          label: typeof remote.label === "string" && remote.label ? remote.label : fallback.label,
        };
      }
      return fallback;
    }

    function context() {
      if (window.__cosmosStudioNav?.dotContext) return window.__cosmosStudioNav.dotContext();
      // The boot snapshot also supports embedding the panel without the main bundle.
      let boot = {};
      try { boot = JSON.parse($("studio-boot-data")?.textContent || "{}"); } catch (_) {}
      return {
        locked: !!boot.locked, local: boot.is_loopback !== false,
        workspace: boot.workspaces?.primary || boot.workspaces?.roots?.[0] || "",
        mcpUrl: boot.connection?.public_https_ready ? boot.connection.mcp_url : "",
      };
    }

    function notify(message, error = false) {
      const box = $("toast-banner");
      if (!box) return;
      clearTimeout(box._hideTimer);
      box.textContent = message;
      box.className = "toast-banner visible " + (error ? "err" : "ok");
      box.scrollTop = 0;
      box._hideTimer = setTimeout(() => { box.className = "toast-banner"; }, computeToastDuration(message, error));
    }

    async function api(signal, path, body, timeout = 15000) {
      const csrf = document.querySelector('meta[name="studio-csrf"]')?.content || "";
      if (locked || signal.aborted || context().locked) throw new Error("请先解锁 Studio");
      if (body && !csrf) throw new Error("会话校验信息缺失，请刷新页面");
      const headers = { Accept: "application/json", "X-Studio-CSRF": csrf };
      const request = new AbortController();
      const cancel = () => request.abort();
      signal.addEventListener("abort", cancel);
      const timer = setTimeout(cancel, timeout);
      const options = {
        method: body ? "POST" : "GET", headers, credentials: "same-origin",
        mode: "same-origin", cache: "no-store", redirect: "error", signal: request.signal,
      };
      if (body) {
        headers["Content-Type"] = "application/json";
        options.body = JSON.stringify(body);
      }
      try {
        let res;
        try {
          res = await fetch("/api/studio/" + path, options);
        } catch (_) {
          const message = request.signal.aborted ? "请求超时，请稍后重试" : "无法连接 Studio，请检查本地服务";
          throw Object.assign(new Error(message), { unavailable: true, status: 0 });
        }
        const data = await res.json().catch(() => null);
        if (signal.aborted) throw new Error("会话已关闭");
        if (data?.cancelled && path === "workspaces/pick_native") return data;
        if (data?.locked || data?.need_unlock || [401, 403].includes(res.status)) {
          throw Object.assign(new Error("请解锁 Studio 或刷新会话后重试"), { status: res.status });
        }
        if (!res.ok || !data || data.ok !== true) {
          const diagnostic = path === "connectivity-check" && res.ok && data?.overall_status;
          if (diagnostic) return data;
          const reason = data?.error || data?.message;
          const msg = formatApiErrorMessage(reason, { path, ok: res.ok, status: res.status });
          throw Object.assign(new Error(msg), {
            status: res.status,
            unavailable: [404, 405, 501].includes(res.status) || res.status >= 500 || (res.ok && !data),
          });
        }
        return data;
      } finally {
        signal.removeEventListener("abort", cancel);
        clearTimeout(timer);
      }
    }

    // One operation per resource. A lock invalidates outstanding replies and drafts.
    function controls() {
      function disable(selector, disabled) {
        all(selector).forEach(el => {
          const next = locked || disabled;
          if (el.disabled !== next) el.disabled = next;
        });
      }
      const switchingHarness = isHarnessSwitching();
      const relayBlocked = !modelState || (hasPlugin && !plugin) || jobs.has("models") || switchingHarness;
      disable("#dot-relay-model-select, #dot-relay-custom-input, #dot-relay-save-btn, #dot-relay-recommend-btn, [data-relay-effort]",
        relayBlocked);
      disable("#dot-plugin-master-toggle, #dot-plugin-sync-btn", !plugin || jobs.has("plugin"));
      disable("[data-dot-harness]", !plugin);
      disable("#dot-plugin-features-list input", !plugin?.enabled || jobs.has("plugin"));
      disable("#dot-pb-generate-btn", jobs.has("generate") || jobs.has("picker") || jobs.has("copy"));
      disable("#dot-pb-copy-btn", !prompt || jobs.has("copy") || jobs.has("generate"));
      disable("#ob-pick-folder-btn", jobs.has("picker") || jobs.has("generate"));
      disable("#dot-pb-test-btn", jobs.has("test"));
    }

    async function run(key, action, fail, done) {
      if (locked || jobs.has(key)) return;
      const job = new AbortController();
      jobs.set(key, job);
      controls();
      try {
        await action(job.signal);
      } catch (err) {
        if (!job.signal.aborted) fail(err.message || "操作失败，请重试");
      } finally {
        if (jobs.get(key) === job) {
          jobs.delete(key);
          controls();
          if (typeof done === "function") done();
        }
      }
    }

    const relay = {
      select: $("dot-relay-model-select"),
      badge: "dot-relay-status-badge",
      model: "inherit",
      level: "medium",
      effort: "medium",
      savedEffort: "medium",
    };

    function option(parent, id, label, title) {
      if (!parent) return;
      const el = document.createElement("option");
      el.value = id;
      el.textContent = label;
      el.title = title || id;
      parent.append(el);
    }

    const RELAY_CUSTOM = "__custom__";

    // The model the relay card would save: the typed ID when "Custom model ID…"
    // is selected, otherwise the selected option.
    function selectedRelayModel() {
      const choice = relay.select?.value || relay.model;
      return choice === RELAY_CUSTOM ? ($("dot-relay-custom-input")?.value || "").trim() : choice;
    }

    function updateRelayCustomField() {
      const field = $("dot-relay-custom-field");
      if (field) field.hidden = relay.select?.value !== RELAY_CUSTOM;
    }

    function relayModelLabel(id) {
      if (!id) return isEn() ? "Custom model ID" : "自定义模型 ID";
      if (id === "inherit") return isEn() ? "Inherit main model" : "跟随主模型";
      const cc = getRecommended("claude_code");
      if (id === cc.model) return cc.label;
      const cx = getRecommended("codex");
      if (id === cx.model) return cx.label;
      return modelState?.models?.find(m => m.id === id)?.label || id;
    }

    function relayBadge() {
      all("[data-relay-effort]").forEach(btn => {
        const active = btn.getAttribute("data-relay-effort") === relay.effort;
        btn.setAttribute("aria-pressed", String(active));
        btn.classList.toggle("active", active);
      });
      if (!modelState) return;
      const en = isEn();
      const format = (id, level) => relayModelLabel(id) + " · " + (level || (en ? "Default effort" : "默认强度"));
      const status = !modelState.relay?.configured ? tr("未配置") : format(relay.model, relay.level);
      put("dot-summary-relay", status);
      if (isHarnessSwitching()) {
        put(relay.badge, tr("正在切换开发环境…"));
        return;
      }
      const current = selectedRelayModel();
      const changed = current !== relay.model || relay.effort !== relay.savedEffort;
      put(relay.badge, changed ? (en ? "Unsaved: " : "待保存：") + format(current, relay.effort) : status);
    }

    function populateRelayOptions(keepSelection = false) {
      const select = relay.select;
      if (!select || !modelState) return;
      const en = isEn();
      const previous = select.value;
      const rows = new Map(modelState.models.map(m => [m.id, m]));
      const activeRec = getRecommended(currentHarness);
      const otherHarness = currentHarness === "codex" ? "claude_code" : "codex";
      const otherRec = getRecommended(otherHarness);

      select.replaceChildren();
      const ids = new Set();
      option(select, "inherit", en ? "Inherit main model (inherit)" : "跟随主模型 (inherit)");
      ids.add("inherit");

      option(select, activeRec.model, activeRec.label + (en ? " · Recommended" : " · 推荐"), activeRec.model);
      ids.add(activeRec.model);

      if (!ids.has(otherRec.model)) {
        option(select, otherRec.model, otherRec.label, otherRec.model);
        ids.add(otherRec.model);
      }
      for (const fallback of Object.values(DEFAULT_REC_BY_HARNESS)) {
        if (!ids.has(fallback.model)) {
          option(select, fallback.model, fallback.label, fallback.model);
          ids.add(fallback.model);
        }
      }

      const groups = new Map();
      for (const m of rows.values()) {
        if (ids.has(m.id)) continue;
        const groupKey = /^(builtin|built-in|official|claude|openai|codex)$/i.test(m.source) ? "builtin" : "custom";
        if (!groups.has(groupKey)) {
          const group = document.createElement("optgroup");
          group.dataset.dotModelGroup = groupKey;
          group.label = groupLabel(groupKey === "builtin");
          groups.set(groupKey, group);
          select.append(group);
        }
        option(groups.get(groupKey), m.id, m.label || m.id, m.description);
        ids.add(m.id);
      }
      if (relay.model && !ids.has(relay.model)) {
        option(select, relay.model, relay.model + (en ? " (current)" : "（当前）"));
        ids.add(relay.model);
      }
      option(select, RELAY_CUSTOM, en ? "Custom model ID…" : "自定义模型 ID…");
      ids.add(RELAY_CUSTOM);
      select.value = keepSelection && previous && ids.has(previous) ? previous : relay.model;
      updateRelayCustomField();
    }

    function updateRecommendUI() {
      const en = isEn();
      const rec = getRecommended(currentHarness);
      const text = rec.label + " · " + effortLabel(rec.effort);
      put("dot-relay-recommend-btn", (en ? "Apply recommended: " : "应用推荐：") + text);
      put("dot-harness-rec-hint", isHarnessSwitching()
        ? tr("正在切换开发环境…")
        : (en ? "Recommended relay model: " : "当前推荐传话模型：") + text);
    }

    function applyHarnessUI(h, { syncWizard = true, rerenderModels = true } = {}) {
      currentHarness = normalizeHarness(h);
      const label = harnessLabel(currentHarness);
      all("[data-dot-harness]").forEach(btn => {
        const active = normalizeHarness(btn.dataset.dotHarness) === currentHarness;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-checked", String(active));
        btn.setAttribute("aria-pressed", String(active));
      });
      if (!locked) {
        put("dot-harness-status-badge", isHarnessSwitching() ? tr("正在切换开发环境…") : label);
        put("dot-summary-harness", label);
      }
      if (syncWizard) {
        const wizardSelect = $("dot-pb-harness");
        if (wizardSelect && wizardSelect.value !== currentHarness) {
          wizardSelect.value = currentHarness;
          invalidatePrompt();
        }
      }
      updateRecommendUI();
      if (rerenderModels && modelState) {
        populateRelayOptions(true);
        relayBadge();
      }
      controls();
    }

    function renderModels(data, saved = false) {
      if (!Array.isArray(data?.models) || !data?.relay ||
          data.models.some(m => typeof m?.id !== "string" || !m.id)) {
        throw new Error("模型列表格式不正确");
      }
      modelState = data;
      relay.model = data.relay.relay_model || "inherit";
      relay.level = data.relay.relay_effort;
      relay.savedEffort = effort(relay.level);
      relay.effort = relay.savedEffort;
      updateRecommendUI();
      populateRelayOptions(!saved && !!relay.select?.value && relay.select.value !== relay.model);
      relayBadge();
      controls();
    }

    function models(save = false) {
      let refetchAfterConflict = false;
      run("models", async signal => {
        if (!save) {
          renderModels(await api(signal, "claude-models"), true);
          return;
        }
        if (isHarnessSwitching()) {
          throw new Error("开发环境还在切换，请等切换完成后再保存传话模型。");
        }
        const model = selectedRelayModel();
        if (!model) {
          throw new Error(relay.select?.value === RELAY_CUSTOM ? "请填写自定义传话模型 ID" : "请先选择模型");
        }
        const body = { relay_model: model, relay_effort: relay.effort };
        if (plugin?.harness) {
          body.harness = normalizeHarness(plugin.harness);
        }
        let response;
        try {
          response = await api(signal, "claude-models/relay", body);
        } catch (err) {
          if (err?.status === 409) {
            refetchAfterConflict = true;
            notify(err.message, true);
            return;
          }
          throw err;
        }
        const data = response.models && response.relay ? response : await api(signal, "claude-models");
        renderModels(data, true);
        notify(tr("已保存 Dot 传话模型"));
      }, message => {
        if (!save) {
          put(relay.badge, (isEn() ? "Could not load: " : "读取失败：") + message);
          put("dot-summary-relay", tr("读取失败"));
        } else {
          notify((isEn() ? "Could not confirm model settings: " : "未能确认模型设置：") + message, true);
        }
      }, () => {
        if (refetchAfterConflict) {
          models(false);
          if (hasPlugin) updatePlugin();
        }
      });
    }

    relay.select?.addEventListener("change", () => {
      updateRelayCustomField();
      if (!modelState || isHarnessSwitching()) return;
      if (relay.select.value === RELAY_CUSTOM) $("dot-relay-custom-input")?.focus({ preventScroll: true });
      relayBadge();
    });
    on("dot-relay-custom-input", "input", () => {
      if (!modelState || isHarnessSwitching()) return;
      relayBadge();
    });
    all("[data-relay-effort]").forEach(btn => btn.addEventListener("click", () => {
      if (!modelState || isHarnessSwitching()) return;
      relay.effort = effort(btn.getAttribute("data-relay-effort"));
      relayBadge();
    }));
    on("dot-relay-save-btn", "click", () => {
      if (!modelState || isHarnessSwitching() || (hasPlugin && !plugin) || jobs.has("models")) return;
      models(true);
    });
    on("dot-relay-recommend-btn", "click", () => {
      if (!modelState || !relay.select || jobs.has("models") || isHarnessSwitching() || (hasPlugin && !plugin)) return;
      const rec = getRecommended(currentHarness);
      relay.select.value = rec.model;
      updateRelayCustomField();
      relay.effort = effort(rec.effort);
      relayBadge();
      models(true);
    });

    function syncAriaLabels() {
      const setAttr = (el, attr, val) => {
        if (el && el.getAttribute(attr) !== val) el.setAttribute(attr, val);
      };
      setAttr($("dot-plugin-master-toggle"), "aria-label", tr("启用 Dot Astra Agent 优化插件"));
      setAttr($("dot-plugin-features-list"), "aria-label", tr("内置优化"));
      setAttr(output, "aria-label", tr("生成的 Agent 部署提示词"));
      setAttr($("mcp-url-box"), "title", tr("点击复制连接地址"));
    }

    const kitRecoveryNotice = document.createElement("div");
    kitRecoveryNotice.id = "dot-plugin-recovery-notice";
    kitRecoveryNotice.className = "kit-recovery-notice";
    kitRecoveryNotice.setAttribute("role", "alert");
    kitRecoveryNotice.hidden = true;
    $("dot-plugin-kit-status")?.after(kitRecoveryNotice);

    function renderKitRecoveryNotice() {
      const text = formatKitRecoveryNotice(
        locked ? null : plugin,
        locked ? "" : lastPluginRecoveryError,
        isEn() ? "en" : "zh"
      );
      if (kitRecoveryNotice.textContent !== text) kitRecoveryNotice.textContent = text;
      kitRecoveryNotice.hidden = !text;
    }

    function renderWizardHarnessHint() {
      const effectiveHarness = desiredHarness !== null
        ? desiredHarness
        : normalizeHarness(plugin?.harness || currentHarness);
      put(
        "dot-pb-harness-hint",
        formatWizardHarnessHint(locked ? null : plugin, effectiveHarness, isEn() ? "en" : "zh")
      );
    }

    function renderKitStatus() {
      if (locked || !plugin) {
        put("dot-plugin-kit-status", "");
        renderKitRecoveryNotice();
        renderWizardHarnessHint();
        return;
      }
      const effectiveHarness = desiredHarness !== null
        ? desiredHarness
        : normalizeHarness(plugin.harness || currentHarness);
      put("dot-plugin-kit-status", formatKitStatus(plugin, effectiveHarness, isEn() ? "en" : "zh"));
      renderKitRecoveryNotice();
      renderWizardHarnessHint();
    }

    function renderPlugin(data) {
      if (typeof data?.enabled !== "boolean" || !Array.isArray(data.features) ||
          data.features.some(f => typeof f?.id !== "string" || !f.id)) {
        throw new Error("插件状态格式不正确");
      }
      plugin = data;
      const effectiveHarness = desiredHarness !== null
        ? desiredHarness
        : (data.harness ? normalizeHarness(data.harness) : currentHarness);
      applyHarnessUI(effectiveHarness, {
        syncWizard: desiredHarness === null && !!data.harness,
        rerenderModels: true,
      });
      const master = $("dot-plugin-master-toggle");
      const list = $("dot-plugin-features-list");
      if (master && master.checked !== data.enabled) master.checked = data.enabled;

      const existingRows = list ? Array.from(list.children) : [];
      const canPatchInPlace = !!list &&
        existingRows.length === data.features.length &&
        data.features.every((item, idx) => existingRows[idx]?.dataset?.featureId === item.id);

      let count = 0;
      if (canPatchInPlace) {
        for (let i = 0; i < data.features.length; i++) {
          const item = data.features[i];
          const enabled = item.enabled ?? item.default ?? true;
          if (enabled) count++;
          const row = existingRows[i];
          const localized = localizeFeature(item);
          const title = row.querySelector("strong");
          const note = row.querySelector("p");
          const toggle = row.querySelector('input[type="checkbox"]');
          if (title && title.textContent !== localized.name) title.textContent = localized.name;
          if (note && note.textContent !== localized.description) note.textContent = localized.description;
          if (toggle) {
            if (toggle.getAttribute("aria-label") !== localized.name) {
              toggle.setAttribute("aria-label", localized.name);
            }
            if (toggle.checked !== enabled) toggle.checked = enabled;
          }
        }
      } else {
        const focus = document.activeElement?.dataset?.featureId;
        list?.replaceChildren();
        for (const item of data.features) {
          const enabled = item.enabled ?? item.default ?? true;
          if (enabled) count++;
          if (!list) continue;
          const localized = localizeFeature(item);
          const row = document.createElement("label");
          row.className = "dot-plugin-feature lg-glass";
          row.dataset.featureId = item.id;
          const caption = document.createElement("div");
          const title = document.createElement("strong");
          title.textContent = localized.name;
          const note = document.createElement("p");
          note.textContent = localized.description;
          caption.append(title, note);
          const toggle = document.createElement("input");
          toggle.type = "checkbox";
          toggle.className = "apple-switch";
          toggle.dataset.featureId = item.id;
          toggle.setAttribute("role", "switch");
          toggle.setAttribute("aria-label", localized.name);
          toggle.checked = enabled;
          toggle.addEventListener("change", () => updatePlugin({ features: { [item.id]: toggle.checked } }));
          row.append(caption, toggle);
          list.append(row);
          if (item.id === focus && data.enabled) toggle.focus({ preventScroll: true });
        }
      }

      syncAriaLabels();
      renderKitStatus();
      const featureCount = data.features.length;
      put(
        "dot-plugin-desc",
        isEn()
          ? "Enabled by default. Adjust each of the " + featureCount + " built-in optimizations, then sync to this machine."
          : "插件默认开启。可分别调整 " + featureCount + " 项内置优化，再同步到本机。"
      );
      const summary = data.enabled
        ? (isEn() ? "Enabled " + count + "/" + data.features.length : "已启用 " + count + "/" + data.features.length)
        : tr("已暂停");
      put("dot-plugin-status-pill", summary + (data.version ? " · v" + String(data.version).replace(/^v/i, "") : ""));
      put("dot-summary-plugin", summary);
      controls();
    }

    function drainDesiredHarness() {
      if (locked || !plugin || desiredHarness === null || jobs.has("plugin")) return;
      const serverHarness = normalizeHarness(plugin.harness);
      if (desiredHarness !== serverHarness) {
        updatePlugin({ harness: desiredHarness }, { silent: desiredHarnessSilent });
      } else {
        desiredHarness = null;
        harnessSaving = false;
        renderPlugin(plugin);
      }
    }

    function requestHarness(next, { silent = false, syncWizard = true } = {}) {
      const target = normalizeHarness(next);
      desiredHarness = target;
      desiredHarnessSilent = silent;
      applyHarnessUI(target, { syncWizard, rerenderModels: true });
      renderKitStatus();
      if (locked) return;
      if (jobs.has("plugin")) return;
      if (!plugin) return;
      if (normalizeHarness(plugin.harness) === target) {
        desiredHarness = null;
        harnessSaving = false;
        applyHarnessUI(target, { syncWizard: false, rerenderModels: true });
        renderKitStatus();
        return;
      }
      updatePlugin({ harness: target }, { silent });
    }

    function updatePlugin(patch, { silent = false } = {}) {
      const isHarnessPatch = !!(patch && Object.prototype.hasOwnProperty.call(patch, "harness"));
      const isSyncAction = patch?.action === "sync_kit";
      let refetchAfterSyncError = false;
      if (isHarnessPatch && !locked && !jobs.has("plugin")) {
        harnessSaving = true;
      }
      run("plugin", async signal => {
        if (isHarnessPatch) harnessSaving = true;
        let response;
        try {
          response = await api(signal, "dot-plugin", patch);
        } catch (err) {
          // Any rejected save (switches and features too, e.g. a 409 because the
          // config changed on disk) may leave the page out of date: re-read it.
          if (patch && (err?.status === 400 || err?.status === 409 || err?.status === 500)) {
            refetchAfterSyncError = true;
          }
          if ((isSyncAction || isHarnessPatch) && isPluginRecoveryError(err?.status, err?.message)) {
            lastPluginRecoveryError = err.message;
          }
          throw err;
        }
        const data = patch && !response.features ? await api(signal, "dot-plugin") : response;
        if (desiredHarness !== null && data.harness && normalizeHarness(data.harness) === desiredHarness) {
          desiredHarness = null;
        }
        if (isHarnessPatch) harnessSaving = false;
        const rawSkipped = response?.sync?.skipped || data?.sync?.skipped;
        const syncSkipped = typeof rawSkipped === "string" ? rawSkipped.trim() : "";
        // Once fresh plugin state arrives, backend kit_recovery is authoritative.
        lastPluginRecoveryError = "";
        renderPlugin(data);
        if (patch) {
          if (syncSkipped && (!isHarnessPatch || desiredHarness === null)) {
            notify(formatSyncSkippedToast(syncSkipped, isEn() ? "en" : "zh"), true);
          } else if (!silent) {
            if (patch.action) {
              const backupDir = response?.sync?.backup_dir || data?.sync?.backup_dir;
              const installedNote = formatInstalledSyncNote(response, isEn());
              if (typeof backupDir === "string" && backupDir.trim() && !containsSecret(backupDir)) {
                notify(tr("已同步 Dot 工具包") +
                  (isEn() ? " (backup: " + backupDir.trim() + ")" : "（已备份至：" + backupDir.trim() + "）") + installedNote);
              } else {
                notify(tr("已同步 Dot 工具包") + installedNote);
              }
            } else if (patch.harness && Object.keys(patch).length === 1) {
              if (desiredHarness === null) {
                notify(tr("已切换开发环境") + formatInstalledSyncNote(response, isEn()));
              }
            } else {
              notify(tr("已保存 Dot 插件设置"));
            }
          }
        }
      }, message => {
        desiredHarness = null;
        harnessSaving = false;
        if (plugin) {
          renderPlugin(plugin);
          notify((isEn() ? "Could not confirm plugin settings: " : "无法确认插件设置：") + message, true);
        } else {
          put("dot-plugin-status-pill", (isEn() ? "Could not load: " : "读取失败：") + message);
          put("dot-summary-plugin", tr("读取失败"));
          put("dot-harness-status-badge", tr("读取失败"));
          put("dot-summary-harness", tr("读取失败"));
        }
      }, () => {
        if (isHarnessPatch) harnessSaving = false;
        if (refetchAfterSyncError && !locked && desiredHarness === null) {
          updatePlugin();
          return;
        }
        drainDesiredHarness();
        controls();
      });
    }
    on("dot-plugin-master-toggle", "change", e => updatePlugin({ enabled: e.target.checked }));
    on("dot-plugin-sync-btn", "click", () => updatePlugin({ action: "sync_kit" }));
    all("[data-dot-harness]").forEach(btn => btn.addEventListener("click", () => {
      if (locked || !plugin) return;
      const next = normalizeHarness(btn.dataset.dotHarness);
      if (next === currentHarness && desiredHarness === null && normalizeHarness(plugin.harness) === next) return;
      requestHarness(next, { silent: false, syncWizard: true });
    }));

    const promptStatus = document.createElement("div");
    promptStatus.id = "dot-pb-source";
    promptStatus.className = "setting-row-sub";
    promptStatus.setAttribute("role", "status");
    promptStatus.hidden = true;
    output?.before(promptStatus);

    const FIELD_ERROR_IDS = {
      vps: ["dot-pb-vps-host", "dot-pb-vps-error"],
      domain: ["dot-pb-domain", "dot-pb-domain-error"],
      pool: ["dot-pb-pool-count", "dot-pb-pool-error"],
      relay: ["dot-pb-relay-custom", "dot-pb-relay-error"],
    };

    function setFieldError(key, zhMessage = "") {
      const [inputId, errorId] = FIELD_ERROR_IDS[key] || FIELD_ERROR_IDS.domain;
      const input = $(inputId);
      const errEl = $(errorId);
      fieldErrorKeys[key] = zhMessage;
      if (input) {
        if (zhMessage) {
          input.setAttribute("aria-invalid", "true");
          input.setAttribute("aria-describedby", errorId);
        } else {
          input.removeAttribute("aria-invalid");
          input.removeAttribute("aria-describedby");
        }
      }
      if (errEl) {
        errEl.textContent = zhMessage ? tr(zhMessage) : "";
        errEl.hidden = !zhMessage;
      }
    }

    function setPrompt(text, message = "", sourceMeta = null) {
      prompt = text;
      if (!text) promptDraft = null;
      lastPromptSource = sourceMeta;
      lastPromptStatusText = sourceMeta ? "" : message;
      const shown = sourceMeta ? formatPromptSource(sourceMeta) : (message ? tr(message) : "");
      promptStatus.textContent = shown;
      promptStatus.hidden = !shown;
      if (output) {
        if ("value" in output) output.value = text;
        else output.textContent = text;
      }
      controls();
    }

    function updateNetworkHint() {
      const hasVps = !!$("dot-pb-has-vps")?.checked;
      const hasDomain = !!$("dot-pb-has-domain")?.checked;
      let text;
      if (hasVps && hasDomain) {
        text = "有 VPS + 有域名：走 VPS 反向隧道 / Caddy 自动 HTTPS 固定域名（最稳）。";
      } else if (hasVps) {
        const vpsRaw = value("dot-pb-vps-host");
        if (!vpsRaw) {
          text = "只有 VPS：填主机名时走 VPS 反向隧道 / Caddy 自动 HTTPS；填裸 IP 时 Agent 会自动配 sslip.io / nip.io + Caddy HTTPS，或回退内置免费网关。";
        } else {
          const vpsInfo = classifyVpsInput(vpsRaw);
          if (vpsInfo.kind === "hostname") {
            text = "有 VPS + 有域名：走 VPS 反向隧道 / Caddy 自动 HTTPS 固定域名（最稳）。";
          } else {
            text = "只有 VPS 无域名：裸 IP 无法直接签发标准 HTTPS 证书，Agent 会自动配 sslip.io / nip.io + Caddy HTTPS，或回退内置免费网关。";
          }
        }
      } else if (hasDomain) {
        text = "只有域名无 VPS：完全可用！Agent 会用 Cloudflare Tunnel 把你的域名免费绑到本机，零 VPS 固定 HTTPS。";
      } else {
        text = "无 VPS 无域名：完全可用！Agent 会直接启用内置免登录 OpenSSH 网关（srv.us）或免费 Cloudflare Workers 固定网关。";
      }
      put("dot-pb-network-hint", tr(text));
    }

    function updateBrowserHint() {
      const browser = value("dot-pb-browser") || "api";
      const hint = browser === "api"
        ? "直连 API（免浏览器）：在内置浏览器登录并授权 MCP，关闭窗口自动提取 Access Token，日常免开浏览器、免反复过 Cloudflare。"
        : browser === "builtin"
          ? "内置浏览器（Firefox ESR）：一键下载并校验安装，完全独立隔离，不依赖本机浏览器。"
          : browser === "safari"
            ? "Safari 提示：macOS 需在 Safari 开启「允许来自 Apple 事件的 JavaScript」，也可回退到直连 API、内置浏览器或独立 Firefox / Chrome profile。"
            : "用于自动化操作 ChatGPT Dot 网页端。";
      put("dot-pb-browser-hint", tr(hint));
    }

    function bindField(key, id, toggleId = "dot-pb-has-" + key) {
      const toggle = $(toggleId);
      const input = $(id);
      const field = input?.closest("[data-pb-field]") || input;
      if (!toggle || !field) return;
      let animation;
      function change(animate) {
        const show = toggle.checked;
        toggle.setAttribute("aria-expanded", String(show));
        input.disabled = !show;
        if (!show) setFieldError(key, "");
        if (key === "vps" || key === "domain") updateNetworkHint();
        animation?.cancel();
        if (!animate || !field.animate || window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
          field.hidden = !show;
          return;
        }
        field.hidden = false;
        animation = field.animate([
          { opacity: 0, height: "0px", overflow: "hidden" },
          { opacity: 1, height: field.scrollHeight + "px", overflow: "hidden" },
        ], { duration: 185, direction: show ? "normal" : "reverse", easing: "ease-out" });
        animation.onfinish = () => { field.hidden = !toggle.checked; };
      }
      toggle.addEventListener("change", () => change(true));
      change(false);
    }
    bindField("vps", "dot-pb-vps-host");
    bindField("domain", "dot-pb-domain");
    bindField("pool", "dot-pb-pool-count", "dot-pb-use-pool");
    updateNetworkHint();
    updateBrowserHint();
    updateRelayField();

    all('input[id^="dot-pb-"], select[id^="dot-pb-"]').forEach(field => {
      function edited() {
        if (field.id === "dot-pb-workspace") workspaceEdited = true;
        if (field.id === "dot-pb-vps-host") {
          if (fieldErrorKeys.vps) setFieldError("vps", "");
          updateNetworkHint();
        }
        if (field.id === "dot-pb-domain" && fieldErrorKeys.domain) setFieldError("domain", "");
        if (field.id === "dot-pb-pool-count" && fieldErrorKeys.pool) setFieldError("pool", "");
        if (field.id === "dot-pb-browser") updateBrowserHint();
        if (field.id === "dot-pb-relay" || field.id === "dot-pb-relay-custom") {
          if (fieldErrorKeys.relay) setFieldError("relay", "");
          updateRelayField();
        }
        if (field.id === "dot-pb-harness") {
          const next = normalizeHarness(field.value);
          if (next !== currentHarness || (desiredHarness !== next && (!plugin || normalizeHarness(plugin.harness) !== next))) {
            requestHarness(next, { silent: true, syncWizard: false });
          }
        }
        invalidatePrompt();
      }
      field.addEventListener("input", edited);
      field.addEventListener("change", edited);
    });

    on("ob-pick-folder-btn", "click", () => {
      const input = $("dot-pb-workspace");
      if (!input) return;
      run("picker", async signal => {
        // Picking a path for the guide must not grant Studio access to it.
        const data = await api(signal, "workspaces/pick_native", {
          add_immediately: false, title: "选择提示词中的工作目录",
        }, 120000);
        if (data.cancelled || !data.path) return;
        input.value = data.path;
        input.dispatchEvent(new Event("input"));
      }, message => notify((isEn() ? "Could not pick folder, please enter it manually: " : "未能选择目录，请手动填写：") + message, true));
    });

    function parsePoolCount() {
      if (!$("dot-pb-use-pool")?.checked) return 0;
      const raw = value("dot-pb-pool-count");
      if (!/^\d+$/.test(raw)) return NaN;
      return Number.parseInt(raw, 10);
    }

    // Wizard relay choice: "recommended" (per harness), "inherit" (follow the
    // main conversation's model) or a custom model ID typed by the user.
    const RELAY_MODEL_ID = /^[a-zA-Z0-9][a-zA-Z0-9_.+:/@[\]~-]{0,255}$/;

    function wizardRelayModel() {
      const choice = value("dot-pb-relay") || "recommended";
      if (choice === "custom") return value("dot-pb-relay-custom");
      return choice === "inherit" ? "inherit" : "recommended";
    }

    function wizardRelayError() {
      if ((value("dot-pb-relay") || "recommended") !== "custom") return "";
      const id = value("dot-pb-relay-custom");
      if (!id) return "请填写自定义传话模型 ID";
      if (!RELAY_MODEL_ID.test(id) || id.includes("://") || /:[^/]*@/.test(id)) {
        return "模型 ID 格式无效，只填模型 ID，例如 claude-sonnet-5-5";
      }
      return "";
    }

    function updateRelayField() {
      const field = $("dot-pb-relay-field");
      if (field) field.hidden = (value("dot-pb-relay") || "recommended") !== "custom";
    }

    function form(ctx) {
      const vps = !!$("dot-pb-has-vps")?.checked;
      const domain = !!$("dot-pb-has-domain")?.checked;
      const gw = extractGatewayFlags(ctx.mcpUrl || "");
      const browserRaw = value("dot-pb-browser");
      const browser = validBrowsers.includes(browserRaw) ? browserRaw : "api";
      const usePool = !!$("dot-pb-use-pool")?.checked;
      const poolCount = parsePoolCount();
      return {
        has_vps: vps,
        vps_host: vps ? value("dot-pb-vps-host") : "",
        has_domain: domain,
        domain: domain ? value("dot-pb-domain") : "",
        harness: normalizeHarness(value("dot-pb-harness") || currentHarness),
        browser,
        workspace_dir: value("dot-pb-workspace"),
        mcp_url: gw.mcp_url,
        gateway_private: gw.gateway_private,
        gateway_readonly: gw.gateway_readonly,
        use_pat: !!$("dot-pb-use-pat")?.checked,
        pool_accounts: usePool && Number.isInteger(poolCount) ? poolCount : 0,
        relay_model: wizardRelayModel(),
        relay_effort: "medium",
      };
    }

    function invalidatePrompt(message = "配置已变化，请重新生成提示词。") {
      if (!promptDraft) return;
      // An edit invalidates pending responses too, even if the user changes A → B → A.
      for (const key of ["generate", "copy"]) {
        jobs.get(key)?.abort();
        jobs.delete(key);
      }
      setPrompt("", message);
      notify(tr(message), true);
    }

    function checkDraft(ctx = context()) {
      if (!promptDraft) return false;
      // Two different private paths can both map to an empty public mcp_url.
      // Keep private paths in memory only, out of the request and the visible hint.
      if (promptDraft.gateway !== (ctx.mcpUrl || "")) {
        invalidatePrompt("活动网关已变化，请重新生成提示词。");
      } else if (ctx.locked || ctx.local === false ||
                 JSON.stringify(promptDraft.body) !== JSON.stringify(form(ctx))) {
        invalidatePrompt();
      }
      return !!promptDraft;
    }

    function formatPromptSource(meta) {
      const en = isEn();
      const baseEntry = SOURCE_LABELS[meta.source];
      const parts = [baseEntry ? (en ? baseEntry.en : baseEntry.zh) : ""];
      if (meta.mcpUrl && !containsSecret(meta.mcpUrl) &&
          (meta.source === "domain" || meta.source === "vps_host" || meta.source === "vps_sslip" || meta.source === "mcp_url")) {
        parts.push(meta.mcpUrl);
      }
      if (meta.readonly) parts.push(en ? "Read-only endpoint" : "只读端点");
      if (meta.networkStrategy && !containsSecret(meta.networkStrategy)) {
        const stratEntry = STRATEGY_LABELS[meta.networkStrategy];
        parts.push(stratEntry ? (en ? stratEntry.en : stratEntry.zh) : meta.networkStrategy);
      }
      return parts.filter(Boolean).join(" · ");
    }

    on("dot-pb-generate-btn", "click", () => {
      if (!output) return;
      const hasVps = !!$("dot-pb-has-vps")?.checked;
      const hasDomain = !!$("dot-pb-has-domain")?.checked;
      const vpsVal = value("dot-pb-vps-host");
      const domainVal = value("dot-pb-domain");
      let vpsError = "";
      if (hasVps) {
        if (!vpsVal) {
          vpsError = "请填写服务器 IP 或主机名";
        } else {
          const vpsInfo = classifyVpsInput(vpsVal);
          if (vpsInfo.code === "ipv4_mapped" || vpsInfo.code === "loopback") {
            vpsError = vpsInfo.error;
          }
        }
      }
      const domainError = hasDomain && !domainVal ? "请填写域名" : "";
      const usePool = !!$("dot-pb-use-pool")?.checked;
      const poolCount = parsePoolCount();
      const poolError = usePool && (!Number.isInteger(poolCount) || poolCount < 2 || poolCount > 10)
        ? "账号数量请填写 2 到 10 之间的整数"
        : "";
      const relayError = wizardRelayError();
      setFieldError("vps", vpsError);
      setFieldError("domain", domainError);
      setFieldError("pool", poolError);
      setFieldError("relay", relayError);
      if (vpsError || domainError || poolError || relayError) {
        const firstInvalid = vpsError
          ? $("dot-pb-vps-host")
          : (domainError ? $("dot-pb-domain")
            : (poolError ? $("dot-pb-pool-count") : $("dot-pb-relay-custom")));
        firstInvalid?.focus({ preventScroll: true });
        const errCount = [vpsError, domainError, poolError, relayError].filter(Boolean).length;
        const toastMsg = errCount > 1
          ? "请先补充勾选的资源信息"
          : (vpsError || domainError || poolError || relayError);
        notify(tr(toastMsg), true);
        return;
      }
      run("generate", async signal => {
        setPrompt("", "正在生成提示词…");
        const ctx = context();
        const body = form(ctx);
        promptDraft = { body, gateway: ctx.mcpUrl || "" };
        const data = await api(signal, "dot-prompt-builder", body);
        if (signal.aborted || !checkDraft()) return;
        if (typeof data.prompt !== "string" || !data.prompt.trim()) throw new Error("服务未返回提示词");
        if (containsSecret(data.prompt)) throw new Error("响应疑似含密钥，已阻止显示和复制");
        const meta = verifyPromptResponse(data, body);
        setPrompt(data.prompt, "", meta);
        notify(tr("提示词已生成，请复制发给本地 Agent"));
      }, message => {
        setPrompt("", message);
        notify((isEn() ? "Generation failed: " : "生成失败：") + tr(message), true);
      });
    });

    on("dot-pb-copy-btn", "click", () => {
      if (!output || !prompt || !checkDraft()) return;
      run("copy", async signal => {
        if (navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(prompt);
        } else {
          const area = document.createElement("textarea");
          area.value = prompt;
          area.style.cssText = "position:fixed;left:-10000px;top:0";
          document.body.append(area);
          try {
            area.select();
            if (!document.execCommand("copy")) throw new Error();
          } finally { area.remove(); }
        }
        if (!signal.aborted) notify(tr("提示词已复制"));
      }, () => notify(tr("未获得剪贴板权限，请手动复制提示词"), true));
    });

    function result(kind, text) {
      const box = $("dot-pb-test-result");
      if (!box) return;
      box.dataset.status = kind;
      for (const status of ["checking", "ok", "warn", "error"]) {
        box.classList.toggle("is-" + status, status === kind);
      }
      box.textContent = text;
    }

    on("dot-pb-test-btn", "click", () => {
      const start = performance.now();
      const elapsed = () => Math.round(performance.now() - start) + " ms";
      run("test", async signal => {
        result("checking", tr("正在检查 Studio 和网关…"));
        let data;
        try {
          data = await api(signal, "connectivity-check", {}, 30000);
        } catch (err) {
          if (!err.unavailable || signal.aborted) throw err;
          await api(signal, "state");
          result("warn", "Studio 在线 · " + elapsed() + "。诊断接口不可用，尚未验证网关和插件。");
          return;
        }
        const status = data.overall_status || data.status || (data.connected === false ? "error" : "ok");
        const ok = ["ok", "online", "connected", "success"].includes(status);
        const summary = data.summary_zh || data.summary || data.message;
        const msg = ok ? "连接检查通过" : status === "warn" ? "连接需检查" : "连接异常";
        const ms = data.duration_ms ?? data.latency_ms;
        const timing = Number.isFinite(ms) && ms >= 0 ? Math.round(ms) + " ms" : elapsed();
        result(ok ? "ok" : status === "warn" ? "warn" : "error", msg + " · " + timing +
          (typeof summary === "string" && summary && !containsSecret(summary) ? "。 " + summary : ""));
      }, message => result("error", "检查失败 · " + elapsed() + "。 " + message));
    });

    function loadMissing() {
      if (hasModels && !modelState) models(false);
      if (hasPlugin && !plugin) updatePlugin();
    }

    const tab = document.querySelector('[data-settings-tab="claude-dot"]');
    tab?.addEventListener("click", loadMissing);
    all("#dot-summary-open-btn, [data-open-claude-dot]").forEach(button => {
      button.addEventListener("click", () => {
        if (locked) return;
        if (window.__cosmosStudioNav?.openSettings) window.__cosmosStudioNav.openSettings("claude-dot");
        else tab?.click();
        tab?.focus({ preventScroll: true });
        loadMissing();
      });
    });

    function renderLockedBadges() {
      const reason = tr(lockedReasonZh);
      put(relay.badge, reason);
      put("dot-plugin-kit-status", "");
      renderKitRecoveryNotice();
      for (const id of [
        "dot-plugin-status-pill",
        "dot-harness-status-badge",
        "dot-summary-harness",
        "dot-summary-relay",
        "dot-summary-plugin",
      ]) {
        put(id, reason);
      }
    }

    function syncSession() {
      const ctx = context();
      const workspace = $("dot-pb-workspace");
      if (ctx.locked || ctx.local === false) {
        lockedReasonZh = ctx.locked ? "请先解锁" : "仅限本机控制台";
        locked = true;
        desiredHarness = null;
        harnessSaving = false;
        lastPluginRecoveryError = "";
        jobs.forEach(job => job.abort());
        jobs.clear();
        modelState = plugin = null;
        relay.select?.replaceChildren();
        $("dot-plugin-features-list")?.replaceChildren();
        renderLockedBadges();
        renderWizardHarnessHint();
        all('input[id^="dot-pb-"][type="text"]').forEach(el => { el.value = ""; });
        setFieldError("vps", "");
        setFieldError("domain", "");
        setFieldError("pool", "");
        workspaceEdited = false;
        setPrompt("");
        result("", ctx.locked ? "" : tr("请在本机控制台生成提示词和测试连接。"));
        return;
      }
      if (!workspaceEdited && workspace && workspace.value !== (ctx.workspace || "")) {
        workspace.value = ctx.workspace || "";
      }
      checkDraft(ctx);
      if (locked) {
        locked = false;
        controls();
        loadMissing();
      }
    }
    document.addEventListener("dot:studio-state", syncSession);
    // Lightweight polls and gateway-tab clicks refresh the URL without a full state event.
    // Observe that one node as a signal; dotContext, not the displayed text, is authoritative.
    const gatewayBox = $("mcp-url-box");
    if (output && gatewayBox && typeof MutationObserver === "function") {
      new MutationObserver(() => checkDraft()).observe(gatewayBox, {
        childList: true, characterData: true, subtree: true,
      });
    }

    let lastLang = isEn() ? "en" : "zh";
    function syncLanguageUI() {
      const nextLang = isEn() ? "en" : "zh";
      if (nextLang === lastLang) return;
      lastLang = nextLang;
      syncAriaLabels();
      updateNetworkHint();
      updateBrowserHint();
      updateRecommendUI();
      if (modelState) {
        populateRelayOptions(true);
        relayBadge();
      } else {
        all("optgroup[data-dot-model-group]").forEach(group => {
          group.label = groupLabel(group.dataset.dotModelGroup === "builtin");
        });
      }
      if (plugin) {
        renderPlugin(plugin);
      } else if (locked) {
        renderLockedBadges();
        renderWizardHarnessHint();
      } else {
        renderWizardHarnessHint();
      }
      if (lastPromptSource) {
        promptStatus.textContent = formatPromptSource(lastPromptSource);
        promptStatus.hidden = !promptStatus.textContent;
      } else if (lastPromptStatusText) {
        promptStatus.textContent = tr(lastPromptStatusText);
        promptStatus.hidden = !promptStatus.textContent;
      }
      if (fieldErrorKeys.vps) setFieldError("vps", fieldErrorKeys.vps);
      if (fieldErrorKeys.domain) setFieldError("domain", fieldErrorKeys.domain);
      if (fieldErrorKeys.pool) setFieldError("pool", fieldErrorKeys.pool);
    }
    on("lang-toggle-btn", "click", () => queueMicrotask(syncLanguageUI));
    if (typeof MutationObserver === "function") {
      new MutationObserver(syncLanguageUI).observe(document.documentElement, {
        attributes: true, attributeFilter: ["data-lang"],
      });
    }
    syncAriaLabels();
    syncSession();
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init, { once: true });
    else init();
  }
})();
