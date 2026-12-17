"""Unit tests for direct-API client and encrypted-vault Dot account pool."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

from cosmos_mcp.core import dot_api_client as api
from cosmos_mcp.core.crypto_box import secret_vault_json_path
from cosmos_mcp.core.dot_account_pool import (
    delete_account,
    get_account_runtime_auth,
    get_pool_status,
    launch_account_browser,
    refresh_account_api_token,
    report_limit,
    resolve_active_account,
    restore_active_browser,
    set_account_credentials,
    set_account_window_state,
    stop_account_browser,
    upsert_account,
    verify_account_api,
)


def _make_jwt(payload: dict) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8")).decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{hdr}.{body}.sigpart123456"


def _future_exp(hours: int = 2) -> int:
    return int((datetime.now(timezone.utc) + timedelta(hours=hours)).timestamp())


def _past_exp(hours: int = 2) -> int:
    return int((datetime.now(timezone.utc) - timedelta(hours=hours)).timestamp())


class _FakeHttpResp:
    def __init__(self, body: dict | str, status: int = 200) -> None:
        self.status = status
        raw = json.dumps(body) if isinstance(body, (dict, list)) else str(body)
        self._bytes = raw.encode("utf-8")

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_decode_jwt_payload_claim_priority_and_invalid() -> None:
    exp = _future_exp(3)
    jwt_nested = _make_jwt(
        {
            "exp": exp,
            "chatgpt_account_id": "top-acct",
            "email": "top@example.com",
            "https://api.openai.com/auth": {"chatgpt_account_id": "nested-acct"},
            "https://api.openai.com/profile": {"email": "nested@example.com"},
        }
    )
    decoded = api.decode_jwt_payload(jwt_nested)
    assert decoded is not None
    assert decoded["exp"] == exp
    assert decoded["chatgpt_account_id"] == "nested-acct"
    assert decoded["email"] == "nested@example.com"

    jwt_top = _make_jwt({"exp": exp, "chatgpt_account_id": "only-top", "email": "only@example.com"})
    decoded_top = api.decode_jwt_payload(jwt_top)
    assert decoded_top is not None
    assert decoded_top["chatgpt_account_id"] == "only-top"
    assert decoded_top["email"] == "only@example.com"

    assert api.decode_jwt_payload("") is None
    assert api.decode_jwt_payload("not-a-jwt") is None
    assert api.decode_jwt_payload("a.!!!.c") is None


def test_parse_session_credential_input_four_formats() -> None:
    exp = _future_exp(4)
    tok = _make_jwt(
        {
            "exp": exp,
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_jwt_1"},
            "https://api.openai.com/profile": {"email": "jwt@example.com"},
        }
    )

    # 1. Full /api/auth/session JSON
    session_json = json.dumps(
        {
            "accessToken": tok,
            "account": {"id": "acct_session_1"},
            "user": {"email": "session@example.com"},
            "expires": "2027-01-01T00:00:00Z",
        }
    )
    p1 = api.parse_session_credential_input(session_json)
    assert p1["access_token"] == tok
    assert p1["chatgpt_account_id"] == "acct_session_1"
    assert p1["email"] == "session@example.com"
    assert p1["expires_at"] is not None
    assert p1["cookies"] == ""

    # 2. Bare JWT string (with or without Bearer prefix)
    p2 = api.parse_session_credential_input(tok)
    assert p2["access_token"] == tok
    assert p2["chatgpt_account_id"] == "acct_jwt_1"
    assert p2["email"] == "jwt@example.com"
    assert p2["expires_at"] is not None

    p2b = api.parse_session_credential_input(f"Bearer {tok}")
    assert p2b["access_token"] == tok

    # 3a. Cookie JSON array
    cookie_arr = json.dumps(
        [
            {"name": "__Secure-next-auth.session-token", "value": "sess_val_1"},
            {"name": "_account", "value": "acct_cookie_arr"},
        ]
    )
    p3a = api.parse_session_credential_input(cookie_arr)
    assert "__Secure-next-auth.session-token=sess_val_1" in p3a["cookies"]
    assert p3a["chatgpt_account_id"] == "acct_cookie_arr"
    assert p3a["access_token"] == ""

    # 3b. Cookie dict
    p3b = api.parse_session_credential_input(
        {"__Secure-next-auth.session-token": "sess_val_2", "_account": "acct_cookie_dict"}
    )
    assert "__Secure-next-auth.session-token=sess_val_2" in p3b["cookies"]
    assert p3b["chatgpt_account_id"] == "acct_cookie_dict"

    # 3c. Bare Cookie: header string
    p3c = api.parse_session_credential_input("Cookie: oai-did=123; _account=acct_cookie_hdr; foo=bar")
    assert p3c["cookies"] == "oai-did=123; _account=acct_cookie_hdr; foo=bar"
    assert p3c["chatgpt_account_id"] == "acct_cookie_hdr"

    # 4. Mixed object
    p4 = api.parse_session_credential_input(
        {
            "access_token": tok,
            "cookieHeader": "Cookie: __Secure-next-auth.session-token=mix_val",
            "account_id": "acct_mix",
            "room_id": "room_mix_99",
        }
    )
    assert p4["access_token"] == tok
    assert p4["cookies"] == "__Secure-next-auth.session-token=mix_val"
    assert p4["chatgpt_account_id"] == "acct_mix"
    assert p4["room_id"] == "room_mix_99"


def test_redact_headers_pick_dot_and_api_http_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    tok = _make_jwt({"exp": _future_exp(1)})
    redacted = api.redact_sensitive(f"Authorization: Bearer {tok}\nCookie: __Secure-token=abc123\n{tok}")
    assert tok not in redacted
    assert "abc123" not in redacted
    assert "Bearer [REDACTED]" in redacted
    assert "[REDACTED_JWT]" in redacted

    hdrs = api.build_auth_headers(tok, chatgpt_account_id="acct_42")
    assert hdrs["Authorization"] == f"Bearer {tok}"
    assert hdrs["chatgpt-account-id"] == "acct_42"
    assert hdrs["oai-language"] == "en-US"
    assert "Chrome/" in hdrs["User-Agent"]

    # pick_default_dot priority: active > is_primary > first with room_id
    dots = [
        {"dot_id": "d0", "room_id": None, "status": "active", "is_primary": True},
        {"dot_id": "d1", "room_id": "room_1", "status": "paused", "is_primary": False},
        {"dot_id": "d2", "room_id": "room_2", "status": "paused", "is_primary": True},
        {"dot_id": "d3", "room_id": "room_3", "status": "active", "is_primary": False},
    ]
    assert api.pick_default_dot(dots)["dot_id"] == "d3"
    assert api.pick_default_dot(dots[:3])["dot_id"] == "d2"
    assert api.pick_default_dot(dots[:2])["dot_id"] == "d1"
    assert api.pick_default_dot(dots[:1]) is None

    # refresh_session_token error code mapping: 403 / 401 / 429 / missing token
    def _raise_http(code: int, retry_after: str | None = None):
        def _fake_open(req, timeout=15.0, context=None):
            hdr = Message()
            if retry_after is not None:
                hdr["Retry-After"] = retry_after
            raise HTTPError(req.full_url, code, "err", hdr, BytesIO(b"blocked"))

        return _fake_open

    monkeypatch.setattr(api, "urlopen", _raise_http(403))
    with pytest.raises(api.DotApiError) as ei_403:
        api.refresh_session_token("a=1")
    assert ei_403.value.code == "CF_CHALLENGE"
    assert ei_403.value.status == 403

    monkeypatch.setattr(api, "urlopen", _raise_http(401))
    with pytest.raises(api.DotApiError) as ei_401:
        api.refresh_session_token("a=1")
    assert ei_401.value.code == "AUTH_EXPIRED"

    monkeypatch.setattr(api, "urlopen", _raise_http(429, retry_after="12"))
    with pytest.raises(api.DotApiError) as ei_429:
        api.refresh_session_token("a=1")
    assert ei_429.value.code == "RATE_LIMITED"
    assert ei_429.value.retry_after_ms == 12000

    monkeypatch.setattr(api, "urlopen", lambda req, timeout=15.0, context=None: _FakeHttpResp({}))
    with pytest.raises(api.DotApiError) as ei_empty:
        api.refresh_session_token("a=1")
    assert ei_empty.value.code == "AUTH_EXPIRED"

    # list_dots, get_room_messages, send_room_message happy paths
    def _fake_api_open(req, timeout=15.0, context=None):
        if "/backend-api/tbo" in req.full_url:
            return _FakeHttpResp(
                {
                    "items": [
                        {
                            "id": "dot_1",
                            "display_name": "Main Dot",
                            "messaging_room_id": "room_abc",
                            "status": "active",
                            "active_root_thread_id": "thr_1",
                            "is_primary": True,
                        }
                    ]
                }
            )
        if req.get_method() == "GET" and "/messages" in req.full_url:
            return _FakeHttpResp(
                {
                    "items": [
                        {
                            "id": "m1",
                            "created_at": "2026-12-14T10:00:00Z",
                            "account_user_id": "calpico-member-xyz",
                            "content": {"text": "hello from dot", "attachments": []},
                            "request_id": "req_1",
                        }
                    ]
                }
            )
        if req.get_method() == "POST" and "/messages" in req.full_url:
            sent = json.loads(req.data.decode("utf-8"))
            return _FakeHttpResp(
                {
                    "message": {
                        "id": "m2",
                        "created_at": "2026-12-14T10:01:00Z",
                        "request_id": sent["request_id"],
                    }
                }
            )
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr(api, "urlopen", _fake_api_open)
    dots_out = api.list_dots(tok, chatgpt_account_id="acct_42")
    assert len(dots_out) == 1
    assert dots_out[0]["room_id"] == "room_abc"
    assert dots_out[0]["dot_id"] == "dot_1"

    msgs = api.get_room_messages("room_abc", tok)
    assert len(msgs) == 1
    assert msgs[0]["is_dot"] is True
    assert msgs[0]["text"] == "hello from dot"

    sent_res = api.send_room_message("room_abc", "ping", tok, request_id="req_fixed")
    assert sent_res["id"] == "m2"
    assert sent_res["request_id"] == "req_fixed"
    assert sent_res["room_id"] == "room_abc"


def test_vault_encryption_no_plaintext_leak_and_room_autodiscovery(tmp_path: Path) -> None:
    tok = _make_jwt(
        {
            "exp": _future_exp(6),
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_vault_1"},
            "https://api.openai.com/profile": {"email": "vault@example.com"},
        }
    )
    secret_cookie = "__Secure-next-auth.session-token=SUPER_SECRET_COOKIE_VALUE_999"

    # Plaintext credentials via upsert_account remain strictly rejected.
    with pytest.raises(ValueError, match="安全"):
        upsert_account(tmp_path, {"label": "非法 API 槽位", "browser": "api", "access_token": tok})

    # Invalid room_id rejected.
    with pytest.raises(ValueError, match="控制字符"):
        upsert_account(tmp_path, {"label": "坏 room", "browser": "api", "room_id": "bad\nroom"})
    with pytest.raises(ValueError, match="128"):
        upsert_account(tmp_path, {"label": "长 room", "browser": "api", "room_id": "r" * 129})

    created = upsert_account(tmp_path, {"label": "直连主号", "browser": "api"})
    acc = created["account"]
    assert acc["browser"] == "api"
    assert acc["transport"] == "api"
    assert acc["has_credentials"] is False
    assert acc["automation_ready"] is False
    assert acc["session_ready"] is False
    assert acc["running_mode"] == "none"
    assert acc["launch_mode_hint"] == "api"

    # Import credentials with mocked list_dots -> auto-discovers room_id and dot_id.
    res = set_account_credentials(
        tmp_path,
        acc["id"],
        {"accessToken": tok, "cookies": secret_cookie},
        list_dots_fn=lambda t, a: [
            {"dot_id": "dot_idle", "room_id": "room_idle", "status": "paused", "is_primary": False},
            {"dot_id": "dot_main", "room_id": "room_auto_777", "status": "active", "is_primary": True},
        ],
    )
    assert res["ok"] is True
    assert res["room_auto_bound"] is True
    assert res["warning"] == ""
    assert res["account"]["room_id"] == "room_auto_777"
    assert res["account"]["dot_id"] == "dot_main"
    assert res["account"]["chatgpt_account_id"] == "acct_vault_1"
    assert res["account"]["account_email"] == "vault@example.com"
    assert res["account"]["has_credentials"] is True
    assert res["account"]["has_cookies"] is True
    assert res["account"]["token_expired"] is False
    assert res["account"]["running_mode"] == "api"
    assert res["account"]["session_ready"] is True
    assert res["account"]["automation_ready"] is True

    # Ensure zero plaintext token/cookie in dot_account_pool.json AND in all public responses.
    pool_disk_text = (tmp_path / "dot_account_pool.json").read_text(encoding="utf-8")
    assert tok not in pool_disk_text
    assert "SUPER_SECRET_COOKIE_VALUE_999" not in pool_disk_text

    status_dump = json.dumps(get_pool_status(tmp_path), ensure_ascii=False)
    active_dump = json.dumps(resolve_active_account(tmp_path), ensure_ascii=False)
    set_dump = json.dumps(res, ensure_ascii=False)
    for blob in (status_dump, active_dump, set_dump):
        assert tok not in blob
        assert "SUPER_SECRET_COOKIE_VALUE_999" not in blob

    # Vault file exists and is encrypted (no plaintext token inside).
    vault_path = secret_vault_json_path(tmp_path, f"dot_pool_cred_{acc['id']}")
    assert vault_path.is_file()
    vault_raw = vault_path.read_text(encoding="utf-8")
    assert tok not in vault_raw
    assert "SUPER_SECRET_COOKIE_VALUE_999" not in vault_raw

    # get_account_runtime_auth unseals credentials for local loopback dotctl.
    runtime_auth = get_account_runtime_auth(tmp_path, acc["id"])
    assert runtime_auth["ok"] is True
    assert runtime_auth["access_token"] == tok
    assert runtime_auth["cookies"] == secret_cookie
    assert runtime_auth["room_id"] == "room_auto_777"
    assert runtime_auth["dot_id"] == "dot_main"
    assert runtime_auth["chatgpt_account_id"] == "acct_vault_1"

    # Deleting the slot cleans up its encrypted vault file.
    del_res = delete_account(tmp_path, acc["id"])
    assert del_res["ok"] is True
    assert not vault_path.exists()


def test_verify_account_api_401_auto_cookie_refresh_and_room_bind(tmp_path: Path) -> None:
    stale_tok = _make_jwt({"exp": _past_exp(1), "chatgpt_account_id": "acct_r1"})
    fresh_tok = _make_jwt(
        {
            "exp": _future_exp(5),
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_r1"},
            "https://api.openai.com/profile": {"email": "refreshed@example.com"},
        }
    )
    cookie_str = "__Secure-next-auth.session-token=refreshable_cookie"

    acc = upsert_account(tmp_path, {"label": "自动刷新号", "browser": "api"})["account"]
    set_account_credentials(
        tmp_path,
        acc["id"],
        {"accessToken": stale_tok, "cookies": cookie_str},
        skip_probe=True,
    )

    list_calls: list[str] = []
    refresh_calls: list[str] = []

    def _mock_list_dots(token: str, acct_id: str | None):
        list_calls.append(token)
        if token == stale_tok:
            raise api.DotApiError("Unauthorized", code="AUTH_EXPIRED", status=401)
        return [{"dot_id": "dot_new", "room_id": "room_bound_after_refresh", "status": "active", "is_primary": True}]

    def _mock_refresh(cookies: str):
        refresh_calls.append(cookies)
        return {
            "access_token": fresh_tok,
            "chatgpt_account_id": "acct_r1",
            "email": "refreshed@example.com",
            "expires_at": datetime.fromtimestamp(_future_exp(5), tz=timezone.utc).isoformat(),
        }

    verified = verify_account_api(
        tmp_path,
        acc["id"],
        list_dots_fn=_mock_list_dots,
        refresh_fn=_mock_refresh,
    )
    assert verified["ok"] is True
    assert verified["connected"] is True
    assert verified["room_id"] == "room_bound_after_refresh"
    assert verified["error_code"] == ""
    assert list_calls == [stale_tok, fresh_tok]
    assert refresh_calls == [cookie_str]

    # Vault now holds the refreshed token, and slot metadata has the newly bound room_id.
    auth = get_account_runtime_auth(tmp_path, acc["id"])
    assert auth["access_token"] == fresh_tok
    assert auth["room_id"] == "room_bound_after_refresh"

    # refresh_account_api_token updates vault and returns redacted status.
    newer_tok = _make_jwt({"exp": _future_exp(8), "chatgpt_account_id": "acct_r1"})
    ref_res = refresh_account_api_token(tmp_path, acc["id"], access_token=newer_tok)
    assert ref_res["ok"] is True
    assert newer_tok not in json.dumps(ref_res)
    assert get_account_runtime_auth(tmp_path, acc["id"])["access_token"] == newer_tok


def test_api_slots_quota_failover_and_no_browser_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    popen_calls: list[list[str]] = []
    monkeypatch.setattr(dap.subprocess, "Popen", lambda argv, **kw: popen_calls.append(list(argv)))

    tok1 = _make_jwt({"exp": _future_exp(4)})
    tok2 = _make_jwt({"exp": _future_exp(4)})

    a1 = upsert_account(tmp_path, {"label": "API 主号", "browser": "api", "priority": 1})["account"]
    a2 = upsert_account(tmp_path, {"label": "API 备号", "browser": "api", "priority": 5})["account"]

    # Launch before importing credentials raises ValueError telling user to import session JSON.
    with pytest.raises(ValueError, match="会话"):
        launch_account_browser(tmp_path, a1["id"])

    set_account_credentials(tmp_path, a1["id"], tok1, room_id="room_a1", skip_probe=True)
    set_account_credentials(tmp_path, a2["id"], tok2, room_id="room_a2", skip_probe=True)

    # launch / stop / window / restore are all safe no-ops with zero browser subprocesses.
    l_res = launch_account_browser(tmp_path, a1["id"])
    assert l_res["ok"] is True
    assert l_res["mode"] == "api"
    assert l_res["launched"] is False
    assert l_res["already_running"] is True
    assert l_res["account"]["automation_ready"] is True

    s_res = stop_account_browser(tmp_path, a1["id"])
    assert s_res["ok"] is True
    assert s_res["stopped"] is False

    w_res = set_account_window_state(tmp_path, a1["id"], "hide")
    assert w_res["ok"] is True
    assert w_res["changed"] is False

    r_res = restore_active_browser(tmp_path, account_id=a1["id"])
    assert r_res["ok"] is True
    assert r_res["launched"] is False
    assert r_res["already_running"] is True

    assert popen_calls == []

    # Quota limit failover switches automatically from a1 to a2.
    rl = report_limit(tmp_path, {"account_id": a1["id"], "text": "You've reached your usage limit"})
    assert rl["ok"] is True
    assert rl["switched"] is True
    assert rl["previous_account"]["id"] == a1["id"]
    assert rl["active_account"]["id"] == a2["id"]
    assert rl["active_account"]["transport"] == "api"
    assert popen_calls == []


def test_api_slot_default_auth_browser_and_auth_window_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    # Mock builtin browser executable & Popen to test default auth_browser + login window lifecycle.
    fake_exe = tmp_path / "fake-firefox"
    fake_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_exe.chmod(0o755)
    popen_calls: list[list[str]] = []

    class _FakeProc:
        pid = 42424

        def poll(self):
            return None

    monkeypatch.setattr(dap, "_resolve_slot_executable", lambda acc, state_dir=None: str(fake_exe))

    # New API slot defaults to auth_browser="builtin" with an isolated profile_dir.
    acc_default = upsert_account(tmp_path, {"label": "默认直连号", "browser": "api"})["account"]
    assert acc_default["auth_browser"] == "builtin"
    assert acc_default["profile_dir"]
    assert acc_default["can_auto_extract_token"] is False
    assert acc_default["auth_window_running"] is False

    # Persisting browser cookies makes can_auto_extract_token flip to True.
    prof_path = Path(acc_default["profile_dir"])
    prof_path.mkdir(parents=True, exist_ok=True)
    (prof_path / "cookies.sqlite").write_bytes(b"SQLite format 3\x00" + b"\x00" * 4096)
    persisted_acc = next(
        a for a in get_pool_status(tmp_path)["accounts"] if a["id"] == acc_default["id"]
    )
    assert persisted_acc["can_auto_extract_token"] is True

    # Explicit empty auth_browser disables browser-backed auto-extract.
    acc_manual = upsert_account(
        tmp_path, {"label": "纯手动直连号", "browser": "api", "auth_browser": ""}
    )["account"]
    assert acc_manual["auth_browser"] == ""
    assert acc_manual["can_auto_extract_token"] is False

    # mode="automation" with use_auth_browser=True is rejected.
    with pytest.raises(ValueError, match="login"):
        launch_account_browser(
            tmp_path, acc_default["id"], mode="automation", use_auth_browser=True
        )
    monkeypatch.setattr(
        dap.subprocess,
        "Popen",
        lambda argv, **kw: (popen_calls.append(list(argv)), _FakeProc())[1],
    )

    in_use = {"active": False}
    monkeypatch.setattr(dap, "_profile_in_use", lambda p, browser="": in_use["active"])

    launched = launch_account_browser(
        tmp_path, acc_default["id"], mode="login", use_auth_browser=True
    )
    assert launched["ok"] is True
    assert launched["launched"] is True
    assert launched["mode"] == "login"
    assert len(popen_calls) == 1
    assert str(fake_exe) in popen_calls[0][0]
    assert acc_default["profile_dir"] in popen_calls[0]

    # When profile lock is active, pool status reports auth_window_running=True.
    in_use["active"] = True
    status = get_pool_status(tmp_path)
    matched = next(a for a in status["accounts"] if a["id"] == acc_default["id"])
    assert matched["auth_window_running"] is True
    assert matched["window_running"] is True

    # stop_account_browser closes the running auth browser gracefully when profile is in use.
    signaled: list[tuple[int, int]] = []
    monkeypatch.setattr(dap, "_find_profile_pids", lambda p, browser="": [42424] if in_use["active"] else [])

    def _fake_kill(pid: int, sig: int) -> None:
        signaled.append((pid, sig))
        in_use["active"] = False

    monkeypatch.setattr(dap.os, "kill", _fake_kill)
    monkeypatch.setattr(dap, "_pid_alive", lambda pid: in_use["active"])
    stopped = stop_account_browser(tmp_path, acc_default["id"])
    assert stopped["ok"] is True
    assert stopped["stopped"] is True
    assert stopped["graceful"] is True
    assert len(signaled) == 1 and signaled[0][0] == 42424

    # Early-return branch (no matching PIDs while profile lock is active) must still detect
    # persisted session state using effective_browser rather than browser="api".
    profile_path = Path(acc_default["profile_dir"])
    profile_path.mkdir(parents=True, exist_ok=True)
    (profile_path / "cookies.sqlite").write_bytes(b"SQLite format 3\x00" + b"\x00" * 64)
    in_use["active"] = True
    monkeypatch.setattr(dap, "_find_profile_pids", lambda p, browser="": [])
    early_stopped = stop_account_browser(tmp_path, acc_default["id"])
    assert early_stopped["ok"] is True
    assert early_stopped["stopped"] is False
    assert early_stopped["session_persisted"] is True
    assert early_stopped["session_state"] == "saved"


def test_refresh_session_token_force_refresh_rotates_set_cookie_and_rejects_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh_tok = _make_jwt(
        {
            "exp": _future_exp(6),
            "iat": int(datetime.now(timezone.utc).timestamp()),
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_rot"},
            "https://api.openai.com/profile": {"email": "rot@example.com"},
        }
    )
    expired_tok = _make_jwt({"exp": _past_exp(1), "email": "old@example.com"})

    seen_reqs: list[tuple[str, dict[str, str]]] = []

    class _HdrResp(_FakeHttpResp):
        def __init__(self, body: dict | str, set_cookies: list[str] | None = None, status: int = 200) -> None:
            super().__init__(body, status=status)
            msg = Message()
            for sc in (set_cookies or []):
                msg.add_header("Set-Cookie", sc)
            self.headers = msg

    def _fake_urlopen(req, timeout=15.0, context=None):
        hdrs = {k.lower(): v for k, v in req.header_items()}
        seen_reqs.append((req.full_url, hdrs))
        if "reject_expired" in hdrs.get("cookie", ""):
            return _HdrResp({"accessToken": expired_tok})
        return _HdrResp(
            {"accessToken": fresh_tok, "account": {"id": "acct_rot"}, "user": {"email": "rot@example.com"}},
            set_cookies=[
                "__Secure-next-auth.session-token.0=NEW_CHUNK_0; Path=/; HttpOnly; Secure",
                "__Secure-next-auth.session-token.1=NEW_CHUNK_1; Path=/; HttpOnly; Secure",
                "obsolete_cookie=gone; Max-Age=0; Path=/",
            ],
        )

    monkeypatch.setattr(api, "urlopen", _fake_urlopen)

    init_cookies = (
        "__Secure-next-auth.session-token.0=OLD_0; "
        "__Secure-next-auth.session-token.1=OLD_1; "
        "oai-did=dev-123; obsolete_cookie=keep"
    )
    res = api.refresh_session_token(
        init_cookies,
        force_refresh=True,
        failed_token_iat=1700000000,
    )
    assert res["access_token"] == fresh_tok
    assert res["cookies_rotated"] is True
    assert "__Secure-next-auth.session-token.0=NEW_CHUNK_0" in res["cookies"]
    assert "__Secure-next-auth.session-token.1=NEW_CHUNK_1" in res["cookies"]
    assert "oai-did=dev-123" in res["cookies"]
    assert "obsolete_cookie=" not in res["cookies"]
    assert seen_reqs[0][0] == f"{api.SESSION_URL}?refresh=true&reason=token_expired"
    assert seen_reqs[0][1].get("x-openai-failed-access-token-iat") == "1700000000"

    # Already-expired JWT returned by /api/auth/session must raise AUTH_EXPIRED.
    with pytest.raises(api.DotApiError) as exc_info:
        api.refresh_session_token("reject_expired=1", force_refresh=False)
    assert exc_info.value.code == "AUTH_EXPIRED"


def test_parse_session_credential_rejects_unrelated_jwt_and_merges_session_chunks() -> None:
    # A random JWT without exp / OpenAI claims inside noisy HTML must not be captured as access_token.
    noise_jwt = _make_jwt({"nonce": "abc123", "challenge": "turnstile"})
    noisy_html = f"<html><body>login page token={noise_jwt}</body></html>"
    parsed = api.parse_session_credential_input(noisy_html)
    assert parsed["access_token"] == ""

    # Replacing session-token family drops old chunks (.0/.1/.2) while preserving oai-did & cf_clearance.
    existing = (
        "__Secure-next-auth.session-token.0=old0; "
        "__Secure-next-auth.session-token.1=old1; "
        "__Secure-next-auth.session-token.2=old2; "
        "oai-did=did-1; cf_clearance=cf-1"
    )
    incoming = "__Secure-next-auth.session-token.0=new0; __Secure-next-auth.session-token.1=new1"
    merged = api.merge_cookie_headers(existing, incoming, replace_session_family=True)
    assert "__Secure-next-auth.session-token.0=new0" in merged
    assert "__Secure-next-auth.session-token.1=new1" in merged
    assert "__Secure-next-auth.session-token.2=" not in merged
    assert "oai-did=did-1" in merged
    assert "cf_clearance=cf-1" in merged
