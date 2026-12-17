#!/usr/bin/env python3
"""dotctl (v0.9.0): drive ChatGPT Dot (chatgpt.com/dots/...) in Firefox / built-in Firefox ESR over WebDriver BiDi,
or macOS Safari 17+ Profiles over AppleScript `do JavaScript`, with DotWeb2PC Studio account-pool integration.

Account pool (v0.9.0): by default dotctl queries the local Studio API (http://127.0.0.1:8096, Bearer token from
~/.cosmos-mcp/secrets/auth.json) for the active account (or the slot named by `--account ID` / `DOTBOT_ACCOUNT`).
If Studio is unreachable, returns 401/403, or has no active account, dotctl falls back to the default browser
profile (~/.local/share/dotbot/firefox-profile, port 9333, config.json) with a log note. The default port (9333)
keeps `dotctl.lock`, `active.json`, `config.json`; other ports use `dotctl-<port>.lock`, `active-<port>.json`,
`config-<port>.json`. Each round records its `account_id`, `account_label`, `port`, and `dot_url`; `wait`, `read`,
`recheck_late`, and `release` always talk to that round's own port even if the pool switches mid-flight. Concurrency
tracking (`other_rounds`, active slots, `continuable()`) is scoped to the same account.

Safari mode: on macOS 14+ (Safari 17+ Profiles), pass `--browser safari` (or set `DOTBOT_BROWSER=safari`, or select
a Safari account slot) to drive an already-open Safari Dot tab via AppleScript `do JavaScript` (no websockets or
debug port needed). When DotWeb2PC runs inside a Linux VM while Safari runs on the host Mac, set
`DOTBOT_SAFARI_SSH=<mac-host>` to invoke `osascript` over passwordless SSH.

When a round ends with no Astra results and hits a quota limit (in Dot's messages or page alert banners), dotctl
reports the limit to Studio (`POST /api/studio/dot-pool/report-limit`), marks the round `quota`, and exits 7.
`dotctl retry TID` resends a `quota` round on the current active account (launching its browser first if needed).

Tasks and rounds: every Dot task has a task id (T + 6 hex digits) and a context document under
`<DOT_WORK>/memory-context/<project>-<task id>-<YYYYMMDD-HHMM>.md` rewritten from
`<DATA>/tasks/<task id>.json` on every change. Per-Astra task briefs live under
`<DOT_WORK>/task-briefs/<project>-<task id>-R<n>-A<i>.md` with random check codes (KD-...).

Commands:
  status                          Browser / login / Dot tab / busy state / pool_account.
  launch                          Start the account's Firefox / built-in Firefox ESR (or print Safari steps).
  restart                         Close and relaunch the account's browser (or print Safari steps).
  pool                            List Studio account-pool slots, status, port, and running state.
  pool use ID                     Activate account slot ID in Studio.
  pool report-limit [--account ID] [--reason TEXT]
                                  Manually report a quota limit to Studio and switch if possible.
  wait TID [--max 540] [--quiet 600] [--poll 6]
  close TID [--keep-scratch | --force-clean]
                                  Keep all artifacts, or explicitly include those missing a check code.
  clean --all-closed --dry-run    Preview old closed scratch (protect the three most recent by default).
  send / run / retry / note / tasks / show / read / release / report-limit

Global options:
  --account ID                    Use a specific Studio pool account slot (env: DOTBOT_ACCOUNT).
  --browser DRIVER                Browser driver: builtin, firefox, or safari (env: DOTBOT_BROWSER).
  --profile DIR                   Override automation browser profile directory (env: DOTBOT_PROFILE).
  --port PORT                     Override WebDriver BiDi port (default 9333; env: DOTBOT_PORT).
  --workspace DIR                 Override workspace root (env: DOTBOT_WORKSPACE_DIR / DOTWEB2PC_WORKSPACE).
  --studio-url URL                Local Studio API URL (default: http://127.0.0.1:8096, env: DOTBOT_STUDIO_URL / DOTWEB2PC_STUDIO_URL).
  --studio-token TOKEN            Override Studio Bearer token (default: ~/.cosmos-mcp/secrets/auth.json).

Exit codes: 0 ok/done, 1 error, 2 invalid CLI usage, 3 round still running (run `wait TID` again), 4 Dot busy with another task,
            5 a human is needed in the browser (Cloudflare check / logged out / login window open / Safari auth),
            6 Dot started no Astra (refused: `no_astra` or `policy`),
            7 account quota exhausted (reported to Studio pool; output says whether switched and how to retry).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import bisect
import contextlib
import copy
import datetime
import decimal
import email.utils
import errno
import hashlib
import heapq
import http.client
import json
import math
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from pathlib import Path
from time import monotonic, time_ns
from urllib.parse import urlparse

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

VERSION = "0.9.0"

HOME = Path.home()
DATA = Path(os.environ.get("DOTBOT_DATA_DIR") or (HOME / ".local/share/dotbot")).expanduser()
POOL_DIR = Path(os.environ.get("DOTBOT_POOL_DIR") or (DATA / "account-pool")).expanduser()
TASKS = DATA / "tasks"
CONF = DATA / "config.json"
LOCK = DATA / "dotctl.lock"
TASK_LOCK = DATA / "tasks.lock"
BUSY = DATA / "busy.json"  # legacy single-task marker (migrated / cleaned by active.json helpers)
ACTIVE = DATA / "active.json"
DEFAULT_PROFILE = Path(
    os.environ.get("DOTBOT_DEFAULT_PROFILE")
    or os.environ.get("DOTBOT_PROFILE")
    or (DATA / "firefox-profile")
).expanduser()
PROFILE = DEFAULT_PROFILE


def _default_dot_root() -> Path:
    env_ws = (
        os.environ.get("DOTBOT_WORKSPACE_DIR")
        or os.environ.get("DOTWEB2PC_WORKSPACE")
        or os.environ.get("DOTBOT_WORKSPACE")
        or ""
    ).strip()
    if env_ws:
        return Path(env_ws).expanduser().resolve()
    conf = {}
    with contextlib.suppress(Exception):
        conf = json.loads(CONF.read_text(encoding="utf-8"))
    if isinstance(conf, dict) and isinstance(conf.get("workspace_root"), str) and conf["workspace_root"].strip():
        return Path(conf["workspace_root"]).expanduser().resolve()
    dev = HOME / "Developer"
    return dev.resolve() if dev.is_dir() else HOME.resolve()


DOT_ROOT = _default_dot_root()
DOT_WORK = Path(os.environ.get("DOTBOT_WORK_DIR") or (DOT_ROOT / ".dotweb2pc")).expanduser()
CONTEXT_DIR = Path(os.environ.get("DOTBOT_CONTEXT_DIR") or (DOT_WORK / "memory-context")).expanduser()
BRIEF_DIR = Path(os.environ.get("DOTBOT_BRIEFS_DIR") or (DOT_WORK / "task-briefs")).expanduser()
GUIDE_SRC = Path(os.environ.get("DOTBOT_GUIDE_PATH") or (DATA / "astra-guide.md")).expanduser()
GUIDE_BUNDLED = Path(__file__).resolve().parent / "ASTRA-GUIDE.md"
GUIDE_PUB = Path(os.environ.get("DOTBOT_GUIDE_PUB") or (DOT_WORK / "ASTRA-GUIDE.md")).expanduser()
CLAUDE_DIR = HOME / ".claude"
CODEX_DIR = HOME / ".codex"
SKILL_SKIP = {"self-improving-for-codex"} | {
    s.strip() for s in (os.environ.get("DOTBOT_SKILL_SKIP") or "").split(",") if s.strip()
}
OWN_PLUGIN = "gemini-subagents"  # its skill is for Claude (dispatching subagents), not for the Astras
DEFAULT_PORT = 9333
PORT = int(os.environ.get("DOTBOT_PORT") or DEFAULT_PORT)
WS_URL = f"ws://127.0.0.1:{PORT}/session"
DEFAULT_STUDIO_URL = "http://127.0.0.1:8096"
STUDIO_URL = (
    os.environ.get("DOTBOT_STUDIO_URL")
    or os.environ.get("DOTWEB2PC_STUDIO_URL")
    or DEFAULT_STUDIO_URL
).strip().rstrip("/")
STUDIO_TOKEN = (os.environ.get("DOTBOT_STUDIO_TOKEN") or os.environ.get("DOTWEB2PC_STUDIO_TOKEN") or "").strip()
ACCOUNT_ID = (os.environ.get("DOTBOT_ACCOUNT") or os.environ.get("DOTBOT_ACCOUNT_ID") or "").strip()
POOL_ACCOUNT = None
BROWSER = (os.environ.get("DOTBOT_BROWSER") or "firefox").strip().lower() or "firefox"
BROWSER_EXECUTABLE = ""
SLOT_EXECUTABLE = ""
POOL_DOT_URL = ""
SLOT_DOT_URL = ""
SAFARI_SSH = (os.environ.get("DOTBOT_SAFARI_SSH") or "").strip()
SAFARI_PROFILE = ""
POOL_SLOT_ID = ""
POOL_ACCOUNT_ID = ""
POOL_ROOM_ID = ""
ROOM_ID = (os.environ.get("DOTBOT_ROOM_ID") or "").strip()
ROOM_EXPLICIT = None  # set by configure_runtime before a stored room can supply the default
API_BASE_ORIGIN = "https://chatgpt.com"
API_SESSION_URL = f"{API_BASE_ORIGIN}/api/auth/session"
API_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)
API_EXPIRY_BUFFER_SECS = 300
STALE_SECS = 90 * 60
MAX_CONCURRENT = 3  # default max concurrent active Dot rounds
SEND_GAP_SECS = 8  # min gap after another task's send so Dot's immediate ack is not interrupted
ALL_CODES_QUIET = 45  # finish after this many quiet seconds once every brief check code has returned
LONG_MESSAGE = 8000
LONG_BRIEF = 40000
DEFAULT_MODEL = "GPT-6.3 Astra"
LEGACY_MODEL = "GPT-6.2 Astra"  # rounds recorded before --model existed
MODEL_EFFORT = {"GPT-6.3 Astra": "Max", "GPT-6.2 Astra": "Ultra"}  # default (top) effort per model
DEFAULT_EFFORT = MODEL_EFFORT[DEFAULT_MODEL]

EXIT_DONE, EXIT_ERR, EXIT_RUNNING, EXIT_BUSY, EXIT_HUMAN, EXIT_REFUSED, EXIT_QUOTA = 0, 1, 3, 4, 5, 6, 7

# Dot will not start ONE new Astra (see the module doc). A lone Astra works only as the continuation of an Astra
# that reported back in a round that finished at most this long ago; otherwise a companion Astra is added.
CONTINUE_WINDOW = 20 * 60
REFUSAL_QUIET = 60  # a reply that refuses / says no Astra was started ends the round after this many idle seconds
LATE_WINDOW = 2 * 3600  # `wait` / `retry` / the next round look again for late replies of a quiet / refused round
def _env_nonneg_int(name, default):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


RECENT_ENDED = 30 * 60  # a quiet / refused / abandoned round's Astras may still post this long after it ended
SCRATCH_DIR = Path(os.environ.get("DOTBOT_SCRATCH_DIR") or (DOT_WORK / "scratch")).expanduser()
SCRATCH_AUTO_MAX_AGE = _env_nonneg_int("DOTBOT_SCRATCH_MAX_AGE_SECS", 24 * 3600)
SCRATCH_MAX_BYTES = _env_nonneg_int("DOTBOT_SCRATCH_MAX_BYTES", 2 * 1024 * 1024 * 1024)
COMPANION_TASK = """陪同 Astra（只读）：独立把 Astra 1 的任务想一遍，不修改任何文件，不替 Astra 1 交付。

Astra 1 的任务原文见「Astra 1 的任务」那一节。你和它同时开工，看不到它的结果，各做各的：

1. 不创建、不修改、不删除任何文件，不运行会改动文件、系统或远程服务的命令（只读的查看命令可以）。
2. 问答、分析、审查类任务：给出你自己的简短答案或结论（要点即可，附关键依据）。
3. 要改文件、写代码、部署之类的任务：列出完成它的关键步骤、最容易出错的 3–5 处，以及验收时应该检查什么。
4. 汇报控制在 20 行以内。"""
COMPANION_SIMPLE = ("Astra 1 完成下面的任务；Astra 2 是只读陪同：独立把同一个任务想一遍，给出简短的答案或要点"
                    "（20 行以内），不修改任何文件，不替 Astra 1 交付。")
# A reply with no Astra result that says no Astra was started, or that refuses the task.
NO_ASTRA_RE = re.compile(r"(无法|不能|没法|未能|没能|不可以)\s*(启动|派出?|调用|开启?|创建|发起)[^。\n]{0,16}Astra"
                         r"|没有(派|启动|调用|开|发)[^。\n]{0,16}Astra"
                         r"|Astra[^。\n]{0,16}(不可用|无法启动|启动失败|启动不了|起不来)", re.I)
# A topic (privacy policy, terms, etc.) is not a refusal. Require
# explicit refusal / violation language within the same sentence.
POLICY_RE = re.compile(
    r"(?:不能|无法|不会|不可以|没法|拒绝)\s*(?:帮你|帮助|协助|替你|为你|部署|提供|执行|照做|绕过|规避|满足该请求)"
    r"|(?:无法|不能|拒绝|违反|违背|触犯|不符合)[^。\n！？]{0,28}(?:政策|使用条款|安全规定|安全规则)"
    r"|(?:政策|使用条款|安全规定|安全规则)[^。\n！？]{0,28}(?:禁止|不允许|无法|不能|拒绝)"
    r"|\b(?:I|we)(?:\s+(?:cannot|can['’]t|won['’]t|must\s+not|refuse\s+to)"
    r"|(?:['’]m|['’]re|\s+am|\s+are)\s+unable\s+to)\s+(?:help|assist|comply|provide|fulfill?|do\s+that)\b"
    r"|\b(?:I|we)\s+(?:must|have\s+to)\s+decline\b"
    r"|\b(?:violat(?:e[sd]?|ion\s+of)|against)\b[^.!?\n]{0,40}\b(?:polic(?:y|ies)|terms\s+of\s+use)\b",
    re.I,
)
# Concurrent rounds: Dot may say it will start this task's Astras later (after another task); that is not a refusal.
DEFER_RE = re.compile(r"稍后|排队|暂缓|晚点|等[^。\n]{0,24}(完成|结束|跑完|做完|空出)|先[^。\n]{0,16}再")
# Quota / rate-limit exhaustion patterns (strict UI-limit wording; 未在真实限额页验证).
QUOTA_MSG_MAX_LEN = 400
_QUOTA_LIMIT_RE = re.compile(
    r"(?:reached\s+(?:your|the)\s+(?:current\s+)?(?:usage|message|weekly|gpt[-\w.\s]*)\s*limit"
    r"|\busage\s+(?:cap|limit)\b"
    r"|\blimit\s+resets\b"
    r"|\bweekly\s+limit\b"
    r"|(?:每)?周\s*限额"
    r"|使用上限|额度已用完|配额已用完|5\s*小时限额)",
    re.IGNORECASE,
)

FOOTER = """
【输出要求】固定格式，请严格遵守：
1. {per_astra}一份结果太长、要分几条消息发时，每一条的第一行都写同样的标签（后面几条在标签后加「续」）。
2. Dot 自己的确认、说明或拒绝消息，开头也请带上【任务 {tag}】，只说本任务的事。
3. 直接给结论、依据和具体内容，不要免责声明、客套话和防御性措辞；确实不确定的地方用一句话说明即可。
4. 新建或修改过的本地文件，写出完整路径；写明跑了哪些检查命令、结果如何（跑不了的写原因）。
5. 本任务（{tag}）全部 Astra 都完成、所有结果都发出之后，最后单独再发一条消息，内容只有这一串：{sentinel}
""".strip("\n")
PER_ASTRA_PLAIN = ("每个 Astra 的结果单独发一条消息，第一行写【任务 {tag} · Astra 编号】；"
                   "只有一份结果时第一行写【任务 {tag}】。")
PER_ASTRA_BRIEF = ("每个 Astra 的结果单独发一条消息（只有一个 Astra 时也一样），第一行写【任务 {tag} · Astra 编号】，"
                   "第二行写「核对码：」加这个 Astra 自己从任务书最后一行读到的核对码。")

MCP_MENTION = (os.environ.get("DOTBOT_MCP_MENTION") or "@DotWeb2PC").strip() or "@DotWeb2PC"


def _mcp_name() -> str:
    return MCP_MENTION.lstrip("@") or "DotWeb2PC"


def dotweb2pc_line() -> str:
    env_line = (os.environ.get("DOTBOT_MCP_LINE") or "").strip()
    if env_line:
        return env_line
    return f"需要读取、修改本地文件或运行命令时，使用 {MCP_MENTION}（开放工作目录 {DOT_ROOT}）。"
BRIEF_FAIL = "读取任务书失败"


class Busy(Exception):
    pass


class NeedHuman(Exception):
    pass


class _MessagePageError(RuntimeError):
    """The response is not a message page, even if the transport succeeded."""


class Unconfirmed(RuntimeError):
    """Enter was pressed but our message never showed up; it may or may not have been sent."""


class RateLimited(RuntimeError):
    """ChatGPT API returned HTTP 429 (quota / rate limit)."""

    def __init__(self, message, retry_after=None, detail=""):
        super().__init__(message)
        self.status = 429
        self.retry_after = retry_after
        self.detail = detail


def log(msg):
    print(f"[dotctl {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def load_json(path, default=None):
    with contextlib.suppress(Exception):
        path = Path(path)
        if path.parent == TASKS and path.suffix == ".json":
            with contextlib.suppress(UnicodeDecodeError):
                return json.loads(path.read_text(encoding="utf-8"))
        return json.loads(path.read_text())  # older records used the local encoding
    return default


def atomic_write(path, text):
    """Write via a temp file in the same folder + rename, so a reader never sees a half-written file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent == TASKS and path.suffix == ".json":
        # Backups contain the same private observations as standalone
        # receipts. Never create a group/world-readable intermediate.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            # A legacy task can contain escaped, unpaired surrogates outside
            # this round. Preserve them as JSON escapes, not invalid UTF-8.
            with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as stream:
                stream.write(text)
            os.replace(tmp, path)
        finally:
            with contextlib.suppress(OSError):
                Path(tmp).unlink(missing_ok=True)
        return
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def save_json(path, obj):
    atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=1))


def task_path(tid):
    return TASKS / f"{tid}.json"


def port_open(port=None):
    p = PORT if port is None else int(port)
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", p)) == 0


def fmt_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "?"


def fmt_dur(secs):
    secs = max(0, int(secs))
    return f"{secs // 60}分{secs % 60}秒"


# ---------------------------------------------------------------- Studio account pool

_UNSET = object()


def _is_loopback_studio_url(studio_url):
    if not studio_url:
        return False
    try:
        parsed = urlparse(studio_url)
    except ValueError:
        return False
    return parsed.scheme == "http" and (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")


def _resolve_studio_token():
    if STUDIO_TOKEN:
        return STUDIO_TOKEN
    candidates = []
    env_state = (os.environ.get("DOTWEB2PC_STATE_DIR") or os.environ.get("COSMOS_MCP_STATE_DIR") or "").strip()
    if env_state:
        candidates.append(Path(env_state).expanduser() / "secrets" / "auth.json")
    candidates.append(HOME / ".cosmos-mcp" / "secrets" / "auth.json")
    for auth_path in candidates:
        data = load_json(auth_path)
        if isinstance(data, dict):
            tok = str(data.get("local_api_token") or "").strip()
            if tok:
                return tok
    return ""


def _studio_api_call(studio_url, path, method="GET", payload=None, timeout=5):
    """Call local Studio API (loopback only). Returns (json_dict, None) or (None, error_message)."""
    if not _is_loopback_studio_url(studio_url):
        return None, f"refusing non-loopback Studio URL: {studio_url!r}"
    headers = {"Accept": "application/json"}
    token = _resolve_studio_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"{studio_url}{path}", data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")), None
    except urllib.error.HTTPError as exc:
        detail = ""
        with contextlib.suppress(Exception):
            raw = exc.read().decode("utf-8", errors="replace")
            err_obj = json.loads(raw)
            if isinstance(err_obj, dict):
                detail = str(err_obj.get("detail") or err_obj.get("error") or err_obj.get("message") or "")
        if exc.code in (401, 403):
            return None, f"HTTP {exc.code} (check ~/.cosmos-mcp/secrets/auth.json or pass --studio-token)"
        return None, f"HTTP {exc.code}" + (f": {detail}" if detail else "")
    except Exception as exc:
        return None, str(exc)


def _studio_api_request(studio_url, path, method="GET", payload=None):
    data, err = _studio_api_call(studio_url, path, method=method, payload=payload)
    if err:
        log(f"Studio API {method} {path} failed: {err}")
    return data


def _lookup_studio_account(studio_url, account_id="", readonly_active=False):
    if account_id:
        data = _studio_api_request(studio_url, "/api/studio/dot-pool", method="GET")
        if isinstance(data, dict):
            accounts = data.get("accounts") or []
            for item in accounts:
                if isinstance(item, dict) and str(item.get("id") or "") == account_id:
                    return item
            for item in accounts:
                if isinstance(item, dict) and str(item.get("label") or "") == account_id:
                    return item
        return None
    if readonly_active:
        data = _studio_api_request(studio_url, "/api/studio/dot-pool", method="GET")
        if isinstance(data, dict) and isinstance(data.get("active_account"), dict):
            return data["active_account"]
        return None
    data = _studio_api_request(studio_url, "/api/studio/dot-pool/active", method="GET")
    if isinstance(data, dict) and isinstance(data.get("account"), dict):
        return data["account"]
    return None


def _lookup_studio_account_id_by_port(studio_url, port):
    if not _is_loopback_studio_url(studio_url):
        return ""
    data = _studio_api_request(studio_url, "/api/studio/dot-pool", method="GET")
    if isinstance(data, dict):
        for item in (data.get("accounts") or []):
            if not isinstance(item, dict):
                continue
            p = item.get("debug_port") if item.get("debug_port") is not None else item.get("port")
            try:
                if p is not None and int(p) == int(port) and item.get("id"):
                    return str(item["id"])
            except (TypeError, ValueError):
                continue
    return ""


def _lookup_active_studio_account(studio_url):
    return _lookup_studio_account(studio_url, account_id="", readonly_active=False) or {}


def _report_studio_quota_limit(account_id=_UNSET, text="", reason="", cooldown_minutes=None):
    if account_id is _UNSET:
        account_id = ACCOUNT_ID
    account_id = str(account_id or "").strip()
    if not account_id or not _is_loopback_studio_url(STUDIO_URL):
        return None
    payload = {"account_id": account_id}
    if text:
        payload["text"] = text
    if reason:
        payload["reason"] = reason
    if cooldown_minutes is not None:
        payload["cooldown_minutes"] = int(cooldown_minutes)
    return _studio_api_request(STUDIO_URL, "/api/studio/dot-pool/report-limit", method="POST", payload=payload)


def _maybe_auto_minimize_automation(account_id=None):
    """Silently ask Studio to hide/minimize the automation browser window when auto_minimize_automation is enabled."""
    if is_safari_mode() or is_api_mode() or not _is_loopback_studio_url(STUDIO_URL):
        return False
    aid = str(account_id or current_account_id() or ACCOUNT_ID or "").strip()
    if not aid:
        with contextlib.suppress(Exception):
            aid = _lookup_studio_account_id_by_port(STUDIO_URL, PORT)
    if not aid:
        return False
    with contextlib.suppress(Exception):
        data, err = _studio_api_call(STUDIO_URL, "/api/studio/dot-pool", method="GET")
        if err or not isinstance(data, dict):
            return False
        settings = data.get("settings") if isinstance(data.get("settings"), dict) else {}
        auto_min = settings.get("auto_minimize_automation")
        if auto_min is None:
            auto_min = data.get("auto_minimize_automation")
        if not auto_min:
            return False
        q_aid = urllib.parse.quote(aid, safe="")
        wdata, werr = _studio_api_call(
            STUDIO_URL,
            f"/api/studio/dot-pool/accounts/{q_aid}/window",
            method="POST",
            payload={"action": "hide"},
        )
        return not werr and isinstance(wdata, dict) and wdata.get("ok") is not False
    return False


def _ensure_studio_account_launched(acct, wait_secs=30):
    """Ensure a switched-to Studio pool account has its automation browser running; best-effort and non-fatal."""
    if not isinstance(acct, dict):
        return None, None
    browser = str(acct.get("browser") or "firefox").strip().lower()
    if browser == "api":
        return True
    if not _is_loopback_studio_url(STUDIO_URL):
        return None, None
    aid = str(acct.get("id") or "").strip()
    if not aid or browser == "safari":
        return None, None
    raw_port = acct.get("debug_port") if acct.get("debug_port") is not None else acct.get("port")
    p_int = None
    if raw_port is not None:
        with contextlib.suppress(TypeError, ValueError):
            p_int = int(raw_port)
    if acct.get("automation_ready") or (p_int is not None and port_open(p_int)):
        return {"ok": True, "already_running": True}, None
    data, err = _studio_api_call(
        STUDIO_URL,
        "/api/studio/dot-pool/launch",
        method="POST",
        payload={"account_id": aid, "mode": "automation"},
    )
    if err or not isinstance(data, dict) or data.get("ok") is False:
        return data, err or (data.get("error") if isinstance(data, dict) else "launch failed")
    if p_int is not None and wait_secs and wait_secs > 0:
        deadline = time.time() + float(wait_secs)
        while not port_open(p_int) and time.time() < deadline:
            time.sleep(1)
    if data.get("window_state") != "minimized":
        _maybe_auto_minimize_automation(aid)
    return data, None


def current_account_id():
    return str((POOL_ACCOUNT or {}).get("id") or "")


def current_account_label():
    return str((POOL_ACCOUNT or {}).get("label") or "")


def round_port(rnd):
    return int((rnd or {}).get("port") or DEFAULT_PORT)


def _api_slot_key(account_id="", room_id="") -> str:
    """Stable filesystem-safe isolation key for an API account/room."""
    aid = str(account_id or "").strip()
    rid = str(room_id or "").strip()
    if not aid and not rid:
        return "default"
    raw = f"{aid}--{rid}" if (aid and rid) else (aid or rid)
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_-")[:24]
    digest = hashlib.sha256(f"{aid}\0{rid}".encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}" if slug else digest


def same_account_round(rnd, port=None, account_id=_UNSET, driver=_UNSET, room_id=_UNSET):
    """Whether `rnd` belongs to the given account/room (defaults to current runtime account).
    Legacy rounds without `account_id` / `port` are treated as the default port (9333)."""
    p = PORT if port is None else int(port)
    aid = current_account_id() if account_id is _UNSET else str(account_id or "")
    raid = str((rnd or {}).get("account_id") or "")
    drv = current_driver() if driver is _UNSET else str(driver or "").strip().lower()
    rdrv = str((rnd or {}).get("driver") or "").strip().lower()
    croom = str(POOL_ROOM_ID or ROOM_ID or "").strip() if room_id is _UNSET else str(room_id or "").strip()
    rroom = str((rnd or {}).get("room_id") or "").strip()
    if rroom and croom and rroom != croom:
        return False
    if drv and rdrv and drv != rdrv:
        return False
    if aid and raid:
        return aid == raid
    if rdrv == "api" or drv == "api":
        if rdrv != "api" or drv != "api":
            return False
        if rroom and croom:
            return rroom == croom
        if aid or raid:
            return False
    return round_port(rnd) == p


def _slot_file_path(stem, ext, current_global, port=None, driver=None, account_id=None, room_id=None):
    eff_drv = str(driver).strip().lower() if driver is not None else (current_driver() if port is None else "")
    api_prefix = f"{stem}-api-"
    if eff_drv == "api":
        if account_id is None and room_id is None and port is None and is_api_mode() and current_global.name.startswith(api_prefix):
            return current_global
        aid = account_id if account_id is not None else (POOL_ACCOUNT_ID or current_account_id() or ACCOUNT_ID)
        rid = room_id if room_id is not None else (POOL_ROOM_ID or ROOM_ID)
        return DATA / f"{api_prefix}{_api_slot_key(aid, rid)}.{ext}"
    p = PORT if port is None else int(port)
    if p == PORT and not current_global.name.startswith(api_prefix):
        return current_global
    return DATA / (f"{stem}.{ext}" if p == DEFAULT_PORT else f"{stem}-{p}.{ext}")


def port_lock_path(port=None, driver=None, account_id=None, room_id=None):
    # A default API room can resolve to any explicit room in this account.  Keep
    # their session lock shared, but continue to store per-room active markers.
    return _slot_file_path("dotctl", "lock", LOCK, port=port, driver=driver, account_id=account_id, room_id="")


def port_active_path(port=None, driver=None, account_id=None, room_id=None):
    return _slot_file_path("active", "json", ACTIVE, port=port, driver=driver, account_id=account_id, room_id=room_id)


def port_conf_path(port=None):
    p = PORT if port is None else int(port)
    if p == PORT:
        return CONF
    return DATA / ("config.json" if p == DEFAULT_PORT else f"config-{p}.json")


def configure_runtime(args, need_account=True, readonly_active=False):
    """Resolve Studio account pool settings and configure PORT / WS_URL / PROFILE / LOCK / ACTIVE / CONF."""
    global STUDIO_URL, STUDIO_TOKEN, ACCOUNT_ID, POOL_ACCOUNT
    global PORT, WS_URL, PROFILE, BROWSER, BROWSER_EXECUTABLE, SLOT_EXECUTABLE, POOL_DOT_URL, SLOT_DOT_URL
    global SAFARI_SSH, SAFARI_PROFILE, POOL_SLOT_ID, POOL_ACCOUNT_ID, POOL_ROOM_ID, ROOM_ID, ROOM_EXPLICIT
    global LOCK, ACTIVE, CONF
    global DOT_ROOT, DOT_WORK, CONTEXT_DIR, BRIEF_DIR, SCRATCH_DIR, GUIDE_PUB

    arg_studio_url = getattr(args, "studio_url", None)
    arg_studio_token = getattr(args, "studio_token", None)
    arg_account = getattr(args, "account", None)
    arg_browser = getattr(args, "browser", None)
    arg_profile = getattr(args, "profile", None)
    arg_port = getattr(args, "port", None)
    arg_room = getattr(args, "room", None)
    arg_workspace = getattr(args, "workspace", None)

    if arg_workspace:
        DOT_ROOT = Path(arg_workspace).expanduser().resolve()
        DOT_WORK = Path(os.environ.get("DOTBOT_WORK_DIR") or (DOT_ROOT / ".dotweb2pc")).expanduser()
        CONTEXT_DIR = Path(os.environ.get("DOTBOT_CONTEXT_DIR") or (DOT_WORK / "memory-context")).expanduser()
        BRIEF_DIR = Path(os.environ.get("DOTBOT_BRIEFS_DIR") or (DOT_WORK / "task-briefs")).expanduser()
        SCRATCH_DIR = Path(os.environ.get("DOTBOT_SCRATCH_DIR") or (DOT_WORK / "scratch")).expanduser()
        GUIDE_PUB = Path(os.environ.get("DOTBOT_GUIDE_PUB") or (DOT_WORK / "ASTRA-GUIDE.md")).expanduser()

    STUDIO_URL = (
        arg_studio_url
        or os.environ.get("DOTBOT_STUDIO_URL")
        or os.environ.get("DOTWEB2PC_STUDIO_URL")
        or DEFAULT_STUDIO_URL
    ).strip().rstrip("/")
    STUDIO_TOKEN = (
        arg_studio_token
        or os.environ.get("DOTBOT_STUDIO_TOKEN")
        or os.environ.get("DOTWEB2PC_STUDIO_TOKEN")
        or ""
    ).strip()
    ACCOUNT_ID = (arg_account or os.environ.get("DOTBOT_ACCOUNT") or os.environ.get("DOTBOT_ACCOUNT_ID") or "").strip()

    POOL_ACCOUNT = None
    PORT = int(os.environ.get("DOTBOT_PORT") or DEFAULT_PORT)
    PROFILE = DEFAULT_PROFILE
    BROWSER = (os.environ.get("DOTBOT_BROWSER") or "firefox").strip().lower() or "firefox"
    BROWSER_EXECUTABLE = ""
    SLOT_EXECUTABLE = ""
    POOL_DOT_URL = ""
    SLOT_DOT_URL = ""
    SAFARI_SSH = (os.environ.get("DOTBOT_SAFARI_SSH") or "").strip()
    SAFARI_PROFILE = ""
    POOL_SLOT_ID = ""
    POOL_ACCOUNT_ID = ""
    POOL_ROOM_ID = ""
    ROOM_ID = (os.environ.get("DOTBOT_ROOM_ID") or "").strip()
    ROOM_EXPLICIT = bool(str(arg_room or ROOM_ID).strip())
    LOCK = DATA / "dotctl.lock"
    ACTIVE = DATA / "active.json"
    CONF = DATA / "config.json"

    if need_account:
        acct = _lookup_studio_account(STUDIO_URL, ACCOUNT_ID, readonly_active=readonly_active)
        if acct:
            POOL_ACCOUNT = acct
            POOL_ACCOUNT_ID = str(acct.get("id") or "").strip()
            POOL_ROOM_ID = str(acct.get("room_id") or acct.get("roomId") or "").strip()
            PORT = int(acct.get("debug_port") or acct.get("port") or DEFAULT_PORT)
            prof = acct.get("profile_dir") or acct.get("profile")
            if prof:
                PROFILE = Path(str(prof)).expanduser()
            BROWSER = str(acct.get("browser") or BROWSER or "firefox").strip().lower() or "firefox"
            BROWSER_EXECUTABLE = str(acct.get("executable") or "").strip()
            SLOT_EXECUTABLE = BROWSER_EXECUTABLE
            POOL_DOT_URL = str(acct.get("dot_url") or "").strip()
            SLOT_DOT_URL = POOL_DOT_URL
            SAFARI_PROFILE = str(acct.get("safari_profile") or "").strip()
            POOL_SLOT_ID = "" if ACCOUNT_ID else str(acct.get("id") or "").strip()
        else:
            if ACCOUNT_ID:
                local_match = _load_local_api_auth(ACCOUNT_ID)
                if local_match is None:
                    raise SystemExit(
                        f"account {ACCOUNT_ID!r} not found in Studio pool or local api-auth.json; "
                        "refusing to fall back to another account"
                    )
                if not arg_browser and not os.environ.get("DOTBOT_BROWSER"):
                    BROWSER = "api"
                if not POOL_ROOM_ID and local_match.get("room_id"):
                    POOL_ROOM_ID = str(local_match.get("room_id") or "").strip()
                log(f"Studio account {ACCOUNT_ID!r} not found or Studio unavailable; "
                    f"using matching local api-auth.json record for {ACCOUNT_ID!r}")
            else:
                log(f"Studio pool unavailable or no active account; "
                    f"falling back to default profile and port {DEFAULT_PORT}")

    if arg_browser:
        BROWSER = str(arg_browser).strip().lower() or "firefox"
    elif os.environ.get("DOTBOT_BROWSER"):
        BROWSER = os.environ["DOTBOT_BROWSER"].strip().lower() or "firefox"
    if arg_room:
        ROOM_ID = str(arg_room).strip()
        POOL_ROOM_ID = ROOM_ID
    elif ROOM_ID:
        POOL_ROOM_ID = ROOM_ID
    elif POOL_ROOM_ID:
        ROOM_ID = POOL_ROOM_ID
    if arg_profile:
        PROFILE = Path(str(arg_profile)).expanduser()
    if arg_port is not None:
        PORT = int(arg_port)

    if BROWSER == "api":
        aid = POOL_ACCOUNT_ID or ACCOUNT_ID
        LOCK = port_lock_path(driver="api", account_id=aid)
        ACTIVE = port_active_path(driver="api", account_id=aid, room_id=POOL_ROOM_ID or ROOM_ID)
    elif PORT != DEFAULT_PORT:
        LOCK = DATA / f"dotctl-{PORT}.lock"
        ACTIVE = DATA / f"active-{PORT}.json"
        CONF = DATA / f"config-{PORT}.json"

    WS_URL = f"ws://127.0.0.1:{PORT}/session"


# ---------------------------------------------------------------- locking

def _try_file_lock(fh):
    """One nonblocking attempt. Never silently run without a real lock."""
    if fcntl is not None:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    elif msvcrt is not None:
        fh.seek(0)  # byte zero on a stable lock file, even past EOF
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            return False
    else:
        raise RuntimeError("No supported file locking backend (fcntl or msvcrt)")
    return True


def _unlock_file(fh):
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_UN)
    else:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def file_lock(path, wait_secs, what):
    DATA.mkdir(parents=True, exist_ok=True)
    deadline = monotonic() + wait_secs
    with open(path, "a+b") as fh:
        while not _try_file_lock(fh):
            if monotonic() >= deadline:
                raise Busy(what)
            time.sleep(0.3)
        try:
            yield
        finally:
            _unlock_file(fh)


def bidi_lock(wait_secs=150, port=None, driver=None, account_id=None, room_id=None):
    """Short exclusive lock around one BiDi/API session."""
    return file_lock(
        port_lock_path(port, driver=driver, account_id=account_id, room_id=room_id),
        wait_secs,
        "the dotbot browser is in use by another dotctl command",
    )


def records_lock():
    return file_lock(TASK_LOCK, 30, "the task records are locked by another dotctl command")


def _live_active_entries(port=None, driver=None, account_id=None, room_id=None, include_auto_rooms=False):
    """Return active task entries for `port`/API slot whose round is still unfinished and not stale."""
    eff_drv = str(driver).strip().lower() if driver is not None else (current_driver() if port is None else "")
    p = PORT if port is None else int(port)
    active_p = port_active_path(port, driver=eff_drv or None, account_id=account_id, room_id=room_id)
    raw = list((load_json(active_p) or {}).get("tasks") or [])
    seen = {(x.get("tid"), x.get("round")) for x in raw}
    eff_aid = str(
        account_id if account_id is not None else (POOL_ACCOUNT_ID or current_account_id() or ACCOUNT_ID)
    ).strip()
    eff_rid = str(room_id if room_id is not None else (POOL_ROOM_ID or ROOM_ID)).strip()
    auto_room_extra = []
    if include_auto_rooms and eff_drv == "api":
        if not eff_rid:
            with contextlib.suppress(OSError):
                for candidate_p in sorted(DATA.glob("active-api-*.json")):
                    if candidate_p == active_p:
                        continue
                    for item in (load_json(candidate_p) or {}).get("tasks") or []:
                        key = (item.get("tid"), item.get("round"))
                        if key not in seen:
                            seen.add(key)
                            auto_room_extra.append(("auto_scan", item))
        else:
            unresolved_p = port_active_path(driver="api", account_id=eff_aid, room_id="")
            if unresolved_p != active_p:
                for item in (load_json(unresolved_p) or {}).get("tasks") or []:
                    key = (item.get("tid"), item.get("round"))
                    if key not in seen:
                        seen.add(key)
                        auto_room_extra.append(("unresolved_auto", item))
    if eff_drv != "api" and p == DEFAULT_PORT:
        legacy = load_json(BUSY)
        if legacy and legacy.get("tid"):
            if (legacy.get("tid"), legacy.get("round")) not in seen:
                raw.append(legacy)
    live = []
    now = time.time()
    for scan_kind, item in [(None, x) for x in raw] + auto_room_extra:
        tid, rn = item.get("tid", ""), item.get("round")
        task = load_json(task_path(tid)) or {}
        rnd = next((r for r in task.get("rounds", []) if r.get("n") == rn), None)
        if rnd is None or rnd.get("finished"):
            continue
        if scan_kind == "auto_scan":
            item_drv = str(rnd.get("driver") or item.get("driver") or "").strip().lower()
            item_aid = str(rnd.get("account_id") or item.get("account_id") or "").strip()
            is_explicit = bool(rnd.get("room_explicit") or item.get("room_explicit"))
            is_auto = bool(rnd.get("room_auto") or item.get("room_auto"))
            if item_drv != "api" or item_aid != eff_aid or is_explicit:
                continue
            if eff_aid and not is_auto:
                continue
        elif scan_kind == "unresolved_auto":
            item_drv = str(rnd.get("driver") or item.get("driver") or "").strip().lower()
            item_aid = str(rnd.get("account_id") or item.get("account_id") or "").strip()
            item_rid = str(rnd.get("room_id") or "").strip()
            # Include a matching room written by an older CLI before it moved the marker.
            if item_drv != "api" or item_aid != eff_aid or (item_rid and item_rid != eff_rid):
                continue
        if now - float(item.get("since", 0)) > STALE_SECS:
            log(f"active marker for {tid} round {rn} is older than {STALE_SECS // 60} min; treating it as abandoned")
            continue
        live.append(item)
    return live


def read_active(port=None, driver=None, account_id=None, room_id=None):
    return _live_active_entries(port, driver=driver, account_id=account_id, room_id=room_id, include_auto_rooms=True)


def _explicit_api_room():
    """A room configured on the account is still the default, not an explicit --room."""
    return bool(POOL_ROOM_ID or ROOM_ID) if ROOM_EXPLICIT is None else ROOM_EXPLICIT


def _api_in_scope(rnd, item, *, dispatching):
    """Use the same positive ownership test for implicit release and its retries."""
    if str(rnd.get("driver") or item.get("driver") or "").strip().lower() != "api":
        return False
    aid = str(POOL_ACCOUNT_ID or current_account_id() or ACCOUNT_ID or "").strip()
    if str(rnd.get("account_id") or item.get("account_id") or "").strip() != aid:
        return False
    rid = str(POOL_ROOM_ID or ROOM_ID or "").strip()
    room = str(rnd.get("room_id") or item.get("room_id") or "").strip()
    if dispatching:
        return not (rid and room and rid != room)
    if _explicit_api_room():
        return bool(room and room == rid)
    return not (rnd.get("room_explicit") or item.get("room_explicit")
                or (room and aid and not (rnd.get("room_auto") or item.get("room_auto"))))


def _api_scope(entries, *, dispatching):
    """Potential conflicts include unknown rooms. Implicit release requires positive ownership."""
    scoped = []
    for item in entries:
        task = load_json(task_path(item["tid"])) or {}
        rnd = next((r for r in task.get("rounds", []) if r["n"] == item.get("round")), None)
        if not rnd or rnd.get("finished") or rnd.get("status") == "abandoned":
            continue
        if _api_in_scope(rnd, item, dispatching=dispatching):
            scoped.append(item)
    return scoped


def read_all_active():
    """Return live active task entries across ALL accounts (active.json + active-*.json) for cross-account
    same-project write conflict checks."""
    paths = []
    default_active = DATA / "active.json"
    if ACTIVE != default_active:
        paths.append(ACTIVE)
    paths.append(default_active)
    with contextlib.suppress(OSError):
        for p in sorted(DATA.glob("active-*.json")):
            if p not in paths:
                paths.append(p)
    raw = []
    seen = set()
    for active_p in paths:
        for item in (load_json(active_p) or {}).get("tasks") or []:
            key = (item.get("tid"), item.get("round"))
            if key not in seen:
                seen.add(key)
                raw.append(item)
    legacy = load_json(BUSY)
    if legacy and legacy.get("tid"):
        key = (legacy.get("tid"), legacy.get("round"))
        if key not in seen:
            seen.add(key)
            raw.append(legacy)
    live = []
    now = time.time()
    for item in raw:
        tid, rn = item.get("tid", ""), item.get("round")
        task = load_json(task_path(tid)) or {}
        rnd = next((r for r in task.get("rounds", []) if r.get("n") == rn), None)
        if rnd is None or rnd.get("finished"):
            continue
        if now - float(item.get("since", 0)) > STALE_SECS:
            continue
        live.append(item)
    return live


def _add_active_unlocked(tid, n, rnd, port=None):
    rdrv = str((rnd or {}).get("driver") or "").strip().lower() or (current_driver() if port is None else None)
    raid = (rnd or {}).get("account_id")
    rroom = (rnd or {}).get("room_id")
    p = PORT if port is None else int(port)
    active_p = port_active_path(port, driver=rdrv, account_id=raid, room_id=rroom)
    live = [
        x for x in _live_active_entries(port, driver=rdrv, account_id=raid, room_id=rroom)
        if not (x.get("tid") == tid and x.get("round") == n)
    ]
    live.append({
        "tid": tid,
        "round": n,
        "since": time.time(),
        "count": rnd.get("count") or 1,
        "sentinel": rnd.get("sentinel"),
        "codes": [a["code"] for a in (rnd.get("astras") or []) if a.get("code")],
        "readonly": bool(rnd.get("readonly")),
        "account_id": raid,
        "driver": rdrv,
        "room_id": rroom,
        "room_auto": bool((rnd or {}).get("room_auto")),
        "room_explicit": bool((rnd or {}).get("room_explicit")),
        "port": round_port(rnd),
    })
    save_json(active_p, {"tasks": live})
    if rdrv != "api" and p == DEFAULT_PORT:
        BUSY.unlink(missing_ok=True)


def add_active(tid, n, rnd, port=None):
    with records_lock():
        _add_active_unlocked(tid, n, rnd, port=port)


def _remove_active_unlocked(tid=None, n=None, port=None, driver=None, account_id=None, room_id=None):
    eff_drv = str(driver).strip().lower() if driver is not None else (current_driver() if port is None else "")
    p = PORT if port is None else int(port)
    if eff_drv == "api" and tid is not None and port is not None:
        # A persisted empty slot belongs to the original default, not the invoking CLI's room.
        account_id, room_id = account_id or "", room_id or ""
    active_p = port_active_path(port, driver=eff_drv or None, account_id=account_id, room_id=room_id)
    if tid is None:
        active_p.unlink(missing_ok=True)
        if eff_drv != "api" and p == DEFAULT_PORT:
            BUSY.unlink(missing_ok=True)
        return
    live = [
        x for x in _live_active_entries(port, driver=eff_drv or None, account_id=account_id, room_id=room_id)
        if not (x.get("tid") == tid and (n is None or x.get("round") == n))
    ]
    if live:
        save_json(active_p, {"tasks": live})
    else:
        active_p.unlink(missing_ok=True)
    if eff_drv != "api" and p == DEFAULT_PORT:
        legacy = load_json(BUSY)
        if legacy and legacy.get("tid") == tid and (n is None or legacy.get("round") == n):
            BUSY.unlink(missing_ok=True)


def remove_active(tid=None, n=None, port=None, driver=None, account_id=None, room_id=None):
    with records_lock():
        _remove_active_unlocked(tid, n, port=port, driver=driver, account_id=account_id, room_id=room_id)


def migrate_active(tid, n, rnd, old_port=None, old_driver=None, old_account_id=None, old_room_id=None, port=None):
    """Atomically write the new active marker and remove the old slot marker under one records_lock."""
    with records_lock():
        _migrate_active_unlocked(tid, n, rnd, old_port, old_driver, old_account_id, old_room_id, port)


def _migrate_active_unlocked(tid, n, rnd, old_port, old_driver, old_account_id, old_room_id, port=None):
    """Caller owns records_lock, including any preceding room_id write."""
    old_eff_drv = str(old_driver).strip().lower() if old_driver is not None else (
        current_driver() if old_port is None else ""
    )
    if old_eff_drv == "api":
        old_room_id = old_room_id or ""
        old_account_id = old_account_id or ""
    task_disk = load_json(task_path(tid)) or {}
    rnd_disk = next((r for r in task_disk.get("rounds", []) if r.get("n") == n), None)
    if not rnd_disk or rnd_disk.get("finished") or rnd_disk.get("status") == "abandoned":
        _remove_active_unlocked(
            tid, n, port=old_port, driver=old_eff_drv or None,
            account_id=old_account_id, room_id=old_room_id,
        )
        return
    eff_rnd = dict(rnd or {})
    if not str(old_room_id or "").strip() and str(eff_rnd.get("room_id") or "").strip():
        eff_rnd["room_auto"] = True
        eff_rnd["room_explicit"] = False
    _add_active_unlocked(tid, n, eff_rnd, port=port)
    new_drv = str((rnd or {}).get("driver") or "").strip().lower() or (current_driver() if port is None else None)
    old_p = port_active_path(old_port, driver=old_eff_drv or None, account_id=old_account_id, room_id=old_room_id)
    new_p = port_active_path(port, driver=new_drv, account_id=(rnd or {}).get("account_id"), room_id=(rnd or {}).get("room_id"))
    if old_p != new_p:
        _remove_active_unlocked(
            tid, n, port=old_port, driver=old_eff_drv or None,
            account_id=old_account_id, room_id=old_room_id,
        )


def read_busy(port=None, driver=None, account_id=None, room_id=None):
    live = read_active(port, driver=driver, account_id=account_id, room_id=room_id)
    return live[0] if live else None


def clear_busy(tid=None, n=None, port=None, driver=None, account_id=None, room_id=None):
    remove_active(tid, n, port=port, driver=driver, account_id=account_id, room_id=room_id)


# ---------------------------------------------------------------- task records

TID_RE = re.compile(r"^(T[0-9A-F]{6})(?:-R(\d+))?$", re.I)


def parse_ref(ref):
    """'T7FE95F' or 'T7FE95F-R2' -> (task id, round or None)."""
    m = TID_RE.match((ref or "").strip())
    if not m:
        raise SystemExit(f"bad task id {ref!r} (expected T + 6 hex digits, optionally -R<round>)")
    tid, n = m.group(1).upper(), int(m.group(2)) if m.group(2) else None
    alias = load_json(task_path(tid)) or {}
    if alias.get("alias_of"):  # pre-0.3 follow-up task, merged into its original task as a round
        return alias["alias_of"], n or alias.get("round")
    return tid, n


def load_task(tid):
    task = load_json(task_path(tid))
    if not task or "rounds" not in task:
        raise SystemExit(f"unknown task {tid}")
    return task


def get_round(task, n=None):
    if not task["rounds"]:
        raise SystemExit(f"task {task['tid']} has no rounds yet")
    if n is None:
        return task["rounds"][-1]
    for r in task["rounds"]:
        if r["n"] == n:
            return r
    raise SystemExit(f"task {task['tid']} has no round {n}")


def save_task(task):
    """Write the record, then regenerate the context document from it (so edits made from the Dot side never stick)."""
    task["updated_at"] = time.time()
    save_json(task_path(task["tid"]), task)
    doc = Path(task["doc"])
    doc.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(doc, render_doc(task))


@contextlib.contextmanager
def task_txn(tid):
    """Read-modify-write one task record under a lock (a long `wait` must not overwrite a concurrent `note`)."""
    with records_lock():
        task = load_task(tid)
        yield task
        save_task(task)


def safe_name(s):
    return re.sub(r"[^\w.\-]+", "_", s or "").strip("._-") or "task"


def detect_project(workdir):
    top = workdir
    with contextlib.suppress(Exception):
        out = subprocess.run(["git", "-C", str(workdir), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            top = Path(out.stdout.strip())
    return safe_name(Path(top).name)


_DISPATCH = re.compile(r"^(请你?|帮我|麻烦)?\s*(再)?\s*(发|派|开)\s*[0-9一二三四五六七八九十两]*\s*个")


def auto_title(texts):
    for text in texts:
        for line in (text or "").splitlines():
            s = line.strip().lstrip("#").strip()
            if s and not _DISPATCH.match(s):
                return s[:40]
    return ""


def first_line(text, width=60):
    for line in (text or "").splitlines():
        s = line.strip().lstrip("#").strip()
        if s and not _DISPATCH.match(s):
            return s if len(s) <= width else s[:width] + "…"
    return ""


_HEADING = re.compile(r"^(#{1,6})(\s+\S.*)$")


def nest(text, level):
    """Demote the markdown headings in `text` so that its biggest heading is at `level` (never promote), so text
    embedded under a section heading stays inside that section."""
    lines = (text or "").strip().split("\n")
    heads, in_fence = [], False
    for k, line in enumerate(lines):
        if _MD_FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence:
            m = _HEADING.match(line)
            if m:
                heads.append((k, len(m.group(1)), m.group(2)))
    if heads:
        shift = max(0, level - min(h for _, h, _ in heads))
        for k, h, rest in heads:
            lines[k] = "#" * min(6, h + shift) + rest
    return "\n".join(lines)


def norm_model(model):
    """'6.3', 'gpt-6.3-astra', 'GPT 6.3 Astra' ... -> 'GPT-6.3 Astra'; anything else is kept as given."""
    m = (model or "").strip()
    if not m:
        return DEFAULT_MODEL
    v = re.fullmatch(r"(?:gpt[\s_-]*)?(\d+(?:\.\d+)?)(?:[\s_-]*astra)?", m, re.I)
    return f"GPT-{v.group(1)} Astra" if v else m


def norm_effort(effort, model=DEFAULT_MODEL):
    e = (effort or "").strip()
    if not e:
        return MODEL_EFFORT.get(model, DEFAULT_EFFORT)
    return {"max": "Max", "ultra": "Ultra"}.get(e.lower(), e)


def new_task(project, workdir, goal, title):
    created = time.time()
    while True:
        tid = "T" + secrets.token_hex(3).upper()
        if not task_path(tid).exists():
            break
    name = f"{project}-{tid}-{time.strftime('%Y%m%d-%H%M', time.localtime(created))}.md"
    return {"v": 2, "tid": tid, "project": project, "title": title, "workdir": str(workdir),
            "created_at": created, "updated_at": created, "doc": str(CONTEXT_DIR / name),
            "goal": goal, "summary": None, "closed": None, "dot_url": None, "rounds": []}


def add_note(task, title, text, n=None):
    notes = get_round(task, n).setdefault("notes", [])
    if any(x["title"] == title and x["text"] == text.strip() for x in notes):
        return  # the same note again (e.g. `send --task --review` re-run after exit 4)
    notes.append({"title": title, "text": text.strip(), "at": time.time()})


def _is_task_closed(task):
    """A final round status alone is not an explicit task closure."""
    if task.get("status") not in (None, "done", "closed"):
        return False
    closed = task.get("closed")
    if not isinstance(closed, dict):
        return closed is True  # legacy boolean, not a truthy string or 1
    at = closed.get("at")
    return type(at) in (int, float) and 0 < at < math.inf


def task_state(task):
    if _is_task_closed(task):
        closed = task["closed"]
        msg = closed.get("message") if isinstance(closed, dict) else None
        return "已结束" + (f"（{msg}）" if msg else "")
    if not task["rounds"]:
        return "未开始"
    r = task["rounds"][-1]
    n = r["n"]
    if r.get("status") == "sending":
        return f"第 {n} 轮正在发送"
    if not r.get("finished"):
        return f"第 {n} 轮进行中（Dot / Astra 正在处理）"
    if r.get("status") in ("lost", "abandoned", "refused", "quota"):
        return f"第 {n} 轮：{r.get('status_text', '')}"
    if r.get("notes"):
        return f"第 {n} 轮已完成，已有 {_host_name()} 的核查 / 审核记录"
    return f"第 {n} 轮已完成，等待 {_host_name()} 核查和审核"


def _path_re():
    return re.compile(re.escape(str(DOT_ROOT).rstrip("/")) + r"/[^\s`'\"<>，。；：、！？（）()【】\[\]{}|*,;]+")


def mentioned_paths(task, rounds):
    texts = [task.get("goal") or "", (task.get("summary") or {}).get("text", "")]
    for r in rounds:
        texts.append(r.get("request", ""))
        texts += r.get("tasks") or []
        texts += [m["text"] for m in r.get("messages", []) if not m.get("self")]
        texts += [x["text"] for x in r.get("notes", [])]
    seen = []
    pat = _path_re()
    for text in texts:
        for p in pat.findall(text):
            p = p.rstrip(".:/")
            if p not in seen and not p.startswith((str(CONTEXT_DIR), str(BRIEF_DIR))):
                seen.append(p)
    return seen[:80]


def in_dot_root(path):
    return str(path) == str(DOT_ROOT) or str(path).startswith(str(DOT_ROOT) + "/")


def astra_task(rnd, i):
    tasks = rnd.get("tasks") or []
    return tasks[i - 1] if tasks else rnd["request"]


def request_md(r, h):
    """A round's request as markdown lines: the plain request, or the shared part plus each Astra's own task."""
    tasks = r.get("tasks") or []
    if not tasks:
        return [nest(r["request"], len(h)) or "（无）", ""]
    L = []
    if r["request"].strip():
        L += [f"{h} 本轮共同要求", "", nest(r["request"], len(h) + 1), ""]
    for i, t in enumerate(tasks, 1):
        L += [f"{h} Astra {i} 的任务", "", nest(t, len(h) + 1), ""]
    return L


def checks_text(checks):
    return "，".join(f"Astra {i} {'✓' if ok else '✗ 没有回报'}" for i, ok in checks.items())


def code_checks(rnd, messages):
    """Astra number -> whether its brief's check code shows up in Dot's replies (None outside brief mode)."""
    if not rnd.get("astras"):
        return None
    blob = norm("\n".join(m["text"] for m in messages if not m.get("self"))).upper()
    return {str(a["i"]): a["code"].upper() in blob for a in rnd["astras"]}


def astra_evidence(rnd, messages):
    """Whether any Dot reply looks like an Astra's result: a 【...Astra i】 header or a returned check code."""
    dot = [m["text"] for m in messages if not m.get("self")]
    if any(re.search(r"【[^】\n]{0,28}Astra\s*\d", t, re.I) for t in dot):
        return True
    checks = code_checks(rnd, messages)
    return bool(checks and any(checks.values()))


def classify_refusal(rnd, messages, deferral_ok=False):
    """'policy' / 'no_astra' when Dot answered without any Astra result and refused the task or said it did not
    start Astras; None otherwise. deferral_ok (concurrent rounds): "cannot start them now, later / after the other
    task" is a deferral, not a refusal."""
    dot = [m["text"] for m in messages if not m.get("self")]
    if not dot or astra_evidence(rnd, messages):
        return None
    blob = "\n".join(dot)
    if POLICY_RE.search(blob):
        return "policy"
    if NO_ASTRA_RE.search(blob) and not (deferral_ok and DEFER_RE.search(blob)):
        return "no_astra"
    return None


REFUSAL_TEXT = {
    "no_astra": "Dot 没有启动 Astra",
    "policy": "Dot 以安全 / 政策理由拒绝了这个任务，没有派 Astra",
}


def did_nothing(r):
    """A round that was lost, quota-exhausted, or refused (also detected in rounds recorded before `refused` existed)."""
    if r.get("status") in ("refused", "lost", "quota"):
        return True
    if r.get("finished") and "refusal" in r:
        return bool(r["refusal"])
    return bool(r.get("finished") and classify_refusal(r, r.get("messages", [])))


def continuable(task, n):
    """Whether round n can run a lone Astra as the continuation of the previous round's Astras."""
    if read_active() or other_rounds(task["tid"], n):  # interleaved tasks on same account: no lone-Astra continuation
        return False
    prev = next((r for r in task["rounds"] if r["n"] == n - 1), None)
    if not prev or not prev.get("finished") or prev.get("status") in ("lost", "abandoned", "refused", "quota"):
        return False
    if not same_account_round(prev):  # different account = different Dot conversation, cannot continue
        return False
    if time.time() - (prev.get("finished_at") or 0) > CONTINUE_WINDOW:
        return False
    return astra_evidence(prev, prev.get("messages", []))


def _skill_desc(skill_md):
    """First sentence of the SKILL.md frontmatter description (Claude Code lists skills the same way)."""
    with contextlib.suppress(OSError, UnicodeDecodeError):
        lines = skill_md.read_text().split("\n")
        if lines and lines[0].strip() == "---":
            for k, line in enumerate(lines[1:], 1):
                if line.strip() == "---":
                    break
                m = re.match(r"description:\s*(.*)$", line)
                if m:
                    desc = m.group(1).strip()
                    if desc in ("", ">", "|", ">-", "|-"):
                        desc = " ".join(x.strip() for x in lines[k + 1:] if x.startswith((" ", "\t")))
                    desc = desc.strip().strip("'\"")
                    desc = re.split(r"(?<=。)|(?<=\.)\s", desc, maxsplit=1)[0].strip()
                    return desc if len(desc) <= 80 else desc[:80] + "…"
    return ""


def skill_index(workdir=None):
    """'- name：用途' lines for the skills an Astra may use: the project's, the user's, installed plugins' (not ours)."""
    roots = []
    codex = _host_name() == "Codex"
    if workdir:
        folders = (".codex", ".agents") if codex else (".claude",)
        roots.extend((Path(workdir) / folder / "skills", "项目技能，") for folder in folders)
    roots.append(((CODEX_DIR if codex else CLAUDE_DIR) / "skills", ""))
    if not codex:
        plugins = (load_json(CLAUDE_DIR / "plugins/installed_plugins.json", {}) or {}).get("plugins", {})
        for pid, entries in plugins.items():
            if pid.split("@")[0] != OWN_PLUGIN and entries:
                roots.append((Path(entries[0].get("installPath", "")) / "skills", f"插件 {pid.split('@')[0]}，"))
    out, seen = [], set()
    for root, tag in roots:
        with contextlib.suppress(OSError):
            for f in sorted(root.glob("*/SKILL.md")):
                real = f.resolve()
                if real in seen or f.parent.name in SKILL_SKIP or (codex and ".claude" in real.parts):
                    continue
                seen.add(real)
                where = f"（{tag}{f}）" if tag else ""
                out.append(f"- {f.parent.name}{where}：{_skill_desc(f) or '见 SKILL.md'}")
    return out


LOCAL_OVERLAY_START = "<!-- LOCAL-OVERLAY-START -->"
LOCAL_OVERLAY_END = "<!-- LOCAL-OVERLAY-END -->"
_LOCAL_OVERLAY_BLOCK_RE = re.compile(
    r"(?:\r?\n)*^[ \t]*<!--\s*LOCAL-OVERLAY-START\s*-->[ \t]*$.*?^[ \t]*<!--\s*LOCAL-OVERLAY-END\s*-->[ \t]*$(?:\r?\n)*",
    re.DOTALL | re.MULTILINE,
)
_MARKDOWN_HEADING_RE = re.compile(r"^#{1,6}\s+\S")


def _find_guide_local_overlay(workdir=None):
    """Locate the highest-priority existing non-empty ASTRA-GUIDE.local.md file."""
    candidates = []
    env_local = (os.environ.get("DOTBOT_GUIDE_LOCAL") or "").strip()
    if env_local:
        candidates.append(Path(env_local).expanduser())
    candidates.extend([
        DOT_WORK / "ASTRA-GUIDE.local.md",
        GUIDE_SRC.parent / "ASTRA-GUIDE.local.md",
        Path.home() / ".cosmos-mcp" / "ASTRA-GUIDE.local.md",
    ])
    if workdir:
        candidates.append(Path(workdir).expanduser() / "ASTRA-GUIDE.local.md")
    seen = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        with contextlib.suppress(OSError, UnicodeDecodeError):
            if cand.is_file() and cand.read_text(encoding="utf-8").strip():
                return cand
    return None


def _detect_local_env_summary():
    """Auto-detect a concise local environment summary when no ASTRA-GUIDE.local.md exists."""
    sys_name = platform.system() or sys.platform
    machine = platform.machine() or ""
    virt_hints = []
    if shutil.which("systemd-detect-virt"):
        with contextlib.suppress(Exception):
            res = subprocess.run(
                ["systemd-detect-virt"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            virt = (res.stdout or "").strip()
            if res.returncode == 0 and virt and virt != "none":
                virt_hints.append(f"虚拟机（{virt}）")
    shared_mounts = []
    if Path("/proc/mounts").is_file():
        with contextlib.suppress(OSError):
            for mline in Path("/proc/mounts").read_text(encoding="utf-8", errors="ignore").splitlines():
                mparts = mline.split()
                if len(mparts) >= 3 and mparts[2] in ("prl_fs", "vmhgfs", "fuse.vmhgfs-fuse", "vboxsf", "virtiofs", "9p"):
                    mpoint = mparts[1].replace("\\040", " ")
                    if mpoint not in shared_mounts:
                        shared_mounts.append(mpoint)
    if shared_mounts:
        virt_hints.append("宿主共享目录 " + "、".join(f"`{m}`" for m in shared_mounts[:3]))
    elif Path("/mnt/hgfs").is_dir():
        virt_hints.append("VMware 共享目录 `/mnt/hgfs`")
    if Path("/mnt/c").is_dir():
        virt_hints.append("WSL / Windows 挂载（`/mnt/c`）")

    env_desc = f"{sys_name} {machine}".strip()
    if virt_hints:
        env_desc += "，" + "；".join(virt_hints)

    bridge_dirs = [
        DOT_WORK / "bin",
        Path(__file__).resolve().parent,
        Path.home() / ".cosmos-mcp",
    ]
    bridge_names = ("onmac", "onmac.sh", "onwin", "onwin.sh", "onwin.cmd", "onwin.ps1")
    bridges = []
    seen_bridges = set()
    for bdir in bridge_dirs:
        for bname in bridge_names:
            cand = bdir / bname
            with contextlib.suppress(OSError):
                if cand.is_file():
                    s = str(cand)
                    if s not in seen_bridges:
                        seen_bridges.add(s)
                        bridges.append(s)

    present_tools = []
    missing_tools = []
    for tool in ("node", "npm", "rg", "python3"):
        if shutil.which(tool):
            present_tools.append(tool)
        else:
            missing_tools.append(tool)

    pw_candidates = [
        Path.home() / ".cosmos-mcp" / ".venv" / "bin" / "python",
        Path.home() / ".cosmos-mcp" / ".venv" / "Scripts" / "python.exe",
    ]
    pw_py = next((str(p) for p in pw_candidates if p.is_file()), "")

    lines = [
        "## 本机环境（自动探测）",
        "",
        f"- **操作系统与虚拟化**：{env_desc}",
        f"- **工作区与目录**：工作区根目录 `{DOT_ROOT}`；临时目录 `{SCRATCH_DIR}`；本地插件 `{MCP_MENTION}`",
    ]
    if bridges:
        lines.append(f"- **跨平台桥接脚本**：`{'`、`'.join(bridges)}`")
    else:
        lines.append("- **跨平台桥接脚本**：未检测到 `onmac` / `onwin`")
    tool_parts = []
    if present_tools:
        tool_parts.append("可用：" + "、".join(f"`{t}`" for t in present_tools))
    if missing_tools:
        tool_parts.append("缺失：" + "、".join(f"`{t}`" for t in missing_tools))
    lines.append(f"- **常用工具**：{'；'.join(tool_parts)}")
    if pw_py:
        lines.append(f"- **Playwright Python**：`{pw_py}`")
    return "\n".join(lines)


def _compose_guide_with_local(base_text, local_text, heading="## 个人版工作守则（本机环境与个人配置）"):
    """Idempotently merge a local overlay block into base_text using LOCAL-OVERLAY markers."""
    stripped_base = _LOCAL_OVERLAY_BLOCK_RE.sub("\n\n", base_text or "").rstrip()
    cleaned_local = (local_text or "").strip()
    if cleaned_local.startswith(LOCAL_OVERLAY_START) and cleaned_local.endswith(LOCAL_OVERLAY_END):
        cleaned_local = cleaned_local[len(LOCAL_OVERLAY_START):-len(LOCAL_OVERLAY_END)].strip()
    if not cleaned_local:
        return stripped_base
    heading_text = (heading or "").strip()
    first_line = cleaned_local.splitlines()[0].strip()
    if _MARKDOWN_HEADING_RE.match(first_line) or not heading_text:
        body = cleaned_local
    else:
        body = f"{heading_text}\n\n{cleaned_local}"
    overlay_block = f"{LOCAL_OVERLAY_START}\n{body}\n{LOCAL_OVERLAY_END}"
    if not stripped_base:
        return overlay_block
    return f"{stripped_base}\n\n{overlay_block}"


def _codex_guide(path):
    """Both variants ship together. Only the mirrored active one identifies a kit."""
    variant = path.with_name("ASTRA-GUIDE-CODEX.md")
    with contextlib.suppress(OSError):
        return path == variant or (variant.is_file() and path.is_file() and path.read_bytes() == variant.read_bytes())
    return False


_KIT_CODEX = _codex_guide(GUIDE_BUNDLED)


def _guide_candidates():
    candidates = []
    env_guide = (os.environ.get("DOTBOT_GUIDE_PATH") or "").strip()
    if not env_guide and GUIDE_SRC == DATA / "astra-guide.md":
        override = (os.environ.get("DOTBOT_HARNESS") or "").strip().lower()
        if override in ("codex", "claude_code"):
            name = "CODEX" if override == "codex" else "CLAUDE"
            return [GUIDE_BUNDLED.with_name(f"ASTRA-GUIDE-{name}.md")]
        if _KIT_CODEX:
            return [GUIDE_BUNDLED]
        env_state = (os.environ.get("DOTWEB2PC_STATE_DIR") or os.environ.get("COSMOS_MCP_STATE_DIR") or "").strip()
        if env_state:
            candidates.append(Path(env_state).expanduser() / "ASTRA-GUIDE.md")
        candidates.append(HOME / ".cosmos-mcp" / "ASTRA-GUIDE.md")
    candidates.extend([GUIDE_SRC, GUIDE_SRC.parent / "ASTRA-GUIDE.md"])
    if GUIDE_SRC == DATA / "astra-guide.md" and GUIDE_BUNDLED not in candidates:
        candidates.append(GUIDE_BUNDLED)
    return candidates


def _host_name():
    override = (os.environ.get("DOTBOT_HARNESS") or "").strip().lower()
    if override in ("codex", "claude_code"):
        return "Codex" if override == "codex" else "Claude"
    if _KIT_CODEX:
        return "Codex"
    for path in _guide_candidates():
        if path == GUIDE_BUNDLED and path.name == "ASTRA-GUIDE.md":
            break  # already checked this kit at startup
        if path.is_file():
            return "Codex" if _codex_guide(path) else "Claude"
    return "Claude"


def astra_guide(workdir=None):
    for cand in _guide_candidates():
        with contextlib.suppress(OSError):
            if cand.is_file():
                text = cand.read_text(encoding="utf-8").strip()
                # Older/default guides are mirrored byte-for-byte by package sync.
                # Supply the lifecycle note at render time without modifying any
                # installed, customized or local overlay file.
                if "dotctl clean --all-closed --dry-run" not in text:
                    text += (
                        "\n\n## 任务临时目录\n\n"
                        "- 仅使用 `scratch/<project>-<TID>-R<n>-A<i>/`（简单/内联模式：`…-R<n>/A<i>/`）。"
                        "`dotctl close` 会立即清理该任务中核实已完成的临时文件；交付物不要只留在 scratch。"
                        "若仍需报告，提醒上游结单时用 `--keep-scratch`。人工预览用 "
                        "`dotctl clean --all-closed --dry-run`（默认保留最近 3 个符合条件的已结任务），Astra 不自行清理。"
                    )
                local_path = _find_guide_local_overlay(workdir)
                local_text = ""
                if local_path is not None:
                    with contextlib.suppress(OSError, UnicodeDecodeError):
                        local_text = local_path.read_text(encoding="utf-8")
                if local_text.strip():
                    text = _compose_guide_with_local(text, local_text)
                else:
                    text = _compose_guide_with_local(
                        text, _detect_local_env_summary(), heading="## 本机环境（自动探测）"
                    )
                skills = skill_index(workdir)
                if skills:
                    home = CODEX_DIR if _host_name() == "Codex" else CLAUDE_DIR
                    text += (
                        f"\n\n## 可用技能\n\n没有另注路径的在 {home / 'skills'}/<名称>/SKILL.md。"
                        "用得上就先完整读 SKILL.md 再动手。\n\n" + "\n".join(skills)
                    )
                return text
    return ""


def claude_slug(path):
    """Claude Code's per-project folder name: every character that is not an ASCII letter or digit becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def project_context(workdir):
    """Project instructions and the selected host's read-only memory index, if present."""
    wd = Path(workdir)
    docs, p = [], wd
    codex = _host_name() == "Codex"
    instructions = ("AGENTS.md", "CLAUDE.md") if codex else ("CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md")
    while True:
        for name in instructions:
            if (p / name).is_file():
                docs.append(str(p / name))
        if p == DOT_ROOT or p.parent == p or not in_dot_root(p.parent):
            break
        p = p.parent
    if wd != DOT_ROOT:  # sub-projects (e.g. app/AGENTS.md)
        with contextlib.suppress(OSError):
            for sub in sorted(wd.iterdir()):
                if sub.is_dir() and not sub.name.startswith(".") and sub.name not in ("node_modules", "build"):
                    for name in ("CLAUDE.md", "AGENTS.md"):
                        if (sub / name).is_file():
                            docs.append(str(sub / name))
    if codex:
        mem = CODEX_DIR / "memories/PROFILE.md"
        return docs, str(mem) if mem.is_file() and ".claude" not in mem.resolve().parts else None
    tops = [wd]
    with contextlib.suppress(Exception):
        out = subprocess.run(["git", "-C", str(wd), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            tops.append(Path(out.stdout.strip()))
    for top in tops:
        mem = CLAUDE_DIR / "projects" / claude_slug(top) / "memory/MEMORY.md"
        if mem.is_file():
            return docs, str(mem)
    return docs, None


MEMORY_INLINE_MAX = 8000


def memory_index(mem):
    """MEMORY.md (one line per memory) with each entry's file turned into an absolute path."""
    base = Path(mem).parent
    lines = []
    with contextlib.suppress(OSError, UnicodeDecodeError):
        for line in Path(mem).read_text().splitlines():
            if line.strip():
                lines.append(re.sub(r"\]\(([^)\s/]+\.md)\)", lambda m: f"]({base / m.group(1)})", line.strip()))
    out, size = [], 0
    for line in lines:
        if size + len(line) > MEMORY_INLINE_MAX:
            out.append(f"…（索引较长，后面 {len(lines) - len(out)} 条见 {mem}）")
            break
        out.append(line)
        size += len(line) + 1
    return out


def project_lines(workdir, inline_memory=False):
    docs, mem = project_context(workdir)
    L = []
    if docs:
        L.append(f"- 项目说明（动手前先读，照做）：{'、'.join(docs)}")
    if mem and inline_memory:
        idx = memory_index(mem)
        L.append(f"- {_host_name()} 的项目记忆索引（只读；每行一条，括号里是文件。和这一轮任务相关的条目，先读那个文件再动手；"
                 f"无关的不用读。索引本身在 {mem}）：")
        L += [f"  - {x.lstrip('- ').strip()}" for x in idx]
    elif mem:
        L.append(f"- {_host_name()} 的项目记忆（项目背景，按需读，只读）：{mem}")
    return L


def scratch_for(task, rnd, i=None):
    """The temp folder of one Astra (or of the whole round in simple / inline mode)."""
    name = f"{task['project']}-{task['tid']}-R{rnd['n']}" + (f"-A{i}" if i else "")
    return SCRATCH_DIR / name


def publish_guide(workdir=None):
    """Copy the guide where the Astras can read it (simple mode points to it); Dot-side edits get overwritten."""
    text = astra_guide(workdir)
    if not text:
        return False
    with contextlib.suppress(OSError):
        if not GUIDE_PUB.exists() or GUIDE_PUB.read_text() != text + "\n":
            GUIDE_PUB.parent.mkdir(parents=True, exist_ok=True)
            GUIDE_PUB.write_text(text + "\n")
        return True
    return False


_OLD_CODE = re.compile(r"^[ \t]*核对码[:：]?[ \t]*KD-[0-9A-F]{8}[ \t]*\n?", re.M | re.I)


def context_md(task, rnd, start):
    """What a round's Astras need besides their own task, most important first: Claude's progress summary, Claude's
    notes on the previous round, the original requirement, the previous round's request and results, and a one-line
    index of older rounds (their details stay in the context document)."""
    n = rnd["n"]
    # The previous round that actually ran: a refused or lost round (nothing done) is only listed among the older ones.
    prev = next((r for r in reversed(task["rounds"]) if r["n"] < n and not did_nothing(r)), None)
    L, sec = [], start

    def add(title, body):
        nonlocal sec
        sec += 1
        L.extend([f"## {sec}. {title}", ""] + body)

    summary = task.get("summary")
    if summary:
        add(f"当前进展（{_host_name()} 整理，{fmt_ts(summary['at'])}）", [nest(summary["text"], 3), ""])
    # Notes on the previous round that ran, plus notes left on later rounds that did nothing (a review sent with
    # --review right after a refused / lost round is recorded on that round).
    noted = [r for r in task["rounds"] if r["n"] < n and r.get("notes")
             and (r is prev or (did_nothing(r) and (prev is None or r["n"] > prev["n"])))]
    if noted:
        body = []
        for r in noted:
            for note in r["notes"]:
                where = "" if r is prev else f"，记在没跑成的第 {r['n']} 轮"
                body += [f"### {note['title']}（{fmt_ts(note['at'])}{where}）", "", nest(note["text"], 4), ""]
        which = f"第 {prev['n']} 轮" if prev else "之前轮次"
        add(f"{_host_name()} 对{which}的核查和审核意见（这一轮要解决的问题以这里为准）", body)
    if task.get("goal"):
        add("原始要求", [nest(task["goal"], 3), ""])
    elif n >= 3:
        add("原始要求（第 1 轮的要求）", request_md(task["rounds"][0], "###"))
    if prev:
        body = ["### 要求", ""] + request_md(prev, "####")
        msgs = [m for m in prev.get("messages", []) if not m.get("self")]
        if msgs:
            body += ["### 结果（Dot / Astra 原文）", ""]
            for k, m in enumerate(msgs, 1):  # old check codes would only confuse this round's Astras
                body += [f"#### Dot 消息 {k}", "", nest(_OLD_CODE.sub("", m["text"]), 5), ""]
        else:
            body += [f"（这一轮没有收到结果：{prev.get('status_text') or '未知'}）", ""]
        add(f"第 {prev['n']} 轮的要求和结果原文", body)
    older = [r for r in task["rounds"] if r["n"] < n and r is not prev]
    if older:
        body = []
        for r in older:
            tasks = r.get("tasks") or []
            gist = ("；".join(f"Astra {i}：{first_line(t, 30)}" for i, t in enumerate(tasks, 1)) if tasks
                    else first_line(r["request"]))
            line = f"- 第 {r['n']} 轮（{fmt_ts(r.get('sent_at'))}，{r.get('status_text') or '?'}）：{gist}"
            if r.get("notes"):
                line += f"。{_host_name()}：{first_line(r['notes'][-1]['text'], 50)}"
            body.append(line)
        body += ["", f"这些轮次的完整要求、结果和审核意见在历史记录文档 {task['doc']} 里，需要时再读。", ""]
        add("更早的轮次（只列摘要）", body)
    return L


def render_brief(task, rnd, a):
    i, n, N, tid = a["i"], rnd["n"], rnd["count"], task["tid"]
    tasks = rnd.get("tasks") or []
    comp = rnd.get("companion")
    if N == 1:
        who = "这一轮只有你一个 Astra"
    elif comp == i:
        who = "这一轮的只读陪同 Astra（干活的是 Astra 1）"
    elif comp:
        who = f"这一轮干活的 Astra（另有一个只读陪同 Astra {comp}，不用管它）"
    elif tasks:
        who = f"共 {N} 个 Astra 并行，每个负责一个子任务"
    else:
        who = f"共 {N} 个 Astra 各自独立完成同一个任务，不要互相参考"
    L = [f"# 任务书：{tid} 第 {n} 轮 · Astra {i}（共 {N} 个）", "",
         f"> 这份任务书由 {_host_name()} 这边的 dotctl 生成，只读，不要修改。这一轮需要的信息都在这里，已经按重要程度排好顺序：从头到尾读完再动手。",
         f"> 汇报的第一行写「【任务 {tid}-R{n} · Astra {i}】」，第二行写「核对码：」加本任务书最后一行给出的核对码。读到最后一行才算读完。"
         "结果要分几条消息发时，每一条的第一行都写这个标签。", "",
         f"- 任务号：{tid}（项目 {task['project']}），第 {n} 轮",
         f"- 你是 Astra {i}，{who}",
         f"- 工作目录：{task['workdir']}",
         f"- 你的临时目录：{scratch_for(task, rnd, i)}/（临时脚本、截图、日志、长结果都放这里，没有就新建；不要写到别的 Astra 的目录里）",
         f"- 完整历史记录：{task['doc']}（一般不用读；只有要查更早某一轮的原文时才读，只读不改）"]
    L += [f"- {x}" for x in peer_lines(task, rnd)]
    L += project_lines(task["workdir"], inline_memory=True) + [""]
    guide = astra_guide(task["workdir"])
    if guide:  # the guide's own title is dropped; its sections become ### under section 0
        body = re.sub(r"\A#\s+[^\n]*\n+", "", guide)
        L += ["## 0. 工作守则（每轮都一样，先读一遍；和本任务书冲突时以本任务书为准）", "", nest(body, 3), ""]
    L += [f"## 1. 你这一轮的任务（Astra {i}）", "", nest(astra_task(rnd, i), 3), ""]
    sec = 1
    if comp == i:
        sec += 1
        L += [f"## {sec}. Astra 1 的任务（原文，只供你独立思考，不要替它做）", "", nest(astra_task(rnd, 1), 3), ""]
    if tasks and rnd["request"].strip():
        sec += 1
        L += [f"## {sec}. 本轮共同要求（所有 Astra 都要遵守）", "", nest(rnd["request"], 3), ""]
    if tasks and N > 1 and comp != i:
        sec += 1
        L += ([f"## {sec}. 其他 Astra 的分工（只供了解，不要替它们做）", ""]
              + [f"- Astra {j}：{first_line(t)}" for j, t in enumerate(tasks, 1) if j != i] + [""])
    L += context_md(task, rnd, sec)
    L += ["---", "", f"读到这里，说明你已经读完整份任务书。核对码：{a['code']}"]
    return "\n".join(L).rstrip() + "\n"


def render_doc(task, upto=None, for_message=False):
    rounds = [r for r in task["rounds"] if upto is None or r["n"] <= upto]
    L = []
    if not for_message:
        L += [f"# Dot 任务 {task['tid']}（{task['project']}）" + (f"：{task['title']}" if task.get("title") else ""), "",
              f"> 本文档由 {_host_name()} 这边的 dotctl 根据任务记录自动生成，每次有新进展都会整篇重写。它记录这个任务的原始要求、"
              f"每一轮发给 Dot 的要求、Dot / Astra 的结果，以及 {_host_name()} 的核查和审核意见。Astra 只读，不要修改它。"
              f"每一轮发给每个 Astra 的任务书在 {BRIEF_DIR} 里（文件名带任务号、轮次和 Astra 编号）。", "",
              f"- 任务编号：{task['tid']}",
              f"- 工作目录：{task['workdir']}" + ("" if in_dot_root(task["workdir"]) else f"（不在 {_mcp_name()} 开放目录内，Astra 访问不到）"),
              f"- 创建时间：{fmt_ts(task['created_at'])}",
              f"- 最近更新：{fmt_ts(task['updated_at'])}",
              f"- 当前状态：{task_state(task)}",
              f"- 本文档：{task['doc']}", ""]
    summary = task.get("summary")
    if summary:
        L += [f"## 当前进展（{_host_name()} 整理，{fmt_ts(summary['at'])}）", "", nest(summary["text"], 3), ""]
    L += ["## 原始要求", "", nest(task.get("goal"), 3) or "（没有单独写，见第 1 轮的要求。）", ""]
    paths = mentioned_paths(task, rounds)
    if paths:
        L += ["## 涉及的文件和目录（从各轮内容中自动提取，未逐一核实）", ""] + [f"- {p}" for p in paths] + [""]
    for r in rounds:
        L += [f"## 第 {r['n']} 轮", ""]
        if r.get("finished") and r.get("sent_at"):
            when = (f"发出 {fmt_ts(r['sent_at'])}，结束 {fmt_ts(r.get('finished_at'))}"
                    f"（用时 {fmt_dur((r.get('finished_at') or r['sent_at']) - r['sent_at'])}），{r.get('status_text', '')}")
        elif r.get("finished"):
            when = f"结束 {fmt_ts(r.get('finished_at'))}，{r.get('status_text', '')}"
        elif not r.get("sent_at"):
            when = "正在发送"
        else:
            when = f"发出 {fmt_ts(r['sent_at'])}，进行中"
        L.append(f"- {when}")
        if r.get("account_label") or r.get("account_id"):
            alabel = r.get("account_label") or r.get("account_id")
            aid_part = f"，{r['account_id']}" if r.get("account_id") and r.get("account_label") else ""
            if str(r.get("driver") or "").lower() == "api":
                room_part = f"，room {r['room_id']}" if r.get("room_id") else ""
                L.append(f"- 账号：{alabel}（API 直连{room_part}{aid_part}）")
            else:
                L.append(f"- 账号：{alabel}（端口 {round_port(r)}{aid_part}）")
        if r.get("count"):
            L.append(f"- 派出 {r['count']} 个 {r.get('model') or LEGACY_MODEL}（思考强度 {r.get('effort') or 'Ultra'}）"
                     + {"brief": "，每个读自己的任务书", "inline": "，任务说明直接贴在消息里"}.get(r.get("mode"), ""))
        if r.get("fresh"):
            L.append("- 这一轮要求全部新开 Astra（不接续之前的 Astra）")
        if r.get("companion"):
            L.append(f"- Astra {r['companion']} 是 dotctl 自动加的只读陪同（Dot 不单独启动 1 个新 Astra），结果只作参考")
        if r.get("retry_of"):
            L.append(f"- 这一轮是第 {r['retry_of']} 轮的重发")
        if r.get("readonly"):
            L.append("- 这一轮登记为只读（不改工作目录里的文件）")
        if r.get("peers"):
            L.append("- 发出时同一项目里还有任务在进行：" + "、".join(f"{p['tid']}-R{p['n']}" for p in r["peers"]))
        for a in r.get("astras") or []:
            L.append(f"- Astra {a['i']} 的任务书：{a['brief']}")
        if r.get("checks"):
            L.append("- 核对码回报：" + checks_text(r["checks"]))
        L += ["", f"### 要求（{_host_name()} → Dot）", ""] + request_md(r, "####")
        msgs = [m for m in r.get("messages", []) if not m.get("self")]
        if msgs:
            L += ["### 结果（Dot / Astra 原文）", ""]
            for k, m in enumerate(msgs, 1):
                L += [f"#### Dot 消息 {k}" + (f"（{m['time']}）" if m.get("time") else "")
                      + ("（没带任务标签，按位置推断属于本任务）" if m.get("inferred") else ""), "", nest(m["text"], 5), ""]
        elif r.get("sent_at") and not r.get("finished"):
            L += ["### 结果", "", "（还在进行中）", ""]
        for note in r.get("notes", []):
            L += [f"### {note['title']}（{fmt_ts(note['at'])}）", "", nest(note["text"], 4), ""]
    if not for_message and _is_task_closed(task):
        c = task["closed"] if isinstance(task["closed"], dict) else {}
        stamp = fmt_ts(c.get("at", task.get("updated_at")))
        L += ["## 任务结束", "", stamp + (f"：{c['message']}" if c.get("message") else ""), ""]
    return "\n".join(L).rstrip() + "\n"


def same_project(a, b):
    """Whether two task records work on the same project: same project name (two tasks started from the Developer root
    are both "Developer" and so count as one project: they may touch anything), or one work dir inside the other
    (the Developer root is not "inside" every project)."""
    if (a.get("project") or "").lower() == (b.get("project") or "").lower():
        return True
    wa, wb = (a.get("workdir") or "").rstrip("/"), (b.get("workdir") or "").rstrip("/")
    if not wa or not wb or str(DOT_ROOT) in (wa, wb):
        return False
    return wa == wb or wa.startswith(wb + "/") or wb.startswith(wa + "/")


def active_peers(task, active):
    """Running rounds of other tasks in the same project: [{tid, n, title, readonly}]."""
    out = []
    for x in active:
        if x.get("tid") == task.get("tid"):
            continue
        other = load_json(task_path(x.get("tid", ""))) or {}
        if not other.get("rounds") or not same_project(other, task):
            continue
        r = next((r for r in other["rounds"] if r.get("n") == x.get("round")), {})
        out.append({"tid": other["tid"], "n": x.get("round"), "title": other.get("title") or "",
                    "readonly": bool(r.get("readonly"))})
    return out


def recent_peers(task, active):
    """Same-project rounds of other tasks (across ALL accounts) that ended quiet / abandoned less than RECENT_ENDED
    ago and may change files: their Astras may still be at work. Named in the notice; they do not hold a new round back."""
    live = {(x.get("tid"), x.get("round")) for x in active}
    out = []
    for tid, n in other_rounds(task.get("tid"), None, all_accounts=True):
        if tid == task.get("tid") or (tid, n) in live:
            continue
        other = load_json(task_path(tid)) or {}
        r = next((r for r in other.get("rounds") or [] if r.get("n") == n), {})
        if r.get("finished") and not r.get("readonly") and other.get("rounds") and same_project(other, task):
            out.append({"tid": tid, "n": n, "title": other.get("title") or "", "readonly": False, "ended": True})
    return out


def peer_lines(task, rnd):
    """Notices for the Astras: this round is read-only, and / or other tasks are working in the same project."""
    L = []
    if rnd.get("readonly"):
        L.append(f"本轮登记为只读：不要修改工作目录 {task['workdir']} 里的文件；临时脚本、截图和报告放到你的临时目录里。")
    peers = rnd.get("peers") or []
    writers = [p for p in peers if not p.get("readonly")]
    names = lambda ps: "、".join(f"{p['tid']}-R{p['n']}" + (f"（{p['title']}）" if p.get("title") else "") for p in ps)
    if peers and not rnd.get("readonly"):
        L.append(f"并发提醒：同一项目里任务 {names(peers)} 也在同时进行。只改你任务范围内的文件；动手前和交付前用 "
                 "git status / git diff 分清哪些改动不是你的，不要回滚、覆盖或重新格式化它们；你要改的文件如果正被别人改，"
                 "先停下，在汇报里写明。")
    elif writers:
        L.append(f"并发提醒：同一项目里任务 {names(writers)} 正在改文件，你读到的代码可能正在变化；"
                 "发现文件在你读的过程中变了，在汇报里写明你依据的是哪一版。")
    return L


def build_message(task, rnd):
    """The chat message for one round (without the footer, see full_message)."""
    tid, n, N, mode = task["tid"], rnd["n"], rnd["count"], rnd["mode"]
    tasks = rnd.get("tasks") or []
    if rnd.get("retry_of"):
        head = f"【任务 {tid} · 第 {n} 轮】这一轮重新派发第 {rnd['retry_of']} 轮的任务。"
    else:
        head = f"【任务 {tid} · 第 {n} 轮】" + (f"这是任务 {tid} 的继续，新派出的 Astra 看不到之前的过程。" if n > 1 else "")
    ask = f"请你发 {N} 个 {rnd.get('model') or LEGACY_MODEL} 子代理（思考强度 {rnd['effort']}）"
    if rnd.get("fresh"):
        ask += "，全部新开，不要让之前轮次的任何 Astra 接续"
    how = "" if N == 1 else ("，每个 Astra 负责一个子任务" if tasks else "，各自独立完成同一个任务，不要互相参考")
    notes = peer_lines(task, rnd)
    if mode == "simple":
        guide = (f"\n\n每个 Astra 动手前先用 {MCP_MENTION} 读一遍工作守则 {GUIDE_PUB}（只读），按守则工作和汇报。"
                 if rnd.get("guide") else "")
        extra = project_lines(task["workdir"])
        if guide and extra:
            guide += "\n" + "\n".join(x.lstrip("- ") for x in extra)
        guide += f"\n临时文件（脚本、截图、日志、长结果）放到 {scratch_for(task, rnd)}/ 下，每个 Astra 用自己的子目录 A<编号>/。"
        if notes:
            guide += "\n\n" + "\n".join(notes)
        if rnd.get("companion"):
            return f"{head}{ask}。{COMPANION_SIMPLE}\n\n{rnd['request'].strip()}{guide}"
        return f"{head}{ask}：\n\n{rnd['request'].strip()}{guide}"
    if mode == "inline":
        L = [f"{head}{ask}{how}。这一轮不读任务书，完整的任务说明直接贴在下面，请原样转给每个 Astra。", ""]
        if notes:
            L += notes + [""]
        L += [f"临时文件放到 {scratch_for(task, rnd)}/ 下，每个 Astra 用自己的子目录 A<编号>/。", ""]
        if tasks:
            for i, t in enumerate(tasks, 1):
                L += [f"【Astra {i} 的任务】", t.strip(), ""]
            if rnd["request"].strip():
                L += ["【本轮共同要求】", rnd["request"].strip(), ""]
        else:
            L += ["【任务】", rnd["request"].strip(), ""]
        return "\n".join(L + context_md(task, rnd, 0)).rstrip()
    L = [f"{head}{ask}{how}。",
         "每个 Astra 的完整任务写在它自己的任务书里。请把下面对应的那一行原样转给它，不要改写、不要概括；"
         f"让它先用 {MCP_MENTION} 从头到尾读完任务书，再按任务书工作：", ""]
    tag = f"{tid}-R{n}"
    for a in rnd["astras"]:
        L.append(f"Astra {a['i']}：请先用 {MCP_MENTION} 完整读取任务书 {a['brief']}，按里面的要求完成；"
                 f"汇报第一行写【任务 {tag} · Astra {a['i']}】，第二行写出任务书最后一行的核对码。")
    L += ["", f"任务书只读，不要修改。读不到任务书时，直接回复「{BRIEF_FAIL}」和原因，不要凭猜测继续。"
          "核对码必须由各个 Astra 自己从任务书里读出来，Dot 不要代填。", dotweb2pc_line()]
    return "\n".join(L)


def round_tag(rnd):
    m = re.search(r"DOT-DONE-(T[0-9A-F]{6}-R\d+)", rnd.get("sentinel") or "", re.I)
    return m.group(1).upper() if m else f"R{rnd.get('n', 1)}"


def full_message(rnd):
    tag = round_tag(rnd)
    per_astra = (PER_ASTRA_BRIEF if rnd.get("astras") else PER_ASTRA_PLAIN).format(tag=tag)
    return sanitize(rnd["sent"].strip("\n")) + "\n\n" + FOOTER.format(
        per_astra=per_astra, tag=tag, sentinel=rnd["sentinel"]
    )


def make_round(task, spec):
    """Append round n to `task` (in memory only) and build its chat message."""
    n = len(task["rounds"]) + 1
    tasks = [t.strip("\n") for t in spec["tasks"]]
    request, count = spec["request"].strip("\n"), spec["count"]
    if spec.get("mode"):  # retry: same mode as the round it repeats
        mode = spec["mode"]
    elif spec["inline"]:
        mode = "inline"
    elif tasks or task.get("goal") or n > 1:
        mode = "brief"
    else:
        mode = "simple"
    companion = None
    if count == 1 and not spec.get("solo") and (spec.get("fresh") or not continuable(task, n)):
        companion, count = 2, 2
        if mode != "simple":
            if not tasks:  # the request was the one Astra's task
                tasks, request = [request], ""
            tasks.append(COMPANION_TASK)
    cur_driver = current_driver()
    cur_room_id = (POOL_ROOM_ID or ROOM_ID or "").strip() or None
    cur_dot_url = (
        f"{API_BASE_ORIGIN}/dots/room/{cur_room_id}"
        if cur_driver == "api" and cur_room_id
        else (POOL_DOT_URL or (load_json(CONF, {}) or {}).get("dot_url") or None)
    )
    rnd = {"n": n, "sentinel": f"DOT-DONE-{task['tid']}-R{n}", "request": request,
           "tasks": tasks, "count": count, "model": spec["model"], "effort": spec["effort"], "mode": mode,
           "inline": mode == "inline", "status": "sending", "finished": False, "notes": [], "messages": [],
           "account_id": current_account_id() or POOL_ACCOUNT_ID or ACCOUNT_ID or None,
           "account_label": current_account_label() or None,
           "driver": cur_driver,
           "room_id": cur_room_id,
           "room_auto": cur_driver == "api" and not _explicit_api_room(),
           "room_explicit": cur_driver == "api" and _explicit_api_room(),
           "port": PORT,
           "dot_url": cur_dot_url}
    if companion:
        rnd["companion"] = companion
    if spec.get("fresh"):
        rnd["fresh"] = True
    if mode == "simple" and spec.get("guide"):
        rnd["guide"] = True
    if spec.get("retry_of"):
        rnd["retry_of"] = spec["retry_of"]
    for key in ("readonly", "overlap_ok"):
        if spec.get(key):
            rnd[key] = True
    if spec.get("peers"):
        rnd["peers"] = spec["peers"]
    if mode == "brief":
        rnd["astras"] = [{"i": i, "brief": str(BRIEF_DIR / f"{task['project']}-{task['tid']}-R{n}-A{i}.md"),
                          "code": "KD-" + secrets.token_hex(4).upper()} for i in range(1, count + 1)]
    rnd["scratch_root"] = str(SCRATCH_DIR.absolute())
    task["rounds"].append(rnd)
    rnd["sent"] = build_message(task, rnd)
    return rnd


def sentinel_re(sentinel):
    return re.compile(re.escape(sentinel) + r"(?!\d)")  # R1 must not match R10


# ---------------------------------------------------------------- BiDi

class Bidi:
    def __init__(self, port=None):
        self.port = PORT if port is None else int(port)
        self.ws_url = WS_URL if port is None else f"ws://127.0.0.1:{self.port}/session"
        self.n, self.ws = 0, None

    async def __aenter__(self):
        try:
            import websockets
        except ImportError as exc:
            raise SystemExit("missing dependency: websockets (install it in dotctl's venv: pip install websockets)") from exc
        open_ok = port_open() if self.port == PORT else port_open(self.port)
        if not open_ok:
            raise SystemExit(f"dotbot Firefox is not running (127.0.0.1:{self.port} closed). Run: dotctl launch")
        self.ws = await websockets.connect(self.ws_url, max_size=64 * 1024 * 1024)
        await self.call("session.new", {"capabilities": {}})
        return self

    async def __aexit__(self, *exc):
        with contextlib.suppress(Exception):
            await self.call("session.end", {}, timeout=5)
        with contextlib.suppress(Exception):
            await self.ws.close()

    async def call(self, method, params, timeout=60):
        self.n += 1
        my_id = self.n
        await self.ws.send(json.dumps({"id": my_id, "method": method, "params": params}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), timeout))
            if msg.get("id") == my_id:
                if msg.get("type") == "error":
                    raise RuntimeError(f"{method}: {msg.get('error')}: {msg.get('message')}")
                return msg["result"]

    async def fn(self, ctx, decl, *args, timeout=60):
        """Call a JS function declaration with string/number/bool args; returns its JSON-decoded result."""
        def ser(v):
            if isinstance(v, bool):
                return {"type": "boolean", "value": v}
            if isinstance(v, (int, float)):
                return {"type": "number", "value": v}
            return {"type": "string", "value": str(v)}
        r = await self.call("script.callFunction", {
            "functionDeclaration": f"async (...a) => JSON.stringify(await ({decl})(...a))",
            "arguments": [ser(a) for a in args], "target": {"context": ctx}, "awaitPromise": True,
        }, timeout=timeout)
        if r.get("type") == "exception":
            raise RuntimeError("JS exception: " + json.dumps(r.get("exceptionDetails", {}), ensure_ascii=False)[:600])
        val = r["result"].get("value")
        return json.loads(val) if isinstance(val, str) else val

    async def keys(self, ctx, seq):
        await self.call("input.performActions", {"context": ctx, "actions": [{"type": "key", "id": "kbd", "actions": seq}]})
        await self.call("input.releaseActions", {"context": ctx})

    async def shift_enter(self, ctx):
        await self.keys(ctx, [{"type": "keyDown", "value": ""}, {"type": "keyDown", "value": ""},
                              {"type": "keyUp", "value": ""}, {"type": "keyUp", "value": ""}])

    async def enter(self, ctx):
        await self.keys(ctx, [{"type": "keyDown", "value": ""}, {"type": "keyUp", "value": ""}])


_APPLESCRIPT_LIST_TABS = """
on run argv
    tell application "Safari"
        if not running then
            return ""
        end if
        set outLines to {}
        set winCount to count of windows
        repeat with wi from 1 to winCount
            set w to window wi
            try
                set tabCount to count of tabs of w
                repeat with ti from 1 to tabCount
                    set t to tab ti of w
                    set u to ""
                    try
                        set u to URL of t
                    end try
                    if u is missing value then set u to ""
                    set end of outLines to (wi as text) & (ASCII character 9) & (ti as text) & (ASCII character 9) & u
                end repeat
            end try
        end repeat
        set AppleScript's text item delimiters to linefeed
        return outLines as text
    end tell
end run
""".strip()

_APPLESCRIPT_DO_JS = """
on run argv
    set targetUrl to item 1 of argv
    set targetKey to item 2 of argv
    set jsCode to item 3 of argv
    tell application "Safari"
        set fallbackTab to missing value
        set winCount to count of windows
        repeat with wi from 1 to winCount
            set w to window wi
            try
                set tabCount to count of tabs of w
                repeat with ti from 1 to tabCount
                    set t to tab ti of w
                    set u to ""
                    try
                        set u to URL of t
                    end try
                    if u is not missing value then
                        if u is targetUrl then
                            set res to do JavaScript jsCode in t
                            if res is missing value then return ""
                            return res as text
                        end if
                        if fallbackTab is missing value and targetKey is not "" and ((u ends with targetKey) or (u contains (targetKey & "/")) or (u contains (targetKey & "?")) or (u contains (targetKey & "#"))) then
                            set fallbackTab to t
                        end if
                    end if
                end repeat
            end try
        end repeat
        if fallbackTab is not missing value then
            set res to do JavaScript jsCode in fallbackTab
            if res is missing value then return ""
            return res as text
        end if
    end tell
    error "DOT_TAB_NOT_FOUND" number -9001
end run
""".strip()

_APPLESCRIPT_NAVIGATE = """
on run argv
    set targetUrl to item 1 of argv
    set targetKey to item 2 of argv
    set nextUrl to item 3 of argv
    tell application "Safari"
        set fallbackTab to missing value
        set winCount to count of windows
        repeat with wi from 1 to winCount
            set w to window wi
            try
                set tabCount to count of tabs of w
                repeat with ti from 1 to tabCount
                    set t to tab ti of w
                    set u to ""
                    try
                        set u to URL of t
                    end try
                    if u is not missing value then
                        if u is targetUrl then
                            set URL of t to nextUrl
                            return "ok"
                        end if
                        if fallbackTab is missing value and targetKey is not "" and ((u ends with targetKey) or (u contains (targetKey & "/")) or (u contains (targetKey & "?")) or (u contains (targetKey & "#"))) then
                            set fallbackTab to t
                        end if
                    end if
                end repeat
            end try
        end repeat
        if fallbackTab is not missing value then
            set URL of fallbackTab to nextUrl
            return "ok"
        end if
    end tell
    error "DOT_TAB_NOT_FOUND" number -9001
end run
""".strip()

JS_SAFARI_SHIFT_ENTER = r"""() => {
  const ed = document.querySelector('[data-role=composer] .ProseMirror');
  if (!ed) return false;
  ed.focus();
  const ev = new KeyboardEvent('keydown', {
    key: 'Enter', code: 'Enter', keyCode: 13, which: 13,
    shiftKey: true, bubbles: true, cancelable: true
  });
  const notCancelled = ed.dispatchEvent(ev);
  if (notCancelled) {
    if (!document.execCommand('insertLineBreak')) {
      document.execCommand('insertText', false, '\n');
    }
  }
  return true;
}"""

JS_SAFARI_ENTER_FALLBACK = r"""() => {
  const ed = document.querySelector('[data-role=composer] .ProseMirror');
  if (!ed) return false;
  ed.focus();
  for (const type of ['keydown', 'keypress', 'keyup']) {
    ed.dispatchEvent(new KeyboardEvent(type, {
      key: 'Enter', code: 'Enter', keyCode: 13, which: 13,
      bubbles: true, cancelable: true
    }));
  }
  return true;
}"""


def _dot_url_key(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    path = (parsed.path or "").rstrip("/")
    idx = path.find("/dots/")
    if idx < 0:
        return ""
    return path[idx:]


def _urls_match_dot(tab_url: str, target_url: str) -> bool:
    k1 = _dot_url_key(tab_url)
    k2 = _dot_url_key(target_url)
    return bool(k1 and k2 and k1 == k2)


def _map_safari_osascript_error(err_text: str, returncode: int, ssh_host: str) -> Exception:
    brief = " ".join((err_text or "").strip().split())[:260]
    low = brief.lower()
    if (
        "-1743" in low
        or "not authorized to send apple events" in low
        or "not permitted to send apple events" in low
        or "不允许发送 apple 事件" in low
    ):
        return NeedHuman(
            "未授权控制 Safari（osascript 错误 -1743）。"
            "请到 macOS「系统设置 → 隐私与安全性 → 自动化」中允许当前终端/Python 控制 Safari 后重试。"
        )
    if (
        "allow javascript from apple events" in low
        or "javascript through applescript" in low
        or "smart search field" in low
        or "允许来自 apple 事件的 javascript" in low
        or ("developer menu" in low and "javascript" in low)
    ):
        return NeedHuman(
            "Safari 尚未开启「允许来自 Apple 事件的 JavaScript」。"
            "请在 Safari「设置 → 高级」勾选「显示网页开发者功能」，并在菜单栏「开发」勾选「允许来自 Apple 事件的 JavaScript」。"
        )
    if "dot_tab_not_found" in low:
        return NeedHuman(
            "在 Safari 中未找到对应的 Dot 标签页。请在对应描述文件窗口中打开 ChatGPT Dot 页面（https://chatgpt.com/dots/...）后重试。"
        )
    ssh_markers = (
        "permission denied",
        "connection refused",
        "could not resolve hostname",
        "operation timed out",
        "connection timed out",
        "host key verification failed",
        "connection closed",
        "no route to host",
        "ssh:",
    )
    if ssh_host and (returncode == 255 or any(m in low for m in ssh_markers)):
        return NeedHuman(
            f"通过 SSH 连接宿主机（DOTBOT_SAFARI_SSH={ssh_host}）失败：{brief or f'exit {returncode}'}。"
            "请检查 DOTBOT_SAFARI_SSH 主机名、网络连通性与免密 SSH 登录配置。"
        )
    return RuntimeError(f"Safari osascript failed (exit {returncode}): {brief or 'unknown error'}")


class SafariAppleScript:
    """Drive an already-open macOS Safari Dot tab via AppleScript `do JavaScript`."""

    def __init__(self, ssh_host: str | None = None, poll_interval: float = 0.15):
        env_ssh = (os.environ.get("DOTBOT_SAFARI_SSH") or "").strip()
        self.ssh_host = (ssh_host if ssh_host is not None else (env_ssh or SAFARI_SSH)).strip()
        self.poll_interval = max(0.02, float(poll_interval))
        self._ctx_urls: dict[str, str] = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _build_cmd(self, argv: list[str]) -> list[str]:
        if self.ssh_host:
            return [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                self.ssh_host,
                "osascript",
                "-",
                *[shlex.quote(str(a)) for a in argv],
            ]
        return ["osascript", "-", *[str(a) for a in argv]]

    async def _run_osascript(self, script: str, argv: list[str], timeout: float = 60) -> str:
        cmd = self._build_cmd(argv)
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                cmd,
                input=script,
                capture_output=True,
                text=True,
                timeout=max(5.0, float(timeout)),
            )
        except FileNotFoundError as exc:
            if self.ssh_host:
                raise NeedHuman("本机未找到 ssh 命令，无法通过 DOTBOT_SAFARI_SSH 连接宿主机 Safari。") from exc
            raise NeedHuman(
                "本机未找到 osascript（Safari 驱动需要 macOS 环境；如在 Linux 虚拟机运行，"
                "请设置环境变量 DOTBOT_SAFARI_SSH=<mac主机> 远程调用宿主机 Safari）。"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise asyncio.TimeoutError(f"Safari osascript timed out after {timeout}s") from exc
        if proc.returncode != 0:
            raise _map_safari_osascript_error(proc.stderr or proc.stdout or "", proc.returncode, self.ssh_host)
        return (proc.stdout or "").rstrip("\r\n")

    def _resolve_target(self, ctx: str) -> tuple[str, str]:
        url = self._ctx_urls.get(ctx, ctx)
        return url, _dot_url_key(url)

    async def call(self, method, params, timeout=60):
        if method == "browsingContext.getTree":
            raw = await self._run_osascript(_APPLESCRIPT_LIST_TABS, [], timeout=timeout)
            contexts = []
            seen: set[str] = set()
            for line in raw.splitlines():
                parts = line.split("\t", 2)
                if len(parts) < 3:
                    continue
                url = parts[2].strip()
                if "/dots/" not in url:
                    continue
                ctx_id = url
                if ctx_id in seen:
                    continue
                seen.add(ctx_id)
                self._ctx_urls[ctx_id] = url
                contexts.append({"context": ctx_id, "url": url})
            return {"contexts": contexts}

        if method == "browsingContext.navigate":
            ctx = str((params or {}).get("context") or "")
            next_url = str((params or {}).get("url") or "")
            if not next_url:
                raise RuntimeError("browsingContext.navigate: missing url")
            target_url, target_key = self._resolve_target(ctx)
            await self._run_osascript(_APPLESCRIPT_NAVIGATE, [target_url, target_key, next_url], timeout=timeout)
            self._ctx_urls[ctx] = next_url
            return {"navigation": "ok"}

        if method == "browser.close":
            return {}

        raise RuntimeError(f"SafariAppleScript does not support method: {method}")

    async def fn(self, ctx, decl, *args, timeout=60):
        target_url, target_key = self._resolve_target(ctx)
        rid = "r_" + secrets.token_hex(8)
        args_json = json.dumps(list(args), ensure_ascii=False)
        rid_json = json.dumps(rid)
        kickoff_js = (
            "(() => {"
            "window.__dotweb2pc_r = window.__dotweb2pc_r || {};"
            f"const __id = {rid_json};"
            "try {"
            f"const __out = ({decl})(...({args_json}));"
            "if (__out && typeof __out.then === 'function') {"
            "window.__dotweb2pc_r[__id] = {done: false};"
            "__out.then("
            "(v) => { window.__dotweb2pc_r[__id] = {done: true, ok: true, value: v === undefined ? null : v}; },"
            "(e) => { window.__dotweb2pc_r[__id] = {done: true, ok: false, error: String(e && (e.stack || e.message) || e)}; }"
            ");"
            "return JSON.stringify({status: 'pending', id: __id});"
            "}"
            "return JSON.stringify({status: 'done', ok: true, value: __out === undefined ? null : __out});"
            "} catch (e) {"
            "return JSON.stringify({status: 'done', ok: false, error: String(e && (e.stack || e.message) || e)});"
            "}"
            "})()"
        )

        deadline = time.monotonic() + max(1.0, float(timeout))
        raw = await self._run_osascript(_APPLESCRIPT_DO_JS, [target_url, target_key, kickoff_js], timeout=timeout)
        res = json.loads(raw) if raw else {}
        if res.get("status") == "done":
            if not res.get("ok"):
                raise RuntimeError("JS exception: " + str(res.get("error") or "")[:600])
            return res.get("value")

        poll_js = (
            "(() => {"
            "const __box = window.__dotweb2pc_r;"
            f"const __id = {rid_json};"
            "if (!__box || !__box[__id]) return JSON.stringify({status: 'missing'});"
            "const __entry = __box[__id];"
            "if (!__entry.done) return JSON.stringify({status: 'pending'});"
            "delete __box[__id];"
            "return JSON.stringify({status: 'done', ok: !!__entry.ok, value: __entry.value, error: __entry.error || ''});"
            "})()"
        )
        while time.monotonic() < deadline:
            await asyncio.sleep(self.poll_interval)
            rem = max(1.0, deadline - time.monotonic())
            raw = await self._run_osascript(_APPLESCRIPT_DO_JS, [target_url, target_key, poll_js], timeout=rem)
            res = json.loads(raw) if raw else {}
            st = res.get("status")
            if st == "done":
                if not res.get("ok"):
                    raise RuntimeError("JS exception: " + str(res.get("error") or "")[:600])
                return res.get("value")
            if st == "missing":
                raise RuntimeError("Safari async JS result disappeared (page navigated or reloaded)")

        cleanup_js = f"(() => {{ if (window.__dotweb2pc_r) delete window.__dotweb2pc_r[{rid_json}]; return ''; }})()"
        with contextlib.suppress(Exception):
            await self._run_osascript(_APPLESCRIPT_DO_JS, [target_url, target_key, cleanup_js], timeout=5)
        raise asyncio.TimeoutError(f"Safari JS async call timed out after {timeout}s")

    async def shift_enter(self, ctx):
        await self.fn(ctx, JS_SAFARI_SHIFT_ENTER)

    async def enter(self, ctx):
        clicked = await self.fn(ctx, JS_CLICK_SEND)
        if not clicked:
            await self.fn(ctx, JS_SAFARI_ENTER_FALLBACK)


# ---------------------------------------------------------------- Direct API driver

_API_AUTH_MISSING_MSG = (
    "ChatGPT API 凭据缺失或已过期，请在 DotWeb2PC Studio「多号池」或通过 `dotctl pool import` "
    "重新导入 https://chatgpt.com/api/auth/session 的 JSON（不要自动重试）"
)
_API_CF_FORBIDDEN_MSG = (
    "ChatGPT API 返回 HTTP 403（Cloudflare 拦截或权限异常），请重新导入会话凭据或切换账号"
)


def _api_auth_file() -> Path:
    env_path = (os.environ.get("DOTBOT_API_AUTH_FILE") or "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DATA / "api-auth.json"


def _sanitize_api_snippet(raw: str, limit: int = 300) -> str:
    s = str(raw or "")
    s = re.sub(r"\bBearer\s+\S+", "Bearer [REDACTED]", s, flags=re.IGNORECASE)
    s = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*", "[REDACTED_JWT]", s)
    s = re.sub(r"\b(?:cookie|set-cookie)\s*[:=]\s*[^\r\n;]+", "[REDACTED_COOKIE]", s, flags=re.IGNORECASE)
    return s[:limit]


def _decode_jwt_payload(jwt_str: str | None) -> dict | None:
    if not jwt_str or not isinstance(jwt_str, str):
        return None
    parts = jwt_str.split(".")
    if len(parts) < 2 or not parts[1]:
        return None
    try:
        seg = parts[1]
        pad = "=" * ((4 - len(seg) % 4) % 4)
        raw = base64.urlsafe_b64decode(seg + pad).decode("utf-8")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return None
        auth_claim = payload.get("https://api.openai.com/auth")
        profile_claim = payload.get("https://api.openai.com/profile")
        exp = payload.get("exp")
        out = dict(payload)
        out["exp"] = float(exp) if isinstance(exp, (int, float)) else None
        out["chatgpt_account_id"] = (
            payload.get("chatgpt_account_id")
            or (auth_claim.get("chatgpt_account_id") if isinstance(auth_claim, dict) else None)
            or None
        )
        out["email"] = (
            payload.get("email")
            or (profile_claim.get("email") if isinstance(profile_claim, dict) else None)
            or None
        )
        return out
    except Exception:
        return None


def _extract_cookie_value(cookie_header: str, target_name: str) -> str | None:
    if not cookie_header or not isinstance(cookie_header, str):
        return None
    for part in cookie_header.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip() == target_name:
            val = v.strip()
            return val or None
    return None


def _normalize_cookie_string(text: str) -> str:
    s = str(text or "").strip()
    s = re.sub(r"^cookie:\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[\r\n]+", "; ", s)
    s = re.sub(r";\s*;", ";", s)
    return s.strip(" ;")


def _cookies_list_to_header(items: list) -> str:
    pairs = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        val = "" if item.get("value") is None else str(item.get("value")).strip()
        if name and val != "":
            pairs[name] = val
    return "; ".join(f"{k}={v}" for k, v in pairs.items())


def _resolve_expiry_iso(access_token: str | None, fallback_expires: str | None = None) -> str | None:
    payload = _decode_jwt_payload(access_token)
    if payload and payload.get("exp"):
        dt = datetime.datetime.fromtimestamp(float(payload["exp"]), tz=datetime.timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")
    if fallback_expires:
        s = str(fallback_expires).strip()
        with contextlib.suppress(ValueError):
            dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    return None


def _expiry_timestamp(access_token: str | None, expires_at: str | None = None) -> float | None:
    payload = _decode_jwt_payload(access_token)
    if payload and payload.get("exp"):
        return float(payload["exp"])
    if expires_at:
        with contextlib.suppress(ValueError):
            dt = datetime.datetime.fromisoformat(str(expires_at).strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
    return None


def _parse_cookie_input(raw_text) -> dict:
    empty = {
        "access_token": "",
        "cookies": "",
        "chatgpt_account_id": "",
        "room_id": "",
        "expires_at": None,
        "email": None,
    }
    if raw_text is None:
        return dict(empty)
    parsed = None
    if isinstance(raw_text, str):
        trimmed = raw_text.strip()
        if not trimmed:
            return dict(empty)
        if trimmed.startswith(("{", "[")):
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(trimmed)
        if parsed is None:
            ch = _normalize_cookie_string(trimmed)
            return {
                "access_token": "",
                "cookies": ch,
                "chatgpt_account_id": _extract_cookie_value(ch, "_account") or "",
                "room_id": "",
                "expires_at": None,
                "email": None,
            }
    elif isinstance(raw_text, (dict, list)):
        parsed = raw_text
    else:
        return dict(empty)

    if isinstance(parsed, list):
        ch = _cookies_list_to_header(parsed)
        return {
            "access_token": "",
            "cookies": ch,
            "chatgpt_account_id": _extract_cookie_value(ch, "_account") or "",
            "room_id": "",
            "expires_at": None,
            "email": None,
        }

    if isinstance(parsed, dict):
        cookie_header = ""
        if isinstance(parsed.get("cookieHeader"), str) and parsed["cookieHeader"].strip():
            cookie_header = _normalize_cookie_string(parsed["cookieHeader"])
        elif isinstance(parsed.get("cookies"), list):
            cookie_header = _cookies_list_to_header(parsed["cookies"])
        elif isinstance(parsed.get("cookies"), str) and parsed["cookies"].strip():
            cookie_header = _normalize_cookie_string(parsed["cookies"])
        elif isinstance(parsed.get("cookies"), dict):
            cookie_header = "; ".join(
                f"{str(k).strip()}={str(v).strip()}"
                for k, v in parsed["cookies"].items()
                if k and v is not None and str(v) != ""
            )

        access_token = str(parsed.get("access_token") or parsed.get("accessToken") or "").strip()
        jwt_payload = _decode_jwt_payload(access_token)
        acct_obj = parsed.get("account") if isinstance(parsed.get("account"), dict) else {}
        user_obj = parsed.get("user") if isinstance(parsed.get("user"), dict) else {}
        chatgpt_account_id = str(
            parsed.get("chatgpt_account_id")
            or parsed.get("accountId")
            or acct_obj.get("id")
            or (jwt_payload.get("chatgpt_account_id") if jwt_payload else None)
            or _extract_cookie_value(cookie_header, "_account")
            or ""
        ).strip()
        room_id = str(parsed.get("room_id") or parsed.get("roomId") or "").strip()
        fallback_exp = parsed.get("expires_at") or parsed.get("expiresAt") or parsed.get("expires")
        expires_at = _resolve_expiry_iso(access_token, str(fallback_exp) if fallback_exp else None)
        email_val = (
            parsed.get("email")
            or user_obj.get("email")
            or (jwt_payload.get("email") if jwt_payload else None)
            or None
        )
        return {
            "access_token": access_token,
            "cookies": cookie_header,
            "chatgpt_account_id": chatgpt_account_id,
            "room_id": room_id,
            "expires_at": expires_at,
            "email": str(email_val).strip() if email_val else None,
        }

    return dict(empty)


def _parse_retry_after(header_val: str | None) -> float | None:
    if not header_val:
        return None
    s = str(header_val).strip()
    if not s:
        return None
    try:
        secs = float(s)
        if secs >= 0:
            return secs
    except ValueError:
        pass
    with contextlib.suppress(Exception):
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return max(0.0, dt.timestamp() - time.time())
    return None


def _atomic_write_secret(path: Path, text: str) -> None:
    """Request POSIX 0600. Windows access is governed by the directory/file ACL."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _normalize_local_api_record(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    parsed = _parse_cookie_input(raw)
    if not parsed["access_token"] and not parsed["cookies"] and not parsed["chatgpt_account_id"]:
        return None
    return {
        "accessToken": parsed["access_token"] or None,
        "access_token": parsed["access_token"] or None,
        "cookies": parsed["cookies"],
        "accountId": parsed["chatgpt_account_id"] or None,
        "chatgpt_account_id": parsed["chatgpt_account_id"] or None,
        "roomId": parsed["room_id"] or None,
        "room_id": parsed["room_id"] or None,
        "expiresAt": parsed["expires_at"],
        "expires_at": parsed["expires_at"],
        "email": parsed["email"],
        **({"label": raw["label"].strip()} if isinstance(raw.get("label"), str) and raw["label"].strip() else {}),
        "updatedAt": raw.get("updatedAt") or datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _load_local_api_auth_store(auth_file: Path | None = None) -> dict:
    p = Path(auth_file).expanduser() if auth_file else _api_auth_file()
    raw = load_json(p)
    if not isinstance(raw, dict):
        return {"version": 2, "defaultAccount": None, "accounts": {}}
    if raw.get("version") == 2 and isinstance(raw.get("accounts"), dict):
        accounts = {}
        for name, rec in raw["accounts"].items():
            norm_rec = _normalize_local_api_record(rec)
            if norm_rec:
                accounts[str(name)] = norm_rec
        default_acct = raw.get("defaultAccount")
        if default_acct not in accounts:
            default_acct = next(iter(accounts), None)
        return {"version": 2, "defaultAccount": default_acct, "accounts": accounts}
    norm_rec = _normalize_local_api_record(raw)
    if not norm_rec:
        return {"version": 2, "defaultAccount": None, "accounts": {}}
    return {"version": 2, "defaultAccount": "default", "accounts": {"default": norm_rec}}


class _LocalNumber:
    """An exact JSON token, never a string-valued field or a binary float."""
    __slots__ = ("literal",)

    def __init__(self, literal):
        if not re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", literal):
            raise ValueError("invalid JSON number")
        self.literal = literal

    def __str__(self):
        return self.literal


def _dump_local_table(value, depth=0):
    """Encode only parser-produced number tokens verbatim, never by replacing quoted substrings."""
    if isinstance(value, _LocalNumber):
        return value.literal
    if isinstance(value, dict) and value:
        if any(not isinstance(k, str) for k in value):
            raise TypeError("JSON object key must be a string")
        left, right = "{", "}"
        items = (json.dumps(k) + ": " + _dump_local_table(v, depth + 1) for k, v in value.items())
    elif isinstance(value, list) and value:
        left, right = "[", "]"
        items = (_dump_local_table(v, depth + 1) for v in value)
    else:
        return json.dumps(value, allow_nan=False)
    pad = "\n" + "  " * depth
    return left + pad + "  " + ("," + pad + "  ").join(items) + pad + right


def _local_store_for_update(path: Path) -> dict:
    """Read losslessly for a whole-table rewrite; the display loader is intentionally lenient."""
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    def invalid_number(_):
        raise ValueError("non-finite JSON constant")

    def integer(s):
        # Keep ordinary integers native; avoid the interpreter digit limit and preserve -0.
        return _LocalNumber(s) if s == "-0" or len(s) > 600 else int(s)

    try:
        raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object,
                         parse_constant=invalid_number, parse_float=_LocalNumber, parse_int=integer)
        if isinstance(raw, dict) and isinstance(raw.get("version"), _LocalNumber):
            # Only the schema version needs a numeric comparison (including 2.0).
            from decimal import Decimal
            version = Decimal(raw["version"].literal)
            if version not in (1, 2):
                raise ValueError("invalid schema version")
            raw["version"] = int(version)
    except FileNotFoundError:
        return {"version": 2, "defaultAccount": None, "accounts": {}}
    except (OSError, ValueError, ArithmeticError, RecursionError):
        raise RuntimeError("本地账号表读取或解析失败，拒绝覆盖原文件") from None
    if isinstance(raw, dict):
        accounts = raw.get("accounts")
        if (raw.get("version", 2) == 2 and isinstance(accounts, dict)
                and all(isinstance(rec, dict) for rec in accounts.values())
                and isinstance(raw.get("defaultAccount"), (str, type(None)))):
            raw["version"] = 2
            if raw.get("defaultAccount") not in accounts:
                raw["defaultAccount"] = next(iter(accounts), None)
            return raw
        # Only recognizable pre-table files may be migrated as a single slot.
        if "accounts" not in raw and raw.get("version", 1) == 1 and _normalize_local_api_record(raw):
            return {"version": 2, "defaultAccount": "default", "accounts": {"default": raw}}
    raise RuntimeError("本地账号表结构无效，拒绝覆盖原文件")


class _AmbiguousLocalLabel(ValueError):
    """A local display name cannot identify a unique slot."""


def _save_local_api_auth_account(account_name: str, data: dict, auth_file: Path | None = None,
                                 *, match_label: bool = False) -> dict:
    p = Path(auth_file).expanduser() if auth_file else _api_auth_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    # A stable sibling remains locked across replacement of the table inode.
    with file_lock(p.with_name(p.name + ".lock"), 30, "本地账号表正在被其他命令更新"):
        store = _local_store_for_update(p)
        name = str(account_name or store.get("defaultAccount") or "default").strip() or "default"
        # Resolve against the very snapshot being updated. Explicit IDs (including
        # refresh writes) must never fall through to a different slot's label.
        if match_label and name not in store["accounts"]:
            matches = [key for key, rec in store["accounts"].items()
                       if isinstance(rec.get("label"), str) and rec["label"].strip() == name]
            if len(matches) > 1:
                raise _AmbiguousLocalLabel("本地账号标签重名，请改用 --account <id> 指定唯一槽位")
            if matches:
                name = matches[0]
        merged = dict(store["accounts"].get(name) or {})
        for k, v in data.items():
            if v is not None and v != "":
                merged[k] = v
        if data.get("cookies"):
            merged.pop("cookieHeader", None)  # do not let a stale legacy alias win
        merged["updatedAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        norm_rec = _normalize_local_api_record(merged) or merged
        store["accounts"][name] = {**merged, **norm_rec}
        if not store.get("defaultAccount"):
            store["defaultAccount"] = name
        try:
            encoded = _dump_local_table(store)
        except (ValueError, TypeError, RecursionError):
            raise RuntimeError("本地账号表包含无法写入 JSON 的值，拒绝覆盖原文件") from None
        _atomic_write_secret(p, encoded + "\n")
        return {**norm_rec, "slot_id": name}


def _load_local_api_auth(account_id: str = "", auth_file: Path | None = None) -> dict | None:
    store = _load_local_api_auth_store(auth_file=auth_file)
    accounts = store.get("accounts") or {}
    if not accounts:
        return None
    target = str(account_id or "").strip()
    chosen_name = None
    if target:
        if target not in accounts:
            return None
        chosen_name = target
    elif store.get("defaultAccount") and store["defaultAccount"] in accounts:
        chosen_name = store["defaultAccount"]
    else:
        chosen_name = next(iter(accounts))
    rec = accounts.get(chosen_name)
    if not rec:
        return None
    return {
        "access_token": str(rec.get("access_token") or rec.get("accessToken") or "").strip(),
        "cookies": str(rec.get("cookies") or "").strip(),
        "chatgpt_account_id": str(rec.get("chatgpt_account_id") or rec.get("accountId") or "").strip(),
        "room_id": str(rec.get("room_id") or rec.get("roomId") or "").strip(),
        "expires_at": rec.get("expires_at") or rec.get("expiresAt"),
        "email": rec.get("email"),
        "source": "local",
        "slot_id": chosen_name,
    }


def _resolve_api_auth(account_id: str = "", room_id: str = "", auth_file: Path | None = None) -> dict:
    target_aid = str(account_id or POOL_ACCOUNT_ID or current_account_id() or ACCOUNT_ID or "").strip()
    explicit_room = str(room_id or "").strip()
    if target_aid and _is_loopback_studio_url(STUDIO_URL):
        q_aid = urllib.parse.quote(target_aid, safe="")
        data, err = _studio_api_call(
            STUDIO_URL,
            f"/api/studio/dot-pool/accounts/{q_aid}/runtime-auth",
            method="GET",
        )
        if not err and isinstance(data, dict):
            d = data.get("auth") if isinstance(data.get("auth"), dict) else (
                data.get("credentials") if isinstance(data.get("credentials"), dict) else data
            )
            access_token = str(d.get("access_token") or d.get("accessToken") or "").strip()
            cookies = str(d.get("cookies") or d.get("cookieHeader") or "").strip()
            jwt_payload = _decode_jwt_payload(access_token)
            chatgpt_account_id = str(
                d.get("chatgpt_account_id")
                or d.get("accountId")
                or (jwt_payload.get("chatgpt_account_id") if jwt_payload else None)
                or _extract_cookie_value(cookies, "_account")
                or ""
            ).strip()
            resolved_room = (
                explicit_room
                or str(d.get("room_id") or d.get("roomId") or "").strip()
                or str(POOL_ROOM_ID or ROOM_ID or "").strip()
            )
            expires_at = _resolve_expiry_iso(access_token, d.get("expires_at") or d.get("expiresAt"))
            slot_uid = str(d.get("slot_uid") or data.get("slot_uid") or "").strip()
            raw_cv = d.get("cred_version") if "cred_version" in d else data.get("cred_version")
            cred_version = raw_cv if type(raw_cv) is int and raw_cv >= 0 else None
            if access_token or cookies:
                return {
                    "access_token": access_token,
                    "cookies": cookies,
                    "chatgpt_account_id": chatgpt_account_id,
                    "room_id": resolved_room,
                    "expires_at": expires_at,
                    "email": d.get("email") or (jwt_payload.get("email") if jwt_payload else None),
                    "source": "studio",
                    "slot_id": target_aid,
                    "slot_uid": slot_uid,
                    "cred_version": cred_version,
                }
        elif err:
            log(f"Studio runtime-auth for {target_aid!r} unavailable ({err}); falling back to local api-auth.json")

    local_auth = _load_local_api_auth(target_aid, auth_file=auth_file)
    if local_auth and (local_auth.get("access_token") or local_auth.get("cookies")):
        if explicit_room:
            local_auth["room_id"] = explicit_room
        elif not local_auth.get("room_id"):
            local_auth["room_id"] = str(POOL_ROOM_ID or ROOM_ID or "").strip()
        return local_auth

    if target_aid and not (isinstance(POOL_ACCOUNT, dict) and str(POOL_ACCOUNT.get("id") or "") == target_aid):
        raise SystemExit(
            f"account {target_aid!r} not found in Studio pool or local api-auth.json; "
            "refusing to fall back to another account"
        )
    raise NeedHuman(_API_AUTH_MISSING_MSG)


def _merge_set_cookies_into_header(cookie_header: str, resp_headers) -> str:
    """Apply HTTP Set-Cookie headers onto an existing Cookie header string."""
    pairs: dict[str, str] = {}
    for part in str(cookie_header or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k_s, v_s = k.strip(), v.strip()
        if k_s and v_s != "":
            pairs[k_s] = v_s
    if resp_headers is None:
        return "; ".join(f"{k}={v}" for k, v in pairs.items())
    get_all = getattr(resp_headers, "get_all", None)
    raw_list = list(get_all("Set-Cookie") or []) if callable(get_all) else (
        [resp_headers.get("Set-Cookie")] if getattr(resp_headers, "get", None) and resp_headers.get("Set-Cookie") else []
    )
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    for raw_hdr in raw_list:
        parts = [p.strip() for p in str(raw_hdr or "").split(";") if p.strip()]
        if not parts or "=" not in parts[0]:
            continue
        k, v = parts[0].split("=", 1)
        k_s, v_s = k.strip(), v.strip()
        if not k_s:
            continue
        expired = v_s == ""
        for attr in parts[1:]:
            if "=" not in attr:
                continue
            ak, av = attr.split("=", 1)
            ak_low = ak.strip().lower()
            av_s = av.strip()
            if ak_low == "max-age":
                with contextlib.suppress(ValueError):
                    if int(av_s) <= 0:
                        expired = True
            elif ak_low == "expires":
                with contextlib.suppress(Exception):
                    dt = email.utils.parsedate_to_datetime(av_s)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=datetime.timezone.utc)
                    if dt.astimezone(datetime.timezone.utc) <= now_utc:
                        expired = True
        if expired:
            pairs.pop(k_s, None)
        else:
            pairs[k_s] = v_s
    return "; ".join(f"{k}={v}" for k, v in pairs.items())


def _refresh_chatgpt_session(auth: dict, ssl_ctx=None, timeout: float = 30.0, auth_file: Path | None = None) -> dict:
    cookies = str((auth or {}).get("cookies") or "").strip()
    if not cookies:
        raise NeedHuman(_API_AUTH_MISSING_MSG)
    headers = {
        "Cookie": cookies,
        "User-Agent": API_USER_AGENT,
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "oai-language": "en-US",
    }
    old_tok = str((auth or {}).get("access_token") or "").strip()
    if old_tok:
        old_jwt = _decode_jwt_payload(old_tok)
        if isinstance(old_jwt, dict) and isinstance(old_jwt.get("iat"), (int, float)) and not isinstance(old_jwt.get("iat"), bool):
            headers["X-OpenAI-Failed-Access-Token-Iat"] = str(int(old_jwt["iat"]))

    def _fetch_session(target_url: str, req_headers: dict) -> tuple[str, str]:
        req = urllib.request.Request(target_url, headers=req_headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx or ssl.create_default_context()) as resp:
            body_text = resp.read().decode("utf-8", errors="replace")
            merged_cookies = _merge_set_cookies_into_header(req_headers.get("Cookie", ""), getattr(resp, "headers", None))
            return body_text, merged_cookies

    force_url = f"{API_SESSION_URL}?refresh=true&reason=token_expired"
    try:
        raw, cookies = _fetch_session(force_url, headers)
    except urllib.error.HTTPError as exc:
        body_snip = ""
        with contextlib.suppress(Exception):
            body_snip = _sanitize_api_snippet(exc.read().decode("utf-8", errors="replace"))
        if exc.code == 403:
            raise NeedHuman(_API_CF_FORBIDDEN_MSG) from exc
        if exc.code == 429:
            ra = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
            ra_part = f"（Retry-After: {int(ra)}s）" if ra is not None else ""
            raise RateLimited(
                f"ChatGPT API 刷新会话返回 HTTP 429{ra_part}" + (f": {body_snip}" if body_snip else ""),
                retry_after=ra,
                detail=body_snip,
            ) from exc
        if 500 <= exc.code < 600:
            raise RuntimeError(
                f"ChatGPT API 刷新会话返回 HTTP {exc.code}" + (f": {body_snip}" if body_snip else "")
            ) from exc
        raise NeedHuman(_API_AUTH_MISSING_MSG) from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout, ssl.SSLError, http.client.HTTPException, OSError) as exc:
        raise RuntimeError(f"ChatGPT API 刷新会话网络错误：{exc}") from exc
    except Exception as exc:
        raise RuntimeError(f"ChatGPT API 刷新会话异常：{exc}") from exc

    session_obj = None
    with contextlib.suppress(json.JSONDecodeError):
        session_obj = json.loads(raw)
    if not isinstance(session_obj, dict) or not str(session_obj.get("accessToken") or session_obj.get("access_token") or "").strip():
        # Fall back once to plain /api/auth/session if forced-refresh query returned empty.
        fb_headers = {
            "Cookie": cookies,
            "User-Agent": API_USER_AGENT,
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            "oai-language": "en-US",
        }
        with contextlib.suppress(Exception):
            raw_fb, cookies = _fetch_session(API_SESSION_URL, fb_headers)
            session_obj = json.loads(raw_fb)
    if not isinstance(session_obj, dict):
        raise NeedHuman(_API_AUTH_MISSING_MSG)
    access_token = str(session_obj.get("accessToken") or session_obj.get("access_token") or "").strip()
    if not access_token:
        raise NeedHuman(_API_AUTH_MISSING_MSG)

    jwt_payload = _decode_jwt_payload(access_token)
    acct_obj = session_obj.get("account") if isinstance(session_obj.get("account"), dict) else {}
    user_obj = session_obj.get("user") if isinstance(session_obj.get("user"), dict) else {}
    chatgpt_account_id = str(
        acct_obj.get("id")
        or (jwt_payload.get("chatgpt_account_id") if jwt_payload else None)
        or _extract_cookie_value(cookies, "_account")
        or auth.get("chatgpt_account_id")
        or ""
    ).strip()
    expires_at = _resolve_expiry_iso(access_token, session_obj.get("expires"))
    email_val = (
        user_obj.get("email")
        or (jwt_payload.get("email") if jwt_payload else None)
        or auth.get("email")
    )

    updated = dict(auth)
    updated.update({
        "access_token": access_token,
        "cookies": cookies,
        "chatgpt_account_id": chatgpt_account_id,
        "expires_at": expires_at,
        "email": email_val,
    })

    if auth.get("source") == "studio" and auth.get("slot_id") and _is_loopback_studio_url(STUDIO_URL):
        q_aid = urllib.parse.quote(str(auth["slot_id"]), safe="")
        payload = {
            "access_token": access_token,
            "cookies": cookies,
            "chatgpt_account_id": chatgpt_account_id,
            "room_id": updated.get("room_id") or "",
            "expires_at": expires_at,
            "email": email_val,
        }
        if auth.get("slot_uid"):
            payload["expected_slot_uid"] = str(auth["slot_uid"])
        if type(auth.get("cred_version")) is int:
            payload["expected_cred_version"] = auth["cred_version"]
        wb_data, err = _studio_api_call(
            STUDIO_URL,
            f"/api/studio/dot-pool/accounts/{q_aid}/refresh-auth",
            method="POST",
            payload=payload,
        )
        if err:
            log(f"Studio refresh-auth writeback failed (continuing with refreshed token): {err}")
        elif isinstance(wb_data, dict) and isinstance(wb_data.get("account"), dict):
            wb_acc = wb_data["account"]
            if wb_acc.get("slot_uid"):
                updated["slot_uid"] = str(wb_acc["slot_uid"]).strip()
            if type(wb_acc.get("cred_version")) is int:
                updated["cred_version"] = wb_acc["cred_version"]
    else:
        _save_local_api_auth_account(
            str(auth.get("slot_id") or "default"),
            {
                "access_token": access_token,
                "cookies": cookies,
                "chatgpt_account_id": chatgpt_account_id,
                "room_id": updated.get("room_id") or "",
                "expires_at": expires_at,
                "email": email_val,
            },
            auth_file=auth_file,
        )
    return updated


def _decode_api_json(raw):
    """Preserve numeric wire clocks before any float rounding.

    Only created_at changes representation: wire IDs, roles and bodies
    must still fail type checks if sent as numbers. Leave no Decimal in
    nested attachments or other metadata passed to ordinary JSON writers.
    """
    def normalize(value, key=None):
        if isinstance(value, decimal.Decimal):
            if key != "created_at":
                return float(value)  # ordinary non-clock JSON metadata
            # Keep tiny seconds in fixed notation for the receipt parser.
            # Never expand an unbounded exponent supplied by a remote page.
            if -4096 <= value.as_tuple().exponent <= 308:
                return format(value, "f")
            return "invalid timestamp"
        if isinstance(value, dict):
            return {k: normalize(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [normalize(v) for v in value]
        return value

    try:
        return normalize(json.loads(raw, parse_float=decimal.Decimal))
    except decimal.InvalidOperation as exc:
        raise _MessagePageError("消息数值格式异常") from exc


def _parse_msg_ts(raw_ts) -> decimal.Decimal | None:
    """Use decimal seconds for both wire comparisons and persisted proofs."""
    if type(raw_ts) in (int, float):
        return decimal.Decimal(str(raw_ts)) if math.isfinite(raw_ts) else None
    s = str(raw_ts or "").strip()
    if not s:
        return None
    # Numeric wire values may also look like a basic-format calendar date.
    if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        return decimal.Decimal(s)
    with contextlib.suppress(ValueError, OverflowError):
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        # fromisoformat truncates after six decimal places. Restore the
        # remaining second digits, not any fractional time-zone offset.
        clock = re.split(r"[+-]", s[10:], maxsplit=1)[0]
        fraction = re.search(r"[.,](\d{7,})", clock)
        tail = fraction[1][6:] if fraction else ""
        delta = dt - datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
        with decimal.localcontext() as ctx:
            ctx.prec = max(28, 20 + len(tail))
            return (decimal.Decimal(delta.days * 86400 + delta.seconds)
                    + decimal.Decimal(f"0.{delta.microseconds:06d}{tail}"))
    return None


def _api_unicode_ok(*values):
    # JSON can decode an escaped isolated surrogate into a Python string.
    return all(not re.search(r"[\ud800-\udfff]", v) for v in values if isinstance(v, str))


def _valid_api_time(value):
    # An absent timestamp is part of the wire format. Nonempty values must
    # denote a finite instant, not a broken date, container, or infinity.
    if value is None or value == "":
        return True
    if type(value) not in (str, int, float) or not _api_unicode_ok(value):
        return False
    try:
        parsed = _parse_msg_ts(value)
    except (ValueError, OverflowError, OSError):
        return False
    return parsed is not None and parsed.is_finite() and parsed.adjusted() <= 308


def _valid_api_message(item):
    """Validate wire types before conversion can turn a bad page into a clean empty tail."""
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
        return False
    if not _valid_api_time(item.get("created_at")):
        return False
    for key in ("role", "account_user_id", "type", "message_type"):
        if item.get(key) is not None and not isinstance(item[key], str):
            return False
    author = item.get("author")
    if "author" in item and not isinstance(author, (dict, str)):
        return False
    author_role = author.get("role") if isinstance(author, dict) else author
    if author_role is not None and not isinstance(author_role, str):
        return False
    role = (author_role or item.get("role") or "").strip().lower()
    uid = (item.get("account_user_id") or "").strip()
    kind = (item.get("type") or item.get("message_type") or "").strip().lower()
    event = kind in ("system", "tool", "event") or role in ("system", "tool")
    if not (role or uid or event):
        return False

    body = item.get("content")
    if isinstance(body, str):
        # The scalar-body variant identifies the author explicitly. Legacy
        # role/account-only rows use structured content, not bare strings.
        if not author:
            return False
        body = {"text": body}
    elif not isinstance(body, dict):
        if "content" in item:
            return False
        body = {}
    text = body.get("text", "")
    attachments = item.get("attachments")
    if attachments is None:
        attachments = body.get("attachments")
    if (not isinstance(text, str) or not _api_unicode_ok(item["id"], text, item.get("created_at"))
            or (attachments is not None and not isinstance(attachments, list))):
        return False
    has_attachment = any(
        (isinstance(a, dict) and bool(a)) or (isinstance(a, str) and a.strip())
        for a in attachments or []
    )
    return bool(text.strip() or has_attachment or event)


class DotApiDriver:
    """Browserless ChatGPT Dot driver speaking directly to chatgpt.com/backend-api/* via stdlib urllib."""

    def __init__(self, account_id: str = "", room_id: str = "", auth_file: Path | str | None = None, timeout: float = 30.0):
        self.account_id = str(account_id or POOL_ACCOUNT_ID or current_account_id() or ACCOUNT_ID or "").strip()
        self.room_id = str(room_id or POOL_ROOM_ID or ROOM_ID or "").strip()
        self.auth_file = Path(auth_file).expanduser() if auth_file else None
        self.timeout = float(timeout)
        self.auth: dict | None = None
        self._ssl_ctx = ssl.create_default_context()
        self._last_page_meta: dict = {}
        self._last_sent_created_at: str | None = None
        self._last_sent_user_id: str | None = None
        self._last_request_id: str | None = None
        self._self_account_user_id: str | None = None

    async def __aenter__(self):
        await asyncio.to_thread(self._ensure_auth)
        return self

    async def __aexit__(self, *exc):
        return False

    def _refresh_via_studio_sync(self) -> bool:
        """Ask Studio to refresh/re-extract the slot's API token (with hidden browser fallback) and reload runtime-auth."""
        target_aid = str((self.auth or {}).get("slot_id") or self.account_id or "").strip()
        if not target_aid or not _is_loopback_studio_url(STUDIO_URL):
            return False
        q_aid = urllib.parse.quote(target_aid, safe="")
        req_payload = {"allow_browser_fallback": True}
        if isinstance(self.auth, dict):
            if self.auth.get("slot_uid"):
                req_payload["expected_slot_uid"] = str(self.auth["slot_uid"])
            if type(self.auth.get("cred_version")) is int:
                req_payload["expected_cred_version"] = self.auth["cred_version"]
        data, err = _studio_api_call(
            STUDIO_URL,
            f"/api/studio/dot-pool/accounts/{q_aid}/refresh-auth",
            method="POST",
            payload=req_payload,
            timeout=max(75.0, self.timeout),
        )
        if err or not isinstance(data, dict) or data.get("ok") is False:
            detail = err or (data.get("error") if isinstance(data, dict) else "unknown error")
            log(f"Studio refresh-auth (allow_browser_fallback) for {target_aid!r} failed: {detail}")
            return False
        try:
            refreshed = _resolve_api_auth(
                account_id=target_aid,
                room_id=self.room_id,
                auth_file=self.auth_file,
            )
        except Exception as exc:
            log(f"Studio runtime-auth reload after refresh for {target_aid!r} failed: {exc}")
            return False
        if not refreshed.get("access_token"):
            return False
        self.auth = refreshed
        if not self.room_id and self.auth.get("room_id"):
            self.room_id = str(self.auth["room_id"]).strip()
        return True

    def _ensure_auth(self) -> dict:
        if self.auth is None:
            self.auth = _resolve_api_auth(
                account_id=self.account_id,
                room_id=self.room_id,
                auth_file=self.auth_file,
            )
            if not self.room_id and self.auth.get("room_id"):
                self.room_id = str(self.auth["room_id"]).strip()
        exp_ts = _expiry_timestamp(self.auth.get("access_token"), self.auth.get("expires_at"))
        expiring_soon = exp_ts is not None and (exp_ts - time.time()) <= API_EXPIRY_BUFFER_SECS
        if not self.auth.get("access_token") or expiring_soon:
            refreshed = False
            if self.auth.get("cookies"):
                try:
                    self.auth = _refresh_chatgpt_session(
                        self.auth,
                        ssl_ctx=self._ssl_ctx,
                        timeout=self.timeout,
                        auth_file=self.auth_file,
                    )
                    refreshed = bool(self.auth.get("access_token"))
                except NeedHuman:
                    refreshed = False
            if not refreshed and (self.auth.get("source") == "studio" or self.account_id):
                self._refresh_via_studio_sync()
        if not self.auth.get("access_token"):
            raise NeedHuman(_API_AUTH_MISSING_MSG)
        return self.auth

    def _refresh_auth_sync(self) -> dict:
        if self.auth is None:
            self.auth = _resolve_api_auth(
                account_id=self.account_id,
                room_id=self.room_id,
                auth_file=self.auth_file,
            )
        if self.auth.get("cookies"):
            try:
                self.auth = _refresh_chatgpt_session(
                    self.auth,
                    ssl_ctx=self._ssl_ctx,
                    timeout=self.timeout,
                    auth_file=self.auth_file,
                )
                return self.auth
            except NeedHuman:
                if self._refresh_via_studio_sync():
                    return self.auth
                raise
        if self._refresh_via_studio_sync():
            return self.auth
        raise NeedHuman(_API_AUTH_MISSING_MSG)

    def _resolve_url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        if path.startswith("/"):
            return f"{API_BASE_ORIGIN}{path}"
        return f"{API_BASE_ORIGIN}/backend-api/{path}"

    def _api_request_sync(self, path: str, method: str = "GET", body=None, retry_on_401: bool = True):
        auth = self._ensure_auth()
        url = self._resolve_url(path)
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {auth['access_token']}",
            "User-Agent": API_USER_AGENT,
            "oai-language": "en-US",
        }
        if auth.get("chatgpt_account_id"):
            headers["chatgpt-account-id"] = str(auth["chatgpt_account_id"])
        data_bytes = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl_ctx) as resp:
                if getattr(resp, "status", 200) == 204:
                    return None
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw:
                    return None
                try:
                    return _decode_api_json(raw)
                except json.JSONDecodeError:
                    return raw
        except urllib.error.HTTPError as exc:
            raw_err = ""
            with contextlib.suppress(Exception):
                raw_err = exc.read().decode("utf-8", errors="replace")
            snippet = _sanitize_api_snippet(raw_err)
            is_auth_expired = exc.code == 401 or ("auth_expired" in raw_err.lower())
            if is_auth_expired:
                if retry_on_401:
                    can_studio_refresh = bool(
                        (auth.get("source") == "studio" or self.account_id)
                        and _is_loopback_studio_url(STUDIO_URL)
                    )
                    if auth.get("cookies") or can_studio_refresh:
                        self._refresh_auth_sync()
                        return self._api_request_sync(path, method=method, body=body, retry_on_401=False)
                raise NeedHuman(_API_AUTH_MISSING_MSG) from exc
            if exc.code == 403:
                raise NeedHuman(_API_CF_FORBIDDEN_MSG) from exc
            if exc.code == 429:
                ra = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                ra_part = f"（Retry-After: {int(ra)}s）" if ra is not None else ""
                msg = f"ChatGPT API 返回 HTTP 429{ra_part} on {path}" + (f": {snippet}" if snippet else "")
                raise RateLimited(msg, retry_after=ra, detail=snippet) from exc
            raise RuntimeError(f"ChatGPT API HTTP {exc.code} on {path}" + (f": {snippet}" if snippet else "")) from exc

    async def refresh_auth(self) -> dict:
        return await asyncio.to_thread(self._refresh_auth_sync)

    async def list_dots(self, limit: int = 20) -> list[dict]:
        q_lim = urllib.parse.quote(str(int(limit)), safe="")
        data = await asyncio.to_thread(
            self._api_request_sync,
            f"/backend-api/tbo?limit={q_lim}&include_room_preview=false",
            "GET",
        )
        raw_items = data.get("items") if isinstance(data, dict) and isinstance(data.get("items"), list) else []
        dots = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            dots.append({
                "dot_id": item.get("id"),
                "name": item.get("display_name") or item.get("name") or "",
                "room_id": item.get("messaging_room_id") or None,
                "status": item.get("status") or None,
                "active_root_thread_id": item.get("active_root_thread_id") or None,
                "is_primary": bool(item.get("is_primary")),
            })
        if not self.room_id:
            with_room = [d for d in dots if isinstance(d.get("room_id"), str) and d["room_id"].strip()]
            picked = (
                next((d for d in with_room if str(d.get("status") or "").lower() == "active"), None)
                or next((d for d in with_room if d.get("is_primary")), None)
                or (with_room[0] if with_room else None)
            )
            if picked:
                self.room_id = picked["room_id"].strip()
                if isinstance(self.auth, dict):
                    self.auth["room_id"] = self.room_id
        return dots

    async def ensure_room_id(self) -> str:
        if self.room_id:
            return self.room_id
        await self.list_dots(limit=20)
        if not self.room_id:
            raise NeedHuman(
                "未找到可用的 Dot 房间（room_id），请先在 ChatGPT 网页打开一次 Dot 或通过 --room 指定 room_id"
            )
        return self.room_id

    async def get_messages(self, limit: int = 32, cursor: str | None = None, cursor_param: str = "cursor") -> list[dict]:
        rid = await self.ensure_room_id()
        q_rid = urllib.parse.quote(rid, safe="")
        # ChatGPT messaging API enforces query param `limit <= 32` (HTTP 422 otherwise).
        req_limit = max(1, min(int(limit), 32))
        q_lim = urllib.parse.quote(str(req_limit), safe="")
        url_path = f"/backend-api/messaging/rooms/{q_rid}/messages?limit={q_lim}"
        if cursor:
            if not isinstance(cursor, str) or not _api_unicode_ok(cursor):
                raise _MessagePageError("消息分页游标格式异常")
            q_cur = urllib.parse.quote(cursor, safe="")
            param_name = cursor_param if cursor_param in ("cursor", "before") else "cursor"
            url_path += f"&{param_name}={q_cur}"
        data = await asyncio.to_thread(self._api_request_sync, url_path, "GET")
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise _MessagePageError(
                f"ChatGPT API 消息分页响应格式异常（{type(data).__name__}，缺少 items 列表）"
            )
        next_cursor = None
        next_param = "cursor"
        has_more = False
        if isinstance(data.get("next_cursor"), str) and data["next_cursor"].strip():
            next_cursor = data["next_cursor"].strip()
            next_param = "cursor"
        elif isinstance(data.get("cursor"), str) and data["cursor"].strip():
            next_cursor = data["cursor"].strip()
            next_param = "cursor"
        elif isinstance(data.get("before"), str) and data["before"].strip():
            next_cursor = data["before"].strip()
            next_param = "before"
        has_more = bool(data.get("has_more") or next_cursor)
        self._last_page_meta = {"next_cursor": next_cursor, "cursor_param": next_param, "has_more": has_more}
        if not _api_unicode_ok(*(data.get(k) for k in ("next_cursor", "cursor", "before"))):
            self._last_page_meta.update(next_cursor=None, has_more=False, invalid_items=True)
        raw_items = data["items"]
        valid_items = [m for m in raw_items if _valid_api_message(m)]
        if len(valid_items) != len(raw_items):
            # A malformed page must not be indistinguishable from a clean end of history.
            self._last_page_meta["invalid_items"] = True

        ts_vals = [_parse_msg_ts(m.get("created_at")) for m in valid_items]
        numeric_ts = [t for t in ts_vals if t is not None]
        # ChatGPT messaging API returns newest-first by default; only treat as ascending when strictly increasing.
        tie_sign = 1 if (len(numeric_ts) >= 2 and numeric_ts[0] < numeric_ts[-1]) else -1

        def _sort_key(pair):
            idx, m = pair
            ts = ts_vals[idx]
            tie = tie_sign * idx
            if ts is not None:
                return (0, ts, tie)
            s = str(m.get("created_at") or "").strip()
            if s:
                return (1, s, tie)
            return (2, 0.0, tie)

        ordered = [m for _, m in sorted(enumerate(valid_items), key=_sort_key)]
        rows = []
        for m in ordered:
            uid = str(m.get("account_user_id") or "").strip()
            author = m.get("author")
            role = author.get("role") if isinstance(author, dict) else author
            author_role = (role or m.get("role") or "").strip().lower()
            msg_type = str(m.get("type") or m.get("message_type") or "").strip().lower()
            is_system_or_tool = (
                author_role in ("system", "tool")
                or msg_type in ("system", "tool", "event")
                or uid.startswith(("system-", "tool-"))
            )
            is_dot = (not is_system_or_tool) and (
                uid.startswith("calpico-member-") or author_role in ("assistant", "dot")
            )
            if self._self_account_user_id:
                is_self = (
                    (not is_dot)
                    and (not is_system_or_tool)
                    and (uid == self._self_account_user_id if uid else author_role == "user")
                )
            else:
                is_self = (not is_dot) and (not is_system_or_tool)
            content = m.get("content", {})
            if isinstance(content, str):
                content = {"text": content}
            text = content.get("text", "")
            raw_atts = m.get("attachments") if isinstance(m.get("attachments"), list) else (
                content.get("attachments") if isinstance(content.get("attachments"), list) else []
            )
            att_names = []
            for att in raw_atts:
                if isinstance(att, dict):
                    nm = str(att.get("name") or att.get("filename") or att.get("title") or att.get("id") or "").strip()
                    att_names.append(nm or "attachment")
                elif isinstance(att, str) and att.strip():
                    att_names.append(att.strip())
            if not text.strip() and att_names:
                text = "[附件: " + ", ".join(att_names) + "]"
            rows.append({
                "mid": str(m.get("id") or ""),
                "self": is_self,
                "dot": is_dot,
                "time": str(m["created_at"]) if m.get("created_at") is not None else "",
                "text": text,
                "request_id": str(m.get("request_id") or ""),
                "account_user_id": uid,
                "attachments": raw_atts,
            })
        return rows

    async def send_message(self, text: str, request_id: str | None = None) -> dict:
        rid = await self.ensure_room_id()
        q_rid = urllib.parse.quote(rid, safe="")
        req_id = str(request_id or uuid.uuid4())
        self._last_request_id = req_id
        now_local = datetime.datetime.now().astimezone()
        utc_off = now_local.utcoffset()
        tz_offset = -int(utc_off.total_seconds() // 60) if utc_off is not None else 0
        data = await asyncio.to_thread(
            self._api_request_sync,
            f"/backend-api/messaging/rooms/{q_rid}/messages",
            "POST",
            {
                "content": {"text": text},
                "request_id": req_id,
                "idempotency_token": req_id,
                "timezone_offset_min": tz_offset,
            },
        )
        msg = data.get("message") if isinstance(data, dict) and isinstance(data.get("message"), dict) else (
            data if isinstance(data, dict) else {}
        )
        created_at = msg.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        sent_uid = str(msg.get("account_user_id") or "").strip() or None
        self._last_sent_created_at = str(created_at)
        if sent_uid:
            self._last_sent_user_id = sent_uid
            self._self_account_user_id = sent_uid
        return {
            "id": msg.get("id"),
            "created_at": created_at,
            "request_id": msg.get("request_id") or req_id,
            "room_id": rid,
            "account_user_id": sent_uid,
        }


def is_safari_mode() -> bool:
    return BROWSER == "safari"


def is_api_mode() -> bool:
    return BROWSER == "api"


def current_driver() -> str:
    if is_api_mode():
        return "api"
    if is_safari_mode():
        return "safari"
    return "firefox"


def make_driver(port=None, driver=None, account_id=None, room_id=None):
    drv = (driver or "").strip().lower()
    if drv == "api" or (not drv and is_api_mode()):
        return DotApiDriver(account_id=account_id or "", room_id=room_id or "")
    if drv == "safari" or (not drv and is_safari_mode()):
        return SafariAppleScript()
    return Bidi(port=port)


def session(coro_fn, *args, lock_wait=150, port=None, driver=None, account_id=None, room_id=None):
    """Run `coro_fn(driver, *args)` inside one short driver session, holding the lock only meanwhile."""
    async def runner():
        async with make_driver(port=port, driver=driver, account_id=account_id, room_id=room_id) as b:
            return await coro_fn(b, *args)
    with bidi_lock(lock_wait, port=port, driver=driver, account_id=account_id, room_id=room_id):
        return asyncio.run(runner())


def _round_session(rnd, coro_fn, *args):
    rdrv = str((rnd or {}).get("driver") or "").strip().lower()
    if rdrv == "api":
        return session(
            coro_fn,
            *args,
            port=round_port(rnd),
            driver="api",
            account_id=str(rnd.get("account_id") or "").strip() or None,
            room_id=str(rnd.get("room_id") or "").strip() or None,
        )
    rport = round_port(rnd)
    eff_drv = rdrv or ("firefox" if is_api_mode() else None)
    return session(coro_fn, *args, port=rport, driver=eff_drv)


# ---------------------------------------------------------------- page helpers

JS_STATE = r"""() => {
  const rows = Array.from(document.querySelectorAll('article.message-row'));
  const vis = (sel) => Array.from(document.querySelectorAll(sel)).some(e => e.getAttribute('data-visible') === 'true' || e.getAttribute('data-active') === 'true');
  const typingOnly = vis('.typing-indicator') || vis('.typing-bubble');
  const working = vis('.working-indicator');
  const ed = document.querySelector('[data-role=composer] .ProseMirror');
  const challenge = /just a moment|请稍候|verify you are human|确认您是真人/i.test(document.title + ' ' + (document.body?.innerText || '').slice(0, 300))
    || !!document.querySelector('iframe[src*="challenges.cloudflare.com"], #challenge-form, #challenge-stage, input[name="cf-turnstile-response"]');
  // 未在真实限额页验证：只收集明确的限额/告警元素，不抓 aria-live / role=status / 类名 / 兄弟节点，避免误抓回复流
  const alerts = [];
  const seenAlert = new Set();
  const pushAlert = (t) => {
    const s = (t || '').trim();
    if (s && s.length <= 500 && !seenAlert.has(s)) { seenAlert.add(s); alerts.push(s); }
  };
  for (const el of document.querySelectorAll('[role="alert"], [data-testid*="limit"], [data-testid*="quota"]')) {
    pushAlert(el.innerText);
  }
  return {
    url: location.href, title: document.title, visibility: document.visibilityState, challenge,
    loggedOut: !!Array.from(document.querySelectorAll('button')).find(b => (b.innerText || '').trim() === 'Log in'),
    composer: !!ed, composerText: ed ? ed.innerText.trim() : null,
    typing: typingOnly || working, typingOnly, working, alerts,
    rows: rows.map(a => ({mid: a.getAttribute('data-message-id') || '', self: a.classList.contains('self'),
                          dot: a.getAttribute('data-dot-message') === 'true',
                          time: (document.getElementById(a.getAttribute('aria-describedby') || '')?.innerText || '').trim(),
                          text: ((a.querySelector('.message-body') || a).innerText || '').trim()}))
  };
}"""

# Offscreen rows are virtualized (empty text) until scrolled into view. Background/minimized windows throttle
# timers and rendering, so poll by wall-clock time rather than a fixed number of short sleeps.
JS_READ_ROW = r"""async (mid) => {
  const a = Array.from(document.querySelectorAll('article.message-row')).find(x => x.getAttribute('data-message-id') === mid);
  if (!a) return null;
  a.scrollIntoView({block: 'center'});
  const t0 = Date.now();
  while (Date.now() - t0 < 6000) {
    await new Promise(r => setTimeout(r, 200));
    const txt = ((a.querySelector('.message-body') || a).innerText || '').trim();
    if (txt) return txt;
  }
  return '';
}"""

JS_SCROLL_BOTTOM = r"""() => { const s = document.querySelector('[data-role=messages-scroll]'); if (s) s.scrollTop = s.scrollHeight; return true; }"""

JS_INSERT = r"""(text) => {
  const ed = document.querySelector('[data-role=composer] .ProseMirror');
  ed.focus();
  return document.execCommand('insertText', false, text);
}"""

JS_CLEAR = r"""() => {
  const ed = document.querySelector('[data-role=composer] .ProseMirror');
  ed.focus(); document.execCommand('selectAll'); document.execCommand('delete');
  return ed.innerText.trim();
}"""

JS_FOCUS_END = r"""() => {
  const ed = document.querySelector('[data-role=composer] .ProseMirror');
  ed.focus();
  const sel = window.getSelection(); const r = document.createRange();
  r.selectNodeContents(ed); r.collapse(false); sel.removeAllRanges(); sel.addRange(r);
  return true;
}"""

JS_CLICK_SEND = r"""() => {
  const root = document.querySelector('[data-role=composer]');
  const form = root && (root.closest('form') || root.parentElement.parentElement);
  const b = form && form.querySelector('button[aria-label="Send"]');
  if (!b || b.disabled) return false;
  b.click(); return true;
}"""


async def find_dot_ctx(b, navigate=True, dot_url=None):
    ctxs = (await b.call("browsingContext.getTree", {"maxDepth": 0}))["contexts"]
    if is_safari_mode() or isinstance(b, SafariAppleScript):
        dot_tabs = [c for c in ctxs if "/dots/" in (c.get("url") or "")]
        conf = load_json(CONF, {}) or {}
        shared_conf_ok = not POOL_SLOT_ID
        target_url = dot_url or SLOT_DOT_URL or POOL_DOT_URL or (conf.get("dot_url") if shared_conf_ok else "") or ""
        profile_hint = f"描述文件「{SAFARI_PROFILE}」的" if SAFARI_PROFILE else "对应描述文件的"
        if target_url:
            for c in dot_tabs:
                if _urls_match_dot(c["url"], target_url):
                    return c["context"]
            raise NeedHuman(
                f"Safari 中未找到匹配的 Dot 标签页（期望：{target_url}）。"
                f"请在 Safari {profile_hint}窗口中打开该 Dot 页面后重试。"
            )
        if len(dot_tabs) == 1:
            chosen = dot_tabs[0]
            if shared_conf_ok and conf.get("dot_url") != chosen["url"]:
                conf["dot_url"] = chosen["url"]
                with contextlib.suppress(OSError):
                    save_json(CONF, conf)
            return chosen["context"]
        if len(dot_tabs) > 1:
            raise NeedHuman(
                f"Safari 中同时打开了 {len(dot_tabs)} 个 Dot 标签页，无法判断属于哪个账号槽位。"
                "请在 DotWeb2PC Studio「多号池」中为当前槽位填写「Dot 页面地址」（https://chatgpt.com/dots/...）后重试。"
            )
        raise NeedHuman(
            f"Safari 中未找到已打开的 Dot 标签页。请在 Safari {profile_hint}窗口中打开 ChatGPT Dot 页面"
            "（https://chatgpt.com/dots/...）后重试。"
        )
    conf_p = port_conf_path(getattr(b, "port", PORT))
    for c in ctxs:
        if "/dots/" in c["url"]:
            conf = load_json(conf_p, {}) or {}
            if conf.get("dot_url") != c["url"]:
                conf["dot_url"] = c["url"]
                save_json(conf_p, conf)
            return c["context"]
    target_url = (
        dot_url
        or getattr(b, "dot_url", None)
        or ((SLOT_DOT_URL or POOL_DOT_URL) if getattr(b, "port", PORT) == PORT else "")
        or (load_json(conf_p, {}) or {}).get("dot_url")
    )
    if not navigate or not target_url or not ctxs:
        raise SystemExit("no Dot tab is open in the automation browser (and no saved Dot URL). Open your Dot page there once.")
    log(f"Dot tab not open; navigating to {target_url}")
    ctx = ctxs[0]["context"]
    await b.call("browsingContext.navigate", {"context": ctx, "url": target_url, "wait": "complete"}, timeout=90)
    return ctx


async def page_state(b, ctx):
    return await b.fn(ctx, JS_STATE)


async def wait_composer(b, ctx, secs=45):
    t0 = time.time()
    while time.time() - t0 < secs:
        st = await page_state(b, ctx)
        if st["challenge"]:
            raise NeedHuman("the Dot page is showing a Cloudflare check; the user must pass it by hand in the "
                            "dotbot Firefox window (do not retry automatically)")
        if st["loggedOut"]:
            raise NeedHuman("ChatGPT is logged out in the dotbot Firefox; the user must log in there again")
        if st["composer"]:
            return st
        await asyncio.sleep(1.5)
    raise SystemExit("Dot composer did not appear (page not loaded?)")


_MD_RULE = re.compile(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$")
_MD_FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")


def sanitize(text):
    """Neutralize whole-line markdown that the Dot composer (ProseMirror input rules) would convert."""
    out = []
    for line in text.split("\n"):
        if _MD_RULE.match(line):
            line = "——————"
        else:
            m = _MD_FENCE.match(line)
            if m:
                line = "【代码块" + (f"：{m.group(2).strip()}" if m.group(2).strip() else "") + "】"
        out.append(line)
    return "\n".join(out)


def norm(s):
    return re.sub(r"\s+", "", s or "")


# ---------------------------------------------------------------- send

async def wait_not_typing(b, ctx, secs=30):
    """Wait until Dot's typing indicator clears so we never send mid-reply."""
    t0 = time.time()
    logged = False
    while True:
        st = await page_state(b, ctx)
        if st["challenge"]:
            raise NeedHuman("the Dot page is showing a Cloudflare check; the user must pass it by hand in the "
                            "dotbot Firefox window (do not retry automatically)")
        if st["loggedOut"]:
            raise NeedHuman("ChatGPT is logged out in the dotbot Firefox; the user must log in there again")
        if not st.get("typingOnly"):
            return st
        if time.time() - t0 >= secs:
            raise Busy("Dot is currently typing a reply; retry in a few seconds")
        if not logged:
            log("Dot is typing a reply; waiting for it to finish before sending ...")
            logged = True
        await asyncio.sleep(1.5)


async def _find_sent_message_in_room(b, req_id, sentinel):
    """Best-effort lookup of our just-sent message in the room by request_id or sentinel."""
    try:
        rows = await b.get_messages(limit=32)
    except Exception:
        return None
    pat = sentinel_re(sentinel)
    for r in reversed(rows or []):
        if req_id and r.get("request_id") == req_id and r.get("mid"):
            return r
    for r in reversed(rows or []):
        if r.get("self") and r.get("mid") and pat.search(r.get("text") or ""):
            return r
    return None


async def do_send(b, full, sentinel):
    if isinstance(b, DotApiDriver):
        req_id = str(uuid.uuid4())
        rid = str(b.room_id or "").strip()
        try:
            res = await b.send_message(full, request_id=req_id)
        except (RateLimited, NeedHuman):
            raise
        except (
            TimeoutError,
            socket.timeout,
            asyncio.TimeoutError,
            ssl.SSLError,
            http.client.HTTPException,
            urllib.error.URLError,
            OSError,
            RuntimeError,
        ) as exc:
            is_ambiguous = not isinstance(exc, RuntimeError) or bool(re.search(r"HTTP 5\d\d", str(exc)))
            if not is_ambiguous:
                raise
            found = await _find_sent_message_in_room(b, req_id, sentinel)
            rid = str(b.room_id or rid or "").strip()
            url = f"{API_BASE_ORIGIN}/dots/room/{rid}" if rid else f"{API_BASE_ORIGIN}/dots/"
            if found and found.get("mid"):
                if found.get("time"):
                    b._last_sent_created_at = str(found["time"])
                if found.get("account_user_id"):
                    b._last_sent_user_id = str(found["account_user_id"])
                    b._self_account_user_id = str(found["account_user_id"])
                return str(found["mid"]), url, []
            raise Unconfirmed(f"API POST /messages 未确认（{exc}）") from exc
        self_mid = str(res.get("id") or "").strip() or None
        rid = str(res.get("room_id") or b.room_id or rid or "").strip()
        url = f"{API_BASE_ORIGIN}/dots/room/{rid}" if rid else f"{API_BASE_ORIGIN}/dots/"
        if not self_mid:
            found = await _find_sent_message_in_room(b, res.get("request_id") or req_id, sentinel)
            if found and found.get("mid"):
                self_mid = str(found["mid"])
                if found.get("time") and not b._last_sent_created_at:
                    b._last_sent_created_at = str(found["time"])
                if found.get("account_user_id"):
                    b._last_sent_user_id = str(found["account_user_id"])
                    b._self_account_user_id = str(found["account_user_id"])
            else:
                raise Unconfirmed("API POST /messages 返回成功但缺少消息 id")
        return self_mid, url, []
    ctx = await find_dot_ctx(b)
    await wait_composer(b, ctx)
    st = await wait_not_typing(b, ctx)
    if st["composerText"]:
        log("composer had leftover text; clearing it")
        await b.fn(ctx, JS_CLEAR)
    lines = full.split("\n")
    await b.fn(ctx, JS_FOCUS_END)
    for i, line in enumerate(lines):
        if line:
            if not await b.fn(ctx, JS_INSERT, line):
                await b.fn(ctx, JS_CLEAR)
                raise RuntimeError("insertText was rejected by the composer; nothing was sent")
        if i < len(lines) - 1:
            await b.shift_enter(ctx)
    try:
        st = await wait_not_typing(b, ctx)
    except Busy:  # Dot started a long reply while we typed: take our text out again, nothing was sent
        await b.fn(ctx, JS_CLEAR)
        raise
    if norm(st["composerText"]) != norm(full):
        await b.fn(ctx, JS_CLEAR)
        raise RuntimeError("composer text mismatch after typing; cleared it, nothing was sent")
    before = {r["mid"] for r in st["rows"]}
    baseline_alerts = [a.strip() for a in (st.get("alerts") or []) if isinstance(a, str) and a.strip()]
    await b.enter(ctx)
    self_mid = None
    for k in range(40):
        await asyncio.sleep(0.5)
        await b.fn(ctx, JS_SCROLL_BOTTOM)
        st = await page_state(b, ctx)
        for r in st["rows"]:
            if r["self"] and r["mid"] not in before and sentinel in (r["text"] or ""):
                self_mid = r["mid"]
        if self_mid:
            break
        if k == 10 and norm(st["composerText"]) == norm(full):
            log("Enter did not send; clicking the Send button")
            await b.fn(ctx, JS_CLICK_SEND)
    if not self_mid:
        raise Unconfirmed("the message did not show up in the Dot conversation after sending")
    return self_mid, st["url"], baseline_alerts


def _start_round_unlocked(task, new, spec):
    """Unlocked body of start_round (caller must hold records_lock)."""
    if not new:
        task = load_task(task["tid"])
        if task["rounds"] and not task["rounds"][-1].get("finished"):
            raise SystemExit(f"task {task['tid']} round {task['rounds'][-1]['n']} has not finished yet; "
                             f"first run: dotctl wait {task['tid']}")
        # A retry, or a close racing a queued follow-up, must not inherit a
        # prior closure. Reservation and cleanup share the records lock.
        task["closed"] = None
        if task.get("status") in ("closed", "done"):
            task.pop("status")
    spec = dict(spec, guide=publish_guide(task.get("workdir")))
    rnd = make_round(task, spec)
    for a in rnd.get("astras") or []:
        text = render_brief(task, rnd, a)
        Path(a["brief"]).parent.mkdir(parents=True, exist_ok=True)
        Path(a["brief"]).write_text(text)
        if len(text) > LONG_BRIEF:
            log(f"brief {a['brief']} is {len(text)} chars; consider `dotctl note {task['tid']} --summary` "
                "to condense the background")
    save_task(task)
    return task, rnd


def start_round(task, new, spec):
    """Record round n, write its task briefs and the context document before the message goes out (the message
    points the Astras at the briefs)."""
    with records_lock():
        return _start_round_unlocked(task, new, spec)


def drop_round(tid, n, new):
    """Undo a definitely unsent round. False means the caller must not retry it."""
    with records_lock():
        task = load_json(task_path(tid)) or {}
        rnd = next((r for r in task.get("rounds", []) if r["n"] == n), None)
        if not rnd or rnd.get("finished") or rnd.get("status") == "abandoned":
            return False
        _remove_active_unlocked(tid, n, port=round_port(rnd), driver=rnd.get("driver"),
                                account_id=rnd.get("account_id"), room_id=rnd.get("room_id"))
        for a in rnd.get("astras") or []:
            Path(a["brief"]).unlink(missing_ok=True)
        task["rounds"].remove(rnd)
        if new and not task["rounds"]:
            task_path(tid).unlink(missing_ok=True)
            Path(task["doc"]).unlink(missing_ok=True)
        else:
            save_task(task)
        return True


def read_file_arg(path):
    if not path:
        return None
    text = sys.stdin.read() if path == "-" else Path(path).read_text()
    return text.strip("\n") or None


def preview(task, spec):
    """--dry-run: print the chat message and the briefs this round would get; write nothing."""
    task = copy.deepcopy(task)
    rnd = make_round(task, dict(spec, guide=bool(astra_guide(task.get("workdir")))))
    print(f"===== 发给 Dot 的消息（{rnd['mode']} 模式，{len(full_message(rnd))} 字）=====\n")
    print(full_message(rnd))
    for a in rnd.get("astras") or []:
        text = render_brief(task, rnd, a)
        print(f"\n===== 任务书 {a['brief']}（{len(text)} 字）=====\n")
        print(text)
    return EXIT_DONE


def cmd_send(args, request):
    tasks = []
    for f in args.astra or []:
        text = read_file_arg(f)
        if not text:
            raise SystemExit(f"--astra {f}: empty file")
        tasks.append(text)
    if args.count and tasks and args.count != len(tasks):
        raise SystemExit(f"-n {args.count} does not match the {len(tasks)} --astra files (one per Astra)")
    if not request.strip() and not tasks:
        raise SystemExit("empty request: pass -f FILE (or stdin), or one --astra FILE per Astra")
    model = norm_model(args.model)
    spec = {"request": request, "tasks": tasks, "count": args.count or len(tasks) or 1,
            "model": model, "effort": norm_effort(args.effort, model), "inline": args.inline, "solo": args.solo,
            "fresh": args.fresh, "readonly": args.readonly, "overlap_ok": args.allow_overlap}
    if args.task:
        if args.goal or args.project or args.workdir or args.title:
            raise SystemExit("--goal/--title/--project/--workdir are for a new task; for a later round put new "
                             "background into the request, --review, or `dotctl note TID --summary`")
        tid, _ = parse_ref(args.task)
        review = read_file_arg(args.review)
        if args.dry_run:
            task = load_task(tid)
            if review:
                add_note(task, f"{_host_name()} 审核意见", review)
            return preview(task, dict(spec, peers=active_peers(task, read_all_active())))
        prev = load_task(tid)["rounds"]
        if prev and recheck_late(tid, prev[-1]["n"]):  # late results belong in this round's briefs
            log(f"late replies of {tid} R{prev[-1]['n']} were added; `dotctl show {tid}` has them")
        with task_txn(tid) as task:
            last = task["rounds"][-1] if task["rounds"] else None
            if last and not last.get("finished"):
                raise SystemExit(f"task {tid} round {last['n']} has not finished yet; first run: dotctl wait {tid}")
            if review:
                add_note(task, f"{_host_name()} 审核意见", review)
            task["closed"] = None
        new = False
    else:
        if args.review:
            raise SystemExit("--review needs --task TID (it is a note on the previous round)")
        workdir = Path(args.workdir or os.getcwd()).resolve()
        project = safe_name(args.project) if args.project else detect_project(workdir)
        goal = read_file_arg(args.goal)
        task = new_task(project, workdir, goal, (args.title or auto_title([goal, request, *tasks])).strip())
        new = True
        if not in_dot_root(workdir):
            log(f"note: {workdir} is outside {DOT_ROOT}; Dot cannot reach files there")
        if args.dry_run:
            return preview(task, dict(spec, peers=active_peers(task, read_all_active())))
    auto_clean_scratch()
    return dispatch(task, new, spec, args.queue_wait, serial=args.serial, max_concurrent=args.max_concurrent)


def dispatch(task, new, spec, queue_wait, serial=False, max_concurrent=MAX_CONCURRENT):
    """Wait for a free slot (at most `max_concurrent` running rounds on this account, 1 with --serial; a round that
    may change files also waits while another task in the same project on ANY account has a round running that may
    change files) and for Dot to stop typing; then record the round, write its briefs and send it."""
    limit = 1 if serial else max(1, int(max_concurrent or MAX_CONCURRENT))
    t0, announced = time.time(), None
    while True:
        gap_wait, why = 0.0, None
        with bidi_lock():
            reserved = False
            with records_lock():
                all_active = read_all_active()
                active = _api_scope(all_active, dispatching=True) if is_api_mode() else read_active()
                peers = active_peers(task, all_active)
                writers = [p for p in peers if not p["readonly"]]
                peers += recent_peers(task, all_active)
                if len(active) >= limit:
                    why = f"Dot concurrency limit ({limit}) reached with " + ", ".join(
                        f"{x['tid']} R{x.get('round')} ({int((time.time() - float(x.get('since', 0))) // 60)} min)"
                        for x in active)
                elif writers and not spec.get("readonly") and not spec.get("overlap_ok"):
                    why = ("another task may be changing files in the same project ("
                           + ", ".join(f"{p['tid']} R{p['n']}" for p in writers)
                           + "); this round may change files too (pass --readonly if it only reads)")
                else:
                    if active:
                        rem = SEND_GAP_SECS - (time.time() - max(float(x.get("since", 0)) for x in active))
                        if rem > 0.2:
                            gap_wait = rem
                    if gap_wait <= 0:
                        task, rnd = _start_round_unlocked(task, new, dict(spec, peers=peers))
                        tid, n = task["tid"], rnd["n"]
                        # Reserve active slot atomically under records_lock to prevent cross-port write TOCTOU.
                        _add_active_unlocked(tid, n, rnd)
                        reserved = True
            if reserved:
                full = full_message(rnd)
                if len(full) > LONG_MESSAGE:
                    log(f"the message is {len(full)} chars; long background belongs in --goal / --astra / --review")

                used_room_id = [POOL_ROOM_ID or ROOM_ID or None]
                used_sent_meta = {}

                async def runner():
                    async with make_driver() as b:
                        try:
                            return await do_send(b, full, rnd["sentinel"])
                        finally:
                            if isinstance(b, DotApiDriver):
                                if b.room_id:
                                    used_room_id[0] = b.room_id
                                if b._last_sent_created_at:
                                    used_sent_meta["sent_created_at"] = b._last_sent_created_at
                                if b._last_sent_user_id:
                                    used_sent_meta["self_account_user_id"] = b._last_sent_user_id
                sent = True
                baseline_alerts = []
                try:
                    res = asyncio.run(runner())
                    if isinstance(res, tuple) and len(res) == 3:
                        self_mid, url, baseline_alerts = res
                    else:
                        self_mid, url = res
                except Unconfirmed as exc:
                    log(f"{exc}; it may still have gone out. `dotctl wait {tid}` looks for it by its end marker")
                    self_mid, url = None, None
                except RateLimited as exc:
                    report_aid = str(current_account_id() or POOL_ACCOUNT_ID or ACCOUNT_ID or "").strip()
                    if report_aid:
                        qres = _report_studio_quota_limit(
                            account_id=report_aid,
                            text=str(exc),
                            reason=f"task {tid} round {n} HTTP 429 rate limit",
                        )
                        qsw = ({"switched": bool(qres.get("switched")),
                                "active_account": qres.get("active_account"),
                                "message": qres.get("message")}
                               if isinstance(qres, dict) else {"switched": False})
                        if qsw.get("switched") and isinstance(qsw.get("active_account"), dict):
                            _ensure_studio_account_launched(qsw["active_account"], wait_secs=15)
                        q_status_text = f"账号额度已用完（{exc}；已上报号池）"
                    else:
                        qsw = {"switched": False, "unreported": True}
                        q_status_text = f"账号额度已用完（{exc}；本轮未绑定号池账号，未上报限额）"
                    task = finish_round(tid, n, "quota", q_status_text, [], refusal=None, quota_switch=qsw)
                    rnd = get_round(task, n)
                    print(round_output(task, rnd))
                    raise
                except Busy as exc:  # Dot kept typing another task's reply: nothing went out, queue again
                    if not drop_round(tid, n, new):
                        raise  # release or another waiter already committed a terminal record
                    task["rounds"] = [r for r in task["rounds"] if r["n"] != n]
                    sent, why = False, str(exc)
                except BaseException:
                    drop_round(tid, n, new)
                    raise
                if sent:
                    old_port = round_port(rnd)
                    old_driver = rnd.get("driver")
                    old_account_id = rnd.get("account_id")
                    old_room_id = rnd.get("room_id")
                    with records_lock():
                        task = load_task(tid)
                        cur_rnd = get_round(task, n)
                        if cur_rnd.get("finished") or cur_rnd.get("status") == "abandoned":
                            _remove_active_unlocked(tid, n, port=old_port, driver=old_driver,
                                                    account_id=old_account_id, room_id=old_room_id)
                            log(f"task {tid} round {n} was already {cur_rnd.get('status') or 'finished'} "
                                "while sending; preserving terminal state")
                            return tid, n
                        r_upd = {"status": "running", "self_mid": self_mid, "sent_at": time.time(),
                                 "account_id": current_account_id() or POOL_ACCOUNT_ID or ACCOUNT_ID or None,
                                 "account_label": current_account_label() or None,
                                 "driver": current_driver(),
                                 "room_id": used_room_id[0],
                                 "port": PORT,
                                 "baseline_alerts": list(baseline_alerts)}
                        if used_sent_meta.get("sent_created_at"):
                            r_upd["sent_created_at"] = used_sent_meta["sent_created_at"]
                        if used_sent_meta.get("self_account_user_id"):
                            r_upd["self_account_user_id"] = used_sent_meta["self_account_user_id"]
                        if url:
                            r_upd["dot_url"] = url
                            task["dot_url"] = url
                        cur_rnd.update(r_upd)
                        rnd = cur_rnd
                        save_task(task)
                        _migrate_active_unlocked(tid, n, rnd, old_port, old_driver, old_account_id, old_room_id)
                    if rnd.get("companion"):
                        log(f"one Astra asked: added read-only companion Astra {rnd['companion']} "
                            "(Dot does not start a single new Astra)")
                    if peers:
                        log("same project, running at the same time: "
                            + ", ".join(f"{p['tid']}-R{p['n']}{' (read-only)' if p['readonly'] else ''}"
                                        for p in peers) + " (the briefs say so)")
                    if active:
                        others = ", ".join(f"{x['tid']}-R{x.get('round')}" for x in active)
                        log(f"sent task {tid} round {n} concurrently with {others}; context document: {task['doc']}")
                    else:
                        log(f"sent task {tid} round {n}; context document: {task['doc']}")
                    return tid, n
        if gap_wait > 0:
            time.sleep(min(gap_wait, 3.0))
            continue
        if time.time() - t0 >= queue_wait:
            raise Busy(f"{why}; retry later")
        if announced != why:
            log(f"{why}; queueing ...")
            announced = why
        time.sleep(10)


# ---------------------------------------------------------------- wait

def _dedupe_rows_keep_newest(rows):
    """Deduplicate rows by non-empty `mid`, keeping the latest occurrence."""
    last_idx = {}
    for i, r in enumerate(rows or []):
        mid = r.get("mid")
        if mid:
            last_idx[mid] = i
    out = []
    for i, r in enumerate(rows or []):
        mid = r.get("mid")
        if not mid or last_idx[mid] == i:
            out.append(r)
    return out


def _prepend_older_page_rows(older_rows, newer_rows):
    """Prepend `older_rows` before `newer_rows`, deduplicating by `mid` so newer page entries win."""
    clean_newer = _dedupe_rows_keep_newest(newer_rows)
    newer_mids = {r["mid"] for r in clean_newer if r.get("mid")}
    clean_older = [
        r for r in _dedupe_rows_keep_newest(older_rows)
        if not r.get("mid") or r["mid"] not in newer_mids
    ]
    return clean_older + clean_newer


async def collect_after(b, tid, n, cache):
    """Rows after our message; fills `cache` (mid -> text), scrolling virtualized rows into view when needed."""
    rnd = get_round(load_task(tid), n)
    if isinstance(b, DotApiDriver):
        if rnd.get("room_id") and not b.room_id:
            b.room_id = str(rnd["room_id"]).strip()
        if rnd.get("self_account_user_id") and not b._self_account_user_id:
            b._self_account_user_id = str(rnd["self_account_user_id"]).strip()
        st = {
            # Taken inside the account session lock, not when this waiter first
            # loads a task or later obtains the independent commit lock.
            "api_read_ns": time_ns(),
            "typing": False,
            "typingOnly": False,
            "working": False,
            "alerts": [],
            "challenge": False,
            "loggedOut": False,
            "rows": [],
            "anchor_slid": False,
            "window_incomplete": False,
        }

        # Reject the MID for the entire cursor walk, not only this page.
        conflicted_mids = set()

        def _checked_page(items):
            if not isinstance(items, list):
                raise _MessagePageError("消息分页响应不是列表")
            valid = [r for r in items if isinstance(r, dict)
                     and isinstance(r.get("mid"), str) and r["mid"].strip()
                     and isinstance(r.get("self"), bool) and isinstance(r.get("text"), str)
                     and isinstance(r.get("time"), str) and _api_unicode_ok(r["mid"], r["time"], r["text"])]
            # Check the raw page before row-order deduplication. Pages may
            # overlap; older pages never override an already observed MID.
            seen, conflicts = {}, set()
            newer = {row["mid"] for row in st["rows"]}
            for row in valid:
                mid = row["mid"]
                if mid in newer:
                    continue
                stamp = _parse_msg_ts(row["time"])
                key = (mid, stamp if stamp is not None else row["time"])
                value = (row["text"], row["self"], row.get("dot"))
                if seen.setdefault(key, value) != value:
                    conflicts.add(mid)
            if conflicts or b._last_page_meta.get("invalid_items") or len(valid) != len(items):
                st["window_incomplete"] = st["invalid_page"] = True
            conflicted_mids.update(conflicts)
            # A normalized legacy adapter can supply display labels rather
            # than instants. Do not persist those as authoritative times.
            # Raw API timestamps have already passed _valid_api_message.
            return [row if _valid_api_time(row["time"]) else dict(row, time="")
                    for row in valid if row["mid"] not in conflicted_mids]

        async def _read_page(**params):
            try:
                return _checked_page(await b.get_messages(limit=32, **params))
            except (_MessagePageError, json.JSONDecodeError) as exc:
                # Keep valid newer rows if a concurrent finish races a broken
                # older page; a bad envelope cannot turn them into success.
                if params:
                    current = get_round(load_task(tid), n)
                    if current.get("finished") or current.get("api_window") != rnd.get("api_window"):
                        st["invalid_page"] = st["window_incomplete"] = True
                        return []
                exc.api_read_ns = st["api_read_ns"]
                raise

        rows = _dedupe_rows_keep_newest(await _read_page())
        st["rows"] = rows
        rid = str(b.room_id or rnd.get("room_id") or "").strip()
        st["url"] = f"{API_BASE_ORIGIN}/dots/room/{rid}" if rid else f"{API_BASE_ORIGIN}/dots/"

        def _locate_anchor(cur_rows):
            found_idx = next((i for i, r in enumerate(cur_rows) if rnd.get("self_mid") and r["mid"] == rnd["self_mid"]), None)
            if found_idx is not None:
                return found_idx
            pat = sentinel_re(rnd["sentinel"])
            for i in range(len(cur_rows) - 1, -1, -1):
                if not cur_rows[i]["self"]:
                    continue
                txt = cur_rows[i]["text"] or ""
                if pat.search(txt):
                    with task_txn(tid) as task:
                        get_round(task, n)["self_mid"] = cur_rows[i]["mid"]
                    return i
            return None

        idx = _locate_anchor(rows)
        # If self_mid slid past the first page (max 32 msgs/page) and API provides a pagination cursor, look back up to 3 pages.
        seen_cursors = set()
        for _ in range(3):
            if idx is not None:
                break
            next_cur = b._last_page_meta.get("next_cursor")
            if next_cur is not None and (not isinstance(next_cur, str) or not _api_unicode_ok(next_cur)):
                st["invalid_page"] = st["window_incomplete"] = True
                break
            if not (b._last_page_meta.get("has_more") and next_cur) or next_cur in seen_cursors:
                break
            seen_cursors.add(next_cur)
            older_rows = await _read_page(
                cursor=next_cur, cursor_param=b._last_page_meta.get("cursor_param") or "cursor",
            )
            # A rejected overlap can still have a usable next cursor.
            if not older_rows and not b._last_page_meta.get("has_more"):
                break
            rows = _prepend_older_page_rows(older_rows, rows)
            st["rows"] = rows
            idx = _locate_anchor(rows)

        if idx is None and b._last_page_meta.get("has_more"):
            st["window_incomplete"] = True

        if idx is None:
            tmp_cache = dict(cache)
            for r in rows:
                if r.get("text"):
                    tmp_cache[r["mid"]] = r["text"]
            matched_own = own_rows(rows, tmp_cache, rnd, tid, concurrent=True)
            has_strong_match = any(how in ("sentinel", "header", "code") for _, how in matched_own)
            sent_ts = _parse_msg_ts(rnd.get("sent_created_at"))
            if sent_ts is None and rnd.get("sent_at"):
                sent_ts = _parse_msg_ts(rnd["sent_at"])
            row_ts = [_parse_msg_ts(r.get("time")) for r in rows]
            numeric_row_ts = [t for t in row_ts if t is not None]
            window_after_send = bool(sent_ts is not None and numeric_row_ts and min(numeric_row_ts) >= sent_ts - 1)
            if cache or has_strong_match or window_after_send:
                st["anchor_slid"] = True
                if sent_ts is not None:
                    after = [
                        r for r, t in zip(rows, row_ts)
                        if (t is None or t >= sent_ts - 1) or r["mid"] in cache or any(mr["mid"] == r["mid"] for mr, _ in matched_own)
                    ]
                else:
                    after = [r for r, _ in matched_own] if has_strong_match else list(rows)
                for r in after:
                    txt = r["text"]
                    if txt and txt != cache.get(r["mid"]):
                        cache[r["mid"]] = txt
                return after, st
            return None, st

        after = rows[idx + 1:]
        for r in after:
            txt = r["text"]
            if txt and txt != cache.get(r["mid"]):
                cache[r["mid"]] = txt
        return after, st
    if rnd.get("dot_url"):
        with contextlib.suppress(AttributeError):
            b.dot_url = rnd["dot_url"]
    ctx = await find_dot_ctx(b)
    await wait_composer(b, ctx)
    await b.fn(ctx, JS_SCROLL_BOTTOM)
    st = await page_state(b, ctx)
    rows = st["rows"]
    idx = next((i for i, r in enumerate(rows) if rnd.get("self_mid") and r["mid"] == rnd["self_mid"]), None)
    if idx is None:
        # The optimistic message id is replaced once the server acks it; re-locate our row by its end marker.
        pat = sentinel_re(rnd["sentinel"])
        for i in range(len(rows) - 1, -1, -1):
            if not rows[i]["self"]:
                continue
            txt = rows[i]["text"] or await b.fn(ctx, JS_READ_ROW, rows[i]["mid"]) or ""
            if pat.search(txt):
                idx = i
                with task_txn(tid) as task:
                    get_round(task, n)["self_mid"] = rows[i]["mid"]
                break
    if idx is None:
        return None, st
    after = rows[idx + 1:]
    for k, r in enumerate(after):
        txt = r["text"]
        if txt and txt != cache.get(r["mid"]):
            cache[r["mid"]] = txt
        elif not txt and not cache.get(r["mid"]):
            cache[r["mid"]] = await b.fn(ctx, JS_READ_ROW, r["mid"]) or ""
    await b.fn(ctx, JS_SCROLL_BOTTOM)
    return after, st


_ANY_CODE_RE = re.compile(r"KD-[0-9A-F]{8}", re.I)
_ANY_SENTINEL_RE = re.compile(r"DOT-DONE-(T[0-9A-F]{6}-R\d+)(?!\d)", re.I)
_TID_IN_RE = re.compile(r"(?<![0-9A-Za-z])(T[0-9A-F]{6})(?![0-9A-Za-z])", re.I)
_BRACKET_RE = re.compile(r"【([^】\n]{0,80})】")
_ROUND_AFTER_TID = re.compile(r"\s*[-－–]?\s*R(\d+)(?!\d)", re.I)
_ROUND_CN = re.compile(r"第\s*(\d+)\s*轮")
STRONG = ("sentinel", "header", "code", "mention", "solo")  # how a row was found to be ours; others are inferred


def header_of(text):
    """(task id, round or None) named in a 【…】 bracket on the message's first non-empty line, else None."""
    for line in (text or "").split("\n"):
        s = line.strip()
        if not s:
            continue
        for b in _BRACKET_RE.finditer(s):
            m = _TID_IN_RE.search(b.group(1))
            if m:
                r = _ROUND_AFTER_TID.match(b.group(1)[m.end():]) or _ROUND_CN.search(b.group(1))
                return m.group(1).upper(), (int(r.group(1)) if r else None)
        return None  # only the first line counts: a task id further down is a mention, not a header
    return None


def tids_mentioned(text):
    """{(task id, round or None)} for every task id anywhere in the text."""
    out = set()
    for m in _TID_IN_RE.finditer(text or ""):
        r = _ROUND_AFTER_TID.match(text[m.end():m.end() + 8])
        out.add((m.group(1).upper(), int(r.group(1)) if r else None))
    return out


def sentinel_alone(text, sentinel):
    """Our end marker as the end signal: on a line of its own, or ending the message's last line (markdown marks
    around it allowed); not when it is only quoted inside a sentence."""
    pat = re.escape(sentinel) + r"(?!\d)[\s*_`。.]*$"
    if re.search(r"(?m)^[\s*_`>#-]*" + pat, text or ""):
        return True
    last = next((x for x in reversed((text or "").strip().split("\n")) if x.strip()), "")
    return bool(re.search(pat, last))


def own_rows(after, cache, rnd, tid, concurrent):
    """Our round's Dot rows among `after` (the rows after our message) as [(row, how)].

    how: sentinel (our end marker), header (our 【任务 T…-Rn】 on the first line), code (one of our check codes),
    mention (only our task id appears in it), solo (untagged while no other round can be posting) - all certainly
    ours; sticky (untagged, continues a message of ours) and first (untagged, right after our message) are ours by
    position only. A header, check code or end marker of another round makes a message theirs, whatever it mentions."""
    n = rnd["n"]
    my_pat = sentinel_re(rnd["sentinel"])
    my_codes = {a["code"].upper() for a in (rnd.get("astras") or []) if a.get("code")}

    def mine(t, r):
        return t == tid and (r is None or r == n)

    out, prev = [], None  # owner of the previous row: None (our own message) / self / mine / other / unknown
    for r in after or []:
        if r["self"]:
            prev = "self"
            continue
        if r.get("dot") is False:
            prev = "unknown"
            continue
        txt = cache.get(r["mid"]) or ""
        if not txt:
            continue
        up = norm(txt).upper()
        owner, how = "unknown", None
        head = header_of(txt)
        other_marks = ({m.group(0).upper() for m in _ANY_CODE_RE.finditer(up)} - my_codes
                       or {m.group(1).upper() for m in _ANY_SENTINEL_RE.finditer(txt)} - {f"{tid}-R{n}"})
        if head and not mine(*head):
            owner = "other"  # another task's / round's header wins, whatever the message mentions
        elif sentinel_alone(txt, rnd["sentinel"]):
            owner, how = "mine", "sentinel"
        elif head and head[1] is None and other_marks and not any(c in up for c in my_codes):
            owner = "other"  # 【任务 T…】 without a round, but carrying another round's check code / end marker
        elif head:
            owner, how = "mine", "header"
        elif my_codes and any(c in up for c in my_codes):
            owner, how = "mine", "code"
        elif other_marks:
            owner = "other"
        else:
            tags = tids_mentioned(txt)
            ours = {x for x in tags if mine(*x)}
            if tags and ours == tags:
                owner, how = "mine", "mention"
            elif tags and not ours:
                owner = "other"
            elif not concurrent:
                owner, how = "mine", "solo"
            elif prev in ("mine", "other"):
                owner, how = prev, ("sticky" if prev == "mine" else None)
            elif prev is None:
                owner, how = "mine", "first"
        if owner == "mine":
            out.append((r, how))
        prev = owner
    return out


def to_messages(own, cache, sentinel, *, api_read_ns=None):
    pat = sentinel_re(sentinel)
    out = []
    for r, how in own or []:
        raw = cache.get(r["mid"]) or ""
        if api_read_ns is not None:
            raw = r.get("text") or ""  # never treat a cached-only body as a fresh API read
        text = pat.sub("", raw).strip()
        # A marker-only edit is a deletion for this MID, not a missing reply.
        clear = api_read_ns is not None and how == "sentinel" and bool(pat.search(raw))
        if text or (clear and r.get("mid")):
            m = {"time": r["time"], "self": r["self"], "text": text}
            if r.get("mid"):
                m["mid"] = r["mid"]
                if api_read_ns is not None:
                    m["_read_ns"] = api_read_ns
            if how not in STRONG:
                m["inferred"] = True
            out.append(m)
    return out


def _merge_api_mid(rnd, state, old, old_ns, row, seq):
    """Join one observation, even if a later one reached disk first.

    Before the first verified answer a draft timestamp may be speculative
    (R10). The first coded read can reset that clock, never a later one, and
    never after a deletion. A delayed *earlier* code can move this boundary
    back. Keep only the suffix maxima of provisional drafts needed for that
    case, not a growing log of every poll or the withdrawn answer text.
    """
    def codes(m):
        if "_verified" in m:
            return set(m["_verified"])
        return {i for i, ok in (code_checks(rnd, [m]) or {}).items() if ok}

    def rank(item):
        ns, m = item
        stamp = _parse_msg_ts(m.get("time"))
        return (stamp is not None, stamp or 0, ns)

    def observe(ns, m):
        present = codes(m)
        if present:
            state["first_code_ns"] = min(ns, state.get("first_code_ns", ns))
            state["codes"] = sorted(set(state.get("codes", ())) | present)
        attr = "first_body_ns" if m["text"] else "first_clear_ns"
        state[attr] = min(ns, state.get(attr, ns))
        if ns >= state.get("last_ns", 0):
            state.update(last_ns=ns, last_coded=bool(present))

    candidates = dict(state.pop("frontier", ()))
    if "winner_ns" in state:
        # A scrubbed nonempty winner has no visible row, just like a
        # marker-only edit. Preserve its classification, not a fake clear.
        missing = state.pop("missing_body_codes", None)
        prior = old or dict(mid=row["mid"], text="", self=False, time=state["winner_time"])
        if not old and missing is not None:
            prior.update(text=" ", _verified=missing)
        candidates[state["winner_ns"]] = prior
    elif old:
        state["initial"] = True
        observe(old_ns, old)
        candidates[old_ns] = old
    observe(seq, row)
    candidates[seq] = row

    first_code, first_clear = state.get("first_code_ns"), state.get("first_clear_ns")
    # An earlier marker arriving late can invalidate a previously eligible
    # code. Keep suffix maxima for *all* possible effective boundaries. A
    # dominated row can never win a suffix containing its later replacement.
    frontier = []
    for ns in sorted(candidates, reverse=True):
        item = (ns, candidates[ns])
        if not frontier or rank(item) > rank(frontier[-1]):
            frontier.append(item)
    # A stale marker can precede the first effective correction. Remember
    # which coded read actually cleared the previous deletion watermark:
    # a later withdrawal must not make pre-correction drafts eligible again.
    # Keep only increasing timestamp barriers (no withdrawn text). Inserting
    # an earlier read can invalidate a barrier, never a dominated observation.
    barriers = {s: (stamp, coded) for s, stamp, coded in state.get("barriers", ())}
    for ns, candidate in candidates.items():
        coded = bool(codes(candidate))
        if coded or not candidate["text"]:
            barriers[ns] = (candidate.get("time"), coded)
    skyline = []
    maximum = None
    for ns, (stamp, coded) in sorted(barriers.items()):
        parsed = _parse_msg_ts(stamp)
        key = (parsed is not None, parsed or 0, coded)
        if maximum is None or key > maximum:
            skyline.append([ns, stamp, coded])
            maximum = key
    state["barriers"] = skyline
    correction = next((ns for ns, _, coded in skyline if coded), None)
    if first_code is not None and (first_clear is None or first_code <= first_clear):
        correction = first_code  # includes protected legacy records
    state["correction_ns"] = correction
    winner = next(item for item in reversed(frontier)
                  if correction is None or item[0] >= correction)
    ns, body = winner
    if len(frontier) > 1:
        # A body older than an already preceding code/clear cannot win any
        # future suffix: intervening valid corrections also meet that floor.
        # In particular, stale polls after a code must not grow a body log.
        keep, i, floor = [], 0, None
        for s, candidate in reversed(frontier):
            while i < len(skyline) and skyline[i][0] <= s:
                t = _parse_msg_ts(skyline[i][1])
                floor = (t is not None, t or 0)
                i += 1
            if s != ns and (floor is None or rank((s, candidate))[:2] >= floor):
                keep.append([s, candidate])
        if keep:
            state["frontier"] = keep
    state.update(winner_ns=ns, winner_time=body.get("time"),
                 max_ts=frontier[-1][1].get("time"))
    if not body["text"]:
        state["effective_clear"] = [ns, body.get("time")]
    if "_verified" in body:
        state["missing_body_codes"] = body["_verified"]
    cleared = not body["text"] and state.get("first_body_ns", ns) < ns
    state["downgraded"] = cleared or "_verified" in body or bool(set(state.get("codes", ())) - codes(body))
    return body


def _api_row_digest(row, *, legacy=False):
    # Use the same instant as the wire-page comparison. Keep the displayed
    # value unchanged and recognize older hashes over the raw time string.
    stamp = row.get("time")
    if not legacy:
        parsed = _parse_msg_ts(stamp)
        if parsed is not None:
            stamp = format(parsed, "f") if parsed else "0"
            if "." in stamp:
                stamp = stamp.rstrip("0").rstrip(".")
    content = [stamp, row.get("text"), bool(row.get("inferred"))]
    return hashlib.sha256(json.dumps(content, separators=(",", ":")).encode()).hexdigest()


def _same_api_row(a, b):
    return a == b or (a.get("self") is b.get("self") and _api_row_digest(a) == _api_row_digest(b))


def _rollback_row(rnd, row):
    # Recompute earlier floors without archiving withdrawn coded replies.
    if row is None or "_verified" in row:
        return row
    verified = [k for k, ok in (code_checks(rnd, [row]) or {}).items() if ok]
    return dict(row, text=" ", _verified=verified) if verified else row


def _sample_coords(span):
    """Expand one exact span only when splitting or verifying an old key."""
    start, _, delta, change, size = span
    yield start
    if isinstance(delta, int):
        for i in range(1, size):
            yield start + i * delta + i * (i - 1) // 2 * change
        return
    if isinstance(delta, str):
        # Non-periodic spans are chunked. Never decompress unbounded records.
        data = zlib.decompressobj().decompress(base64.b64decode(delta), 4096 * 22)
        delta = [int(v) for v in data.split()]
        if len(delta) != size - 1:
            raise _ReceiptError("退役读取摘要损坏")
    for i in range(size - 1):
        start += delta[i % len(delta)]
        yield start


def _pack_api_coords(coords):
    """Encode a bounded ordered block, preserving membership, not a range."""
    lo, hi, n = coords[0], coords[-1], len(coords)
    gaps = [b - a for a, b in zip(coords, coords[1:])]
    delta = gaps[0] if gaps else 0
    change = gaps[1] - delta if n > 2 else 0
    if all(g == delta + i * change for i, g in enumerate(gaps)):
        return [lo, hi, delta, change, n]
    for width in range(2, min(64, len(gaps) // 2) + 1):
        if gaps[width] == delta and gaps[width:] == gaps[:-width]:
            return [lo, hi, gaps[:width], 0, n]
    packed = b" ".join(str(g).encode() for g in gaps)
    return [lo, hi, base64.b64encode(zlib.compress(packed)).decode(), 0, n]


def _retire_api_run(history, digest, run):
    """Exact membership without an interval cutoff or one object per poll.

    Keep arithmetic spans, learn repeating jitter as a stride cycle, and
    losslessly pack non-periodic deltas in bounded blocks. Gaps stay open.
    """
    spans = history.setdefault("samples", {}).setdefault(digest, [])
    lo, hi, step = run[:3]
    count = (hi - lo) // step + 1
    if spans and lo <= spans[-1][1]:
        # A reverse stream can extend even an unbounded regular/cyclic span
        # at the left edge in O(1), rotating the phase of a jitter cycle.
        start, end, delta, change, size = spans[0]
        if count == 1 and lo < start:
            gap = start - lo
            if isinstance(delta, int) and gap == delta - change:
                spans[0] = [lo, end, gap, change, size + 1]
                return
            if isinstance(delta, list) and gap == delta[-1]:
                spans[0] = [lo, end, delta[-1:] + delta[:-1], 0, size + 1]
                return
        # Repack neighboring blocks in coordinate order after an insertion.
        # Never expand a long formula span, nor allocate per missing stamp.
        spans.sort(key=lambda span: span[0])
        if count > 4096:
            spans.append([lo, hi, step, 0, count])
            spans.sort(key=lambda span: span[0])
            return
        right = next((i for i, span in enumerate(spans) if span[0] > lo), len(spans))
        left = right
        total = count
        while left and total + spans[left - 1][4] <= 4096:
            left -= 1
            total += spans[left][4]
        while right < len(spans) and total + spans[right][4] <= 4096:
            total += spans[right][4]
            right += 1
        coords = set(range(lo, hi + 1, step))
        for span in spans[left:right]:
            coords.update(_sample_coords(span))
        spans[left:right] = [_pack_api_coords(sorted(coords))]
        return
    if count > 2 and (not spans or count > 4096):
        if spans and spans[-1][2:4] == [step, 0] and spans[-1][1] + step == lo:
            spans[-1][1] = hi
            spans[-1][4] += count
        else:
            spans.append([lo, hi, step, 0, count])
        return
    # Short regular bursts separated by jitter must compact too, not one
    # JSON object per burst. The range is bounded even for very long runs.
    for stamp in range(lo, hi + 1, step):
        if spans and stamp > spans[-1][1]:
            start, end, delta, change, size = spans[-1]
            gap = stamp - end
            if isinstance(delta, int):
                if size == 1:
                    delta = gap
                if size == 2:
                    change = gap - delta
                if gap == delta + (size - 1) * change:
                    spans[-1] = [start, stamp, delta, change, size + 1]
                    continue
            if isinstance(delta, list) and gap == delta[(size - 1) % len(delta)]:
                spans[-1] = [start, stamp, delta, 0, size + 1]
                continue
            if size < 4096:
                if isinstance(delta, str):
                    packed = zlib.decompressobj().decompress(base64.b64decode(delta), 4096 * 22)
                else:
                    coords = list(_sample_coords(spans[-1]))
                    packed = b" ".join(str(b - a).encode() for a, b in zip(coords, coords[1:]))
                packed += b" " + str(gap).encode()
                if size <= 128 and size % 2 == 0:
                    gaps = packed.split()
                    k = size // 2
                    if gaps[:k] == gaps[k:]:
                        spans[-1] = [start, stamp, list(map(int, gaps[:k])), 0, size + 1]
                        continue
                spans[-1] = [start, stamp, base64.b64encode(zlib.compress(packed)).decode(), 0, size + 1]
                continue
        spans.append([stamp, stamp, 0, 0, 1])


def _api_span_edge(span, proofs, through=None, *, index=False):
    """First surviving point, or last at/before through, without filling gaps.

    Formulae and bounded cycles need constant work regardless of run length.
    Only skip actual disputed points; irregular packed chunks are capped at 4096.
    """
    start, end, delta, change, size = span
    first = through is None
    if not first and through < start:
        return None
    edge = start if first else end
    if (first or through >= end) and proofs.get(str(edge), True) is not None:
        return (0 if first else size - 1) if index else edge
    if size == 1:
        return None
    if isinstance(delta, int):
        def at(i):
            return start + i * delta + i * (i - 1) // 2 * change

        if first or through >= end:
            i = 0 if first else size - 1
        elif not change:
            i = (through - start) // delta
        else:
            # Invert the integer quadratic, including decreasing strides.
            linear = 2 * delta - change
            root = math.isqrt(linear * linear + 8 * change * (through - start))
            i = min(size - 1, (root - linear) // (2 * change))
            if at(i) > through:
                i -= 1
    elif isinstance(delta, list):
        prefix = [0]
        for gap in delta:
            prefix.append(prefix[-1] + gap)

        def at(i):
            cycles, offset = divmod(i, len(delta))
            return start + cycles * prefix[-1] + prefix[offset]

        cycles, rest = divmod(0 if first else min(through, end) - start, prefix[-1])
        i = cycles * len(delta) + bisect.bisect_right(prefix, rest) - 1
    else:
        coords = list(_sample_coords(span))
        at = coords.__getitem__
        i = 0 if first else bisect.bisect_right(coords, through) - 1
    while 0 <= i < size:
        stamp = at(i)
        if proofs.get(str(stamp), True) is not None:
            return i if index else stamp
        i += 1 if first else -1
    return None


def _retired_api_proof(history, seq):
    for digest, spans in history.get("samples", {}).items():
        for span in spans:
            if span[0] <= seq <= span[1] and _api_span_edge(span, {}, seq) == seq:
                return digest
    return None


def _api_clear_segment(span, after, through):
    """Exact observed coordinates in (after, through], not the whole interval."""
    start, end, delta, change, size = span
    if after < start and through == end:
        return list(span)
    first = 0 if after < start else _api_span_edge(span, {}, after, index=True) + 1
    last = _api_span_edge(span, {}, through, index=True)
    if first == last:
        return [through, through, 0, 0, 1]
    if isinstance(delta, int):
        start += first * delta + first * (first - 1) // 2 * change
        delta += first * change
    elif isinstance(delta, list):
        cycles, offset = divmod(first, len(delta))
        start += cycles * sum(delta) + sum(delta[:offset])
        delta = delta[offset:] + delta[:offset]
    else:
        # Only irregular chunks may expand, and those are bounded at 4096.
        return _pack_api_coords(list(_sample_coords(span))[first:last + 1])
    return [start, through, delta, change, last - first + 1]


def _remember_api_clear(history, at, when, segment=None):
    # Storage evidence is separate from the editable logical projection.
    # Retain exact provenance (not text), compacting repeated observations.
    clears = history.setdefault("withdrawals", {})
    spans = clears.setdefault("samples", {}).setdefault(when, [])
    if segment:
        part = _api_clear_segment(*segment, at)
        if part[4] > 1:
            # Replaying a compressed clear proves the whole winning portion.
            # Union small overlapping blocks exactly. Long formulae must
            # remain compressed even if a later edit splits a block.
            for old in spans[:]:
                if old[1] < part[0] or part[1] < old[0]:
                    continue
                if old == part:
                    return
                if old[4] == 1 and _api_span_edge(part, {}, old[0]) == old[0]:
                    spans.remove(old)
                elif old[4] <= 4096 and part[4] <= 4096:
                    coords = set(_sample_coords(part))
                    coords.update(_sample_coords(old))
                    if len(coords) <= 4096:
                        part = _pack_api_coords(sorted(coords))
                        spans.remove(old)
            spans.append(part)
            spans.sort(key=lambda s: s[0])
            return
    if not any(s[0] <= at <= s[1] and _api_span_edge(s, {}, at) == at for s in spans):
        _retire_api_run(clears, when, [at, at, 1])


def _purge_api_withdrawals(rnd):
    """Purge at commit, after resolving all same-batch disputes.

    A real clear can be followed in the same transaction by a correction.
    A later read number is not evidence that stale message text is new.
    Keep the redaction watermark separate from the logical winner: it
    controls storage only, never which future answer is eligible.
    """
    for mid, history in rnd.get("api_edits", {}).items():
        state = rnd.get("api_mid_state", {}).get(mid, {})
        clear = state.get("effective_clear")
        if not clear and state.get("clear_winner_ns") is not None:
            clear = [state["clear_winner_ns"], state.get("winner_time")]
        recorded = history.get("withdrawals", {}).get("samples", {})
        if not clear and not recorded:
            continue
        proofs = rnd.get("api_read_proofs", {}).get(mid, {})
        if clear and proofs.get(str(clear[0]), True) is None:
            clear = None
        cutoff, when = clear or (None, None)
        floor = _parse_msg_ts(when)
        tied_through = cutoff or 0
        unstamped_through = 0
        # A late, earlier answer may supersede a clear in the logical order.
        # Never erase that new answer by its sequence alone, or let a stale
        # echo back into storage. Disputed clear coordinates no longer count.
        for clock, spans in recorded.items():
            stamp = _parse_msg_ts(clock)
            if stamp is not None and floor is not None and stamp < floor:
                continue
            # Compare normalized instants, including decimal / ISO aliases.
            # A later logical winner must not release an earlier equal-time
            # echo. Only a real correction AFTER the last valid clear can tie.
            last = max((_api_span_edge(s, proofs, s[1]) or 0 for s in spans), default=0)
            if stamp is None:
                # An absent time is its own equivalence class, not epoch zero.
                # Its withdrawal can only tie an unstamped echo of this MID.
                unstamped_through = max(unstamped_through, last)
            elif last:
                tied_through = max(tied_through, last) if stamp == floor else last
                floor = stamp

        def withdrawn(ns, item):
            if cutoff is not None and ns <= cutoff:
                return True
            stamp = _parse_msg_ts(item.get("time"))
            if stamp is None:
                return floor is not None or ns <= unstamped_through
            return floor is not None and (stamp < floor or (stamp == floor and ns <= tied_through))

        def scrub(ns, item):
            if item and item["text"] and "_verified" not in item and withdrawn(ns, item):
                item = _rollback_row(rnd, item)
                if "_verified" not in item:
                    item = dict(item, text=" ", _verified=[])
            return item

        base, initial, at = history["base"]
        history["base"][1] = scrub(base.get("winner_ns", at), initial)
        for run in history["runs"]:
            run[4] = scrub(run[1], run[4])
        for snapshot in (base, state):
            if snapshot.get("frontier"):
                snapshot["frontier"] = [[s, scrub(s, m)] for s, m in snapshot["frontier"]]
        if history.get("held"):
            history["held"][0] = scrub(state.get("winner_ns", history["held"][1]), history["held"][0])
        keep = {k: m for k, m in history.pop("alternatives", {}).items() if not withdrawn(int(k), m)}
        if keep:
            history["alternatives"] = keep


def _keep_api_candidates(rnd, history, alternatives, winner, body, correction):
    """Budget by payload, not observations. Proofs retain every source."""
    if body is not None and not body["text"]:
        alternatives = {k: v for k, v in alternatives.items() if int(k) > winner}

    # The winner is already stored in messages or held. Keep a single
    # representative for each remaining payload and normalized timestamp.
    # On retraction replay will bind it to surviving sources before pruning.
    current = _api_row_digest(body) if body and "_verified" not in body else None
    representatives = {}
    for key, item in alternatives.items():
        if int(key) == winner or not item["text"] or "_verified" in item:
            continue
        ident = _api_row_digest(item)
        if ident != current:
            prior = representatives.get(ident)
            if prior is None or int(prior) < int(key):
                representatives[ident] = key
    keep = {k: alternatives[k] for k in representatives.values()}
    if len(keep) > 24:
        def strength(k):
            t = _parse_msg_ts(keep[k].get("time"))
            eligible = correction is None or int(k) >= correction
            return eligible, t is not None, t or 0, int(k)

        # Reserve capacity for both the first correction and strong
        # independent drafts. Unused slots can go to either class.
        queues = [[], []]
        for k in sorted(keep, key=strength, reverse=True):
            coded = any((code_checks(rnd, [keep[k]]) or {}).values())
            queues[coded].append(k)
        if queues[1]:
            first = min(queues[1], key=int)
            queues[1].remove(first)
            queues[1].insert(0, first)
        priorities = [(i, int(k), k) for queue in queues for i, k in enumerate(queue)]
        keep = {k: keep[k] for _, _, k in sorted(priorities)[:24]}
    if keep:
        history["alternatives"] = keep


def _api_replay(rnd, state, old, old_ns, row, seq, position, disputed):
    """Join one read or retract only its disputed key, never the whole MID.

    Keep the initial state immutable. Retired keys contribute reversible
    evidence, not a permanent timestamp floor in a rolling base snapshot.
    """
    mid = row["mid"]
    proofs = rnd.setdefault("api_read_proofs", {}).setdefault(mid, {})
    edits = rnd.setdefault("api_edits", {})
    if mid not in edits:
        # A legacy watermark can move past the row still on display. Bind
        # the row once to its actual source, before consuming a newer read.
        source = state.get("winner_ns", old_ns)
        if old and source > 0 and mid not in rnd.get("api_conflicts", {}):
            proofs.setdefault(str(source), _api_row_digest(old))
        edits[mid] = {"base": [copy.deepcopy(state), _rollback_row(rnd, old), source], "runs": []}
    history = edits[mid]
    runs = history["runs"]
    key, digest = str(seq), _api_row_digest(row)
    # R31 can already have runs for later observations, but no proof
    # for the still-visible base winner. Verify the original source, not
    # the advancing watermark. A tombstone is never a missing proof.
    base, initial, base_ns = history["base"]
    source = base.get("winner_ns", base_ns)
    visible_ns = state.get("winner_ns")

    def sample_proof(at):
        # A proof for an old displayed row is NOT proof of an independent
        # observation in the replay log. Check the exact run coordinate.
        if type(at) is not int or at <= 0 or proofs.get(str(at), True) is None:
            return None
        for lo, hi, step, *_ in runs:
            if lo <= at <= hi and (at - lo) % step == 0:
                return proofs.get(str(lo))
        return _retired_api_proof(history, at)

    if initial:
        origin = old if state.get("winner_ns", old_ns) == source else None
        if origin is None:
            origin = history.get("alternatives", {}).get(str(source))
        stamp = origin.get("time") if origin else None
        matches = (origin and origin.get("mid") == mid and "_verified" not in origin
                   and _rollback_row(rnd, origin) == initial
                   and base.get("winner_time", stamp) == stamp
                   and (origin is not old or state.get("winner_time", stamp) == stamp))
        # A genuine later run may win independently of the original base.
        # Otherwise the visible source must agree, even if it has a digest
        # of its own. Never transfer that digest to a different coordinate.
        mismatch = (base_ns != source or
                    (visible_ns is not None and visible_ns != source and sample_proof(visible_ns) is None))
        if type(source) is int and source > 0:
            sampled = sample_proof(source)
            if matches and not mismatch and not sampled and str(source) not in proofs:
                proofs[str(source)] = _api_row_digest(origin)
            attested = proofs.get(str(source))
            check = origin if matches else initial if "_verified" not in initial else None
            if (sampled or not attested or (origin and not matches)
                    or (check and attested not in (_api_row_digest(check), _api_row_digest(check, legacy=True)))):
                mismatch = True
        if mismatch:
            # Even an empty set marks an unusable base. Leave independently
            # proven keys intact; their own conflicting read can revoke them.
            history["ambiguous_base"] = sorted({at for at in (source, visible_ns)
                                                if type(at) is int and at > 0 and str(at) not in proofs
                                                and sample_proof(at) is None})
    ambiguous = history.get("ambiguous_base", ())
    if seq in ambiguous:
        disputed = True
    found = next((r for r in runs if r[0] <= seq <= r[1] and (seq - r[0]) % r[2] == 0), None)
    saved = proofs.get(str(found[0]) if found else key)
    if key in proofs and proofs[key] is None:  # ambiguity persists after a newer repair
        return None
    if saved is None and seq < old_ns:
        saved = _retired_api_proof(history, seq)
    if saved is None and seq == old_ns and not found:
        # Pre-proof files can verify only their current winner.
        prior = old
        if not prior and "winner_time" in state and "missing_body_codes" not in state:
            prior = dict(time=state["winner_time"], text="")
        if state.get("winner_ns", seq) == seq and prior:
            saved = _api_row_digest(prior)
        else:
            disputed = True
    if not disputed and saved is not None:
        if saved in (digest, _api_row_digest(row, legacy=True)):
            return None
        # An R28 proof may cover the same instant in a different spelling.
        parsed = _parse_msg_ts(row.get("time"))
        if found and parsed is not None and parsed == _parse_msg_ts(found[4].get("time")):
            alias = dict(row, time=found[4].get("time"))
            if saved == _api_row_digest(alias, legacy=True):
                return None

    # Migrate the last committed watermark before a late event can replace it.
    if state.get("effective_clear"):
        _remember_api_clear(history, *state["effective_clear"])
    elif state.get("clear_winner_ns") is not None:
        _remember_api_clear(history, state["clear_winner_ns"], state.get("winner_time"))

    def apply(current, body, ns, event):
        at, pos, candidate, segment = event
        if candidate["text"] and at < current.get("first_body_ns", at + 1):
            current["first_position"] = pos
        winner = _merge_api_mid(rnd, current, body, ns, candidate, at)
        if not candidate["text"] and current.get("winner_ns") == at:
            _remember_api_clear(history, at, candidate.get("time"), segment)
        return winner, max(ns, at)

    conflicts = rnd.get("api_conflicts", {})
    visible = old
    if mid in conflicts:
        held, old_ns = history.pop("held", [None, 0])
        if held and (not old or "_verified" not in held):
            old = held
    prior_winner = state.get("winner_ns", old_ns)
    alternatives = history.pop("alternatives", {})
    latest = history.pop("latest", None)  # R28 single alternative
    if latest:
        alternatives[str(old_ns)] = latest
    if old and "_verified" not in old:
        alternatives[str(prior_winner)] = old
    retract = disputed or saved is not None
    if not retract:
        alternatives[key] = row

    def restore(at, ident, item):
        # Prefer this exact source. For a compressed repeat, only borrow
        # the text attested by its proof, never a different display stamp.
        if "aliases" in history:
            stamp = _retired_api_proof(history["aliases"], at)
            if stamp is not None:
                item = dict(item, time=stamp)
        own = alternatives.get(str(at))
        if own and ident in (_api_row_digest(own), _api_row_digest(own, legacy=True)):
            return own
        if item and ident and "_verified" in item:
            for text in available:
                hydrated = dict(item, text=text)
                del hydrated["_verified"]
                if ident in (_api_row_digest(hydrated), _api_row_digest(hydrated, legacy=True)):
                    return hydrated
        return item

    def replay(resolve=restore):
        # Endpoints suffice for a winner, but not for erasure. In each gap
        # between other events also replay the last actual clear in the gap.
        # Seek in the stored stride/cycle, never fabricate an in-between key.
        events, clears = {}, []

        def add(span, pos, ident, item):
            lo = _api_span_edge(span, proofs)
            if lo is None:
                return
            hi = _api_span_edge(span, proofs, span[1])
            events[lo] = events[hi] = (pos, ident, item)
            if lo < hi and not item["text"]:
                clears.append((lo, hi, span))

        for lo, hi, step, pos, item in runs:
            add([lo, hi, step, 0, (hi - lo) // step + 1], pos, proofs.get(str(lo)), item)
        for ident, (pos, item) in history.get("retired", {}).items():
            for span in history["samples"][ident]:
                add(span, pos, ident, item)
        boundaries = sorted(events)
        segments = {}
        for lo, hi, span in clears:
            left = bisect.bisect_right(boundaries, lo)
            right = bisect.bisect_left(boundaries, hi)
            # Within a gap the repeated clear has a constant clock. If
            # its last point wins, remember the actual intervening points
            # too: either endpoint can be separately disputed later.
            after = lo - 1
            for stop in boundaries[left:right] + [hi + 1]:
                at = _api_span_edge(span, proofs, stop - 1)
                if at is not None and at > after:
                    events[at] = events[lo]
                    segments[at] = (span, after)
                after = stop
        for at, (pos, ident, item) in events.items():
            yield at, pos, resolve(at, ident, item), segments.get(at)

    def ordered_evidence():
        # Recompute only classification and clocks, never hydrate deleted
        # text. An earlier read may have arrived after a newer replacement,
        # so a real intervening clear need not have been the final winner.
        projection = copy.deepcopy(base)
        prior, watermark = initial, base_ns
        for event in sorted(replay(lambda at, ident, item: item), key=lambda e: e[0]):
            prior, watermark = apply(projection, prior, watermark, event)
        return projection

    if retract:
        available = {m["text"] for m in alternatives.values() if "_verified" not in m}
        # The frontier can outlive the 24-slot candidate cache. Recover only
        # independently attested, non-disputed text before clearing the state.
        for at, item in state.get("frontier", ()):
            if (at == seq or not item["text"] or "_verified" in item or item.get("mid") != mid
                    or proofs.get(str(at), True) is None):
                continue
            ident = proofs.get(str(at)) or sample_proof(at)
            if ident and ident in (_api_row_digest(item), _api_row_digest(item, legacy=True)):
                available.add(item["text"])
        if found:
            runs.remove(found)
            lo, hi, step, pos, item = found
            if lo < seq:
                runs.append([lo, seq - step, step, pos, item])
            if seq < hi:
                runs.append([seq + step, hi, step, pos, item])
                proofs[str(seq + step)] = saved
        proofs[key] = None
        base, body, ns = history["base"]
        if base.get("winner_ns", ns) == seq or "ambiguous_base" in history:
            for uncertain in history.pop("ambiguous_base", ()):
                proofs.setdefault(str(uncertain), None)
                alternatives.pop(str(uncertain), None)
            # Legacy R28 files can have an already folded winner whose key
            # is older than the prefix watermark. Do not carry its floor.
            history["base"][1] = body = None
            for attr in ("winner_ns", "winner_time", "max_ts", "missing_body_codes", "clear_winner_ns",
                         "effective_clear"):
                base.pop(attr, None)
            for attr in ("first_body_ns", "first_code_ns", "first_clear_ns", "correction_ns"):
                if base.get(attr) == seq:
                    base.pop(attr, None)
            if "barriers" in base:
                base["barriers"] = [b for b in base["barriers"] if b[0] != seq]
        elif body:
            source = base.get("winner_ns", ns)
            body = restore(source, proofs.get(str(source)), body)
        state.clear()
        state.update(copy.deepcopy(base))
        # Split/revoke the coordinate first, then hydrate only surviving
        # proofs. An identical earlier sample may still own this exact body.
        for event in sorted(replay(), key=lambda e: e[0]):
            # A removed representative may have shared its payload with
            # independent surviving sources. Rebind before deduplication.
            if event[2]["text"] and "_verified" not in event[2]:
                alternatives[str(event[0])] = event[2]
            body, ns = apply(state, body, ns, event)
        alternatives.pop(key, None)
        if seq >= ns:
            conflicts[mid] = max(seq, conflicts.get(mid, 0))
            rnd["api_conflicts"] = conflicts
    else:
        if (not old and visible_ns is not None and "missing_body_codes" not in state
                and "effective_clear" not in state and runs):
            # Upgrade an already scrubbed pre-marker snapshot. Its run
            # metadata distinguishes a hidden body from a marker-only row.
            projection = ordered_evidence()
            if projection.get("winner_ns") == visible_ns and (
                    "missing_body_codes" in projection or "effective_clear" in projection):
                state.clear()
                state.update(projection)
        tail = runs[-1] if runs else None
        if (tail and seq > tail[1] and proofs.get(str(tail[0])) == digest
                and tail[4].get("time") == row.get("time")
                and (tail[0] == tail[1] or seq - tail[1] == tail[2])):
            tail[2] = seq - tail[1]
            tail[1] = seq
        else:
            runs.append([seq, seq, 1, position, _rollback_row(rnd, row)])
            proofs[key] = digest
        if mid in conflicts and seq > conflicts[mid]:
            del conflicts[mid]
            if not conflicts:
                rnd.pop("api_conflicts", None)
        body, ns = apply(state, old, old_ns, (seq, position, row, None))
        if seq < old_ns and "first_clear_ns" in state:
            clear = ordered_evidence().get("effective_clear")
            if clear:
                state["effective_clear"] = clear
            else:
                state.pop("effective_clear", None)

    runs.sort(key=lambda run: run[0])
    base, base_body, base_ns = history["base"]
    base_proof = bool(base_body and proofs.get(str(base.get("winner_ns", base_ns))))
    while len(runs) > 24 - int(base_proof):
        expired = runs.pop(0)
        ident = proofs.pop(str(expired[0]))
        _retire_api_run(history, ident, expired)
        # Store classification, never a retired archive of reply bodies.
        summarized = expired[4]
        if summarized["text"] and "_verified" not in summarized:
            summarized = dict(summarized, text=" ", _verified=[])
        common = history.setdefault("retired", {}).setdefault(ident, [expired[3], summarized])
        if common[1].get("time") != summarized.get("time"):
            # Store only exceptions to the shared spelling, packed by
            # exact source coordinate just like the normalized proofs.
            _retire_api_run(history.setdefault("aliases", {}), summarized["time"], expired)

    winner = state.get("winner_ns", ns)
    if body is not None and not body["text"]:
        state["clear_winner_ns"] = winner
    else:
        state.pop("clear_winner_ns", None)
    _keep_api_candidates(rnd, history, alternatives, winner, body, state.get("correction_ns"))
    if mid in conflicts:
        # A dispute is not a withdrawal of the independent winner. Keep
        # just that live row until recovery or a genuine replacement.
        history["held"] = [body, ns]
        if (visible and body and body == visible and "_verified" not in body
                and state.get("winner_ns") is not None
                and any((code_checks(rnd, [body]) or {}).values())):
            return body
        return dict(mid=mid, self=False, text="", time="")
    if body and "_verified" in body:
        state["downgraded"] = True
        return dict(mid=mid, self=False, text="", time=body["time"])
    return body or dict(mid=mid, self=False, text="", time="")


def _merge_messages_by_mid(existing, incoming, *, baseline=None, read_order=None, rnd=None, disputed=()):
    """Apply observed updates, never a waiter's whole snapshot.

    An API read watermark tracks freshness, not membership: an older read
    may contain evidence that was never published. Keep it out of the
    display rows, with the per-MID merge state.
    """
    previous = {m["mid"]: m.get("text") for m in (baseline or []) if m.get("mid")}
    merged = [dict(m) for m in (existing or []) if not m.get("self") and (m.get("text") or "").strip()]
    mid_to_idx = {m["mid"]: i for i, m in enumerate(merged) if m.get("mid")}
    for position, update in enumerate(incoming or []):
        m = dict(update)
        read_ns = m.pop("_read_ns", None)
        mid = m.get("mid")
        clear = not (m.get("text") or "").strip()
        if m.get("self") or (clear and (not mid or read_ns is None)):
            continue
        if mid:
            idx = mid_to_idx.get(mid)
            old = merged[idx] if idx is not None else None
            disk_text = old.get("text") if old else None
            ordered = read_ns is not None and read_order is not None and mid in read_order
            if read_ns is not None:
                old_ns = read_order.get(mid, 0) if read_order is not None else 0
                if rnd is None and ordered and old_ns == read_ns:
                    if old is None or _api_row_digest(old) != _api_row_digest(m):
                        raise _ReceiptError("与已提交的同次读取冲突，不能确认回合状态")
                    continue
                if read_order is not None:
                    read_order[mid] = max(read_ns, old_ns)
                if m.pop("_heartbeat", False):
                    continue
                if not ordered and baseline is not None and previous.get(mid) != disk_text:
                    # An unsequenced legacy writer may have edited the task.
                    a, b = _parse_msg_ts((old or {}).get("time")), _parse_msg_ts(m.get("time"))
                    if m.get("text") == previous.get(mid) and (a is None or b is None or b <= a):
                        continue
                if rnd is not None and read_order is not None:
                    states = rnd.setdefault("api_mid_state", {})
                    state = states.setdefault(mid, {})
                    m = _api_replay(rnd, state, old, old_ns, m, read_ns, position, mid in disputed)
                    if not state:
                        states.pop(mid, None)
                    if m is None:
                        continue
                    clear = not m.get("text")
                elif old:
                    a, b = _parse_msg_ts(old.get("time")), _parse_msg_ts(m.get("time"))
                    if a is not None and b is not None and b < a:
                        continue
            elif baseline is not None and previous.get(mid) != disk_text:
                continue
            if clear:
                if idx is not None:
                    merged[idx] = None
                continue
            if idx is not None:
                merged[idx] = m
            else:
                # Replace matching legacy entry without mid if identical time+text, else append.
                legacy_idx = next(
                    (i for i, old in enumerate(merged)
                     if old and not old.get("mid") and old.get("time") == m.get("time") and old.get("text") == m.get("text")),
                    None,
                )
                if legacy_idx is not None:
                    merged[legacy_idx] = dict(m)
                    mid_to_idx[mid] = legacy_idx
                else:
                    mid_to_idx[mid] = len(merged)
                    merged.append(dict(m))
        else:
            if not any(old and old.get("time") == m.get("time") and old.get("text") == m.get("text") for old in merged):
                merged.append(dict(m))
    return [m for m in merged if m is not None]


def _merge_round_messages(rnd, updates, baseline, *, consume_pending=False):
    previous = rnd.get("messages") or []
    if rnd.get("driver") != "api":
        return _merge_messages_by_mid(previous, updates, baseline=baseline)

    # Only consume the durable checkpoint on a locked copy. Merge each
    # (read, MID) once, and derive the round flag *after* the entire page.
    order = rnd.setdefault("api_mid_read_ns", {})
    if rnd.get("api_conflicts"):
        previous = [m for m in previous if m.get("mid") not in rnd["api_conflicts"]
                    or m.get("mid") in rnd.get("api_mid_state", {})]
    if rnd.get("api_reply_downgraded") and "api_mid_state" not in rnd:
        # A global legacy withdrawal cannot identify one of several MIDs.
        # Preserve the timestamp floor of every visible uncoded row, without
        # inventing which codes belonged to it or blocking another MID.
        known = set(order) | {m["mid"] for m in previous if m.get("mid")}
        missing = [i for i, ok in (code_checks(rnd, previous) or {}).items() if not ok]
        if len(known) == len(missing) == 1:
            rnd["api_mid_state"] = {known.pop(): dict(first_code_ns=0, codes=missing, downgraded=True)}
        else:
            rnd["api_legacy_withdrawal"] = True
            states = rnd.setdefault("api_mid_state", {})
            for row in previous:
                if row.get("mid") and not any((code_checks(rnd, [row]) or {}).values()):
                    states[row["mid"]] = dict(first_code_ns=0, initial=True, downgraded=False)
    if consume_pending:
        _checked_api_pending(rnd)
    staged = (rnd.pop("api_pending", None) if consume_pending else None) or {}
    pages = {}
    for mid, last in staged.get("rows", {}).items():
        for m in (*staged.get("history", {}).get(mid, ()), last):
            pages.setdefault(m.get("_read_ns", 0), []).append(m)
    shared = set(pages)
    for m in updates or ():
        pages.setdefault(m.get("_read_ns", 0), []).append(m)
    for seq in sorted(pages):
        rows = pages[seq]
        disputed = set(staged.get("disputed", {}).get(str(seq), ()))
        if seq:
            # History is indexed by MID, not in the server's row order.
            # Recover the original order before recording first appearances.
            positions = staged.get("positions", {}).get(str(seq), {})
            unique = {}
            for i, row in enumerate(rows):
                mid = row.get("mid") or i
                if not _same_api_row(unique.setdefault(mid, row), row):
                    if seq not in shared:
                        raise _ReceiptError("同次读取的消息内容互相矛盾，不能确认回合状态")
                    disputed.add(mid)
            rows = sorted(unique.values(), key=lambda m: positions.get(m.get("mid"), len(positions)))
        previous = _merge_messages_by_mid(previous, rows, read_order=order, rnd=rnd, disputed=disputed,
                                          baseline=None if seq in shared else baseline)
    states = rnd.get("api_mid_state") or {}
    if rnd.get("api_legacy_withdrawal"):
        checks = code_checks(rnd, previous)
        if (checks and all(checks.values())) or (not checks and previous):
            rnd.pop("api_legacy_withdrawal", None)
    if (rnd.get("api_conflicts") or rnd.get("api_legacy_withdrawal")
            or any(s.get("downgraded") for s in states.values())):
        rnd["api_reply_downgraded"] = True
    elif states:
        rnd.pop("api_reply_downgraded", None)

    # Different MIDs may first reach disk in reverse order too.
    def first_seen(m):
        state = states.get(m.get("mid"), {})
        if state.get("initial") or not state:
            return 0, 0
        return state.get("first_body_ns", 0), state.get("first_position", 0)

    return sorted(previous, key=first_seen)


_ROUND_SCAN = {}


def other_rounds(tid, n, port=None, account_id=_UNSET, all_accounts=False, driver=_UNSET, room_id=_UNSET):
    """Other rounds (any task) on the SAME account (or ALL accounts when all_accounts=True) whose replies may still
    show up in the Dot chat or whose Astras may still be working: unfinished rounds sent less than STALE_SECS ago,
    and rounds that ended as quiet / refused / abandoned less than RECENT_ENDED ago."""
    now, out = time.time(), []
    for p in TASKS.glob("T*.json"):
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if now - mtime > STALE_SECS + RECENT_ENDED:
            continue
        cached = _ROUND_SCAN.get(p)
        if not cached or cached[0] != mtime:
            cached = (mtime, load_json(p) or {})
            _ROUND_SCAN[p] = cached
        t = cached[1]
        for r in t.get("rounds") or []:
            if t.get("tid") == tid and r.get("n") == n:
                continue
            if not all_accounts and not same_account_round(
                r, port=port, account_id=account_id, driver=driver, room_id=room_id
            ):
                continue
            if not r.get("finished"):
                if r.get("status") == "sending" or now - (r.get("sent_at") or 0) < STALE_SECS:
                    out.append((t["tid"], r.get("n")))
            elif (r.get("status") in ("quiet", "refused", "abandoned")
                  and now - (r.get("finished_at") or 0) < RECENT_ENDED):
                out.append((t["tid"], r.get("n")))
    return out


def _round_prompt_corpus(rnd):
    """Lowercased text of this round's request, tasks, and brief files (used to ignore Dot echoing prompt words)."""
    parts = [rnd.get("request") or ""]
    parts.extend(t for t in (rnd.get("tasks") or []) if isinstance(t, str))
    for a in rnd.get("astras") or []:
        bp = a.get("brief")
        if bp:
            with contextlib.suppress(OSError, UnicodeDecodeError):
                parts.append(Path(bp).read_text())
    return "\n".join(parts).lower()


def detect_quota(rnd, messages, alerts=None):
    """Return matched quota text when no Astra results arrived and either:
    (a) a NEW page alert (not in baseline_alerts from before send) hits _QUOTA_LIMIT_RE, or
    (b) a short Dot message (<= QUOTA_MSG_MAX_LEN chars) hits _QUOTA_LIMIT_RE on a fragment NOT present in this
        round's request / tasks / briefs.
    未在真实限额页验证。"""
    if astra_evidence(rnd, messages):
        return None
    baseline = {a.strip() for a in (rnd.get("baseline_alerts") or []) if isinstance(a, str) and a.strip()}
    new_alerts = [a.strip() for a in (alerts or []) if isinstance(a, str) and a.strip() and a.strip() not in baseline]
    matched_alerts = [a for a in new_alerts if _QUOTA_LIMIT_RE.search(a)]
    if matched_alerts:
        return "\n".join(matched_alerts)[:1200]
    dot_msgs = [m["text"].strip() for m in (messages or []) if not m.get("self") and m.get("text")]
    short_msgs = [t for t in dot_msgs if len(t) <= QUOTA_MSG_MAX_LEN]
    if short_msgs:
        corpus = _round_prompt_corpus(rnd)
        for txt in short_msgs:
            for m in _QUOTA_LIMIT_RE.finditer(txt):
                if m.group(0).lower() not in corpus:
                    return txt[:1200]
    return None


def quota_notice_line(tid, quota_switch):
    if isinstance(quota_switch, dict) and quota_switch.get("unreported"):
        return "本轮未绑定号池账号，未上报限额"
    if isinstance(quota_switch, dict) and quota_switch.get("switched"):
        nxt = quota_switch.get("active_account") or {}
        label = nxt.get("label") or nxt.get("id") or "新账号"
        if str(nxt.get("browser") or "").lower() == "api":
            return f"已切到 API 账号 {label}，运行 `dotctl retry {tid}` 在新账号上重发"
        port = nxt.get("debug_port") or nxt.get("port") or "?"
        return f"已切到 {label}（端口 {port}），运行 `dotctl retry {tid}` 在新账号上重发"
    return "号池里没有其他可用账号"


def round_output(task, rnd, messages=None, status_text=None):
    messages = rnd.get("messages", []) if messages is None else messages
    status_text = status_text or rnd.get("status_text", "")
    sent = rnd.get("sent_at") or time.time()
    elapsed = (rnd.get("finished_at") or time.time()) - sent
    out = [f"# Dot 任务 {task['tid']} · 第 {rnd['n']} 轮：{status_text}（用时 {fmt_dur(elapsed)}）",
           f"上下文文档：{task['doc']}"]
    checks = rnd.get("checks") or code_checks(rnd, messages)
    if checks:
        out.append("任务书核对码：" + checks_text(checks))
        if not all(checks.values()):
            out.append("注意：没回报核对码的 Astra 可能没读到或没读完任务书，它的结果要重点核查，必要时返工。")
    if any(BRIEF_FAIL in m["text"] for m in messages if not m.get("self")):
        out.append(f"注意：有 Astra 回复「{BRIEF_FAIL}」，多半是 {_mcp_name()} 不通。")
    if rnd.get("companion"):
        out.append(f"说明：Astra {rnd['companion']} 是 dotctl 自动加的只读陪同（Dot 不单独启动 1 个新 Astra）；"
                   "主结果看 Astra 1，陪同的意见只作参考。")
    refusal = (rnd.get("refusal") if (rnd.get("finished") and "refusal" in rnd)
               else classify_refusal(rnd, messages, deferral_ok=True))
    if rnd.get("late_at"):
        out.append(f"说明：这一轮结束后又补收到迟到的消息（{fmt_ts(rnd['late_at'])} 补收），下面是补齐后的全部回复。")
    if rnd.get("status") == "quota":
        out.append(f"注意：账号额度已用完。{quota_notice_line(task['tid'], rnd.get('quota_switch'))}")
    elif refusal == "no_astra":
        out.append(f"注意：{REFUSAL_TEXT['no_astra']}。已知原因：Dot 不单独启动 1 个新 Astra（2 个以上都能启动）；"
                   f"偶尔也会无故不启动。处理：`dotctl retry {task['tid']}` 重发一次（1 个 Astra 时自动加只读陪同）；"
                   "重发后还是不启动，就报告用户，不要再连发。")
    elif refusal == "policy":
        out.append(f"注意：{REFUSAL_TEXT['policy']}。换个说法重发没有用，还会让同一个 Dot 对话里后面的任务更谨慎；"
                   "不要重发，原样报告用户，由用户决定。")
    elif messages and rnd.get("finished") and not astra_evidence(rnd, messages) and (rnd.get("count") or 1) > 1:
        out.append("注意：回复里既没有【Astra 编号】也没有核对码，这一轮很可能是 Dot 自己做的，没有派 Astra；"
                   "结果按 Dot 默认模型的水平看待，必要时 `dotctl retry` 重发。")
    out.append("")
    k = 0
    for m in messages:
        k += 1
        who = "我方（非本任务）" if m.get("self") else (
            "Dot（这条没带任务标签，按位置推断属于本任务，请核对）" if m.get("inferred") else "Dot")
        out += [f"## [{m.get('time', '')}] {who} #{k}", "", m["text"], ""]
    if k == 0:
        out.append("（还没有回复）")
    return "\n".join(out).rstrip() + "\n"


_API_TERMINAL = ("done", "quiet", "incomplete", "refused", "lost")


def _unique_api_rows(rows):
    """A page is indivisible: two bodies for one observation are not a history."""
    seen = {}
    for row in rows:
        key = (row["mid"], row["_read_ns"])
        if not _same_api_row(seen.setdefault(key, row), row):
            return None
    return list(seen.values())


def _join_api_windows(*windows):
    """Newest read wins; at the same read all evidence must agree."""
    candidates = [w for w in windows if w]
    if not candidates:
        return {}
    seq = max(w["read_ns"] for w in candidates)
    tied = [w for w in candidates if w["read_ns"] == seq]
    flags = {(w["sentinel_seen"], w["window_incomplete"], w["invalid_page"], bool(w.get("concurrent")))
             for w in tied}
    if len(flags) == 1:
        return tied[0]
    # A gap alone can be successful with fresh codes. Explicit disagreement
    # must instead fail closed, including disagreement only about a gap.
    result = dict(read_ns=seq, sentinel_seen=all(w["sentinel_seen"] for w in tied),
                  invalid_page=True, window_incomplete=True)
    if any(w.get("concurrent") for w in tied):
        result["concurrent"] = True
    return result


def _valid_receipt_row(row, seq):
    if (not isinstance(row, dict) or type(row.get("_read_ns")) is not int
            or not 0 < row["_read_ns"] <= seq or row.get("self") is not False
            or not isinstance(row.get("mid"), str) or not row["mid"].strip()
            or not isinstance(row.get("text"), str) or not isinstance(row.get("time"), str)
            or type(row.get("inferred", False)) is not bool
            or set(row) - {"mid", "time", "text", "self", "inferred", "_read_ns"}
            or not _api_unicode_ok(row["mid"], row["text"], row["time"])):
        return False
    return _valid_api_time(row["time"])


def _checked_api_pending(rnd):
    """Rebuild the legacy checkpoint before staging into it or trusting it.

    Drop only bad rows. No malformed index or history entry may reach a
    check, a timestamp floor, or the text renderer. A partial page cannot
    cause success, even if a good sibling carries all requested codes.
    """
    if "api_pending" not in rnd:
        return {}
    src = rnd["api_pending"] if isinstance(rnd["api_pending"], dict) else {}
    window = src.get("window")
    seq = window.get("read_ns") if isinstance(window, dict) else None
    if type(seq) is not int or not 0 < seq < 10**20:
        seq = (rnd.get("api_window") or {}).get("read_ns", 1)
        window = None
    if _validate_receipt([window, []], seq) is None:
        window = dict(read_ns=seq, invalid_page=True, window_incomplete=True, sentinel_seen=False)
    clean = {"rows": {}, "window": window}
    bad = not isinstance(src.get("rows"), dict)

    def mapping(key):
        nonlocal bad
        value = src.get(key, {})
        if not isinstance(value, dict):
            bad = True
            return {}
        return value

    rows, history = mapping("rows"), mapping("history")
    valid = set()
    for mid in dict.fromkeys((*rows, *history)):
        older = history.get(mid, [])
        if not isinstance(older, list):
            bad = True
            older = []
        values = []
        for item in (*older, rows.get(mid)):
            if not _valid_receipt_row(item, seq) or item["mid"] != mid:
                bad = True
                continue
            valid.add((str(item["_read_ns"]), mid))
            values.append(item)
        if values:
            values.sort(key=lambda m: m["_read_ns"])
            clean["rows"][mid] = values.pop()
            if values:
                clean.setdefault("history", {})[mid] = values
    for field in ("positions", "disputed"):
        for at, entries in mapping(field).items():
            if not isinstance(entries, dict):
                bad = True
                continue
            for mid, val in entries.items():
                if (at, mid) not in valid or not (
                        val is True if field == "disputed" else type(val) is int and val >= 0):
                    bad = True
                    continue
                clean.setdefault(field, {}).setdefault(at, {})[mid] = val
    if type(src.get("blocked_ns")) is int and 0 < src["blocked_ns"] <= seq:
        clean["blocked_ns"] = src["blocked_ns"]
        identities = src.get("blocked_names")
        if isinstance(identities, list):
            pattern = re.compile(r"\.api-[a-f0-9]{64}-[1-9][0-9]{0,19}-[a-f0-9]{32}\.pending")
            clean["blocked_names"] = sorted({n for n in identities if isinstance(n, str) and pattern.fullmatch(n)})
    if bad:
        clean["window"] = dict(window, invalid_page=True, window_incomplete=True)
    rnd["api_pending"] = clean
    return clean


def _safe_api_page(window, rows):
    clean = [row for row in rows if _api_unicode_ok(row.get("mid"), row.get("time"), row.get("text"))]
    if len(rows) != len(clean):
        window = dict(window, invalid_page=True, window_incomplete=True)
    return window, clean


def _stage_api_page(rnd, window, messages):
    """Stage by (MID, read) rather than treating a high watermark as a receipt."""
    window, messages = _safe_api_page(window, messages)
    messages = _unique_api_rows(messages)
    if messages is None:
        raise _ReceiptError("同次读取的消息内容互相矛盾，不能确认回合状态")
    _checked_api_pending(rnd)
    staged = rnd.setdefault("api_pending", {"rows": {}, "window": window})
    staged["window"] = _join_api_windows(staged["window"], window)
    for message in messages:
        mid, seq = message.get("mid"), message["_read_ns"]
        if not mid:
            continue
        positions = staged.setdefault("positions", {}).setdefault(str(seq), {})
        positions.setdefault(mid, len(positions))
        prior = staged["rows"].get(mid)
        if not prior:
            staged["rows"][mid] = message
        elif prior["_read_ns"] == seq:
            if not _same_api_row(prior, message):
                staged.setdefault("disputed", {}).setdefault(str(seq), {})[mid] = True
        else:
            history = staged.setdefault("history", {}).setdefault(mid, [])
            other = next((m for m in history if m["_read_ns"] == seq), None)
            if other is not None and not _same_api_row(other, message):
                staged.setdefault("disputed", {}).setdefault(str(seq), {})[mid] = True
            if other is None:
                older, latest = sorted((prior, message), key=lambda m: m["_read_ns"])
                history.append(older)
                staged["rows"][mid] = latest


def _receipt_prefix(tid, rnd):
    # Bind the private, transient receipt to this exact dispatch. Never scan
    # other tasks' contents or add a second publicly rendered reply source.
    identity = [tid, rnd["n"], rnd.get("sentinel"), rnd.get("sent_at"),
                rnd.get("account_id"), rnd.get("room_id")]
    return ".api-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest() + "-"


class _ReceiptError(RuntimeError):
    """A page could not be published durably; stale success is unsafe."""


@contextlib.contextmanager
def _receipt_lease(path):
    """An owner holds this lock from before publication through commit.
    Crashes close the handle; file existence alone never proves ownership.
    """
    lock = path.with_suffix(".lease")
    owned = False
    try:
        with file_lock(lock, 0, "receipt already owned"):
            owned = True
            yield
    finally:
        # Release first on Windows. A failed contender never unlinks a
        # different writer's lease.
        if owned:
            with contextlib.suppress(OSError):
                lock.unlink(missing_ok=True)


_ABSENT_RECEIPT = object()


def _receipt_io(operation, *, confirm_absent=None):
    """Require two consecutive negative probes, separately from the I/O retry."""
    failures = absent = 0
    while True:
        try:
            result = operation()
            if result is not _ABSENT_RECEIPT:
                return result
            absent += 1
            if absent >= 2:
                return confirm_absent() if confirm_absent else result
        except OSError as exc:
            absent = 0
            failures += 1
            if failures >= 2:
                raise _ReceiptError("暂时无法核实读取收据，请稍后重试") from exc


def _receipt_still_present(path):
    # Directory and stat results can be cached separately. Do not follow a
    # link or block on a special file just to confirm two negative probes.
    try:
        if getattr(os, "O_NOFOLLOW", 0) and getattr(os, "O_NONBLOCK", 0):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            os.close(fd)
        else:
            os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _receipt_lock_held(lock, meta):
    if not stat.S_ISREG(meta.st_mode):
        raise OSError("unverifiable receipt owner")
    with lock.open("r+b") as fh:
        if not _try_file_lock(fh):
            return True
        _unlock_file(fh)
    return False


def _receipt_live(path, *, listed=False):
    lock = path.with_suffix(".lease")

    def probe():
        try:
            meta = lock.lstat()
        except FileNotFoundError:
            # Only the metadata path can establish absence. A positively
            # observed entry followed by ENOENT must retry the entire probe.
            with os.scandir(lock.parent) as entries:
                entry = next((e for e in entries if e.name == lock.name), None)
                if entry is not None:
                    meta = entry.stat(follow_symlinks=False)
                else:
                    try:
                        meta = os.stat(lock, follow_symlinks=False)
                    except FileNotFoundError:
                        if listed or lock.name in os.listdir(lock.parent):
                            raise
                        # Loss of metadata is not a successful idle lock probe.
                        return _ABSENT_RECEIPT
        return _receipt_lock_held(lock, meta)

    # On a filesystem with separately cached metadata, a remembered lease
    # can still be openable. Do not consume the page in that contradiction.
    return _receipt_io(probe, confirm_absent=lambda: _receipt_still_present(lock))


def _publish_receipt(tid, rnd, window, messages, *, leases=None, locked=False, share=False):
    """By default a lease is exclusive. An account-locked reader can opt
    into cooperative commit of its fully published, validated page by
    another reader. An idle recovery scan never inherits that authority.
    """
    if leases is not None and not locked:
        # Serialize lease creation with stale-lease cleanup. The lease
        # itself remains held after the records lock has been released.
        try:
            with records_lock():
                return _publish_receipt(tid, rnd, window, messages, leases=leases, locked=True, share=share)
        except (Busy, OSError) as exc:
            raise _ReceiptError("无法安全发布读取收据，请稍后重试") from exc
    window, messages = _safe_api_page(window, messages)
    data = json.dumps([window, messages], ensure_ascii=False, separators=(",", ":"))
    # Keep a 32-hex envelope, using a version nibble distinct from UUID4
    # and a byte count for first-close orphan preflight (not authentication).
    nonce = uuid.uuid4().hex
    version = "9" if share else "8"
    tag = f'{len(data.encode("utf-8")):08x}' + nonce[8:12] + version + nonce[13:]
    name = _receipt_prefix(tid, rnd) + f'{window["read_ns"]}-{tag}.pending'
    path = TASKS / name
    if leases is not None:
        try:
            leases.enter_context(_receipt_lease(path))
        except (Busy, OSError) as exc:
            raise _ReceiptError("无法锁定读取收据，请稍后重试") from exc
    try:
        _atomic_write_secret(path, data)
        return
    except OSError:
        log(f"{tid} R{rnd['n']}: receipt unavailable; using task checkpoint")
    # The backup obeys the same lease, ordering and removal rules. Do not
    # fold it into api_pending: that would expose an active future page.
    try:
        with contextlib.nullcontext() if locked else records_lock():
            task = load_task(tid)
            cur = get_round(task, rnd["n"])
            if (cur.get("status") == "abandoned" or _receipt_prefix(tid, cur) != _receipt_prefix(tid, rnd)
                    or (cur.get("finished") and cur.get("status") not in _API_TERMINAL)):
                return
            if not isinstance(cur.get("api_receipt_backup"), dict):
                cur["api_receipt_backup"] = {}
            cur["api_receipt_backup"][name] = [window, messages]
            try:
                save_json(task_path(tid), task)
            except OSError:
                save_json(task_path(tid), task)  # retry once before giving up ownership
    except (OSError, Busy) as exc:
        raise _ReceiptError("无法持久化读取结果，不能确认回合状态") from exc


def _discard_idle_lease(path):
    try:
        if _receipt_live(path):
            return False
    except (OSError, _ReceiptError):
        return False
    with contextlib.suppress(OSError):
        path.with_suffix(".lease").unlink(missing_ok=True)
    return True


class _ReceiptPaths(list):
    """Candidate paths plus boundaries whose pages are temporarily invisible."""
    def __init__(self, paths):
        super().__init__(paths)
        self.barriers = set()
        self.barrier_names = set()
        self.uncertain = set()
        self.probed = set()


def _unlisted_receipt_present(path):
    def probe():
        try:
            path.lstat()
        except FileNotFoundError:
            try:
                os.stat(path, follow_symlinks=False)
            except FileNotFoundError:
                return _ABSENT_RECEIPT
        return True

    return _receipt_io(probe, confirm_absent=lambda: _receipt_still_present(path))


def _valid_backups(prefix, raw):
    valid = {}
    if isinstance(raw, dict):
        pattern = re.compile(re.escape(prefix) + r"([1-9][0-9]{0,19})-[a-f0-9]{32}\.pending")
        for name, payload in raw.items():
            match = isinstance(name, str) and pattern.fullmatch(name)
            if match:
                with contextlib.suppress(ValueError, TypeError, OverflowError, RecursionError):
                    if _validate_receipt(payload, int(match[1])) is not None:
                        valid[name] = payload
    return valid


def _receipts(tid, rnd, *, prune=False):
    if rnd.get("driver") != "api":
        return []
    prefix = _receipt_prefix(tid, rnd)

    def scan():
        # Path.glob suppresses scandir errors on several Python versions.
        with os.scandir(TASKS) as entries:
            return {entry.name for entry in entries if entry.name.startswith(prefix)}

    names = _receipt_io(scan)
    if prune:
        # Always reconcile the independent listing. A remembered prefix
        # cannot stand in for a complete inventory of later publications.
        scanned = names.copy()
        names.update(n for n in _receipt_io(lambda: os.listdir(TASKS)) if n.startswith(prefix))
        listed = names.copy()
        pending = rnd.get("api_pending")
        legacy = pending.get("blocked_names") if isinstance(pending, dict) else None
        pattern = re.compile(re.escape(prefix) + r"[1-9][0-9]{0,19}-[a-f0-9]{32}\.pending")
        # The page checkpoint is consumed on a prefix commit, but later
        # publications are still outstanding. Only trust this dispatch.
        for remembered in (legacy, rnd.get("api_deferred_names")):
            if isinstance(remembered, list):
                names.update(n for n in remembered if isinstance(n, str) and pattern.fullmatch(n))
    paths = _ReceiptPaths(TASKS / name for name in names if name.endswith(".pending"))
    if prune:  # only under records_lock, serialized with publication
        paths.listed = listed
        paths.scanned = scanned
        # A corrupt namesake is not evidence that the missing file is paired.
        raw = rnd.get("api_receipt_backup")
        paths.backup = _valid_backups(prefix, raw)
        for name in names:
            match = re.fullmatch(r"([1-9][0-9]{0,19})-[a-f0-9]{32}\.lease", name[len(prefix):])
            if not match:
                continue
            pending = (TASKS / name).with_suffix(".pending")
            paired = pending.name in paths.backup
            shadow = isinstance(raw, dict) and pending.name in raw and not paired
            # A lease seen without its page in the primary scan remains
            # unpaired until probed, even when listdir fills in the name.
            if not paired and (pending.name not in scanned or shadow):
                # The lease is also a durable name for an unlisted page.
                # Keep it until the page is committed or confirmed absent;
                # unlinking it now would contradict this scan's listed set.
                try:
                    busy = _receipt_live(pending)
                except (OSError, _ReceiptError):
                    # A failed probe always blocks this transaction. Only
                    # positive lock contention can certify a live future
                    # reader; even a subsequently idle lock cannot certify
                    # the old snapshot while its page is still unexamined.
                    busy = True
                    held = False
                    lock = pending.with_suffix(".lease")
                    with contextlib.suppress(OSError):
                        held = _receipt_lock_held(lock, lock.lstat())
                    if not held:
                        paths.uncertain.add(int(match[1]))
                        if pending.name not in names:
                            paths.append(pending)
                if not busy and pending.name not in names:
                    try:
                        if _unlisted_receipt_present(pending):
                            paths.probed.add(pending.name)
                            paths.append(pending)
                        else:
                            busy = not _discard_idle_lease(pending)
                    except _ReceiptError:
                        # Not a live future owner: do not certify the old
                        # snapshot while an idle orphan is unverifiable.
                        paths.uncertain.add(int(match[1]))
                        paths.append(pending)
                        busy = True
                if busy:
                    paths.barriers.add(int(match[1]))
                    paths.barrier_names.add(pending.name)
    return paths


def _forget_receipts(paths):
    for path in paths or ():
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        _discard_idle_lease(path)


def _read_receipt(path, seq, backup, listed=False):
    """Validate an entire page before staging any row, including prior retries."""
    if isinstance(backup, dict) and path.name in backup:
        with contextlib.suppress(ValueError, TypeError, OverflowError, RecursionError):
            valid = _validate_receipt(backup[path.name], seq)
            if valid is not None:
                return valid
        # A bad backup must not shadow a valid independent copy.
    missing = False
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
    except FileNotFoundError:
        # A bad backup can have no companion file. A listed file with a
        # transient metadata error, on the other hand, must be retried.
        with os.scandir(path.parent) as entries:
            if any(entry.name == path.name for entry in entries):
                raise
        # A remembered file can also be omitted from the scan. Confirm
        # absence with an independent no-follow stat before retiring it.
        try:
            if not stat.S_ISREG(os.stat(path, follow_symlinks=False).st_mode):
                return None
        except FileNotFoundError:
            # Negative metadata cannot disprove a positive directory
            # observation from this transaction. Retry the whole read.
            if listed or path.name in os.listdir(path.parent):
                raise
            missing = True
    # Reopened files can be visible independently of cached directory and
    # metadata results. Never follow a link or block on a special file just
    # to establish absence. A miss *after positive metadata* is an I/O error.
    if missing and not (getattr(os, "O_NOFOLLOW", 0) and getattr(os, "O_NONBLOCK", 0)):
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                return None
        except FileNotFoundError:
            return _ABSENT_RECEIPT
        missing = False
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if missing:
            return _ABSENT_RECEIPT
        raise
    with os.fdopen(fd, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        payload = json.load(stream)
    return _validate_receipt(payload, seq)


def _validate_receipt(payload, seq):
    if not isinstance(payload, list) or len(payload) != 2:
        return None
    window, rows = payload
    if (not isinstance(window, dict) or type(window.get("read_ns")) is not int
            or window["read_ns"] != seq or not isinstance(rows, list)
            or not all(type(window.get(k)) is bool for k in ("sentinel_seen", "window_incomplete", "invalid_page"))
            or type(window.get("concurrent", False)) is not bool
            or set(window) - {"read_ns", "sentinel_seen", "window_incomplete", "invalid_page", "concurrent"}):
        return None
    if not all(_valid_receipt_row(row, seq) for row in rows):
        return None
    unique = _unique_api_rows(rows)
    return (window, unique) if unique is not None else None


def _legacy_api_window(rnd):
    """Recover only from independently verifiable, sequenced replies, not a cached flag."""
    if rnd.get("api_window") or rnd.get("driver") != "api":
        return None
    order = rnd.get("api_mid_read_ns")
    if not isinstance(order, dict):
        return None
    visible = [row for row in rnd.get("messages") or []
               if not row.get("self") and row.get("mid")
               and type(order.get(row["mid"])) is int and order[row["mid"]] > 0]
    checks = code_checks(rnd, visible)
    if not checks or not all(checks.values()) or checks != rnd.get("checks"):
        return None
    return dict(read_ns=max(order[row["mid"]] for row in visible),
                sentinel_seen=rnd.get("sentinel_seen") is True, invalid_page=False,
                window_incomplete=False)


def _published_orphan(path):
    # On first close, require a recognizable publication before opening
    # a future file. Legacy writers used UUID4. Ordinary recovery still
    # validates all legacy filenames and the full payload.
    tag = path.stem.rsplit("-", 1)[-1]
    if tag[12] == "4":
        return uuid.UUID(hex=tag).version == 4
    if tag[12] not in ("8", "9"):
        return False
    meta = _receipt_io(path.lstat)
    return stat.S_ISREG(meta.st_mode) and meta.st_size == int(tag[:8], 16)


def _merge_snapshot(tid, rnd, updates, baseline, window, *, recover=False, through=0, paths=None):
    """Under records_lock, merge observations only through this read.
    An idle waiter can additionally recover orphaned pages, not live owners.
    Delete receipts only once the enclosing transaction has been saved.
    """
    receipts = []
    if rnd.get("driver") == "api":
        staged = _checked_api_pending(rnd)
        saved_window = rnd.get("api_window") or _legacy_api_window(rnd)
        if window:
            window, updates = _safe_api_page(window, updates or ())
        winner = _join_api_windows(saved_window, window, staged.get("window"))
        # A delayed direct submitter may carry a newer cached row. It
        # cannot attest to anything beyond the read it is submitting.
        if window:
            updates = [row for row in updates or () if row.get("_read_ns", 0) <= window["read_ns"]]
        limit = max(through or 0, winner.get("read_ns", 0))
        prefix = _receipt_prefix(tid, rnd)
        pattern = re.compile(re.escape(prefix) + r"([1-9][0-9]{0,19})-[a-f0-9]{32}\.pending")
        raw_backup = rnd.get("api_receipt_backup")
        if paths is None:
            paths = _receipts(tid, rnd, prune=True)
        backup = getattr(paths, "backup", None)
        if backup is None:
            backup = _valid_backups(prefix, raw_backup)
        if backup or raw_backup == {}:
            rnd["api_receipt_backup"] = backup
        else:
            rnd.pop("api_receipt_backup", None)
        groups = {}
        for path in set(paths) | {TASKS / name for name in backup}:
            match = pattern.fullmatch(path.name)
            if match:
                groups.setdefault(int(match[1]), []).append(path)
        # Determine the whole contiguous prefix before staging. Never skip a
        # live group to adopt a higher orphan (even with differing digit counts).
        prefix_pages = []
        barriers = getattr(paths, "barriers", set())
        # Staged data is not a new reader's authority to consume a live
        # future group. Nor can a repeated scan forget an unresolved barrier.
        submitted = max(through or 0, (window or {}).get("read_ns", 0))

        inventory = {p.name for group in groups.values() for p in group}
        inventory.update(getattr(paths, "barrier_names", ()))
        deferred = rnd.get("api_deferred_names")
        known = {n for n in deferred if isinstance(n, str) and n in inventory} if isinstance(deferred, list) else set()
        listed = getattr(paths, "listed", set())

        def held(path, seq):
            cooperative = path.stem.rsplit("-", 1)[-1][12] == "9"
            # A missing, previously deferred publication has no current
            # evidence of cooperative handoff. Its own publisher can still
            # submit the same fully visible page under the account lock.
            if (cooperative and seq <= submitted and seq != staged.get("blocked_ns")
                    and path.name not in staged.get("blocked_names", ())
                    and (path.name not in known or (seq == submitted and (
                        path.name in backup or path.name in getattr(paths, "scanned", ()))))):
                return False
            return _receipt_live(path, listed=path.with_suffix(".lease").name in listed)

        blocked = None
        for seq in sorted(set(groups) | barriers):
            group = groups.get(seq, ())
            if seq > limit and not recover:
                break
            if seq in barriers or any(held(path, seq) for path in group):
                blocked = seq
                break
            for path in sorted(group):
                if (seq > limit and not rnd.get("finished") and path.name not in backup
                        and not _published_orphan(path)):
                    continue
                prefix_pages.append((seq, path))
        verified = []
        probed = getattr(paths, "probed", ())
        for seq, path in prefix_pages:
            try:
                seen = path.name in listed or path.name in probed
                page = _receipt_io(lambda: _read_receipt(path, seq, backup, seen))
            except _ReceiptError:
                if path.name not in probed:
                    raise
                # An idle lease revealed a real page despite both directory
                # misses. Defer it and the submitter together on contradiction.
                paths.uncertain.add(seq)
                blocked = seq
                break
            except (ValueError, TypeError, OverflowError, RecursionError):
                page = None
            if page is None or page is _ABSENT_RECEIPT:
                if _receipt_live(path, listed=path.with_suffix(".lease").name in listed):
                    blocked = seq
                    break
                if page is _ABSENT_RECEIPT:
                    inventory.discard(path.name)
                else:
                    log(f"{tid} R{rnd['n']}: ignoring invalid receipt {seq}")
                continue
            verified.append((path, page))
        uncertain = blocked in getattr(paths, "uncertain", ())
        if blocked is not None and (limit >= blocked or uncertain):
            # Another waiter may already have committed this exact read
            # and consumed its file while its owner still holds the lease.
            # A timestamp alone is not proof: require an idempotent replay.
            if (not uncertain and not staged and winner == saved_window
                    and limit <= (saved_window or {}).get("read_ns", 0)
                    and all(rnd.get("api_read_proofs", {}).get(m.get("mid"), {}).get(str(m.get("_read_ns")))
                            == _api_row_digest(m) for m in updates or ())):
                return []
            # Defer the whole transaction, including the direct page and the
            # progress checkpoint. Keep both durable for zero-GET recovery.
            if window:
                _stage_api_page(rnd, window, updates)
            rnd["api_deferred_names"] = sorted(inventory)
            if rnd.get("api_pending") and rnd["api_pending"]["window"]["read_ns"] >= blocked:
                # Preserve the legacy checkpoint shape for older readers.
                rnd["api_pending"].update(blocked_ns=blocked, blocked_names=sorted(inventory))
            return None
        for path, (observed, rows) in verified:
            _stage_api_page(rnd, observed, rows)
            winner = _join_api_windows(winner, observed)
            backup.pop(path.name, None)
            receipts.append(path)
            inventory.discard(path.name)
        # Idle scans must not rewrite a terminal snapshot merely because
        # a future owner exists. On every actual prefix transition preserve
        # the rest of the inventory independently of the consumed pages.
        if known or staged or submitted or verified:
            if inventory:
                rnd["api_deferred_names"] = sorted(inventory)
            else:
                rnd.pop("api_deferred_names", None)
        if not backup and raw_backup != {}:
            rnd.pop("api_receipt_backup", None)
        if winner:
            rnd.update(api_window=winner, sentinel_seen=winner["sentinel_seen"])
    merged = _merge_round_messages(rnd, updates, baseline, consume_pending=True)
    if rnd.get("driver") == "api":
        _purge_api_withdrawals(rnd)
    rnd.update(messages=merged, checks=code_checks(rnd, merged))
    return receipts


def _page_context(rnd, tid, n, after, st, cache):
    concurrent = (
        bool((st or {}).get("anchor_slid"))
        or bool(other_rounds(
            tid, n, port=round_port(rnd), account_id=rnd.get("account_id") or "",
            driver=rnd.get("driver"), room_id=rnd.get("room_id"),
        ))
        or any(r["self"] for r in after)
    )
    own = own_rows(after, cache, rnd, tid, concurrent)
    return concurrent, own, any(how == "sentinel" for _, how in own)


def _window_result(rnd):
    """Return status, display text and refusal from the same merged API snapshot."""
    window = rnd["api_window"]
    checks = rnd.get("checks")
    complete = bool(checks) and all(checks.values())
    if rnd.get("api_conflicts"):
        return "incomplete", "结果不完整（同次读取的消息内容互相矛盾）", None
    if window["invalid_page"]:
        return "incomplete", "消息窗口不完整（历史分页响应格式异常）", None
    if rnd.get("api_reply_downgraded") and not complete:
        return "incomplete", "结果不完整（已保存的正文被撤回或核对码缺失）", None
    if window["window_incomplete"]:
        # For a gap, cached codes alone cannot establish a successful read.
        observed = window["sentinel_seen"] or window["read_ns"] in (rnd.get("api_mid_read_ns") or {}).values()
        if complete and observed:
            return "done", "完成（全部核对码已收回）", None
        return "incomplete", "消息窗口不完整（未能回溯到本轮发送位置且结果缺失）", None

    # A marker ends the conversation; it does not convert a refusal to success.
    # Use ownership context from the winning read, never from the closing waiter.
    concurrent = bool(window.get("concurrent"))
    replies = [m for m in rnd.get("messages") or [] if not concurrent or not m.get("inferred")]
    refusal = classify_refusal(rnd, replies, deferral_ok=concurrent)
    if refusal:
        return "refused", REFUSAL_TEXT[refusal], refusal
    if window["sentinel_seen"]:
        return "done", "完成（收到结束标记）", None
    if complete:
        return "done", "完成（全部核对码已收回）", None
    if rnd.get("messages"):
        return "quiet", "可能已完成（未收到结束标记）", None
    return "incomplete", "结果不完整（未收到正文或结束标记）", None


def finish_round(tid, n, code, status_text, messages, refusal=None, quota_switch=None, sentinel_seen=None,
                 *, baseline=None, window_incomplete=False, invalid_page=False, api_window=None, through=0):
    with records_lock():
        task = load_task(tid)
        rnd = get_round(task, n)
        correct = (rnd.get("finished") and rnd.get("status") in _API_TERMINAL
                   and rnd.get("driver") == "api" and (api_window or rnd.get("api_pending") or messages
                                                      or through or rnd.get("status") == "lost"))
        if rnd.get("status") != "abandoned" and (not rnd.get("finished") or correct):
            # A pending earlier read may change the result even when neither
            # the winning window nor any MID watermark can advance.
            before = copy.deepcopy(rnd) if correct else None
            if sentinel_seen is not None and not api_window:
                rnd["sentinel_seen"] = bool(sentinel_seen)
            # First close and subsequent correction drain the same contiguous
            # orphan prefix. Neither may skip an active future group.
            receipts = _merge_snapshot(tid, rnd, messages, baseline, api_window,
                                       recover=correct or code in _API_TERMINAL, through=0 if correct else through)
            if receipts is None:
                code, status_text, refusal = "incomplete", "结果不完整（等待较早的读取收据）", None
            elif rnd.get("api_window") and (correct or code in _API_TERMINAL):
                code, status_text, refusal = _window_result(rnd)
            rnd.update(finished=True, status=code, status_text=status_text, refusal=refusal)
            if not correct:
                rnd["finished_at"] = time.time()
            if quota_switch is not None:
                rnd["quota_switch"] = quota_switch
            if rnd != before:
                save_task(task)
            _forget_receipts(receipts)
        _remove_active_unlocked(tid, n, port=round_port(rnd), driver=rnd.get("driver"),
                                account_id=rnd.get("account_id"), room_id=rnd.get("room_id"))
    return task


def exit_for(rnd):
    return {"lost": EXIT_ERR, "incomplete": EXIT_ERR, "abandoned": EXIT_ERR, "refused": EXIT_REFUSED, "quota": EXIT_QUOTA}.get(rnd.get("status"), EXIT_DONE)


def _commit_late_api(tid, n, baseline, window, rows, *, recover=False):
    """Store the winning page and its full disposition in one transaction."""
    with records_lock():
        task = load_task(tid)
        cur = get_round(task, n)
        paths = _receipts(tid, cur, prune=True)
        if not cur.get("finished") or cur.get("status") not in _API_TERMINAL:
            if cur.get("finished"):
                _forget_receipts(paths)
            return False
        if (recover and not paths and ("api_receipt_backup" not in cur or cur["api_receipt_backup"] == {})
                and "api_pending" not in cur
                and not (cur.get("status") == "lost" and (cur.get("api_window") or _legacy_api_window(cur)))):
            return False
        before = copy.deepcopy(cur)
        # A late submitter can close a gap itself. Drain newly reachable
        # orphans too, but stop at any still-live future group.
        receipts = _merge_snapshot(tid, cur, rows, baseline, window, recover=True, paths=paths)
        if receipts is None:
            code, text, refusal = "incomplete", "结果不完整（等待较早的读取收据）", None
        elif not cur.get("api_window"):
            # No trusted status to publish, but do persist backup cleanup.
            if "api_receipt_backup" in before and (
                    "api_receipt_backup" not in cur or cur["api_receipt_backup"] != before["api_receipt_backup"]):
                save_json(task_path(tid), task)
            return False
        else:
            code, text, refusal = _window_result(cur)
        cur.update(status=code, status_text=text, refusal=refusal)
        changed = any(cur.get(k) != before.get(k) for k in (
            "messages", "checks", "status", "refusal", "sentinel_seen"))
        if changed:
            cur["late_at"] = time.time()
        if cur != before:
            save_task(task)
        _forget_receipts(receipts)
        return changed


def recheck_late(tid, n, *, strict=False):
    with contextlib.ExitStack() as leases:
        return _recheck_late(tid, n, strict=strict, leases=leases)


def _recheck_late(tid, n, *, strict, leases):
    """Look again at a round that ended as quiet / refused / done-without-sentinel less than LATE_WINDOW ago:
    its Astras can still report after it was closed. Adds what came in since (and fixes the status). True when changed."""
    rnd = get_round(load_task(tid), n)
    rport = round_port(rnd)
    rdrv = str(rnd.get("driver") or "").strip().lower()
    if rdrv == "api":
        is_open = True
    elif rdrv == "safari" or (not rdrv and is_safari_mode()):
        is_open = True
    else:
        is_open = port_open() if rport == PORT else port_open(rport)
    saved_checks = rnd.get("checks") or code_checks(rnd, rnd.get("messages") or [])
    codes_missing = bool(saved_checks) and not all(saved_checks.values())
    saved_window = rnd.get("api_window") or {}
    seen = rnd.get("sentinel_seen", saved_window.get("sentinel_seen"))
    done_without_sentinel = rnd.get("status") == "done" and (codes_missing or seen is False)
    retry_downgrade = (rdrv == "api" and rnd.get("status") == "incomplete"
                       and rnd.get("api_reply_downgraded") and not seen
                       and not saved_window.get("invalid_page"))
    def recover():
        # Also run after a failed/anchorless GET. Reload the task because a
        # writer may have left a backup while this waiter was in its session.
        if rdrv != "api":
            return False
        return _commit_late_api(tid, n, [], None, [], recover=True)

    if (not rnd.get("finished") or not (rnd.get("status") in ("quiet", "refused")
                                       or done_without_sentinel or retry_downgrade)
            or time.time() - (rnd.get("finished_at") or 0) > LATE_WINDOW or not is_open):
        return recover()
    cache = {}

    def late_page(after, st):
        concurrent, own, marker = _page_context(rnd, tid, n, after or [], st, cache)
        seq = st.get("api_read_ns") or st.get("read_seq") or time_ns()
        invalid = bool(st.get("invalid_page"))
        window = dict(read_ns=seq, sentinel_seen=marker, invalid_page=invalid,
                      window_incomplete=invalid or bool(st.get("window_incomplete")))
        if concurrent:
            window["concurrent"] = True
        return window, to_messages(own, cache, rnd["sentinel"], api_read_ns=seq)

    async def read_late(driver, tid, n, cache):
        try:
            after, st = await collect_after(driver, tid, n, cache)
        except (_MessagePageError, json.JSONDecodeError) as exc:
            after, st = None, {"window_incomplete": True, "invalid_page": True,
                               "api_read_ns": getattr(exc, "api_read_ns", None)}
        if after is not None or st.get("window_incomplete"):
            st["_late_page"] = late_page(after, st)
            _publish_receipt(tid, rnd, *st["_late_page"], leases=leases, share=True)
        return after, st

    try:
        after, st = _round_session(rnd, read_late if rdrv == "api" else collect_after, tid, n, cache)
    except _ReceiptError:
        raise
    except (_MessagePageError, json.JSONDecodeError) as exc:
        after, st = None, {"window_incomplete": True, "invalid_page": True,
                           "api_read_ns": getattr(exc, "api_read_ns", None)}
    except (
        Busy,
        NeedHuman,
        RateLimited,
        RuntimeError,
        OSError,
        TimeoutError,
        socket.timeout,
        ssl.SSLError,
        http.client.HTTPException,
        asyncio.TimeoutError,
        SystemExit,
    ) as exc:
        log(f"could not look for late replies of {tid} R{n}: {exc}")
        if recover():
            return True
        if strict and rnd.get("status") == "quiet":
            raise RuntimeError("未能确认迟到回复，请稍后重试") from exc
        return False
    window_incomplete = bool((st or {}).get("window_incomplete"))
    if after is None and not window_incomplete:
        return recover()
    if rdrv == "api":
        page = (st or {}).get("_late_page") or late_page(after, st or {})
        return _commit_late_api(tid, n, rnd.get("messages") or [], *page)
    concurrent, own, marker = _page_context(rnd, tid, n, after or [], st, cache)
    page_messages = to_messages(own, cache, rnd["sentinel"])
    with records_lock():
        task = load_task(tid)
        cur = get_round(task, n)
        if not cur.get("finished") or cur.get("status") not in ("quiet", "refused", "done", "incomplete"):
            return False
        disk = [m for m in cur.get("messages") or [] if not m.get("self")]
        messages = _merge_round_messages(cur, page_messages, rnd.get("messages") or [])
        changed = messages != disk
        checks = code_checks(cur, messages)
        has_sentinel = marker or bool(cur.get("sentinel_seen"))
        if not window_incomplete and not changed and not (marker and not cur.get("sentinel_seen")):
            return False
        sure = [m for m in messages if not m.get("inferred")]
        refusal = classify_refusal(cur, sure if concurrent else messages, deferral_ok=concurrent)
        if has_sentinel or (checks and all(checks.values())):
            code, text = "done", "完成（结束后补收到迟到的结果）"
        elif refusal:
            code, text = "refused", f"{REFUSAL_TEXT[refusal]}（结束后又补收到消息）"
        else:
            added = max(1, len(messages) - len(disk))
            code, text = "quiet", f"可能已完成（结束后补收到 {added} 条迟到的消息，仍未收到结束标记）"
        cur.update(messages=messages, checks=checks, sentinel_seen=has_sentinel)
        cur.update(status=code, status_text=text, refusal=refusal, late_at=time.time())
        save_task(task)
    log(f"{tid} R{n}: checked late replies ({len(messages)} message(s) now); status {code}")
    return True


def cmd_wait(ref, max_secs, quiet_secs, poll=6.0):
    try:
        with contextlib.ExitStack() as leases:
            return _wait(ref, max_secs, quiet_secs, poll, leases)
    except _ReceiptError as exc:
        log(f"{ref}: {exc}")
        return EXIT_ERR


def _wait(ref, max_secs, quiet_secs, poll, leases):
    quiet_progress = quiet_secs is None
    if quiet_progress:
        quiet_secs = 600
    tid, n = parse_ref(ref)
    task = load_task(tid)
    rnd = get_round(task, n)
    n = rnd["n"]
    rport = round_port(rnd)
    rdrv = str(rnd.get("driver") or "").strip().lower()
    if rnd.get("finished"):
        try:
            recheck_late(tid, n, strict=True)
        except RuntimeError as exc:
            log(f"{tid} R{n}: {exc}")
            return EXIT_ERR
        task = load_task(tid)
        rnd = get_round(task, n)
        print(round_output(task, rnd))
        return exit_for(rnd)
    cache, sig = {}, None
    last_change = float(rnd.get("last_change_at") or time.time())
    all_codes_at, busy_at = None, 0.0
    t0 = time.time()
    net_err_count, rate_429_count = 0, 0
    last_messages = [m for m in (rnd.get("messages") or []) if not m.get("self")]
    persisted_messages = list(last_messages)
    observed = {m["mid"]: (m.get("text"), m.get("time")) for m in last_messages if m.get("mid")}
    pending = []  # uncommitted edits, tombstones and API observation stamps
    api_window = closed_task = None

    def _closed_result(latest_task):
        latest = get_round(latest_task, n)
        if api_window and latest.get("status") in _API_TERMINAL:
            # Recheck sequence and disposition under the lock, even for
            # pages that do not themselves contain a new completion marker.
            finish_round(tid, n, "done", "完成", pending,
                         baseline=persisted_messages, api_window=api_window)
            latest_task = load_task(tid)
            latest = get_round(latest_task, n)
        print(round_output(latest_task, latest))
        return exit_for(latest)

    def _persist_progress():
        nonlocal persisted_messages, pending, closed_task
        try:
            with records_lock():
                task_upd = load_task(tid)
                r_upd = get_round(task_upd, n)
                if r_upd.get("finished") or r_upd.get("status") == "abandoned":
                    closed_task = task_upd
                    return False
                r_upd["last_change_at"] = max(last_change, float(r_upd.get("last_change_at") or 0))
                receipts = _merge_snapshot(tid, r_upd, pending, persisted_messages, api_window)
                save_task(task_upd)
                _forget_receipts(receipts)
            persisted_messages = r_upd["messages"]
            pending = []
            return True
        except _ReceiptError:
            raise
        except Exception:
            return False

    def _queue_page(after, st, window):
        nonlocal pending
        read_ns = window["read_ns"] if window else None
        concurrent, own, sentinel_seen = _page_context(rnd, tid, n, after, st, cache)
        if window:
            window["sentinel_seen"] = sentinel_seen
            if concurrent:
                window["concurrent"] = True
        updates = to_messages(own, cache, rnd["sentinel"], api_read_ns=read_ns)
        if read_ns is None:
            updates = [m for m in updates
                       if not m.get("mid") or observed.get(m["mid"]) != (m["text"], m["time"])]
            observed.update({m["mid"]: (m["text"], m["time"]) for m in updates if m.get("mid")})
            mids = {m["mid"] for m in updates if m.get("mid")}
            pending = [m for m in pending if m.get("mid") not in mids]
        # Keep each uncommitted API read, including same-MID edits after
        # failed writes. Only the locked merge knows the authoritative order.
        pending.extend(updates)
        return concurrent, own, sentinel_seen

    async def _read_for_wait(driver, tid, n, cache):
        after, st = await collect_after(driver, tid, n, cache)
        if rdrv != "api" or after is None or not st.get("api_read_ns"):
            return after, st
        # Publish before releasing the account lock. If another reader has
        # already closed the round, use the same receipt as a late reader.
        seq = st["api_read_ns"]
        invalid = bool(st.get("invalid_page"))
        window = dict(read_ns=seq, invalid_page=invalid,
                      window_incomplete=invalid or bool(st.get("window_incomplete")))
        st["_wait_page"] = _queue_page(after, st, window)
        if pending or window["window_incomplete"]:
            with records_lock():
                current = load_task(tid)
                row = get_round(current, n)
                if row.get("finished"):
                    if row.get("status") in _API_TERMINAL:
                        _publish_receipt(tid, row, window, pending, leases=leases, locked=True, share=True)
                elif row.get("status") != "abandoned":
                    _stage_api_page(row, window, pending)
                    try:
                        save_json(task_path(tid), current)
                    except OSError:
                        _publish_receipt(tid, row, window, pending, leases=leases, locked=True, share=True)
        return after, st

    def _is_transient_poll_err(exc):
        if isinstance(
            exc,
            (
                urllib.error.URLError,
                TimeoutError,
                socket.timeout,
                asyncio.TimeoutError,
                ssl.SSLError,
                http.client.HTTPException,
                OSError,
            ),
        ):
            return True
        if isinstance(exc, RuntimeError):
            s = str(exc)
            return bool(re.search(r"HTTP 5\d\d", s)) or "网络错误" in s or "刷新会话异常" in s
        return False

    while True:
        try:
            after, st = _round_session(rnd, _read_for_wait, tid, n, cache)
            net_err_count = 0
            rate_429_count = 0
        except (_MessagePageError, json.JSONDecodeError) as exc:
            current = get_round(load_task(tid), n)
            if rdrv != "api" or not (current.get("finished") or current.get("api_window") != rnd.get("api_window")):
                raise  # ordinary malformed envelope: retain the existing retry/error contract
            after, st = None, {"window_incomplete": True, "invalid_page": True,
                               "api_read_ns": getattr(exc, "api_read_ns", None)}
        except RateLimited as exc:
            hit_quota_text = bool(_QUOTA_LIMIT_RE.search(str(exc.detail or "") + "\n" + str(exc)))
            ra = exc.retry_after
            can_retry_429 = (not hit_quota_text) and (ra is None or ra <= 120) and rate_429_count < 2
            if can_retry_429:
                rate_429_count += 1
                backoff = min(max(float(ra if ra is not None else 10.0), 5.0), 120.0)
                log(f"{tid} R{n}: GET /messages transient HTTP 429 ({rate_429_count}/2); backing off {backoff:.0f}s")
                time.sleep(backoff)
                continue
            if not hit_quota_text:
                if pending:
                    _persist_progress()
                if not quiet_progress:
                    print(round_output(
                        task,
                        get_round(load_task(tid), n),
                        last_messages,
                        f"仍在进行中（ChatGPT API 连续返回暂时性 429 限流：{exc}，未判定为额度耗尽；稍后继续：dotctl wait {tid}）",
                    ))
                return EXIT_RUNNING
            report_aid = str(rnd.get("account_id") or "").strip()
            if not report_aid and rdrv != "api":
                report_aid = _lookup_studio_account_id_by_port(STUDIO_URL, rport)
            if report_aid:
                qres = _report_studio_quota_limit(
                    account_id=report_aid,
                    text=str(exc),
                    reason=f"task {tid} round {n} HTTP 429 rate limit",
                )
                qsw = ({"switched": bool(qres.get("switched")),
                        "active_account": qres.get("active_account"),
                        "message": qres.get("message")}
                       if isinstance(qres, dict) else {"switched": False})
                if qsw.get("switched") and isinstance(qsw.get("active_account"), dict):
                    _ensure_studio_account_launched(qsw["active_account"], wait_secs=15)
                q_status_text = f"账号额度已用完（{exc}；已上报号池）"
            else:
                qsw = {"switched": False, "unreported": True}
                q_status_text = f"账号额度已用完（{exc}；本轮未绑定号池账号，未上报限额）"
            task = finish_round(tid, n, "quota", q_status_text, pending, quota_switch=qsw,
                                baseline=persisted_messages)
            rnd = get_round(task, n)
            print(round_output(task, rnd))
            return exit_for(rnd)
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            asyncio.TimeoutError,
            ssl.SSLError,
            http.client.HTTPException,
            OSError,
            RuntimeError,
        ) as exc:
            if isinstance(exc, (Busy, NeedHuman, RateLimited)) or not _is_transient_poll_err(exc):
                raise
            net_err_count += 1
            if net_err_count > 4:
                raise
            backoff = min(2.0 * net_err_count, 10.0)
            log(f"{tid} R{n}: transient poll error ({net_err_count}/4): {exc}; retrying in {backoff:.0f}s")
            time.sleep(backoff)
            continue
        cur_task_poll = load_task(tid)
        cur_rnd_poll = get_round(cur_task_poll, n)
        st = st or {}
        invalid_page = bool(st.get("invalid_page"))
        window_incomplete = invalid_page or bool(st.get("window_incomplete"))
        read_ns = (st.get("api_read_ns") or st.get("read_seq") or time_ns()) if rdrv == "api" else None
        if read_ns:
            api_window = dict(read_ns=read_ns, window_incomplete=window_incomplete,
                              invalid_page=invalid_page, sentinel_seen=False)
        if cur_rnd_poll.get("finished") and (
            not api_window or cur_rnd_poll.get("status") not in _API_TERMINAL
            or (after is None and not window_incomplete)
        ):
            if rdrv == "api" and after is None and not window_incomplete:
                _commit_late_api(tid, n, [], None, [], recover=True)
                cur_task_poll = load_task(tid)
                cur_rnd_poll = get_round(cur_task_poll, n)
            print(round_output(cur_task_poll, cur_rnd_poll))
            return exit_for(cur_rnd_poll)
        if after is None:
            cur = cur_rnd_poll
            if window_incomplete:
                task = finish_round(
                    tid, n, "incomplete", "消息窗口不完整（未能回溯到本轮发送位置）",
                    pending, baseline=persisted_messages, window_incomplete=True,
                    invalid_page=invalid_page, api_window=api_window,
                )
                rnd = get_round(task, n)
                print(round_output(task, rnd))
                return exit_for(rnd)
            sending = cur.get("status") == "sending"  # another dotctl is still typing it
            now = time.time()
            in_grace = now - (cur.get("sent_at") or t0) < 120
            # Real pages include rows, even for an empty API result. A
            # sequence-only receipt probe (no page, no wait) must still
            # reconcile previously published observations under the lock.
            receipt_only = rdrv == "api" and max_secs == 0 and "rows" not in st and st.get("api_read_ns")
            if sending or (in_grace and not receipt_only):
                remaining = max_secs - (now - t0)
                if remaining > 0:
                    time.sleep(min(poll, remaining))
                    continue
                if not quiet_progress:
                    why = "is still being sent" if sending else "is not yet visible"
                    print(f"task {tid} round {n} {why}; run: dotctl wait {tid}", file=sys.stderr)
                return EXIT_RUNNING
            # No usable page here. The read sequence still bounds which
            # earlier receipt may establish a real answer inside the lock.
            task = finish_round(tid, n, "lost", "我们的消息不在 Dot 对话里（多半没有发出去）",
                                pending, baseline=persisted_messages, through=read_ns)
            final = get_round(task, n)
            if final.get("status") == "lost":
                print(f"task {tid} round {n}: our message is not in the Dot conversation (probably never sent); "
                      "marked the round as lost, a new round can be sent", file=sys.stderr)
            else:
                print(round_output(task, final))
            return exit_for(final)
        concurrent, own, sentinel_seen = st.get("_wait_page") or _queue_page(after, st, api_window)
        if api_window:
            api_window["sentinel_seen"] = sentinel_seen
            if concurrent:
                api_window["concurrent"] = True
        rows = [r for r, _ in own]
        content_sig = tuple((r["mid"], cache.get(r["mid"], "")) for r in rows)
        new_sig = content_sig if concurrent else (content_sig, st["typing"])
        sig_changed = new_sig != sig
        if sig_changed:
            now_chg = time.time()
            if sig is not None:
                log(f"{tid} R{n}: {len(rows)} Dot message(s) so far"
                    + (" · Dot is working" if (not concurrent and st["typing"]) else ""))
                last_change = now_chg
            elif not rnd.get("last_change_at"):
                last_change = now_chg
            sig = new_sig
        if cur_rnd_poll.get("finished"):
            return _closed_result(cur_task_poll)
        disk = cur_rnd_poll.get("messages") or []
        if sig_changed or pending or cur_rnd_poll.get("api_pending") or window_incomplete or invalid_page:
            if _persist_progress():
                disk = persisted_messages
            elif closed_task is not None:
                return _closed_result(closed_task)
        else:
            persisted_messages = disk
        messages = _merge_round_messages(cur_rnd_poll, pending, persisted_messages) if pending else disk
        last_messages = messages
        sure = [m for m in messages if not m.get("inferred")]
        checks = code_checks(rnd, messages)
        all_codes_in = bool(checks) and all(checks.values())
        if all_codes_in and all_codes_at is None:
            all_codes_at = time.time()
        alerts = st.get("alerts") or []
        if concurrent:
            # Dot's "working" indicator is global; while our results are not all in, it may be our Astras working.
            busy = st.get("typingOnly") or (st.get("working") and not (sentinel_seen or all_codes_in))
            fast_refusal = classify_refusal(rnd, sure, deferral_ok=True)  # only messages that are surely ours
            fast_quota = detect_quota(rnd, sure, alerts)
        else:
            busy = st["typing"]
            fast_refusal = classify_refusal(rnd, messages)
            fast_quota = detect_quota(rnd, messages, alerts)
        if busy:
            busy_at = time.time()
        idle = bool(rows or messages) and not busy
        quiet_for = time.time() - max(last_change, busy_at)  # a flicker of the working indicator restarts nothing
        eff_quiet_secs = (
            max(quiet_secs, 1800)
            if (rdrv == "api" and not astra_evidence(rnd, messages) and not fast_refusal and not fast_quota)
            else quiet_secs
        )
        status = None
        if invalid_page:
            status = ("incomplete", "消息窗口不完整（历史分页响应格式异常）")
        elif sentinel_seen:
            status = ("done", "完成（收到结束标记）")
        elif all_codes_in and not st.get("typingOnly") and time.time() - max(last_change, all_codes_at) >= ALL_CODES_QUIET:
            status = ("done", f"完成（全部核对码已收回，{ALL_CODES_QUIET} 秒无新消息）")
        elif fast_quota and not st.get("typingOnly") and quiet_for >= REFUSAL_QUIET:
            status = ("quota", f"账号额度已用完（{REFUSAL_QUIET} 秒没有新消息）")
        elif fast_refusal and rows and not st.get("typingOnly") and quiet_for >= REFUSAL_QUIET:
            status = ("refused", f"{REFUSAL_TEXT[fast_refusal]}（{REFUSAL_QUIET} 秒没有新消息）")
        elif idle and quiet_for >= eff_quiet_secs:
            status = ("quiet", f"可能已完成（{eff_quiet_secs} 秒没有新消息，未收到结束标记）")
        if status:
            quota_text = (None if (invalid_page or sentinel_seen or all_codes_in or status[0] == "done")
                          else detect_quota(rnd, sure if concurrent else messages, alerts))
            if quota_text:
                report_aid = str(rnd.get("account_id") or "").strip()
                if not report_aid and rdrv != "api":
                    report_aid = _lookup_studio_account_id_by_port(STUDIO_URL, rport)
                if report_aid:
                    res = _report_studio_quota_limit(
                        account_id=report_aid,
                        text=quota_text,
                        reason=f"task {tid} round {n} quota limit",
                    )
                    qsw = ({"switched": bool(res.get("switched")),
                            "active_account": res.get("active_account"),
                            "message": res.get("message")}
                           if isinstance(res, dict) else {"switched": False})
                    if qsw.get("switched") and isinstance(qsw.get("active_account"), dict):
                        _ensure_studio_account_launched(qsw["active_account"], wait_secs=15)
                    q_status_text = "账号额度已用完（已上报号池）"
                else:
                    qsw = {"switched": False, "unreported": True}
                    q_status_text = "账号额度已用完（本轮未绑定号池账号，未上报限额）"
                task = finish_round(tid, n, "quota", q_status_text, pending,
                                    quota_switch=qsw, sentinel_seen=sentinel_seen, baseline=persisted_messages)
                rnd = get_round(task, n)
                print(round_output(task, rnd))
                return exit_for(rnd)
            refusal = None
            if not api_window:
                refusal = classify_refusal(rnd, sure if concurrent else messages, deferral_ok=concurrent)
                if refusal and status[0] != "refused" and not invalid_page:
                    status = ("refused", f"{REFUSAL_TEXT[refusal]}（{status[1]}）")
            task = finish_round(tid, n, status[0], status[1], pending, refusal, sentinel_seen=sentinel_seen,
                                baseline=persisted_messages, window_incomplete=window_incomplete,
                                invalid_page=invalid_page, api_window=api_window)
            if api_window:
                # A competing correction may already have committed since
                # this writer released the record lock.
                task = load_task(tid)
            rnd = get_round(task, n)
            print(round_output(task, rnd))
            auto_clean_scratch()
            return exit_for(rnd)
        if time.time() - t0 >= max_secs:
            latest_task = load_task(tid)
            latest_rnd = get_round(latest_task, n)
            if latest_rnd.get("finished"):
                return _closed_result(latest_task)
            if pending:
                _persist_progress()
            latest_task = load_task(tid)
            latest_rnd = get_round(latest_task, n)
            if latest_rnd.get("finished"):
                return _closed_result(latest_task)
            if not quiet_progress:
                print(round_output(latest_task, latest_rnd, latest_rnd.get("messages") or messages,
                                   f"仍在进行中（本次等待到时，继续：dotctl wait {tid}）"))
            return EXIT_RUNNING
        time.sleep(min(poll, max(0.0, max_secs - (time.time() - t0))))


# ---------------------------------------------------------------- task commands

def cmd_note(ref, text, title, summary):
    if not text or not text.strip():
        raise SystemExit("empty note (pass -f FILE, -m TEXT, or pipe it on stdin)")
    tid, n = parse_ref(ref)
    with task_txn(tid) as task:
        if summary:
            task["summary"] = {"text": text.strip(), "at": time.time()}
        else:
            add_note(task, title or f"{_host_name()} 审核意见", text, n)
    print(f"recorded; context document: {task['doc']}")
    return EXIT_DONE


def cmd_retry(args):
    tid, _ = parse_ref(args.tid)
    task = load_task(tid)
    if not task["rounds"]:
        raise SystemExit(f"task {tid} has no round to retry")
    last = task["rounds"][-1]
    if not last.get("finished"):
        raise SystemExit(f"task {tid} round {last['n']} has not finished yet; first run: dotctl wait {tid}")
    if not args.dry_run and recheck_late(tid, last["n"]):
        task = load_task(tid)
        last = task["rounds"][-1]
        if astra_evidence(last, last.get("messages", [])):
            print(round_output(task, last))
            print(f"task {tid} round {last['n']}: Astra results arrived after the round was closed (above); "
                  "not resending. Review them like any finished round.", file=sys.stderr)
            return exit_for(last)
    failed = last.get("status") in ("refused", "lost", "incomplete", "abandoned", "quota") or not astra_evidence(last, last.get("messages", []))
    if not failed and not args.force:
        raise SystemExit(f"task {tid} round {last['n']} got Astra results ({last.get('status_text')}); send the next "
                         f"round with `dotctl run --task {tid}` instead (or retry --force)")
    if (last.get("refusal") or classify_refusal(last, last.get("messages", []))) == "policy" and not args.force:
        raise SystemExit(f"Dot refused task {tid} on policy grounds; resending it does not help. Report it to the "
                         "user (retry --force only if the user asks for it)")
    if last.get("status") == "quota" and same_account_round(last) and not args.force:
        label = current_account_label() or last.get("account_label") or current_account_id() or f"端口 {PORT}"
        raise SystemExit(f"号池没有切到别的号（当前仍是 {label}），在已用完的号上重发没有用；"
                         "等冷却结束或在 Studio 加号后再 retry（强制重发请加 --force）")
    tasks, count, comp = list(last.get("tasks") or []), last.get("count") or 1, last.get("companion")
    if comp:  # the companion is added again when it is still needed
        count -= 1
        tasks = [t for k, t in enumerate(tasks, 1) if k != comp]
    spec = {"request": last.get("request", ""), "tasks": tasks, "count": count,
            "model": last.get("model") or LEGACY_MODEL, "effort": last.get("effort") or "Ultra",
            "inline": last.get("mode") == "inline",
            "mode": last.get("mode"), "retry_of": last["n"], "solo": args.solo,
            "fresh": bool(last.get("fresh") or args.fresh),
            "readonly": bool(last.get("readonly") or args.readonly),
            "overlap_ok": bool(last.get("overlap_ok") or args.allow_overlap)}
    if args.dry_run:
        return preview(task, dict(spec, peers=active_peers(task, read_all_active())))
    if not is_safari_mode() and not is_api_mode() and (last.get("status") == "quota" or round_port(last) != PORT) and not port_open():
        log(f"target account browser (port {PORT}) is not running; launching it first")
        launched_via_studio = False
        if isinstance(POOL_ACCOUNT, dict) and POOL_ACCOUNT.get("id"):
            sres = _ensure_studio_account_launched(POOL_ACCOUNT, wait_secs=30)
            if sres is True:
                launched_via_studio = True
            elif isinstance(sres, tuple):
                sdata, serr = sres
                if not serr and isinstance(sdata, dict) and port_open():
                    launched_via_studio = True
        if not launched_via_studio:
            rc = cmd_launch(retry_tid=tid)
            if rc != EXIT_DONE:
                return rc
    tid, n = dispatch(task, False, spec, args.queue_wait, serial=args.serial, max_concurrent=args.max_concurrent)
    print(f"task: {tid} round {n} (retry of round {last['n']})", file=sys.stderr)
    return cmd_wait(tid, args.max, args.quiet, getattr(args, "poll", 6.0))


_SCRATCH_NAME = re.compile(
    r"(?P<project>[\w.-]+)-(?P<tid>T[0-9A-F]{6})-R(?P<n>[1-9][0-9]*)(?:-A(?P<i>[1-9][0-9]*))?"
)


def _cleanup_directory(path):
    """Fail closed on links, including a link above the configured root."""
    path = Path(path).absolute()
    if path == path.parent or ".." in path.parts:
        raise ValueError("unsafe directory")
    for part in reversed((path, *path.parents)):
        if not stat.S_ISDIR(part.lstat().st_mode):
            raise ValueError(f"not a real directory: {part.name}")
    if path.resolve(strict=True) != path:
        raise ValueError("directory resolution changed")
    return path


def _cleanup_open(path, *, create=False, writable=False):
    flags = os.O_RDWR if writable else os.O_RDONLY
    if create:
        flags |= os.O_CREAT
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with contextlib.ExitStack() as on_failure:
        on_failure.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"unsafe metadata: {path.name}")
        fh = os.fdopen(fd, "r+b" if writable else "rb")
        on_failure.pop_all()
        return fh


def _cleanup_json(path):
    # load_json intentionally tolerates unreadable records. Here an unreadable
    # active file must never be interpreted as an empty active list.
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("ambiguous JSON keys")
        return obj

    with _cleanup_open(path) as fh:
        obj = json.loads(fh.read().decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise ValueError(f"invalid metadata: {path.name}")
    return obj


@contextlib.contextmanager
def _cleanup_guard(dry_run):
    """Share the reservation lock. Never wait on a port while holding it."""
    data = _cleanup_directory(DATA)
    if TASK_LOCK.absolute().parent != data:
        raise ValueError("unexpected task lock location")
    with contextlib.ExitStack() as locks:
        def lock(path, *, records=False):
            try:
                fh = locks.enter_context(_cleanup_open(path, create=records and not dry_run, writable=True))
            except FileNotFoundError:
                if records and dry_run:
                    return  # A preview never creates even a missing lock file.
                raise
            if os.fstat(fh.fileno()).st_size or not _try_file_lock(fh):
                raise Busy(f"scratch kept: {path.name} is busy or has unknown contents")
            locks.callback(_unlock_file, fh)

        lock(TASK_LOCK, records=True)
        _cleanup_directory(TASKS)
        active = set()
        for name in os.listdir(data):
            if name.startswith(("dotctl", "active")) and name.endswith(".lock"):
                lock(data / name)
            elif name == "busy.json" or (name.startswith("active") and name.endswith(".json")):
                raw = _cleanup_json(data / name)
                entries = [raw] if name == "busy.json" else raw.get("tasks")
                if not isinstance(entries, list) or ("tid" in raw and name != "busy.json"):
                    raise ValueError(f"invalid active file: {name}")
                for item in entries:
                    tid = item.get("tid") if isinstance(item, dict) else None
                    if not isinstance(tid, str) or not re.fullmatch(r"T[0-9A-F]{6}", tid):
                        raise ValueError(f"invalid active entry: {name}")
                    active.add(tid)  # Even a stale marker vetoes deletion.
        yield active


def _cleanup_record(tid, root):
    """Return only small ownership metadata. Do not keep whole task histories in a sweep."""
    task = _cleanup_json(task_path(tid))
    project = task.get("project")
    if (task.get("tid") != tid or "alias_of" in task or not isinstance(project, str)
            or safe_name(project) != project):
        raise ValueError("task identity mismatch")
    if not _is_task_closed(task):
        raise ValueError("task not closed")
    closed = task["closed"]
    at = task.get("updated_at", 0)
    if isinstance(closed, dict):
        if closed.get("keep_scratch"):
            raise ValueError("--keep-scratch")
        at = closed["at"]
    if type(at) not in (int, float) or not math.isfinite(at) or at < 0:
        raise ValueError("invalid closure time")
    records = task.get("rounds")
    if not isinstance(records, list) or not records:
        raise ValueError("missing rounds")
    rounds = {}
    for rnd in records:
        if not isinstance(rnd, dict) or rnd.get("finished") is not True or rnd.get("status") not in (
                "done", "closed", "completed"):
            raise ValueError("round unfinished or outcome uncertain")
        n, count, mode = rnd.get("n"), rnd.get("count"), rnd.get("mode")
        if (type(n) is not int or n <= 0 or n in rounds
                or (count is not None and (type(count) is not int or count < 1))
                or mode not in (None, "simple", "inline", "brief")):
            raise ValueError("invalid round metadata")
        if rnd.get("scratch_root", str(root)) != str(root):
            raise ValueError("different scratch root")
        if isinstance(closed, dict):
            for key in ("sent_at", "finished_at"):
                when = rnd.get(key, 0)
                if type(when) not in (int, float) or not math.isfinite(when) or when > at:
                    raise ValueError("round newer than closure")
        checks = rnd.get("checks")
        if checks is not None and (not isinstance(checks, dict) or any(
                not re.fullmatch(r"[1-9][0-9]*", key) or type(ok) is not bool
                or (count is not None and int(key) > count) for key, ok in checks.items())):
            raise ValueError("invalid check code record")
        rounds[n] = (count, mode, checks)
    return project, at, rounds


def _cleanup_skip_reason(match, record, force_clean):
    project, _, rounds = record
    n, i = int(match["n"]), match["i"]
    mismatch = "project, round or Astra mismatch"
    if match["project"] != project or n not in rounds:
        return mismatch
    count, mode, checks = rounds[n]
    if i is None:
        if mode == "brief":
            return mismatch
    elif mode in ("simple", "inline") or count is None or int(i) > count:
        return mismatch
    # A sentinel can precede a late result. Re-evaluate on each sweep
    # rather than setting a permanent keep flag. Shared roots are indivisible.
    if checks is not None and not force_clean:
        complete = checks.get(i) if i else (checks and len(checks) == count and all(checks.values()))
        if not complete:
            return "missing check code (核对码未回报); verify before close --force-clean"
    return None


def _scratch_tree(parent_fd, name, device, *, remove=False, expected=None, seen=None, _depth=0):
    """Preflight the entire tree before deletion. Every descent is relative
    to a directory fd and rejects top-level symlinks, special files and device changes.
    Nested symlinks (e.g. pytest-current, .venv/lib64) are unlinked directly without
    ever following their targets."""
    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if info.st_dev != device or (expected is not None and not os.path.samestat(info, expected)):
        raise ValueError("changed entry or mount")
    if seen is None:
        seen = set()  # one per candidate tree and traversal, including all descendants
    if stat.S_ISLNK(info.st_mode):
        if _depth == 0:
            raise ValueError("link or special file")
        if remove:
            os.unlink(name, dir_fd=parent_fd)
        return 0
    if stat.S_ISREG(info.st_mode):
        if info.st_nlink != 1:
            raise ValueError("hard link or unreliable link count")
        # Some shared filesystems report nlink=1 for every name. Never
        # double-count such an inode or begin removing the affected tree.
        identity = info.st_dev, info.st_ino
        if identity in seen:
            raise ValueError("duplicate inode (possible hard link)")
        seen.add(identity)
        if remove:
            os.unlink(name, dir_fd=parent_fd)
        return info.st_size
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("link or special file")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent_fd)
    try:
        if not os.path.samestat(info, os.fstat(fd)):
            raise ValueError("changed directory")
        size = sum(
            _scratch_tree(fd, child, device, remove=remove, seen=seen, _depth=_depth + 1)
            for child in os.listdir(fd)
        )
    finally:
        os.close(fd)
    if remove:
        if not os.path.samestat(info, os.stat(name, dir_fd=parent_fd, follow_symlinks=False)):
            raise ValueError("changed directory")
        os.rmdir(name, dir_fd=parent_fd)
    return size


def _clean_locked(root, fd, active, *, tid, dry_run, keep_recent, orphans, force_clean=False):
    names = os.listdir(fd)
    candidates, reasons, records = {}, {}, {}
    for name in names:
        match = _SCRATCH_NAME.fullmatch(name)
        if not match:
            if not tid:
                reasons[name] = "not a task artifact"
            continue
        key = match["tid"]
        if tid and key != tid:
            continue
        if key in active:
            reasons[name] = "active marker"
            continue
        if key not in records:
            try:
                records[key] = _cleanup_record(key, root)
            except FileNotFoundError:
                records[key] = "orphan (preview only)" if orphans else "unknown task"
            except (ValueError, OSError, RecursionError, OverflowError) as exc:
                records[key] = f"unverified: {exc}"
        record = records[key]
        if isinstance(record, str):
            reasons[name] = record
        elif reason := _cleanup_skip_reason(match, record, force_clean):
            reasons[name] = reason
        else:
            candidates[name] = key
    recent = set()
    if keep_recent:
        times = {key: records[key][1] for key in candidates.values()}
        protected = heapq.nlargest(keep_recent, (when for when in times.values() if when))
        # Do not break equal timestamps by arbitrary directory enumeration order.
        if protected:
            recent = {key for key, when in times.items() if when >= protected[-1]}
        recent.update(key for key, when in times.items() if not when)
    # Preflight all eligible trees before unlinking anything. Shared mounts
    # can report nlink=1 even for aliases in different candidate trees.
    prepared, inode_counts = {}, {}
    failed = False
    for name, key in candidates.items():
        if key in recent:
            reasons[name] = "recent closure"
            continue
        try:
            path = root / name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or path.resolve(strict=True) != path or path.parent != root:
                raise ValueError("unsafe path")
            seen = set()
            total = _scratch_tree(fd, name, os.fstat(fd).st_dev, expected=info, seen=seen)
        except (ValueError, OSError, RecursionError, RuntimeError) as exc:
            failed |= isinstance(exc, OSError)
            reasons[name] = f"unsafe or incomplete: {exc}"
            continue
        prepared[name] = (info, total, seen)
        for identity in seen:
            inode_counts[identity] = inode_counts.get(identity, 0) + 1

    size = removed = 0
    for name, (info, total, seen) in prepared.items():
        if any(inode_counts[identity] > 1 for identity in seen):
            reasons[name] = "duplicate inode across candidates"
            continue
        try:
            if not dry_run:
                if not os.path.samestat(root.lstat(), os.fstat(fd)):
                    raise ValueError("scratch root changed")
                _scratch_tree(fd, name, info.st_dev, expected=info, remove=True)
            print(f"{'WOULD DELETE' if dry_run else 'DELETED'} {name} ({total} bytes)")
            size += total
            removed += 1
        except (ValueError, OSError, RecursionError, RuntimeError) as exc:
            # A failed unlink may have removed part of this one directory.
            failed |= isinstance(exc, OSError)
            reasons[name] = f"unsafe or incomplete: {exc}"
    for name, reason in reasons.items():
        print(f"KEEP {name!r}: {reason}")
    print(f"{'preview' if dry_run else 'clean'}: {removed} entries, {size} bytes, {len(reasons)} retained")
    return EXIT_ERR if failed else EXIT_DONE


def _fmt_bytes(n):
    val = float(max(0, n))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{int(n)} B"


def _tree_size_readonly(parent_fd, name, device):
    """Best-effort size walk for protected scratch entries without following symlinks."""
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return 0
    if info.st_dev != device or stat.S_ISLNK(info.st_mode):
        return 0
    if stat.S_ISREG(info.st_mode):
        return info.st_size
    if not stat.S_ISDIR(info.st_mode):
        return 0
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent_fd)
    except OSError:
        return 0
    try:
        return sum(_tree_size_readonly(fd, child, device) for child in os.listdir(fd))
    except OSError:
        return 0
    finally:
        os.close(fd)


def _auto_task_state(tid, root, cache):
    """Classify a task for automatic scratch retention.

    Returns ("protected", ...) if any round is still running/unfinished or record is unreadable,
    ("orphan", 0) if the task JSON no longer exists,
    or ("done", ts, is_closed, keep_scratch) if all rounds are finished.
    """
    if tid in cache:
        return cache[tid]
    try:
        task = _cleanup_json(task_path(tid))
    except FileNotFoundError:
        cache[tid] = ("orphan",)
        return cache[tid]
    except (ValueError, OSError, RecursionError, OverflowError):
        cache[tid] = ("protected", "unreadable task record")
        return cache[tid]
    if task.get("status") in ("sending", "running", "queued", "pending"):
        cache[tid] = ("protected", "task running")
        return cache[tid]
    rounds = task.get("rounds")
    if not isinstance(rounds, list) or not rounds:
        cache[tid] = ("protected", "missing rounds")
        return cache[tid]
    timestamps = []
    for rnd in rounds:
        if (not isinstance(rnd, dict) or rnd.get("finished") is not True
                or rnd.get("status") in ("sending", "running", "queued", "pending")):
            cache[tid] = ("protected", "round unfinished")
            return cache[tid]
        if rnd.get("scratch_root", str(root)) != str(root):
            cache[tid] = ("protected", "different scratch root")
            return cache[tid]
        for key in ("finished_at", "sent_at"):
            val = rnd.get(key)
            if type(val) in (int, float) and math.isfinite(val) and val > 0:
                timestamps.append(float(val))
    closed = task.get("closed")
    keep_scratch = isinstance(closed, dict) and bool(closed.get("keep_scratch"))
    if isinstance(closed, dict):
        val = closed.get("at")
        if type(val) in (int, float) and math.isfinite(val) and val > 0:
            timestamps.append(float(val))
    upd = task.get("updated_at")
    if type(upd) in (int, float) and math.isfinite(upd) and upd > 0:
        timestamps.append(float(upd))
    ts = max(timestamps) if timestamps else 0.0
    cache[tid] = ("done", ts, _is_task_closed(task), keep_scratch)
    return cache[tid]


def _auto_clean_locked(root, fd, active, *, now, max_age, max_bytes, dry_run=False, verbose=False):
    """Automatically prune expired (>max_age) completed/stale scratch entries and enforce max_bytes cap."""
    names = os.listdir(fd)
    if not names:
        if verbose:
            print(f"{'preview' if dry_run else 'auto-clean'}: 0 entries, 0 bytes, 0 retained")
        return 0, 0
    dev = os.fstat(fd).st_dev
    cache = {}
    deletable = []
    protected_bytes = 0
    retained = {}
    inode_counts = {}

    for name in names:
        try:
            path = root / name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or path.resolve(strict=True) != path or path.parent != root:
                retained[name] = "unsafe path or symlink"
                continue
        except (ValueError, OSError, RuntimeError):
            retained[name] = "stat failed"
            continue

        match = _SCRATCH_NAME.fullmatch(name)
        if match:
            key = match["tid"]
            if key in active:
                protected_bytes += _tree_size_readonly(fd, name, dev)
                retained[name] = "active marker"
                continue
            state = _auto_task_state(key, root, cache)
            if state[0] == "protected":
                protected_bytes += _tree_size_readonly(fd, name, dev)
                retained[name] = state[1]
                continue
            if state[0] == "orphan":
                ts = float(info.st_mtime)
                priority = 1
                expired = max_age > 0 and (now - ts) >= max_age
                kind = "orphan"
            else:
                _, task_ts, is_closed, keep_scratch = state
                ts = task_ts if task_ts > 0 else float(info.st_mtime)
                priority = 3 if keep_scratch else (0 if is_closed else 1)
                expired = (not keep_scratch) and max_age > 0 and (now - ts) >= max_age
                kind = "keep-scratch" if keep_scratch else ("closed" if is_closed else "completed-unclosed")
        else:
            ts = float(info.st_mtime)
            priority = 2
            expired = max_age > 0 and (now - ts) >= max_age
            kind = "untracked"

        try:
            seen = set()
            size = _scratch_tree(fd, name, dev, expected=info, seen=seen)
        except (ValueError, OSError, RecursionError, RuntimeError) as exc:
            protected_bytes += _tree_size_readonly(fd, name, dev)
            retained[name] = f"unsafe or incomplete: {exc}"
            continue

        for identity in seen:
            inode_counts[identity] = inode_counts.get(identity, 0) + 1
        deletable.append({
            "name": name, "info": info, "size": size, "seen": seen,
            "priority": priority, "ts": ts, "expired": expired, "kind": kind,
        })

    safe_deletable = []
    for item in deletable:
        if any(inode_counts[identity] > 1 for identity in item["seen"]):
            protected_bytes += item["size"]
            retained[item["name"]] = "duplicate inode across candidates"
            continue
        safe_deletable.append(item)

    total_bytes = protected_bytes + sum(item["size"] for item in safe_deletable)
    to_remove = []
    remaining = []
    for item in sorted(safe_deletable, key=lambda x: (x["priority"], x["ts"], x["name"])):
        if item["expired"]:
            to_remove.append((item, f"expired ({item['kind']})"))
            total_bytes -= item["size"]
        else:
            remaining.append(item)

    if max_bytes > 0 and total_bytes > max_bytes:
        still_remaining = []
        for item in remaining:
            if total_bytes > max_bytes:
                to_remove.append((item, f"over {_fmt_bytes(max_bytes)} cap ({item['kind']})"))
                total_bytes -= item["size"]
            else:
                still_remaining.append(item)
        remaining = still_remaining

    removed = freed = 0
    for item, why in to_remove:
        name, info, size = item["name"], item["info"], item["size"]
        try:
            if not dry_run:
                if not os.path.samestat(root.lstat(), os.fstat(fd)):
                    raise ValueError("scratch root changed")
                _scratch_tree(fd, name, info.st_dev, expected=info, remove=True)
            if verbose:
                print(f"{'WOULD DELETE' if dry_run else 'DELETED'} {name} ({_fmt_bytes(size)}) [{why}]")
            removed += 1
            freed += size
        except (ValueError, OSError, RecursionError, RuntimeError) as exc:
            total_bytes += size
            retained[name] = f"remove failed: {exc}"

    for item in remaining:
        retained[item["name"]] = f"within limits ({item['kind']}, {_fmt_bytes(item['size'])})"

    if verbose:
        for name, reason in retained.items():
            print(f"KEEP {name!r}: {reason}")
        print(
            f"{'preview' if dry_run else 'auto-clean'}: {removed} entries, {_fmt_bytes(freed)}, "
            f"{len(retained)} retained ({_fmt_bytes(total_bytes)} total)"
        )
    elif not dry_run and removed > 0:
        log(f"auto-clean scratch: removed {removed} entries ({_fmt_bytes(freed)}), remaining {_fmt_bytes(total_bytes)}")
    return removed, freed


def auto_clean_scratch(*, now=None, max_age=None, max_bytes=None, dry_run=False, verbose=False):
    """Best-effort automatic scratch retention (default: >24h completed/stale or >2GB total)."""
    eff_age = SCRATCH_AUTO_MAX_AGE if max_age is None else max_age
    eff_cap = SCRATCH_MAX_BYTES if max_bytes is None else max_bytes
    if eff_age <= 0 and eff_cap <= 0:
        return 0, 0
    if (not hasattr(os, "O_NOFOLLOW") or os.listdir not in os.supports_fd
            or not {os.open, os.stat, os.unlink, os.rmdir}.issubset(os.supports_dir_fd)):
        return 0, 0
    try:
        SCRATCH_DIR.lstat()
    except FileNotFoundError:
        if verbose:
            print("scratch: no directory, nothing to clean")
        return 0, 0
    try:
        root = _cleanup_directory(SCRATCH_DIR)
        with _cleanup_guard(dry_run) as active:
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if not os.path.samestat(root.lstat(), os.fstat(fd)):
                    raise ValueError("scratch root changed")
                return _auto_clean_locked(
                    root, fd, active,
                    now=time.time() if now is None else now,
                    max_age=eff_age,
                    max_bytes=eff_cap,
                    dry_run=dry_run,
                    verbose=verbose,
                )
            finally:
                os.close(fd)
    except (Busy, ValueError, OSError, RecursionError, OverflowError, RuntimeError) as exc:
        if verbose:
            raise RuntimeError(f"scratch kept: {exc}") from exc
        return 0, 0


def cmd_clean(tid=None, *, dry_run=False, keep_recent=None, orphans=False, force_clean=False, auto=False):
    if auto:
        auto_clean_scratch(dry_run=dry_run, verbose=True)
        return EXIT_DONE
    if force_clean and not tid:
        raise ValueError("--force-clean requires an exact task ID")
    if orphans and not dry_run:
        raise ValueError("--orphans requires --dry-run")
    if keep_recent is None:
        keep_recent = 0 if tid else 3
    if (not hasattr(os, "O_NOFOLLOW") or os.listdir not in os.supports_fd
            or not {os.open, os.stat, os.unlink, os.rmdir}.issubset(os.supports_dir_fd)):
        raise RuntimeError("scratch kept: safe directory-relative operations unavailable")
    try:
        SCRATCH_DIR.lstat()
    except FileNotFoundError:
        print("scratch: no directory, nothing to clean")
        return EXIT_DONE
    try:
        root = _cleanup_directory(SCRATCH_DIR)
        with _cleanup_guard(dry_run) as active:
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if not os.path.samestat(root.lstat(), os.fstat(fd)):
                    raise ValueError("scratch root changed")
                return _clean_locked(root, fd, active, tid=tid, dry_run=dry_run,
                                     keep_recent=keep_recent, orphans=orphans, force_clean=force_clean)
            finally:
                os.close(fd)
    except (ValueError, RecursionError, OverflowError) as exc:
        raise RuntimeError(f"scratch kept: {exc}") from exc


def cmd_close(ref, message, *, keep_scratch=False, force_clean=False):
    # Unlike a read, closure must not follow an alias, silently close a newer
    # round, or replace linked metadata with a freshly trusted record.
    match = TID_RE.fullmatch(ref.strip())
    if not match:
        raise SystemExit("close requires a task ID")
    tid = match[1].upper()
    with records_lock():
        try:
            _cleanup_directory(TASKS)
            if hasattr(os, "O_NOFOLLOW"):
                task = _cleanup_json(task_path(tid))
            else:
                if not stat.S_ISREG(task_path(tid).lstat().st_mode):
                    raise ValueError("unsafe task record")
                task = load_task(tid)
        except ValueError as exc:
            raise RuntimeError(f"refusing to close {tid}: {exc}") from exc
        rounds = task.get("rounds")
        if (task.get("tid") != tid or "alias_of" in task or not isinstance(rounds, list)
                or not all(isinstance(r, dict) for r in rounds)):
            raise SystemExit(f"task {tid} record is inconsistent; use the original task ID")
        if match[2] and (not rounds or rounds[-1].get("n") != int(match[2])):
            raise SystemExit(f"task {tid}: select the latest round before closing")
        if task.get("status") in ("sending", "running", "queued", "pending"):
            raise SystemExit(f"task {tid} is still running; wait for it first")
        for rnd in rounds:
            if rnd.get("finished") is not True or rnd.get("status") in ("sending", "running", "queued", "pending"):
                raise SystemExit(f"task {tid} round {rnd.get('n')} is still running; wait for it first")
        task["closed"] = {"at": time.time(), "message": (message or "").strip()}
        if not _is_task_closed(task):
            raise SystemExit(f"task {tid}: conflicting task status; closure not saved")
        if keep_scratch:
            task["closed"]["keep_scratch"] = True
        save_task(task)
    print(f"task {tid} closed; context document: {task['doc']}")
    if not keep_scratch:
        try:
            # Reacquire the reservation lock and reload after committing the
            # closure. A newly started round therefore vetoes this cleanup.
            if cmd_clean(tid, force_clean=force_clean) != EXIT_DONE:
                log(f"{tid}: scratch cleanup incomplete; inspect with clean --task {tid} --dry-run")
        except (Busy, OSError, RuntimeError) as exc:
            log(f"{tid}: cleanup skipped ({exc}); task closure was saved")
    return EXIT_DONE


def _retry_abandoned_receipts(*, scoped=False):
    """Release may already have removed the active marker before an unlink failure."""
    pending = {p.name for p in TASKS.glob(".api-*.pending")}
    leases = {p.name.rsplit("-", 2)[0] + "-" for p in TASKS.glob(".api-*.lease")}
    if not pending and not leases:
        return
    for path in TASKS.glob("T*.json"):
        if path.is_symlink():
            continue
        task = load_json(path)
        if not isinstance(task, dict) or task.get("tid") != path.stem or not isinstance(task.get("rounds"), list):
            continue
        for row in task["rounds"]:
            if (not isinstance(row, dict) or row.get("driver") != "api" or "n" not in row
                    or (scoped and not _api_in_scope(row, {}, dispatching=False))):
                continue
            prefix = _receipt_prefix(path.stem, row)
            if prefix in leases:
                _receipts(path.stem, row, prune=True)
            if row.get("status") == "abandoned":
                _forget_receipts(TASKS / name for name in pending if name.startswith(prefix))


def cmd_release(ref, release_all=False):
    if release_all:
        with records_lock():
            _retry_abandoned_receipts()
            active = read_all_active()
            targets = [(x["tid"], x.get("round")) for x in active]
            released_keys = set()
            for tid, n in targets:
                if tid and task_path(tid).exists():
                    task = load_task(tid)
                    rnd = get_round(task, n)
                    released_keys.add((tid, rnd["n"]))
                    if n is not None:
                        released_keys.add((tid, n))
                    if not rnd.get("finished"):
                        rnd.pop("api_pending", None)
                        rnd.pop("api_deferred_names", None)
                        rnd.pop("api_receipt_backup", None)
                        rnd.update(finished=True, status="abandoned", status_text="已放弃（手动 release --all）",
                                   finished_at=time.time())
                        save_task(task)
                        _forget_receipts(_receipts(tid, rnd, prune=True))
                        print(f"task {tid} round {rnd['n']} marked abandoned")
                elif tid:
                    released_keys.add((tid, n))
            paths = []
            for p in (ACTIVE, DATA / "active.json"):
                if p not in paths:
                    paths.append(p)
            with contextlib.suppress(OSError):
                for p in sorted(DATA.glob("active-*.json")):
                    if p not in paths:
                        paths.append(p)
            now = time.time()
            for p in paths:
                if not p.exists():
                    continue
                raw = (load_json(p) or {}).get("tasks") or []
                kept = []
                for item in raw:
                    itid, irn = item.get("tid", ""), item.get("round")
                    if (itid, irn) in released_keys or (itid, None) in released_keys:
                        continue
                    t = load_json(task_path(itid)) or {}
                    r = next((rr for rr in t.get("rounds", []) if rr.get("n") == irn), None)
                    if r is None or r.get("finished") or now - float(item.get("since", 0)) > STALE_SECS:
                        continue
                    kept.append(item)
                if kept:
                    save_json(p, {"tasks": kept})
                else:
                    p.unlink(missing_ok=True)
            legacy = load_json(BUSY)
            if legacy:
                ltid, lrn = legacy.get("tid", ""), legacy.get("round")
                drop_legacy = not ltid or (ltid, lrn) in released_keys or (ltid, None) in released_keys
                if not drop_legacy:
                    t = load_json(task_path(ltid)) or {}
                    r = next((rr for rr in t.get("rounds", []) if rr.get("n") == lrn), None)
                    drop_legacy = r is None or r.get("finished") or now - float(legacy.get("since", 0)) > STALE_SECS
                if drop_legacy:
                    BUSY.unlink(missing_ok=True)
        print("all active markers cleared")
        return EXIT_DONE
    with records_lock():
        if ref:
            tid, n = parse_ref(ref)
        else:
            active = read_active()
            if is_api_mode():
                active = _api_scope(active, dispatching=False)
                _retry_abandoned_receipts(scoped=True)
            if len(active) > 1:
                names = ", ".join(f"{x['tid']}-R{x.get('round')}" for x in active)
                raise SystemExit(f"multiple active tasks ({names}); specify a TID or pass --all")
            tid, n = (active[0]["tid"], active[0].get("round")) if active else (None, None)
        if tid is None:
            print("no active marker")
            return EXIT_DONE
        rport, rdrv, raid, rroom = None, current_driver(), None, None
        resolved_n = n
        if task_path(tid).exists():
            task = load_task(tid)
            rnd = get_round(task, n)
            resolved_n = rnd["n"]
            rport = round_port(rnd)
            rdrv = str(rnd.get("driver") or "").strip().lower() or None
            raid = rnd.get("account_id")
            rroom = rnd.get("room_id")
            if not rnd.get("finished"):
                rnd.pop("api_pending", None)
                rnd.pop("api_deferred_names", None)
                rnd.pop("api_receipt_backup", None)
                rnd.update(finished=True, status="abandoned", status_text="已放弃（手动 release）",
                           finished_at=time.time())
                save_task(task)
                print(f"task {tid} round {rnd['n']} marked abandoned")
            if rnd.get("status") == "abandoned":
                _forget_receipts(_receipts(tid, rnd, prune=True))
        _remove_active_unlocked(tid, resolved_n, port=rport, driver=rdrv, account_id=raid, room_id=rroom)
    print("active marker cleared")
    return EXIT_DONE


def cmd_tasks(project, only_open, limit):
    items = []
    for p in TASKS.glob("T*.json"):
        t = load_json(p)
        if not t or "rounds" not in t:
            continue
        if project and t["project"].lower() != safe_name(project).lower():
            continue
        if only_open and _is_task_closed(t):
            continue
        items.append(t)
    items.sort(key=lambda t: t.get("updated_at", 0), reverse=True)
    if not items:
        print("（没有任务）")
    for t in items[:limit]:
        print(f"{t['tid']}  {t['project']}  {len(t['rounds'])} 轮  更新于 {fmt_ts(t.get('updated_at'))}  {task_state(t)}")
        if t.get("title"):
            print(f"    {t['title']}")
        print(f"    {t['doc']}")
    return EXIT_DONE


def cmd_show(ref, path_only):
    tid, _ = parse_ref(ref)
    task = load_task(tid)
    print(task["doc"] if path_only else render_doc(task))
    return EXIT_DONE


# ---------------------------------------------------------------- browser commands

async def do_read(b, last, dot_url=None):
    if isinstance(b, DotApiDriver):
        want = max(int(last), 1)
        rows = _dedupe_rows_keep_newest(await b.get_messages(limit=min(want, 32)))
        seen_cursors = set()
        for _ in range(3):
            if len(rows) >= want:
                break
            next_cur = b._last_page_meta.get("next_cursor")
            if not (b._last_page_meta.get("has_more") and next_cur) or next_cur in seen_cursors:
                break
            seen_cursors.add(next_cur)
            try:
                older_rows = await b.get_messages(
                    limit=32,
                    cursor=next_cur,
                    cursor_param=b._last_page_meta.get("cursor_param") or "cursor",
                )
            except Exception:
                break
            if not older_rows:
                break
            rows = _prepend_older_page_rows(older_rows, rows)
        for r in rows[-want:]:
            txt = r["text"] or ""
            who = "我" if r["self"] else ("Dot" if r["dot"] else "?")
            print(f"## [{r['time']}] {who}\n\n{txt}\n")
        return
    ctx = await find_dot_ctx(b, dot_url=dot_url)
    await wait_composer(b, ctx)
    st = await page_state(b, ctx)
    for r in st["rows"][-last:]:
        txt = r["text"] or await b.fn(ctx, JS_READ_ROW, r["mid"]) or ""
        who = "我" if r["self"] else ("Dot" if r["dot"] else "?")
        print(f"## [{r['time']}] {who}\n\n{txt}\n")
    await b.fn(ctx, JS_SCROLL_BOTTOM)


def cmd_read(last, task_ref=None):
    if task_ref:
        tid, n = parse_ref(task_ref)
        rnd = get_round(load_task(tid), n)
        _round_session(rnd, do_read, last, rnd.get("dot_url"))
    else:
        session(do_read, last)
    return EXIT_DONE


async def do_status(b):
    if isinstance(b, DotApiDriver):
        rows = await b.get_messages(limit=16)
        last = rows[-1] if rows else None
        active = read_active()
        busy = active[0] if active else None
        rid = str(b.room_id or "").strip()
        pool_acct = (
            {"id": POOL_ACCOUNT.get("id"), "label": POOL_ACCOUNT.get("label"), "port": PORT,
             "driver": "api", "room_id": rid or None}
            if isinstance(POOL_ACCOUNT, dict) else None
        )
        return {
            "browser": "ok",
            "driver": "api",
            "transport": "api",
            "room_id": rid or None,
            "pool_account": pool_acct,
            "dot_url": f"{API_BASE_ORIGIN}/dots/room/{rid}" if rid else f"{API_BASE_ORIGIN}/dots/",
            "page_visibility": "api",
            "cloudflare_check": False,
            "logged_in": True,
            "composer_ready": True,
            "dot_typing": False,
            "dot_working": False,
            "token_expires_at": (b.auth or {}).get("expires_at"),
            "active_tasks": [{"tid": x["tid"], "round": x.get("round"), "count": x.get("count"),
                              "readonly": bool(x.get("readonly")),
                              "minutes": int((time.time() - float(x.get("since", 0))) // 60)} for x in active],
            "busy_with_task": None if not busy else {"tid": busy["tid"], "round": busy.get("round"),
                                                     "minutes": int((time.time() - busy["since"]) // 60)},
            "messages_loaded": len(rows),
            "last_message": None if not last else {"from": "me" if last["self"] else "dot", "time": last["time"],
                                                   "text": (last["text"] or "")[:120]},
        }
    ctx = await find_dot_ctx(b, navigate=False)
    st = await page_state(b, ctx)
    last = st["rows"][-1] if st["rows"] else None
    active = read_active()
    busy = active[0] if active else None
    pool_acct = ({"id": POOL_ACCOUNT.get("id"), "label": POOL_ACCOUNT.get("label"), "port": PORT}
                 if isinstance(POOL_ACCOUNT, dict) else None)
    return {
        "browser": "ok", "driver": "safari" if is_safari_mode() else "firefox", "pool_account": pool_acct,
        "dot_url": st["url"], "page_visibility": st["visibility"],
        "cloudflare_check": st["challenge"],
        "logged_in": not st["loggedOut"], "composer_ready": st["composer"],
        "dot_typing": bool(st.get("typingOnly")), "dot_working": st["typing"],
        "active_tasks": [{"tid": x["tid"], "round": x.get("round"), "count": x.get("count"),
                          "readonly": bool(x.get("readonly")),
                          "minutes": int((time.time() - float(x.get("since", 0))) // 60)} for x in active],
        "busy_with_task": None if not busy else {"tid": busy["tid"], "round": busy.get("round"),
                                                 "minutes": int((time.time() - busy["since"]) // 60)},
        "messages_loaded": len(st["rows"]),
        "last_message": None if not last else {"from": "me" if last["self"] else "dot", "time": last["time"],
                                                 "text": (last["text"] or "")[:120]},
    }


def profile_pids():
    """Best effort only: missing pgrep never grants authority to stop any PID."""
    if os.name == "nt":
        return []
    try:
        out = subprocess.run(
            ["pgrep", "-f", f"firefox.*-profile {re.escape(str(PROFILE))}($|[[:space:]])"],
            capture_output=True, text=True,
        ).stdout
    except OSError:
        return []  # launch still checks the platform's profile lock
    me = os.getpid()
    return [int(p) for p in out.split() if p.strip().isdigit() and int(p) != me]


def profile_lock_held(profile=None):
    windows = os.name == "nt"
    root = PROFILE if profile is None else Path(profile)
    lock_path = root / ("parent.lock" if windows else ".parentlock")
    fd = None
    try:
        if not stat.S_ISREG(lock_path.lstat().st_mode):
            return True
        # Firefox holds parent.lock without sharing on Windows. A stale,
        # freely openable file does not prevent a later cold start.
        fd = os.open(str(lock_path), os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        if windows:
            return False
        if fcntl is None:
            return True
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.lockf(fd, fcntl.LOCK_UN)
        return False
    except FileNotFoundError:
        return False
    except OSError:
        return True  # occupied or unverifiable; never guess that it is idle
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _profile_locked() -> bool:
    return profile_lock_held()


def _find_firefox_bin() -> str:
    env_bin = (os.environ.get("DOTBOT_FIREFOX_BIN") or "").strip()
    if env_bin:
        return env_bin
    exe = (SLOT_EXECUTABLE or BROWSER_EXECUTABLE or "").strip()
    if BROWSER == "builtin":
        if exe and Path(exe).exists():
            return exe
        raise SystemExit(
            "内置浏览器还没安装，请先在 Studio 号池卡片点「安装内置浏览器」，或设置 DOTBOT_FIREFOX_BIN"
        )
    if exe and Path(exe).exists():
        return exe
    for cand in (
        shutil.which("firefox"),
        "/Applications/Firefox.app/Contents/MacOS/firefox",
        "/snap/bin/firefox",
        "/usr/bin/firefox",
    ):
        if cand and Path(cand).exists():
            return cand
    raise SystemExit("Firefox executable not found; install Firefox or set DOTBOT_FIREFOX_BIN")


def _print_safari_manual_steps() -> None:
    profile_hint = f"「{SAFARI_PROFILE}」" if SAFARI_PROFILE else "对应名称"
    target_url = SLOT_DOT_URL or POOL_DOT_URL or (load_json(CONF, {}) or {}).get("dot_url") or "https://chatgpt.com/dots/..."
    lines = [
        "Safari 模式不自动拉起或重启浏览器进程，请按以下步骤手动准备标签页：",
        f"1. 在 Safari 菜单「文件 → 新建窗口」选择描述文件{profile_hint}（如未创建，请先在 Safari「设置 → 描述文件」新建）。",
        f"2. 在该窗口登录对应的 ChatGPT 账号，并打开 Dot 页面：{target_url}",
        "3. 确认已在 Safari「设置 → 高级」勾选「显示网页开发者功能」，并在菜单栏「开发」勾选「允许来自 Apple 事件的 JavaScript」。",
        "4. 完成后运行 `dotctl.py --browser safari status`（或加 `--account <ID>`）确认 composer_ready 为 true。",
    ]
    if SAFARI_SSH or os.environ.get("DOTBOT_SAFARI_SSH"):
        ssh_host = (os.environ.get("DOTBOT_SAFARI_SSH") or SAFARI_SSH).strip()
        lines.append(f"提示：当前已配置 DOTBOT_SAFARI_SSH={ssh_host}，将通过免密 SSH 调用宿主 Mac 上的 Safari。")
    print("\n".join(lines))


def cmd_launch(settle=30, retry_tid=None):
    if is_api_mode():
        st = session(do_status)
        print(f"dotctl API 直连已就绪（room_id={st.get('room_id') or '?'}，messages={st.get('messages_loaded', 0)}）")
        return EXIT_DONE
    if is_safari_mode():
        _print_safari_manual_steps()
        return EXIT_DONE
    if port_open():
        print("dotbot Firefox already running")
        return EXIT_DONE
    if profile_pids() or _profile_locked():
        raise NeedHuman("登录窗口还开着：登录完成后关掉它再重试")
    if not (PROFILE / "cookies.sqlite").exists():
        label = current_account_label() or current_account_id() or PROFILE.name
        next_cmd = f"dotctl retry {retry_tid}" if retry_tid else "dotctl retry <TID>（或 dotctl launch）"
        raise NeedHuman(
            f"这个账号还没登录（{label}）：请在 Studio 号池点「登录」，登录 ChatGPT 并打开 Dot 页面后关掉窗口，再运行 {next_cmd}"
        )
    url = SLOT_DOT_URL or POOL_DOT_URL or (load_json(CONF, {}) or {}).get("dot_url") or "https://chatgpt.com/"
    if BROWSER == "builtin":
        exe = (os.environ.get("DOTBOT_FIREFOX_BIN") or SLOT_EXECUTABLE or BROWSER_EXECUTABLE or "").strip()
        if not exe or not Path(exe).exists():
            raise RuntimeError("内置浏览器还没安装，请先在 Studio 号池卡片点击「安装内置浏览器」")
        argv = [exe, "-no-remote", "-profile", str(PROFILE), "--remote-debugging-port", str(PORT), url]
    elif BROWSER == "firefox":
        ff = (
            (os.environ.get("DOTBOT_FIREFOX_BIN") or "").strip()
            or (SLOT_EXECUTABLE if SLOT_EXECUTABLE and Path(SLOT_EXECUTABLE).exists() else "")
            or (BROWSER_EXECUTABLE if BROWSER_EXECUTABLE and Path(BROWSER_EXECUTABLE).exists() else "")
            or shutil.which("firefox")
            or "/Applications/Firefox.app/Contents/MacOS/firefox"
            or "/snap/bin/firefox"
        )
        argv = [ff, "--no-remote", "--new-instance", "--profile", str(PROFILE), "--remote-debugging-port", str(PORT), url]
    else:
        raise RuntimeError(f"dotctl 只支持 Firefox、内置浏览器和 Safari（当前账号浏览器：{BROWSER}）")
    env = dict(os.environ)
    env["MOZ_NO_REMOTE"] = "1"
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     env=env, start_new_session=True)
    for _ in range(60):
        time.sleep(1)
        if port_open():
            # Let the page (and any Cloudflare check) finish loading with no automation session attached.
            log(f"dotbot Firefox started; leaving the page alone for {settle}s while it loads")
            time.sleep(settle)
            _maybe_auto_minimize_automation()
            print("dotbot Firefox started")
            return EXIT_DONE
    print("Firefox did not open the BiDi port within 60s", file=sys.stderr)
    return EXIT_ERR


def cmd_restart():
    if is_api_mode():
        async def _refresh_and_check(b):
            if isinstance(b, DotApiDriver) and (b.auth or {}).get("cookies"):
                await b.refresh_auth()
            return await do_status(b)
        st = session(_refresh_and_check)
        print(f"dotctl API 凭据已刷新并就绪（room_id={st.get('room_id') or '?'}）")
        return EXIT_DONE
    if is_safari_mode():
        _print_safari_manual_steps()
        return EXIT_DONE
    if read_busy():
        raise Busy("a Dot task is still running; not restarting the browser")
    if port_open():
        async def close(b):
            with contextlib.suppress(Exception):
                await b.call("browser.close", {}, timeout=10)
        with contextlib.suppress(Exception):
            session(close)
    else:
        for pid in profile_pids():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
    for _ in range(30):
        time.sleep(1)
        if not port_open() and not profile_pids():
            break
    else:
        raise SystemExit("the dotbot Firefox did not close")
    time.sleep(2)
    return cmd_launch()


def read_prompt(args):
    if args.file and args.file != "-":
        return Path(args.file).read_text()
    if not args.file and args.astra:  # per-Astra tasks only, no shared part
        return ""
    data = sys.stdin.read()
    if not data.strip() and not args.astra:
        raise SystemExit("empty prompt (pass -f FILE or pipe the prompt on stdin)")
    return data


def _pool_account_cred_status(acct: dict) -> str:
    explicit = str(acct.get("cred_status") or acct.get("credential_status") or "").strip().lower()
    if explicit in ("ok", "expired", "missing"):
        return explicit
    if acct.get("credentials_expired") or acct.get("is_expired"):
        return "expired"
    has_cred = bool(
        acct.get("has_credentials")
        or acct.get("has_access_token")
        or acct.get("has_cookies")
        or acct.get("api_ready")
    )
    if not has_cred:
        return "missing"
    exp_raw = acct.get("token_expires_at") or acct.get("expires_at") or acct.get("expiresAt")
    exp_ts = _expiry_timestamp(None, str(exp_raw) if exp_raw else None)
    if exp_ts is not None and exp_ts <= time.time():
        return "expired"
    return "ok"


def _pool_import_generation(account):
    # Legacy snapshots may omit both fields; never omit the checks on the wire.
    uid = account.get("slot_uid", "")
    version = account.get("cred_version", 0)
    if not isinstance(uid, str) or type(version) is not int or version < 0:
        raise ValueError("槽位代次无效，请刷新号池后重试")
    return {"expected_slot_uid": uid, "expected_cred_version": version}


def _prepare_pool_import(accounts, target, *, explicit_id, create, label, room):
    """Resolve a unique target and bind both writes to that slot, never to a replacement."""
    if not isinstance(accounts, list) or not all(isinstance(a, dict) for a in accounts):
        raise ValueError("号池列表无效，请刷新后重试")
    matches = [a for a in accounts if a.get("id") == (explicit_id or target)]
    if not matches and not explicit_id:
        matches = [a for a in accounts if a.get("label") == target]
    if len(matches) > 1:
        raise ValueError("账号槽位重名，请改用 --account <id> 指定唯一槽位")
    selected = matches[0] if matches else None
    if explicit_id and target != explicit_id and (not selected or selected.get("label") != target):
        raise ValueError("目标与 --account <id> 不匹配")
    if selected is not None:
        aid = selected.get("id")
        if not isinstance(aid, str) or not aid.strip():
            raise ValueError("号池槽位缺少有效 ID")
        expected = _pool_import_generation(selected)
        # Existing metadata belongs to the user. Do not rewrite a label,
        # driver or room just to check the generation.
        payload = {"id": aid, "require_existing": True, **expected}
    elif create:
        aid = target
        expected = None
        payload = {"id": aid, "label": label, "browser": "api", "require_new": True}
        if room:
            payload["room_id"] = room
    else:
        raise ValueError("Studio 中未找到账号槽位（可加 --create 自动创建）")

    result, err = _studio_api_call(
        STUDIO_URL, "/api/studio/dot-pool/accounts", method="POST", payload=payload,
    )
    if err or not isinstance(result, dict) or result.get("ok") is False:
        raise ValueError("槽位创建或代次校验失败，请刷新号池后重试")
    account = result.get("account", result)
    if not isinstance(account, dict) or account.get("id") != aid:
        raise ValueError("返回的槽位与所选目标不符，已停止导入")
    generation = _pool_import_generation({**(selected or {}), **account})
    if expected is not None and generation != expected:
        raise ValueError("槽位代次已变更，已停止导入")
    return aid, generation


def cmd_pool(args):
    action = getattr(args, "pool_cmd", None) or "list"
    if action == "list":
        data, err = _studio_api_call(STUDIO_URL, "/api/studio/dot-pool", method="GET")
        if err or not isinstance(data, dict):
            print(f"dotctl pool error: {err or 'invalid response'}", file=sys.stderr)
            return EXIT_ERR
        accounts = data.get("accounts") or []
        if not accounts:
            print("（号池里还没有账号槽位）")
            return EXIT_DONE
        active_id = (data.get("active_account") or {}).get("id")
        for a in accounts:
            aid = a.get("id") or "?"
            label = a.get("label") or aid
            status = a.get("status") or "?"
            browser = str(a.get("browser") or "firefox").strip().lower()
            mark = "*" if (aid == active_id or status == "active") else " "
            cd = f"  cooldown_until={a['cooldown_until']}" if a.get("cooldown_until") else ""
            if browser == "api":
                room = str(a.get("room_id") or a.get("roomId") or "").strip() or "-"
                cred = _pool_account_cred_status(a)
                print(f"{mark} {aid}  {label}  [{status}]  driver=api  room={room}  cred={cred}{cd}")
                continue
            port = int(a.get("debug_port") or a.get("port") or DEFAULT_PORT)
            if "automation_ready" in a:
                win_running = a["window_running"] if "window_running" in a else port_open(port)
                if a["automation_ready"]:
                    running_str = "automation"
                elif win_running:
                    running_str = "login"
                else:
                    running_str = "no"
            else:
                running = a["window_running"] if "window_running" in a else port_open(port)
                running_str = "yes" if running else "no"
            print(f"{mark} {aid}  {label}  [{status}]  browser={browser}  port={port}  "
                  f"running={running_str}{cd}")
        return EXIT_DONE
    if action == "use":
        aid = args.account_id
        data, err = _studio_api_call(STUDIO_URL, "/api/studio/dot-pool/activate",
                                     method="POST", payload={"account_id": aid, "auto_launch": True})
        if err or not isinstance(data, dict):
            print(f"dotctl pool use error: {err or 'invalid response'}", file=sys.stderr)
            return EXIT_ERR
        acct = data.get("active_account") or data.get("account") or {}
        if not data.get("launch_result") and isinstance(acct, dict):
            _ensure_studio_account_launched(acct, wait_secs=30)
        label = acct.get("label") or acct.get("id") or aid
        if str(acct.get("browser") or "").lower() == "api":
            room = str(acct.get("room_id") or acct.get("roomId") or "").strip() or "-"
            print(f"已切换到 API 账号 {label}（{acct.get('id') or aid}，room={room}）")
        else:
            port = acct.get("debug_port") or acct.get("port") or "?"
            print(f"已切换到账号 {label}（{acct.get('id') or aid}，端口 {port}）")
        return EXIT_DONE
    if action == "import":
        explicit_id = str(getattr(args, "account", "") or "").strip()
        target = str(getattr(args, "target", "") or "").strip() or explicit_id
        if not target:
            print("dotctl pool import error: missing account id or label", file=sys.stderr)
            return EXIT_ERR
        import_file = getattr(args, "import_file", None)
        import_stdin = bool(getattr(args, "import_stdin", False))
        if import_file and import_file != "-":
            raw_text = Path(import_file).expanduser().read_text(encoding="utf-8")
        elif import_stdin or import_file == "-" or not sys.stdin.isatty():
            raw_text = sys.stdin.read()
        else:
            print("dotctl pool import error: pass --file PATH or --stdin", file=sys.stderr)
            return EXIT_ERR
        parsed = _parse_cookie_input(raw_text)
        if not parsed.get("access_token") and not parsed.get("cookies"):
            print("dotctl pool import error: input contains neither accessToken nor cookies", file=sys.stderr)
            return EXIT_ERR
        room_val = str(getattr(args, "room", None) or parsed.get("room_id") or "").strip()
        create_slot = bool(getattr(args, "create", False))
        label_val = str(getattr(args, "import_label", None) or target).strip()

        studio_ok = False
        if _is_loopback_studio_url(STUDIO_URL):
            pool_data, pool_err = _studio_api_call(STUDIO_URL, "/api/studio/dot-pool", method="GET")
            if not pool_err and isinstance(pool_data, dict):
                studio_ok = True
                try:
                    aid, expected = _prepare_pool_import(
                        pool_data.get("accounts"), target, explicit_id=explicit_id,
                        create=create_slot, label=label_val, room=room_val,
                    )
                except ValueError as exc:
                    print(f"dotctl pool import error: {exc}", file=sys.stderr)
                    return EXIT_ERR
                q_aid = urllib.parse.quote(aid, safe="")
                cred_payload = {
                    **expected,
                    "credential_input": raw_text,
                    "room_id": room_val or "",
                }
                idata, ierr = _studio_api_call(
                    STUDIO_URL,
                    f"/api/studio/dot-pool/accounts/{q_aid}/credentials",
                    method="POST",
                    payload=cred_payload,
                )
                if ierr or not isinstance(idata, dict) or idata.get("ok") is False:
                    print("dotctl pool import error: 导入失败，请刷新号池并确认槽位代次", file=sys.stderr)
                    return EXIT_ERR
                acct_meta = idata.get("account") if isinstance(idata.get("account"), dict) else {}
                final_room = str(acct_meta.get("room_id") or idata.get("room_id") or room_val or "-").strip()
                final_exp = acct_meta.get("token_expires_at") or idata.get("expires_at") or parsed.get("expires_at") or "-"
                print(f"已导入 API 凭据到 Studio 槽位 {aid}（room={final_room}，expires_at={final_exp}）")
                return EXIT_DONE

        if not studio_ok:
            cli_allow = bool(getattr(args, "allow_plaintext_local", False))
            env_allow = os.environ.get("DOTBOT_ALLOW_PLAINTEXT_LOCAL") == "1"
            allow_plaintext = cli_allow or env_allow
            if not allow_plaintext:
                print(
                    f"dotctl pool import error: Studio 加密存储不可达（{STUDIO_URL}），"
                    f"拒绝静默降级写入未加密本地文件 {_api_auth_file()}。"
                    "请先启动 Studio 后重试；若明确希望写入未加密本地 JSON（POSIX 请求 0600，Windows 访问权限由 ACL 决定），"
                    "请显式传入 --allow-plaintext-local（或设置 DOTBOT_ALLOW_PLAINTEXT_LOCAL=1）。",
                    file=sys.stderr,
                )
                return EXIT_ERR
            allow_via = "--allow-plaintext-local" if cli_allow else "DOTBOT_ALLOW_PLAINTEXT_LOCAL=1"
            local_id = explicit_id or target
            label = getattr(args, "import_label", None) or (getattr(args, "target", None) if explicit_id else None)
            try:
                rec = _save_local_api_auth_account(
                    local_id,
                    {
                        "label": (label or "").strip(),
                        "access_token": parsed.get("access_token") or "",
                        "cookies": parsed.get("cookies") or "",
                        "chatgpt_account_id": parsed.get("chatgpt_account_id") or "",
                        "room_id": room_val or "",
                        "expires_at": parsed.get("expires_at"),
                        "email": parsed.get("email"),
                    },
                    match_label=not explicit_id,
                )
            except (_AmbiguousLocalLabel, RuntimeError, OSError) as exc:
                print(f"dotctl pool import error: {exc}", file=sys.stderr)
                return EXIT_ERR
            print(
                f"警告：Studio 不可达，已按 {allow_via} 写入未加密本地文件 {_api_auth_file()}（POSIX 请求 0600，Windows 访问权限由 ACL 决定，需手动清理）"
                f"（account={rec.get('slot_id') or local_id}，room={rec.get('room_id') or '-'}，expires_at={rec.get('expires_at') or '-'}）"
            )
            return EXIT_DONE
    if action == "verify":
        target = str(getattr(args, "account_id", None) or ACCOUNT_ID or "").strip()
        if _is_loopback_studio_url(STUDIO_URL):
            pool_data, pool_err = _studio_api_call(STUDIO_URL, "/api/studio/dot-pool", method="GET")
            if not pool_err and isinstance(pool_data, dict):
                accounts = pool_data.get("accounts") or []
                aid = ""
                if target:
                    matched = next((a for a in accounts if isinstance(a, dict) and str(a.get("id") or "") == target), None)
                    if not matched:
                        matched = next((a for a in accounts if isinstance(a, dict) and str(a.get("label") or "") == target), None)
                    aid = str(matched.get("id") or target).strip() if matched else target
                else:
                    aid = str((pool_data.get("active_account") or {}).get("id") or "").strip()
                if aid:
                    q_aid = urllib.parse.quote(aid, safe="")
                    vdata, verr = _studio_api_call(
                        STUDIO_URL,
                        f"/api/studio/dot-pool/accounts/{q_aid}/verify",
                        method="POST",
                        payload={},
                    )
                    if not verr and isinstance(vdata, dict):
                        print(json.dumps(vdata, ensure_ascii=False, indent=1))
                        return EXIT_DONE if vdata.get("ok") is not False else EXIT_ERR
                    if verr and "HTTP 404" not in verr:
                        print(f"dotctl pool verify error: {verr}", file=sys.stderr)
                        return EXIT_ERR

        async def _local_verify():
            async with DotApiDriver(account_id=target, room_id=ROOM_ID) as drv:
                dots = await drv.list_dots(limit=5)
                msgs = await drv.get_messages(limit=1) if drv.room_id else []
                return {
                    "ok": True,
                    "driver": "api",
                    "account": target or (drv.auth or {}).get("slot_id") or "default",
                    "room_id": drv.room_id or None,
                    "dots_count": len(dots),
                    "messages_checked": len(msgs),
                    "expires_at": (drv.auth or {}).get("expires_at"),
                }

        res = asyncio.run(_local_verify())
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return EXIT_DONE
    if action == "report-limit":
        aid = (getattr(args, "report_account", None) or ACCOUNT_ID or current_account_id() or "").strip()
        payload = {}
        if aid:
            payload["account_id"] = aid
        if getattr(args, "reason", None):
            payload["reason"] = args.reason
        if getattr(args, "text", None):
            payload["text"] = args.text
        if getattr(args, "cooldown", None) is not None:
            payload["cooldown_minutes"] = int(args.cooldown)
        data, err = _studio_api_call(STUDIO_URL, "/api/studio/dot-pool/report-limit",
                                     method="POST", payload=payload)
        if err or not isinstance(data, dict):
            print(f"dotctl pool report-limit error: {err or 'invalid response'}", file=sys.stderr)
            return EXIT_ERR
        if data.get("switched"):
            nxt = data.get("active_account") or {}
            if isinstance(nxt, dict):
                _ensure_studio_account_launched(nxt, wait_secs=30)
            label = nxt.get("label") or nxt.get("id") or "新账号"
            if str(nxt.get("browser") or "").lower() == "api":
                print(f"已上报限额并切到 API 账号 {label}")
            else:
                port = nxt.get("debug_port") or nxt.get("port") or "?"
                print(f"已上报限额并切到 {label}（端口 {port}）")
        else:
            print(data.get("message") or "已上报限额；号池里没有其他可用账号")
        return EXIT_DONE
    raise SystemExit(f"unknown pool action: {action}")


def _nonnegative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return number


def _poll_interval(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("poll interval must be positive and finite")
    return seconds


def _clean_tid(value):
    if not re.fullmatch(r"T[0-9A-F]{6}", value):
        raise argparse.ArgumentTypeError("expected T followed by six uppercase hex digits")
    return value


def parse_cli(argv=None):
    global_parent = argparse.ArgumentParser(add_help=False)
    global_parent.add_argument("--account", default=argparse.SUPPRESS,
                               help="use a specific Studio pool account slot (env: DOTBOT_ACCOUNT)")
    global_parent.add_argument("--browser", choices=("builtin", "firefox", "safari", "api"), default=argparse.SUPPRESS,
                               help="driver: builtin, firefox, safari, or api (env: DOTBOT_BROWSER)")
    global_parent.add_argument("--room", default=argparse.SUPPRESS,
                               help="override Dot room ID for API driver (env: DOTBOT_ROOM_ID)")
    global_parent.add_argument("--profile", default=argparse.SUPPRESS,
                               help="override automation browser profile directory (env: DOTBOT_PROFILE)")
    global_parent.add_argument("--port", type=int, default=argparse.SUPPRESS,
                               help="override WebDriver BiDi port (default 9333; env: DOTBOT_PORT)")
    global_parent.add_argument("--workspace", default=argparse.SUPPRESS,
                               help="override workspace root (env: DOTBOT_WORKSPACE_DIR / DOTWEB2PC_WORKSPACE)")
    global_parent.add_argument("--studio-url", default=argparse.SUPPRESS,
                               help=f"local Studio API URL (default: {DEFAULT_STUDIO_URL}, loopback only)")
    global_parent.add_argument("--studio-token", default=argparse.SUPPRESS,
                               help="override Studio Bearer token (default: ~/.cosmos-mcp/secrets/auth.json)")

    ap = argparse.ArgumentParser(prog="dotctl", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"dotctl {VERSION}")
    ap.add_argument("--account", default=None, help="use a specific Studio pool account slot (env: DOTBOT_ACCOUNT)")
    ap.add_argument("--browser", choices=("builtin", "firefox", "safari", "api"), default=None,
                    help="driver: builtin, firefox, safari, or api (env: DOTBOT_BROWSER)")
    ap.add_argument("--room", default=None, help="override Dot room ID for API driver (env: DOTBOT_ROOM_ID)")
    ap.add_argument("--profile", default=None, help="override automation browser profile directory (env: DOTBOT_PROFILE)")
    ap.add_argument("--port", type=int, default=None, help="override WebDriver BiDi port (default 9333; env: DOTBOT_PORT)")
    ap.add_argument("--workspace", default=None,
                    help="override workspace root (env: DOTBOT_WORKSPACE_DIR / DOTWEB2PC_WORKSPACE)")
    ap.add_argument("--studio-url", default=None,
                    help=f"local Studio API URL (default: {DEFAULT_STUDIO_URL}, loopback only)")
    ap.add_argument("--studio-token", default=None,
                    help="override Studio Bearer token (default: ~/.cosmos-mcp/secrets/auth.json)")

    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("status", "launch", "restart"):
        sub.add_parser(name, parents=[global_parent])
    p_pool = sub.add_parser("pool", parents=[global_parent])
    pool_sub = p_pool.add_subparsers(dest="pool_cmd", required=False)
    pool_sub.add_parser("list", parents=[global_parent])
    p_pool_use = pool_sub.add_parser("use", parents=[global_parent])
    p_pool_use.add_argument("account_id", help="account slot id to activate")
    p_pool_import = pool_sub.add_parser("import", parents=[global_parent])
    p_pool_import.add_argument("target", nargs="?", help="account slot id or label (or use --account <id>)")
    p_pool_import.add_argument("--file", dest="import_file", default=None,
                               help="path to ChatGPT /api/auth/session JSON or cookie file")
    p_pool_import.add_argument("--stdin", dest="import_stdin", action="store_true",
                               help="read session JSON or cookies from stdin")
    p_pool_import.add_argument("--create", action="store_true",
                               help="create an API account slot in Studio if it does not exist")
    p_pool_import.add_argument("--label", dest="import_label", default=None,
                               help="display label when creating a new slot")
    p_pool_import.add_argument("--allow-plaintext-local", dest="allow_plaintext_local", action="store_true",
                               help="allow writing unencrypted local api-auth.json when Studio is unreachable "
                                    "(POSIX requests 0600; Windows access depends on ACLs) "
                                    "(env: DOTBOT_ALLOW_PLAINTEXT_LOCAL=1)")
    p_pool_verify = pool_sub.add_parser("verify", parents=[global_parent])
    p_pool_verify.add_argument("account_id", nargs="?", default=None,
                               help="optional account slot id or label to verify")
    p_pool_rl = pool_sub.add_parser("report-limit")
    p_pool_rl.add_argument("--account", dest="report_account", default=None,
                           help="account slot id to mark rate-limited (default: active account)")
    p_pool_rl.add_argument("--reason", default="manual report-limit", help="short reason for the cooldown")
    p_pool_rl.add_argument("--text", default="", help="optional raw limit text from the page")
    p_pool_rl.add_argument("--cooldown", type=int, default=None, help="optional cooldown minutes")
    p_pool_rl.add_argument("--studio-url", default=argparse.SUPPRESS)
    p_pool_rl.add_argument("--studio-token", default=argparse.SUPPRESS)

    p_send = sub.add_parser("send", parents=[global_parent])
    p_run = sub.add_parser("run", parents=[global_parent])
    p_wait = sub.add_parser("wait", parents=[global_parent])
    wait_ref = p_wait.add_mutually_exclusive_group(required=True)
    wait_ref.add_argument("tid", nargs="?", help="task ID or TID-Rn")
    wait_ref.add_argument("--task", dest="wait_task", metavar="TID", help="alternative to positional TID")
    p_retry = sub.add_parser("retry", parents=[global_parent])
    p_retry.add_argument("tid")
    p_retry.add_argument("--force", action="store_true", help="also resend a round that got Astra results or a policy refusal")
    for p in (p_send, p_run, p_retry):
        p.add_argument("--dry-run", action="store_true", help="print the chat message and the briefs; send nothing")
        p.add_argument("--solo", action="store_true", help="with one Astra, do not add the read-only companion Astra")
        p.add_argument("--fresh", action="store_true", help="new Astras only, never a continuation of earlier ones "
                                                            "(one Astra gets the companion at once); for independent reviews")
        p.add_argument("--queue-wait", type=int, default=480, help="seconds to wait when concurrency limit is full (default 480)")
        p.add_argument("--serial", action="store_true", help="wait until all active Dot tasks finish before sending")
        p.add_argument("--max-concurrent", type=int, default=MAX_CONCURRENT,
                       help=f"max concurrent active Dot tasks (default {MAX_CONCURRENT})")
        p.add_argument("--readonly", action="store_true",
                       help="this round only reads the project (review / analysis): it does not wait for other tasks in "
                            "the same project, and its Astras are told not to change the work dir")
        p.add_argument("--allow-overlap", action="store_true",
                       help="this round may change files, but need not wait for other tasks changing the same project "
                            "(only when they surely touch different files)")
    for p in (p_send, p_run):
        p.add_argument("-f", "--file", help="request for this round (default: stdin); with --astra: the part all "
                                            "Astras share (optional)")
        p.add_argument("-n", "--count", type=int, help="number of Astras (default: number of --astra files, else 1)")
        p.add_argument("--astra", action="append", metavar="FILE", help="one Astra's own task; repeat once per Astra")
        p.add_argument("--model", help=f"Astra model (default {DEFAULT_MODEL}; '6.2' / 'gpt-6.2-astra' = GPT-6.2 Astra)")
        p.add_argument("--effort", help="thinking effort (default: the model's top one, " +
                       ", ".join(f"{m} {e}" for m, e in MODEL_EFFORT.items()) + ")")
        p.add_argument("--task", "--followup", dest="task", metavar="TID", help="send the next round of task TID")
        p.add_argument("--goal", metavar="FILE", help="new task: full original requirement, kept in the context document")
        p.add_argument("--title", help="new task: short title (default: derived from the request)")
        p.add_argument("--project", help="new task: project name for the document (default: git top-level / cwd name)")
        p.add_argument("--workdir", help="new task: working directory to record (default: cwd)")
        p.add_argument("--review", metavar="FILE", help="with --task: Claude's review of the previous round")
        p.add_argument("--inline", action="store_true", help="paste the brief content into the message instead of "
                                                             "writing task briefs (when DotWeb2PC cannot read files)")
    for p in (p_wait, p_run, p_retry):
        p.add_argument("--max", type=_nonnegative, default=540, help="max seconds to wait in this call (default 540)")
        p.add_argument("--poll", type=_poll_interval, default=6.0, help="seconds between polls (default 6)")
        p.add_argument("--quiet", type=_nonnegative, default=600, metavar="SECONDS",
                       **({"nargs": "?", "const": None} if p is p_wait else {}),
                       help="silence timeout without an end marker (default 600)" +
                            ("; omit SECONDS to hide still-running output only" if p is p_wait else ""))
    p_note = sub.add_parser("note", parents=[global_parent])
    p_note.add_argument("tid")
    p_note.add_argument("-f", "--file")
    p_note.add_argument("-m", "--message")
    p_note.add_argument("--title")
    p_note.add_argument("--summary", action="store_true", help="replace the task's 当前进展 section instead")
    p_close = sub.add_parser("close", parents=[global_parent], allow_abbrev=False)
    p_close.add_argument("tid")
    p_close.add_argument("-m", "--message")
    cleanup = p_close.add_mutually_exclusive_group()
    cleanup.add_argument("--keep-scratch", action="store_true", help="protect artifacts, including from later sweeps")
    cleanup.add_argument("--force-clean", action="store_true",
                         help="also clean verified artifacts missing a check code, for this closure only")
    p_clean = sub.add_parser("clean", parents=[global_parent], allow_abbrev=False,
                             help="remove only confirmed closed task scratch")
    selection = p_clean.add_mutually_exclusive_group()
    selection.add_argument("--task", type=_clean_tid, metavar="TID", help="one exact closed task (no recent protection)")
    selection.add_argument("--all-closed", action="store_true", help="scan closed tasks (default for preview)")
    selection.add_argument("--auto", action="store_true",
                           help="run automatic retention (prune >24h completed/stale entries and enforce 2GB cap)")
    p_clean.add_argument("--keep-recent", type=_nonnegative, metavar="N", help="protect N recently closed tasks (default 3)")
    p_clean.add_argument("--dry-run", action="store_true", help="report decisions and byte counts without writes")
    p_clean.add_argument("--orphans", action="store_true", help="identify unknown IDs in preview only; never remove them")
    p_tasks = sub.add_parser("tasks", parents=[global_parent])
    p_tasks.add_argument("--project")
    p_tasks.add_argument("--open", action="store_true", help="only tasks that are not closed")
    p_tasks.add_argument("--limit", type=int, default=20)
    p_read = sub.add_parser("read", parents=[global_parent])
    p_read.add_argument("--last", type=int, default=6)
    p_read.add_argument("--task", dest="task_ref", metavar="TID",
                        help="read from the Dot conversation port bound to task TID (or TID-Rn)")
    p_show = sub.add_parser("show", parents=[global_parent])
    p_show.add_argument("tid")
    p_show.add_argument("--path", action="store_true")
    p_rel = sub.add_parser("release", parents=[global_parent])
    p_rel.add_argument("tid", nargs="?")
    p_rel.add_argument("--all", dest="release_all", action="store_true", help="clear all active task markers")
    p_rl = sub.add_parser("report-limit")
    p_rl.add_argument("--account", dest="report_account", default=None,
                      help="account slot id to mark rate-limited (default: active account)")
    p_rl.add_argument("--reason", default="manual report-limit", help="short reason for the cooldown")
    p_rl.add_argument("--text", default="", help="optional raw limit text from the page")
    p_rl.add_argument("--cooldown", type=int, default=None, help="optional cooldown minutes")
    p_rl.add_argument("--studio-url", default=argparse.SUPPRESS)
    p_rl.add_argument("--studio-token", default=argparse.SUPPRESS)
    argv = list(sys.argv[1:] if argv is None else argv)
    # With nargs='?', "wait --quiet TID" would consume TID as a duration.
    for i in range(len(argv) - 1):
        if argv[i] == "--quiet" and TID_RE.fullmatch(argv[i + 1]) and "wait" in argv[:i]:
            argv[i:i + 2] = [argv[i + 1], "--quiet"]
    args = ap.parse_args(argv)
    if args.cmd == "wait":
        args.tid = args.tid or args.wait_task
    if args.cmd == "clean":
        if args.orphans and not args.dry_run:
            p_clean.error("--orphans requires --dry-run; unknown tasks are never deleted")
        if (args.task or args.auto) and args.keep_recent is not None:
            p_clean.error("--keep-recent applies to --all-closed only")
        if not (args.task or args.all_closed or args.auto or args.dry_run):
            p_clean.error("choose --task TID, --all-closed, or --auto, or preview with --dry-run")
    return args


def main(argv=None):
    args = parse_cli(argv)
    need_acct = (
        args.cmd not in ("show", "tasks", "note", "close", "clean", "wait", "pool", "report-limit")
        and not (args.cmd == "read" and getattr(args, "task_ref", None))
        and not (args.cmd == "release" and (getattr(args, "tid", None) or getattr(args, "release_all", False)))
    )
    readonly_active = args.cmd in ("status", "release")
    configure_runtime(args, need_account=need_acct, readonly_active=readonly_active)

    try:
        if args.cmd == "pool":
            return cmd_pool(args)
        if args.cmd == "report-limit":
            args.pool_cmd = "report-limit"
            return cmd_pool(args)
        if args.cmd == "launch":
            return cmd_launch()
        if args.cmd == "restart":
            return cmd_restart()
        if args.cmd == "show":
            return cmd_show(args.tid, args.path)
        if args.cmd == "tasks":
            return cmd_tasks(args.project, args.open, args.limit)
        if args.cmd == "note":
            text = args.message if args.message else (read_file_arg(args.file or "-") or "")
            return cmd_note(args.tid, text, args.title, args.summary)
        if args.cmd == "close":
            return cmd_close(args.tid, args.message, keep_scratch=args.keep_scratch, force_clean=args.force_clean)
        if args.cmd == "clean":
            return cmd_clean(args.task, dry_run=args.dry_run, keep_recent=args.keep_recent,
                             orphans=args.orphans, auto=args.auto)
        if args.cmd == "release":
            return cmd_release(args.tid, args.release_all)
        if args.cmd == "status":
            print(json.dumps(session(do_status), ensure_ascii=False, indent=1))
            return EXIT_DONE
        if args.cmd == "read":
            return cmd_read(args.last, args.task_ref)
        if args.cmd == "wait":
            return cmd_wait(args.tid, args.max, args.quiet, args.poll)
        if args.cmd == "retry":
            return cmd_retry(args)
        request = read_prompt(args)
        if args.count is not None and args.count < 1:
            raise SystemExit("-n must be at least 1")
        if args.dry_run:
            return cmd_send(args, request)
        tid, n = cmd_send(args, request)
        if args.cmd == "send":
            print(tid)
            return EXIT_DONE
        print(f"task: {tid} round {n}", file=sys.stderr)
        return cmd_wait(tid, args.max, args.quiet, getattr(args, "poll", 6.0))
    except Busy as exc:
        print(f"dotctl busy: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except NeedHuman as exc:
        print(f"dotctl needs the user: {exc}", file=sys.stderr)
        return EXIT_HUMAN
    except RateLimited as exc:
        print(f"dotctl quota/rate-limited: {exc}", file=sys.stderr)
        return EXIT_QUOTA
    except (RuntimeError, OSError, asyncio.TimeoutError) as exc:
        print(f"dotctl error: {exc}", file=sys.stderr)
        return EXIT_ERR


if __name__ == "__main__":
    sys.exit(main())
