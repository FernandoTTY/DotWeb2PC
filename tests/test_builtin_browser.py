"""Offline unit and HTTP route tests for the managed built-in Firefox ESR browser."""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import tarfile
import threading
import time
from typing import Any

import pytest

from cosmos_mcp.core import builtin_browser, dot_account_pool
from cosmos_mcp.core.dot_agent_plugin import build_agent_deploy_prompt


def _build_fake_firefox_tar_xz(
    *,
    extra_members: list[tuple[tarfile.TarInfo, bytes]] | None = None,
    include_binary: bool = True,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as tf:
        if include_binary:
            payload = b"#!/bin/sh\necho fake-firefox\n"
            info = tarfile.TarInfo(name="firefox/firefox")
            info.size = len(payload)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(payload))
            ini = b"[App]\nName=Firefox\n"
            ini_info = tarfile.TarInfo(name="firefox/application.ini")
            ini_info.size = len(ini)
            ini_info.mode = 0o644
            tf.addfile(ini_info, io.BytesIO(ini))
        if extra_members:
            for member_info, data in extra_members:
                if member_info.isfile():
                    member_info.size = len(data)
                    tf.addfile(member_info, io.BytesIO(data))
                else:
                    tf.addfile(member_info)
    return buf.getvalue()


class _MockMozillaServer:
    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, bytes, str]] = {}
        self.redirects: dict[str, str] = {}
        self.delay_paths: dict[str, float] = {}
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def set_version(self, version: str) -> None:
        body = json.dumps({"FIREFOX_ESR": version}).encode("utf-8")
        self.routes["/1.0/firefox_versions.json"] = (200, body, "application/json")

    def add_release(
        self,
        version: str,
        plat: str,
        locale: str,
        filename: str,
        archive_bytes: bytes,
        *,
        sha256_override: str | None = None,
        serve_archive: bool = True,
    ) -> str:
        digest = sha256_override or hashlib.sha256(archive_bytes).hexdigest()
        rel_path = f"{plat}/{locale}/{filename}"
        sums_path = f"/pub/firefox/releases/{version}/SHA256SUMS"
        existing = self.routes.get(sums_path, (200, b"", "text/plain"))[1].decode("utf-8")
        new_sums = (existing + f"{digest}  {rel_path}\n").encode("utf-8")
        self.routes[sums_path] = (200, new_sums, "text/plain")
        if serve_archive:
            self.routes[f"/pub/firefox/releases/{version}/{rel_path}"] = (
                200,
                archive_bytes,
                "application/octet-stream",
            )
        return digest

    def start(self) -> str:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: ARG002
                return

            def do_GET(self) -> None:  # noqa: N802
                delay = parent.delay_paths.get(self.path, 0.0)
                if delay > 0:
                    time.sleep(delay)
                redir = parent.redirects.get(self.path)
                if redir is not None:
                    self.send_response(302)
                    self.send_header("Location", redir)
                    self.end_headers()
                    return
                entry = parent.routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                code, body, ctype = entry
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{port}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


@pytest.fixture()
def mock_mozilla(monkeypatch: pytest.MonkeyPatch):
    srv = _MockMozillaServer()
    base = srv.start()
    monkeypatch.setattr(builtin_browser, "PRODUCT_DETAILS_URL", f"{base}/1.0/firefox_versions.json")
    monkeypatch.setattr(builtin_browser, "ARCHIVE_BASE_URL", f"{base}/pub/firefox/releases")
    monkeypatch.setattr(builtin_browser, "_ALLOW_HTTP_FOR_TESTS", True)
    monkeypatch.setattr(builtin_browser, "_EXTRA_ALLOWED_HOSTS", frozenset({"127.0.0.1"}))
    plat = builtin_browser.detect_platform()
    if not plat.startswith("linux-"):
        monkeypatch.setattr(builtin_browser, "detect_platform", lambda *a, **kw: "linux-aarch64")
    try:
        yield srv
    finally:
        srv.stop()


def test_detect_platform_mapping() -> None:
    assert builtin_browser.detect_platform("linux", "x86_64") == "linux-x86_64"
    assert builtin_browser.detect_platform("linux", "aarch64") == "linux-aarch64"
    assert builtin_browser.detect_platform("darwin", "arm64") == "mac"
    assert builtin_browser.detect_platform("win32", "AMD64") == "win64"
    assert builtin_browser.detect_platform("win32", "ARM64") == "win64-aarch64"
    with pytest.raises(ValueError, match="暂不支持"):
        builtin_browser.detect_platform("linux", "riscv64")
    with pytest.raises(ValueError, match="暂不支持"):
        builtin_browser.detect_platform("freebsd", "amd64")


def test_install_policies_atomic_current_and_locale_fallback(tmp_path: Path, mock_mozilla: _MockMozillaServer) -> None:
    state = tmp_path / "state"
    plat = builtin_browser.detect_platform()
    ver = "153.9.0esr"
    tar_bytes = _build_fake_firefox_tar_xz()
    mock_mozilla.set_version(ver)
    # Only provide en-US so zh-CN gets 404 and falls back to en-US
    mock_mozilla.add_release(ver, plat, "en-US", f"firefox-{ver}.tar.xz", tar_bytes)

    res = builtin_browser.start_install(state, locale="zh-CN")
    assert res["ok"] is True
    assert res["started"] is True
    job = builtin_browser.wait_for_install(state, timeout=15.0)
    assert job["status"] == "done", job
    assert job["percent"] == 100

    status = builtin_browser.get_status(state)
    assert status["installed"] is True
    assert status["version"] == ver
    assert status["locale"] == "en-US"
    assert status["disk_bytes"] > 0
    exe = Path(status["executable"])
    assert exe.is_file()
    assert os.access(exe, os.X_OK)
    assert builtin_browser.get_builtin_executable(state) == exe

    current_json = json.loads((state / "browsers" / "firefox-esr" / "current.json").read_text(encoding="utf-8"))
    assert current_json["version"] == ver
    assert current_json["platform"] == plat
    assert current_json["locale"] == "en-US"
    assert current_json["executable"] == str(exe)
    assert current_json["sha256"] == hashlib.sha256(tar_bytes).hexdigest()

    policies_path = exe.parent / "distribution" / "policies.json"
    assert policies_path.is_file()
    policies = json.loads(policies_path.read_text(encoding="utf-8"))["policies"]
    assert policies["DisableAppUpdate"] is True
    assert policies["DisableTelemetry"] is True
    assert policies["DisableFirefoxStudies"] is True
    assert policies["DontCheckDefaultBrowser"] is True
    assert policies["OverrideFirstRunPage"] == ""
    assert policies["OverridePostUpdatePage"] == ""

    job_disk = json.loads((state / "browsers" / "install_job.json").read_text(encoding="utf-8"))
    assert job_disk["status"] == "done"


def test_install_rejects_sha256_mismatch_and_cleans_part(tmp_path: Path, mock_mozilla: _MockMozillaServer) -> None:
    state = tmp_path / "state"
    plat = builtin_browser.detect_platform()
    ver = "153.9.0esr"
    tar_bytes = _build_fake_firefox_tar_xz()
    mock_mozilla.set_version(ver)
    mock_mozilla.add_release(
        ver,
        plat,
        "zh-CN",
        f"firefox-{ver}.tar.xz",
        tar_bytes,
        sha256_override="0" * 64,
    )

    builtin_browser.start_install(state, locale="zh-CN")
    job = builtin_browser.wait_for_install(state, timeout=15.0)
    assert job["status"] == "error"
    assert "SHA-256" in (job.get("error") or "")

    status = builtin_browser.get_status(state)
    assert status["installed"] is False
    assert status["executable"] == ""
    dl_dir = state / "browsers" / ".downloads"
    if dl_dir.exists():
        assert list(dl_dir.glob("*.part")) == []


@pytest.mark.parametrize(
    "evil_name,member_type",
    [
        ("../escaped.txt", tarfile.REGTYPE),
        ("/etc/passwd", tarfile.REGTYPE),
        ("firefox/devnull", tarfile.CHRTYPE),
    ],
)
def test_install_rejects_unsafe_tar_members(
    tmp_path: Path,
    mock_mozilla: _MockMozillaServer,
    evil_name: str,
    member_type: bytes,
) -> None:
    state = tmp_path / "state"
    plat = builtin_browser.detect_platform()
    ver = "153.9.0esr"
    evil_info = tarfile.TarInfo(name=evil_name)
    evil_info.type = member_type
    evil_tar = _build_fake_firefox_tar_xz(extra_members=[(evil_info, b"pwn")])
    mock_mozilla.set_version(ver)
    mock_mozilla.add_release(ver, plat, "zh-CN", f"firefox-{ver}.tar.xz", evil_tar)

    builtin_browser.start_install(state, locale="zh-CN")
    job = builtin_browser.wait_for_install(state, timeout=15.0)
    assert job["status"] == "error", job
    assert not (state / "browsers" / "firefox-esr" / "escaped.txt").exists()
    assert builtin_browser.get_status(state)["installed"] is False


def test_upgrade_retains_two_versions_and_prunes_older(tmp_path: Path, mock_mozilla: _MockMozillaServer) -> None:
    state = tmp_path / "state"
    plat = builtin_browser.detect_platform()
    tar_bytes = _build_fake_firefox_tar_xz()

    for ver in ("153.7.0esr", "153.8.0esr", "153.9.0esr"):
        mock_mozilla.set_version(ver)
        mock_mozilla.add_release(ver, plat, "zh-CN", f"firefox-{ver}.tar.xz", tar_bytes)
        builtin_browser.start_install(state, locale="zh-CN")
        job = builtin_browser.wait_for_install(state, timeout=15.0)
        assert job["status"] == "done", job

    esr_dir = state / "browsers" / "firefox-esr"
    assert (esr_dir / "153.9.0esr").is_dir()
    assert (esr_dir / "153.8.0esr").is_dir()
    assert not (esr_dir / "153.7.0esr").exists()

    up1 = builtin_browser.check_update(state)
    assert up1["update_available"] is False
    mock_mozilla.set_version("153.10.0esr")
    up2 = builtin_browser.check_update(state)
    assert up2["update_available"] is True
    assert up2["latest_version"] == "153.10.0esr"


def test_single_concurrent_install_job(tmp_path: Path, mock_mozilla: _MockMozillaServer) -> None:
    state = tmp_path / "state"
    plat = builtin_browser.detect_platform()
    ver = "153.9.0esr"
    tar_bytes = _build_fake_firefox_tar_xz()
    mock_mozilla.set_version(ver)
    mock_mozilla.add_release(ver, plat, "zh-CN", f"firefox-{ver}.tar.xz", tar_bytes)
    mock_mozilla.delay_paths[f"/pub/firefox/releases/{ver}/{plat}/zh-CN/firefox-{ver}.tar.xz"] = 0.6

    first = builtin_browser.start_install(state, locale="zh-CN")
    second = builtin_browser.start_install(state, locale="zh-CN")
    assert first["started"] is True
    assert second["started"] is False
    assert second["already_running"] is True
    job = builtin_browser.wait_for_install(state, timeout=15.0)
    assert job["status"] == "done"


def test_pool_builtin_contract_and_uninstall_guard(
    tmp_path: Path,
    mock_mozilla: _MockMozillaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "state"
    plat = builtin_browser.detect_platform()
    ver = "153.9.0esr"
    tar_bytes = _build_fake_firefox_tar_xz()
    mock_mozilla.set_version(ver)
    mock_mozilla.add_release(ver, plat, "zh-CN", f"firefox-{ver}.tar.xz", tar_bytes)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    free_port = sock.getsockname()[1]
    sock.close()

    # Default browser is builtin; before install, executable is "" and launch raises ValueError
    created = dot_account_pool.upsert_account(
        state,
        {"label": "主号", "debug_port": free_port},
    )
    acc = created["account"]
    assert acc["browser"] == "builtin"
    assert acc["executable"] == ""
    assert acc["window_running"] is False
    assert len(acc["slot_uid"]) == 32
    assert acc["profile_dir"] == str((state / "dot_profiles" / ("slot_" + acc["slot_uid"])).resolve())

    with pytest.raises(ValueError, match="内置浏览器还没安装"):
        dot_account_pool.launch_account_browser(state, acc["id"])

    # Install built-in browser
    builtin_browser.start_install(state, locale="zh-CN")
    job = builtin_browser.wait_for_install(state, timeout=15.0)
    assert job["status"] == "done"

    status = dot_account_pool.get_pool_status(state)
    acc_after = status["accounts"][0]
    assert acc_after["executable"] == str(builtin_browser.get_builtin_executable(state))
    assert acc_after["window_running"] is False

    spec = dot_account_pool.build_launch_spec(acc_after, state_dir=state)
    assert spec["isolation_supported"] is True
    assert spec["executable_candidates"] == [acc_after["executable"]]
    assert "-no-remote" in spec["args"]
    assert "-profile" in spec["args"]
    assert "--remote-debugging-port" in spec["args"]
    assert str(free_port) in spec["args"]
    assert spec["env_overrides"].get("MOZ_NO_REMOTE") == "1"

    # Mock Popen to verify launch_account_browser seeds user.js and passes MOZ_NO_REMOTE=1
    launched_calls: list[dict[str, Any]] = []

    class _FakeProc:
        pid = 42424

    def _fake_popen(argv: list[str], **kwargs: Any) -> _FakeProc:
        launched_calls.append({"argv": argv, "kwargs": kwargs})
        return _FakeProc()

    monkeypatch.setattr(dot_account_pool.subprocess, "Popen", _fake_popen)
    launch_res = dot_account_pool.launch_account_browser(state, acc["id"])
    assert launch_res["launched"] is True
    assert launched_calls
    assert launched_calls[0]["argv"][0] == acc_after["executable"]
    assert launched_calls[0]["kwargs"]["env"]["MOZ_NO_REMOTE"] == "1"
    assert (Path(acc_after["profile_dir"]) / "user.js").is_file()

    # Bind the slot's debug_port to simulate a running built-in browser window
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", free_port))
    listener.listen(1)
    try:
        active = dot_account_pool.resolve_active_account(state)
        assert active is not None
        assert active["window_running"] is True
        assert active["executable"] == acc_after["executable"]

        # Uninstall must refuse while a built-in browser window is running
        with pytest.raises(ValueError, match="正在运行"):
            builtin_browser.uninstall(state)
    finally:
        listener.close()

    # Once closed, uninstall succeeds
    un_res = builtin_browser.uninstall(state)
    assert un_res["ok"] is True
    assert un_res["uninstalled"] is True
    assert builtin_browser.get_builtin_executable(state) is None
    assert builtin_browser.get_status(state)["installed"] is False


def test_studio_builtin_browser_routes_and_auth(
    tmp_path: Path,
    mock_mozilla: _MockMozillaServer,
) -> None:
    from starlette.testclient import TestClient
    from cosmos_mcp.core.config import ensure_initialized
    from cosmos_mcp.launcher.app import create_standalone_app

    st_dir = tmp_path / "state"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    init_info = ensure_initialized(st_dir, public_url="", workspace_roots=[str(ws_dir)])
    port = 18945
    app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
    local_token = str(
        init_info.get("local_api_token")
        or json.loads((st_dir / "secrets" / "auth.json").read_text(encoding="utf-8")).get("local_api_token")
        or ""
    )
    assert local_token

    plat = builtin_browser.detect_platform()
    ver = "153.9.0esr"
    tar_bytes = _build_fake_firefox_tar_xz()
    mock_mozilla.set_version(ver)
    mock_mozilla.add_release(ver, plat, "zh-CN", f"firefox-{ver}.tar.xz", tar_bytes)

    bearer_headers = {"Authorization": f"Bearer {local_token}"}

    # Non-loopback client must be rejected with 403 even with Bearer token
    remote_app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
    with TestClient(remote_app, base_url=f"http://127.0.0.1:{port}", client=("198.51.100.10", 53126)) as remote_client:
        assert remote_client.get("/api/studio/builtin-browser", headers=bearer_headers).status_code == 403
        assert remote_client.post("/api/studio/builtin-browser/install", headers=bearer_headers, json={}).status_code == 403

    with TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53127)) as client:
        # Unauthenticated loopback request must be rejected with 403
        assert client.get("/api/studio/builtin-browser").status_code == 403
        assert client.post("/api/studio/builtin-browser/install", json={}).status_code == 403

        csrf = client.get("/api/studio/state").json()["csrf_token"]
        csrf_headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}

        # Authenticated GET status
        r_st = client.get("/api/studio/builtin-browser", headers=bearer_headers)
        assert r_st.status_code == 200
        st = r_st.json()
        assert st["ok"] is True and st["installed"] is False

        # Pick an unused local debug port so host services on 9333 do not affect the test
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _probe_s:
            _probe_s.bind(("127.0.0.1", 0))
            unused_port = _probe_s.getsockname()[1]

        # Create a builtin slot and verify /dot-pool/launch returns 400 before install
        r_acc = client.post(
            "/api/studio/dot-pool/accounts",
            headers=csrf_headers,
            json={"label": "A1", "debug_port": unused_port},
        )
        assert r_acc.status_code == 200
        created = r_acc.json()
        assert created["account"]["browser"] == "builtin"
        assert created["account"]["executable"] == ""
        assert created["account"]["window_running"] is False

        r_launch = client.post(
            "/api/studio/dot-pool/launch",
            headers=csrf_headers,
            json={"account_id": created["account"]["id"]},
        )
        assert r_launch.status_code == 400
        assert "内置浏览器还没安装" in (r_launch.json().get("error") or "")

        # Install via API and wait
        r_inst = client.post("/api/studio/builtin-browser/install", headers=csrf_headers, json={})
        assert r_inst.status_code == 200 and r_inst.json()["ok"] is True
        job = builtin_browser.wait_for_install(st_dir, timeout=15.0)
        assert job["status"] == "done"

        # Active pool endpoint now exposes executable
        r_act = client.get("/api/studio/dot-pool/active", headers=bearer_headers)
        assert r_act.status_code == 200
        act = r_act.json()
        assert act["account"]["executable"]
        assert act["account"]["window_running"] is False

        # Check update & uninstall via API
        r_up = client.post("/api/studio/builtin-browser/check-update", headers=csrf_headers, json={})
        assert r_up.status_code == 200 and r_up.json()["update_available"] is False

        r_un = client.post("/api/studio/builtin-browser/uninstall", headers=csrf_headers, json={})
        assert r_un.status_code == 200 and r_un.json()["uninstalled"] is True
        assert client.get("/api/studio/builtin-browser", headers=bearer_headers).json()["installed"] is False

        # Deploy prompt builder supports builtin default
        r_p = client.post(
            "/api/studio/dot-prompt-builder",
            headers=csrf_headers,
            json={"has_vps": False, "has_domain": False},
        )
        assert r_p.status_code == 200
        prompt_res = r_p.json()
        assert prompt_res["browser"] == "builtin"
        assert "/api/studio/builtin-browser/install" in prompt_res["prompt"]


def test_bundled_dotctl_builtin_executable_and_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dotctl_path = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/bundled/dot_agent/dotctl.py"
    spec = importlib.util.spec_from_file_location("bundled_dotctl_builtin_mod", dotctl_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    fake_exe = tmp_path / "firefox"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_exe.chmod(0o755)

    monkeypatch.delenv("DOTBOT_FIREFOX_BIN", raising=False)
    monkeypatch.setattr(mod, "BROWSER", "builtin")
    monkeypatch.setattr(mod, "SLOT_EXECUTABLE", str(fake_exe))
    assert mod._find_firefox_bin() == str(fake_exe)

    # DOTBOT_FIREFOX_BIN still overrides slot executable
    monkeypatch.setenv("DOTBOT_FIREFOX_BIN", "/custom/firefox")
    assert mod._find_firefox_bin() == "/custom/firefox"

    # Missing executable in builtin mode exits cleanly with Chinese guidance
    monkeypatch.delenv("DOTBOT_FIREFOX_BIN", raising=False)
    monkeypatch.setattr(mod, "SLOT_EXECUTABLE", "")
    with pytest.raises(SystemExit, match="内置浏览器还没安装"):
        mod._find_firefox_bin()


def test_build_agent_deploy_prompt_builtin_default() -> None:
    res_default = build_agent_deploy_prompt()
    assert res_default["browser"] == "api"
    assert 'browser: "api"' in res_default["prompt"]
    assert "SKILL-CLAUDE.md" in res_default["prompt"]

    res = build_agent_deploy_prompt(browser="builtin")
    assert res["browser"] == "builtin"
    assert "/api/studio/builtin-browser/install" in res["prompt"]
    assert 'browser: "builtin"' in res["prompt"]
    assert 'mode: "login"' in res["prompt"]


# --- Round 2 regression tests (FIX-A-R2 items 1-12) ---


def test_uninstall_and_prune_rmtree_not_trashed(tmp_path: Path, mock_mozilla: _MockMozillaServer) -> None:
    plat = builtin_browser.detect_platform()
    for ver in ("140.9.0esr", "140.10.0esr", "140.11.0esr", "140.12.0esr"):
        mock_mozilla.set_version(ver)
        mock_mozilla.add_release(ver, plat, "en-US", f"firefox-{ver}.tar.xz", _build_fake_firefox_tar_xz())
        builtin_browser.start_install(tmp_path, locale="en-US")
        job = builtin_browser.wait_for_install(tmp_path, timeout=15.0)
        assert job["status"] == "done"

    # Old pruned versions must be deleted directly, never moved to trash.
    trash_dir = tmp_path / "trash"
    assert not trash_dir.exists() or not any(trash_dir.rglob("*"))

    res = builtin_browser.uninstall(tmp_path)
    assert res["uninstalled"] is True
    st = builtin_browser.get_status(tmp_path)
    assert st["installed"] is False
    assert st["disk_bytes"] == 0
    assert not trash_dir.exists() or not any(trash_dir.rglob("*"))

    # Safety guards: _safe_rmtree_managed refuses outside paths and symlinks.
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    with pytest.raises(ValueError, match="受管目录"):
        builtin_browser._safe_rmtree_managed(outside, tmp_path)
    assert outside.exists()

    browsers_dir = tmp_path / "browsers"
    browsers_dir.mkdir(parents=True, exist_ok=True)
    link_path = browsers_dir / "symlink-target"
    os.symlink(outside, link_path)
    with pytest.raises(ValueError, match="符号链接"):
        builtin_browser._safe_rmtree_managed(link_path, tmp_path)
    assert outside.exists()


def test_login_mode_profile_lock_and_automation_ready(
    tmp_path: Path, mock_mozilla: _MockMozillaServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    try:
        import fcntl
    except ImportError:
        fcntl = None
    locked_profiles: set[Path] = set()
    if fcntl is None or os.name == "nt":
        # Keep login/automation and duplicate suppression assertions on
        # platforms where a POSIX child cannot hold a real record lock.
        monkeypatch.setattr(dot_account_pool, "_profile_in_use",
                            lambda profile, *a, **kw: bool(profile and Path(profile) in locked_profiles))

    plat = builtin_browser.detect_platform()
    mock_mozilla.set_version("140.9.0esr")
    mock_mozilla.add_release("140.9.0esr", plat, "en-US", "firefox-140.9.0esr.tar.xz", _build_fake_firefox_tar_xz())
    builtin_browser.start_install(tmp_path, locale="en-US")
    assert builtin_browser.wait_for_install(tmp_path, timeout=15.0)["status"] == "done"

    monkeypatch.setattr(dot_account_pool, "_debug_port_in_use", lambda port: False)
    acc = dot_account_pool.upsert_account(tmp_path, {"label": "登录模式号", "browser": "builtin"})["account"]
    assert acc["window_running"] is False
    assert acc["automation_ready"] is False

    # Capture Popen args for login vs automation mode.
    popen_calls: list[list[str]] = []

    class _FakeProc:
        pid = 77777

    real_popen = dot_account_pool.subprocess.Popen
    monkeypatch.setattr(dot_account_pool.subprocess, "Popen", lambda argv, **kw: (popen_calls.append(list(argv)), _FakeProc())[1])

    r_login = dot_account_pool.launch_account_browser(tmp_path, acc["id"])
    assert r_login["launched"] is True
    assert r_login["mode"] == "login"
    assert "--remote-debugging-port" not in popen_calls[0]
    assert "-no-remote" in popen_calls[0]
    assert "-profile" in popen_calls[0]
    assert "关闭这个窗口" in r_login["message"]

    r_auto = dot_account_pool.launch_account_browser(tmp_path, acc["id"], mode="automation")
    assert r_auto["launched"] is True
    assert r_auto["mode"] == "automation"
    assert "--remote-debugging-port" in popen_calls[1]

    # Simulate an active Firefox holding .parentlock (without debug port).
    prof = Path(acc["profile_dir"])
    prof.mkdir(parents=True, exist_ok=True)
    holder = None
    if fcntl is None or os.name == "nt":
        locked_profiles.add(prof)
    else:
        import subprocess
        import sys

        lock_file = prof / ".parentlock"
        lock_file.write_bytes(b"")
        # POSIX record locks belong to a process. Closing stdin releases
        # the independent helper without sending it a signal.
        holder = real_popen(
            [sys.executable, "-B", "-I", "-c",
             "import fcntl, os, sys; "
             "fd = os.open(sys.argv[1], os.O_RDWR); "
             "fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); "
             "print('LOCKED', flush=True); sys.stdin.read(1)",
             str(lock_file)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
    try:
        if holder is not None:
            assert holder.stdout is not None and holder.stdout.readline().strip() == "LOCKED"
        assert dot_account_pool._profile_in_use(prof) is True
        st = dot_account_pool.get_pool_status(tmp_path)
        view = st["accounts"][0]
        assert view["window_running"] is True
        assert view["automation_ready"] is False

        # Both login and automation modes must return already_running=True while profile is locked.
        dup_login = dot_account_pool.launch_account_browser(tmp_path, acc["id"], mode="login")
        assert dup_login["already_running"] is True and dup_login["launched"] is False
        dup_auto = dot_account_pool.launch_account_browser(tmp_path, acc["id"], mode="automation")
        assert dup_auto["already_running"] is True and dup_auto["launched"] is False
    finally:
        locked_profiles.discard(prof)
        if holder is not None:
            assert holder.stdin is not None
            holder.stdin.close()
            assert holder.wait(timeout=5) == 0

    assert dot_account_pool._profile_in_use(prof) is False


def test_https_and_host_allowlist_enforcement(tmp_path: Path, mock_mozilla: _MockMozillaServer, monkeypatch: pytest.MonkeyPatch) -> None:
    # Disable test hooks to verify production defaults reject http:// and unknown hosts.
    monkeypatch.setattr(builtin_browser, "_ALLOW_HTTP_FOR_TESTS", False)
    monkeypatch.setattr(builtin_browser, "_EXTRA_ALLOWED_HOSTS", frozenset())

    assert not builtin_browser._is_allowed_download_url(
        "http://archive.mozilla.org/pub/firefox/releases/140.9.0esr/SHA256SUMS"
    )
    assert not builtin_browser._is_allowed_download_url("https://evil.example.com/firefox.tar.xz")
    with pytest.raises(builtin_browser.BuiltinBrowserError, match="白名单"):
        builtin_browser._open_strict_url(
            "http://archive.mozilla.org/pub/firefox/releases/140.9.0esr/SHA256SUMS",
            timeout=5.0,
        )

    # Allowed production hosts pass.
    for ok_url in (
        "https://product-details.mozilla.org/1.0/firefox_versions.json",
        "https://archive.mozilla.org/pub/firefox/releases/140.9.0esr/SHA256SUMS",
        "https://download-installer.cdn.mozilla.net/pub/firefox/releases/140.9.0esr/file.tar.xz",
    ):
        assert builtin_browser._is_allowed_download_url(ok_url) is True

    # Redirect to non-allowlisted host must be rejected by _StrictDownloadRedirectHandler.
    monkeypatch.setattr(builtin_browser, "_ALLOW_HTTP_FOR_TESTS", True)
    monkeypatch.setattr(builtin_browser, "_EXTRA_ALLOWED_HOSTS", frozenset({"127.0.0.1"}))
    mock_mozilla.redirects["/1.0/firefox_versions.json"] = "https://evil.example.com/steal.json"
    with pytest.raises(builtin_browser.BuiltinBrowserError, match="白名单"):
        builtin_browser.resolve_latest()


def test_locale_allowlist_validation_and_http_400(tmp_path: Path, mock_mozilla: _MockMozillaServer) -> None:
    from starlette.testclient import TestClient
    from cosmos_mcp.core.config import ensure_initialized
    from cosmos_mcp.launcher.app import create_standalone_app

    for ok_loc in ("en-US", "zh-CN", "ja", "ast"):
        assert builtin_browser._validate_locale(ok_loc) == ok_loc

    for bad_loc in ("../etc", "en_US", "en-us", "EN-US", "en-US/../../x", "a", "123", "en-USA"):
        with pytest.raises(ValueError, match="语言代码"):
            builtin_browser._validate_locale(bad_loc)

    st_dir = tmp_path / "state"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    ensure_initialized(st_dir, public_url="", workspace_roots=[str(ws_dir)])
    port = 18979
    app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
    with TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53129)) as client:
        csrf = client.get("/api/studio/state").json()["csrf_token"]
        headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}
        r1 = client.post("/api/studio/builtin-browser/install", headers=headers, json={"locale": "../bad"})
        assert r1.status_code == 400
        r2 = client.post("/api/studio/builtin-browser/check-update", headers=headers, json={"locale": "bad_locale"})
        assert r2.status_code == 400


def test_part_renamed_before_extract(tmp_path: Path, mock_mozilla: _MockMozillaServer, monkeypatch: pytest.MonkeyPatch) -> None:
    plat = builtin_browser.detect_platform()
    mock_mozilla.set_version("140.9.0esr")
    mock_mozilla.add_release("140.9.0esr", plat, "en-US", "firefox-140.9.0esr.tar.xz", _build_fake_firefox_tar_xz())

    seen_paths: list[Path] = []
    real_extract = builtin_browser._extract_linux_tar_xz

    def _spy_extract(archive_path: Path, dest_dir: Path) -> Path:
        seen_paths.append(archive_path)
        assert not archive_path.name.endswith(".part")
        assert archive_path.name == "firefox-140.9.0esr.tar.xz"
        assert archive_path.exists()
        assert not archive_path.with_name(archive_path.name + ".part").exists()
        return real_extract(archive_path, dest_dir)

    monkeypatch.setattr(builtin_browser, "_extract_linux_tar_xz", _spy_extract)
    builtin_browser.start_install(tmp_path, locale="en-US")
    job = builtin_browser.wait_for_install(tmp_path, timeout=15.0)
    assert job["status"] == "done"
    assert len(seen_paths) == 1
    assert not seen_paths[0].exists()  # cleaned up after install


def test_cross_process_lock_no_overwrite_and_status_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import sys

    root = builtin_browser._root(tmp_path)
    builtin_browser._esr_dir(root).mkdir(parents=True, exist_ok=True)
    lock_path = builtin_browser._install_lock_path(root)
    # Seed an in-progress install_job.json written by "another process".
    builtin_browser._update_job(
        root,
        status="downloading",
        bytes=42,
        total=100,
        version="140.9.0esr",
        message="other-process-downloading",
        error="",
    )
    # Clear in-memory cache so get_status reads from disk as another process would.
    with builtin_browser._JOB_LOCK:
        builtin_browser._JOBS_BY_STATE.pop(builtin_browser._state_key(root), None)

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import sys, time; "
                "from cosmos_mcp.core.fs_tx import get_file_lock; "
                "lk = get_file_lock(sys.argv[1]); "
                "lk.acquire(timeout=2.0); "
                "print('LOCKED', flush=True); "
                "time.sleep(30)"
            ),
            str(lock_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "LOCKED"

        # While another process holds .install.lock, get_status must NOT mark interrupted.
        st_locked = builtin_browser.get_status(tmp_path)
        assert st_locked["job"]["status"] == "downloading"
        assert st_locked["job"]["message"] == "other-process-downloading"

        # _install_worker hitting TimeoutError must return without overwriting install_job.json.
        monkeypatch.setattr(builtin_browser, "_INSTALL_LOCK_WAIT_SECONDS", 0.1)
        builtin_browser._install_worker(root, locale="en-US", timeout=5.0)
        st_after = builtin_browser.get_status(tmp_path)
        assert st_after["job"]["status"] == "downloading"
        assert st_after["job"]["message"] == "other-process-downloading"
    finally:
        holder.terminate()
        holder.wait(timeout=5)

    # Once lock is released and no local thread is alive, get_status marks it interrupted.
    st_free = builtin_browser.get_status(tmp_path)
    assert st_free["job"]["status"] == "error"
    assert "中断" in st_free["job"]["message"]


def test_uninstall_and_prune_protect_running_esr_process(
    tmp_path: Path, mock_mozilla: _MockMozillaServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    plat = builtin_browser.detect_platform()
    mock_mozilla.set_version("140.9.0esr")
    mock_mozilla.add_release("140.9.0esr", plat, "en-US", "firefox-140.9.0esr.tar.xz", _build_fake_firefox_tar_xz())
    builtin_browser.start_install(tmp_path, locale="en-US")
    assert builtin_browser.wait_for_install(tmp_path, timeout=15.0)["status"] == "done"

    v9_dir = (builtin_browser._esr_dir(builtin_browser._root(tmp_path)) / "140.9.0esr").resolve()
    monkeypatch.setattr(builtin_browser, "_find_running_esr_version_dirs", lambda root: {"140.9.0esr"})

    # Uninstall must refuse when a process is running under firefox-esr/.
    with pytest.raises(ValueError, match="在运行"):
        builtin_browser.uninstall(tmp_path)
    assert v9_dir.exists()

    # Same-version reinstall must fail cleanly instead of replacing an in-use dir.
    builtin_browser.start_install(tmp_path, locale="en-US")
    job_same = builtin_browser.wait_for_install(tmp_path, timeout=15.0)
    assert job_same["status"] == "error"
    assert "在运行" in job_same["error"]

    # Upgrade to newer versions must NOT prune the still-running v9_dir.
    for ver in ("140.10.0esr", "140.11.0esr", "140.12.0esr"):
        mock_mozilla.set_version(ver)
        mock_mozilla.add_release(ver, plat, "en-US", f"firefox-{ver}.tar.xz", _build_fake_firefox_tar_xz())
        builtin_browser.start_install(tmp_path, locale="en-US")
        assert builtin_browser.wait_for_install(tmp_path, timeout=15.0)["status"] == "done"
    assert v9_dir.exists()


def test_controlled_chinese_errors_no_raw_urlerror_or_path_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.error

    def _boom_open(self, req, timeout=None):  # noqa: ARG001
        raise urllib.error.URLError("proxy http://alice:supersecret@10.0.0.1:8080/private refused")

    monkeypatch.setattr(builtin_browser.urllib.request.OpenerDirector, "open", _boom_open)
    with pytest.raises(builtin_browser.BuiltinBrowserError) as exc_info:
        builtin_browser.resolve_latest()
    msg = str(exc_info.value)
    assert "supersecret" not in msg
    assert "10.0.0.1" not in msg
    assert "无法连接" in msg or "网络" in msg


def test_report_quota_exhausted_previous_account_includes_launch_fields(
    tmp_path: Path, mock_mozilla: _MockMozillaServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    plat = builtin_browser.detect_platform()
    mock_mozilla.set_version("140.9.0esr")
    mock_mozilla.add_release("140.9.0esr", plat, "en-US", "firefox-140.9.0esr.tar.xz", _build_fake_firefox_tar_xz())
    builtin_browser.start_install(tmp_path, locale="en-US")
    assert builtin_browser.wait_for_install(tmp_path, timeout=15.0)["status"] == "done"

    monkeypatch.setattr(dot_account_pool, "_debug_port_in_use", lambda port: False)
    a1 = dot_account_pool.upsert_account(tmp_path, {"label": "A1", "browser": "builtin"})["account"]
    dot_account_pool.upsert_account(tmp_path, {"label": "A2", "browser": "builtin"})

    res = dot_account_pool.report_quota_exhausted(tmp_path, a1["id"], reason="limit")
    prev = res["previous_account"]
    assert prev is not None
    assert prev["executable"]
    assert "window_running" in prev
    assert "automation_ready" in prev


def test_resolve_slot_executable_ignores_untrusted_dict_field(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(builtin_browser, "get_builtin_executable", lambda state_dir=None: None)
    assert dot_account_pool._resolve_slot_executable({"browser": "builtin", "executable": "/bin/sh"}, None) == ""


def test_bundled_dotctl_cmd_launch_login_guard_and_slot_dot_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dotctl_path = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/bundled/dot_agent/dotctl.py"
    spec = importlib.util.spec_from_file_location("bundled_dotctl_r2_mod", dotctl_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    prof = tmp_path / "prof"
    prof.mkdir()
    fake_exe = tmp_path / "firefox"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_exe.chmod(0o755)

    monkeypatch.setattr(mod, "PROFILE", prof)
    monkeypatch.setattr(mod, "BROWSER", "builtin")
    monkeypatch.setattr(mod, "SLOT_EXECUTABLE", str(fake_exe))
    monkeypatch.setattr(mod, "SLOT_DOT_URL", "https://chatgpt.com/dots/slot-specific")
    monkeypatch.setattr(mod, "port_open", lambda: False)
    monkeypatch.setattr(mod, "profile_pids", lambda: [12345])
    monkeypatch.setattr(mod, "_profile_locked", lambda: False)

    # Open login window without debug port -> NeedHuman with Chinese prompt.
    with pytest.raises(mod.NeedHuman, match="登录窗口还开着"):
        mod.cmd_launch(settle=0)

    # No cookies.sqlite -> NeedHuman asking to login in Studio first.
    monkeypatch.setattr(mod, "profile_pids", lambda: [])
    with pytest.raises(mod.NeedHuman, match="这个账号还没登录"):
        mod.cmd_launch(settle=0)

    # With cookies.sqlite present, cmd_launch uses SLOT_DOT_URL (item 11).
    (prof / "cookies.sqlite").write_bytes(b"sqlite")
    popen_calls: list[list[str]] = []
    monkeypatch.setattr(mod.subprocess, "Popen", lambda argv, **kw: popen_calls.append(list(argv)))
    open_seq = iter([False, True])
    monkeypatch.setattr(mod, "port_open", lambda: next(open_seq, True))
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    assert mod.cmd_launch(settle=0) == mod.EXIT_DONE
    assert popen_calls and popen_calls[0][-1] == "https://chatgpt.com/dots/slot-specific"


def test_dot_pool_ui_serial_polling_and_login_labels() -> None:
    js_path = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/studio/static/dot-pool-ui.js"
    src = js_path.read_text(encoding="utf-8")
    assert "setInterval" not in src
    assert "setTimeout(runBbPollOnce" in src
    assert "bbPollToken" in src
    assert "bbPollFailCount" in src
    assert "状态刷新失败，请点刷新" in src
    assert 'addEventListener("pagehide"' in src
    assert 'addEventListener("visibilitychange"' in src
    assert 'mode: "login"' in src
    assert '"登录窗口已打开"' in src
    assert '"运行中（自动化）"' in src
    assert '}, "登录")' in src


@pytest.mark.skipif(os.name == "nt", reason="POSIX SingletonLock symlink semantics")
def test_chrome_edge_singleton_lock_profile_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    res = dot_account_pool.upsert_account(
        tmp_path, {"label": "Chrome号", "browser": "chrome", "debug_port": 9451}
    )
    acc = res["account"]
    prof = Path(acc["profile_dir"])
    prof.mkdir(parents=True, exist_ok=True)
    singleton = prof / "SingletonLock"

    # Point to own live PID on current host -> True.
    singleton.symlink_to(f"{socket.gethostname()}-{os.getpid()}")
    assert dot_account_pool._profile_in_use(prof, browser="chrome") is True
    assert dot_account_pool._profile_in_use(prof, browser="edge") is True
    assert dot_account_pool._profile_in_use(prof, browser="firefox") is False

    status = dot_account_pool.get_pool_status(tmp_path)
    slot = next(a for a in status["accounts"] if a["id"] == acc["id"])
    assert slot["window_running"] is True
    assert slot["automation_ready"] is False

    r_dup = dot_account_pool.launch_account_browser(tmp_path, acc["id"])
    assert r_dup["launched"] is False
    assert r_dup.get("already_running") is True

    # Point to a non-existent PID -> False.
    singleton.unlink()
    singleton.symlink_to(f"{socket.gethostname()}-99999999")
    real_kill = os.kill

    def _fake_kill(pid: int, sig: int) -> None:
        if pid == 99999999:
            raise ProcessLookupError
        real_kill(pid, sig)

    monkeypatch.setattr(dot_account_pool.os, "kill", _fake_kill)
    assert dot_account_pool._profile_in_use(prof, browser="chrome") is False

    # Different hostname -> False.
    singleton.unlink()
    singleton.symlink_to(f"other-host.invalid-{os.getpid()}")
    assert dot_account_pool._profile_in_use(prof, browser="chrome") is False


def test_pool_probes_outside_lock_and_no_duplicate_probing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib

    fake_exe = tmp_path / "browsers" / "firefox-esr" / "140.9.0esr" / "firefox" / "firefox"
    fake_exe.parent.mkdir(parents=True, exist_ok=True)
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_exe.chmod(0o755)

    real_lock = dot_account_pool.get_file_lock
    lock_depth = 0

    @contextlib.contextmanager
    def _tracked_lock(path: Path):
        nonlocal lock_depth
        with real_lock(path):
            lock_depth += 1
            try:
                yield
            finally:
                lock_depth -= 1

    port_calls: list[tuple[int, int]] = []
    exe_calls: list[int] = []

    def _tracked_port(port: int) -> bool:
        port_calls.append((port, lock_depth))
        return False

    def _tracked_exe(state_dir: str | Path | None = None) -> Path | None:
        exe_calls.append(lock_depth)
        return fake_exe

    monkeypatch.setattr(dot_account_pool, "get_file_lock", _tracked_lock)
    monkeypatch.setattr(dot_account_pool, "_debug_port_in_use", _tracked_port)
    monkeypatch.setattr(builtin_browser, "get_builtin_executable", _tracked_exe)

    a1 = dot_account_pool.upsert_account(tmp_path, {"label": "号1", "browser": "builtin", "debug_port": 9461})["account"]
    a2 = dot_account_pool.upsert_account(tmp_path, {"label": "号2", "browser": "builtin", "debug_port": 9462})["account"]

    def _reset() -> None:
        port_calls.clear()
        exe_calls.clear()

    # get_pool_status: 2 slots -> 2 port probes, 1 exe lookup, all outside lock.
    _reset()
    dot_account_pool.get_pool_status(tmp_path)
    assert len(port_calls) == 2 and all(d == 0 for _, d in port_calls)
    assert exe_calls == [0]

    # upsert_account (update): extracts target from pool, no extra probe.
    _reset()
    dot_account_pool.upsert_account(tmp_path, {"id": a1["id"], "label": "号1改"})
    assert len(port_calls) == 2 and all(d == 0 for _, d in port_calls)
    assert exe_calls == [0]

    # Default policy separately checks the inactive slot before building
    # the response. That check and both status probes must be outside the lock.
    _reset()
    dot_account_pool.activate_account(tmp_path, a2["id"])
    assert port_calls[0] == (9461, 0) and sorted(port_calls[1:]) == [(9461, 0), (9462, 0)]
    assert exe_calls == [0]

    # Isolate status construction from the optional stop-inactive check.
    dot_account_pool.update_pool_settings(tmp_path, {"keep_only_active_running": False})
    _reset()
    dot_account_pool.activate_account(tmp_path, a2["id"])
    assert sorted(port_calls) == [(9461, 0), (9462, 0)]
    assert exe_calls == [0]

    # report_limit: reuses report_quota_exhausted pool, no second get_pool_status.
    _reset()
    lim = dot_account_pool.report_limit(tmp_path, {"account_id": a2["id"], "reason": "test"})
    assert lim["ok"] is True and lim["pool"]["ok"] is True
    assert len(port_calls) == 2 and all(d == 0 for _, d in port_calls)
    assert exe_calls == [0]

    # recover_account: extracts target from pool, no extra probe.
    _reset()
    dot_account_pool.recover_account(tmp_path, a2["id"])
    assert len(port_calls) == 2 and all(d == 0 for _, d in port_calls)
    assert exe_calls == [0]

    # resolve_active_account & update_pool_settings & delete_account: all outside lock.
    _reset()
    assert dot_account_pool.resolve_active_account(tmp_path) is not None
    assert len(port_calls) == 1 and port_calls[0][1] == 0
    assert exe_calls == [0]

    _reset()
    dot_account_pool.update_pool_settings(tmp_path, {"auto_switch": False})
    assert len(port_calls) == 2 and all(d == 0 for _, d in port_calls)
    assert exe_calls == [0]

    _reset()
    dot_account_pool.delete_account(tmp_path, a2["id"])
    assert len(port_calls) == 1 and port_calls[0][1] == 0
    assert exe_calls == [0]


def test_macos_find_running_esr_ps_literal_special_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    state_dir = tmp_path / "state+dir(1)"
    ver_dir = state_dir / "browsers" / "firefox-esr" / "140.9.0esr"
    ver_dir.mkdir(parents=True, exist_ok=True)
    esr_res = (state_dir / "browsers" / "firefox-esr").resolve()

    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        stdout = (
            f"  4242 {esr_res}/140.9.0esr/Firefox.app/Contents/MacOS/firefox -profile /tmp/p\n"
            "  9999 /usr/bin/python3 unrelated.py\n"
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(builtin_browser.sys, "platform", "darwin")
    monkeypatch.setattr(builtin_browser.subprocess, "run", _fake_run)

    found = builtin_browser._find_running_esr_version_dirs(state_dir)
    assert seen_cmds == [["ps", "-axo", "pid=,args="]]
    assert found == {"140.9.0esr"}


def test_bundled_dotctl_profile_pids_escaped_and_excludes_self(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import re
    import subprocess

    dotctl_path = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/bundled/dot_agent/dotctl.py"
    spec = importlib.util.spec_from_file_location("bundled_dotctl_r3_mod", dotctl_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    prof = tmp_path / "prof+1(a)"
    monkeypatch.setattr(mod, "PROFILE", prof)
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{os.getpid()}\n54321\n", stderr="")

    from types import SimpleNamespace

    monkeypatch.setattr(mod, "os", SimpleNamespace(name="posix", getpid=os.getpid))
    monkeypatch.setattr(mod.subprocess, "run", _fake_run)
    pids = mod.profile_pids()
    assert pids == [54321]
    assert seen_cmds == [
        ["pgrep", "-f", f"firefox.*-profile {re.escape(str(prof))}($|[[:space:]])"]
    ]


def test_r24_portable_cli_uses_profile_lock_when_pgrep_unavailable(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import sys

    source = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/bundled/dot_agent/dotctl.py"
    spec = importlib.util.spec_from_file_location("portable_dotctl", source)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    prof = tmp_path / "profile"
    prof.mkdir()
    (prof / "cookies.sqlite").touch()
    executable = tmp_path / "offline-browser"
    executable.touch()
    platform = SimpleNamespace(**vars(os))
    platform.kill = lambda *a: pytest.fail("unexpected process signal")
    monkeypatch.setattr(mod, "os", platform)
    monkeypatch.setattr(mod, "PROFILE", prof)
    monkeypatch.setattr(mod, "CONF", tmp_path / "absent.json")
    monkeypatch.setattr(mod, "SLOT_EXECUTABLE", str(executable))
    monkeypatch.setattr(mod, "configure_runtime", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "read_busy", lambda: False)
    monkeypatch.setattr(mod, "_maybe_auto_minimize_automation", lambda: None)
    monkeypatch.setattr(mod.time, "sleep", lambda *a: None)
    monkeypatch.delenv("DOTBOT_FIREFOX_BIN", raising=False)
    starts = []
    monkeypatch.setattr(mod, "port_open", lambda: bool(starts))
    monkeypatch.setattr(mod.subprocess, "Popen", lambda argv, **kw: starts.append(argv))

    def no_pgrep(argv, **kw):
        assert argv[0] == "pgrep" and platform.name != "nt"
        raise FileNotFoundError("no pgrep")

    monkeypatch.setattr(mod.subprocess, "run", no_pgrep)
    for system in ("nt", "posix"):
        platform.name = system
        lock = prof / ("parent.lock" if system == "nt" else ".parentlock")
        for browser in ("firefox", "builtin"):
            monkeypatch.setattr(mod, "BROWSER", browser)
            for cmd in ("launch", "restart"):
                monkeypatch.setattr(sys, "argv", ["dotctl", cmd])
                starts.clear()
                assert mod.main() == mod.EXIT_DONE and len(starts) == 1
                assert starts[0][0] == str(executable)
                starts.clear()
                lock.touch()
                for error in (PermissionError, OSError):
                    def unavailable(*a, **kw):
                        raise error("occupied or unknown")

                    platform.open = unavailable
                    assert mod.main() == mod.EXIT_HUMAN and not starts
                platform.open = os.open
                lock.unlink()


def test_build_strict_opener_minimal_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.request

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
    opener_https = builtin_browser._build_strict_opener(allow_http=False)
    types_https = {type(h) for h in opener_https.handlers}
    assert urllib.request.HTTPSHandler in types_https
    assert urllib.request.ProxyHandler in types_https
    assert builtin_browser._StrictDownloadRedirectHandler in types_https
    assert urllib.request.HTTPErrorProcessor in types_https
    assert urllib.request.HTTPDefaultErrorHandler in types_https
    assert urllib.request.HTTPHandler not in types_https
    assert urllib.request.FileHandler not in types_https
    assert urllib.request.FTPHandler not in types_https
    assert urllib.request.DataHandler not in types_https

    opener_http = builtin_browser._build_strict_opener(allow_http=True)
    types_http = {type(h) for h in opener_http.handlers}
    assert urllib.request.HTTPHandler in types_http
    assert urllib.request.FileHandler not in types_http
    assert urllib.request.FTPHandler not in types_http
    assert urllib.request.DataHandler not in types_http


def test_studio_css_hidden_rule_and_dot_pool_ui_install_reset() -> None:
    repo = Path(__file__).resolve().parents[1]
    css_src = (repo / "src/cosmos_mcp/studio/static/studio.css").read_text(encoding="utf-8")
    assert "[hidden] {\n  display: none !important;\n}" in css_src

    js_src = (repo / "src/cosmos_mcp/studio/static/dot-pool-ui.js").read_text(encoding="utf-8")
    assert "bbReqSeq" in js_src
    assert 'bbInstallBtn.textContent = "安装内置浏览器";' in js_src
    assert "bbInstallBtn.disabled = false;" in js_src
    assert "if (!bbPollInFlight) runBbPollOnce();" in js_src


def test_get_status_rechecks_finished_job_and_handles_resolving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    ver = "153.9.0esr"
    exe = state / "browsers" / "firefox-esr" / ver / "firefox" / "firefox"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    cur_json = state / "browsers" / "firefox-esr" / "current.json"
    cur_json.write_text(
        json.dumps({"version": ver, "locale": "zh-CN", "executable": str(exe)}),
        encoding="utf-8",
    )

    # Simulate worker finishing between first snapshot ("extracting") and lock release.
    snaps = iter(
        [
            {"status": "extracting", "version": ver, "percent": 100, "message": "正在解压…", "error": ""},
            {"status": "done", "version": ver, "percent": 100, "message": "安装完成", "error": ""},
        ]
    )
    monkeypatch.setattr(builtin_browser, "_get_job_snapshot", lambda _root: next(snaps))
    monkeypatch.setattr(builtin_browser, "_is_install_lock_held", lambda _root: False)

    status = builtin_browser.get_status(state)
    assert status["installed"] is True
    assert status["version"] == ver
    assert status["job"]["status"] == "done"

    # Stale "resolving" job with no active thread/lock should transition to error.
    monkeypatch.setattr(
        builtin_browser,
        "_get_job_snapshot",
        lambda _root: {"status": "resolving", "version": "", "percent": 0, "message": "", "error": ""},
    )
    status_stale = builtin_browser.get_status(state)
    assert status_stale["job"]["status"] == "error"
    assert "中断" in status_stale["job"]["message"]


def test_builtin_browser_ui_install_hides_button_after_completion(
    tmp_path: Path, mock_mozilla: _MockMozillaServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _studio_driver import LiveStudioServer, StudioPageDriver
    from cosmos_mcp.packs.browser import find_system_chromium_binary

    browser_exe = os.environ.get("COSMOS_BROWSER_PATH") or find_system_chromium_binary()
    if not browser_exe or not Path(browser_exe).is_file():
        pytest.skip("No local Chromium binary available for headless Studio UI verification")

    state_dir = tmp_path / "studio_state"
    ws_dir = tmp_path / "studio_ws"
    prof_dir = tmp_path / "cdp_profile"
    state_dir.mkdir(parents=True, exist_ok=True)
    ws_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    (tmp_path / "fake_home").mkdir(parents=True, exist_ok=True)

    plat = builtin_browser.detect_platform()
    ver = "153.9.0esr"
    filename = f"firefox-{ver}.tar.xz"
    tar_bytes = _build_fake_firefox_tar_xz()
    mock_mozilla.set_version(ver)
    mock_mozilla.add_release(ver, plat, "zh-CN", filename, tar_bytes)
    mock_mozilla.delay_paths[f"/pub/firefox/releases/{ver}/{plat}/zh-CN/{filename}"] = 1.2

    with LiveStudioServer(state_dir, ws_dir, tunnel_mode="local") as srv:
        with StudioPageDriver(prof_dir, browser_exe=browser_exe) as page:
            page.set_viewport(1440, 900)
            page.goto(f"{srv.base_url}/studio")

            # Wait for initial uninstalled state in built-in browser bar.
            page.wait_until(
                """() => {
                    const st = document.getElementById('dot-bb-status-text');
                    const btn = document.getElementById('dot-bb-install-btn');
                    return Boolean(st && btn && st.textContent.includes('未安装') && !btn.hidden && !btn.disabled);
                }""",
                timeout_sec=10.0,
                description="initial built-in browser uninstalled state",
            )

            init_state = page.evaluate(
                """() => {
                    const btn = document.getElementById('dot-bb-install-btn');
                    const uninstall = document.getElementById('dot-bb-uninstall-btn');
                    return {
                        btnHidden: btn.hidden,
                        btnDisplay: getComputedStyle(btn).display,
                        btnText: btn.textContent,
                        uninstallDisplay: getComputedStyle(uninstall).display,
                    };
                }"""
            )
            assert init_state["btnHidden"] is False
            assert init_state["btnDisplay"] != "none"
            assert init_state["btnText"] == "安装内置浏览器"
            assert init_state["uninstallDisplay"] == "none"

            # Click install button and verify active installing state.
            page.evaluate("() => { document.getElementById('dot-bb-install-btn').click(); }")
            page.wait_until(
                """() => {
                    const btn = document.getElementById('dot-bb-install-btn');
                    const prog = document.getElementById('dot-bb-progress');
                    return Boolean(
                        btn && prog &&
                        !btn.hidden &&
                        btn.disabled &&
                        btn.textContent === '安装中…' &&
                        getComputedStyle(btn).display !== 'none' &&
                        getComputedStyle(prog).display !== 'none'
                    );
                }""",
                timeout_sec=6.0,
                description="installing state with disabled 安装中… button and progress bar",
            )

            # Wait for install completion and verify button is actually hidden and reset.
            page.wait_until(
                """(expectedVer) => {
                    const st = document.getElementById('dot-bb-status-text');
                    return Boolean(st && st.textContent.includes('Firefox ESR ' + expectedVer));
                }""",
                arg=ver,
                timeout_sec=15.0,
                description="installed state showing Firefox ESR version",
            )

            done_state = page.evaluate(
                """() => {
                    const btn = document.getElementById('dot-bb-install-btn');
                    const prog = document.getElementById('dot-bb-progress');
                    const chk = document.getElementById('dot-bb-check-update-btn');
                    const uni = document.getElementById('dot-bb-uninstall-btn');
                    const st = document.getElementById('dot-bb-status-text');
                    return {
                        statusText: st ? st.textContent : '',
                        btnHidden: btn.hidden,
                        btnDisabled: btn.disabled,
                        btnText: btn.textContent,
                        btnDisplay: getComputedStyle(btn).display,
                        btnOffsetParentNull: btn.offsetParent === null,
                        progHidden: prog.hidden,
                        progDisplay: getComputedStyle(prog).display,
                        chkHidden: chk.hidden,
                        chkDisplay: getComputedStyle(chk).display,
                        uniHidden: uni.hidden,
                        uniDisplay: getComputedStyle(uni).display,
                    };
                }"""
            )
            assert f"Firefox ESR {ver}" in done_state["statusText"]
            assert done_state["btnHidden"] is True
            assert done_state["btnDisplay"] == "none"
            assert done_state["btnOffsetParentNull"] is True
            assert done_state["btnText"] == "安装内置浏览器"
            assert done_state["btnDisabled"] is False
            assert done_state["progHidden"] is True
            assert done_state["progDisplay"] == "none"
            assert done_state["chkHidden"] is False
            assert done_state["chkDisplay"] != "none"
            assert done_state["uniHidden"] is False
            assert done_state["uniDisplay"] != "none"

            diag = page.get_runtime_diagnostics()
            assert diag["jsErrors"] == [], diag