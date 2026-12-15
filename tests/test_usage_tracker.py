"""Unit tests for Task & MCP Token Usage Tracker, CC Switch WAL sync, and Ferdium user.js."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
import unittest

from cosmos_mcp.core.usage_tracker import (
    build_task_tracker_script,
    clear_usage_history,
    estimate_payload_size_and_tokens,
    estimate_tokens,
    get_usage_overview,
    ingest_browser_turn,
    record_mcp_call,
    save_usage_settings,
    sync_unsynced_mcp_sessions_to_cc_switch,
)


def _create_mock_cc_switch_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE model_pricing (
            model_id TEXT PRIMARY KEY,
            input_cost_per_million TEXT,
            output_cost_per_million TEXT,
            cache_read_cost_per_million TEXT,
            cache_creation_cost_per_million TEXT
        );
        INSERT INTO model_pricing VALUES
            ('gpt-6.2-sol', '2.0', '12.0', '0.2', '0'),
            ('gpt-6.1-sol', '2.5', '15.0', '0.25', '0');

        CREATE TABLE proxy_request_logs (
            request_id TEXT PRIMARY KEY,
            provider_id TEXT,
            app_type TEXT,
            model TEXT,
            request_model TEXT,
            pricing_model TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cache_read_tokens INTEGER,
            cache_creation_tokens INTEGER,
            input_token_semantics INTEGER,
            input_cost_usd TEXT,
            output_cost_usd TEXT,
            cache_read_cost_usd TEXT,
            cache_creation_cost_usd TEXT,
            total_cost_usd TEXT,
            latency_ms INTEGER,
            first_token_ms INTEGER,
            duration_ms INTEGER,
            status_code INTEGER,
            error_message TEXT,
            session_id TEXT,
            provider_type TEXT,
            is_streaming INTEGER,
            cost_multiplier TEXT,
            created_at INTEGER,
            data_source TEXT
        );
        """
    )
    conn.commit()
    conn.close()


def test_token_estimator_and_multimodal() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("123456") == 6
    assert estimate_tokens("你好世界，测试中文分词估算") > 5
    b, t = estimate_payload_size_and_tokens({"ok": True, "image_base64": "A" * 50000})
    assert b > 50000
    # Base64 image blob should be counted as ~258 image tokens rather than 15k text tokens
    assert 200 <= t < 1500

    # MCP ImageContent list (pc_cua_window / pc_read_file / pc_browser_use format)
    mcp_img_blocks = [
        {"type": "text", "text": '{"ok": true, "width": 1280, "height": 720}'},
        {"type": "image", "data": "A" * 400000, "mimeType": "image/png"},
    ]
    b2, t2 = estimate_payload_size_and_tokens(mcp_img_blocks)
    assert b2 > 400000
    assert 258 <= t2 < 600


def test_mcp_recording_browser_ingest_and_cc_switch_sync(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    cc_db = tmp_path / "cc-switch.db"
    _create_mock_cc_switch_db(cc_db)

    save_usage_settings(
        state_root,
        {
            "cc_switch_sync_enabled": True,
            "cc_switch_db_path": str(cc_db),
            "dot_pricing_target": "gpt-6.2-sol",
        },
    )

    t0 = time.time()
    record_mcp_call(
        state_root,
        tool_name="pc_read_file",
        base_name="read_file",
        caller="agent",
        session_hint="chatgpt-dot:0000000000000001",
        args={"path": "src/main.py"},
        result={"ok": True, "content": "def hello():\n    return 42\n" * 80},
        is_error=False,
        duration_ms=42.5,
    )
    record_mcp_call(
        state_root,
        tool_name="pc_search_code",
        base_name="search_code",
        caller="agent",
        session_hint="chatgpt-dot:0000000000000001",
        args={"pattern": "hello"},
        result={"ok": True, "matches": ["src/main.py:1"] * 40},
        is_error=False,
        duration_ms=18.0,
    )

    ingested = ingest_browser_turn(
        state_root,
        {
            "session_id": "chatgpt-dot:0000000000000001",
            "model": "gpt-6.3-astra",
            "source": "ferdium_chatgpt_dot",
            "prompt_tokens": 120,
            "visible_output_tokens": 350,
            "thought_tokens": 600,
            "latency_ms": 8400,
            "first_token_ms": 2100,
            "turn_started_at": t0 - 1.0,
            "turn_completed_at": time.time() + 1.0,
        },
    )
    assert ingested["ok"] is True
    assert ingested["mcp_calls_merged"] == 2
    assert ingested["cc_switch_synced"] is True
    assert ingested["pricing_model"] == "gpt-6.2-sol"
    assert ingested["cache_read_tokens"] > 0
    assert float(ingested["total_cost_usd"]) > 0

    # Verify row landed in CC Switch SQLite
    conn = sqlite3.connect(str(cc_db))
    rows = conn.execute("SELECT model, pricing_model, session_id, input_tokens, output_tokens, cache_read_tokens FROM proxy_request_logs").fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0][0] == "gpt-6.3-astra"
    assert rows[0][1] == "gpt-6.2-sol"
    assert rows[0][2] == "chatgpt-dot:0000000000000001"

    # Verify overview aggregation
    ov = get_usage_overview(state_root)
    assert ov["ok"] is True
    assert ov["summary"]["mcp_call_count"] >= 2
    assert len(ov["top_tools"]) == 2
    assert ov["cc_switch"]["exists"] is True
    assert "gpt-6.2-sol" in ov["cc_switch"]["chatgpt_models"]

    # Verify pure-MCP real-time write-through to CC Switch ("跑一条写一条")
    record_mcp_call(
        state_root,
        tool_name="pc_run_python",
        base_name="run_python",
        caller="mobile_task",
        session_hint="chatgpt-dot:mobile_only_01",
        args={"code": "print(1)"},
        result={"ok": True, "stdout": "1"},
        duration_ms=15.0,
    )
    conn = sqlite3.connect(str(cc_db))
    rt_rows = conn.execute(
        "SELECT request_id, session_id FROM proxy_request_logs WHERE session_id = 'chatgpt-dot:mobile_only_01'"
    ).fetchall()
    conn.close()
    assert len(rt_rows) == 1
    assert rt_rows[0][0].startswith("webai2pc-call:")

    # Verify manual sync flushes calls recorded while sync was disabled
    save_usage_settings(state_root, {"cc_switch_sync_enabled": False})
    record_mcp_call(
        state_root,
        tool_name="pc_run_python",
        base_name="run_python",
        caller="mobile_task",
        session_hint="chatgpt-dot:mobile_only_02",
        args={"code": "print(2)"},
        result={"ok": True, "stdout": "2"},
        duration_ms=12.0,
    )
    flush_res = sync_unsynced_mcp_sessions_to_cc_switch(state_root)
    assert flush_res["ok"] is True
    assert flush_res["synced_count"] >= 1

    clear_usage_history(state_root)
    ov_after = get_usage_overview(state_root)
    assert ov_after["summary"]["mcp_call_count"] == 0


def test_parallel_burst_no_cache_double_bill_and_window_isolation(tmp_path: Path) -> None:
    state_root = tmp_path / "state_iso"
    cc_db = tmp_path / "cc-switch-iso.db"
    _create_mock_cc_switch_db(cc_db)
    save_usage_settings(
        state_root,
        {
            "cc_switch_sync_enabled": True,
            "cc_switch_db_path": str(cc_db),
            "dot_pricing_target": "gpt-6.2-sol",
        },
    )
    t0 = time.time()
    # Two rapid parallel calls in session A -> 2nd call within burst window should NOT re-charge prev_ctx
    record_mcp_call(
        state_root,
        tool_name="pc_read_file",
        base_name="read_file",
        session_hint="chatgpt-dot:win_a",
        args={"path": "a.py"},
        result={"ok": True, "content": "x" * 2000},
        duration_ms=10.0,
    )
    record_mcp_call(
        state_root,
        tool_name="pc_read_file",
        base_name="read_file",
        session_hint="chatgpt-dot:win_a",
        args={"path": "b.py"},
        result={"ok": True, "content": "y" * 2000},
        duration_ms=10.0,
    )
    # Concurrent call in session B
    record_mcp_call(
        state_root,
        tool_name="pc_search_code",
        base_name="search_code",
        session_hint="chatgpt-dot:win_b",
        args={"pattern": "foo"},
        result={"ok": True, "matches": ["b.py:1"]},
        duration_ms=10.0,
    )

    ov = get_usage_overview(state_root)
    win_a_calls = [r for r in ov["realtime"] if r["session_key"] == "chatgpt-dot:win_a"]
    assert len(win_a_calls) == 2
    assert all(r["cache_read_tokens"] == 0 for r in win_a_calls)

    # Browser turn for window A must NOT steal window B's MCP call
    ing_a = ingest_browser_turn(
        state_root,
        {
            "session_id": "chatgpt-dot:win_a",
            "model": "gpt-6.3-astra",
            "prompt_tokens": 50,
            "visible_output_tokens": 100,
            "latency_ms": 2000,
            "turn_started_at": t0 - 1.0,
            "turn_completed_at": time.time() + 1.0,
        },
    )
    assert ing_a["mcp_calls_merged"] == 2


def test_generated_ferdium_and_tampermonkey_scripts() -> None:
    ferdium_js = build_task_tracker_script("http://127.0.0.1:8096", for_ferdium=True)
    tm_js = build_task_tracker_script("http://127.0.0.1:8096", for_ferdium=False)
    assert "module.exports = function" in ferdium_js
    assert "ferdium_chatgpt_dot" in ferdium_js
    assert "chatgpt_dot_web" in tm_js
    assert '[data-testid*="thought"]' in ferdium_js
    for script in (ferdium_js, tm_js):
        assert "requestId: 'webai2pc-task:' + nonce" in script
        assert "request_id: turn.requestId" in script
    assert "// ==UserScript==" in tm_js
    assert "http://127.0.0.1:8096/api/studio/usage/ingest" in tm_js


def test_official_dot_and_local_pricing_routing(tmp_path: Path) -> None:
    state_root = tmp_path / "state_dot"
    cc_db = tmp_path / "cc-switch-dot.db"
    _create_mock_cc_switch_db(cc_db)
    save_usage_settings(
        state_root,
        {
            "cc_switch_sync_enabled": True,
            "cc_switch_db_path": str(cc_db),
            "default_model": "gpt-6.2-astra",
        },
    )

    # 1. ChatGPT Dot caller auto-routes to chatgpt-dot session & gpt-6.3-astra official pricing ($8/$40/$0.40)
    record_mcp_call(
        state_root,
        tool_name="pc_read_file",
        base_name="read_file",
        caller="ChatGPT Dot",
        session_hint="",
        args={"path": "src/main.rs"},
        result={"ok": True, "content": "fn main() {}\n" * 50},
        duration_ms=25.0,
    )
    # 2. The CLI model can be a different GPT model and still be local.
    record_mcp_call(
        state_root,
        tool_name="pc_find_files",
        base_name="find_files",
        caller="agent",
        session_hint="cli-pricing",
        args={"pattern": "*.py"},
        result={"ok": True, "files": ["a.py", "b.py"]},
        duration_ms=12.0,
    )

    ov = get_usage_overview(state_root)
    sessions = {s["session_key"]: s for s in ov["sessions"]}
    assert "chatgpt-dot" in sessions
    assert sessions["chatgpt-dot"]["model"] == "gpt-6.3-astra"
    assert sessions["chatgpt-dot"]["pricing_model"] == "gpt-6.3-astra"
    assert sessions["chatgpt-dot"]["account_label"] == "ChatGPT Dot"
    assert float(sessions["chatgpt-dot"]["total_cost_usd"]) > 0

    assert "cli-pricing" in sessions
    assert sessions["cli-pricing"]["model"] == "gpt-6.2-astra"
    assert sessions["cli-pricing"]["pricing_model"] == "gpt-6.2-astra"
    assert float(sessions["cli-pricing"]["total_cost_usd"]) > 0

    # CC Switch must distinguish the actual caller even with GPT pricing on both.
    conn = sqlite3.connect(str(cc_db))
    rows = {
        r[0]: r[1:]
        for r in conn.execute(
            "SELECT session_id, provider_id, app_type, provider_type, model, pricing_model FROM proxy_request_logs"
        ).fetchall()
    }
    conn.close()
    assert rows["chatgpt-dot"] == ("openai-official", "codex", "chatgpt_dot", "gpt-6.3-astra", "gpt-6.3-astra")
    assert rows["cli-pricing"] == ("local-mcp", "mcp", "mcp_local", "gpt-6.2-astra", "gpt-6.2-astra")


def test_chatgpt_dot_auto_detect_without_caller(tmp_path: Path) -> None:
    state_root = tmp_path / "state_ua"
    cc_db = tmp_path / "cc-switch-ua.db"
    _create_mock_cc_switch_db(cc_db)
    save_usage_settings(
        state_root,
        {
            "cc_switch_sync_enabled": True,
            "cc_switch_db_path": str(cc_db),
        },
    )

    # Empty caller & session_hint, identified solely via OAuth client_platform
    record_mcp_call(
        state_root,
        tool_name="pc_read_file",
        base_name="read_file",
        caller="",
        session_hint="",
        args={"path": "README.md"},
        result={"ok": True, "content": "hello world"},
        duration_ms=10.0,
        client_platform="OpenAI ChatGPT",
        user_agent="openai-mcp/1.0.0",
    )
    # Ad-hoc caller ("audit-client") from OpenAI transport still bills as gpt-6.3-astra
    record_mcp_call(
        state_root,
        tool_name="pc_find_files",
        base_name="find_files",
        caller="audit-client",
        session_hint="audit-client",
        args={"pattern": "*.rs"},
        result={"ok": True, "files": ["main.rs"]},
        duration_ms=8.0,
        client_platform="Custom MCP Client",
        user_agent="openai-mcp/1.0.0",
    )

    ov = get_usage_overview(state_root)
    sessions = {s["session_key"]: s for s in ov["sessions"]}
    assert "chatgpt-dot" in sessions
    assert sessions["chatgpt-dot"]["model"] == "gpt-6.3-astra"
    assert sessions["chatgpt-dot"]["account_label"] == "ChatGPT Dot"
    assert "audit-client" in sessions
    assert sessions["audit-client"]["model"] == "gpt-6.3-astra"
    assert sessions["audit-client"]["account_label"] == "ChatGPT Dot"


def test_chatgpt_sites_pat_client_name_detected_as_dot(tmp_path: Path) -> None:
    # ChatGPT Sites proxy: dedicated `pat_` key, generic platform label and proxy UA;
    # only the key's registered name marks it as ChatGPT.
    record_mcp_call(
        tmp_path,
        tool_name="pc_read_file",
        base_name="read_file",
        args={"path": "README.md"},
        result={"ok": True},
        client_platform="专用密钥 (Sites / CLI)",
        user_agent="WebAI2PC-Sites-Proxy/1.0",
        client_name="ChatGPT-WebAI2PC-Sites",
    )
    record_mcp_call(
        tmp_path,
        tool_name="pc_read_file",
        base_name="read_file",
        caller="demo-mail-ui",
        args={"path": "README.md"},
        result={"ok": True},
        client_platform="专用密钥 (Sites / CLI)",
        user_agent="WebAI2PC-Sites-Proxy/1.0",
        client_name="ChatGPT-WebAI2PC-Sites",
    )
    # A CLI key with an unrelated name stays on the default model.
    record_mcp_call(
        tmp_path,
        tool_name="pc_read_file",
        base_name="read_file",
        caller="cli-job",
        args={"path": "README.md"},
        result={"ok": True},
        client_platform="专用密钥 (Sites / CLI)",
        user_agent="curl/8.0",
        client_name="my-cli-key",
    )

    sessions = {s["session_key"]: s for s in get_usage_overview(tmp_path)["sessions"]}
    assert "mcp:default" not in sessions
    for key in ("chatgpt-dot", "demo-mail-ui"):
        assert sessions[key]["model"] == "gpt-6.3-astra"
        assert sessions[key]["account_label"] == "ChatGPT Dot"
    assert sessions["cli-job"]["model"] == "gpt-6.3-astra"
    assert sessions["cli-job"]["account_label"] == "MCP Local"


def _usage_pool(root: Path, active="acc_one", *, accent="主号") -> Path:
    path = root / "dot_account_pool.json"
    rows = [
        {"id": "acc_one", "label": accent, "debug_port": 9201, "status": "ready"},
        {"id": "acc_two", "label": "team1", "debug_port": 9202, "status": "ready",
         "name": "secondary", "room_id": "stubRoom", "client_id": "client-example", "dot_id": "dot-demo",
         "account_email": "unused@example.com", "profile_dir": "unused-profile"},
    ]
    for row in rows:
        if row["id"] == active:
            row["status"] = "active"
    path.write_text(json.dumps({"accounts": rows}, ensure_ascii=False), encoding="utf-8")
    return path


def test_dot_usage_matches_metadata_before_active_slot(tmp_path: Path) -> None:
    _usage_pool(tmp_path)
    for tool, identity in [
        ("generic", {"client_name": "ChatGPT"}),
        ("pat", {"client_name": "general", "client_platform": "专用密钥 (Sites / CLI)",
                 "user_agent": "WebAI2PC-Sites-Proxy/1.0"}),
        ("id", {"client_name": "acc_two"}),
        ("alias", {"client_name": "secondary"}),
        ("label", {"client_name": "team1", "client_platform": "专用密钥 (Sites / CLI)"}),
        ("prefix", {"client_name": "ChatGPT:team1"}),
        ("client", {"client_name": "ChatGPT", "client_id": "client-example"}),
        ("binding", {"client_name": "dot-demo"}),
        ("room", {"session_hint": "chatgpt-dot:stubRoom"}),
        ("header", {"client_platform": "ChatGPT", "account_hint": "acc_two"}),
        ("precedence", {"client_name": "team1", "account_hint": "acc_one"}),
        ("no_partial", {"client_name": "ChatGPT:team10"}),
        ("cli", {"client_platform": "专用密钥 (Sites / CLI)", "client_name": "cli-test",
                 "user_agent": "curl/8", "account_hint": "acc_two"}),
    ]:
        record_mcp_call(tmp_path, tool_name=tool, base_name=tool, result="ok", **identity)
    view = get_usage_overview(tmp_path)
    rows = {r["tool_or_step"]: (r["account_label"], r["account_basis"]) for r in view["realtime"]}
    assert rows == {
        **{k: ("team1", "match") for k in ("id", "alias", "label", "prefix", "client", "binding", "precedence")},
        **{k: ("主号", "active") for k in ("generic", "pat", "no_partial")},
        "header": ("team1", "hint"), "room": ("team1", "room"), "cli": ("MCP Local", ""),
    }
    for unrelated in ("client-example", "unused-profile", "unused@example.com", "dot-demo"):
        assert unrelated not in json.dumps(view, ensure_ascii=False)


def test_dot_usage_cache_refresh_and_shared_session_filter(tmp_path: Path) -> None:
    import os
    from cosmos_mcp.core import usage_tracker as usage

    def call(tool, ts):
        record_mcp_call(tmp_path, tool_name=tool, base_name=tool, session_hint="shared",
                        client_name="ChatGPT", result="sample", recorded_ts=ts)

    path = _usage_pool(tmp_path)
    call("first", 100)
    info = usage._cached_usage_pool.cache_info()
    call("second", 104)
    assert usage._cached_usage_pool.cache_info().hits == info.hits + 1
    # Simulate the atomic save path with exactly the same timestamp and size.
    before = path.stat()
    new = tmp_path / "new"
    new.mkdir()
    other = _usage_pool(new, "acc_two")
    assert other.stat().st_size == before.st_size
    os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
    other.replace(path)
    call("third", 108)
    path.write_text("{}", encoding="utf-8")
    call("fourth", 111)
    for name, expected in (("主号", ["second", "first"]), ("team1", ["third"]), ("ChatGPT Dot", ["fourth"])):
        view = get_usage_overview(tmp_path, account_filter=name)
        assert set(view["filters"]["accounts"]) == {"主号", "team1", "ChatGPT Dot"}
        assert [r["tool_or_step"] for r in view["realtime"]] == expected
        assert {r["base_name"] for r in view["top_tools"]} == set(expected)
        session, = view["sessions"]
        account, = view["accounts"]
        assert session["account_label"] == account["account_label"] == name
        assert session["mcp_call_count"] == view["summary"]["mcp_call_count"] == len(expected)
        for key in ("input_tokens", "cache_read_tokens", "output_tokens", "total_cost_usd"):
            assert session[key] == account[key] == view["summary"][key]
    all_rows = get_usage_overview(tmp_path, limit_calls=1)
    assert len(all_rows["sessions"]) == 3 and len(all_rows["realtime"]) == 1


def test_dot_usage_unavailable_or_ambiguous_pool_never_drops_calls(tmp_path: Path) -> None:
    active = {"id": "acc_one", "label": "test", "status": "active"}
    path = tmp_path / "dot_account_pool.json"
    for index, data in enumerate((
        None, "{", "[]", "{}", '{"accounts":[]}', '{"accounts":[null,{}]}',
        json.dumps({"accounts": [active], "settings": {"enabled": False}}),
        json.dumps({"accounts": [dict(active, status="disabled")]}),
        json.dumps({"accounts": [active, dict(active, id="acc_two")]}),
        json.dumps({"accounts": [dict(active, status="ready")]}),
        json.dumps({"accounts": [dict(active, label="Bearer not-a-display-name")]}),
    )):
        if data is not None:
            path.write_text(data, encoding="utf-8")
        record_mcp_call(tmp_path, tool_name=str(index), base_name=str(index), client_name="ChatGPT")
    view = get_usage_overview(tmp_path)
    assert view["filters"]["accounts"] == ["ChatGPT Dot"]
    assert view["summary"]["mcp_call_count"] == index + 1
    path.write_text(json.dumps({"accounts": [dict(active, status="ready", running=True)]}), encoding="utf-8")
    record_mcp_call(tmp_path, tool_name="running", base_name="running", client_name="ChatGPT")
    assert get_usage_overview(tmp_path, account_filter="test")["realtime"][0]["account_basis"] == "running"


def test_dot_usage_recent_fallback_expires_without_cache_refresh(tmp_path: Path) -> None:
    from unittest.mock import patch
    from cosmos_mcp.core import usage_tracker as usage

    path = tmp_path / "dot_account_pool.json"
    row = {"id": "acc_recent", "label": "近期", "status": "ready", "last_used_at": "2026-01-01T00:00:00Z"}
    path.write_text(json.dumps({"accounts": [row]}), encoding="utf-8")
    for tool, seconds in (("recent", 30), ("expired", 301)):
        with patch.object(usage.time, "time", return_value=1767225600 + seconds):
            record_mcp_call(tmp_path, tool_name=tool, base_name=tool, client_name="ChatGPT")
    assert {r["tool_or_step"]: (r["account_label"], r["account_basis"]) for r in get_usage_overview(tmp_path)["realtime"]} == {
        "recent": ("近期", "recent"), "expired": ("ChatGPT Dot", ""),
    }


def test_dot_usage_duplicate_labels_and_history_migration(tmp_path: Path) -> None:
    from cosmos_mcp.core import usage_tracker as usage
    record_mcp_call(tmp_path, tool_name="old", base_name="old", client_platform="ChatGPT")
    db_path = tmp_path / usage.USAGE_DB_FILENAME
    with closing(sqlite3.connect(db_path)) as db, db:
        for name in ("step_account_label", "step_account_basis"):
            db.execute(f"ALTER TABLE mcp_tool_calls DROP COLUMN {name}")
        for name in ("pool_label", "pool_basis"):
            db.execute(f"ALTER TABLE task_turns DROP COLUMN {name}")
    usage._INITIALIZED_DBS.discard(str(db_path.resolve()))
    _usage_pool(tmp_path, accent="team1")
    for name in ("acc_one", "acc_two", "team1"):
        record_mcp_call(tmp_path, tool_name=name, base_name=name, client_platform="ChatGPT", client_name=name)
    rows = get_usage_overview(tmp_path)["realtime"]
    assert {r["tool_or_step"]: r["account_label"] for r in rows} == {
        "acc_one": "team1（acc_one）", "acc_two": "team1（acc_two）",
        "old": "ChatGPT Dot", "team1": "ChatGPT Dot",
    }


def test_dot_usage_generic_browser_merge_uses_frozen_slot_not_new_active(tmp_path: Path) -> None:
    path = _usage_pool(tmp_path)
    record_mcp_call(tmp_path, tool_name="one", base_name="one", session_hint="chatgpt-dot:merge",
                    client_name="ChatGPT", result="abc", recorded_ts=101)
    _usage_pool(tmp_path, "acc_two")
    before = path.read_bytes()
    payload = {"request_id": "sample", "session_id": "chatgpt-dot:merge", "turn_started_at": 100,
               "turn_completed_at": 102, "account_label": "ChatGPT Dot", "prompt_tokens": 5}
    turn = ingest_browser_turn(tmp_path, payload)
    assert turn["mcp_calls_merged"] == 1
    # No pool labels are reflected to the browser producer or its retry.
    assert turn["account_label"] == "ChatGPT Dot" and ingest_browser_turn(tmp_path, payload) == turn
    assert path.read_bytes() == before
    view = get_usage_overview(tmp_path, account_filter="主号")
    assert view["filters"]["accounts"] == ["主号"]
    assert [r["account_label"] for r in view["realtime"]] == ["主号"] * 2
    assert view["accounts"][0]["inferred_calls"] == 2
    assert view["sessions"][0]["total_cost_usd"] == view["summary"]["total_cost_usd"] == turn["total_cost_usd"]


def test_usage_owner_overlapping_turns_only_retire_their_own_calls(tmp_path: Path) -> None:
    for live in (False, True):
        root, cc = tmp_path / str(live), tmp_path / f"{live}.db"
        _create_mock_cc_switch_db(cc)
        save_usage_settings(root, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": live})
        _usage_pool(root, accent="Alpha")
        sid = "chatgpt-dot:shared"
        # Opposite inclusive edges of the same +/-3s window.
        for tool, owner, ts in (("left", "acc_one", 97), ("right", "acc_two", 105)):
            record_mcp_call(root, tool_name=tool, base_name=tool, session_hint=sid, client_name=owner,
                            result=tool * 9, recorded_ts=ts)
        payload = {"session_id": sid, "request_id": "right-turn", "account_label": "secondary",
                   "prompt_tokens": 7, "turn_started_at": 100, "turn_completed_at": 102}
        right = ingest_browser_turn(root, payload)
        assert right["mcp_calls_merged"] == 1 and right["account_label"] == "secondary"
        assert ingest_browser_turn(root, payload) == right
        left = get_usage_overview(root, account_filter="Alpha")
        pending, = left["realtime"]
        assert pending["tool_or_step"] == "left" and not pending["ingested"]
        assert left["summary"]["total_cost_usd"] == pending["total_cost_usd"] != "0"
        view = get_usage_overview(root, account_filter="team1")
        assert {row["kind"] for row in view["realtime"]} == {"mcp_call", "task_turn"}
        assert view["summary"]["total_cost_usd"] == right["total_cost_usd"]
        if live:
            with closing(sqlite3.connect(cc)) as db:
                assert {r[0] for r in db.execute("SELECT request_model FROM proxy_request_logs")} == {
                    "webai2pc-mcp/left", "webai2pc-task/" + right["model"],
                }
        claimed = ingest_browser_turn(root, dict(payload, request_id="left-turn", account_label="Alpha"))
        assert claimed["mcp_calls_merged"] == 1
        assert sync_unsynced_mcp_sessions_to_cc_switch(root) == {"ok": True, "synced_count": 0 if live else 2}
        with closing(sqlite3.connect(cc)) as db:
            assert dict(db.execute("SELECT request_id, total_cost_usd FROM proxy_request_logs")) == {
                "left-turn": claimed["total_cost_usd"], "right-turn": right["total_cost_usd"],
            }


def test_usage_owner_foreign_call_does_not_replace_explicit_turn_or_prefix(tmp_path: Path) -> None:
    _usage_pool(tmp_path, accent="Alpha")
    save_usage_settings(tmp_path, {"system_overhead_tokens": 1200, "mcp_schema_tokens": 50})
    sid = "chatgpt-dot:shared"
    record_mcp_call(tmp_path, tool_name="a", base_name="a", session_hint=sid, client_name="Alpha",
                    result="foreign " * 1024, recorded_ts=100)
    turn = ingest_browser_turn(tmp_path, {"session_id": sid, "account_label": "acc_two", "prompt_tokens": 11,
                                          "turn_started_at": 99, "turn_completed_at": 101})
    assert (turn["mcp_calls_merged"], turn["cache_read_tokens"], turn["input_tokens"]) == (0, 0, 1261)
    row, = get_usage_overview(tmp_path, account_filter="team1")["realtime"]
    assert (row["kind"], row["account_basis"]) == ("task_turn", "match")
    other, = get_usage_overview(tmp_path, account_filter="Alpha")["realtime"]
    assert not other["ingested"]


def test_usage_owner_switch_matches_separate_sessions_for_model_burst_ttl_and_cost(tmp_path: Path) -> None:
    from unittest.mock import patch

    def run(shared):
        root = tmp_path / str(shared)
        save_usage_settings(root, {"default_chatgpt_dot_model": "gpt-6.3-astra", "cc_switch_sync_enabled": False})
        _usage_pool(root, accent="Alpha")

        def session(owner):
            return "chatgpt-dot:" + ("shared" if shared else owner)

        def turn(at, owner, model):
            with patch("cosmos_mcp.core.usage_tracker.time.time", return_value=at):
                receipt = ingest_browser_turn(root, {
                    "session_id": session(owner), "account_label": owner, "prompt_tokens": 37,
                    "visible_output_tokens": 61, "model": model,
                })
            assert not receipt["mcp_calls_merged"]

        def call(at, owner):
            record_mcp_call(root, tool_name=owner, base_name=owner, client_name=owner, session_hint=session(owner),
                            args="arg", result="value", recorded_ts=at)

        turn(1000, "acc_one", "gpt-6.2-sol")
        call(1000.5, "acc_two")  # cold, not part of the other account's burst
        call(1004, "acc_one")
        call(1004.3, "acc_two")  # its own warm prefix despite the adjacent foreign call
        turn(1015, "acc_two", "gpt-6.1-terra")
        call(1015.2, "acc_one")  # recover the earlier model for this owner
        call(1015.4, "acc_two")
        call(1315.1, "acc_one")
        call(1316, "acc_two")  # its own TTL expired, despite a recent foreign call
        with closing(sqlite3.connect(root / "usage_tracker.sqlite3")) as db:
            steps = db.execute("SELECT step_model, step_turn_inc, step_input_tokens, step_cache_read_tokens, "
                               "step_cost_usd, step_context_delta FROM mcp_tool_calls ORDER BY id").fetchall()
            turns = db.execute("SELECT model, input_tokens, cache_read_tokens, total_cost_usd, turn_context_delta "
                               "FROM task_turns ORDER BY id").fetchall()
        assert len(steps) == 7 and len(turns) == 2
        sessions = get_usage_overview(root)["sessions"]
        assert {s["account_label"]: s["pricing_model"] for s in sessions} == {
            "Alpha": "gpt-6.2-sol", "team1": "gpt-6.1-terra",
        }
        return steps, turns

    expected, turns = run(False)
    assert expected[0][:2] == ("gpt-6.3-astra", 1) and expected[0][3] == 0
    assert expected[2][3] > 0 and expected[3][0] == "gpt-6.2-sol"
    assert expected[4][:2] == ("gpt-6.1-terra", 0) and expected[6][3] == 0
    assert run(True) == (expected, turns)


def test_usage_owner_anonymous_bursts_and_ambiguous_generic_turn(tmp_path: Path) -> None:
    _usage_pool(tmp_path)
    for sid in ("chatgpt-dot", "chatgpt-dot:shared"):
        for i, name in enumerate(("acc_one", "acc_two", "acc_one")):
            record_mcp_call(tmp_path, tool_name=name, base_name=name, session_hint=sid, client_name=name,
                            result="ok", recorded_ts=100 + i / 10)
    with closing(sqlite3.connect(tmp_path / "usage_tracker.sqlite3")) as db:
        assert [r[0] for r in db.execute("SELECT step_turn_inc FROM mcp_tool_calls ORDER BY id")] == [1, 1, 0] * 2
    turn = ingest_browser_turn(tmp_path, {"session_id": "chatgpt-dot:shared", "turn_started_at": 99,
                                          "turn_completed_at": 101})
    assert not turn["mcp_calls_merged"]
    assert all(not row["ingested"] for row in get_usage_overview(tmp_path)["realtime"])


def test_usage_owner_slot_identity_survives_renames_but_not_label_reuse(tmp_path: Path) -> None:
    path = tmp_path / "dot_account_pool.json"
    sid = "chatgpt-dot:shared"
    for at, slot, label in ((100, "acc_one", "Alpha"), (104, "acc_one", "Team"), (108, "acc_two", "Team")):
        path.write_text(json.dumps({"accounts": [{"id": slot, "label": label}]}), encoding="utf-8")
        record_mcp_call(tmp_path, tool_name="t", base_name="t", session_hint=sid, client_name=label,
                        result="value", recorded_ts=at)
    with closing(sqlite3.connect(tmp_path / "usage_tracker.sqlite3")) as db:
        hits = [r[0] for r in db.execute("SELECT step_cache_read_tokens FROM mcp_tool_calls ORDER BY id")]
    assert len(hits) == 3 and hits[1] > 0 and hits[2] == 0
    receipt = ingest_browser_turn(tmp_path, {"session_id": sid, "account_label": "Team",
                                            "turn_started_at": 99, "turn_completed_at": 109})
    assert receipt["mcp_calls_merged"] == 1
    assert "account_key" not in json.dumps(get_usage_overview(tmp_path))


def test_usage_owner_migration_does_not_backfill_keyless_named_history(tmp_path: Path) -> None:
    from unittest.mock import patch
    from cosmos_mcp.core import usage_tracker as usage

    path = _usage_pool(tmp_path, accent="Alpha")
    sid = "chatgpt-dot:shared"
    with patch.object(usage.time, "time", return_value=90):
        ingest_browser_turn(tmp_path, {"session_id": sid, "account_label": "Alpha", "model": "gpt-6.2-sol"})
    record_mcp_call(tmp_path, tool_name="old", base_name="old", session_hint=sid, client_name="Alpha",
                    recorded_ts=100, result="old")
    db_path = tmp_path / usage.USAGE_DB_FILENAME
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("ALTER TABLE mcp_tool_calls DROP COLUMN step_account_key")
        db.execute("ALTER TABLE mcp_tool_calls DROP COLUMN step_pricing_model")
        db.execute("ALTER TABLE task_turns DROP COLUMN account_key")
    usage._INITIALIZED_DBS.discard(str(db_path.resolve()))
    path.write_text("{}", encoding="utf-8")
    record_mcp_call(tmp_path, tool_name="new", base_name="new", session_hint=sid, recorded_ts=104, result="new")
    fresh, = get_usage_overview(tmp_path, account_filter="ChatGPT Dot")["realtime"]
    assert fresh["model"] == usage.DEFAULT_CHATGPT_DOT_MODEL and fresh["cache_read_tokens"] == 0
    _usage_pool(tmp_path, "acc_two", accent="Alpha")
    turn = ingest_browser_turn(tmp_path, {"session_id": sid, "account_label": "team1", "turn_started_at": 98,
                                          "turn_completed_at": 100})
    assert not turn["mcp_calls_merged"] and turn["cache_read_tokens"] == 0
    original = get_usage_overview(tmp_path, account_filter="Alpha")["realtime"]
    assert len(original) == 2 and not any(row["ingested"] for row in original)


def test_dot_usage_dispatch_snapshots_without_waiting_for_metadata(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import threading
    from types import SimpleNamespace
    from cosmos_mcp.protocol import dispatcher, transport

    _usage_pool(tmp_path)
    started, release = threading.Event(), threading.Event()
    captured = []
    caller_thread = threading.get_ident()
    original_read = dispatcher.read_usage_pool

    def slow_metadata(root):
        assert threading.get_ident() != caller_thread
        snapshot = original_read(root)
        started.set()
        assert release.wait(5)
        return snapshot

    async def tool(*args, **kwargs):
        assert await asyncio.to_thread(started.wait, 2)
        return "ok", False

    monkeypatch.setattr(dispatcher, "read_usage_pool", slow_metadata)
    monkeypatch.setattr(dispatcher, "_submit_usage_record", lambda *a, **kw: captured.append((a, kw)))
    policy = SimpleNamespace(state_root=tmp_path)
    envelope = transport.McpTransportEnvelopeASGI(
        None, policy=policy, store=SimpleNamespace(get=lambda *_: {"client_name": "ChatGPT"}),
    )
    actor = SimpleNamespace(access_token=SimpleNamespace(client_id="pat_synthetic", scopes=[]))
    scope = {"headers": [(b"x-dot-account-id", b"acc_two")], "user": actor}
    ctx = asyncio.run(envelope._build_context(scope))
    assert ctx.usage_account_hint == "acc_two"
    kernel = SimpleNamespace(policy=policy, _call_tool_raw_impl=tool)
    handle = transport._REQUEST_TRANSPORT_CTX.set(ctx)
    try:
        assert asyncio.run(dispatcher.KernelDispatcher.call_tool_raw(kernel, "sample")) == ("ok", False)
        assert not captured[0][1]["pool_snapshot"].done()
        _usage_pool(tmp_path, "acc_two", accent="different")
    finally:
        release.set()
        transport._REQUEST_TRANSPORT_CTX.reset(handle)
    (fn, root), kwargs = captured[0]
    assert kwargs["pool_snapshot"].result(timeout=2).fallback == ("主号", "active")
    fn(root, **kwargs)
    row, = get_usage_overview(root)["realtime"]
    assert (row["account_label"], row["account_basis"]) == ("team1", "hint")


def test_zero_overhead_charges_only_observed_tokens(tmp_path: Path) -> None:
    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "system_overhead_tokens": 0,
                                  "mcp_schema_tokens": 0, "cc_switch_sync_enabled": True})
    record_mcp_call(tmp_path, tool_name="t", base_name="t", session_hint="standalone", result="hello")
    expected = estimate_payload_size_and_tokens("hello")[1]
    with closing(sqlite3.connect(cc)) as db:
        assert db.execute("SELECT input_tokens FROM proxy_request_logs").fetchone() == (expected,)
    turn = ingest_browser_turn(tmp_path, {"session_id": "browser", "prompt_tokens": 7})
    assert turn["input_tokens"] == 7


def test_zero_transport_status_reaches_both_databases(tmp_path: Path) -> None:
    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": True})
    for req, extra in [("failed", {"status_code": 0}), ("omitted", {}), ("null", {"status_code": None})]:
        ingest_browser_turn(tmp_path, {"session_id": req, "request_id": req, **extra})
    with closing(sqlite3.connect(tmp_path / "usage_tracker.sqlite3")) as db:
        assert list(db.execute("SELECT status_code, is_error FROM task_turns ORDER BY id")) == [(0, 1), (200, 0), (200, 0)]
    with closing(sqlite3.connect(cc)) as db:
        assert list(db.execute("SELECT status_code FROM proxy_request_logs ORDER BY rowid")) == [(0,), (200,), (200,)]


def test_browser_retry_preserves_attribution_and_does_not_consume_new_calls(tmp_path: Path) -> None:
    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": True})
    payload = {"session_id": "retry", "request_id": "turn-one", "prompt_tokens": 30,
               "visible_output_tokens": 40, "turn_started_at": time.time() - 5,
               "turn_completed_at": time.time() + 5}
    record_mcp_call(tmp_path, tool_name="one", base_name="one", client_platform="OpenAI ChatGPT", session_hint="retry", result="original")
    original = ingest_browser_turn(tmp_path, payload)
    record_mcp_call(tmp_path, tool_name="two", base_name="two", client_platform="OpenAI ChatGPT", session_hint="retry", result="must stay pending")
    def snapshot():
        with closing(sqlite3.connect(tmp_path / "usage_tracker.sqlite3")) as db, closing(sqlite3.connect(cc)) as ext:
            return [list(db.execute("SELECT * FROM " + table)) for table in
                    ("task_turns", "mcp_tool_calls", "task_sessions")] + [list(ext.execute("SELECT * FROM proxy_request_logs"))]
    before = snapshot()
    assert original["mcp_calls_merged"] == 1
    assert ingest_browser_turn(tmp_path, dict(payload)) == original
    assert snapshot() == before
    assert not ingest_browser_turn(tmp_path, dict(payload, visible_output_tokens=80))["ok"]
    assert snapshot() == before
    # Never disclose a different session's original receipt for a colliding key.
    assert not ingest_browser_turn(tmp_path, dict(payload, session_id="elsewhere"))["ok"]
    assert snapshot() == before


def test_browser_merge_replaces_precounted_steps_in_established_session(tmp_path: Path) -> None:
    from decimal import Decimal

    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": True})
    first = ingest_browser_turn(tmp_path, {"session_id": "existing", "request_id": "turn-a",
                                          "prompt_tokens": 20, "visible_output_tokens": 90, "latency_ms": 111})
    record_mcp_call(tmp_path, tool_name="one", base_name="one", client_platform="OpenAI ChatGPT", session_hint="existing",
                    args="arg", result="result", is_error=True, duration_ms=30)
    second = ingest_browser_turn(tmp_path, {"session_id": "existing", "request_id": "turn-b",
                                           "prompt_tokens": 25, "visible_output_tokens": 80, "latency_ms": 222})
    assert second["mcp_calls_merged"] == 1
    with closing(sqlite3.connect(tmp_path / "usage_tracker.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        session = db.execute("SELECT * FROM task_sessions WHERE session_key='existing'").fetchone()
        assert (session["turn_count"], session["mcp_call_count"], session["error_count"], session["latency_ms"]) == (2, 1, 1, 333)
        for field in ("input_tokens", "cache_read_tokens", "output_tokens", "reasoning_tokens"):
            assert session[field] == first[field] + second[field]
        assert Decimal(session["total_cost_usd"]) == Decimal(first["total_cost_usd"]) + Decimal(second["total_cost_usd"])
        assert session["mcp_arg_tokens"] == second["mcp_arg_tokens"]
        assert session["mcp_result_tokens"] == second["mcp_result_tokens"]
        assert session["cumulative_context_tokens"] == (first["input_tokens"] + 90 + 25 + 80
                                                       + second["mcp_arg_tokens"] + second["mcp_result_tokens"])
    with closing(sqlite3.connect(cc)) as db:
        assert list(db.execute("SELECT request_id FROM proxy_request_logs ORDER BY request_id")) == [("turn-a",), ("turn-b",)]

def test_partial_merge_keeps_unmatched_calls_in_the_same_session(tmp_path: Path) -> None:
    from unittest.mock import patch

    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": True})
    def call(session, result):
        record_mcp_call(tmp_path, tool_name="t", base_name="t", client_platform="OpenAI ChatGPT", session_hint=session, result=result)
    with patch("cosmos_mcp.core.usage_tracker.time.time", return_value=1000.0):
        call("partial", "remains independent")
    with patch("cosmos_mcp.core.usage_tracker.time.time", return_value=1100.0):
        call("partial", "roll up")
    with patch("cosmos_mcp.core.usage_tracker.time.time", return_value=1101.0):
        merged = ingest_browser_turn(tmp_path, {"session_id": "partial", "request_id": "part",
            "prompt_tokens": 15, "turn_started_at": 1099.0, "turn_completed_at": 1101.0})
    assert merged["mcp_calls_merged"] == 1
    with closing(sqlite3.connect(tmp_path / "usage_tracker.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        sessions = list(db.execute("SELECT * FROM task_sessions"))
        assert len(sessions) == 1
        session = sessions[0]
        assert (session["session_key"], session["mcp_call_count"], session["turn_count"]) == ("partial", 2, 2)
        pending = db.execute("SELECT * FROM mcp_tool_calls WHERE ingested_turn_id=''").fetchone()
        assert pending["ts"] == 1000
        for field in ("input_tokens", "cache_read_tokens", "output_tokens"):
            assert session[field] == pending["step_" + field] + merged[field]
    with closing(sqlite3.connect(cc)) as db:
        assert {row[0] for row in db.execute("SELECT request_id FROM proxy_request_logs")} == {pending["cc_request_id"], "part"}


def test_legacy_pending_step_columns_and_concurrent_retry(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from cosmos_mcp.core import usage_tracker

    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": True})
    payload = {"session_id": "legacy", "request_id": "a", "prompt_tokens": 19}
    first = ingest_browser_turn(tmp_path, payload)
    record_mcp_call(tmp_path, tool_name="t", base_name="t", client_platform="OpenAI ChatGPT", session_hint="legacy", result="old step")
    db_path = tmp_path / "usage_tracker.sqlite3"
    # Recreate last release's column layout in this synthetic database.
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("ALTER TABLE mcp_tool_calls DROP COLUMN step_turn_inc")
        db.execute("ALTER TABLE mcp_tool_calls DROP COLUMN step_context_delta")
        db.execute("ALTER TABLE task_turns DROP COLUMN ingest_signature")
        db.commit()
    usage_tracker._INITIALIZED_DBS.discard(str(db_path.resolve()))
    assert ingest_browser_turn(tmp_path, payload) == first  # old receipts remain readable
    second_payload = dict(payload, request_id="b", visible_output_tokens=30)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: ingest_browser_turn(tmp_path, second_payload), range(8)))
    assert all(result == results[0] for result in results)
    assert results[0]["mcp_calls_merged"] == 1
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT turn_count, mcp_call_count FROM task_sessions").fetchone() == (2, 1)
        assert db.execute("SELECT COUNT(*) FROM task_turns").fetchone() == (2,)


def test_anonymous_mcp_counts_only_payloads_and_uses_start_time_for_bursts(tmp_path: Path) -> None:
    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": True})
    # Call 2 starts one second after call 1 completes but runs for twelve seconds.
    for ts, duration in [(1000, 500), (1013, 12000), (1075, 2000), (2950, 1000)]:
        record_mcp_call(tmp_path, tool_name="read", base_name="read", client_platform="ChatGPT",
                        args={"file": "a.py"}, result="abc " * 100, recorded_ts=ts, duration_ms=duration)

    with closing(sqlite3.connect(tmp_path / "usage_tracker.sqlite3")) as db:
        rows = db.execute("SELECT step_turn_inc, result_tokens, arg_tokens FROM mcp_tool_calls "
                          "WHERE session_key='chatgpt-dot' ORDER BY id").fetchall()
    assert [inc for inc, _, _ in rows] == [1, 0, 1, 1]
    with closing(sqlite3.connect(cc)) as db:
        charges = db.execute("SELECT input_tokens, output_tokens, cache_read_tokens "
                             "FROM proxy_request_logs ORDER BY created_at").fetchall()
    assert charges == [(result, args, 0) for _, result, args in rows]
    summary = get_usage_overview(tmp_path)["summary"]
    assert summary["total_tokens"] == sum(result + args for _, result, args in rows)
    assert summary["cache_read_tokens"] == 0


def test_overlapping_turns_only_claim_explicit_session_matches(tmp_path: Path) -> None:
    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": True})
    unrelated = ("mcp:default", "chatgpt-dot", "mcp-sid:abc", "mcp-sid:openai:xyz")
    named = ("chatgpt-dot:a", "chatgpt-dot:b", "chatgpt-dot:example")
    for sid in (*unrelated, *named):
        record_mcp_call(tmp_path, tool_name="read", base_name="read", session_hint=sid,
                        args={"id": sid}, result="example", recorded_ts=3000)
    with closing(sqlite3.connect(cc)) as db:
        before = dict(db.execute("SELECT session_id, request_id FROM proxy_request_logs"))
    assert set(before) == set(unrelated + named)

    for sid in (*named, "chatgpt-dot"):
        turn = ingest_browser_turn(tmp_path, {
            "session_id": sid, "request_id": "turn-" + sid,
            "model": "gpt-6.2-sol" if sid.endswith(":example") else "gpt-6.3-astra",
            "prompt_tokens": 20, "visible_output_tokens": 30,
            "turn_started_at": 2999, "turn_completed_at": 3001,
        })
        assert turn["mcp_calls_merged"] == int(sid in named)

    with closing(sqlite3.connect(tmp_path / "usage_tracker.sqlite3")) as db:
        owners = dict(db.execute("SELECT session_key, ingested_turn_id FROM mcp_tool_calls"))
    assert owners == {sid: ("turn-" + sid if sid in named else "") for sid in before}
    with closing(sqlite3.connect(cc)) as db:
        ids = {row[0] for row in db.execute("SELECT request_id FROM proxy_request_logs")}
    assert ids == {before[sid] for sid in unrelated} | {"turn-" + sid for sid in (*named, "chatgpt-dot")}


def test_sequential_2s_gap_not_swallowed_by_burst_window(tmp_path: Path) -> None:
    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": False})

    record_mcp_call(
        tmp_path, tool_name="pc_find_files", base_name="find_files",
        session_hint="chatgpt-dot:seq_gap", args={"path": "."}, result="file.py\n" * 100,
        duration_ms=50.0, recorded_ts=4000.0,
    )
    # 2.2s later (> 1.5s burst window) -> sequential LLM step MUST count prefix cache read!
    record_mcp_call(
        tmp_path, tool_name="pc_read_file", base_name="read_file",
        session_hint="chatgpt-dot:seq_gap", args={"path": "file.py"}, result="code\n" * 100,
        duration_ms=50.0, recorded_ts=4002.25,
    )
    with closing(sqlite3.connect(tmp_path / "usage_tracker.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM mcp_tool_calls WHERE session_key='chatgpt-dot:seq_gap' ORDER BY id ASC").fetchall()
        assert len(rows) == 2
        assert rows[1]["step_cache_read_tokens"] > 14000
        assert rows[1]["step_turn_inc"] == 1


def test_media_strip_plain_text_blocks_and_base64_model_args() -> None:
    # Plain text content_blocks must NOT add phantom 258 image tokens
    _, t_plain = estimate_payload_size_and_tokens({
        "ok": True,
        "content_blocks": [{"type": "text", "text": "hello world"}],
    }, strip_media=True)
    assert t_plain < 100

    # Model-generated Base64 args (strip_media=False) must NOT be collapsed to 258 tokens
    _, t_b64_arg = estimate_payload_size_and_tokens(
        {"path": "out.bin", "encoding": "base64", "content": "A" * 40000},
        strip_media=False,
    )
    assert t_b64_arg > 5000


def test_ingest_browser_turn_step_ttl_anon_reset_and_overview_fields(tmp_path: Path) -> None:
    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": False})

    # Step 1 at t=5000, Step 2 at t=5360 (360s gap > CACHE_TTL_SEC=300)
    record_mcp_call(
        tmp_path, tool_name="pc_run_command", base_name="run_command",
        session_hint="chatgpt-dot:ttl_test", args={"cmd": "build"}, result="ok" * 100,
        duration_ms=100.0, recorded_ts=5000.0,
    )
    record_mcp_call(
        tmp_path, tool_name="pc_read_file", base_name="read_file",
        session_hint="chatgpt-dot:ttl_test", args={"path": "log.txt"}, result="done" * 100,
        duration_ms=100.0, recorded_ts=5360.0,
    )
    res = ingest_browser_turn(tmp_path, {
        "session_id": "chatgpt-dot:ttl_test",
        "request_id": "ttl-turn-1",
        "prompt_tokens": 50,
        "visible_output_tokens": 80,
        "turn_started_at": 4999.0,
        "turn_completed_at": 5361.0,
    })
    assert res["mcp_calls_merged"] == 2
    # Step 2 expired cache (>300s) -> billed to input_tokens instead of cache_read_tokens
    assert res["input_tokens"] > 28000

    ov = get_usage_overview(tmp_path)
    assert "uncached_input_share_pct" in ov["summary"]
    assert "total_input_tokens" in ov["summary"]
    ingested_mcp = [r for r in ov["realtime"] if r["kind"] == "mcp_call"]
    assert len(ingested_mcp) == 2
    assert all(r["ingested"] is True for r in ingested_mcp)


def test_userscript_guards_prev_resp_and_model_reset() -> None:
    js = build_task_tracker_script("http://127.0.0.1:8096", for_ferdium=False)
    assert "prevLastResp" in js
    assert "__webai2pcFinalized" in js
    assert "session_id: turn.sessionId" in js
    assert "model: turn.model" in js
    assert "finalizeTurn(pending); }, 4500)" in js
    assert "fileChips" in js
    assert "https://chatgpt.com/*" in js
    assert "https://chat.openai.com/*" in js
    assert 'data-message-author-role="assistant"' in js
    assert "chatgpt-dot:" in js


def test_cc_switch_uses_each_call_platform_for_live_and_deferred_sync(tmp_path: Path) -> None:
    for live in (True, False):
        root = tmp_path / ("live" if live else "deferred")
        cc = tmp_path / (root.name + ".db")
        _create_mock_cc_switch_db(cc)
        save_usage_settings(root, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": live})
        # Same ID, same model, different client. A session-level label cannot
        # reliably reconstruct who made each of these calls.
        for name, identity in [
            ("cli", {"client_platform": "专用密钥 (Sites / CLI)", "client_name": "my-cli", "user_agent": "curl/8"}),
            ("sites", {"client_platform": "专用密钥 (Sites / CLI)", "client_name": "ChatGPT-WebAI2PC-Sites"}),
            ("dot", {"client_platform": "OpenAI ChatGPT"}),
            ("local", {"user_agent": "curl/8"}),
        ]:
            record_mcp_call(root, tool_name=name, base_name=name, session_hint="shared", **identity)
        with closing(sqlite3.connect(root / "usage_tracker.sqlite3")) as local:
            rows = local.execute("SELECT step_model, step_platform FROM mcp_tool_calls ORDER BY id").fetchall()
        assert rows == [("gpt-6.3-astra", p) for p in ("mcp_local", "chatgpt_dot", "chatgpt_dot", "mcp_local")]
        if not live:
            # Changing defaults must not re-price or re-label the backlog.
            save_usage_settings(root, {"default_chatgpt_dot_model": "other", "default_model": "other"})
            assert sync_unsynced_mcp_sessions_to_cc_switch(root) == {"ok": True, "synced_count": 4}
        assert sync_unsynced_mcp_sessions_to_cc_switch(root) == {"ok": True, "synced_count": 0}
        with closing(sqlite3.connect(cc)) as db:
            delivered = db.execute(
                "SELECT request_model, provider_id, provider_type, app_type, model FROM proxy_request_logs ORDER BY rowid"
            ).fetchall()
        assert delivered == [
            ("webai2pc-mcp/cli", "local-mcp", "mcp_local", "mcp", "gpt-6.3-astra"),
            ("webai2pc-mcp/sites", "openai-official", "chatgpt_dot", "codex", "gpt-6.3-astra"),
            ("webai2pc-mcp/dot", "openai-official", "chatgpt_dot", "codex", "gpt-6.3-astra"),
            ("webai2pc-mcp/local", "local-mcp", "mcp_local", "mcp", "gpt-6.3-astra"),
        ]
        report = get_usage_overview(root)
        assert report["cc_switch"]["chatgpt_dot_rows"] == 2
        assert {r["tool_or_step"]: r["account_label"] for r in report["realtime"]} == {
            "cli": "MCP Local", "sites": "ChatGPT Dot", "dot": "ChatGPT Dot", "local": "MCP Local",
        }


def test_cc_switch_unknown_legacy_platform_is_not_guessed(tmp_path: Path) -> None:
    from cosmos_mcp.core import usage_tracker

    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": False})
    record_mcp_call(tmp_path, tool_name="old", base_name="old", session_hint="shared")
    path = tmp_path / usage_tracker.USAGE_DB_FILENAME
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE mcp_tool_calls DROP COLUMN step_platform")
    usage_tracker._INITIALIZED_DBS.discard(str(path.resolve()))
    save_usage_settings(tmp_path, {"default_chatgpt_dot_model": "custom-model"})
    record_mcp_call(tmp_path, tool_name="new", base_name="new", session_hint="shared", client_platform="OpenAI")
    report = sync_unsynced_mcp_sessions_to_cc_switch(tmp_path)
    assert not report["ok"] and report["synced_count"] == 1 and "来源快照" in report["error"]
    with closing(sqlite3.connect(cc)) as db:
        assert db.execute("SELECT model, provider_type FROM proxy_request_logs").fetchall() == [
            ("custom-model", "chatgpt_dot")
        ]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT cc_switch_synced FROM mcp_tool_calls ORDER BY id").fetchall() == [(0,), (1,)]


def test_browser_isolates_same_session_platforms_including_prefix_and_retry(tmp_path: Path) -> None:
    # Compare against a Dot-only control, not just the number of merged tools:
    # a foreign result must not leak into the estimate through task_sessions.
    for live in (False, True):
        results = []
        for mixed in (False, True):
            root = tmp_path / f"{live}-{mixed}"
            cc = tmp_path / f"{root.name}.db"
            _create_mock_cc_switch_db(cc)
            save_usage_settings(root, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": live})
            if mixed:
                record_mcp_call(root, tool_name="cli", base_name="cli", session_hint="shared",
                                client_name="plain-cli", user_agent="curl/8", recorded_ts=100,
                                args="unknown " * 1200, result="independent " * 1300)
            for name, identity in [("dot", {"user_agent": "DotWeb2PC/1.0"}),
                                   ("sites", {"client_name": "ChatGPT-DotWeb2PC-Sites"})]:
                record_mcp_call(root, tool_name=name, base_name=name, session_hint="shared",
                                recorded_ts=101, args="same", result="owner", **identity)
            payload = {"request_id": "webai2pc-task:shared", "session_id": "shared",
                       "source": "ferdium_chatgpt_dot", "prompt_tokens": 17, "visible_output_tokens": 31,
                       "turn_started_at": 99, "turn_completed_at": 102}
            turn = ingest_browser_turn(root, payload)
            assert turn["mcp_calls_merged"] == 2
            assert ingest_browser_turn(root, payload) == turn
            results.append(turn)
            assert sync_unsynced_mcp_sessions_to_cc_switch(root) == {
                "ok": True, "synced_count": 0 if live else 1 + int(mixed)
            }
            assert sync_unsynced_mcp_sessions_to_cc_switch(root) == {"ok": True, "synced_count": 0}
            with closing(sqlite3.connect(cc)) as db:
                rows = db.execute(
                    "SELECT provider_type, app_type, request_model FROM proxy_request_logs ORDER BY request_model"
                ).fetchall()
                assert rows == ([("mcp_local", "mcp", "webai2pc-mcp/cli")] if mixed else []) + [
                    ("chatgpt_dot", "codex", "webai2pc-task/" + turn["model"])
                ]
        assert results[0] == results[1]


def test_browser_skips_legacy_steps_without_platform_after_migration(tmp_path: Path) -> None:
    from cosmos_mcp.core import usage_tracker

    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": False,
                                   "system_overhead_tokens": 0, "mcp_schema_tokens": 0})
    sid = "chatgpt-dot:legacy"
    record_mcp_call(tmp_path, tool_name="old", base_name="old", session_hint=sid, recorded_ts=10,
                    args="large " * 1000, result="legacy " * 1000)
    path = tmp_path / usage_tracker.USAGE_DB_FILENAME
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE mcp_tool_calls DROP COLUMN step_platform")
    usage_tracker._INITIALIZED_DBS.discard(str(path.resolve()))
    record_mcp_call(tmp_path, tool_name="new", base_name="new", session_hint=sid, recorded_ts=10,
                    args="x", result="y", client_platform="ChatGPT")
    row = ingest_browser_turn(tmp_path, {
        "request_id": "webai2pc-task:legacy", "source": "chatgpt_dot_web", "session_id": sid,
        "turn_started_at": 9, "turn_completed_at": 11, "prompt_tokens": 3, "visible_output_tokens": 4,
    })
    assert row["mcp_calls_merged"] == 1 and row["cache_read_tokens"] == 0
    assert row["input_tokens"] == 6 + row["mcp_result_tokens"]
    assert row["output_tokens"] == 4 + row["mcp_arg_tokens"]
    for count in [1, 0]:
        receipt = sync_unsynced_mcp_sessions_to_cc_switch(tmp_path)
        assert not receipt["ok"] and receipt["synced_count"] == count and "来源快照" in receipt["error"]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT step_platform, ingested_turn_id, cc_switch_synced FROM mcp_tool_calls ORDER BY id"
        ).fetchall() == [("", "", 0), ("chatgpt_dot", row["request_id"], 0)]
    with closing(sqlite3.connect(cc)) as db:
        assert db.execute("SELECT request_id FROM proxy_request_logs").fetchall() == [(row["request_id"],)]


def test_dot_json_and_sse_preserve_file_bytes_and_isolate_legacy_metadata() -> None:
    from cosmos_mcp.protocol.transport import transform_mcp_wire_bytes

    marker = "[Gemini 两步沙盒直听/直看说明] demo"
    english = "Step 1: Decode the Base64 from the spilled tool_output_artifacts .txt"
    body = "  howto.md  \r\n" + marker + "\n" + english + "  \t\n\n"
    file = {"path": "howto.md", "content": body, "nested": {"task_mode_howto": "raw text"}}
    for sse in (False, True):
        def wire(text):
            msg = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}}
            raw = json.dumps(msg, ensure_ascii=False)
            if sse:
                raw = "data: " + raw + "\r\n\r\n"
            raw = raw.encode()
            out = transform_mcp_wire_bytes(
                raw, "text/event-stream" if sse else "application/json",
                user_agent="openai-mcp/1.0", tool_name="pc_read_file",
            )
            blocks = json.loads(out.decode().removeprefix("data: "))["result"]["content"]
            return out == raw, blocks[0]["text"] if blocks else ""

        for plain in (" howto.md  \n", "literal " + marker + " \n", json.dumps(file, ensure_ascii=False, indent=2)):
            assert wire(plain) == (True, plain)
        cleaned = wire(json.dumps(dict(file, task_mode_howto=marker, gemini_sandbox_howto=english)))
        assert not cleaned[0] and json.loads(cleaned[1]) == file
        for legacy in (marker, english):
            assert wire(legacy) == (False, "")
            assert wire("metadata  \r\n" + legacy) == (False, "metadata  \r\n")


def test_dot_legacy_metadata_and_external_notices_compose_without_reformatting() -> None:
    from cosmos_mcp.protocol import jsonrpc_lite as lite, transport

    marker = "[Gemini 两步沙盒直听/直看说明] old"
    notice = "Step 1: Decode the Base64 from the spilled tool_output_artifacts .txt"
    body = json.dumps("howto.md\u2028line\u2029end  \t\n" + marker, ensure_ascii=False)
    kept = '\t"path": "howto.md",\n\t"content" : ' + body + ', "nested": {"task_mode_howto":1.20}'
    tail = " \t\r\n"
    text = "\t{" + kept + ',"task_mode_howto":1,"gemini_sandbox_howto":"old"}' + tail
    expected = "\t{" + kept + "}" + tail
    for ua in ("DotWeb2PC/1.0", "openai-mcp/1.0", "ChatGPT/1.0"):
        for eol in ("\r\n", "\r", "\n"):
            for src in (expected, text):
                raw = src + marker + eol + notice + eol
                blocks = lite._format_mcp_content_blocks(raw, user_agent=ua)
                assert blocks == [{"type": "text", "text": expected}]
                msg = {"result": {"content": [{"type": "text", "text": raw}]}}
                payload = json.dumps(msg, ensure_ascii=False)
                for sse in (False, True):
                    prefix, suffix = ("event: message" + eol + "data: ", eol * 2) if sse else ("", "")
                    wire = (prefix + payload + suffix).encode()
                    out = transport.transform_mcp_wire_bytes(
                        wire, "text/event-stream" if sse else "application/json", user_agent=ua,
                    ).decode()
                    assert out.startswith(prefix) and out.endswith(suffix)
                    assert json.loads(out[len(prefix):])["result"]["content"] == blocks
            for literal in ('{"content": "raw"} ' + marker, '{"content": "bad\n' + marker, "inline " + notice):
                assert lite._format_mcp_content_blocks(literal, user_agent=ua)[0]["text"] == literal


def test_lite_platform_and_readonly_fallback_are_sdk_independent() -> None:
    import asyncio
    import sys
    from unittest.mock import patch
    from cosmos_mcp.protocol import jsonrpc_lite as lite

    class Capture:
        async def call_tool_raw(self, name, args, **kwargs):
            self.platform = kwargs["client_platform"]
            return "[Gemini 两步沙盒直听/直看说明] old", False

    dispatcher = Capture()
    srv = lite.JsonRpcLiteServer(dispatcher)
    init = {"id": 1, "jsonrpc": "2.0", "method": "initialize"}
    with patch.dict(sys.modules, {"cosmos_mcp.protocol.skill_renderer": None}):
        _, result = asyncio.run(srv.handle_jsonrpc_message(init, scopes=["server:read"]))
        assert "readonly-endpoint" in result["result"]["instructions"]
    call = dict(init, method="tools/call", params={"name": "synthetic"})
    for ua in ("DotWeb2PC/1.0", "openai-mcp/1.0", "ChatGPT/1.0", "Other/1.0"):
        _, result = asyncio.run(srv.handle_jsonrpc_message(call, user_agent=ua))
        generic = ua == "Other/1.0"
        assert dispatcher.platform == ("JSON-RPC Client" if generic else "OpenAI ChatGPT")
        assert bool(result["result"]["content"][0]["text"]) == generic


def test_delayed_tracker_binds_reply_and_session_before_settlement() -> None:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("Node is required for the offline userscript DOM test")
    # No browser, real account or HTTP request. Drive observer and timer callbacks
    # independently, including a delayed callback that has already been cancelled.
    probe = r"""
const vm = require('node:vm'), assert = require('node:assert/strict');
const tracker = require('node:fs').readFileSync(0, 'utf8');
function scenario(kind) {
  const msg = (innerText, id) => ({
    innerText, querySelector(){return null}, querySelectorAll(){return []}, getAttribute(){return id}
  });
  const location = {hostname:'chatgpt.com', pathname:kind.startsWith('new') ? '/' : '/c/A'};
  let user = msg('question A', 'u1'), reply = msg('previous', 'r0');
  let generating = true, observe, timer, model = '6.2 Sol';
  const rows = [], document = {
    body:{}, readyState:'complete',
    querySelector(){return {textContent:model}},
    querySelectorAll(sel) {
      if (sel.includes('stop-button')) return generating ? [{offsetParent:{}}] : [];
      if (sel.includes('assistant')) return [reply];
      if (sel.includes('"user"')) return [user];
      return [];
    }
  };
  const mod = {exports:{}};
  vm.runInNewContext(tracker, {
    location, document, window:{}, module:mod,
    MutationObserver:class { constructor(fn){observe=fn} observe(){} },
    setTimeout(fn){timer=fn;return 1}, clearTimeout(){},
    GM_xmlhttpRequest(req){rows.push(JSON.parse(req.data))}
  });
  if (typeof mod.exports === 'function') mod.exports({name:'synthetic'});
  observe();
  if (kind === 'new-promote') location.pathname = '/c/A';
  reply = msg('response for A', kind === 'previous' ? 'r0' : 'r1');
  observe();
  if (kind === 'stop-lags-navigation') {
    location.pathname = '/c/B';
    user = msg('old question B', 'u2');
    reply = msg('old response B', 'r2');
    observe(); observe(); generating = false; observe();
    if (timer) timer();
    assert.equal(rows.length, 0);
    assert.ok(!reply.__webai2pcFinalized);
    return;
  }
  generating = false;
  observe();
  const old = timer;
  if (kind === 'new-switch-before-hydration') {
    location.pathname = '/c/B';
    old();
    assert.equal(rows.length, 0);
    assert.ok(!reply.__webai2pcFinalized);
    return;
  }
  if (kind === 'stop-before-new-question') {
    location.pathname = '/c/B';
    user = msg('old question B', 'u2');
    const historical = reply = msg('old response B', 'r2');
    observe(); generating = true; observe();
    user = msg('b'.repeat(10), 'u3');
    reply = msg('s'.repeat(34), 'r3');
    observe(); generating = false; observe();
    old(); timer();
    assert.equal(rows.length, 1);
    assert.deepEqual([rows[0].session_id, rows[0].prompt_tokens, rows[0].visible_output_tokens],
                     ['chatgpt-dot:B', 3, 10]);
    assert.ok(!historical.__webai2pcFinalized);
    return;
  }
  model = '6.3 Astra';
  if (['switch','silent','new-history','restart'].includes(kind)) {
    location.pathname = '/c/B';
    user = msg('question B', 'u2');
    reply = msg('history B'.repeat(30), 'r2');
    if (kind !== 'silent') observe();
  } else if (kind === 'different-reply') {
    reply = msg('other reply', 'r3');
    observe();
  }
  if (kind === 'restart') {
    generating = true;
    observe();
    reply = msg('response for B', 'r3');
    observe();
    generating = false;
    observe();
  }
  old();
  if (kind === 'stay' || kind === 'new-promote') {
    assert.equal(rows.length,1);
    assert.equal(rows[0].session_id,'chatgpt-dot:A');
    assert.equal(rows[0].model,'gpt-6.2-sol');
    assert.equal(rows[0].visible_output_tokens,4);
    assert.equal(reply.__webai2pcFinalized,true);
  } else {
    assert.equal(rows.length,0,kind);
    assert.ok(!reply.__webai2pcFinalized,kind);
    if (kind === 'restart') {
      timer();
      assert.equal(rows.length,1);
      assert.equal(rows[0].session_id,'chatgpt-dot:B');
      assert.equal(rows[0].model,'gpt-6.3-astra');
    }
  }
}
for (const k of ['stay','switch','silent','new-promote','new-history','previous','different-reply','restart',
                 'stop-lags-navigation','new-switch-before-hydration','stop-before-new-question']) scenario(k);
"""
    for ferdium in (False, True):
        subprocess.run([node, "-e", probe], input=build_task_tracker_script(for_ferdium=ferdium),
                       text=True, check=True, timeout=15)


class TrackerNavigationRegression(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is required for offline tracker tests")
    def test_async_navigation_and_prompt_batches(self):
        # Drive the real generated scripts with synthetic message IDs and ordered
        # DOM nodes. Flush cancelled timers as well, without a browser or network.
        script = r"""
const vm = require('node:vm'), assert = require('node:assert/strict');
const code = require('node:fs').readFileSync(0, 'utf8');
function scenario(name) {
  const draft = name.startsWith('new-');
  const location = {hostname:'chatgpt.com', pathname:draft ? '/c/B' : '/c/A'};
  let observer, generating = false;
  const rows = [], timers = [], nodes = [], mod = {exports:{}};
  function add(role, id, innerText) {
    nodes.push({role, innerText, getAttribute(){return id}, querySelector(){return null},
      querySelectorAll(){return []}, compareDocumentPosition(other){
        return nodes.indexOf(other) > nodes.indexOf(this) ? 4 : 2;
      }});
  }
  function historyB() {
    nodes.length = 0;
    add('user','qb','old question'); add('assistant','ab','old answer');
  }
  function tick(b) { generating = b; observer(); }
  function settle() { for (const fn of timers.splice(0)) fn(); }
  const document = {body:{}, readyState:'complete', querySelector(){return null},
    querySelectorAll(sel) {
      if (sel.includes('stop-button')) return generating ? [{offsetParent:{}}] : [];
      return nodes.filter(n => sel.includes('"'+n.role+'"'));
    }};
  if (draft) historyB();
  vm.runInNewContext(code, {
    location, document, window:{}, module:mod,
    MutationObserver:class { constructor(fn){observer=fn} observe(){} },
    setTimeout(fn){timers.push(fn);return timers.length}, clearTimeout(){},
    GM_xmlhttpRequest(req){rows.push(JSON.parse(req.data))}
  });
  if (typeof mod.exports === 'function') mod.exports({name:'synthetic'});
  if (draft) { location.pathname='/'; nodes.length=0; tick(false); }
  add('user','qa','question A'); tick(true);
  if (name !== 'new-revisit-before-reply') { add('assistant','aa','answer A'); tick(true); }
  const lag = name === 'lag-then-new-without-idle';
  if (!draft && !lag) tick(false);
  location.pathname = '/c/B';
  if (draft) {
    tick(true);
    if (name === 'new-revisit-before-reply') { add('assistant','aa','answer A'); tick(true); }
    tick(false); settle(); historyB(); tick(false);
  } else if (name === 'stop-lag-after-url') {
    tick(false); tick(true); historyB(); tick(true); tick(false);
  } else if (name === 'staged-hydration') {
    tick(false); nodes.length=0; tick(false); add('user','qb','old question');
    tick(false); tick(true); add('assistant','ab','old answer'); tick(true); tick(false);
  } else {
    historyB(); tick(lag);
    add('user','q2','b'.repeat(10));
    if (!lag) tick(false);
    add('assistant','a2','s'.repeat(34)); tick(true); tick(false);
  }
  settle();
  const genuine = lag || name === 'question-before-batched-stop-reply';
  assert.deepEqual(rows.map(r => [r.session_id,r.prompt_tokens,r.visible_output_tokens]),
                   genuine ? [['chatgpt-dot:B',3,10]] : [], name);
}
for (const name of ['new-switch-while-stop-lags', 'stop-lag-after-url', 'lag-then-new-without-idle',
                    'question-before-batched-stop-reply', 'new-revisit-before-reply', 'staged-hydration']) {
  scenario(name);
}
"""
        for ferdium in (False, True):
            with self.subTest(ferdium=ferdium):
                subprocess.run(["node", "-e", script], input=build_task_tracker_script(for_ferdium=ferdium),
                               text=True, timeout=15, check=True)


def test_explicit_session_mcp_pause_does_not_invent_reasoning(tmp_path: Path) -> None:
    cc = tmp_path / "cc.db"
    _create_mock_cc_switch_db(cc)
    save_usage_settings(tmp_path, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": False})

    record_mcp_call(
        tmp_path, tool_name="pc_find_files", base_name="find_files",
        session_hint="chatgpt-dot:explicit", client_platform="ChatGPT",
        args={"path": "."}, result="a.py", duration_ms=50.0, recorded_ts=6000.0,
    )
    # A gap can also mean user idle time, queueing or network delay.
    record_mcp_call(
        tmp_path, tool_name="pc_read_file", base_name="read_file",
        session_hint="chatgpt-dot:explicit", client_platform="ChatGPT",
        args={"path": "a.py"}, result="print(1)", duration_ms=50.0, recorded_ts=6020.05,
    )
    with closing(sqlite3.connect(tmp_path / "usage_tracker.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT arg_tokens, step_output_tokens FROM mcp_tool_calls ORDER BY id ASC").fetchall()
        assert len(rows) == 2
        assert all(r["step_output_tokens"] == r["arg_tokens"] for r in rows)





