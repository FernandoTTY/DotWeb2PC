"""Pure-stdlib Task & MCP Token Usage Tracker with CPA-style analytics and CC Switch SQLite sync.

Tracks:
1. Local MCP tool call payloads (`mcp_tool_calls`) inside `<state_root>/usage_tracker.sqlite3`.
2. Per-turn Task/Chat telemetry (`task_turns`) merged with local MCP calls by time window & session,
   including ChatGPT Dot account label (from Ferdium/Chrome), model, TTFT, elapsed latency, TPS,
   success/failed status, reasoning estimate, and implicit prefix cache hit rate.
3. Session aggregates (`task_sessions`) and optional WAL-safe sync into CC Switch
   (`%USERPROFILE%\\.cc-switch\\cc-switch.db`) `proxy_request_logs`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

USAGE_DB_FILENAME = "usage_tracker.sqlite3"
USAGE_SETTINGS_FILENAME = "usage_settings.json"
MILLION = Decimal("1000000")

DEFAULT_CHATGPT_DOT_MODEL = "gpt-6.3-astra"
DEFAULT_MODEL = DEFAULT_CHATGPT_DOT_MODEL
DEFAULT_PRICING_MAP: Dict[str, str] = {
    DEFAULT_CHATGPT_DOT_MODEL: DEFAULT_CHATGPT_DOT_MODEL,
    "chatgpt-dot": DEFAULT_CHATGPT_DOT_MODEL,
    "chatgpt dot": DEFAULT_CHATGPT_DOT_MODEL,
    "gpt-dot": DEFAULT_CHATGPT_DOT_MODEL,
    "dot": DEFAULT_CHATGPT_DOT_MODEL,
}
# Official Dec 2026 API standard pricing per 1M tokens (USD):
# (input, output, cache_read, cache_creation)
BUILTIN_OFFICIAL_PRICING: Dict[str, Tuple[Decimal, Decimal, Decimal, Decimal]] = {
    "gpt-6.3-astra": (Decimal("8.00"), Decimal("40.00"), Decimal("0.40"), Decimal("10.00")),
    "gpt-6.2-astra": (Decimal("8.00"), Decimal("40.00"), Decimal("0.40"), Decimal("10.00")),
    "gpt-6.2-sol": (Decimal("2.00"), Decimal("10.00"), Decimal("0.10"), Decimal("2.50")),
    "gpt-6-astra": (Decimal("10.00"), Decimal("50.00"), Decimal("1.00"), Decimal("12.50")),
    "gpt-6.1-terra": (Decimal("1.00"), Decimal("5.00"), Decimal("0.05"), Decimal("1.25")),
    "gpt-6.1-sol": (Decimal("2.00"), Decimal("10.00"), Decimal("0.10"), Decimal("2.50")),
    "gpt-6-sol": (Decimal("2.00"), Decimal("10.00"), Decimal("0.20"), Decimal("2.50")),
    "gpt-6-luna": (Decimal("0.10"), Decimal("0.50"), Decimal("0.01"), Decimal("0.125")),
}
DEFAULT_SYSTEM_OVERHEAD_TOKENS = 10000
DEFAULT_MCP_SCHEMA_TOKENS = 4200
CACHE_MIN_TOKENS = 1024
CACHE_TTL_SEC = 300
MAX_CONTEXT_TOKENS = 1000000
ANONYMOUS_MAX_CONTEXT_TOKENS = 500000
DEFAULT_SESSION_IDLE_RESET_SEC = 1800
ANONYMOUS_SESSION_KEYS = frozenset({"mcp:default", "chatgpt-dot"})
PARALLEL_BURST_WINDOW_SEC = 1.5

_DB_LOCK = threading.RLock()
_CC_SYNC_LOCK = threading.Lock()
_INITIALIZED_DBS: set = set()
_DATA_URI_B64_RE = re.compile(r"data:(?:image|audio|video|application/pdf)[^;\"'\s]*;base64,[A-Za-z0-9+/=]{128,}")
_IMAGE_B64_RE = re.compile(r"[A-Za-z0-9+/]{128,}={0,2}")
_MEDIA_B64_KEYS = frozenset({
    "image_base64",
    "base64_png",
    "png_base64",
    "b64_data",
    "screenshot_base64",
    "audio_base64",
    "pdf_base64",
})

_TOKEN_SEGMENT_RE = re.compile(
    r"(https?://[^\s<>\"{}|\\^`\[\]]+)"
    r"|([0-9a-fA-F]{16,})"
    r"|(\d+)"
    r"|([\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]+)"
    r"|([\u3040-\u30ff]+)"
    r"|([\uac00-\ud7af]+)"
    r"|([A-Za-z][A-Za-z0-9_']*)"
    r"|(\r?\n+)"
    r"|([ \t]{2,})"
    r"|([\u3000-\u303f\uff00-\uffef]+)"
    r"|(===|!==|==|!=|<=|>=|=>|->|::|\|\||&&|\*\*|//|/\*|\*/|```|\": \"|\", \"|\(\)|\{\}|\[\])"
    r"|([^\s])"
)
_SUBWORD_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|$)|\d+")


def _estimate_ascii_word(word: str) -> float:
    parts = [p for p in word.split("_") if p]
    tokens = word.count("_") * 0.55
    for part in parts:
        subwords = _SUBWORD_RE.findall(part) or [part]
        for sw in subwords:
            if sw.isdigit():
                tokens += len(sw)
            else:
                ln = len(sw)
                if ln <= 5:
                    tokens += 1.0
                elif ln <= 9:
                    tokens += 1.25
                elif ln <= 14:
                    tokens += ln / 4.3
                else:
                    tokens += ln / 3.9
    return tokens


def estimate_tokens(text: Any) -> int:
    """SentencePiece-calibrated token estimator (pure stdlib, fast on large payloads)."""
    if not text:
        return 0
    s = str(text)
    if not s.strip():
        return 0
    if len(s) > 80000:
        # Sample across the whole payload; logs often change format in the middle.
        width, windows = 5000, 12
        starts = ((2 * i + 1) * len(s) // (2 * windows) - width // 2 for i in range(windows))
        sampled = sum(estimate_tokens(s[i:i + width]) for i in starts)
        return max(1, round(sampled * len(s) / (width * windows)))

    tokens = 0.0
    for m in _TOKEN_SEGMENT_RE.finditer(s):
        if m.group(1):
            tokens += max(3.0, len(m.group(1)) * 0.42)
        elif m.group(2):
            word = m.group(2)
            tokens += len(word) if word.isdigit() else len(word) * 0.45
        elif m.group(3):
            tokens += len(m.group(3))
        elif m.group(4):
            ln = len(m.group(4))
            tokens += ln * (0.85 if ln <= 2 else 0.68)
        elif m.group(5):
            tokens += len(m.group(5)) * 0.60
        elif m.group(6):
            tokens += len(m.group(6)) * 0.85
        elif m.group(7):
            tokens += _estimate_ascii_word(m.group(7))
        elif m.group(8):
            nl = m.group(8).count("\n")
            tokens += 1.0 if nl <= 2 else math.ceil(nl / 2.0)
        elif m.group(9):
            tokens += max(1.0, math.ceil(len(m.group(9)) / 4.0))
        elif m.group(10):
            tokens += len(m.group(10)) * 0.85
        elif m.group(11):
            tokens += 1.0
        elif m.group(12):
            ch = m.group(12)
            tokens += 1.8 if ord(ch) > 0xFFFF else 0.85
    return max(1, int(round(tokens)))


def _strip_media_blobs(obj: Any, *, images: bool = False) -> Tuple[Any, int]:
    """Recursively replace MCP ImageContent/Audio/Resource & base64 blobs with placeholders.

    Returns `(sanitized_obj, media_block_count)` so binary/base64 payloads are billed at
    fixed multimodal token cost (~258 tokens/image) instead of being tokenized as raw text.
    """
    if isinstance(obj, list):
        out_list = []
        media_cnt = 0
        for item in obj:
            san, cnt = _strip_media_blobs(item, images=images)
            out_list.append(san)
            media_cnt += cnt
        return out_list, media_cnt
    if isinstance(obj, dict):
        btype = str(obj.get("type") or "").strip().lower()
        if btype in ("image", "audio") and isinstance(obj.get("data"), str) and len(obj["data"]) > 128:
            san = dict(obj)
            san["data"] = "<media>"
            return san, 1
        if btype == "resource" and isinstance(obj.get("resource"), dict):
            res = obj["resource"]
            if isinstance(res.get("blob"), str) and len(res["blob"]) > 128:
                san = dict(obj)
                san_res = dict(res)
                san_res["blob"] = "<media>"
                san["resource"] = san_res
                return san, 1
        out_dict = {}
        media_cnt = 0
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _MEDIA_B64_KEYS and isinstance(v, str) and len(v) > 128:
                out_dict[k] = "<media>"
                media_cnt += 1
            else:
                san_v, cnt = _strip_media_blobs(v, images=kl == "images")
                out_dict[k] = san_v
                media_cnt += cnt
        return out_dict, media_cnt
    if isinstance(obj, str):
        if images and _IMAGE_B64_RE.fullmatch(obj):
            return "<media>", 1
        if "base64," in obj:
            return _DATA_URI_B64_RE.subn("<media>", obj)
        return obj, 0
    return obj, 0


def estimate_payload_size_and_tokens(payload: Any, *, strip_media: bool = True) -> Tuple[int, int]:
    """Estimate UTF-8 byte length and token count for an MCP argument/result object."""
    if payload is None:
        return 0, 0
    if isinstance(payload, str):
        raw_bytes = len(payload.encode("utf-8", errors="ignore"))
        if not strip_media:
            return raw_bytes, estimate_tokens(payload)
        cleaned, media_cnt = _strip_media_blobs(payload)
        return raw_bytes, estimate_tokens(cleaned) + media_cnt * 258
    try:
        serialized_raw = json.dumps(payload, ensure_ascii=False, default=str)
        raw_bytes = len(serialized_raw.encode("utf-8", errors="ignore"))
        if not strip_media:
            return raw_bytes, estimate_tokens(serialized_raw)
        sanitized, media_cnt = _strip_media_blobs(payload)
        serialized = (
            json.dumps(sanitized, ensure_ascii=False, default=str)
            if media_cnt > 0
            else serialized_raw
        )
        return raw_bytes, estimate_tokens(serialized) + media_cnt * 258
    except Exception:
        s = str(payload)
        return len(s.encode("utf-8", errors="ignore")), estimate_tokens(s)


def _format_decimal(value: Decimal) -> str:
    normalized = value.quantize(Decimal("0.00000001")).normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _parse_decimal(raw: Any, default: Decimal = Decimal("0")) -> Decimal:
    try:
        return Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return default


def _default_cc_switch_db_path() -> Path:
    return Path.home() / ".cc-switch" / "cc-switch.db"


def _dot_usage_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Ignore obsolete host defaults in migrated preferences, without rewriting usage history."""
    def obsolete(key: Any) -> bool:
        return bool(re.fullmatch(r"(?i)(?:gemini-4-|4 )(?:neon|hydrogen|argon|carbon)", str(key).strip()))

    for key in ("default_model", "default_chatgpt_dot_model"):
        if obsolete(settings.get(key)):
            settings[key] = DEFAULT_CHATGPT_DOT_MODEL
    overrides = settings.get("model_pricing_map") or {}
    settings["model_pricing_map"] = {
        **DEFAULT_PRICING_MAP,
        **{k: v for k, v in overrides.items() if not obsolete(k)},
    }
    settings.pop("neon_pricing_target", None)
    return settings


def get_usage_settings(state_root: Path) -> Dict[str, Any]:
    """Load persisted usage tracker settings with sensible defaults."""
    default_cc = _default_cc_switch_db_path()
    defaults: Dict[str, Any] = {
        "cc_switch_sync_enabled": default_cc.exists(),
        "cc_switch_db_path": str(default_cc),
        "default_model": DEFAULT_MODEL,
        "default_chatgpt_dot_model": DEFAULT_CHATGPT_DOT_MODEL,
        "model_pricing_map": dict(DEFAULT_PRICING_MAP),
        "system_overhead_tokens": DEFAULT_SYSTEM_OVERHEAD_TOKENS,
        "mcp_schema_tokens": DEFAULT_MCP_SCHEMA_TOKENS,
    }
    cfg_path = Path(state_root) / USAGE_SETTINGS_FILENAME
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                defaults.update(loaded)
                if not isinstance(defaults.get("model_pricing_map"), dict):
                    defaults["model_pricing_map"] = dict(DEFAULT_PRICING_MAP)
        except Exception:
            pass
    return _dot_usage_settings(defaults)


def save_usage_settings(state_root: Path, patch: Dict[str, Any]) -> Dict[str, Any]:
    """Merge and atomically persist usage tracker settings."""
    cur = get_usage_settings(state_root)
    if "cc_switch_sync_enabled" in patch:
        cur["cc_switch_sync_enabled"] = bool(patch["cc_switch_sync_enabled"])
    if "cc_switch_db_path" in patch and str(patch["cc_switch_db_path"] or "").strip():
        cur["cc_switch_db_path"] = str(patch["cc_switch_db_path"]).strip()
    if "default_model" in patch and str(patch["default_model"] or "").strip():
        cur["default_model"] = str(patch["default_model"]).strip()
    if "default_chatgpt_dot_model" in patch and str(patch["default_chatgpt_dot_model"] or "").strip():
        cur["default_chatgpt_dot_model"] = str(patch["default_chatgpt_dot_model"]).strip()
    if "system_overhead_tokens" in patch:
        try:
            cur["system_overhead_tokens"] = max(0, min(200000, int(patch["system_overhead_tokens"])))
        except (TypeError, ValueError):
            pass
    if "mcp_schema_tokens" in patch:
        try:
            cur["mcp_schema_tokens"] = max(0, min(100000, int(patch["mcp_schema_tokens"])))
        except (TypeError, ValueError):
            pass
    if isinstance(patch.get("model_pricing_map"), dict):
        cleaned_map: Dict[str, str] = {}
        for k, v in patch["model_pricing_map"].items():
            ks = str(k or "").strip()
            vs = str(v or "").strip()
            if ks and vs:
                cleaned_map[ks] = vs
        if cleaned_map:
            cur["model_pricing_map"] = cleaned_map
    if "dot_pricing_target" in patch and str(patch["dot_pricing_target"] or "").strip():
        cur["model_pricing_map"][DEFAULT_CHATGPT_DOT_MODEL] = str(patch["dot_pricing_target"]).strip()
    _dot_usage_settings(cur)

    cfg_path = Path(state_root) / USAGE_SETTINGS_FILENAME
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, cfg_path)
    return cur


def _open_usage_db(state_root: Path) -> sqlite3.Connection:
    db_path = Path(state_root) / USAGE_DB_FILENAME
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    # SQLite's WAL-mode negotiation may return BUSY immediately on simultaneous first opens.
    deadline = time.monotonic() + 10.0
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            break
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                conn.close()
                raise
            time.sleep(0.02)
    key = str(db_path.resolve())
    if key not in _INITIALIZED_DBS:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS mcp_tool_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                session_key TEXT NOT NULL,
                caller TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL,
                base_name TEXT NOT NULL,
                arg_bytes INTEGER NOT NULL DEFAULT 0,
                arg_tokens INTEGER NOT NULL DEFAULT 0,
                result_bytes INTEGER NOT NULL DEFAULT 0,
                result_tokens INTEGER NOT NULL DEFAULT 0,
                is_error INTEGER NOT NULL DEFAULT 0,
                duration_ms REAL NOT NULL DEFAULT 0,
                ingested_turn_id TEXT NOT NULL DEFAULT '',
                step_input_tokens INTEGER NOT NULL DEFAULT 0,
                step_cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                step_output_tokens INTEGER NOT NULL DEFAULT 0,
                step_cost_usd TEXT NOT NULL DEFAULT '0',
                cc_request_id TEXT NOT NULL DEFAULT '',
                cc_switch_synced INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_mcp_tool_calls_ts ON mcp_tool_calls(ts DESC);
            CREATE INDEX IF NOT EXISTS idx_mcp_tool_calls_session ON mcp_tool_calls(session_key, ts DESC);

            CREATE TABLE IF NOT EXISTS task_sessions (
                session_key TEXT PRIMARY KEY,
                account_label TEXT NOT NULL DEFAULT 'MCP Local',
                source TEXT NOT NULL DEFAULT 'mcp_only',
                model TEXT NOT NULL DEFAULT 'gpt-6.3-astra',
                pricing_model TEXT NOT NULL DEFAULT '',
                turn_count INTEGER NOT NULL DEFAULT 0,
                mcp_call_count INTEGER NOT NULL DEFAULT 0,
                error_count INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                mcp_arg_tokens INTEGER NOT NULL DEFAULT 0,
                mcp_result_tokens INTEGER NOT NULL DEFAULT 0,
                cumulative_context_tokens INTEGER NOT NULL DEFAULT 0,
                total_cost_usd TEXT NOT NULL DEFAULT '0',
                latency_ms INTEGER NOT NULL DEFAULT 0,
                first_token_ms INTEGER,
                cc_switch_synced INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_task_sessions_updated ON task_sessions(updated_at DESC);

            CREATE TABLE IF NOT EXISTS task_turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id TEXT UNIQUE NOT NULL,
                ts REAL NOT NULL,
                session_key TEXT NOT NULL,
                account_label TEXT NOT NULL DEFAULT 'MCP Local',
                source TEXT NOT NULL DEFAULT 'chatgpt_dot_web',
                model TEXT NOT NULL DEFAULT 'gpt-6.3-astra',
                pricing_model TEXT NOT NULL DEFAULT '',
                mcp_calls INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                total_cost_usd TEXT NOT NULL DEFAULT '0',
                latency_ms INTEGER NOT NULL DEFAULT 0,
                first_token_ms INTEGER,
                tps REAL NOT NULL DEFAULT 0,
                status_code INTEGER NOT NULL DEFAULT 200,
                is_error INTEGER NOT NULL DEFAULT 0,
                cc_switch_synced INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_task_turns_ts ON task_turns(ts DESC);
            CREATE INDEX IF NOT EXISTS idx_task_turns_session ON task_turns(session_key, ts DESC);
            CREATE INDEX IF NOT EXISTS idx_mcp_ingested_turn ON mcp_tool_calls(ingested_turn_id)
                WHERE ingested_turn_id != '';
            CREATE INDEX IF NOT EXISTS idx_task_turns_account ON task_turns(account_label, ts DESC);
            """
        )
        # Safe schema migration for pre-existing DBs
        for alter_sql in (
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_turn_inc INTEGER",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_context_delta INTEGER",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_model TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_platform TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_account_label TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_account_basis TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_account_key TEXT",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_pricing_model TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE task_turns ADD COLUMN pool_label TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE task_turns ADD COLUMN pool_basis TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE task_turns ADD COLUMN account_key TEXT",
            "ALTER TABLE task_turns ADD COLUMN ingest_signature TEXT",
            "ALTER TABLE task_turns ADD COLUMN cc_created_at INTEGER",
            "ALTER TABLE task_turns ADD COLUMN turn_context_delta INTEGER",
            "ALTER TABLE task_sessions ADD COLUMN account_label TEXT NOT NULL DEFAULT 'MCP Local'",
            "ALTER TABLE task_sessions ADD COLUMN error_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE task_sessions ADD COLUMN reasoning_tokens INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_input_tokens INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_cache_read_tokens INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_output_tokens INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE mcp_tool_calls ADD COLUMN step_cost_usd TEXT NOT NULL DEFAULT '0'",
            "ALTER TABLE mcp_tool_calls ADD COLUMN cc_request_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE mcp_tool_calls ADD COLUMN cc_switch_synced INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                conn.execute(alter_sql)
            except sqlite3.OperationalError:
                pass
        conn.commit()
        _INITIALIZED_DBS.add(key)
    return conn


def _is_chatgpt_dot_identifier(raw: Any) -> bool:
    s = str(raw or "").strip().lower()
    if not s:
        return False
    norm = re.sub(r"[\s_]+", "-", s)
    if norm in ("chatgpt-dot", "chatgpt", "gpt-dot", "dot", "openai-dot", "codex-dot"):
        return True
    return norm.startswith(("chatgpt-dot:", "chatgpt:", "gpt-dot:", "chatgpt-dot-"))


def _is_openai_transport_client(client_platform: Any = "", user_agent: Any = "", client_name: Any = "") -> bool:
    cp = str(client_platform or "").strip().lower()
    ua = str(user_agent or "").strip().lower()
    # ChatGPT Sites proxies authenticate with a dedicated `pat_` key, so the platform reads
    # "专用密钥 (Sites / CLI)". The proxy UA or registered name distinguishes it from plain CLI usage.
    cn = str(client_name or "").strip().lower()
    if "sites / cli" in cp and ("webai2pc-sites-proxy" in ua or cn.startswith("pat_") and not ua):
        return True
    for s in (cp, ua, cn):
        if "openai" in s or "chatgpt" in s or "dotweb2pc" in s:
            return True
    return False


def _normalize_session_key(raw: str) -> str:
    s = str(raw or "").strip()
    if not s or s.lower() in ("default", "anonymous", "unknown", "agent"):
        return "mcp:default"
    if _is_chatgpt_dot_identifier(s):
        # Normalize the client marker, never the opaque conversation ID:
        # /c/win_A and /c/win-a are different owners.
        marker, separator, conversation = s.partition(":")
        norm = re.sub(r"[\s_]+", "-", marker.lower()) + separator + conversation
        if norm in ("chatgpt-dot", "chatgpt", "gpt-dot", "dot", "openai-dot", "codex-dot"):
            return "chatgpt-dot"
        return norm[:96]
    return s[:96]


def _normalize_account_label(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return "ChatGPT Dot"
    return s[:120]


# This is display metadata only. Never call get_pool_status/resolve_active_account
# here: they can take locks, inspect browsers or credentials, and change the pool.
_POOL_LIMIT = 1024 * 1024
_DOT_GENERIC = frozenset({"chatgpt", "chatgpt dot", "chatgpt-dot", "dot", "openai", "ferdium chatgpt dot"})


class _UsagePool(NamedTuple):
    aliases: Dict[bytes, str]
    rooms: Dict[bytes, str]
    slot_keys: Dict[str, str]
    fallback: Tuple[str, str]
    recent: Tuple[str, float] = ("", 0.0)


_EMPTY_POOL = _UsagePool({}, {}, {}, ("", ""))


def _usage_hint_key(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8", "replace")).digest()


def _pool_signature(st: os.stat_result) -> tuple:
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size


def _read_pool_bytes(path: Path, signature: tuple) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or _pool_signature(st) != signature:
            raise ValueError("usage metadata changed while reading")
        data = stream.read(_POOL_LIMIT + 1)
        if len(data) != st.st_size or _pool_signature(os.fstat(stream.fileno())) != signature:
            raise ValueError("usage metadata changed while reading")
    return data


@lru_cache(maxsize=8)
def _cached_usage_pool(path: Path, signature: tuple, fingerprint: bytes = b"") -> _UsagePool:
    # Only retain the display labels and exact-match hashes, not the JSON document.
    data = _read_pool_bytes(path, signature)
    if fingerprint and hashlib.sha256(data).digest() != fingerprint:
        raise ValueError("usage metadata changed before caching")
    doc = json.loads(data.decode("utf-8-sig"))
    if not isinstance(doc, dict) or doc.get("enabled") is False:
        return _EMPTY_POOL
    settings, accounts = doc.get("settings"), doc.get("accounts")
    if not isinstance(accounts, list) or (isinstance(settings, dict) and settings.get("enabled") is False):
        return _EMPTY_POOL

    slots = {}
    counts: Dict[str, int] = {}
    for row in accounts:
        if not isinstance(row, dict) or row.get("enabled") is False:
            continue
        slot, label = row.get("id"), row.get("label") or row.get("name")
        if not isinstance(slot, str) or not isinstance(label, str):
            continue
        slot, label = slot.strip(), label.strip()
        if (not slot or not label or len(label) > 64 or not label.isprintable()
                or row.get("status", "ready") not in ("ready", "active", "cooldown")
                or re.search(r"(?i)(?:\b(?:cmcp_|sk-|bearer\s|pat_)|[\x00-\x1f/\\])", label)):
            continue
        if slot in slots:
            return _EMPTY_POOL
        slots[slot] = (row, label)
        counts[label] = counts.get(label, 0) + 1

    aliases: Dict[bytes, str] = {}
    rooms: Dict[bytes, str] = {}
    active, running = [], []
    recent: List[Tuple[float, str]] = []

    def bind(index: Dict[bytes, str], value: Any, display: str) -> None:
        if isinstance(value, str) and 0 < len(value.strip()) <= 128:
            key = _usage_hint_key(value.strip())
            # Never pick the first of two slots with the same alias or binding.
            index[key] = display if index.get(key, display) == display else ""

    slot_keys: Dict[str, str] = {}
    for slot, (row, label) in slots.items():
        display = label
        if counts[label] > 1 or label.casefold() in _DOT_GENERIC | {"mcp local", "unknown"}:
            short = slot if re.fullmatch(r"acc_[a-zA-Z0-9_-]{1,36}", slot) else _usage_hint_key(slot).hex()[:10]
            display = f"{label}（{short[:12]}）"
            if display in slot_keys or display in counts:
                display = f"{label}（{_usage_hint_key(slot).hex()[:16]}）"
        if display in slot_keys:
            return _EMPTY_POOL
        # A display name can change or be reused. Freeze an opaque slot identity
        # for local accounting only, never the raw identifier or an alias.
        slot_keys[display] = "slot:" + _usage_hint_key(slot).hex()
        for field in ("id", "label", "name", "client_id", "client_name", "dot_id", "chatgpt_account_id"):
            bind(aliases, row.get(field), display)
        bind(rooms, row.get("room_id"), display)
        if row.get("status") == "active":
            active.append(display)
        elif row.get("status", "ready") == "ready":
            if row.get("running") is True:
                running.append(display)
            if row.get("last_used_at"):
                try:
                    stamp = datetime.fromisoformat(str(row["last_used_at"]).replace("Z", "+00:00"))
                    if stamp.tzinfo is not None:
                        recent.append((stamp.timestamp(), display))
                except (ValueError, OSError, OverflowError):
                    pass

    fallback = ("", "")
    if len(active) == 1:
        fallback = (active[0], "active")
    elif not active and len(running) == 1:
        fallback = (running[0], "running")
    elif not active and not running and recent:
        latest = max(ts for ts, _ in recent)
        labels = [label for ts, label in recent if ts == latest]
        if len(labels) == 1:
            return _UsagePool(aliases, rooms, slot_keys, fallback, (labels[0], latest))
    return _UsagePool(aliases, rooms, slot_keys, fallback)


def read_usage_pool(state_root: Path) -> _UsagePool:
    """Small read-only snapshot, off the MCP event loop, never under the SQLite lock."""
    try:
        path = Path(state_root) / "dot_account_pool.json"
        st = path.lstat()
        if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= _POOL_LIMIT:
            signature = _pool_signature(st)
            # On shared filesystems with second-resolution timestamps a same-size
            # in-place slot switch can otherwise hit the previous account's cache.
            if st.st_mtime_ns % 1_000_000_000 == st.st_ctime_ns % 1_000_000_000 == 0:
                fingerprint = hashlib.sha256(_read_pool_bytes(path, signature)).digest()
                return _cached_usage_pool(path, signature, fingerprint)
            return _cached_usage_pool(path, signature)
    except (OSError, ValueError, RecursionError, OverflowError):
        pass
    return _EMPTY_POOL


def _pool_account(
    pool: _UsagePool, client_name: str, client_id: str = "", account_hint: str = "", session: str = "",
) -> Tuple[str, str]:
    """Match registered labels before advisory request hints, never by substring."""
    name = client_name.strip()
    names = [] if name.casefold() in _DOT_GENERIC else [name]
    tagged = re.fullmatch(r"(?i)(?:chatgpt(?:[ _-]dot)?|dotweb2pc|dot)\s*[:/|：]\s*(.+)", name)
    if tagged:
        names.append(tagged[1].strip())
    room = session.partition(":")[2] if session.startswith("chatgpt-dot:") else ""
    ambiguous = False
    for value, index, basis in (
        (client_id, pool.aliases, "match"),
        *((n, pool.aliases, "match") for n in names),
        (room, pool.rooms, "room"),
        (account_hint, pool.aliases, "hint"),
    ):
        if value:
            match = index.get(_usage_hint_key(value))
            if match:
                return match, basis
            ambiguous |= match == ""
    if ambiguous:
        return "", ""
    # Age must be checked even on cache hits. Do not infer usage indefinitely
    # from a stale last_used_at when the pool has no active slot.
    label, stamp = pool.recent
    if label and 0 <= time.time() - stamp <= 300:
        return label, "recent"
    return pool.fallback


def should_read_usage_pool(
    platform: str, user_agent: str, client_name: str, caller: str, session: str,
) -> bool:
    return (
        _is_chatgpt_dot_identifier(caller) or _is_chatgpt_dot_identifier(session)
        or _is_openai_transport_client(platform, user_agent, client_name)
        or bool(client_name and (not platform or "sites / cli" in platform.lower() or platform == "Custom MCP Client"))
    )


def _resolve_pricing_model_name(model: str, settings: Dict[str, Any]) -> str:
    raw = str(model or "").strip() or DEFAULT_MODEL
    pm = settings.get("model_pricing_map") or {}
    low = raw.lower()
    for k, v in pm.items():
        if str(k).strip().lower() == low:
            return str(v).strip()
    return raw


def _lookup_cc_switch_pricing(
    cc_db_path: Path, model: str, settings: Dict[str, Any]
) -> Tuple[str, Decimal, Decimal, Decimal, Decimal]:
    mapped = _resolve_pricing_model_name(model, settings)
    model_key = str(model or "").strip().lower()
    # The Dot pricing target is a fallback for missing official rows, not
    # a replacement for an exact CC Switch rate. Keep explicit custom aliases.
    if model_key in DEFAULT_PRICING_MAP:
        if mapped == DEFAULT_CHATGPT_DOT_MODEL:
            mapped = _resolve_pricing_model_name(DEFAULT_CHATGPT_DOT_MODEL, settings)
        candidates = list(dict.fromkeys((DEFAULT_CHATGPT_DOT_MODEL, mapped.lower(), model_key)))
    else:
        candidates = [mapped.lower(), model_key]
    if mapped.lower().startswith("models/"):
        candidates.append(mapped.lower().split("/", 1)[1])

    if cc_db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{cc_db_path}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            for cand in candidates:
                if not cand:
                    continue
                row = cur.execute(
                    """
                    SELECT model_id, input_cost_per_million, output_cost_per_million,
                           cache_read_cost_per_million, cache_creation_cost_per_million
                    FROM model_pricing
                    WHERE LOWER(model_id) = ?
                    LIMIT 1
                    """,
                    (cand,),
                ).fetchone()
                if row:
                    res = (
                        str(row["model_id"]),
                        _parse_decimal(row["input_cost_per_million"]),
                        _parse_decimal(row["output_cost_per_million"]),
                        _parse_decimal(row["cache_read_cost_per_million"]),
                        _parse_decimal(row["cache_creation_cost_per_million"]),
                    )
                    conn.close()
                    return res
            for cand in candidates:
                if not cand:
                    continue
                row = cur.execute(
                    """
                    SELECT model_id, input_cost_per_million, output_cost_per_million,
                           cache_read_cost_per_million, cache_creation_cost_per_million
                    FROM model_pricing
                    WHERE LOWER(model_id) LIKE ?
                    ORDER BY LENGTH(model_id) ASC
                    LIMIT 1
                    """,
                    (f"{cand}%",),
                ).fetchone()
                if row:
                    res = (
                        str(row["model_id"]),
                        _parse_decimal(row["input_cost_per_million"]),
                        _parse_decimal(row["output_cost_per_million"]),
                        _parse_decimal(row["cache_read_cost_per_million"]),
                        _parse_decimal(row["cache_creation_cost_per_million"]),
                    )
                    conn.close()
                    return res
            conn.close()
        except Exception:
            pass

    for cand in candidates:
        if cand in BUILTIN_OFFICIAL_PRICING:
            in_r, out_r, cr_r, cc_r = BUILTIN_OFFICIAL_PRICING[cand]
            return (cand, in_r, out_r, cr_r, cc_r)
    return ("", Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"))


def _compute_cost_usd(
    cc_db_path: Path,
    model: str,
    settings: Dict[str, Any],
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
) -> Tuple[str, Decimal, Decimal, Decimal, Decimal]:
    pricing_model, in_rate, out_rate, cr_rate, _cc_rate = _lookup_cc_switch_pricing(
        cc_db_path, model, settings
    )
    input_cost = (Decimal(max(0, input_tokens)) / MILLION) * in_rate
    output_cost = (Decimal(max(0, output_tokens)) / MILLION) * out_rate
    cache_read_cost = (Decimal(max(0, cache_read_tokens)) / MILLION) * cr_rate
    total_cost = input_cost + output_cost + cache_read_cost
    return pricing_model, input_cost, output_cost, cache_read_cost, total_cost


# Keep the old browser producer tags readable, but never turn an absent
# or unrecognized snapshot into a local charge.
_BROWSER_PLATFORMS = {
    "chatgpt_dot_web": "chatgpt_dot", "ferdium_chatgpt_dot": "chatgpt_dot", "chatgpt_dot": "chatgpt_dot",
    "ferdium_task": "mcp_local", "gemini_task": "mcp_local", "gemini_web": "mcp_local", "mcp_local": "mcp_local",
}


def _browser_platform(source: str) -> Optional[str]:
    return _BROWSER_PLATFORMS.get(source)


def _platform_context(
    conn: sqlite3.Connection, session: Optional[sqlite3.Row], platform: Optional[str], account_key: str,
) -> Tuple[int, Optional[float], str]:
    """Return only this owner's prefix, last activity and latest browser model."""
    if session is None or not platform:
        return 0, None, ""
    sid = session["session_key"]
    sources = [s for s, owner in _BROWSER_PLATFORMS.items() if owner == platform]
    markers = ",".join("?" for _ in sources)
    generic = ",".join("?" for _ in _DOT_GENERIC)
    # NULL means pre-migration: an old named observation cannot be assigned
    # to a current slot by its display name, or to the anonymous bucket.
    call_owner = """step_platform = ? AND COALESCE(step_account_key,
                    CASE WHEN step_account_label = '' THEN '' END) = ?"""
    turn_owner = f"""source IN ({markers}) AND COALESCE(account_key,
                    CASE WHEN pool_label = '' AND LOWER(account_label) IN ({generic}) THEN '' END) = ?"""
    call_args = (platform, account_key)
    turn_args = (*sources, *_DOT_GENERIC, account_key)
    last_turn = conn.execute(
        f"SELECT ts, model FROM task_turns WHERE session_key = ? AND {turn_owner} "
        "ORDER BY ts DESC, id DESC LIMIT 1", (sid, *turn_args),
    ).fetchone()
    if _is_anonymous_or_transport_session(sid):
        # A transport has no reusable prefix or model, only a per-owner burst clock.
        last_call = conn.execute(
            f"SELECT ts FROM mcp_tool_calls WHERE session_key = ? AND ingested_turn_id = '' AND {call_owner} "
            "ORDER BY ts DESC LIMIT 1", (sid, *call_args),
        ).fetchone()
        return 0, max((r["ts"] for r in (last_call, last_turn) if r), default=None), ""

    mixed, tokens, ts = conn.execute(
        f"""SELECT MAX(CASE WHEN owned THEN 0 ELSE 1 END),
                   SUM(CASE WHEN owned THEN delta END), MAX(CASE WHEN owned THEN ts END)
            FROM (
                SELECT {call_owner} AS owned, COALESCE(step_context_delta, arg_tokens + result_tokens) AS delta, ts
                FROM mcp_tool_calls WHERE session_key = ? AND ingested_turn_id = ''
                UNION ALL
                SELECT {turn_owner}, turn_context_delta, ts FROM task_turns WHERE session_key = ?
            )""",
        (*call_args, sid, *turn_args, sid),
    ).fetchone()
    if mixed == 0:
        # Preserve exact capped totals for a single confirmed owner, including older databases.
        tokens = session["cumulative_context_tokens"]
    return int(tokens or 0), ts, str(last_turn["model"] or "") if last_turn else ""


def _sync_record_to_cc_switch(
    cc_db_path: Path,
    *,
    request_id: str,
    platform: str,
    model: str,
    request_model: str,
    session_id: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    latency_ms: int,
    first_token_ms: Optional[int],
    status_code: int,
    created_at: int,
    settings: Dict[str, Any],
    provisional_ids: Optional[List[str]] = None,
) -> Tuple[bool, str, str]:
    """Write/verify the destination and retire its provisional calls as one transaction."""
    if platform not in {"chatgpt_dot", "mcp_local"} or not cc_db_path.exists():
        return False, "", "0"
    pricing_model, input_cost, output_cost, cache_read_cost, total_cost = _compute_cost_usd(
        cc_db_path, model, settings, input_tokens, output_tokens, cache_read_tokens
    )
    # Never infer the host from a model, a mutable session or today's settings.
    is_openai_dot = platform == "chatgpt_dot"
    provider_id = "openai-official" if is_openai_dot else "local-mcp"
    app_type = "codex" if is_openai_dot else "mcp"
    provider_type = "chatgpt_dot" if is_openai_dot else "mcp_local"
    try:
        # mode=rw prevents recreating an empty external DB if it disappeared after exists().
        uri = cc_db_path.resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=10.0)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR IGNORE INTO proxy_request_logs (
                    request_id, provider_id, app_type, model, request_model, pricing_model,
                    input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                    input_token_semantics,
                    input_cost_usd, output_cost_usd, cache_read_cost_usd, cache_creation_cost_usd,
                    total_cost_usd,
                    latency_ms, first_token_ms, duration_ms,
                    status_code, error_message, session_id,
                    provider_type, is_streaming, cost_multiplier, created_at, data_source
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, 0,
                    2,
                    ?, ?, ?, '0',
                    ?,
                    ?, ?, NULL,
                    ?, NULL, ?,
                    ?, 1, '1', ?, 'proxy'
                )
                """,
                (
                    request_id,
                    provider_id,
                    app_type,
                    model,
                    request_model,
                    pricing_model,
                    max(0, int(input_tokens)),
                    max(0, int(output_tokens)),
                    max(0, int(cache_read_tokens)),
                    _format_decimal(input_cost),
                    _format_decimal(output_cost),
                    _format_decimal(cache_read_cost),
                    _format_decimal(total_cost),
                    max(0, int(latency_ms)),
                    int(first_token_ms) if first_token_ms is not None else None,
                    _int_or_default(status_code, 200),
                    session_id,
                    provider_type,
                    int(created_at),
                ),
            )
            # OR IGNORE is not proof of delivery: an unrelated request may own this ID,
            # a constraint/trigger may reject it, or a prior attempt may already have succeeded.
            row = conn.execute(
                """SELECT pricing_model, total_cost_usd FROM proxy_request_logs
                   WHERE request_id=? AND provider_id=? AND app_type=? AND provider_type=?
                   AND data_source='proxy' AND session_id=? AND model=? AND request_model=?
                   AND input_tokens=? AND output_tokens=? AND cache_read_tokens=?
                   AND status_code=? AND latency_ms=? AND first_token_ms IS ?""",
                (request_id, provider_id, app_type, provider_type, session_id, model, request_model,
                 max(0, int(input_tokens)), max(0, int(output_tokens)), max(0, int(cache_read_tokens)),
                 _int_or_default(status_code, 200), max(0, int(latency_ms)), first_token_ms),
            ).fetchone()
            if row is None:
                raise sqlite3.IntegrityError("CC Switch did not store the expected DotWeb2PC record")
            if provisional_ids:
                _retire_cc_switch_calls(conn, provisional_ids, session_id, platform=platform)
        return True, str(row[0] or ""), str(row[1] or "0")
    except Exception:
        return False, pricing_model, _format_decimal(total_cost)


def _retire_cc_switch_calls(
    conn: sqlite3.Connection, request_ids: List[str], session_id: str, *, platform: Optional[str] = None,
) -> None:
    """Retire only this turn's own staged rows, on its already-open destination transaction."""
    ids = list(dict.fromkeys(rid for rid in request_ids if rid.startswith("webai2pc-call:")))
    for offset in range(0, len(ids), 400):
        batch = ids[offset:offset + 400]
        markers = ",".join("?" for _ in batch)
        # Match the existing row identity as well when upgrading legacy provisional records.
        scope = f"""request_id IN ({markers})
                    AND session_id = ?
                    AND request_model GLOB 'webai2pc-mcp/*' AND data_source = 'proxy'
                    AND ((provider_id='openai-official' AND provider_type='chatgpt_dot' AND app_type='codex')
                      OR (provider_id='local-mcp' AND provider_type='mcp_local' AND app_type='mcp')
                      OR (provider_id='gemini-official' AND provider_type='gemini_web' AND app_type='gemini'))"""
        args = [*batch, session_id]
        if platform:
            scope += " AND (provider_type = ? OR (? = 'mcp_local' AND provider_type = 'gemini_web'))"
            args.extend([platform, platform])
        conn.execute(f"DELETE FROM proxy_request_logs WHERE {scope}", args)
        if conn.execute(f"SELECT 1 FROM proxy_request_logs WHERE {scope} LIMIT 1", args).fetchone():
            raise sqlite3.IntegrityError("CC Switch retained a superseded DotWeb2PC call")


def _retire_replaced_cc_call(conn: sqlite3.Connection, request_id: str, session_id: str, turn_id: str) -> None:
    # A late provisional write is safe to remove only after its replacement commits.
    replacement = conn.execute(
        "SELECT provider_type FROM proxy_request_logs WHERE request_id = ? AND session_id = ? "
        "AND request_model GLOB 'webai2pc-task/*' AND data_source = 'proxy'",
        (turn_id, session_id),
    ).fetchone()
    if replacement is not None:
        _retire_cc_switch_calls(conn, [request_id], session_id, platform=replacement[0])


def _int_or_default(value: Any, default: int) -> int:
    return default if value is None or value == "" else int(value)


def _is_anonymous_or_transport_session(session_key: str) -> bool:
    sk = str(session_key or "").strip().lower()
    return sk in ANONYMOUS_SESSION_KEYS or sk == "chatgpt-dot:new" or sk.startswith("mcp-sid:")


def record_mcp_call(
    state_root: Path,
    *,
    tool_name: str,
    base_name: str,
    caller: str = "",
    session_hint: str = "",
    args: Any = None,
    result: Any = None,
    is_error: bool = False,
    duration_ms: float = 0.0,
    client_platform: str = "",
    user_agent: str = "",
    recorded_ts: Optional[float] = None,
    client_name: str = "",
    client_id: str = "",
    account_hint: str = "",
    pool_snapshot: Optional[Future[_UsagePool]] = None,
) -> None:
    """Record a single MCP tool execution into local SQLite and real-time sync to CC Switch."""
    try:
        now = float(recorded_ts) if recorded_ts is not None else time.time()
        session_key = _normalize_session_key(session_hint or caller)
        is_chatgpt_dot = (
            _is_chatgpt_dot_identifier(caller)
            or _is_chatgpt_dot_identifier(session_key)
            or _is_openai_transport_client(client_platform, user_agent, client_name)
        )
        pool = _EMPTY_POOL
        pool_label = pool_basis = ""
        if should_read_usage_pool(client_platform, user_agent, client_name, caller, session_key):
            try:
                # Dispatcher captures at request start, before a long tool or a queued
                # writer can observe a later account switch. Direct callers run here.
                pool = (pool_snapshot.result(timeout=0.05) if pool_snapshot is not None
                        else read_usage_pool(state_root))
                pool_label, pool_basis = _pool_account(
                    pool, str(client_name or ""), client_id,
                    account_hint if is_chatgpt_dot else "", session_key,
                )
            except Exception:
                # A missing, busy or malformed snapshot must not drop the call.
                pass
            if pool_basis == "match":
                is_chatgpt_dot = True
            elif not is_chatgpt_dot:
                pool_label = pool_basis = ""
        if is_chatgpt_dot and session_key == "mcp:default":
            session_key = "chatgpt-dot"
        # Tool arguments are model-generated text output; never collapse Base64 args to 258-token images.
        arg_bytes, arg_tokens = estimate_payload_size_and_tokens(args, strip_media=False)
        result_bytes, result_tokens = estimate_payload_size_and_tokens(result, strip_media=True)
        settings = get_usage_settings(state_root)
        default_model = (
            str(settings.get("default_chatgpt_dot_model") or DEFAULT_CHATGPT_DOT_MODEL)
            if is_chatgpt_dot
            else str(settings.get("default_model") or DEFAULT_MODEL)
        )
        step_platform = "chatgpt_dot" if is_chatgpt_dot else "mcp_local"
        account_key = pool.slot_keys[pool_label] if pool_label else ""
        default_account_label = pool_label or ("ChatGPT Dot" if is_chatgpt_dot else "MCP Local")
        sys_overhead = _int_or_default(settings.get("system_overhead_tokens"), DEFAULT_SYSTEM_OVERHEAD_TOKENS)
        schema_overhead = _int_or_default(settings.get("mcp_schema_tokens"), DEFAULT_MCP_SCHEMA_TOKENS)
        cc_db = Path(str(settings.get("cc_switch_db_path") or _default_cc_switch_db_path()))
        cc_req_id = f"webai2pc-call:{uuid.uuid4().hex[:16]}"
        step_out = arg_tokens
        err_inc = 1 if is_error else 0

        with _DB_LOCK:
            conn = _open_usage_db(state_root)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM task_sessions WHERE session_key = ?", (session_key,)
                ).fetchone()
                is_anon_bucket = _is_anonymous_or_transport_session(session_key)
                context_before, prev_ts, browser_model = _platform_context(conn, row, step_platform, account_key)
                model_used = browser_model or default_model
                ctx_cap = ANONYMOUS_MAX_CONTEXT_TOKENS if is_anon_bucket else MAX_CONTEXT_TOKENS
                call_duration_sec = max(0.0, float(duration_ms or 0.0)) / 1000.0
                call_start_ts = max(0.0, now - call_duration_sec)

                if is_anon_bucket:
                    # A transport/bucket is not a conversation. Count only the observed payload.
                    step_uncached_in, step_cache_read, new_ctx = result_tokens, 0, 0
                    turn_inc = int(prev_ts is None or call_start_ts - prev_ts > PARALLEL_BURST_WINDOW_SEC)
                else:
                    prev_ctx = min(ctx_cap, context_before)
                    effective_dt = max(0.0, call_start_ts - (prev_ts or 0.0))

                    if prev_ctx == 0:
                        step_cache_read = 0
                        step_uncached_in = sys_overhead + schema_overhead + result_tokens
                        new_ctx = min(ctx_cap, step_uncached_in + arg_tokens)
                        turn_inc = 1
                    elif effective_dt <= PARALLEL_BURST_WINDOW_SEC:
                        # Parallel tool call inside the same LLM turn: do not re-bill prefix cache
                        step_cache_read = 0
                        step_uncached_in = max(1, result_tokens)
                        new_ctx = min(ctx_cap, prev_ctx + result_tokens + arg_tokens)
                        turn_inc = 0
                    elif effective_dt <= CACHE_TTL_SEC and prev_ctx >= CACHE_MIN_TOKENS:
                        step_cache_read = prev_ctx
                        step_uncached_in = max(1, result_tokens)
                        new_ctx = min(ctx_cap, prev_ctx + result_tokens + arg_tokens)
                        turn_inc = 1
                    else:
                        step_cache_read = 0
                        step_uncached_in = max(1, prev_ctx + result_tokens)
                        new_ctx = min(ctx_cap, prev_ctx + result_tokens + arg_tokens)
                        turn_inc = 1

                pricing_model, _, _, _, step_cost = _compute_cost_usd(
                    cc_db, model_used, settings, step_uncached_in, step_out, step_cache_read
                )
                step_cost_str = _format_decimal(step_cost)
                synced = False

                conn.execute(
                    """
                    INSERT INTO mcp_tool_calls (
                        ts, session_key, caller, tool_name, base_name,
                        arg_bytes, arg_tokens, result_bytes, result_tokens,
                        is_error, duration_ms, ingested_turn_id,
                        step_input_tokens, step_cache_read_tokens, step_output_tokens,
                        step_cost_usd, cc_request_id, cc_switch_synced, step_turn_inc, step_context_delta,
                        step_model, step_platform, step_account_label, step_account_basis,
                        step_account_key, step_pricing_model
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        session_key,
                        str(caller or "")[:96],
                        str(tool_name or "")[:96],
                        str(base_name or "")[:64],
                        arg_bytes,
                        arg_tokens,
                        result_bytes,
                        result_tokens,
                        err_inc,
                        float(duration_ms or 0.0),
                        step_uncached_in,
                        step_cache_read,
                        step_out,
                        step_cost_str,
                        cc_req_id,
                        1 if synced else 0,
                        turn_inc,
                        new_ctx - context_before,
                        model_used,
                        step_platform,
                        pool_label,
                        pool_basis,
                        account_key,
                        pricing_model,
                    ),
                )

                if row is None:
                    conn.execute(
                        """
                        INSERT INTO task_sessions (
                            session_key, account_label, source, model, pricing_model,
                            turn_count, mcp_call_count, error_count,
                            input_tokens, cache_read_tokens, output_tokens, reasoning_tokens,
                            mcp_arg_tokens, mcp_result_tokens, cumulative_context_tokens,
                            total_cost_usd, latency_ms, first_token_ms, cc_switch_synced, updated_at
                        ) VALUES (?, ?, 'mcp_only', ?, ?, 1, 1, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, NULL, ?, ?)
                        """,
                        (
                            session_key,
                            default_account_label,
                            model_used,
                            pricing_model,
                            err_inc,
                            step_uncached_in,
                            step_cache_read,
                            step_out,
                            arg_tokens,
                            result_tokens,
                            new_ctx,
                            step_cost_str,
                            int(round(duration_ms or 0)),
                            1 if synced else 0,
                            now,
                        ),
                    )
                else:
                    tot_in = int(row["input_tokens"] or 0) + step_uncached_in
                    tot_cr = int(row["cache_read_tokens"] or 0) + step_cache_read
                    tot_out = int(row["output_tokens"] or 0) + step_out
                    tot_cost = _parse_decimal(row["total_cost_usd"]) + _parse_decimal(step_cost_str)
                    conn.execute(
                        """
                        UPDATE task_sessions
                        SET model = ?,
                            turn_count = turn_count + ?,
                            mcp_call_count = mcp_call_count + 1,
                            error_count = error_count + ?,
                            input_tokens = ?,
                            cache_read_tokens = ?,
                            output_tokens = ?,
                            mcp_arg_tokens = mcp_arg_tokens + ?,
                            mcp_result_tokens = mcp_result_tokens + ?,
                            cumulative_context_tokens = cumulative_context_tokens + ?,
                            pricing_model = ?,
                            total_cost_usd = ?,
                            latency_ms = latency_ms + ?,
                            cc_switch_synced = MAX(cc_switch_synced, ?),
                            updated_at = ?
                        WHERE session_key = ?
                        """,
                        (
                            model_used if row["source"] == "mcp_only" else row["model"],
                            turn_inc,
                            err_inc,
                            tot_in,
                            tot_cr,
                            tot_out,
                            arg_tokens,
                            result_tokens,
                            new_ctx - context_before,
                            pricing_model,
                            _format_decimal(tot_cost),
                            int(round(duration_ms or 0)),
                            1 if synced else 0,
                            now,
                            session_key,
                        ),
                    )
                conn.commit()
            finally:
                conn.close()

        # Real-time write-through to CC Switch outside _DB_LOCK / local transaction
        # so external DB lock contention never stalls local SQLite or Studio routes.
        if settings.get("cc_switch_sync_enabled") and cc_db.exists():
            with _CC_SYNC_LOCK:
                still_pending = False
                with _DB_LOCK:
                    c_chk = _open_usage_db(state_root)
                    try:
                        r_chk = c_chk.execute(
                            "SELECT ingested_turn_id, step_platform FROM mcp_tool_calls WHERE cc_request_id = ?",
                            (cc_req_id,),
                        ).fetchone()
                        still_pending = r_chk is not None and not str(r_chk["ingested_turn_id"] or "")
                    finally:
                        c_chk.close()
                if still_pending:
                    synced, synced_pm, synced_cost = _sync_record_to_cc_switch(
                        cc_db,
                        request_id=cc_req_id,
                        platform=r_chk["step_platform"],
                        model=model_used,
                        request_model=f"webai2pc-mcp/{str(base_name or tool_name or 'tool')[:48]}",
                        session_id=session_key,
                        input_tokens=step_uncached_in,
                        output_tokens=step_out,
                        cache_read_tokens=step_cache_read,
                        latency_ms=int(round(duration_ms or 0)),
                        first_token_ms=None,
                        status_code=500 if is_error else 200,
                        created_at=int(now),
                        settings=settings,
                    )
                    if synced:
                        replaced_by = ""
                        with _DB_LOCK:
                            c_upd = _open_usage_db(state_root)
                            try:
                                c_upd.execute("BEGIN IMMEDIATE")
                                r_now = c_upd.execute(
                                    "SELECT id, ingested_turn_id, step_cost_usd FROM mcp_tool_calls WHERE cc_request_id = ?",
                                    (cc_req_id,),
                                ).fetchone()
                                if r_now is not None:
                                    replaced_by = str(r_now["ingested_turn_id"] or "")
                                if r_now is not None and not replaced_by:
                                    cost_delta = _parse_decimal(synced_cost) - _parse_decimal(r_now["step_cost_usd"])
                                    c_upd.execute(
                                        "UPDATE mcp_tool_calls SET cc_switch_synced = 1, step_cost_usd = ?, "
                                        "step_pricing_model = ? WHERE id = ?",
                                        (synced_cost, synced_pm or pricing_model, int(r_now["id"])),
                                    )
                                    s_row = c_upd.execute(
                                        "SELECT total_cost_usd FROM task_sessions WHERE session_key = ?",
                                        (session_key,),
                                    ).fetchone()
                                    if s_row is not None:
                                        adj_cost = max(Decimal(0), _parse_decimal(s_row["total_cost_usd"]) + cost_delta)
                                        c_upd.execute(
                                            "UPDATE task_sessions SET cc_switch_synced = 1, pricing_model = COALESCE(NULLIF(?, ''), pricing_model), total_cost_usd = ? WHERE session_key = ?",
                                            (synced_pm or "", _format_decimal(adj_cost), session_key),
                                        )
                                c_upd.commit()
                            finally:
                                c_upd.close()
                        if replaced_by:
                            try:
                                with closing(sqlite3.connect(str(cc_db), timeout=3.0)) as ext_conn:
                                    with ext_conn:
                                        _retire_replaced_cc_call(ext_conn, cc_req_id, session_key, replaced_by)
                            except Exception:
                                pass
    except Exception:
        return


def _remove_provisional_steps(conn: sqlite3.Connection, rows: List[sqlite3.Row]) -> None:
    """Undo only the per-call estimates superseded by a complete browser turn."""
    by_owner: Dict[str, List[sqlite3.Row]] = {}
    for call in rows:
        by_owner.setdefault(call["session_key"], []).append(call)
    for owner, calls in by_owner.items():
        s = conn.execute("SELECT * FROM task_sessions WHERE session_key = ?", (owner,)).fetchone()
        if s is None:
            continue
        remaining = s["mcp_call_count"] - len(calls)
        mcp_only = s["source"] == "mcp_only"
        if mcp_only and remaining <= 0:
            conn.execute("DELETE FROM task_sessions WHERE session_key = ?", (owner,))
            continue

        def total(key: str) -> int:
            return sum(int(c[key] or 0) for c in calls)

        # The exact turn increment and capped context delta are stored per new call.
        # For pending records from older installations, infer them from their event history.
        turns_removed = ctx_removed = 0
        for c in calls:
            if c["step_turn_inc"] is not None:
                turns_removed += c["step_turn_inc"]
                ctx_removed += c["step_context_delta"]
            else:
                prev = conn.execute(
                    """SELECT MAX(ts) FROM (
                        SELECT MAX(ts) AS ts FROM mcp_tool_calls WHERE session_key=? AND id < ? AND ts <= ?
                        UNION ALL SELECT MAX(ts) FROM task_turns WHERE session_key=? AND ts <= ?)""",
                    (owner, c["id"], c["ts"], owner, c["ts"]),
                ).fetchone()[0]
                turns_removed += int(prev is None or c["ts"] - prev > PARALLEL_BURST_WINDOW_SEC)
                ctx_removed += c["arg_tokens"] + c["result_tokens"]

        # Remaining (not claimed) steps keep their own accounting and cache age.
        marks = ",".join("?" for _ in calls)
        last = conn.execute(
            f"""SELECT MAX(ts) FROM (
                SELECT MAX(ts) AS ts FROM mcp_tool_calls WHERE session_key=? AND id NOT IN ({marks})
                UNION ALL SELECT MAX(ts) FROM task_turns WHERE session_key=?)""",
            [owner, *(c["id"] for c in calls), owner],
        ).fetchone()[0]
        cost = _parse_decimal(s["total_cost_usd"]) - sum(_parse_decimal(c["step_cost_usd"]) for c in calls)
        conn.execute(
            """UPDATE task_sessions SET turn_count=MAX(?, turn_count-?), mcp_call_count=MAX(0, ?),
               error_count=MAX(0, error_count-?), input_tokens=MAX(0, input_tokens-?),
               cache_read_tokens=MAX(0, cache_read_tokens-?), output_tokens=MAX(0, output_tokens-?),
               mcp_arg_tokens=MAX(0, mcp_arg_tokens-?), mcp_result_tokens=MAX(0, mcp_result_tokens-?),
               cumulative_context_tokens=MAX(0, cumulative_context_tokens-?), total_cost_usd=?,
               latency_ms=MAX(0, latency_ms-?), updated_at=? WHERE session_key=?""",
            (1 if mcp_only else 0, turns_removed, remaining, total("is_error"), total("step_input_tokens"),
             total("step_cache_read_tokens"), total("step_output_tokens"), total("arg_tokens"),
             total("result_tokens"), ctx_removed, _format_decimal(max(Decimal(0), cost)),
             sum(round(c["duration_ms"] or 0) for c in calls), last or 0.0, owner),
        )


def ingest_browser_turn(state_root: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Merge browser/Ferdium Task telemetry with local MCP tool calls and optionally sync to CC Switch."""
    now = time.time()
    settings = get_usage_settings(state_root)
    raw_sid = str(payload.get("session_id") or payload.get("session_key") or "").strip()
    session_key = _normalize_session_key(raw_sid or "chatgpt-dot:new")
    account_label = _normalize_account_label(payload.get("account_label") or payload.get("account") or "")
    model = str(payload.get("model") or settings.get("default_chatgpt_dot_model") or DEFAULT_MODEL).strip()
    # Legacy clients used a distinct session namespace and omitted the field.
    # A stored/explicit blank source is not a default, and remains unassigned.
    default_source = "gemini_task" if session_key.startswith("gemini-web:") else "chatgpt_dot_web"
    source = str(payload.get("source", default_source) or "").strip()[:40]
    platform = _browser_platform(source)
    # Only Studio sees pool display names. Keep the browser ingest receipt
    # (including retries) identical to the producer's own account label.
    pool_label = pool_basis = account_key = ""
    if platform == "chatgpt_dot":
        pool = read_usage_pool(state_root)
        pool_label, pool_basis = _pool_account(pool, account_label, session=session_key)
        if account_label.casefold() not in _DOT_GENERIC and pool_basis not in ("match", "room"):
            pool_label = pool_basis = ""
        account_key = pool.slot_keys.get(pool_label, "")
    if not account_key and account_label.casefold() not in _DOT_GENERIC:
        account_key = "label:" + _usage_hint_key(account_label).hex()
    supplied_id = str(payload.get("request_id") or "").strip()
    turn_id = supplied_id or f"webai2pc-task:{uuid.uuid4().hex[:16]}"
    # A request ID identifies a completed observation, not an editable running total.
    signature = (
        hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if supplied_id else None
    )

    prompt_tokens = max(0, int(payload.get("prompt_tokens") or payload.get("input_tokens") or 0))
    visible_output_tokens = max(0, int(payload.get("visible_output_tokens") or payload.get("output_tokens") or 0))
    thought_tokens = max(0, int(payload.get("thought_tokens") or payload.get("reasoning_tokens") or 0))
    attachment_tokens = max(0, int(payload.get("attachment_tokens") or 0))
    latency_ms = max(0, int(payload.get("latency_ms") or 0))
    first_token_raw = payload.get("first_token_ms")
    first_token_ms = max(0, int(first_token_raw)) if first_token_raw is not None else None
    status_code = _int_or_default(payload.get("status_code"), 200)
    is_error = 1 if (status_code >= 400 or status_code == 0 or bool(payload.get("is_error"))) else 0

    created_at = int(payload.get("created_at") or now)
    if created_at > 10_000_000_000:
        created_at = created_at // 1000
    turn_start = float(payload.get("turn_started_at") or (created_at - max(5.0, latency_ms / 1000.0)))
    turn_end = float(payload.get("turn_completed_at") or now)

    sys_overhead = _int_or_default(settings.get("system_overhead_tokens"), DEFAULT_SYSTEM_OVERHEAD_TOKENS)
    schema_overhead = _int_or_default(settings.get("mcp_schema_tokens"), DEFAULT_MCP_SCHEMA_TOKENS)
    cc_db = Path(str(settings.get("cc_switch_db_path") or _default_cc_switch_db_path()))

    class _WaitForExistingSync(Exception):
        pass

    existing_wait_receipt: Optional[Dict[str, Any]] = None
    with _DB_LOCK:
        conn = _open_usage_db(state_root)
        try:
            # Serialize the idempotency check and attribution even across local MCP processes.
            conn.execute("BEGIN IMMEDIATE")
            if supplied_id:
                existing = conn.execute("SELECT * FROM task_turns WHERE request_id = ?", (turn_id,)).fetchone()
                if existing is not None:
                    if existing["session_key"] != session_key or (
                        existing["ingest_signature"] and existing["ingest_signature"] != signature
                    ):
                        return {"ok": False, "error": "request_id already used for different telemetry"}
                    existing_dict = dict(existing)
                    counts = conn.execute(
                        "SELECT SUM(arg_tokens), SUM(result_tokens) FROM mcp_tool_calls "
                        "WHERE ingested_turn_id = ? AND ingested_turn_id != '' AND session_key = ? AND step_platform = ?",
                        (turn_id, session_key, _browser_platform(existing["source"])),
                    ).fetchone()
                    existing_mcp_arg = int(counts[0] or 0)
                    existing_mcp_res = int(counts[1] or 0)
                    need_wait_sync = bool(settings.get("cc_switch_sync_enabled")) and not bool(existing_dict["cc_switch_synced"])
                    receipt = {
                        "ok": True, **{key: existing_dict[key] for key in (
                            "request_id", "session_key", "account_label", "model", "pricing_model", "input_tokens",
                            "cache_read_tokens", "output_tokens", "reasoning_tokens", "tps", "total_cost_usd",
                        )},
                        "mcp_calls_merged": existing_dict["mcp_calls"],
                        "mcp_arg_tokens": existing_mcp_arg, "mcp_result_tokens": existing_mcp_res,
                        "cc_switch_synced": bool(existing_dict["cc_switch_synced"]),
                    }
                    if not need_wait_sync:
                        return receipt
                    existing_wait_receipt = receipt
                    raise _WaitForExistingSync()
            is_anon_turn = _is_anonymous_or_transport_session(session_key)
            # Time proximity limits an exact match; it cannot establish ownership by itself.
            mcp_rows = [] if is_anon_turn or not platform else conn.execute(
                "SELECT * FROM mcp_tool_calls WHERE ingested_turn_id = '' AND session_key = ? "
                "AND step_platform = ? AND ts >= ? AND ts <= ? ORDER BY ts ASC",
                (session_key, platform, turn_start - 3.0, turn_end + 3.0),
            ).fetchall()

            if mcp_rows and platform == "chatgpt_dot":
                # Never replace a named producer or a room binding with a nearby
                # call. An unlabelled call can still be attributed by the turn.
                if pool_basis in ("match", "room") or account_label.casefold() not in _DOT_GENERIC:
                    mcp_rows = [r for r in mcp_rows if r["step_account_key"] == account_key
                                or not (r["step_account_key"] or r["step_account_label"])]
                elif mcp_rows[0]["step_account_key"] and len({r["step_account_key"] for r in mcp_rows}) == 1:
                    # A generic turn may inherit one frozen owner, not today's active slot.
                    account_key = mcp_rows[0]["step_account_key"]
                    pool_label = mcp_rows[0]["step_account_label"]
                    bases = {r["step_account_basis"] for r in mcp_rows}
                    pool_basis = next(iter(bases)) if len(bases) == 1 else "mixed"
                else:
                    # Multiple named owners are ambiguous. Keep their charges
                    # pending for the corresponding explicit turns.
                    mcp_rows = [r for r in mcp_rows if not (r["step_account_key"] or r["step_account_label"])]
                    pool_label = pool_basis = account_key = ""
            _remove_provisional_steps(conn, mcp_rows)
            # Mark exactly the priced rows inside the same transaction so that
            # reconstructing a mixed prefix cannot count their estimates twice.
            conn.executemany(
                "UPDATE mcp_tool_calls SET ingested_turn_id = ? WHERE id = ?",
                ((turn_id, r["id"]) for r in mcp_rows),
            )
            prev_row = conn.execute(
                "SELECT * FROM task_sessions WHERE session_key = ?", (session_key,)
            ).fetchone()
            turn_ctx_cap = ANONYMOUS_MAX_CONTEXT_TOKENS if is_anon_turn else MAX_CONTEXT_TOKENS
            context_before, prev_ts, _ = ((0, None, "") if is_anon_turn
                                          else _platform_context(conn, prev_row, platform, account_key))
            prev_ctx = min(turn_ctx_cap, context_before)

            running_ctx = prev_ctx if prev_ctx > 0 else (sys_overhead + schema_overhead)
            fresh_user = max(1, prompt_tokens + attachment_tokens)

            turn_uncached_in = 0
            turn_cache_read = 0
            if prev_ctx >= CACHE_MIN_TOKENS and prev_ts is not None and (turn_start - prev_ts) <= CACHE_TTL_SEC:
                turn_cache_read += prev_ctx
                turn_uncached_in += fresh_user
            else:
                turn_uncached_in += running_ctx + fresh_user
            running_ctx = min(turn_ctx_cap, running_ctx + fresh_user)

            mcp_arg_sum = 0
            mcp_res_sum = 0
            mcp_err_sum = 0
            provisional_cc_ids: List[str] = []
            last_mcp_ts: Optional[float] = None
            prev_step_ts: float = turn_start
            for r in mcp_rows:
                if str(r["cc_request_id"] or "").strip():
                    provisional_cc_ids.append(str(r["cc_request_id"]).strip())
                a_tok = int(r["arg_tokens"] or 0)
                r_tok = int(r["result_tokens"] or 0)
                r_ts = float(r["ts"] or 0.0)
                r_start_ts = max(0.0, r_ts - max(0.0, float(r["duration_ms"] or 0.0)) / 1000.0)
                mcp_arg_sum += a_tok
                mcp_res_sum += r_tok
                if int(r["is_error"] or 0):
                    mcp_err_sum += 1
                is_burst = last_mcp_ts is not None and (r_start_ts - last_mcp_ts) <= PARALLEL_BURST_WINDOW_SEC
                step_dt = max(0.0, r_start_ts - prev_step_ts)
                if is_burst:
                    turn_uncached_in += max(1, r_tok)
                elif running_ctx >= CACHE_MIN_TOKENS and step_dt <= CACHE_TTL_SEC:
                    turn_cache_read += running_ctx
                    turn_uncached_in += max(1, r_tok)
                else:
                    turn_uncached_in += running_ctx + max(1, r_tok)
                running_ctx = min(turn_ctx_cap, running_ctx + a_tok + r_tok)
                last_mcp_ts = r_ts
                prev_step_ts = r_ts

            turn_output = max(1, visible_output_tokens + thought_tokens + mcp_arg_sum)
            running_ctx = min(turn_ctx_cap, running_ctx + visible_output_tokens)

            gen_ms = max(200, latency_ms - (first_token_ms or 0))
            tps = round(turn_output / (gen_ms / 1000.0), 1) if latency_ms > 0 else 0.0

            synced = False
            pricing_model, _, _, _, turn_cost = _compute_cost_usd(
                cc_db, model, settings, turn_uncached_in, turn_output, turn_cache_read
            )
            turn_cost_str = _format_decimal(turn_cost)

            conn.execute(
                """
                INSERT INTO task_turns (
                    request_id, ts, session_key, account_label, source, model, pricing_model,
                    mcp_calls, input_tokens, cache_read_tokens, output_tokens, reasoning_tokens,
                    total_cost_usd, latency_ms, first_token_ms, tps, status_code, is_error, cc_switch_synced,
                    ingest_signature, cc_created_at, turn_context_delta, pool_label, pool_basis, account_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    turn_id,
                    now,
                    session_key,
                    account_label,
                    source,
                    model,
                    pricing_model,
                    len(mcp_rows),
                    turn_uncached_in,
                    turn_cache_read,
                    turn_output,
                    thought_tokens,
                    turn_cost_str,
                    latency_ms,
                    first_token_ms,
                    tps,
                    status_code,
                    is_error,
                    1 if synced else 0,
                    signature,
                    created_at,
                    running_ctx - context_before,
                    pool_label,
                    pool_basis,
                    account_key,
                ),
            )

            if prev_row is None:
                conn.execute(
                    """
                    INSERT INTO task_sessions (
                        session_key, account_label, source, model, pricing_model,
                        turn_count, mcp_call_count, error_count,
                        input_tokens, cache_read_tokens, output_tokens, reasoning_tokens,
                        mcp_arg_tokens, mcp_result_tokens, cumulative_context_tokens,
                        total_cost_usd, latency_ms, first_token_ms, cc_switch_synced, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_key,
                        account_label,
                        source,
                        model,
                        pricing_model,
                        len(mcp_rows),
                        is_error + mcp_err_sum,
                        turn_uncached_in,
                        turn_cache_read,
                        turn_output,
                        thought_tokens,
                        mcp_arg_sum,
                        mcp_res_sum,
                        running_ctx,
                        turn_cost_str,
                        latency_ms,
                        first_token_ms,
                        1 if synced else 0,
                        now,
                    ),
                )
            else:
                new_in = int(prev_row["input_tokens"] or 0) + turn_uncached_in
                new_cr = int(prev_row["cache_read_tokens"] or 0) + turn_cache_read
                new_out = int(prev_row["output_tokens"] or 0) + turn_output
                new_reason = int(prev_row["reasoning_tokens"] or 0) + thought_tokens
                new_cost = _parse_decimal(prev_row["total_cost_usd"]) + _parse_decimal(turn_cost_str)
                conn.execute(
                    """
                    UPDATE task_sessions
                    SET account_label = ?,
                        source = ?,
                        model = ?,
                        pricing_model = ?,
                        turn_count = turn_count + 1,
                        mcp_call_count = mcp_call_count + ?,
                        error_count = error_count + ?,
                        input_tokens = ?,
                        cache_read_tokens = ?,
                        output_tokens = ?,
                        reasoning_tokens = ?,
                        mcp_arg_tokens = mcp_arg_tokens + ?,
                        mcp_result_tokens = mcp_result_tokens + ?,
                        cumulative_context_tokens = ?,
                        total_cost_usd = ?,
                        latency_ms = latency_ms + ?,
                        first_token_ms = COALESCE(?, first_token_ms),
                        cc_switch_synced = MAX(cc_switch_synced, ?),
                        updated_at = ?
                    WHERE session_key = ?
                    """,
                    (
                        account_label if account_label != "MCP Local" else str(prev_row["account_label"] or "MCP Local"),
                        source,
                        model,
                        pricing_model,
                        len(mcp_rows),
                        is_error + mcp_err_sum,
                        new_in,
                        new_cr,
                        new_out,
                        new_reason,
                        mcp_arg_sum,
                        mcp_res_sum,
                        running_ctx if is_anon_turn else int(prev_row["cumulative_context_tokens"]) + running_ctx - context_before,
                        _format_decimal(new_cost),
                        latency_ms,
                        first_token_ms,
                        1 if synced else 0,
                        now,
                        session_key,
                    ),
                )
            conn.commit()
        except _WaitForExistingSync:
            conn.rollback()
        finally:
            conn.close()

    if existing_wait_receipt is not None:
        with _CC_SYNC_LOCK:
            pass
        with _DB_LOCK:
            c_ref = _open_usage_db(state_root)
            try:
                ref = c_ref.execute("SELECT * FROM task_turns WHERE request_id = ?", (turn_id,)).fetchone()
                if ref is not None:
                    existing_wait_receipt["pricing_model"] = ref["pricing_model"]
                    existing_wait_receipt["total_cost_usd"] = ref["total_cost_usd"]
                    existing_wait_receipt["cc_switch_synced"] = bool(ref["cc_switch_synced"])
            finally:
                c_ref.close()
        return existing_wait_receipt

    if platform and settings.get("cc_switch_sync_enabled"):
        with _CC_SYNC_LOCK:
            synced, synced_pm, synced_cost = _sync_record_to_cc_switch(
                cc_db,
                request_id=turn_id,
                platform=platform,
                model=model,
                request_model=f"webai2pc-task/{model}",
                session_id=session_key,
                input_tokens=turn_uncached_in,
                output_tokens=turn_output,
                cache_read_tokens=turn_cache_read,
                latency_ms=latency_ms,
                first_token_ms=first_token_ms,
                status_code=status_code,
                created_at=created_at,
                settings=settings,
                provisional_ids=provisional_cc_ids,
            )
            if synced_pm:
                pricing_model = synced_pm
            if synced:
                cost_delta = _parse_decimal(synced_cost) - _parse_decimal(turn_cost_str)
                turn_cost_str = synced_cost
                with _DB_LOCK:
                    c_upd = _open_usage_db(state_root)
                    try:
                        c_upd.execute("BEGIN IMMEDIATE")
                        c_upd.execute(
                            "UPDATE task_turns SET cc_switch_synced = 1, pricing_model = ?, total_cost_usd = ? WHERE request_id = ?",
                            (pricing_model, turn_cost_str, turn_id),
                        )
                        s_row = c_upd.execute(
                            "SELECT total_cost_usd FROM task_sessions WHERE session_key = ?",
                            (session_key,),
                        ).fetchone()
                        if s_row is not None:
                            adj_cost = max(Decimal(0), _parse_decimal(s_row["total_cost_usd"]) + cost_delta)
                            c_upd.execute(
                                "UPDATE task_sessions SET cc_switch_synced = 1, pricing_model = ?, total_cost_usd = ? WHERE session_key = ?",
                                (pricing_model, _format_decimal(adj_cost), session_key),
                            )
                        c_upd.commit()
                    finally:
                        c_upd.close()

    return {
        "ok": True,
        "request_id": turn_id,
        "session_key": session_key,
        "account_label": account_label,
        "model": model,
        "pricing_model": pricing_model,
        "input_tokens": turn_uncached_in,
        "cache_read_tokens": turn_cache_read,
        "output_tokens": turn_output,
        "reasoning_tokens": thought_tokens,
        "tps": tps,
        "mcp_calls_merged": len(mcp_rows),
        "mcp_arg_tokens": mcp_arg_sum,
        "mcp_result_tokens": mcp_res_sum,
        "total_cost_usd": turn_cost_str,
        "cc_switch_synced": synced,
    }


def sync_unsynced_mcp_sessions_to_cc_switch(state_root: Path) -> Dict[str, Any]:
    """Flush pending browser turns and unmerged MCP calls, even when auto-sync is off."""
    settings = get_usage_settings(state_root)
    cc_db = Path(str(settings.get("cc_switch_db_path") or _default_cc_switch_db_path()))
    if not cc_db.exists():
        return {"ok": False, "synced_count": 0, "error": f"未找到 CC Switch 数据库：{cc_db}"}

    synced_count = 0
    call_rows: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []
    staged: Dict[str, List[str]] = {}
    with _DB_LOCK:
        conn = _open_usage_db(state_root)
        try:
            # Old records lack a trustworthy platform. Keep them locally instead
            # of guessing from the model or a later caller sharing the session.
            unknown_steps = conn.execute(
                "SELECT COUNT(*) FROM mcp_tool_calls WHERE cc_switch_synced = 0 "
                "AND ingested_turn_id = '' AND (COALESCE(step_model,'') = '' "
                "OR COALESCE(step_platform,'') NOT IN ('chatgpt_dot','mcp_local'))"
            ).fetchone()[0]
            call_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, ts, session_key, tool_name, base_name,
                           is_error, duration_ms, step_input_tokens, step_cache_read_tokens, step_output_tokens,
                           cc_request_id, step_model, step_platform
                    FROM mcp_tool_calls
                    WHERE cc_switch_synced = 0 AND ingested_turn_id = '' AND step_model != ''
                      AND step_platform IN ('chatgpt_dot','mcp_local')
                    ORDER BY ts ASC
                    LIMIT 500
                    """
                ).fetchall()
            ]
            known_sources = tuple(_BROWSER_PLATFORMS)
            markers = ",".join("?" for _ in known_sources)
            # Filter before LIMIT so unknown history cannot starve later known turns.
            unknown_steps += conn.execute(
                f"SELECT COUNT(*) FROM task_turns WHERE cc_switch_synced=0 "
                f"AND COALESCE(source,'') NOT IN ({markers})",
                known_sources,
            ).fetchone()[0]
            pending = [
                dict(r) for r in conn.execute(
                    f"SELECT * FROM task_turns WHERE cc_switch_synced=0 AND source IN ({markers}) ORDER BY id LIMIT 500",
                    known_sources,
                )
            ]
            if pending:
                owners = {r["request_id"]: (r["session_key"], _browser_platform(r["source"])) for r in pending}
                markers = ",".join("?" for _ in owners)
                for rid, cid, sid, platform in conn.execute(
                    f"""SELECT ingested_turn_id, cc_request_id, session_key, step_platform FROM mcp_tool_calls
                        WHERE ingested_turn_id IN ({markers})""",
                    tuple(owners),
                ):
                    if cid and owners[rid] == (sid, platform):
                        staged.setdefault(rid, []).append(cid)
        finally:
            conn.close()

    synced_turn_ids: List[int] = []
    synced_calls: List[Tuple[int, str, str, str]] = []
    touched_sessions: set = set()
    with _CC_SYNC_LOCK:
        for turn in pending:
            rid, sid, model = turn["request_id"], turn["session_key"], turn["model"]
            ok, _, _ = _sync_record_to_cc_switch(
                cc_db,
                request_id=rid,
                platform=_browser_platform(turn["source"]),
                model=model,
                request_model=f"webai2pc-task/{model}",
                session_id=sid,
                input_tokens=turn["input_tokens"],
                output_tokens=turn["output_tokens"],
                cache_read_tokens=turn["cache_read_tokens"],
                latency_ms=turn["latency_ms"],
                first_token_ms=turn["first_token_ms"],
                status_code=turn["status_code"],
                created_at=int(turn["cc_created_at"] if turn["cc_created_at"] is not None else turn["ts"]),
                settings=settings,
                provisional_ids=staged.get(rid),
            )
            if ok:
                synced_turn_ids.append(int(turn["id"]))
                touched_sessions.add(sid)
                synced_count += 1
        for row in call_rows:
            sid = str(row["session_key"])
            model = str(row["step_model"])
            req_id = str(row["cc_request_id"] or "").strip() or f"webai2pc-call:{row['id']}:{int(row['ts'] or time.time())}"
            in_tok = int(row["step_input_tokens"] or 0)
            cr_tok = int(row["step_cache_read_tokens"] or 0)
            out_tok = int(row["step_output_tokens"] or 0)
            ok, _pm, cost_s = _sync_record_to_cc_switch(
                cc_db,
                request_id=req_id,
                platform=row["step_platform"],
                model=model,
                request_model=f"webai2pc-mcp/{str(row['base_name'] or row['tool_name'] or 'tool')[:48]}",
                session_id=sid,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cache_read_tokens=cr_tok,
                latency_ms=int(round(float(row["duration_ms"] or 0))),
                first_token_ms=None,
                status_code=500 if int(row["is_error"] or 0) else 200,
                created_at=int(row["ts"] or time.time()),
                settings=settings,
            )
            if ok:
                synced_count += 1
                touched_sessions.add(sid)
                synced_calls.append((int(row["id"]), req_id, cost_s, _pm))

    raced_calls: List[Tuple[str, str, str]] = []
    if synced_turn_ids or synced_calls:
        with _DB_LOCK:
            conn = _open_usage_db(state_root)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for tid in synced_turn_ids:
                    conn.execute("UPDATE task_turns SET cc_switch_synced=1 WHERE id=?", (tid,))
                for cid, req_id, cost_s, pm in synced_calls:
                    updated = conn.execute(
                        "UPDATE mcp_tool_calls SET cc_switch_synced = 1, cc_request_id = ?, step_cost_usd = ?, "
                        "step_pricing_model = ? WHERE id = ? AND ingested_turn_id = ''",
                        (req_id, cost_s, pm, cid),
                    )
                    if not updated.rowcount:
                        adopted = conn.execute(
                            "SELECT session_key, ingested_turn_id FROM mcp_tool_calls WHERE id = ?",
                            (cid,),
                        ).fetchone()
                        if adopted is not None and adopted["ingested_turn_id"]:
                            raced_calls.append((req_id, adopted["session_key"], adopted["ingested_turn_id"]))
                for sid in touched_sessions:
                    conn.execute(
                        "UPDATE task_sessions SET cc_switch_synced = 1 WHERE session_key = ?",
                        (sid,),
                    )
                conn.commit()
            finally:
                conn.close()
    if raced_calls:
        try:
            with _CC_SYNC_LOCK, closing(sqlite3.connect(str(cc_db), timeout=5.0)) as dest, dest:
                for req_id, sid, turn_id in raced_calls:
                    _retire_replaced_cc_call(dest, req_id, sid, turn_id)
        except sqlite3.Error:
            return {"ok": False, "synced_count": synced_count, "error": "部分重复的临时记录未能清理。"}
    failed_count = len(pending) + len(call_rows) - synced_count
    if failed_count or unknown_steps:
        error = f"{failed_count + unknown_steps} 条记录未同步，已保留。"
        if unknown_steps:
            error += f"其中 {unknown_steps} 条旧记录缺少模型快照或来源快照，未重新归因或估价。"
        return {"ok": False, "synced_count": synced_count, "error": error}
    return {"ok": True, "synced_count": synced_count}


def clear_usage_history(state_root: Path) -> Dict[str, Any]:
    """Reset local usage_tracker SQLite tables (does not touch CC Switch)."""
    backup_path = ""
    with _DB_LOCK:
        conn = _open_usage_db(state_root)
        try:
            has_rows = any(
                int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]) > 0
                for tbl in ("mcp_tool_calls", "task_sessions", "task_turns")
            )
            if has_rows:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                bak_file = state_root / f"usage_tracker.sqlite3.bak-before-clear-{stamp}"
                bak_conn = sqlite3.connect(str(bak_file), timeout=5.0)
                try:
                    conn.backup(bak_conn)
                    backup_path = str(bak_file)
                finally:
                    bak_conn.close()
                try:
                    old_baks = sorted(
                        state_root.glob("usage_tracker.sqlite3.bak-before-clear-*"),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    for stale in old_baks[5:]:
                        stale.unlink(missing_ok=True)
                except Exception:
                    pass
            conn.execute("DELETE FROM mcp_tool_calls")
            conn.execute("DELETE FROM task_sessions")
            conn.execute("DELETE FROM task_turns")
            conn.commit()
        finally:
            conn.close()
    res: Dict[str, Any] = {"ok": True}
    if backup_path:
        res["backup_path"] = backup_path
    return res


def _inspect_cc_switch_status(cc_db: Path) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "exists": cc_db.exists(),
        "db_path": str(cc_db),
        "chatgpt_models": [],
        "chatgpt_dot_rows": 0,
    }
    if not cc_db.exists():
        return info
    try:
        conn = sqlite3.connect(f"file:{cc_db}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        models = [
            str(r["model_id"])
            for r in conn.execute(
                "SELECT model_id FROM model_pricing WHERE model_id LIKE 'gpt-%' ORDER BY model_id"
            ).fetchall()
        ]
        cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM proxy_request_logs WHERE provider_type = 'chatgpt_dot'"
            ).fetchone()[0]
        )
        conn.close()
        info["chatgpt_models"] = models
        info["chatgpt_dot_rows"] = cnt
    except Exception as exc:
        info["error"] = str(exc)
    return info


def _range_cutoff_ts(range_key: str, now: Optional[float] = None) -> float:
    rk = str(range_key or "all").strip().lower()
    now = time.time() if now is None else now
    if rk == "today":
        local = time.localtime(now)
        return time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1))
    if rk == "7d":
        return now - 7 * 86400.0
    if rk == "14d":
        return now - 14 * 86400.0
    if rk == "30d":
        return now - 30 * 86400.0
    return 0.0


def get_usage_overview(
    state_root: Path,
    *,
    range_key: str = "all",
    query: str = "",
    account_filter: str = "",
    model_filter: str = "",
    source_filter: str = "",
    status_filter: str = "",
    limit_sessions: int = 40,
    limit_calls: int = 80,
) -> Dict[str, Any]:
    """Return full CPA-style Usage & Token dashboard snapshot for Cosmos Studio."""
    settings = get_usage_settings(state_root)
    cc_db = Path(str(settings.get("cc_switch_db_path") or _default_cc_switch_db_path()))
    cc_info = _inspect_cc_switch_status(cc_db)
    slot_key_to_label = {
        key: label for label, key in read_usage_pool(state_root).slot_keys.items() if key
    }
    now = time.time()
    cutoff = _range_cutoff_ts(range_key, now)
    day_start = _range_cutoff_ts("today", now)
    q_low = str(query or "").strip().lower()
    acc_f = str(account_filter or "").strip()
    mod_f = str(model_filter or "").strip()
    src_f = str(source_filter or "").strip()
    st_f = str(status_filter or "").strip().lower()

    with _DB_LOCK:
        conn = _open_usage_db(state_root)
        try:
            all_sessions = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM task_sessions WHERE updated_at >= ? ORDER BY updated_at DESC",
                    (cutoff,),
                ).fetchall()
            ]
            all_turns = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM task_turns WHERE ts >= ? ORDER BY ts DESC",
                    (cutoff,),
                ).fetchall()
            ]
            all_calls = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT c.*, t.cc_switch_synced AS turn_cc_switch_synced, t.model AS turn_model,
                           t.pricing_model AS turn_pricing_model, t.source AS turn_source, t.account_label AS turn_account,
                           t.pool_basis AS turn_pool_basis, t.pool_label AS turn_pool_label,
                           t.account_key AS turn_account_key
                    FROM mcp_tool_calls AS c
                    LEFT JOIN task_turns AS t ON t.request_id = c.ingested_turn_id
                    WHERE c.ts >= ? ORDER BY c.ts DESC
                    """,
                    (cutoff,),
                ).fetchall()
            ]
        finally:
            conn.close()

    # Collect filter dropdown options before applying filters
    def _turn_account(turn: Dict[str, Any]) -> str:
        t_key = str(turn.get("account_key") or "")
        if t_key and t_key in slot_key_to_label:
            return slot_key_to_label[t_key]
        return str(turn.get("pool_label") or turn.get("account_label") or "MCP Local")

    def _call_account(call: Dict[str, Any], session: Dict[str, Any]) -> str:
        if call.get("step_platform") == "chatgpt_dot":
            c_key = str(call.get("step_account_key") or "")
            if c_key and c_key in slot_key_to_label:
                return slot_key_to_label[c_key]
            if call.get("step_account_label"):
                return str(call["step_account_label"])
        # Never backfill a historical row using the current pool or a shared session.
        if not call.get("ingested_turn_id"):
            return {"chatgpt_dot": "ChatGPT Dot", "mcp_local": "MCP Local"}.get(call.get("step_platform"), "Unknown")
        t_key = str(call.get("turn_account_key") or "")
        if t_key and t_key in slot_key_to_label:
            return slot_key_to_label[t_key]
        return str(call.get("turn_pool_label") or call.get("turn_account") or session.get("account_label") or "Unknown")

    def _call_source(call: Dict[str, Any]) -> str:
        if call.get("ingested_turn_id"):
            return str(call.get("turn_source") or "unknown")
        return "mcp_only" if call.get("step_platform") in {"mcp_local", "chatgpt_dot"} else "unknown"

    sess_map = {str(s["session_key"]): s for s in all_sessions}
    opt_accounts = sorted(
        {_turn_account(t) for t in all_turns}
        | {_call_account(c, sess_map.get(c["session_key"], {})) for c in all_calls}
    )
    opt_models = sorted(
        {str(t["model"]) for t in all_turns if t.get("model")}
        | {str(c.get("turn_model") or c["step_model"]) for c in all_calls
           if c.get("turn_model") or c.get("step_model")}
    )
    opt_sources = sorted(
        {str(s.get("source") or "unknown") for s in all_sessions + all_turns}
        | {_call_source(c) for c in all_calls}
    )

    def _match_item(acc: str, mod: str, src: str, is_err: bool, extra_text: str = "") -> bool:
        if acc_f and acc != acc_f:
            return False
        if mod_f and mod != mod_f:
            return False
        if src_f and src != src_f:
            return False
        if st_f == "failed" and not is_err:
            return False
        if st_f == "success" and is_err:
            return False
        if q_low:
            hay = f"{acc} {mod} {src} {extra_text}".lower()
            if q_low not in hay:
                return False
        return True

    # Build unified realtime feed: task turns and MCP calls (including merged calls).
    realtime_rows: List[Dict[str, Any]] = []
    for t in all_turns:
        acc = _turn_account(t)
        mod = str(t.get("model") or DEFAULT_MODEL)
        src = str(t.get("source") or "unknown")
        is_err = bool(t.get("is_error"))
        if _match_item(acc, mod, src, is_err, str(t.get("session_key") or "")):
            realtime_rows.append(
                {
                    "kind": "task_turn",
                    "ts": float(t.get("ts") or 0),
                    "account_label": acc,
                    "account_basis": str(t.get("pool_basis") or ""),
                    "_pricing_model": t.get("pricing_model"),
                    "_context_delta": int(t.get("turn_context_delta") or 0),
                    "_turn_inc": 1,
                    "source": src,
                    "model": mod,
                    "session_key": str(t.get("session_key") or ""),
                    "tool_or_step": f"Task 轮次 ({int(t.get('mcp_calls') or 0)} 次 MCP)",
                    "input_tokens": int(t.get("input_tokens") or 0),
                    "cache_read_tokens": int(t.get("cache_read_tokens") or 0),
                    "output_tokens": int(t.get("output_tokens") or 0),
                    "reasoning_tokens": int(t.get("reasoning_tokens") or 0),
                    "latency_ms": int(t.get("latency_ms") or 0),
                    "first_token_ms": t.get("first_token_ms"),
                    "tps": float(t.get("tps") or 0),
                    "is_error": is_err,
                    "total_cost_usd": str(t.get("total_cost_usd") or "0"),
                    "cc_switch_synced": bool(t.get("cc_switch_synced")),
                }
            )

    for c in all_calls:
        s_meta = sess_map.get(str(c.get("session_key") or ""), {})
        acc = _call_account(c, s_meta)
        mod = str(c.get("turn_model") or c.get("step_model") or "")
        src = _call_source(c)
        is_err = bool(c.get("is_error"))
        if _match_item(acc, mod, src, is_err, f"{c.get('base_name','')} {c.get('session_key','')}"):
            step_in = int(c.get("step_input_tokens") or 0) or int(c.get("result_tokens") or 0)
            step_cr = int(c.get("step_cache_read_tokens") or 0)
            step_out = int(c.get("step_output_tokens") or 0) or int(c.get("arg_tokens") or 0)
            step_cost_s = str(c.get("step_cost_usd") or "")
            if step_cost_s == "0":
                step_cost_s = ""
            ingested = bool(c.get("ingested_turn_id"))
            synced = c["turn_cc_switch_synced"] if ingested else c["cc_switch_synced"]
            realtime_rows.append(
                {
                    "kind": "mcp_call",
                    "ts": float(c.get("ts") or 0),
                    "account_label": acc,
                    "account_basis": str(c.get("step_account_basis") or c.get("turn_pool_basis") or ""),
                    "_pricing_model": c.get("turn_pricing_model") or c.get("step_pricing_model"),
                    "_context_delta": int(c.get("step_context_delta") or 0),
                    "_turn_inc": _int_or_default(c.get("step_turn_inc"), 1),
                    "source": src,
                    "model": mod,
                    "session_key": str(c.get("session_key") or ""),
                    "tool_or_step": str(c.get("base_name") or c.get("tool_name") or "-"),
                    "input_tokens": step_in,
                    "cache_read_tokens": step_cr,
                    "output_tokens": step_out,
                    "reasoning_tokens": 0,
                    "latency_ms": int(round(float(c.get("duration_ms") or 0))),
                    "first_token_ms": None,
                    "tps": 0.0,
                    "is_error": is_err,
                    "total_cost_usd": step_cost_s,
                    "cc_switch_synced": bool(synced),
                    "_ingested": ingested,
                    "_arg_tokens": int(c.get("arg_tokens") or 0),
                    "_result_tokens": int(c.get("result_tokens") or 0),
                }
            )
    realtime_rows.sort(key=lambda x: x["ts"], reverse=True)
    # One MCP transport can serve several accounts. Build each displayed session
    # from its matching observations before LIMIT, not the lifetime task_sessions
    # row (which has just one mutable account label).
    matched_sessions: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in realtime_rows:
        sid, owner = r["session_key"], r["account_label"]
        key = (sid, owner)
        if key not in matched_sessions:
            matched_sessions[key] = {
                "session_key": sid, "account_label": owner, "account_basis": r["account_basis"],
                "source": r["source"], "model": r["model"], "updated_at": r["ts"],
                "pricing_model": r["_pricing_model"] or "",
                "turn_count": 0, "mcp_call_count": 0, "error_count": 0,
                "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
                "mcp_arg_tokens": 0, "mcp_result_tokens": 0, "cumulative_context_tokens": 0,
                "total_cost_usd": Decimal(0), "latency_ms": 0, "first_token_ms": None, "cc_switch_synced": 0,
            }
        item = matched_sessions[key]
        item["error_count"] += int(r["is_error"])
        item["cc_switch_synced"] |= int(r["cc_switch_synced"])
        if item["first_token_ms"] is None:
            item["first_token_ms"] = r["first_token_ms"]
        if r["kind"] == "mcp_call":
            item["mcp_call_count"] += 1
            item["mcp_arg_tokens"] += r["_arg_tokens"]
            item["mcp_result_tokens"] += r["_result_tokens"]
        if not r.get("_ingested"):
            item["turn_count"] += r["_turn_inc"]
            item["cumulative_context_tokens"] += r["_context_delta"]
            for field in ("input_tokens", "cache_read_tokens", "output_tokens", "reasoning_tokens", "latency_ms"):
                item[field] += r[field]
            item["total_cost_usd"] += _parse_decimal(r["total_cost_usd"])
    filtered_sessions = list(matched_sessions.values())
    for item in filtered_sessions:
        item["turn_count"] = max(1, item["turn_count"])
        item["total_cost_usd"] = _format_decimal(item["total_cost_usd"])

    # Aggregate exact CPA KPIs over the selected time range (turns + uningested MCP calls, no double-count)
    tot_in = 0
    tot_cr = 0
    tot_out = 0
    tot_reason = 0
    tot_mcp_calls = 0
    tot_turns = 0
    tot_mcp_arg = 0
    tot_mcp_res = 0
    total_cost = Decimal("0")
    today_cost = Decimal("0")

    for r in realtime_rows:
        if r["kind"] == "task_turn":
            tot_turns += 1
            tot_in += int(r["input_tokens"] or 0)
            tot_cr += int(r["cache_read_tokens"] or 0)
            tot_out += int(r["output_tokens"] or 0)
            tot_reason += int(r["reasoning_tokens"] or 0)
            c_dec = _parse_decimal(r["total_cost_usd"])
            total_cost += c_dec
            if r["ts"] >= day_start:
                today_cost += c_dec
        else:
            tot_mcp_calls += 1
            tot_mcp_arg += int(r.get("_arg_tokens") or 0)
            tot_mcp_res += int(r.get("_result_tokens") or 0)
            if not r.get("_ingested"):
                tot_in += int(r["input_tokens"] or 0)
                tot_cr += int(r["cache_read_tokens"] or 0)
                tot_out += int(r["output_tokens"] or 0)
                c_dec = _parse_decimal(r["total_cost_usd"])
                total_cost += c_dec
                if r["ts"] >= day_start:
                    today_cost += c_dec

    # Exact success/failed counts across real MCP calls + Task turns
    total_events = len(realtime_rows)
    failed_events = sum(1 for r in realtime_rows if r["is_error"])
    success_events = max(0, total_events - failed_events)
    success_rate = round((success_events / total_events) * 100.0, 1) if total_events > 0 else 100.0
    avg_latency_ms = round(
        sum(int(r["latency_ms"] or 0) for r in realtime_rows) / max(1, total_events), 1
    )

    total_tokens = tot_in + tot_cr + tot_out
    total_input_incl_cache = tot_in + tot_cr
    input_share_pct = round((total_input_incl_cache / total_tokens) * 100.0, 1) if total_tokens > 0 else 0.0
    uncached_input_share_pct = round((tot_in / total_tokens) * 100.0, 1) if total_tokens > 0 else 0.0
    output_share_pct = round((tot_out / total_tokens) * 100.0, 1) if total_tokens > 0 else 0.0
    cache_hit_rate = round((tot_cr / total_input_incl_cache) * 100.0, 1) if total_input_incl_cache > 0 else 0.0

    # Accounts use the same selected events as the KPIs, not lifetime session totals.
    acc_buckets: Dict[str, Dict[str, Any]] = {}
    for r in realtime_rows:
        acc = r["account_label"]
        b = acc_buckets.get(acc)
        if b is None:
            b = acc_buckets[acc] = {
                "source": r["source"],
                "model": r["model"],
                "sessions": set(),
                "pool_calls": 0,
                "inferred_calls": 0,
                "calls": 0,
                "failed": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "cost_dec": Decimal("0"),
                "recent_statuses": [],
                "tps_list": [],
                "ttft_list": [],
                "elapsed_list": [],
            }
        b["sessions"].add(r["session_key"])
        b["pool_calls"] += int(bool(r["account_basis"]))
        b["inferred_calls"] += int(r["account_basis"] in ("active", "running", "recent", "mixed", "hint"))
        b["calls"] += 1
        b["failed"] += int(r["is_error"])
        if not r.get("_ingested"):
            b["input_tokens"] += r["input_tokens"]
            b["cache_read_tokens"] += r["cache_read_tokens"]
            b["output_tokens"] += r["output_tokens"]
            b["reasoning_tokens"] += r["reasoning_tokens"]
            b["cost_dec"] += _parse_decimal(r["total_cost_usd"])
        if len(b["recent_statuses"]) < 8:
            b["recent_statuses"].append(0 if r["is_error"] else 1)
        if r["tps"] > 0:
            b["tps_list"].append(r["tps"])
        if r["first_token_ms"] is not None:
            b["ttft_list"].append(int(r["first_token_ms"]))
        if r["latency_ms"] > 0:
            b["elapsed_list"].append(int(r["latency_ms"]))

    accounts_list: List[Dict[str, Any]] = []
    for acc, b in acc_buckets.items():
        c_tot = max(1, b["calls"])
        s_rate = round(((c_tot - min(c_tot, b["failed"])) / c_tot) * 100.0, 1)
        in_all = b["input_tokens"] + b["cache_read_tokens"]
        hit_r = round((b["cache_read_tokens"] / in_all) * 100.0, 1) if in_all > 0 else 0.0
        accounts_list.append(
            {
                "account_label": acc,
                "source": b["source"],
                "model": b["model"],
                "session_count": len(b["sessions"]),
                "pool_calls": b["pool_calls"],
                "inferred_calls": b["inferred_calls"],
                "calls": b["calls"],
                "failed": b["failed"],
                "success_rate": s_rate,
                "input_tokens": b["input_tokens"],
                "cache_read_tokens": b["cache_read_tokens"],
                "output_tokens": b["output_tokens"],
                "reasoning_tokens": b["reasoning_tokens"],
                "cache_hit_rate": hit_r,
                "total_cost_usd": _format_decimal(b["cost_dec"]),
                "recent_statuses": list(reversed(b["recent_statuses"])),
                "avg_tps": round(sum(b["tps_list"]) / len(b["tps_list"]), 1) if b["tps_list"] else None,
                "avg_ttft_ms": int(round(sum(b["ttft_list"]) / len(b["ttft_list"]))) if b["ttft_list"] else None,
                "avg_elapsed_ms": int(round(sum(b["elapsed_list"]) / len(b["elapsed_list"]))) if b["elapsed_list"] else None,
            }
        )
    accounts_list.sort(key=lambda x: x["calls"], reverse=True)

    # Aggregate Tools tab
    tool_buckets: Dict[str, Dict[str, Any]] = {}
    for c in all_calls:
        s_meta = sess_map.get(str(c.get("session_key") or ""), {})
        acc = _call_account(c, s_meta)
        mod = str(c.get("turn_model") or c.get("step_model") or "")
        src = _call_source(c)
        if not _match_item(acc, mod, src, bool(c.get("is_error")), str(c.get("base_name") or "")):
            continue
        bn = str(c.get("base_name") or c.get("tool_name") or "-")
        tb = tool_buckets.setdefault(
            bn,
            {"base_name": bn, "call_count": 0, "failed_count": 0, "sum_arg_tokens": 0, "sum_result_tokens": 0, "dur_sum": 0.0},
        )
        tb["call_count"] += 1
        tb["failed_count"] += 1 if c.get("is_error") else 0
        tb["sum_arg_tokens"] += int(c.get("arg_tokens") or 0)
        tb["sum_result_tokens"] += int(c.get("result_tokens") or 0)
        tb["dur_sum"] += float(c.get("duration_ms") or 0.0)

    top_tools = []
    for bn, tb in tool_buckets.items():
        cnt = max(1, tb["call_count"])
        top_tools.append(
            {
                "base_name": bn,
                "call_count": tb["call_count"],
                "failed_count": tb["failed_count"],
                "success_rate": round(((cnt - tb["failed_count"]) / cnt) * 100.0, 1),
                "sum_arg_tokens": tb["sum_arg_tokens"],
                "sum_result_tokens": tb["sum_result_tokens"],
                "avg_duration_ms": round(tb["dur_sum"] / cnt, 1),
            }
        )
    top_tools.sort(key=lambda x: x["sum_result_tokens"], reverse=True)

    return {
        "ok": True,
        "range": range_key,
        "settings": settings,
        "cc_switch": cc_info,
        "filters": {
            "accounts": opt_accounts,
            "models": opt_models,
            "sources": opt_sources,
        },
        "summary": {
            "session_count": len(matched_sessions),
            "account_count": len(accounts_list),
            "turn_count": tot_turns,
            "mcp_call_count": tot_mcp_calls,
            "total_calls": total_events,
            "success_count": success_events,
            "failed_count": failed_events,
            "success_rate": success_rate,
            "avg_latency_ms": avg_latency_ms,
            "total_tokens": total_tokens,
            "total_input_tokens": total_input_incl_cache,
            "input_tokens": tot_in,
            "cache_read_tokens": tot_cr,
            "output_tokens": tot_out,
            "reasoning_tokens": tot_reason,
            "input_share_pct": input_share_pct,
            "uncached_input_share_pct": uncached_input_share_pct,
            "output_share_pct": output_share_pct,
            "cache_hit_rate": cache_hit_rate,
            "mcp_arg_tokens": tot_mcp_arg,
            "mcp_result_tokens": tot_mcp_res,
            "total_cost_usd": _format_decimal(total_cost),
            "today_cost_usd": _format_decimal(today_cost),
        },
        "accounts": accounts_list,
        "top_tools": top_tools[:20],
        "realtime": [
            {
                **{k: v for k, v in r.items() if not k.startswith("_")},
                "ingested": bool(r.get("_ingested")),
            }
            for r in realtime_rows[:limit_calls]
        ],
        "sessions": filtered_sessions[:limit_sessions],
    }


def build_task_tracker_script(studio_origin: str = "http://127.0.0.1:8096", *, for_ferdium: bool = False) -> str:
    """Generate ChatGPT Dot usage estimates for the local Studio dashboard."""
    origin = str(studio_origin or "http://127.0.0.1:8096").rstrip("/")
    header = (
        "// DotWeb2PC ChatGPT Dot Usage Tracker (Ferdium user.js)\n"
        if for_ferdium
        else (
            "// ==UserScript==\n"
            "// @name         DotWeb2PC ChatGPT Dot Usage Tracker\n"
            "// @namespace    local.dotweb2pc.task-usage-tracker\n"
            "// @version      1.3.3\n"
            "// @description  Estimates ChatGPT Dot usage for the local DotWeb2PC console.\n"
            "// @match        https://chatgpt.com/*\n"
            "// @match        https://chat.openai.com/*\n"
            "// @run-at       document-start\n"
            "// @grant        GM_xmlhttpRequest\n"
            "// @grant        unsafeWindow\n"
            "// @connect      127.0.0.1\n"
            "// @connect      localhost\n"
            "// ==/UserScript==\n"
        )
    )
    body = r"""
(function initDotWeb2PCTaskTracker(ferdiumCfg) {
  'use strict';
  if (typeof window === 'undefined') return;
  var host = String(location.hostname || '');
  if (!/^(?:chatgpt\.com|chat\.openai\.com)$/i.test(host)) return;
  var targetWin = (typeof unsafeWindow !== 'undefined' && unsafeWindow) ? unsafeWindow : window;
  if (targetWin.__webai2pcTaskTrackerInstalled) return;
  targetWin.__webai2pcTaskTrackerInstalled = true;

  var INGEST_URL = '__STUDIO_ORIGIN__/api/studio/usage/ingest';
  var SOURCE_TAG = '__SOURCE_TAG__';
  var FERDIUM_SERVICE_NAME = (ferdiumCfg && ferdiumCfg.name) ? String(ferdiumCfg.name).trim() : '';
  var CHATGPT_MODEL_MAP = [
    [/6\.3[\s-]*astra/i, 'gpt-6.3-astra'],
    [/6\.2[\s-]*astra/i, 'gpt-6.2-astra'],
    [/6\.2[\s-]*sol/i, 'gpt-6.2-sol'],
    [/6[\s-]*astra/i, 'gpt-6-astra'],
    [/6\.1[\s-]*terra/i, 'gpt-6.1-terra'],
    [/6\.1[\s-]*sol/i, 'gpt-6.1-sol'],
    [/6[\s-]*sol/i, 'gpt-6-sol'],
    [/6[\s-]*luna|mini/i, 'gpt-6-luna']
  ];

  var activeTurn = null;
  var settleTimer = null;
  var pageSession = getSessionId();
  var visited = new Set([pageSession]);
  var lastTail = null, hydratingFrom = null;
  var history = null;
  var waitForIdle = false;
  var waitingForPrompt = false;

  function estimateTokens(text) {
    if (!text) return 0;
    var s = String(text).trim();
    if (!s) return 0;
    var cjk = (s.match(/[\u4e00-\u9fff\u3400-\u4dbf]/g) || []).length;
    var digits = (s.match(/\d/g) || []).length;
    var rest = Math.max(0, s.length - cjk - digits);
    return Math.max(1, Math.round(cjk * 0.78 + digits * 1.0 + rest / 3.4));
  }

  function getSessionId() {
    var path = String(location.pathname || '');
    var cm = path.match(/\/c\/([a-zA-Z0-9_-]+)/);
    return cm ? ('chatgpt-dot:' + cm[1]) : 'chatgpt-dot:new';
  }

  function detectAccountLabel() {
    try {
      var sel = '[data-testid="profile-button"], button[aria-label*="@"], a[aria-label*="@"]';
      var els = document.querySelectorAll(sel);
      for (var i = 0; i < els.length; i++) {
        var lbl = String(els[i].getAttribute('aria-label') || els[i].textContent || '');
        var em = lbl.match(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/);
        if (em && em[0]) {
          return FERDIUM_SERVICE_NAME ? (em[0] + ' (' + FERDIUM_SERVICE_NAME + ')') : em[0];
        }
      }
    } catch (_) {}
    if (FERDIUM_SERVICE_NAME) return FERDIUM_SERVICE_NAME;
    return SOURCE_TAG === 'ferdium_chatgpt_dot' ? 'Ferdium ChatGPT Dot' : 'ChatGPT Dot';
  }

  function detectModel() {
    try {
      var cel = document.querySelector('[data-testid="model-switcher-dropdown-button"], button[aria-label*="Model" i]');
      var ctxt = cel ? (cel.textContent || '').trim() : '';
      for (var ci = 0; ci < CHATGPT_MODEL_MAP.length; ci++) {
        if (CHATGPT_MODEL_MAP[ci][0].test(ctxt)) return CHATGPT_MODEL_MAP[ci][1];
      }
    } catch (_) {}
    return 'gpt-6.3-astra';
  }

  function getUserNodes() {
    return document.querySelectorAll('[data-message-author-role="user"]');
  }

  function getRespNodes() {
    return document.querySelectorAll('[data-message-author-role="assistant"]');
  }

  function extractMsgEl(respNode) {
    if (!respNode) return null;
    return respNode.querySelector('.markdown, .prose') || respNode;
  }

  function extractStepsText(respNode) {
    if (!respNode) return '';
    var el = respNode.querySelector('[data-testid*="thought"], [class*="thought"], details');
    return el ? (el.textContent || '').trim() : '';
  }

  function isGenerating() {
    try {
      var sel = 'button[data-testid="stop-button"], button[aria-label*="Stop" i], button[aria-label*="停止"]';
      var els = document.querySelectorAll(sel);
      for (var i = 0; i < els.length; i++) {
        if (els[i].offsetParent !== null) return true;
      }
    } catch (_) {}
    return false;
  }

  function postIngest(record) {
    var bodyStr = JSON.stringify(record);
    if (typeof GM_xmlhttpRequest === 'function') {
      GM_xmlhttpRequest({
        method: 'POST',
        url: INGEST_URL,
        headers: { 'Content-Type': 'application/json' },
        data: bodyStr
      });
      return;
    }
    try {
      fetch(INGEST_URL, {
        method: 'POST',
        mode: 'cors',
        headers: { 'Content-Type': 'application/json' },
        body: bodyStr
      }).catch(function () {});
    } catch (_) {}
  }

  function messageId(node) {
    return node && node.getAttribute ? node.getAttribute('data-message-id') || '' : '';
  }

  function sameMessage(node, original, originalId) {
    if (!node || !original) return false;
    return originalId ? messageId(node) === originalId : node === original;
  }

  function messageKey(node) {
    return messageId(node) || node;
  }

  function readMessages() {
    var users = getUserNodes(), replies = getRespNodes();
    var question = users[users.length - 1], reply = replies[replies.length - 1];
    return {
      users: users, replies: replies, question: question, reply: reply,
      tail: {question: messageKey(question), reply: messageKey(reply)}
    };
  }

  function replyFollows(question, reply) {
    if (!question.compareDocumentPosition) return true;
    var position = question.compareDocumentPosition(reply);
    return !(position & 1) && !!(position & 4);
  }

  function freshPair(view) {
    return history && view.question && view.reply && !view.reply.__webai2pcFinalized &&
      !history.questions.has(view.tail.question) && !history.replies.has(view.tail.reply) &&
      replyFollows(view.question, view.reply);
  }

  function rememberHistory(view, keepPending) {
    // A submitted question may precede both the stop button and first reply.
    // Keep only that unanswered tail out of the settled baseline until generation.
    var pending = keepPending && history && view.question &&
      !history.questions.has(view.tail.question) && !freshPair(view);
    history = {
      questions: new Set(Array.from(view.users, messageKey)),
      replies: new Set(Array.from(view.replies, messageKey)),
      lastReply: view.reply || null
    };
    if (pending) history.questions.delete(view.tail.question);
    waitingForPrompt = false;
  }

  function samePrompt(turn, view) {
    var question = view.question;
    if (!sameMessage(question, turn.question, turn.questionId) ||
        (question.innerText || '').trim() !== turn.questionText) return false;
    turn.question = question;
    return true;
  }

  function ownsPrompt(turn, view) {
    // A timer may verify an existing binding, but may never promote a URL.
    return getSessionId() === turn.sessionId && samePrompt(turn, view);
  }

  function captureReply(turn, view) {
    var reply = view.reply;
    if (!reply || sameMessage(reply, turn.prevLastResp, turn.prevReplyId) ||
        (history && history.replies.has(messageKey(reply)))) return !turn.reply;
    if (reply.__webai2pcFinalized) return false;
    if (turn.reply && !sameMessage(reply, turn.reply, turn.replyId)) return false;
    if (!replyFollows(turn.question, reply)) return !turn.reply;
    turn.reply = reply;
    turn.replyId = messageId(reply);
    if (turn.firstTokenMs === null) {
      var el = extractMsgEl(reply);
      if (el && (el.innerText || '').trim().length >= 8) {
        turn.firstTokenMs = Math.max(50, Date.now() - turn.startMs);
      }
    }
    return true;
  }

  function abandonTurn() {
    activeTurn = null;
    if (settleTimer !== null) clearTimeout(settleTimer);
    settleTimer = null;
  }

  function finalizeTurn(turn) {
    if (turn !== activeTurn || turn.assigning) return;
    var view = readMessages();
    if (!ownsPrompt(turn, view)) {
      abandonTurn();
      return;
    }
    if (isGenerating()) {
      scheduleSettle();
      return;
    }
    abandonTurn();
    rememberHistory(view);
    // Read only a reply already bound during observation. A delayed callback
    // must never adopt the last historical message of a newly opened page.
    var lastResp = turn.reply;
    if (!lastResp || view.reply !== lastResp ||
        !sameMessage(lastResp, turn.reply, turn.replyId) || lastResp.__webai2pcFinalized) return;
    var msgEl = extractMsgEl(lastResp);
    var visibleText = msgEl ? (msgEl.innerText || '').trim() : '';
    var stepsText = extractStepsText(lastResp);
    if (!visibleText && !stepsText) return;
    lastResp.__webai2pcFinalized = true;
    lastResp.__webai2pcReqId = turn.requestId;

    var nowMs = Date.now();
    var latencyMs = Math.max(100, nowMs - turn.startMs);
    var firstTokenMs = turn.firstTokenMs !== null ? Math.min(turn.firstTokenMs, latencyMs) : null;
    var visibleTokens = estimateTokens(visibleText);
    var thoughtTokens = stepsText ? estimateTokens(stepsText) : 0;
    var isErr = /something went wrong|出错了|出了点问题|无法完成/i.test(visibleText.slice(0, 120));

    postIngest({
      request_id: turn.requestId,
      session_id: turn.sessionId,
      account_label: turn.accountLabel,
      model: turn.model,
      source: SOURCE_TAG,
      prompt_tokens: turn.promptTokens,
      visible_output_tokens: visibleTokens,
      thought_tokens: thoughtTokens,
      attachment_tokens: turn.attachmentTokens,
      latency_ms: latencyMs,
      first_token_ms: firstTokenMs,
      status_code: isErr ? 500 : 200,
      is_error: isErr,
      created_at: Math.floor(turn.startMs / 1000),
      turn_started_at: turn.startMs / 1000,
      turn_completed_at: nowMs / 1000
    });
  }

  function scheduleSettle() {
    if (settleTimer !== null) clearTimeout(settleTimer);
    var pending = activeTurn;
    settleTimer = setTimeout(function () { finalizeTurn(pending); }, 4500);
  }

  function startTurnIfNeeded(view) {
    if (activeTurn || !view.question) return;
    var lastQNode = view.question, lastReply = view.reply, rNodes = view.replies;
    if (history && history.questions.has(messageKey(lastQNode))) {
      // A spinner often leads the actual prompt. It cannot by itself restart
      // a historical turn. A regeneration also needs a genuinely new reply.
      if (!waitingForPrompt || !lastReply || history.replies.has(messageKey(lastReply))) {
        waitingForPrompt = true;
        return;
      }
    }
    var lastQ = (lastQNode.innerText || '').trim();
    var imgs = lastQNode ? lastQNode.querySelectorAll('img').length : 0;
    var fileChips = lastQNode ? lastQNode.querySelectorAll('file-preview, .file-preview, [data-test-id*="file"], [data-testid*="file"], a[download]').length : 0;
    var prevLastResp = history ? history.lastReply : (lastReply || null);
    // The initial observer may see a prompt and first reply in a single batch.
    if (!history && prevLastResp && lastQNode.compareDocumentPosition &&
        (lastQNode.compareDocumentPosition(prevLastResp) & 4)) {
      prevLastResp = rNodes[rNodes.length - 2] || null;
    }
    waitingForPrompt = false;
    var cryptoApi = targetWin.crypto;
    var nonce = cryptoApi && typeof cryptoApi.randomUUID === 'function' ? cryptoApi.randomUUID() :
      (Date.now().toString(36) + '-' + Math.random().toString(36).slice(2) + '-' + Math.random().toString(36).slice(2));
    activeTurn = {
      requestId: 'webai2pc-task:' + nonce,
      startMs: Date.now(),
      firstTokenMs: null,
      sessionId: pageSession,
      assigning: null,
      stopped: false,
      question: lastQNode,
      questionId: messageId(lastQNode),
      questionText: lastQ,
      prevLastResp: prevLastResp,
      prevReplyId: messageId(prevLastResp),
      reply: null,
      replyId: '',
      model: detectModel(),
      accountLabel: detectAccountLabel(),
      promptTokens: estimateTokens(lastQ),
      attachmentTokens: imgs * 258 + fileChips * 1200
    };
  }

  function needsHydration(from, view) {
    // URL changes can precede a clear, a lagging stop button and the new DOM.
    // Compare against the outgoing tail, not the (possibly older) idle history.
    if (from && ((from.question && from.question === view.tail.question) ||
                 (from.reply && from.reply === view.tail.reply))) return true;
    // A named page can hydrate its last historical question before the answer.
    return pageSession !== 'chatgpt-dot:new' &&
      (!view.question || !view.reply || !replyFollows(view.question, view.reply));
  }

  function switchPage(from) {
    abandonTurn();
    hydratingFrom = from;
    waitForIdle = waitingForPrompt = false;
    history = {questions: new Set(), replies: new Set(), lastReply: null};
  }

  var obs = new MutationObserver(function () {
    var session = getSessionId(), generating = isGenerating();
    var view = readMessages(), previous = lastTail;
    lastTail = view.tail;
    if (pageSession !== session) {
      // A live spinner and an unchanged prompt are not proof of ID allocation.
      // Reject revisits and already answered drafts. For an unseen destination
      // wait for the first fresh reply under the original, still-live prompt.
      var candidate = pageSession === 'chatgpt-dot:new' && !visited.has(session) &&
        activeTurn && !activeTurn.stopped && !activeTurn.reply && generating && samePrompt(activeTurn, view);
      visited.add(session);
      pageSession = session;
      if (candidate) {
        activeTurn.assigning = previous;
        if (settleTimer !== null) clearTimeout(settleTimer);
        settleTimer = null;
      } else {
        switchPage(previous);
      }
    }
    if (activeTurn && activeTurn.assigning) {
      if (generating && samePrompt(activeTurn, view) && captureReply(activeTurn, view)) {
        if (!activeTurn.reply) return;
        activeTurn.sessionId = session;
        activeTurn.assigning = null;
        scheduleSettle();
        return;
      }
      switchPage(activeTurn.assigning);
    }
    if (hydratingFrom) {
      if (needsHydration(hydratingFrom, view)) return;
      hydratingFrom = null;
      // A blank draft has no historical pair; its first prompt may already
      // have arrived in the same mutation that replaced the outgoing page.
      if (pageSession !== 'chatgpt-dot:new') {
        waitForIdle = generating;
        rememberHistory(view);
        return;
      }
    }
    if (waitForIdle) {
      // No observed idle frame is required if a genuinely new pair follows
      // the target's baseline. A spinner or history update alone is insufficient.
      waitForIdle = generating && !freshPair(view);
      if (waitForIdle || !generating) {
        rememberHistory(view, true);
        return;
      }
    }
    if (activeTurn && !ownsPrompt(activeTurn, view)) abandonTurn();
    if (generating) startTurnIfNeeded(view);
    if (!activeTurn) {
      if (!generating) rememberHistory(view, true);
      return;
    }
    if (!generating) activeTurn.stopped = true;
    if (!captureReply(activeTurn, view)) {
      abandonTurn();
      rememberHistory(view);
      return;
    }
    scheduleSettle();
  });

  function boot() {
    if (!document.body) return;
    var view = readMessages();
    lastTail = view.tail;
    if (!isGenerating()) rememberHistory(view);
    obs.observe(document.body, { childList: true, subtree: true, characterData: true });
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})(__FERDIUM_CFG__);
"""
    rendered = body.replace("__STUDIO_ORIGIN__", origin).replace(
        "__SOURCE_TAG__", "ferdium_chatgpt_dot" if for_ferdium else "chatgpt_dot_web"
    )
    if for_ferdium:
        return (
            header
            + "module.exports = function (config, Ferdium) {\n"
            + rendered.replace("__FERDIUM_CFG__", "config")
            + "\n};\n"
        )
    return header + rendered.replace("__FERDIUM_CFG__", "null")
