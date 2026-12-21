"""Unit tests for DotWeb2PC multi-account pool & quota-limit failover."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cosmos_mcp.core.dot_account_pool import (
    activate_account,
    build_launch_spec,
    delete_account,
    detect_quota_exhausted,
    get_pool_status,
    launch_account_browser,
    recover_account,
    report_limit,
    report_quota_exhausted,
    resolve_active_account,
    set_account_window_state,
    stop_inactive_automation_accounts,
    update_pool_settings,
    upsert_account,
)
from cosmos_mcp.core.dot_account_pool import _snap_firefox_common_dir as _real_snap_firefox_common_dir
from cosmos_mcp.core.dot_account_pool import _ensure_linux_gui_env as _real_ensure_linux_gui_env


@pytest.fixture(autouse=True)
def _host_independent_launch():
    """Keep results independent of this machine's Firefox snap, VM, open ports and default builtin browser."""
    from cosmos_mcp.core import builtin_browser as bb
    from cosmos_mcp.core import dot_account_pool as dap

    mp = pytest.MonkeyPatch()
    mp.setattr(dap, "_snap_firefox_common_dir", lambda: None)
    mp.setattr(dap, "_running_in_vm", lambda: False)
    mp.setattr(dap, "_debug_port_in_use", lambda port: False)
    mp.setattr(dap, "_AUTO_MINIMIZE_WAIT_SECONDS", 0.0)
    mp.setattr(dap, "_LAUNCH_EARLY_EXIT_SECONDS", 0.0)
    mp.setattr(dap, "_ensure_linux_gui_env", lambda: {})
    mp.setattr(bb, "get_builtin_executable", lambda state_dir=None: None)
    with dap._WINDOW_STATES_LOCK:
        dap._WINDOW_STATES.clear()
    yield mp
    mp.undo()
    with dap._WINDOW_STATES_LOCK:
        dap._WINDOW_STATES.clear()


def test_crud_and_auto_port_assignment(tmp_path: Path) -> None:
    initial = get_pool_status(tmp_path)
    assert initial["ok"] is True
    assert initial["accounts"] == []
    assert initial["active_account"] is None
    assert initial["next_suggested_port"] == 9333
    assert resolve_active_account(tmp_path) is None

    # Create first account: auto-assigned port 9333 and becomes active by default.
    r1 = upsert_account(
        tmp_path,
        {
            "label": "主力号",
            "browser": "firefox",
            "profile_dir": "/tmp/dot-profiles/main",
        },
    )
    assert r1["ok"] is True
    acc1 = r1["account"]
    assert acc1["debug_port"] == 9333
    assert acc1["status"] == "active"

    # Create second account: auto-assigned port 9334 and defaults to ready.
    r2 = upsert_account(
        tmp_path,
        {
            "label": "备用号 1",
            "browser": "chrome",
            "profile_dir": "/tmp/dot-profiles/backup-1",
        },
    )
    acc2 = r2["account"]
    assert acc2["debug_port"] == 9334
    assert acc2["status"] == "ready"

    # Update existing account without triggering self port-conflict.
    r2_edit = upsert_account(
        tmp_path,
        {
            "id": acc2["id"],
            "label": "备用号 1（已改名）",
            "browser": "edge",
            "profile_dir": "/tmp/dot-profiles/backup-1-edge",
            "debug_port": 9334,
            "priority": 5,
        },
    )
    assert r2_edit["account"]["label"] == "备用号 1（已改名）"
    assert r2_edit["account"]["browser"] == "edge"
    assert r2_edit["account"]["priority"] == 5

    # Resolve active account returns clean target parameters plus computed launch fields.
    active = resolve_active_account(tmp_path)
    assert active is not None
    assert {
        k: active[k]
        for k in ("id", "label", "browser", "profile_dir", "debug_port", "status")
    } == {
        "id": acc1["id"],
        "label": "主力号",
        "browser": "firefox",
        "profile_dir": "/tmp/dot-profiles/main",
        "debug_port": 9333,
        "status": "active",
    }
    assert active["isolation_supported"] is True
    assert "-no-remote" in active["launch_command"]
    assert "/tmp/dot-profiles/main" in active["launch_command"]
    assert active["launch_warning"] == ""

    # Delete second account.
    del_res = delete_account(tmp_path, acc2["id"])
    assert del_res["ok"] is True
    assert del_res["deleted_id"] == acc2["id"]
    assert del_res["pool"]["summary"]["total"] == 1
    assert del_res["pool"]["next_suggested_port"] == 9334

    with pytest.raises(ValueError, match="未找到"):
        delete_account(tmp_path, "nonexistent")


def test_port_validation_and_conflict_rejection(tmp_path: Path) -> None:
    upsert_account(tmp_path, {"label": "号 A", "debug_port": 9333})

    # Duplicate port rejected.
    with pytest.raises(ValueError, match="占用"):
        upsert_account(tmp_path, {"label": "号 B", "debug_port": 9333})

    # Out-of-range and invalid ports rejected.
    for bad_port in (0, 80, 1023, 65536, -1, True, "abc"):
        with pytest.raises(ValueError, match="端口"):
            upsert_account(tmp_path, {"label": "号 C", "debug_port": bad_port})

    # Auto-assign skips occupied port 9333 and picks 9334.
    r = upsert_account(tmp_path, {"label": "号 D"})
    assert r["account"]["debug_port"] == 9334


def test_rejects_plaintext_credentials(tmp_path: Path) -> None:
    for bad_key in ("password", "cookie", "cookies", "session_token", "access_token", "token"):
        with pytest.raises(ValueError, match="安全"):
            upsert_account(tmp_path, {"label": "非法槽位", bad_key: "secret-value"})


@pytest.mark.parametrize(
    "sample,expected_exhausted",
    [
        ("You've reached your usage limit for GPT-6.3. Your limit resets at 14:00.", True),
        ("You have hit the current usage cap, please wait.", True),
        ("Error 429: Too many requests. Try again later.", True),
        ("HTTP 429 rate limited", True),
        ("You reached your weekly usage limit.", True),
        ("已达到使用上限，请 5 小时后再试。", True),
        ("当前账号额度已用完，请切换账号。", True),
        ("配额不足，无法继续发送消息。", True),
        ("该模型本周周限额已达上限。", True),
        ("触发 5小时限额，请稍后再试。", True),
        ("一切正常，任务已完成，共修改 3 个文件。", False),
        ("Build succeeded in 4.29 seconds.", False),
        ("", False),
    ],
)
def test_detect_quota_exhausted_en_and_zh(sample: str, expected_exhausted: bool) -> None:
    res = detect_quota_exhausted(sample)
    assert res["exhausted"] is expected_exhausted
    if expected_exhausted:
        assert res["matched_pattern"] != ""
        assert res["suggested_cooldown_minutes"] > 0
    else:
        assert res["matched_pattern"] == ""
        assert res["suggested_cooldown_minutes"] == 0


def test_auto_switch_rotation_and_priority_order(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)
    a1 = upsert_account(tmp_path, {"label": "主力号", "priority": 1}, now=t0)["account"]
    a2 = upsert_account(tmp_path, {"label": "备用低优", "priority": 20}, now=t0)["account"]
    a3 = upsert_account(tmp_path, {"label": "备用高优", "priority": 5}, now=t0)["account"]
    a4 = upsert_account(tmp_path, {"label": "禁用号", "priority": 0, "status": "disabled"}, now=t0)["account"]

    assert a1["status"] == "active"
    assert a4["status"] == "disabled"

    # First limit hit on a1 -> skips disabled a4, switches to highest-priority ready a3.
    res1 = report_quota_exhausted(tmp_path, reason="5小时限额", now=t0 + timedelta(minutes=1))
    assert res1["switched"] is True
    assert res1["previous_account"]["id"] == a1["id"]
    assert res1["previous_account"]["status"] == "cooldown"
    assert res1["previous_account"]["limit_hit_count"] == 1
    assert res1["active_account"]["id"] == a3["id"]
    assert res1["remaining_ready"] == 1  # only a2 remains ready

    # Second limit hit on active a3 -> switches to a2.
    res2 = report_quota_exhausted(tmp_path, reason="usage cap", now=t0 + timedelta(minutes=2))
    assert res2["switched"] is True
    assert res2["previous_account"]["id"] == a3["id"]
    assert res2["active_account"]["id"] == a2["id"]
    assert res2["remaining_ready"] == 0

    # Third limit hit on a2 -> no ready accounts left (a4 is disabled, a1/a3 cooling down).
    res3 = report_quota_exhausted(tmp_path, reason="429", now=t0 + timedelta(minutes=3))
    assert res3["switched"] is False
    assert res3["active_account"] is None
    assert res3["remaining_ready"] == 0
    assert "无其他待命账号" in res3["message"]


def test_cooldown_auto_recovery_and_manual_controls(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)
    a1 = upsert_account(tmp_path, {"label": "号 1"}, now=t0)["account"]
    a2 = upsert_account(tmp_path, {"label": "号 2"}, now=t0)["account"]

    # Put a1 into 60-minute cooldown -> switches to a2.
    res = report_quota_exhausted(tmp_path, cooldown_minutes=60, now=t0)
    assert res["switched"] is True
    assert res["active_account"]["id"] == a2["id"]

    # Before 60 minutes, a1 is still cooling down.
    mid = get_pool_status(tmp_path, now=t0 + timedelta(minutes=30))
    a1_mid = next(acc for acc in mid["accounts"] if acc["id"] == a1["id"])
    assert a1_mid["status"] == "cooldown"

    # At/after 60 minutes, a1 auto-recovers to ready.
    after = get_pool_status(tmp_path, now=t0 + timedelta(minutes=61))
    a1_after = next(acc for acc in after["accounts"] if acc["id"] == a1["id"])
    assert a1_after["status"] == "ready"
    assert a1_after["cooldown_until"] is None

    # Put a2 into cooldown, then manually recover a2, then manually activate a1 -> a2.
    report_quota_exhausted(tmp_path, account_id=a2["id"], cooldown_minutes=300, now=t0 + timedelta(minutes=62))
    rec = recover_account(tmp_path, a2["id"], now=t0 + timedelta(minutes=63))
    assert rec["account"]["status"] == "ready"
    assert rec["account"]["cooldown_until"] is None

    # Manual activate on a cooling account also clears its cooldown.
    report_quota_exhausted(tmp_path, account_id=a2["id"], cooldown_minutes=300, now=t0 + timedelta(minutes=64))
    act = activate_account(tmp_path, a2["id"], now=t0 + timedelta(minutes=65))
    assert act["active_account"]["id"] == a2["id"]
    assert act["active_account"]["status"] == "active"
    assert act["active_account"]["cooldown_until"] is None

    # Disabled account cannot be activated directly until recovered/enabled.
    a3 = upsert_account(tmp_path, {"label": "禁用号", "status": "disabled"}, now=t0 + timedelta(minutes=66))["account"]
    with pytest.raises(ValueError, match="已禁用"):
        activate_account(tmp_path, a3["id"], now=t0 + timedelta(minutes=66))


def test_report_limit_with_text_detection_and_auto_switch_off(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)
    a1 = upsert_account(tmp_path, {"label": "号 1"}, now=t0)["account"]
    a2 = upsert_account(tmp_path, {"label": "号 2"}, now=t0)["account"]

    # Non-limit text does not trigger cooldown or switch.
    no_hit = report_limit(tmp_path, {"text": "Everything looks good!"}, now=t0)
    assert no_hit["switched"] is False
    assert no_hit["detected"]["exhausted"] is False
    assert no_hit["active_account"]["id"] == a1["id"]

    # Turn auto_switch off and send limit text -> enters cooldown without switching.
    settings_res = update_pool_settings(tmp_path, {"auto_switch": False, "default_cooldown_minutes": 180})
    assert settings_res["settings"]["auto_switch"] is False
    assert settings_res["settings"]["default_cooldown_minutes"] == 180

    hit_no_switch = report_limit(
        tmp_path,
        {"text": "You've reached your usage limit. Limit resets in 5 hours."},
        now=t0 + timedelta(minutes=1),
    )
    assert hit_no_switch["detected"]["exhausted"] is True
    assert hit_no_switch["switched"] is False
    assert hit_no_switch["previous_account"]["id"] == a1["id"]
    assert hit_no_switch["active_account"] is None
    assert hit_no_switch["remaining_ready"] == 1

    # Re-enable auto_switch and activate a2 -> next report_limit switches to recovered a1.
    update_pool_settings(tmp_path, {"auto_switch": True})
    recover_account(tmp_path, a1["id"], now=t0 + timedelta(minutes=2))
    activate_account(tmp_path, a2["id"], now=t0 + timedelta(minutes=2))

    hit_switch = report_limit(tmp_path, {"text": "当前账号额度已用完"}, now=t0 + timedelta(minutes=3))
    assert hit_switch["switched"] is True
    assert hit_switch["active_account"]["id"] == a1["id"]


def test_persistence_and_concurrent_atomic_writes(tmp_path: Path) -> None:
    pool_file = tmp_path / "dot_account_pool.json"

    def _create_slot(idx: int) -> dict:
        return upsert_account(
            tmp_path,
            {
                "label": f"并发号-{idx}",
                "browser": "firefox",
                "profile_dir": f"/tmp/dot-profiles/slot-{idx}",
                "debug_port": 9400 + idx,
            },
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(_create_slot, range(16)))

    assert len(results) == 16
    assert pool_file.is_file()

    # File on disk must be valid JSON with all 16 distinct accounts and no corruption.
    raw = json.loads(pool_file.read_text(encoding="utf-8"))
    assert len(raw["accounts"]) == 16
    ports = {acc["debug_port"] for acc in raw["accounts"]}
    assert ports == {9400 + i for i in range(16)}

    status = get_pool_status(tmp_path)
    assert status["summary"]["total"] == 16
    assert status["summary"]["active"] == 1
    assert status["summary"]["ready"] == 15


def test_detect_quota_exhausted_tight_boundaries() -> None:
    # Ordinary mentions of "429" or "限额" must not false-positive.
    assert detect_quota_exhausted("See line 429 in studio.js")["exhausted"] is False
    assert detect_quota_exhausted("多号池与限额自动切换说明")["exhausted"] is False
    # Real quota / HTTP 429 signals must still match.
    assert detect_quota_exhausted("HTTP 429 Too Many Requests")["exhausted"] is True
    assert detect_quota_exhausted("status: 429")["exhausted"] is True
    assert detect_quota_exhausted("当前账号已达到限额，请稍后重试")["exhausted"] is True
    assert detect_quota_exhausted("You've reached your usage limit")["exhausted"] is True


def test_resolve_active_account_promotes_recovered_slot(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    acc = upsert_account(
        tmp_path,
        {"label": "唯一号", "browser": "firefox", "profile_dir": "/tmp/p-only"},
        now=t0,
    )["account"]
    res = report_quota_exhausted(tmp_path, acc["id"], reason="limit", cooldown_minutes=30, now=t0)
    assert res["switched"] is False
    assert resolve_active_account(tmp_path, now=t0 + timedelta(minutes=10)) is None
    # Once cooldown expires, resolve_active_account promotes the recovered slot automatically.
    promoted = resolve_active_account(tmp_path, now=t0 + timedelta(minutes=31))
    assert promoted is not None
    assert promoted["id"] == acc["id"]
    assert promoted["status"] == "active"


def test_studio_http_dot_pool_routes_csrf_and_bearer_auth(tmp_path: Path) -> None:
    from starlette.testclient import TestClient
    from cosmos_mcp.core.config import ensure_initialized
    from cosmos_mcp.launcher.app import create_standalone_app

    st_dir = tmp_path / "state"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    init_info = ensure_initialized(st_dir, public_url="", workspace_roots=[str(ws_dir)])
    port = 18942
    app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
    local_token = str(
        init_info.get("local_api_token")
        or json.loads((st_dir / "secrets" / "auth.json").read_text(encoding="utf-8")).get("local_api_token")
        or ""
    )
    assert local_token

    with TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53123)) as client:
        # Unauthenticated requests must be rejected with 403.
        assert client.get("/api/studio/dot-pool").status_code == 403
        assert client.get("/api/studio/dot-pool/active").status_code == 403

        csrf = client.get("/api/studio/state").json()["csrf_token"]
        csrf_headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}
        bearer_headers = {"Authorization": f"Bearer {local_token}"}

        # Create 2 accounts via Studio CSRF headers.
        r1 = client.post(
            "/api/studio/dot-pool/accounts",
            headers=csrf_headers,
            json={"label": "主力号", "browser": "firefox", "profile_dir": "/tmp/http-p1"},
        )
        assert r1.status_code == 200
        a1_id = r1.json()["account"]["id"]

        r2 = client.post(
            "/api/studio/dot-pool/accounts",
            headers=csrf_headers,
            json={"label": "备用号", "browser": "chrome", "profile_dir": "/tmp/http-p2"},
        )
        assert r2.status_code == 200
        a2_id = r2.json()["account"]["id"]

        # Local CLI (dotctl.py) authenticates via Bearer local_api_token.
        active_resp = client.get("/api/studio/dot-pool/active", headers=bearer_headers)
        assert active_resp.status_code == 200
        assert active_resp.json()["account"]["id"] == a1_id

        # Report limit via Bearer token triggers automatic failover to a2.
        rl_resp = client.post(
            "/api/studio/dot-pool/report-limit",
            headers=bearer_headers,
            json={"account_id": a1_id, "text": "You've reached your usage limit"},
        )
        assert rl_resp.status_code == 200
        assert rl_resp.json()["switched"] is True
        assert rl_resp.json()["active_account"]["id"] == a2_id

        # Missing account slot must return HTTP 404.
        assert client.delete("/api/studio/dot-pool/accounts/nonexistent", headers=csrf_headers).status_code == 404
        assert client.delete(f"/api/studio/dot-pool/accounts/{a1_id}", headers=csrf_headers).status_code == 200


def test_bundled_dotctl_studio_pool_bearer_integration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    dotctl_path = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/bundled/dot_agent/dotctl.py"
    spec = importlib.util.spec_from_file_location("bundled_dotctl_testmod", dotctl_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Verify _resolve_studio_token picks up local_api_token from DOTWEB2PC_STATE_DIR/secrets/auth.json.
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    (secrets_dir / "auth.json").write_text(json.dumps({"local_api_token": "tok_test_123"}), encoding="utf-8")
    monkeypatch.setenv("DOTWEB2PC_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(mod, "STUDIO_TOKEN", "")
    assert mod._resolve_studio_token() == "tok_test_123"

    # Verify _studio_api_request sends Bearer token to /api/studio/dot-pool/active and /report-limit.
    captured: list[tuple[str, str, dict, str | None]] = []

    class _FakeResp:
        def __init__(self, body: dict):
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=3):
        hdrs = {k.lower(): v for k, v in req.header_items()}
        body = req.data.decode("utf-8") if req.data else None
        captured.append((req.get_method(), req.full_url, hdrs, body))
        if req.full_url.endswith("/active"):
            return _FakeResp({"ok": True, "account": {"id": "acc1", "debug_port": 9334}})
        return _FakeResp({"ok": True, "switched": True, "active_account": {"id": "acc2", "label": "备用号", "debug_port": 9335}})

    monkeypatch.setattr(mod.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(mod, "STUDIO_URL", "http://127.0.0.1:18099")
    monkeypatch.setattr(mod, "ACCOUNT_ID", "acc1")

    acct = mod._lookup_active_studio_account("http://127.0.0.1:18099")
    assert acct["debug_port"] == 9334
    res = mod._report_studio_quota_limit(text="You've reached your usage limit", reason="test")
    assert res and res["switched"] is True
    assert len(captured) == 2
    assert captured[0][1] == "http://127.0.0.1:18099/api/studio/dot-pool/active"
    assert captured[0][2]["authorization"] == "Bearer tok_test_123"
    assert captured[1][1] == "http://127.0.0.1:18099/api/studio/dot-pool/report-limit"
    assert captured[1][2]["authorization"] == "Bearer tok_test_123"


def test_auto_isolated_profile_dir_and_clean_disk_json(tmp_path: Path) -> None:
    # New account with empty/omitted profile_dir gets auto-assigned <state_dir>/dot_profiles/slot_<full_uid>.
    r1 = upsert_account(tmp_path, {"label": "自动隔离号 1", "browser": "firefox", "profile_dir": ""})
    acc1 = r1["account"]
    expected1 = str((tmp_path / "dot_profiles" / ("slot_" + acc1["slot_uid"])).resolve())
    assert acc1["profile_dir"] == expected1
    assert acc1["isolation_supported"] is True
    assert expected1 in acc1["launch_command"]
    assert acc1["launch_warning"] == ""

    # Second account gets a distinct isolated profile directory.
    r2 = upsert_account(tmp_path, {"label": "自动隔离号 2", "browser": "chrome"})
    acc2 = r2["account"]
    expected2 = str((tmp_path / "dot_profiles" / ("slot_" + acc2["slot_uid"])).resolve())
    assert acc2["profile_dir"] == expected2
    assert acc2["profile_dir"] != acc1["profile_dir"]

    # Explicit profile_dir is preserved; editing with empty profile_dir retains existing path.
    r3 = upsert_account(
        tmp_path,
        {"label": "自定义路径号", "browser": "edge", "profile_dir": "/tmp/custom-edge-slot"},
    )
    acc3 = r3["account"]
    assert acc3["profile_dir"] == "/tmp/custom-edge-slot"

    r3_edit = upsert_account(
        tmp_path,
        {"id": acc3["id"], "label": "自定义路径号（改名）", "profile_dir": ""},
    )
    assert r3_edit["account"]["profile_dir"] == "/tmp/custom-edge-slot"

    # Computed launch fields must NOT be persisted into dot_account_pool.json on disk.
    raw = json.loads((tmp_path / "dot_account_pool.json").read_text(encoding="utf-8"))
    for stored in raw["accounts"]:
        assert "isolation_supported" not in stored
        assert "launch_command" not in stored
        assert "launch_warning" not in stored


def test_build_launch_spec_for_all_browsers() -> None:
    ff = build_launch_spec(
        {"browser": "firefox", "profile_dir": "/tmp/p/ff1", "debug_port": 9333},
        platform_name="linux",
    )
    assert ff["isolation_supported"] is True
    assert ff["isolation_mode"] == "profile_dir"
    assert "-no-remote" in ff["args"]
    assert "-profile" in ff["args"]
    assert "/tmp/p/ff1" in ff["args"]
    assert "--remote-debugging-port" in ff["args"]
    assert "9333" in ff["args"]
    assert ff["env_overrides"] == {"MOZ_NO_REMOTE": "1"}
    assert "MOZ_NO_REMOTE=1" in ff["command_preview"]
    assert "-no-remote" in ff["command_preview"]
    assert ff["warning"] == ""

    chrome = build_launch_spec(
        {"browser": "chrome", "profile_dir": "/tmp/p/c1", "debug_port": 9334},
        platform_name="darwin",
    )
    assert chrome["isolation_supported"] is True
    assert chrome["isolation_mode"] == "profile_dir"
    assert "--user-data-dir=/tmp/p/c1" in chrome["args"]
    assert "--remote-debugging-port=9334" in chrome["args"]
    assert "--no-first-run" in chrome["args"]
    assert "--no-default-browser-check" in chrome["args"]
    assert chrome["env_overrides"] == {}
    assert "Google Chrome" in chrome["command_preview"]
    assert chrome["warning"] == ""

    edge = build_launch_spec(
        {"browser": "edge", "profile_dir": r"C:\profiles\e1", "debug_port": 9335},
        platform_name="win32",
    )
    assert edge["isolation_supported"] is True
    assert edge["isolation_mode"] == "profile_dir"
    assert r"--user-data-dir=C:\profiles\e1" in edge["args"]
    assert "--remote-debugging-port=9335" in edge["args"]
    assert "--no-first-run" in edge["args"]
    assert "--no-default-browser-check" in edge["args"]
    assert edge["warning"] == ""

    safari = build_launch_spec(
        {"browser": "safari", "safari_profile": "工作号", "profile_dir": "/tmp/p/s1", "debug_port": 9336},
        platform_name="darwin",
    )
    assert safari["isolation_supported"] is True
    assert safari["isolation_mode"] == "safari_profile"
    assert safari["executable_candidates"] == []
    assert safari["command_preview"] == ""
    assert safari["warning"] == ""
    assert isinstance(safari["manual_steps"], list) and len(safari["manual_steps"]) >= 3
    assert any("工作号" in step for step in safari["manual_steps"])


def test_launch_account_browser_mocks_popen_and_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from cosmos_mcp.core import dot_account_pool as dap

    acc_ff = upsert_account(tmp_path, {"label": "Firefox 槽位", "browser": "firefox"})["account"]
    acc_safari = upsert_account(
        tmp_path,
        {"label": "Safari 槽位", "browser": "safari", "safari_profile": "主账号"},
    )["account"]

    # Safari must not spawn any subprocess and returns manual_steps.
    safari_popen_calls: list[list[str]] = []
    monkeypatch.setattr(dap.subprocess, "Popen", lambda argv, **kwargs: safari_popen_calls.append(list(argv)))
    safari_res = launch_account_browser(tmp_path, acc_safari["id"])
    assert safari_res["ok"] is True
    assert safari_res["launched"] is False
    assert safari_res["isolation_mode"] == "safari_profile"
    assert isinstance(safari_res["manual_steps"], list) and len(safari_res["manual_steps"]) >= 3
    assert any("主账号" in step for step in safari_res["manual_steps"])
    assert safari_popen_calls == []

    # Missing executable returns structured launched=False with suggested launch_command.
    monkeypatch.setattr(dap, "_resolve_browser_executable", lambda candidates, browser: None)
    missing_res = launch_account_browser(tmp_path, acc_ff["id"])
    assert missing_res["ok"] is True
    assert missing_res["launched"] is False
    assert "-no-remote" in missing_res["launch_command"]

    # Successful launch creates profile_dir and invokes Popen safely without shell=True.
    popen_calls: list[tuple[list[str], dict]] = []

    class _FakeProc:
        pid = 42424

    def _fake_popen(argv, **kwargs):
        popen_calls.append((list(argv), dict(kwargs)))
        return _FakeProc()

    monkeypatch.undo()
    monkeypatch.setattr(dap.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "firefox" else None)
    monkeypatch.setattr(dap.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(dap, "sys", SimpleNamespace(platform="linux"))

    # Default mode="login" omits --remote-debugging-port to avoid Cloudflare loops.
    res = launch_account_browser(tmp_path, acc_ff["id"])
    assert res["ok"] is True
    assert res["mode"] == "login"
    assert res["account_id"] == acc_ff["id"]
    assert res["pid"] == 42424
    assert Path(acc_ff["profile_dir"]).is_dir()
    assert len(popen_calls) == 1
    argv, kwargs = popen_calls[0]
    assert argv[0] == "/usr/bin/firefox"
    assert "-no-remote" in argv
    assert "-profile" in argv
    assert acc_ff["profile_dir"] in argv
    assert "--remote-debugging-port" not in argv
    assert "https://chatgpt.com" in argv
    assert kwargs.get("shell") is not True
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["env"]["MOZ_NO_REMOTE"] == "1"

    # Explicit mode="automation" attaches --remote-debugging-port.
    res_auto = launch_account_browser(tmp_path, acc_ff["id"], mode="automation")
    assert res_auto["ok"] is True
    assert res_auto["mode"] == "automation"
    assert len(popen_calls) == 2
    argv_auto, _ = popen_calls[1]
    assert "--remote-debugging-port" in argv_auto
    assert str(acc_ff["debug_port"]) in argv_auto


def test_studio_http_dot_pool_launch_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.testclient import TestClient
    from cosmos_mcp.core import dot_account_pool as dap
    from cosmos_mcp.core.config import ensure_initialized
    from cosmos_mcp.launcher.app import create_standalone_app

    st_dir = tmp_path / "state"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    ensure_initialized(st_dir, public_url="", workspace_roots=[str(ws_dir)])
    port = 18943
    app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))

    class _FakeProc:
        pid = 51515

    monkeypatch.setattr(dap, "_resolve_browser_executable", lambda candidates, browser: "/usr/bin/firefox")
    monkeypatch.setattr(dap.subprocess, "Popen", lambda argv, **kwargs: _FakeProc())

    with TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53124)) as client:
        # Unauthenticated launch must be rejected with 403.
        assert client.post("/api/studio/dot-pool/launch", json={"account_id": "x"}).status_code == 403

        csrf = client.get("/api/studio/state").json()["csrf_token"]
        csrf_headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}

        created = client.post(
            "/api/studio/dot-pool/accounts",
            headers=csrf_headers,
            json={"label": "隔离启动测试号", "browser": "firefox"},
        )
        assert created.status_code == 200
        acc = created.json()["account"]
        assert acc["isolation_supported"] is True
        assert acc["launch_command"]

        # Nonexistent account returns 404.
        missing = client.post(
            "/api/studio/dot-pool/launch",
            headers=csrf_headers,
            json={"account_id": "does_not_exist"},
        )
        assert missing.status_code == 404

        # Valid launch returns 200 with pid & launch_command.
        launched = client.post(
            "/api/studio/dot-pool/launch",
            headers=csrf_headers,
            json={"account_id": acc["id"]},
        )
        assert launched.status_code == 200
        body = launched.json()
        assert body["ok"] is True
        assert body["account_id"] == acc["id"]
        assert body["pid"] == 51515
        assert body["profile_dir"] == acc["profile_dir"]
        assert body["launch_command"]


def test_safari_profile_dot_url_validation_and_legacy_compat(tmp_path: Path) -> None:
    # Safari requires safari_profile.
    with pytest.raises(ValueError, match="描述文件"):
        upsert_account(tmp_path, {"label": "Safari 缺描述文件", "browser": "safari"})
    with pytest.raises(ValueError, match="64"):
        upsert_account(tmp_path, {"label": "Safari 过长", "browser": "safari", "safari_profile": "a" * 65})
    with pytest.raises(ValueError, match="控制字符"):
        upsert_account(tmp_path, {"label": "Safari 控制字符", "browser": "safari", "safari_profile": "bad\nname"})

    # dot_url validation across browsers.
    for bad_url in (
        "http://chatgpt.com/dots/abc123",
        "https://example.com/dots/abc123",
        "https://chatgpt.com/c/abc123",
        "https://chatgpt.com/dots/abc\n123",
        "https://chatgpt.com/dots/" + ("x" * 500),
    ):
        with pytest.raises(ValueError):
            upsert_account(tmp_path, {"label": "非法 URL", "browser": "firefox", "dot_url": bad_url})

    # Valid Safari account with safari_profile and dot_url.
    created = upsert_account(
        tmp_path,
        {
            "label": "Safari 主号",
            "browser": "safari",
            "safari_profile": "  工作号  ",
            "dot_url": "  https://chatgpt.com/dots/dot_abc123?ref=1  ",
        },
    )
    acc = created["account"]
    assert acc["safari_profile"] == "工作号"
    assert acc["dot_url"] == "https://chatgpt.com/dots/dot_abc123?ref=1"
    assert acc["isolation_supported"] is True
    assert acc["isolation_mode"] == "safari_profile"
    assert acc["manual_steps"]

    active = resolve_active_account(tmp_path)
    assert active is not None
    assert active["safari_profile"] == "工作号"
    assert active["dot_url"] == "https://chatgpt.com/dots/dot_abc123?ref=1"
    assert active["isolation_mode"] == "safari_profile"

    # Legacy JSON on disk without safari_profile / dot_url must load cleanly.
    legacy_dir = tmp_path / "legacy_state"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "dot_account_pool.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "settings": {"auto_switch": True, "default_cooldown_minutes": 300},
                "accounts": [
                    {
                        "id": "acc_legacy",
                        "label": "旧版槽位",
                        "browser": "firefox",
                        "profile_dir": "/tmp/legacy-ff",
                        "debug_port": 9333,
                        "status": "active",
                        "priority": 10,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = get_pool_status(legacy_dir)
    assert loaded["ok"] is True
    assert len(loaded["accounts"]) == 1
    assert loaded["accounts"][0]["safari_profile"] == ""
    assert loaded["accounts"][0]["dot_url"] == ""
    assert loaded["accounts"][0]["isolation_mode"] == "profile_dir"


def test_studio_http_dot_pool_safari_fields_and_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.testclient import TestClient
    from cosmos_mcp.core import dot_account_pool as dap
    from cosmos_mcp.core.config import ensure_initialized
    from cosmos_mcp.launcher.app import create_standalone_app

    st_dir = tmp_path / "state_safari_http"
    ws_dir = tmp_path / "ws_safari_http"
    ws_dir.mkdir(parents=True, exist_ok=True)
    ensure_initialized(st_dir, public_url="", workspace_roots=[str(ws_dir)])
    port = 18944
    app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))

    popen_called = False

    def _fail_popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True
        raise AssertionError("Safari launch must not invoke Popen")

    with TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53125)) as client:
        csrf = client.get("/api/studio/state").json()["csrf_token"]
        csrf_headers = {"Origin": f"http://127.0.0.1:{port}", "X-Studio-CSRF": csrf}

        # Missing safari_profile returns 400.
        bad = client.post(
            "/api/studio/dot-pool/accounts",
            headers=csrf_headers,
            json={"label": "Safari 缺失", "browser": "safari"},
        )
        assert bad.status_code == 400

        # Create Safari slot with safari_profile & dot_url.
        ok = client.post(
            "/api/studio/dot-pool/accounts",
            headers=csrf_headers,
            json={
                "label": "Safari 槽位 1",
                "browser": "safari",
                "safari_profile": "Dot工作",
                "dot_url": "https://chatgpt.com/dots/s_slot_1",
            },
        )
        assert ok.status_code == 200
        acc = ok.json()["account"]
        assert acc["safari_profile"] == "Dot工作"
        assert acc["dot_url"] == "https://chatgpt.com/dots/s_slot_1"
        assert acc["isolation_mode"] == "safari_profile"

        # Launch returns manual_steps without invoking Popen.
        monkeypatch.setattr(dap.subprocess, "Popen", _fail_popen)
        launch_resp = client.post(
            "/api/studio/dot-pool/launch",
            headers=csrf_headers,
            json={"account_id": acc["id"]},
        )
        assert launch_resp.status_code == 200
        body = launch_resp.json()
        assert body["ok"] is True
        assert body["launched"] is False
        assert body["manual_steps"]
        assert any("Dot工作" in step for step in body["manual_steps"])
        assert popen_called is False


def test_snap_firefox_profiles_go_to_snap_common(tmp_path: Path, _host_independent_launch) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    snap_common = tmp_path / "home" / "snap" / "firefox" / "common"
    _host_independent_launch.setattr(dap, "_snap_firefox_common_dir", lambda: snap_common)
    state = tmp_path / "state"
    ff = upsert_account(state, {"label": "snap 号", "browser": "firefox"})["account"]
    assert ff["profile_dir"] == str((snap_common / "dotweb2pc-profiles" / ("slot_" + ff["slot_uid"])).resolve())
    chrome = upsert_account(state, {"label": "chrome 号", "browser": "chrome"})["account"]
    assert chrome["profile_dir"] == str((state / "dot_profiles" / ("slot_" + chrome["slot_uid"])).resolve())


def test_snap_firefox_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    wrapper = tmp_path / "firefox"
    wrapper.write_text("#!/bin/sh\nexec /snap/bin/firefox \"$@\"\n", encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setattr(dap, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(dap.shutil, "which", lambda name: str(wrapper))
    monkeypatch.setattr(dap.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    assert _real_snap_firefox_common_dir() == tmp_path / "home" / "snap" / "firefox" / "common"
    wrapper.write_text("#!/bin/sh\nexec /usr/lib/firefox/firefox \"$@\"\n", encoding="utf-8")
    assert _real_snap_firefox_common_dir() is None
    monkeypatch.setattr(dap, "sys", SimpleNamespace(platform="darwin"))
    assert _real_snap_firefox_common_dir() is None


def test_launch_skips_when_port_already_in_use(tmp_path: Path, _host_independent_launch) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    acc = upsert_account(tmp_path, {"label": "已开窗口", "browser": "firefox"})["account"]
    calls: list[list[str]] = []
    _host_independent_launch.setattr(dap, "_debug_port_in_use", lambda port: True)
    _host_independent_launch.setattr(dap.subprocess, "Popen", lambda argv, **kw: calls.append(list(argv)))
    _host_independent_launch.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")
    res = launch_account_browser(tmp_path, acc["id"])
    assert res["ok"] is True and res["launched"] is False and res["already_running"] is True
    assert res["launch_command"] == ""
    assert str(acc["debug_port"]) in res["message"]
    assert calls == []
    assert not Path(acc["profile_dir"]).exists()


def test_launch_seeds_new_firefox_profile_and_opens_dot_url(tmp_path: Path, _host_independent_launch) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    dot_url = "https://chatgpt.com/dots/abc~def"
    acc = upsert_account(tmp_path, {"label": "VM 号", "browser": "firefox", "dot_url": dot_url})["account"]
    calls: list[list[str]] = []

    class _Proc:
        pid = 7

    def _popen(argv, **kw):
        calls.append(list(argv))
        return _Proc()

    _host_independent_launch.setattr(dap, "_running_in_vm", lambda: True)
    _host_independent_launch.setattr(dap.subprocess, "Popen", _popen)
    _host_independent_launch.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")
    res = launch_account_browser(tmp_path, acc["id"])
    assert res["launched"] is True and res["seeded_prefs"] is True
    user_js = (Path(acc["profile_dir"]) / "user.js").read_text(encoding="utf-8")
    assert 'user_pref("webgl.disabled", true);' in user_js
    assert 'user_pref("dom.min_background_timeout_value", 50);' in user_js
    assert calls[0][-1] == dot_url

    # Explicit url wins; an existing profile (prefs.js present) is never modified.
    other = upsert_account(tmp_path, {"label": "旧号", "browser": "firefox"})["account"]
    Path(other["profile_dir"]).mkdir(parents=True)
    (Path(other["profile_dir"]) / "prefs.js").write_text("// existing\n", encoding="utf-8")
    res2 = launch_account_browser(tmp_path, other["id"], url="https://chatgpt.com/")
    assert res2["seeded_prefs"] is False
    assert not (Path(other["profile_dir"]) / "user.js").exists()
    assert calls[1][-1] == "https://chatgpt.com/"

    # Outside a VM only the background/first-run prefs are written.
    _host_independent_launch.setattr(dap, "_running_in_vm", lambda: False)
    plain = upsert_account(tmp_path, {"label": "真机号", "browser": "firefox"})["account"]
    launch_account_browser(tmp_path, plain["id"])
    plain_js = (Path(plain["profile_dir"]) / "user.js").read_text(encoding="utf-8")
    assert "webgl.disabled" not in plain_js and "browser.aboutwelcome.enabled" in plain_js
    assert calls[2][-1] == "https://chatgpt.com"


# --- Dot page URL auto-detection from a closed Firefox profile's history ---

_DETECTED_DOT = "https://chatgpt.com/dots/6890ab12cd34ef56"


def _write_fake_places(profile: Path, rows: list[tuple[str, int | None]], *, wal_only: bool = False):
    """Create a minimal Firefox places.sqlite. With wal_only the rows stay in -wal and the
    open connection is returned (like a browser that died before checkpointing)."""
    import sqlite3

    profile.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(profile / "places.sqlite"))
    if wal_only:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(
        "CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url LONGVARCHAR, title LONGVARCHAR,"
        " last_visit_date INTEGER)"
    )
    conn.executemany(
        "INSERT INTO moz_places (url, title, last_visit_date) VALUES (?, 'private title', ?)", rows
    )
    conn.commit()
    if wal_only:
        return conn
    conn.close()
    return None


_HISTORY_ROWS = [
    ("https://chatgpt.com/dots/home", 9_000),
    ("http://chatgpt.com/dots/6890ffff00001111", 9_500),
    ("https://example.com/private/page?q=secret", 9_900),
    ("https://chatgpt.com/c/68aa00bb11cc22dd", 8_800),
    ("https://chatgpt.com/dots/new?from=sidebar", 8_500),
    ("https://chatgpt.com/dots/settings", 8_400),
    ("https://chatgpt.com/dots/6890ab12cd34ef56/settings?tab=1#x", 8_000),
    ("https://chatgpt.com/dots/dot_68112233aabbccdd", 7_000),
    ("https://chatgpt.com/dots/6890ab12cd34ef99", None),
]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://chatgpt.com/dots/6890ab12cd34ef56", _DETECTED_DOT),
        ("https://chatgpt.com/dots/6890ab12cd34ef56/", _DETECTED_DOT),
        ("https://chatgpt.com/dots/6890ab12cd34ef56?ref=1#top", _DETECTED_DOT),
        ("https://chatgpt.com/dots/6890ab12cd34ef56/c/abc", _DETECTED_DOT),
        ("https://chatgpt.com/dots/abcdefghijklmnopqrstuv", "https://chatgpt.com/dots/abcdefghijklmnopqrstuv"),
        ("https://chatgpt.com/dots/home", ""),
        ("https://chatgpt.com/dots/Home/123", ""),
        ("https://chatgpt.com/dots/onboarding", ""),
        ("https://chatgpt.com/dots/get-started", ""),
        ("https://chatgpt.com/dots/", ""),
        ("https://chatgpt.com/dots", ""),
        ("https://chatgpt.com/dots/a1", ""),
        ("https://chatgpt.com/dots/%2e%2e1234", ""),
        ("https://chatgpt.com:8443/dots/6890ab12cd34ef56", ""),
        ("https://chatgpt.com.evil.example/dots/6890ab12cd34ef56", ""),
        ("http://chatgpt.com/dots/6890ab12cd34ef56", ""),
        (None, ""),
    ],
)
def test_dot_page_url_from_history_rules(raw, expected) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    assert dap._dot_page_url_from_history(raw) == expected


def test_dot_url_autodetected_from_closed_profile_history(
    tmp_path: Path, _host_independent_launch
) -> None:
    import hashlib
    import sqlite3
    import tempfile

    from cosmos_mcp.core import dot_account_pool as dap

    private_tmp = tmp_path / "tmp"
    private_tmp.mkdir()
    _host_independent_launch.setattr(tempfile, "tempdir", str(private_tmp))
    opened: list[str] = []
    real_connect = sqlite3.connect

    def _spy_connect(database, *args, **kwargs):
        opened.append(str(database))
        return real_connect(database, *args, **kwargs)

    _host_independent_launch.setattr(sqlite3, "connect", _spy_connect)

    acc = upsert_account(tmp_path, {"label": "主号", "browser": "builtin"})["account"]
    assert acc["dot_url"] == ""
    profile = Path(acc["profile_dir"])
    _write_fake_places(profile, _HISTORY_ROWS)
    live_db = profile / "places.sqlite"
    live_hash = hashlib.sha256(live_db.read_bytes()).hexdigest()
    opened.clear()

    # While the slot's browser runs, history is left alone.
    _host_independent_launch.setattr(dap, "_debug_port_in_use", lambda port: True)
    assert get_pool_status(tmp_path)["accounts"][0]["dot_url"] == ""
    assert opened == []

    # Closed browser: the most recent real Dot page wins and is saved to the slot.
    _host_independent_launch.setattr(dap, "_debug_port_in_use", lambda port: False)
    status = get_pool_status(tmp_path)
    assert status["accounts"][0]["dot_url"] == _DETECTED_DOT
    on_disk = json.loads((tmp_path / "dot_account_pool.json").read_text(encoding="utf-8"))
    assert on_disk["accounts"][0]["dot_url"] == _DETECTED_DOT
    assert "secret" not in json.dumps(on_disk) and "example.com" not in json.dumps(on_disk)

    # Only a private copy was opened; the copy is gone and the live DB is untouched.
    assert opened and all(Path(p).resolve() != live_db.resolve() for p in opened)
    assert all(Path(p).parent.parent == private_tmp for p in opened)
    assert list(private_tmp.iterdir()) == []
    assert hashlib.sha256(live_db.read_bytes()).hexdigest() == live_hash
    assert not (profile / "places.sqlite-shm").exists()

    # Saved value is reused: no further DB reads; dotctl's active lookup sees it.
    opened.clear()
    assert resolve_active_account(tmp_path)["dot_url"] == _DETECTED_DOT
    assert get_pool_status(tmp_path)["accounts"][0]["dot_url"] == _DETECTED_DOT
    assert opened == []

    # A user-entered Dot URL is never overwritten, and other browsers are not scanned.
    manual = "https://chatgpt.com/dots/manual_0001"
    kept = upsert_account(tmp_path, {"label": "手填号", "browser": "firefox", "dot_url": manual})["account"]
    _write_fake_places(Path(kept["profile_dir"]), _HISTORY_ROWS)
    chrome = upsert_account(tmp_path, {"label": "Chrome 号", "browser": "chrome"})["account"]
    _write_fake_places(Path(chrome["profile_dir"]), _HISTORY_ROWS)
    opened.clear()
    by_id = {a["id"]: a for a in get_pool_status(tmp_path)["accounts"]}
    assert by_id[kept["id"]]["dot_url"] == manual
    assert by_id[chrome["id"]]["dot_url"] == ""
    assert opened == []


def test_dot_url_autodetect_wal_bad_db_and_launch(tmp_path: Path, _host_independent_launch) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    # Rows that only live in places.sqlite-wal are found (the -wal file is copied too).
    wal_acc = upsert_account(tmp_path, {"label": "WAL 号", "browser": "firefox"})["account"]
    conn = _write_fake_places(
        Path(wal_acc["profile_dir"]),
        [("https://chatgpt.com/dots/dot_77aa88bb99cc", 5)],
        wal_only=True,
    )
    try:
        assert (Path(wal_acc["profile_dir"]) / "places.sqlite-wal").stat().st_size > 0
        acc_view = next(a for a in get_pool_status(tmp_path)["accounts"] if a["id"] == wal_acc["id"])
        assert acc_view["dot_url"] == "https://chatgpt.com/dots/dot_77aa88bb99cc"
    finally:
        conn.close()

    # Corrupt, missing or Dot-less history never breaks the pool and leaves dot_url empty.
    bad = upsert_account(tmp_path, {"label": "坏库号", "browser": "firefox"})["account"]
    bad_profile = Path(bad["profile_dir"])
    bad_profile.mkdir(parents=True)
    (bad_profile / "places.sqlite").write_bytes(b"not a sqlite database" * 64)
    missing = upsert_account(tmp_path, {"label": "无历史号", "browser": "firefox"})["account"]
    homeonly = upsert_account(tmp_path, {"label": "新号", "browser": "builtin"})["account"]
    _write_fake_places(
        Path(homeonly["profile_dir"]),
        [("https://chatgpt.com/dots/home", 3), ("https://chatgpt.com/dots/onboarding", 2)],
    )
    status = get_pool_status(tmp_path)
    assert status["ok"] is True
    by_id = {a["id"]: a for a in status["accounts"]}
    for acc in (bad, missing, homeonly):
        assert by_id[acc["id"]]["dot_url"] == ""

    # The cache is keyed on the DB fingerprint: a repaired DB is picked up on the next poll.
    (bad_profile / "places.sqlite").unlink()
    _write_fake_places(bad_profile, [("https://chatgpt.com/dots/6890ab12cd34ef56", 1)])
    by_id = {a["id"]: a for a in get_pool_status(tmp_path)["accounts"]}
    assert by_id[bad["id"]]["dot_url"] == _DETECTED_DOT

    # Launching a closed slot opens its detected Dot page.
    _write_fake_places(Path(missing["profile_dir"]), [("https://chatgpt.com/dots/launch_5566778899", 1)])
    calls: list[list[str]] = []

    class _Proc:
        pid = 11

    def _popen(argv, **kw):
        calls.append(list(argv))
        return _Proc()

    _host_independent_launch.setattr(dap.subprocess, "Popen", _popen)
    _host_independent_launch.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")
    res = launch_account_browser(tmp_path, missing["id"], mode="automation")
    assert res["launched"] is True
    assert calls[-1][-1] == "https://chatgpt.com/dots/launch_5566778899"
    saved = json.loads((tmp_path / "dot_account_pool.json").read_text(encoding="utf-8"))
    assert {a["id"]: a["dot_url"] for a in saved["accounts"]}[missing["id"]] == calls[-1][-1]

    # A failing save never fails the caller.
    other = upsert_account(tmp_path, {"label": "保存失败号", "browser": "firefox"})["account"]
    _write_fake_places(Path(other["profile_dir"]), [("https://chatgpt.com/dots/save_1234567890", 1)])

    def _boom(*a, **k):
        raise OSError("disk full")

    _host_independent_launch.setattr(dap, "_store_detected_dot_urls", _boom)
    view = next(a for a in get_pool_status(tmp_path)["accounts"] if a["id"] == other["id"])
    assert view["dot_url"] == "https://chatgpt.com/dots/save_1234567890"


def test_background_window_settings_defaults_and_persistence(tmp_path: Path) -> None:
    initial = get_pool_status(tmp_path)
    assert initial["auto_minimize_automation"] is True
    assert initial["keep_only_active_running"] is True
    assert initial["settings"]["auto_minimize_automation"] is True
    assert initial["settings"]["keep_only_active_running"] is True

    # Legacy JSON without the new keys defaults both to True.
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    (legacy_dir / "dot_account_pool.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "settings": {"auto_switch": True, "default_cooldown_minutes": 300},
                "accounts": [],
            }
        ),
        encoding="utf-8",
    )
    legacy_status = get_pool_status(legacy_dir)
    assert legacy_status["auto_minimize_automation"] is True
    assert legacy_status["keep_only_active_running"] is True
    assert legacy_status["settings"]["auto_minimize_automation"] is True
    assert legacy_status["settings"]["keep_only_active_running"] is True

    # Updating persists to disk and surfaces in both settings and top-level status.
    updated = update_pool_settings(
        tmp_path,
        {"auto_minimize_automation": False, "keep_only_active_running": False},
    )
    assert updated["auto_minimize_automation"] is False
    assert updated["keep_only_active_running"] is False
    assert updated["settings"]["auto_minimize_automation"] is False
    assert updated["settings"]["keep_only_active_running"] is False

    reloaded = get_pool_status(tmp_path)
    assert reloaded["auto_minimize_automation"] is False
    assert reloaded["keep_only_active_running"] is False

    with pytest.raises(ValueError, match="auto_minimize_automation"):
        update_pool_settings(tmp_path, {"auto_minimize_automation": "yes"})
    with pytest.raises(ValueError, match="keep_only_active_running"):
        update_pool_settings(tmp_path, {"keep_only_active_running": 1})


def test_set_account_window_state_bidi_and_fallback(
    tmp_path: Path, _host_independent_launch
) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    acc = upsert_account(tmp_path, {"label": "主号", "browser": "firefox", "debug_port": 9350})["account"]
    safari_acc = upsert_account(
        tmp_path, {"label": "Safari 号", "browser": "safari", "safari_profile": "主配置"}
    )["account"]

    # Invalid action raises ValueError.
    with pytest.raises(ValueError, match="窗口操作"):
        set_account_window_state(tmp_path, acc["id"], "maximize")

    # Safari returns ok=False cleanly.
    safari_res = set_account_window_state(tmp_path, safari_acc["id"], "hide")
    assert safari_res["ok"] is False
    assert "Safari" in safari_res["message"]

    # Stopped slot returns ok=False.
    stopped_res = set_account_window_state(tmp_path, acc["id"], "hide")
    assert stopped_res["ok"] is False
    assert "没有运行中" in stopped_res["message"]

    # Login-mode slot (profile in use, debug port closed) returns ok=False.
    _host_independent_launch.setattr(dap, "_profile_in_use", lambda p, browser="firefox": True)
    login_res = set_account_window_state(tmp_path, acc["id"], "hide")
    assert login_res["ok"] is False
    assert "登录模式" in login_res["message"]

    # Automation-ready slot: BiDi sets browser.setClientWindowState and falls back to setClientWindowBounds.
    _host_independent_launch.setattr(dap, "_debug_port_in_use", lambda port: int(port) == 9350)
    rpc_log: list[tuple[str, dict]] = []

    class _FakeWS:
        def __init__(self, host, port, path="/session", timeout=3.0):
            self.port = port

        def rpc(self, req_id, method, params=None, *, timeout=None):
            rpc_log.append((method, dict(params or {})))
            if method == "session.new":
                return {"type": "success", "id": req_id, "result": {"sessionId": "sid-1"}}
            if method == "browser.getClientWindows":
                return {"type": "success", "id": req_id, "result": {"clientWindows": [{"clientWindow": "win-1"}]}}
            if method == "browser.setClientWindowState":
                return {"type": "error", "id": req_id, "error": "unknown command", "message": "unknown"}
            if method == "browser.setClientWindowBounds":
                return {"type": "success", "id": req_id, "result": {}}
            if method == "session.end":
                return {"type": "success", "id": req_id, "result": {}}
            return {"type": "error", "id": req_id, "error": "unexpected"}

        def close(self):
            pass

    _host_independent_launch.setattr(dap, "_BiDiWSClient", _FakeWS)
    _host_independent_launch.setattr(dap, "_is_linux_wayland", lambda: False)

    hide_res = set_account_window_state(tmp_path, acc["id"], "minimize")
    assert hide_res["ok"] is True
    assert hide_res["changed"] is True
    assert hide_res["window_state"] == "minimized"
    assert hide_res["method"] == "bidi"
    assert ("browser.setClientWindowState", {"clientWindow": "win-1", "state": "minimized"}) in rpc_log
    assert ("browser.setClientWindowBounds", {"clientWindow": "win-1", "state": "minimized"}) in rpc_log
    assert any(m == "session.end" for m, _ in rpc_log)
    assert get_pool_status(tmp_path)["accounts"][0]["window_state"] == "minimized"
    assert resolve_active_account(tmp_path)["window_state"] == "minimized"

    # Show / restore updates tracked window_state back to normal and surfaces Wayland note.
    _host_independent_launch.setattr(dap, "_is_linux_wayland", lambda: True)
    show_res = set_account_window_state(tmp_path, acc["id"], "restore")
    assert show_res["ok"] is True
    assert show_res["window_state"] == "normal"
    assert "Wayland" in show_res["note"]
    assert get_pool_status(tmp_path)["accounts"][0]["window_state"] == "normal"

    # When BiDi fails, falls back to OS window control.
    _host_independent_launch.setattr(
        dap,
        "_bidi_set_window_state",
        lambda port, state, timeout=3.0: {"ok": False, "method": "bidi", "error": "bidi down", "note": ""},
    )
    _host_independent_launch.setattr(dap, "_find_profile_pids", lambda profile_dir, browser="firefox": [12345])
    os_calls: list[tuple[list[int], str]] = []

    def _fake_os(pids, state, platform_name=None):
        os_calls.append((list(pids), state))
        return {"ok": True, "method": "xdotool", "window_state": state, "error": "", "note": ""}

    _host_independent_launch.setattr(dap, "_os_set_window_state", _fake_os)
    fb_res = set_account_window_state(tmp_path, acc["id"], "hide")
    assert fb_res["ok"] is True
    assert fb_res["method"] == "xdotool"
    assert fb_res["window_state"] == "minimized"
    assert os_calls == [([12345], "minimized")]


def test_launch_auto_minimize_automation_vs_login(
    tmp_path: Path, _host_independent_launch
) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    acc = upsert_account(tmp_path, {"label": "测试号", "browser": "firefox"})["account"]

    class _Proc:
        pid = 77777

        def poll(self):
            return None

    _host_independent_launch.setattr(dap.subprocess, "Popen", lambda argv, **kw: _Proc())
    _host_independent_launch.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")

    apply_calls: list[tuple[str, str]] = []

    def _fake_apply(account, target_state, *, pid=None, wait_ready=0.0, proc=None):
        apply_calls.append((account["id"], target_state))
        return {"ok": True, "method": "bidi", "window_state": target_state, "error": "", "note": ""}

    _host_independent_launch.setattr(dap, "_apply_window_state", _fake_apply)

    # Login mode NEVER auto-minimizes even when auto_minimize_automation is True.
    res_login = launch_account_browser(tmp_path, acc["id"], mode="login")
    assert res_login["ok"] is True
    assert res_login["launched"] is True
    assert res_login["minimized"] is False
    assert res_login["window_state"] == "normal"
    assert apply_calls == []

    # Automation mode auto-minimizes when auto_minimize_automation is True.
    res_auto = launch_account_browser(tmp_path, acc["id"], mode="automation")
    assert res_auto["ok"] is True
    assert res_auto["launched"] is True
    assert res_auto["minimized"] is True
    assert res_auto["window_state"] == "minimized"
    assert apply_calls == [(acc["id"], "minimized")]

    # Auto-minimize failure does NOT fail launch.
    _host_independent_launch.setattr(
        dap,
        "_apply_window_state",
        lambda account, target_state, **kw: {
            "ok": False,
            "method": "bidi",
            "error": "timeout",
            "note": "Wayland 提示",
        },
    )
    res_auto_fail = launch_account_browser(tmp_path, acc["id"], mode="automation")
    assert res_auto_fail["ok"] is True
    assert res_auto_fail["launched"] is True
    assert res_auto_fail["minimized"] is False
    assert res_auto_fail["window_state"] == "normal"
    assert res_auto_fail["window_note"] == "Wayland 提示"

    # When auto_minimize_automation is False, automation mode does NOT call minimize.
    apply_calls.clear()
    _host_independent_launch.setattr(dap, "_apply_window_state", _fake_apply)
    update_pool_settings(tmp_path, {"auto_minimize_automation": False})
    res_no_min = launch_account_browser(tmp_path, acc["id"], mode="automation")
    assert res_no_min["ok"] is True
    assert res_no_min["minimized"] is False
    assert apply_calls == []


def test_keep_only_active_running_stops_inactive_automation_never_login(
    tmp_path: Path, _host_independent_launch
) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    a1 = upsert_account(tmp_path, {"label": "主号", "browser": "firefox", "debug_port": 9361})["account"]
    a2 = upsert_account(tmp_path, {"label": "备用自动化号", "browser": "firefox", "debug_port": 9362})["account"]
    a3 = upsert_account(tmp_path, {"label": "登录中号", "browser": "firefox", "debug_port": 9363})["account"]
    a4 = upsert_account(tmp_path, {"label": "未运行号", "browser": "firefox", "debug_port": 9364})["account"]

    # a1 & a2 are running in automation mode; a3 is running in login mode (profile locked, port closed); a4 is stopped.
    open_ports = {9361, 9362}
    locked_profiles = {a1["profile_dir"], a2["profile_dir"], a3["profile_dir"]}

    _host_independent_launch.setattr(dap, "_debug_port_in_use", lambda port: int(port) in open_ports)
    _host_independent_launch.setattr(
        dap, "_profile_in_use", lambda profile_dir, browser="firefox": str(profile_dir or "") in locked_profiles
    )

    stopped_calls: list[str] = []

    def _fake_stop(state_dir, account_id, *, timeout=5.0, force=False):
        stopped_calls.append(account_id)
        for acc in (a1, a2, a3, a4):
            if acc["id"] == account_id:
                open_ports.discard(acc["debug_port"])
                locked_profiles.discard(acc["profile_dir"])
        return {"ok": True, "stopped": True, "graceful": True, "account_id": account_id, "message": "stopped"}

    _host_independent_launch.setattr(dap, "stop_account_browser", _fake_stop)

    # Direct helper stops only inactive automation slots and skips login-mode slot a3.
    direct = stop_inactive_automation_accounts(tmp_path, keep_account_id=a1["id"])
    assert direct["stopped_ids"] == [a2["id"]]
    assert direct["skipped_login_ids"] == [a3["id"]]
    assert stopped_calls == [a2["id"]]

    # Re-open a2; activating a2 with keep_only_active_running=True stops a1, never a3.
    open_ports.add(9362)
    locked_profiles.add(a2["profile_dir"])
    stopped_calls.clear()
    act = activate_account(tmp_path, a2["id"])
    assert act["active_account"]["id"] == a2["id"]
    assert act["stopped_inactive_accounts"] == [a1["id"]]
    assert stopped_calls == [a1["id"]]
    assert a3["id"] not in stopped_calls

    # Quota failover (report_quota_exhausted) with keep_only_active_running=True stops old active a2, never a3.
    stopped_calls.clear()
    res_q = report_quota_exhausted(tmp_path, account_id=a2["id"], reason="usage limit")
    assert res_q["switched"] is True
    assert res_q["stopped_inactive_accounts"] == [a2["id"]]
    assert stopped_calls == [a2["id"]]
    assert a3["id"] not in stopped_calls

    # activate_account(..., auto_launch=True) launches target slot on demand when stopped.
    class _Proc:
        pid = 88888

        def poll(self):
            return None

    popen_calls: list[list[str]] = []
    _host_independent_launch.setattr(dap.subprocess, "Popen", lambda argv, **kw: (popen_calls.append(list(argv)) or _Proc()))
    _host_independent_launch.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")
    _host_independent_launch.setattr(
        dap,
        "_apply_window_state",
        lambda account, target_state, **kw: {"ok": True, "method": "bidi", "window_state": target_state, "error": "", "note": ""},
    )

    act_launch = activate_account(tmp_path, a4["id"], auto_launch=True)
    assert act_launch["active_account"]["id"] == a4["id"]
    assert act_launch["launch_result"] is not None
    assert act_launch["launch_result"]["launched"] is True
    assert act_launch["launch_result"]["mode"] == "automation"
    assert len(popen_calls) == 1
    assert str(a4["debug_port"]) in popen_calls[0]

    # When keep_only_active_running=False, switching does NOT stop other automation slots.
    update_pool_settings(tmp_path, {"keep_only_active_running": False})
    open_ports.update({9361, 9364})
    locked_profiles.update({a1["profile_dir"], a4["profile_dir"]})
    stopped_calls.clear()
    act_keep = activate_account(tmp_path, a1["id"])
    assert act_keep["stopped_inactive_accounts"] == []
    assert stopped_calls == []


def test_studio_dot_pool_window_settings_and_activate_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.testclient import TestClient

    from cosmos_mcp.core import dot_account_pool as dap
    from cosmos_mcp.core.config import ensure_initialized
    from cosmos_mcp.launcher.app import create_standalone_app

    st_dir = tmp_path / "state"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    init_info = ensure_initialized(st_dir, public_url="", workspace_roots=[str(ws_dir)])
    port = 18947
    app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
    local_token = str(
        init_info.get("local_api_token")
        or json.loads((st_dir / "secrets" / "auth.json").read_text(encoding="utf-8")).get("local_api_token")
        or ""
    )
    bearer_headers = {"Authorization": f"Bearer {local_token}"}

    window_calls: list[tuple[str, str]] = []
    orig_set_window = dap.set_account_window_state

    def _spy_set_window(state_dir, account_id, action):
        window_calls.append((account_id, action))
        if action in ("hide", "show", "minimize", "restore"):
            return {
                "ok": True,
                "changed": True,
                "account_id": account_id,
                "action": action,
                "window_state": "minimized" if action in ("hide", "minimize") else "normal",
                "method": "bidi",
            }
        return orig_set_window(state_dir, account_id, action)

    activate_calls: list[tuple[str, bool]] = []

    def _spy_activate(state_dir, account_id, *, now=None, auto_launch=False):
        activate_calls.append((account_id, auto_launch))
        return {
            "ok": True,
            "active_account": {"id": account_id},
            "auto_launch_seen": auto_launch,
        }

    monkeypatch.setattr(dap, "set_account_window_state", _spy_set_window)
    monkeypatch.setattr(dap, "activate_account", _spy_activate)

    with TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53129)) as client:
        r1 = client.post(
            "/api/studio/dot-pool/accounts",
            headers=bearer_headers,
            json={"label": "路由测试号", "browser": "firefox", "profile_dir": str(tmp_path / "p-route")},
        )
        assert r1.status_code == 200
        acc_id = r1.json()["account"]["id"]

        # Unauthenticated window call is rejected.
        assert client.post(f"/api/studio/dot-pool/accounts/{acc_id}/window", json={"action": "hide"}).status_code == 403

        # Valid window action succeeds.
        w_ok = client.post(
            f"/api/studio/dot-pool/accounts/{acc_id}/window",
            headers=bearer_headers,
            json={"action": "hide"},
        )
        assert w_ok.status_code == 200
        assert w_ok.json()["window_state"] == "minimized"
        assert window_calls[-1] == (acc_id, "hide")

        # Invalid window action returns 400.
        w_bad = client.post(
            f"/api/studio/dot-pool/accounts/{acc_id}/window",
            headers=bearer_headers,
            json={"action": "explode"},
        )
        assert w_bad.status_code == 400

        # Settings route accepts and persists auto_minimize_automation & keep_only_active_running.
        s_resp = client.post(
            "/api/studio/dot-pool/settings",
            headers=bearer_headers,
            json={"auto_minimize_automation": False, "keep_only_active_running": False},
        )
        assert s_resp.status_code == 200
        assert s_resp.json()["settings"]["auto_minimize_automation"] is False
        assert s_resp.json()["settings"]["keep_only_active_running"] is False

        # Activate routes pass auto_launch through (default False, explicit True, invalid -> 400).
        a_def = client.post(
            f"/api/studio/dot-pool/accounts/{acc_id}/activate",
            headers=bearer_headers,
        )
        assert a_def.status_code == 200
        assert a_def.json()["auto_launch_seen"] is False

        a_true = client.post(
            f"/api/studio/dot-pool/accounts/{acc_id}/activate",
            headers=bearer_headers,
            json={"auto_launch": True},
        )
        assert a_true.status_code == 200
        assert a_true.json()["auto_launch_seen"] is True

        a_legacy = client.post(
            "/api/studio/dot-pool/activate",
            headers=bearer_headers,
            json={"account_id": acc_id, "auto_launch": True},
        )
        assert a_legacy.status_code == 200
        assert a_legacy.json()["auto_launch_seen"] is True

        a_bad = client.post(
            f"/api/studio/dot-pool/accounts/{acc_id}/activate",
            headers=bearer_headers,
            json={"auto_launch": "yes"},
        )
        assert a_bad.status_code == 400
        assert activate_calls == [(acc_id, False), (acc_id, True), (acc_id, True)]


def test_routes_agent_deploy_prompt_includes_diy_and_browser_login_notes() -> None:
    from cosmos_mcp.studio.routes import _build_dot_prompt

    res_single = _build_dot_prompt(
        {"has_vps": False, "has_domain": False, "harness": "claude_code", "browser": "chrome"},
        tool_prefix="pc",
    )
    prompt_single = res_single["prompt"]
    assert "个人版工作守则" in prompt_single
    assert "项目版工作守则" in prompt_single
    assert "本机环境 DIY 补齐" in prompt_single
    assert "ASTRA-GUIDE.local.md" in prompt_single
    assert "RELAY-LOCAL.md" in prompt_single
    assert "<!-- LOCAL-OVERLAY-START -->" in prompt_single
    assert "不带调试端口的普通窗口" in prompt_single

    res_pool = _build_dot_prompt(
        {"has_vps": False, "has_domain": False, "harness": "codex", "browser": "firefox", "pool_accounts": 3},
        tool_prefix="pc",
    )
    prompt_pool = res_pool["prompt"]
    assert "6. 生成「个人版工作守则」与本机环境 DIY 补齐" in prompt_pool
    assert "7. 自检与收尾交付" in prompt_pool
    assert "第 7 步生成连接指令后" in prompt_pool
    assert "新号先完成 Dot 起名引导" in prompt_pool

    res_edge = _build_dot_prompt(
        {"has_vps": False, "has_domain": False, "harness": "claude_code", "browser": "edge"},
        tool_prefix="pc",
    )
    assert "不带调试端口的普通窗口" in res_edge["prompt"]


def test_places_wal_size_limit_and_autofill_on_stop_and_restore(
    tmp_path: Path, _host_independent_launch
) -> None:
    import sqlite3

    from cosmos_mcp.core import dot_account_pool as dap

    # 1) Oversized places.sqlite-wal is rejected by both _places_signature and _read_dot_url_from_places.
    prof = tmp_path / "wal-prof"
    prof.mkdir()
    db_path = prof / "places.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE moz_places (url TEXT, last_visit_date INTEGER)")
    conn.execute(
        "INSERT INTO moz_places VALUES (?, ?)",
        ("https://chatgpt.com/dots/abc1234567890xyz987654", 1_700_000_000_000_000),
    )
    conn.commit()
    conn.close()
    wal_path = prof / "places.sqlite-wal"
    wal_path.write_bytes(b"x" * 64)

    _host_independent_launch.setattr(dap, "_DOT_HISTORY_MAX_DB_BYTES", 32)
    assert dap._places_signature(prof) is None
    assert dap._read_dot_url_from_places(prof) == ""

    # Restore generous limit for the remaining checks.
    _host_independent_launch.setattr(dap, "_DOT_HISTORY_MAX_DB_BYTES", 64 * 1024 * 1024)
    wal_path.unlink()

    # 2) stop_account_browser triggers _autofill_dot_urls after graceful stop.
    acc = upsert_account(
        tmp_path,
        {"label": "停机回填号", "browser": "firefox", "profile_dir": str(prof), "debug_port": 9371},
    )["account"]
    assert acc["dot_url"] == ""
    _host_independent_launch.setattr(dap, "_find_profile_pids", lambda p, browser="firefox": [99111])
    _host_independent_launch.setattr(dap.os, "kill", lambda pid, sig: None)
    _host_independent_launch.setattr(dap, "_pid_alive", lambda pid: False)
    _host_independent_launch.setattr(dap, "_try_reap_pid", lambda pid: None)
    _host_independent_launch.setattr(dap, "_profile_in_use", lambda p, browser="firefox": False)

    stop_res = dap.stop_account_browser(tmp_path, acc["id"])
    assert stop_res["stopped"] is True
    assert stop_res["graceful"] is True
    raw_pool = json.loads((tmp_path / "dot_account_pool.json").read_text(encoding="utf-8"))
    assert raw_pool["accounts"][0]["dot_url"] == "https://chatgpt.com/dots/abc1234567890xyz987654"

    # 3) restore_active_browser refreshes returned account["dot_url"] when launch_account_browser fills it.
    prof2 = tmp_path / "restore-prof"
    prof2.mkdir()
    (prof2 / "cookies.sqlite").write_bytes(b"sqlite-placeholder")
    acc2 = upsert_account(
        tmp_path,
        {"label": "恢复回填号", "browser": "firefox", "profile_dir": str(prof2), "debug_port": 9372},
    )["account"]
    _host_independent_launch.setattr(dap, "_detect_session_persistence", lambda a: (True, "saved"))
    _host_independent_launch.setattr(
        dap,
        "launch_account_browser",
        lambda sd, aid, url=None, mode="automation": {
            "ok": True,
            "launched": True,
            "pid": 55555,
            "dot_url": "https://chatgpt.com/dots/restored9876543210abcd",
            "launch_command": "firefox",
            "window_state": "minimized",
            "minimized": True,
        },
    )
    restore_res = dap.restore_active_browser(tmp_path, account_id=acc2["id"])
    assert restore_res["restored"] is True
    assert restore_res["account"]["dot_url"] == "https://chatgpt.com/dots/restored9876543210abcd"

    # 4) Login-mode launch message includes Dot naming onboarding hint.
    class _Proc:
        pid = 66666

        def poll(self):
            return None

    _host_independent_launch.undo()
    _host_independent_launch.setattr(dap.subprocess, "Popen", lambda argv, **kw: _Proc())
    _host_independent_launch.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")
    _host_independent_launch.setattr(dap, "_debug_port_in_use", lambda port: False)
    _host_independent_launch.setattr(dap, "_profile_in_use", lambda p, browser="firefox": False)
    login_res = launch_account_browser(tmp_path, acc2["id"], mode="login")
    assert "新号先完成 Dot 起名引导" in login_res["message"]


def test_r6_legacy_identity_and_generation_preconditions(tmp_path: Path) -> None:
    """P24/P27: normalize once logically, including read-only loads before the first save."""
    from cosmos_mcp.core import dot_account_pool as pool

    raw = {"id": "old", "label": "Old", "browser": "api", "debug_port": 9451}
    path = tmp_path / "dot_account_pool.json"
    path.write_text(json.dumps({"accounts": [raw]}), encoding="utf-8")
    first = get_pool_status(tmp_path)["accounts"][0]
    uid = first["slot_uid"]
    assert uid and get_pool_status(tmp_path)["accounts"][0]["slot_uid"] == uid
    assert pool._slot_vault_key(first) == raw["id"]
    assert pool._parse_expected_generation("  ", 0) == ("", 0)
    assert pool._parse_expected_generation(None, 0) == (None, 0)
    assert pool._matches_slot_generation(first, f" {uid} ", 0)
    assert pool._matches_slot_generation(first, None, None)
    for old_uid, version in [(None, 0), ("", 0), ("  ", None), ("obsolete", 0), (uid, 1)]:
        cond = {"expected_slot_uid": old_uid, "expected_cred_version": version}
        with pytest.raises(pool.DotApiError) as stale:
            upsert_account(tmp_path, {"id": raw["id"], "label": "Changed", **cond})
        assert (stale.value.code, stale.value.status) == ("ACCOUNT_STALE", 409)
        with pytest.raises(pool.DotApiError) as stale:
            pool.set_account_credentials(tmp_path, raw["id"], {}, skip_probe=True, **cond)
        assert (stale.value.code, stale.value.status) == ("ACCOUNT_STALE", 409)
    assert json.loads(path.read_text(encoding="utf-8")) == {"accounts": [raw]}
    saved = upsert_account(
        tmp_path, {"id": raw["id"], "label": "Saved"}, expected_slot_uid=uid, expected_cred_version=0
    )["account"]
    assert saved["slot_uid"] == uid and pool._slot_vault_key(saved) == raw["id"]
    assert delete_account(tmp_path, raw["id"])["ok"]
    fresh = upsert_account(tmp_path, raw)["account"]
    assert fresh["slot_uid"] != uid and fresh["cred_version"] == 0
    assert not pool._matches_slot_generation(fresh, uid, 0)
    assert pool._slot_vault_key(fresh) == "acc_" + fresh["slot_uid"]


def test_r6_status_changes_invalidate_old_forms(tmp_path: Path) -> None:
    """P26: direct status edits, recovery, promotion, demotion and quota switching."""
    from cosmos_mcp.core import dot_account_pool as pool

    update_pool_settings(tmp_path, {"keep_only_active_running": False})
    a = upsert_account(tmp_path, {"label": "A", "browser": "api", "status": "ready"})["account"]
    stale = {"expected_slot_uid": a["slot_uid"], "expected_cred_version": a["cred_version"]}
    disabled = upsert_account(tmp_path, {"id": a["id"], "status": "disabled"}, **stale)["account"]
    assert disabled["cred_version"] == 1
    with pytest.raises(pool.DotApiError) as err:
        upsert_account(tmp_path, {"id": a["id"], "status": "ready"}, **stale)
    assert (err.value.code, err.value.status) == ("ACCOUNT_STALE", 409)
    assert get_pool_status(tmp_path)["accounts"][0]["status"] == "disabled"
    assert recover_account(tmp_path, a["id"])["account"]["cred_version"] == 2
    assert recover_account(tmp_path, a["id"])["account"]["cred_version"] == 2
    assert resolve_active_account(tmp_path)["cred_version"] == 3
    b = upsert_account(tmp_path, {"label": "B", "browser": "api"})["account"]
    switched = activate_account(tmp_path, b["id"])["pool"]["accounts"]
    assert [(x["status"], x["cred_version"]) for x in switched] == [("ready", 4), ("active", 1)]
    now = datetime.now(timezone.utc)
    hit = report_quota_exhausted(tmp_path, b["id"], cooldown_minutes=1, now=now)
    assert hit["previous_account"]["cred_version"] == 2
    assert hit["active_account"]["cred_version"] == 5
    recovered = get_pool_status(tmp_path, now=now + timedelta(minutes=2))["accounts"][1]
    assert (recovered["status"], recovered["cred_version"]) == ("ready", 3)


def test_r6_legacy_empty_profile_uses_full_uid(tmp_path: Path) -> None:
    from unittest.mock import patch
    from cosmos_mcp.core import dot_account_pool as pool

    raw = {"id": "legacy", "label": "Old", "browser": "chrome", "debug_port": 9451}
    path = tmp_path / "dot_account_pool.json"
    path.write_text(json.dumps({"accounts": [raw]}), encoding="utf-8")
    # Stop at spec creation, before directory creation or launching any program.
    with patch.object(pool, "build_launch_spec", side_effect=ValueError("spec boundary")):
        with pytest.raises(ValueError, match="spec boundary"):
            launch_account_browser(tmp_path, "legacy", url="https://chatgpt.com")
    saved = json.loads(path.read_text(encoding="utf-8"))["accounts"][0]
    assert Path(saved["profile_dir"]).name == "slot_" + saved["slot_uid"]
    assert not Path(saved["profile_dir"]).exists()
    assert saved["cred_version"] == 1


def test_r6_storage_key_and_path_identity(tmp_path: Path) -> None:
    """Compare only synthetic paths and metadata; no real account vault is opened."""
    from unittest.mock import patch
    from cosmos_mcp.core import dot_account_pool as pool

    first = upsert_account(tmp_path, {"id": "Demo", "label": "A", "browser": "api"})["account"]
    second = upsert_account(tmp_path, {"id": "demo", "label": "B", "browser": "api"})["account"]
    assert pool._slot_vault_key(first).casefold() != pool._slot_vault_key(second).casefold()
    assert pool._slot_vault_key({**first, "id": "any"}) == pool._slot_vault_key(first)
    legacy = dict(first, vault_key_kind="id")
    peer = dict(second, vault_key_kind="id")
    with patch.object(pool.os.path, "samefile", return_value=True) as same:
        with pytest.raises(pool.DotApiError) as err:
            pool._checked_vault_key(tmp_path, {"accounts": [legacy, peer]}, legacy)
        assert (err.value.code, err.value.status) == ("VAULT_KEY_CONFLICT", 409)
        if pool.os.path.normcase("Demo") != pool.os.path.normcase("demo"):
            same.assert_called_once()
    with patch.object(pool.os.path, "samefile", side_effect=FileNotFoundError):
        assert pool._same_vault_path(tmp_path / "Fixture", tmp_path / "fixture")
        assert not pool._same_vault_path(tmp_path / "one", tmp_path / "two")
    with patch.object(pool.os.path, "samefile", return_value=True):
        assert pool._same_vault_path(tmp_path / "same-inode", tmp_path / "another-name")
    assert pool._same_vault_path(
        pool._resolved_cred_vault_path(tmp_path, "example"),
        pool._resolved_cred_vault_path(tmp_path, "example.json"),
    )


def test_r8_require_new_conflicts_do_not_touch_metadata(tmp_path: Path) -> None:
    from unittest.mock import patch
    from cosmos_mcp.core import dot_account_pool as pool

    row = upsert_account(tmp_path, {"label": "First", "browser": "chrome"}, require_new=True)["account"]
    path = tmp_path / "dot_account_pool.json"
    before = path.read_bytes()
    change = {"id": f" {row['id']} ", "label": "Second", "priority": 0}
    with (
        patch.object(pool, "_checked_vault_key") as storage,
        patch.object(pool, "_save_state_unlocked") as save,
    ):
        for cond in ({}, {"expected_slot_uid": row["slot_uid"], "expected_cred_version": 0}):
            with pytest.raises(pool.DotApiError) as conflict:
                upsert_account(tmp_path, change, require_new=True, **cond)
            assert (conflict.value.code, conflict.value.status) == ("ACCOUNT_EXISTS", 409)
        for key in (row["id"], "missing"):
            with pytest.raises(ValueError, match="require_new"):
                upsert_account(tmp_path, {"id": key}, require_new=True, require_existing=True)
        storage.assert_not_called()
        save.assert_not_called()
    assert path.read_bytes() == before
    assert upsert_account(tmp_path, change, require_existing=True)["account"]["label"] == "Second"


def test_r8_require_new_serializes_competing_creates(tmp_path: Path) -> None:
    from threading import Barrier
    from cosmos_mcp.core import dot_account_pool as pool

    start = Barrier(2, timeout=5)

    def create(label: str) -> str:
        start.wait()
        try:
            row = {"id": "same", "label": label, "browser": "chrome"}
            return upsert_account(tmp_path, row, require_new=True)["account"]["label"]
        except pool.DotApiError as exc:
            assert (exc.code, exc.status) == ("ACCOUNT_EXISTS", 409)
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(create, ("first", "second")))
    assert outcomes.count("conflict") == 1
    accounts = get_pool_status(tmp_path)["accounts"]
    assert len(accounts) == 1 and accounts[0]["label"] in outcomes
    assert accounts[0]["cred_version"] == 0


def test_r8_settings_changes_invalidate_stale_forms_once(tmp_path: Path) -> None:
    """P29: each setting advances the version; a combined edit advances it only once."""
    from cosmos_mcp.core import dot_account_pool as pool

    initial = {"debug_port": 9333, "dot_url": "https://chatgpt.com/dots/first", "priority": 0}
    row = upsert_account(tmp_path, {"id": "slot", "label": "One", "browser": "chrome", **initial})["account"]
    path = tmp_path / "dot_account_pool.json"
    for delta in ({"debug_port": 9555}, {"dot_url": "https://chatgpt.com/dots/next"}, {"priority": 7}, initial):
        guard = {"expected_slot_uid": row["slot_uid"], "expected_cred_version": row["cred_version"]}
        stale_form = {"id": "slot", "label": "Old", **{k: row[k] for k in initial}}
        new = upsert_account(tmp_path, {"id": "slot", **delta}, require_existing=True, **guard)["account"]
        assert new["cred_version"] == row["cred_version"] + 1
        assert all(new[k] == value for k, value in delta.items())
        before = path.read_bytes()
        with pytest.raises(pool.DotApiError) as stale:
            upsert_account(tmp_path, stale_form, require_existing=True, **guard)
        assert (stale.value.code, stale.value.status) == ("ACCOUNT_STALE", 409)
        assert path.read_bytes() == before
        row = new
    same = {"id": "slot", "label": "Rename", **{k: f" {v} " for k, v in initial.items()}}
    assert upsert_account(tmp_path, same)["account"]["cred_version"] == row["cred_version"]


def test_r8_detected_dot_url_versions_snapshot_and_rejects_late_scan(tmp_path: Path) -> None:
    from unittest.mock import patch
    from cosmos_mcp.core import dot_account_pool as pool

    row = upsert_account(tmp_path, {"id": "slot", "label": "One", "browser": "builtin"})["account"]
    url = "https://chatgpt.com/dots/detected"
    with (
        patch.object(pool, "_places_signature", return_value=(1, 2)),
        patch.object(pool, "_is_slot_window_running", return_value=False),
        patch.object(pool, "_detect_profile_dot_url", return_value=url) as detect,
    ):
        view = get_pool_status(tmp_path)["accounts"][0]
        assert view["dot_url"] == url and view["cred_version"] == row["cred_version"] + 1
        assert get_pool_status(tmp_path)["accounts"][0]["cred_version"] == view["cred_version"]
        detect.assert_called_once()
        with pytest.raises(pool.DotApiError) as stale:
            upsert_account(
                tmp_path, {"id": "slot", "dot_url": ""},
                expected_slot_uid=row["slot_uid"], expected_cred_version=row["cred_version"],
            )
        assert (stale.value.code, stale.value.status) == ("ACCOUNT_STALE", 409)

        cleared = upsert_account(
            tmp_path, {"id": "slot", "dot_url": ""},
            expected_slot_uid=view["slot_uid"], expected_cred_version=view["cred_version"],
        )["account"]
        assert cleared["cred_version"] == view["cred_version"] + 1
        upsert_account(tmp_path, {"id": "slot", "priority": 2})
        pool._autofill_dot_urls(tmp_path, [cleared])
        assert cleared["dot_url"] == ""
        saved = json.loads((tmp_path / "dot_account_pool.json").read_text(encoding="utf-8"))["accounts"][0]
        assert saved["priority"] == 2 and saved["dot_url"] == ""
        assert saved["cred_version"] == cleared["cred_version"] + 1


_GUI_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP")


def _clear_gui_env(mp: pytest.MonkeyPatch) -> None:
    for key in _GUI_KEYS:
        mp.setenv(key, "")  # recorded so undo removes keys the code adds later
        mp.delenv(key)


def test_ensure_linux_gui_env_borrows_systemd_session_vars(_host_independent_launch) -> None:
    """Service started before the desktop session: display vars come from the user manager."""
    import os

    from cosmos_mcp.core import dot_account_pool as dap

    mp = _host_independent_launch
    _clear_gui_env(mp)
    mp.setenv("XAUTHORITY", "/keep/existing")
    mp.setattr(dap, "sys", SimpleNamespace(platform="linux"))
    mp.setattr(
        dap,
        "_read_systemd_user_gui_env",
        lambda: {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "XAUTHORITY": "/run/user/1000/xauth"},
    )

    added = _real_ensure_linux_gui_env()
    assert added == {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"}
    assert os.environ["DISPLAY"] == ":0"
    assert os.environ["WAYLAND_DISPLAY"] == "wayland-0"
    assert os.environ["XAUTHORITY"] == "/keep/existing"
    # Already has a display now: nothing more to do.
    assert _real_ensure_linux_gui_env() == {}


def test_ensure_linux_gui_env_noop_off_linux_or_without_session(_host_independent_launch, tmp_path: Path) -> None:
    import os

    from cosmos_mcp.core import dot_account_pool as dap

    mp = _host_independent_launch
    _clear_gui_env(mp)
    mp.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    mp.setattr(dap, "_read_systemd_user_gui_env", lambda: {"DISPLAY": ":0"})
    mp.setattr(dap, "sys", SimpleNamespace(platform="darwin"))
    assert _real_ensure_linux_gui_env() == {}
    assert "DISPLAY" not in os.environ

    mp.setattr(dap, "sys", SimpleNamespace(platform="linux"))
    mp.setattr(dap, "_read_systemd_user_gui_env", lambda: {"XDG_SESSION_TYPE": "tty"})
    assert _real_ensure_linux_gui_env() == {}
    assert "XDG_SESSION_TYPE" not in os.environ


def test_launch_passes_borrowed_display_env_to_browser(tmp_path: Path, _host_independent_launch) -> None:
    from cosmos_mcp.core import dot_account_pool as dap

    mp = _host_independent_launch
    _clear_gui_env(mp)
    mp.setattr(dap, "sys", SimpleNamespace(platform="linux"))
    mp.setattr(dap, "_ensure_linux_gui_env", _real_ensure_linux_gui_env)
    mp.setattr(dap, "_read_systemd_user_gui_env", lambda: {"WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "wayland"})
    mp.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")
    acc = upsert_account(tmp_path, {"label": "测试号", "browser": "firefox"})["account"]

    seen: list[dict] = []

    class _Proc:
        pid = 4242

        def poll(self):
            return None

    def _popen(argv, **kw):
        seen.append(dict(kw["env"]))
        return _Proc()

    mp.setattr(dap.subprocess, "Popen", _popen)
    res = launch_account_browser(tmp_path, acc["id"])
    assert res["launched"] is True
    assert seen and seen[0]["WAYLAND_DISPLAY"] == "wayland-0"
    assert seen[0]["XDG_SESSION_TYPE"] == "wayland"


def test_launch_reports_browser_that_exits_immediately(tmp_path: Path, _host_independent_launch) -> None:
    """A browser that dies at once (e.g. no DISPLAY) must be an error, not a 'window opened'."""
    from cosmos_mcp.core import dot_account_pool as dap

    mp = _host_independent_launch
    _clear_gui_env(mp)
    mp.setattr(dap, "sys", SimpleNamespace(platform="linux"))
    mp.setattr(dap, "_resolve_browser_executable", lambda c, b: "/usr/bin/firefox")
    acc = upsert_account(tmp_path, {"label": "主号", "browser": "firefox"})["account"]

    class _DeadProc:
        pid = 5151

        def poll(self):
            return 1

    mp.setattr(dap.subprocess, "Popen", lambda argv, **kw: _DeadProc())
    with pytest.raises(ValueError) as exc:
        launch_account_browser(tmp_path, acc["id"])
    msg = str(exc.value)
    assert "立刻退出" in msg and "退出码 1" in msg
    assert "DISPLAY" in msg
    assert not any(isinstance(p, _DeadProc) for p in dap._SPAWNED_PROCS)

    # With a display present the hint falls back to the manual launch command.
    mp.setenv("DISPLAY", ":0")
    with pytest.raises(ValueError) as exc2:
        launch_account_browser(tmp_path, acc["id"])
    assert "启动命令" in str(exc2.value) and "-no-remote" in str(exc2.value)
