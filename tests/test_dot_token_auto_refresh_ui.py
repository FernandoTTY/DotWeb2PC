"""Tests for Studio token auto-extract/refresh routes, prompts, UI hooks, and dotctl 401 retry."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import http.server
import importlib.util
import io
import json
from pathlib import Path
import socketserver
import threading
import time
import urllib.error

import pytest

from cosmos_mcp.core import dot_account_pool
from cosmos_mcp.core.dot_api_client import DotApiError

REPO_ROOT = Path(__file__).resolve().parents[1]
DOTCTL_PATH = REPO_ROOT / "src/cosmos_mcp/bundled/dot_agent/dotctl.py"
POOL_UI_JS_PATH = REPO_ROOT / "src/cosmos_mcp/studio/static/dot-pool-ui.js"


def _make_jwt(exp: float, account_id: str = "acct_jwt_1", email: str = "dot@example.com") -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps(
            {
                "exp": int(exp),
                "https://api.openai.com/auth": {"chatgpt_account_id": account_id},
                "https://api.openai.com/profile": {"email": email},
            }
        ).encode()
    ).decode().rstrip("=")
    return f"{header}.{payload}.sigpart123456"


def _make_studio_client(tmp_path: Path, port: int = 18971):
    from starlette.testclient import TestClient
    from cosmos_mcp.core.config import ensure_initialized
    from cosmos_mcp.launcher.app import create_standalone_app

    st_dir = tmp_path / "state"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    init_info = ensure_initialized(st_dir, public_url="", workspace_roots=[str(ws_dir)])
    app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
    local_token = str(
        init_info.get("local_api_token")
        or json.loads((st_dir / "secrets" / "auth.json").read_text(encoding="utf-8")).get("local_api_token")
        or ""
    )
    assert local_token
    client = TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53180))
    return client, local_token, port


def test_studio_extract_token_route_auth_params_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []

    def fake_extract(state_dir, account_id, *, hidden=True, switch_to_api=False, timeout_sec=60.0):
        calls.append(
            {
                "account_id": account_id,
                "hidden": hidden,
                "switch_to_api": switch_to_api,
                "timeout_sec": timeout_sec,
            }
        )
        return {
            "ok": True,
            "account_id": account_id,
            "switched_to_api": switch_to_api,
            "room_id": "room_extracted_1",
            "dot_id": "dot_1",
            "token_expires_at": "2026-12-20T00:00:00Z",
            "account": {"id": account_id, "browser": "api" if switch_to_api else "builtin"},
            "pool": {"ok": True, "accounts": []},
            "error_code": "",
            "error": "",
        }

    monkeypatch.setattr(dot_account_pool, "extract_account_api_token_via_browser", fake_extract, raising=False)

    client, local_token, port = _make_studio_client(tmp_path, port=18971)
    with client:
        # Unauthenticated request must be rejected.
        assert client.post("/api/studio/dot-pool/accounts/acc1/extract-token", json={}).status_code == 403

        csrf = client.get("/api/studio/state").json()["csrf_token"]
        csrf_headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}
        bearer_headers = {"Authorization": f"Bearer {local_token}"}

        # Empty body uses defaults hidden=True, switch_to_api=False.
        r1 = client.post("/api/studio/dot-pool/accounts/acc1/extract-token", headers=csrf_headers)
        assert r1.status_code == 200
        assert r1.json()["room_id"] == "room_extracted_1"
        assert calls[-1] == {
            "account_id": "acc1",
            "hidden": True,
            "switch_to_api": False,
            "timeout_sec": 60.0,
        }

        # Explicit options with Bearer auth.
        r2 = client.post(
            "/api/studio/dot-pool/accounts/acc2/extract-token",
            headers=bearer_headers,
            json={"hidden": False, "switch_to_api": True, "timeout_sec": 45.5},
        )
        assert r2.status_code == 200
        assert r2.json()["switched_to_api"] is True
        assert calls[-1] == {
            "account_id": "acc2",
            "hidden": False,
            "switch_to_api": True,
            "timeout_sec": 45.5,
        }

        # Invalid option types rejected with 400.
        assert (
            client.post(
                "/api/studio/dot-pool/accounts/acc2/extract-token",
                headers=csrf_headers,
                json={"hidden": "true"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/studio/dot-pool/accounts/acc2/extract-token",
                headers=csrf_headers,
                json={"switch_to_api": 1},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/studio/dot-pool/accounts/acc2/extract-token",
                headers=csrf_headers,
                json={"timeout_sec": 0},
            ).status_code
            == 400
        )

        # Sensitive token inside DotApiError / ValueError must be redacted.
        secret_jwt = _make_jwt(time.time() + 3600)

        def fail_api(*args, **kwargs):
            raise DotApiError(f"failed with Authorization: Bearer {secret_jwt}", status=502)

        monkeypatch.setattr(dot_account_pool, "extract_account_api_token_via_browser", fail_api, raising=False)
        r_err = client.post("/api/studio/dot-pool/accounts/acc2/extract-token", headers=csrf_headers, json={})
        assert r_err.status_code == 502
        assert secret_jwt not in r_err.text
        assert r_err.json()["ok"] is False

        def fail_val(*args, **kwargs):
            raise ValueError(f"bad token {secret_jwt}")

        monkeypatch.setattr(dot_account_pool, "extract_account_api_token_via_browser", fail_val, raising=False)
        r_val = client.post("/api/studio/dot-pool/accounts/acc2/extract-token", headers=csrf_headers, json={})
        assert r_val.status_code == 400
        assert secret_jwt not in r_val.text


def test_studio_refresh_auth_settings_and_upsert_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refresh_calls: list[dict] = []
    settings_calls: list[dict] = []
    upsert_calls: list[dict] = []

    def fake_refresh(state_dir, account_id, **kwargs):
        refresh_calls.append({"account_id": account_id, **kwargs})
        return {"ok": True, "account_id": account_id}

    def fake_settings(state_dir, payload):
        settings_calls.append(dict(payload))
        return {"ok": True, "settings": dict(payload)}

    def fake_upsert(state_dir, payload):
        upsert_calls.append(dict(payload))
        return {"ok": True, "account": {"id": "acc_u1", **payload}}

    monkeypatch.setattr(dot_account_pool, "refresh_account_api_token", fake_refresh)
    monkeypatch.setattr(dot_account_pool, "update_pool_settings", fake_settings)
    monkeypatch.setattr(dot_account_pool, "upsert_account", fake_upsert)

    client, local_token, port = _make_studio_client(tmp_path, port=18972)
    with client:
        csrf = client.get("/api/studio/state").json()["csrf_token"]
        csrf_headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}
        bearer_headers = {"Authorization": f"Bearer {local_token}"}

        # refresh-auth default allow_browser_fallback=True
        r1 = client.post("/api/studio/dot-pool/accounts/acc1/refresh-auth", headers=bearer_headers)
        assert r1.status_code == 200
        assert refresh_calls[-1]["allow_browser_fallback"] is True

        # refresh-auth explicit allow_browser_fallback=False
        r2 = client.post(
            "/api/studio/dot-pool/accounts/acc1/refresh-auth",
            headers=bearer_headers,
            json={"allow_browser_fallback": False},
        )
        assert r2.status_code == 200
        assert refresh_calls[-1]["allow_browser_fallback"] is False

        # invalid allow_browser_fallback -> 400
        assert (
            client.post(
                "/api/studio/dot-pool/accounts/acc1/refresh-auth",
                headers=bearer_headers,
                json={"allow_browser_fallback": "yes"},
            ).status_code
            == 400
        )

        # settings passthrough for auto_refresh_tokens & token_refresh_lead_minutes
        rs = client.post(
            "/api/studio/dot-pool/settings",
            headers=csrf_headers,
            json={"auto_refresh_tokens": False, "token_refresh_lead_minutes": 360},
        )
        assert rs.status_code == 200
        assert settings_calls[-1]["auto_refresh_tokens"] is False
        assert settings_calls[-1]["token_refresh_lead_minutes"] == 360

        assert (
            client.post(
                "/api/studio/dot-pool/settings",
                headers=csrf_headers,
                json={"auto_refresh_tokens": "true"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/studio/dot-pool/settings",
                headers=csrf_headers,
                json={"token_refresh_lead_minutes": 0},
            ).status_code
            == 400
        )

        # upsert passthrough for auth_browser
        ru = client.post(
            "/api/studio/dot-pool/accounts",
            headers=csrf_headers,
            json={"label": "API槽位", "browser": "api", "auth_browser": "Builtin"},
        )
        assert ru.status_code == 200
        assert upsert_calls[-1]["auth_browser"] == "builtin"

        assert (
            client.post(
                "/api/studio/dot-pool/accounts",
                headers=csrf_headers,
                json={"label": "API槽位", "browser": "api", "auth_browser": 123},
            ).status_code
            == 400
        )


def test_studio_pool_generation_and_error_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy empty UID/version zero must survive both POST routes, unlike omitted fields."""
    generations = []

    def fake_save(state_dir, *args, **kwargs):
        generations.append({k: v for k, v in kwargs.items() if k.startswith("expected_")})
        if len(args) == 1:  # upsert reports an exception, the other route reports a result
            raise DotApiError("stale", code="ACCOUNT_STALE")
        return {"ok": False, "error_code": "ACCOUNT_STALE", "error": "stale"}

    deletion = {"ok": False, "error": "retained", "deleted_id": ""}
    monkeypatch.setattr(dot_account_pool, "upsert_account", fake_save)
    monkeypatch.setattr(dot_account_pool, "set_account_credentials", fake_save)
    monkeypatch.setattr(dot_account_pool, "delete_account", lambda state_dir, account_id: deletion)

    client, _, port = _make_studio_client(tmp_path)
    with client:
        csrf = client.get("/api/studio/state").json()["csrf_token"]
        headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}
        base = "/api/studio/dot-pool/accounts"
        for url in (base, base + "/slot/credentials"):
            for generation in (
                {},
                {"expected_cred_version": 0},
                {"expected_slot_uid": "", "expected_cred_version": 0},
                {"expected_slot_uid": "uid", "expected_cred_version": 3},
            ):
                r = client.post(url, headers=headers, json={"id": "slot", **generation})
                assert r.status_code == 409 and r.json()["error_code"] == "ACCOUNT_STALE"
                assert generations.pop() == generation
        for code, status in (
            ("CREDENTIAL_DELETE_FAILED", 500),
            ("CREDENTIAL_ROLLBACK_FAILED", 500),
            ("VAULT_KEY_CONFLICT", 409),
        ):
            deletion["error_code"] = code
            r = client.delete(base + "/slot", headers=headers)
            assert r.status_code == status and r.json() == deletion


def test_studio_pool_delete_and_create_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """DELETE binds the displayed generation; creation flags never leak into account fields."""
    calls = []

    def delete(state_dir, account_id, **kwargs):
        calls.append((account_id, kwargs))
        raise DotApiError("changed", code="ACCOUNT_STALE")

    def create(state_dir, payload, **kwargs):
        calls.append((payload, kwargs))
        if kwargs["require_new"]:
            if payload["id"] == "existing":
                raise DotApiError("exists", code="ACCOUNT_EXISTS")
            return {"ok": False, "error_code": "ACCOUNT_EXISTS"}
        return {"ok": True}

    monkeypatch.setattr(dot_account_pool, "delete_account", delete)
    monkeypatch.setattr(dot_account_pool, "upsert_account", create)
    client, _, port = _make_studio_client(tmp_path)
    with client:
        csrf = client.get("/api/studio/state").json()["csrf_token"]
        headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}
        base = "/api/studio/dot-pool/accounts"
        for generation in (
            {}, {"expected_slot_uid": ""}, {"expected_cred_version": 0},
            {"expected_slot_uid": "", "expected_cred_version": 0},
            {"expected_slot_uid": "uid +/?", "expected_cred_version": 12},
        ):
            r = client.delete(base + "/slot", headers=headers, params=generation)
            assert r.status_code == 409 and r.json()["error_code"] == "ACCOUNT_STALE"
            assert calls.pop() == ("slot", generation)
        for version in ("", "-1", "1.0", "NaN", "1&expected_cred_version=2"):
            r = client.delete(base + "/slot?expected_cred_version=" + version, headers=headers)
            assert r.status_code == 400 and not calls
        for slot_id, flag in (("existing", True), ("result", True), ("update", False)):
            r = client.post(base, headers=headers, json={"id": slot_id, "require_new": flag})
            assert calls.pop() == ({"id": slot_id}, {"require_new": flag})
            if flag:
                assert r.status_code == 409 and r.json()["error_code"] == "ACCOUNT_EXISTS"
            else:
                assert r.status_code == 200
        r = client.post(base, headers=headers, json={"id": "slot", "require_new": "false"})
        assert r.status_code == 400 and not calls


def test_prompts_sync_and_legacy_dotctl_sha256() -> None:
    from cosmos_mcp.core.dot_agent_plugin import _LEGACY_BUNDLED_SHA256, build_agent_deploy_prompt
    from cosmos_mcp.studio.routes import _build_dot_prompt

    # Pre-modification dotctl.py SHA-256 must be recorded so managed kits auto-upgrade.
    assert (
        "c0a003886c89611f59c24032ef6c6608669be9291dadfbb6fba5f85612e407d6"
        in _LEGACY_BUNDLED_SHA256["dotctl.py"]
    )

    plugin_prompt = build_agent_deploy_prompt(harness="claude_code", browser="api", pool_accounts=3)["prompt"]
    routes_prompt = _build_dot_prompt(
        {
            "harness": "claude_code",
            "browser": "api",
            "pool_accounts": 3,
            "has_vps": False,
            "has_domain": False,
        },
        tool_prefix="pc",
    )["prompt"]

    for text in (plugin_prompt, routes_prompt):
        assert "内置浏览器" in text
        assert "登录获取凭据" in text
        assert "use_auth_browser" in text
        assert "extract-token" in text
        assert "隐藏浏览器续期" in text
        assert "https://chatgpt.com/api/auth/session" in text


def _load_dotctl(module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, DOTCTL_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeResponse:
    def __init__(self, body: dict | str, status: int = 200, headers: dict | None = None):
        self.status = status
        self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if isinstance(body, dict) else body.encode("utf-8")
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(url: str, code: int, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs={},
        fp=io.BytesIO(body.encode("utf-8")),
    )


@contextlib.contextmanager
def _fake_studio_server(initial_tok: str, refreshed_tok: str, *, refresh_ok: bool = True):
    state = {
        "token": "test-bearer-tok",
        "current_tok": initial_tok,
        "refresh_calls": [],
        "runtime_auth_calls": 0,
    }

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

        def do_GET(self):
            if self.headers.get("Authorization") != f"Bearer {state['token']}":
                self._send(403, {"ok": False, "error": "forbidden"})
                return
            if self.path == "/api/studio/dot-pool/accounts/slot1/runtime-auth":
                state["runtime_auth_calls"] += 1
                self._send(
                    200,
                    {
                        "ok": True,
                        "access_token": state["current_tok"],
                        "cookies": "",
                        "room_id": "room_s1",
                    },
                )
                return
            self._send(404, {"ok": False})

        def do_POST(self):
            if self.headers.get("Authorization") != f"Bearer {state['token']}":
                self._send(403, {"ok": False, "error": "forbidden"})
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            if self.path == "/api/studio/dot-pool/accounts/slot1/refresh-auth":
                state["refresh_calls"].append(body)
                if refresh_ok:
                    state["current_tok"] = refreshed_tok
                    self._send(200, {"ok": True})
                else:
                    self._send(502, {"ok": False, "error": "browser refresh failed"})
                return
            self._send(404, {"ok": False})

    class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = _Srv(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        srv.shutdown()
        srv.server_close()


def test_dotctl_api_driver_401_triggers_studio_browser_fallback_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_dotctl("dotctl_401_studio_refresh")
    tok1 = _make_jwt(time.time() + 3600, account_id="acct_1")
    tok2 = _make_jwt(time.time() + 7200, account_id="acct_1")
    real_urlopen = mod.urllib.request.urlopen
    tbo_calls = {"n": 0}

    def fake_urlopen(req, timeout=30, context=None):
        url = req.full_url
        if url.startswith("http://127.0.0.1:"):
            return real_urlopen(req, timeout=timeout, context=context)
        if "/backend-api/tbo?" in url:
            tbo_calls["n"] += 1
            if tbo_calls["n"] == 1:
                assert req.headers.get("Authorization") == f"Bearer {tok1}"
                raise _http_error(url, 401, '{"error_code":"AUTH_EXPIRED"}')
            assert req.headers.get("Authorization") == f"Bearer {tok2}"
            return _FakeResponse({"items": [{"id": "d1", "messaging_room_id": "room_s1", "status": "active"}]})
        raise AssertionError(f"Unexpected URL: {url}")

    with _fake_studio_server(tok1, tok2, refresh_ok=True) as (studio_url, state):
        monkeypatch.setattr(mod, "STUDIO_URL", studio_url)
        monkeypatch.setattr(mod, "STUDIO_TOKEN", state["token"])
        monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)

        async def run():
            async with mod.DotApiDriver(account_id="slot1") as drv:
                dots = await drv.list_dots()
                assert len(dots) == 1
                assert drv.auth["access_token"] == tok2

        asyncio.run(run())

    assert tbo_calls["n"] == 2
    assert state["refresh_calls"] == [{"allow_browser_fallback": True}]
    assert state["runtime_auth_calls"] == 2


def test_dotctl_api_driver_expiring_token_triggers_studio_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_dotctl("dotctl_expiring_studio_refresh")
    tok_old = _make_jwt(time.time() + 10, account_id="acct_1")
    tok_new = _make_jwt(time.time() + 7200, account_id="acct_1")
    real_urlopen = mod.urllib.request.urlopen

    def fake_urlopen(req, timeout=30, context=None):
        url = req.full_url
        if url.startswith("http://127.0.0.1:"):
            return real_urlopen(req, timeout=timeout, context=context)
        if "/backend-api/tbo?" in url:
            assert req.headers.get("Authorization") == f"Bearer {tok_new}"
            return _FakeResponse({"items": [{"id": "d1", "messaging_room_id": "room_s1", "status": "active"}]})
        raise AssertionError(f"Unexpected URL: {url}")

    with _fake_studio_server(tok_old, tok_new, refresh_ok=True) as (studio_url, state):
        monkeypatch.setattr(mod, "STUDIO_URL", studio_url)
        monkeypatch.setattr(mod, "STUDIO_TOKEN", state["token"])
        monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)

        async def run():
            async with mod.DotApiDriver(account_id="slot1") as drv:
                dots = await drv.list_dots()
                assert len(dots) == 1
                assert drv.auth["access_token"] == tok_new

        asyncio.run(run())

    assert state["refresh_calls"] == [{"allow_browser_fallback": True}]
    assert state["runtime_auth_calls"] == 2


def test_dotctl_api_driver_401_raises_need_human_when_studio_refresh_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_dotctl("dotctl_401_studio_fail")
    tok1 = _make_jwt(time.time() + 3600, account_id="acct_1")
    real_urlopen = mod.urllib.request.urlopen

    def fake_urlopen(req, timeout=30, context=None):
        url = req.full_url
        if url.startswith("http://127.0.0.1:"):
            return real_urlopen(req, timeout=timeout, context=context)
        if "/backend-api/tbo?" in url:
            raise _http_error(url, 401, '{"detail":"expired"}')
        raise AssertionError(f"Unexpected URL: {url}")

    with _fake_studio_server(tok1, tok1, refresh_ok=False) as (studio_url, state):
        monkeypatch.setattr(mod, "STUDIO_URL", studio_url)
        monkeypatch.setattr(mod, "STUDIO_TOKEN", state["token"])
        monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)

        async def run():
            async with mod.DotApiDriver(account_id="slot1") as drv:
                with pytest.raises(mod.NeedHuman):
                    await drv.list_dots()

        asyncio.run(run())

    assert state["refresh_calls"] == [{"allow_browser_fallback": True}]


def test_dot_pool_ui_js_contains_auto_refresh_and_expiry_unknown_hooks() -> None:
    js = POOL_UI_JS_PATH.read_text(encoding="utf-8")
    for needle in (
        "/extract-token",
        "提取 Token 转 API",
        "隐藏续期 Token",
        "auto_refresh_tokens",
        "Token 到期前自动隐藏续期",
        "token_refresh_lead_minutes",
        "token_expiry_unknown",
        "到期时间未知",
        "last_token_refresh_at",
        "last_token_refresh_error",
        "auth_browser",
        "can_auto_extract_token",
        "editSessionSeq",
        "credSessionSeq",
        "busyCount",
        "poolReqSeq",
    ):
        assert needle in js, f"Missing expected UI token: {needle}"


def test_dot_pool_ui_async_session_isolation_busy_refcount_and_out_of_order_refresh() -> None:
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    harness = r"""
const fs = require("fs");
const assert = require("assert");
const uiPath = process.argv[1];
const code = fs.readFileSync(uiPath, "utf8");

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.className = "";
    this.textContent = "";
    this.value = "";
    this.checked = false;
    this.hidden = false;
    this.disabled = false;
    this.id = "";
    this.files = [];
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "hidden") this.hidden = true;
  }
  getAttribute(k) { return this.attributes[k] || null; }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  dispatch(type, ev = {}) {
    ev.preventDefault = ev.preventDefault || (() => {});
    for (const fn of (this.listeners[type] || [])) fn(ev);
  }
  append(...nodes) {
    for (const n of nodes) {
      if (typeof n === "string") {
        const t = new FakeNode("#text");
        t.textContent = n;
        t.parentNode = this;
        this.children.push(t);
      } else if (n) {
        n.parentNode = this;
        this.children.push(n);
      }
    }
  }
  before(node) {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    node.parentNode = this.parentNode;
    this.parentNode.children.splice(Math.max(0, idx), 0, node);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  focus() {}
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      for (const c of node.children) {
        if (sel === "button" && c.tagName === "BUTTON") out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
}

const body = new FakeNode("body");
const summaryBtn = new FakeNode("button");
summaryBtn.id = "dot-summary-open-btn";
body.append(summaryBtn);
const toastBanner = new FakeNode("div");
toastBanner.id = "toast-banner";
body.append(toastBanner);

function findById(root, id) {
  if (root.id === id) return root;
  for (const c of root.children) {
    const found = findById(c, id);
    if (found) return found;
  }
  return null;
}

global.Node = FakeNode;
global.window = {
  addEventListener() {},
  __cosmosStudioNav: { dotContext: () => ({ locked: false, local: true }) },
};
global.document = {
  readyState: "complete",
  hidden: false,
  body,
  createElement: tag => new FakeNode(tag),
  createTextNode: txt => { const n = new FakeNode("#text"); n.textContent = String(txt); return n; },
  getElementById: id => findById(body, id),
  querySelector: sel => sel === 'meta[name="studio-csrf"]' ? { content: "csrf-tok" } : null,
  addEventListener() {},
};

const pendingReaders = [];
global.FileReader = class FakeFileReader {
  readAsText(file) {
    pendingReaders.push({ reader: this, file });
  }
};

const pendingFetches = [];
global.fetch = (url, opts) => new Promise((resolve, reject) => {
  pendingFetches.push({ url, method: (opts && opts.method) || "GET", body: opts && opts.body, resolve, reject });
});

function makePool(accounts) {
  return {
    ok: true,
    summary: { total: accounts.length, active: 0, ready: accounts.length, cooldown: 0, disabled: 0 },
    settings: { auto_switch: true, default_cooldown_minutes: 300, auto_refresh_tokens: true, token_refresh_lead_minutes: 720 },
    accounts,
  };
}

function resolveFetch(entry, payload) {
  entry.resolve({ ok: true, status: 200, json: async () => payload });
}

const flush = () => new Promise(r => setImmediate(r));

(async () => {
  eval(code);

  // Initial loadPool() emits GET /api/studio/dot-pool and GET /api/studio/builtin-browser
  assert(pendingFetches.length >= 2);
  const accA = { id: "acc_a", label: "Account A", browser: "api", status: "ready", priority: 10, room_id: "rA" };
  const accB = { id: "acc_b", label: "Account B", browser: "api", status: "ready", priority: 20, room_id: "rB" };
  for (const f of pendingFetches.splice(0)) {
    if (f.url.includes("builtin-browser")) resolveFetch(f, { ok: true, installed: false });
    else resolveFetch(f, makePool([accA, accB]));
  }
  await flush();
  await flush();

  // 1. Out-of-order refresh: trigger #1 and #2, resolve #2 before #1 -> #1 must be discarded.
  globalThis.__dotPoolUI.reload();
  globalThis.__dotPoolUI.reload();
  const poolGets = pendingFetches.filter(f => f.url === "/api/studio/dot-pool");
  const bbGets = pendingFetches.filter(f => f.url === "/api/studio/builtin-browser");
  assert.strictEqual(poolGets.length, 2);
  bbGets.forEach(f => resolveFetch(f, { ok: true, installed: false }));
  // Resolve newer (#2) first with 2 accounts; buttons should stay disabled while #1 is still in flight.
  resolveFetch(poolGets[1], makePool([accA, accB]));
  await flush();
  await flush();
  const refreshBtn = document.getElementById("dot-pool-refresh-btn");
  assert.strictEqual(refreshBtn.disabled, true, "busyCount must keep controls disabled while older request is in flight");
  // Resolve older (#1) later with 1 account -> must be ignored, DOM still has 2 rows, and busyCount returns to 0.
  resolveFetch(poolGets[0], makePool([accA]));
  pendingFetches.splice(0);
  await flush();
  await flush();
  assert.strictEqual(refreshBtn.disabled, false, "busyCount must unlock after all requests finish");
  const listEl = document.getElementById("dot-pool-list");
  assert.strictEqual(listEl.children.length, 2, "stale out-of-order refresh response must not overwrite newer state");

  // 2. Async FileReader isolation: start reading file while editing Account A, switch to Account B before onload.
  const rows = listEl.children;
  const editBtnA = rows[0].querySelectorAll("button").find(b => b.textContent === "编辑");
  const editBtnB = rows[1].querySelectorAll("button").find(b => b.textContent === "编辑");
  assert(editBtnA && editBtnB);
  editBtnA.dispatch("click");
  const credInput = document.getElementById("dot-pool-f-credentials");
  const fileInput = document.getElementById("dot-pool-f-cred-file");
  fileInput.files = [{ name: "a.json" }];
  fileInput.dispatch("change");
  assert.strictEqual(pendingReaders.length, 1);

  // Switch to Account B before Account A's FileReader completes.
  editBtnB.dispatch("click");
  assert.strictEqual(credInput.value, "");
  pendingReaders[0].reader.result = '{"accessToken":"stale-from-A"}';
  pendingReaders[0].reader.onload();
  assert.strictEqual(credInput.value, "", "stale FileReader callback must be discarded after switching account");

  // 3. Save callback binds captured targetId even if concurrent refresh runs and finishes early.
  credInput.value = '{"accessToken":"fresh-for-B"}';
  const formEl = document.getElementById("dot-pool-form");
  formEl.dispatch("submit");
  // Trigger a concurrent refresh while POST /accounts is still pending.
  globalThis.__dotPoolUI.reload();
  const postAcc = pendingFetches.find(f => f.method === "POST" && f.url === "/api/studio/dot-pool/accounts");
  const concGet = pendingFetches.find(f => f.method === "GET" && f.url === "/api/studio/dot-pool");
  const concBb = pendingFetches.find(f => f.method === "GET" && f.url === "/api/studio/builtin-browser");
  assert(postAcc && concGet && concBb);
  resolveFetch(concBb, { ok: true, installed: false });
  resolveFetch(concGet, makePool([accA, accB]));
  await flush();
  await flush();
  assert.strictEqual(refreshBtn.disabled, true, "concurrent refresh completion must not clear busy while save is in flight");

  resolveFetch(postAcc, { ok: true, account: accB, pool: makePool([accA, accB]) });
  await flush();
  await flush();
  const postCred = pendingFetches.find(f => f.method === "POST" && f.url === "/api/studio/dot-pool/accounts/acc_b/credentials");
  assert(postCred, "credential import must target captured acc_b");
  resolveFetch(postCred, { ok: true, account: accB, pool: makePool([accA, accB]) });
  await flush();
  await flush();
  assert.strictEqual(refreshBtn.disabled, false);

  console.log("UI_ISOLATION_OK");
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", harness, str(POOL_UI_JS_PATH)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node UI harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "UI_ISOLATION_OK" in proc.stdout


def test_dot_pool_ui_r2_fixes_file_read_seq_delete_invalidation_and_p2_states() -> None:
    """Verify R1-10, P2-09, P2-10, P2-12, and A2-P2-2 in dot-pool-ui.js."""
    import shutil
    import subprocess

    js = POOL_UI_JS_PATH.read_text(encoding="utf-8")
    for needle in ("formFileReadSeq", "credFileReadSeq", "require_existing", "Encrypt-then-MAC"):
        assert needle in js, f"Missing expected Round 2 UI token: {needle}"

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    harness = r"""
const fs = require("fs");
const assert = require("assert");
const uiPath = process.argv[1];
const code = fs.readFileSync(uiPath, "utf8");

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.className = "";
    this.textContent = "";
    this.value = "";
    this.checked = false;
    this.hidden = false;
    this.disabled = false;
    this.id = "";
    this.files = [];
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "hidden") this.hidden = true;
  }
  getAttribute(k) { return this.attributes[k] || null; }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  dispatch(type, ev = {}) {
    ev.preventDefault = ev.preventDefault || (() => {});
    for (const fn of (this.listeners[type] || [])) fn(ev);
  }
  append(...nodes) {
    for (const n of nodes) {
      if (typeof n === "string") {
        const t = new FakeNode("#text");
        t.textContent = n;
        t.parentNode = this;
        this.children.push(t);
      } else if (n) {
        n.parentNode = this;
        this.children.push(n);
      }
    }
  }
  before(node) {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    node.parentNode = this.parentNode;
    this.parentNode.children.splice(Math.max(0, idx), 0, node);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  focus() {}
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      for (const c of node.children) {
        if (sel === "button" && c.tagName === "BUTTON") out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
}

const body = new FakeNode("body");
const summaryBtn = new FakeNode("button");
summaryBtn.id = "dot-summary-open-btn";
body.append(summaryBtn);
const toastBanner = new FakeNode("div");
toastBanner.id = "toast-banner";
body.append(toastBanner);

function findById(root, id) {
  if (root.id === id) return root;
  for (const c of root.children) {
    const found = findById(c, id);
    if (found) return found;
  }
  return null;
}

global.Node = FakeNode;
global.window = {
  addEventListener() {},
  __cosmosStudioNav: { dotContext: () => ({ locked: false, local: true }) },
};
global.document = {
  readyState: "complete",
  hidden: false,
  body,
  createElement: tag => new FakeNode(tag),
  createTextNode: txt => { const n = new FakeNode("#text"); n.textContent = String(txt); return n; },
  getElementById: id => findById(body, id),
  querySelector: sel => sel === 'meta[name="studio-csrf"]' ? { content: "csrf-tok" } : null,
  addEventListener() {},
};

const pendingReaders = [];
global.FileReader = class FakeFileReader {
  readAsText(file) {
    pendingReaders.push({ reader: this, file });
  }
};

const pendingFetches = [];
global.fetch = (url, opts) => new Promise((resolve, reject) => {
  pendingFetches.push({ url, method: (opts && opts.method) || "GET", body: opts && opts.body, resolve, reject });
});

function makePool(accounts) {
  return {
    ok: true,
    summary: { total: accounts.length, active: 0, ready: accounts.length, cooldown: 0, disabled: 0 },
    settings: { auto_switch: true, default_cooldown_minutes: 300, auto_refresh_tokens: true, token_refresh_lead_minutes: 720 },
    accounts,
  };
}

function resolveFetch(entry, payload) {
  entry.resolve({ ok: true, status: 200, json: async () => payload });
}

const flush = () => new Promise(r => setImmediate(r));

(async () => {
  eval(code);
  const accA = { id: "acc_a", label: "Account A", browser: "api", status: "ready", priority: 10, room_id: "rA", can_auto_extract_token: false, auth_browser: "builtin" };
  const accB = { id: "acc_b", label: "Account B", browser: "api", status: "ready", priority: 20, room_id: "rB" };
  for (const f of pendingFetches.splice(0)) {
    if (f.url.includes("builtin-browser")) resolveFetch(f, { ok: true, installed: false });
    else resolveFetch(f, makePool([accA, accB]));
  }
  await flush();
  await flush();

  const listEl = document.getElementById("dot-pool-list");
  const btn = (k, title) => listEl.children[k].querySelectorAll("button").find(b => b.textContent === title);
  const qread = (input, text) => {
    input.files = [{ name: text }];
    input.dispatch("change");
    const r = pendingReaders[pendingReaders.length - 1].reader;
    return () => { r.result = text; r.onload(); };
  };

  // P2-09: can_auto_extract_token=false hides login window even if auth_browser=builtin.
  assert.strictEqual(Boolean(btn(0, "登录窗口")), false);

  // P2-10: expired flag without date -> expired; unknown -> unknown.
  assert.strictEqual(globalThis.__dotPoolUI.getApiCredentialMeta({ has_credentials: true, session_ready: false, token_expired: true }).key, "expired");
  assert.strictEqual(globalThis.__dotPoolUI.getApiCredentialMeta({ has_credentials: true, token_expiry_unknown: true }).key, "unknown");

  // R1-10 & P2-12: same-session parallel file reads keep latest, and switching edit target resets preview.
  const credInput = document.getElementById("dot-pool-f-credentials");
  const fileInput = document.getElementById("dot-pool-f-cred-file");
  const preview = document.getElementById("dot-pool-f-cred-preview");
  btn(0, "编辑").dispatch("click");
  const r1 = qread(fileInput, "older");
  const r2 = qread(fileInput, "newer");
  r2();
  r1();
  assert.strictEqual(credInput.value, "newer");
  assert.strictEqual(preview.hidden, false);

  // Typing invalidates pending file read.
  const r3 = qread(fileInput, "stale-read");
  credInput.value = "typed-edit";
  credInput.dispatch("input");
  r3();
  assert.strictEqual(credInput.value, "typed-edit");

  // Switching to B resets preview (P2-12).
  btn(1, "编辑").dispatch("click");
  assert.strictEqual(credInput.value, "");
  assert.strictEqual(preview.hidden, true);

  // Submitting existing edit sends require_existing: true.
  const formEl = document.getElementById("dot-pool-form");
  formEl.dispatch("submit");
  const postEdit = pendingFetches.shift();
  assert(postEdit && postEdit.method === "POST");
  assert.strictEqual(JSON.parse(postEdit.body).require_existing, true);
  resolveFetch(postEdit, { ok: true, account: accB, pool: makePool([accA, accB]) });
  await flush();
  await flush();

  // Standalone panel parallel reads and typed edit protection.
  btn(0, "导入凭据").dispatch("click");
  const pInput = document.getElementById("dot-pool-cred-input");
  const pFile = document.getElementById("dot-pool-cred-file");
  const p1 = qread(pFile, "p-old");
  const p2 = qread(pFile, "p-new");
  p2();
  p1();
  assert.strictEqual(pInput.value, "p-new");
  const p3 = qread(pFile, "p-stale");
  pInput.value = "p-typed";
  pInput.dispatch("input");
  p3();
  assert.strictEqual(pInput.value, "p-typed");

  // Deleting actively edited slot closes form and blocks late FileReader & stale submit.
  btn(0, "编辑").dispatch("click");
  const lateRead = qread(fileInput, "late-after-delete");
  const delBtn = btn(0, "删除");
  delBtn.dispatch("click");
  delBtn.dispatch("click");
  const delReq = pendingFetches.shift();
  assert.strictEqual(delReq.method, "DELETE");
  assert.strictEqual(delReq.url, "/api/studio/dot-pool/accounts/acc_a?expected_slot_uid=&expected_cred_version=0");
  resolveFetch(delReq, { ok: true, pool: makePool([accB]) });
  await flush();
  await flush();
  assert.strictEqual(formEl.hidden, true);
  lateRead();
  assert.strictEqual(credInput.value, "");
  formEl.dispatch("submit");
  assert.strictEqual(pendingFetches.length, 0);

  const panel = document.getElementById("dot-pool-cred-panel");
  const legacy = { ...accA, slot_uid: "", cred_version: 0 };
  const current = { ...accA, slot_uid: "uid", cred_version: 0, can_auto_extract_token: true };
  const changed = { ...current, cred_version: 1 };
  async function answerReload(accounts) {
    const gets = pendingFetches.splice(0);
    assert.strictEqual(gets.filter(f => f.url === "/api/studio/dot-pool").length, 1);
    for (const f of gets) {
      assert.strictEqual(f.method, "GET");
      resolveFetch(f, f.url.includes("builtin-browser") ? { ok: true, installed: false } : makePool(accounts));
    }
    await flush();
  }
  async function reloadWith(accounts) {
    globalThis.__dotPoolUI.reload();
    await answerReload(accounts);
  }

  // N20/N21: both forms invalidate old readers and targets on UID changes or a version advance.
  for (const [title, node, input, file] of [
    ["编辑", formEl, credInput, fileInput], ["导入凭据", panel, pInput, pFile],
  ]) {
    for (const [before, after] of [[legacy, current], [current, legacy], [current, changed]]) {
      await reloadWith([before, accB]);
      btn(0, title).dispatch("click");
      const finish = qread(file, "stale");
      await reloadWith([after, accB]);
      finish();
      assert.strictEqual(node.hidden, true);
      assert.strictEqual(input.value, "");
      input.value = "draft";
      node.dispatch("submit");
      assert.strictEqual(pendingFetches.length, 0);
    }
  }

  function takeSave(account) {
    const req = pendingFetches.shift();
    assert(req && req.method === "POST");
    const body = JSON.parse(req.body);
    assert.strictEqual(body.expected_slot_uid, account.slot_uid);
    assert.strictEqual(body.expected_cred_version, account.cred_version);
    return req;
  }
  async function startSave(mode, before, saved) {
    await reloadWith([before, accB]);
    const standalone = mode === "panel";
    btn(0, standalone ? "导入凭据" : "编辑").dispatch("click");
    if (mode !== "one") (standalone ? pInput : credInput).value = "draft";
    (standalone ? panel : formEl).dispatch("submit");
    const req = takeSave(before);
    if (mode !== "two") return req;
    resolveFetch(req, { ok: true, account: saved, pool: makePool([saved, accB]) });
    await flush();
    return takeSave(saved);
  }

  for (const mode of ["one", "two", "panel"]) {
    // N19/N20: an explicit legacy generation survives submission, 409 closes and refreshes once.
    const stale = await startSave(mode, legacy, legacy);
    stale.resolve({ ok: false, status: 409, json: async () => ({ ok: false, error_code: "ACCOUNT_STALE" }) });
    await flush();
    assert.strictEqual((mode === "panel" ? panel : formEl).hidden, true);
    await answerReload([current, accB]);
    assert.strictEqual(pendingFetches.length, 0);
    assert.strictEqual(Boolean(btn(0, "登录窗口")), false, "N17: API slots cannot launch a login window");

    // N22: a newer GET has already removed A; a delayed success must not bring it back.
    const late = await startSave(mode, current, changed);
    await reloadWith([accB]);
    resolveFetch(late, { ok: true, account: changed, pool: makePool([changed, accB]) });
    await flush();
    assert.strictEqual(listEl.children.length, 1);
    assert.strictEqual(listEl.children[0].dataset.accountId, accB.id);
    assert.strictEqual(pendingFetches.length, 0);
  }

  // Closing the editor during an in-flight save must not suppress the only refresh after a 409.
  const canceled = await startSave("one", current, changed);
  document.getElementById("dot-pool-f-cancel").dispatch("click");
  canceled.resolve({ ok: false, status: 409, json: async () => ({ ok: false, error_code: "ACCOUNT_STALE" }) });
  await flush();
  assert.strictEqual(formEl.hidden, true);
  await answerReload([changed, accB]);

  // A different 409 is not a stale generation. Keep the draft for an ordinary retry.
  const conflict = await startSave("one", current, changed);
  conflict.resolve({ ok: false, status: 409, json: async () => ({ ok: false, error_code: "VAULT_KEY_CONFLICT" }) });
  await flush();
  assert.strictEqual(formEl.hidden, false);
  assert.strictEqual(pendingFetches.length, 0);

  // Non-stale stage-two errors leave a retry against the committed first-stage version.
  const retry = await startSave("two", current, changed);
  retry.resolve({ ok: false, status: 500, json: async () => ({ ok: false }) });
  await flush();
  assert.strictEqual(formEl.hidden, false);
  assert.strictEqual(credInput.value, "draft");
  credInput.value = "";
  formEl.dispatch("submit");
  resolveFetch(takeSave(changed), { ok: true, account: changed, pool: makePool([changed, accB]) });
  await flush();
  assert.strictEqual(formEl.hidden, true);
  assert.strictEqual(pendingFetches.length, 0);
  console.log("UI_R6_GENERATION_OK");
  {
    const field = key => document.getElementById("dot-pool-f-" + key);
    const before = { ...current, cred_version: 2 };
    const stage = { ...before, cred_version: 3, room_id: "saved" };
    const committed = { ...stage, cred_version: 4 };
    const done = (req, account) => resolveFetch(req, { ok: true, account, pool: makePool([account, accB]) });
    const conflict = (req, code) => req.resolve({ ok: false, status: 409, json: async () => ({ ok: false, error_code: code }) });

    // Both the legacy pair and non-trivial UIDs are pinned on the first click.
    for (const slot of [{ ...legacy }, { ...stage, slot_uid: "uid +/?" }]) {
      await reloadWith([slot, accB]);
      const button = btn(0, "删除");
      const query = "?expected_slot_uid=" + encodeURIComponent(slot.slot_uid) + "&expected_cred_version=" + slot.cred_version;
      button.dispatch("click");
      assert.strictEqual(pendingFetches.length, 0);
      slot.cred_version += 1;
      button.dispatch("click");
      const req = pendingFetches.shift();
      assert.strictEqual(req.method, "DELETE");
      assert.strictEqual(req.url, "/api/studio/dot-pool/accounts/acc_a" + query);
      conflict(req, "ACCOUNT_STALE");
      await flush();
      assert(toastBanner.textContent.includes("已变更"));
      await answerReload([slot, accB]);
      assert.strictEqual(listEl.children.length, 2);
    }

    document.getElementById("dot-pool-add-btn").dispatch("click");
    field("label").value = "new";
    formEl.dispatch("submit");
    const create = pendingFetches.shift();
    assert.strictEqual(JSON.parse(create.body).require_new, true);
    conflict(create, "ACCOUNT_EXISTS");
    await flush();
    assert.strictEqual(formEl.hidden, false);
    field("cancel").dispatch("click");

    // N24/N25: old, failed, or still-pending reads must yield one fresh pool GET
    // and the next edit must bind to the actual committed generation.
    for (const mode of ["one", "two", "panel"]) {
      for (const timing of ["old", "failed", "pending"]) {
        const req = await startSave(mode, before, stage);
        const stale = mode === "two" ? stage : before;
        globalThis.__dotPoolUI.reload();
        if (timing === "old") await answerReload([stale, accB]);
        if (timing === "failed") {
          for (const get of pendingFetches.splice(0)) {
            assert.strictEqual(get.method, "GET");
            if (get.url.includes("builtin-browser")) resolveFetch(get, { ok: true, installed: false });
            else get.reject(new Error("offline"));
          }
          await flush();
        }
        done(req, committed);
        await flush();
        if (timing === "pending") await answerReload([stale, accB]);
        await answerReload([committed, accB]);
        btn(0, "编辑").dispatch("click");
        assert.strictEqual(field("room-id").value, committed.room_id);
        formEl.dispatch("submit");
        done(takeSave(committed), committed);
        await flush();
        assert.strictEqual(pendingFetches.length, 0);
      }
    }

    // N26: only a confirmed first stage can authorize the next request.
    for (const observed of [stage, committed, null]) {
      await reloadWith([before, accB]);
      btn(0, "编辑").dispatch("click");
      field("room-id").value = stage.room_id;
      credInput.value = "draft";
      formEl.dispatch("submit");
      const req = takeSave(before);
      await reloadWith(observed ? [observed, accB] : [accB]);
      done(req, stage);
      await flush();
      if (observed === stage) {
        assert.strictEqual(formEl.hidden, false);
        assert.strictEqual(credInput.value, "draft");
        const second = takeSave(stage);
        assert(second.url.endsWith("/credentials"));
        done(second, committed);
        await flush();
      } else if (observed) {
        await answerReload([observed, accB]);
      }
      assert.strictEqual(formEl.hidden, true);
      assert.strictEqual(credInput.value, "");
      assert.strictEqual(pendingFetches.length, 0);
    }

    // A stage-two error must preserve the draft and avoid replaying stage one's
    // older list if a GET already observed a deletion elsewhere in that list.
    await reloadWith([before, accB]);
    btn(0, "编辑").dispatch("click");
    field("room-id").value = stage.room_id;
    credInput.value = "draft";
    formEl.dispatch("submit");
    const firstPart = takeSave(before);
    await reloadWith([stage]);
    done(firstPart, stage);
    await flush();
    takeSave(stage).reject(new Error("offline"));
    await flush();
    assert.strictEqual(listEl.children.length, 1);
    await answerReload([stage]);
    assert.strictEqual(formEl.hidden, false);
    assert.strictEqual(credInput.value, "draft");
    field("cancel").dispatch("click");

    // A stale pre-delete read likewise needs one post-commit refresh.
    const remove = btn(0, "删除");
    remove.dispatch("click");
    remove.dispatch("click");
    const deletion = pendingFetches.shift();
    assert.strictEqual(deletion.method, "DELETE");
    await reloadWith([stage]);
    resolveFetch(deletion, { ok: true, pool: makePool([]) });
    await flush();
    await answerReload([]);
    assert(document.getElementById("dot-pool-empty-add-btn"));
    assert(!listEl.children.some(row => row.dataset.accountId));

    // N27: do not post untouched values even with an older, same-version server.
    const web = { ...before, browser: "builtin", debug_port: 9333, priority: 1, dot_url: "old" };
    const newer = { ...web, debug_port: 9555, priority: 7, dot_url: "new" };
    await reloadWith([web, accB]);
    btn(0, "编辑").dispatch("click");
    await reloadWith([newer, accB]);
    field("label").value = "rename";
    formEl.dispatch("submit");
    const rename = takeSave(web);
    const body = JSON.parse(rename.body);
    for (const key of ["debug_port", "priority", "dot_url"]) assert(!(key in body));
    assert.strictEqual(body.label, "rename");
    done(rename, newer);
    await flush();
    btn(0, "编辑").dispatch("click");
    field("priority").value = "9";
    formEl.dispatch("submit");
    const edit = takeSave(newer);
    assert.strictEqual(JSON.parse(edit.body).priority, 9);
    done(edit, { ...newer, priority: 9 });
    await flush();
    assert.strictEqual(pendingFetches.length, 0);
    console.log("UI_R8_DELETE_SAVE_OK");
  }
  console.log("UI_R2_FIXES_OK");
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", harness, str(POOL_UI_JS_PATH)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node UI R2 harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "UI_R2_FIXES_OK" in proc.stdout
    assert "UI_R6_GENERATION_OK" in proc.stdout
    assert "UI_R8_DELETE_SAVE_OK" in proc.stdout


def test_studio_launch_route_use_auth_browser_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []

    def fake_launch(state_dir, account_id, *, url=None, mode="login", use_auth_browser=False):
        calls.append(
            {
                "account_id": account_id,
                "url": url,
                "mode": mode,
                "use_auth_browser": use_auth_browser,
            }
        )
        return {
            "ok": True,
            "launched": True,
            "mode": mode,
            "account_id": account_id,
            "message": "launched",
        }

    monkeypatch.setattr(dot_account_pool, "launch_account_browser", fake_launch)

    client, _, port = _make_studio_client(tmp_path, port=18979)
    with client:
        csrf = client.get("/api/studio/state").json()["csrf_token"]
        headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}

        r1 = client.post(
            "/api/studio/dot-pool/launch",
            headers=headers,
            json={"account_id": "acc1", "mode": "login", "use_auth_browser": True},
        )
        assert r1.status_code == 200
        assert calls[-1]["use_auth_browser"] is True

        r2 = client.post(
            "/api/studio/dot-pool/launch",
            headers=headers,
            json={"account_id": "acc1", "mode": "login"},
        )
        assert r2.status_code == 200
        assert calls[-1]["use_auth_browser"] is False

        r3 = client.post(
            "/api/studio/dot-pool/launch",
            headers=headers,
            json={"account_id": "acc1", "mode": "login", "use_auth_browser": "yes"},
        )
        assert r3.status_code == 400


def test_dot_pool_ui_api_login_window_and_stop_extract_flow() -> None:
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    harness = r"""
const fs = require("fs");
const assert = require("assert");
const uiPath = process.argv[1];
const code = fs.readFileSync(uiPath, "utf8");

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.className = "";
    this.textContent = "";
    this.value = "";
    this.checked = false;
    this.hidden = false;
    this.disabled = false;
    this.id = "";
    this.files = [];
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "hidden") this.hidden = true;
  }
  getAttribute(k) { return this.attributes[k] || null; }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  dispatch(type, ev = {}) {
    ev.preventDefault = ev.preventDefault || (() => {});
    for (const fn of (this.listeners[type] || [])) fn(ev);
  }
  append(...nodes) {
    for (const n of nodes) {
      if (typeof n === "string") {
        const t = new FakeNode("#text");
        t.textContent = n;
        t.parentNode = this;
        this.children.push(t);
      } else if (n) {
        n.parentNode = this;
        this.children.push(n);
      }
    }
  }
  before(node) {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    node.parentNode = this.parentNode;
    this.parentNode.children.splice(Math.max(0, idx), 0, node);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  focus() {}
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      for (const c of node.children) {
        if (sel === "button" && c.tagName === "BUTTON") out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
}

const body = new FakeNode("body");
const summaryBtn = new FakeNode("button");
summaryBtn.id = "dot-summary-open-btn";
body.append(summaryBtn);
const toastBanner = new FakeNode("div");
toastBanner.id = "toast-banner";
body.append(toastBanner);

function findById(root, id) {
  if (root.id === id) return root;
  for (const c of root.children) {
    const found = findById(c, id);
    if (found) return found;
  }
  return null;
}

const winListeners = {};
global.Node = FakeNode;
global.window = {
  addEventListener(type, fn) {
    if (!winListeners[type]) winListeners[type] = [];
    winListeners[type].push(fn);
  },
  __cosmosStudioNav: { dotContext: () => ({ locked: false, local: true }) },
};
global.document = {
  readyState: "complete",
  hidden: false,
  body,
  createElement: tag => new FakeNode(tag),
  createTextNode: txt => { const n = new FakeNode("#text"); n.textContent = String(txt); return n; },
  getElementById: id => findById(body, id),
  querySelector: sel => sel === 'meta[name="studio-csrf"]' ? { content: "csrf-tok" } : null,
  addEventListener() {},
};

const pendingFetches = [];
global.fetch = (url, opts) => new Promise((resolve, reject) => {
  pendingFetches.push({ url, method: (opts && opts.method) || "GET", body: opts && opts.body, resolve, reject });
});

function makePool(accounts) {
  return {
    ok: true,
    summary: { total: accounts.length, active: 0, ready: accounts.length, cooldown: 0, disabled: 0 },
    settings: { auto_switch: true, default_cooldown_minutes: 300, auto_refresh_tokens: true, token_refresh_lead_minutes: 720 },
    accounts,
  };
}

function resolveFetch(entry, payload) {
  entry.resolve({ ok: true, status: 200, json: async () => payload });
}

const flush = () => new Promise(r => setImmediate(r));

(async () => {
  eval(code);
  const accNew = {
    id: "api_new", label: "新直连号", browser: "api", status: "ready", priority: 10,
    auth_browser: "builtin", can_auto_extract_token: false, has_credentials: false, auth_window_running: false,
  };
  const accValid = {
    id: "api_valid", label: "已登录直连号", browser: "api", status: "ready", priority: 20,
    auth_browser: "builtin", can_auto_extract_token: true, has_credentials: true, session_ready: true, auth_window_running: false,
  };
  const accManual = {
    id: "api_manual", label: "手动直连号", browser: "api", status: "ready", priority: 30,
    auth_browser: "", can_auto_extract_token: false, has_credentials: false, auth_window_running: false,
  };
  const accManualCred = {
    id: "api_manual_cred", label: "老直连已导入号", browser: "api", status: "ready", priority: 40,
    auth_browser: "", can_auto_extract_token: false, has_credentials: true, session_ready: true, auth_window_running: false,
  };
  for (const f of pendingFetches.splice(0)) {
    if (f.url.includes("builtin-browser")) resolveFetch(f, { ok: true, installed: true });
    else resolveFetch(f, makePool([accNew, accValid, accManual, accManualCred]));
  }
  await flush();
  await flush();

  const listEl = document.getElementById("dot-pool-list");
  const btn = (k, title) => listEl.children[k].querySelectorAll("button").find(b => b.textContent === title);

  // Brand-new API slot (auth_browser=builtin, can_auto_extract_token=false) still shows "登录获取凭据"
  // and hides "提取凭据" until a session is persisted.
  const loginBtn = btn(0, "登录获取凭据");
  assert(loginBtn, "expected 登录获取凭据 on unconfigured API slot");
  assert.strictEqual(Boolean(btn(0, "提取凭据")), false);

  // Valid-cred API slot shows "隐藏续期 Token" & "登录窗口".
  assert(btn(1, "隐藏续期 Token"), "expected 隐藏续期 Token on configured API slot");
  assert(btn(1, "登录窗口"), "expected 登录窗口 on configured API slot");

  // Legacy API slot without auth_browser/profile_dir still exposes "登录获取凭据" (missing cred)
  // or "登录窗口" (existing cred), while keeping extract/auto-refresh buttons gated on canExtract.
  const manualLoginBtn = btn(2, "登录获取凭据");
  assert(manualLoginBtn, "expected 登录获取凭据 on legacy API slot with empty auth_browser");
  assert.strictEqual(Boolean(btn(2, "提取凭据")), false);
  assert.strictEqual(Boolean(btn(2, "隐藏续期 Token")), false);
  assert(btn(3, "登录窗口"), "expected 登录窗口 on legacy API slot with credentials and empty auth_browser");
  assert.strictEqual(Boolean(btn(3, "隐藏续期 Token")), false);

  // Clicking "登录获取凭据" on legacy API slot posts /launch with use_auth_browser: true.
  manualLoginBtn.dispatch("click");
  const manualLaunchReq = pendingFetches.shift();
  assert.strictEqual(manualLaunchReq.method, "POST");
  assert.strictEqual(manualLaunchReq.url, "/api/studio/dot-pool/launch");
  assert.deepStrictEqual(JSON.parse(manualLaunchReq.body), {
    account_id: "api_manual",
    mode: "login",
    use_auth_browser: true,
  });
  resolveFetch(manualLaunchReq, { ok: true, launched: true, pool: makePool([accNew, accValid, accManual, accManualCred]) });
  await flush();
  await flush();
  assert.strictEqual(document.getElementById("dot-pool-login-guide").open, true, "expected loginGuideEl to open on launchApiAuthWindow");

  // Clicking "登录获取凭据" posts /launch with use_auth_browser: true.
  btn(0, "登录获取凭据").dispatch("click");
  const launchReq = pendingFetches.shift();
  assert.strictEqual(launchReq.method, "POST");
  assert.strictEqual(launchReq.url, "/api/studio/dot-pool/launch");
  assert.deepStrictEqual(JSON.parse(launchReq.body), {
    account_id: "api_new",
    mode: "login",
    use_auth_browser: true,
  });
  const accRunning = { ...accNew, auth_window_running: true, window_running: true };
  resolveFetch(launchReq, { ok: true, launched: true, pool: makePool([accRunning, accValid, accManual, accManualCred]) });
  await flush();
  await flush();

  // While auth_window_running=true, slot shows "关闭并提取 Token" and "关闭窗口".
  const stopExtractBtn = btn(0, "关闭并提取 Token");
  assert(stopExtractBtn, "expected 关闭并提取 Token while auth window is running");
  assert(btn(0, "关闭窗口"), "expected 关闭窗口 while auth window is running");

  // Clicking "关闭并提取 Token" stops window first, then extracts token.
  stopExtractBtn.dispatch("click");
  const stopReq = pendingFetches.shift();
  assert.strictEqual(stopReq.method, "POST");
  assert.strictEqual(stopReq.url, "/api/studio/dot-pool/accounts/api_new/stop");
  resolveFetch(stopReq, { ok: true, stopped: true, graceful: true });
  await flush();
  await flush();

  const extractReq = pendingFetches.shift();
  assert.strictEqual(extractReq.method, "POST");
  assert.strictEqual(extractReq.url, "/api/studio/dot-pool/accounts/api_new/extract-token");
  assert.deepStrictEqual(JSON.parse(extractReq.body), { hidden: true, switch_to_api: false });
  const accExtracted = { ...accNew, can_auto_extract_token: true, has_credentials: true, session_ready: true, auth_window_running: false };
  resolveFetch(extractReq, { ok: true, room_id: "room_auto_1", pool: makePool([accExtracted, accValid, accManual, accManualCred]) });
  await flush();
  await flush();

  assert(btn(0, "隐藏续期 Token"), "after extraction, slot should show 隐藏续期 Token");
  for (const fn of (winListeners.pagehide || [])) fn();
  console.log("UI_API_LOGIN_FLOW_OK");
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", harness, str(POOL_UI_JS_PATH)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node UI API login harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "UI_API_LOGIN_FLOW_OK" in proc.stdout


def test_dot_pool_ui_api_login_watch_cold_start_and_hidden_fallback() -> None:
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    harness = r"""
const fs = require("fs");
const assert = require("assert");
const uiPath = process.argv[1];
const code = fs.readFileSync(uiPath, "utf8");

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.listeners = {};
    this.attrs = {};
    this.dataset = {};
    this.style = {};
    this.className = "";
    this.id = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this._text = "";
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this.children.map(c => c.textContent).join("");
  }
  set textContent(v) { this.children = []; this._text = String(v); }
  appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
  append(...ns) { for (const n of ns) this.appendChild(n); }
  before(n) {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    n.parentNode = this.parentNode;
    this.parentNode.children.splice(idx, 0, n);
  }
  replaceChildren(...ns) { this.children = []; this._text = ""; this.append(...ns); }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === "id") this.id = String(v); }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  dispatch(type, extra) {
    const ev = Object.assign({ type, target: this, preventDefault() {} }, extra || {});
    for (const fn of (this.listeners[type] || [])) fn(ev);
  }
  focus() {}
  querySelectorAll(sel) {
    const out = [];
    const wantTag = sel.toUpperCase();
    const walk = n => {
      for (const c of n.children) {
        if (c.tagName === wantTag) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
}

const body = new FakeNode("body");
const summaryBtn = new FakeNode("button");
summaryBtn.id = "dot-summary-open-btn";
body.append(summaryBtn);
const toastBanner = new FakeNode("div");
toastBanner.id = "toast-banner";
body.append(toastBanner);

function findById(root, id) {
  if (root.id === id) return root;
  for (const c of root.children) {
    const found = findById(c, id);
    if (found) return found;
  }
  return null;
}

const winListeners = {};
const docListeners = {};
let fakeNow = 1_700_000_000_000;
const origDateNow = Date.now;
Date.now = () => fakeNow;

let nextTimerId = 1;
const scheduledTimers = new Map();
global.setTimeout = (fn, ms) => {
  const id = nextTimerId++;
  scheduledTimers.set(id, { fn, ms });
  return id;
};
global.clearTimeout = id => {
  scheduledTimers.delete(id);
};

global.Node = FakeNode;
global.window = {
  addEventListener(type, fn) {
    if (!winListeners[type]) winListeners[type] = [];
    winListeners[type].push(fn);
  },
  __cosmosStudioNav: { dotContext: () => ({ locked: false, local: true }) },
};
global.document = {
  readyState: "complete",
  hidden: false,
  body,
  createElement: tag => new FakeNode(tag),
  createTextNode: txt => { const n = new FakeNode("#text"); n.textContent = String(txt); return n; },
  getElementById: id => findById(body, id),
  querySelector: sel => sel === 'meta[name="studio-csrf"]' ? { content: "csrf-tok" } : null,
  addEventListener(type, fn) {
    if (!docListeners[type]) docListeners[type] = [];
    docListeners[type].push(fn);
  },
};

const pendingFetches = [];
global.fetch = (url, opts) => new Promise((resolve, reject) => {
  pendingFetches.push({ url, method: (opts && opts.method) || "GET", body: opts && opts.body, resolve, reject });
});

function makePool(accounts) {
  return {
    ok: true,
    summary: { total: accounts.length, active: 0, ready: accounts.length, cooldown: 0, disabled: 0 },
    settings: { auto_switch: true, default_cooldown_minutes: 300, auto_refresh_tokens: true, token_refresh_lead_minutes: 720 },
    accounts,
  };
}

function resolveFetch(entry, payload) {
  entry.resolve({ ok: true, status: 200, json: async () => payload });
}

const flush = () => new Promise(r => setImmediate(r));

function fireNextWatchTimer() {
  const entries = Array.from(scheduledTimers.entries()).filter(([, t]) => t.ms === 2500);
  assert.strictEqual(entries.length, 1, "expected exactly 1 pending 2500ms watch timer, got " + entries.length);
  const [id, entry] = entries[0];
  scheduledTimers.delete(id);
  fakeNow += 2500;
  entry.fn();
}

(async () => {
  eval(code);
  const accCold = {
    id: "api_cold", label: "冷启动号", browser: "api", status: "ready", priority: 10,
    auth_browser: "builtin", can_auto_extract_token: false, has_credentials: false, auth_window_running: false,
  };
  const accHidden = {
    id: "api_hidden", label: "切屏兜底号", browser: "api", status: "ready", priority: 20,
    auth_browser: "builtin", can_auto_extract_token: false, has_credentials: false, auth_window_running: false,
  };
  for (const f of pendingFetches.splice(0)) {
    if (f.url.includes("builtin-browser")) resolveFetch(f, { ok: true, installed: true });
    else resolveFetch(f, makePool([accCold, accHidden]));
  }
  await flush();
  await flush();

  const listEl = document.getElementById("dot-pool-list");
  const btn = (k, title) => listEl.children[k].querySelectorAll("button").find(b => b.textContent === title);

  // --- Case 1: Slow cold start ---
  // Launch returns launched: true (without already_running or account.auth_window_running).
  btn(0, "登录获取凭据").dispatch("click");
  const launch1 = pendingFetches.shift();
  assert.strictEqual(launch1.url, "/api/studio/dot-pool/launch");
  resolveFetch(launch1, { ok: true, launched: true, pool: makePool([accCold, accHidden]) });
  await flush();
  await flush();

  // Poll #1 (2.5s): browser still cold-starting -> auth_window_running=false.
  // Must NOT trigger extract-token, and must keep watching.
  fireNextWatchTimer();
  const poll1 = pendingFetches.shift();
  assert.strictEqual(poll1.method, "GET");
  assert.strictEqual(poll1.url, "/api/studio/dot-pool");
  resolveFetch(poll1, makePool([accCold, accHidden]));
  await flush();
  await flush();
  assert.strictEqual(pendingFetches.length, 0, "cold-start poll #1 must not trigger extract-token");

  // Poll #2 (5.0s): browser now up -> auth_window_running=true -> seenRunning becomes true.
  fireNextWatchTimer();
  const poll2 = pendingFetches.shift();
  assert.strictEqual(poll2.method, "GET");
  resolveFetch(poll2, makePool([{ ...accCold, auth_window_running: true }, accHidden]));
  await flush();
  await flush();
  assert.strictEqual(pendingFetches.length, 0, "running poll #2 must not trigger extract-token");

  // Poll #3 (7.5s): user closed browser -> auth_window_running=false -> NOW trigger extract-token.
  fireNextWatchTimer();
  const poll3 = pendingFetches.shift();
  assert.strictEqual(poll3.method, "GET");
  resolveFetch(poll3, makePool([{ ...accCold, auth_window_running: false, can_auto_extract_token: true }, accHidden]));
  await flush();
  await flush();

  const extract1 = pendingFetches.shift();
  assert(extract1, "poll #3 after seenRunning=true must trigger extract-token");
  assert.strictEqual(extract1.method, "POST");
  assert.strictEqual(extract1.url, "/api/studio/dot-pool/accounts/api_cold/extract-token");
  resolveFetch(extract1, {
    ok: true,
    pool: makePool([{ ...accCold, has_credentials: true, can_auto_extract_token: true }, accHidden]),
  });
  await flush();
  await flush();

  // --- Case 2: document.hidden fallback when running=true was never observed ---
  btn(1, "登录获取凭据").dispatch("click");
  const launch2 = pendingFetches.shift();
  assert.strictEqual(launch2.url, "/api/studio/dot-pool/launch");
  resolveFetch(launch2, {
    ok: true,
    launched: true,
    pool: makePool([{ ...accCold, has_credentials: true, can_auto_extract_token: true }, accHidden]),
  });
  await flush();
  await flush();

  // Browser window covers Studio tab -> document.hidden=true pauses polling.
  document.hidden = true;
  for (const fn of (docListeners.visibilitychange || [])) fn();
  assert.strictEqual(
    Array.from(scheduledTimers.values()).filter(t => t.ms === 2500).length,
    0,
    "watch timer should be cleared while document.hidden"
  );

  // User logs in and closes browser after 6s, then switches back to Studio tab.
  fakeNow += 6000;
  document.hidden = false;
  for (const fn of (docListeners.visibilitychange || [])) fn();

  const hiddenPoll = pendingFetches.shift();
  assert(hiddenPoll, "returning from document.hidden should poll immediately");
  assert.strictEqual(hiddenPoll.method, "GET");
  resolveFetch(
    hiddenPoll,
    makePool([
      { ...accCold, has_credentials: true, can_auto_extract_token: true },
      { ...accHidden, auth_window_running: false, can_auto_extract_token: true },
    ])
  );
  await flush();
  await flush();

  const extract2 = pendingFetches.shift();
  assert(extract2, "hidden fallback should trigger extract-token when can_auto_extract_token=true and elapsed>=5000ms");
  assert.strictEqual(extract2.method, "POST");
  assert.strictEqual(extract2.url, "/api/studio/dot-pool/accounts/api_hidden/extract-token");
  resolveFetch(extract2, {
    ok: true,
    pool: makePool([
      { ...accCold, has_credentials: true, can_auto_extract_token: true },
      { ...accHidden, has_credentials: true, can_auto_extract_token: true },
    ]),
  });
  await flush();
  await flush();

  for (const fn of (winListeners.pagehide || [])) fn();
  Date.now = origDateNow;
  console.log("UI_API_WATCH_COLD_AND_HIDDEN_OK");
})().catch(err => {
  Date.now = origDateNow;
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", harness, str(POOL_UI_JS_PATH)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node UI watch harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "UI_API_WATCH_COLD_AND_HIDDEN_OK" in proc.stdout
