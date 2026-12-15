"""Tests for DotWeb2PC account pool session persistence, graceful stop, and on-demand restore."""
from __future__ import annotations

import json
from pathlib import Path
import signal
import threading
from types import SimpleNamespace

import pytest

from cosmos_mcp.core import dot_account_pool as dap
from cosmos_mcp.core.dot_account_pool import (
    _FIREFOX_PERSISTENCE_PREFS,
    _argv_matches_profile,
    _seed_firefox_profile,
    get_pool_status,
    launch_account_browser,
    resolve_active_account,
    restore_active_browser,
    stop_account_browser,
    update_pool_settings,
    upsert_account,
)


@pytest.fixture(autouse=True)
def _host_independent_env(monkeypatch: pytest.MonkeyPatch):
    """Keep tests isolated from host snap Firefox, VM DMI, live ports, and real builtin browser."""
    from cosmos_mcp.core import builtin_browser as bb

    monkeypatch.setattr(dap, "_snap_firefox_common_dir", lambda: None)
    monkeypatch.setattr(dap, "_running_in_vm", lambda: False)
    monkeypatch.setattr(dap, "_debug_port_in_use", lambda port: False)
    monkeypatch.setattr(bb, "get_builtin_executable", lambda state_dir=None: None)


def test_firefox_user_js_persistence_prefs_new_upgrade_and_idempotent(tmp_path: Path) -> None:
    # 1. Brand-new profile receives all persistence & crash-recovery prefs.
    new_prof = tmp_path / "new_prof"
    new_prof.mkdir()
    assert _seed_firefox_profile(new_prof) is True
    text = (new_prof / "user.js").read_text(encoding="utf-8")
    for key, val in _FIREFOX_PERSISTENCE_PREFS:
        assert f'user_pref("{key}", {val});' in text
    assert 'user_pref("toolkit.startup.max_resumed_crashes", -1);' in text
    assert 'user_pref("privacy.sanitize.sanitizeOnShutdown", false);' in text
    assert 'user_pref("privacy.clearOnShutdown_v2.cookiesAndStorage", false);' in text

    # Re-running on the same profile is strictly idempotent (no duplicate lines).
    assert _seed_firefox_profile(new_prof) is False
    assert (new_prof / "user.js").read_text(encoding="utf-8") == text

    # 2. Existing DotWeb2PC-generated user.js gets missing persistence prefs appended,
    #    while respecting keys explicitly customized in prefs.js (double or single quotes).
    old_managed = tmp_path / "old_managed"
    old_managed.mkdir()
    (old_managed / "user.js").write_text(
        '// Written by DotWeb2PC for a new account-pool profile. Delete this file to undo.\n'
        'user_pref("browser.startup.page", 3);\n',
        encoding="utf-8",
    )
    (old_managed / "prefs.js").write_text(
        '// User customized pref\n'
        'user_pref("privacy.clearOnShutdown.cache", true);\n'
        "user_pref('privacy.clearOnShutdown.sessions', true);\n",
        encoding="utf-8",
    )
    assert _seed_firefox_profile(old_managed) is True
    upgraded = (old_managed / "user.js").read_text(encoding="utf-8")
    assert 'user_pref("privacy.sanitize.sanitizeOnShutdown", false);' in upgraded
    assert 'user_pref("privacy.clearOnShutdown_v2.cookiesAndStorage", false);' in upgraded
    assert 'user_pref("toolkit.startup.max_resumed_crashes", -1);' in upgraded
    assert 'user_pref("browser.sessionstore.max_resumed_crashes", -1);' in upgraded
    # Must NOT override keys explicitly customized in prefs.js (double or single quoted).
    assert 'privacy.clearOnShutdown.cache' not in upgraded
    assert 'privacy.clearOnShutdown.sessions' not in upgraded
    # Second pass is idempotent.
    assert _seed_firefox_profile(old_managed) is False

    # 3. Hand-authored user.js (no DotWeb2PC header) is never touched.
    manual_prof = tmp_path / "manual_prof"
    manual_prof.mkdir()
    manual_content = '// My custom Firefox settings\nuser_pref("browser.startup.page", 1);\n'
    (manual_prof / "user.js").write_text(manual_content, encoding="utf-8")
    assert _seed_firefox_profile(manual_prof) is False
    assert (manual_prof / "user.js").read_text(encoding="utf-8") == manual_content

    # 4. Pre-existing profile with only prefs.js does not get a new user.js created.
    prefs_only = tmp_path / "prefs_only"
    prefs_only.mkdir()
    (prefs_only / "prefs.js").write_text('// existing\n', encoding="utf-8")
    assert _seed_firefox_profile(prefs_only) is False
    assert not (prefs_only / "user.js").exists()


def test_readonly_session_persistence_detection_all_browsers(tmp_path: Path) -> None:
    ff_empty = tmp_path / "ff_empty"
    ff_empty.mkdir()
    (ff_empty / "cookies.sqlite").write_bytes(b"")  # 0 bytes -> not logged in

    ff_saved = tmp_path / "ff_saved"
    ff_saved.mkdir()
    (ff_saved / "cookies.sqlite").write_bytes(b"SQLite placeholder bytes")

    builtin_wal = tmp_path / "builtin_wal"
    builtin_wal.mkdir()
    (builtin_wal / "cookies.sqlite-wal").write_bytes(b"wal bytes")

    chrome_saved = tmp_path / "chrome_saved"
    (chrome_saved / "Default" / "Network").mkdir(parents=True)
    (chrome_saved / "Default" / "Network" / "Cookies").write_bytes(b"chrome cookie db")

    edge_empty = tmp_path / "edge_empty"
    (edge_empty / "Default").mkdir(parents=True)
    (edge_empty / "Default" / "Cookies").write_bytes(b"")

    a_ff_saved = upsert_account(
        tmp_path,
        {"label": "FF 已登录", "browser": "firefox", "profile_dir": str(ff_saved)},
    )["account"]
    a_ff_empty = upsert_account(
        tmp_path,
        {"label": "FF 未登录", "browser": "firefox", "profile_dir": str(ff_empty)},
    )["account"]
    a_builtin = upsert_account(
        tmp_path,
        {"label": "内置 WAL", "browser": "builtin", "profile_dir": str(builtin_wal)},
    )["account"]
    a_chrome = upsert_account(
        tmp_path,
        {"label": "Chrome 已登录", "browser": "chrome", "profile_dir": str(chrome_saved)},
    )["account"]
    a_edge = upsert_account(
        tmp_path,
        {"label": "Edge 未登录", "browser": "edge", "profile_dir": str(edge_empty)},
    )["account"]
    a_safari = upsert_account(
        tmp_path,
        {"label": "Safari 号", "browser": "safari", "safari_profile": "主账号"},
    )["account"]

    assert a_ff_saved["session_persisted"] is True
    assert a_ff_saved["session_state"] == "saved"
    assert a_ff_empty["session_persisted"] is False
    assert a_ff_empty["session_state"] == "not_logged_in"
    assert a_builtin["session_persisted"] is True
    assert a_builtin["session_state"] == "saved"
    assert a_chrome["session_persisted"] is True
    assert a_chrome["session_state"] == "saved"
    assert a_edge["session_persisted"] is False
    assert a_edge["session_state"] == "not_logged_in"
    assert a_safari["session_persisted"] is False
    assert a_safari["session_state"] == "managed_by_safari"

    # Backward-compatible runtime fields still present.
    assert "window_running" in a_ff_saved
    assert "automation_ready" in a_ff_saved

    # Pool status includes persistence_summary and active account has session fields.
    status = get_pool_status(tmp_path)
    assert status["persistence_summary"] == {
        "total": 6,
        "saved": 3,
        "not_logged_in": 2,
        "managed_by_safari": 1,
        "running": 0,
        "automation_ready": 0,
    }
    active = resolve_active_account(tmp_path)
    assert active is not None
    assert active["session_persisted"] is True
    assert active["session_state"] == "saved"

    # Computed session fields must NOT be persisted into dot_account_pool.json.
    raw = json.loads((tmp_path / "dot_account_pool.json").read_text(encoding="utf-8"))
    for stored in raw["accounts"]:
        assert "session_persisted" not in stored
        assert "session_state" not in stored


def test_firefox_storage_default_only_matches_chatgpt_origin(tmp_path: Path) -> None:
    ff_ext_only = tmp_path / "ff_ext_only"
    (ff_ext_only / "storage" / "default" / "moz-extension+++abc123").mkdir(parents=True)

    ff_chatgpt_origin = tmp_path / "ff_chatgpt_origin"
    (ff_chatgpt_origin / "storage" / "default" / "https+++chatgpt.com").mkdir(parents=True)

    a_ext = upsert_account(
        tmp_path,
        {"label": "仅扩展目录", "browser": "firefox", "profile_dir": str(ff_ext_only)},
    )["account"]
    a_origin = upsert_account(
        tmp_path,
        {"label": "ChatGPT Origin", "browser": "builtin", "profile_dir": str(ff_chatgpt_origin)},
    )["account"]

    assert a_ext["session_persisted"] is False
    assert a_ext["session_state"] == "not_logged_in"
    assert a_origin["session_persisted"] is True
    assert a_origin["session_state"] == "saved"


def test_argv_matches_profile_exact_matching(tmp_path: Path) -> None:
    cands = {"/tmp/dot_profiles/acc_1"}
    assert _argv_matches_profile(["firefox", "-no-remote", "-profile", "/tmp/dot_profiles/acc_1"], cands, "firefox")
    assert _argv_matches_profile(["firefox-esr", "--profile=/tmp/dot_profiles//acc_1///"], cands, "builtin")
    assert _argv_matches_profile(["/usr/lib/firefox/firefox-bin", "-profile", "/tmp/dot_profiles/acc_1"], cands, "firefox")
    # Must NOT match prefix of another slot!
    assert not _argv_matches_profile(["firefox", "-profile", "/tmp/dot_profiles/acc_10"], cands, "firefox")
    assert _argv_matches_profile(["chrome", "--user-data-dir=/tmp/dot_profiles/acc_1"], cands, "chrome")
    assert _argv_matches_profile(["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "--user-data-dir=/tmp/dot_profiles/acc_1"], cands, "chrome")
    assert _argv_matches_profile(["msedge", "--user-data-dir", "/tmp/dot_profiles/acc_1"], cands, "edge")
    assert not _argv_matches_profile(["chrome", "--user-data-dir=/tmp/dot_profiles/acc_12"], cands, "chrome")

    # Non-browser processes must NEVER be matched even if they pass --profile / --user-data-dir.
    assert not _argv_matches_profile(["python3", "script.py", "--profile", "/tmp/dot_profiles/acc_1"], cands, "firefox")
    assert not _argv_matches_profile(["/usr/bin/python3", "script.py", "--profile=/tmp/dot_profiles/acc_1"], cands, "builtin")
    assert not _argv_matches_profile(["python3", "script.py", "--user-data-dir=/tmp/dot_profiles/acc_1"], cands, "chrome")
    # Cross-browser mismatch must not match.
    assert not _argv_matches_profile(["chrome", "-profile", "/tmp/dot_profiles/acc_1"], cands, "firefox")
    # Linux /proc/<pid>/comm fallback works when argv[0] is a wrapper name.
    assert _argv_matches_profile(["wrapper", "-profile", "/tmp/dot_profiles/acc_1"], cands, "firefox", comm="firefox-esr")

    # Symlink path normalization via os.path.realpath.
    real_prof = tmp_path / "real_prof"
    real_prof.mkdir()
    link_prof = tmp_path / "link_prof"
    link_prof.symlink_to(real_prof)
    assert _argv_matches_profile(["firefox", "-profile", str(link_prof)], {str(real_prof)}, "firefox")
    assert _argv_matches_profile(["firefox", "-profile", str(real_prof)], {str(link_prof)}, "firefox")


def test_stop_account_browser_graceful_and_timeout_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prof = tmp_path / "prof_stop"
    prof.mkdir()
    (prof / "cookies.sqlite").write_bytes(b"cookie-data")
    acc = upsert_account(
        tmp_path,
        {"label": "优雅退出号", "browser": "firefox", "profile_dir": str(prof)},
    )["account"]

    # 1. Graceful SIGTERM shutdown: process exits and lock releases.
    sent_signals: list[tuple[int, int]] = []
    alive = {7777}
    lock_held = {"value": True}

    def _fake_kill(pid: int, sig: int) -> None:
        sent_signals.append((pid, sig))
        if sig == signal.SIGTERM:
            alive.discard(pid)
            lock_held["value"] = False

    monkeypatch.setattr(dap, "_find_profile_pids", lambda p, browser="firefox": [7777])
    monkeypatch.setattr(dap.os, "kill", _fake_kill)
    monkeypatch.setattr(dap, "_pid_alive", lambda pid: pid in alive)
    monkeypatch.setattr(dap, "_profile_in_use", lambda p, browser="firefox": lock_held["value"])

    res = stop_account_browser(tmp_path, acc["id"], timeout=1.0)
    assert res["ok"] is True
    assert res["stopped"] is True
    assert res["graceful"] is True
    assert res["terminated_pids"] == [7777]
    assert res["forced_pids"] == []
    assert res["lock_released"] is True
    assert res["session_persisted"] is True
    assert sent_signals == [(7777, signal.SIGTERM)]

    # 2. Stubborn process with force=False: sends SIGTERM only, does NOT SIGKILL.
    sent_signals.clear()
    alive_stubborn = {8888}

    force_signal = getattr(signal, "SIGKILL", signal.SIGTERM)

    def _stubborn_kill(pid: int, sig: int) -> None:
        sent_signals.append((pid, sig))
        if len(sent_signals) == 2 and sig == force_signal:
            alive_stubborn.discard(pid)

    monkeypatch.setattr(dap, "_find_profile_pids", lambda p, browser="firefox": [8888])
    monkeypatch.setattr(dap.os, "kill", _stubborn_kill)
    monkeypatch.setattr(dap, "_pid_alive", lambda pid: pid in alive_stubborn)
    monkeypatch.setattr(dap, "_profile_in_use", lambda p, browser="firefox": pid_still_alive(alive_stubborn))

    def pid_still_alive(s: set[int]) -> bool:
        return bool(s)

    res_no_force = stop_account_browser(tmp_path, acc["id"], timeout=0.15, force=False)
    assert res_no_force["ok"] is True
    assert res_no_force["stopped"] is False
    assert res_no_force["graceful"] is False
    assert res_no_force["forced_pids"] == []
    assert res_no_force["remaining_pids"] == [8888]
    assert sent_signals == [(8888, signal.SIGTERM)]

    # 3. The force phase uses SIGTERM again when SIGKILL is unavailable.
    sent_signals.clear()
    res_force = stop_account_browser(tmp_path, acc["id"], timeout=0.15, force=True)
    assert res_force["ok"] is True
    assert res_force["stopped"] is True
    assert res_force["graceful"] is False
    assert res_force["forced_pids"] == [8888]
    assert sent_signals == [(8888, signal.SIGTERM), (8888, force_signal)]

    # 4. Not running returns was_running=False.
    monkeypatch.setattr(dap, "_find_profile_pids", lambda p, browser="firefox": [])
    monkeypatch.setattr(dap, "_profile_in_use", lambda p, browser="firefox": False)
    res_idle = stop_account_browser(tmp_path, acc["id"])
    assert res_idle["ok"] is True
    assert res_idle["stopped"] is False
    assert res_idle["was_running"] is False

    # 5. Safari slot never signals any process.
    acc_safari = upsert_account(
        tmp_path,
        {"label": "Safari 槽位", "browser": "safari", "safari_profile": "工作"},
    )["account"]
    res_safari = stop_account_browser(tmp_path, acc_safari["id"])
    assert res_safari["ok"] is True
    assert res_safari["stopped"] is False


def test_restore_active_browser_saved_vs_not_logged_in_vs_running_and_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Default setting auto_launch_active_on_start is False.
    initial = get_pool_status(tmp_path)
    assert initial["settings"]["auto_launch_active_on_start"] is False

    # only_if_enabled=True skips when setting is False.
    skipped = restore_active_browser(tmp_path, only_if_enabled=True)
    assert skipped["ok"] is True
    assert skipped["skipped"] is True
    assert skipped["launched"] is False

    # Update setting to True; non-bool rejected.
    with pytest.raises(ValueError, match="auto_launch_active_on_start"):
        update_pool_settings(tmp_path, {"auto_launch_active_on_start": "yes"})
    updated = update_pool_settings(tmp_path, {"auto_launch_active_on_start": True})
    assert updated["settings"]["auto_launch_active_on_start"] is True

    # Create active slot WITHOUT saved session -> restore must return needs_login=True and NOT launch.
    prof_empty = tmp_path / "prof_empty"
    prof_empty.mkdir()
    acc_empty = upsert_account(
        tmp_path,
        {"label": "未登录活跃号", "browser": "firefox", "profile_dir": str(prof_empty)},
    )["account"]

    popen_calls: list[list[str]] = []

    class _FakeProc:
        pid = 91919

    def _fake_popen(argv, **kwargs):
        popen_calls.append(list(argv))
        return _FakeProc()

    monkeypatch.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")
    monkeypatch.setattr(dap.subprocess, "Popen", _fake_popen)

    res_need_login = restore_active_browser(tmp_path)
    assert res_need_login["ok"] is True
    assert res_need_login["restored"] is False
    assert res_need_login["launched"] is False
    assert res_need_login["needs_login"] is True
    assert res_need_login["account_id"] == acc_empty["id"]
    assert popen_calls == []

    # Save cookie file into the profile -> restore now launches in automation mode!
    (prof_empty / "cookies.sqlite").write_bytes(b"persisted-cookies")
    res_restored = restore_active_browser(tmp_path)
    assert res_restored["ok"] is True
    assert res_restored["restored"] is True
    assert res_restored["launched"] is True
    assert res_restored["needs_login"] is False
    assert res_restored["mode"] == "automation"
    assert res_restored["pid"] == 91919
    assert len(popen_calls) == 1
    assert "--remote-debugging-port" in popen_calls[0]
    assert str(acc_empty["debug_port"]) in popen_calls[0]

    # When already running, restore does not spawn a second window.
    monkeypatch.setattr(dap, "_debug_port_in_use", lambda port: True)
    res_running = restore_active_browser(tmp_path)
    assert res_running["ok"] is True
    assert res_running["restored"] is False
    assert res_running["launched"] is False
    assert res_running["already_running"] is True
    assert len(popen_calls) == 1


def test_restore_active_browser_promotes_highest_priority_persisted_ready_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p_unlogged = tmp_path / "p_unlogged"
    p_unlogged.mkdir()
    p_saved = tmp_path / "p_saved"
    p_saved.mkdir()
    (p_saved / "cookies.sqlite").write_bytes(b"cookie-bytes")

    # No active slot: high-priority slot is unlogged, lower-priority slot has saved session.
    upsert_account(
        tmp_path,
        {"label": "高优未登录", "browser": "firefox", "profile_dir": str(p_unlogged), "priority": 1, "status": "ready"},
    )
    a_saved = upsert_account(
        tmp_path,
        {"label": "次优已登录", "browser": "firefox", "profile_dir": str(p_saved), "priority": 5, "status": "ready"},
    )["account"]

    class _FakeProc:
        pid = 24680

    monkeypatch.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")
    monkeypatch.setattr(dap.subprocess, "Popen", lambda argv, **kw: _FakeProc())

    res = restore_active_browser(tmp_path)
    assert res["ok"] is True
    assert res["restored"] is True
    assert res["launched"] is True
    assert res["account_id"] == a_saved["id"]
    active = resolve_active_account(tmp_path)
    assert active is not None and active["id"] == a_saved["id"]


def test_studio_http_stop_and_restore_active_routes_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.testclient import TestClient
    from cosmos_mcp.core.config import ensure_initialized
    from cosmos_mcp.launcher.app import create_standalone_app

    st_dir = tmp_path / "state_http"
    ws_dir = tmp_path / "ws_http"
    ws_dir.mkdir(parents=True, exist_ok=True)
    init_info = ensure_initialized(st_dir, public_url="", workspace_roots=[str(ws_dir)])
    port = 18949
    app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
    local_token = str(
        init_info.get("local_api_token")
        or json.loads((st_dir / "secrets" / "auth.json").read_text(encoding="utf-8")).get("local_api_token")
        or ""
    )
    assert local_token

    class _FakeProc:
        pid = 60606

    monkeypatch.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")
    monkeypatch.setattr(dap.subprocess, "Popen", lambda argv, **kw: _FakeProc())

    # Non-loopback client must be rejected with 403.
    remote_app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
    with TestClient(remote_app, base_url=f"http://127.0.0.1:{port}", client=("10.0.0.5", 53200)) as remote_client:
        assert remote_client.post("/api/studio/dot-pool/restore-active", json={}).status_code == 403
        assert remote_client.post("/api/studio/dot-pool/accounts/acc_x/stop", json={}).status_code == 403

    with TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53201)) as client:
        # Unauthenticated requests rejected with 403.
        assert client.post("/api/studio/dot-pool/restore-active", json={}).status_code == 403
        assert client.post("/api/studio/dot-pool/accounts/acc_x/stop", json={}).status_code == 403

        csrf = client.get("/api/studio/state").json()["csrf_token"]
        csrf_headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}
        bearer_headers = {"Authorization": f"Bearer {local_token}"}

        # Create a persisted Firefox slot.
        prof = tmp_path / "http_saved_prof"
        prof.mkdir()
        (prof / "cookies.sqlite").write_bytes(b"saved-session")
        created = client.post(
            "/api/studio/dot-pool/accounts",
            headers=csrf_headers,
            json={"label": "HTTP 恢复号", "browser": "firefox", "profile_dir": str(prof)},
        )
        assert created.status_code == 200
        acc = created.json()["account"]
        assert acc["session_persisted"] is True
        assert acc["session_state"] == "saved"
        assert created.json()["pool"]["persistence_summary"]["saved"] == 1

        # Update auto_launch_active_on_start via settings route.
        s_resp = client.post(
            "/api/studio/dot-pool/settings",
            headers=csrf_headers,
            json={"auto_launch_active_on_start": True},
        )
        assert s_resp.status_code == 200
        assert s_resp.json()["settings"]["auto_launch_active_on_start"] is True

        # restore-active via CSRF launches automation window.
        r_resp = client.post(
            "/api/studio/dot-pool/restore-active",
            headers=csrf_headers,
            json={},
        )
        assert r_resp.status_code == 200
        r_body = r_resp.json()
        assert r_body["ok"] is True
        assert r_body["restored"] is True
        assert r_body["launched"] is True
        assert r_body["pid"] == 60606

        # Invalid non-bool only_if_enabled returns 400.
        bad_restore = client.post(
            "/api/studio/dot-pool/restore-active",
            headers=csrf_headers,
            json={"only_if_enabled": "true"},
        )
        assert bad_restore.status_code == 400

        # stop missing account returns 404.
        missing_stop = client.post(
            "/api/studio/dot-pool/accounts/no_such_slot/stop",
            headers=bearer_headers,
            json={},
        )
        assert missing_stop.status_code == 404

        # stop existing account via Bearer token succeeds.
        monkeypatch.setattr(dap, "_find_profile_pids", lambda p, browser="firefox": [])
        stop_resp = client.post(
            f"/api/studio/dot-pool/accounts/{acc['id']}/stop",
            headers=bearer_headers,
            json={"timeout": 2.0},
        )
        assert stop_resp.status_code == 200
        assert stop_resp.json()["ok"] is True
        assert stop_resp.json()["account_id"] == acc["id"]

        # P2-4: Empty body (no Content-Type / no JSON body) is accepted for stop and restore-active.
        empty_stop = client.post(
            f"/api/studio/dot-pool/accounts/{acc['id']}/stop",
            headers=bearer_headers,
        )
        assert empty_stop.status_code == 200
        assert empty_stop.json()["ok"] is True

        empty_restore = client.post(
            "/api/studio/dot-pool/restore-active",
            headers=bearer_headers,
        )
        assert empty_restore.status_code == 200
        assert empty_restore.json()["ok"] is True

        # Non-empty invalid JSON or non-object JSON is still rejected with 400.
        bad_json_stop = client.post(
            f"/api/studio/dot-pool/accounts/{acc['id']}/stop",
            headers={**bearer_headers, "Content-Type": "application/json"},
            content=b"{not-json",
        )
        assert bad_json_stop.status_code == 400
        list_json_restore = client.post(
            "/api/studio/dot-pool/restore-active",
            headers=bearer_headers,
            json=[1, 2],
        )
        assert list_json_restore.status_code == 400


def test_pid_alive_linux_zombie_and_stop_graceful_and_lock_inconsistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_proc = tmp_path / "fake_proc"
    (fake_proc / "1001").mkdir(parents=True)
    (fake_proc / "1001" / "status").write_text("Name:\tfirefox\nState:\tS (sleeping)\n", encoding="utf-8")
    (fake_proc / "1002").mkdir(parents=True)
    (fake_proc / "1002" / "status").write_text("Name:\tfirefox\nState:\tZ (zombie)\n", encoding="utf-8")
    (fake_proc / "1003").mkdir(parents=True)
    (fake_proc / "1003" / "status").write_text("Name:\tfirefox\nState:\tX (dead)\n", encoding="utf-8")

    monkeypatch.setattr(dap, "_PROC_ROOT", fake_proc)
    monkeypatch.setattr(dap, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(dap.os, "kill", lambda pid, sig: None)

    assert dap._pid_alive(1001) is True
    assert dap._pid_alive(1002) is False
    assert dap._pid_alive(1003) is False

    # stop_account_browser: SIGTERM turns process into Z (zombie) and releases lock -> stopped=True, graceful=True.
    prof = tmp_path / "prof_zombie"
    prof.mkdir()
    (prof / "cookies.sqlite").write_bytes(b"cookie-data")
    acc = upsert_account(
        tmp_path,
        {"label": "僵尸回收号", "browser": "firefox", "profile_dir": str(prof)},
    )["account"]

    lock_held = {"value": True}
    reaped_calls: list[tuple[int, int]] = []

    def _zombie_kill(pid: int, sig: int) -> None:
        if sig == signal.SIGTERM and pid == 1001:
            (fake_proc / "1001" / "status").write_text("Name:\tfirefox\nState:\tZ (zombie)\n", encoding="utf-8")
            lock_held["value"] = False

    def _fake_waitpid(pid: int, flags: int):
        reaped_calls.append((pid, flags))
        raise ChildProcessError("not a child")

    monkeypatch.setattr(dap, "_find_profile_pids", lambda p, browser="firefox": [1001])
    monkeypatch.setattr(dap.os, "kill", _zombie_kill)
    if hasattr(dap.os, "waitpid"):
        monkeypatch.setattr(dap.os, "waitpid", _fake_waitpid)
    monkeypatch.setattr(dap, "_profile_in_use", lambda p, browser="firefox": lock_held["value"])

    res = stop_account_browser(tmp_path, acc["id"], timeout=1.0)
    assert res["ok"] is True
    assert res["stopped"] is True
    assert res["graceful"] is True
    assert res["forced_pids"] == []
    if hasattr(dap.os, "waitpid") and hasattr(dap.os, "WNOHANG"):
        assert (1001, dap.os.WNOHANG) in reaped_calls
    else:
        assert not reaped_calls

    # P2-2: If process exited (remaining == []) but lock is still held, stopped=False => graceful must be False.
    monkeypatch.setattr(dap, "_profile_in_use", lambda p, browser="firefox": True)
    res_locked = stop_account_browser(tmp_path, acc["id"], timeout=0.12, force=False)
    assert res_locked["ok"] is True
    assert res_locked["stopped"] is False
    assert res_locked["graceful"] is False


def test_standalone_app_lifespan_triggers_dot_pool_startup_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.testclient import TestClient
    from cosmos_mcp.core.config import ensure_initialized
    from cosmos_mcp.launcher.app import create_standalone_app

    st_dir = tmp_path / "state_lifespan"
    ws_dir = tmp_path / "ws_lifespan"
    ws_dir.mkdir(parents=True, exist_ok=True)
    ensure_initialized(st_dir, public_url="", workspace_roots=[str(ws_dir)])
    port = 18951

    # 1. Verify lifespan invokes restore_active_browser(state_root, only_if_enabled=True) in background.
    called = threading.Event()
    recorded: list[tuple[Path, bool]] = []

    def _mock_restore(sd, *, only_if_enabled=False, **kwargs):
        recorded.append((Path(sd).resolve(), bool(only_if_enabled)))
        called.set()
        return {"ok": True, "skipped": True, "restored": False, "launched": False}

    monkeypatch.setattr(dap, "restore_active_browser", _mock_restore)
    app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
    with TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53210)) as client:
        assert called.wait(timeout=3.0), "lifespan startup hook did not call restore_active_browser"
        assert recorded == [(st_dir.resolve(), True)]
        assert client.get("/api/studio/state").status_code == 200

    # 2. Exceptions in startup restore must never block server startup.
    failed_called = threading.Event()

    def _failing_restore(sd, *, only_if_enabled=False, **kwargs):
        failed_called.set()
        raise RuntimeError("simulated startup restore failure")

    monkeypatch.setattr(dap, "restore_active_browser", _failing_restore)
    app_err = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
    with TestClient(app_err, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53211)) as client_err:
        assert failed_called.wait(timeout=3.0)
        assert client_err.get("/api/studio/state").status_code == 200


def test_dot_pool_ui_session_persistence_and_bb_race_fixes() -> None:
    js_path = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/studio/static/dot-pool-ui.js"
    src = js_path.read_text(encoding="utf-8")

    # Slot-level session_state labels.
    assert 'saved: { label: "已保存登录态"' in src
    assert 'not_logged_in: { label: "未登录"' in src
    assert 'managed_by_safari: { label: "Safari 托管"' in src

    # Slot-level graceful stop button & route.
    assert 'dot-pool-btn-stop' in src
    assert '}, "关闭窗口")' in src
    assert '"/accounts/" + encodeURIComponent(acc.id) + "/stop"' in src

    # Pool-level persistence summary & one-click restore active window.
    assert 'dot-pool-saved-badge' in src
    assert 'data.persistence_summary' in src
    assert 'dot-pool-restore-active-btn' in src
    assert '"恢复活跃窗口"' in src
    assert 'apiRequest("POST", "/restore-active", {})' in src
    assert 'res.needs_login' in src
    assert 'res.already_running' in src

    # Settings toggle for auto_launch_active_on_start.
    assert 'dot-pool-auto-restore' in src
    assert '"服务启动时自动恢复活跃窗口"' in src
    assert 'auto_launch_active_on_start' in src

    # Task 2 P2 fixes: bbReqSeq guards on check-update, uninstall, and active-job resync on install.
    check_block = src.split('bbCheckUpdateBtn.addEventListener("click"', 1)[1].split('bbUninstallBtn.addEventListener("click"', 1)[0]
    assert 'const seq = ++bbReqSeq;' in check_block
    assert 'if (seq !== bbReqSeq) return;' in check_block

    uninstall_block = src.split('bbUninstallBtn.addEventListener("click"', 1)[1].split('async function loadPool', 1)[0]
    assert 'const seq = ++bbReqSeq;' in uninstall_block
    assert 'if (seq !== bbReqSeq) return;' in uninstall_block

    install_block = src.split('bbInstallBtn.addEventListener("click"', 1)[1].split('bbCheckUpdateBtn.addEventListener("click"', 1)[0]
    assert 'if (seq !== bbReqSeq)' in install_block
    assert 'if (isBbJobActive(nextJob))' in install_block
    assert 'await loadBuiltinBrowser(true);' in install_block


def test_dot_pool_ui_session_persistence_e2e_headless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from _studio_driver import LiveStudioServer, StudioPageDriver
    from cosmos_mcp.packs.browser import find_system_chromium_binary

    browser_exe = os.environ.get("COSMOS_BROWSER_PATH") or find_system_chromium_binary()
    if not browser_exe or not Path(browser_exe).is_file():
        pytest.skip("No local Chromium binary available for headless Studio UI verification")

    state_dir = tmp_path / "studio_state_persist"
    ws_dir = tmp_path / "studio_ws_persist"
    prof_dir = tmp_path / "cdp_profile_persist"
    fake_home = tmp_path / "fake_home_persist"
    for d in (state_dir, ws_dir, fake_home):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))

    # Create 3 slots: active not_logged_in, ready saved (simulated running), and Safari.
    p_unlogged = tmp_path / "slot_unlogged"
    p_unlogged.mkdir()
    p_saved = tmp_path / "slot_saved"
    p_saved.mkdir()
    (p_saved / "cookies.sqlite").write_bytes(b"persisted-cookie-db")

    live_port = 19431
    unused_port = 19432
    monkeypatch.setattr(dap, "_debug_port_in_use", lambda port: int(port) == live_port)

    upsert_account(
        state_dir,
        {
            "label": "活跃未登录号",
            "browser": "firefox",
            "profile_dir": str(p_unlogged),
            "debug_port": unused_port,
            "status": "active",
        },
    )
    acc_saved = upsert_account(
        state_dir,
        {
            "label": "已保存运行号",
            "browser": "firefox",
            "profile_dir": str(p_saved),
            "debug_port": live_port,
            "status": "ready",
        },
    )["account"]
    upsert_account(
        state_dir,
        {
            "label": "Safari 托管号",
            "browser": "safari",
            "safari_profile": "主描述文件",
            "status": "ready",
        },
    )

    with LiveStudioServer(state_dir, ws_dir, tunnel_mode="local") as srv:
        with StudioPageDriver(prof_dir, browser_exe=browser_exe) as page:
            page.set_viewport(1440, 900)
            page.goto(f"{srv.base_url}/studio")

            page.wait_until(
                """() => {
                    const badge = document.getElementById('dot-pool-saved-badge');
                    return Boolean(badge && badge.textContent === '已保存登录态 1/3');
                }""",
                timeout_sec=10.0,
                description="pool persistence summary badge showing 1/3",
            )

            saved_id_js = json.dumps(acc_saved["id"])
            snapshot = page.evaluate(
                f"""() => {{
                    const savedId = {saved_id_js};
                    const tags = Array.from(document.querySelectorAll('.dot-pool-session-tag')).map(n => n.textContent);
                    const savedRow = document.querySelector(`[data-account-id="${{savedId}}"]`);
                    const stopBtn = savedRow ? savedRow.querySelector('.dot-pool-btn-stop') : null;
                    const allStopBtns = document.querySelectorAll('.dot-pool-btn-stop').length;
                    const autoRestore = document.getElementById('dot-pool-auto-restore');
                    const restoreBtn = document.getElementById('dot-pool-restore-active-btn');
                    return {{
                        tags,
                        hasStopOnSaved: Boolean(stopBtn && stopBtn.textContent === '关闭窗口'),
                        allStopBtns,
                        autoRestoreChecked: Boolean(autoRestore && autoRestore.checked),
                        restoreBtnText: restoreBtn ? restoreBtn.textContent : '',
                    }};
                }}"""
            )
            assert set(snapshot["tags"]) == {"已保存登录态", "未登录", "Safari 托管"}
            assert snapshot["hasStopOnSaved"] is True
            assert snapshot["allStopBtns"] == 1
            assert snapshot["autoRestoreChecked"] is False
            assert snapshot["restoreBtnText"] == "恢复活跃窗口"

            # Toggle auto_launch_active_on_start switch and confirm backend persistence.
            page.evaluate("() => { document.getElementById('dot-pool-auto-restore').click(); }")
            page.wait_until(
                """() => {
                    const toast = document.getElementById('toast-banner');
                    return Boolean(toast && toast.textContent.includes('自动恢复活跃窗口'));
                }""",
                timeout_sec=6.0,
                description="auto-restore switch saved toast",
            )
            assert get_pool_status(state_dir)["settings"]["auto_launch_active_on_start"] is True

            # Click restore-active when active slot is not_logged_in -> toast asks to login first.
            page.evaluate("() => { document.getElementById('dot-pool-restore-active-btn').click(); }")
            page.wait_until(
                """() => {
                    const toast = document.getElementById('toast-banner');
                    return Boolean(toast && toast.textContent.includes('登录'));
                }""",
                timeout_sec=6.0,
                description="restore-active needs_login toast",
            )

            # Click graceful stop button on the running slot -> invokes /stop cleanly.
            page.evaluate(
                f"""() => {{
                    const row = document.querySelector(`[data-account-id="${{{saved_id_js}}}"]`);
                    row.querySelector('.dot-pool-btn-stop').click();
                }}"""
            )
            page.wait_until(
                """() => {
                    const toast = document.getElementById('toast-banner');
                    return Boolean(toast && toast.textContent.includes('已保存运行号'));
                }""",
                timeout_sec=6.0,
                description="graceful stop toast for running slot",
            )

            diag = page.get_runtime_diagnostics()
            assert diag["jsErrors"] == [], diag
