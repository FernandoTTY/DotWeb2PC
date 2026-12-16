"""Regression tests for the unified bundled dotctl.py (v0.9.0 pool + Safari + env overrides)."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import threading

import pytest

from cosmos_mcp.core import dot_agent_plugin as plugin

DOTCTL_PATH = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/bundled/dot_agent/dotctl.py"
OLD_BUNDLED_SHA256 = "83ba6e1ea33d8ac8c1b932d04a2e7b901aff7cf30414e3a7ddc1f980d670a578"


def _load_dotctl(module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, DOTCTL_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeStudioState:
    def __init__(self, token: str = "unified-tok"):
        self.token = token
        self.accounts: list[dict] = []
        self.active_id: str | None = None
        self.requests: list[tuple[str, str, dict | None]] = []
        self.settings: dict = {}
        self.enable_launch: bool = False
        self.enable_window: bool = False

    def active_account(self) -> dict | None:
        if not self.active_id:
            return None
        for acct in self.accounts:
            if acct["id"] == self.active_id:
                return dict(acct)
        return None


@contextlib.contextmanager
def _fake_studio(state: _FakeStudioState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, obj: dict):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth_ok(self) -> bool:
            if self.headers.get("Authorization", "") != f"Bearer {state.token}":
                self._send(401, {"ok": False, "error": "unauthorized"})
                return False
            return True

        def do_GET(self):
            state.requests.append(("GET", self.path, None))
            if not self._auth_ok():
                return
            if self.path == "/api/studio/dot-pool":
                body = {"ok": True, "accounts": state.accounts, "active_account": state.active_account()}
                if state.settings:
                    body["settings"] = dict(state.settings)
                self._send(200, body)
                return
            if self.path == "/api/studio/dot-pool/active":
                self._send(200, {"ok": True, "account": state.active_account()})
                return
            self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            state.requests.append(("POST", self.path, payload))
            if not self._auth_ok():
                return
            if self.path == "/api/studio/dot-pool/activate":
                aid = payload.get("account_id")
                target = next((a for a in state.accounts if a["id"] == aid), None)
                if not target:
                    self._send(404, {"ok": False, "error": "unknown"})
                    return
                for a in state.accounts:
                    if a["status"] == "active":
                        a["status"] = "ready"
                target["status"] = "active"
                state.active_id = aid
                self._send(200, {"ok": True, "active_account": dict(target)})
                return
            if self.path == "/api/studio/dot-pool/report-limit":
                aid = payload.get("account_id") or state.active_id
                for a in state.accounts:
                    if a["id"] == aid:
                        a["status"] = "cooldown"
                nxt = next((a for a in state.accounts if a["id"] != aid and a["status"] in ("ready", "active")), None)
                if nxt:
                    nxt["status"] = "active"
                    state.active_id = nxt["id"]
                    self._send(200, {"ok": True, "switched": True, "active_account": dict(nxt)})
                else:
                    state.active_id = None
                    self._send(200, {"ok": True, "switched": False, "active_account": None})
                return
            if self.path == "/api/studio/dot-pool/launch" and state.enable_launch:
                aid = payload.get("account_id")
                target = next((a for a in state.accounts if a["id"] == aid), None)
                if not target:
                    self._send(404, {"ok": False, "error": "unknown"})
                    return
                target["window_running"] = True
                if payload.get("mode") == "automation":
                    target["automation_ready"] = True
                self._send(200, {"ok": True, "account": dict(target), "window_state": "normal"})
                return
            if (
                state.enable_window
                and self.path.startswith("/api/studio/dot-pool/accounts/")
                and self.path.endswith("/window")
            ):
                self._send(200, {"ok": True, "action": payload.get("action"), "window_state": "minimized"})
                return
            self._send(404, {"ok": False, "error": "not found"})

    class Server(socketserver.TCPServer):
        allow_reuse_address = True

    srv = Server(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_v090_symbols_and_exit_quota_present() -> None:
    mod = _load_dotctl("dotctl_unified_symbols")
    assert mod.VERSION == "0.9.0"
    assert mod.EXIT_QUOTA == 7
    assert mod.exit_for({"status": "quota"}) == 7
    required = [
        "_lookup_studio_account",
        "_lookup_studio_account_id_by_port",
        "_round_prompt_corpus",
        "_studio_api_call",
        "cmd_pool",
        "cmd_read",
        "current_account_id",
        "current_account_label",
        "detect_quota",
        "port_active_path",
        "port_conf_path",
        "port_lock_path",
        "profile_lock_held",
        "quota_notice_line",
        "read_all_active",
        "round_port",
        "same_account_round",
        "SafariAppleScript",
        "make_driver",
        "is_safari_mode",
        "DEFAULT_PROFILE",
    ]
    for name in required:
        assert hasattr(mod, name), f"missing required symbol {name}"


def test_pool_cli_subcommands_and_quota_failover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = _FakeStudioState(token="tok-unified")
    state.accounts = [
        {
            "id": "acc_1",
            "label": "主号",
            "browser": "firefox",
            "profile_dir": str(tmp_path / "p1"),
            "dot_url": "https://chatgpt.com/dots/one",
            "debug_port": 9333,
            "status": "active",
            "window_running": True,
            "automation_ready": True,
        },
        {
            "id": "acc_2",
            "label": "备用号",
            "browser": "builtin",
            "profile_dir": str(tmp_path / "p2"),
            "dot_url": "https://chatgpt.com/dots/two",
            "debug_port": 9334,
            "status": "ready",
            "window_running": False,
            "automation_ready": False,
        },
    ]
    state.active_id = "acc_1"

    with _fake_studio(state) as studio_url:
        # Global flags after subcommands (parents=[global_parent]) and --version.
        p_ver = subprocess.run([sys.executable, str(DOTCTL_PATH), "--version"], capture_output=True, text=True, check=False)
        assert p_ver.returncode == 0
        assert "0.9.0" in p_ver.stdout

        p_list = subprocess.run(
            [sys.executable, str(DOTCTL_PATH), "pool", "--studio-url", studio_url, "--studio-token", "tok-unified"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p_list.returncode == 0, p_list.stderr
        assert "acc_1" in p_list.stdout and "running=automation" in p_list.stdout
        assert "acc_2" in p_list.stdout and "running=no" in p_list.stdout

        p_use = subprocess.run(
            [sys.executable, str(DOTCTL_PATH), "pool", "use", "acc_2", "--studio-url", studio_url, "--studio-token", "tok-unified"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p_use.returncode == 0, p_use.stderr
        assert state.active_id == "acc_2"

        # Top-level report-limit alias also works.
        p_rl = subprocess.run(
            [sys.executable, str(DOTCTL_PATH), "report-limit", "--account", "acc_2", "--studio-url", studio_url, "--studio-token", "tok-unified"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p_rl.returncode == 0, p_rl.stderr
        assert state.active_id == "acc_1"

        # Quota detection + cmd_wait exit 7 + Studio failover.
        mod = _load_dotctl("dotctl_unified_quota")
        for attr, val in {
            "DATA": tmp_path,
            "TASKS": tmp_path / "tasks",
            "CONF": tmp_path / "config.json",
            "LOCK": tmp_path / "dotctl.lock",
            "TASK_LOCK": tmp_path / "tasks.lock",
            "BUSY": tmp_path / "busy.json",
            "ACTIVE": tmp_path / "active.json",
            "CONTEXT_DIR": tmp_path / "ctx",
            "BRIEF_DIR": tmp_path / "briefs",
            "SCRATCH_DIR": tmp_path / "scratch",
        }.items():
            monkeypatch.setattr(mod, attr, val)
        # Re-enable acc_2 as ready so failover switches to it.
        state.accounts[1]["status"] = "ready"
        mod.configure_runtime(argparse.Namespace(studio_url=studio_url, studio_token="tok-unified", account=None))
        assert mod.PORT == 9333
        assert mod.current_account_id() == "acc_1"
        assert mod.current_account_label() == "主号"

        task = mod.new_task("demo", tmp_path / "demo", None, "quota check")
        task["tid"] = "TA00001"
        rnd = mod.make_round(
            task,
            {"request": "build it", "tasks": [], "count": 2, "model": mod.DEFAULT_MODEL, "effort": "Max", "inline": False, "solo": True, "fresh": False},
        )
        rnd.update(status="running", self_mid="self-1", sent_at=1_700_000_000.0, baseline_alerts=[])
        mod.save_task(task)
        mod.add_active("TA00001", 1, rnd)

        def _fake_session(fn, tid, n, cache, **kw):
            return ([], {"typing": False, "typingOnly": False, "working": False, "alerts": ["已达到使用上限，请稍后再试"]})

        monkeypatch.setattr(mod, "session", _fake_session)
        monkeypatch.setattr(mod, "port_open", lambda p=None: True)
        now = [1_700_000_000.0]

        class _Clk:
            def time(self):
                return now[0]

            def sleep(self, s):
                now[0] += s

            def __getattr__(self, k):
                import time as _t

                return getattr(_t, k)

        monkeypatch.setattr(mod, "time", _Clk())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.cmd_wait("TA00001", 300, 600, poll=15)
        assert rc == 7
        assert state.active_id == "acc_2"
        assert "dotctl retry TA00001" in buf.getvalue()


def test_per_port_isolation_and_safari_compatibility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_dotctl("dotctl_unified_ports_safari")
    monkeypatch.setattr(mod, "DATA", tmp_path)
    monkeypatch.setattr(mod, "TASKS", tmp_path / "tasks")
    monkeypatch.setattr(mod, "LOCK", tmp_path / "dotctl.lock")
    monkeypatch.setattr(mod, "ACTIVE", tmp_path / "active.json")
    monkeypatch.setattr(mod, "CONF", tmp_path / "config.json")
    monkeypatch.setattr(mod, "TASK_LOCK", tmp_path / "tasks.lock")
    monkeypatch.setattr(mod, "BUSY", tmp_path / "busy.json")
    monkeypatch.setattr(mod, "PORT", 9333)

    assert mod.port_lock_path(9333) == tmp_path / "dotctl.lock"
    assert mod.port_lock_path(9334) == tmp_path / "dotctl-9334.lock"
    assert mod.port_active_path(9334) == tmp_path / "active-9334.json"
    assert mod.port_conf_path(9334) == tmp_path / "config-9334.json"

    # Safari mode constructs SafariAppleScript without needing websockets.
    monkeypatch.setattr(mod, "BROWSER", "safari")
    monkeypatch.setattr(mod, "SAFARI_PROFILE", "工作描述文件")
    assert mod.is_safari_mode() is True
    assert isinstance(mod.make_driver(), mod.SafariAppleScript)
    assert mod.cmd_launch(settle=0) == mod.EXIT_DONE
    out = capsys.readouterr().out
    assert "工作描述文件" in out
    assert mod.cmd_restart() == mod.EXIT_DONE

    # Unsupported browser raises clear RuntimeError.
    monkeypatch.setattr(mod, "BROWSER", "chrome")
    prof = tmp_path / "chrome-prof"
    prof.mkdir()
    (prof / "cookies.sqlite").write_bytes(b"sqlite")
    monkeypatch.setattr(mod, "PROFILE", prof)
    monkeypatch.setattr(mod, "port_open", lambda p=None: False)
    monkeypatch.setattr(mod, "profile_pids", lambda: [])
    monkeypatch.setattr(mod, "_profile_locked", lambda: False)
    with pytest.raises(RuntimeError, match="只支持 Firefox、内置浏览器和 Safari"):
        mod.cmd_launch(settle=0)


def test_env_var_overrides_and_guide_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "my-ws"
    work = tmp_path / "my-work"
    guide_dir = tmp_path / "guide-dir"
    ws.mkdir()
    work.mkdir()
    guide_dir.mkdir()
    # Missing astra-guide.md -> falls back to sibling ASTRA-GUIDE.md.
    (guide_dir / "ASTRA-GUIDE.md").write_text("# Sibling Guide Body\n", encoding="utf-8")

    monkeypatch.setenv("DOTBOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DOTBOT_WORKSPACE_DIR", str(ws))
    monkeypatch.setenv("DOTBOT_WORK_DIR", str(work))
    monkeypatch.setenv("DOTBOT_GUIDE_PATH", str(guide_dir / "astra-guide.md"))
    monkeypatch.setenv("DOTBOT_MCP_LINE", "CUSTOM_MCP_LINE_VALUE")
    monkeypatch.setenv("DOTBOT_MCP_MENTION", "@CustomMCP")

    mod = _load_dotctl("dotctl_unified_env")
    assert mod.DOT_ROOT == ws.resolve()
    assert mod.DOT_WORK == work
    assert mod.CONTEXT_DIR == work / "memory-context"
    assert mod.BRIEF_DIR == work / "task-briefs"
    assert mod.SCRATCH_DIR == work / "scratch"
    assert mod.GUIDE_PUB == work / "ASTRA-GUIDE.md"
    assert mod.dotweb2pc_line() == "CUSTOM_MCP_LINE_VALUE"
    assert "Sibling Guide Body" in mod.astra_guide()


def test_dot_agent_plugin_detects_old_dotctl_hash_as_kit_needs_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert OLD_BUNDLED_SHA256 in plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]
    current_sha = hashlib.sha256(DOTCTL_PATH.read_bytes()).hexdigest()
    assert current_sha != OLD_BUNDLED_SHA256

    state_dir = tmp_path / "state"
    state_dir.mkdir()

    plugin.sync_bundled_kit(state_dir)
    st_fresh = plugin.get_dot_agent_plugin_status(state_dir)
    assert st_fresh["kit_managed"] is True
    assert st_fresh["kit_needs_update"] is False

    # Simulate an installed dotctl.py whose hash matches the legacy hash 83ba6e1e...
    real_sha256 = hashlib.sha256
    old_bytes = b"#!/usr/bin/env python3\n# previous bundled dotctl.py\n"
    (state_dir / "dotctl.py").write_bytes(old_bytes)

    class _FakeDigest:
        def hexdigest(self) -> str:
            return OLD_BUNDLED_SHA256

    def _patched_sha256(data: bytes = b""):
        if data == old_bytes:
            return _FakeDigest()
        return real_sha256(data)

    monkeypatch.setattr(plugin.hashlib, "sha256", _patched_sha256)
    st_old = plugin.get_dot_agent_plugin_status(state_dir)
    assert st_old["kit_managed"] is True
    assert st_old["kit_needs_update"] is True


def test_astra_guide_merges_local_overlay_and_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = tmp_path / "work"
    guide_dir = tmp_path / "guide"
    work.mkdir()
    guide_dir.mkdir()
    (guide_dir / "astra-guide.md").write_text("# Base Astra Guide\n\n核心守则内容。\n", encoding="utf-8")
    (work / "ASTRA-GUIDE.local.md").write_text(
        "## 本机环境与个人配置\n\n- 来自 DOT_WORK 的本地配置\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("DOTBOT_GUIDE_LOCAL", raising=False)
    monkeypatch.setenv("DOTBOT_WORK_DIR", str(work))
    monkeypatch.setenv("DOTBOT_GUIDE_PATH", str(guide_dir / "astra-guide.md"))

    mod = _load_dotctl("dotctl_guide_local_work")
    monkeypatch.setattr(mod, "CLAUDE_DIR", tmp_path / "empty-claude")

    out = mod.astra_guide()
    assert "# Base Astra Guide" in out
    assert "来自 DOT_WORK 的本地配置" in out
    assert out.count(mod.LOCAL_OVERLAY_START) == 1
    assert out.count(mod.LOCAL_OVERLAY_END) == 1
    assert out.count("## 本机环境与个人配置") == 1

    # Idempotency: composing again replaces existing overlay block without duplication.
    recomposed = mod._compose_guide_with_local(out, "## 本机环境与个人配置\n\n- 更新后的本地配置\n")
    assert recomposed.count(mod.LOCAL_OVERLAY_START) == 1
    assert recomposed.count(mod.LOCAL_OVERLAY_END) == 1
    assert "更新后的本地配置" in recomposed
    assert "来自 DOT_WORK 的本地配置" not in recomposed

    # DOTBOT_GUIDE_LOCAL takes priority over DOT_WORK/ASTRA-GUIDE.local.md.
    env_local = tmp_path / "override.local.md"
    env_local.write_text("- 来自环境变量优先叠加\n", encoding="utf-8")
    monkeypatch.setenv("DOTBOT_GUIDE_LOCAL", str(env_local))
    out_env = mod.astra_guide()
    assert "来自环境变量优先叠加" in out_env
    assert "来自 DOT_WORK 的本地配置" not in out_env
    assert "## 个人版工作守则（本机环境与个人配置）" in out_env


def test_astra_guide_auto_detects_local_env_when_no_local_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    work = tmp_path / "work"
    guide_dir = tmp_path / "guide"
    fake_home = tmp_path / "home"
    for d in (ws, work, guide_dir, fake_home):
        d.mkdir()
    (guide_dir / "astra-guide.md").write_text("# Base Guide Only\n", encoding="utf-8")

    monkeypatch.delenv("DOTBOT_GUIDE_LOCAL", raising=False)
    monkeypatch.setenv("DOTBOT_WORKSPACE_DIR", str(ws))
    monkeypatch.setenv("DOTBOT_WORK_DIR", str(work))
    monkeypatch.setenv("DOTBOT_GUIDE_PATH", str(guide_dir / "astra-guide.md"))
    monkeypatch.setenv("DOTBOT_MCP_MENTION", "@TestMCP")

    mod = _load_dotctl("dotctl_guide_autodetect")
    monkeypatch.setattr(mod, "CLAUDE_DIR", fake_home / ".claude")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    out = mod.astra_guide(str(ws))
    assert "# Base Guide Only" in out
    assert "## 本机环境（自动探测）" in out
    assert str(ws.resolve()) in out
    assert "@TestMCP" in out
    assert mod.LOCAL_OVERLAY_START in out
    assert mod.LOCAL_OVERLAY_END in out


def test_pool_switch_auto_launches_inactive_target_and_auto_minimizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _FakeStudioState(token="tok-launch")
    state.settings = {"auto_minimize_automation": True, "keep_only_active_running": True}
    state.enable_launch = True
    state.enable_window = True
    state.accounts = [
        {
            "id": "acc_1",
            "label": "主号",
            "browser": "builtin",
            "profile_dir": str(tmp_path / "p1"),
            "dot_url": "https://chatgpt.com/dots/one",
            "debug_port": 9333,
            "status": "active",
            "window_running": True,
            "automation_ready": True,
        },
        {
            "id": "acc_2",
            "label": "备用号",
            "browser": "builtin",
            "profile_dir": str(tmp_path / "p2"),
            "dot_url": "https://chatgpt.com/dots/two",
            "debug_port": 9334,
            "status": "ready",
            "window_running": False,
            "automation_ready": False,
        },
    ]
    state.active_id = "acc_1"

    with _fake_studio(state) as studio_url:
        mod = _load_dotctl("dotctl_unified_autolaunch")
        mod.configure_runtime(
            argparse.Namespace(studio_url=studio_url, studio_token="tok-launch", account=None),
            need_account=False,
        )
        # Simulate port 9334 opening as soon as Studio /launch marks acc_2 ready.
        monkeypatch.setattr(
            mod,
            "port_open",
            lambda p=None: any(
                int(a["debug_port"]) == int(p or mod.PORT) and bool(a.get("automation_ready"))
                for a in state.accounts
            ),
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.cmd_pool(argparse.Namespace(pool_cmd="use", account_id="acc_2"))
        assert rc == mod.EXIT_DONE
        assert state.active_id == "acc_2"

        activate_reqs = [r for r in state.requests if r[0] == "POST" and r[1] == "/api/studio/dot-pool/activate"]
        assert activate_reqs and activate_reqs[-1][2] == {"account_id": "acc_2", "auto_launch": True}

        launch_reqs = [r for r in state.requests if r[0] == "POST" and r[1] == "/api/studio/dot-pool/launch"]
        assert launch_reqs and launch_reqs[-1][2] == {"account_id": "acc_2", "mode": "automation"}

        window_reqs = [
            r for r in state.requests
            if r[0] == "POST" and r[1] == "/api/studio/dot-pool/accounts/acc_2/window"
        ]
        assert window_reqs and window_reqs[-1][2] == {"action": "hide"}

        # Report-limit switching back to acc_1 when acc_1 is stopped also launches acc_1.
        state.accounts[0]["window_running"] = False
        state.accounts[0]["automation_ready"] = False
        state.accounts[0]["status"] = "ready"
        state.requests.clear()

        with contextlib.redirect_stdout(io.StringIO()):
            rc_rl = mod.cmd_pool(
                argparse.Namespace(pool_cmd="report-limit", report_account="acc_2", reason="test", text="", cooldown=None)
            )
        assert rc_rl == mod.EXIT_DONE
        assert state.active_id == "acc_1"
        rl_launch = [r for r in state.requests if r[0] == "POST" and r[1] == "/api/studio/dot-pool/launch"]
        assert rl_launch and rl_launch[-1][2] == {"account_id": "acc_1", "mode": "automation"}
