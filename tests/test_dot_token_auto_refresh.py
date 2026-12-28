"""Unit tests for hidden-browser Access Token extraction and automatic renewal."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
from typing import Any

import pytest

from cosmos_mcp.core import dot_account_pool as pool
from cosmos_mcp.core.crypto_box import secret_vault_json_path
from cosmos_mcp.core.dot_api_client import DotApiError


@pytest.fixture(autouse=True)
def _isolate_process_signals(monkeypatch: pytest.MonkeyPatch):
    """Prevent fake positive PIDs in unit tests from ever signaling real host process groups."""
    recorded: dict[str, list[Any]] = {"getpgid": [], "killpg": [], "kill": [], "taskkill": []}
    self_pid = os.getpid()

    def _fake_getpgid(pid: int) -> int:
        recorded["getpgid"].append(pid)
        return self_pid if pid == self_pid else pid

    def _fake_killpg(pgid: int, sig: int) -> None:
        recorded["killpg"].append((pgid, sig))
        if sig == 0:
            raise ProcessLookupError(pgid)

    def _fake_kill(pid: int, sig: int) -> None:
        recorded["kill"].append((pid, sig))
        if sig == 0:
            raise ProcessLookupError(pid)

    real_run = subprocess.run

    def _safe_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).lower() == "taskkill":
            recorded["taskkill"].append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0)
        return real_run(cmd, *args, **kwargs)

    if hasattr(os, "getpgid"):
        monkeypatch.setattr(os, "getpgid", _fake_getpgid)
    if hasattr(os, "killpg"):
        monkeypatch.setattr(os, "killpg", _fake_killpg)
    monkeypatch.setattr(os, "kill", _fake_kill)
    monkeypatch.setattr(pool.subprocess, "run", _safe_run)
    monkeypatch.setattr(pool, "list_dots", lambda token, acct_id=None, **kw: [])
    return recorded


def _make_jwt(payload: dict[str, Any]) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8")).decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{hdr}.{body}.sigpart987654"


def _future_exp(hours: float = 24.0) -> int:
    return int((datetime.now(timezone.utc) + timedelta(hours=hours)).timestamp())


def _past_exp(hours: float = 2.0) -> int:
    return int((datetime.now(timezone.utc) - timedelta(hours=hours)).timestamp())


def _create_logged_in_profile(profile_dir: Path) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "cookies.sqlite").write_bytes(b"SQLite format 3\x00" + b"0" * 64)


class _FakeProc:
    def __init__(self, pid: int = 424242, *, hang_on_term: bool = False) -> None:
        self.pid = pid
        self.hang_on_term = hang_on_term
        self.terminated = False
        self.killed = False
        self._returncode: int | None = None

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self.hang_on_term:
            self._returncode = -15

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self._returncode is None:
            import subprocess

            raise subprocess.TimeoutExpired(cmd="fake-browser", timeout=timeout or 1.0)
        return self._returncode


def test_settings_and_upsert_auth_browser_and_profile_retention(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"

    # Default settings include auto_refresh_tokens and token_refresh_lead_minutes.
    status0 = pool.get_pool_status(state_dir)
    assert status0["settings"]["auto_refresh_tokens"] is True
    assert status0["settings"]["token_refresh_lead_minutes"] == 720

    # Update settings and validate bounds.
    updated = pool.update_pool_settings(
        state_dir,
        {"auto_refresh_tokens": False, "token_refresh_lead_minutes": 180},
    )
    assert updated["settings"]["auto_refresh_tokens"] is False
    assert updated["settings"]["token_refresh_lead_minutes"] == 180

    with pytest.raises(ValueError):
        pool.update_pool_settings(state_dir, {"token_refresh_lead_minutes": 4})
    with pytest.raises(ValueError):
        pool.update_pool_settings(state_dir, {"token_refresh_lead_minutes": 10081})
    with pytest.raises(ValueError):
        pool.update_pool_settings(state_dir, {"auto_refresh_tokens": "yes"})

    # New api slot with auth_browser auto-assigns profile_dir.
    res_api = pool.upsert_account(
        state_dir,
        {"label": "API Slot", "browser": "api", "auth_browser": "builtin"},
    )
    acc_api = res_api["account"]
    assert acc_api["browser"] == "api"
    assert acc_api["auth_browser"] == "builtin"
    assert acc_api["profile_dir"]
    assert acc_api["can_auto_extract_token"] is False

    # Existing builtin slot switched to api retains profile_dir and records auth_browser.
    res_b = pool.upsert_account(state_dir, {"label": "Browser Slot", "browser": "builtin"})
    acc_b = res_b["account"]
    orig_profile = acc_b["profile_dir"]
    _create_logged_in_profile(Path(orig_profile))

    res_switched = pool.upsert_account(
        state_dir,
        {"id": acc_b["id"], "label": "Browser Slot", "browser": "api"},
    )
    acc_s = res_switched["account"]
    assert acc_s["browser"] == "api"
    assert acc_s["auth_browser"] == "builtin"
    assert acc_s["profile_dir"] == orig_profile
    assert acc_s["can_auto_extract_token"] is True


def test_extract_token_hidden_and_switch_to_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_dir = tmp_path / "state"
    created = pool.upsert_account(state_dir, {"label": "Team Slot", "browser": "builtin"})
    acc_id = created["account"]["id"]
    profile_dir = Path(created["account"]["profile_dir"])
    _create_logged_in_profile(profile_dir)

    exp_ts = _future_exp(48)
    tok = _make_jwt(
        {
            "exp": exp_ts,
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_team_01"},
            "https://api.openai.com/profile": {"email": "member@example.org"},
        }
    )

    spawned: list[_FakeProc] = []
    minimized_calls: list[str] = []

    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45123)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(
        pool,
        "_apply_window_state",
        lambda acc, target_state, **kw: (minimized_calls.append(target_state), {"ok": True, "method": "bidi"})[1],
    )

    def _fake_popen(argv, **kwargs):
        p = _FakeProc(pid=10001)
        spawned.append(p)
        return p

    monkeypatch.setattr(pool.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(
        pool,
        "_bidi_extract_chatgpt_session",
        lambda port, **kw: {
            "ok": True,
            "parsed": {
                "access_token": tok,
                "chatgpt_account_id": "acct_team_01",
                "email": "member@example.org",
                "expires_at": datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat(),
            },
        },
    )
    monkeypatch.setattr(
        pool,
        "list_dots",
        lambda token, acct_id=None, **kw: [
            {"dot_id": "dot_123", "room_id": "room_abc", "status": "active", "is_primary": True}
        ],
    )

    res = pool.extract_account_api_token_via_browser(
        state_dir,
        acc_id,
        hidden=True,
        switch_to_api=True,
        timeout_sec=30.0,
    )

    assert res["ok"] is True
    assert res["account_id"] == acc_id
    assert res["switched_to_api"] is True
    assert res["room_id"] == "room_abc"
    assert res["dot_id"] == "dot_123"
    assert res["token_expires_at"] is not None
    assert res["error_code"] == ""
    assert res["error"] == ""

    acc = res["account"]
    assert acc["browser"] == "api"
    assert acc["auth_browser"] == "builtin"
    assert acc["profile_dir"] == str(profile_dir)
    assert acc["can_auto_extract_token"] is True
    assert acc["token_expiry_unknown"] is False
    assert acc["last_token_refresh_at"] is not None
    assert acc["last_token_refresh_error"] == ""
    assert acc["chatgpt_account_id"] == "acct_team_01"
    assert acc["account_email"] == "member@example.org"

    # Browser was minimized and terminated cleanly.
    assert minimized_calls == ["minimized"]
    assert len(spawned) == 1
    assert spawned[0].terminated is True

    # Sealed credential matches extracted token.
    runtime_auth = pool.get_account_runtime_auth(state_dir, acc_id)
    assert runtime_auth["access_token"] == tok
    assert runtime_auth["room_id"] == "room_abc"


def test_global_lock_serializes_concurrent_browser_extractions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    a1 = pool.upsert_account(state_dir, {"label": "Slot 1", "browser": "builtin"})["account"]
    a2 = pool.upsert_account(state_dir, {"label": "Slot 2", "browser": "builtin"})["account"]
    _create_logged_in_profile(Path(a1["profile_dir"]))
    _create_logged_in_profile(Path(a2["profile_dir"]))

    tok = _make_jwt({"exp": _future_exp(24), "email": "u@example.com"})
    active_count = 0
    max_concurrent = 0
    counter_lock = threading.Lock()

    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45124)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(pool, "_apply_window_state", lambda acc, target_state, **kw: {"ok": True})
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: _FakeProc(pid=20001))
    monkeypatch.setattr(pool, "list_dots", lambda token, acct_id=None, **kw: [])

    def _slow_extract(port: int, **kw: Any) -> dict[str, Any]:
        nonlocal active_count, max_concurrent
        with counter_lock:
            active_count += 1
            if active_count > max_concurrent:
                max_concurrent = active_count
        time.sleep(0.15)
        with counter_lock:
            active_count -= 1
        return {
            "ok": True,
            "parsed": {
                "access_token": tok,
                "chatgpt_account_id": "acct_c",
                "email": "u@example.com",
                "expires_at": datetime.fromtimestamp(_future_exp(24), tz=timezone.utc).isoformat(),
            },
        }

    monkeypatch.setattr(pool, "_bidi_extract_chatgpt_session", _slow_extract)

    results: list[dict[str, Any]] = []

    def _worker(aid: str) -> None:
        results.append(pool.extract_account_api_token_via_browser(state_dir, aid, hidden=True))

    t1 = threading.Thread(target=_worker, args=(a1["id"],))
    t2 = threading.Thread(target=_worker, args=(a2["id"],))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert len(results) == 2
    assert all(r["ok"] for r in results)
    assert max_concurrent == 1


def test_temp_browser_proc_always_cleaned_up_on_timeout_and_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(state_dir, {"label": "Timeout Slot", "browser": "builtin"})["account"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    # Case 1: Port startup timeout -> proc hangs on SIGTERM -> SIGKILL fallback triggered.
    proc1 = _FakeProc(pid=30001, hang_on_term=True)
    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45125)
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: proc1)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: False)

    orig_terminate = pool._terminate_temp_browser_proc
    monkeypatch.setattr(
        pool,
        "_terminate_temp_browser_proc",
        lambda p, graceful_timeout=5.0, **kw: orig_terminate(p, graceful_timeout=0.1, **kw),
    )

    res1 = pool.extract_account_api_token_via_browser(state_dir, acc["id"], timeout_sec=10.0)
    assert res1["ok"] is False
    assert res1["error_code"] == "BROWSER_TIMEOUT"
    assert proc1.terminated is True
    assert proc1.killed is True

    # Case 2: Unexpected exception inside BiDi extraction -> proc still terminated.
    proc2 = _FakeProc(pid=30002, hang_on_term=False)
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: proc2)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(pool, "_apply_window_state", lambda a, s, **kw: {"ok": True})

    def _boom(port: int, **kw: Any) -> dict[str, Any]:
        raise RuntimeError("boom during bidi")

    monkeypatch.setattr(pool, "_bidi_extract_chatgpt_session", _boom)
    with pytest.raises(RuntimeError, match="boom during bidi"):
        pool.extract_account_api_token_via_browser(state_dir, acc["id"], timeout_sec=10.0)
    assert proc2.terminated is True


def test_login_window_active_refuses_kill_and_profile_not_logged_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(state_dir, {"label": "Login Slot", "browser": "builtin"})["account"]

    # Without cookies.sqlite -> PROFILE_NOT_LOGGED_IN.
    res_unlogged = pool.extract_account_api_token_via_browser(state_dir, acc["id"])
    assert res_unlogged["ok"] is False
    assert res_unlogged["error_code"] == "PROFILE_NOT_LOGGED_IN"

    # With cookies.sqlite, profile locked, debug port not listening -> LOGIN_WINDOW_ACTIVE.
    _create_logged_in_profile(Path(acc["profile_dir"]))
    popen_called = False

    def _should_not_popen(*a, **kw):
        nonlocal popen_called
        popen_called = True
        raise AssertionError("Popen should not be called when login window is active")

    monkeypatch.setattr(pool, "_profile_in_use", lambda p, browser="firefox": True)
    monkeypatch.setattr(pool, "_debug_port_in_use", lambda port: False)
    monkeypatch.setattr(pool.subprocess, "Popen", _should_not_popen)

    res_login = pool.extract_account_api_token_via_browser(state_dir, acc["id"])
    assert res_login["ok"] is False
    assert res_login["error_code"] == "LOGIN_WINDOW_ACTIVE"
    assert popen_called is False


def test_cloudflare_and_logged_out_error_backoff_and_manual_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir, {"label": "CF Slot", "browser": "api", "auth_browser": "builtin"}
    )["account"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45126)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(pool, "_apply_window_state", lambda a, s, **kw: {"ok": True})
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: _FakeProc(pid=40001))

    # Cloudflare challenge sets error + backoff.
    monkeypatch.setattr(
        pool,
        "_bidi_extract_chatgpt_session",
        lambda port, **kw: {
            "ok": False,
            "error_code": "CLOUDFLARE_CHALLENGE",
            "error": "CF blocked Bearer secret_token_123",
        },
    )
    res_cf = pool.extract_account_api_token_via_browser(state_dir, acc["id"])
    assert res_cf["ok"] is False
    assert res_cf["error_code"] == "CLOUDFLARE_CHALLENGE"
    assert "secret_token_123" not in res_cf["account"]["last_token_refresh_error"]
    assert "[REDACTED]" in res_cf["account"]["last_token_refresh_error"]

    # Background auto_refresh_expiring_tokens skips the slot during 30m backoff.
    scan = pool.auto_refresh_expiring_tokens(state_dir, lead_minutes=720)
    assert scan["ok"] is True
    assert scan["refreshed"] == []
    assert any(s["account_id"] == acc["id"] and s["reason"] == "backoff" for s in scan["skipped"])

    # Manual call is NOT blocked by backoff and reports SESSION_LOGGED_OUT.
    monkeypatch.setattr(
        pool,
        "_bidi_extract_chatgpt_session",
        lambda port, **kw: {
            "ok": False,
            "error_code": "SESSION_LOGGED_OUT",
            "error": "会话已登出",
        },
    )
    res_out = pool.extract_account_api_token_via_browser(state_dir, acc["id"])
    assert res_out["ok"] is False
    assert res_out["error_code"] == "SESSION_LOGGED_OUT"


def test_refresh_account_api_token_browser_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir,
        {"label": "Fallback Slot", "browser": "api", "auth_browser": "builtin", "room_id": "room_keep"},
    )["account"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    exp_ts = _future_exp(36)
    tok = _make_jwt({"exp": exp_ts, "email": "fb@example.com"})

    # No cookies stored: allow_browser_fallback=False raises DotApiError.
    with pytest.raises(DotApiError):
        pool.refresh_account_api_token(state_dir, acc["id"], allow_browser_fallback=False)

    # With allow_browser_fallback=True, falls back to extract_account_api_token_via_browser.
    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45127)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(pool, "_apply_window_state", lambda a, s, **kw: {"ok": True})
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: _FakeProc(pid=50001))
    monkeypatch.setattr(
        pool,
        "_bidi_extract_chatgpt_session",
        lambda port, **kw: {
            "ok": True,
            "parsed": {
                "access_token": tok,
                "chatgpt_account_id": "acct_fb",
                "email": "fb@example.com",
                "expires_at": datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat(),
            },
        },
    )

    res = pool.refresh_account_api_token(state_dir, acc["id"], allow_browser_fallback=True)
    assert res["ok"] is True
    assert res.get("refreshed_via") == "browser"
    assert res["token_expires_at"] is not None
    assert pool.get_account_runtime_auth(state_dir, acc["id"])["access_token"] == tok


def test_auto_refresh_expiring_tokens_filtering_and_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    now = datetime.now(timezone.utc)

    # 1. Expiring API slot (expires in 2 hours, lead=12h -> should refresh).
    s_exp = pool.upsert_account(
        state_dir,
        {"label": "Expiring", "browser": "api", "auth_browser": "builtin", "room_id": "r1"},
    )["account"]
    _create_logged_in_profile(Path(s_exp["profile_dir"]))
    pool.set_account_credentials(
        state_dir,
        s_exp["id"],
        _make_jwt({"exp": int((now + timedelta(hours=2)).timestamp())}),
        skip_probe=True,
    )

    # 2. Fresh API slot (expires in 72 hours -> should skip as not_expiring).
    s_fresh = pool.upsert_account(
        state_dir,
        {"label": "Fresh", "browser": "api", "auth_browser": "builtin", "room_id": "r2"},
    )["account"]
    _create_logged_in_profile(Path(s_fresh["profile_dir"]))
    pool.set_account_credentials(
        state_dir,
        s_fresh["id"],
        _make_jwt({"exp": int((now + timedelta(hours=72)).timestamp())}),
        skip_probe=True,
    )

    # 3. Disabled API slot -> should skip as disabled.
    s_dis = pool.upsert_account(
        state_dir,
        {
            "label": "Disabled",
            "browser": "api",
            "auth_browser": "builtin",
            "status": "disabled",
            "room_id": "r3",
        },
    )["account"]
    _create_logged_in_profile(Path(s_dis["profile_dir"]))
    pool.set_account_credentials(
        state_dir,
        s_dis["id"],
        _make_jwt({"exp": _past_exp(1)}),
        skip_probe=True,
    )

    # 4. API slot without auth_browser/profile -> should skip as cannot_auto_extract.
    s_manual = pool.upsert_account(
        state_dir, {"label": "Manual API", "browser": "api", "room_id": "r4"}
    )["account"]

    # 5. Pure browser slot (not api) -> ignored completely.
    s_browser = pool.upsert_account(state_dir, {"label": "Pure Browser", "browser": "builtin"})["account"]
    _create_logged_in_profile(Path(s_browser["profile_dir"]))

    called_ids: list[str] = []
    fresh_tok = _make_jwt({"exp": _future_exp(120)})

    def _fake_extract(st_dir, acc_id, *, hidden=True, switch_to_api=False, timeout_sec=60.0):
        called_ids.append(acc_id)
        assert hidden is True
        assert switch_to_api is False
        pool.set_account_credentials(st_dir, acc_id, fresh_tok, skip_probe=True)
        return {
            "ok": True,
            "account_id": acc_id,
            "switched_to_api": False,
            "room_id": "r1",
            "dot_id": "",
            "token_expires_at": datetime.fromtimestamp(_future_exp(120), tz=timezone.utc).isoformat(),
            "account": {},
            "pool": {},
            "error_code": "",
            "error": "",
        }

    monkeypatch.setattr(pool, "extract_account_api_token_via_browser", _fake_extract)

    summary = pool.auto_refresh_expiring_tokens(state_dir, lead_minutes=720, now=now)
    assert summary["ok"] is True
    assert summary["checked"] == 2  # s_exp and s_fresh
    assert summary["refreshed"] == [s_exp["id"]]
    assert summary["failed"] == []
    assert called_ids == [s_exp["id"]]

    skipped_map = {item["account_id"]: item["reason"] for item in summary["skipped"]}
    assert skipped_map[s_fresh["id"]] == "not_expiring"
    assert skipped_map[s_dis["id"]] == "disabled"
    assert skipped_map[s_manual["id"]] == "cannot_auto_extract"
    assert s_browser["id"] not in skipped_map


def test_reuse_running_automation_window_does_not_spawn_or_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir, {"label": "Running Auto", "browser": "builtin", "room_id": "room_existing"}
    )["account"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    exp_ts = _future_exp(30)
    tok = _make_jwt({"exp": exp_ts, "email": "reuse@example.com"})
    popen_called = False
    used_ports: list[int] = []

    monkeypatch.setattr(pool, "_profile_in_use", lambda p, browser="firefox": True)
    monkeypatch.setattr(pool, "_debug_port_in_use", lambda port: port == acc["debug_port"])
    monkeypatch.setattr(
        pool.subprocess,
        "Popen",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not spawn temp browser")),
    )

    def _fake_bidi(port: int, **kw: Any) -> dict[str, Any]:
        used_ports.append(port)
        assert kw.get("allow_direct_navigate") is False
        return {
            "ok": True,
            "parsed": {
                "access_token": tok,
                "chatgpt_account_id": "acct_reuse",
                "email": "reuse@example.com",
                "expires_at": datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat(),
            },
        }

    monkeypatch.setattr(pool, "_bidi_extract_chatgpt_session", _fake_bidi)

    res = pool.extract_account_api_token_via_browser(state_dir, acc["id"], hidden=True, switch_to_api=False)
    assert res["ok"] is True
    assert popen_called is False
    assert used_ports == [acc["debug_port"]]
    assert pool.get_account_runtime_auth(state_dir, acc["id"])["access_token"] == tok


def test_launcher_app_lifespan_auto_refresh_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from cosmos_mcp.launcher import app as app_mod

    state_dir = tmp_path / "state"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    pool.update_pool_settings(state_dir, {"auto_refresh_tokens": True})

    called_evt = threading.Event()
    calls: list[Path] = []

    def _fake_auto_refresh(st_dir, **kw):
        calls.append(Path(st_dir))
        called_evt.set()
        return {"ok": True, "checked": 1, "refreshed": [], "skipped": [], "failed": []}

    monkeypatch.setattr(app_mod, "_DOT_TOKEN_AUTO_REFRESH_INITIAL_DELAY_SEC", 0.01)
    monkeypatch.setattr(app_mod, "_DOT_TOKEN_AUTO_REFRESH_INTERVAL_SEC", 60.0)
    monkeypatch.setattr(pool, "auto_refresh_expiring_tokens", _fake_auto_refresh)
    monkeypatch.setattr(pool, "restore_active_browser", lambda *a, **kw: {"ok": True, "skipped": True})

    app = app_mod.create_standalone_app(state_dir=str(state_dir), port=18949, workspace=str(ws_dir))

    async def _run() -> None:
        async with app.router.lifespan_context(app):
            task = app.state.dot_token_auto_refresh_task
            assert task is not None
            assert not task.done()
            for _ in range(40):
                if called_evt.is_set():
                    break
                await asyncio.sleep(0.05)
        assert app.state.dot_token_auto_refresh_task.done()

    try:
        asyncio.run(_run())
    finally:
        close_fn = getattr(app.state, "close_srv_log", None)
        if callable(close_fn):
            close_fn()

    assert called_evt.is_set()
    assert len(calls) >= 1


def test_terminate_temp_browser_proc_kills_process_group_when_parent_already_exited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX process group test")

    calls: list[tuple[int, int]] = []
    pg_alive = True

    def _fake_getpgid(pid: int) -> int:
        if pid == os.getpid():
            return 999999
        raise ProcessLookupError(pid)

    def _fake_killpg(pgid: int, sig: int) -> None:
        nonlocal pg_alive
        calls.append((pgid, sig))
        if sig == 0:
            if not pg_alive:
                raise ProcessLookupError(pgid)
            return
        if sig == signal.SIGKILL:
            pg_alive = False

    monkeypatch.setattr(os, "getpgid", _fake_getpgid)
    monkeypatch.setattr(os, "killpg", _fake_killpg)

    proc = _FakeProc(pid=61234)
    proc._returncode = 0  # Parent already exited while child processes remain in pgid 61234.

    pool._terminate_temp_browser_proc(proc, graceful_timeout=0.1, pgid=61234)

    assert (61234, signal.SIGTERM) in calls
    assert (61234, 0) in calls
    assert (61234, signal.SIGKILL) in calls


def test_terminate_temp_browser_proc_kills_surviving_children_after_parent_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX process group test")

    calls: list[tuple[int, int]] = []
    pg_alive = True

    def _fake_getpgid(pid: int) -> int:
        return 999999 if pid == os.getpid() else pid

    def _fake_killpg(pgid: int, sig: int) -> None:
        nonlocal pg_alive
        calls.append((pgid, sig))
        if sig == 0:
            if not pg_alive:
                raise ProcessLookupError(pgid)
            return
        if sig == signal.SIGKILL:
            pg_alive = False

    monkeypatch.setattr(os, "getpgid", _fake_getpgid)
    monkeypatch.setattr(os, "killpg", _fake_killpg)

    # Parent exits cleanly on SIGTERM (wait() returns -15), but child processes ignore SIGTERM.
    proc = _FakeProc(pid=62345, hang_on_term=False)
    pool._terminate_temp_browser_proc(proc, graceful_timeout=0.1)

    assert proc.terminated is True
    assert (62345, signal.SIGTERM) in calls
    assert (62345, signal.SIGKILL) in calls


def test_terminate_temp_browser_proc_windows_taskkill_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pool.os, "name", "nt")

    # Case 1: taskkill /T /F /PID succeeds.
    tk_cmds: list[list[str]] = []

    def _ok_run(cmd, *args, **kwargs):
        tk_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(pool.subprocess, "run", _ok_run)
    proc1 = _FakeProc(pid=71001)
    proc1._returncode = 0
    pool._terminate_temp_browser_proc(proc1, graceful_timeout=0.1)
    assert tk_cmds == [["taskkill", "/T", "/F", "/PID", "71001"]]

    # Case 2: taskkill fails -> falls back to proc.terminate() + proc.kill().
    def _fail_run(cmd, *args, **kwargs):
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(pool.subprocess, "run", _fail_run)
    proc2 = _FakeProc(pid=71002, hang_on_term=True)
    pool._terminate_temp_browser_proc(proc2, graceful_timeout=0.1)
    assert proc2.terminated is True
    assert proc2.killed is True


def test_concurrent_delete_during_refresh_leaves_no_orphan_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir,
        {"label": "Race Delete Slot", "browser": "api", "auth_browser": "builtin", "room_id": "room_del"},
    )["account"]
    acc_id = acc["id"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    exp_ts = _future_exp(24)
    tok = _make_jwt({"exp": exp_ts, "email": "del@example.com"})

    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45201)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(pool, "_apply_window_state", lambda a, s, **kw: {"ok": True})
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: _FakeProc(pid=81001))

    def _extract_and_delete(port: int, **kw: Any) -> dict[str, Any]:
        del_res = pool.delete_account(state_dir, acc_id)
        assert del_res["ok"] is True
        return {
            "ok": True,
            "parsed": {
                "access_token": tok,
                "chatgpt_account_id": "acct_del",
                "email": "del@example.com",
                "expires_at": datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat(),
            },
        }

    monkeypatch.setattr(pool, "_bidi_extract_chatgpt_session", _extract_and_delete)

    res = pool.extract_account_api_token_via_browser(state_dir, acc_id, hidden=True)
    assert res["ok"] is False
    assert res["error_code"] == "ACCOUNT_DELETED"

    vault_path = secret_vault_json_path(pool._root(state_dir), pool._cred_vault_name(pool._slot_vault_key(acc)))
    assert not vault_path.exists()
    assert pool._unseal_account_credentials(state_dir, acc_id) == {}


def test_concurrent_room_and_label_edit_not_overwritten_by_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir,
        {"label": "Old Label", "browser": "api", "auth_browser": "builtin", "room_id": "room_old"},
    )["account"]
    acc_id = acc["id"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    exp_ts = _future_exp(30)
    tok = _make_jwt({"exp": exp_ts, "email": "edit@example.com"})

    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45202)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(pool, "_apply_window_state", lambda a, s, **kw: {"ok": True})
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: _FakeProc(pid=81002))

    def _extract_while_editing(port: int, **kw: Any) -> dict[str, Any]:
        pool.upsert_account(
            state_dir,
            {
                "id": acc_id,
                "label": "New Label",
                "browser": "api",
                "auth_browser": "builtin",
                "room_id": "room_new_user",
            },
        )
        return {
            "ok": True,
            "parsed": {
                "access_token": tok,
                "chatgpt_account_id": "acct_edit",
                "email": "edit@example.com",
                "expires_at": datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat(),
            },
        }

    monkeypatch.setattr(pool, "_bidi_extract_chatgpt_session", _extract_while_editing)

    res = pool.extract_account_api_token_via_browser(state_dir, acc_id, hidden=True)
    assert res["ok"] is True
    assert res["account"]["label"] == "New Label"
    assert res["account"]["room_id"] == "room_new_user"
    assert res["room_id"] == "room_new_user"
    assert pool.get_account_runtime_auth(state_dir, acc_id)["access_token"] == tok


def test_refresh_account_api_token_deleted_before_explicit_room_update_raises_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir,
        {"label": "SnapFB Slot", "browser": "api", "auth_browser": "builtin", "room_id": "room_1"},
    )["account"]
    acc_id = acc["id"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    def _fake_extract_then_delete(st_dir, target_id, **kw):
        pool.delete_account(st_dir, target_id)
        return {
            "ok": True,
            "account_id": target_id,
            "room_id": "room_1",
            "account": {"id": target_id, "room_id": "room_1"},
            "pool": {"ok": True, "accounts": []},
            "token_expires_at": None,
        }

    monkeypatch.setattr(pool, "extract_account_api_token_via_browser", _fake_extract_then_delete)

    with pytest.raises(ValueError, match="未找到指定账号槽位"):
        pool.refresh_account_api_token(
            state_dir,
            acc_id,
            room_id="room_override",
            allow_browser_fallback=True,
        )


def test_delete_account_credential_cleanup_failure_returns_error_and_preserves_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir,
        {"label": "Vault Fail Slot", "browser": "api", "room_id": "room_vf"},
    )["account"]
    acc_id = acc["id"]
    tok = _make_jwt({"exp": _future_exp(24), "email": "vf@example.com"})
    pool.set_account_credentials(state_dir, acc_id, tok, skip_probe=True)

    vault_path = secret_vault_json_path(pool._root(state_dir), pool._cred_vault_name(pool._slot_vault_key(acc)))
    assert vault_path.is_file()

    real_unlink = Path.unlink

    def _deny_vault_unlink(self: Path, *args, **kwargs):
        if self == vault_path:
            raise PermissionError("vault unlink denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _deny_vault_unlink)

    res = pool.delete_account(state_dir, acc_id)
    assert res["ok"] is False
    assert res["error_code"] == "CREDENTIAL_DELETE_FAILED"
    assert vault_path.is_file()
    remaining_ids = [a["id"] for a in pool.get_pool_status(state_dir)["accounts"]]
    assert acc_id in remaining_ids


def test_delete_account_metadata_permission_error_does_not_bypass_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A2-P1-2: exists()/is_symlink() returning False under EACCES must not skip unlink."""
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir,
        {"label": "Meta EACCES Slot", "browser": "api", "room_id": "room_meta"},
    )["account"]
    acc_id = acc["id"]
    tok = _make_jwt({"exp": _future_exp(24), "email": "meta@example.com"})
    pool.set_account_credentials(state_dir, acc_id, tok, skip_probe=True)

    vault_path = secret_vault_json_path(pool._root(state_dir), pool._cred_vault_name(pool._slot_vault_key(acc)))
    assert vault_path.is_file()

    real_exists = Path.exists
    real_is_symlink = Path.is_symlink
    real_unlink = Path.unlink

    monkeypatch.setattr(Path, "exists", lambda self: False if self == vault_path else real_exists(self))
    monkeypatch.setattr(Path, "is_symlink", lambda self: False if self == vault_path else real_is_symlink(self))

    def _deny_unlink(self: Path, *args, **kwargs):
        if self == vault_path:
            raise PermissionError(13, "metadata/unlink denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _deny_unlink)

    res = pool.delete_account(state_dir, acc_id)
    assert res["ok"] is False
    assert res["error_code"] == "CREDENTIAL_DELETE_FAILED"
    remaining_ids = [a["id"] for a in pool.get_pool_status(state_dir)["accounts"]]
    assert acc_id in remaining_ids


def test_commit_guards_reject_stale_write_after_recreate_or_rebind_and_clear_unknown_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-07 & P2-10: slot_uid / cred_version reject stale writes; unknown expiry clears stale token_expires_at."""
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir,
        {"id": "slot_gen", "label": "Gen 1", "browser": "api", "auth_browser": "builtin", "room_id": "room_g1"},
    )["account"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    old_tok = _make_jwt({"exp": _future_exp(24), "email": "g1@example.com"})
    new_tok = _make_jwt({"exp": _future_exp(48), "email": "g2@example.com"})

    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45211)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(pool, "_apply_window_state", lambda a, s, **kw: {"ok": True})
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: _FakeProc(pid=81101))

    # Case 1: Delete and recreate with the same ID during extraction -> slot_uid mismatch rejects stale write.
    def _recreate_same_id(port: int, **kw: Any) -> dict[str, Any]:
        assert pool.delete_account(state_dir, "slot_gen")["ok"] is True
        pool.upsert_account(
            state_dir,
            {"id": "slot_gen", "label": "Gen 2", "browser": "api", "auth_browser": "builtin", "room_id": "room_g2"},
        )
        pool.set_account_credentials(state_dir, "slot_gen", new_tok, skip_probe=True)
        return {
            "ok": True,
            "parsed": {
                "access_token": old_tok,
                "chatgpt_account_id": "acct_g1",
                "email": "g1@example.com",
                "expires_at": datetime.fromtimestamp(_future_exp(24), tz=timezone.utc).isoformat(),
            },
        }

    monkeypatch.setattr(pool, "_bidi_extract_chatgpt_session", _recreate_same_id)
    res = pool.extract_account_api_token_via_browser(state_dir, "slot_gen", hidden=True)
    assert res["ok"] is False
    assert res["error_code"] == "ACCOUNT_STALE"
    assert pool.get_account_runtime_auth(state_dir, "slot_gen")["access_token"] == new_tok

    # Case 2: Concurrent credential update during refresh -> cred_version mismatch rejects stale write.
    def _concurrent_refresh(cookies: str) -> dict[str, Any]:
        pool.set_account_credentials(state_dir, "slot_gen", new_tok, skip_probe=True)
        return {"access_token": old_tok, "expires_at": None}

    pool.set_account_credentials(
        state_dir,
        "slot_gen",
        {"access_token": new_tok, "cookies": "__Secure-next-auth.session-token=abc"},
        skip_probe=True,
    )
    with pytest.raises(DotApiError) as exc_info:
        pool.refresh_account_api_token(
            state_dir,
            "slot_gen",
            refresh_fn=_concurrent_refresh,
            allow_browser_fallback=False,
        )
    assert exc_info.value.code == "ACCOUNT_STALE"

    # Case 3: Updating to credentials with unknown expiry clears stale token_expires_at.
    unknown_tok = _make_jwt({"email": "noexp@example.com"})
    upd = pool.set_account_credentials(state_dir, "slot_gen", unknown_tok, skip_probe=True)
    assert upd["account"]["token_expires_at"] is None
    assert upd["account"]["token_expiry_unknown"] is True


def test_browser_cleanup_uncertain_returns_false_and_sets_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-09: uncertain cleanup returns False and blocks immediate overlapping browser launch."""
    if os.name != "nt":
        monkeypatch.setattr(os, "getpgid", lambda pid: 999999 if pid == os.getpid() else pid)
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: None)
        proc_alive = _FakeProc(pid=82001)
        proc_alive._returncode = 0
        assert pool._terminate_temp_browser_proc(proc_alive, graceful_timeout=0.1, pgid=82001) is False

        def _deny(pgid: int, sig: int) -> None:
            raise PermissionError("denied")

        monkeypatch.setattr(os, "killpg", _deny)
        assert pool._terminate_temp_browser_proc(proc_alive, graceful_timeout=0.1, pgid=82001) is False

    # Windows taskkill failure returns False even if parent already exited.
    orig_os_name = pool.os.name
    monkeypatch.setattr(pool.os, "name", "nt")
    monkeypatch.setattr(pool.subprocess, "run", lambda cmd, *a, **kw: subprocess.CompletedProcess(cmd, 1))
    proc_win = _FakeProc(pid=82002)
    proc_win._returncode = 0
    assert pool._terminate_temp_browser_proc(proc_win, graceful_timeout=0.1) is False
    monkeypatch.setattr(pool.os, "name", orig_os_name)

    # Extract with uncertain cleanup marks cooldown and blocks immediate next launch.
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir,
        {"label": "Cooldown Slot", "browser": "api", "auth_browser": "builtin", "room_id": "room_cd"},
    )["account"]
    acc_id = acc["id"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    tok = _make_jwt({"exp": _future_exp(24), "email": "cd@example.com"})
    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45212)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(pool, "_apply_window_state", lambda a, s, **kw: {"ok": True})
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: _FakeProc(pid=82003))
    monkeypatch.setattr(
        pool,
        "_bidi_extract_chatgpt_session",
        lambda port, **kw: {"ok": True, "parsed": {"access_token": tok}},
    )
    monkeypatch.setattr(pool, "_terminate_temp_browser_proc", lambda proc, **kw: False)

    res1 = pool.extract_account_api_token_via_browser(state_dir, acc_id, hidden=True)
    assert res1["ok"] is True
    assert res1.get("cleanup_uncertain") is True

    res2 = pool.extract_account_api_token_via_browser(state_dir, acc_id, hidden=True)
    assert res2["ok"] is False
    assert res2["error_code"] == "BROWSER_CLEANUP_PENDING"
    pool._BROWSER_CLEANUP_UNCERTAIN_UNTIL.clear()


def test_upsert_account_require_existing_rejects_deleted_slot(tmp_path: Path) -> None:
    """R1-10 backend: require_existing=True refuses to resurrect a deleted slot."""
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(state_dir, {"id": "slot_del", "label": "Temp", "browser": "api"})["account"]
    assert pool.delete_account(state_dir, acc["id"])["ok"] is True

    with pytest.raises(ValueError, match="未找到指定账号槽位"):
        pool.upsert_account(
            state_dir,
            {"id": "slot_del", "label": "Resurrected", "browser": "api"},
            require_existing=True,
        )
    assert pool.get_pool_status(state_dir)["accounts"] == []


def test_r6_auto_bind_advances_generation_and_rejects_stale_form(tmp_path: Path) -> None:
    """P18/P25/P28: exercise the public metadata bind with all auth and I/O providers mocked."""
    from unittest.mock import patch

    acc = pool.upsert_account(tmp_path, {"label": "Autobind", "browser": "api"})["account"]
    expected = {"expected_slot_uid": acc["slot_uid"], "expected_cred_version": acc["cred_version"]}
    dots = [{"room_id": "room_fixture", "dot_id": "dot_fixture"}]
    with (
        patch.object(pool, "_unseal_account_credentials", return_value={"access_token": object()}),
        patch.object(pool, "list_dots", return_value=dots),
        patch.object(pool, "refresh_session_token", side_effect=AssertionError("unexpected refresh")),
    ):
        result = pool.verify_account_api(tmp_path, acc["id"])
        assert result["ok"] and result["room_id"] == "room_fixture"
        assert pool.verify_account_api(tmp_path, acc["id"])["ok"]
    bound = pool.get_pool_status(tmp_path)["accounts"][0]
    assert bound["cred_version"] == acc["cred_version"] + 1
    assert bound["dot_id"] == "dot_fixture"
    with pytest.raises(DotApiError) as exc:
        pool.upsert_account(tmp_path, {"id": acc["id"], "room_id": ""}, **expected)
    assert (exc.value.code, exc.value.status) == ("ACCOUNT_STALE", 409)
    assert pool.get_pool_status(tmp_path)["accounts"][0]["room_id"] == "room_fixture"


def test_r6_backup_distinguishes_absence_from_io_errors(tmp_path: Path) -> None:
    """P17b: missing, empty, denied and unreadable are different states."""
    from unittest.mock import patch

    path, before = pool._backup_cred_vault_bytes(tmp_path, "fixture")
    assert before is None
    with patch.object(Path, "read_bytes", return_value=b""):
        assert pool._backup_cred_vault_bytes(tmp_path, "fixture") == (path, b"")
    for exc in (PermissionError("denied"), OSError("unreadable")):
        with patch.object(Path, "read_bytes", side_effect=exc):
            with pytest.raises(type(exc)):
                pool._backup_cred_vault_bytes(tmp_path, "fixture")
        with patch.object(pool, "_atomic_write_secret_bytes", side_effect=exc):
            with pytest.raises(type(exc)):
                pool._restore_cred_vault_bytes(path, b"prior")
        with patch.object(Path, "unlink", side_effect=exc):
            with pytest.raises(type(exc)):
                pool._restore_cred_vault_bytes(path, None)


def test_r6_transaction_rollback_failure_is_not_silent(tmp_path: Path) -> None:
    from unittest.mock import patch

    rec = pool.upsert_account(tmp_path, {"id": "fixture", "label": "One", "browser": "api"})["account"]
    state = {"accounts": [rec]}
    sentinel = tmp_path / "metadata-only"
    with (
        patch.object(pool, "_backup_cred_vault_bytes", side_effect=PermissionError),
        patch.object(pool, "_seal_account_credentials") as seal,
    ):
        with pytest.raises(PermissionError):
            with pool._credential_change(tmp_path, state, rec, {}):
                pytest.fail("backup error must abort before commit")
        seal.assert_not_called()
    with (
        patch.object(pool, "_backup_cred_vault_bytes", return_value=(sentinel, b"prior")),
        patch.object(pool, "_seal_account_credentials") as seal,
        patch.object(pool, "_atomic_write_secret_bytes") as restore,
    ):
        with pytest.raises(OSError, match="metadata"):
            with pool._credential_change(tmp_path, state, rec, {}):
                raise OSError("metadata")
        seal.assert_called_once_with(tmp_path, pool._slot_vault_key(rec), {})
        restore.assert_called_once_with(sentinel, b"prior")
        restore.side_effect = OSError("rollback")
        with pytest.raises(DotApiError) as err:
            with pool._credential_change(tmp_path, state, rec, {}):
                raise OSError("metadata")
        assert (err.value.code, err.value.status) == ("CREDENTIAL_ROLLBACK_FAILED", 500)


def test_r6_delete_precheck_and_commit_errors_retain_slot(tmp_path: Path) -> None:
    from unittest.mock import patch

    rec = pool.upsert_account(tmp_path, {"id": "fixture", "label": "One", "browser": "api"})["account"]
    path = tmp_path / "dot_account_pool.json"
    before = path.read_bytes()
    with (
        patch.object(pool, "_resolved_cred_vault_path", side_effect=PermissionError),
        patch.object(pool, "_delete_account_credentials") as remove,
    ):
        failed = pool.delete_account(tmp_path, rec["id"])
        assert not failed["ok"] and failed["error_code"] == "CREDENTIAL_DELETE_FAILED"
        assert failed["pool"]["accounts"][0]["id"] == rec["id"]
        remove.assert_not_called()
        assert path.read_bytes() == before
    with (
        patch.object(pool, "_backup_cred_vault_bytes", return_value=(tmp_path / "sentinel", b"prior")),
        patch.object(pool, "_delete_account_credentials", return_value=True),
        patch.object(pool, "_save_state_unlocked", side_effect=OSError("metadata")),
        patch.object(pool, "_restore_cred_vault_bytes") as restore,
    ):
        failed = pool.delete_account(tmp_path, rec["id"])
        assert not failed["ok"] and failed["error_code"] == "CREDENTIAL_DELETE_FAILED"
        restore.assert_called_once_with(tmp_path / "sentinel", b"prior")
        assert path.read_bytes() == before

    invalid = {"id": "invalid..legacy", "label": "Old", "debug_port": 9441, "browser": "api"}
    path.write_text(json.dumps({"accounts": [invalid]}), encoding="utf-8")
    with patch.object(pool, "_delete_account_credentials") as remove:
        failed = pool.delete_account(tmp_path, invalid["id"])
        assert not failed["ok"] and failed["error_code"] == "CREDENTIAL_DELETE_FAILED"
        remove.assert_not_called()
        assert json.loads(path.read_text(encoding="utf-8"))["accounts"] == [invalid]


def test_r8_delete_rejects_stale_before_any_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_process_signals,
) -> None:
    """Old confirmations, including 0 and empty UID, cannot even enter the deletion transaction."""
    from unittest.mock import patch

    monkeypatch.setattr(pool, "_debug_port_in_use", lambda port: False)
    row = pool.upsert_account(tmp_path, {"id": "slot", "label": "One", "browser": "chrome"})["account"]
    uid = row["slot_uid"]
    path = tmp_path / "dot_account_pool.json"
    before = path.read_bytes()
    with (
        patch.object(pool, "_credential_change") as transaction,
        patch.object(pool, "_save_state_unlocked") as save,
        patch.object(pool, "_recover_expired_cooldowns") as recover,
        patch.object(pool, "_clear_tracked_window_state") as clear,
    ):
        for expected_uid, version in [(None, 0), ("", 0), (" ", None), ("old", 0), (uid, 1)]:
            with pytest.raises(DotApiError) as stale:
                pool.delete_account(
                    tmp_path, "slot", expected_slot_uid=expected_uid, expected_cred_version=version,
                )
            assert (stale.value.code, stale.value.status) == ("ACCOUNT_STALE", 409)
        for invalid in (False, True, -1, 0.0, "0"):
            with pytest.raises(ValueError):
                pool.delete_account(tmp_path, "slot", expected_slot_uid=uid, expected_cred_version=invalid)
        with pytest.raises(ValueError):
            pool.delete_account(tmp_path, "slot", expected_slot_uid=0)
        with pytest.raises(DotApiError) as gone:
            pool.delete_account(tmp_path, "absent", expected_slot_uid=uid, expected_cred_version=0)
        assert (gone.value.code, gone.value.status) == ("ACCOUNT_STALE", 409)
        with pytest.raises(ValueError, match="未找到"):
            pool.delete_account(tmp_path, "absent")
        for operation in (transaction, save, recover, clear):
            operation.assert_not_called()
    assert path.read_bytes() == before
    assert not any(_isolate_process_signals.values())


def test_r8_delete_confirms_exact_generation_after_edit_or_recreate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_process_signals,
) -> None:
    from contextlib import nullcontext
    from unittest.mock import patch

    monkeypatch.setattr(pool, "_debug_port_in_use", lambda port: False)
    payload = {"id": "slot", "label": "One", "browser": "chrome"}
    first = pool.upsert_account(tmp_path, payload, require_new=True)["account"]
    guard = {"expected_slot_uid": first["slot_uid"], "expected_cred_version": 0}
    edited = pool.upsert_account(tmp_path, {"id": "slot", "priority": 2}, **guard)["account"]
    assert edited["cred_version"] == 1
    with patch.object(pool, "_credential_change", return_value=nullcontext()) as change:
        with pytest.raises(DotApiError) as stale:
            pool.delete_account(tmp_path, "slot", **guard)
        assert (stale.value.code, stale.value.status) == ("ACCOUNT_STALE", 409)
        change.assert_not_called()
        confirmed = pool.delete_account(
            tmp_path, "slot", expected_slot_uid=first["slot_uid"], expected_cred_version=1,
        )
        assert confirmed["ok"] and confirmed["deleted_id"] == "slot"
        second = pool.upsert_account(tmp_path, payload, require_new=True)["account"]
        assert second["cred_version"] == 0 and second["slot_uid"] != first["slot_uid"]
        with pytest.raises(DotApiError) as rebuilt:
            pool.delete_account(tmp_path, "slot", **guard)
        assert (rebuilt.value.code, rebuilt.value.status) == ("ACCOUNT_STALE", 409)
        change.assert_called_once()
        assert pool.get_pool_status(tmp_path)["accounts"][0]["slot_uid"] == second["slot_uid"]
        result = pool.delete_account(
            tmp_path, "slot", expected_slot_uid=f" {second['slot_uid']} ", expected_cred_version=0,
        )
        assert result["ok"] and result["pool"]["accounts"] == []
        assert change.call_count == 2
    assert not any(_isolate_process_signals.values())


def test_extract_token_rejects_expired_and_failed_probe_and_persists_cookies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir,
        {"label": "Verify Slot", "browser": "api", "auth_browser": "builtin", "room_id": "room_existing"},
    )["account"]
    acc_id = acc["id"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45301)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(pool, "_apply_window_state", lambda a, s, **kw: {"ok": True})
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: _FakeProc(pid=91001))

    # 1. Expired JWT must fail with TOKEN_EXPIRED and not be written.
    expired_tok = _make_jwt({"exp": _past_exp(1), "email": "exp@example.com"})
    monkeypatch.setattr(
        pool,
        "_bidi_extract_chatgpt_session",
        lambda port, **kw: {
            "ok": True,
            "parsed": {
                "access_token": expired_tok,
                "expires_at": datetime.fromtimestamp(_past_exp(1), tz=timezone.utc).isoformat(),
            },
        },
    )
    res_exp = pool.extract_account_api_token_via_browser(state_dir, acc_id, hidden=True)
    assert res_exp["ok"] is False
    assert res_exp["error_code"] == "TOKEN_EXPIRED"

    # 2. Valid-looking JWT whose list_dots probe returns 401 must fail (no false-positive success).
    fresh_tok = _make_jwt({"exp": _future_exp(48), "email": "live@example.com"})
    bidi_kwargs: list[dict[str, Any]] = []

    def _bidi_ok(port: int, **kw: Any) -> dict[str, Any]:
        bidi_kwargs.append(dict(kw))
        return {
            "ok": True,
            "parsed": {
                "access_token": fresh_tok,
                "cookies": "__Secure-next-auth.session-token.0=s0; __Secure-next-auth.session-token.1=s1; oai-did=d1",
                "chatgpt_account_id": "acct_live",
                "email": "live@example.com",
                "expires_at": datetime.fromtimestamp(_future_exp(48), tz=timezone.utc).isoformat(),
            },
        }

    monkeypatch.setattr(pool, "_bidi_extract_chatgpt_session", _bidi_ok)
    monkeypatch.setattr(
        pool,
        "list_dots",
        lambda token, acct_id=None, **kw: (_ for _ in ()).throw(
            DotApiError("Unauthorized", code="AUTH_EXPIRED", status=401)
        ),
    )
    res_401 = pool.extract_account_api_token_via_browser(state_dir, acc_id, hidden=True)
    assert res_401["ok"] is False
    assert res_401["error_code"] == "SESSION_LOGGED_OUT"
    assert bidi_kwargs[-1].get("close_browser") is True
    assert bidi_kwargs[-1].get("force_refresh") is True

    # 3. When list_dots succeeds, both access_token and rotated cookies are sealed in vault.
    monkeypatch.setattr(pool, "list_dots", lambda token, acct_id=None, **kw: [])
    res_ok = pool.extract_account_api_token_via_browser(state_dir, acc_id, hidden=True)
    assert res_ok["ok"] is True
    auth = pool.get_account_runtime_auth(state_dir, acc_id)
    assert auth["access_token"] == fresh_tok
    assert "__Secure-next-auth.session-token.0=s0" in auth["cookies"]
    assert "oai-did=d1" in auth["cookies"]


def test_auto_refresh_scheme_c_keepalive_prefers_http_cookies_and_falls_back_on_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir,
        {"label": "Scheme C Slot", "browser": "api", "auth_browser": "builtin", "room_id": "room_sc"},
    )["account"]
    acc_id = acc["id"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    # Seed slot with a long-lived JWT (expires in 120h) + cookies, and simulate 40h idle (past 36h keepalive).
    long_tok = _make_jwt({"exp": _future_exp(120), "email": "sc@example.com"})
    pool.set_account_credentials(
        state_dir,
        acc_id,
        json.dumps(
            {
                "accessToken": long_tok,
                "cookies": "__Secure-next-auth.session-token.0=old_s0; oai-did=did_sc",
            }
        ),
        skip_probe=True,
    )

    rotated_tok = _make_jwt({"exp": _future_exp(200), "email": "sc@example.com"})
    http_calls: list[str] = []
    browser_calls: list[str] = []

    def _fake_http_refresh(cookies: str, **kw: Any) -> dict[str, Any]:
        http_calls.append(cookies)
        return {
            "access_token": rotated_tok,
            "cookies": "__Secure-next-auth.session-token.0=new_s0; oai-did=did_sc",
            "cookies_rotated": True,
            "chatgpt_account_id": "acct_sc",
            "email": "sc@example.com",
            "expires_at": datetime.fromtimestamp(_future_exp(200), tz=timezone.utc).isoformat(),
        }

    def _should_not_use_browser(*a, **kw):
        browser_calls.append("called")
        raise AssertionError("browser fallback should not run when HTTP cookie refresh succeeds")

    monkeypatch.setattr(pool, "refresh_session_token", _fake_http_refresh)
    monkeypatch.setattr(pool, "extract_account_api_token_via_browser", _should_not_use_browser)

    future_now = datetime.now(timezone.utc) + timedelta(hours=40)
    summary = pool.auto_refresh_expiring_tokens(state_dir, lead_minutes=720, keepalive_hours=36.0, now=future_now)
    assert summary["refreshed"] == [acc_id]
    assert len(http_calls) == 1
    assert browser_calls == []

    auth = pool.get_account_runtime_auth(state_dir, acc_id)
    assert auth["access_token"] == rotated_tok
    assert "__Secure-next-auth.session-token.0=new_s0" in auth["cookies"]

    # When HTTP refresh hits Cloudflare 403, Scheme C automatically falls back to hidden browser.
    monkeypatch.setattr(
        pool,
        "refresh_session_token",
        lambda cookies, **kw: (_ for _ in ()).throw(DotApiError("CF 403", code="CF_CHALLENGE", status=403)),
    )
    fallback_tok = _make_jwt({"exp": _future_exp(240), "email": "sc@example.com"})

    def _fake_browser_fallback(st_dir, target_id, **kw):
        browser_calls.append(target_id)
        return {
            "ok": True,
            "account_id": target_id,
            "room_id": "room_sc",
            "account": {"id": target_id, "room_id": "room_sc", "cred_version": 99},
            "pool": {"ok": True, "accounts": []},
            "token_expires_at": datetime.fromtimestamp(_future_exp(240), tz=timezone.utc).isoformat(),
        }

    monkeypatch.setattr(pool, "extract_account_api_token_via_browser", _fake_browser_fallback)
    summary_fb = pool.auto_refresh_expiring_tokens(
        state_dir,
        lead_minutes=720,
        keepalive_hours=36.0,
        now=datetime.now(timezone.utc) + timedelta(hours=80),
    )
    assert summary_fb["refreshed"] == [acc_id]
    assert browser_calls == [acc_id]



# ------------------------------------------------------------------ FlareSolverr fallback


class _FakeSolverResp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeSolverResp":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def test_refresh_session_token_routes_cloudflare_block_through_flaresolverr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cosmos_mcp.core import dot_api_client as api

    tok = _make_jwt({"exp": _future_exp(48), "email": "fs@example.com"})

    def _blocked(url: str, **kw: Any):
        raise DotApiError("HTTP 403 <html>Just a moment</html>", code="CF_CHALLENGE", status=403)

    monkeypatch.setattr(api, "_http_json_request_with_headers", _blocked)

    # Without a solver the Cloudflare error surfaces unchanged.
    with pytest.raises(DotApiError) as no_solver:
        api.refresh_session_token("__Secure-next-auth.session-token=s0", force_refresh=True)
    assert no_solver.value.code == "CF_CHALLENGE"

    sent: list[tuple[str, dict[str, Any]]] = []
    body = json.dumps({"accessToken": tok, "user": {"email": "fs@example.com"}}).replace('"', "&quot;")

    def _fake_urlopen(req: Any, timeout: float = 0.0, **kw: Any) -> _FakeSolverResp:
        sent.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return _FakeSolverResp(
            {
                "status": "ok",
                "solution": {
                    "status": 200,
                    "response": f"<html><body><pre>{body}</pre></body></html>",
                    "cookies": [
                        {"name": "__Secure-next-auth.session-token", "value": "rotated"},
                        {"name": "cf_clearance", "value": "chrome-only"},
                    ],
                },
            }
        )

    monkeypatch.setattr(api._SOLVER_OPENER, "open", _fake_urlopen)
    res = api.refresh_session_token(
        "__Secure-next-auth.session-token=s0; __cf_bm=firefox-only; oai-did=d1",
        force_refresh=True,
        solver_url="http://127.0.0.1:8191/",
    )
    assert res["access_token"] == tok
    assert res["email"] == "fs@example.com"
    assert "__Secure-next-auth.session-token=rotated" in res["cookies"]
    assert "oai-did=d1" in res["cookies"]
    assert "cf_clearance" not in res["cookies"]  # the solver browser's Cloudflare cookies stay out

    url, payload = sent[0]
    assert url == "http://127.0.0.1:8191/v1"
    assert payload["cmd"] == "request.get"
    assert payload["url"].startswith(api.SESSION_URL + "?refresh=true")
    assert {c["name"] for c in payload["cookies"]} == {"__Secure-next-auth.session-token", "oai-did"}
    assert all(c["secure"] is True and c["path"] == "/" for c in payload["cookies"])

    # A solver that cannot pass the challenge reports CF_CHALLENGE, not a logged-out session.
    monkeypatch.setattr(
        api._SOLVER_OPENER,
        "open",
        lambda req, timeout=0.0, **kw: _FakeSolverResp({"status": "error", "message": "Challenge timeout"}),
    )
    with pytest.raises(DotApiError) as solver_failed:
        api.refresh_session_token("a=b", solver_url="http://127.0.0.1:8191")
    assert solver_failed.value.code == "CF_CHALLENGE"


def test_flaresolverr_url_setting_validation_and_refresher(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    assert pool.get_pool_status(state_dir)["settings"]["flaresolverr_url"] == ""

    res = pool.update_pool_settings(state_dir, {"flaresolverr_url": " http://127.0.0.1:8191/ "})
    assert res["settings"]["flaresolverr_url"] == "http://127.0.0.1:8191"
    for bad in ("ftp://host", "127.0.0.1:8191", "http://u:p@host:8191", "http://host/v1?x=1", 8191):
        with pytest.raises(ValueError):
            pool.update_pool_settings(state_dir, {"flaresolverr_url": bad})
    assert pool.get_pool_status(state_dir)["settings"]["flaresolverr_url"] == "http://127.0.0.1:8191"

    refresher = pool._cookie_refresher({"settings": {"flaresolverr_url": "http://127.0.0.1:8191"}})
    assert refresher.keywords == {"solver_url": "http://127.0.0.1:8191"}
    assert pool._cookie_refresher({"settings": {"flaresolverr_url": ""}}) is pool.refresh_session_token

    assert pool.update_pool_settings(state_dir, {"flaresolverr_url": ""})["settings"]["flaresolverr_url"] == ""


def test_browser_cloudflare_challenge_retries_through_flaresolverr_and_tolerates_cf_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    acc = pool.upsert_account(
        state_dir, {"label": "FS Slot", "browser": "api", "auth_browser": "builtin", "room_id": "room_fs"}
    )["account"]
    _create_logged_in_profile(Path(acc["profile_dir"]))

    monkeypatch.setattr(pool, "_resolve_browser_executable", lambda cands, b: "/usr/bin/fake-firefox-esr")
    monkeypatch.setattr(pool, "_pick_free_loopback_port", lambda: 45401)
    monkeypatch.setattr(pool, "_wait_for_debug_port", lambda port, timeout, proc=None: True)
    monkeypatch.setattr(pool, "_apply_window_state", lambda a, s, **kw: {"ok": True})
    monkeypatch.setattr(pool.subprocess, "Popen", lambda argv, **kw: _FakeProc(pid=46001))
    monkeypatch.setattr(
        pool,
        "_bidi_extract_chatgpt_session",
        lambda port, **kw: {"ok": False, "error_code": "CLOUDFLARE_CHALLENGE", "error": "CF"},
    )
    monkeypatch.setattr(
        pool, "_read_chatgpt_cookies_from_firefox_profile", lambda d: "__Secure-next-auth.session-token=prof"
    )
    tok = _make_jwt({"exp": _future_exp(48), "email": "fs@example.com"})
    solver_calls: list[dict[str, Any]] = []

    def _fake_refresh(cookies: str, **kw: Any) -> dict[str, Any]:
        solver_calls.append({"cookies": cookies, **kw})
        return {
            "access_token": tok,
            "cookies": cookies + "; oai-did=from-solver",
            "email": "fs@example.com",
            "expires_at": datetime.fromtimestamp(_future_exp(48), tz=timezone.utc).isoformat(),
        }

    monkeypatch.setattr(pool, "refresh_session_token", _fake_refresh)

    # Without a configured solver the challenge is reported as before.
    res_plain = pool.extract_account_api_token_via_browser(state_dir, acc["id"])
    assert res_plain["error_code"] == "CLOUDFLARE_CHALLENGE"
    assert solver_calls == []

    # With a solver, the profile cookies go through FlareSolverr; a Cloudflare 403 on the
    # list_dots probe no longer throws the fresh token away.
    pool.update_pool_settings(state_dir, {"flaresolverr_url": "http://127.0.0.1:8191"})
    monkeypatch.setattr(
        pool,
        "list_dots",
        lambda token, acct_id=None, **kw: (_ for _ in ()).throw(
            DotApiError("CF 403", code="CF_CHALLENGE", status=403)
        ),
    )
    res = pool.extract_account_api_token_via_browser(state_dir, acc["id"])
    assert res["ok"] is True, res
    assert solver_calls[-1]["solver_url"] == "http://127.0.0.1:8191"
    assert solver_calls[-1]["force_refresh"] is True
    assert "session-token=prof" in solver_calls[-1]["cookies"]
    auth = pool.get_account_runtime_auth(state_dir, acc["id"])
    assert auth["access_token"] == tok
    assert "oai-did=from-solver" in auth["cookies"]
