"""Unit tests for DotApiDriver (browserless direct API mode) and `dotctl pool import/verify`."""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import socketserver
import stat
import threading
import time
import urllib.error

import pytest

DOTCTL_PATH = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/bundled/dot_agent/dotctl.py"


def _load_dotctl(module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, DOTCTL_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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
    return f"{header}.{payload}.sig"


def _isolate_dotctl_paths(mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOTBOT_API_AUTH_FILE", raising=False)
    monkeypatch.delenv("DOTBOT_ROOM_ID", raising=False)
    monkeypatch.delenv("DOTBOT_BROWSER", raising=False)
    monkeypatch.delenv("DOTBOT_ALLOW_PLAINTEXT_LOCAL", raising=False)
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


def _http_error(url: str, code: int, body: str = "", headers: dict | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs=headers or {},
        fp=io.BytesIO(body.encode("utf-8")),
    )


class _FakeStudioState:
    def __init__(self, token: str = "api-test-tok"):
        self.token = token
        self.accounts: list[dict] = []
        self.active_id: str | None = None
        self.runtime_auth: dict[str, dict] = {}
        self.requests: list[tuple[str, str, dict | None]] = []
        self.refreshed_payloads: list[tuple[str, dict]] = []
        self.imported_payloads: list[tuple[str, dict]] = []
        self.verify_responses: dict[str, dict] = {}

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
                self._send(200, {"ok": True, "accounts": state.accounts, "active_account": state.active_account()})
                return
            if self.path == "/api/studio/dot-pool/active":
                self._send(200, {"ok": True, "account": state.active_account()})
                return
            if self.path.startswith("/api/studio/dot-pool/accounts/") and self.path.endswith("/runtime-auth"):
                aid = self.path.split("/")[5]
                auth = state.runtime_auth.get(aid)
                if not auth:
                    self._send(404, {"ok": False, "error": "no credentials"})
                    return
                self._send(200, dict(auth))
                return
            self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            state.requests.append(("POST", self.path, payload))
            if not self._auth_ok():
                return
            if self.path == "/api/studio/dot-pool/accounts":
                aid = payload.get("id") or f"acc_{len(state.accounts) + 1}"
                acct = {
                    "id": aid,
                    "label": payload.get("label") or aid,
                    "browser": payload.get("browser") or "api",
                    "room_id": payload.get("room_id") or "",
                    "status": "ready",
                }
                state.accounts.append(acct)
                self._send(200, {"ok": True, "account": dict(acct)})
                return
            if self.path.startswith("/api/studio/dot-pool/accounts/") and self.path.endswith("/refresh-auth"):
                aid = self.path.split("/")[5]
                state.refreshed_payloads.append((aid, payload))
                state.runtime_auth[aid] = dict(payload)
                self._send(200, {"ok": True})
                return
            if self.path.startswith("/api/studio/dot-pool/accounts/") and self.path.endswith("/credentials"):
                aid = self.path.split("/")[5]
                state.imported_payloads.append((aid, payload))
                state.runtime_auth[aid] = dict(payload)
                self._send(200, {"ok": True, "account_id": aid, "room_id": payload.get("room_id"), "expires_at": payload.get("expires_at")})
                return
            if self.path.startswith("/api/studio/dot-pool/accounts/") and self.path.endswith("/verify"):
                aid = self.path.split("/")[5]
                resp = state.verify_responses.get(aid, {"ok": True, "account_id": aid, "room_id": "room_verified"})
                self._send(200, resp)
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


def test_api_driver_list_dots_sorted_messages_and_send(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_dotctl("dotctl_api_basic")
    _isolate_dotctl_paths(mod, tmp_path, monkeypatch)
    tok = _make_jwt(time.time() + 3600, account_id="cgpt_acct_1")
    auth_file = tmp_path / "api-auth.json"
    auth_file.write_text(json.dumps({"access_token": tok, "chatgpt_account_id": "cgpt_acct_1"}), encoding="utf-8")

    seen_calls: list[tuple[str, str, dict, dict | None]] = []

    def _fake_urlopen(req, timeout=30, context=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        headers = {k.lower(): v for k, v in req.header_items()}
        seen_calls.append((req.get_method(), req.full_url, headers, body))
        if "/backend-api/tbo" in req.full_url:
            return _FakeResponse(
                {
                    "items": [
                        {"id": "dot_old", "display_name": "Old", "messaging_room_id": "room_old", "status": "archived"},
                        {"id": "dot_1", "display_name": "Primary", "messaging_room_id": "room_active_1", "status": "active", "is_primary": True},
                    ]
                }
            )
        if req.get_method() == "GET" and "/messages" in req.full_url:
            # Return deliberately reverse-chronological / unsorted items
            return _FakeResponse(
                {
                    "items": [
                        {
                            "id": "m3",
                            "created_at": "2026-12-14T10:02:00Z",
                            "account_user_id": "calpico-member-dot",
                            "content": {"text": "third (dot)"},
                        },
                        {
                            "id": "m1",
                            "created_at": "2026-12-14T10:00:00Z",
                            "account_user_id": "user-self-1",
                            "content": {"text": "first (self)"},
                        },
                        {
                            "id": "m2",
                            "created_at": "2026-12-14T10:01:00Z",
                            "account_user_id": "calpico-member-dot",
                            "content": {"text": "second (dot)"},
                        },
                    ]
                }
            )
        if req.get_method() == "POST" and "/messages" in req.full_url:
            return _FakeResponse(
                {
                    "message": {
                        "id": "m_sent_1",
                        "created_at": "2026-12-14T10:03:00Z",
                        "request_id": body["request_id"],
                    }
                }
            )
        raise AssertionError(f"unexpected URL {req.full_url}")

    monkeypatch.setattr(mod.urllib.request, "urlopen", _fake_urlopen)

    async def _run():
        async with mod.DotApiDriver(auth_file=auth_file) as drv:
            dots = await drv.list_dots(limit=20)
            assert len(dots) == 2
            assert drv.room_id == "room_active_1"

            msgs = await drv.get_messages(limit=32)
            assert [m["mid"] for m in msgs] == ["m1", "m2", "m3"]
            assert msgs[0]["self"] is True and msgs[0]["dot"] is False
            assert msgs[1]["self"] is False and msgs[1]["dot"] is True
            assert msgs[2]["text"] == "third (dot)"

            sent = await drv.send_message("hello dot")
            assert sent["id"] == "m_sent_1"
            assert sent["room_id"] == "room_active_1"
            assert sent["request_id"]

            self_mid, url, alerts = await mod.do_send(drv, "via do_send", "DOT-DONE-T123456-R1")
            assert self_mid == "m_sent_1"
            assert url == "https://chatgpt.com/dots/room/room_active_1"
            assert alerts == []

    asyncio.run(_run())
    post_call = [c for c in seen_calls if c[0] == "POST"][0]
    assert post_call[2]["authorization"] == f"Bearer {tok}"
    assert post_call[2]["chatgpt-account-id"] == "cgpt_acct_1"
    assert post_call[3]["content"] == {"text": "hello dot"}
    assert post_call[3]["request_id"] == post_call[3]["idempotency_token"]
    assert isinstance(post_call[3]["timezone_offset_min"], int)


def test_api_driver_401_auto_refresh_and_studio_writeback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_dotctl("dotctl_api_refresh")
    _isolate_dotctl_paths(mod, tmp_path, monkeypatch)
    old_tok = _make_jwt(time.time() + 3600, account_id="cgpt_old")
    new_tok = _make_jwt(time.time() + 7200, account_id="cgpt_new")

    state = _FakeStudioState(token="tok-ref")
    state.accounts = [{"id": "acc_api", "label": "API主号", "browser": "api", "room_id": "room_r1", "status": "active"}]
    state.active_id = "acc_api"
    state.runtime_auth["acc_api"] = {
        "access_token": old_tok,
        "cookies": "__Secure-next-auth.session-token=sess123; _account=cgpt_old",
        "chatgpt_account_id": "cgpt_old",
        "room_id": "room_r1",
    }

    real_urlopen = mod.urllib.request.urlopen
    api_attempts = [0]

    def _mock_urlopen(req, timeout=30, context=None):
        if req.full_url.startswith("http://127.0.0.1:"):
            return real_urlopen(req, timeout=timeout)
        if req.full_url.startswith(mod.API_SESSION_URL):
            assert "__Secure-next-auth.session-token=sess123" in dict(req.header_items()).get("Cookie", "")
            return _FakeResponse({"accessToken": new_tok, "account": {"id": "cgpt_new"}, "user": {"email": "user@example.com"}})
        if "/backend-api/messaging/rooms/room_r1/messages" in req.full_url:
            api_attempts[0] += 1
            if api_attempts[0] == 1:
                raise _http_error(req.full_url, 401, '{"detail":"token expired"}')
            assert dict(req.header_items()).get("Authorization") == f"Bearer {new_tok}"
            return _FakeResponse({"items": [{"id": "m1", "created_at": "2026-12-14T12:00:00Z", "account_user_id": "calpico-member-1", "content": {"text": "ok"}}]})
        raise AssertionError(f"unexpected url {req.full_url}")

    with _fake_studio(state) as studio_url:
        mod.configure_runtime(argparse.Namespace(studio_url=studio_url, studio_token="tok-ref", account="acc_api"))
        assert mod.is_api_mode() is True
        assert mod.POOL_ROOM_ID == "room_r1"
        assert mod.POOL_ACCOUNT_ID == "acc_api"

        monkeypatch.setattr(mod.urllib.request, "urlopen", _mock_urlopen)

        async def _run():
            async with mod.make_driver() as drv:
                assert isinstance(drv, mod.DotApiDriver)
                msgs = await drv.get_messages(limit=10)
                assert len(msgs) == 1 and msgs[0]["text"] == "ok"

        asyncio.run(_run())
        assert api_attempts[0] == 2
        assert state.refreshed_payloads
        aid, payload = state.refreshed_payloads[-1]
        assert aid == "acc_api"
        assert payload["access_token"] == new_tok


def test_api_driver_401_no_cookies_and_403_raise_need_human(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_dotctl("dotctl_api_errors")
    _isolate_dotctl_paths(mod, tmp_path, monkeypatch)
    tok = _make_jwt(time.time() + 3600)
    auth_file = tmp_path / "api-auth.json"
    auth_file.write_text(json.dumps({"access_token": tok, "room_id": "room_e1"}), encoding="utf-8")

    # 401 without cookies -> NeedHuman (exit 5)
    monkeypatch.setattr(
        mod.urllib.request,
        "urlopen",
        lambda req, timeout=30, context=None: (_ for _ in ()).throw(_http_error(req.full_url, 401, "expired")),
    )
    with pytest.raises(mod.NeedHuman, match="凭据缺失或已过期"):
        asyncio.run(mod.DotApiDriver(auth_file=auth_file).get_messages())

    # 403 -> NeedHuman (exit 5)
    monkeypatch.setattr(
        mod.urllib.request,
        "urlopen",
        lambda req, timeout=30, context=None: (_ for _ in ()).throw(_http_error(req.full_url, 403, "cf challenge")),
    )
    with pytest.raises(mod.NeedHuman, match="HTTP 403"):
        asyncio.run(mod.DotApiDriver(auth_file=auth_file).get_messages())

    # Missing credentials -> NeedHuman (exit 5)
    with pytest.raises(mod.NeedHuman, match="凭据缺失或已过期"):
        asyncio.run(mod.DotApiDriver(auth_file=tmp_path / "nonexistent.json").get_messages())


def test_cmd_wait_api_collects_codes_sentinel_refusal_and_429_quota(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_dotctl("dotctl_api_wait")
    _isolate_dotctl_paths(mod, tmp_path, monkeypatch)
    tok = _make_jwt(time.time() + 3600)

    state = _FakeStudioState(token="tok-wait")
    state.accounts = [
        {"id": "acc_api_1", "label": "API-1", "browser": "api", "room_id": "room_w1", "status": "active"},
        {"id": "acc_api_2", "label": "API-2", "browser": "api", "room_id": "room_w2", "status": "ready"},
    ]
    state.active_id = "acc_api_1"
    state.runtime_auth["acc_api_1"] = {"access_token": tok, "room_id": "room_w1"}

    real_urlopen = mod.urllib.request.urlopen
    scenario = {"mode": "done", "code": ""}

    def _mock_urlopen(req, timeout=30, context=None):
        if req.full_url.startswith("http://127.0.0.1:"):
            return real_urlopen(req, timeout=timeout)
        if scenario["mode"] == "429":
            raise _http_error(req.full_url, 429, '{"detail":"You have reached your usage limit"}', headers={"Retry-After": "45"})
        if scenario["mode"] == "refused":
            return _FakeResponse(
                {
                    "items": [
                        {"id": "self-ref", "created_at": "2026-12-14T10:00:00Z", "account_user_id": "u1", "content": {"text": "req DOT-DONE-TA00002-R1"}},
                        {"id": "dot-ref", "created_at": "2026-12-14T10:00:10Z", "account_user_id": "calpico-member-1", "content": {"text": "【任务 TA00002-R1】抱歉，我无法启动 Astra 来执行这个任务。"}},
                    ]
                }
            )
        return _FakeResponse(
            {
                "items": [
                    {"id": "self-1", "created_at": "2026-12-14T10:00:00Z", "account_user_id": "u1", "content": {"text": "req DOT-DONE-TA00001-R1"}},
                    {
                        "id": "dot-1",
                        "created_at": "2026-12-14T10:00:10Z",
                        "account_user_id": "calpico-member-1",
                        "content": {"text": f"【任务 TA00001-R1 · Astra 1】\n核对码：{scenario['code']}\n完成结果。"},
                    },
                    {
                        "id": "dot-2",
                        "created_at": "2026-12-14T10:00:12Z",
                        "account_user_id": "calpico-member-1",
                        "content": {"text": "DOT-DONE-TA00001-R1"},
                    },
                ]
            }
        )

    now = [1_700_000_000.0]

    class _Clk:
        def time(self):
            return now[0]

        def sleep(self, s):
            now[0] += s

        def __getattr__(self, k):
            return getattr(time, k)

    with _fake_studio(state) as studio_url:
        mod.configure_runtime(argparse.Namespace(studio_url=studio_url, studio_token="tok-wait", account="acc_api_1"))
        monkeypatch.setattr(mod.urllib.request, "urlopen", _mock_urlopen)
        monkeypatch.setattr(mod, "time", _Clk())

        # 1) Brief mode check code + sentinel -> EXIT_DONE (0)
        t1 = mod.new_task("demo", tmp_path / "demo", "orig goal", "api brief")
        t1["tid"] = "TA00001"
        r1 = mod.make_round(
            t1,
            {"request": "do work", "tasks": ["sub1"], "count": 1, "model": mod.DEFAULT_MODEL, "effort": "Max", "inline": False, "solo": True, "fresh": False},
        )
        assert r1["driver"] == "api"
        assert r1["room_id"] == "room_w1"
        r1.update(status="running", self_mid="self-1", sent_at=now[0])
        scenario["code"] = r1["astras"][0]["code"]
        mod.save_task(t1)
        mod.add_active("TA00001", 1, r1)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc1 = mod.cmd_wait("TA00001", 120, 600, poll=10)
        assert rc1 == mod.EXIT_DONE
        assert "Astra 1 ✓" in buf.getvalue()

        # 2) Refusal (no_astra) -> EXIT_REFUSED (6)
        scenario["mode"] = "refused"
        t2 = mod.new_task("demo", tmp_path / "demo", None, "api refusal")
        t2["tid"] = "TA00002"
        r2 = mod.make_round(
            t2,
            {"request": "do work", "tasks": [], "count": 2, "model": mod.DEFAULT_MODEL, "effort": "Max", "inline": False, "solo": True, "fresh": False},
        )
        r2.update(status="running", self_mid="self-ref", sent_at=now[0])
        mod.save_task(t2)
        mod.add_active("TA00002", 1, r2)

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = mod.cmd_wait("TA00002", 300, 600, poll=20)
        assert rc2 == mod.EXIT_REFUSED
        assert "Dot 没有启动 Astra" in buf2.getvalue()

        # 3) HTTP 429 -> report-limit + switch to acc_api_2 + EXIT_QUOTA (7)
        scenario["mode"] = "429"
        t3 = mod.new_task("demo", tmp_path / "demo", None, "api 429")
        t3["tid"] = "TA00003"
        r3 = mod.make_round(
            t3,
            {"request": "do work", "tasks": [], "count": 2, "model": mod.DEFAULT_MODEL, "effort": "Max", "inline": False, "solo": True, "fresh": False},
        )
        r3.update(status="running", self_mid="self-429", sent_at=now[0])
        mod.save_task(t3)
        mod.add_active("TA00003", 1, r3)

        buf3 = io.StringIO()
        with contextlib.redirect_stdout(buf3):
            rc3 = mod.cmd_wait("TA00003", 120, 600, poll=10)
        assert rc3 == mod.EXIT_QUOTA
        assert state.active_id == "acc_api_2"
        assert "Retry-After: 45s" in buf3.getvalue()
        assert "dotctl retry TA00003" in buf3.getvalue()


def test_do_status_cmd_launch_restart_and_no_browser_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_dotctl("dotctl_api_status_launch")
    _isolate_dotctl_paths(mod, tmp_path, monkeypatch)
    tok = _make_jwt(time.time() + 3600)
    new_tok = _make_jwt(time.time() + 7200)
    auth_file = tmp_path / "api-auth.json"
    auth_file.write_text(
        json.dumps({"access_token": tok, "cookies": "sess=abc", "room_id": "room_st1"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(mod, "BROWSER", "api")
    monkeypatch.setattr(mod, "POOL_ROOM_ID", "room_st1")
    monkeypatch.setattr(mod, "ROOM_ID", "room_st1")
    monkeypatch.setattr(mod, "STUDIO_URL", "")
    monkeypatch.setattr(
        mod.subprocess,
        "Popen",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("browser Popen must not be called in API mode")),
    )

    def _mock_urlopen(req, timeout=30, context=None):
        if req.full_url.startswith(mod.API_SESSION_URL):
            return _FakeResponse({"accessToken": new_tok})
        if "/messages" in req.full_url:
            return _FakeResponse(
                {
                    "items": [
                        {"id": "m1", "created_at": "2026-12-14T11:00:00Z", "account_user_id": "calpico-member-1", "content": {"text": "hi from dot"}}
                    ]
                }
            )
        raise AssertionError(f"unexpected {req.full_url}")

    monkeypatch.setattr(mod.urllib.request, "urlopen", _mock_urlopen)

    st = mod.session(mod.do_status)
    assert st["browser"] == "ok"
    assert st["driver"] == "api"
    assert st["transport"] == "api"
    assert st["room_id"] == "room_st1"
    assert st["logged_in"] is True
    assert st["composer_ready"] is True
    assert st["cloudflare_check"] is False
    assert st["messages_loaded"] == 1
    assert st["token_expires_at"]

    assert mod.cmd_launch() == mod.EXIT_DONE
    assert "API 直连已就绪" in capsys.readouterr().out

    assert mod.cmd_restart() == mod.EXIT_DONE
    assert "API 凭据已刷新并就绪" in capsys.readouterr().out

    # _ensure_studio_account_launched short-circuits to True for API accounts
    assert mod._ensure_studio_account_launched({"id": "acc_api", "browser": "api"}) is True


def test_pool_list_import_and_verify_studio_and_local_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_dotctl("dotctl_api_pool_cli")
    _isolate_dotctl_paths(mod, tmp_path, monkeypatch)
    tok = _make_jwt(time.time() + 3600, account_id="cgpt_imp_1", email="imp@example.com")
    sess_file = tmp_path / "session.json"
    sess_file.write_text(json.dumps({"accessToken": tok, "cookies": "a=b; _account=cgpt_imp_1"}), encoding="utf-8")

    state = _FakeStudioState(token="tok-pool")
    state.accounts = [
        {"id": "acc_api_ok", "label": "API好号", "browser": "api", "room_id": "room_ok", "status": "active", "has_credentials": True, "token_expires_at": "2099-01-01T00:00:00Z"},
        {"id": "acc_api_exp", "label": "API过期", "browser": "api", "room_id": "room_exp", "status": "ready", "has_credentials": True, "token_expires_at": "2020-01-01T00:00:00Z"},
        {"id": "acc_api_miss", "label": "API缺凭据", "browser": "api", "room_id": "", "status": "ready", "has_credentials": False},
    ]
    state.active_id = "acc_api_ok"
    state.verify_responses["acc_api_ok"] = {"ok": True, "account_id": "acc_api_ok", "room_id": "room_ok"}

    with _fake_studio(state) as studio_url:
        mod.configure_runtime(argparse.Namespace(studio_url=studio_url, studio_token="tok-pool", account=None), need_account=False)

        # pool list shows driver=api, room=..., cred=ok/expired/missing
        assert mod.cmd_pool(argparse.Namespace(pool_cmd="list")) == mod.EXIT_DONE
        out_list = capsys.readouterr().out
        assert "driver=api  room=room_ok  cred=ok" in out_list
        assert "driver=api  room=room_exp  cred=expired" in out_list
        assert "driver=api  room=-  cred=missing" in out_list

        # pool import with --create --label --room
        rc_imp = mod.cmd_pool(
            argparse.Namespace(
                pool_cmd="import",
                target="acc_new_api",
                import_file=str(sess_file),
                import_stdin=False,
                room="room_new",
                create=True,
                import_label="新建API号",
            )
        )
        assert rc_imp == mod.EXIT_DONE
        assert any(aid == "acc_new_api" and p["room_id"] == "room_new" for aid, p in state.imported_payloads)
        capsys.readouterr()

        # pool verify via Studio
        rc_ver = mod.cmd_pool(argparse.Namespace(pool_cmd="verify", account_id="acc_api_ok"))
        assert rc_ver == mod.EXIT_DONE
        ver_out = json.loads(capsys.readouterr().out)
        assert ver_out["ok"] is True and ver_out["room_id"] == "room_ok"

    # Studio unreachable -> default pool import refuses silent plaintext fallback
    mod.configure_runtime(argparse.Namespace(studio_url="http://127.0.0.1:1", studio_token="tok-pool", account=None), need_account=False)
    local_file = tmp_path / "api-auth.json"
    rc_refused = mod.cmd_pool(
        argparse.Namespace(
            pool_cmd="import",
            target="local_slot",
            import_file=str(sess_file),
            import_stdin=False,
            room="room_local",
            create=False,
            import_label=None,
            allow_plaintext_local=False,
        )
    )
    assert rc_refused == mod.EXIT_ERR
    assert not local_file.exists()
    refused_err = capsys.readouterr().err
    assert "--allow-plaintext-local" in refused_err

    # Explicit --allow-plaintext-local opt-in writes 0600 local api-auth.json
    rc_local = mod.cmd_pool(
        argparse.Namespace(
            pool_cmd="import",
            target="local_slot",
            import_file=str(sess_file),
            import_stdin=False,
            room="room_local",
            create=False,
            import_label=None,
            allow_plaintext_local=True,
        )
    )
    assert rc_local == mod.EXIT_DONE
    assert local_file.is_file()
    if os.name == "posix":  # Windows mode bits are not an ACL
        assert stat.S_IMODE(os.stat(local_file).st_mode) == 0o600
    store = json.loads(local_file.read_text(encoding="utf-8"))
    assert store["version"] == 2
    assert store["accounts"]["local_slot"]["room_id"] == "room_local"
    assert store["accounts"]["local_slot"]["access_token"] == tok
    capsys.readouterr()

    # Env DOTBOT_ALLOW_PLAINTEXT_LOCAL=1 also opts in
    monkeypatch.setenv("DOTBOT_ALLOW_PLAINTEXT_LOCAL", "1")
    rc_env = mod.cmd_pool(
        argparse.Namespace(
            pool_cmd="import",
            target="local_slot_env",
            import_file=str(sess_file),
            import_stdin=False,
            room="room_env",
            create=False,
            import_label=None,
            allow_plaintext_local=False,
        )
    )
    assert rc_env == mod.EXIT_DONE
    store_env = json.loads(local_file.read_text(encoding="utf-8"))
    assert store_env["accounts"]["local_slot_env"]["room_id"] == "room_env"
    monkeypatch.delenv("DOTBOT_ALLOW_PLAINTEXT_LOCAL", raising=False)
    capsys.readouterr()

    # Local verify fallback when Studio is unreachable
    def _mock_local_verify_urlopen(req, timeout=30, context=None):
        if "/backend-api/tbo" in req.full_url:
            return _FakeResponse({"items": [{"id": "d1", "messaging_room_id": "room_local", "status": "active"}]})
        if "/messages" in req.full_url:
            return _FakeResponse({"items": [{"id": "m1", "created_at": "2026-12-14T10:00:00Z", "account_user_id": "calpico-member-1", "content": {"text": "ok"}}]})
        raise urllib.error.URLError("studio down")

    monkeypatch.setattr(mod.urllib.request, "urlopen", _mock_local_verify_urlopen)
    rc_lver = mod.cmd_pool(argparse.Namespace(pool_cmd="verify", account_id="local_slot"))
    assert rc_lver == mod.EXIT_DONE
    lver_out = json.loads(capsys.readouterr().out)
    assert lver_out["ok"] is True and lver_out["room_id"] == "room_local"


def test_cross_slot_switch_wait_still_uses_original_api_driver_and_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """After switching global pool to a Firefox slot, `cmd_wait` for an API round still uses DotApiDriver + original account_id."""
    mod = _load_dotctl("dotctl_api_cross_slot")
    _isolate_dotctl_paths(mod, tmp_path, monkeypatch)
    tok = _make_jwt(time.time() + 3600)

    state = _FakeStudioState(token="tok-cross")
    state.accounts = [
        {"id": "acc_api_orig", "label": "原API号", "browser": "api", "room_id": "room_orig", "status": "ready"},
        {"id": "acc_ff_now", "label": "当前Firefox号", "browser": "firefox", "debug_port": 9334, "status": "active"},
    ]
    state.active_id = "acc_ff_now"
    state.runtime_auth["acc_api_orig"] = {"access_token": tok, "room_id": "room_orig"}

    real_urlopen = mod.urllib.request.urlopen

    def _mock_urlopen(req, timeout=30, context=None):
        if req.full_url.startswith("http://127.0.0.1:"):
            return real_urlopen(req, timeout=timeout)
        assert "/backend-api/messaging/rooms/room_orig/messages" in req.full_url
        return _FakeResponse(
            {
                "items": [
                    {"id": "self-x", "created_at": "2026-12-14T10:00:00Z", "account_user_id": "u1", "content": {"text": "req DOT-DONE-TB00001-R1"}},
                    {"id": "dot-x", "created_at": "2026-12-14T10:00:05Z", "account_user_id": "calpico-member-1", "content": {"text": "【任务 TB00001-R1】全部完成\nDOT-DONE-TB00001-R1"}},
                ]
            }
        )

    class _ForbidBidi:
        def __init__(self, *a, **kw):
            raise AssertionError("Bidi must not be constructed for an API round")

    with _fake_studio(state) as studio_url:
        # Global runtime is currently on Firefox slot acc_ff_now (port 9334)
        mod.configure_runtime(argparse.Namespace(studio_url=studio_url, studio_token="tok-cross", account=None))
        assert mod.BROWSER == "firefox"
        assert mod.PORT == 9334
        assert mod.current_account_id() == "acc_ff_now"

        # Create a round recorded with driver="api", account_id="acc_api_orig", room_id="room_orig"
        t = mod.new_task("demo", tmp_path / "demo", None, "cross slot")
        t["tid"] = "TB00001"
        r = mod.make_round(
            t,
            {"request": "run api", "tasks": [], "count": 2, "model": mod.DEFAULT_MODEL, "effort": "Max", "inline": False, "solo": True, "fresh": False},
        )
        r.update(
            status="running",
            self_mid="self-x",
            sent_at=time.time(),
            driver="api",
            account_id="acc_api_orig",
            account_label="原API号",
            room_id="room_orig",
            port=9333,
        )
        mod.save_task(t)
        mod.add_active("TB00001", 1, r, port=9333)

        monkeypatch.setattr(mod, "Bidi", _ForbidBidi)
        monkeypatch.setattr(mod.urllib.request, "urlopen", _mock_urlopen)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.cmd_wait("TB00001", 60, 600, poll=1)
        assert rc == mod.EXIT_DONE
        assert "全部完成" in buf.getvalue()
        assert any(
            m == "GET" and p == "/api/studio/dot-pool/accounts/acc_api_orig/runtime-auth"
            for m, p, _ in state.requests
        )
