"""Regression tests for API-mode multi-task concurrency, robustness, and wording fixes."""
from __future__ import annotations

import argparse
import asyncio
import http.client
import importlib.util
import json
import os
import socket
import ssl
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DOTCTL_PATH = REPO_ROOT / "src/cosmos_mcp/bundled/dot_agent/dotctl.py"


def _load_dotctl(module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, DOTCTL_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _isolate_dotctl(mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    tasks_dir = data_dir / "tasks"
    work_dir = tmp_path / "work"
    data_dir.mkdir(parents=True, exist_ok=True)
    tasks_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(mod, "DATA", data_dir)
    monkeypatch.setattr(mod, "TASKS", tasks_dir)
    monkeypatch.setattr(mod, "CONF", data_dir / "config.json")
    monkeypatch.setattr(mod, "LOCK", data_dir / "dotctl.lock")
    monkeypatch.setattr(mod, "TASK_LOCK", data_dir / "tasks.lock")
    monkeypatch.setattr(mod, "BUSY", data_dir / "busy.json")
    monkeypatch.setattr(mod, "ACTIVE", data_dir / "active.json")
    monkeypatch.setattr(mod, "DOT_ROOT", work_dir)
    monkeypatch.setattr(mod, "DOT_WORK", work_dir / ".dotweb2pc")
    monkeypatch.setattr(mod, "CONTEXT_DIR", work_dir / ".dotweb2pc/memory-context")
    monkeypatch.setattr(mod, "BRIEF_DIR", work_dir / ".dotweb2pc/task-briefs")
    monkeypatch.setattr(mod, "SCRATCH_DIR", work_dir / ".dotweb2pc/scratch")
    monkeypatch.setattr(mod, "GUIDE_PUB", work_dir / ".dotweb2pc/ASTRA-GUIDE.md")
    monkeypatch.setattr(mod, "GUIDE_SRC", data_dir / "astra-guide.md")
    monkeypatch.delenv("DOTBOT_API_AUTH_FILE", raising=False)
    monkeypatch.delenv("DOTBOT_ROOM_ID", raising=False)
    monkeypatch.delenv("DOTBOT_BROWSER", raising=False)
    monkeypatch.delenv("DOTBOT_GUIDE_PATH", raising=False)
    monkeypatch.delenv("DOTBOT_ACCOUNT", raising=False)
    monkeypatch.delenv("DOTBOT_ACCOUNT_ID", raising=False)
    return data_dir, tasks_dir, work_dir


def _seed_task_round(mod, tid: str, rnd: dict):
    rnd_full = {"request": "demo request", **rnd}
    task = {
        "tid": tid,
        "project": "demo",
        "title": "Demo task",
        "workdir": str(mod.DOT_ROOT),
        "doc": str(mod.CONTEXT_DIR / f"{tid}.md"),
        "created_at": rnd_full.get("sent_at") or mod.time.time(),
        "rounds": [rnd_full],
    }
    mod.save_json(mod.task_path(tid), task)
    return task


def test_collect_after_uses_limit_100_and_backtracks_one_page(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_collect_backtrack")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    sentinel = "DOTDONE-T1-R1-AABBCCDD"
    _seed_task_round(
        mod,
        "T1",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_1",
            "self_mid": "m_self",
            "sentinel": sentinel,
            "codes": [],
            "sent_at": 1700000000.0,
            "sent_created_at": "2023-11-14T22:13:20Z",
            "finished": False,
        },
    )

    drv = mod.DotApiDriver(room_id="room_1", auth_file=tmp_path / "missing.json")
    calls = []

    async def fake_get_messages(limit=32, cursor=None, cursor_param="cursor"):
        calls.append((limit, cursor, cursor_param))
        if cursor is None:
            drv._last_page_meta = {
                "has_more": True,
                "next_cursor": "cur_page_2",
                "cursor_param": "before",
            }
            return [
                {"mid": "m_new_1", "self": False, "text": "reply part 2", "time": "2023-11-14T22:13:30Z"},
            ]
        drv._last_page_meta = {"has_more": False, "next_cursor": None, "cursor_param": "before"}
        return [
            {"mid": "m_self", "self": True, "text": f"prompt {sentinel}", "time": "2023-11-14T22:13:20Z"},
            {"mid": "m_old_1", "self": False, "text": "reply part 1", "time": "2023-11-14T22:13:25Z"},
        ]

    monkeypatch.setattr(drv, "get_messages", fake_get_messages)
    cache = {}
    after, st = asyncio.run(mod.collect_after(drv, "T1", 1, cache))

    assert calls == [(32, None, "cursor"), (32, "cur_page_2", "before")]
    assert st["anchor_slid"] is False
    assert [r["mid"] for r in after] == ["m_old_1", "m_new_1"]
    assert cache["m_old_1"] == "reply part 1"
    assert cache["m_new_1"] == "reply part 2"


def test_collect_after_anchor_slid_and_cache_updates_on_shorter_edit(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_anchor_slid")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    sentinel = "DOTDONE-T2-R1-11223344"
    _seed_task_round(
        mod,
        "T2",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_2",
            "self_mid": "m_slid_out",
            "sentinel": sentinel,
            "codes": [],
            "sent_at": 1700000000.0,
            "sent_created_at": "2023-11-14T22:13:20Z",
            "finished": False,
        },
    )

    drv = mod.DotApiDriver(room_id="room_2", auth_file=tmp_path / "missing.json")
    responses = [
        [
            {"mid": "m_rep", "self": False, "text": "longer draft reply before edit", "time": "2023-11-14T22:13:30Z"},
        ],
        [
            {"mid": "m_rep", "self": False, "text": f"short edit\n{sentinel}", "time": "2023-11-14T22:13:30Z"},
        ],
    ]

    async def fake_get_messages(limit=100, cursor=None, cursor_param="cursor"):
        drv._last_page_meta = {"has_more": False, "next_cursor": None, "cursor_param": "cursor"}
        return responses.pop(0)

    monkeypatch.setattr(drv, "get_messages", fake_get_messages)
    cache = {}
    after1, st1 = asyncio.run(mod.collect_after(drv, "T2", 1, cache))
    assert after1 is not None
    assert st1["anchor_slid"] is True
    assert cache["m_rep"] == "longer draft reply before edit"

    after2, st2 = asyncio.run(mod.collect_after(drv, "T2", 1, cache))
    assert after2 is not None
    assert st2["anchor_slid"] is True
    assert cache["m_rep"] == f"short edit\n{sentinel}"


def test_cmd_wait_api_extends_quiet_timeout_without_astra_evidence(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_wait_quiet")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    sentinel = "DOTDONE-T3-R1-55667788"
    now = 1700001000.0
    _seed_task_round(
        mod,
        "TA00003",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_3",
            "self_mid": "m_self",
            "sentinel": sentinel,
            "codes": [],
            "sent_at": now - 200.0,
            "last_change_at": now - 200.0,
            "finished": False,
        },
    )

    clock = [now]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    monkeypatch.setattr(mod.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    poll_n = [0]

    def fake_round_session(rnd, fn, tid, n, cache):
        poll_n[0] += 1
        st = {
            "url": "https://example.invalid/dots/room/room_3",
            "typing": False,
            "typingOnly": False,
            "working": False,
            "alerts": [],
            "challenge": False,
            "loggedOut": False,
            "rows": [],
            "anchor_slid": False,
        }
        if poll_n[0] == 1:
            return [], st
        row = {"mid": "m_done", "self": False, "text": f"all finished\n{sentinel}", "time": "2023-11-14T22:30:00Z"}
        cache["m_done"] = row["text"]
        return [row], st

    monkeypatch.setattr(mod, "_round_session", fake_round_session)
    rc = mod.cmd_wait("TA00003-R1", max_secs=600, quiet_secs=60, poll=1.0)
    assert rc == mod.EXIT_DONE
    assert poll_n[0] == 2
    saved = mod.get_round(mod.load_task("TA00003"), 1)
    assert saved["status"] == "done"
    assert saved.get("sentinel_seen") is True


def test_recheck_late_done_without_sentinel_and_cross_driver_systemexit(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_recheck_late")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    sentinel = "DOTDONE-T4-R1-99AABBCC"
    now = 1700002000.0
    _seed_task_round(
        mod,
        "T4",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_4",
            "self_mid": "m_self",
            "sentinel": sentinel,
            "astras": [{"i": 1, "code": "KD-11111111", "brief": "/tmp/b1.md"}],
            "finished": True,
            "finished_at": now - 10.0,
            "status": "done",
            "status_text": "完成（全部核对码已收回）",
            "sentinel_seen": False,
            "checks": {"KD-11111111": True},
            "messages": [{"mid": "m1", "self": False, "text": "核对码: KD-11111111"}],
        },
    )

    monkeypatch.setattr(mod, "BROWSER", "firefox")
    monkeypatch.setattr(mod, "port_open", lambda *a, **kw: False)
    monkeypatch.setattr(mod.time, "time", lambda: now)

    def fake_round_session(rnd, fn, tid, n, cache):
        rows = [
            {"mid": "m1", "self": False, "time": "2023-11-14T22:13:20Z", "text": "核对码: KD-11111111"},
            {"mid": "m2", "self": False, "time": "2023-11-14T22:14:20Z", "text": f"summary\n{sentinel}"},
        ]
        for r in rows:
            cache[r["mid"]] = r["text"]
        return rows, {"anchor_slid": False}

    monkeypatch.setattr(mod, "_round_session", fake_round_session)
    assert mod.recheck_late("T4", 1) is True
    saved = mod.get_round(mod.load_task("T4"), 1)
    assert saved["sentinel_seen"] is True
    assert len(saved["messages"]) == 2

    # Also verify SystemExit during _round_session is caught cleanly.
    _seed_task_round(
        mod,
        "T4B",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_4",
            "self_mid": "m_self",
            "sentinel": sentinel,
            "codes": [],
            "finished": True,
            "finished_at": now - 10.0,
            "status": "quiet",
            "messages": [],
        },
    )

    def raise_sysexit(*a, **kw):
        raise SystemExit(2)

    monkeypatch.setattr(mod, "_round_session", raise_sysexit)
    assert mod.recheck_late("T4B", 1) is False


def test_do_send_ambiguous_timeout_recovers_and_unconfirmed_raises(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_do_send")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    drv = mod.DotApiDriver(room_id="room_5", auth_file=tmp_path / "missing.json")
    drv._self_account_user_id = "user_self"

    async def timeout_send(prompt, request_id=None):
        raise TimeoutError("read timed out")

    async def found_msg(b, req_id, sentinel):
        return {"mid": "m_recovered", "time": "2023-11-14T22:13:20Z"}

    monkeypatch.setattr(drv, "send_message", timeout_send)
    monkeypatch.setattr(mod, "_find_sent_message_in_room", found_msg)
    mid, _, _ = asyncio.run(mod.do_send(drv, "hello\nDOTDONE-T5-R1-AABBCCDD", sentinel="DOTDONE-T5-R1-AABBCCDD"))
    assert mid == "m_recovered"

    async def not_found_msg(b, req_id, sentinel):
        return None

    monkeypatch.setattr(mod, "_find_sent_message_in_room", not_found_msg)
    with pytest.raises(mod.Unconfirmed):
        asyncio.run(mod.do_send(drv, "hello\nDOTDONE-T5-R1-AABBCCDD", sentinel="DOTDONE-T5-R1-AABBCCDD"))


def test_cmd_wait_transient_429_and_5xx_retry_vs_real_quota_preserves_messages(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_wait_429")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    sentinel = "DOTDONE-T6-R1-DDEEFF00"
    now = 1700003000.0
    clock = [now]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    monkeypatch.setattr(mod.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    # Case A: transient 429 (no quota text) + transient HTTP 502 both retry and succeed.
    _seed_task_round(
        mod,
        "TA00006",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_6",
            "self_mid": "m_self",
            "sentinel": sentinel,
            "codes": [],
            "sent_at": now,
            "finished": False,
        },
    )
    seq_a = [
        mod.RateLimited("429", retry_after=1.0, detail="too many requests"),
        RuntimeError("HTTP 502 Bad Gateway"),
        (
            [{"mid": "m_ok", "self": False, "text": f"ok\n{sentinel}", "time": "2023-11-14T22:13:20Z"}],
            {"url": "u", "typing": False, "typingOnly": False, "working": False, "alerts": [], "challenge": False, "loggedOut": False, "rows": [], "anchor_slid": False},
        ),
    ]

    def session_a(rnd, fn, tid, n, cache):
        nxt = seq_a.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        for r in nxt[0]:
            cache[r["mid"]] = r["text"]
        return nxt

    monkeypatch.setattr(mod, "_round_session", session_a)
    assert mod.cmd_wait("TA00006-R1", max_secs=600, quiet_secs=60, poll=1.0) == mod.EXIT_DONE

    # Case B: real quota 429 finishes as quota and preserves previously collected last_messages.
    _seed_task_round(
        mod,
        "TB00006",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_6",
            "self_mid": "m_self",
            "sentinel": sentinel,
            "codes": [],
            "sent_at": now,
            "finished": False,
        },
    )
    monkeypatch.setattr(mod, "_report_studio_quota_limit", lambda *a, **kw: None)
    seq_b = [
        (
            [{"mid": "m_part", "self": False, "text": "partial progress before quota", "time": "2023-11-14T22:13:20Z"}],
            {"url": "u", "typing": False, "typingOnly": False, "working": False, "alerts": [], "challenge": False, "loggedOut": False, "rows": [], "anchor_slid": False},
        ),
        mod.RateLimited("429", retry_after=None, detail="You've reached your usage limit"),
    ]

    def session_b(rnd, fn, tid, n, cache):
        nxt = seq_b.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        for r in nxt[0]:
            cache[r["mid"]] = r["text"]
        return nxt

    monkeypatch.setattr(mod, "_round_session", session_b)
    assert mod.cmd_wait("TB00006-R1", max_secs=600, quiet_secs=60, poll=1.0) == mod.EXIT_QUOTA
    saved_b = mod.get_round(mod.load_task("TB00006"), 1)
    assert saved_b["status"] == "quota"
    assert any("partial progress before quota" in (m.get("text") or "") for m in saved_b.get("messages") or [])


def test_multi_api_account_slot_isolation_and_same_account_round(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_slot_isolation")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    k1 = mod._api_slot_key("acct_alpha", "room_alpha")
    k2 = mod._api_slot_key("acct_beta", "room_beta")
    assert k1 != k2

    l1 = mod.port_lock_path(driver="api", account_id="acct_alpha", room_id="room_alpha")
    l2 = mod.port_lock_path(driver="api", account_id="acct_beta", room_id="room_beta")
    a1 = mod.port_active_path(driver="api", account_id="acct_alpha", room_id="room_alpha")
    a2 = mod.port_active_path(driver="api", account_id="acct_beta", room_id="room_beta")
    assert l1 != l2
    assert a1 != a2
    assert a1.name.startswith("active-api-")
    assert a2.name.startswith("active-api-")

    # Seed two unfinished API tasks on different slots and verify read_all_active() finds both.
    now = mod.time.time()
    r1 = {"n": 1, "driver": "api", "account_id": "acct_alpha", "room_id": "room_alpha", "finished": False}
    r2 = {"n": 1, "driver": "api", "account_id": "acct_beta", "room_id": "room_beta", "finished": False}
    _seed_task_round(mod, "TA", r1)
    _seed_task_round(mod, "TB", r2)
    mod.save_json(a1, {"tasks": [{"tid": "TA", "round": 1, "since": now}]})
    mod.save_json(a2, {"tasks": [{"tid": "TB", "round": 1, "since": now}]})

    all_active = mod.read_all_active()
    tids = {item["tid"] for item in all_active}
    assert {"TA", "TB"}.issubset(tids)

    # same_account_round isolation checks
    assert mod.same_account_round(r1, driver="api", account_id="acct_alpha", room_id="room_alpha") is True
    assert mod.same_account_round(r1, driver="api", account_id="acct_beta", room_id="room_beta") is False
    assert mod.same_account_round(r1, driver="api", account_id="acct_alpha", room_id="room_other") is False
    assert mod.same_account_round(r1, driver="firefox", account_id="acct_alpha", room_id="") is False


def test_api_driver_get_messages_ordering_roles_and_attachments(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_api_msgs")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    drv = mod.DotApiDriver(room_id="room_7", auth_file=tmp_path / "missing.json")
    drv._self_account_user_id = "uid_me"

    # Server returns newest-first with identical timestamps on two consecutive messages.
    payload = {
        "items": [
            {
                "id": "m_att",
                "role": "assistant",
                "content": {"text": ""},
                "attachments": [{"name": "report.pdf"}],
                "created_at": "2026-01-01T00:00:05Z",
            },
            {
                "id": "m_second",
                "role": "assistant",
                "content": {"text": "second at same ts"},
                "created_at": "2026-01-01T00:00:02Z",
            },
            {
                "id": "m_first",
                "role": "assistant",
                "content": {"text": "first at same ts"},
                "created_at": "2026-01-01T00:00:02Z",
            },
            {
                "id": "m_sys",
                "role": "system",
                "account_user_id": "uid_me",
                "content": {"text": "system notice"},
                "created_at": "2026-01-01T00:00:01Z",
            },
            {
                "id": "m_tool",
                "role": "tool",
                "account_user_id": "uid_me",
                "content": {"text": "tool output"},
                "created_at": "2026-01-01T00:00:01Z",
            },
            {
                "id": "m_user",
                "role": "user",
                "account_user_id": "uid_me",
                "request_id": "req_123",
                "content": {"text": "hello"},
                "created_at": "2026-01-01T00:00:00Z",
            },
        ]
    }

    seen_paths = []

    def fake_req(path, method="GET", body=None, retry_on_401=True):
        seen_paths.append(path)
        return payload

    monkeypatch.setattr(drv, "_api_request_sync", fake_req)
    rows = asyncio.run(drv.get_messages(limit=100))
    assert seen_paths and "limit=32" in seen_paths[0]

    mids = [r["mid"] for r in rows]
    assert mids.index("m_user") < mids.index("m_first") < mids.index("m_second") < mids.index("m_att")

    by_mid = {r["mid"]: r for r in rows}
    assert by_mid["m_user"]["self"] is True
    assert by_mid["m_user"]["request_id"] == "req_123"
    assert by_mid["m_sys"]["self"] is False
    assert by_mid["m_tool"]["self"] is False
    assert "[附件: report.pdf]" in by_mid["m_att"]["text"]
    assert len(by_mid["m_att"]["attachments"]) == 1


def test_consistency_guide_legacy_sha_pool_room_hint_and_wording(tmp_path, monkeypatch):
    # 1. astra_guide() prefers DOTWEB2PC_STATE_DIR/ASTRA-GUIDE.md over DATA/astra-guide.md
    mod = _load_dotctl("dotctl_consistency")
    data_dir, _, work_dir = _isolate_dotctl(mod, tmp_path, monkeypatch)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "ASTRA-GUIDE.md").write_text("# State Guide\nfrom state dir\n", encoding="utf-8")
    (data_dir / "astra-guide.md").write_text("# Data Guide\nfrom data dir\n", encoding="utf-8")
    monkeypatch.setenv("DOTWEB2PC_STATE_DIR", str(state_dir))
    guide_text = mod.astra_guide(work_dir)
    assert "from state dir" in guide_text

    # 2. dot_agent_plugin._LEGACY_BUNDLED_SHA256 includes pre-edit dotctl.py SHA-256
    from cosmos_mcp.core import dot_agent_plugin, dot_account_pool

    pre_edit_sha = "647a229bb53b772c3365806d24680a354f5bcc3669e7273943709792ea143e46"
    assert pre_edit_sha in dot_agent_plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]
    prev_r1_sha = "9b44b76238bb8df2a95e72b0a9591fe1804cd4b3f45fe62aa9823f4ff2e83707"
    assert prev_r1_sha in dot_agent_plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]
    prev_r2_sha = "6ff3a7200fe9d8ce16bca2db5b12df971676272dc6daad814b2b461409d38043"
    assert prev_r2_sha in dot_agent_plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]
    prev_r5_sha = "aad9ffbe621b82d5c572c7597ef3e42d398a867b16d931c73f6989a8621a36c3"
    assert prev_r5_sha in dot_agent_plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]
    prev_r6_sha = "611529b91209e87f8c35692edf147b8b0b738a917ca2b19ef6704250f4ebd8c6"
    assert prev_r6_sha in dot_agent_plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]
    prev_r8_sha = "f9d767c72813b376afc670bb304af3a4836780b7ac8c2c178fb22134f8aa69ee"
    assert prev_r8_sha in dot_agent_plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]
    prev_r10_sha = "6ca55434be5739904d7bc638215d2ac859cea059e33a294feb8af92de2ab7ed9"
    assert prev_r10_sha in dot_agent_plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]
    prev_r12_sha = "54bce4cd3e0dc83c462ca78fc7ea543fe7ed34549ebe5ae584cdb691563446bd"
    assert prev_r12_sha in dot_agent_plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]

    # 3. dot_account_pool.report_quota_exhausted includes room_id on API slot switch
    pool_dir = tmp_path / "pool_state"
    pool_dir.mkdir(parents=True, exist_ok=True)
    dot_account_pool.upsert_account(
        pool_dir,
        {
            "id": "acc_1",
            "label": "API-1",
            "browser": "api",
            "room_id": "room_aaa",
            "status": "active",
            "priority": 1,
        },
    )
    dot_account_pool.upsert_account(
        pool_dir,
        {
            "id": "acc_2",
            "label": "API-2",
            "browser": "api",
            "room_id": "room_bbb",
            "status": "ready",
            "priority": 2,
        },
    )
    res = dot_account_pool.report_quota_exhausted(pool_dir, account_id="acc_1", reason="quota")
    assert res["switched"] is True
    assert "room room_bbb" in res["message"]

    # 4. Unified crypto_box credential-retention wording across docs/UI/routes/plugin
    wording_files = [
        REPO_ROOT / "host_skills/SKILL.md",
        REPO_ROOT / "src/cosmos_mcp/core/tutorials_catalog.py",
        REPO_ROOT / "src/cosmos_mcp/studio/static/index.html",
        REPO_ROOT / "src/cosmos_mcp/studio/routes.py",
        REPO_ROOT / "src/cosmos_mcp/core/dot_agent_plugin.py",
    ]
    for path in wording_files:
        text = path.read_text(encoding="utf-8")
        assert "crypto_box" in text, f"missing crypto_box wording in {path}"


def test_p1_1_implicit_read_active_and_release_driver_isolation(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_p1_1_active")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    monkeypatch.setattr(mod, "BROWSER", "api")
    monkeypatch.setattr(mod, "PORT", 9333)
    monkeypatch.setattr(mod, "POOL_ACCOUNT_ID", "acct_api_1")
    monkeypatch.setattr(mod, "POOL_ROOM_ID", "room_api_1")
    api_active_p = mod.port_active_path(driver="api", account_id="acct_api_1", room_id="room_api_1")
    ff_active_p = mod.DATA / "active.json"
    monkeypatch.setattr(mod, "ACTIVE", api_active_p)

    now = mod.time.time()
    _seed_task_round(
        mod,
        "TABCDEF",
        {"n": 1, "driver": "api", "account_id": "acct_api_1", "room_id": "room_api_1", "port": 9333, "finished": False, "status": "running"},
    )
    _seed_task_round(
        mod,
        "TFEDCBA",
        {"n": 1, "driver": "firefox", "port": 9333, "finished": False, "status": "running"},
    )
    mod.save_json(api_active_p, {"tasks": [{"tid": "TABCDEF", "round": 1, "since": now, "driver": "api"}]})
    mod.save_json(ff_active_p, {"tasks": [{"tid": "TFEDCBA", "round": 1, "since": now, "driver": "firefox"}]})

    # Implicit read_active() in API mode must read API active table, not Firefox active.json.
    assert [x["tid"] for x in mod.read_active()] == ["TABCDEF"]

    # release without TID in API mode must only abandon TABCDEF and keep Firefox TFEDCBA intact.
    assert mod.cmd_release(None) == mod.EXIT_DONE
    assert mod.get_round(mod.load_task("TABCDEF"), 1)["status"] == "abandoned"
    assert mod.get_round(mod.load_task("TFEDCBA"), 1)["status"] == "running"
    assert mod.get_round(mod.load_task("TFEDCBA"), 1)["finished"] is False
    assert ff_active_p.exists()

    # With API active now empty, another implicit read_active() and release without TID must not touch Firefox.
    assert mod.read_active() == []
    assert mod.cmd_release(None) == mod.EXIT_DONE
    assert mod.get_round(mod.load_task("TFEDCBA"), 1)["status"] == "running"
    assert ff_active_p.exists()


def test_p1_2_atomic_migrate_active_and_release_all_preserves_concurrent_task(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_p1_2_atomic")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    monkeypatch.setattr(mod, "BROWSER", "api")
    monkeypatch.setattr(mod, "PORT", 9333)
    monkeypatch.setattr(mod, "POOL_ACCOUNT_ID", "")
    monkeypatch.setattr(mod, "ACCOUNT_ID", "")
    monkeypatch.setattr(mod, "POOL_ROOM_ID", "")
    monkeypatch.setattr(mod, "ROOM_ID", "")
    monkeypatch.setattr(mod, "ACTIVE", mod.DATA / "active-api-default.json")

    # Part A: migrate_active adds new slot before removing old slot inside a single records_lock.
    _seed_task_round(
        mod,
        "TA12345",
        {"n": 1, "driver": "api", "account_id": None, "room_id": None, "port": 9333, "finished": False, "status": "sending"},
    )
    rnd_old = mod.get_round(mod.load_task("TA12345"), 1)
    mod.add_active("TA12345", 1, rnd_old)
    old_p = mod.port_active_path(driver="api", account_id=None, room_id=None)
    new_p = mod.port_active_path(driver="api", account_id=None, room_id="room_resolved")
    assert old_p != new_p
    assert old_p.exists()

    events = []
    orig_add = mod._add_active_unlocked
    orig_rm = mod._remove_active_unlocked

    def spy_add(*a, **kw):
        events.append("add")
        res = orig_add(*a, **kw)
        assert any(x["tid"] == "TA12345" for x in mod.read_all_active())
        return res

    def spy_rm(*a, **kw):
        events.append("remove")
        # New marker must already exist before old marker is removed.
        assert new_p.exists()
        res = orig_rm(*a, **kw)
        assert any(x["tid"] == "TA12345" for x in mod.read_all_active())
        return res

    monkeypatch.setattr(mod, "_add_active_unlocked", spy_add)
    monkeypatch.setattr(mod, "_remove_active_unlocked", spy_rm)

    rnd_new = dict(rnd_old, room_id="room_resolved", status="running")
    mod.migrate_active("TA12345", 1, rnd_new, old_port=9333, old_driver="api", old_account_id=None, old_room_id=None)
    assert events == ["add", "remove"]
    assert new_p.exists()
    assert not old_p.exists()

    # Part B: release --all runs scan, abandon, and cleanup inside ONE records_lock().
    lock_entries = [0]
    orig_records_lock = mod.records_lock

    def counting_lock():
        lock_entries[0] += 1
        return orig_records_lock()

    monkeypatch.setattr(mod, "records_lock", counting_lock)
    assert mod.cmd_release(None, release_all=True) == mod.EXIT_DONE
    assert lock_entries[0] == 1
    assert mod.get_round(mod.load_task("TA12345"), 1)["status"] == "abandoned"
    assert mod.read_all_active() == []


def test_p1_3_non_dot_rows_filtered_from_results_and_sentinel(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_p1_3_nondot")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    sentinel = "DOT-DONE-TA00010-R1"
    rnd = {"n": 1, "sentinel": sentinel, "astras": []}
    rows = [
        {"mid": "m_dot", "self": False, "dot": True, "time": "t1", "text": "real dot answer"},
        {"mid": "m_sys", "self": False, "dot": False, "time": "t2", "text": f"system event\n{sentinel}"},
        {"mid": "m_tool", "self": False, "dot": False, "time": "t3", "text": "tool output"},
        {"mid": "m_peer", "self": False, "dot": False, "time": "t4", "text": "other human member"},
    ]
    cache = {r["mid"]: r["text"] for r in rows}

    own = mod.own_rows(rows, cache, rnd, "TA00010", concurrent=False)
    assert [r["mid"] for r, _ in own] == ["m_dot"]
    assert not any(how == "sentinel" for _, how in own)
    msgs = mod.to_messages(own, cache, sentinel)
    assert len(msgs) == 1
    assert msgs[0]["text"] == "real dot answer"
    assert msgs[0]["mid"] == "m_dot"


def test_p1_4_sliding_window_and_late_marker_preserve_messages_and_checks(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_p1_4_sliding")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    sentinel = "DOT-DONE-TA00014-R1"
    now = 1700004000.0
    clock = [now]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    monkeypatch.setattr(mod.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    # Part A: cmd_wait receives reply on poll 1, then only standalone sentinel on poll 2.
    _seed_task_round(
        mod,
        "TA00014",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_14",
            "self_mid": "m_self",
            "sentinel": sentinel,
            "astras": [{"i": 1, "code": "KD-11112222", "brief": "/tmp/b14.md"}],
            "sent_at": now,
            "finished": False,
        },
    )
    polls = [
        (
            [{"mid": "m_ans", "self": False, "dot": True, "time": "t1", "text": "【任务 TA00014-R1 · Astra 1】\n核对码：KD-11112222\n结果正文"}],
            {"url": "u", "typing": False, "typingOnly": False, "working": False, "alerts": [], "challenge": False, "loggedOut": False, "rows": [], "anchor_slid": False},
        ),
        (
            [{"mid": "m_end", "self": False, "dot": True, "time": "t2", "text": sentinel}],
            {"url": "u", "typing": False, "typingOnly": False, "working": False, "alerts": [], "challenge": False, "loggedOut": False, "rows": [], "anchor_slid": True},
        ),
    ]

    def fake_session_wait(rnd, fn, tid, n, cache):
        rows, st = polls.pop(0)
        for r in rows:
            cache[r["mid"]] = r["text"]
        return rows, st

    monkeypatch.setattr(mod, "_round_session", fake_session_wait)
    rc = mod.cmd_wait("TA00014-R1", max_secs=600, quiet_secs=60, poll=1.0)
    assert rc == mod.EXIT_DONE
    saved = mod.get_round(mod.load_task("TA00014"), 1)
    assert saved["status"] == "done"
    assert saved["sentinel_seen"] is True
    assert len(saved["messages"]) == 1
    assert "结果正文" in saved["messages"][0]["text"]
    assert saved["checks"] == {"1": True}

    # Part B: recheck_late receives standalone late sentinel and must preserve existing message and checks=True.
    sentinel_b = "DOT-DONE-TB00014-R1"
    _seed_task_round(
        mod,
        "TB00014",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_14",
            "self_mid": "m_self",
            "sentinel": sentinel_b,
            "astras": [{"i": 1, "code": "KD-33334444", "brief": "/tmp/b14b.md"}],
            "finished": True,
            "finished_at": now - 10.0,
            "status": "done",
            "status_text": "完成（全部核对码已收回）",
            "sentinel_seen": False,
            "checks": {"1": True},
            "messages": [{"mid": "m_prev", "self": False, "time": "t1", "text": "核对码：KD-33334444\n已有正文"}],
        },
    )

    def fake_session_late(rnd, fn, tid, n, cache):
        row = {"mid": "m_late_end", "self": False, "dot": True, "time": "t2", "text": sentinel_b}
        cache[row["mid"]] = row["text"]
        return [row], {"anchor_slid": True}

    monkeypatch.setattr(mod, "_round_session", fake_session_late)
    assert mod.recheck_late("TB00014", 1) is True
    saved_b = mod.get_round(mod.load_task("TB00014"), 1)
    assert saved_b["status"] == "done"
    assert saved_b["sentinel_seen"] is True
    assert len(saved_b["messages"]) == 1
    assert "已有正文" in saved_b["messages"][0]["text"]
    assert saved_b["checks"] == {"1": True}


def test_p1_5_post_incomplete_read_recovery_and_get_transient_retries(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_p1_5_net")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    # Part A: do_send recovers on IncompleteRead, SSLError, and socket.timeout.
    drv = mod.DotApiDriver(room_id="room_15", auth_file=tmp_path / "missing.json")
    drv._self_account_user_id = "uid_15"

    for exc_obj in (
        http.client.IncompleteRead(b"partial"),
        ssl.SSLError("EOF occurred in violation of protocol"),
        socket.timeout("timed out"),
    ):
        async def fail_send(prompt, request_id=None, _exc=exc_obj):
            raise _exc

        async def found_msg(b, req_id, sentinel):
            return {"mid": "m_rec_15", "time": "2026-01-01T00:00:00Z"}

        monkeypatch.setattr(drv, "send_message", fail_send)
        monkeypatch.setattr(mod, "_find_sent_message_in_room", found_msg)
        mid, _, _ = asyncio.run(mod.do_send(drv, "body\nDOT-DONE-TA00015-R1", sentinel="DOT-DONE-TA00015-R1"))
        assert mid == "m_rec_15"

        async def not_found_msg(b, req_id, sentinel):
            return None

        monkeypatch.setattr(mod, "_find_sent_message_in_room", not_found_msg)
        with pytest.raises(mod.Unconfirmed):
            asyncio.run(mod.do_send(drv, "body\nDOT-DONE-TA00015-R1", sentinel="DOT-DONE-TA00015-R1"))

    # Part B: cmd_wait retries transient IncompleteRead, SSLError, and TimeoutError on GET /messages.
    sentinel = "DOT-DONE-TA00015-R1"
    now = 1700005000.0
    clock = [now]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    monkeypatch.setattr(mod.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    _seed_task_round(
        mod,
        "TA00015",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_15",
            "self_mid": "m_self",
            "sentinel": sentinel,
            "codes": [],
            "sent_at": now,
            "finished": False,
        },
    )
    seq = [
        http.client.IncompleteRead(b"trunc"),
        ssl.SSLError("TLS EOF"),
        socket.timeout("read timeout"),
        (
            [{"mid": "m_ok_15", "self": False, "dot": True, "time": "t1", "text": f"done\n{sentinel}"}],
            {"url": "u", "typing": False, "typingOnly": False, "working": False, "alerts": [], "challenge": False, "loggedOut": False, "rows": [], "anchor_slid": False},
        ),
    ]

    def fake_session(rnd, fn, tid, n, cache):
        nxt = seq.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        for r in nxt[0]:
            cache[r["mid"]] = r["text"]
        return nxt

    monkeypatch.setattr(mod, "_round_session", fake_session)
    assert mod.cmd_wait("TA00015-R1", max_secs=600, quiet_secs=60, poll=1.0) == mod.EXIT_DONE
    assert seq == []


def test_p1_6_explicit_account_mismatch_errors_and_persists_account_id(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_p1_6_acct")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    auth_file = tmp_path / "api-auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "version": 2,
                "defaultAccount": "other_acct",
                "accounts": {
                    "other_acct": {"access_token": "tok_other", "room_id": "room_other"},
                    "local_exact": {"access_token": "tok_exact", "room_id": "room_exact"},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DOTBOT_API_AUTH_FILE", str(auth_file))
    monkeypatch.setattr(mod, "_lookup_studio_account", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "_studio_api_call", lambda *a, **kw: (None, "connection refused"))

    # Explicit --account mismatch must exit with error instead of falling back to other_acct.
    with pytest.raises(SystemExit):
        mod.configure_runtime(argparse.Namespace(account="missing_acct", browser="api"))

    # Explicit DOTBOT_ACCOUNT_ID mismatch must also exit with error.
    monkeypatch.setenv("DOTBOT_ACCOUNT_ID", "missing_env_acct")
    with pytest.raises(SystemExit):
        mod.configure_runtime(argparse.Namespace(account=None, browser="api"))

    # Direct _resolve_api_auth with unknown explicit account_id must not silently return other_acct.
    with pytest.raises(SystemExit):
        mod._resolve_api_auth(account_id="missing_acct", auth_file=auth_file)

    # Matching local account via DOTBOT_ACCOUNT_ID succeeds and persists account_id on rounds in non-pool mode.
    monkeypatch.setenv("DOTBOT_ACCOUNT_ID", "local_exact")
    mod.configure_runtime(argparse.Namespace(account=None, browser="api"))
    assert mod.ACCOUNT_ID == "local_exact"
    assert mod.POOL_ACCOUNT is None
    resolved = mod._resolve_api_auth(auth_file=auth_file)
    assert resolved["slot_id"] == "local_exact"
    assert resolved["access_token"] == "tok_exact"

    task = mod.new_task("demo", tmp_path / "work", None, "demo")
    rnd = mod.make_round(
        task,
        {
            "request": "hello",
            "tasks": [],
            "count": 1,
            "model": mod.DEFAULT_MODEL,
            "effort": mod.DEFAULT_EFFORT,
            "inline": True,
            "solo": True,
            "fresh": False,
            "readonly": False,
            "overlap_ok": False,
        },
    )
    assert rnd["account_id"] == "local_exact"


def test_r2_room_isolation_and_auto_room_visibility(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r2_rooms")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    # Same account, different rooms must have distinct slot keys and active files.
    assert mod._api_slot_key("acct_a", "room_blue") != mod._api_slot_key("acct_a", "room_red")
    monkeypatch.setattr(mod, "BROWSER", "api")
    monkeypatch.setattr(mod, "POOL_ACCOUNT_ID", "acct_a")
    monkeypatch.setattr(mod, "ROOM_ID", "room_blue")
    monkeypatch.setattr(mod, "ACTIVE", mod.port_active_path(driver="api", account_id="acct_a", room_id="room_blue"))

    r_red = {"n": 1, "driver": "api", "account_id": "acct_a", "room_id": "room_red", "port": 9333, "finished": False, "status": "running"}
    _seed_task_round(mod, "TA00021", r_red)
    mod.add_active("TA00021", 1, r_red)
    assert mod.read_active() == []
    assert mod.cmd_release(None) == mod.EXIT_DONE
    assert mod.get_round(mod.load_task("TA00021"), 1)["status"] == "running"

    # Local API without preset account_id/room_id still sees auto-room task after migration.
    monkeypatch.setattr(mod, "POOL_ACCOUNT_ID", "")
    monkeypatch.setattr(mod, "ACCOUNT_ID", "")
    monkeypatch.setattr(mod, "POOL_ROOM_ID", "")
    monkeypatch.setattr(mod, "ROOM_ID", "")
    monkeypatch.setattr(mod, "ACTIVE", mod.DATA / "active-api-default.json")
    r_auto = {"n": 1, "driver": "api", "account_id": None, "room_id": None, "port": 9333, "finished": False, "status": "sending"}
    _seed_task_round(mod, "TA00022", r_auto)
    mod.add_active("TA00022", 1, r_auto)
    r_auto_migrated = dict(r_auto, room_id="room_auto_1", status="running")
    _seed_task_round(mod, "TA00022", r_auto_migrated)
    mod.migrate_active("TA00022", 1, r_auto_migrated, old_port=9333, old_driver="api", old_account_id=None, old_room_id=None)
    assert [x["tid"] for x in mod.read_active()] == ["TA00022"]

    # Second auto-room task: cmd_release(None) refuses ambiguously instead of wiping either room.
    r_auto2 = {"n": 1, "driver": "api", "account_id": None, "room_id": "room_auto_2", "port": 9333, "finished": False, "status": "running"}
    _seed_task_round(mod, "TA00023", r_auto2)
    mod.add_active("TA00023", 1, r_auto2)
    assert {x["tid"] for x in mod.read_active()} == {"TA00022", "TA00023"}
    with pytest.raises(SystemExit):
        mod.cmd_release(None)
    assert mod.get_round(mod.load_task("TA00022"), 1)["status"] == "running"
    assert mod.get_round(mod.load_task("TA00023"), 1)["status"] == "running"


def test_r2_release_empty_and_single_round_locking(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r2_release")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "BROWSER", "api")
    monkeypatch.setattr(mod, "ACTIVE", mod.DATA / "active-api-default.json")

    # Empty release must return early without calling _remove_active_unlocked.
    r1 = {"n": 1, "driver": "api", "account_id": None, "room_id": None, "port": 9333, "finished": False, "status": "running"}
    _seed_task_round(mod, "TA00031", r1)

    def empty_then_add():
        mod._add_active_unlocked("TA00031", 1, r1)
        return []

    monkeypatch.setattr(mod, "read_active", empty_then_add)
    assert mod.cmd_release(None) == mod.EXIT_DONE
    assert len(mod.read_all_active()) == 1

    # Release by TID without round resolves rnd["n"] and removes inside the same records_lock().
    r2 = {"n": 2, "request": "demo r2", "driver": "api", "account_id": None, "room_id": None, "port": 9333, "finished": False, "status": "running"}
    task = mod.load_task("TA00031")
    task["rounds"].append(r2)
    mod.save_json(mod.task_path("TA00031"), task)
    mod.add_active("TA00031", 2, r2)
    removed_args = []
    orig_rm = mod._remove_active_unlocked

    def spy_rm(tid=None, n=None, **kw):
        removed_args.append((tid, n))
        return orig_rm(tid, n, **kw)

    monkeypatch.setattr(mod, "_remove_active_unlocked", spy_rm)
    assert mod.cmd_release("TA00031") == mod.EXIT_DONE
    assert removed_args == [("TA00031", 2)]
    assert mod.get_round(mod.load_task("TA00031"), 2)["status"] == "abandoned"


def test_r2_wait_persists_partial_messages_pagination_retry_and_incomplete_window(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r2_wait_persist")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    now = 1700006000.0
    clock = [now]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    monkeypatch.setattr(mod.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    # Part A: partial messages survive EXIT_RUNNING and merge with subsequent marker-only wait.
    sentinel = "DOT-DONE-TA00041-R1"
    _seed_task_round(
        mod,
        "TA00041",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_41",
            "self_mid": "m_self",
            "sentinel": sentinel,
            "astras": [{"i": 1, "code": "KD-AA112233", "brief": "/tmp/b41a.md"}, {"i": 2, "code": "KD-BB445566", "brief": "/tmp/b41b.md"}],
            "sent_at": now,
            "finished": False,
            "messages": [],
        },
    )
    ans = {"mid": "m_ans1", "self": False, "dot": True, "time": "t1", "text": "【任务 TA00041-R1 · Astra 1】\n核对码：KD-AA112233\npart1"}
    marker = {"mid": "m_end1", "self": False, "dot": True, "time": "t2", "text": sentinel}

    def session_part1(rnd, fn, tid, n, cache):
        cache[ans["mid"]] = ans["text"]
        return [ans], {"typing": False, "typingOnly": False, "working": False, "alerts": [], "anchor_slid": False}

    monkeypatch.setattr(mod, "_round_session", session_part1)
    assert mod.cmd_wait("TA00041", max_secs=10, quiet_secs=600, poll=5.0) == mod.EXIT_RUNNING
    mid_saved = mod.get_round(mod.load_task("TA00041"), 1)
    assert len(mid_saved["messages"]) == 1
    assert mid_saved["checks"] == {"1": True, "2": False}

    def session_part2(rnd, fn, tid, n, cache):
        cache[marker["mid"]] = marker["text"]
        return [marker], {"typing": False, "typingOnly": False, "working": False, "alerts": [], "anchor_slid": True}

    monkeypatch.setattr(mod, "_round_session", session_part2)
    assert mod.cmd_wait("TA00041", max_secs=60, quiet_secs=60, poll=1.0) == mod.EXIT_DONE
    final_saved = mod.get_round(mod.load_task("TA00041"), 1)
    assert len(final_saved["messages"]) == 1
    assert final_saved["checks"] == {"1": True, "2": False}

    # Part B: pagination backtrack propagates transient error so cmd_wait retries; overlap keeps newest text.
    sentinel_b = "DOT-DONE-TA00042-R1"
    _seed_task_round(
        mod,
        "TA00042",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_42",
            "self_mid": "m_self",
            "sentinel": sentinel_b,
            "astras": [{"i": 1, "code": "KD-CC778899", "brief": "/tmp/b42.md"}],
            "sent_at": now,
            "finished": False,
            "messages": [],
        },
    )
    drv = mod.DotApiDriver(room_id="room_42", auth_file=tmp_path / "missing.json")
    page_calls = []

    async def fake_get_retry(limit=32, cursor=None, cursor_param="cursor"):
        page_calls.append(cursor)
        if cursor is None:
            drv._last_page_meta = {"has_more": True, "next_cursor": "p2", "cursor_param": "cursor"}
            return [
                {"mid": "m_dup", "self": False, "dot": True, "time": "t2", "text": "【任务 TA00042-R1 · Astra 1】\n核对码：KD-CC778899\nnew_text"},
                {"mid": "m_end", "self": False, "dot": True, "time": "t3", "text": sentinel_b},
            ]
        if len(page_calls) == 2:
            raise http.client.IncompleteRead(b"")
        drv._last_page_meta = {"has_more": False, "next_cursor": None, "cursor_param": "cursor"}
        return [
            {"mid": "m_self", "self": True, "dot": False, "time": "t0", "text": "prompt"},
            {"mid": "m_dup", "self": False, "dot": True, "time": "t1", "text": "old_text"},
        ]

    monkeypatch.setattr(drv, "get_messages", fake_get_retry)
    monkeypatch.setattr(mod, "_round_session", lambda rnd, fn, *a: asyncio.run(fn(drv, *a)))
    assert mod.cmd_wait("TA00042", max_secs=120, quiet_secs=60, poll=1.0) == mod.EXIT_DONE
    saved_b = mod.get_round(mod.load_task("TA00042"), 1)
    assert len(page_calls) == 4
    assert saved_b["checks"] == {"1": True}
    assert "new_text" in saved_b["messages"][0]["text"]

    # Part C: hitting 3-page backtrack cap with has_more=True and 0 messages returns EXIT_ERR (incomplete).
    sentinel_c = "DOT-DONE-TA00043-R1"
    _seed_task_round(
        mod,
        "TA00043",
        {
            "n": 1,
            "driver": "api",
            "room_id": "room_43",
            "self_mid": "m_self",
            "sentinel": sentinel_c,
            "astras": [{"i": 1, "code": "KD-DD001122", "brief": "/tmp/b43.md"}],
            "sent_at": now,
            "finished": False,
            "messages": [],
        },
    )
    drv_c = mod.DotApiDriver(room_id="room_43", auth_file=tmp_path / "missing.json")

    async def fake_get_deep(limit=32, cursor=None, cursor_param="cursor"):
        idx = int(cursor or 0)
        drv_c._last_page_meta = {"has_more": idx < 4, "next_cursor": str(idx + 1) if idx < 4 else None, "cursor_param": "cursor"}
        if idx == 0:
            return [{"mid": "m_end", "self": False, "dot": True, "time": "t5", "text": sentinel_c}]
        return [{"mid": f"m_ev_{idx}", "self": False, "dot": False, "time": f"t{idx}", "text": "ignore"}]

    monkeypatch.setattr(drv_c, "get_messages", fake_get_deep)
    monkeypatch.setattr(mod, "_round_session", lambda rnd, fn, *a: asyncio.run(fn(drv_c, *a)))
    assert mod.cmd_wait("TA00043", max_secs=120, quiet_secs=60, poll=1.0) == mod.EXIT_ERR
    assert mod.get_round(mod.load_task("TA00043"), 1)["status"] == "incomplete"


def test_r2_bad_status_line_429_backoff_role_precedence_and_local_account_driver(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r2_misc")
    _isolate_dotctl(mod, tmp_path, monkeypatch)

    # 1. BadStatusLine on POST raises Unconfirmed when not found in room.
    drv = mod.DotApiDriver(room_id="room_51", auth_file=tmp_path / "missing.json")

    async def fail_bsl(prompt, request_id=None):
        raise http.client.BadStatusLine("bad line")

    async def empty_msgs(limit=32, cursor=None, cursor_param="cursor"):
        return []

    monkeypatch.setattr(drv, "send_message", fail_bsl)
    monkeypatch.setattr(drv, "get_messages", empty_msgs)
    with pytest.raises(mod.Unconfirmed):
        asyncio.run(mod.do_send(drv, "hello", "DOT-DONE-TA00051-R1"))

    # 2. Retry-After=90 waits 90s; 3x non-quota busy 429 returns EXIT_RUNNING, not EXIT_QUOTA.
    now = 1700007000.0
    clock = [now]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    monkeypatch.setattr(mod.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    sentinel = "DOT-DONE-TA00052-R1"
    _seed_task_round(
        mod,
        "TA00052",
        {"n": 1, "driver": "api", "room_id": "room_52", "self_mid": "m_self", "sentinel": sentinel, "astras": [], "sent_at": now, "finished": False},
    )
    seq_ra = [
        mod.RateLimited("429", retry_after=90.0, detail="busy"),
        ([{"mid": "m_ok", "self": False, "dot": True, "time": "t1", "text": f"ok\n{sentinel}"}], {"typing": False, "typingOnly": False, "working": False, "alerts": [], "anchor_slid": False}),
    ]

    def sess_ra(rnd, fn, tid, n, cache):
        item = seq_ra.pop(0)
        if isinstance(item, BaseException):
            raise item
        for r in item[0]:
            cache[r["mid"]] = r["text"]
        return item

    monkeypatch.setattr(mod, "_round_session", sess_ra)
    t_start = clock[0]
    assert mod.cmd_wait("TA00052", max_secs=300, quiet_secs=60, poll=1.0) == mod.EXIT_DONE
    assert clock[0] - t_start == 90.0

    _seed_task_round(
        mod,
        "TA00053",
        {"n": 1, "driver": "api", "room_id": "room_53", "self_mid": "m_self", "sentinel": "DOT-DONE-TA00053-R1", "astras": [], "sent_at": now, "status": "running", "finished": False},
    )
    seq_busy = [mod.RateLimited("429", retry_after=1.0, detail="busy") for _ in range(3)]
    monkeypatch.setattr(mod, "_round_session", lambda *a: (_ for _ in ()).throw(seq_busy.pop(0)))
    assert mod.cmd_wait("TA00053", max_secs=120, quiet_secs=60, poll=1.0) == mod.EXIT_RUNNING
    assert mod.get_round(mod.load_task("TA00053"), 1).get("status") == "running"

    # 3. type="event" with role="assistant" sets dot=False and self=False.
    drv_role = mod.DotApiDriver(room_id="room_54", auth_file=tmp_path / "missing.json")
    monkeypatch.setattr(
        drv_role,
        "_api_request_sync",
        lambda *a, **kw: {"items": [{"id": "e1", "role": "assistant", "type": "event", "created_at": "2026-01-01T00:00:01Z", "content": {"text": "event text"}}]},
    )
    rows = asyncio.run(drv_role.get_messages(limit=32))
    assert rows[0]["dot"] is False and rows[0]["self"] is False

    # 4. Local exact account match without --browser selects API driver and room_id.
    monkeypatch.setattr(mod, "_lookup_studio_account", lambda *a, **kw: None)
    monkeypatch.setattr(
        mod,
        "_load_local_api_auth",
        lambda acct="": {"access_token": "tok", "room_id": "room_loc1", "source": "local", "account": "loc1"}
        if acct == "loc1"
        else None,
    )
    mod.configure_runtime(argparse.Namespace(account="loc1"))
    assert mod.current_driver() == "api"
    assert mod.POOL_ROOM_ID == "room_loc1"


def test_r6_d36_d37_default_visibility_release_and_serial_scope(tmp_path, monkeypatch):
    import contextlib

    mod = _load_dotctl("dotctl_r6_scope")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "_lookup_studio_account", lambda *a, **kw: {"id": "A", "browser": "api"})
    monkeypatch.setattr(mod, "bidi_lock", contextlib.nullcontext)
    monkeypatch.setattr(mod, "recent_peers", lambda *a: [])

    def select(room=None):
        mod.configure_runtime(argparse.Namespace(account="A", room=room))

    def must_not_start(*a):
        raise AssertionError("serial dispatch should not have reached reservation")

    monkeypatch.setattr(mod, "_start_round_unlocked", must_not_start)
    next_task = {"tid": "TA00039", "rounds": [], "project": "demo"}
    default = dict(n=1, driver="api", account_id="A", room_id=None, room_auto=True, room_explicit=False,
                   finished=False, status="sending", readonly=True)
    explicit = dict(default, room_id="red", room_auto=False, room_explicit=True, status="running")
    select()
    default_lock = mod.port_lock_path()
    _seed_task_round(mod, "TA00036", default)
    mod.add_active("TA00036", 1, default)
    select("red")
    assert mod.port_lock_path() == default_lock == mod.LOCK
    assert mod.port_lock_path(driver="api", account_id="B", room_id="red") != default_lock
    assert [e["tid"] for e in mod.read_active()] == ["TA00036"]
    assert mod.cmd_release(None) == mod.EXIT_DONE
    assert mod.get_round(mod.load_task("TA00036"), 1)["status"] == "sending"
    with pytest.raises(mod.Busy):
        mod.dispatch(next_task, True, {"readonly": True}, 0, serial=True)

    # Old CLI state: the room was saved, but the marker is still at the default path.
    with mod.task_txn("TA00036") as task:
        mod.get_round(task, 1).update(room_id="red", status="running")
    with pytest.raises(mod.Busy):
        mod.dispatch(next_task, True, {"readonly": True}, 0, serial=True)
    select("blue")
    assert mod._api_scope(mod.read_all_active(), dispatching=True) == []
    select()
    mod.migrate_active("TA00036", 1, mod.get_round(mod.load_task("TA00036"), 1),
                       old_port=9333, old_driver="api", old_account_id="A")
    select("red")
    _seed_task_round(mod, "TA00037", explicit)
    mod.add_active("TA00037", 1, explicit)
    select()
    assert mod.cmd_release(None) == mod.EXIT_DONE
    assert mod.get_round(mod.load_task("TA00036"), 1)["status"] == "abandoned"
    assert mod.read_active() == []
    assert mod.cmd_release(None) == mod.EXIT_DONE
    assert mod.get_round(mod.load_task("TA00037"), 1)["status"] == "running"
    with pytest.raises(mod.Busy):
        mod.dispatch(next_task, True, {"readonly": True}, 0, serial=True)
    # A stored default now points to red. It does not turn plain "release" into "--room red release".
    monkeypatch.setattr(mod, "_lookup_studio_account", lambda *a, **kw: {"id": "A", "browser": "api", "room_id": "red"})
    monkeypatch.setattr(mod, "build_message", lambda *a: "offline")
    select()
    bound = mod.make_round({"tid": "TA00038", "rounds": []}, dict(
        request="sample", tasks=[], count=1, inline=True, solo=True, model="test", effort="test",
    ))
    assert bound["room_auto"] and not bound["room_explicit"] and bound["room_id"] == "red"
    _seed_task_round(mod, "TA00038", bound)
    mod.add_active("TA00038", 1, bound)
    assert mod.cmd_release(None) == mod.EXIT_DONE
    assert mod.get_round(mod.load_task("TA00038"), 1)["status"] == "abandoned"
    assert mod.get_round(mod.load_task("TA00037"), 1)["status"] == "running"
    select("red")
    assert [e["tid"] for e in mod.read_active()] == ["TA00037"]
    assert mod.cmd_release(None) == mod.EXIT_DONE
    assert not mod.read_all_active()


def test_r6_d37b_d38_dispatch_commit_and_release_on_send_failure(tmp_path, monkeypatch):
    import contextlib

    mod = _load_dotctl("dotctl_r6_dispatch")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "_lookup_studio_account", lambda *a, **kw: {"id": "A", "browser": "api"})
    mod.configure_runtime(argparse.Namespace(account="A"))
    lock = []
    events = []

    @contextlib.contextmanager
    def nonrecursive():
        assert not lock
        lock.append(object())
        try:
            yield
        finally:
            lock.pop()

    class Offline(mod.DotApiDriver):
        async def __aenter__(self):
            self.room_id = "red"
            return self

    async def send(*a):
        if error:
            assert mod.cmd_release(tid) == mod.EXIT_DONE
            raise error("offline")
        return "synthetic", "local", []

    real_save = mod.save_task
    real_add = mod._add_active_unlocked

    def save(task):
        if mod.get_round(task, 1)["status"] == "running":
            events.append(("save", lock[0]))
        real_save(task)

    def add(tid, n, rnd, **kw):
        if rnd.get("room_id"):
            events.append(("move", lock[0]))
        real_add(tid, n, rnd, **kw)

    monkeypatch.setattr(mod, "records_lock", nonrecursive)
    monkeypatch.setattr(mod, "save_task", save)
    monkeypatch.setattr(mod, "_add_active_unlocked", add)
    monkeypatch.setattr(mod, "bidi_lock", contextlib.nullcontext)
    monkeypatch.setattr(mod, "recent_peers", lambda *a: [])
    monkeypatch.setattr(mod, "make_driver", Offline)
    monkeypatch.setattr(mod, "do_send", send)
    monkeypatch.setattr(mod, "full_message", lambda *a: "offline")
    monkeypatch.setattr(mod, "_start_round_unlocked", lambda task, *a: (task, mod.get_round(task, 1)))
    monkeypatch.setattr(mod.time, "sleep", lambda *a: (_ for _ in ()).throw(AssertionError("unexpected retry")))
    for tid, error in (("TA00371", None), ("TA00381", mod.Busy), ("TA00382", RuntimeError)):
        rnd = dict(n=1, driver="api", account_id="A", room_id=None, room_auto=True, finished=False,
                   status="sending", sentinel=f"DOT-DONE-{tid}-R1", readonly=True)
        task = _seed_task_round(mod, tid, rnd)
        if error is None:
            assert mod.dispatch(task, True, {}, 0) == (tid, 1)
            assert [name for name, _ in events] == ["save", "move"]
            assert events[0][1] is events[1][1]
            assert not (mod.load_json(mod.ACTIVE) or {}).get("tasks")
            assert [e["tid"] for e in mod.read_active()] == [tid]
            mod.cmd_release(tid)
        else:
            with pytest.raises(error):
                mod.dispatch(task, True, {}, 30)
            assert mod.get_round(mod.load_task(tid), 1)["status"] == "abandoned"
        assert not mod.read_all_active()

    for status, finished in (("abandoned", False), ("done", True), ("quiet", True)):
        before = _seed_task_round(mod, tid, dict(rnd, status=status, finished=finished))
        assert mod.drop_round(tid, 1, True) is False
        assert mod.load_task(tid) == before


def test_r6_d39_release_right_before_finish_is_nonrecursive(tmp_path, monkeypatch):
    import contextlib

    mod = _load_dotctl("dotctl_r6_release_wait")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    active = []

    @contextlib.contextmanager
    def lock():
        assert not active, "nested records_lock"
        active.append(True)
        try:
            yield
        finally:
            active.pop()

    tid = "TA00390"
    sent = f"DOT-DONE-{tid}-R1"
    rnd = dict(n=1, driver="api", room_id="red", finished=False, status="running", sentinel=sent)
    _seed_task_round(mod, tid, rnd)
    mod.add_active(tid, 1, rnd)
    finish = mod.finish_round

    def release_then_commit(*args, **kwargs):
        mod.cmd_release(tid)
        return finish(*args, **kwargs)

    def session(rnd, fn, tid, n, cache):
        cache["end"] = sent
        return [{"mid": "end", "self": False, "text": sent, "time": "t"}], {"typing": False}

    monkeypatch.setattr(mod, "records_lock", lock)
    monkeypatch.setattr(mod, "_round_session", session)
    monkeypatch.setattr(mod, "finish_round", release_then_commit)
    assert mod.cmd_wait(tid, 0, 60) == mod.EXIT_ERR
    assert mod.get_round(mod.load_task(tid), 1)["status"] == "abandoned"
    assert not mod.read_all_active()


def test_r6_d40_d41_same_mid_and_last_commit_recompute(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r6_progress")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    tid = "TA00400"
    sent = f"DOT-DONE-{tid}-R1"
    code = "KD-00112233"
    astras = [{"i": 1, "code": code, "brief": str(tmp_path / "missing.md")}]
    old = {"mid": "x", "self": False, "time": "a", "text": "【任务 TA00400-R1】draft"}
    new = dict(old, text=f"【任务 TA00400-R1】{code}")
    end = dict(old, mid="end", time="b", text=sent)
    finish = mod.finish_round

    def concurrent_edit():
        with mod.task_txn(tid) as task:
            cur = mod.get_round(task, 1)
            cur.update(messages=[latest], checks=mod.code_checks(cur, [latest]))

    def session(rnd, fn, tid, n, cache):
        if not last_moment:
            concurrent_edit()
        rows = [old, end] if echo else [end]
        cache.update((r["mid"], r["text"]) for r in rows)
        return rows, {"anchor_slid": True, "typing": False, "window_incomplete": True}

    def commit(*a, **kw):
        if last_moment:
            concurrent_edit()
        return finish(*a, **kw)

    monkeypatch.setattr(mod, "_round_session", session)
    monkeypatch.setattr(mod, "finish_round", commit)
    for initial, latest, last_moment, echo, late in (
        ([old], new, False, False, False), ([old], new, False, True, False),
        ([old], new, False, True, True), ([], new, True, False, False),
        ([new], old, True, False, False),
    ):
        rnd = dict(n=1, driver="api", room_id="red", finished=late, finished_at=mod.time.time(),
                   status="quiet" if late else "running", sentinel=sent, astras=astras, messages=initial)
        _seed_task_round(mod, tid, rnd)
        complete = latest == new
        assert mod.cmd_wait(tid, 0, 60) == (mod.EXIT_DONE if complete else mod.EXIT_ERR)
        saved = mod.get_round(mod.load_task(tid), 1)
        assert saved["status"] == ("done" if complete else "incomplete")
        assert saved["messages"] == [latest]
        assert saved["checks"] == {"1": complete}


def test_r6_d42_d43_late_gap_no_anchor_no_change_and_removed_code(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r6_late")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    tid = "TA00420"
    sent = f"DOT-DONE-{tid}-R1"
    tagged = "【任务 TA00420-R1】"
    code = "KD-44556677"
    answer = {"mid": "x", "self": False, "time": "t", "text": f"{tagged}{code}"}
    draft = dict(answer, text=tagged + "edit")
    end = dict(answer, mid="end", text=sent)

    def session(rnd, fn, tid, n, cache):
        cache.update((r["mid"], r["text"]) for r in rows or [])
        return rows, {"anchor_slid": True, "typing": False, "window_incomplete": True}

    monkeypatch.setattr(mod, "_round_session", session)
    for status, initial, rows in (
        ("quiet", draft, None), ("quiet", draft, [draft]),
        ("done", answer, [draft, end]), ("running", answer, [draft, end]),
    ):
        rnd = dict(n=1, driver="api", room_id="red", finished=status != "running",
                   finished_at=mod.time.time(), status=status, sentinel=sent, sentinel_seen=False,
                   astras=[{"i": 1, "code": code, "brief": str(tmp_path / "missing.md")}],
                   messages=[initial], checks={"1": initial == answer})
        _seed_task_round(mod, tid, rnd)
        assert mod.cmd_wait(tid, 0, 60) == mod.EXIT_ERR
        saved = mod.get_round(mod.load_task(tid), 1)
        assert saved["status"] == "incomplete"
        assert saved["checks"] == {"1": False}
        assert saved["messages"][0]["text"] == draft["text"]


def test_r6_d44_d45_bad_rows_and_late_page_never_mean_clean_end(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r6_pages")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    tid = "TA00440"
    sent = f"DOT-DONE-{tid}-R1"
    drv = mod.DotApiDriver(room_id="red", auth_file=tmp_path / "missing.json")
    first = {"items": [{"id": "end", "role": "assistant", "content": {"text": sent}}],
             "has_more": True, "next_cursor": "older"}

    def page(path, *args):
        return second if "cursor=" in path else first

    monkeypatch.setattr(drv, "_api_request_sync", page)
    monkeypatch.setattr(mod, "_round_session", lambda rnd, fn, *a: asyncio.run(fn(drv, *a)))
    for late in (False, True):
        pages = [{"items": [entry]} for entry in (None, "placeholder", {}, {"unknown": 1})]
        if late:
            pages.extend((None, "not JSON", {}, {"items": {}}))
        for second in pages + [{"items": []}]:
            rnd = dict(n=1, driver="api", room_id="red", finished=late, finished_at=mod.time.time(),
                       status="quiet" if late else "running", sentinel=sent, self_mid="self",
                       astras=[{"i": 1, "code": "KD-11220044", "brief": str(tmp_path / "missing.md")}])
            _seed_task_round(mod, tid, rnd)
            clean = second == {"items": []}
            assert mod.cmd_wait(tid, 0, 60) == (mod.EXIT_DONE if clean else mod.EXIT_ERR)
            saved = mod.get_round(mod.load_task(tid), 1)
            assert saved["status"] == ("done" if clean else "incomplete")
            assert saved["checks"] == {"1": False}


def test_r8_d47_wire_types_before_normalization(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r8_wire")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    tid, sent = "TA00470", "DOT-DONE-TA00470-R1"
    drv = mod.DotApiDriver(room_id="red", auth_file=tmp_path / "missing.json")
    first = {"items": [{"id": "end", "role": "assistant", "content": {"text": sent}}],
             "has_more": True, "next_cursor": "before"}

    def request(path, *args):
        return second if "cursor=" in path else first

    monkeypatch.setattr(drv, "_api_request_sync", request)
    monkeypatch.setattr(mod, "_round_session", lambda rnd, fn, *a: asyncio.run(fn(drv, *a)))
    valid = {"id": "a", "author": {"role": "assistant"}, "content": {"text": "reply"}}
    malformed = [
        dict(valid, author=None, content=None), dict(valid, author=[]), dict(valid, author=3),
        dict(valid, author=None, role="assistant"), dict(valid, content=None), dict(valid, content=[]),
        dict(valid, content=3), dict(valid, content={"text": []}), dict(valid, author={"role": 2}),
        {"id": ["a"], "role": [], "content": 3}, {"id": "a", "role": "assistant", "content": "text"},
    ]
    for late in (False, True):
        for item in malformed:
            second = {"items": [item]}
            _seed_task_round(mod, tid, dict(
                n=1, driver="api", room_id="red", self_mid="self", sentinel=sent,
                status="quiet" if late else "running", finished=late, finished_at=mod.time.time(),
                astras=[{"i": 1, "code": "KD-11220047", "brief": str(tmp_path / "missing.md")}],
            ))
            assert mod.cmd_wait(tid, 0, 60) == mod.EXIT_ERR
            saved = mod.get_round(mod.load_task(tid), 1)
            assert saved["status"] == "incomplete" and saved["checks"] == {"1": False}
            assert not saved["messages"]

    first = {"items": [
        valid, {"id": "b", "author": "assistant", "content": "plain body"},
        {"id": "c", "account_user_id": "calpico-member-x", "content": {"text": "structured"}},
        {"id": "d", "role": "assistant", "attachments": [{"name": "report.pdf"}]},
        {"id": "e", "type": "event"},
    ]}
    rows = {r["mid"]: r for r in asyncio.run(drv.get_messages())}
    assert not drv._last_page_meta.get("invalid_items")
    assert len(rows) == 5 and rows["a"]["dot"] and rows["c"]["dot"] and not rows["e"]["dot"]
    assert rows["b"]["text"] == "plain body" and rows["b"]["dot"]
    assert "report.pdf" in rows["d"]["text"]


def test_r8_d48_marker_edit_clears_only_its_mid_even_on_save_retry(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r8_clear")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    tid, sent, code = "TA00480", "DOT-DONE-TA00480-R1", "KD-11220048"
    old = {"mid": "x", "self": False, "time": "2026-01-01T00:00:01Z", "text": code}
    drv = mod.DotApiDriver(room_id="red", auth_file=tmp_path / "missing.json")
    monkeypatch.setattr(drv, "_api_request_sync", lambda *a: {
        "items": [{"id": mid, "created_at": old["time"], "role": "assistant", "content": {"text": sent}}],
        "has_more": True,
    })
    monkeypatch.setattr(mod, "_round_session", lambda rnd, fn, *a: asyncio.run(fn(drv, *a)))
    save = mod.save_task

    def flaky_save(task):
        if failures:
            failures.pop()
            raise OSError("synthetic progress write failure")
        return save(task)

    monkeypatch.setattr(mod, "save_task", flaky_save)
    for late, retry in ((False, False), (True, False), (False, True)):
        for mid in ("x", "standalone"):
            failures = [1] if retry else []
            _seed_task_round(mod, tid, dict(
                n=1, driver="api", room_id="red", self_mid="self", sentinel=sent,
                status="quiet" if late else "running", finished=late, finished_at=mod.time.time(),
                astras=[{"i": 1, "code": code, "brief": str(tmp_path / "missing.md")}],
                messages=[old], checks={"1": True},
            ))
            kept = mid != "x"
            assert mod.cmd_wait(tid, 0, 60) == (mod.EXIT_DONE if kept else mod.EXIT_ERR)
            saved = mod.get_round(mod.load_task(tid), 1)
            assert not failures and saved["status"] == ("done" if kept else "incomplete")
            assert saved["messages"] == ([old] if kept else [])
            assert saved["checks"] == {"1": kept}


def test_r8_d49_fresh_answer_after_draft_and_delayed_commits(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r8_order")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    tid, sent, code = "TA00490", "DOT-DONE-TA00490-R1", "KD-11220049"
    header = "【任务 TA00490-R1】"
    same = "2026-01-01T00:00:01Z"
    draft = {"mid": "x", "self": False, "time": same, "text": header + "working"}
    final = dict(draft, text=header + code)
    drv = mod.DotApiDriver(room_id="red", auth_file=tmp_path / "missing.json")
    monkeypatch.setattr(mod, "time_ns", lambda: 20)
    monkeypatch.setattr(drv, "_api_request_sync", lambda *a: {"items": [
        {"id": "end", "created_at": "2026-01-01T00:00:02Z", "role": "assistant", "content": {"text": sent}},
        {"id": "x", "created_at": same, "role": "assistant", "content": {"text": final["text"]}},
        {"id": "self", "created_at": "2026-01-01T00:00:00Z", "role": "user", "content": {"text": "sent"}},
    ]})

    def after_draft_commit(rnd, fn, tid, n, cache):
        # Y already loaded its baseline. X commits before Y gets the account session.
        with mod.task_txn(tid) as task:
            mod.get_round(task, n).update(messages=[draft], api_mid_read_ns={"x": 10})
        return asyncio.run(fn(drv, tid, n, cache))

    monkeypatch.setattr(mod, "_round_session", after_draft_commit)
    for late in (False, True):
        for initial in ([], [dict(draft, text=header + "started")]):
            _seed_task_round(mod, tid, dict(
                n=1, driver="api", room_id="red", self_mid="self", sentinel=sent,
                status="quiet" if late else "running", finished=late, finished_at=mod.time.time(),
                astras=[{"i": 1, "code": code, "brief": str(tmp_path / "missing.md")}],
                messages=initial, checks={"1": False},
            ))
            assert mod.cmd_wait(tid, 0, 60) == mod.EXIT_DONE
            saved = mod.get_round(mod.load_task(tid), 1)
            assert saved["messages"] == [final] and saved["checks"] == {"1": True}
            assert saved["api_mid_read_ns"]["x"] == 20

    # An older server timestamp, out-of-order commit or stale echo cannot undo this answer.
    for old in (dict(draft, _read_ns=30, time="2026-01-01T00:00:00Z"),
                dict(draft, _read_ns=10), dict(draft, _read_ns=10, text="")):
        assert mod._merge_round_messages(saved, [old], []) == [final]
    assert mod._merge_round_messages(saved, [dict(draft, _read_ns=30)], [draft]) == [final]
    numeric = [dict(final, time="1767225602")]
    older = dict(draft, time="1767225601", _read_ns=30)
    assert mod._merge_messages_by_mid(numeric, [older], baseline=numeric) == numeric
    saved["messages"] = mod._merge_round_messages(saved, [dict(final, text="", _read_ns=40)], [final])
    assert saved["messages"] == []
    assert mod._merge_round_messages(saved, [dict(final, _read_ns=30)], []) == []


def test_r8_pool_import_generation_creation_and_ambiguous_labels(tmp_path, monkeypatch):
    import contextlib
    import io

    mod = _load_dotctl("dotctl_r8_pool")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    base = "/api/studio/dot-pool/accounts"
    one = {"id": "one", "label": "duplicate", "slot_uid": "first", "cred_version": 7}
    two = {"id": "two", "label": "duplicate", "slot_uid": "", "cred_version": 0}
    created = {"id": "new", "label": "New", "slot_uid": "created", "cred_version": 0}
    monkeypatch.setattr(mod, "STUDIO_URL", "http://127.0.0.1:8096")
    monkeypatch.setattr(mod, "configure_runtime", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "_parse_cookie_input", lambda raw: {"cookies": object()})

    def invoke(argv, accounts, returned=None, reject=None):
        calls = []

        def fake_studio(url, path, method="GET", payload=None):
            if method == "GET":
                assert path == "/api/studio/dot-pool"
                return {"ok": True, "accounts": accounts}, None
            assert method == "POST"
            # Only metadata enters the call trace. No real inputs, file I/O or networking.
            calls.append((path, {k: v for k, v in payload.items() if k != "credential_input"}))
            if reject == len(calls):
                return None, "409"
            if path == base:
                assert returned is not None
                return {"ok": True, "account": returned}, None
            assert path == base + "/" + returned["id"] + "/credentials"
            return {"ok": True}, None

        monkeypatch.setattr(mod, "_studio_api_call", fake_studio)
        monkeypatch.setattr(mod.sys, "stdin", io.StringIO())
        monkeypatch.setattr(mod.sys, "argv", ["dotctl", "pool", "import", *argv, "--stdin"])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc = mod.main()
        return rc, calls, err.getvalue()

    rc, calls, err = invoke(["duplicate", "--create"], [one, two])
    assert rc == mod.EXIT_ERR and not calls and "--account <id>" in err
    for argv, accounts, match in (
        (["duplicate"], [one], one),
        (["--account", "two"], [one, two], two),
        (["duplicate", "--account", "one"], [one, two], one),
        (["one", "--create"], [one, two], one),
    ):
        rc, calls, _ = invoke(argv, accounts, match)
        assert rc == mod.EXIT_DONE and len(calls) == 2
        expected = {"expected_slot_uid": match["slot_uid"], "expected_cred_version": match["cred_version"]}
        assert calls[0] == (base, {"id": match["id"], "require_existing": True, **expected})
        assert calls[1][1] == {"room_id": "", **expected}

    rc, calls, _ = invoke(["new", "--create", "--label", "New"], [], created)
    assert rc == mod.EXIT_DONE and len(calls) == 2
    assert calls[0] == (base, {"id": "new", "label": "New", "browser": "api", "require_new": True})
    assert calls[1][1] == {"room_id": "", "expected_slot_uid": "created", "expected_cred_version": 0}
    for argv, accounts, returned, reject, count in (
        (["new", "--create"], [], None, 1, 1),
        (["one"], [one], None, 1, 1),
        (["one"], [one], one, 2, 2),
        (["one"], [one], dict(one, slot_uid="replacement"), None, 1),
        (["one"], [one], dict(one, cred_version=8), None, 1),
        (["one"], [dict(one, cred_version=False)], None, None, 0),
        (["one"], [dict(one, slot_uid=None)], None, None, 0),
        (["--account", "duplicate"], [one, two], None, None, 0),
        (["one", "--account", "two"], [one, two], None, None, 0),
    ):
        rc, calls, _ = invoke(argv, accounts, returned, reject)
        assert rc == mod.EXIT_ERR and len(calls) == count


def test_r10_d50_concurrent_terminal_observations(tmp_path, monkeypatch):
    """Two waiters share only the task files. Schedule both sides of each commit lock."""
    import contextlib
    import itertools

    x, y = (_load_dotctl("dotctl_r10_" + key) for key in ("x", "y"))
    for module, seq in ((x, 10), (y, 20)):
        _isolate_dotctl(module, tmp_path, monkeypatch)
        monkeypatch.setattr(module, "time_ns", lambda value=seq: value)
    tid, marker, code = "TA00050", "DOT-DONE-TA00050-R1", "KD-11220050"
    header = "【任务 TA00050-R1 · Astra 1】\n"
    draft, old, final = header + "draft", header + code + "\nold", header + code + "\nfinal"

    def row(mid, body, t=2, role="assistant"):
        return dict(id=mid, author={"role": role}, content={"text": body}, created_at=t)

    anchor, end = row("self", "prompt", 1, "user"), row("end", marker, 5)

    def page(*rows, gap=False):
        return dict(items=list(rows), has_more=gap)

    def seed(age=0):
        now = x.time.time()
        _seed_task_round(x, tid, dict(
            n=1, driver="api", room_id="red", self_mid="self", status="running", finished=False,
            sentinel=marker, sent_at=now - age - 1, last_change_at=now - age, messages=[],
            astras=[dict(i=1, code=code, brief=str(tmp_path / "missing.md"))], checks={"1": False},
        ))

    def install(module, packet, before=None, after=None):
        driver = module.DotApiDriver(room_id="red", auth_file=tmp_path / "missing.json")
        packets = iter(packet if isinstance(packet, tuple) else (packet,))
        monkeypatch.setattr(driver, "_api_request_sync", lambda *a: next(packets))

        def session(rnd, fn, *args):
            if before:
                before()
            result = asyncio.run(fn(driver, *args))
            if after:
                after()
            return result

        monkeypatch.setattr(module, "_round_session", session)

    def wait(module):
        rc = module.cmd_wait(tid, 0, 60)
        saved = module.get_round(module.load_task(tid), 1)
        assert module.code_checks(saved, saved["messages"]) == saved["checks"]
        return rc, saved

    original = page(row("x", old + "\n" + marker), anchor)
    updated = row("x", final + "\n" + marker, 3)
    clear = page(row("x", marker, 3), gap=True)
    bad = dict(id="bad", author=None, content=None)
    for tag, first, second, body, complete in (
        ("quiet", page(row("x", draft), anchor), page(end, row("x", final), anchor), final, True),
        ("draft-marker", page(end, row("x", draft), anchor), page(end, row("x", final), anchor), final, True),
        ("revised", original, page(updated, anchor), final, True),
        ("clear", original, clear, None, False),
        ("invalid", original, page(updated, bad, anchor), final, False),
        ("gap-without-mid", original, page(gap=True), old, False),
        ("bad-envelope", original, {"items": None}, old, False),
        ("bad-older", original, (dict(page(updated, gap=True), next_cursor="back"), None), final, False),
        ("clear-with-anchor", original, page(row("x", marker, 3), anchor), None, False),
        ("revision-no-marker", original, page(row("x", draft, 3), anchor), draft, False),
    ):
        seed(130 if tag == "quiet" else 0)
        install(x, first)
        seen = []
        install(y, second, before=lambda: seen.append(wait(x)))
        rc, saved = wait(y)
        assert seen[0][0] == 0 and seen[0][1]["status"] == ("quiet" if tag == "quiet" else "done"), tag
        assert (rc, saved["status"]) == ((0, "done") if complete else (1, "incomplete")), tag
        assert [m["text"] for m in saved["messages"]] == ([body] if body else []), tag
        assert saved["checks"] == {"1": bool(body and code in body)}, tag
        assert saved["api_window"]["read_ns"] == 20, tag

    # Reverse read/commit order. Stale clears and malformed pages cannot
    # defeat a newer completed result, even when they have no per-MID stamp.
    for packet in (clear, page(bad), page(gap=True), page(row("x", draft, 4), anchor)):
        seed()
        install(y, page(updated, anchor))
        install(x, packet, after=lambda: wait(y))
        rc, saved = wait(x)
        assert rc == 0 and saved["status"] == "done" and saved["checks"] == {"1": True}
        assert [m["text"] for m in saved["messages"]] == [final]
        assert saved["api_window"]["read_ns"] == 20

    # Release remains final even if an incoming correction is newer.
    seed()
    install(y, page(updated, anchor), before=lambda: x.cmd_release(tid))
    rc, saved = wait(y)
    assert rc == 1 and saved["status"] == "abandoned" and not saved["messages"]

    # X has written the answer, but not yet its terminal status. Let X
    # finish just as Y takes either its progress lock or its final lock.
    finish, lock = x.finish_round, y.records_lock
    for crossing in (1, 2):
        seed()
        install(x, page(end, row("x", old), anchor))
        install(y, page(end, row("x", marker, 3), gap=True))
        observed = []

        def defer(*args, **kwargs):
            commits = []
            tick = itertools.count(1)

            @contextlib.contextmanager
            def scheduled():
                if next(tick) == crossing:
                    commits.append(finish(*args, **kwargs))
                with lock():
                    yield

            monkeypatch.setattr(y, "records_lock", scheduled)
            observed.append(wait(y))
            assert len(commits) == 1
            return commits[0]

        monkeypatch.setattr(x, "finish_round", defer)
        rc, saved = wait(x)
        assert observed == [(1, saved)] and saved["status"] == "incomplete"
        assert not saved["messages"] and saved["checks"] == {"1": False}
        assert rc == 1


def test_r10_pool_import_offline_target_and_gate(tmp_path, monkeypatch):
    """Only synthetic account metadata enters the isolated store."""
    import contextlib
    import io

    mod = _load_dotctl("dotctl_r10_local")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "STUDIO_URL", "http://127.0.0.1:8096")
    monkeypatch.setattr(mod, "configure_runtime", lambda *a, **kwargs: None)
    monkeypatch.setattr(mod, "_api_auth_file", lambda: tmp_path / "virtual.json")
    writes = []

    def parse(raw):
        if not isinstance(raw, dict):
            return {"cookies": object(), "chatgpt_account_id": "fixture", "room_id": "new"}
        return dict(access_token=None, cookies=None, chatgpt_account_id="fixture",
                    room_id=raw["room_id"], expires_at=None, email=None)

    monkeypatch.setattr(mod, "_parse_cookie_input", parse)
    monkeypatch.setattr(mod, "_atomic_write_secret", lambda p, value: writes.append(json.loads(value)))

    def invoke(options, slots, *, allow_env=False, error="unavailable"):
        writes.clear()
        accounts = {key: {"label": label, "room_id": "old"} for key, label in slots.items()}
        store = {"version": 2, "accounts": accounts, "defaultAccount": next(iter(slots), None)}
        mod._api_auth_file().write_text(json.dumps(store), encoding="utf-8")
        monkeypatch.setattr(mod, "_studio_api_call", lambda *a, **kw: (None, error))
        monkeypatch.setenv("DOTBOT_ALLOW_PLAINTEXT_LOCAL", "1" if allow_env else "0")
        monkeypatch.setattr(mod.sys, "stdin", io.StringIO())
        monkeypatch.setattr(mod.sys, "argv", ["dotctl", "pool", "import", *options, "--stdin"])
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = mod.main()
        return rc, out.getvalue(), err.getvalue()

    slots = {"one": "same", "two": "same"}
    flag = "--allow-plaintext-local"
    rc, _, err = invoke(["same", "--account", "one"], slots)
    assert rc == mod.EXIT_ERR and not writes and flag in err
    rc, _, err = invoke(["same", flag], slots)
    assert rc == mod.EXIT_ERR and not writes and "--account <id>" in err
    for argv, existing, chosen, label, env in (
        (["same", "--account", "two", flag], {**slots, "same": "legacy"}, "two", "same", False),
        (["same", "--account", "fresh"], {**slots, "same": "legacy"}, "fresh", "same", True),
        (["--account", "same", flag], slots, "same", None, False),
        (["same", flag], {**slots, "same": "original"}, "same", "original", False),
        (["same", flag], {"one": "same"}, "one", "same", False),
        (["one", flag], slots, "one", "same", False),
    ):
        rc, out, _ = invoke(argv, existing, allow_env=env, error="HTTP 401" if env else "offline")
        assert rc == mod.EXIT_DONE and len(writes) == 1 and f"account={chosen}，" in out
        accounts = writes[0]["accounts"]
        assert writes[0]["defaultAccount"] == next(iter(existing))
        assert set(accounts) == set(existing) | {chosen} and accounts[chosen].get("label") == label
        assert accounts[chosen]["room_id"] == "new"
        for key in set(existing) - {chosen}:
            assert accounts[key]["room_id"] == "old" and accounts[key]["label"] == existing[key]


def test_r12_observation_order_and_retraction_at_either_finish(tmp_path, monkeypatch):
    """X and Y share only the on-disk task. Both orders must see the same result."""
    import itertools
    import threading
    from concurrent.futures import ThreadPoolExecutor

    x, y = (_load_dotctl("dotctl_r12_" + key) for key in ("x", "y"))
    for mod in (x, y):
        _isolate_dotctl(mod, tmp_path, monkeypatch)
    tid, marker, code = "TA00051", "DOT-DONE-TA00051-R1", "KD-11220051"
    header = "【任务 TA00051-R1 · Astra 1】\n"
    old, draft, revised = header + code + "\nold", header + "draft", header + code + "\nrevised"
    answer = dict(mid="x", time="2", self=False, text=old)
    finish_x, finish_y = x.finish_round, y.finish_round

    def seed(initial=()):
        _seed_task_round(x, tid, dict(
            n=1, driver="api", status="running", finished=False, sentinel=marker,
            astras=[dict(i=1, code=code, brief=str(tmp_path / "missing.md"))],
            messages=list(initial), checks={"1": bool(initial)}, api_mid_read_ns={"x": 5},
            api_window=dict(read_ns=5, window_incomplete=False, invalid_page=False, sentinel_seen=False),
        ))

    def state():
        return x.get_round(x.load_task(tid), 1)

    def install(mod, body, seq, *, gap=False, after=None, marked=True):
        def session(rnd, fn, tid, n, cache):
            cache["x"] = (body + ("\n" + marker if marked else "")).strip()
            if after:
                after()
            return [dict(answer, text=cache["x"])], dict(
                api_read_ns=seq, typing=False, anchor_slid=gap, window_incomplete=gap,
            )

        monkeypatch.setattr(mod, "_round_session", session)

    # X reads first. Y confirms the same body/time, then X commits while Y is
    # between progress and finish. The marker itself must not become a reply.
    for older, fresh in itertools.product(("", draft, revised), (old, revised)):
        seed([answer])
        paused, resume = threading.Event(), threading.Event()

        def pause():
            paused.set()
            assert resume.wait(5)

        def commit_y(*args, **kwargs):
            progress = state()
            assert not progress["finished"] and progress["api_mid_read_ns"]["x"] == 20
            assert progress["messages"] == [dict(answer, text=fresh)]
            resume.set()
            assert worker.result(timeout=5) == x.EXIT_DONE
            return finish_y(*args, **kwargs)

        install(x, older, 10, after=pause)
        install(y, fresh, 20)
        monkeypatch.setattr(y, "finish_round", commit_y)
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(x.cmd_wait, tid, 0, 60)
            try:
                assert paused.wait(5)
                assert y.cmd_wait(tid, 0, 60) == y.EXIT_DONE
            finally:
                resume.set()
        saved = state()
        assert saved["messages"] == [dict(answer, text=fresh)] and saved["api_mid_read_ns"]["x"] == 20
        assert saved["status"] == "done" and saved["checks"] == {"1": True}

    # X has already saved its coded body. Y clears it or removes its code.
    for body, gap, y_first in itertools.product(("", draft), (False, True), (False, True)):
        seed()
        install(x, old, 10)
        install(y, body, 20, gap=gap)
        monkeypatch.setattr(y, "finish_round", finish_y)

        def defer_x(*args, **kwargs):
            assert state()["messages"] == [answer] and not state()["finished"]
            commits = []

            def ahead(*a, **kw):
                commits.append(finish_x(*args, **kwargs))
                return finish_y(*a, **kw)

            if not y_first:
                monkeypatch.setattr(y, "finish_round", ahead)
            assert y.cmd_wait(tid, 0, 60) == y.EXIT_ERR
            return finish_x(*args, **kwargs) if y_first else commits[0]

        monkeypatch.setattr(x, "finish_round", defer_x)
        assert x.cmd_wait(tid, 0, 60) == x.EXIT_ERR
        saved = state()
        assert saved["finished"] and saved["status"] == "incomplete" and saved["checks"] == {"1": False}
        assert saved["messages"] == ([dict(answer, text=body)] if body else [])
        assert saved["api_mid_read_ns"]["x"] == saved["api_window"]["read_ns"] == 20

    # A corrected answer received before finish lifts the downgrade.
    seed([answer])
    install(y, draft, 20, marked=False)
    assert y.cmd_wait(tid, 0, 60) == y.EXIT_RUNNING
    install(y, revised, 30)
    assert y.cmd_wait(tid, 0, 60) == y.EXIT_DONE
    assert state()["messages"] == [dict(answer, text=revised)] and state()["checks"] == {"1": True}


def test_r12_local_table_refuses_bad_reads_and_preserves_extensions(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r12_store")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    path = tmp_path / "local-table.json"

    def save():
        return mod._save_local_api_auth_account("one", {"label": "new"}, auth_file=path)

    for raw in (b"{", b"\xff", b"[]", b"null", b"{}", b'{"version":2}', b'{"accounts":null}',
                b'{"accounts":[]}', b'{"accounts":{"other":false}}', b'{"accounts":{},"accounts":{}}'):
        path.write_bytes(raw)
        with pytest.raises(RuntimeError):
            save()
        assert path.read_bytes() == raw

    other = {"label": "old", "extension": {"unknown": [1, 2]}}
    table = {"version": 2, "defaultAccount": "other", "extra": {"enabled": True},
             "accounts": {"one": {"label": "old", "accountId": "fixture", "custom": 7}, "other": other}}
    raw = json.dumps(table).encode()
    path.write_bytes(raw)
    read = Path.read_text

    def fail(p, *a, **kw):
        if p == path:
            raise PermissionError("synthetic read failure")
        return read(p, *a, **kw)

    monkeypatch.setattr(Path, "read_text", fail)
    with pytest.raises(RuntimeError):
        save()
    assert path.read_bytes() == raw
    monkeypatch.setattr(Path, "read_text", read)
    assert save()["slot_id"] == "one"
    saved = json.loads(path.read_bytes())
    assert saved["extra"] == table["extra"] and saved["defaultAccount"] == "other"
    assert saved["accounts"]["other"] == other
    assert saved["accounts"]["one"]["custom"] == 7 and saved["accounts"]["one"]["label"] == "new"

    legacy = {"accountId": "fixture", "custom": 8}
    path.write_text(json.dumps(legacy), encoding="utf-8")
    save()
    assert json.loads(path.read_bytes())["accounts"]["default"] == legacy


def test_r12_local_table_serializes_threads_and_processes(tmp_path, monkeypatch):
    """Use metadata only. Child finishes naturally; no service, network or signals."""
    import multiprocessing
    import threading

    mod = _load_dotctl("dotctl_r12_writers")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    if mod.fcntl is None or "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("the independent flock probe and nested process worker require POSIX fork")
    ctx = multiprocessing.get_context("fork")
    write = mod._atomic_write_secret

    def delayed(path, text):
        # A second independent descriptor must still be excluded at replace.
        with path.with_name(path.name + ".lock").open("rb") as probe:
            with pytest.raises(BlockingIOError):
                mod.fcntl.flock(probe, mod.fcntl.LOCK_EX | mod.fcntl.LOCK_NB)
        if "right" not in json.loads(text)["accounts"]:
            ready.send(True)
            mod.time.sleep(0.1)
        write(path, text)

    monkeypatch.setattr(mod, "_atomic_write_secret", delayed)
    for kind in (threading.Thread, ctx.Process):
        path = tmp_path / kind.__name__ / "table.json"

        def update(slot):
            mod._save_local_api_auth_account(slot, {"label": slot}, auth_file=path)

        waiting, ready = ctx.Pipe(duplex=False)
        with waiting, ready:
            worker = kind(target=update, args=("left",))
            worker.start()
            try:
                assert waiting.poll(5) and waiting.recv()
                update("right")
            finally:
                worker.join()
        if kind is ctx.Process:
            assert worker.exitcode == 0
        saved = json.loads(path.read_bytes())
        assert saved["defaultAccount"] == "left"
        assert {k: v["label"] for k, v in saved["accounts"].items()} == {"left": "left", "right": "right"}


def test_r14_missing_mid_survives_failed_progress_and_other_reader_finish(tmp_path, monkeypatch):
    """Y sees only an end marker. It can finish before X retries a failed save."""
    x, y = (_load_dotctl("dotctl_r14_" + k) for k in ("x", "y"))
    tid, end, code = "TA00052", "DOT-DONE-TA00052-R1", "KD-11220052"
    old = dict(mid="x", text=code + " old", self=False, time="2")
    anchor = dict(id="a", role="user", content={"text": "request"}, created_at=1)
    for module, seq in ((x, 10), (y, 20)):
        _isolate_dotctl(module, tmp_path, monkeypatch)
        monkeypatch.setattr(module, "time_ns", lambda s=seq: s)

    def install(module, mid, body):
        driver = module.DotApiDriver(room_id="red", auth_file=tmp_path / "missing.json")
        item = dict(id=mid, role="assistant", content={"text": body}, created_at=3)
        monkeypatch.setattr(driver, "_api_request_sync", lambda *a: {"items": [item, anchor]})
        monkeypatch.setattr(module, "_round_session", lambda r, fn, *a: asyncio.run(fn(driver, *a)))

    def state():
        return x.get_round(x.load_task(tid), 1)

    original_save, finish = x.save_task, x.finish_round
    for body in ("", "draft", code + " revised"):
        _seed_task_round(x, tid, dict(
            n=1, driver="api", status="running", finished=False, sentinel=end, self_mid="a",
            room_id="red", astras=[dict(i=1, code=code, brief=str(tmp_path / "missing.md"))],
            messages=[old], checks={"1": True}, api_mid_read_ns={"x": 5},
        ))
        install(x, "x", (body + "\n" + end).strip())
        install(y, "end", end)
        expected = 0 if code in body else 1

        def fail_once(task):
            monkeypatch.setattr(x, "save_task", original_save)
            raise OSError("synthetic progress failure")

        def y_first(*a, **kw):
            assert state()["api_mid_read_ns"]["x"] == 5
            assert y.cmd_wait(tid, 0, 60) == expected
            current = state()
            assert current["api_mid_read_ns"] == {"x": 10, "end": 20}
            assert current["api_window"]["read_ns"] == 20 and "api_pending" not in current
            assert current["messages"] == ([dict(old, text=body, time="3")] if body else [])
            assert current["checks"] == {"1": expected == 0}
            return finish(*a, **kw)

        monkeypatch.setattr(x, "save_task", fail_once)
        monkeypatch.setattr(x, "finish_round", y_first)
        assert x.cmd_wait(tid, 0, 60) == expected
        assert state()["status"] == ("done" if not expected else "incomplete")


def test_r14_incomplete_recovery_and_consistent_gap_verdict(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r14_restore")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    tid, end, code = "TA00053", "DOT-DONE-TA00053-R1", "KD-11220053"
    draft = dict(mid="x", time="2", text="draft", self=False)
    reply = dict(draft, text=code + " restored")
    w = dict(read_ns=30, window_incomplete=True, sentinel_seen=True, invalid_page=False)
    for status in ("running", "incomplete", "abandoned"):
        for bad in (False, True):
            _seed_task_round(mod, tid, dict(
                n=1, driver="api", status=status, finished=status != "running", sentinel=end,
                messages=[draft], api_mid_read_ns={"x": 20}, api_window=dict(w, read_ns=20),
                api_reply_downgraded=True, checks={"1": False},
                astras=[dict(i=1, code=code, brief=str(tmp_path / "missing.md"))],
            ))
            task = mod.finish_round(tid, 1, "done", "end", [dict(reply, _read_ns=30)],
                                    baseline=[draft], api_window=dict(w, invalid_page=bad))
            saved = mod.get_round(task, 1)
            if status == "abandoned":
                assert saved["messages"] == [draft] and saved["status"] == "abandoned"
                continue
            assert saved["checks"] == {"1": True} and saved["messages"] == [reply]
            assert saved["status"] == ("incomplete" if bad else "done")
            assert not saved.get("api_reply_downgraded")
            assert mod.cmd_wait(tid, 0, 60) == int(bad)
            # A larger window is not a larger revision for every MID.
            updates = [dict(draft, _read_ns=30), dict(reply, mid="z", _read_ns=10)]
            task = mod.finish_round(tid, 1, "done", "end", updates, baseline=[reply],
                                    api_window=dict(w, read_ns=10))
            corrected = mod.get_round(task, 1)
            assert corrected["messages"] == [reply, dict(reply, mid="z")]
            assert corrected["api_mid_read_ns"] == {"x": 30, "z": 10}
            assert corrected["api_window"]["read_ns"] == 30 and mod.exit_for(corrected) == int(bad)

    # Y has observed x unchanged, but has not reached its progress lock.
    # An older draft from X must not replace that checkpointed observation.
    _seed_task_round(mod, tid, dict(
        n=1, driver="api", status="running", finished=False, self_mid="a", sentinel=end,
        messages=[reply], api_mid_read_ns={"x": 5}, api_window=dict(w, read_ns=5),
        room_id="red", checks={"1": True},
        astras=[dict(i=1, code=code, brief=str(tmp_path / "missing.md"))],
    ))
    driver = mod.DotApiDriver(room_id="red", auth_file=tmp_path / "missing.json")
    monkeypatch.setattr(mod, "time_ns", lambda: 20)
    monkeypatch.setattr(driver, "_api_request_sync", lambda *a: {"items": [
        dict(id="x", role="assistant", content={"text": reply["text"] + "\n" + end}, created_at=2),
        dict(id="a", role="user", content={"text": "request"}, created_at=1),
    ]})

    def resume_x(rnd, fn, *args):
        result = asyncio.run(fn(driver, *args))
        receipt = mod.get_round(mod.load_task(tid), 1)["api_pending"]["rows"]["x"]
        assert receipt == dict(reply, _read_ns=20)

        def older(rnd, fn, tid, n, cache):
            cache["x"] = "draft\n" + end
            return [dict(draft, text=cache["x"])], dict(typing=False, api_read_ns=10)

        monkeypatch.setattr(mod, "_round_session", older)
        assert mod.cmd_wait(tid, 0, 60) == mod.EXIT_DONE
        return result

    monkeypatch.setattr(mod, "_round_session", resume_x)
    assert mod.cmd_wait(tid, 0, 60) == mod.EXIT_DONE
    latest = mod.get_round(mod.load_task(tid), 1)
    assert latest["api_mid_read_ns"] == {"x": 20} and latest["messages"] == [reply]
    assert "api_pending" not in latest


def test_r14_strict_table_exact_numbers_and_nonfinite_refusal(tmp_path, monkeypatch):
    mod = _load_dotctl("dotctl_r14_json")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    path = tmp_path / "table.json"
    raw = '{"version":2,"accounts":{"A":{"values":[%s]},"B":{"label":"before"}}}'
    for value in ("NaN", "Infinity", "-Infinity"):
        original = (raw % ('{"private_marker":' + value + '}')).encode()
        path.write_bytes(original)
        with pytest.raises(RuntimeError):
            mod._save_local_api_auth_account("B", {"label": "after"}, path)
        assert path.read_bytes() == original
    values = ["1e400", "1e-400", "0.1234567890123456789", "-0", "-1.20E+005", "9" * 5000]
    path.write_text(raw % (",".join(values) + ',"1e400","NaN"'), encoding="utf-8")
    mod._save_local_api_auth_account("B", {"label": "after"}, path)
    content = path.read_bytes()

    def reject(_):
        raise AssertionError("not strict JSON")

    parsed = json.loads(content, parse_int=lambda s: (s,), parse_float=lambda s: (s,), parse_constant=reject)
    assert parsed["accounts"]["A"]["values"] == [(v,) for v in values] + ["1e400", "NaN"]
    assert parsed["accounts"]["B"]["label"] == "after"
    with pytest.raises(RuntimeError):
        mod._save_local_api_auth_account("B", {"metadata": [float("nan")]}, path)
    assert path.read_bytes() == content


class _R16Waiters:
    """Separate waiter modules share a task file, never an API connection."""
    tid = "TA00054"
    end = "DOT-DONE-TA00054-R1"
    code = "KD-11220054"
    answer = "【任务 TA00054-R1】" + code
    draft = "【任务 TA00054-R1】draft"
    saved = dict(mid="x", time="2", text=answer, self=False)

    def __init__(self, tmp_path, monkeypatch, *, initial=True, late=False):
        import itertools

        self.root, self.mp = tmp_path, monkeypatch
        self.x, self.y = (_load_dotctl("dotctl_r16_" + k) for k in ("x", "y"))
        for mod, seq in ((self.x, 10), (self.y, 20)):
            _isolate_dotctl(mod, tmp_path, monkeypatch)
            monkeypatch.setattr(mod, "time_ns", itertools.count(seq).__next__)
        now = self.x.time.time()
        _seed_task_round(self.x, self.tid, dict(
            n=1, driver="api", room_id="red", self_mid="a", sentinel=self.end,
            status="done" if late else "running", finished=late, finished_at=now if late else None,
            sent_at=now - 1, last_change_at=now, sentinel_seen=False,
            astras=[dict(i=1, code=self.code, brief=str(tmp_path / "missing.md"))],
            api_window=dict(read_ns=5, window_incomplete=False, invalid_page=False, sentinel_seen=False),
            api_mid_read_ns={"x": 5} if initial else {}, messages=[self.saved] if initial else [],
            checks={"1": initial},
        ))

    def state(self):
        r = self.x.get_round(self.x.load_task(self.tid), 1)
        assert self.x.code_checks(r, r["messages"]) == r["checks"]
        return r

    def page(self, mod, body=None, *, marked=False, gap=False, bad=False, before=None, stamp=2):
        items = []
        if body is not None:
            text = body + ("\n" + self.end if marked else "")
            items.append(dict(id="x", created_at=stamp, role="assistant", content={"text": text}))
        if bad:
            items.append(dict(id="bad", author=None, content=None))
        if not gap:
            items.append(dict(id="a", created_at=1, role="user", content={"text": "request"}))
        driver = mod.DotApiDriver(room_id="red", auth_file=self.root / "missing.json")
        self.mp.setattr(driver, "_api_request_sync", lambda *a: dict(items=items, has_more=gap))

        def session(rnd, fn, *args):
            if before:
                before()
            return asyncio.run(fn(driver, *args))

        self.mp.setattr(mod, "_round_session", session)


def test_r16_progress_recovers_checkpoint_without_seeing_mid(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    pair = _R16Waiters(tmp_path, monkeypatch, initial=False)
    pair.page(pair.x, pair.answer)
    pair.page(pair.y)  # only the sending anchor, no reply or marker
    attempts = []

    def fail(task):
        attempts.append(1)
        raise OSError("progress and timeout save both failed")

    monkeypatch.setattr(pair.x, "save_task", fail)
    assert pair.x.cmd_wait(pair.tid, 0, 60) == pair.x.EXIT_RUNNING
    pending = pair.state()
    assert len(attempts) == 2 and not pending["messages"]
    assert pending["api_pending"]["rows"]["x"] == dict(pair.saved, _read_ns=10)
    clock = [time.time()]
    monkeypatch.setattr(pair.y, "time", SimpleNamespace(
        time=lambda: clock[0], sleep=lambda dt: clock.__setitem__(0, clock[0] + dt),
        strftime=time.strftime, localtime=time.localtime,
    ))
    assert pair.y.cmd_wait(pair.tid, 72, 60) == pair.y.EXIT_DONE
    result = pair.state()
    assert result["status"] == "done" and result["api_mid_read_ns"] == {"x": 10}
    assert result["messages"] == [pair.saved] and "api_pending" not in result
    assert pair.answer in Path(pair.y.load_task(pair.tid)["doc"]).read_text()


def test_r16_same_time_restoration_after_another_waiter_removed_code(tmp_path, monkeypatch):
    for late, closed in ((False, False), (False, True), (True, False)):
        pair = _R16Waiters(tmp_path, monkeypatch, late=late)
        pair.page(pair.x, pair.draft, marked=closed)

        def commit_draft():
            assert pair.x.cmd_wait(pair.tid, 0, 60) == (1 if closed or late else 3)
            assert pair.state()["api_reply_downgraded"]

        pair.page(pair.y, pair.answer, marked=True, before=commit_draft)
        assert pair.y.cmd_wait(pair.tid, 0, 60) == pair.y.EXIT_DONE
        result = pair.state()
        assert result["api_mid_read_ns"] == {"x": 20} and result["messages"] == [pair.saved]
        assert result["checks"] == {"1": True} and not result.get("api_reply_downgraded")


def test_r16_clean_late_window_redecides_unchanged_complete_body(tmp_path, monkeypatch):
    for bad in (False, True):
        pair = _R16Waiters(tmp_path, monkeypatch, late=True)
        pair.page(pair.x, pair.answer if bad else None, marked=bad, bad=bad, gap=not bad)

        def close_incomplete():
            assert pair.x.cmd_wait(pair.tid, 0, 60) == pair.x.EXIT_ERR
            assert pair.state()["status"] == "incomplete" and pair.state()["checks"]["1"]

        pair.page(pair.y, pair.answer, marked=bad, before=close_incomplete)
        assert pair.y.cmd_wait(pair.tid, 0, 60) == pair.y.EXIT_DONE
        result = pair.state()
        assert result["status"] == "done" and result["messages"] == [pair.saved]
        assert result["api_window"] == dict(
            read_ns=20, window_incomplete=False, invalid_page=False, sentinel_seen=bad,
        )


def test_r16_clean_draft_and_marker_is_independent_of_finish_order(tmp_path, monkeypatch):
    for x_first in (True, False):
        pair = _R16Waiters(tmp_path, monkeypatch, initial=False)
        pair.page(pair.x, pair.draft, marked=True)
        pair.page(pair.y, pair.draft, marked=True)
        finish_x, finish_y = pair.x.finish_round, pair.y.finish_round

        def defer(*args, **kwargs):
            def both_ready(*a, **kw):
                current = pair.state()
                assert not current["finished"] and current["api_window"]["read_ns"] == 20
                if x_first:
                    finish_x(*args, **kwargs)
                return finish_y(*a, **kw)

            monkeypatch.setattr(pair.y, "finish_round", both_ready)
            assert pair.y.cmd_wait(pair.tid, 0, 60) == pair.y.EXIT_DONE
            return pair.x.load_task(pair.tid) if x_first else finish_x(*args, **kwargs)

        monkeypatch.setattr(pair.x, "finish_round", defer)
        assert pair.x.cmd_wait(pair.tid, 0, 60) == pair.x.EXIT_DONE
        result = pair.state()
        assert result["status"] == "done" and result["sentinel_seen"] and not result["checks"]["1"]


def test_r16_confirmed_gap_no_recheck_from_display_text(tmp_path, monkeypatch):
    pair = _R16Waiters(tmp_path, monkeypatch, initial=False)
    pair.page(pair.x, pair.answer, marked=True, gap=True)
    assert pair.x.cmd_wait(pair.tid, 0, 60) == pair.x.EXIT_DONE
    with pair.x.task_txn(pair.tid) as task:
        pair.x.get_round(task, 1)["status_text"] = "完成（全部核对码已收回）"
    saved = pair.state()
    assert saved["sentinel_seen"] and saved["checks"]["1"] and saved["api_window"]["window_incomplete"]

    def unexpected(*a, **kw):
        raise AssertionError("must not reread a confirmed completed round")

    monkeypatch.setattr(pair.y, "_round_session", unexpected)
    assert pair.y.cmd_wait(pair.tid, 0, 60) == pair.y.EXIT_DONE
    assert pair.state() == saved


def test_r18_same_mid_progress_overlap_and_failed_saves(tmp_path, monkeypatch):
    """A newer read may contain an older body, an edit, or a withdrawal."""
    import itertools

    cases = ((4, 3, "draft"), (4, 3, "coded"), (2, 2, "draft"), (2, 3, "draft"),
             (2, 2, "clear"), (2, 3, "coded"))
    for (first, second, kind), schedule in itertools.product(cases, ("serial", "overlap", "failed")):
        pair = _R16Waiters(tmp_path, monkeypatch, initial=False)
        body = {"draft": pair.draft, "coded": pair.answer + " other", "clear": ""}[kind]
        pair.page(pair.x, pair.answer, stamp=first)
        pair.page(pair.y, body, marked=True, stamp=second)
        expected = pair.answer if second < first else body
        expected_row = dict(pair.saved, time=str(max(first, second)), text=expected)
        complete = pair.code in expected
        rc = pair.x.EXIT_DONE if complete else pair.x.EXIT_ERR
        attempts = []

        def fail(task):
            attempts.append(1)
            raise OSError("synthetic progress and timeout failure")

        def yield_to_y(*args):
            page = read_x(*args)
            assert pair.state()["api_pending"]["rows"]["x"]["_read_ns"] == 10
            assert pair.y.cmd_wait(pair.tid, 0, 60) == rc
            return page

        if schedule == "failed":
            monkeypatch.setattr(pair.x, "save_task", fail)
        if schedule == "overlap":
            read_x = pair.x._round_session
            monkeypatch.setattr(pair.x, "_round_session", yield_to_y)
            assert pair.x.cmd_wait(pair.tid, 0, 60) == rc
        else:
            assert pair.x.cmd_wait(pair.tid, 0, 60) == pair.x.EXIT_RUNNING
            assert len(attempts) == (2 if schedule == "failed" else 0)
            assert pair.y.cmd_wait(pair.tid, 0, 60) == rc
        result = pair.state()
        assert result["messages"] == ([expected_row] if expected else [])
        assert result["api_mid_read_ns"] == {"x": 20} and "api_pending" not in result
        assert result["checks"]["1"] == complete and bool(result.get("api_reply_downgraded")) != complete
        assert result["status"] == ("done" if complete else "incomplete")
        doc = Path(pair.x.load_task(pair.tid)["doc"]).read_text()
        assert not expected or expected in doc


def test_r18_local_retry_preserves_intermediate_observations(tmp_path, monkeypatch):
    """No shared receipt survives here: the waiter must retain its own failed saves."""
    for restore in (False, True):
        pair = _R16Waiters(tmp_path, monkeypatch, initial=False)
        x = pair.x
        save_json, save_task = x.save_json, x.save_task
        replies = iter([(pair.answer, False), (pair.draft, False),
                        (pair.answer if restore else pair.draft, True)])
        failures = []

        def unavailable(*args):
            failures.append(1)
            raise OSError("synthetic write error")

        def poll(*args):
            body, end = next(replies)
            monkeypatch.setattr(x, "save_json", save_json if end else unavailable)
            monkeypatch.setattr(x, "save_task", save_task if end else unavailable)
            pair.page(x, body, marked=end)
            read = x._round_session
            monkeypatch.setattr(x, "_round_session", poll)
            return read(*args)

        monkeypatch.setattr(x, "_round_session", poll)
        assert x.cmd_wait(pair.tid, 10, 60, poll=0) == (0 if restore else 1)
        saved = pair.state()
        assert len(failures) == 4 and saved["checks"]["1"] == restore
        assert saved["status"] == ("done" if restore else "incomplete")
        assert saved["api_mid_read_ns"] == {"x": 12} and not saved.get("api_pending")


def test_r18_late_clean_marker_after_incomplete_in_both_orders(tmp_path, monkeypatch):
    import itertools

    for bad, x_first, brief in itertools.product((False, True), repeat=3):
        pair = _R16Waiters(tmp_path, monkeypatch, initial=False, late=True)
        with pair.x.task_txn(pair.tid) as task:
            r = pair.x.get_round(task, 1)
            r.update(status="quiet", messages=[dict(pair.saved, text=pair.draft)], api_mid_read_ns={"x": 5})
            if not brief:
                r.update(astras=[], checks=None)
        pair.page(pair.x, pair.draft, marked=True, bad=bad, gap=not bad)
        pair.page(pair.y, pair.draft, marked=True)
        first, second = (pair.x, pair.y) if x_first else (pair.y, pair.x)
        original = second._round_session

        def interleave(*args):
            # Both waiters loaded quiet before either committed its late result.
            result = original(*args)
            assert first.cmd_wait(pair.tid, 0, 60) == (1 if x_first else 0)
            return result

        monkeypatch.setattr(second, "_round_session", interleave)
        assert second.cmd_wait(pair.tid, 0, 60) == 0
        result = pair.state()
        assert result["status"] == "done" and result["sentinel_seen"]
        assert result["checks"] == ({"1": False} if brief else None)
        assert result["api_window"] == dict(read_ns=20, invalid_page=False,
                                            window_incomplete=False, sentinel_seen=True)


def test_r18_refusal_from_merged_evidence_in_both_orders(tmp_path, monkeypatch):
    import itertools

    no_start = "【任务 TA00054-R1】未能启动 Astra。"
    policy = "【任务 TA00054-R1】违反政策。"
    for x_first, (old, new, refusal) in itertools.product((True, False), (
        (no_start, no_start, "no_astra"), (policy, policy, "policy"),
        (no_start, _R16Waiters.answer, None), (_R16Waiters.draft, no_start, "no_astra"),
    )):
        pair = _R16Waiters(tmp_path, monkeypatch, initial=False)
        pair.page(pair.x, old, marked=True)
        pair.page(pair.y, new, marked=True)
        fx, fy = pair.x.finish_round, pair.y.finish_round
        rc = pair.x.EXIT_REFUSED if refusal else pair.x.EXIT_DONE

        def pause_x(*a, **kw):
            def both_ready(*b, **opts):
                saved = pair.state()
                assert saved["api_window"]["read_ns"] == 20 and not saved["finished"]
                if x_first:
                    fx(*a, **kw)
                return fy(*b, **opts)

            monkeypatch.setattr(pair.y, "finish_round", both_ready)
            assert pair.y.cmd_wait(pair.tid, 0, 60) == rc
            return pair.x.load_task(pair.tid) if x_first else fx(*a, **kw)

        monkeypatch.setattr(pair.x, "finish_round", pause_x)
        assert pair.x.cmd_wait(pair.tid, 0, 60) == rc
        saved = pair.state()
        assert saved["status"] == ("refused" if refusal else "done") and saved["refusal"] == refusal
        assert pair.x._window_result(saved) == (saved["status"], saved["status_text"], refusal)
        assert pair.x.exit_for(saved) == rc and saved["sentinel_seen"]


def test_r20_marker_keeps_mid_watermark(tmp_path, monkeypatch):
    for stamp in (3, 4, 5):
        p = _R16Waiters(tmp_path, monkeypatch)
        p.page(p.x, "", marked=True, stamp=4)

        def withdraw():
            assert p.x.cmd_wait(p.tid, 0, 60) == 1
            saved = p.state()
            assert saved["messages"] == [] and saved["api_mid_state"]["x"]["max_ts"] == "4"
            assert saved["api_mid_state"]["x"]["downgraded"]

        p.page(p.y, p.answer, marked=True, stamp=stamp, before=withdraw)
        assert p.y.cmd_wait(p.tid, 0, 60) == int(stamp < 4)
        saved = p.state()
        assert saved["messages"] == ([] if stamp < 4 else [dict(p.saved, time=str(stamp))])
        assert saved["api_mid_read_ns"]["x"] == 20
        assert bool(saved.get("api_reply_downgraded")) == (stamp < 4)


def test_r20_failed_checkpoint_and_progress(tmp_path, monkeypatch):
    """An independent waiter must see the early read before its owner retries."""
    import contextlib

    for stamp in (2, 4):
        p = _R16Waiters(tmp_path, monkeypatch, initial=False)
        p.page(p.x, p.answer, stamp=stamp)
        p.page(p.y, p.draft, stamp=3, marked=True)
        save, lock = p.x.save_json, p.x.records_lock
        failed, entered = [], []

        def fail_twice(path, obj):
            if path == p.x.task_path(p.tid) and len(failed) < 2:
                failed.append(bool(obj["rounds"][0].get("api_pending")))
                raise OSError("synthetic task write failure")
            return save(path, obj)

        @contextlib.contextmanager
        def retry():
            entered.append(True)
            if len(entered) == 3:
                state = p.state()
                assert failed == [True, False] and not state.get("api_pending") and not state["messages"]
                receipt, = p.x._receipts(p.tid, state)
                if os.name == "posix":
                    assert receipt.stat().st_mode & 0o077 == 0
                assert not p.x._receipts(p.tid, dict(state, n=2))
                assert p.y.cmd_wait(p.tid, 0, 60) == int(stamp == 2)
                assert not receipt.exists()
            with lock():
                yield

        monkeypatch.setattr(p.x, "save_json", fail_twice)
        monkeypatch.setattr(p.x, "records_lock", retry)
        assert p.x.cmd_wait(p.tid, 0, 60) == int(stamp == 2)
        state = p.state()
        assert len(entered) >= 3 and state["api_mid_read_ns"] == {"x": 20}
        assert state["messages"][0]["text"] == (p.answer if stamp == 4 else p.draft)
        assert state["status"] == ("done" if stamp == 4 else "incomplete")


def _r20_late_pair(tmp_path, monkeypatch, older, newer, x_first):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False, late=True)
    with p.x.task_txn(p.tid) as task:
        p.x.get_round(task, 1).update(
            status="quiet", messages=[dict(p.saved, text=p.draft)], api_mid_read_ns={"x": 5})
    for mod, packet in ((p.x, older), (p.y, newer)):
        args = packet.copy()
        if args.pop("concurrent", False):
            monkeypatch.setattr(mod, "other_rounds", lambda *a, **kw: [("other", 1)])
        p.page(mod, **args)
    first, second = (p.x, p.y) if x_first else (p.y, p.x)
    session = second._round_session
    results = {}

    def overlap(*args):
        observation = session(*args)
        assert p.state()["status"] == "quiet"
        assert len(p.x._receipts(p.tid, p.state())) == 1
        results[first] = first.cmd_wait(p.tid, 0, 60)
        return observation

    monkeypatch.setattr(second, "_round_session", overlap)
    results[second] = second.cmd_wait(p.tid, 0, 60)
    s = p.state()
    assert not p.x._receipts(p.tid, s) and not s.get("api_pending")
    assert s["api_window"]["read_ns"] == s["api_mid_read_ns"]["x"] == 20
    assert s["sentinel_seen"] == s["api_window"]["sentinel_seen"]
    assert p.x._window_result(s) == (s["status"], s["status_text"], s["refusal"])
    assert results[p.y] == p.x.exit_for(s)
    return s


def test_r20_overlapping_late_edits(tmp_path, monkeypatch):
    for first, second in ((2, 2), (2, 3), (4, 3)):
        for x_first in (True, False):
            s = _r20_late_pair(
                tmp_path, monkeypatch, dict(body=_R16Waiters.answer, marked=True, stamp=first),
                dict(body=_R16Waiters.draft, marked=True, stamp=second), x_first)
            assert s["status"] == ("done" if first > second else "incomplete")
            assert s["messages"][0]["time"] == str(max(first, second))
            assert s["checks"]["1"] == (first > second)


def test_r20_withdrawal_is_per_mid(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    second_code = "KD-11220055"
    with p.x.task_txn(p.tid) as task:
        p.x.get_round(task, 1)["astras"].append(dict(i=2, code=second_code, brief=str(tmp_path / "second.md")))
    for seq, x, z in ((10, p.draft, second_code), (20, p.draft, "draft"), (30, p.answer, second_code)):
        rows = [dict(p.saved, text=x, time="4" if seq < 30 else "3", _read_ns=seq),
                dict(p.saved, mid="z", text=z, time=str(1 + seq // 10), _read_ns=seq)]
        page = dict(read_ns=seq, window_incomplete=False, invalid_page=False, sentinel_seen=seq == 30)
        p.x.finish_round(p.tid, 1, "done", "", rows, api_window=page)
        r = p.state()
        assert not r["api_mid_state"]["x"]["downgraded"]
        assert r["api_mid_state"]["z"]["downgraded"] == (seq == 20)
        assert bool(r.get("api_reply_downgraded")) == (seq == 20)
    assert r["status"] == "done" and r["checks"] == {"1": True, "2": True}
    assert r["messages"][0] == dict(p.saved, time="3")


def test_r20_late_clean_without_marker(tmp_path, monkeypatch):
    for prior in (dict(gap=True), dict(bad=True), {}):
        for x_first in (True, False):
            s = _r20_late_pair(
                tmp_path, monkeypatch, dict(body=_R16Waiters.draft, marked=True, **prior),
                dict(body=_R16Waiters.draft), x_first)
            assert s["status"] == "quiet" and not s["sentinel_seen"]


def test_r20_late_deferral_context(tmp_path, monkeypatch):
    body = "【任务 TA00054-R1】未能启动 Astra，稍后再试。"
    for concurrent in (True, False):
        for x_first in (True, False):
            s = _r20_late_pair(
                tmp_path, monkeypatch, dict(body=body, marked=True, concurrent=not concurrent),
                dict(body=body, marked=True, concurrent=concurrent), x_first)
            assert s["status"] == ("done" if concurrent else "refused")
            assert s["refusal"] == (None if concurrent else "no_astra")


def test_r20_unpublished_read_replay_permutations(tmp_path, monkeypatch):
    """No surviving checkpoint: send each edit directly to the locked finish path."""
    import itertools

    base = _R16Waiters
    for edits, expected in (
        ([(2, base.answer), (4, ""), (3, base.answer)], ""),
        ([(2, base.answer), (4, base.draft), (3, base.answer)], base.draft),
        ([(4, base.draft), (3, base.answer), (3, base.draft)], base.draft),
        ([(4, base.answer), (3, base.draft), (3, "")], base.answer),
    ):
        for order in itertools.permutations(range(3)):
            p = base(tmp_path, monkeypatch, initial=False)
            for pos in (*order, *reversed(order)):
                seq = (pos + 1) * 10
                stamp, body = edits[pos]
                page = dict(read_ns=seq, window_incomplete=False, invalid_page=False, sentinel_seen=seq == 30)
                row = dict(p.saved, text=body, time=str(stamp), _read_ns=seq)
                p.x.finish_round(p.tid, 1, "done", "", [row], api_window=page)
            s = p.state()
            assert [m["text"] for m in s["messages"]] == ([expected] if expected else [])
            assert s["api_window"]["read_ns"] == s["api_mid_read_ns"]["x"] == 30
            assert s["status"] == ("done" if expected == base.answer else "incomplete")
            assert bool(s.get("api_reply_downgraded")) == (expected != base.answer)


def _r22_window(seq):
    return dict(read_ns=seq, sentinel_seen=True, invalid_page=False, window_incomplete=False)


def _r22_unavailable(*args, **kwargs):
    raise OSError("synthetic write failure")


def test_r22_empty_page_cannot_lose_published_answer(tmp_path, monkeypatch):
    for fail_checkpoint in (False, True):
        p = _R16Waiters(tmp_path, monkeypatch, initial=False)
        with p.x.task_txn(p.tid) as task:
            p.x.get_round(task, 1).pop("api_window")
        p.page(p.x, p.answer, marked=True)
        if fail_checkpoint:
            monkeypatch.setattr(p.x, "save_json", _r22_unavailable)
        monkeypatch.setattr(p.y, "_round_session", lambda *a: (None, {"api_read_ns": 20}))
        read = p.x._round_session

        def empty_commits_first(*args):
            result = read(*args)
            assert bool(p.x._receipts(p.tid, p.state())) == fail_checkpoint
            assert p.y.cmd_wait(p.tid, 0, 60) == 0
            assert p.state()["status"] == "done"
            return result

        monkeypatch.setattr(p.x, "_round_session", empty_commits_first)
        assert p.x.cmd_wait(p.tid, 0, 60) == 0
        assert p.y.cmd_wait(p.tid, 0, 60) == 0 and not p.x._receipts(p.tid, p.state())
        assert p.state()["api_window"]["read_ns"] == 10

    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    with p.x.task_txn(p.tid) as task:
        p.x.get_round(task, 1).pop("api_window")
    monkeypatch.setattr(p.y, "_round_session", lambda *a: (None, {"api_read_ns": 20}))
    assert p.y.cmd_wait(p.tid, 0, 60) == 1 and p.state()["status"] == "lost"
    p.x._publish_receipt(p.tid, p.state(), _r22_window(10), [dict(p.saved, _read_ns=10)])
    monkeypatch.setattr(p.y, "_round_session", lambda *a: pytest.fail("unexpected GET"))
    assert p.y.cmd_wait(p.tid, 0, 60) == 0 and p.state()["status"] == "done"


def test_r22_legacy_withdrawal_protects_every_visible_uncoded_mid(tmp_path, monkeypatch):
    for second_code in (False, True):
        for stamp in (3, 4, 5):
            p = _R16Waiters(tmp_path, monkeypatch, late=True)
            with p.x.task_txn(p.tid) as task:
                r = p.x.get_round(task, 1)
                r.update(status="incomplete", api_reply_downgraded=True,
                         messages=[dict(p.saved, text=p.draft, time="4")], api_mid_read_ns={"x": 7, "z": 7})
                if second_code:
                    r["astras"].append(dict(i=2, code="KD-11220055", brief=str(tmp_path / "missing.md")))
                    r["messages"].append(dict(p.saved, mid="z", text="KD-11220055"))
                r["checks"] = p.x.code_checks(r, r["messages"])
            p.page(p.y, p.answer, marked=True, stamp=stamp)
            assert p.y.cmd_wait(p.tid, 0, 60) == int(stamp < 4)
            r = p.state()
            assert r["messages"][0]["text"] == (p.draft if stamp < 4 else p.answer)
            assert r["messages"][0]["time"] == str(max(4, stamp))
            assert bool(r.get("api_reply_downgraded")) == (stamp < 4)


def test_r22_orphaned_withdrawal_recovered_on_timeout_and_empty(tmp_path, monkeypatch):
    for backup in (False, True):
        for timeout in (False, True):
            p = _R16Waiters(tmp_path, monkeypatch, late=True)
            p.page(p.y, p.draft, stamp=3, marked=True)
            if backup:
                monkeypatch.setattr(p.y, "_atomic_write_secret", _r22_unavailable)
            monkeypatch.setattr(p.y, "save_task", _r22_unavailable)
            with pytest.raises(OSError):
                p.y.cmd_wait(p.tid, 0, 60)
            assert bool(p.state().get("api_receipt_backup")) == backup

            def retry(*args):
                if timeout:
                    raise TimeoutError("synthetic timeout")
                return None, {"api_read_ns": 30}

            monkeypatch.setattr(p.x, "_round_session", retry)
            assert p.x.cmd_wait(p.tid, 0, 60) == 1
            r = p.state()
            assert r["status"] == "incomplete" and r["messages"][0]["text"] == p.draft
            assert r["api_window"]["read_ns"] == 20
            assert not r.get("api_receipt_backup") and not p.x._receipts(p.tid, r)


def test_r22_failed_receipt_is_shared_before_session_returns(tmp_path, monkeypatch):
    for stamp in (2, 4):
        p = _R16Waiters(tmp_path, monkeypatch, initial=False, late=True)
        with p.x.task_txn(p.tid) as task:
            p.x.get_round(task, 1).update(status="quiet", messages=[dict(p.saved, text=p.draft)])
        p.page(p.x, p.answer, marked=True, stamp=stamp)
        p.page(p.y, p.draft, marked=True, stamp=3)
        monkeypatch.setattr(p.x, "_atomic_write_secret", _r22_unavailable)
        read = p.x._round_session

        def first(*args):
            result = read(*args)
            assert p.state().get("api_receipt_backup")
            assert p.y.cmd_wait(p.tid, 0, 60) == int(stamp == 2)
            assert p.state()["messages"][0]["text"] == (p.draft if stamp == 2 else p.answer)
            assert not p.state().get("api_receipt_backup")
            return result

        monkeypatch.setattr(p.x, "_round_session", first)
        assert p.x.cmd_wait(p.tid, 0, 60) == int(stamp == 2)


def test_r22_bad_receipts_isolated_and_future_files_not_opened(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    w = _r22_window(20)
    for damage in ("[", "[]", "null", "[{},{}]", json.dumps([dict(w, read_ns=99), []]),
                   json.dumps([dict(w, sentinel_seen=1), []]), json.dumps([w, [None]]),
                   json.dumps([w, [dict(p.saved, _read_ns=21)]]),
                   json.dumps([w, [dict(p.saved, mid=[], _read_ns=20)]])):
        old = set(p.x._receipts(p.tid, p.state()))
        p.x._publish_receipt(p.tid, p.state(), w, [])
        path, = set(p.x._receipts(p.tid, p.state())) - old
        path.write_text(damage, encoding="utf-8")
    p.page(p.x, p.answer, marked=True)
    monkeypatch.setattr(p.x, "_read_receipt", lambda *a: pytest.fail("opened future page"))
    assert p.x.cmd_wait(p.tid, 0, 60) == 0
    p.y._publish_receipt(p.tid, p.state(), _r22_window(25), [dict(p.saved, text=p.draft, time="4", _read_ns=25)])
    for _ in range(2):
        assert p.y.cmd_wait(p.tid, 0, 60) == 1 and p.state()["status"] == "incomplete"
        assert p.state()["api_window"]["read_ns"] == 25
        assert not any("-25-" in f.name for f in p.y._receipts(p.tid, p.state()))


def test_r22_active_future_page_not_adopted_by_zero_get_wait(tmp_path, monkeypatch):
    for backup in (False, True):
        p = _R16Waiters(tmp_path, monkeypatch, late=True)
        p.page(p.x, p.answer, marked=True)
        p.page(p.y, p.draft, marked=True, stamp=3)
        if backup:
            monkeypatch.setattr(p.y, "_atomic_write_secret", _r22_unavailable)
        commit = p.y._commit_late_api

        def paused(*args, **kw):
            assert p.x.cmd_wait(p.tid, 0, 60) == 0
            before = p.state()
            assert before["status"] == "done" and before["api_window"]["read_ns"] == 10
            monkeypatch.setattr(p.x, "_round_session", lambda *a: pytest.fail("unexpected GET"))
            assert p.x.cmd_wait(p.tid, 0, 60) == 0 and p.state() == before
            assert len(p.x._receipts(p.tid, p.state())) == int(not backup)
            assert bool(p.state().get("api_receipt_backup")) == backup
            return commit(*args, **kw)

        monkeypatch.setattr(p.y, "_commit_late_api", paused)
        assert p.y.cmd_wait(p.tid, 0, 60) == 1
        r = p.state()
        assert r["status"] == "incomplete" and r["api_window"]["read_ns"] == 20
        assert not r.get("api_receipt_backup") and not p.y._receipts(p.tid, r)
        assert not list(p.y.TASKS.glob("*.lease"))


def test_r22_corrected_draft_never_returns_in_any_commit_order(tmp_path, monkeypatch):
    import itertools

    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    for fourth, repeated in itertools.product(("", p.draft + " edited"), (False, True)):
        edits = [(5, p.draft), (2, "")]
        if repeated:
            edits.append((5, p.draft))
        edits.extend([(3, p.answer), (4, fourth)])
        for order in itertools.permutations(range(len(edits))):
            r = p.state()
            for pos in order:
                stamp, text = edits[pos]
                row = dict(p.saved, time=str(stamp), text=text, _read_ns=(pos + 1) * 10)
                r["messages"] = p.x._merge_round_messages(r, [row], [])
            assert r["messages"] == ([dict(p.saved, time="4", text=fourth)] if fourth else [])
            assert r["api_mid_state"]["x"]["correction_ns"] == (40 if repeated else 30)
            assert r["api_reply_downgraded"]


def test_r22_release_retries_cleanup_without_reopening(tmp_path, monkeypatch):
    for all_rounds in (False, True):
        p = _R16Waiters(tmp_path, monkeypatch, initial=False)
        p.x.add_active(p.tid, 1, p.state())
        p.x._publish_receipt(p.tid, p.state(), _r22_window(10), [dict(p.saved, _read_ns=10)])
        path, = p.x._receipts(p.tid, p.state())
        unlink = Path.unlink
        failed = []

        def once(target, *args, **kwargs):
            if path == target and not failed:
                failed.append(True)
                raise OSError("synthetic interruption")
            return unlink(target, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", once)
        assert p.x.cmd_release(p.tid, release_all=all_rounds) == 0 and path.exists()
        monkeypatch.setattr(Path, "unlink", unlink)
        before = p.state()
        assert p.x.cmd_release(p.tid, release_all=all_rounds) == 0 and not path.exists()
        assert p.y.cmd_wait(p.tid, 0, 60) == 1
        assert before["status"] == "abandoned" and before == p.state()


def test_r22_lock_backend_without_fcntl(tmp_path, monkeypatch):
    import errno
    from types import SimpleNamespace

    mod = _load_dotctl("dotctl_portable_lock")
    _isolate_dotctl(mod, tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "fcntl", None)
    events = []

    def locking(fd, op, count):
        assert count == 1
        if op == 1 and events:
            raise OSError(errno.EACCES, "held")
        events.append(op)

    monkeypatch.setattr(mod, "msvcrt", SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking))
    with mod.records_lock():
        with pytest.raises(mod.Busy):
            with mod.file_lock(mod.TASK_LOCK, 0, "held"):
                raise AssertionError("entered a locked section")
    assert events == [1, 2]
    monkeypatch.setattr(mod, "msvcrt", None)
    with pytest.raises(RuntimeError):
        with mod.records_lock():
            raise AssertionError("unsynchronized fallback")


def _r24_finished(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, late=True)
    p.x.finish_round(p.tid, 1, "done", "", [], api_window=_r22_window(10))
    assert p.state()["sentinel_seen"]
    monkeypatch.setattr(p.x, "_round_session", lambda *a: pytest.fail("unexpected GET"))
    return p


def _r24_publish(p, seq, *, backup=False, leases=None, rows=None):
    with p.mp.context() as mp:
        if backup:
            mp.setattr(p.y, "_atomic_write_secret", _r22_unavailable)
        if rows is None:
            rows = [dict(p.saved, text=p.draft, time="4", _read_ns=seq)]
        p.y._publish_receipt(p.tid, p.state(), _r22_window(seq), rows, leases=leases)


def test_r24_recover_stops_at_first_live_group_before_later_orphan(tmp_path, monkeypatch):
    import contextlib
    import itertools

    for active, orphan in itertools.product((False, True), repeat=2):
        p = _r24_finished(tmp_path, monkeypatch)
        with contextlib.ExitStack() as leases:
            _r24_publish(p, 20, backup=active, leases=leases)
            # Deliberately sorts before 20 as text.
            _r24_publish(p, 100, backup=orphan, rows=[dict(p.saved, time="3", _read_ns=100)])
            before = p.state()
            files = set(p.x._receipts(p.tid, before))
            for _ in range(3):
                assert p.x.cmd_wait(p.tid, 0, 60) == 0 and p.state() == before
                assert set(p.x._receipts(p.tid, p.state())) == files
        for _ in range(2):
            assert p.x.cmd_wait(p.tid, 0, 60) == 1
            assert p.state()["api_window"]["read_ns"] == 100
            assert p.state()["messages"][0]["text"] == p.draft
            assert not p.x._receipts(p.tid, p.state()) and not p.state().get("api_receipt_backup")


def test_r24_running_empty_poll_reloads_finished_snapshot(tmp_path, monkeypatch):
    for backup in (False, True):
        p = _R16Waiters(tmp_path, monkeypatch)

        def close_then_empty(*args):
            p.y.finish_round(p.tid, 1, "done", "", [], api_window=_r22_window(10))
            _r24_publish(p, 20, backup=backup)
            return None, {"api_read_ns": 30}

        monkeypatch.setattr(p.x, "_round_session", close_then_empty)
        assert p.x.cmd_wait(p.tid, 0, 60) == 1
        assert p.state()["status"] == "incomplete" and p.state()["api_window"]["read_ns"] == 20
        monkeypatch.setattr(p.x, "_round_session", lambda *a: pytest.fail("unexpected GET"))
        assert p.x.cmd_wait(p.tid, 0, 60) == 1


def test_r24_receipt_io_retries_or_fails_closed(tmp_path, monkeypatch):
    for fault in ("open", "scan", "probe", "metadata"):
        for failures in (1, 2):
            p = _r24_finished(tmp_path, monkeypatch)
            _r24_publish(p, 20)
            pending, = p.x._receipts(p.tid, p.state())
            lease = pending.with_suffix(".lease")
            lease.touch()
            obj, attr, target = {"open": (os, "open", pending), "scan": (os, "scandir", p.x.TASKS),
                                 "probe": (Path, "open", lease), "metadata": (Path, "lstat", pending)}[fault]
            original = getattr(obj, attr)
            attempts = []

            def unavailable(path, *args, **kwargs):
                if path == target and len(attempts) < failures:
                    attempts.append(True)
                    if fault == "metadata":
                        raise FileNotFoundError("transient stat failure")
                    raise OSError("temporary read error")
                return original(path, *args, **kwargs)

            with monkeypatch.context() as mp:
                mp.setattr(obj, attr, unavailable)
                assert p.x.cmd_wait(p.tid, 0, 60) == 1
            assert len(attempts) == failures
            if failures == 2:
                assert pending.is_file() and p.state()["api_window"]["read_ns"] == 10
            else:
                assert not pending.exists() and p.state()["status"] == "incomplete"
            assert p.x.cmd_wait(p.tid, 0, 60) == 1 and p.state()["api_window"]["read_ns"] == 20


def test_r24_invalid_backup_never_shadows_independent_receipt(tmp_path, monkeypatch):
    for value in (1, [None], ["bad"], {"invalid": None}, None):
        p = _r24_finished(tmp_path, monkeypatch)
        _r24_publish(p, 20)
        pending, = p.x._receipts(p.tid, p.state())
        with p.x.task_txn(p.tid) as task:
            p.x.get_round(task, 1)["api_receipt_backup"] = value if value is not None else {pending.name: "bad"}
        assert p.x.cmd_wait(p.tid, 0, 60) == 1 and p.state()["status"] == "incomplete"
        assert not pending.exists() and "api_receipt_backup" not in p.state()
    p = _r24_finished(tmp_path, monkeypatch)
    with p.x.task_txn(p.tid) as task:
        p.x.get_round(task, 1)["api_receipt_backup"] = ["bad"]
    _r24_publish(p, 20, backup=True)
    assert p.x.cmd_wait(p.tid, 0, 60) == 1 and p.state()["status"] == "incomplete"


def test_r24_conflicting_observations_are_not_histories(tmp_path, monkeypatch):
    for variant in ("coded_first", "draft_first", "history"):
        p = _r24_finished(tmp_path, monkeypatch)
        _r24_publish(p, 20)
        code = dict(p.saved, time="5", _read_ns=30)
        draft = dict(code, text=p.draft)
        rows = {"coded_first": [code, draft], "draft_first": [draft, code],
                "history": [code, dict(draft, time="4", _read_ns=20), dict(code)]}[variant]
        if variant != "history":
            with pytest.raises(p.x._ReceiptError):
                p.x._merge_round_messages(p.state(), rows, [])
        _r24_publish(p, 30, rows=rows)
        for _ in range(2):
            valid = variant == "history"
            assert p.x.cmd_wait(p.tid, 0, 60) == int(not valid)
            assert p.state()["api_window"]["read_ns"] == (30 if valid else 20)
            assert p.state()["checks"] == {"1": valid}


def test_r24_verified_legacy_rows_survive_empty_poll_but_absence_still_lost(tmp_path, monkeypatch):
    for confirmed in (False, True):
        p = _R16Waiters(tmp_path, monkeypatch, initial=confirmed)
        with p.x.task_txn(p.tid) as task:
            r = p.x.get_round(task, 1)
            r.pop("api_window")
            r["sent_at"] -= 300
        monkeypatch.setattr(p.x, "_round_session", lambda *a: (None, {"api_read_ns": 20}))
        for _ in range(2):
            assert p.x.cmd_wait(p.tid, 0, 60) == int(not confirmed)
            assert p.state()["status"] == ("done" if confirmed else "lost")
            if confirmed:
                assert p.state()["api_window"] == dict(_r22_window(5), sentinel_seen=False)


def test_r24_first_effective_correction_and_late_replay(tmp_path, monkeypatch):
    import copy
    import itertools

    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    fresh = p.state()
    edits = [(6, p.draft), (3, ""), (2, p.answer + " stale"), (6, p.draft),
             (4, p.answer), (5, p.draft + " new")]
    for count in (5, 6):
        for order in itertools.permutations(range(count)):
            r = copy.deepcopy(fresh)
            for pos in (*order, *reversed(order)):
                stamp, text = edits[pos]
                row = dict(p.saved, time=str(stamp), text=text, _read_ns=10 * (pos + 1))
                r["messages"] = p.x._merge_round_messages(r, [row], [])
            state = r["api_mid_state"]["x"]
            assert state["correction_ns"] == 50 and state["winner_ns"] == 10 * count
            assert r["messages"][0]["text"] == edits[count - 1][1]
            assert bool(r.get("api_reply_downgraded")) == (count == 6)

    r = copy.deepcopy(fresh)
    for i in range(100):
        row = dict(p.saved, time=str(100 - i), text=p.answer if not i else p.draft, _read_ns=i + 1)
        r["messages"] = p.x._merge_round_messages(r, [row], [])
    assert not r["api_mid_state"]["x"].get("frontier")


def test_r24_implicit_release_retries_only_in_scope(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch)
    x = p.x
    for name, value in dict(BROWSER="api", ACCOUNT_ID="offline", ROOM_ID="red", ROOM_EXPLICIT=True).items():
        monkeypatch.setattr(x, name, value)
    with x.task_txn(p.tid) as task:
        x.get_round(task, 1).update(account_id="offline", room_explicit=True)
    x.add_active(p.tid, 1, p.state())
    _r24_publish(p, 20)
    pending, = x._receipts(p.tid, p.state())
    unlink = Path.unlink

    def refuse(target, *args, **kwargs):
        if target == pending:
            raise PermissionError("synthetic interruption")
        return unlink(target, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", refuse)
        assert x.cmd_release(None) == 0 and pending.exists()
    assert p.state()["status"] == "abandoned"
    for account, room in (("offline", "blue"), ("other", "red")):
        monkeypatch.setattr(x, "ACCOUNT_ID", account)
        monkeypatch.setattr(x, "ROOM_ID", room)
        assert x.cmd_release(None) == 0 and pending.exists()
    monkeypatch.setattr(x, "ACCOUNT_ID", "offline")
    assert x.cmd_release(None) == 0 and not pending.exists()
    assert p.state()["status"] == "abandoned"


def test_r24_unpaired_lease_cleanup_needs_positive_idle_probe(tmp_path, monkeypatch):
    p = _r24_finished(tmp_path, monkeypatch)
    pending = p.x.TASKS / (p.x._receipt_prefix(p.tid, p.state()) + "20-" + "f" * 32 + ".pending")
    lease = pending.with_suffix(".lease")
    with p.y._receipt_lease(pending):
        assert p.x.cmd_wait(p.tid, 0, 60) == 0 and lease.exists()
    lease.touch()
    assert p.x.cmd_wait(p.tid, 0, 60) == 0 and not lease.exists()


def test_r24_backup_task_file_not_world_readable(tmp_path, monkeypatch):
    old = os.umask(0o022)
    try:
        p = _r24_finished(tmp_path, monkeypatch)
        _r24_publish(p, 20, backup=True)
        path = p.x.task_path(p.tid)
        assert p.state().get("api_receipt_backup")
        if os.name == "posix":
            assert path.stat().st_mode & 0o777 == 0o600
        assert p.x.cmd_wait(p.tid, 0, 60) == 1 and not p.state().get("api_receipt_backup")
        if os.name == "posix":
            assert path.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(old)


def test_r26_lease_metadata_misses_are_not_owner_exit(tmp_path, monkeypatch):
    import contextlib
    import itertools

    for backup, restore in itertools.product((False, True), repeat=2):
        p = _r24_finished(tmp_path, monkeypatch)
        if restore:
            p.x.finish_round(p.tid, 1, "done", "", [dict(p.saved, text=p.draft, time="3", _read_ns=12)],
                             api_window=_r22_window(12))
        with contextlib.ExitStack() as leases:
            body = p.answer if restore else p.draft
            _r24_publish(p, 20, backup=backup, leases=leases, rows=[dict(p.saved, text=body, time="4", _read_ns=20)])
            lease, = p.x.TASKS.glob("*.lease")
            _r24_publish(p, 30, backup=not backup, rows=[dict(p.saved, time="3", _read_ns=30)])
            before = p.state()
            files = set(p.x._receipts(p.tid, before))
            original = Path.lstat
            faults = []

            def missing(path, *args, **kwargs):
                if path == lease:
                    faults.append(1)
                    raise FileNotFoundError("transient metadata miss")
                return original(path, *args, **kwargs)

            with monkeypatch.context() as mp:
                mp.setattr(Path, "lstat", missing)
                for _ in range(2):
                    assert p.x.cmd_wait(p.tid, 0, 60) == int(restore)
                    assert p.state() == before and set(p.x._receipts(p.tid, before)) == files
            assert len(faults) >= 2 and p.x._receipt_live(lease.with_suffix(".pending"))
        assert p.x.cmd_wait(p.tid, 0, 60) == int(not restore)
        assert p.state()["api_window"]["read_ns"] == 30
        assert p.state()["checks"] == {"1": restore}


def test_r26_running_anchored_page_drains_only_orphan_prefix(tmp_path, monkeypatch):
    import contextlib
    import itertools

    for backup, kind, held in itertools.product((False, True), ("empty", "same", "marker"), (False, True)):
        p = _R16Waiters(tmp_path, monkeypatch)
        p.page(p.x, p.answer if kind == "same" else None)
        monkeypatch.setattr(p.x, "time_ns", lambda: 15)
        read = p.x._round_session
        with contextlib.ExitStack() as leases:
            def close_then_withdraw(rnd, fn, tid, n, cache):
                if kind == "marker":
                    cache["z"] = p.end
                    result = ([dict(p.saved, text=p.end, mid="z")], dict(api_read_ns=15, typing=False))
                else:
                    result = read(rnd, fn, tid, n, cache)
                p.y.finish_round(tid, 1, "done", "", [], api_window=_r22_window(10))
                if held:
                    _r24_publish(p, 18, backup=not backup, leases=leases, rows=[dict(p.saved, _read_ns=18)])
                _r24_publish(p, 20, backup=backup)
                return result

            monkeypatch.setattr(p.x, "_round_session", close_then_withdraw)
            assert p.x.cmd_wait(p.tid, 0, 60) == int(not held)
            assert p.state()["api_window"]["read_ns"] == (15 if held else 20)
            assert p.state()["checks"] == {"1": held}
        with p.x.task_txn(p.tid) as task:
            p.x.get_round(task, 1)["finished_at"] = 1
        monkeypatch.setattr(p.x, "_round_session", lambda *a: pytest.fail("unexpected GET"))
        assert p.x.cmd_wait(p.tid, 0, 60) == 1 and p.state()["api_window"]["read_ns"] == 20


def test_r26_wire_conflicts_precede_dedupe_but_cross_page_overlap_is_valid(tmp_path, monkeypatch):
    for late in (False, True):
        outcomes = {}
        for order in ("CC", "DD", "CD", "DC", "overlap"):
            p = _R16Waiters(tmp_path, monkeypatch, late=late)
            driver = p.x.DotApiDriver(room_id="red", auth_file=tmp_path / "missing.json")
            anchor = dict(id="a", created_at=1, role="user", content={"text": "request"})

            def wire(k):
                body = p.answer if k == "C" else p.draft
                return dict(id="x", created_at=5, role="assistant", content={"text": body + "\n" + p.end})

            if order == "overlap":
                pages = [dict(items=[wire("C")], next_cursor="older"), dict(items=[wire("D"), anchor])]
            else:
                pages = [dict(items=[*(wire(k) for k in order), anchor])]
            monkeypatch.setattr(driver, "_api_request_sync", lambda *a: pages.pop(0))
            monkeypatch.setattr(p.x, "_round_session", lambda r, fn, *a: asyncio.run(fn(driver, *a)))
            expected = int(order not in ("CC", "overlap"))
            assert p.x.cmd_wait(p.tid, 0, 60) == expected and not pages
            state = p.state()
            assert state["api_window"]["invalid_page"] == (order in ("CD", "DC"))
            outcomes[order] = (state["status"], state["messages"], state["checks"])
            monkeypatch.setattr(p.x, "_round_session", lambda *a: pytest.fail("unexpected GET"))
            assert p.x.cmd_wait(p.tid, 0, 60) == expected
        assert outcomes["CD"] == outcomes["DC"]
        assert outcomes["CC"] == outcomes["overlap"]


def test_r26_committed_read_checks_replay_identity_and_recovers(tmp_path, monkeypatch):
    for direct in (False, True):
        outcomes = {}
        for order in ("CC", "DD", "CD", "DC"):
            p = _r24_finished(tmp_path, monkeypatch)
            for i, key in enumerate(order):
                row = dict(p.saved, time="5", text=p.answer if key == "C" else p.draft, _read_ns=30)
                if direct:
                    p.x.finish_round(p.tid, 1, "done", "", [row], api_window=_r22_window(30))
                else:
                    _r24_publish(p, 30, backup=bool(i), rows=[row])
                assert p.x.cmd_wait(p.tid, 0, 60) == int("D" in order[:i + 1])
            r = p.state()
            assert bool(r.get("api_conflicts")) == (order in ("CD", "DC"))
            assert r["checks"] == {"1": order == "CC"}
            outcomes[order] = (r["status"], r["messages"], r["checks"])
            assert p.x.cmd_wait(p.tid, 0, 60) == int(order != "CC")
            _r24_publish(p, 40, rows=[dict(p.saved, time="6", _read_ns=40)])
            assert p.x.cmd_wait(p.tid, 0, 60) == 0 and not p.state().get("api_conflicts")
        assert outcomes["CD"] == outcomes["DC"]


def test_r26_bad_surrogates_cannot_poison_valid_receipts(tmp_path, monkeypatch):
    for broken in (chr(0xd800), chr(0xdfff)):
        p = _r24_finished(tmp_path, monkeypatch)
        _r24_publish(p, 20)
        _r24_publish(p, 25, backup=True, rows=[dict(p.saved, time="3", _read_ns=25)])
        task = p.x.load_task(p.tid)
        r = p.x.get_round(task, 1)
        prefix = p.x._receipt_prefix(p.tid, r)
        r["api_receipt_backup"][prefix + "15-" + "a" * 32 + ".pending"] = [None, broken]
        r["api_receipt_backup"][prefix + "18-" + "b" * 32 + ".pending"] = [
            _r22_window(18), [dict(p.saved, _read_ns=18, text=broken)]]
        p.x.task_path(p.tid).write_text(json.dumps(task, ensure_ascii=True), encoding="utf-8")
        assert p.x.cmd_wait(p.tid, 0, 60) == 1
        r = p.state()
        assert not r.get("api_receipt_backup") and not p.x._receipts(p.tid, r)
        assert r["api_window"]["read_ns"] == 25
        assert r["messages"] == [dict(p.saved, time="4", text=p.draft)]
        assert r["status"] == "incomplete"


def test_r28_invisible_pending_lease_still_bounds_recovery(tmp_path, monkeypatch):
    import contextlib

    for restore in (False, True):
        for unverifiable in (False, True):
            p = _r24_finished(tmp_path, monkeypatch)
            if restore:
                p.x.finish_round(p.tid, 1, "done", "", [dict(p.saved, time="3", text=p.draft, _read_ns=12)],
                                 api_window=_r22_window(12))
            with contextlib.ExitStack() as leases:
                body = p.answer if restore else p.draft
                _r24_publish(p, 20, leases=leases, rows=[dict(p.saved, time="6", text=body, _read_ns=20)])
                pending, = p.x._receipts(p.tid, p.state())
                _r24_publish(p, 30, backup=True, rows=[dict(p.saved, time="5", _read_ns=30)])
                before = p.state()
                scan, live = os.scandir, p.x._receipt_live
                observations = []

                @contextlib.contextmanager
                def omit(path):
                    with scan(path) as entries:
                        if path == p.x.TASKS and not observations:
                            yield (entry for entry in entries if entry.name != pending.name)
                        else:
                            yield entries

                def check(path):
                    if path == pending:
                        observations.append(live(path))
                        if unverifiable:
                            raise p.x._ReceiptError("synthetic transient fault")
                        return observations[-1]
                    return live(path)

                with monkeypatch.context() as mp:
                    mp.setattr(os, "scandir", omit)
                    mp.setattr(p.x, "_receipt_live", check)
                    assert p.x.cmd_wait(p.tid, 0, 60) == int(restore)
                assert observations == [True] and pending.exists() and p.state() == before
            assert p.x.cmd_wait(p.tid, 0, 60) == int(not restore)
            assert p.state()["api_window"]["read_ns"] == 30
            assert p.state()["messages"] == [dict(p.saved, text=body, time="6")]


def test_r28_first_close_drains_only_contiguous_orphans(tmp_path, monkeypatch):
    import contextlib
    import itertools

    for kind, backup, held in itertools.product(("anchor", "same", "marker", "missing"), (False, True), (False, True)):
        p = _R16Waiters(tmp_path, monkeypatch)
        monkeypatch.setattr(p.x, "ALL_CODES_QUIET", 0)
        monkeypatch.setattr(p.x, "time_ns", lambda: 15)
        p.page(p.x, p.answer if kind == "same" else None)
        read = p.x._round_session
        with contextlib.ExitStack() as leases:
            def early(rnd, fn, tid, n, cache):
                if kind == "missing":
                    result = None, dict(api_read_ns=15)
                elif kind == "marker":
                    cache["z"] = p.end
                    result = [dict(p.saved, mid="z", text=p.end)], dict(api_read_ns=15, typing=False)
                else:
                    result = read(rnd, fn, tid, n, cache)
                assert not p.state()["finished"]
                if held:
                    _r24_publish(p, 18, backup=not backup, leases=leases, rows=[dict(p.saved, _read_ns=18)])
                with contextlib.ExitStack() as writer:
                    _r24_publish(p, 20, backup=backup, leases=writer)
                return result

            monkeypatch.setattr(p.x, "_round_session", early)
            assert p.x.cmd_wait(p.tid, 0, 60) == int(not held)
            r = p.state()
            assert r["api_window"]["read_ns"] == ((5 if kind == "missing" else 15) if held else 20)
            assert r["checks"] == {"1": held}
            assert len(p.x._receipts(p.tid, r)) + len(r.get("api_receipt_backup", {})) == (2 if held else 0)
        with p.x.task_txn(p.tid) as task:
            p.x.get_round(task, 1)["finished_at"] = 1
        monkeypatch.setattr(p.x, "_round_session", lambda *a: pytest.fail("unexpected GET"))
        assert p.x.cmd_wait(p.tid, 0, 60) == 1
        assert p.state()["messages"] == [dict(p.saved, time="4", text=p.draft)]


def test_r28_overlap_does_not_resurrect_a_conflicted_mid(tmp_path, monkeypatch):
    for order in ("CD", "DC"):
        p = _R16Waiters(tmp_path, monkeypatch, initial=False)
        driver = p.x.DotApiDriver(room_id="red", auth_file=tmp_path / "absent")
        anchor = dict(id="a", created_at=1, role="user", content={"text": "request"})

        def wire(key, mid="x"):
            return dict(id=mid, created_at=5, role="assistant",
                        content={"text": (p.answer if key == "C" else p.draft) + "\n" + p.end})

        pages = [dict(items=[wire(k) for k in order], next_cursor="first"),
                 dict(items=[wire("C")], next_cursor="second"),
                 dict(items=[wire("C"), wire("D", "z"), anchor])]
        monkeypatch.setattr(driver, "_api_request_sync", lambda *a: pages.pop(0))
        monkeypatch.setattr(p.x, "_round_session", lambda r, fn, *a: asyncio.run(fn(driver, *a)))
        assert p.x.cmd_wait(p.tid, 0, 60) == 1 and not pages
        assert p.state()["api_window"]["invalid_page"]
        assert [m["mid"] for m in p.state()["messages"]] == ["z"]
        assert p.state()["checks"] == {"1": False}
        _r24_publish(p, 40, rows=[dict(p.saved, time="7", _read_ns=40)])
        assert p.x.cmd_wait(p.tid, 0, 60) == 0 and p.state()["checks"] == {"1": True}


def test_r28_conflict_reverts_only_disputed_observation(tmp_path, monkeypatch):
    for initial, stamp, coded in ((True, "4", True), (True, "7", False), (False, "7", False)):
        outcomes = []
        for order in ("CD", "DC", ""):
            p = _R16Waiters(tmp_path, monkeypatch, initial=initial)

            def push(seq, t, body):
                row = dict(p.saved, time=t, text=body, _read_ns=seq)
                p.x.finish_round(p.tid, 1, "done", "", [row], api_window=_r22_window(seq))

            push(10, "5" if initial else "10", p.draft)
            for letter in order:
                push(20, "6", p.answer if letter == "C" else p.draft)
            if order:
                assert p.state()["status"] == "incomplete" and p.state()["api_conflicts"] == {"x": 20}
            push(30, stamp, p.answer if coded else p.draft + "2")
            r = p.state()
            outcomes.append((r["messages"], r["checks"], r["status"]))
            assert not r.get("api_conflicts")
            assert r["messages"][0]["time"] == (("5" if coded else "7") if initial else "10")
            if initial:
                assert r["status"] == "incomplete" and not r["checks"]["1"]
        assert outcomes[0] == outcomes[1] == outcomes[2]


def test_r28_equal_clock_window_joins_fail_closed(tmp_path, monkeypatch):
    for flag in ("invalid_page", "window_incomplete", "sentinel_seen", "concurrent"):
        for reverse in (False, True):
            p = _r24_finished(tmp_path, monkeypatch)
            ok = _r22_window(30)
            bad = dict(ok, **{flag: not ok.get(flag, False)})
            for page in ((bad, ok) if reverse else (ok, bad)):
                p.x.finish_round(p.tid, 1, "done", "", [dict(p.saved, _read_ns=30)], api_window=page)
            assert p.x.cmd_wait(p.tid, 0, 60) == 1
            assert p.state()["api_window"]["invalid_page"] and p.state()["status"] == "incomplete"
            _r24_publish(p, 40, rows=[dict(p.saved, _read_ns=40)])
            assert p.x.cmd_wait(p.tid, 0, 60) == 0


def test_r28_same_batch_conflict_is_consumed_and_recoverable(tmp_path, monkeypatch):
    for order in ("CD", "DC"):
        p = _r24_finished(tmp_path, monkeypatch)
        for idx, key in enumerate(order):
            row = dict(p.saved, time="4", text=p.answer if key == "C" else p.draft, _read_ns=20)
            _r24_publish(p, 20, backup=bool(idx), rows=[row])
        for _ in range(2):
            assert p.x.cmd_wait(p.tid, 0, 60) == 1
            r = p.state()
            assert r["api_conflicts"] == {"x": 20} and not r["checks"]["1"]
            assert not p.x._receipts(p.tid, r) and not r.get("api_receipt_backup")
        for seq in (30, 40):
            _r24_publish(p, seq, rows=[dict(p.saved, time=str(seq), _read_ns=seq)])
            assert p.x.cmd_wait(p.tid, 0, 60) == 0
            assert not p.state().get("api_conflicts") and p.state()["api_window"]["read_ns"] == seq


def test_r28_bad_wire_strings_do_not_block_good_receipts(tmp_path, monkeypatch):
    import itertools

    for backup, bad, field in itertools.product((False, True), (chr(0xd800), chr(0xdfff)), ("id", "created_at", "text")):
        p = _R16Waiters(tmp_path, monkeypatch, late=True)
        _r24_publish(p, 15, backup=backup)
        driver = p.x.DotApiDriver(room_id="red", auth_file=tmp_path / "absent")
        row = dict(id="x", created_at="5", role="assistant", content={"text": p.answer + "\n" + p.end})
        if field == "text":
            row["content"]["text"] += bad
        else:
            row[field] += bad
        page = dict(items=[row, dict(id="a", created_at=1, role="user", content={"text": "request"})])
        monkeypatch.setattr(driver, "_api_request_sync", lambda *a: json.loads(json.dumps(page)))
        monkeypatch.setattr(p.x, "_round_session", lambda r, fn, *a: asyncio.run(fn(driver, *a)))
        monkeypatch.setattr(p.x, "time_ns", lambda: 20)
        assert p.x.cmd_wait(p.tid, 0, 60) == 1
        r = p.state()
        assert r["api_window"]["invalid_page"] and r["messages"] == [dict(p.saved, time="4", text=p.draft)]
        assert not p.x._receipts(p.tid, r) and not r.get("api_receipt_backup")


def test_r28_redundant_proofs_bounded_without_filling_gaps(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    for irregular in (False, True):
        r = p.state()
        for i in range(1, 2049):
            seq = i * i if irregular else i * 10
            r["messages"] = p.x._merge_round_messages(r, [dict(p.saved, _read_ns=seq)], [])
        assert len(r["api_read_proofs"]["x"]) <= 24
        assert len(r["api_edits"]["x"]["runs"]) <= 24
        # A conflicting retired poll cannot silently become a new withdrawal.
        earlier = 4 if irregular else 20
        stale = dict(p.saved, text=p.draft, time="7", _read_ns=earlier)
        r["messages"] = p.x._merge_round_messages(r, [stale], [])
        assert r["messages"] == [p.saved] and r["api_read_proofs"]["x"][str(earlier)] is None
        for text in (p.draft, p.answer):
            r["messages"] = p.x._merge_round_messages(r, [dict(p.saved, text=text, _read_ns=seq)], [])
            assert r["api_conflicts"] == {"x": seq}
        if not irregular:
            r["messages"] = p.x._merge_round_messages(r, [dict(p.saved, time="7", text=p.draft, _read_ns=15)], [])
            assert r["api_mid_state"]["x"]["winner_ns"] == 15


def test_r28_interleaved_newer_candidate_survives_older_conflict(tmp_path, monkeypatch):
    import itertools

    for order in itertools.permutations(((20, "6", True), (20, "6", False), (30, "4", True))):
        p = _r24_finished(tmp_path, monkeypatch)
        for seq, stamp, coded in order:
            row = dict(p.saved, _read_ns=seq, time=stamp, text=p.answer if coded else p.draft)
            p.x.finish_round(p.tid, 1, "done", "", [row], api_window=_r22_window(seq))
        assert p.x.cmd_wait(p.tid, 0, 60) == 0
        r = p.state()
        assert r["messages"] == [dict(p.saved, time="4")]
        assert not r.get("api_conflicts") and "latest" not in r["api_edits"]["x"]


def test_r28_lost_persists_invalid_backup_cleanup(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False, late=True)
    with p.x.task_txn(p.tid) as task:
        r = p.x.get_round(task, 1)
        r.pop("api_window")
        r.update(status="lost", api_receipt_backup={"invalid": [None, chr(0xd800)]})
    monkeypatch.setattr(p.x, "_round_session", lambda *a: pytest.fail("unexpected GET"))
    for _ in range(2):
        assert p.x.cmd_wait(p.tid, 0, 60) == 1
        assert p.state()["status"] == "lost" and "api_receipt_backup" not in p.state()


def test_r30_lease_bounds_new_and_staged_reads(tmp_path, monkeypatch):
    import contextlib
    import itertools

    for phase, missed in itertools.product(("late", "close", "progress"), (False, True)):
        p = _R16Waiters(tmp_path, monkeypatch, late=phase == "late")
        with p.x.task_txn(p.tid) as task:
            r = p.x.get_round(task, 1)
            r.update(messages=[dict(p.saved, time="3", text=p.draft)], checks={"1": False},
                     api_mid_read_ns={"x": 7}, api_reply_downgraded=True,
                     api_window=dict(_r22_window(7), sentinel_seen=False))
            if r["finished"]:
                r["status"] = "incomplete"
        p.page(p.x, p.answer, marked=phase != "progress", stamp=5)
        monkeypatch.setattr(p.x, "time_ns", lambda: 30)
        with contextlib.ExitStack() as leases:
            held = dict(p.saved, time="6", text=p.draft, _read_ns=20)
            # Even a cooperative publication is a barrier if its file is missing.
            p.y._publish_receipt(p.tid, p.state(), _r22_window(20), [held], leases=leases, share=missed)
            path, = p.x._receipts(p.tid, p.state())
            scan, omitted = os.scandir, []

            @contextlib.contextmanager
            def omit(directory):
                with scan(directory) as entries:
                    if directory == p.x.TASKS and missed and not omitted:
                        omitted.append(True)
                        yield (item for item in entries if item.name != path.name)
                    else:
                        yield entries

            original = p.x._receipts

            def first_scan(*args, **kwargs):
                if kwargs.get("prune") and not omitted:
                    with monkeypatch.context() as mp:
                        mp.setattr(os, "scandir", omit)
                        return original(*args, **kwargs)
                return original(*args, **kwargs)

            with monkeypatch.context() as mp:
                mp.setattr(p.x, "_receipts", first_scan)
                rc = p.x.cmd_wait(p.tid, 0, 60)
            assert rc == (p.x.EXIT_RUNNING if phase == "progress" else p.x.EXIT_ERR)
            r = p.state()
            assert bool(omitted) == missed and path.exists() and p.x._receipt_live(path)
            assert r["api_window"]["read_ns"] == 7 and r["api_mid_read_ns"] == {"x": 7}
            assert not r["checks"]["1"] and r["status"] != "done"
            assert r["api_pending"]["blocked_ns"] == 20
            assert r["api_pending"]["window"]["read_ns"] == 30
            assert not p.x._commit_late_api(p.tid, 1, [], None, [], recover=True)
            assert path.exists() and p.state()["api_window"]["read_ns"] == 7
        if phase == "progress":
            p.x.finish_round(p.tid, 1, "done", "", [])
        with p.x.task_txn(p.tid) as task:
            p.x.get_round(task, 1)["finished_at"] = 1
        monkeypatch.setattr(p.x, "_round_session", lambda *a: pytest.fail("unexpected GET"))
        assert p.x.cmd_wait(p.tid, 0, 60) == 1
        r = p.state()
        assert r["api_window"]["read_ns"] == 30 and "api_pending" not in r
        assert r["messages"] == [dict(p.saved, time="6", text=p.draft)] and not path.exists()


def test_r30_invalid_namesake_cannot_mask_missing_lease(tmp_path, monkeypatch):
    import contextlib

    for restore in (False, True):
        p = _r24_finished(tmp_path, monkeypatch)
        if restore:
            p.x.finish_round(p.tid, 1, "done", "", [dict(p.saved, text=p.draft, time="3", _read_ns=12)],
                             api_window=_r22_window(12))
        before = p.state()
        with contextlib.ExitStack() as leases:
            row = dict(p.saved, time="6", text=p.answer if restore else p.draft, _read_ns=20)
            _r24_publish(p, 20, leases=leases, rows=[row])
            path, = p.x._receipts(p.tid, p.state())
            _r24_publish(p, 30, backup=True, rows=[dict(p.saved, time="5", _read_ns=30)])
            with p.x.task_txn(p.tid) as t:
                t["rounds"][0]["api_receipt_backup"][path.name] = [None, "bad"]
            scan, hits = os.scandir, []

            @contextlib.contextmanager
            def omit(directory):
                with scan(directory) as entries:
                    if directory == p.x.TASKS and not hits:
                        hits.append(True)
                        yield (e for e in entries if e.name != path.name)
                    else:
                        yield entries

            with monkeypatch.context() as mp:
                mp.setattr(os, "scandir", omit)
                for _ in range(2):
                    assert p.x.cmd_wait(p.tid, 0, 60) == int(restore)
                    r = p.state()
                    assert r["api_window"] == before["api_window"] and r["messages"] == before["messages"]
                    assert path.name not in r["api_receipt_backup"] and path.exists()
            assert hits and p.x._receipt_live(path)
        assert p.x.cmd_wait(p.tid, 0, 60) == int(not restore)
        assert p.state()["messages"] == [dict(p.saved, time="6", text=row["text"])]
        assert not path.exists()


def test_r30_nonlatest_independent_winner_survives_disputed_read(tmp_path, monkeypatch):
    import itertools

    p = _R16Waiters(tmp_path, monkeypatch)
    events = ((20, 6, p.draft), (30, 4, p.answer), (40, 3, p.draft), (20, 6, p.answer))
    for order in itertools.permutations(events):
        r = p.state()
        for seq, t, text in order:
            row = dict(p.saved, _read_ns=seq, time=str(t), text=text)
            r["messages"] = p.x._merge_round_messages(r, [row], [])
        assert r["messages"] == [dict(p.saved, time="4")]
        assert r["api_mid_state"]["x"]["winner_ns"] == 30 and not r.get("api_conflicts")
        assert not r["api_edits"]["x"].get("alternatives", {}).get("30")
    # A real withdrawal must not leave a plaintext archive of past answers.
    r = p.state()
    for seq in range(10, 60):
        row = dict(p.saved, _read_ns=seq, time=str(seq), text=p.answer + " private-" + str(seq))
        r["messages"] = p.x._merge_round_messages(r, [row], [])
    r["messages"] = p.x._merge_round_messages(r, [dict(p.saved, _read_ns=60, time="60", text="")], [])
    assert not r["messages"] and "private-" not in json.dumps(r)


def test_r30_visible_winner_not_replaced_by_held_placeholder(tmp_path, monkeypatch):
    for a, b in ((True, False), (False, True)):
        p = _r24_finished(tmp_path, monkeypatch)
        for seq, t, coded in ((10, "6", True), (20, "4", a), (20, "4", b), (30, "3", False)):
            item = dict(p.saved, _read_ns=seq, time=t, text=p.answer if coded else p.draft)
            p.x.finish_round(p.tid, 1, "done", "", [item], api_window=_r22_window(seq))
            assert p.state()["messages"] == [dict(p.saved, time="6")]
        assert p.x.cmd_wait(p.tid, 0, 60) == 0
        assert p.state()["api_mid_state"]["x"]["winner_ns"] == 10


def test_r30_retired_conflict_rebuilds_the_floor(tmp_path, monkeypatch):
    import itertools

    p = _R16Waiters(tmp_path, monkeypatch)
    for n, first, batch in itertools.product((25, 26, 28), (True, False), (False, True)):
        r = p.state()
        events = [(20, 9, first)] + [(30 + i, 6 + i % 2, True) for i in range(n)] + [(20, 9, not first)]
        for seq, t, coded in events:
            item = dict(p.saved, time=str(t), text=p.answer if coded else p.draft, _read_ns=seq)
            if batch:
                p.x._stage_api_page(r, _r22_window(seq), [item])
            else:
                r["messages"] = p.x._merge_round_messages(r, [item], [])
        if batch:
            r["messages"] = p.x._merge_round_messages(r, [], [], consume_pending=True)
        assert r["messages"] == [dict(p.saved, time="7")] and r["api_read_proofs"]["x"]["20"] is None
        r["messages"] = p.x._merge_round_messages(r, [dict(p.saved, time="8", _read_ns=60)], [])
        r.update(api_window=_r22_window(60), checks=p.x.code_checks(r, r["messages"]))
        assert p.x._window_result(r)[0] == "done" and r["checks"]["1"]
        assert r["messages"] == [dict(p.saved, time="8")] and r["api_mid_state"]["x"]["winner_ns"] == 60


def test_r30_invalid_cursor_recovers_good_receipt(tmp_path, monkeypatch):
    import itertools

    for key, broken, backup in itertools.product(("next_cursor", "cursor", "before"),
                                                  (chr(0xd800), chr(0xdfff)), (False, True)):
        p = _R16Waiters(tmp_path, monkeypatch, late=True)
        _r24_publish(p, 15, backup=backup)
        drv = p.x.DotApiDriver(room_id="red", auth_file=tmp_path / "missing")
        requests = []

        def offline(*args):
            requests.append(True)
            return json.loads(json.dumps({"items": [], key: "older" + broken}))

        monkeypatch.setattr(drv, "_api_request_sync", offline)
        monkeypatch.setattr(p.x, "_round_session", lambda r, fn, *a: asyncio.run(fn(drv, *a)))
        monkeypatch.setattr(p.x, "time_ns", lambda: 20)
        assert p.x.cmd_wait(p.tid, 0, 60) == 1 and requests == [True]
        r = p.state()
        assert r["api_window"]["invalid_page"] and r["messages"] == [dict(p.saved, text=p.draft, time="4")]
        assert not r.get("api_receipt_backup") and not p.x._receipts(p.tid, r)


def test_r30_validate_old_rows_and_history_before_merge(tmp_path, monkeypatch):
    import itertools

    broken = chr(0xdfff)
    cases = (dict(text=_R16Waiters.answer + broken), dict(mid="x" + broken), dict(time="6" + broken),
             dict(mid=" "), dict(mid=[]), dict(time="not-a-time"), dict(time=[]), dict(_read_ns=True))
    for damage, history, backup in itertools.product(cases, (False, True), (False, True)):
        p = _r24_finished(tmp_path, monkeypatch)
        _r24_publish(p, 15, backup=backup)
        task = p.x.load_task(p.tid)
        r = p.x.get_round(task, 1)
        bad = dict(p.saved, time="6", _read_ns=19)
        bad.update(damage)
        key = bad["mid"] if isinstance(bad["mid"], str) else "x"
        staged = r["api_pending"] = {"window": _r22_window(20), "rows": {key: bad}}
        if history:
            staged["history"] = {key: [bad]}
            staged["rows"] = {"x": dict(p.saved, text=p.draft, time="3", _read_ns=20)}
        p.x.task_path(p.tid).write_text(json.dumps(task, ensure_ascii=True), encoding="utf-8")
        for _ in range(2):
            assert p.x.cmd_wait(p.tid, 0, 60) == 1
            saved = p.state()
            assert saved["status"] == "incomplete" and saved["api_window"]["invalid_page"]
            assert saved["messages"] == [dict(p.saved, text=p.draft, time="4")]
            assert not saved["checks"]["1"] and "api_pending" not in saved


def test_r30_normalized_time_across_receipts_and_commits(tmp_path, monkeypatch):
    import itertools

    for stamp, kind in itertools.product(("5.0", "1970-01-01T00:00:05Z"), ("batch", "split", "direct")):
        p = _r24_finished(tmp_path, monkeypatch)
        for i, value in enumerate(("5", stamp)):
            row = dict(p.saved, time=value, _read_ns=20)
            if kind == "direct":
                p.x.finish_round(p.tid, 1, "done", "", [row], api_window=_r22_window(20))
            else:
                _r24_publish(p, 20, backup=bool(i), rows=[row])
                if kind == "split":
                    assert p.x.cmd_wait(p.tid, 0, 60) == 0
        assert p.x.cmd_wait(p.tid, 0, 60) == 0
        assert p.state()["checks"]["1"] and not p.state().get("api_conflicts")
        row = dict(p.saved, time="5.1", _read_ns=20)
        p.x.finish_round(p.tid, 1, "done", "", [row], api_window=_r22_window(20))
        assert p.state()["api_conflicts"] == {"x": 20}


def test_r30_irregular_coordinates_exact_and_compact(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    r = p.state()
    coords = [1_700_000_000_000_000_000 + i * 6_000_000_000 + (i % 7) ** 3 * 1_000_003
              for i in range(1, 4097)]
    for i, seq in enumerate(coords):
        row = dict(p.saved, _read_ns=seq)
        r["messages"] = p.x._merge_round_messages(r, [row], [])
        if i == 1023:
            early = len(json.dumps(r, indent=1))
    h = r["api_edits"]["x"]
    assert len(h["runs"]) <= 24 and len(r["api_read_proofs"]["x"]) <= 24
    assert len(json.dumps(r, indent=1)) < early + 1024
    for seq in coords[:4000:37]:
        assert p.x._retired_api_proof(h, seq) == p.x._api_row_digest(p.saved)
        assert p.x._retired_api_proof(h, seq + 1) is None
    wrong = dict(p.saved, _read_ns=coords[5], text=p.draft, time="8")
    r["messages"] = p.x._merge_round_messages(r, [wrong], [])
    assert r["messages"] == [p.saved] and r["api_read_proofs"]["x"][str(coords[5])] is None
    r["messages"] = p.x._merge_round_messages(r, [dict(wrong, _read_ns=coords[5] + 1)], [])
    assert r["messages"] == [dict(p.saved, text=p.draft, time="8")]
    for periodic in (True, False):
        h = {}
        coords = []
        at = 0
        for i in range(128):
            at += 7 if periodic else 8 + i * i % 101
            p.x._retire_api_run(h, "value", [at, at + 12, 6])
            coords.extend((at, at + 6, at + 12))
            at += 12
        assert len(h["samples"]["value"]) == 1
        assert list(p.x._sample_coords(h["samples"]["value"][0])) == coords


def test_r30_lost_prunes_falsey_invalid_backup_containers(tmp_path, monkeypatch):
    for value in (None, 0, False, "", [], {}):
        p = _R16Waiters(tmp_path, monkeypatch, initial=False, late=True)
        with p.x.task_txn(p.tid) as task:
            r = p.x.get_round(task, 1)
            r.pop("api_window")
            r.update(status="lost", api_receipt_backup=value)
        monkeypatch.setattr(p.x, "_round_session", lambda *a: pytest.fail("unexpected GET"))
        for _ in range(2):
            assert p.x.cmd_wait(p.tid, 0, 60) == 1 and p.state()["status"] == "lost"
            assert ("api_receipt_backup" in p.state()) == (value == {})


def test_r33_known_lease_survives_missing_directory_entries(tmp_path, monkeypatch):
    import contextlib

    for variant in ("both", "lease_only", "legacy", "gone"):
        p = _r24_finished(tmp_path, monkeypatch)
        with contextlib.ExitStack() as leases:
            low = dict(p.saved, _read_ns=20, time="6", text=p.draft)
            _r24_publish(p, 20, leases=leases, rows=[low])
            path, = p.x._receipts(p.tid, p.state())
            lock = path.with_suffix(".lease")
            scan = os.scandir

            @contextlib.contextmanager
            def omit(directory):
                with scan(directory) as entries:
                    if directory == p.x.TASKS:
                        yield (e for e in entries if e.name not in (path.name, lock.name))
                    else:
                        yield entries

            if variant == "lease_only":
                path.rename(path.with_suffix(".delayed"))
            p.x.finish_round(p.tid, 1, "done", "", [dict(p.saved, _read_ns=30, time="5")],
                             api_window=_r22_window(30))
            assert p.state()["api_pending"]["blocked_names"] == [path.name]
            if variant == "legacy":
                with p.x.task_txn(p.tid) as task:
                    task["rounds"][0]["api_pending"].pop("blocked_names")
            with monkeypatch.context() as mp:
                mp.setattr(os, "scandir", omit)
                for _ in range(2):
                    assert p.x.cmd_wait(p.tid, 0, 60) == 1
                    r = p.state()
                    assert r["api_pending"]["blocked_ns"] == 20 and r["status"] == "incomplete"
                    assert r["api_window"]["read_ns"] == 10 and p.x._receipt_live(path)
                if variant == "lease_only":
                    path.with_suffix(".delayed").rename(path)
                leases.close()
                if variant == "gone":
                    p.x._forget_receipts([path])
                assert p.x.cmd_wait(p.tid, 0, 60) == int(variant != "gone")
                r = p.state()
                expected = dict(p.saved, time="5") if variant == "gone" else dict(p.saved, time="6", text=p.draft)
                assert r["messages"] == [expected] and r["api_window"]["read_ns"] == 30
                assert "api_pending" not in r and not path.exists() and not lock.exists()


def test_r33_legacy_source_proof_survives_watermark_advance(tmp_path, monkeypatch):
    import itertools

    for coded, backup in itertools.product((False, True), repeat=2):
        p = _r24_finished(tmp_path, monkeypatch)
        prior = dict(p.saved, time="5", text=p.answer if coded else p.draft)
        with p.x.task_txn(p.tid) as task:
            r = task["rounds"][0]
            r.update(messages=[prior], api_mid_read_ns={"x": 10}, checks={"1": coded},
                     status="done" if coded else "incomplete", api_reply_downgraded=True)
            assert "api_mid_state" not in r and "api_read_proofs" not in r and "api_edits" not in r
        _r24_publish(p, 20, backup=backup, rows=[dict(prior, _read_ns=20, time="4")])
        assert p.x.cmd_wait(p.tid, 0, 60) == int(not coded)
        r = p.state()
        assert r["messages"] == [prior] and r["api_mid_read_ns"] == {"x": 20}
        assert r["api_read_proofs"]["x"]["10"] == p.x._api_row_digest(prior)
        wrong = dict(prior, _read_ns=10, text=p.draft if coded else p.answer)
        _r24_publish(p, 10, backup=backup, rows=[wrong])
        assert p.x.cmd_wait(p.tid, 0, 60) == int(not coded)
        r = p.state()
        assert r["api_read_proofs"]["x"]["10"] is None and r["api_mid_state"]["x"]["winner_ns"] == 20
        assert r["messages"] == [dict(prior, time="4")] and r["checks"] == {"1": coded}


def test_r33_independent_body_during_mid_conflict(tmp_path, monkeypatch):
    import itertools

    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    events = [(10, 6, p.answer), (20, 4, p.answer), (20, 4, p.draft), (30, 3, p.draft)]
    for order in (*itertools.permutations(events), (*events[:3], (15, 6, p.answer), events[-1])):
        r = p.state()
        for seq, stamp, text in order:
            row = dict(p.saved, _read_ns=seq, time=str(stamp), text=text)
            r["messages"] = p.x._merge_round_messages(r, [row], [])
            r["checks"] = p.x.code_checks(r, r["messages"])
            if r.get("api_conflicts"):
                assert p.x._window_result(r)[0] == "incomplete"
        assert not r.get("api_conflicts") and "held" not in r["api_edits"]["x"]
        assert r["messages"] == [dict(p.saved, time="6")] and r["checks"]["1"]
        assert r["api_mid_state"]["x"]["winner_ns"] == (15 if len(order) == 5 else 10)


def test_r33_repeated_winner_keeps_independent_proof(tmp_path, monkeypatch):
    import itertools

    for stamp, reverse, channel in itertools.product(("4", "5"), (False, True), ("direct", "mixed", "backup")):
        p = _r24_finished(tmp_path, monkeypatch)
        repeated = [(20, "6", p.answer), (20, stamp, p.draft)]
        if reverse:
            repeated.reverse()
        for i, (seq, t, text) in enumerate([(10, "6", p.answer), *repeated, (30, "3", p.draft)]):
            row = dict(p.saved, _read_ns=seq, time=t, text=text)
            if channel == "direct":
                p.x.finish_round(p.tid, 1, "done", "", [row], api_window=_r22_window(seq))
            else:
                _r24_publish(p, seq, backup=channel == "backup" or bool(i % 2), rows=[row])
            rc = p.x.cmd_wait(p.tid, 0, 60)
        r = p.state()
        assert rc == 0 and r["messages"] == [dict(p.saved, time="6")] and r["checks"]["1"]
        assert r["api_read_proofs"]["x"]["20"] is None and r["api_mid_state"]["x"]["winner_ns"] == 10


def test_r33_speculative_drafts_cannot_evict_first_correction(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    for count in (24, 25, 26, 48):
        r = p.state()
        drafts = [(30 + i, 90 - i, p.draft) for i in range(count)]
        for seq, stamp, text in [(20, 100, p.answer), *drafts, (80, 6, p.answer), (90, 5, p.draft), (20, 100, p.draft)]:
            row = dict(p.saved, _read_ns=seq, time=str(stamp), text=text)
            r["messages"] = p.x._merge_round_messages(r, [row], [])
            assert len(r["api_edits"]["x"].get("alternatives", {})) <= 24
        r.update(api_window=_r22_window(90), checks=p.x.code_checks(r, r["messages"]))
        assert p.x._window_result(r)[0] == "done" and r["checks"]["1"]
        assert r["messages"] == [dict(p.saved, time="6")] and r["api_mid_state"]["x"]["winner_ns"] == 80


def test_r33_withdrawal_drops_held_and_candidate_bodies(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    for reverse in (True, False):
        r = p.state()
        for i in range(1, 257):
            row = dict(p.saved, _read_ns=i, text=p.answer + " private-" + str(i), time=str(300 - i if reverse else i))
            r["messages"] = p.x._merge_round_messages(r, [row], [])
        for seq, text in ((400, p.answer), (400, p.draft), (500, "")):
            row = dict(p.saved, _read_ns=seq, text=text, time="500" if seq == 500 else "2")
            r["messages"] = p.x._merge_round_messages(r, [row], [])
        assert "private-" not in json.dumps(r) and not r["messages"] and "held" not in r["api_edits"]["x"]


def test_r33_submicroseconds_are_exact_across_wire_and_receipts(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    for numeric, iso in (("1735689600.1234567", "2025-01-01T00:00:00.1234567Z"),
                         ("1735689600.123456700", "2025-01-01T08:00:00.1234567+08:00"),
                         ("-0.8765433", "1969-12-31T23:59:59.1234567Z")):
        a, b = (dict(p.saved, time=s, _read_ns=20) for s in (numeric, iso))
        other = dict(b, time=iso.replace("1234567", "1234569"))
        assert p.x._parse_msg_ts(iso) == p.x._parse_msg_ts(numeric) < p.x._parse_msg_ts(other["time"])
        assert p.x._unique_api_rows([a, b]) == [a] and p.x._unique_api_rows([b, other]) is None
        r = p.state()
        for row in (a, b):
            r["messages"] = p.x._merge_round_messages(r, [row], [])
        assert not r.get("api_conflicts") and r["messages"] == [dict(p.saved, time=numeric)]
        r["messages"] = p.x._merge_round_messages(r, [other], [])
        assert r["api_conflicts"] == {"x": 20}


def test_r33_out_of_order_samples_recompact_without_filling_gaps(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    coords = [1_700_000_000_000_000_000 + i * 6_000_000_000 + (i % 7) ** 3 * 1_000_003
              for i in range(1, 1025)]
    for block in (1, 32, 64, len(coords)):
        r = p.state()
        for i in range(0, len(coords), block):
            for seq in reversed(coords[i:i + block]):
                r["messages"] = p.x._merge_round_messages(r, [dict(p.saved, _read_ns=seq)], [])
        history = r["api_edits"]["x"]
        spans = history["samples"][p.x._api_row_digest(p.saved)]
        assert len(spans) == 1 and len(json.dumps(spans)) < 1024
        retired = list(p.x._sample_coords(spans[0]))
        active = [s for lo, hi, step, *_ in history["runs"] for s in range(lo, hi + 1, step)]
        assert sorted(retired + active) == coords
        for seq in retired[::37]:
            assert p.x._retired_api_proof(history, seq) == p.x._api_row_digest(p.saved)
            assert p.x._retired_api_proof(history, seq + 1) is None


def test_r33_future_queue_without_checkpoint_rechecks_owner(tmp_path, monkeypatch):
    import contextlib

    for backup in (False, True):
        p = _r24_finished(tmp_path, monkeypatch)
        with contextlib.ExitStack() as leases:
            _r24_publish(p, 20, leases=leases, rows=[dict(p.saved, _read_ns=20, time="6", text=p.draft)])
            path, = p.x._receipts(p.tid, p.state())
            _r24_publish(p, 30, backup=backup, rows=[dict(p.saved, _read_ns=30, time="5")])
            assert p.x.cmd_wait(p.tid, 0, 60) == 0 and p.state()["api_window"]["read_ns"] == 10
            scan = os.scandir

            @contextlib.contextmanager
            def omit(directory):
                with scan(directory) as entries:
                    if directory == p.x.TASKS:
                        yield (e for e in entries if e.name not in (path.name, path.with_suffix(".lease").name))
                    else:
                        yield entries

            with monkeypatch.context() as mp:
                mp.setattr(os, "scandir", omit)
                assert p.x.cmd_wait(p.tid, 0, 60) == 0 and p.state()["api_window"]["read_ns"] == 10
                leases.close()
                assert p.x.cmd_wait(p.tid, 0, 60) == 1 and p.state()["api_window"]["read_ns"] == 30
                assert p.state()["messages"] == [dict(p.saved, time="6", text=p.draft)] and not path.exists()


def test_r35_all_known_owners_survive_the_first_commit_cutoff(tmp_path, monkeypatch):
    import contextlib

    for channel in ("file", "backup", "direct"):
        p = _r24_finished(tmp_path, monkeypatch)
        with contextlib.ExitStack() as low, contextlib.ExitStack() as high:
            _r24_publish(p, 20, leases=low, rows=[dict(p.saved, _read_ns=20)])
            _r24_publish(p, 35, leases=high, rows=[dict(p.saved, _read_ns=35, time="8", text=p.draft)])
            first, second = sorted(p.x._receipts(p.tid, p.state()))
            p.x.finish_round(p.tid, 1, "done", "", [dict(p.saved, _read_ns=30, time="5")],
                             api_window=_r22_window(30))
            staged = p.state()["api_pending"]
            assert staged["blocked_ns"] == 20 and staged["blocked_names"] == [first.name, second.name]
            low.close()
            next_row = dict(p.saved, _read_ns=40, time="6")
            if channel != "direct":
                _r24_publish(p, 40, backup=channel == "backup", rows=[next_row])
            # An old checkpoint may only remember the first owner.
            if channel == "backup":
                with p.x.task_txn(p.tid) as task:
                    task["rounds"][0]["api_pending"]["blocked_names"] = [first.name]
            scan, omitted = os.scandir, []

            @contextlib.contextmanager
            def partial(folder):
                with scan(folder) as entries:
                    if folder == p.x.TASKS and not omitted:
                        omitted.append(1)
                        yield (e for e in entries if e.name not in (second.name, second.with_suffix(".lease").name))
                    else:
                        yield entries

            with monkeypatch.context() as mp:
                mp.setattr(os, "scandir", partial)
                if channel == "direct":
                    p.x.finish_round(p.tid, 1, "done", "", [next_row], api_window=_r22_window(40))
                    assert p.state()["api_pending"]["blocked_ns"] == 35
                else:
                    p.x.cmd_wait(p.tid, 0, 60)
            assert omitted and p.x._receipt_live(second) and second.exists()
            assert p.state()["api_window"]["read_ns"] <= 30
        assert p.x.cmd_wait(p.tid, 0, 60) == 1
        assert p.state()["messages"] == [dict(p.saved, time="8", text=p.draft)]
        assert p.state()["api_window"]["read_ns"] == 40 and not p.x._receipts(p.tid, p.state())


def test_r35_stat_present_then_open_missing_preserves_locked_receipt(tmp_path, monkeypatch):
    import contextlib

    for failures in (1, 2):
        p = _r24_finished(tmp_path, monkeypatch)
        with contextlib.ExitStack() as leases:
            _r24_publish(p, 20, leases=leases)
            path, = p.x._receipts(p.tid, p.state())
            lock = path.with_suffix(".lease")
            p.x.finish_round(p.tid, 1, "done", "", [dict(p.saved, _read_ns=30, time="5")],
                             api_window=_r22_window(30))
            scan, original, misses = os.scandir, Path.open, []

            @contextlib.contextmanager
            def omit(folder):
                with scan(folder) as entries:
                    yield (e for e in entries if e.name not in (path.name, lock.name))

            def transient(target, *args, **kw):
                if target == lock and len(misses) < failures:
                    misses.append(target.lstat().st_size)
                    raise FileNotFoundError("short lease open failure")
                return original(target, *args, **kw)

            with monkeypatch.context() as mp:
                mp.setattr(os, "scandir", omit)
                mp.setattr(Path, "open", transient)
                assert p.x.cmd_wait(p.tid, 0, 60) == 1
            assert len(misses) == failures and path.exists() and p.x._receipt_live(path)
            assert p.state()["api_window"]["read_ns"] == 10 and p.state()["status"] == "incomplete"
        assert p.x.cmd_wait(p.tid, 0, 60) == 0 and not path.exists()
        assert p.state()["messages"] == [dict(p.saved, time="5")]


def test_r35_partial_legacy_history_binds_the_visible_original_key(tmp_path, monkeypatch):
    import itertools

    for coded, channel in itertools.product((True, False), ("file", "backup", "direct")):
        p = _r24_finished(tmp_path, monkeypatch)
        prior = dict(p.saved, time="5", text=p.answer if coded else p.draft)
        with p.x.task_txn(p.tid) as task:
            r = task["rounds"][0]
            r.update(messages=[prior], api_mid_read_ns={"x": 10}, checks={"1": coded},
                     status="done" if coded else "incomplete", api_reply_downgraded=True)
            r["messages"] = p.x._merge_round_messages(r, [dict(prior, time="4", _read_ns=20)], [])
            r["api_window"] = _r22_window(20)
            # The half-migrated R31 record has base/winner 10 and only proof 20.
            del r["api_read_proofs"]["x"]["10"]
            assert r["api_edits"]["x"]["base"][2] == r["api_mid_state"]["x"]["winner_ns"] == 10
        wrong = dict(prior, text=p.draft if coded else p.answer, _read_ns=10)
        if channel == "direct":
            p.x.finish_round(p.tid, 1, "done", "", [wrong], api_window=_r22_window(10))
        else:
            _r24_publish(p, 10, backup=channel == "backup", rows=[wrong])
        for _ in range(2):
            assert p.x.cmd_wait(p.tid, 0, 60) == int(not coded)
            r = p.state()
            assert r["messages"] == [dict(prior, time="4")] and r["checks"] == {"1": coded}
            assert r["api_read_proofs"]["x"]["10"] is None and r["api_mid_state"]["x"]["winner_ns"] == 20


def _r35_permutations(p, events, winner):
    import itertools

    seed = json.dumps(p.state())
    for order in itertools.permutations(events):
        r = json.loads(seed)
        for seq, ts, text in order:
            r["api_window"] = p.x._join_api_windows(r["api_window"], _r22_window(seq))
            obs = dict(p.saved, time=str(ts), text=text, _read_ns=seq)
            r["messages"] = p.x._merge_round_messages(r, [obs], [])
            r = json.loads(json.dumps(r))
        r["checks"] = p.x.code_checks(r, r["messages"])
        assert p.x._window_result(r)[0] == "done" and r["checks"]["1"]
        assert r["messages"] == [dict(p.saved, time="6")] and not r.get("api_conflicts")
        assert r["api_mid_state"]["x"]["winner_ns"] == winner


def test_r35_same_text_new_stamp_leaves_original_source_intact(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    _r35_permutations(p, [(10, 6, p.answer), (20, 7, p.answer), (20, 4, p.draft), (30, 3, p.draft)], 10)


def test_r35_timestamp_alias_never_overwrites_another_source(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    alias = "1970-01-01T08:00:06+08:00"
    _r35_permutations(p, [(10, 6, p.answer), (20, alias, p.answer), (20, 4, p.draft), (30, 3, p.draft)], 10)


def test_r35_two_disputes_preserve_independent_candidate(tmp_path, monkeypatch):
    p = _R16Waiters(tmp_path, monkeypatch, initial=False)
    for middle in [(30, 6, p.answer), (30, 7, p.draft)]:
        _r35_permutations(p, [(10, 100, p.answer + " revised"), (20, 6, p.answer), middle,
                              (30, 4, p.draft), (10, 100, p.draft), (40, 3, p.draft)], 20)


def test_r35_committed_withdrawal_drops_all_older_plaintext(tmp_path, monkeypatch):
    p = _r24_finished(tmp_path, monkeypatch)
    for seq, stamp, text in [(10, 100, p.answer + " private-A"), (20, 6, p.answer + " private-B"),
                             (30, 7, p.draft + " private-C"), (40, 101, "")]:
        row = dict(p.saved, _read_ns=seq, text=text, time=str(stamp))
        p.x.finish_round(p.tid, 1, "done", "", [row], api_window=_r22_window(seq))
    r = p.state()
    assert not r["messages"] and not r["checks"]["1"]
    assert "private-" not in json.dumps(r) and "alternatives" not in r["api_edits"]["x"]


def test_r35_json_numeric_seconds_round_trip_before_dedupe(tmp_path, monkeypatch):
    same = "2025-01-01T00:00:00.1234569Z"
    for earlier, later, conflict in (("1735689600.1234569", same, True),
                                    ("1735689600.1234567", "1735689600.1234568", False)):
        p = _R16Waiters(tmp_path, monkeypatch, initial=False)
        wire = json.dumps({"items": [
            dict(id="x", role="assistant", created_at=later, content={"text": p.answer + "\n" + p.end}),
            dict(id="x", role="assistant", created_at=earlier, content={"text": p.draft}),
            dict(id="a", role="user", created_at=1, content={"text": "request"}),
        ]})
        for ts in (earlier, later):
            if ts != same:
                wire = wire.replace(json.dumps(ts), ts)
        payload = p.x._decode_api_json(wire)
        assert json.loads(json.dumps(payload))["items"][1]["created_at"] == earlier
        drv = p.x.DotApiDriver(room_id="red", auth_file=tmp_path / "missing.json")
        monkeypatch.setattr(drv, "_api_request_sync", lambda *args: payload)
        monkeypatch.setattr(p.x, "_round_session", lambda rnd, fn, *a: asyncio.run(fn(drv, *a)))
        assert p.x.cmd_wait(p.tid, 0, 60) == int(conflict)
        r = p.state()
        assert r["api_window"]["invalid_page"] == conflict
        assert r["messages"] == ([] if conflict else [dict(p.saved, time=later)])
        assert r["checks"] == {"1": not conflict}


def _r37_read(p, channel, seq, stamp, text, *, batch=False):
    row = dict(p.saved, _read_ns=seq, time=str(stamp), text=text)
    if channel == "direct":
        p.x.finish_round(p.tid, 1, "done", "", [row], api_window=_r22_window(seq))
    else:
        _r24_publish(p, seq, backup=channel == "backup", rows=[row])
    if not batch:
        return p.x.cmd_wait(p.tid, 0, 60)


def _r37_empty(tmp_path, monkeypatch):
    p = _r24_finished(tmp_path, monkeypatch)
    with p.x.task_txn(p.tid) as task:
        task["rounds"][0].update(messages=[], api_mid_read_ns={}, status="incomplete",
                                 api_window=_r22_window(5), checks={"1": False}, finished_at=1)
    return p


def test_r37_prefix_commit_keeps_future_owner_across_both_omissions(tmp_path, monkeypatch):
    import contextlib

    for channel in ("file", "backup", "direct"):
        p = _r24_finished(tmp_path, monkeypatch)
        with contextlib.ExitStack() as low, contextlib.ExitStack() as high:
            _r24_publish(p, 20, leases=low, rows=[dict(p.saved, _read_ns=20)])
            _r24_publish(p, 35, leases=high, rows=[dict(p.saved, _read_ns=35, time="8", text=p.draft)])
            first, second = sorted(p.x._receipts(p.tid, p.state()))
            assert _r37_read(p, "direct", 30, 5, p.answer) == 1
            low.close()
            assert p.x.cmd_wait(p.tid, 0, 60) == 0
            r = p.state()
            assert r["api_window"]["read_ns"] == 30 and "api_pending" not in r
            assert not first.exists() and second.exists()
            hidden = {second.name, second.with_suffix(".lease").name}
            scan, listing, calls = os.scandir, os.listdir, []

            @contextlib.contextmanager
            def omit(folder):
                with scan(folder) as entries:
                    if folder == p.x.TASKS and "scan" not in calls:
                        calls.append("scan")
                        yield (e for e in entries if e.name not in hidden)
                    else:
                        yield entries

            def partial(folder):
                names = listing(folder)
                if folder == p.x.TASKS and "list" not in calls:
                    calls.append("list")
                    return [name for name in names if name not in hidden]
                return names

            with monkeypatch.context() as mp:
                mp.setattr(os, "scandir", omit)
                mp.setattr(os, "listdir", partial)
                _r37_read(p, channel, 40, 6, p.answer, batch=channel == "direct")
            assert set(calls) == {"scan", "list"} and p.x._receipt_live(second) and second.exists()
            assert p.state()["api_window"]["read_ns"] == 30
            assert p.state()["api_deferred_names"] and second.name in p.state()["api_deferred_names"]
        assert p.x.cmd_wait(p.tid, 0, 60) == 1
        r = p.state()
        assert r["messages"] == [dict(p.saved, time="8", text=p.draft)]
        assert r["api_window"]["read_ns"] == 40 and "api_deferred_names" not in r


def test_r37_listed_unlocked_page_retries_both_metadata_misses(tmp_path, monkeypatch):
    import contextlib
    import itertools

    for channel, persistent in itertools.product(("file", "backup", "direct"), (False, True)):
        p = _r24_finished(tmp_path, monkeypatch)
        with contextlib.ExitStack() as low:
            _r24_publish(p, 20, leases=low, rows=[dict(p.saved, _read_ns=20, text=p.draft, time="8")])
            pending, = p.x._receipts(p.tid, p.state())
            assert _r37_read(p, "direct", 30, 5, p.answer) == 1
        scan, lstat, stat, misses = os.scandir, Path.lstat, os.stat, []

        @contextlib.contextmanager
        def omit(folder):
            with scan(folder) as entries:
                yield (e for e in entries if folder != p.x.TASKS or e.name != pending.name)

        def lost(target, *args, **kwargs):
            if target == pending and (persistent or not misses):
                misses.append("lstat")
                raise FileNotFoundError("temporary metadata miss")
            return lstat(target, *args, **kwargs)

        def lost_again(target, *args, **kwargs):
            if target == pending and kwargs.get("follow_symlinks") is False and (persistent or len(misses) == 1):
                misses.append("stat")
                raise FileNotFoundError("temporary no-follow miss")
            return stat(target, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(os, "scandir", omit)
            mp.setattr(Path, "lstat", lost)
            mp.setattr(os, "stat", lost_again)
            if persistent and channel == "direct":
                with pytest.raises(p.x._ReceiptError):
                    _r37_read(p, channel, 40, 6, p.answer)
            else:
                assert _r37_read(p, channel, 40, 6, p.answer) == 1
        assert misses == ["lstat", "stat"] * (2 if persistent else 1)
        if persistent:
            assert pending.exists() and p.state()["api_pending"]["blocked_ns"] == 20
            assert p.state()["api_window"]["read_ns"] == 10
            if channel == "direct":
                assert _r37_read(p, channel, 40, 6, p.answer) == 1
        assert p.x.cmd_wait(p.tid, 0, 60) == 1
        assert p.state()["api_window"]["read_ns"] == 40 and not pending.exists()
        assert p.state()["messages"] == [dict(p.saved, time="8", text=p.draft)]


def test_r37_legacy_winner_and_base_need_separate_proofs(tmp_path, monkeypatch):
    import itertools

    for channel, coded, source in itertools.product(("file", "backup", "direct"), (True, False), (11, 20)):
        p = _r24_finished(tmp_path, monkeypatch)
        before = dict(p.saved, time="5", text=p.answer if coded else p.draft)
        with p.x.task_txn(p.tid) as task:
            r = task["rounds"][0]
            r.update(messages=[before], api_mid_read_ns={"x": 10}, checks={"1": coded},
                     status="done" if coded else "incomplete", api_reply_downgraded=True)
            r["messages"] = p.x._merge_round_messages(r, [dict(before, time="4", _read_ns=20)], [])
            r["api_window"] = _r22_window(20)
            del r["api_read_proofs"]["x"]["10"]
            assert r["api_mid_state"]["x"]["winner_ns"] == 10
            r["api_edits"]["x"]["base"][2] = source
        assert _r37_read(p, channel, 10, 5, p.draft if coded else p.answer) == int(not coded)
        assert p.x.cmd_wait(p.tid, 0, 60) == int(not coded)
        r = p.state()
        assert r["api_read_proofs"]["x"]["10"] is None and r["api_mid_state"]["x"]["winner_ns"] == 20
        assert r["messages"] == [dict(before, time="4")] and r["checks"]["1"] == coded


def test_r37_effective_clear_erases_echo_and_same_batch_drafts(tmp_path, monkeypatch):
    import itertools

    modes = (("file", False), ("backup", False), ("direct", False), ("file", True), ("backup", True))
    for (channel, batch), coded, echo in itertools.product(modes, (True, False), (True, False)):
        p = _r24_finished(tmp_path, monkeypatch)
        text = (p.answer if coded else p.draft) + " removed-marker"
        for seq, stamp, body in ((10, 6, text), (20, 7, ""), (30, 6 if echo else 8, text if echo else p.answer)):
            _r37_read(p, channel, seq, stamp, body, batch=batch)
        assert p.x.cmd_wait(p.tid, 0, 60) == int(echo)
        assert p.state()["messages"] == ([] if echo else [dict(p.saved, time="8")])
        for seq in (30, 40):
            if seq == 40:
                assert _r37_read(p, channel, seq, 9, p.answer) == 0
            assert "removed-marker" not in p.x.task_path(p.tid).read_text(encoding="utf-8")
            assert "removed-marker" not in Path(p.x.load_task(p.tid)["doc"]).read_text(encoding="utf-8")


def test_r37_missing_draft_is_not_an_extra_clear_or_success(tmp_path, monkeypatch):
    import itertools

    for channel, stamp in itertools.product(("file", "backup", "direct"), (3, 4, 5, 8, 9, 10)):
        p = _r37_empty(tmp_path, monkeypatch)
        for seq, t, text in ((10, 9, p.draft + " removed-original"), (20, 3, p.answer),
                             (30, 4, ""), (20, 3, p.answer + " revised")):
            _r37_read(p, channel, seq, t, text)
        assert not p.state()["messages"] and "removed-original" not in json.dumps(p.state())
        assert _r37_read(p, channel, 40, stamp, p.draft if stamp == 3 else p.answer) == int(stamp == 3)
        assert p.x.cmd_wait(p.tid, 0, 60) == int(stamp == 3)
        r = p.state()
        assert r["api_mid_state"]["x"].get("clear_winner_ns") != 10
        assert r["api_window"]["read_ns"] == 40 and r["checks"] == {"1": stamp != 3}
        if stamp == 3:
            assert r["status"] == "incomplete" and not r["messages"]
        else:
            assert r["messages"] == [dict(p.saved, time=str(stamp))] and r["status"] == "done"


def _r37_capacity(p, channel, count, alias):
    events = [(10 + i, 100, p.draft) for i in range(count)]
    events.append((40, 2, p.answer))
    if alias:
        events.append((49, 6, p.draft))
    candidate = p.draft if alias else p.draft + " independent"
    events.extend([(50, alias or 6, candidate), (60, 8, p.answer + " revised")])
    events.extend((70 + i, 3 + i % 2, p.draft) for i in range(26))
    for seq, t, text in events:
        _r37_read(p, channel, seq, t, text)
    history = p.state()["api_edits"]["x"]
    assert p.x._retired_api_proof(history, 50) == p.x._api_row_digest(dict(p.saved, text=candidate, time="6"))
    assert _r37_read(p, channel, 60, 7, p.draft) == 1
    r = p.state()
    assert r["api_mid_state"]["x"]["winner_ns"] == 50
    assert r["messages"] == [dict(p.saved, time=alias or "6", text=candidate)] and not r["checks"]["1"]
    assert r["status"] == "incomplete" and r["api_window"]["read_ns"] == 95
    ids = [p.x._api_row_digest(v) for v in history["alternatives"].values()]
    assert len(ids) == len(set(ids)) <= 24


def test_r37_repeated_drafts_share_one_candidate_slot(tmp_path, monkeypatch):
    import itertools

    for channel, count in itertools.product(("file", "backup", "direct"), (22, 23, 24)):
        _r37_capacity(_r37_empty(tmp_path, monkeypatch), channel, count, None)


def test_r37_retired_equal_instants_keep_original_source_time(tmp_path, monkeypatch):
    import itertools

    for channel, count in itertools.product(("file", "backup", "direct"), (23, 24)):
        _r37_capacity(_r37_empty(tmp_path, monkeypatch), channel, count, "1970-01-01T08:00:06+08:00")


def test_r39_lease_misses_never_skip_a_known_owner(tmp_path, monkeypatch):
    import contextlib
    import itertools

    for channel, mode in itertools.product(("file", "backup", "direct"), ("listed", "hidden", "backup")):
        p = _r24_finished(tmp_path, monkeypatch)
        with contextlib.ExitStack() as low, contextlib.ExitStack() as high:
            _r24_publish(p, 20, leases=low, rows=[dict(p.saved, _read_ns=20)])
            _r24_publish(p, 35, leases=high, backup=mode == "backup",
                         rows=[dict(p.saved, _read_ns=35, time="8", text=p.draft)])
            assert _r37_read(p, "direct", 30, 5, p.answer) == 1
            low.close()
            assert p.x.cmd_wait(p.tid, 0, 60) == 0
            name, = p.state()["api_deferred_names"]
            page = p.x.TASKS / name
            lease = page.with_suffix(".lease")
            hidden = {lease.name, name}
            scan, listing, lstat, stat = os.scandir, os.listdir, Path.lstat, os.stat
            faults = []

            @contextlib.contextmanager
            def omit(folder):
                with scan(folder) as entries:
                    if folder == p.x.TASKS and (mode != "listed" or faults):
                        yield (e for e in entries if e.name not in hidden)
                    else:
                        yield entries

            def partial(folder):
                names = listing(folder)
                if folder == p.x.TASKS and (mode != "listed" or faults):
                    return [v for v in names if v not in hidden]
                return names

            def miss(target, *args, **kwargs):
                if target == lease and not faults:
                    faults.append("lstat")
                    raise FileNotFoundError("temporary lease miss")
                return lstat(target, *args, **kwargs)

            def again(target, *args, **kwargs):
                if target == lease and faults == ["lstat"] and kwargs.get("follow_symlinks") is False:
                    faults.append("stat")
                    raise FileNotFoundError("temporary no-follow miss")
                return stat(target, *args, **kwargs)

            with monkeypatch.context() as mp:
                mp.setattr(os, "scandir", omit)
                mp.setattr(os, "listdir", partial)
                mp.setattr(Path, "lstat", miss)
                mp.setattr(os, "stat", again)
                _r37_read(p, channel, 40, 9, p.answer, batch=channel == "direct")
            r = p.state()
            assert faults == ["lstat", "stat"] and p.x._receipt_live(page)
            assert r["api_window"]["read_ns"] == 30 and name in r["api_deferred_names"]
            assert name in r["api_receipt_backup"] if mode == "backup" else page.exists()
        assert p.x.cmd_wait(p.tid, 0, 60) == 0
        assert p.state()["messages"] == [dict(p.saved, time="9")]
        assert not page.exists() and "api_deferred_names" not in p.state()


def test_r39_receipt_exception_breaks_the_negative_streak(tmp_path, monkeypatch):
    import contextlib
    import itertools

    for channel, error in itertools.product(("file", "backup", "direct"), (OSError, FileNotFoundError)):
        p = _r24_finished(tmp_path, monkeypatch)
        with contextlib.ExitStack() as low:
            _r24_publish(p, 20, leases=low, rows=[dict(p.saved, _read_ns=20, time="8", text=p.draft)])
            page, = p.x._receipts(p.tid, p.state())
            assert _r37_read(p, "direct", 30, 5, p.answer) == 1
        read = p.x._read_receipt
        probes = []

        def intermittent(path, *args):
            if path == page:
                probes.append(True)
                if len(probes) == 1:
                    raise error("transient receipt read")
                if len(probes) == 2:
                    return p.x._ABSENT_RECEIPT
            return read(path, *args)

        with monkeypatch.context() as mp:
            mp.setattr(p.x, "_read_receipt", intermittent)
            _r37_read(p, channel, 40, 6, p.answer, batch=channel == "direct")
        r = p.state()
        assert len(probes) == 3 and not page.exists()
        assert r["messages"] == [dict(p.saved, time="8", text=p.draft)]
        assert r["status"] == "incomplete" and not r["checks"]["1"]
        missing = p.x._ABSENT_RECEIPT
        sequence = iter((missing, error(), missing, "visible"))

        def sample():
            result = next(sequence)
            if isinstance(result, OSError):
                raise result
            return result

        assert p.x._receipt_io(sample) == "visible"
        assert p.x._receipt_io(iter((missing, missing)).__next__) is missing


def test_r39_proven_winner_never_attests_a_different_legacy_source(tmp_path, monkeypatch):
    import itertools

    for channel, coded, extra in itertools.product(("file", "backup", "direct"), (True, False),
                                                   ("before", "after", "none")):
        p = _r24_finished(tmp_path, monkeypatch)
        prior = dict(p.saved, time="5", text=p.answer if coded else p.draft)
        with p.x.task_txn(p.tid) as task:
            r = task["rounds"][0]
            r.update(messages=[prior], api_mid_read_ns={"x": 10}, checks={"1": coded},
                     status="done" if coded else "incomplete", api_reply_downgraded=True)
            r["messages"] = p.x._merge_round_messages(r, [dict(prior, time="4", _read_ns=20)], [])
            r["api_window"] = _r22_window(20)
            assert r["api_read_proofs"]["x"]["10"] == p.x._api_row_digest(prior)
            assert r["api_mid_state"]["x"]["winner_ns"] == 10
            r["api_edits"]["x"]["base"][2] = 11
        if extra == "before":
            _r37_read(p, channel, 30, 3, p.draft + " later")
        _r37_read(p, channel, 10, 5, p.draft if coded else p.answer)
        if extra == "after":
            _r37_read(p, channel, 30, 3, p.draft + " later")
        assert p.x.cmd_wait(p.tid, 0, 60) == int(not coded)
        r = p.state()
        assert r["api_read_proofs"]["x"]["10"] is None
        assert r["api_mid_state"]["x"]["winner_ns"] == 20
        assert r["messages"] == [dict(prior, time="4")] and r["checks"]["1"] == coded


def test_r39_late_winner_does_not_erase_withdrawal_clock(tmp_path, monkeypatch):
    import itertools

    for channel, coded in itertools.product(("file", "backup", "direct"), (False, True)):
        p = _r37_empty(tmp_path, monkeypatch)
        removed = (p.answer if coded else p.draft) + " stale-only"
        _r37_read(p, channel, 10, 6, removed)
        for seq, stamp, body in ((20, 7, ""), (15, 8, p.answer + " late"), (30, 6, removed), (40, 9, p.answer)):
            _r37_read(p, channel, seq, stamp, body)
            r = p.state()
            assert "stale-only" not in json.dumps(r)
            assert "stale-only" not in Path(p.x.load_task(p.tid)["doc"]).read_text(encoding="utf-8")
            assert p.x._retired_api_proof(r["api_edits"]["x"]["withdrawals"], 20) == "7"
            if seq in (15, 30):
                assert r["messages"] == [dict(p.saved, time="8", text=p.answer + " late")]
        assert r["messages"] == [dict(p.saved, time="9")] and r["checks"]["1"]


def test_r39_interleaved_clear_uses_exact_compressed_coordinate(tmp_path, monkeypatch):
    for channel in ("file", "backup", "direct"):
        p = _r37_empty(tmp_path, monkeypatch)
        for event in ((5, 9, p.draft + " old-U"), (10, 7, ""), (20, 7, ""), (30, 7, ""),
                      (25, 8, p.answer), (15, 7, p.answer + " old-C")):
            _r37_read(p, channel, *event)
        r = p.state()
        assert [10, 30, 10] in [run[:3] for run in r["api_edits"]["x"]["runs"]]
        assert r["api_mid_state"]["x"]["effective_clear"] == [20, "7"]
        assert r["messages"] == [dict(p.saved, time="8")] and r["checks"]["1"]
        assert "old-U" not in json.dumps(r) and "old-C" not in json.dumps(r)

    # Also check a trillion points with a disputed endpoint and a real gap.
    with monkeypatch.context() as mp:
        mp.setattr(p.x, "_sample_coords", lambda span: pytest.fail("expanded formula span"))
        end = 10**13
        for span, previous in (([10, end, 10, 0, 10**12], end - 10),
                               ([10, end - 1, [9, 11], 0, 10**12], end - 10)):
            assert p.x._api_span_edge(span, {}, end - 2) == previous
            assert p.x._api_span_edge(span, {str(span[1]): None}, end) == previous
            assert p.x._api_span_edge(span, {}, 9) is None


def test_r39_frontier_restores_a_proven_independent_body_after_eviction(tmp_path, monkeypatch):
    import itertools

    for channel, n in itertools.product(("file", "backup", "direct"), (24, 25)):
        p = _r37_empty(tmp_path, monkeypatch)
        independent = p.draft + " high"
        _r37_read(p, channel, 10, 100, independent)
        _r37_read(p, channel, 20, 90, p.answer)
        for i in range(n):
            _r37_read(p, channel, 30 + i, 3 + i, p.draft)
        r = p.state()
        assert "10" not in r["api_edits"]["x"]["alternatives"]
        assert r["api_mid_state"]["x"]["frontier"][0][1]["text"] == independent
        _r37_read(p, channel, 20, 90, p.answer + " changed")
        r = p.state()
        assert r["api_read_proofs"]["x"]["20"] is None and r["api_mid_state"]["x"]["winner_ns"] == 10
        assert r["messages"] == [dict(p.saved, time="100", text=independent)] and not r["checks"]["1"]
        assert len(r["api_edits"]["x"].get("alternatives", {})) <= 24


def _r41_commit(p, channel, event):
    # Direct commits must be checked before a second wait has a chance to repair them.
    rc = _r37_read(p, channel, *event, batch=channel == "direct")
    return p.x.exit_for(p.state()) if channel == "direct" else rc


def test_r41_unpaired_idle_lease_preserves_unlisted_orphan(tmp_path, monkeypatch):
    import contextlib
    import itertools

    modes = ("full", "scan-only", "both", "missing", "busy", "persist")
    for channel, mode in itertools.product(("file", "backup", "direct"), modes):
        p = _r24_finished(tmp_path / channel / mode, monkeypatch)
        _r24_publish(p, 20, rows=[dict(p.saved, _read_ns=20, time="8", text=p.draft)])
        page, = p.x._receipts(p.tid, p.state())
        lease = page.with_suffix(".lease")
        lease.touch()  # Interrupted cleanup: real page, free lock inode.
        scan, listing, lstat = os.scandir, os.listdir, Path.lstat
        faults = []

        @contextlib.contextmanager
        def omit(folder):
            with scan(folder) as entries:
                yield (e for e in entries if folder != p.x.TASKS or mode == "full" or e.name != page.name)

        def partial(folder):
            names = listing(folder)
            if folder == p.x.TASKS and mode not in ("full", "scan-only"):
                return [n for n in names if n != page.name]
            return names

        def metadata(path, *args, **kw):
            if path == page and (mode == "persist" or (mode in ("missing", "busy") and not faults)):
                faults.append(mode)
                if mode == "missing":
                    raise FileNotFoundError("metadata not yet visible")
                raise OSError("busy page metadata")
            return lstat(path, *args, **kw)

        with monkeypatch.context() as mp:
            mp.setattr(os, "scandir", omit)
            mp.setattr(os, "listdir", partial)
            mp.setattr(Path, "lstat", metadata)
            rc = _r41_commit(p, channel, (40, 6, p.answer))
        r = p.state()
        assert rc == 1 and r["status"] == "incomplete"
        if mode == "persist":
            assert len(faults) >= 2 and page.exists() and lease.exists()
            assert page.name in r["api_deferred_names"] and r["api_window"]["read_ns"] < 20
        else:
            assert r["api_window"]["read_ns"] == 40 and not r["checks"]["1"]
            assert r["messages"] == [dict(p.saved, time="8", text=p.draft)]
        assert p.x.cmd_wait(p.tid, 0, 60) == 1
        r = p.state()
        assert r["api_window"]["read_ns"] == 40 and not r["checks"]["1"]
        assert r["messages"] == [dict(p.saved, time="8", text=p.draft)]
        assert not page.exists() and not lease.exists() and not r.get("api_deferred_names")


def _r41_redacted(p):
    assert "r41-removed" not in p.x.task_path(p.tid).read_text(encoding="utf-8")
    assert "r41-removed" not in Path(p.x.load_task(p.tid)["doc"]).read_text(encoding="utf-8")


def test_r41_equal_clock_echo_precedes_real_withdrawal(tmp_path, monkeypatch):
    import itertools

    channels = ("file", "backup", "direct")
    for channel, coded, mode in itertools.product(channels, (False, True),
                                                  ("before", "late", "alias", "older", "same-correction")):
        p = _r37_empty(tmp_path, monkeypatch)
        removed = (p.answer if coded else p.draft) + " r41-removed"
        stamp = 6 if mode == "older" else 7
        echo = (12, "1970-01-01T08:00:07+08:00" if mode == "alias" else stamp, removed)
        revised = (15, 8, p.answer + " revised")
        _r41_commit(p, channel, (10, stamp, removed))
        tail = (echo, revised) if mode == "before" else (revised, echo)
        if mode == "same-correction":
            tail = ((30, "7.0", p.answer + " revised"),)
        for event in ((20, 7, ""), *tail, (40, 9, p.answer)):
            _r41_commit(p, channel, event)
            _r41_redacted(p)
            if event[0] in (15, 30):
                assert p.state()["messages"][0]["text"] == event[2]
        assert p.x.cmd_wait(p.tid, 0, 60) == 0
        assert p.state()["messages"] == [dict(p.saved, time="9")]


def test_r41_withdrawal_interior_survives_both_endpoint_disputes(tmp_path, monkeypatch):
    import itertools

    modes = ("regular", "ordered", "irregular", "keep20", "keep40")
    for channel, coded, mode in itertools.product(("file", "backup", "direct"), (False, True), modes):
        p = _r37_empty(tmp_path, monkeypatch)
        removed = (p.answer if coded else p.draft) + " r41-removed"
        middle = 31 if mode == "irregular" else 30
        events = [(10, 9, p.draft), (20, 7, ""), (middle, 7, ""), (40, 7, ""), (15, 7, p.answer)]
        if mode == "ordered":
            events.sort()
        if not coded:
            events.insert(0, (5, 6, removed))
        for event in events:
            _r41_commit(p, channel, event)
        r = p.state()
        assert r["api_mid_state"]["x"]["effective_clear"] == [40, "7"]
        clears = r["api_edits"]["x"]["withdrawals"]
        assert p.x._retired_api_proof(clears, middle) == "7"
        assert p.x._retired_api_proof(clears, middle + 1) is None
        _r41_redacted(p)
        if coded:
            _r41_commit(p, channel, (5, 6, removed))
            _r41_redacted(p)
        for seq, stamp, text in ((16, 8, p.answer + " revised"), (20, 4, p.draft),
                                 (40, 4, p.draft), (65, 6, removed), (70, 10, p.answer)):
            if mode != f"keep{seq}":
                _r41_commit(p, channel, (seq, stamp, text))
                _r41_redacted(p)
        r = p.state()
        assert r["api_read_proofs"]["x"]["5"] == r["api_read_proofs"]["x"]["65"]
        assert r["api_mid_state"]["x"]["winner_ns"] == 70 and not r.get("api_conflicts")
        assert p.x.cmd_wait(p.tid, 0, 60) == 0 and r == p.state()


def test_r41_compressed_clear_evidence_keeps_exact_gaps(tmp_path, monkeypatch):
    p = _r37_empty(tmp_path, monkeypatch)
    for coords in ([10, 20, 30, 40, 50], [10, 21, 30, 37, 42],
                   [10, 20, 33, 43, 56, 66, 79], [10, 12, 19, 30, 34, 64, 90]):
        span = p.x._pack_api_coords(coords)
        for first, after in enumerate(coords[:-1]):
            for last in range(first + 1, len(coords)):
                part = p.x._api_clear_segment(span, after, coords[last])
                assert list(p.x._sample_coords(part)) == coords[first + 1:last + 1]
    with monkeypatch.context() as mp:
        mp.setattr(p.x, "_sample_coords", lambda span: pytest.fail("expanded formula span"))
        n = 10**12
        for span in ([10, n * 10, 10, 0, n], [10, n * 10 - 1, [9, 11], 0, n]):
            part = p.x._api_clear_segment(span, 25, n * 10 - 10)
            assert part[0] == 30 and part[4] == n - 3
            assert p.x._api_span_edge(part, {}, 29) is None
            assert p.x._api_span_edge(part, {}, n * 10) == n * 10 - 10


def test_r41_disputed_clear_does_not_erase_a_valid_equal_time_replacement(tmp_path, monkeypatch):
    for channel in ("file", "backup", "direct"):
        p = _r37_empty(tmp_path, monkeypatch)
        for event in ((10, 6, p.draft), (20, 7, ""), (40, "7.00", ""), (15, 8, p.answer),
                      (40, 5, p.draft), (30, "1970-01-01T00:00:07Z", p.draft + " valid")):
            _r41_commit(p, channel, event)
        r = p.state()
        assert r["api_read_proofs"]["x"]["40"] is None
        assert r["api_edits"]["x"]["alternatives"]["30"]["text"] == p.draft + " valid"
        assert r["messages"] == [dict(p.saved, time="8")]


def test_r41_managed_upgrades_recognize_prior_revisions(tmp_path, monkeypatch):
    import hashlib
    from cosmos_mcp.core import dot_agent_plugin

    prior = dot_agent_plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]
    assert "e31cc04ad1857914fc089533e4f6a169ffadfea71aaee2d151ed99976f340372" in prior
    assert "9e206caa10373afea1e83f833254aaa05332fe928c1256a8fbc01ce3e2465430" in prior
    assert hashlib.sha256(DOTCTL_PATH.read_bytes()).hexdigest() not in prior


def _r43_hidden_orphan(p, channel, fault, *, scan_only=False):
    import contextlib

    with p.x.task_txn(p.tid) as task:
        task["rounds"][0]["api_window"] = _r22_window(5)
    _r24_publish(p, 20, rows=[dict(p.saved, _read_ns=20, time="8", text=p.draft)])
    page, = p.x._receipts(p.tid, p.state())
    lease = page.with_suffix(".lease")
    lease.touch()
    assert not p.x._receipt_live(page)
    scan, listing = os.scandir, os.listdir
    lstat, stat, fdopen, pathopen = Path.lstat, os.stat, os.open, Path.open
    failures, probes = [], []

    @contextlib.contextmanager
    def omit(folder):
        with scan(folder) as entries:
            yield (e for e in entries if folder != p.x.TASKS or e.name != page.name)

    def partial(folder):
        names = listing(folder)
        if folder == p.x.TASKS and not scan_only:
            return [name for name in names if name != page.name]
        return names

    def lease_fault(path, operation):
        if path == lease and fault == operation and len(failures) < 2:
            failures.append(operation)
            raise OSError("temporarily busy lease")

    def metadata(path, *args, **kw):
        lease_fault(path, "lstat")
        if path == page and fault == "page":
            if probes:
                probes.append("miss")
                raise FileNotFoundError("temporary page miss")
            result = lstat(path, *args, **kw)
            probes.append("seen")
            return result
        return lstat(path, *args, **kw)

    def open_lease(path, *args, **kw):
        lease_fault(path, "open")
        return pathopen(path, *args, **kw)

    def hide_after_proof(original):
        def probe(path, *args, **kw):
            if path == page and probes:
                raise FileNotFoundError("page disappeared after positive metadata")
            return original(path, *args, **kw)
        return probe

    with p.mp.context() as mp:
        mp.setattr(os, "scandir", omit)
        mp.setattr(os, "listdir", partial)
        mp.setattr(Path, "lstat", metadata)
        mp.setattr(Path, "open", open_lease)
        mp.setattr(os, "stat", hide_after_proof(stat))
        mp.setattr(os, "open", hide_after_proof(fdopen))
        rc = _r41_commit(p, channel, (40, 6, p.answer))
    if fault == "page":
        assert probes == ["seen", "miss", "miss"]
    else:
        assert failures == [fault, fault]
    r = p.state()
    assert (rc, r["status"], r["api_window"]["read_ns"]) == (1, "incomplete", 5)
    assert r["checks"]["1"] and r["messages"] == [p.saved]
    assert page.exists() and lease.exists() and page.name in r["api_deferred_names"]
    if channel == "direct":
        assert r["api_pending"]["blocked_ns"] == 20 and r["api_pending"]["window"]["read_ns"] == 40
    else:
        assert len(r["api_deferred_names"]) == 2
    # The setup rejects any GET. A second, fault-free wait must drain both pages.
    assert p.x.cmd_wait(p.tid, 0, 60) == 1
    r = p.state()
    assert r["status"] == "incomplete" and r["api_window"]["read_ns"] == 40 and not r["checks"]["1"]
    assert r["messages"] == [dict(p.saved, time="8", text=p.draft)]
    assert not page.exists() and not lease.exists() and not p.x._receipts(p.tid, r)
    assert not any(r.get(k) for k in ("api_pending", "api_deferred_names", "api_receipt_backup"))


def test_r43_unverified_lease_cannot_certify_old_done(tmp_path, monkeypatch):
    import itertools

    for channel, scan_only, fault in itertools.product(("file", "backup"), (False, True), ("lstat", "open")):
        p = _r24_finished(tmp_path / channel / str(scan_only) / fault, monkeypatch)
        _r43_hidden_orphan(p, channel, fault, scan_only=scan_only)


def test_r43_positive_orphan_probe_survives_both_read_misses(tmp_path, monkeypatch):
    for channel in ("file", "backup", "direct"):
        _r43_hidden_orphan(_r24_finished(tmp_path / channel, monkeypatch), channel, "page")


def test_r43_unstamped_withdrawal_scrubs_late_echo(tmp_path, monkeypatch):
    import itertools

    for channel, coded in itertools.product(("file", "backup", "direct"), (False, True)):
        p = _r37_empty(tmp_path / channel / str(coded), monkeypatch)
        removed = (p.answer if coded else p.draft) + " r43-removed"
        revised = p.answer + " revised"
        _r41_commit(p, channel, (10, "", removed))
        for event in ((20, "", ""), (15, 8, revised), (12, "", removed), (40, 9, p.answer)):
            rc = _r41_commit(p, channel, event)
            r = p.state()
            seq = event[0]
            assert r["api_window"]["read_ns"] == max(seq, 20)
            assert (rc, r["status"], r["checks"]["1"]) == (
                (1, "incomplete", False) if seq == 20 else (0, "done", True))
            assert not r.get("api_deferred_names")
            if seq in (15, 12):
                assert r["messages"] == [dict(p.saved, time="8", text=revised)]
            edits = r["api_edits"]["x"]
            assert "12" not in edits.get("alternatives", {})
            assert all("r43-removed" not in run[4]["text"] for run in edits["runs"])
            assert "r43-removed" not in p.x.task_path(p.tid).read_text(encoding="utf-8")
            assert "r43-removed" not in Path(p.x.load_task(p.tid)["doc"]).read_text(encoding="utf-8")
        assert p.x.cmd_wait(p.tid, 0, 60) == 0 and p.state()["messages"] == [dict(p.saved, time="9")]


def test_r43_unstamped_clear_is_neither_epoch_nor_a_permanent_barrier(tmp_path, monkeypatch):
    import itertools

    for channel, (seq, stamp) in itertools.product(("file", "backup", "direct"), ((15, 0), (15, -1), (30, ""))):
        p = _r37_empty(tmp_path / channel / str(stamp), monkeypatch)
        for event in ((10, "", p.draft), (20, "", ""), (seq, stamp, p.answer)):
            _r41_commit(p, channel, event)
        r = p.state()
        assert r["messages"] == [dict(p.saved, time=str(stamp))] and r["checks"]["1"]
        _r41_commit(p, channel, (40, 9, p.answer + " later"))
        assert p.state()["api_edits"]["x"]["alternatives"][str(seq)]["text"] == p.answer


def test_r43_managed_upgrade_recognizes_r41(tmp_path, monkeypatch):
    import hashlib
    from cosmos_mcp.core import dot_agent_plugin

    prior = dot_agent_plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]
    assert "c98403335ffb9332b04e34c1ea381fde0b7c57f8084d6a4e0377399297396dd1" in prior
    assert hashlib.sha256(DOTCTL_PATH.read_bytes()).hexdigest() not in prior
