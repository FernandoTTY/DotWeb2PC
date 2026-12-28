"""Multi-account pool management and automatic quota-limit failover for Dot.

Security model:
- Never stores plaintext passwords, cookies, or session tokens.
- Each slot tracks only an isolated browser profile directory, debug port,
  priority, and cooldown metadata.
- State is persisted under <state_dir>/dot_account_pool.json using cross-process
  file locking and atomic file replacement.
- A Firefox / builtin slot with no Dot page URL gets it from a private copy of
  its closed profile's places.sqlite; only chatgpt.com/dots/ URLs are queried.
"""
from __future__ import annotations

import base64
import contextlib
from collections.abc import Iterator
import copy
import functools
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit
import uuid

from cosmos_mcp.core.config import resolve_state_root
from cosmos_mcp.core.crypto_box import (
    _atomic_write_secret_bytes,
    seal_secret_value,
    secret_vault_json_path,
    unseal_secret_value,
)
from cosmos_mcp.core.dot_api_client import (
    DotApiError,
    decode_jwt_payload,
    list_dots,
    merge_cookie_headers,
    parse_session_credential_input,
    pick_default_dot,
    redact_sensitive,
    refresh_session_token,
)
from cosmos_mcp.core.fs_tx import atomic_write_json, get_file_lock

_POOL_FILENAME = "dot_account_pool.json"
_SCHEMA_VERSION = 1

_VALID_BROWSERS = ("builtin", "firefox", "chrome", "edge", "safari", "api")
_VALID_AUTH_BROWSERS = ("builtin", "firefox", "chrome", "edge")
_DEFAULT_BROWSER = "builtin"
_VALID_STATUSES = ("active", "ready", "cooldown", "disabled")

_MIN_PORT = 1024
_MAX_PORT = 65535
_DEFAULT_START_PORT = 9333

_DEFAULT_COOLDOWN_MINUTES = 300
_MIN_COOLDOWN_MINUTES = 1
_MAX_COOLDOWN_MINUTES = 43200  # 30 days
_DEFAULT_PRIORITY = 10

_DEFAULT_AUTO_REFRESH_TOKENS = True
_DEFAULT_TOKEN_REFRESH_LEAD_MINUTES = 720
_MIN_TOKEN_REFRESH_LEAD_MINUTES = 5
_MAX_TOKEN_REFRESH_LEAD_MINUTES = 10080
_TOKEN_REFRESH_BACKOFF_MINUTES = 30
_DEFAULT_SESSION_KEEPALIVE_HOURS = 36.0

_BROWSER_TOKEN_REFRESH_LOCK = threading.Lock()
_BROWSER_TOKEN_REFRESH_LOCK_FILENAME = "dot_browser_token_refresh.lock"
_BROWSER_CLEANUP_UNCERTAIN_COOLDOWN_SEC = 15.0
_BROWSER_CLEANUP_UNCERTAIN_UNTIL: dict[str, float] = {}

_FORBIDDEN_CREDENTIAL_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "cookie",
        "cookies",
        "session_token",
        "session_id",
        "access_token",
        "refresh_token",
        "auth_token",
        "id_token",
        "token",
        "secret",
        "api_key",
        "authorization",
        "auth_header",
    }
)

# Ordered from more specific (weekly / usage cap) to generic rate-limit patterns.
_QUOTA_PATTERNS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    (
        "weekly_limit_en",
        re.compile(r"\bweekly\s+(?:usage\s+)?(?:limit|cap|quota)\b", re.IGNORECASE),
        1440,
    ),
    (
        "weekly_limit_zh",
        re.compile(r"(?:周限额|本周(?:额度|配额|使用上限)|每周限额)"),
        1440,
    ),
    (
        "reached_usage_limit_en",
        re.compile(r"reached\s+(?:your\s+)?(?:current\s+)?(?:usage|message|gpt|plan)\s+(?:limit|cap)", re.IGNORECASE),
        300,
    ),
    (
        "usage_cap_en",
        re.compile(r"\busage\s+(?:cap|limit)\b", re.IGNORECASE),
        300,
    ),
    (
        "limit_resets_en",
        re.compile(r"\blimit\s+resets\b|\bresets\s+(?:after|at|in)\b", re.IGNORECASE),
        300,
    ),
    (
        "quota_exceeded_en",
        re.compile(r"\b(?:quota\s+exceeded|out\s+of\s+(?:messages|credits|quota)|message\s+cap)\b", re.IGNORECASE),
        300,
    ),
    (
        "usage_limit_zh",
        re.compile(
            r"(?:达到使用上限|已达(?:到)?上限|额度已用完|配额不足|配额已用完|额度不足|5\s*小时限额|(?:达到|触发|已达|超出|触及)\s*限额|限额(?:已用完|已满|将于|重置))"
        ),
        300,
    ),
    (
        "too_many_requests_en",
        re.compile(r"\btoo\s+many\s+requests\b|\brate\s+limit(?:ed|ing)?\b", re.IGNORECASE),
        60,
    ),
    (
        "http_429",
        re.compile(r"(?:http(?:/[0-9.]+)?|status|error|code)\s*[:=]?\s*429\b", re.IGNORECASE),
        60,
    ),
    (
        "try_again_later_en",
        re.compile(r"\btry\s+again\s+later\b", re.IGNORECASE),
        60,
    ),
    (
        "rate_limit_zh",
        re.compile(r"(?:请求过于频繁|触发频控|请稍后再试)"),
        60,
    ),
)


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return _utc_now(dt).isoformat()


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _root(state_dir: str | Path | None) -> Path:
    return resolve_state_root() if state_dir is None else Path(state_dir).expanduser()


def _pool_path(state_dir: str | Path | None) -> Path:
    return _root(state_dir) / _POOL_FILENAME


def _default_profile_dir(
    state_dir: str | Path | None,
    acc_id: str,
    browser: str = "",
    *,
    slot_uid: str = "",
) -> str:
    # Never discard UID entropy or let a custom account ID choose another slot's directory.
    uid = str(slot_uid or "").strip()
    if uid:
        if not re.fullmatch(r"[a-f0-9]{32}", uid):
            uid = uuid.uuid5(uuid.NAMESPACE_URL, f"dotweb2pc:profile:{uid}").hex
        dir_name = f"slot_{uid}"
    else:
        dir_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(acc_id or "").strip()).strip(".") or "slot"
    if browser == "firefox":
        snap_common = _snap_firefox_common_dir()
        if snap_common is not None:
            return str((snap_common / "dotweb2pc-profiles" / dir_name).resolve())
    return str((_root(state_dir) / "dot_profiles" / dir_name).resolve())


def _snap_firefox_common_dir() -> Path | None:
    """Return ~/snap/firefox/common when `firefox` is Ubuntu's snap.

    The snap cannot write hidden folders in HOME such as the state dir, so
    profiles placed there fail to open; its own common dir is writable.
    """
    if not sys.platform.startswith("linux"):
        return None
    found = shutil.which("firefox")
    if found:
        real = os.path.realpath(found)
        if not real.startswith("/snap/"):
            try:
                with open(real, "rb") as fh:
                    head = fh.read(4096)
            except OSError:
                return None
            # Ubuntu's /usr/bin/firefox is a shell wrapper that execs the snap.
            if b"/snap/bin/firefox" not in head:
                return None
    elif not Path("/snap/bin/firefox").exists():
        return None
    return Path.home() / "snap" / "firefox" / "common"


_VM_DMI_MARKERS = (
    "parallels", "vmware", "virtualbox", "innotek", "qemu", "kvm", "xen", "bochs",
    "virtual machine", "hyper-v",
)


def _running_in_vm() -> bool:
    """Linux guest detection from DMI vendor/product strings (no subprocess)."""
    if not sys.platform.startswith("linux"):
        return False
    text = ""
    for name in ("sys_vendor", "product_name"):
        try:
            text += " " + Path("/sys/class/dmi/id", name).read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
    return any(marker in text for marker in _VM_DMI_MARKERS)


# A virtual GPU (e.g. Parallels virgl) can hang on the ChatGPT Dot page and
# freeze the whole VM, so new profiles in a VM render in software.
_FIREFOX_VM_PREFS = (
    ("gfx.webrender.software", "true"),
    ("layers.acceleration.disabled", "true"),
    ("gfx.canvas.accelerated", "false"),
    ("webgl.disabled", "true"),
    ("dom.webgpu.enabled", "false"),
)
_FIREFOX_USER_JS_MARKER = "// Written by DotWeb2PC"
_USER_PREF_KEY_RE = re.compile(r"""^\s*user_pref\(\s*(?P<q>["'])(?P<key>[^"']+)(?P=q)\s*,""")

# Keep the Dot page running while minimized or behind other windows; no first-run pages.
_FIREFOX_BASE_PREFS = (
    ("browser.startup.page", "3"),
    ("browser.aboutwelcome.enabled", "false"),
    ("browser.shell.checkDefaultBrowser", "false"),
    ("datareporting.policy.dataSubmissionEnabled", "false"),
    ("dom.min_background_timeout_value", "50"),
    ("dom.min_background_timeout_value_without_budget_throttling", "50"),
    ("dom.timeout.enable_budget_timer_throttling", "false"),
    ("layout.throttled_frame_rate", "10"),
    ("browser.tabs.unloadOnLowMemory", "false"),
)

# Preserve login cookies/session across VM reboots and avoid getting stuck on the
# "Restore Session" crash prompt after an unclean shutdown.
_FIREFOX_PERSISTENCE_PREFS = (
    ("privacy.sanitize.sanitizeOnShutdown", "false"),
    ("privacy.clearOnShutdown.cookies", "false"),
    ("privacy.clearOnShutdown.cache", "false"),
    ("privacy.clearOnShutdown.sessions", "false"),
    ("privacy.clearOnShutdown.offlineApps", "false"),
    ("privacy.clearOnShutdown_v2.cookiesAndStorage", "false"),
    ("network.cookie.lifetimePolicy", "0"),
    ("browser.sessionstore.resume_from_crash", "true"),
    ("toolkit.startup.max_resumed_crashes", "-1"),
    ("browser.sessionstore.max_resumed_crashes", "-1"),
)


def _parse_firefox_pref_keys(path: Path) -> set[str]:
    """Return pref names explicitly set via user_pref(...) in a Firefox prefs file."""
    keys: set[str] = set()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return keys
    for line in text.splitlines():
        match = _USER_PREF_KEY_RE.match(line)
        if match:
            keys.add(match.group("key"))
    return keys


def _seed_firefox_profile(profile_path: Path) -> bool:
    """Write user.js for a brand-new profile, or idempotently append missing
    session-persistence prefs to an existing DotWeb2PC-managed user.js.

    Never modifies a user-authored user.js (without the DotWeb2PC header), never
    creates user.js in a pre-existing profile that only has prefs.js, and never
    overrides keys explicitly customized in prefs.js.
    """
    user_js_path = profile_path / "user.js"
    prefs_js_path = profile_path / "prefs.js"

    if user_js_path.exists():
        try:
            existing_text = user_js_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        if _FIREFOX_USER_JS_MARKER not in existing_text:
            return False
        existing_keys = _parse_firefox_pref_keys(user_js_path)
        prefs_keys = _parse_firefox_pref_keys(prefs_js_path) if prefs_js_path.exists() else set()
        skip_keys = existing_keys | prefs_keys
        missing = [(k, v) for k, v in _FIREFOX_PERSISTENCE_PREFS if k not in skip_keys]
        if not missing:
            return False
        prefix = existing_text if (not existing_text or existing_text.endswith("\n")) else (existing_text + "\n")
        additions = [
            "// Session persistence & crash recovery (added by DotWeb2PC).",
            *[f'user_pref("{key}", {value});' for key, value in missing],
        ]
        user_js_path.write_text(prefix + "\n".join(additions) + "\n", encoding="utf-8")
        return True

    if prefs_js_path.exists():
        return False

    lines = [f"{_FIREFOX_USER_JS_MARKER} for a new account-pool profile. Delete this file to undo."]
    if _running_in_vm():
        lines.append("// Virtual machine detected: software rendering, WebGL/WebGPU off (a virtual GPU can hang on the Dot page).")
        lines += [f'user_pref("{key}", {value});' for key, value in _FIREFOX_VM_PREFS]
    lines += [f'user_pref("{key}", {value});' for key, value in _FIREFOX_BASE_PREFS]
    lines.append("// Session persistence & crash recovery.")
    lines += [f'user_pref("{key}", {value});' for key, value in _FIREFOX_PERSISTENCE_PREFS]
    user_js_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def _debug_port_in_use(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.3):
            return True
    except OSError:
        return False


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_safari_profile(value: Any, *, required: bool = False) -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        if required:
            raise ValueError("Safari 槽位必须填写「Safari 描述文件名称」。")
        return ""
    if len(text) > 64:
        raise ValueError("Safari 描述文件名称长度不能超过 64 个字符。")
    if _has_control_chars(text):
        raise ValueError("Safari 描述文件名称不能包含控制字符。")
    return text


def _validate_dot_url(value: Any) -> str:
    from urllib.parse import urlparse

    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    if len(text) > 512:
        raise ValueError("Dot 页面地址长度不能超过 512 个字符。")
    if _has_control_chars(text):
        raise ValueError("Dot 页面地址不能包含控制字符。")
    parsed = urlparse(text)
    if parsed.scheme.lower() != "https":
        raise ValueError("Dot 页面地址必须使用 https:// 协议。")
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or (parsed.hostname or "").lower() != "chatgpt.com"
    ):
        raise ValueError("Dot 页面地址的主机必须是 chatgpt.com。")
    if "/dots/" not in (parsed.path or ""):
        raise ValueError("Dot 页面地址的路径必须包含 /dots/。")
    return text


def _validate_room_id(value: Any) -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    if len(text) > 128:
        raise ValueError("room_id 长度不能超过 128 个字符。")
    if _has_control_chars(text):
        raise ValueError("room_id 不能包含控制字符。")
    return text


def _validate_meta_str(value: Any, *, field_label: str = "字段", max_len: int = 128) -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    if len(text) > max_len:
        raise ValueError(f"{field_label}长度不能超过 {max_len} 个字符。")
    if _has_control_chars(text):
        raise ValueError(f"{field_label}不能包含控制字符。")
    return text


def _cred_vault_name(acc_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(acc_id or "").strip()).strip(".") or "slot"
    return f"dot_pool_cred_{safe_id}"


def _slot_vault_key(acc: dict[str, Any]) -> str:
    # Even pre-upgrade records *with* a slot_uid used the ID for the filename/AAD.
    # Do not probe/fall back to an ID-based vault for a newly created slot.
    kind = acc.get("vault_key_kind", "id")
    if kind == "id":
        return acc["id"]
    uid = str(acc.get("slot_uid") or "").strip()
    if kind != "slot_uid" or not re.fullmatch(r"[a-f0-9]{32}", uid):
        raise ValueError("账号凭据存储键无效。")
    return f"acc_{uid}"


def _resolved_cred_vault_path(state_dir: str | Path | None, storage_key: str) -> Path:
    path = secret_vault_json_path(_root(state_dir), _cred_vault_name(storage_key))
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(mode):
            raise ValueError("凭据存储目标不是普通文件。")
    return path.resolve()


def _same_vault_path(left: Path, right: Path) -> bool:
    a = os.path.normcase(str(left.resolve()))
    b = os.path.normcase(str(right.resolve()))
    if a == b:
        return True
    try:
        return os.path.samefile(left, right)
    except FileNotFoundError:
        # normcase is a no-op on POSIX, including some case-insensitive shared volumes.
        # Before first write there is no inode to compare, so fail closed on case aliases.
        return a.casefold() == b.casefold()


def _checked_vault_key(
    state_dir: str | Path | None,
    state: dict[str, Any],
    target: dict[str, Any],
    *,
    creating: bool = False,
) -> str:
    """Require a unique physical vault owner while the pool lock is held."""
    key = _slot_vault_key(target)
    target_path = _resolved_cred_vault_path(state_dir, key)
    for other in state["accounts"]:
        if other["id"] == target["id"]:
            continue
        if (
            other.get("slot_uid") == target.get("slot_uid")
            or _same_vault_path(
                target_path, _resolved_cred_vault_path(state_dir, _slot_vault_key(other))
            )
        ):
            raise DotApiError(
                "凭据存储键与其他账号槽位冲突，无法确认归属，已停止操作。",
                code="VAULT_KEY_CONFLICT",
                status=409,
            )
    if creating:
        try:
            target_path.lstat()
        except FileNotFoundError:
            pass
        else:
            raise DotApiError("新槽位的凭据存储键已占用。", code="VAULT_KEY_CONFLICT", status=409)
    return key


def _backup_cred_vault_bytes(state_dir: str | Path | None, storage_key: str) -> tuple[Path, bytes | None]:
    vault_p = secret_vault_json_path(_root(state_dir), _cred_vault_name(storage_key))
    try:
        return vault_p, vault_p.read_bytes()
    except FileNotFoundError:
        return vault_p, None


def _restore_cred_vault_bytes(vault_p: Path, prev_bytes: bytes | None) -> None:
    if prev_bytes is None:
        vault_p.unlink(missing_ok=True)
    else:
        _atomic_write_secret_bytes(vault_p, prev_bytes)


@contextlib.contextmanager
def _credential_change(
    state_dir: str | Path | None,
    state: dict[str, Any],
    target: dict[str, Any],
    cred: dict[str, Any] | None,
) -> Iterator[None]:
    """Commit a vault change and its metadata together under the caller's pool lock."""
    key = _checked_vault_key(state_dir, state, target)
    vault_p, prev_bytes = _backup_cred_vault_bytes(state_dir, key)
    if cred is None and not _delete_account_credentials(state_dir, key):
        raise OSError("未能删除槽位凭据。")
    try:
        if cred is not None:
            _seal_account_credentials(state_dir, key, cred)
        yield
    except Exception:
        try:
            _restore_cred_vault_bytes(vault_p, prev_bytes)
        except OSError as exc:
            raise DotApiError(
                "凭据回滚失败，凭据文件与槽位记录可能不一致，请检查后再重试。",
                code="CREDENTIAL_ROLLBACK_FAILED",
                status=500,
            ) from exc
        raise


def _parse_expected_generation(
    expected_slot_uid: Any = None,
    expected_cred_version: Any = None,
) -> tuple[str | None, int | None]:
    norm_uid: str | None = None
    if expected_slot_uid is not None:
        if not isinstance(expected_slot_uid, str):
            raise ValueError("expected_slot_uid 必须是字符串。")
        norm_uid = expected_slot_uid.strip()
    norm_ver: int | None = None
    if expected_cred_version is not None:
        if type(expected_cred_version) is not int or expected_cred_version < 0:
            raise ValueError("expected_cred_version 必须是非负整数。")
        norm_ver = expected_cred_version
    return norm_uid, norm_ver


def _check_expected_generation(
    target: dict[str, Any] | None,
    expected_slot_uid: str | None,
    expected_cred_version: int | None,
    *,
    error_message: str = "账号槽位已发生并发变更或重建，已放弃写入过时凭据。",
) -> None:
    if expected_slot_uid is None and expected_cred_version is None:
        return
    if not _matches_slot_generation(target, expected_slot_uid, expected_cred_version):
        raise DotApiError(error_message, code="ACCOUNT_STALE", status=409)


def _seal_account_credentials(
    state_dir: str | Path | None,
    storage_key: str,
    cred: dict[str, Any],
) -> Path:
    st_root = _root(state_dir)
    vault_name = _cred_vault_name(storage_key)
    payload = {
        "access_token": str(cred.get("access_token") or "").strip(),
        "cookies": str(cred.get("cookies") or "").strip(),
        "chatgpt_account_id": str(cred.get("chatgpt_account_id") or "").strip(),
        "email": str(cred.get("email") or "").strip(),
        "expires_at": cred.get("expires_at") if _parse_iso_utc(cred.get("expires_at")) else None,
        "updated_at": str(cred.get("updated_at") or _iso_utc(_utc_now())),
    }
    raw_json = json.dumps(payload, ensure_ascii=False)
    try:
        return seal_secret_value(st_root, vault_name, raw_json)
    except RuntimeError:
        return seal_secret_value(st_root, vault_name, raw_json, force_stdlib_only=True)


def _unseal_account_credentials(
    state_dir: str | Path | None,
    acc_id: str,
    *,
    state: dict[str, Any] | None = None,
    expected: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if state is None:
        # Status views are built outside the lock. Re-check ownership against
        # current metadata, never resolve a stale snapshot by business ID alone.
        path = _pool_path(state_dir)
        with get_file_lock(path):
            current, _ = _load_state_unlocked(path)
            return _unseal_account_credentials(state_dir, acc_id, state=current, expected=expected)
    target = _find_account(state, acc_id)
    if target is None:
        return {}
    if expected is not None and not _matches_slot_generation(
        target, expected.get("slot_uid"), expected.get("cred_version")
    ):
        return {}
    storage_key = _checked_vault_key(state_dir, state, target)
    try:
        st_root = _root(state_dir)
        vault_name = _cred_vault_name(storage_key)
        vault_p = secret_vault_json_path(st_root, vault_name)
        if not vault_p.is_file():
            return {}
        raw = unseal_secret_value(st_root, vault_name)
        if not raw:
            return {}
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _delete_account_credentials(state_dir: str | Path | None, storage_key: str) -> bool:
    """Remove the encrypted credential vault file for an account slot.

    Returns True when the vault file was removed or did not exist; returns False
    when deletion failed (including permission/metadata errors) so callers do
    not silently drop the slot record.
    """
    try:
        st_root = _root(state_dir)
        vault_p = secret_vault_json_path(st_root, _cred_vault_name(storage_key))
        vault_p.unlink()
        return True
    except FileNotFoundError:
        return True
    except Exception:
        return False


def _inspect_api_cred_meta(
    state_dir: str | Path | None,
    acc: dict[str, Any],
) -> dict[str, Any]:
    acc_id = str(acc.get("id") or "").strip()
    error_code = ""
    try:
        cred = _unseal_account_credentials(state_dir, acc_id, expected=acc) if acc_id else {}
    except (ValueError, OSError, RuntimeError) as exc:
        # An ambiguous or inaccessible vault must not prevent listing the pool
        # (including after a failed delete) or be presented as authenticated.
        cred = {}
        error_code = exc.code if isinstance(exc, DotApiError) else "CREDENTIAL_ACCESS_FAILED"
    access_token = str(cred.get("access_token") or "").strip()
    cookies = str(cred.get("cookies") or "").strip()
    has_access_token = bool(access_token)
    has_cookies = bool(cookies)
    has_credentials = has_access_token or has_cookies
    if "expires_at" in cred:
        expires_at = cred.get("expires_at") or None
    else:
        expires_at = acc.get("token_expires_at") or None
    exp_dt = _parse_iso_utc(expires_at)
    if not has_access_token:
        token_expired = True
    elif exp_dt is not None:
        token_expired = exp_dt <= _utc_now()
    else:
        token_expired = False
    token_expiry_unknown = bool(has_access_token and exp_dt is None)
    return {
        "credential_error_code": error_code,
        "has_credentials": has_credentials,
        "has_access_token": has_access_token,
        "has_cookies": has_cookies,
        "token_expires_at": _iso_utc(exp_dt) if exp_dt is not None else None,
        "token_expired": token_expired,
        "token_expiry_unknown": token_expiry_unknown,
    }


def _build_safari_manual_steps(safari_profile: str) -> list[str]:
    profile_label = f"「{safari_profile}」" if safari_profile else "对应名称"
    return [
        f"在 Safari 菜单「文件 → 新建窗口」中选择描述文件{profile_label}（如尚未创建，请先到 Safari「设置 → 描述文件」新建同名描述文件）。",
        "在该描述文件窗口中登录这个 ChatGPT 账号。",
        "打开这个账号的 Dot 页面（https://chatgpt.com/dots/...），并把地址填到本槽位的「Dot 页面地址」（多个 Safari 账号时必须填写，用于区分标签页）。",
        "确认已在 Safari「设置 → 高级」勾选「显示网页开发者功能」，并在菜单栏「开发」勾选「允许来自 Apple 事件的 JavaScript」（首次运行 dotctl 时请在 macOS 自动化弹窗中点允许）。",
    ]


def _normalize_platform(platform_name: str | None) -> str:
    raw = str(platform_name or sys.platform).strip().lower()
    if raw.startswith("darwin") or raw.startswith("mac"):
        return "darwin"
    if raw.startswith("win"):
        return "win32"
    return "linux"


def _normalize_launch_url(url: str | None) -> str:
    from urllib.parse import urlparse

    target = str(url or "").strip() or "https://chatgpt.com"
    if any(ch in target for ch in ("\x00", "\r", "\n")) or target.startswith("-"):
        raise ValueError("启动 URL 格式无效。")
    parsed = urlparse(target)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("启动 URL 必须是有效的 http:// 或 https:// 地址。")
    return target


def _format_command_preview(
    executable: str,
    args: list[str],
    env_overrides: dict[str, str],
    platform_key: str,
) -> str:
    argv = [executable, *args]
    if platform_key == "win32":
        return subprocess.list2cmdline(argv)
    cmd = shlex.join(argv)
    if env_overrides:
        env_prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env_overrides.items())
        return f"{env_prefix} {cmd}"
    return cmd


_VALID_LAUNCH_MODES = ("login", "automation")


def _validate_launch_mode(mode: Any, *, default: str = "login") -> str:
    raw = str(mode or default).strip().lower()
    if raw not in _VALID_LAUNCH_MODES:
        raise ValueError("启动模式仅支持 login 或 automation。")
    return raw


def _resolve_builtin_executable_once(state_dir: str | Path | None) -> str:
    from cosmos_mcp.core import builtin_browser

    exe = builtin_browser.get_builtin_executable(state_dir)
    return str(exe) if exe is not None else ""


def _resolve_slot_executable(account: dict[str, Any], state_dir: str | Path | None) -> str:
    browser = str(account.get("browser") or "").strip().lower()
    if browser != "builtin":
        return ""
    return _resolve_builtin_executable_once(state_dir)


def _profile_in_use(profile_dir: str | Path | None, browser: str = "firefox") -> bool:
    """Return True if a browser process currently holds the profile lock file."""
    raw = str(profile_dir or "").strip()
    if not raw:
        return False
    p = Path(raw).expanduser()
    if not p.is_dir():
        return False
    browser_key = str(browser or "firefox").strip().lower()

    if browser_key in ("chrome", "edge"):
        if os.name == "nt":
            lock_file = p / "lockfile"
            if not lock_file.exists():
                return False
            try:
                fh = open(lock_file, "r+b")
            except PermissionError:
                return True
            except OSError:
                return False
            else:
                fh.close()
                return False
        singleton = p / "SingletonLock"
        try:
            target = os.readlink(singleton)
        except OSError:
            return False
        host, sep, pid_str = target.rpartition("-")
        if not sep or not pid_str.isdigit() or host != socket.gethostname():
            return False
        pid = int(pid_str)
        return _pid_alive(pid)

    if os.name == "nt":
        lock_file = p / "parent.lock"
        if not lock_file.exists():
            return False
        try:
            fh = open(lock_file, "r+b")
        except PermissionError:
            return True
        except OSError:
            return False
        else:
            fh.close()
            return False

    import errno
    import fcntl

    lock_file = p / ".parentlock"
    if not lock_file.exists():
        return False
    fd: int | None = None
    try:
        fd = os.open(str(lock_file), os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return True
        return False
    else:
        try:
            fcntl.lockf(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _is_slot_automation_ready(account: dict[str, Any]) -> bool:
    browser = str(account.get("browser") or "").strip().lower()
    if browser in ("safari", "api"):
        return False
    raw_port = account.get("debug_port")
    if raw_port is None or isinstance(raw_port, bool):
        return False
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        return False
    return bool(_debug_port_in_use(port))


def _is_slot_window_running(account: dict[str, Any]) -> bool:
    browser = str(account.get("browser") or "").strip().lower()
    if browser == "safari":
        return False
    if browser == "api":
        auth_browser = str(account.get("auth_browser") or "").strip().lower()
        profile_dir = str(account.get("profile_dir") or "").strip()
        if auth_browser in _VALID_AUTH_BROWSERS and profile_dir:
            return bool(_profile_in_use(profile_dir, browser=auth_browser))
        return False
    return _is_slot_automation_ready(account) or _profile_in_use(
        account.get("profile_dir"), browser=browser
    )


def _file_nonempty(path: Path) -> bool:
    """Metadata-only check that `path` is a regular file with size > 0 (never reads contents)."""
    try:
        st = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def _dir_has_chatgpt_origin(path: Path) -> bool:
    """Metadata-only check that Firefox storage/default has a chatgpt.com origin directory.

    Zero-plaintext heuristic: inspects only directory entry names and stat()
    mode without opening or reading any storage files.
    """
    try:
        if not path.is_dir():
            return False
        for entry in path.iterdir():
            if "chatgpt.com" not in entry.name.lower():
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                return True
    except OSError:
        return False
    return False


def _detect_session_persistence(
    account: dict[str, Any],
    *,
    browser_override: str | None = None,
) -> tuple[bool, str]:
    """Read-only zero-plaintext heuristic detection of persisted browser login state.

    Strictly checks cookie DB file existence/size via stat() and (for Firefox)
    whether storage/default contains a chatgpt.com origin directory, without
    opening, reading, parsing, or storing any cookie or session token plaintext.
    """
    raw_browser = browser_override if browser_override is not None else account.get("browser")
    browser = str(raw_browser or "").strip().lower()
    if browser == "safari":
        return False, "managed_by_safari"

    raw_profile = str(account.get("profile_dir") or "").strip()
    if not raw_profile:
        return False, "not_logged_in"
    profile_path = Path(raw_profile).expanduser()
    if not profile_path.is_dir():
        return False, "not_logged_in"

    if browser in ("firefox", "builtin"):
        if (
            _file_nonempty(profile_path / "cookies.sqlite")
            or _file_nonempty(profile_path / "cookies.sqlite-wal")
            or _dir_has_chatgpt_origin(profile_path / "storage" / "default")
        ):
            return True, "saved"
        return False, "not_logged_in"

    if browser in ("chrome", "edge"):
        default_dir = profile_path / "Default"
        if (
            _file_nonempty(default_dir / "Cookies")
            or _file_nonempty(default_dir / "Network" / "Cookies")
        ):
            return True, "saved"
        return False, "not_logged_in"

    return False, "not_logged_in"


# Dot page auto-detection: after the user opened their Dot page in a slot's
# login window and closed it, read that Firefox profile's history to fill the
# slot's empty dot_url. Only a private copy of places.sqlite is opened, the
# query only returns chatgpt.com/dots/ URLs, and nothing else is kept or logged.
_DOT_HISTORY_BROWSERS = ("firefox", "builtin")
_DOT_HISTORY_PREFIX = "https://chatgpt.com/dots/"
_DOT_HISTORY_MAX_DB_BYTES = 256 * 1024 * 1024
_DOT_HISTORY_MAX_ROWS = 200
_DOT_ID_SEGMENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_~.-]{2,127}")
# /dots/<segment> routes that are app pages rather than one Dot's own page.
_DOT_NON_PAGE_SEGMENTS = frozenset(
    {
        "home", "new", "create", "onboarding", "welcome", "start", "setup", "settings",
        "explore", "discover", "library", "search", "share", "shared", "invite",
        "manage", "all", "list", "browse", "gallery", "templates", "help",
    }
)
_DOT_URL_SCAN_CACHE: dict[str, tuple[tuple[int, ...], str]] = {}
_DOT_URL_SCAN_LOCK = threading.Lock()


def _dot_page_url_from_history(url: Any) -> str:
    """Map a visited chatgpt.com/dots/<id>[/...] URL to its Dot page URL, or return ""."""
    from urllib.parse import urlsplit

    if not isinstance(url, str) or len(url) > 2048 or not url.startswith(_DOT_HISTORY_PREFIX):
        return ""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ""
    if (
        parts.scheme != "https"
        or (parts.hostname or "") != "chatgpt.com"
        or port is not None
        or parts.username is not None
    ):
        return ""
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) < 2 or segments[0] != "dots":
        return ""
    dot_id = segments[1]
    if not _DOT_ID_SEGMENT_RE.fullmatch(dot_id) or dot_id.lower() in _DOT_NON_PAGE_SEGMENTS:
        return ""
    # Dot ids are generated tokens; a short word without digits is an app route.
    if len(dot_id) < 20 and not any(ch.isdigit() for ch in dot_id):
        return ""
    try:
        return _validate_dot_url(_DOT_HISTORY_PREFIX + dot_id)
    except ValueError:
        return ""


def _places_signature(profile_path: Path) -> tuple[int, ...] | None:
    """stat()-only fingerprint of places.sqlite (+ -wal); None when absent, odd or too large."""
    try:
        st = os.lstat(profile_path / "places.sqlite")
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > _DOT_HISTORY_MAX_DB_BYTES:
        return None
    try:
        wal = os.lstat(profile_path / "places.sqlite-wal")
        if not stat.S_ISREG(wal.st_mode):
            wal_sig = (0, -1)
        elif wal.st_size > _DOT_HISTORY_MAX_DB_BYTES:
            return None
        else:
            wal_sig = (wal.st_mtime_ns, wal.st_size)
    except OSError:
        wal_sig = (0, -1)
    return (st.st_ino, st.st_mtime_ns, st.st_size, *wal_sig)


def _read_dot_url_from_places(profile_path: Path) -> str:
    """Return the most recently visited Dot page URL from a private copy of places.sqlite."""
    import sqlite3
    import tempfile

    tmp_dir = tempfile.mkdtemp(prefix="dotweb2pc-places-")
    conn = None
    try:
        copy_db = Path(tmp_dir) / "places.sqlite"
        shutil.copyfile(profile_path / "places.sqlite", copy_db)
        wal_src = profile_path / "places.sqlite-wal"
        try:
            wal_st = os.lstat(wal_src)
            if stat.S_ISREG(wal_st.st_mode):
                if wal_st.st_size > _DOT_HISTORY_MAX_DB_BYTES:
                    return ""
                shutil.copyfile(wal_src, Path(tmp_dir) / "places.sqlite-wal")
        except OSError:
            pass
        conn = sqlite3.connect(str(copy_db), timeout=1.0)
        conn.execute("PRAGMA trusted_schema = OFF")
        rows = conn.execute(
            "SELECT url FROM moz_places"
            " WHERE substr(url, 1, ?) = ? AND last_visit_date IS NOT NULL"
            " ORDER BY last_visit_date DESC LIMIT ?",
            (len(_DOT_HISTORY_PREFIX), _DOT_HISTORY_PREFIX, _DOT_HISTORY_MAX_ROWS),
        ).fetchall()
        for (raw_url,) in rows:
            found = _dot_page_url_from_history(raw_url)
            if found:
                return found
        return ""
    except (OSError, ValueError, sqlite3.Error):
        return ""
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _detect_profile_dot_url(profile_dir: str) -> str:
    """Cached by the places.sqlite fingerprint so status polls do not re-copy an unchanged DB."""
    profile_path = Path(profile_dir).expanduser()
    sig = _places_signature(profile_path)
    if sig is None:
        return ""
    key = str(profile_path)
    with _DOT_URL_SCAN_LOCK:
        cached = _DOT_URL_SCAN_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    found = _read_dot_url_from_places(profile_path)
    with _DOT_URL_SCAN_LOCK:
        if len(_DOT_URL_SCAN_CACHE) >= 64:
            _DOT_URL_SCAN_CACHE.clear()
        _DOT_URL_SCAN_CACHE[key] = (sig, found)
    return found


def _store_detected_dot_urls(
    state_dir: str | Path | None,
    found: dict[str, tuple[str, str]],
    *,
    expected: dict[str, tuple[str, int]] | None = None,
) -> set[str]:
    """Persist detected Dot URLs only for unchanged slots; return committed IDs."""
    path = _pool_path(state_dir)
    now_iso = _iso_utc(_utc_now())
    changed: set[str] = set()
    with get_file_lock(path):
        state, existed = _load_state_unlocked(path)
        if not existed:
            return changed
        for acc_id, (profile_dir, url) in found.items():
            acc = _find_account(state, acc_id)
            if (
                acc is None
                or not url
                or acc.get("dot_url")
                or acc.get("profile_dir") != profile_dir
                or acc.get("browser") not in _DOT_HISTORY_BROWSERS
                or (expected is not None and expected.get(acc_id) != (acc["slot_uid"], acc["cred_version"]))
            ):
                continue
            acc["dot_url"] = url
            acc["cred_version"] += 1
            acc["updated_at"] = now_iso
            changed.add(acc_id)
        if changed:
            _save_state_unlocked(path, state)
    return changed


def _autofill_dot_urls(state_dir: str | Path | None, accounts: list[dict[str, Any]]) -> None:
    """Fill empty dot_url of closed Firefox / builtin slots from their profile history.

    Runs outside the pool lock (the lock is only taken briefly to save) and never
    raises: a missing, locked or corrupt history DB just leaves dot_url empty.
    """
    found: dict[str, tuple[str, str]] = {}
    for acc in accounts:
        try:
            if acc.get("dot_url"):
                continue
            if str(acc.get("browser") or "").strip().lower() not in _DOT_HISTORY_BROWSERS:
                continue
            profile_dir = str(acc.get("profile_dir") or "").strip()
            if not profile_dir or _places_signature(Path(profile_dir).expanduser()) is None:
                continue
            if _is_slot_window_running(acc):
                continue
            url = _detect_profile_dot_url(profile_dir)
        except Exception:
            continue
        if url:
            acc["dot_url"] = url
            found[str(acc.get("id") or "")] = (profile_dir, url)
    if found:
        try:
            expected = {
                acc["id"]: (acc["slot_uid"], acc["cred_version"])
                for acc in accounts if acc.get("id") in found
            }
            saved = _store_detected_dot_urls(state_dir, found, expected=expected)
        except Exception:
            # A failed save may still supply a local URL hint, never a new version.
            return
        for acc in accounts:
            if acc.get("id") in saved:
                acc["cred_version"] += 1
            elif acc.get("id") in found:
                # A concurrent edit won. Do not present the rejected URL as saved.
                acc["dot_url"] = ""


def build_launch_spec(
    account: dict[str, Any],
    *,
    platform_name: str | None = None,
    url: str = "https://chatgpt.com",
    state_dir: str | Path | None = None,
    mode: str = "automation",
    builtin_executable: str | None = None,
) -> dict[str, Any]:
    """Build cross-platform isolated browser launch arguments and preview command."""
    launch_mode = _validate_launch_mode(mode, default="automation")
    browser = str(account.get("browser") or _DEFAULT_BROWSER).strip().lower()
    profile_dir = str(account.get("profile_dir") or "").strip()
    raw_port = account.get("debug_port")
    try:
        debug_port = _validate_port(raw_port)
    except ValueError:
        debug_port = _DEFAULT_START_PORT
    target_url = _normalize_launch_url(url)
    platform_key = _normalize_platform(platform_name)

    if browser == "builtin":
        exe = _resolve_slot_executable(account, state_dir) if builtin_executable is None else builtin_executable
        args = ["-no-remote"]
        if profile_dir:
            args.extend(["-profile", profile_dir])
        if launch_mode == "automation":
            args.extend(["--remote-debugging-port", str(debug_port)])
        args.append(target_url)
        env_overrides = {"MOZ_NO_REMOTE": "1"}
        if exe:
            return {
                "isolation_supported": True,
                "isolation_mode": "profile_dir",
                "executable_candidates": [exe],
                "args": args,
                "env_overrides": env_overrides,
                "command_preview": _format_command_preview(exe, args, env_overrides, platform_key),
                "warning": "",
                "manual_steps": [],
            }
        return {
            "isolation_supported": True,
            "isolation_mode": "profile_dir",
            "executable_candidates": [],
            "args": args,
            "env_overrides": env_overrides,
            "command_preview": "",
            "warning": "内置浏览器还没安装，请先在号池卡片点「安装内置浏览器」",
            "manual_steps": [],
        }

    if browser == "api":
        return {
            "isolation_supported": True,
            "isolation_mode": "api",
            "executable_candidates": [],
            "args": [],
            "env_overrides": {},
            "command_preview": "",
            "warning": "",
            "manual_steps": [],
        }

    if browser == "safari":
        safari_profile = str(account.get("safari_profile") or "").strip()
        return {
            "isolation_supported": True,
            "isolation_mode": "safari_profile",
            "executable_candidates": [],
            "args": [],
            "env_overrides": {},
            "command_preview": "",
            "warning": "",
            "manual_steps": _build_safari_manual_steps(safari_profile),
        }

    if browser == "firefox":
        if platform_key == "darwin":
            candidates = ["/Applications/Firefox.app/Contents/MacOS/firefox", "firefox"]
        elif platform_key == "win32":
            candidates = [
                "firefox.exe",
                r"C:\Program Files\Mozilla Firefox\firefox.exe",
                r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
                "firefox",
            ]
        else:
            candidates = ["firefox", "firefox-esr", "/usr/bin/firefox", "/snap/bin/firefox"]
        args = ["-no-remote"]
        if profile_dir:
            args.extend(["-profile", profile_dir])
        if launch_mode == "automation":
            args.extend(["--remote-debugging-port", str(debug_port)])
        args.append(target_url)
        env_overrides = {"MOZ_NO_REMOTE": "1"}
        return {
            "isolation_supported": True,
            "isolation_mode": "profile_dir",
            "executable_candidates": candidates,
            "args": args,
            "env_overrides": env_overrides,
            "command_preview": _format_command_preview(candidates[0], args, env_overrides, platform_key),
            "warning": "",
            "manual_steps": [],
        }

    if browser == "chrome":
        if platform_key == "darwin":
            candidates = [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "google-chrome",
                "chromium",
            ]
        elif platform_key == "win32":
            candidates = [
                "chrome.exe",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                "google-chrome",
                "chrome",
            ]
        else:
            candidates = [
                "google-chrome",
                "google-chrome-stable",
                "chromium",
                "chromium-browser",
                "/usr/bin/google-chrome",
                "/usr/bin/chromium",
                "/usr/bin/chromium-browser",
            ]
        args = []
        if profile_dir:
            args.append(f"--user-data-dir={profile_dir}")
        if launch_mode == "automation":
            args.append(f"--remote-debugging-port={debug_port}")
        args.extend(
            [
                "--no-first-run",
                "--no-default-browser-check",
                target_url,
            ]
        )
        return {
            "isolation_supported": True,
            "isolation_mode": "profile_dir",
            "executable_candidates": candidates,
            "args": args,
            "env_overrides": {},
            "command_preview": _format_command_preview(candidates[0], args, {}, platform_key),
            "warning": "",
            "manual_steps": [],
        }

    if browser == "edge":
        if platform_key == "darwin":
            candidates = [
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "microsoft-edge",
            ]
        elif platform_key == "win32":
            candidates = [
                "msedge.exe",
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                "microsoft-edge",
                "msedge",
            ]
        else:
            candidates = [
                "microsoft-edge",
                "microsoft-edge-stable",
                "microsoft-edge-beta",
                "/usr/bin/microsoft-edge",
            ]
        args = []
        if profile_dir:
            args.append(f"--user-data-dir={profile_dir}")
        if launch_mode == "automation":
            args.append(f"--remote-debugging-port={debug_port}")
        args.extend(
            [
                "--no-first-run",
                "--no-default-browser-check",
                target_url,
            ]
        )
        return {
            "isolation_supported": True,
            "isolation_mode": "profile_dir",
            "executable_candidates": candidates,
            "args": args,
            "env_overrides": {},
            "command_preview": _format_command_preview(candidates[0], args, {}, platform_key),
            "warning": "",
            "manual_steps": [],
        }

    return {
        "isolation_supported": False,
        "isolation_mode": "unsupported",
        "executable_candidates": [],
        "args": [],
        "env_overrides": {},
        "command_preview": "",
        "warning": f"不支持的浏览器类型：{browser}。",
        "manual_steps": [],
    }


_VALID_WINDOW_STATES = ("minimized", "normal", "unknown")
_WINDOW_STATES: dict[str, str] = {}
_WINDOW_STATES_LOCK = threading.Lock()


def _set_tracked_window_state(account_id: str, window_state: str) -> None:
    acc_id = str(account_id or "").strip()
    if not acc_id:
        return
    state = window_state if window_state in _VALID_WINDOW_STATES else "unknown"
    with _WINDOW_STATES_LOCK:
        _WINDOW_STATES[acc_id] = state


def _clear_tracked_window_state(account_id: str) -> None:
    acc_id = str(account_id or "").strip()
    if not acc_id:
        return
    with _WINDOW_STATES_LOCK:
        _WINDOW_STATES.pop(acc_id, None)


def _resolve_window_state(
    account_id: str,
    *,
    window_running: bool,
    automation_ready: bool,
) -> str:
    if not window_running:
        return "unknown"
    acc_id = str(account_id or "").strip()
    with _WINDOW_STATES_LOCK:
        tracked = _WINDOW_STATES.get(acc_id)
    if tracked in ("minimized", "normal"):
        return tracked
    if not automation_ready:
        return "normal"
    return "unknown"


def _resolve_extract_browser(acc: dict[str, Any]) -> str:
    """Return the browser engine usable for hidden token extraction, or '' if unavailable."""
    browser = str(acc.get("browser") or "").strip().lower()
    if browser in _VALID_AUTH_BROWSERS:
        return browser
    if browser == "api":
        auth_browser = str(acc.get("auth_browser") or "").strip().lower()
        if auth_browser in _VALID_AUTH_BROWSERS:
            return auth_browser
    return ""


def _slot_can_auto_extract_token(acc: dict[str, Any]) -> bool:
    """Return True if the slot has a supported browser engine and a persisted profile."""
    extract_browser = _resolve_extract_browser(acc)
    if not extract_browser:
        return False
    persisted, _ = _detect_session_persistence(
        {"browser": extract_browser, "profile_dir": acc.get("profile_dir") or ""}
    )
    return bool(persisted)


def _attach_launch_fields(
    acc: dict[str, Any],
    *,
    state_dir: str | Path | None = None,
    builtin_executable: str | None = None,
) -> dict[str, Any]:
    view = dict(acc)
    browser = str(view.get("browser") or "").strip().lower()
    auth_browser = str(view.get("auth_browser") or "").strip().lower()
    if auth_browser not in _VALID_AUTH_BROWSERS:
        auth_browser = ""
    view["auth_browser"] = auth_browser
    view["can_auto_extract_token"] = _slot_can_auto_extract_token(view)
    view["last_token_refresh_at"] = (
        view.get("last_token_refresh_at")
        if _parse_iso_utc(view.get("last_token_refresh_at")) is not None
        else None
    )
    view["last_token_refresh_error"] = redact_sensitive(
        str(view.get("last_token_refresh_error") or "").strip()
    )

    if browser == "api":
        meta = _inspect_api_cred_meta(state_dir, view)
        has_credentials = bool(meta["has_credentials"])
        has_cookies = bool(meta["has_cookies"])
        token_expires_at = meta["token_expires_at"]
        token_expired = bool(meta["token_expired"])
        token_expiry_unknown = bool(meta["token_expiry_unknown"])
        session_ready = bool(has_credentials and not token_expired)
        room_id_val = str(view.get("room_id") or "").strip()
        automation_ready = bool(session_ready and room_id_val)
        view["transport"] = "api"
        view["has_credentials"] = has_credentials
        if meta["credential_error_code"]:
            view["credential_error_code"] = meta["credential_error_code"]
        view["has_cookies"] = has_cookies
        view["token_expires_at"] = token_expires_at
        view["token_expired"] = token_expired
        view["token_expiry_unknown"] = token_expiry_unknown
        view["running_mode"] = "api" if session_ready else "none"
        view["automation_ready"] = automation_ready
        view["session_ready"] = session_ready
        view["launch_mode_hint"] = "api"
        auth_window_running = (
            bool(_profile_in_use(view.get("profile_dir"), browser=auth_browser))
            if auth_browser in _VALID_AUTH_BROWSERS and str(view.get("profile_dir") or "").strip()
            else False
        )
        view["executable"] = ""
        view["window_running"] = auth_window_running
        view["auth_window_running"] = auth_window_running
        view["window_state"] = "normal" if auth_window_running else "unknown"
        view["session_persisted"] = session_ready
        view["session_state"] = "saved" if session_ready else "not_logged_in"
        view["isolation_supported"] = True
        view["isolation_mode"] = "api"
        view["launch_command"] = ""
        view["launch_warning"] = ""
        view["manual_steps"] = []
        return view

    spec = build_launch_spec(view, state_dir=state_dir, builtin_executable=builtin_executable)
    automation_ready = _is_slot_automation_ready(view)
    session_persisted, session_state = _detect_session_persistence(view)
    window_running = (
        False
        if browser == "safari"
        else (automation_ready or _profile_in_use(view.get("profile_dir"), browser=browser))
    )
    token_expiry_unknown = False
    acc_id = str(view.get("id") or "").strip()
    if acc_id:
        try:
            vault_name = _cred_vault_name(_slot_vault_key(acc))
            if secret_vault_json_path(_root(state_dir), vault_name).is_file():
                token_expiry_unknown = bool(_inspect_api_cred_meta(state_dir, view)["token_expiry_unknown"])
        except Exception:
            token_expiry_unknown = False
    view["transport"] = "browser"
    view["token_expiry_unknown"] = token_expiry_unknown
    view["executable"] = (
        str(spec["executable_candidates"][0])
        if browser == "builtin" and spec["executable_candidates"]
        else ""
    )
    view["automation_ready"] = automation_ready
    view["window_running"] = window_running
    view["window_state"] = _resolve_window_state(
        str(view.get("id") or ""),
        window_running=window_running,
        automation_ready=automation_ready,
    )
    view["session_persisted"] = session_persisted
    view["session_state"] = session_state
    view["isolation_supported"] = bool(spec["isolation_supported"])
    view["isolation_mode"] = str(spec.get("isolation_mode") or "profile_dir")
    view["launch_command"] = str(spec["command_preview"])
    view["launch_warning"] = str(spec["warning"])
    view["manual_steps"] = list(spec.get("manual_steps") or [])
    return view


def _resolve_browser_executable(candidates: list[str], browser: str) -> str | None:
    extra: list[str] = []
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            if browser == "chrome":
                extra.append(str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe"))
            elif browser == "edge":
                extra.append(str(Path(local_app) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    for cand in [*candidates, *extra]:
        if not cand:
            continue
        has_sep = os.path.sep in cand or (os.altsep is not None and os.altsep in cand)
        if has_sep:
            p = Path(cand).expanduser()
            if p.is_file() and (os.name == "nt" or os.access(str(p), os.X_OK)):
                return str(p)
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": _SCHEMA_VERSION,
        "settings": {
            "auto_switch": True,
            "default_cooldown_minutes": _DEFAULT_COOLDOWN_MINUTES,
            "auto_launch_active_on_start": False,
            "auto_minimize_automation": True,
            "keep_only_active_running": True,
            "auto_refresh_tokens": _DEFAULT_AUTO_REFRESH_TOKENS,
            "token_refresh_lead_minutes": _DEFAULT_TOKEN_REFRESH_LEAD_MINUTES,
            "flaresolverr_url": "",
        },
        "accounts": [],
    }


def _validate_port(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"调试端口必须是 {_MIN_PORT}-{_MAX_PORT} 之间的整数。")
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"调试端口必须是 {_MIN_PORT}-{_MAX_PORT} 之间的整数。") from None
    if port < _MIN_PORT or port > _MAX_PORT:
        raise ValueError(f"调试端口超出范围，请填写 {_MIN_PORT}-{_MAX_PORT} 之间的端口。")
    return port


def _validate_cooldown_minutes(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"冷却分钟数必须是 {_MIN_COOLDOWN_MINUTES}-{_MAX_COOLDOWN_MINUTES} 之间的整数。")
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"冷却分钟数必须是 {_MIN_COOLDOWN_MINUTES}-{_MAX_COOLDOWN_MINUTES} 之间的整数。") from None
    if minutes < _MIN_COOLDOWN_MINUTES or minutes > _MAX_COOLDOWN_MINUTES:
        raise ValueError(
            f"冷却分钟数超出范围，请填写 {_MIN_COOLDOWN_MINUTES}-{_MAX_COOLDOWN_MINUTES} 分钟。"
        )
    return minutes


def _validate_priority(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("优先级必须是整数。")
    if value is None or value == "":
        return _DEFAULT_PRIORITY
    try:
        prio = int(value)
    except (TypeError, ValueError):
        raise ValueError("优先级必须是整数。") from None
    if prio < 0 or prio > 9999:
        raise ValueError("优先级范围为 0-9999（数值越小优先级越高）。")
    return prio


def _validate_browser(value: Any) -> str:
    browser = str(value or _DEFAULT_BROWSER).strip().lower()
    if browser not in _VALID_BROWSERS:
        allowed = " / ".join(_VALID_BROWSERS)
        raise ValueError(f"不支持的浏览器类型，仅支持：{allowed}。")
    return browser


def _validate_auth_browser(value: Any) -> str:
    raw = str(value if value is not None else "").strip().lower()
    if not raw:
        return ""
    if raw not in _VALID_AUTH_BROWSERS:
        allowed = " / ".join(_VALID_AUTH_BROWSERS)
        raise ValueError(f"不支持的认证浏览器类型，仅支持：{allowed}。")
    return raw


def _validate_token_refresh_lead_minutes(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(
            f"令牌提前续期分钟数必须是 {_MIN_TOKEN_REFRESH_LEAD_MINUTES}-{_MAX_TOKEN_REFRESH_LEAD_MINUTES} 之间的整数。"
        )
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"令牌提前续期分钟数必须是 {_MIN_TOKEN_REFRESH_LEAD_MINUTES}-{_MAX_TOKEN_REFRESH_LEAD_MINUTES} 之间的整数。"
        ) from None
    if minutes < _MIN_TOKEN_REFRESH_LEAD_MINUTES or minutes > _MAX_TOKEN_REFRESH_LEAD_MINUTES:
        raise ValueError(
            f"令牌提前续期分钟数超出范围，请填写 {_MIN_TOKEN_REFRESH_LEAD_MINUTES}-{_MAX_TOKEN_REFRESH_LEAD_MINUTES} 分钟。"
        )
    return minutes


def _validate_flaresolverr_url(value: Any) -> str:
    """Empty (off) or the http(s) base URL of a FlareSolverr-compatible solver."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("FlareSolverr 地址必须是字符串。")
    raw = value.strip().rstrip("/")
    if not raw:
        return ""
    parts = urlsplit(raw)
    if (
        len(raw) > 256
        or parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise ValueError("FlareSolverr 地址格式无效，请填写如 http://127.0.0.1:8191 的地址，留空表示不用。")
    return raw


def _cookie_refresher(state: dict[str, Any]) -> Any:
    """Cookie-based session refresh, routed through the configured FlareSolverr on Cloudflare blocks."""
    solver_url = str((state.get("settings") or {}).get("flaresolverr_url") or "")
    return functools.partial(refresh_session_token, solver_url=solver_url) if solver_url else refresh_session_token


def _validate_status(value: Any) -> str:
    status = str(value or "ready").strip().lower()
    if status not in _VALID_STATUSES:
        allowed = " / ".join(_VALID_STATUSES)
        raise ValueError(f"不支持的账号状态，仅支持：{allowed}。")
    return status


def _reject_credential_fields(payload: dict[str, Any]) -> None:
    lowered = {str(k).strip().lower() for k in payload.keys()}
    hit = lowered & _FORBIDDEN_CREDENTIAL_KEYS
    if hit:
        raise ValueError(
            "出于安全考虑，号池不保存明文密码、Cookie 或 Session Token，请改用独立浏览器 Profile 目录。"
        )


def _next_available_port(accounts: list[dict[str, Any]], start: int = _DEFAULT_START_PORT) -> int:
    used = {
        int(acc["debug_port"])
        for acc in accounts
        if isinstance(acc, dict) and isinstance(acc.get("debug_port"), int)
    }
    port = max(_MIN_PORT, start)
    while port <= _MAX_PORT:
        if port not in used:
            return port
        port += 1
    for fallback in range(_MIN_PORT, start):
        if fallback not in used:
            return fallback
    raise ValueError("没有可用的调试端口。")


def _normalize_account_record(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    acc_id = str(raw.get("id") or "").strip()
    label = str(raw.get("label") or "").strip()
    if not acc_id or not label:
        return None
    browser = str(raw.get("browser") or "firefox").strip().lower()
    if browser not in _VALID_BROWSERS:
        browser = "firefox"
    status = str(raw.get("status") or "ready").strip().lower()
    if status not in _VALID_STATUSES:
        status = "ready"
    try:
        debug_port = _validate_port(raw.get("debug_port"))
    except ValueError:
        return None
    try:
        priority = _validate_priority(raw.get("priority", _DEFAULT_PRIORITY))
    except ValueError:
        priority = _DEFAULT_PRIORITY
    hit_count = raw.get("limit_hit_count", 0)
    if isinstance(hit_count, bool) or not isinstance(hit_count, int) or hit_count < 0:
        hit_count = 0
    cooldown_until = raw.get("cooldown_until")
    if status != "cooldown" or _parse_iso_utc(cooldown_until) is None:
        cooldown_until = None
    last_used_at = raw.get("last_used_at")
    if _parse_iso_utc(last_used_at) is None:
        last_used_at = None
    created_at = raw.get("created_at") if _parse_iso_utc(raw.get("created_at")) else None
    updated_at = raw.get("updated_at") if _parse_iso_utc(raw.get("updated_at")) else None
    try:
        safari_profile = _validate_safari_profile(raw.get("safari_profile"), required=False)
    except ValueError:
        safari_profile = ""
    try:
        dot_url = _validate_dot_url(raw.get("dot_url"))
    except ValueError:
        dot_url = ""
    try:
        room_id = _validate_room_id(raw.get("room_id"))
    except ValueError:
        room_id = ""
    try:
        dot_id = _validate_meta_str(raw.get("dot_id"), field_label="dot_id", max_len=128)
    except ValueError:
        dot_id = ""
    try:
        chatgpt_account_id = _validate_meta_str(
            raw.get("chatgpt_account_id"), field_label="chatgpt_account_id", max_len=128
        )
    except ValueError:
        chatgpt_account_id = ""
    try:
        account_email = _validate_meta_str(
            raw.get("account_email"), field_label="account_email", max_len=254
        )
    except ValueError:
        account_email = ""
    token_expires_at = (
        raw.get("token_expires_at") if _parse_iso_utc(raw.get("token_expires_at")) else None
    )
    try:
        auth_browser = _validate_auth_browser(raw.get("auth_browser"))
    except ValueError:
        auth_browser = ""
    last_token_refresh_at = (
        raw.get("last_token_refresh_at")
        if _parse_iso_utc(raw.get("last_token_refresh_at"))
        else None
    )
    last_token_refresh_error = redact_sensitive(
        str(raw.get("last_token_refresh_error") or "").strip()
    )[:256]
    token_refresh_backoff_until = (
        raw.get("token_refresh_backoff_until")
        if _parse_iso_utc(raw.get("token_refresh_backoff_until"))
        else None
    )
    # Old records must have a stable identity even across read-only loads. Once
    # saved this field is immutable; a fresh creation always receives a random UID.
    slot_uid = str(raw.get("slot_uid") or "").strip() or uuid.uuid5(
        uuid.NAMESPACE_URL, "dotweb2pc:legacy:" + json.dumps([acc_id, created_at])
    ).hex
    raw_cred_ver = raw.get("cred_version", 0)
    cred_version = (
        raw_cred_ver
        if isinstance(raw_cred_ver, int) and not isinstance(raw_cred_ver, bool) and raw_cred_ver >= 0
        else 0
    )
    return {
        "id": acc_id,
        "slot_uid": slot_uid,
        "vault_key_kind": raw.get("vault_key_kind", "id"),
        "cred_version": cred_version,
        "label": label,
        "browser": browser,
        "auth_browser": auth_browser,
        "profile_dir": str(raw.get("profile_dir") or "").strip(),
        "safari_profile": safari_profile,
        "dot_url": dot_url,
        "room_id": room_id,
        "dot_id": dot_id,
        "chatgpt_account_id": chatgpt_account_id,
        "account_email": account_email,
        "token_expires_at": token_expires_at,
        "last_token_refresh_at": last_token_refresh_at,
        "last_token_refresh_error": last_token_refresh_error,
        "token_refresh_backoff_until": token_refresh_backoff_until,
        "debug_port": debug_port,
        "status": status,
        "cooldown_until": cooldown_until,
        "limit_reason": str(raw.get("limit_reason") or "").strip(),
        "priority": priority,
        "last_used_at": last_used_at,
        "limit_hit_count": hit_count,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _load_state_unlocked(path: Path) -> tuple[dict[str, Any], bool]:
    """Load pool JSON state. Returns (state, file_existed)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return _default_state(), False
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("号池配置文件目标不是普通文件。")
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError:
        raise ValueError("号池配置文件不是有效的 JSON。") from None
    if not isinstance(raw, dict):
        raise ValueError("号池配置格式无效。")

    state = _default_state()
    raw_settings = raw.get("settings")
    if isinstance(raw_settings, dict):
        if isinstance(raw_settings.get("auto_switch"), bool):
            state["settings"]["auto_switch"] = raw_settings["auto_switch"]
        if "default_cooldown_minutes" in raw_settings:
            try:
                state["settings"]["default_cooldown_minutes"] = _validate_cooldown_minutes(
                    raw_settings["default_cooldown_minutes"]
                )
            except ValueError:
                pass
        if isinstance(raw_settings.get("auto_launch_active_on_start"), bool):
            state["settings"]["auto_launch_active_on_start"] = raw_settings["auto_launch_active_on_start"]
        if isinstance(raw_settings.get("auto_minimize_automation"), bool):
            state["settings"]["auto_minimize_automation"] = raw_settings["auto_minimize_automation"]
        if isinstance(raw_settings.get("keep_only_active_running"), bool):
            state["settings"]["keep_only_active_running"] = raw_settings["keep_only_active_running"]
        if isinstance(raw_settings.get("auto_refresh_tokens"), bool):
            state["settings"]["auto_refresh_tokens"] = raw_settings["auto_refresh_tokens"]
        if "token_refresh_lead_minutes" in raw_settings:
            try:
                state["settings"]["token_refresh_lead_minutes"] = _validate_token_refresh_lead_minutes(
                    raw_settings["token_refresh_lead_minutes"]
                )
            except ValueError:
                pass
        if "flaresolverr_url" in raw_settings:
            with contextlib.suppress(ValueError):
                state["settings"]["flaresolverr_url"] = _validate_flaresolverr_url(raw_settings["flaresolverr_url"])

    raw_accounts = raw.get("accounts")
    if isinstance(raw_accounts, list):
        seen_ids: set[str] = set()
        seen_ports: set[int] = set()
        for item in raw_accounts:
            norm = _normalize_account_record(item)
            if norm is None:
                continue
            if norm["id"] in seen_ids or norm["debug_port"] in seen_ports:
                continue
            seen_ids.add(norm["id"])
            seen_ports.add(norm["debug_port"])
            state["accounts"].append(norm)
    return state, True


def _save_state_unlocked(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, state, mode_override=0o600)


def _set_slot_status(acc: dict[str, Any], status: str) -> None:
    if acc.get("status") != status:
        acc["status"] = status
        acc["cred_version"] = int(acc.get("cred_version") or 0) + 1


def _recover_expired_cooldowns(state: dict[str, Any], now: datetime) -> list[str]:
    """Auto-recover any cooldown slots whose cooldown_until <= now."""
    recovered: list[str] = []
    now_iso = _iso_utc(now)
    for acc in state["accounts"]:
        if acc.get("status") != "cooldown":
            continue
        until = _parse_iso_utc(acc.get("cooldown_until"))
        if until is None or until <= now:
            _set_slot_status(acc, "ready")
            acc["cooldown_until"] = None
            acc["limit_reason"] = ""
            acc["updated_at"] = now_iso
            recovered.append(acc["id"])
    return recovered


def _account_sort_key(acc: dict[str, Any]) -> tuple[int, str, str, str]:
    """Sort candidates by priority ascending, then oldest/unset last_used_at."""
    return (
        int(acc.get("priority", _DEFAULT_PRIORITY)),
        acc.get("last_used_at") or "",
        acc.get("created_at") or "",
        acc.get("id") or "",
    )


def _find_account(state: dict[str, Any], account_id: str) -> dict[str, Any] | None:
    for acc in state["accounts"]:
        if acc["id"] == account_id:
            return acc
    return None


def _matches_slot_generation(
    target: dict[str, Any] | None,
    expected_slot_uid: str | None,
    expected_cred_version: int | None,
) -> bool:
    """Compare supplied preconditions, distinguishing a missing UID from an empty one."""
    if target is None:
        return False
    cur_uid = str(target.get("slot_uid") or "").strip()
    if expected_slot_uid is not None:
        if cur_uid != str(expected_slot_uid).strip():
            return False
    elif expected_cred_version is not None and cur_uid:
        return False
    if expected_cred_version is None:
        return True
    raw_ver = target.get("cred_version", 0)
    cur_ver = raw_ver if type(raw_ver) is int else 0
    return type(expected_cred_version) is int and cur_ver == expected_cred_version


def _find_active(state: dict[str, Any]) -> dict[str, Any] | None:
    for acc in state["accounts"]:
        if acc.get("status") == "active":
            return acc
    return None


def _demote_other_active(state: dict[str, Any], keep_id: str | None, now_iso: str) -> None:
    for acc in state["accounts"]:
        if acc.get("status") == "active" and acc["id"] != keep_id:
            _set_slot_status(acc, "ready")
            acc["updated_at"] = now_iso


def _copy_account(
    acc: dict[str, Any] | None,
    *,
    state_dir: str | Path | None = None,
    builtin_executable: str | None = None,
) -> dict[str, Any] | None:
    return (
        _attach_launch_fields(acc, state_dir=state_dir, builtin_executable=builtin_executable)
        if acc is not None
        else None
    )


def _build_status_response(
    state: dict[str, Any],
    *,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    has_builtin = any(
        str(acc.get("browser") or "").strip().lower() == "builtin"
        for acc in state["accounts"]
    )
    builtin_exe = _resolve_builtin_executable_once(state_dir) if has_builtin else ""
    accounts = [
        _attach_launch_fields(acc, state_dir=state_dir, builtin_executable=builtin_exe)
        for acc in state["accounts"]
    ]
    counts = {"total": len(accounts), "active": 0, "ready": 0, "cooldown": 0, "disabled": 0}
    persistence_summary = {
        "total": len(accounts),
        "saved": 0,
        "not_logged_in": 0,
        "managed_by_safari": 0,
        "running": 0,
        "automation_ready": 0,
    }
    active_acc: dict[str, Any] | None = None
    for acc in accounts:
        st = acc.get("status", "ready")
        if st in counts:
            counts[st] += 1
        if st == "active" and active_acc is None:
            active_acc = dict(acc)
        sess_state = acc.get("session_state", "not_logged_in")
        if sess_state in ("saved", "not_logged_in", "managed_by_safari"):
            persistence_summary[sess_state] += 1
        if acc.get("window_running"):
            persistence_summary["running"] += 1
        if acc.get("automation_ready"):
            persistence_summary["automation_ready"] += 1
    settings_copy = dict(state["settings"])
    return {
        "ok": True,
        "settings": settings_copy,
        "auto_minimize_automation": bool(settings_copy.get("auto_minimize_automation", True)),
        "keep_only_active_running": bool(settings_copy.get("keep_only_active_running", True)),
        "accounts": accounts,
        "active_account": active_acc,
        "summary": counts,
        "persistence_summary": persistence_summary,
        "next_suggested_port": _next_available_port(accounts),
    }


def detect_quota_exhausted(text: str) -> dict[str, Any]:
    """Detect common ChatGPT / Dot quota exhaustion messages (EN & ZH)."""
    if not isinstance(text, str) or not text.strip():
        return {
            "exhausted": False,
            "matched_pattern": "",
            "suggested_cooldown_minutes": 0,
        }
    for name, pattern, suggested_minutes in _QUOTA_PATTERNS:
        match = pattern.search(text)
        if match:
            return {
                "exhausted": True,
                "matched_pattern": name,
                "suggested_cooldown_minutes": suggested_minutes,
            }
    return {
        "exhausted": False,
        "matched_pattern": "",
        "suggested_cooldown_minutes": 0,
    }


def get_pool_status(
    state_dir: str | Path | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return full account pool status after auto-recovering expired cooldowns."""
    path = _pool_path(state_dir)
    current = _utc_now(now)
    with get_file_lock(path):
        state, existed = _load_state_unlocked(path)
        recovered = _recover_expired_cooldowns(state, current)
        if recovered and existed:
            _save_state_unlocked(path, state)
        snapshot = copy.deepcopy(state)
    _autofill_dot_urls(state_dir, snapshot["accounts"])
    return _build_status_response(snapshot, state_dir=state_dir)


def resolve_active_account(
    state_dir: str | Path | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Return target launch/connection parameters for the currently active slot."""
    path = _pool_path(state_dir)
    current = _utc_now(now)
    with get_file_lock(path):
        state, existed = _load_state_unlocked(path)
        recovered = _recover_expired_cooldowns(state, current)
        active = _find_active(state)
        promoted = False
        if active is None:
            ready = [a for a in state["accounts"] if a["status"] == "ready"]
            ready.sort(key=_account_sort_key)
            candidate = ready[0] if ready else None
            if candidate is not None:
                _set_slot_status(candidate, "active")
                candidate["last_used_at"] = _iso_utc(current)
                active = candidate
                promoted = True
        if (recovered or promoted) and existed:
            _save_state_unlocked(path, state)
        active_snapshot = copy.deepcopy(active) if active is not None else None
    if active_snapshot is None:
        return None
    _autofill_dot_urls(state_dir, [active_snapshot])
    view = _attach_launch_fields(active_snapshot, state_dir=state_dir)
    browser = str(active_snapshot.get("browser") or "").strip().lower()
    result: dict[str, Any] = {
        "id": view["id"],
        "slot_uid": view["slot_uid"],
        "cred_version": view["cred_version"],
        "label": view["label"],
        "browser": view["browser"],
        "transport": view["transport"],
        "executable": view["executable"],
        "automation_ready": view["automation_ready"],
        "window_running": view["window_running"],
        "window_state": view["window_state"],
        "session_persisted": view["session_persisted"],
        "session_state": view["session_state"],
        "profile_dir": view["profile_dir"],
        "safari_profile": view.get("safari_profile", ""),
        "dot_url": view.get("dot_url", ""),
        "room_id": view.get("room_id", ""),
        "dot_id": view.get("dot_id", ""),
        "auth_browser": view.get("auth_browser", ""),
        "can_auto_extract_token": bool(view.get("can_auto_extract_token", False)),
        "token_expiry_unknown": bool(view.get("token_expiry_unknown", False)),
        "last_token_refresh_at": view.get("last_token_refresh_at"),
        "last_token_refresh_error": view.get("last_token_refresh_error", ""),
        "chatgpt_account_id": view.get("chatgpt_account_id", ""),
        "account_email": view.get("account_email", ""),
        "token_expires_at": view.get("token_expires_at"),
        "debug_port": view["debug_port"],
        "status": view["status"],
        "isolation_supported": view["isolation_supported"],
        "isolation_mode": view["isolation_mode"],
        "launch_command": view["launch_command"],
        "launch_warning": view["launch_warning"],
        "manual_steps": view["manual_steps"],
    }
    if browser == "api":
        result.update(
            {
                "has_credentials": view["has_credentials"],
                "has_cookies": view["has_cookies"],
                "token_expired": view["token_expired"],
                "running_mode": view["running_mode"],
                "session_ready": view["session_ready"],
                "launch_mode_hint": view["launch_mode_hint"],
            }
        )
    return result


def update_pool_settings(
    state_dir: str | Path | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Update pool-level settings."""
    if not isinstance(payload, dict):
        raise ValueError("设置参数必须是对象。")
    _reject_credential_fields(payload)
    allowed = {
        "auto_switch",
        "default_cooldown_minutes",
        "auto_launch_active_on_start",
        "auto_minimize_automation",
        "keep_only_active_running",
        "auto_refresh_tokens",
        "token_refresh_lead_minutes",
        "flaresolverr_url",
    }
    unknown = set(payload.keys()) - allowed
    if unknown:
        raise ValueError("包含不支持的号池设置字段。")

    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        _recover_expired_cooldowns(state, _utc_now())
        if "auto_switch" in payload:
            if type(payload["auto_switch"]) is not bool:
                raise ValueError("auto_switch 必须是布尔值。")
            state["settings"]["auto_switch"] = payload["auto_switch"]
        if "default_cooldown_minutes" in payload:
            state["settings"]["default_cooldown_minutes"] = _validate_cooldown_minutes(
                payload["default_cooldown_minutes"]
            )
        if "auto_launch_active_on_start" in payload:
            if type(payload["auto_launch_active_on_start"]) is not bool:
                raise ValueError("auto_launch_active_on_start 必须是布尔值。")
            state["settings"]["auto_launch_active_on_start"] = payload["auto_launch_active_on_start"]
        if "auto_minimize_automation" in payload:
            if type(payload["auto_minimize_automation"]) is not bool:
                raise ValueError("auto_minimize_automation 必须是布尔值。")
            state["settings"]["auto_minimize_automation"] = payload["auto_minimize_automation"]
        if "keep_only_active_running" in payload:
            if type(payload["keep_only_active_running"]) is not bool:
                raise ValueError("keep_only_active_running 必须是布尔值。")
            state["settings"]["keep_only_active_running"] = payload["keep_only_active_running"]
        if "auto_refresh_tokens" in payload:
            if type(payload["auto_refresh_tokens"]) is not bool:
                raise ValueError("auto_refresh_tokens 必须是布尔值。")
            state["settings"]["auto_refresh_tokens"] = payload["auto_refresh_tokens"]
        if "token_refresh_lead_minutes" in payload:
            state["settings"]["token_refresh_lead_minutes"] = _validate_token_refresh_lead_minutes(
                payload["token_refresh_lead_minutes"]
            )
        if "flaresolverr_url" in payload:
            state["settings"]["flaresolverr_url"] = _validate_flaresolverr_url(payload["flaresolverr_url"])
        _save_state_unlocked(path, state)
        snapshot = copy.deepcopy(state)
    return _build_status_response(snapshot, state_dir=state_dir)


def upsert_account(
    state_dir: str | Path | None,
    payload: dict[str, Any],
    *,
    now: datetime | None = None,
    require_existing: bool = False,
    require_new: bool = False,
    expected_slot_uid: str | None = None,
    expected_cred_version: int | None = None,
) -> dict[str, Any]:
    """Create or update a slot, optionally requiring create-only or update-only semantics."""
    if require_new and require_existing:
        raise ValueError("require_new 与 require_existing 不能同时为 True。")
    if not isinstance(payload, dict):
        raise ValueError("账号参数必须是对象。")
    _reject_credential_fields(payload)

    raw_exp_uid = expected_slot_uid if expected_slot_uid is not None else payload.get("expected_slot_uid")
    raw_exp_ver = (
        expected_cred_version
        if expected_cred_version is not None
        else payload.get("expected_cred_version")
    )
    norm_exp_uid, norm_exp_ver = _parse_expected_generation(raw_exp_uid, raw_exp_ver)

    current = _utc_now(now)
    now_iso = _iso_utc(current)
    path = _pool_path(state_dir)

    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        raw_id = payload.get("id")
        acc_id = str(raw_id).strip() if raw_id is not None else ""
        existing = _find_account(state, acc_id) if acc_id else None

        if require_existing and existing is None:
            raise ValueError("未找到指定账号槽位，账号不存在或已被删除。")
        if require_new and existing is not None:
            raise DotApiError("账号槽位已存在，已取消新建。", code="ACCOUNT_EXISTS", status=409)

        _recover_expired_cooldowns(state, current)
        _check_expected_generation(
            existing,
            norm_exp_uid,
            norm_exp_ver,
            error_message="账号槽位已发生并发变更或重建，已放弃写入过时配置。",
        )
        if existing is not None:
            slot_uid = existing["slot_uid"]
        else:
            slot_uid = uuid.uuid4().hex
            if not acc_id:
                acc_id = f"acc_{slot_uid}"
                if _find_account(state, acc_id) is not None:
                    if require_new:
                        raise DotApiError("分配的账号 ID 已存在，请重试。", code="ACCOUNT_EXISTS", status=409)
                    raise ValueError(f"账号 ID「{acc_id}」已存在。")

        label = str(payload.get("label") if "label" in payload else (existing["label"] if existing else "")).strip()
        if not label:
            raise ValueError("请填写账号别名。")
        if len(label) > 64:
            raise ValueError("账号别名长度不能超过 64 个字符。")

        browser_raw = payload.get("browser") if "browser" in payload else (existing["browser"] if existing else _DEFAULT_BROWSER)
        browser = _validate_browser(browser_raw)

        if "auth_browser" in payload:
            auth_browser = _validate_auth_browser(payload.get("auth_browser"))
        elif existing is not None:
            existing_auth_browser = _validate_auth_browser(existing.get("auth_browser"))
            existing_browser = str(existing.get("browser") or "").strip().lower()
            if browser == "api" and not existing_auth_browser and existing_browser in _VALID_AUTH_BROWSERS:
                auth_browser = existing_browser
            else:
                auth_browser = existing_auth_browser
        else:
            auth_browser = "builtin" if browser == "api" else ""

        safari_profile_raw = payload.get("safari_profile") if "safari_profile" in payload else (
            existing.get("safari_profile", "") if existing else ""
        )
        safari_profile = _validate_safari_profile(safari_profile_raw, required=(browser == "safari"))

        dot_url_raw = payload.get("dot_url") if "dot_url" in payload else (
            existing.get("dot_url", "") if existing else ""
        )
        dot_url = _validate_dot_url(dot_url_raw)

        room_id_raw = payload.get("room_id") if "room_id" in payload else (
            existing.get("room_id", "") if existing else ""
        )
        room_id = _validate_room_id(room_id_raw)

        dot_id_raw = payload.get("dot_id") if "dot_id" in payload else (
            existing.get("dot_id", "") if existing else ""
        )
        dot_id = _validate_meta_str(dot_id_raw, field_label="dot_id", max_len=128)

        chatgpt_account_id_raw = (
            payload.get("chatgpt_account_id")
            if "chatgpt_account_id" in payload
            else (existing.get("chatgpt_account_id", "") if existing else "")
        )
        chatgpt_account_id = _validate_meta_str(
            chatgpt_account_id_raw, field_label="chatgpt_account_id", max_len=128
        )

        account_email_raw = (
            payload.get("account_email")
            if "account_email" in payload
            else (existing.get("account_email", "") if existing else "")
        )
        account_email = _validate_meta_str(
            account_email_raw, field_label="account_email", max_len=254
        )

        token_expires_raw = (
            payload.get("token_expires_at")
            if "token_expires_at" in payload
            else (existing.get("token_expires_at") if existing else None)
        )
        token_expires_at = (
            _iso_utc(_parse_iso_utc(token_expires_raw))  # type: ignore[arg-type]
            if _parse_iso_utc(token_expires_raw) is not None
            else None
        )

        profile_raw = payload.get("profile_dir") if "profile_dir" in payload else (
            existing["profile_dir"] if existing else ""
        )
        profile_dir = str(profile_raw or "").strip()
        if "\x00" in profile_dir or profile_dir.startswith("-"):
            raise ValueError("Profile 目录路径包含非法字符或不能以 '-' 开头。")
        if not profile_dir:
            if existing is not None and existing.get("profile_dir"):
                profile_dir = existing["profile_dir"]
            elif browser == "api":
                profile_dir = (
                    _default_profile_dir(state_dir, acc_id, auth_browser, slot_uid=slot_uid)
                    if auth_browser
                    else ""
                )
            else:
                profile_dir = _default_profile_dir(state_dir, acc_id, browser, slot_uid=slot_uid)

        if "debug_port" in payload and payload["debug_port"] not in (None, ""):
            debug_port = _validate_port(payload["debug_port"])
        elif existing is not None:
            debug_port = existing["debug_port"]
        else:
            debug_port = _next_available_port(state["accounts"])

        for other in state["accounts"]:
            if existing is not None and other["id"] == existing["id"]:
                continue
            if other["debug_port"] == debug_port:
                raise ValueError(f"调试端口 {debug_port} 已被账号「{other['label']}」占用，请更换端口。")

        priority_raw = payload.get("priority") if "priority" in payload else (
            existing["priority"] if existing else _DEFAULT_PRIORITY
        )
        priority = _validate_priority(priority_raw)

        if "status" in payload and payload["status"] not in (None, ""):
            status = _validate_status(payload["status"])
        elif existing is not None:
            status = existing["status"]
        else:
            status = "active" if _find_active(state) is None else "ready"

        if existing is not None:
            raw_ver = existing.get("cred_version", 0)
            cred_version = (
                raw_ver
                if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) and raw_ver >= 0
                else 0
            )
            binding_changed = (
                browser != str(existing.get("browser") or "").strip().lower()
                or status != existing["status"]
                or debug_port != existing["debug_port"]
                or dot_url != existing["dot_url"]
                or priority != existing["priority"]
                or auth_browser != str(existing.get("auth_browser") or "").strip().lower()
                or profile_dir != str(existing.get("profile_dir") or "").strip()
                or safari_profile != str(existing.get("safari_profile") or "").strip()
                or room_id != str(existing.get("room_id") or "").strip()
                or chatgpt_account_id != str(existing.get("chatgpt_account_id") or "").strip()
                or account_email != str(existing.get("account_email") or "").strip()
            )
            if binding_changed:
                cred_version += 1
            cooldown_until = existing.get("cooldown_until")
            limit_reason = existing.get("limit_reason", "")
            last_used_at = existing.get("last_used_at")
            limit_hit_count = existing.get("limit_hit_count", 0)
            created_at = existing.get("created_at") or now_iso
            last_token_refresh_at = existing.get("last_token_refresh_at")
            last_token_refresh_error = existing.get("last_token_refresh_error", "")
            token_refresh_backoff_until = existing.get("token_refresh_backoff_until")
        else:
            cred_version = 0
            cooldown_until = None
            limit_reason = ""
            last_used_at = None
            limit_hit_count = 0
            created_at = now_iso
            last_token_refresh_at = None
            last_token_refresh_error = ""
            token_refresh_backoff_until = None

        if status == "cooldown":
            if "cooldown_until" in payload and payload["cooldown_until"]:
                parsed_until = _parse_iso_utc(payload["cooldown_until"])
                if parsed_until is None:
                    raise ValueError("cooldown_until 不是有效的 ISO 时间格式。")
                cooldown_until = _iso_utc(parsed_until)
            elif not cooldown_until:
                default_mins = state["settings"]["default_cooldown_minutes"]
                cooldown_until = _iso_utc(current + timedelta(minutes=default_mins))
            if "limit_reason" in payload:
                limit_reason = str(payload.get("limit_reason") or "").strip()
        else:
            cooldown_until = None
            if status in ("active", "ready"):
                limit_reason = ""

        if status == "active":
            _demote_other_active(state, acc_id, now_iso)
            if last_used_at is None or (existing is not None and existing["status"] != "active"):
                last_used_at = now_iso

        record = {
            "id": acc_id,
            "slot_uid": slot_uid,
            "vault_key_kind": existing.get("vault_key_kind", "id") if existing else "slot_uid",
            "cred_version": cred_version,
            "label": label,
            "browser": browser,
            "auth_browser": auth_browser,
            "profile_dir": profile_dir,
            "safari_profile": safari_profile,
            "dot_url": dot_url,
            "room_id": room_id,
            "dot_id": dot_id,
            "chatgpt_account_id": chatgpt_account_id,
            "account_email": account_email,
            "token_expires_at": token_expires_at,
            "last_token_refresh_at": last_token_refresh_at,
            "last_token_refresh_error": last_token_refresh_error,
            "token_refresh_backoff_until": token_refresh_backoff_until,
            "debug_port": debug_port,
            "status": status,
            "cooldown_until": cooldown_until,
            "limit_reason": limit_reason,
            "priority": priority,
            "last_used_at": last_used_at,
            "limit_hit_count": limit_hit_count,
            "created_at": created_at,
            "updated_at": now_iso,
        }

        _checked_vault_key(state_dir, state, record, creating=existing is None)
        if existing is not None:
            idx = state["accounts"].index(existing)
            state["accounts"][idx] = record
        else:
            state["accounts"].append(record)

        _save_state_unlocked(path, state)
        snapshot = copy.deepcopy(state)
    pool = _build_status_response(snapshot, state_dir=state_dir)
    account_view = next((acc for acc in pool["accounts"] if acc["id"] == acc_id), None)
    if account_view is None:
        account_view = _attach_launch_fields(record, state_dir=state_dir)
    return {
        "ok": True,
        "account": dict(account_view),
        "pool": pool,
    }


def delete_account(
    state_dir: str | Path | None,
    account_id: str,
    *,
    expected_slot_uid: str | None = None,
    expected_cred_version: int | None = None,
) -> dict[str, Any]:
    """Delete only the generation confirmed by the caller, when supplied."""
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")
    path = _pool_path(state_dir)
    with get_file_lock(path):
        norm_uid, norm_ver = _parse_expected_generation(expected_slot_uid, expected_cred_version)
        state, _ = _load_state_unlocked(path)
        existing = _find_account(state, target_id)
        _check_expected_generation(
            existing, norm_uid, norm_ver,
            error_message="账号槽位已变更或被删除，已取消删除，请刷新后重新确认。",
        )
        if existing is None:
            raise ValueError("未找到指定账号槽位。")
        _recover_expired_cooldowns(state, _utc_now())
        try:
            with _credential_change(state_dir, state, existing, None):
                snapshot = copy.deepcopy(state)
                snapshot["accounts"].remove(existing)
                _save_state_unlocked(path, snapshot)
        except (OSError, ValueError, RuntimeError) as exc:
            code = exc.code if isinstance(exc, DotApiError) else "CREDENTIAL_DELETE_FAILED"
            return {
                "ok": False,
                "deleted_id": "",
                "error_code": code,
                "error": (
                    str(exc) if isinstance(exc, DotApiError)
                    else "未能安全清除该槽位的加密凭据或提交删除，已保留槽位记录以便重试。"
                ),
                "pool": _build_status_response(state, state_dir=state_dir),
            }
    _clear_tracked_window_state(target_id)
    return {
        "ok": True,
        "deleted_id": target_id,
        "pool": _build_status_response(snapshot, state_dir=state_dir),
    }


def activate_account(
    state_dir: str | Path | None,
    account_id: str,
    *,
    now: datetime | None = None,
    auto_launch: bool = False,
) -> dict[str, Any]:
    """Manually switch active account; clears cooldown if target was cooling down."""
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")
    current = _utc_now(now)
    now_iso = _iso_utc(current)
    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        _recover_expired_cooldowns(state, current)
        target = _find_account(state, target_id)
        if target is None:
            raise ValueError("未找到指定账号槽位。")
        if target["status"] == "disabled":
            raise ValueError("该账号已禁用，请先恢复或启用后再切换。")
        _demote_other_active(state, target_id, now_iso)
        _set_slot_status(target, "active")
        target["cooldown_until"] = None
        target["limit_reason"] = ""
        target["last_used_at"] = now_iso
        target["updated_at"] = now_iso
        keep_only_active = bool(state["settings"].get("keep_only_active_running", True))
        _save_state_unlocked(path, state)
        snapshot = copy.deepcopy(state)
        target_snapshot = copy.deepcopy(target)

    stopped_inactive_ids: list[str] = []
    if keep_only_active:
        stop_res = stop_inactive_automation_accounts(state_dir, keep_account_id=target_id)
        stopped_inactive_ids = list(stop_res.get("stopped_ids") or [])

    launch_result: dict[str, Any] | None = None
    if auto_launch and str(target_snapshot.get("browser") or "").strip().lower() not in ("safari", "api"):
        if not _is_slot_window_running(target_snapshot):
            launch_result = launch_account_browser(state_dir, target_id, mode="automation")

    pool = _build_status_response(snapshot, state_dir=state_dir)
    active_view = next((acc for acc in pool["accounts"] if acc["id"] == target_id), None)
    if active_view is None:
        active_view = _attach_launch_fields(target_snapshot, state_dir=state_dir)
    result: dict[str, Any] = {
        "ok": True,
        "active_account": dict(active_view),
        "stopped_inactive_accounts": stopped_inactive_ids,
        "pool": pool,
    }
    if auto_launch:
        result["launch_result"] = launch_result
    return result


def recover_account(
    state_dir: str | Path | None,
    account_id: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Manually recover a cooldown (or disabled) account back to ready."""
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")
    current = _utc_now(now)
    now_iso = _iso_utc(current)
    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        _recover_expired_cooldowns(state, current)
        target = _find_account(state, target_id)
        if target is None:
            raise ValueError("未找到指定账号槽位。")
        if target["status"] != "active":
            _set_slot_status(target, "ready")
        target["cooldown_until"] = None
        target["limit_reason"] = ""
        target["updated_at"] = now_iso
        _save_state_unlocked(path, state)
        snapshot = copy.deepcopy(state)
        target_snapshot = copy.deepcopy(target)
    pool = _build_status_response(snapshot, state_dir=state_dir)
    account_view = next((acc for acc in pool["accounts"] if acc["id"] == target_id), None)
    if account_view is None:
        account_view = _attach_launch_fields(target_snapshot, state_dir=state_dir)
    return {
        "ok": True,
        "account": dict(account_view),
        "pool": pool,
    }


def report_quota_exhausted(
    state_dir: str | Path | None,
    account_id: str | None = None,
    reason: str = "",
    cooldown_minutes: int | None = None,
    *,
    now: datetime | None = None,
    _include_pool: bool = False,
) -> dict[str, Any]:
    """Mark an account as cooldown and auto-switch to the next ready slot if enabled."""
    current = _utc_now(now)
    now_iso = _iso_utc(current)
    path = _pool_path(state_dir)

    no_active = False
    target_id: str | None = None
    active_id: str | None = None
    previous_raw: dict[str, Any] | None = None
    active_raw: dict[str, Any] | None = None
    switched = False
    message = ""
    remaining_ready = 0
    keep_only_active = True

    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        _recover_expired_cooldowns(state, current)

        if account_id is not None and str(account_id).strip():
            target = _find_account(state, str(account_id).strip())
            if target is None:
                raise ValueError("未找到指定账号槽位。")
        else:
            target = _find_active(state)
            if target is None:
                no_active = True
                remaining_ready = sum(1 for acc in state["accounts"] if acc["status"] == "ready")
                snapshot = copy.deepcopy(state)

        if not no_active:
            assert target is not None
            mins = (
                _validate_cooldown_minutes(cooldown_minutes)
                if cooldown_minutes is not None
                else state["settings"]["default_cooldown_minutes"]
            )
            was_active = target["status"] == "active"
            _set_slot_status(target, "cooldown")
            target["cooldown_until"] = _iso_utc(current + timedelta(minutes=mins))
            target["limit_reason"] = str(reason or "").strip() or "触发使用限额"
            target["limit_hit_count"] = int(target.get("limit_hit_count", 0)) + 1
            target["updated_at"] = now_iso
            target_id = target["id"]
            previous_raw = copy.deepcopy(target)

            auto_switch = bool(state["settings"].get("auto_switch", True))
            current_active = _find_active(state)

            if auto_switch and (was_active or current_active is None):
                candidates = [
                    acc
                    for acc in state["accounts"]
                    if acc["status"] == "ready" and acc["id"] != target["id"]
                ]
                candidates.sort(key=_account_sort_key)
                if candidates:
                    next_acc = candidates[0]
                    _demote_other_active(state, next_acc["id"], now_iso)
                    _set_slot_status(next_acc, "active")
                    next_acc["last_used_at"] = now_iso
                    next_acc["updated_at"] = now_iso
                    current_active = next_acc
                    switched = True
                    if str(next_acc.get("browser") or "").lower() == "api":
                        room_hint = f"，room {next_acc['room_id']}" if next_acc.get("room_id") else ""
                        message = (
                            f"账号「{target['label']}」已进入冷却（{mins} 分钟），"
                            f"已自动切换到 API 账号「{next_acc['label']}」（直连 API{room_hint}）。"
                        )
                    else:
                        message = (
                            f"账号「{target['label']}」已进入冷却（{mins} 分钟），"
                            f"已自动切换到「{next_acc['label']}」（端口 {next_acc['debug_port']}）。"
                        )
                else:
                    current_active = None
                    message = (
                        f"账号「{target['label']}」已进入冷却（{mins} 分钟），"
                        "当前无其他待命账号可供自动切换。"
                    )
            elif not auto_switch:
                message = (
                    f"账号「{target['label']}」已进入冷却（{mins} 分钟）；"
                    "自动切号开关已关闭，未切换账号。"
                )
            else:
                message = (
                    f"账号「{target['label']}」已标记为冷却（{mins} 分钟），"
                    f"当前活跃账号仍为「{current_active['label']}」。"
                )

            keep_only_active = bool(state["settings"].get("keep_only_active_running", True))
            _save_state_unlocked(path, state)
            remaining_ready = sum(1 for acc in state["accounts"] if acc["status"] == "ready")
            active_id = current_active["id"] if current_active is not None else None
            active_raw = copy.deepcopy(current_active) if current_active is not None else None
            snapshot = copy.deepcopy(state)

    if no_active:
        resp: dict[str, Any] = {
            "ok": True,
            "switched": False,
            "previous_account": None,
            "active_account": None,
            "remaining_ready": remaining_ready,
            "stopped_inactive_accounts": [],
            "message": "当前没有活跃账号可标记限额。",
        }
        if _include_pool:
            resp["pool"] = _build_status_response(snapshot, state_dir=state_dir)
        return resp

    stopped_inactive_ids: list[str] = []
    if switched and active_id and keep_only_active:
        stop_res = stop_inactive_automation_accounts(state_dir, keep_account_id=active_id)
        stopped_inactive_ids = list(stop_res.get("stopped_ids") or [])

    if _include_pool:
        pool = _build_status_response(snapshot, state_dir=state_dir)
        prev_view = next((dict(a) for a in pool["accounts"] if a["id"] == target_id), None)
        active_view = (
            next((dict(a) for a in pool["accounts"] if a["id"] == active_id), None)
            if active_id is not None
            else None
        )
        return {
            "ok": True,
            "switched": switched,
            "previous_account": prev_view,
            "active_account": active_view,
            "remaining_ready": remaining_ready,
            "stopped_inactive_accounts": stopped_inactive_ids,
            "message": message,
            "pool": pool,
        }

    needs_builtin = any(
        acc is not None and str(acc.get("browser") or "").strip().lower() == "builtin"
        for acc in (previous_raw, active_raw)
    )
    builtin_exe = _resolve_builtin_executable_once(state_dir) if needs_builtin else ""
    return {
        "ok": True,
        "switched": switched,
        "previous_account": _copy_account(
            previous_raw, state_dir=state_dir, builtin_executable=builtin_exe
        ),
        "active_account": _copy_account(
            active_raw, state_dir=state_dir, builtin_executable=builtin_exe
        ),
        "remaining_ready": remaining_ready,
        "stopped_inactive_accounts": stopped_inactive_ids,
        "message": message,
    }


def report_limit(
    state_dir: str | Path | None,
    payload: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """API entry point for reporting a limit directly or via auto-detection text."""
    body = payload if isinstance(payload, dict) else {}
    _reject_credential_fields(body)

    account_id = body.get("account_id")
    reason = str(body.get("reason") or "").strip()
    text = body.get("text")
    cooldown_minutes = body.get("cooldown_minutes")
    if cooldown_minutes == "":
        cooldown_minutes = None

    detected: dict[str, Any] | None = None
    if isinstance(text, str) and text.strip():
        detected = detect_quota_exhausted(text)
        if not detected["exhausted"] and not reason and not body.get("force"):
            pool = get_pool_status(state_dir, now=now)
            return {
                "ok": True,
                "detected": detected,
                "switched": False,
                "previous_account": None,
                "active_account": pool["active_account"],
                "remaining_ready": pool["summary"]["ready"],
                "message": "未检测到限额文案，保持当前账号不变。",
                "pool": pool,
            }
        if detected["exhausted"]:
            if not reason:
                reason = f"自动检测到限额（{detected['matched_pattern']}）"
            if cooldown_minutes is None and detected["suggested_cooldown_minutes"] > 0:
                cooldown_minutes = detected["suggested_cooldown_minutes"]

    result = report_quota_exhausted(
        state_dir,
        account_id=account_id,
        reason=reason,
        cooldown_minutes=cooldown_minutes,
        now=now,
        _include_pool=True,
    )
    if detected is not None:
        result["detected"] = detected
    return result


def launch_account_browser(
    state_dir: str | Path | None,
    account_id: str,
    *,
    url: str | None = None,
    mode: str = "login",
    use_auth_browser: bool = False,
) -> dict[str, Any]:
    """Launch an isolated browser instance for the specified account slot.

    mode="login" (default) starts without --remote-debugging-port so Cloudflare
    challenges do not loop during interactive login; mode="automation" attaches
    the slot's debug_port. Without an explicit url the slot's own Dot page is
    opened (falls back to chatgpt.com).

    For ``browser="api"`` slots, passing ``use_auth_browser=True`` with
    ``mode="login"`` launches the slot's bound ``auth_browser`` (auto-binding
    ``builtin`` and an isolated profile directory if not yet bound) so the user
    can log in and then auto-extract the Access Token without manual copy-paste.
    """
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")
    launch_mode = _validate_launch_mode(mode, default="login")
    if url is not None:
        _normalize_launch_url(url)

    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, existed = _load_state_unlocked(path)
        recovered = _recover_expired_cooldowns(state, _utc_now())
        target = _find_account(state, target_id)
        if target is None:
            raise ValueError("未找到指定账号槽位。")
        auto_minimize = bool(state["settings"].get("auto_minimize_automation", True))
        keep_only_active = bool(state["settings"].get("keep_only_active_running", True))
        needs_profile = target["browser"] != "api" and not target.get("profile_dir")
        mutated_auth = False
        if target["browser"] == "api" and use_auth_browser:
            if launch_mode != "login":
                raise ValueError("直连 API 槽位仅支持以登录模式（mode='login'）打开认证浏览器。")
            auth_b = _validate_auth_browser(target.get("auth_browser"))
            if not auth_b:
                target["auth_browser"] = "builtin"
                auth_b = "builtin"
                mutated_auth = True
            if not target.get("profile_dir"):
                target["profile_dir"] = _default_profile_dir(
                    state_dir, target_id, auth_b, slot_uid=target["slot_uid"]
                )
                mutated_auth = True
            if mutated_auth:
                target["cred_version"] += 1
        elif needs_profile:
            target["profile_dir"] = _default_profile_dir(
                state_dir, target_id, target["browser"], slot_uid=target["slot_uid"]
            )
            target["cred_version"] += 1
        if existed and (recovered or needs_profile or mutated_auth):
            _save_state_unlocked(path, state)
        account_snapshot = dict(target)

    is_api_auth_launch = account_snapshot["browser"] == "api" and bool(use_auth_browser)
    if account_snapshot["browser"] == "api" and not is_api_auth_launch:
        account_view = _attach_launch_fields(account_snapshot, state_dir=state_dir)
        if not account_view.get("has_credentials") or account_view.get("token_expired"):
            raise ValueError(
                f"直连 API 槽位「{account_snapshot['label']}」尚未导入有效会话凭据或令牌已过期，请先导入会话 JSON。"
            )
        return {
            "ok": True,
            "mode": "api",
            "launched": False,
            "already_running": True,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "browser": "api",
            "pid": None,
            "launch_command": "",
            "account": account_view,
            "message": f"直连 API 槽位「{account_snapshot['label']}」无需启动浏览器，会话凭据已就绪。",
        }

    effective_browser = (
        str(account_snapshot.get("auth_browser") or "builtin").strip().lower()
        if is_api_auth_launch
        else str(account_snapshot["browser"]).strip().lower()
    )
    spec_account = dict(account_snapshot, browser=effective_browser) if is_api_auth_launch else account_snapshot

    if url is None and not is_api_auth_launch:
        _autofill_dot_urls(state_dir, [account_snapshot])
    target_url = _normalize_launch_url(
        url or ("" if is_api_auth_launch else account_snapshot.get("dot_url")) or "https://chatgpt.com"
    )
    spec = build_launch_spec(spec_account, url=target_url, state_dir=state_dir, mode=launch_mode)
    if not spec["isolation_supported"]:
        raise ValueError(spec["warning"] or f"浏览器 {effective_browser} 不支持独立隔离启动。")
    if effective_browser == "builtin" and not spec["executable_candidates"]:
        raise ValueError("内置浏览器还没安装，请先在号池卡片点「安装内置浏览器」")

    if spec.get("isolation_mode") == "safari_profile":
        return {
            "ok": True,
            "launched": False,
            "mode": launch_mode,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "browser": account_snapshot["browser"],
            "safari_profile": account_snapshot.get("safari_profile", ""),
            "dot_url": account_snapshot.get("dot_url", ""),
            "profile_dir": account_snapshot.get("profile_dir", ""),
            "debug_port": account_snapshot["debug_port"],
            "pid": None,
            "isolation_mode": "safari_profile",
            "launch_command": "",
            "manual_steps": list(spec.get("manual_steps") or []),
            "message": (
                f"Safari 槽位「{account_snapshot['label']}」通过描述文件隔离，不直接拉起进程，请按说明在 Safari 中打开对应窗口。"
            ),
        }

    profile_dir = str(account_snapshot["profile_dir"]).strip()
    if not profile_dir or "\x00" in profile_dir or profile_dir.startswith("-"):
        raise ValueError("Profile 目录路径无效。")

    profile_busy = _profile_in_use(profile_dir, browser=effective_browser)
    port_busy = False if is_api_auth_launch else _debug_port_in_use(account_snapshot["debug_port"])
    if profile_busy or port_busy:
        if profile_busy and not port_busy:
            already_msg = (
                f"「{account_snapshot['label']}」的登录窗口已经打开，没有重复启动。"
                "请在该窗口登录完成后关闭它，再重试。"
            )
        else:
            already_msg = (
                f"端口 {account_snapshot['debug_port']} 上已有浏览器在运行，"
                f"「{account_snapshot['label']}」的窗口可能已经打开，没有重复启动。"
                "如果那不是这个账号的窗口，请给槽位换一个调试端口。"
            )
        busy_res: dict[str, Any] = {
            "ok": True,
            "launched": False,
            "already_running": True,
            "mode": launch_mode,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "browser": account_snapshot["browser"],
            "profile_dir": profile_dir,
            "debug_port": account_snapshot["debug_port"],
            "pid": None,
            "launch_command": "",
            "message": already_msg,
        }
        if is_api_auth_launch:
            busy_res["use_auth_browser"] = True
            busy_res["auth_browser"] = effective_browser
            busy_res["account"] = _attach_launch_fields(account_snapshot, state_dir=state_dir)
        return busy_res

    profile_path = Path(profile_dir).expanduser()
    if profile_path.exists() and not profile_path.is_dir():
        raise ValueError(f"Profile 路径已存在且不是目录：{profile_dir}")
    profile_path.mkdir(parents=True, exist_ok=True)
    seeded_prefs = False
    if effective_browser in ("firefox", "builtin"):
        try:
            seeded_prefs = _seed_firefox_profile(profile_path)
        except OSError:
            seeded_prefs = False

    executable = _resolve_browser_executable(spec["executable_candidates"], effective_browser)
    if not executable:
        missing_res: dict[str, Any] = {
            "ok": True,
            "launched": False,
            "mode": launch_mode,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "browser": account_snapshot["browser"],
            "profile_dir": profile_dir,
            "debug_port": account_snapshot["debug_port"],
            "pid": None,
            "launch_command": spec["command_preview"],
            "message": f"本机未找到 {effective_browser} 可执行文件",
        }
        if is_api_auth_launch:
            missing_res["use_auth_browser"] = True
            missing_res["auth_browser"] = effective_browser
        return missing_res

    argv = [executable, *spec["args"]]
    _ensure_linux_gui_env()
    env = os.environ.copy()
    env.update(spec["env_overrides"])
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    else:
        popen_kwargs["start_new_session"] = True

    stopped_inactive_ids: list[str] = []
    if launch_mode == "automation" and keep_only_active and account_snapshot.get("status") == "active":
        stop_res = stop_inactive_automation_accounts(state_dir, keep_account_id=account_snapshot["id"])
        stopped_inactive_ids = list(stop_res.get("stopped_ids") or [])

    _reap_spawned_procs()
    proc = subprocess.Popen(argv, **popen_kwargs)
    _SPAWNED_PROCS.append(proc)
    exit_code = _early_exit_code(proc, _LAUNCH_EARLY_EXIT_SECONDS)
    if exit_code not in (None, 0):
        _reap_spawned_procs()
        raise ValueError(
            f"「{account_snapshot['label']}」的浏览器启动后立刻退出（退出码 {exit_code}），窗口没有打开。"
            + (_browser_exit_hint() or f"可在终端手动运行启动命令查看报错：{spec['command_preview']}")
        )

    window_state = "normal"
    minimized = False
    window_note = ""
    if launch_mode == "login":
        _set_tracked_window_state(account_snapshot["id"], "normal")
        if is_api_auth_launch:
            msg = (
                "已打开认证登录窗口：请在窗口中登录 ChatGPT 并完成 MCP 插件授权，"
                "完成后直接关闭该窗口，系统将自动提取并加密保存 Access Token。"
            )
        else:
            msg = (
                "已打开登录窗口：在里面登录 ChatGPT、把 Dot 页面打开一次（新号先完成 Dot 起名引导），并在这个窗口创建和授权插件"
                "（亲自从 @ 列表选 Plugin Creator），完成后关闭这个窗口；之后 dotctl 会以自动化模式重新打开。"
            )
    else:
        if auto_minimize:
            min_res = _apply_window_state(
                account_snapshot,
                "minimized",
                pid=proc.pid,
                wait_ready=_AUTO_MINIMIZE_WAIT_SECONDS,
                proc=proc,
            )
            if min_res.get("ok"):
                window_state = "minimized"
                minimized = True
                window_note = str(min_res.get("note") or "")
            else:
                window_state = "normal"
                minimized = False
                window_note = str(min_res.get("note") or min_res.get("error") or "")
        _set_tracked_window_state(account_snapshot["id"], window_state)
        msg = (
            f"已为账号「{account_snapshot['label']}」以自动化模式启动 "
            f"{account_snapshot['browser']}（端口 {account_snapshot['debug_port']}）。"
        )
        if minimized:
            msg += "窗口已自动最小化。"
    launch_res: dict[str, Any] = {
        "ok": True,
        "launched": True,
        "mode": launch_mode,
        "account_id": account_snapshot["id"],
        "label": account_snapshot["label"],
        "browser": account_snapshot["browser"],
        "executable": executable,
        "profile_dir": profile_dir,
        "dot_url": account_snapshot.get("dot_url", ""),
        "debug_port": account_snapshot["debug_port"],
        "pid": proc.pid,
        "seeded_prefs": seeded_prefs,
        "window_state": window_state,
        "minimized": minimized,
        "window_note": window_note,
        "stopped_inactive_accounts": stopped_inactive_ids,
        "launch_command": spec["command_preview"],
        "message": msg,
    }
    if is_api_auth_launch:
        launch_res["use_auth_browser"] = True
        launch_res["auth_browser"] = effective_browser
        launch_res["account"] = _attach_launch_fields(account_snapshot, state_dir=state_dir)
    return launch_res


def _validate_stop_timeout(value: Any) -> float:
    if value is None or value == "":
        return 5.0
    if isinstance(value, bool):
        raise ValueError("等待超时时间必须是 0.1 到 60 之间的数字。")
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        raise ValueError("等待超时时间必须是 0.1 到 60 之间的数字。") from None
    if not (0.1 <= timeout <= 60.0):
        raise ValueError("等待超时时间必须在 0.1 到 60 秒之间。")
    return timeout


_PROC_ROOT = Path("/proc")
_SPAWNED_PROCS: list[Any] = []

# Seconds to watch a freshly spawned browser for an immediate crash (e.g. no display).
_LAUNCH_EARLY_EXIT_SECONDS = 1.5
_GUI_SESSION_ENV_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP")
_GUI_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_./:@+,-]{1,256}$")
_GUI_ENV_LOCK = threading.Lock()


def _has_gui_display(env: Any) -> bool:
    return bool(str(env.get("DISPLAY") or "").strip() or str(env.get("WAYLAND_DISPLAY") or "").strip())


def _read_systemd_user_gui_env() -> dict[str, str]:
    """Display variables the desktop session exported to the systemd user manager."""
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return {}
    try:
        proc = subprocess.run(
            [systemctl, "--user", "show-environment"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0 or not proc.stdout:
        return {}
    found: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in _GUI_SESSION_ENV_KEYS and _GUI_ENV_VALUE_RE.match(value):
            found[key] = value
    return found


def _ensure_linux_gui_env() -> dict[str, str]:
    """Borrow the desktop session's display variables when this process started without them.

    A systemd user service enabled under ``default.target`` can start a moment before
    the desktop session exports DISPLAY / WAYLAND_DISPLAY to the user manager (seen with
    GNOME auto-login). Browsers spawned from such a process exit at once with
    "no DISPLAY environment variable specified". Only missing keys are filled; values the
    process already has are never overridden. Returns the keys that were added.
    """
    if not sys.platform.startswith("linux") or _has_gui_display(os.environ):
        return {}
    with _GUI_ENV_LOCK:
        if _has_gui_display(os.environ):
            return {}
        found = _read_systemd_user_gui_env()
        if not _has_gui_display(found):
            runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
            if runtime_dir and Path(runtime_dir, "wayland-0").is_socket():
                found = {"WAYLAND_DISPLAY": "wayland-0"}
            else:
                return {}
        added: dict[str, str] = {}
        for key, value in found.items():
            if not os.environ.get(key, "").strip():
                os.environ[key] = value
                added[key] = value
        return added


def _early_exit_code(proc: Any, timeout: float) -> int | None:
    """Exit code if the spawned browser died within ``timeout`` seconds, else None."""
    poll_fn = getattr(proc, "poll", None)
    if not callable(poll_fn):
        return None
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        try:
            code = poll_fn()
        except OSError:
            return None
        if code is not None:
            return code if isinstance(code, int) else None
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        time.sleep(min(0.1, left))


def _browser_exit_hint() -> str:
    if sys.platform.startswith("linux") and not _has_gui_display(os.environ):
        return (
            "本服务进程拿不到桌面显示环境（DISPLAY / WAYLAND_DISPLAY），"
            "通常是开机时服务比桌面会话先启动；登录桌面后重启一次服务即可。"
        )
    return ""

_BROWSER_PROCESS_NAMES: dict[str, frozenset[str]] = {
    "firefox": frozenset(
        {
            "firefox",
            "firefox-esr",
            "firefox-bin",
            "firefox-esr-bin",
            "firefox.exe",
            "firefox-bin.exe",
            "librewolf",
            "waterfox",
        }
    ),
    "builtin": frozenset(
        {
            "firefox",
            "firefox-esr",
            "firefox-bin",
            "firefox-esr-bin",
            "firefox.exe",
            "firefox-bin.exe",
        }
    ),
    "chrome": frozenset(
        {
            "chrome",
            "chrome.exe",
            "chromium",
            "chromium.exe",
            "chromium-browser",
            "google-chrome",
            "google-chrome-stable",
            "google-chrome-beta",
            "google-chrome-unstable",
            "google chrome",
        }
    ),
    "edge": frozenset(
        {
            "msedge",
            "msedge.exe",
            "microsoft-edge",
            "microsoft-edge-stable",
            "microsoft-edge-beta",
            "microsoft-edge-dev",
            "microsoft edge",
        }
    ),
}


def _reap_spawned_procs() -> None:
    """Poll previously spawned browser Popen handles to reap exited children."""
    still_running: list[Any] = []
    for proc in list(_SPAWNED_PROCS):
        poll_fn = getattr(proc, "poll", None)
        if not callable(poll_fn):
            continue
        try:
            if poll_fn() is None:
                still_running.append(proc)
        except OSError:
            continue
    _SPAWNED_PROCS[:] = still_running


def _try_reap_pid(pid: int) -> None:
    """Best-effort non-blocking waitpid to reap direct child processes and avoid zombies."""
    if pid <= 0 or not hasattr(os, "waitpid") or not hasattr(os, "WNOHANG"):
        return
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


def _linux_proc_is_zombie_or_dead(pid: int) -> bool:
    """Return True if Linux /proc/<pid>/status reports a zombie (Z) or dead (X/x) process."""
    if not sys.platform.startswith("linux"):
        return False
    status_path = _PROC_ROOT / str(pid) / "status"
    try:
        text = status_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        if line.startswith("State:"):
            state_val = line.split(":", 1)[1].strip()
            if state_val and state_val[0] in ("Z", "X", "x"):
                return True
            return False
    return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return not _linux_proc_is_zombie_or_dead(pid)
    except OSError:
        return False
    if _linux_proc_is_zombie_or_dead(pid):
        return False
    return True


def _extract_exec_names(argv0: str, comm: str = "") -> set[str]:
    names: set[str] = set()
    raw = str(argv0 or "").strip()
    if raw:
        base = os.path.basename(raw.replace("\\", "/")).strip().lower()
        if base:
            names.add(base)
        if "/" in raw or "\\" in raw:
            try:
                real = os.path.realpath(raw)
                real_base = os.path.basename(real.replace("\\", "/")).strip().lower()
                if real_base:
                    names.add(real_base)
            except OSError:
                pass
    comm_clean = str(comm or "").strip().lower()
    if comm_clean:
        names.add(comm_clean)
    return names


def _normalize_profile_arg(raw_path: str) -> set[str]:
    """Normalize a profile path argument (redundant slashes and symlinks)."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return set()
    forms: set[str] = set()
    norm = os.path.normpath(cleaned).rstrip("/\\")
    if norm:
        forms.add(norm)
    raw_stripped = cleaned.rstrip("/\\")
    if raw_stripped:
        forms.add(raw_stripped)
    try:
        real = os.path.realpath(os.path.expanduser(cleaned)).rstrip("/\\")
        if real:
            forms.add(real)
    except OSError:
        pass
    return forms


def _argv_matches_profile(
    argv: list[str],
    candidates: set[str],
    browser: str,
    *,
    comm: str = "",
) -> bool:
    """Return True if a browser command line matches the browser executable and targets `candidates`."""
    if not argv or not candidates:
        return False
    allowed_execs = _BROWSER_PROCESS_NAMES.get(browser)
    if not allowed_execs:
        return False
    if not (_extract_exec_names(argv[0], comm=comm) & allowed_execs):
        return False

    norm_candidates: set[str] = set()
    for cand in candidates:
        norm_candidates.update(_normalize_profile_arg(cand))
    if not norm_candidates:
        return False

    if browser in ("firefox", "builtin"):
        for idx, arg in enumerate(argv):
            if arg in ("-profile", "--profile") and idx + 1 < len(argv):
                if _normalize_profile_arg(argv[idx + 1]) & norm_candidates:
                    return True
            elif arg.startswith(("-profile=", "--profile=")):
                val = arg.split("=", 1)[1]
                if _normalize_profile_arg(val) & norm_candidates:
                    return True
        return False
    if browser in ("chrome", "edge"):
        for idx, arg in enumerate(argv):
            if arg == "--user-data-dir" and idx + 1 < len(argv):
                if _normalize_profile_arg(argv[idx + 1]) & norm_candidates:
                    return True
            elif arg.startswith("--user-data-dir="):
                val = arg.split("=", 1)[1]
                if _normalize_profile_arg(val) & norm_candidates:
                    return True
        return False
    return False


def _find_profile_pids(profile_dir: str | Path | None, browser: str = "firefox") -> list[int]:
    """Find live browser process PIDs whose command line exactly matches `profile_dir`."""
    raw = str(profile_dir or "").strip()
    if not raw:
        return []
    expanded = Path(raw).expanduser()
    candidates: set[str] = set()
    raw_norm = str(expanded).rstrip("/\\")
    if raw_norm:
        candidates.add(raw_norm)
    try:
        res_norm = str(expanded.resolve()).rstrip("/\\")
        if res_norm:
            candidates.add(res_norm)
    except OSError:
        pass
    if not candidates:
        return []

    browser_key = str(browser or "firefox").strip().lower()
    my_pid = os.getpid()
    main_pids: list[int] = []
    helper_pids: list[int] = []

    if sys.platform.startswith("linux"):
        proc_root = _PROC_ROOT
        if proc_root.is_dir():
            try:
                entries = list(proc_root.iterdir())
            except OSError:
                entries = []
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                if pid <= 0 or pid == my_pid:
                    continue
                if _linux_proc_is_zombie_or_dead(pid):
                    continue
                try:
                    raw_cmd = (entry / "cmdline").read_bytes()
                except OSError:
                    continue
                if not raw_cmd:
                    continue
                try:
                    comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    comm = ""
                parts = [p.decode("utf-8", errors="replace") for p in raw_cmd.split(b"\x00") if p]
                if not _argv_matches_profile(parts, candidates, browser_key, comm=comm):
                    continue
                if browser_key in ("chrome", "edge") and any(a.startswith("--type=") for a in parts):
                    helper_pids.append(pid)
                else:
                    main_pids.append(pid)
    elif sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["ps", "-axo", "pid=,args="],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                for line in proc.stdout.splitlines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    head = stripped.split(None, 1)
                    if len(head) != 2 or not head[0].isdigit():
                        continue
                    pid = int(head[0])
                    if pid <= 0 or pid == my_pid:
                        continue
                    try:
                        parts = shlex.split(head[1])
                    except ValueError:
                        parts = head[1].split()
                    if not _argv_matches_profile(parts, candidates, browser_key):
                        continue
                    if browser_key in ("chrome", "edge") and any(a.startswith("--type=") for a in parts):
                        helper_pids.append(pid)
                    else:
                        main_pids.append(pid)
        except (OSError, subprocess.SubprocessError):
            pass

    matched = sorted(set(main_pids)) if main_pids else sorted(set(helper_pids))
    if not matched and browser_key in ("chrome", "edge") and os.name != "nt":
        singleton = expanded / "SingletonLock"
        try:
            target = os.readlink(singleton)
        except OSError:
            target = ""
        host, sep, pid_str = target.rpartition("-")
        if sep and pid_str.isdigit() and host == socket.gethostname():
            pid = int(pid_str)
            if pid > 0 and pid != my_pid and _pid_alive(pid):
                matched = [pid]
    return matched


def stop_account_browser(
    state_dir: str | Path | None,
    account_id: str,
    *,
    timeout: float = 5.0,
    force: bool = False,
) -> dict[str, Any]:
    """Gracefully stop the browser process for `account_id` using SIGTERM so
    cookies.sqlite WAL and session files flush cleanly to disk.
    """
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")
    wait_seconds = _validate_stop_timeout(timeout)

    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        _recover_expired_cooldowns(state, _utc_now())
        target = _find_account(state, target_id)
        if target is None:
            raise ValueError("未找到指定账号槽位。")
        account_snapshot = dict(target)

    browser = str(account_snapshot.get("browser") or "").strip().lower()
    profile_dir = str(account_snapshot.get("profile_dir") or "").strip()

    effective_browser = browser
    if browser == "api":
        auth_browser = str(account_snapshot.get("auth_browser") or "").strip().lower()
        if auth_browser in _VALID_AUTH_BROWSERS and profile_dir:
            if _profile_in_use(profile_dir, browser=auth_browser):
                effective_browser = auth_browser
        if effective_browser == "api":
            account_view = _attach_launch_fields(account_snapshot, state_dir=state_dir)
            return {
                "ok": True,
                "stopped": False,
                "graceful": True,
                "was_running": False,
                "account_id": account_snapshot["id"],
                "label": account_snapshot["label"],
                "browser": browser,
                "profile_dir": "",
                "terminated_pids": [],
                "forced_pids": [],
                "remaining_pids": [],
                "lock_released": True,
                "session_persisted": bool(account_view.get("session_persisted")),
                "session_state": str(account_view.get("session_state") or "not_logged_in"),
                "message": f"直连 API 槽位「{account_snapshot['label']}」无浏览器进程需要关闭。",
            }

    session_persisted, session_state = _detect_session_persistence(
        account_snapshot,
        browser_override=effective_browser,
    )

    if browser == "safari":
        return {
            "ok": True,
            "stopped": False,
            "graceful": False,
            "was_running": False,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "browser": browser,
            "profile_dir": profile_dir,
            "terminated_pids": [],
            "forced_pids": [],
            "remaining_pids": [],
            "lock_released": True,
            "session_persisted": session_persisted,
            "session_state": session_state,
            "message": f"Safari 槽位「{account_snapshot['label']}」由 macOS Safari 管理，请在 Safari 中手动关闭对应描述文件窗口。",
        }

    _reap_spawned_procs()
    pids = _find_profile_pids(profile_dir, browser=effective_browser)
    was_running = bool(pids) or _is_slot_window_running(account_snapshot)

    if not pids:
        lock_released = not _profile_in_use(profile_dir, browser=effective_browser)
        if not was_running:
            _clear_tracked_window_state(account_snapshot["id"])
            msg = f"账号「{account_snapshot['label']}」当前没有运行中的浏览器窗口。"
        else:
            msg = f"未找到与账号「{account_snapshot['label']}」Profile 精确匹配的浏览器进程，请手动关闭窗口。"
        return {
            "ok": True,
            "stopped": False,
            "graceful": False,
            "was_running": was_running,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "browser": browser,
            "profile_dir": profile_dir,
            "terminated_pids": [],
            "forced_pids": [],
            "remaining_pids": [],
            "lock_released": lock_released,
            "session_persisted": session_persisted,
            "session_state": session_state,
            "message": msg,
        }

    terminated_pids: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            terminated_pids.append(pid)
        except ProcessLookupError:
            continue
        except OSError:
            continue

    deadline = time.monotonic() + wait_seconds
    while True:
        _reap_spawned_procs()
        for pid in terminated_pids:
            _try_reap_pid(pid)
        remaining = [pid for pid in terminated_pids if _pid_alive(pid)]
        lock_released = not _profile_in_use(profile_dir, browser=effective_browser)
        if not remaining and lock_released:
            break
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(0.1, left))

    _reap_spawned_procs()
    for pid in terminated_pids:
        _try_reap_pid(pid)
    remaining = [pid for pid in terminated_pids if _pid_alive(pid)]
    forced_pids: list[int] = []
    if remaining and force:
        kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
        for pid in remaining:
            try:
                os.kill(pid, kill_sig)
                forced_pids.append(pid)
            except ProcessLookupError:
                continue
            except OSError:
                continue
        kill_deadline = time.monotonic() + 1.0
        while True:
            _reap_spawned_procs()
            for pid in terminated_pids:
                _try_reap_pid(pid)
            remaining = [pid for pid in terminated_pids if _pid_alive(pid)]
            if not remaining or time.monotonic() >= kill_deadline:
                break
            time.sleep(0.05)

    lock_released = not _profile_in_use(profile_dir, browser=effective_browser)
    session_persisted, session_state = _detect_session_persistence(
        account_snapshot,
        browser_override=effective_browser,
    )
    stopped = len(remaining) == 0 and lock_released
    graceful = stopped and len(forced_pids) == 0
    if stopped:
        _clear_tracked_window_state(account_snapshot["id"])
    if stopped and graceful and browser != "api":
        try:
            _autofill_dot_urls(state_dir, [account_snapshot])
        except Exception:
            pass

    if stopped and graceful:
        msg = f"已优雅关闭账号「{account_snapshot['label']}」的浏览器窗口，登录态已刷盘保存。"
    elif stopped:
        msg = f"已强制结束账号「{account_snapshot['label']}」的浏览器进程。"
    else:
        msg = (
            f"已向账号「{account_snapshot['label']}」发送优雅退出信号，但在 {wait_seconds:g} 秒内尚未完全释放锁，"
            "为保护登录态未强杀，请稍后重试。"
        )

    return {
        "ok": True,
        "stopped": stopped,
        "graceful": graceful,
        "was_running": True,
        "account_id": account_snapshot["id"],
        "label": account_snapshot["label"],
        "browser": browser,
        "profile_dir": profile_dir,
        "terminated_pids": terminated_pids,
        "forced_pids": forced_pids,
        "remaining_pids": remaining,
        "lock_released": lock_released,
        "session_persisted": session_persisted,
        "session_state": session_state,
        "message": msg,
    }


def restore_active_browser(
    state_dir: str | Path | None,
    *,
    url: str | None = None,
    account_id: str | None = None,
    only_if_enabled: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Restore the active (or highest-priority ready & persisted) slot in automation mode
    on demand, reusing on-disk login cookies without requiring re-login.
    """
    current = _utc_now(now)
    now_iso = _iso_utc(current)
    path = _pool_path(state_dir)
    explicit_id = str(account_id or "").strip()

    with get_file_lock(path):
        state, existed = _load_state_unlocked(path)
        recovered = _recover_expired_cooldowns(state, current)
        if only_if_enabled and not bool(state["settings"].get("auto_launch_active_on_start", False)):
            if recovered and existed:
                _save_state_unlocked(path, state)
            return {
                "ok": True,
                "restored": False,
                "launched": False,
                "already_running": False,
                "needs_login": False,
                "skipped": True,
                "reason": "auto_launch_disabled",
                "account": None,
                "message": "启动时自动恢复活跃窗口未开启。",
            }

        promoted = False
        if explicit_id:
            target = _find_account(state, explicit_id)
            if target is None:
                raise ValueError("未找到指定账号槽位。")
        else:
            target = _find_active(state)
            if target is None:
                ready = [a for a in state["accounts"] if a["status"] == "ready"]
                ready.sort(key=_account_sort_key)
                persisted_ready = [a for a in ready if _detect_session_persistence(a)[0]]
                if persisted_ready:
                    candidate = persisted_ready[0]
                    _set_slot_status(candidate, "active")
                    candidate["last_used_at"] = now_iso
                    candidate["updated_at"] = now_iso
                    target = candidate
                    promoted = True
                elif ready:
                    target = ready[0]

        if (recovered or promoted) and existed:
            _save_state_unlocked(path, state)
        target_snapshot = copy.deepcopy(target) if target is not None else None

    if target_snapshot is None:
        return {
            "ok": True,
            "restored": False,
            "launched": False,
            "already_running": False,
            "needs_login": False,
            "skipped": False,
            "account": None,
            "message": "号池中暂无可恢复的活跃或待命账号。",
        }

    account_view = _attach_launch_fields(target_snapshot, state_dir=state_dir)
    browser = str(account_view.get("browser") or "").strip().lower()
    session_persisted = bool(account_view.get("session_persisted"))
    session_state = str(account_view.get("session_state") or "not_logged_in")
    window_running = bool(account_view.get("window_running"))
    automation_ready = bool(account_view.get("automation_ready"))

    if browser == "api":
        ready_flag = bool(account_view.get("session_ready"))
        return {
            "ok": True,
            "restored": False,
            "launched": False,
            "already_running": ready_flag,
            "needs_login": not ready_flag,
            "skipped": False,
            "mode": "api",
            "session_persisted": session_persisted,
            "session_state": session_state,
            "account_id": account_view["id"],
            "account": account_view,
            "message": (
                f"直连 API 槽位「{account_view['label']}」凭据已就绪，无需启动浏览器。"
                if ready_flag
                else f"直连 API 槽位「{account_view['label']}」尚未导入有效会话凭据，请先导入会话 JSON。"
            ),
        }

    if browser == "safari":
        return {
            "ok": True,
            "restored": False,
            "launched": False,
            "already_running": False,
            "needs_login": False,
            "skipped": False,
            "session_persisted": False,
            "session_state": session_state,
            "account_id": account_view["id"],
            "account": account_view,
            "manual_steps": list(account_view.get("manual_steps") or []),
            "message": f"Safari 槽位「{account_view['label']}」的登录态由 macOS Safari 描述文件保存，请在 Safari 中打开对应窗口。",
        }

    if window_running:
        if automation_ready:
            msg = f"账号「{account_view['label']}」的自动化窗口已在运行（端口 {account_view['debug_port']}），无需重复恢复。"
        else:
            msg = f"账号「{account_view['label']}」的登录窗口正在运行，请完成登录并关闭后再恢复自动化窗口。"
        return {
            "ok": True,
            "restored": False,
            "launched": False,
            "already_running": True,
            "automation_ready": automation_ready,
            "needs_login": False,
            "skipped": False,
            "session_persisted": session_persisted,
            "session_state": session_state,
            "account_id": account_view["id"],
            "account": account_view,
            "debug_port": account_view["debug_port"],
            "profile_dir": account_view["profile_dir"],
            "message": msg,
        }

    if not session_persisted:
        return {
            "ok": True,
            "restored": False,
            "launched": False,
            "already_running": False,
            "needs_login": True,
            "skipped": False,
            "session_persisted": False,
            "session_state": session_state,
            "account_id": account_view["id"],
            "account": account_view,
            "debug_port": account_view["debug_port"],
            "profile_dir": account_view["profile_dir"],
            "message": f"账号「{account_view['label']}」尚未保存本地登录态，请先使用登录模式打开窗口完成登录。",
        }

    launch_res = launch_account_browser(
        state_dir,
        account_view["id"],
        url=url,
        mode="automation",
    )
    filled_dot_url = str(launch_res.get("dot_url") or "").strip()
    if not filled_dot_url and not account_view.get("dot_url"):
        try:
            with get_file_lock(path):
                refreshed_state, _ = _load_state_unlocked(path)
                refreshed_acc = _find_account(refreshed_state, account_view["id"])
                if refreshed_acc:
                    filled_dot_url = str(refreshed_acc.get("dot_url") or "").strip()
        except Exception:
            pass
    if filled_dot_url:
        account_view["dot_url"] = filled_dot_url
    launched = bool(launch_res.get("launched"))
    return {
        "ok": True,
        "restored": launched,
        "launched": launched,
        "already_running": bool(launch_res.get("already_running", False)),
        "needs_login": False,
        "skipped": False,
        "mode": "automation",
        "session_persisted": True,
        "session_state": session_state,
        "account_id": account_view["id"],
        "account": account_view,
        "pid": launch_res.get("pid"),
        "debug_port": account_view["debug_port"],
        "profile_dir": account_view["profile_dir"],
        "launch_command": launch_res.get("launch_command", ""),
        "seeded_prefs": bool(launch_res.get("seeded_prefs", False)),
        "window_state": str(launch_res.get("window_state") or "unknown"),
        "minimized": bool(launch_res.get("minimized", False)),
        "note": str(launch_res.get("window_note") or ""),
        "message": (
            f"已使用磁盘中保存的登录态为账号「{account_view['label']}」恢复自动化窗口（端口 {account_view['debug_port']}），无需重新登录。"
            if launched
            else str(launch_res.get("message") or "")
        ),
    }


# ------------------------------------------------------------------ Window state control (Plan A) & inactive cleanup (Plan B)

_AUTO_MINIMIZE_WAIT_SECONDS = 6.0
_AUTO_MINIMIZE_POLL_INTERVAL = 0.25
_BIDI_RPC_TIMEOUT = 3.0

_WINDOW_ACTION_MAP = {
    "hide": "minimized",
    "minimize": "minimized",
    "minimized": "minimized",
    "show": "normal",
    "restore": "normal",
    "normal": "normal",
}


def _normalize_window_action(action: Any) -> str:
    raw = str(action or "").strip().lower()
    target = _WINDOW_ACTION_MAP.get(raw)
    if target is None:
        raise ValueError("窗口操作仅支持 hide / minimize 或 show / restore。")
    return target


def _is_linux_wayland() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    session_type = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    return session_type == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY", "").strip())


class _BiDiWSClient:
    """Minimal stdlib-only RFC 6455 WebSocket client for loopback WebDriver BiDi."""

    def __init__(self, host: str, port: int, path: str = "/session", timeout: float = 3.0) -> None:
        self.sock = socket.create_connection((host, int(port)), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = b""
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebDriver BiDi 握手中断")
            buf += chunk
        header, self._buf = buf.split(b"\r\n\r\n", 1)
        status_line = header.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
        if " 101 " not in status_line:
            raise ConnectionError(f"WebDriver BiDi 握手失败：{status_line}")

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("WebDriver BiDi 连接已关闭")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send_text(self, text: str) -> None:
        data = text.encode("utf-8")
        mask = os.urandom(4)
        length = len(data)
        header = bytearray([0x81])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        chunks: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length)
            if mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("WebDriver BiDi 连接被远端关闭")
            if opcode == 0x9:
                try:
                    self.sock.sendall(b"\x8a\x80" + os.urandom(4))
                except OSError:
                    pass
                continue
            if opcode == 0xA:
                continue
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")

    def rpc(self, req_id: int, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        prev_timeout = self.sock.gettimeout()
        if timeout is not None:
            self.sock.settimeout(timeout)
        try:
            self.send_text(json.dumps({"id": req_id, "method": method, "params": params or {}}))
            while True:
                msg = json.loads(self.recv_text())
                if isinstance(msg, dict) and msg.get("id") == req_id:
                    return msg
        finally:
            if timeout is not None:
                try:
                    self.sock.settimeout(prev_timeout)
                except OSError:
                    pass

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _bidi_set_window_state(port: int, target_state: str, *, timeout: float = _BIDI_RPC_TIMEOUT) -> dict[str, Any]:
    """Use WebDriver BiDi to minimize/restore client windows on loopback `port`."""
    ws: _BiDiWSClient | None = None
    session_opened = False
    try:
        ws = _BiDiWSClient("127.0.0.1", int(port), "/session", timeout=timeout)
        new_resp = ws.rpc(1, "session.new", {"capabilities": {}}, timeout=timeout)
        if new_resp.get("type") != "success":
            err_msg = str(new_resp.get("message") or new_resp.get("error") or "无法创建 BiDi 会话")
            return {"ok": False, "method": "bidi", "error": err_msg, "note": ""}
        session_opened = True

        win_resp = ws.rpc(2, "browser.getClientWindows", {}, timeout=timeout)
        if win_resp.get("type") != "success":
            err_msg = str(win_resp.get("message") or win_resp.get("error") or "无法获取浏览器窗口列表")
            return {"ok": False, "method": "bidi", "error": err_msg, "note": ""}
        windows = (win_resp.get("result") or {}).get("clientWindows") or []
        if not windows:
            return {"ok": False, "method": "bidi", "error": "浏览器尚未创建可见窗口", "note": ""}

        req_id = 3
        last_error = ""
        changed = False
        for win in windows:
            wid = win.get("clientWindow")
            if not wid:
                continue
            # WebDriver BiDi spec uses browser.setClientWindowState; fall back to
            # browser.setClientWindowBounds for older browser builds that expose it.
            cmd_resp = ws.rpc(
                req_id,
                "browser.setClientWindowState",
                {"clientWindow": wid, "state": target_state},
                timeout=timeout,
            )
            req_id += 1
            if cmd_resp.get("type") != "success" and cmd_resp.get("error") == "unknown command":
                cmd_resp = ws.rpc(
                    req_id,
                    "browser.setClientWindowBounds",
                    {"clientWindow": wid, "state": target_state},
                    timeout=timeout,
                )
                req_id += 1
            if cmd_resp.get("type") == "success":
                changed = True
            else:
                last_error = str(cmd_resp.get("message") or cmd_resp.get("error") or "窗口状态设置失败")

        if changed:
            note = ""
            if target_state == "normal" and _is_linux_wayland():
                note = "Wayland 桌面环境可能不会自动抢占焦点，如窗口未置顶请点击任务栏或通知切回。"
            return {"ok": True, "method": "bidi", "window_state": target_state, "error": "", "note": note}
        return {"ok": False, "method": "bidi", "error": last_error or "BiDi 窗口状态命令未生效", "note": ""}
    except TimeoutError:
        note = ""
        if _is_linux_wayland():
            note = (
                "当前 Wayland 桌面环境未在超时时间内确认窗口状态切换，如窗口未变化请从任务栏手动操作。"
            )
        return {"ok": False, "method": "bidi", "error": "WebDriver BiDi 响应超时", "note": note}
    except Exception as exc:
        return {"ok": False, "method": "bidi", "error": str(exc) or "WebDriver BiDi 连接失败", "note": ""}
    finally:
        if ws is not None:
            if session_opened:
                try:
                    ws.rpc(999, "session.end", {}, timeout=1.5)
                except Exception:
                    pass
            ws.close()


def _os_set_window_state(
    pids: list[int],
    target_state: str,
    *,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Best-effort OS fallback when BiDi cannot change window state."""
    plat = _normalize_platform(platform_name)
    valid_pids = [int(p) for p in pids if isinstance(p, int) and p > 0]
    if not valid_pids:
        return {"ok": False, "method": "os_fallback", "error": "未找到对应的浏览器进程 PID", "note": ""}

    if plat == "darwin":
        if shutil.which("osascript"):
            minimized_flag = "true" if target_state == "minimized" else "false"
            for pid in valid_pids:
                lines = [
                    'tell application "System Events"',
                    f"set targetProc to first process whose unix id is {pid}",
                    f'set value of attribute "AXMinimized" of every window of targetProc to {minimized_flag}',
                ]
                if target_state == "normal":
                    lines.append("set frontmost of targetProc to true")
                lines.append("end tell")
                try:
                    proc = subprocess.run(
                        ["osascript", "-e", "\n".join(lines)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=4,
                        check=False,
                    )
                    if proc.returncode == 0:
                        return {
                            "ok": True,
                            "method": "osascript",
                            "window_state": target_state,
                            "error": "",
                            "note": "",
                        }
                except (OSError, subprocess.SubprocessError):
                    continue
        return {"ok": False, "method": "osascript", "error": "无法通过 macOS System Events 调整窗口状态", "note": ""}

    if plat == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            sw_cmd = 6 if target_state == "minimized" else 9  # SW_MINIMIZE / SW_RESTORE
            pid_set = set(valid_pids)
            matched_hwnds: list[int] = []

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def _enum_cb(hwnd, _lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                proc_id = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
                if int(proc_id.value) in pid_set:
                    matched_hwnds.append(int(hwnd))
                return True

            user32.EnumWindows(_enum_cb, 0)
            if matched_hwnds:
                for hwnd in matched_hwnds:
                    user32.ShowWindow(hwnd, sw_cmd)
                return {
                    "ok": True,
                    "method": "win32_showwindow",
                    "window_state": target_state,
                    "error": "",
                    "note": "",
                }
        except Exception:
            pass
        return {"ok": False, "method": "win32_showwindow", "error": "无法通过 Windows API 调整窗口状态", "note": ""}

    # Linux: try xdotool or wmctrl (works on X11 and XWayland windows).
    xdotool_bin = shutil.which("xdotool")
    if xdotool_bin:
        for pid in valid_pids:
            try:
                search_proc = subprocess.run(
                    [xdotool_bin, "search", "--pid", str(pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=3,
                    check=False,
                )
                wids = [line.strip() for line in (search_proc.stdout or "").splitlines() if line.strip().isdigit()]
                if not wids:
                    continue
                action_cmd = "windowminimize" if target_state == "minimized" else "windowactivate"
                ok_any = False
                for wid in wids:
                    res = subprocess.run(
                        [xdotool_bin, action_cmd, wid],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3,
                        check=False,
                    )
                    if res.returncode == 0:
                        ok_any = True
                if ok_any:
                    note = (
                        "Wayland 下系统可能不会强行抢焦点，如窗口未置顶请从任务栏切回。"
                        if target_state == "normal" and _is_linux_wayland()
                        else ""
                    )
                    return {
                        "ok": True,
                        "method": "xdotool",
                        "window_state": target_state,
                        "error": "",
                        "note": note,
                    }
            except (OSError, subprocess.SubprocessError):
                continue

    wmctrl_bin = shutil.which("wmctrl")
    if wmctrl_bin:
        try:
            list_proc = subprocess.run(
                [wmctrl_bin, "-lp"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
                check=False,
            )
            pid_set = {str(p) for p in valid_pids}
            wids: list[str] = []
            for line in (list_proc.stdout or "").splitlines():
                parts = line.split(None, 4)
                if len(parts) >= 3 and parts[2] in pid_set:
                    wids.append(parts[0])
            if wids:
                ok_any = False
                for wid in wids:
                    cmd = (
                        [wmctrl_bin, "-i", "-r", wid, "-b", "add,hidden"]
                        if target_state == "minimized"
                        else [wmctrl_bin, "-i", "-a", wid]
                    )
                    res = subprocess.run(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3,
                        check=False,
                    )
                    if res.returncode == 0:
                        ok_any = True
                if ok_any:
                    note = (
                        "Wayland 下系统可能不会强行抢焦点，如窗口未置顶请从任务栏切回。"
                        if target_state == "normal" and _is_linux_wayland()
                        else ""
                    )
                    return {
                        "ok": True,
                        "method": "wmctrl",
                        "window_state": target_state,
                        "error": "",
                        "note": note,
                    }
        except (OSError, subprocess.SubprocessError):
            pass

    note = ""
    if _is_linux_wayland():
        note = (
            "Wayland 桌面环境不允许外部程序强行抢焦点，请从任务栏或系统通知切回窗口。"
            if target_state == "normal"
            else "当前 Wayland 桌面环境未安装可用窗口控制工具，可手动最小化窗口。"
        )
    return {
        "ok": False,
        "method": "os_fallback",
        "error": "未找到可用的系统窗口控制工具（xdotool / wmctrl）",
        "note": note,
    }


def _wait_for_debug_port(port: int, timeout: float, *, proc: Any = None) -> bool:
    if _debug_port_in_use(port):
        return True
    if timeout <= 0:
        return False
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        if proc is not None:
            poll_fn = getattr(proc, "poll", None)
            if callable(poll_fn):
                try:
                    if poll_fn() is not None:
                        return False
                except OSError:
                    pass
        if _debug_port_in_use(port):
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(_AUTO_MINIMIZE_POLL_INTERVAL, left))
    return _debug_port_in_use(port)


def _apply_window_state(
    account: dict[str, Any],
    target_state: str,
    *,
    pid: int | None = None,
    wait_ready: float = 0.0,
    proc: Any = None,
) -> dict[str, Any]:
    """Attempt to set window state via WebDriver BiDi first, then OS fallback."""
    _ensure_linux_gui_env()
    browser = str(account.get("browser") or "").strip().lower()
    raw_port = account.get("debug_port")
    port: int | None = None
    if raw_port is not None and not isinstance(raw_port, bool):
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            port = None

    bidi_res: dict[str, Any] | None = None
    if port is not None and _wait_for_debug_port(port, wait_ready, proc=proc):
        bidi_res = _bidi_set_window_state(port, target_state)
        if bidi_res.get("ok"):
            return bidi_res

    pids: list[int] = []
    if isinstance(pid, int) and pid > 0:
        pids.append(pid)
    profile_pids = _find_profile_pids(account.get("profile_dir"), browser=browser)
    for p in profile_pids:
        if p not in pids:
            pids.append(p)

    if pids:
        os_res = _os_set_window_state(pids, target_state)
        if os_res.get("ok"):
            return os_res
        if bidi_res is not None:
            note = str(bidi_res.get("note") or os_res.get("note") or "")
            return {
                "ok": False,
                "method": "bidi+os_fallback",
                "error": str(bidi_res.get("error") or os_res.get("error") or "窗口状态调整失败"),
                "note": note,
            }
        return os_res

    if bidi_res is not None:
        return bidi_res
    return {
        "ok": False,
        "method": "none",
        "error": "浏览器调试端口尚未就绪且未找到匹配的窗口进程",
        "note": "",
    }


def set_account_window_state(
    state_dir: str | Path | None,
    account_id: str,
    action: str,
) -> dict[str, Any]:
    """Hide (minimize) or show (restore) a running automation browser window."""
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")
    target_state = _normalize_window_action(action)

    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        _recover_expired_cooldowns(state, _utc_now())
        target = _find_account(state, target_id)
        if target is None:
            raise ValueError("未找到指定账号槽位。")
        account_snapshot = dict(target)

    browser = str(account_snapshot.get("browser") or "").strip().lower()
    if browser == "api":
        return {
            "ok": True,
            "changed": False,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "action": "hide" if target_state == "minimized" else "show",
            "window_state": "unknown",
            "method": "none",
            "note": "",
            "message": f"直连 API 槽位「{account_snapshot['label']}」无浏览器窗口。",
        }
    if browser == "safari":
        return {
            "ok": False,
            "changed": False,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "action": "hide" if target_state == "minimized" else "show",
            "window_state": "unknown",
            "method": "none",
            "note": "",
            "error": f"Safari 槽位「{account_snapshot['label']}」由 macOS Safari 管理，暂不支持远程隐藏或显示窗口。",
            "message": f"Safari 槽位「{account_snapshot['label']}」由 macOS Safari 管理，暂不支持远程隐藏或显示窗口。",
        }

    automation_ready = _is_slot_automation_ready(account_snapshot)
    window_running = automation_ready or _profile_in_use(account_snapshot.get("profile_dir"), browser=browser)
    if not window_running:
        _clear_tracked_window_state(account_snapshot["id"])
        err = f"账号「{account_snapshot['label']}」当前没有运行中的浏览器窗口。"
        return {
            "ok": False,
            "changed": False,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "action": "hide" if target_state == "minimized" else "show",
            "window_state": "unknown",
            "method": "none",
            "note": "",
            "error": err,
            "message": err,
        }
    if not automation_ready:
        err = f"账号「{account_snapshot['label']}」当前处于登录模式（未开启调试端口），仅支持隐藏或显示自动化窗口。"
        return {
            "ok": False,
            "changed": False,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "action": "hide" if target_state == "minimized" else "show",
            "window_state": "normal",
            "method": "none",
            "note": "",
            "error": err,
            "message": err,
        }

    res = _apply_window_state(account_snapshot, target_state, wait_ready=0.0)
    action_label = "hide" if target_state == "minimized" else "show"
    if res.get("ok"):
        _set_tracked_window_state(account_snapshot["id"], target_state)
        msg = (
            f"已最小化隐藏账号「{account_snapshot['label']}」的自动化窗口。"
            if target_state == "minimized"
            else f"已恢复显示账号「{account_snapshot['label']}」的自动化窗口。"
        )
        return {
            "ok": True,
            "changed": True,
            "account_id": account_snapshot["id"],
            "label": account_snapshot["label"],
            "action": action_label,
            "window_state": target_state,
            "method": str(res.get("method") or "bidi"),
            "note": str(res.get("note") or ""),
            "message": msg,
        }

    current_state = _resolve_window_state(
        account_snapshot["id"], window_running=True, automation_ready=True
    )
    err = str(res.get("error") or "调整窗口状态失败")
    return {
        "ok": False,
        "changed": False,
        "account_id": account_snapshot["id"],
        "label": account_snapshot["label"],
        "action": action_label,
        "window_state": current_state,
        "method": str(res.get("method") or "none"),
        "note": str(res.get("note") or ""),
        "error": err,
        "message": f"未能{'隐藏' if target_state == 'minimized' else '显示'}账号「{account_snapshot['label']}」的窗口：{err}",
    }


def stop_inactive_automation_accounts(
    state_dir: str | Path | None,
    keep_account_id: str | None = None,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Gracefully stop all running automation-mode slots other than `keep_account_id`.

    Never stops slots running in interactive login mode (where debug_port is not listening).
    """
    keep_id = str(keep_account_id or "").strip()
    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        accounts_snapshot = copy.deepcopy(state["accounts"])

    stopped_ids: list[str] = []
    stopped_accounts: list[dict[str, Any]] = []
    skipped_login_ids: list[str] = []
    failed_ids: list[str] = []

    for acc in accounts_snapshot:
        acc_id = str(acc.get("id") or "").strip()
        if not acc_id or acc_id == keep_id:
            continue
        browser = str(acc.get("browser") or "").strip().lower()
        if browser in ("safari", "api"):
            continue
        if not _is_slot_automation_ready(acc):
            if _profile_in_use(acc.get("profile_dir"), browser=browser):
                skipped_login_ids.append(acc_id)
            continue
        try:
            stop_res = stop_account_browser(state_dir, acc_id, timeout=timeout, force=False)
        except Exception:
            failed_ids.append(acc_id)
            continue
        if stop_res.get("stopped"):
            stopped_ids.append(acc_id)
            stopped_accounts.append(
                {
                    "id": acc_id,
                    "label": str(acc.get("label") or ""),
                    "debug_port": acc.get("debug_port"),
                    "graceful": bool(stop_res.get("graceful", False)),
                    "message": str(stop_res.get("message") or ""),
                }
            )
        else:
            failed_ids.append(acc_id)

    return {
        "ok": True,
        "keep_account_id": keep_id,
        "stopped_ids": stopped_ids,
        "stopped_accounts": stopped_accounts,
        "skipped_login_ids": skipped_login_ids,
        "failed_ids": failed_ids,
    }


# ------------------------------------------------------------------ Direct API credential vault & probe helpers


def set_account_credentials(
    state_dir: str | Path | None,
    account_id: str,
    raw_input: str | dict[str, Any] | list[Any],
    *,
    room_id: str = "",
    skip_probe: bool = False,
    list_dots_fn: Any = None,
    refresh_fn: Any = None,
    expected_slot_uid: str | None = None,
    expected_cred_version: int | None = None,
) -> dict[str, Any]:
    """Parse, encrypt-seal, and bind direct-API session credentials for an account slot."""
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")
    explicit_room_id = _validate_room_id(room_id)
    norm_exp_uid, norm_exp_ver = _parse_expected_generation(expected_slot_uid, expected_cred_version)

    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        existing = _find_account(state, target_id)
        if existing is None:
            raise ValueError("未找到指定账号槽位。")
        _check_expected_generation(existing, norm_exp_uid, norm_exp_ver)
        _checked_vault_key(state_dir, state, existing)
        existing_snapshot = dict(existing)
        snap_slot_uid = str(existing.get("slot_uid") or "").strip()
        snap_cred_version = int(existing.get("cred_version") or 0)

    parsed = parse_session_credential_input(raw_input)
    access_token = str(parsed.get("access_token") or "").strip()
    cookies = str(parsed.get("cookies") or "").strip()
    if not access_token and not cookies:
        raise ValueError("未能从输入中解析出有效的 accessToken 或 Cookie。")

    chatgpt_account_id = str(parsed.get("chatgpt_account_id") or "").strip()
    email = str(parsed.get("email") or "").strip()
    expires_at = parsed.get("expires_at")
    parsed_room_id = _validate_room_id(parsed.get("room_id") or "")

    warnings: list[str] = []
    if cookies and not access_token and not skip_probe:
        do_refresh = refresh_fn if callable(refresh_fn) else _cookie_refresher(state)
        try:
            refreshed = do_refresh(cookies)
            if isinstance(refreshed, dict):
                access_token = str(refreshed.get("access_token") or "").strip() or access_token
                chatgpt_account_id = (
                    str(refreshed.get("chatgpt_account_id") or "").strip() or chatgpt_account_id
                )
                email = str(refreshed.get("email") or "").strip() or email
                expires_at = refreshed.get("expires_at") or expires_at
        except Exception as exc:
            warnings.append(redact_sensitive(str(exc)))

    snapshot_room_id = explicit_room_id or parsed_room_id or str(existing_snapshot.get("room_id") or "").strip()
    auto_room_id = ""
    auto_dot_id = ""
    room_auto_bound = False

    if not snapshot_room_id and not skip_probe and access_token:
        do_list_dots = list_dots_fn if callable(list_dots_fn) else list_dots
        try:
            dots = do_list_dots(access_token, chatgpt_account_id or None)
            picked = pick_default_dot(dots if isinstance(dots, list) else [])
            if picked and picked.get("room_id"):
                auto_room_id = _validate_room_id(picked["room_id"])
                auto_dot_id = _validate_meta_str(
                    picked.get("dot_id") or "", field_label="dot_id", max_len=128
                )
            else:
                warnings.append("未自动发现绑定了 room_id 的 Dot，请手动填写 room_id。")
        except Exception as exc:
            warnings.append(redact_sensitive(str(exc)))

    parsed_exp = _parse_iso_utc(expires_at)
    norm_expires = _iso_utc(parsed_exp) if parsed_exp is not None else None
    valid_chatgpt_account_id = (
        _validate_meta_str(chatgpt_account_id, field_label="chatgpt_account_id", max_len=128)
        if chatgpt_account_id
        else ""
    )
    valid_email = (
        _validate_meta_str(email, field_label="account_email", max_len=254)
        if email
        else ""
    )
    now_iso = _iso_utc(_utc_now())
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        target = _find_account(state, target_id)
        if target is None:
            raise ValueError("未找到指定账号槽位。")
        if not _matches_slot_generation(target, snap_slot_uid, snap_cred_version):
            raise DotApiError(
                "账号槽位已发生并发变更或重建，已放弃写入过时凭据。",
                code="ACCOUNT_STALE",
                status=409,
            )
        with _credential_change(
            state_dir,
            state,
            target,
            {
                "access_token": access_token,
                "cookies": cookies,
                "chatgpt_account_id": valid_chatgpt_account_id,
                "email": valid_email,
                "expires_at": norm_expires,
                "updated_at": now_iso,
            },
        ):
            if explicit_room_id:
                target["room_id"] = explicit_room_id
            elif parsed_room_id:
                target["room_id"] = parsed_room_id
            elif auto_room_id and not str(target.get("room_id") or "").strip():
                target["room_id"] = auto_room_id
                room_auto_bound = True
            if auto_dot_id and not str(target.get("dot_id") or "").strip():
                target["dot_id"] = auto_dot_id
            if valid_chatgpt_account_id:
                target["chatgpt_account_id"] = valid_chatgpt_account_id
            if valid_email:
                target["account_email"] = valid_email
            target["token_expires_at"] = norm_expires
            target["cred_version"] = int(target.get("cred_version") or 0) + 1
            target["last_token_refresh_error"] = ""
            target["token_refresh_backoff_until"] = None
            target["updated_at"] = now_iso
            _save_state_unlocked(path, state)
        snapshot = copy.deepcopy(state)

    pool = _build_status_response(snapshot, state_dir=state_dir)
    account_view = next((acc for acc in pool["accounts"] if acc["id"] == target_id), None)
    if account_view is None:
        account_view = _attach_launch_fields(existing_snapshot, state_dir=state_dir)
    return {
        "ok": True,
        "account": dict(account_view),
        "pool": pool,
        "room_auto_bound": room_auto_bound,
        "warning": redact_sensitive("; ".join(w for w in warnings if w)),
    }


def verify_account_api(
    state_dir: str | Path | None,
    account_id: str,
    *,
    list_dots_fn: Any = None,
    refresh_fn: Any = None,
) -> dict[str, Any]:
    """Verify direct-API connectivity via list_dots, auto-refreshing once on 401 with cookies."""
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")

    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        existing = _find_account(state, target_id)
        if existing is None:
            raise ValueError("未找到指定账号槽位。")
        acc_snapshot = dict(existing)
        snap_slot_uid = str(existing.get("slot_uid") or "").strip()
        snap_cred_version = int(existing.get("cred_version") or 0)
        cred = _unseal_account_credentials(state_dir, target_id, state=state)

    access_token = str(cred.get("access_token") or "").strip()
    cookies = str(cred.get("cookies") or "").strip()
    chatgpt_account_id = str(
        cred.get("chatgpt_account_id") or acc_snapshot.get("chatgpt_account_id") or ""
    ).strip()
    email = str(cred.get("email") or acc_snapshot.get("account_email") or "").strip()
    expires_at = cred.get("expires_at") if "expires_at" in cred else acc_snapshot.get("token_expires_at")
    room_id = str(acc_snapshot.get("room_id") or "").strip()

    if not access_token and not cookies:
        return {
            "ok": False,
            "connected": False,
            "account_id": target_id,
            "room_id": room_id,
            "dots": [],
            "token_expires_at": expires_at,
            "error_code": "AUTH_EXPIRED",
            "error": "该槽位尚未导入会话凭据。",
        }

    do_list_dots = list_dots_fn if callable(list_dots_fn) else list_dots
    do_refresh = refresh_fn if callable(refresh_fn) else _cookie_refresher(state)

    def _do_cookie_refresh() -> None:
        nonlocal access_token, cookies, chatgpt_account_id, email, expires_at, snap_cred_version
        old_iat = None
        if access_token:
            old_jwt = decode_jwt_payload(access_token) or {}
            if isinstance(old_jwt.get("iat"), (int, float)) and not isinstance(old_jwt.get("iat"), bool):
                old_iat = old_jwt.get("iat")
        try:
            refreshed = do_refresh(cookies, force_refresh=True, failed_token_iat=old_iat)
        except TypeError:
            refreshed = do_refresh(cookies)
        if not isinstance(refreshed, dict) or not str(refreshed.get("access_token") or "").strip():
            raise DotApiError("Session refresh did not return a valid access_token.", code="AUTH_EXPIRED", status=401)
        access_token = str(refreshed["access_token"]).strip()
        rotated_cookies = str(refreshed.get("cookies") or "").strip()
        if rotated_cookies:
            cookies = rotated_cookies
        chatgpt_account_id = str(refreshed.get("chatgpt_account_id") or "").strip() or chatgpt_account_id
        email = str(refreshed.get("email") or "").strip() or email
        parsed_exp = _parse_iso_utc(refreshed.get("expires_at"))
        expires_at = _iso_utc(parsed_exp) if parsed_exp is not None else None
        valid_acct_id = (
            _validate_meta_str(chatgpt_account_id, field_label="chatgpt_account_id", max_len=128)
            if chatgpt_account_id
            else ""
        )
        valid_email = (
            _validate_meta_str(email, field_label="account_email", max_len=254)
            if email
            else ""
        )
        now_iso = _iso_utc(_utc_now())
        with get_file_lock(path):
            st, _ = _load_state_unlocked(path)
            tgt = _find_account(st, target_id)
            if tgt is None:
                raise DotApiError("账号槽位已被删除，已放弃写入凭据。", code="ACCOUNT_DELETED", status=404)
            if not _matches_slot_generation(tgt, snap_slot_uid, snap_cred_version):
                raise DotApiError(
                    "账号槽位已发生并发变更或重建，已放弃写入过时凭据。",
                    code="ACCOUNT_STALE",
                    status=409,
                )
            with _credential_change(
                state_dir,
                st,
                tgt,
                {
                    "access_token": access_token,
                    "cookies": cookies,
                    "chatgpt_account_id": valid_acct_id,
                    "email": valid_email,
                    "expires_at": expires_at,
                    "updated_at": now_iso,
                },
            ):
                if valid_acct_id:
                    tgt["chatgpt_account_id"] = valid_acct_id
                if valid_email:
                    tgt["account_email"] = valid_email
                tgt["token_expires_at"] = expires_at
                tgt["cred_version"] = int(tgt.get("cred_version") or 0) + 1
                tgt["updated_at"] = now_iso
                _save_state_unlocked(path, st)
            snap_cred_version = tgt["cred_version"]

    try:
        if not access_token and cookies:
            _do_cookie_refresh()
        try:
            dots = do_list_dots(access_token, chatgpt_account_id or None)
        except DotApiError as exc:
            if (exc.status == 401 or exc.code == "AUTH_EXPIRED") and cookies:
                _do_cookie_refresh()
                dots = do_list_dots(access_token, chatgpt_account_id or None)
            else:
                raise
    except DotApiError as exc:
        return {
            "ok": False,
            "connected": False,
            "account_id": target_id,
            "room_id": room_id,
            "dots": [],
            "token_expires_at": expires_at,
            "error_code": exc.code,
            "error": redact_sensitive(str(exc)),
        }
    except Exception as exc:
        return {
            "ok": False,
            "connected": False,
            "account_id": target_id,
            "room_id": room_id,
            "dots": [],
            "token_expires_at": expires_at,
            "error_code": "HTTP_ERROR",
            "error": redact_sensitive(str(exc)),
        }

    dots_list = list(dots) if isinstance(dots, list) else []
    if not room_id:
        picked = pick_default_dot(dots_list)
        if picked and picked.get("room_id"):
            room_id = _validate_room_id(picked["room_id"])
            dot_id = _validate_meta_str(picked.get("dot_id") or "", field_label="dot_id", max_len=128)
            now_iso = _iso_utc(_utc_now())
            with get_file_lock(path):
                st, _ = _load_state_unlocked(path)
                tgt = _find_account(st, target_id)
                _check_expected_generation(tgt, snap_slot_uid, snap_cred_version)
                if tgt is not None and not tgt.get("room_id"):
                    tgt["room_id"] = room_id
                    if dot_id:
                        tgt["dot_id"] = dot_id
                    tgt["cred_version"] += 1
                    tgt["updated_at"] = now_iso
                    _save_state_unlocked(path, st)

    return {
        "ok": True,
        "connected": True,
        "account_id": target_id,
        "room_id": room_id,
        "dots": dots_list,
        "token_expires_at": expires_at,
        "error_code": "",
        "error": "",
    }


def get_account_runtime_auth(
    state_dir: str | Path | None,
    account_id: str,
) -> dict[str, Any]:
    """Unseal and return runtime direct-API auth for loopback-authenticated callers (dotctl)."""
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")
    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        target = _find_account(state, target_id)
        if target is None:
            raise ValueError("未找到指定账号槽位。")
        acc_snapshot = dict(target)
        cred = _unseal_account_credentials(state_dir, target_id, state=state)

    return {
        "ok": True,
        "account_id": acc_snapshot["id"],
        "slot_uid": str(acc_snapshot.get("slot_uid") or "").strip(),
        "cred_version": int(acc_snapshot.get("cred_version") or 0),
        "label": acc_snapshot["label"],
        "room_id": str(acc_snapshot.get("room_id") or "").strip(),
        "dot_id": str(acc_snapshot.get("dot_id") or "").strip(),
        "access_token": str(cred.get("access_token") or "").strip(),
        "cookies": str(cred.get("cookies") or "").strip(),
        "chatgpt_account_id": str(
            cred.get("chatgpt_account_id") or acc_snapshot.get("chatgpt_account_id") or ""
        ).strip(),
        "expires_at": cred.get("expires_at") if "expires_at" in cred else acc_snapshot.get("token_expires_at"),
    }


def refresh_account_api_token(
    state_dir: str | Path | None,
    account_id: str,
    *,
    access_token: str = "",
    cookies: str = "",
    expires_at: str = "",
    chatgpt_account_id: str = "",
    room_id: str = "",
    refresh_fn: Any = None,
    allow_browser_fallback: bool = True,
    timeout_sec: float = 60.0,
    expected_slot_uid: str | None = None,
    expected_cred_version: int | None = None,
) -> dict[str, Any]:
    """Update, cookie-refresh, or browser-fallback refresh an account slot's access_token."""
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")
    explicit_room_id = _validate_room_id(room_id) if room_id else ""
    norm_exp_uid, norm_exp_ver = _parse_expected_generation(expected_slot_uid, expected_cred_version)

    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        existing = _find_account(state, target_id)
        if existing is None:
            raise ValueError("未找到指定账号槽位。")
        _check_expected_generation(existing, norm_exp_uid, norm_exp_ver)
        acc_snapshot = dict(existing)
        snap_slot_uid = str(existing.get("slot_uid") or "").strip()
        snap_cred_version = int(existing.get("cred_version") or 0)
        cred = _unseal_account_credentials(state_dir, target_id, state=state)
    stored_cookies = str(cred.get("cookies") or "").strip()
    incoming_cookies = str(cookies or "").strip()
    cookies = (
        merge_cookie_headers(stored_cookies, incoming_cookies, replace_session_family=True)
        if incoming_cookies
        else stored_cookies
    )
    new_token = str(access_token or "").strip()
    new_acct = str(chatgpt_account_id or "").strip()
    new_email = str(cred.get("email") or acc_snapshot.get("account_email") or "").strip()
    new_expires: str | None = str(expires_at or "").strip() or None

    if new_token:
        jwt_payload = decode_jwt_payload(new_token) or {}
        if not new_acct:
            new_acct = (
                str(jwt_payload.get("chatgpt_account_id") or "").strip()
                or str(cred.get("chatgpt_account_id") or acc_snapshot.get("chatgpt_account_id") or "").strip()
            )
        if jwt_payload.get("email"):
            new_email = str(jwt_payload["email"]).strip()
        if not new_expires and jwt_payload.get("exp") is not None:
            try:
                new_expires = datetime.fromtimestamp(float(jwt_payload["exp"]), tz=timezone.utc).isoformat()
            except (ValueError, OSError, OverflowError):
                pass
    else:
        cookie_err: Exception | None = None
        refreshed: Any = None
        if cookies:
            do_refresh = refresh_fn if callable(refresh_fn) else _cookie_refresher(state)
            old_iat = None
            old_tok = str(cred.get("access_token") or "").strip()
            if old_tok:
                old_jwt = decode_jwt_payload(old_tok) or {}
                if isinstance(old_jwt.get("iat"), (int, float)) and not isinstance(old_jwt.get("iat"), bool):
                    old_iat = old_jwt.get("iat")
            try:
                try:
                    refreshed = do_refresh(cookies, force_refresh=True, failed_token_iat=old_iat)
                except TypeError:
                    refreshed = do_refresh(cookies)
                if not isinstance(refreshed, dict) or not str(refreshed.get("access_token") or "").strip():
                    cookie_err = DotApiError(
                        "刷新会话未返回有效的 access_token。", code="AUTH_EXPIRED", status=401
                    )
                    refreshed = None
            except Exception as exc:
                cookie_err = exc
                refreshed = None
        else:
            cookie_err = DotApiError(
                "该槽位没有可用的 Cookies，无法自动刷新令牌。", code="AUTH_EXPIRED", status=401
            )

        if refreshed is None:
            if allow_browser_fallback and _slot_can_auto_extract_token(acc_snapshot):
                browser_res = extract_account_api_token_via_browser(
                    state_dir,
                    target_id,
                    hidden=True,
                    switch_to_api=False,
                    timeout_sec=timeout_sec,
                    expected_slot_uid=snap_slot_uid,
                    expected_cred_version=snap_cred_version,
                )
                if browser_res.get("ok"):
                    if explicit_room_id and explicit_room_id != str(browser_res.get("room_id") or "").strip():
                        expected_fb_ver = int(
                            (browser_res.get("account") or {}).get("cred_version")
                            if isinstance(browser_res.get("account"), dict)
                            and (browser_res.get("account") or {}).get("cred_version") is not None
                            else (snap_cred_version + 1)
                        )
                        now_iso_fb = _iso_utc(_utc_now())
                        with get_file_lock(path):
                            st_fb, _ = _load_state_unlocked(path)
                            tgt_fb = _find_account(st_fb, target_id)
                            if tgt_fb is None:
                                raise ValueError("未找到指定账号槽位。")
                            if not _matches_slot_generation(tgt_fb, snap_slot_uid, expected_fb_ver):
                                raise DotApiError(
                                    "账号槽位已发生并发变更或重建，已放弃写入过时配置。",
                                    code="ACCOUNT_STALE",
                                    status=409,
                                )
                            tgt_fb["room_id"] = explicit_room_id
                            tgt_fb["cred_version"] = int(tgt_fb.get("cred_version") or 0) + 1
                            tgt_fb["updated_at"] = now_iso_fb
                            _save_state_unlocked(path, st_fb)
                            snap_fb = copy.deepcopy(st_fb)
                        pool_fb = _build_status_response(snap_fb, state_dir=state_dir)
                        acc_fb = next(
                            (acc for acc in pool_fb["accounts"] if acc["id"] == target_id),
                            browser_res["account"],
                        )
                        return {
                            "ok": True,
                            "account": dict(acc_fb),
                            "pool": pool_fb,
                            "token_expires_at": browser_res.get("token_expires_at"),
                            "refreshed_via": "browser",
                        }
                    return {
                        "ok": True,
                        "account": dict(browser_res["account"]),
                        "pool": browser_res["pool"],
                        "token_expires_at": browser_res.get("token_expires_at"),
                        "refreshed_via": "browser",
                    }
                fb_err_code = str(browser_res.get("error_code") or "AUTH_EXPIRED")
                fb_status = 409 if fb_err_code == "ACCOUNT_STALE" else (404 if fb_err_code == "ACCOUNT_DELETED" else 401)
                raise DotApiError(
                    str(browser_res.get("error") or "浏览器自动提取令牌失败。"),
                    code=fb_err_code,
                    status=fb_status,
                )
            if isinstance(cookie_err, DotApiError):
                raise cookie_err
            raise DotApiError(
                redact_sensitive(str(cookie_err or "刷新令牌失败。")),
                code="AUTH_EXPIRED",
                status=401,
            )

        new_token = str(refreshed["access_token"]).strip()
        rotated_cookies = str(refreshed.get("cookies") or "").strip()
        if rotated_cookies:
            cookies = rotated_cookies
        new_acct = (
            new_acct
            or str(refreshed.get("chatgpt_account_id") or "").strip()
            or str(cred.get("chatgpt_account_id") or acc_snapshot.get("chatgpt_account_id") or "").strip()
        )
        new_email = str(refreshed.get("email") or "").strip() or new_email
        new_expires = refreshed.get("expires_at") or new_expires

    parsed_exp = _parse_iso_utc(new_expires)
    norm_expires = _iso_utc(parsed_exp) if parsed_exp is not None else None
    valid_new_acct = (
        _validate_meta_str(new_acct, field_label="chatgpt_account_id", max_len=128)
        if new_acct
        else ""
    )
    valid_new_email = (
        _validate_meta_str(new_email, field_label="account_email", max_len=254)
        if new_email
        else ""
    )
    now_iso = _iso_utc(_utc_now())

    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        target = _find_account(state, target_id)
        if target is None:
            raise ValueError("未找到指定账号槽位。")
        if not _matches_slot_generation(target, snap_slot_uid, snap_cred_version):
            raise DotApiError(
                "账号槽位已发生并发变更或重建，已放弃写入过时凭据。",
                code="ACCOUNT_STALE",
                status=409,
            )
        with _credential_change(
            state_dir,
            state,
            target,
            {
                "access_token": new_token,
                "cookies": cookies,
                "chatgpt_account_id": valid_new_acct,
                "email": valid_new_email,
                "expires_at": norm_expires,
                "updated_at": now_iso,
            },
        ):
            if valid_new_acct:
                target["chatgpt_account_id"] = valid_new_acct
            if valid_new_email:
                target["account_email"] = valid_new_email
            target["token_expires_at"] = norm_expires
            target["cred_version"] = int(target.get("cred_version") or 0) + 1
            if explicit_room_id:
                target["room_id"] = explicit_room_id
            target["last_token_refresh_at"] = now_iso
            target["last_token_refresh_error"] = ""
            target["token_refresh_backoff_until"] = None
            target["updated_at"] = now_iso
            _save_state_unlocked(path, state)
        snapshot = copy.deepcopy(state)

    pool = _build_status_response(snapshot, state_dir=state_dir)
    account_view = next((acc for acc in pool["accounts"] if acc["id"] == target_id), None)
    if account_view is None:
        account_view = _attach_launch_fields(acc_snapshot, state_dir=state_dir)
    return {
        "ok": True,
        "account": dict(account_view),
        "pool": pool,
        "token_expires_at": norm_expires,
    }


# ------------------------------------------------------------------ Hidden browser token extraction & auto-refresh


@contextlib.contextmanager
def _browser_token_extract_lock(state_dir: str | Path | None):
    """Serialize all browser-based token extractions in-process and across processes."""
    lock_path = _root(state_dir) / _BROWSER_TOKEN_REFRESH_LOCK_FILENAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _BROWSER_TOKEN_REFRESH_LOCK:
        with get_file_lock(lock_path):
            yield


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _detect_cloudflare_challenge(title: str, body: str, status: int | None = None) -> bool:
    t_low = str(title or "").strip().lower()
    b_low = str(body or "").strip().lower()
    if "just a moment" in t_low or "attention required" in t_low or "cloudflare" in t_low:
        return True
    if "cf-mitigated" in b_low or "/cdn-cgi/challenge-platform" in b_low or "cf_chl_opt" in b_low:
        return True
    if status == 403 and ("<html" in b_low or "<!doctype html" in b_low):
        return True
    return False


def _cleanup_uncertain_key(state_dir: str | Path | None, profile_dir: str) -> str:
    root_str = str(_root(state_dir))
    prof_str = str(Path(profile_dir).expanduser()) if profile_dir else ""
    return f"{root_str}::{prof_str}"


def _mark_browser_cleanup_uncertain(
    state_dir: str | Path | None,
    profile_dir: str,
    cooldown_sec: float | None = None,
) -> None:
    dur = _BROWSER_CLEANUP_UNCERTAIN_COOLDOWN_SEC if cooldown_sec is None else max(0.0, float(cooldown_sec))
    _BROWSER_CLEANUP_UNCERTAIN_UNTIL[_cleanup_uncertain_key(state_dir, profile_dir)] = time.monotonic() + dur


def _browser_cleanup_uncertain_remaining(
    state_dir: str | Path | None,
    profile_dir: str,
) -> float:
    key = _cleanup_uncertain_key(state_dir, profile_dir)
    until = _BROWSER_CLEANUP_UNCERTAIN_UNTIL.get(key)
    if until is None:
        return 0.0
    rem = until - time.monotonic()
    if rem <= 0:
        _BROWSER_CLEANUP_UNCERTAIN_UNTIL.pop(key, None)
        return 0.0
    return rem


def _profile_lock_released(profile_dir: str | Path | None) -> bool:
    if not profile_dir:
        return True
    p = Path(profile_dir).expanduser()
    for lock_name in (".parentlock", "parent.lock", "lock"):
        if (p / lock_name).exists():
            return False
    return True


def _terminate_temp_browser_proc(
    proc: Any,
    *,
    graceful_timeout: float = 10.0,
    pgid: int | None = None,
    profile_dir: str | Path | None = None,
) -> bool:
    """Terminate a temporary browser process tree cleanly so SQLite WAL flushes.

    Prefers waiting on an already-initiated graceful exit (e.g. BiDi browser.close),
    then signaling the main browser process only (SIGTERM / taskkill without /F) and
    waiting for profile lock release before escalating to process-group SIGKILL / /F.
    """
    if proc is None:
        return True

    eff_graceful = max(0.1, float(graceful_timeout))
    pid = getattr(proc, "pid", None)
    valid_pid = pid if isinstance(pid, int) and pid > 0 else None
    poll_fn = getattr(proc, "poll", None)
    wait_fn = getattr(proc, "wait", None)
    term_fn = getattr(proc, "terminate", None)
    kill_fn = getattr(proc, "kill", None)

    def _is_proc_running() -> bool:
        if not callable(poll_fn):
            return False
        try:
            return poll_fn() is None
        except OSError:
            return False

    if os.name == "nt":
        deadline = time.monotonic() + eff_graceful
        was_running = _is_proc_running()
        tree_killed = False
        if was_running:
            # Wait briefly if BiDi browser.close already initiated shutdown.
            if callable(wait_fn):
                with contextlib.suppress(Exception):
                    wait_fn(timeout=min(2.0, eff_graceful))
            if _is_proc_running() and valid_pid is not None:
                # Graceful WM_CLOSE first so Firefox flushes cookies.sqlite-wal.
                with contextlib.suppress(Exception):
                    tk_grace = subprocess.run(
                        ["taskkill", "/T", "/PID", str(valid_pid)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=max(2.0, min(4.0, eff_graceful)),
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                        check=False,
                    )
                    if getattr(tk_grace, "returncode", 1) == 0 and callable(wait_fn) and _is_proc_running():
                        with contextlib.suppress(Exception):
                            wait_fn(timeout=max(0.1, deadline - time.monotonic()))
                    if not _is_proc_running() and getattr(tk_grace, "returncode", 1) == 0:
                        tree_killed = True
        if not tree_killed and valid_pid is not None:
            try:
                tk_res = subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(valid_pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=max(3.0, eff_graceful),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    check=False,
                )
                tree_killed = getattr(tk_res, "returncode", 1) == 0
            except Exception:
                tree_killed = False
        if not tree_killed:
            if _is_proc_running() and callable(term_fn):
                with contextlib.suppress(OSError, ProcessLookupError):
                    term_fn()
            if callable(wait_fn):
                with contextlib.suppress(Exception):
                    wait_fn(timeout=eff_graceful)
            if _is_proc_running() and callable(kill_fn):
                with contextlib.suppress(OSError, ProcessLookupError):
                    kill_fn()
        if callable(wait_fn):
            with contextlib.suppress(Exception):
                wait_fn(timeout=3.0)
        return bool(tree_killed and not _is_proc_running())

    # POSIX: allow Firefox main process to flush cookies.sqlite-wal cleanly before
    # escalating to the whole process group.
    target_pgid: int | None = None
    if isinstance(pgid, int) and pgid > 0:
        target_pgid = pgid
    elif valid_pid is not None:
        target_pgid = valid_pid
        if hasattr(os, "getpgid"):
            try:
                resolved_pgid = os.getpgid(valid_pid)
                if isinstance(resolved_pgid, int) and resolved_pgid > 0:
                    target_pgid = resolved_pgid
            except (ProcessLookupError, PermissionError, OSError):
                target_pgid = valid_pid

    self_pgid: int | None = None
    if hasattr(os, "getpgid"):
        with contextlib.suppress(OSError):
            self_pgid = os.getpgid(os.getpid())
    if target_pgid is not None and self_pgid is not None and target_pgid == self_pgid:
        target_pgid = None

    has_killpg = target_pgid is not None and hasattr(os, "killpg")

    def _pgid_state() -> str:
        if not has_killpg or target_pgid is None:
            return "unknown"
        try:
            os.killpg(target_pgid, 0)
            return "alive"
        except ProcessLookupError:
            return "gone"
        except (PermissionError, OSError):
            return "unknown"

    deadline = time.monotonic() + eff_graceful

    # Phase 1: signal ONLY the main browser process (SIGTERM) so Firefox runs its
    # normal shutdown sequence and checkpoints cookies.sqlite-wal cleanly.
    if _is_proc_running() and callable(term_fn):
        with contextlib.suppress(OSError, ProcessLookupError):
            term_fn()

    if callable(wait_fn) and _is_proc_running():
        try:
            wait_fn(timeout=max(0.05, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            pass

    # Wait briefly for any helper child processes and profile lock to release naturally.
    while (_pgid_state() == "alive" or not _profile_lock_released(profile_dir)) and time.monotonic() < deadline:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(0.05, rem))

    # Phase 2: if any process in the group still lingers, send SIGTERM to the group first.
    if has_killpg and target_pgid is not None and _pgid_state() == "alive":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(target_pgid, signal.SIGTERM)
        pg_grace = time.monotonic() + min(1.5, max(0.05, eff_graceful * 0.25))
        while _pgid_state() == "alive" and time.monotonic() < pg_grace:
            time.sleep(0.05)

    still_pg_alive = _pgid_state() == "alive"
    still_proc_running = _is_proc_running()
    if still_pg_alive or still_proc_running:
        if has_killpg and target_pgid is not None and still_pg_alive:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(target_pgid, signal.SIGKILL)
        if still_proc_running and callable(kill_fn):
            with contextlib.suppress(OSError, ProcessLookupError):
                kill_fn()
        if callable(wait_fn):
            with contextlib.suppress(Exception):
                wait_fn(timeout=3.0)
        if has_killpg and target_pgid is not None:
            reap_deadline = time.monotonic() + 0.5
            while _pgid_state() == "alive" and time.monotonic() < reap_deadline:
                time.sleep(0.02)

    if _is_proc_running():
        return False
    if has_killpg and target_pgid is not None:
        return _pgid_state() == "gone"
    return valid_pid is None


_CHATGPT_PERSIST_COOKIE_NAMES = frozenset(
    {
        "__secure-next-auth.session-token",
        "oai-did",
        "cf_clearance",
        "_puid",
        "_account",
        "oai-client-auth-info",
        "oai-client-session-epoch",
    }
)


def _is_relevant_chatgpt_cookie(name: str, domain: str) -> bool:
    dom = str(domain or "").strip().lower().lstrip(".")
    if dom and not (dom == "chatgpt.com" or dom.endswith(".chatgpt.com")):
        return False
    low = str(name or "").strip().lower()
    if not low:
        return False
    if low in _CHATGPT_PERSIST_COOKIE_NAMES:
        return True
    return low.startswith("__secure-next-auth.session-token.")


def _extract_bidi_chatgpt_cookies(ws: _BiDiWSClient, req_id: int, timeout: float) -> tuple[str, int]:
    """Read chatgpt.com session/clearance cookies via WebDriver BiDi storage.getCookies."""
    try:
        resp = ws.rpc(req_id, "storage.getCookies", {}, timeout=timeout)
        req_id += 1
        if resp.get("type") != "success":
            return "", req_id
        raw_cookies = (resp.get("result") or {}).get("cookies") or []
        if not isinstance(raw_cookies, list):
            return "", req_id
        pairs: dict[str, str] = {}
        for item in raw_cookies:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            domain = str(item.get("domain") or "").strip()
            if not _is_relevant_chatgpt_cookie(name, domain):
                continue
            val_obj = item.get("value")
            if isinstance(val_obj, dict):
                val = str(val_obj.get("value") or "").strip()
            else:
                val = str(val_obj or "").strip()
            if val:
                pairs[name] = val
        return "; ".join(f"{k}={v}" for k, v in pairs.items()), req_id
    except Exception:
        return "", req_id + 1


def _read_chatgpt_cookies_from_firefox_profile(profile_dir: str | Path | None) -> str:
    """Read non-expired chatgpt.com session cookies from a private copy of Firefox cookies.sqlite."""
    if not profile_dir:
        return ""
    profile_path = Path(profile_dir).expanduser()
    src_db = profile_path / "cookies.sqlite"
    if not src_db.is_file():
        return ""
    import sqlite3
    import tempfile

    tmp_dir = tempfile.mkdtemp(prefix="dotweb2pc-cookies-")
    conn = None
    try:
        copy_db = Path(tmp_dir) / "cookies.sqlite"
        shutil.copyfile(src_db, copy_db)
        for suffix in ("-wal", "-shm"):
            wal_src = profile_path / f"cookies.sqlite{suffix}"
            with contextlib.suppress(OSError):
                st = os.lstat(wal_src)
                if stat.S_ISREG(st.st_mode) and st.st_size <= 16 * 1024 * 1024:
                    shutil.copyfile(wal_src, Path(tmp_dir) / f"cookies.sqlite{suffix}")
        conn = sqlite3.connect(str(copy_db), timeout=1.0)
        conn.execute("PRAGMA trusted_schema = OFF")
        now_sec = int(time.time())
        rows = conn.execute(
            "SELECT host, name, value, expiry FROM moz_cookies "
            "WHERE host LIKE '%chatgpt.com'"
        ).fetchall()
        pairs: dict[str, str] = {}
        for host, name, val, expiry in rows:
            name_s = str(name or "").strip()
            val_s = str(val or "").strip()
            if not val_s or not _is_relevant_chatgpt_cookie(name_s, str(host or "")):
                continue
            if isinstance(expiry, (int, float)) and expiry > 0 and expiry <= now_sec:
                continue
            pairs[name_s] = val_s
        return "; ".join(f"{k}={v}" for k, v in pairs.items())
    except (OSError, ValueError, sqlite3.Error):
        return ""
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _parse_strict_session_json(raw_body: str) -> dict[str, Any]:
    """Parse /api/auth/session JSON strictly so logged-out HTML redirects cannot yield false JWTs."""
    text = str(raw_body or "").strip()
    if not text or not text.startswith("{"):
        return {}
    try:
        obj = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(obj, dict):
        return {}
    if not str(obj.get("accessToken") or obj.get("access_token") or "").strip():
        return {}
    return parse_session_credential_input(obj)


def _bidi_extract_chatgpt_session(
    port: int,
    *,
    timeout_sec: float = 45.0,
    dot_url: str = "",
    allow_direct_navigate: bool = True,
    force_refresh: bool = True,
    failed_token_iat: int | float | None = None,
    close_browser: bool = False,
) -> dict[str, Any]:
    """Connect over loopback WebDriver BiDi and fetch /api/auth/session JSON + cookies."""
    deadline = time.monotonic() + max(5.0, float(timeout_sec))

    def _rem(cap: float = 20.0) -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("浏览器提取会话超时")
        return max(1.0, min(cap, left))

    ws: _BiDiWSClient | None = None
    session_opened = False
    req_id = 1
    try:
        ws = _BiDiWSClient("127.0.0.1", int(port), "/session", timeout=_rem(15.0))
        new_resp = ws.rpc(req_id, "session.new", {"capabilities": {}}, timeout=_rem(15.0))
        req_id += 1
        if new_resp.get("type") != "success":
            err = str(new_resp.get("message") or new_resp.get("error") or "无法创建 BiDi 会话")
            return {"ok": False, "error_code": "EXTRACTION_FAILED", "error": redact_sensitive(err)}
        session_opened = True

        tree_resp = ws.rpc(req_id, "browsingContext.getTree", {}, timeout=_rem(15.0))
        req_id += 1
        contexts = (tree_resp.get("result") or {}).get("contexts") or []
        if not contexts:
            return {"ok": False, "error_code": "EXTRACTION_FAILED", "error": "浏览器未创建可用页面上下文"}

        chosen = next(
            (c for c in contexts if isinstance(c, dict) and "chatgpt.com" in str(c.get("url") or "").lower()),
            contexts[0],
        )
        ctx_id = str(chosen.get("context") or "")
        cur_url = str(chosen.get("url") or "")

        if "chatgpt.com" not in cur_url.lower():
            nav_target = dot_url or "https://chatgpt.com/"
            ws.rpc(
                req_id,
                "browsingContext.navigate",
                {"context": ctx_id, "url": nav_target, "wait": "complete"},
                timeout=_rem(30.0),
            )
            req_id += 1

        # Strategy 1: in-page fetch('/api/auth/session?refresh=true&reason=token_expired', {credentials:'include', cache:'no-store'})
        # with fallback to plain '/api/auth/session'.
        fetch_urls = (
            ["/api/auth/session?refresh=true&reason=token_expired", "/api/auth/session"]
            if force_refresh
            else ["/api/auth/session"]
        )
        extra_hdrs: dict[str, str] = {"Cache-Control": "no-cache"}
        if force_refresh and isinstance(failed_token_iat, (int, float)) and not isinstance(failed_token_iat, bool):
            extra_hdrs["X-OpenAI-Failed-Access-Token-Iat"] = str(int(failed_token_iat))

        for target_path in fetch_urls:
            hdrs_json = json.dumps(extra_hdrs if "refresh=true" in target_path else {"Cache-Control": "no-cache"})
            fetch_expr = (
                "(async () => {"
                "  try {"
                f"    const res = await fetch({json.dumps(target_path)}, {{ credentials: 'include', cache: 'no-store', headers: {hdrs_json} }});"
                "    const text = await res.text();"
                "    return JSON.stringify({ status: res.status, title: document.title || '', body: text });"
                "  } catch (e) {"
                "    return JSON.stringify({ status: -1, title: document.title || '', body: '', error: String(e) });"
                "  }"
                "})()"
            )
            eval_resp = ws.rpc(
                req_id,
                "script.evaluate",
                {
                    "expression": fetch_expr,
                    "target": {"context": ctx_id},
                    "awaitPromise": True,
                    "resultOwnership": "none",
                },
                timeout=_rem(25.0),
            )
            req_id += 1
            raw_val = (((eval_resp.get("result") or {}).get("result") or {}).get("value"))
            info = json.loads(raw_val) if isinstance(raw_val, str) and raw_val.strip().startswith("{") else {}
            http_status = info.get("status")
            title = str(info.get("title") or "")
            body = str(info.get("body") or "")

            if _detect_cloudflare_challenge(title, body, status=http_status if isinstance(http_status, int) else None):
                return {
                    "ok": False,
                    "error_code": "CLOUDFLARE_CHALLENGE",
                    "error": "触发 Cloudflare 安全验证，请以登录模式打开该账号窗口完成验证后重试。",
                }

            if http_status == 200 and body:
                parsed = _parse_strict_session_json(body)
                if parsed.get("access_token"):
                    bidi_cookies, req_id = _extract_bidi_chatgpt_cookies(ws, req_id, timeout=_rem(8.0))
                    if bidi_cookies:
                        parsed["cookies"] = bidi_cookies
                    return {"ok": True, "parsed": parsed}

        # Strategy 2: direct navigation to /api/auth/session fallback
        if allow_direct_navigate:
            nav_session_url = (
                "https://chatgpt.com/api/auth/session?refresh=true&reason=token_expired"
                if force_refresh
                else "https://chatgpt.com/api/auth/session"
            )
            ws.rpc(
                req_id,
                "browsingContext.navigate",
                {"context": ctx_id, "url": nav_session_url, "wait": "complete"},
                timeout=_rem(25.0),
            )
            req_id += 1
            read_expr = (
                "(() => JSON.stringify({"
                "  title: document.title || '',"
                "  url: location.href || '',"
                "  body: (document.body && document.body.innerText) ? document.body.innerText : ''"
                "}))()"
            )
            nav_eval = ws.rpc(
                req_id,
                "script.evaluate",
                {
                    "expression": read_expr,
                    "target": {"context": ctx_id},
                    "awaitPromise": False,
                    "resultOwnership": "none",
                },
                timeout=_rem(15.0),
            )
            req_id += 1
            nav_val = (((nav_eval.get("result") or {}).get("result") or {}).get("value"))
            nav_info = json.loads(nav_val) if isinstance(nav_val, str) and nav_val.strip().startswith("{") else {}
            nav_title = str(nav_info.get("title") or "")
            nav_body = str(nav_info.get("body") or "")
            if _detect_cloudflare_challenge(nav_title, nav_body):
                return {
                    "ok": False,
                    "error_code": "CLOUDFLARE_CHALLENGE",
                    "error": "触发 Cloudflare 安全验证，请以登录模式打开该账号窗口完成验证后重试。",
                }
            parsed = _parse_strict_session_json(nav_body) if nav_body else {}
            if parsed.get("access_token"):
                bidi_cookies, req_id = _extract_bidi_chatgpt_cookies(ws, req_id, timeout=_rem(8.0))
                if bidi_cookies:
                    parsed["cookies"] = bidi_cookies
                return {"ok": True, "parsed": parsed}

        return {
            "ok": False,
            "error_code": "SESSION_LOGGED_OUT",
            "error": "浏览器会话未登录或已失效，未获取到有效 accessToken，请重新登录该账号。",
        }
    except TimeoutError:
        return {
            "ok": False,
            "error_code": "BROWSER_TIMEOUT",
            "error": "隐藏浏览器提取 Access Token 超时。",
        }
    except Exception as exc:
        return {
            "ok": False,
            "error_code": "EXTRACTION_FAILED",
            "error": redact_sensitive(str(exc) or "隐藏浏览器提取 Access Token 失败。"),
        }
    finally:
        if ws is not None:
            if session_opened:
                if close_browser:
                    with contextlib.suppress(Exception):
                        ws.rpc(998, "browser.close", {}, timeout=3.0)
                with contextlib.suppress(Exception):
                    ws.rpc(999, "session.end", {}, timeout=1.5)
            ws.close()


def _record_token_refresh_failure(
    state_dir: str | Path | None,
    account_id: str,
    *,
    error_message: str,
    set_backoff: bool = True,
    expected_slot_uid: str | None = None,
    expected_cred_version: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    path = _pool_path(state_dir)
    now = _utc_now()
    now_iso = _iso_utc(now)
    safe_err = redact_sensitive(str(error_message or "").strip())[:256]
    backoff_iso = (
        _iso_utc(now + timedelta(minutes=_TOKEN_REFRESH_BACKOFF_MINUTES))
        if set_backoff
        else None
    )
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        target = _find_account(state, account_id)
        if target is not None and _matches_slot_generation(
            target, expected_slot_uid, expected_cred_version
        ):
            target["last_token_refresh_error"] = safe_err
            if set_backoff:
                target["token_refresh_backoff_until"] = backoff_iso
            target["updated_at"] = now_iso
            _save_state_unlocked(path, state)
        snapshot = copy.deepcopy(state)
    pool = _build_status_response(snapshot, state_dir=state_dir)
    account_view = next((acc for acc in pool["accounts"] if acc["id"] == account_id), None)
    return dict(account_view or {}), pool


def extract_account_api_token_via_browser(
    state_dir: str | Path | None,
    account_id: str,
    *,
    hidden: bool = True,
    switch_to_api: bool = False,
    timeout_sec: float = 60.0,
    expected_slot_uid: str | None = None,
    expected_cred_version: int | None = None,
) -> dict[str, Any]:
    """Extract ChatGPT access_token via a hidden (or existing automation) browser session."""
    target_id = str(account_id or "").strip()
    if not target_id:
        raise ValueError("缺少账号 ID。")
    eff_timeout = max(5.0, float(timeout_sec or 60.0))
    norm_exp_uid, norm_exp_ver = _parse_expected_generation(expected_slot_uid, expected_cred_version)

    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        existing = _find_account(state, target_id)
        if existing is None:
            raise ValueError("未找到指定账号槽位。")
        if not _matches_slot_generation(existing, norm_exp_uid, norm_exp_ver):
            snapshot = copy.deepcopy(state)
            pool_stale = _build_status_response(snapshot, state_dir=state_dir)
            acc_stale = next((acc for acc in pool_stale["accounts"] if acc["id"] == target_id), {})
            return {
                "ok": False,
                "account_id": target_id,
                "switched_to_api": False,
                "room_id": str(acc_stale.get("room_id") or "").strip(),
                "dot_id": str(acc_stale.get("dot_id") or "").strip(),
                "token_expires_at": acc_stale.get("token_expires_at"),
                "account": dict(acc_stale),
                "pool": pool_stale,
                "error_code": "ACCOUNT_STALE",
                "error": "账号槽位已发生并发变更或重建，已放弃写入过时凭据。",
            }
        acc_snapshot = copy.deepcopy(existing)
        snap_slot_uid = str(existing.get("slot_uid") or "").strip()
        snap_cred_version = int(existing.get("cred_version") or 0)
        solver_url = str(state["settings"].get("flaresolverr_url") or "")
        _checked_vault_key(state_dir, state, existing)

    def _fail(
        error_code: str,
        error_msg: str,
        *,
        set_backoff: bool = True,
    ) -> dict[str, Any]:
        safe_msg = redact_sensitive(error_msg)
        acc_view, pool_view = _record_token_refresh_failure(
            state_dir,
            target_id,
            error_message=safe_msg,
            set_backoff=set_backoff,
            expected_slot_uid=snap_slot_uid,
            expected_cred_version=snap_cred_version,
        )
        return {
            "ok": False,
            "account_id": target_id,
            "switched_to_api": False,
            "room_id": str(acc_view.get("room_id") or acc_snapshot.get("room_id") or "").strip(),
            "dot_id": str(acc_view.get("dot_id") or acc_snapshot.get("dot_id") or "").strip(),
            "token_expires_at": acc_view.get("token_expires_at"),
            "account": acc_view,
            "pool": pool_view,
            "error_code": error_code,
            "error": safe_msg,
        }

    extract_browser = _resolve_extract_browser(acc_snapshot)
    profile_dir = str(acc_snapshot.get("profile_dir") or "").strip()
    if not extract_browser or not profile_dir:
        return _fail(
            "PROFILE_NOT_LOGGED_IN",
            "该槽位未绑定可用的浏览器 Profile，无法自动提取 Access Token。",
            set_backoff=True,
        )
    persisted, _ = _detect_session_persistence({"browser": extract_browser, "profile_dir": profile_dir})
    if not persisted:
        return _fail(
            "PROFILE_NOT_LOGGED_IN",
            "该槽位的浏览器 Profile 尚未登录（缺少已保存会话），请先在登录窗口完成登录。",
            set_backoff=True,
        )

    deadline = time.monotonic() + eff_timeout
    with _browser_token_extract_lock(state_dir):
        profile_busy = _profile_in_use(profile_dir, browser=extract_browser)
        slot_port: int | None = None
        raw_port = acc_snapshot.get("debug_port")
        if raw_port is not None and not isinstance(raw_port, bool):
            with contextlib.suppress(TypeError, ValueError):
                slot_port = int(raw_port)
        port_busy = bool(slot_port is not None and _debug_port_in_use(slot_port))

        if profile_busy and not port_busy:
            return _fail(
                "LOGIN_WINDOW_ACTIVE",
                "该账号的登录窗口正在运行，已跳过自动提取以避免中断登录。",
                set_backoff=False,
            )

        reuse_existing = bool(port_busy and (profile_busy or acc_snapshot.get("browser") == extract_browser))
        if not reuse_existing:
            uncertain_rem = _browser_cleanup_uncertain_remaining(state_dir, profile_dir)
            if uncertain_rem > 0:
                return _fail(
                    "BROWSER_CLEANUP_PENDING",
                    f"上一次隐藏浏览器进程树清理未能确认结束，请约 {int(math.ceil(uncertain_rem))} 秒后重试。",
                    set_backoff=False,
                )
        proc: Any = None
        proc_pgid: int | None = None
        cleanup_uncertain = False
        target_port: int
        try:
            if reuse_existing:
                assert slot_port is not None
                target_port = slot_port
            else:
                target_port = _pick_free_loopback_port()
                temp_account = {
                    "browser": extract_browser,
                    "profile_dir": profile_dir,
                    "debug_port": target_port,
                }
                launch_url = str(acc_snapshot.get("dot_url") or "").strip() or "https://chatgpt.com/"
                spec = build_launch_spec(
                    temp_account,
                    url=launch_url,
                    state_dir=state_dir,
                    mode="automation",
                )
                executable = _resolve_browser_executable(spec["executable_candidates"], extract_browser)
                if not executable:
                    return _fail(
                        "BROWSER_NOT_FOUND",
                        f"本机未找到 {extract_browser} 可执行文件，无法自动提取 Access Token。",
                        set_backoff=True,
                    )
                profile_path = Path(profile_dir).expanduser()
                if extract_browser in ("firefox", "builtin") and profile_path.is_dir():
                    with contextlib.suppress(OSError):
                        _seed_firefox_profile(profile_path)

                argv = [executable, *spec["args"]]
                _ensure_linux_gui_env()
                env = os.environ.copy()
                env.update(spec["env_overrides"])
                popen_kwargs: dict[str, Any] = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                    "env": env,
                }
                if os.name == "nt":
                    popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                else:
                    popen_kwargs["start_new_session"] = True

                proc = subprocess.Popen(argv, **popen_kwargs)
                if os.name != "nt":
                    raw_pid = getattr(proc, "pid", None)
                    if isinstance(raw_pid, int) and raw_pid > 0:
                        proc_pgid = raw_pid
                        if hasattr(os, "getpgid"):
                            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                                resolved_pgid = os.getpgid(raw_pid)
                                if isinstance(resolved_pgid, int) and resolved_pgid > 0:
                                    proc_pgid = resolved_pgid
                wait_budget = max(1.0, min(20.0, deadline - time.monotonic()))
                if not _wait_for_debug_port(target_port, wait_budget, proc=proc):
                    exited_code = _early_exit_code(proc, 0.0)
                    if exited_code is not None:
                        return _fail(
                            "BROWSER_EXITED",
                            f"隐藏浏览器启动后立刻退出（退出码 {exited_code}）。" + _browser_exit_hint(),
                            set_backoff=True,
                        )
                    return _fail(
                        "BROWSER_TIMEOUT",
                        "隐藏浏览器启动超时，未能建立调试连接。",
                        set_backoff=True,
                    )
                if hidden:
                    with contextlib.suppress(Exception):
                        _apply_window_state(
                            temp_account,
                            "minimized",
                            pid=getattr(proc, "pid", None),
                            wait_ready=0.0,
                            proc=proc,
                        )

            rem = max(5.0, deadline - time.monotonic())
            prev_iat = None
            with contextlib.suppress(Exception):
                prev_cred = _unseal_account_credentials(state_dir, target_id)
                prev_tok = str(prev_cred.get("access_token") or "").strip()
                if prev_tok:
                    prev_jwt = decode_jwt_payload(prev_tok) or {}
                    if isinstance(prev_jwt.get("iat"), (int, float)) and not isinstance(prev_jwt.get("iat"), bool):
                        prev_iat = prev_jwt.get("iat")
            extract_res = _bidi_extract_chatgpt_session(
                target_port,
                timeout_sec=rem,
                dot_url=str(acc_snapshot.get("dot_url") or "").strip(),
                allow_direct_navigate=not reuse_existing,
                force_refresh=True,
                failed_token_iat=prev_iat,
                close_browser=not reuse_existing,
            )
        finally:
            if proc is not None:
                cleaned = _terminate_temp_browser_proc(proc, pgid=proc_pgid, profile_dir=profile_dir)
                if not cleaned:
                    cleanup_uncertain = True
                    _mark_browser_cleanup_uncertain(state_dir, profile_dir)

    if extract_res.get("error_code") == "CLOUDFLARE_CHALLENGE" and solver_url:
        # Retry with the profile's current cookies through FlareSolverr instead of a visible challenge.
        vault_cookies = ""
        with contextlib.suppress(Exception):
            vault_cookies = str(_unseal_account_credentials(state_dir, target_id).get("cookies") or "")
        profile_cookies = (
            _read_chatgpt_cookies_from_firefox_profile(profile_dir)
            if extract_browser in ("firefox", "builtin")
            else ""
        )
        try:
            extract_res = {
                "ok": True,
                "parsed": refresh_session_token(
                    merge_cookie_headers(vault_cookies, profile_cookies, replace_session_family=True),
                    force_refresh=True,
                    failed_token_iat=prev_iat,
                    solver_url=solver_url,
                ),
            }
        except DotApiError as exc:
            extract_res = {
                "ok": False,
                "error_code": "CLOUDFLARE_CHALLENGE",
                "error": f"浏览器遇到 Cloudflare 验证，改用 FlareSolverr 也未成功：{exc}",
            }

    if not extract_res.get("ok"):
        return _fail(
            str(extract_res.get("error_code") or "EXTRACTION_FAILED"),
            str(extract_res.get("error") or "浏览器提取 Access Token 失败。"),
            set_backoff=True,
        )

    parsed = extract_res.get("parsed") or {}
    access_token = str(parsed.get("access_token") or "").strip()
    if not access_token:
        return _fail(
            "SESSION_LOGGED_OUT",
            "未能从浏览器会话获取有效 accessToken。",
            set_backoff=True,
        )

    raw_expires = parsed.get("expires_at")
    exp_dt = _parse_iso_utc(raw_expires)
    now_utc = _utc_now()
    if exp_dt is not None and exp_dt <= now_utc:
        return _fail(
            "TOKEN_EXPIRED",
            "浏览器返回的 Access Token 已过期，请重新登录该账号。",
            set_backoff=True,
        )
    norm_expires = _iso_utc(exp_dt) if exp_dt is not None else None
    parsed_acct_id = str(parsed.get("chatgpt_account_id") or "").strip()
    parsed_email = str(parsed.get("email") or "").strip()
    extracted_cookies = str(parsed.get("cookies") or "").strip()
    if not extracted_cookies and extract_browser in ("firefox", "builtin") and profile_dir:
        extracted_cookies = _read_chatgpt_cookies_from_firefox_profile(profile_dir)

    discovered_room_id = ""
    discovered_dot_id = ""
    probe_acct_id = parsed_acct_id or str(acc_snapshot.get("chatgpt_account_id") or "").strip()
    try:
        dots = list_dots(access_token, probe_acct_id or None)
        if not str(acc_snapshot.get("room_id") or "").strip():
            picked = pick_default_dot(dots if isinstance(dots, list) else [])
            if picked and picked.get("room_id"):
                discovered_room_id = _validate_room_id(picked["room_id"])
                discovered_dot_id = _validate_meta_str(
                    picked.get("dot_id") or "", field_label="dot_id", max_len=128
                )
    except DotApiError as exc:
        # Only a 401 proves the fresh token bad; a Cloudflare block on this probe only skips room discovery.
        if exc.code == "AUTH_EXPIRED" or exc.status == 401:
            return _fail(
                "SESSION_LOGGED_OUT",
                "提取的 Access Token 校验未通过（401），登录态可能已失效，请重新登录该账号。",
                set_backoff=True,
            )
    except Exception:
        pass

    now_iso = _iso_utc(_utc_now())
    switched_to_api = False
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        target = _find_account(state, target_id)
        if target is None:
            snapshot = copy.deepcopy(state)
            return {
                "ok": False,
                "account_id": target_id,
                "switched_to_api": False,
                "room_id": "",
                "dot_id": "",
                "token_expires_at": None,
                "account": {},
                "pool": _build_status_response(snapshot, state_dir=state_dir),
                "error_code": "ACCOUNT_DELETED",
                "error": "账号槽位已被删除，已放弃写入凭据。",
            }
        if not _matches_slot_generation(target, snap_slot_uid, snap_cred_version):
            snapshot = copy.deepcopy(state)
            pool_stale = _build_status_response(snapshot, state_dir=state_dir)
            acc_stale = next((acc for acc in pool_stale["accounts"] if acc["id"] == target_id), {})
            return {
                "ok": False,
                "account_id": target_id,
                "switched_to_api": False,
                "room_id": str(acc_stale.get("room_id") or "").strip(),
                "dot_id": str(acc_stale.get("dot_id") or "").strip(),
                "token_expires_at": acc_stale.get("token_expires_at"),
                "account": dict(acc_stale),
                "pool": pool_stale,
                "error_code": "ACCOUNT_STALE",
                "error": "账号槽位已发生并发变更或重建，已放弃写入过时凭据。",
            }

        existing_cred = _unseal_account_credentials(state_dir, target_id, state=state)
        existing_cookies = str(existing_cred.get("cookies") or "").strip()
        cookies = (
            merge_cookie_headers(existing_cookies, extracted_cookies, replace_session_family=True)
            if extracted_cookies
            else existing_cookies
        )
        chatgpt_account_id = (
            parsed_acct_id
            or str(existing_cred.get("chatgpt_account_id") or target.get("chatgpt_account_id") or "").strip()
        )
        email = (
            parsed_email
            or str(existing_cred.get("email") or target.get("account_email") or "").strip()
        )
        valid_chatgpt_account_id = (
            _validate_meta_str(chatgpt_account_id, field_label="chatgpt_account_id", max_len=128)
            if chatgpt_account_id
            else ""
        )
        valid_email = (
            _validate_meta_str(email, field_label="account_email", max_len=254)
            if email
            else ""
        )
        with _credential_change(
            state_dir,
            state,
            target,
            {
                "access_token": access_token,
                "cookies": cookies,
                "chatgpt_account_id": valid_chatgpt_account_id,
                "email": valid_email,
                "expires_at": norm_expires,
                "updated_at": now_iso,
            },
        ):
            if valid_chatgpt_account_id:
                target["chatgpt_account_id"] = valid_chatgpt_account_id
            if valid_email:
                target["account_email"] = valid_email
            target["token_expires_at"] = norm_expires
            target["cred_version"] = int(target.get("cred_version") or 0) + 1
            if discovered_room_id and not str(target.get("room_id") or "").strip():
                target["room_id"] = discovered_room_id
            if discovered_dot_id and not str(target.get("dot_id") or "").strip():
                target["dot_id"] = discovered_dot_id
            target["last_token_refresh_at"] = now_iso
            target["last_token_refresh_error"] = ""
            target["token_refresh_backoff_until"] = None
            if switch_to_api:
                orig_browser = str(target.get("browser") or "").strip().lower()
                if orig_browser != "api":
                    if orig_browser in _VALID_AUTH_BROWSERS:
                        target["auth_browser"] = orig_browser
                    target["browser"] = "api"
                switched_to_api = True
            target["updated_at"] = now_iso
            _save_state_unlocked(path, state)
        snapshot = copy.deepcopy(state)

    pool = _build_status_response(snapshot, state_dir=state_dir)
    account_view = next((acc for acc in pool["accounts"] if acc["id"] == target_id), None)
    if account_view is None:
        account_view = _attach_launch_fields(acc_snapshot, state_dir=state_dir)
    res: dict[str, Any] = {
        "ok": True,
        "account_id": target_id,
        "switched_to_api": switched_to_api,
        "room_id": str(account_view.get("room_id") or discovered_room_id).strip(),
        "dot_id": str(account_view.get("dot_id") or discovered_dot_id).strip(),
        "token_expires_at": norm_expires,
        "account": dict(account_view),
        "pool": pool,
        "error_code": "",
        "error": "",
    }
    if cleanup_uncertain:
        res["cleanup_uncertain"] = True
    return res


def auto_refresh_expiring_tokens(
    state_dir: str | Path | None,
    *,
    lead_minutes: int | None = None,
    keepalive_hours: float | None = _DEFAULT_SESSION_KEEPALIVE_HOURS,
    timeout_sec: float = 60.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Serially scan eligible API slots and refresh expiring or stale-keepalive tokens.

    Scheme C hybrid strategy:
    - Triggers when missing token, JWT exp enters lead window, or session has been
      idle longer than keepalive_hours (default 36h) to catch sliding cookie rotation.
    - Prefers lightweight HTTP cookie refresh (with Set-Cookie rotation persistence)
      when cookies are present in vault, automatically falling back to hidden browser.
    """
    current = _utc_now(now)
    path = _pool_path(state_dir)
    with get_file_lock(path):
        state, _ = _load_state_unlocked(path)
        _recover_expired_cooldowns(state, current)
        settings = dict(state["settings"])
        accounts_snapshot = copy.deepcopy(state["accounts"])

    eff_lead = (
        _validate_token_refresh_lead_minutes(lead_minutes)
        if lead_minutes is not None
        else int(settings.get("token_refresh_lead_minutes", _DEFAULT_TOKEN_REFRESH_LEAD_MINUTES))
    )
    threshold_dt = current + timedelta(minutes=eff_lead)
    eff_keepalive_hours = (
        float(keepalive_hours)
        if isinstance(keepalive_hours, (int, float)) and not isinstance(keepalive_hours, bool) and keepalive_hours > 0
        else None
    )
    keepalive_cutoff = (
        current - timedelta(hours=eff_keepalive_hours)
        if eff_keepalive_hours is not None
        else None
    )

    checked = 0
    refreshed: list[str] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for acc in accounts_snapshot:
        acc_id = str(acc.get("id") or "").strip()
        if not acc_id:
            continue
        if str(acc.get("browser") or "").strip().lower() != "api":
            continue
        if str(acc.get("status") or "").strip().lower() == "disabled":
            skipped.append({"account_id": acc_id, "reason": "disabled"})
            continue

        meta = _inspect_api_cred_meta(state_dir, acc)
        has_cookies = bool(meta.get("has_cookies"))
        can_browser = _slot_can_auto_extract_token(acc)
        if not can_browser and not has_cookies:
            skipped.append({"account_id": acc_id, "reason": "cannot_auto_extract"})
            continue

        checked += 1
        backoff_until = _parse_iso_utc(acc.get("token_refresh_backoff_until"))
        if backoff_until is not None and backoff_until > current:
            skipped.append({"account_id": acc_id, "reason": "backoff"})
            continue

        has_token = bool(meta.get("has_access_token"))
        exp_dt = _parse_iso_utc(meta.get("token_expires_at"))
        last_activity_dt = (
            _parse_iso_utc(acc.get("last_token_refresh_at"))
            or _parse_iso_utc(meta.get("updated_at"))
            or _parse_iso_utc(acc.get("updated_at"))
        )
        needs_keepalive = bool(
            keepalive_cutoff is not None
            and last_activity_dt is not None
            and last_activity_dt <= keepalive_cutoff
        )

        if has_token and exp_dt is None and not needs_keepalive:
            skipped.append({"account_id": acc_id, "reason": "expiry_unknown"})
            continue
        if has_token and exp_dt is not None and exp_dt > threshold_dt and not needs_keepalive:
            skipped.append({"account_id": acc_id, "reason": "not_expiring"})
            continue

        try:
            if has_cookies:
                res = refresh_account_api_token(
                    state_dir,
                    acc_id,
                    allow_browser_fallback=can_browser,
                    timeout_sec=timeout_sec,
                )
            else:
                res = extract_account_api_token_via_browser(
                    state_dir,
                    acc_id,
                    hidden=True,
                    switch_to_api=False,
                    timeout_sec=timeout_sec,
                )
        except DotApiError as exc:
            _record_token_refresh_failure(
                state_dir,
                acc_id,
                error_message=redact_sensitive(str(exc)),
                set_backoff=True,
            )
            failed.append(
                {
                    "account_id": acc_id,
                    "error_code": str(exc.code or "EXTRACTION_FAILED"),
                    "error": redact_sensitive(str(exc)),
                }
            )
            continue
        except Exception as exc:
            failed.append(
                {
                    "account_id": acc_id,
                    "error_code": "EXTRACTION_FAILED",
                    "error": redact_sensitive(str(exc)),
                }
            )
            continue

        if res.get("ok"):
            refreshed.append(acc_id)
        else:
            failed.append(
                {
                    "account_id": acc_id,
                    "error_code": str(res.get("error_code") or "EXTRACTION_FAILED"),
                    "error": redact_sensitive(str(res.get("error") or "")),
                }
            )

    return {
        "ok": True,
        "checked": checked,
        "refreshed": refreshed,
        "skipped": skipped,
        "failed": failed,
    }
