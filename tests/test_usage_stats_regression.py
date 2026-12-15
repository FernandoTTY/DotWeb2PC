"""Regression coverage for the Usage dashboard's filtered account and sync views."""
import asyncio
import json
import sqlite3
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cosmos_mcp.core import usage_tracker as usage


NOW = 1_800_000_000
SESSION = "chatgpt-dot:synthetic-dashboard"


class HostProjectionRegression(unittest.TestCase):
    def test_omission_preserves_json_literals_and_suffix(self):
        from cosmos_mcp.protocol import jsonrpc_lite as lite, transport

        ua = "DotWeb2PC/1.0"
        kept = '\t"body":"a\u2028b\u2029c",\n "nested":{"task_mode_howto":12345678901234567890.1234}'
        tail = " \t\r\n"
        marker = "[Gemini 两步沙盒直听/直看说明] old"
        image = {"type": "image", "mimeType": "image/png", "data": "AA=="}
        audio = {"type": "audio", "mimeType": "audio/wav", "data": "AA=="}
        binary = {"type": "resource", "resource": {"uri": "file:///demo.pdf", "blob": "AA=="}}
        for extra in ("", ',"task_mode_howto":1,"omitted_binary_blocks":99,"binary_resource_omitted_for_host":false'):
            text = "\t{" + kept + extra + "}" + tail + marker
            blocks = [{"type": "text", "text": text}, image, audio, binary]
            formatted = lite._format_mcp_content_blocks(blocks, user_agent=ua)
            self.assertEqual(formatted[1:], [image])
            cleaned = formatted[0]["text"]
            self.assertTrue(cleaned.startswith("\t{" + kept + ","))
            self.assertTrue(cleaned.endswith("}" + tail))
            self.assertEqual(cleaned.count('"omitted_binary_blocks"'), 1)
            obj = json.loads(cleaned, parse_float=Decimal)
            self.assertNotIn("task_mode_howto", obj)
            self.assertIs(obj["binary_resource_omitted_for_host"], True)
            self.assertEqual(obj["omitted_binary_blocks"], 2)
            self.assertEqual(obj["nested"]["task_mode_howto"], Decimal("12345678901234567890.1234"))
            payload = json.dumps({"result": {"content": blocks}}, ensure_ascii=False)
            for eol in ("", "\n", "\r\n", "\r"):
                prefix = "event: message" + eol + "data: " if eol else ""
                wire = (prefix + payload + eol * 2).encode()
                out = transport.transform_mcp_wire_bytes(
                    wire, "text/event-stream" if eol else "application/json", user_agent=ua,
                ).decode()
                self.assertTrue(out.startswith(prefix) and out.endswith(eol * 2))
                self.assertEqual(json.loads(out[len(prefix):])["result"]["content"], formatted)
        opaque = {"type": "text", "text": "{not json}\u2028\u2029 \t"}
        unchanged, notice = lite._format_mcp_content_blocks([opaque, audio], user_agent=ua)
        self.assertEqual(unchanged, opaque)
        self.assertEqual(json.loads(notice["text"])["omitted_binary_blocks"], 1)

    def test_readonly_background_queries_are_not_execution_instructions(self):
        from cosmos_mcp.core.config import LiveRuntimePolicy
        from cosmos_mcp.core.guard import WorkspaceGuard
        from cosmos_mcp.core.proc import ProcessManager
        from cosmos_mcp.protocol.dispatcher import KernelDispatcher
        from cosmos_mcp.protocol.jsonrpc_lite import JsonRpcLiteServer
        from cosmos_mcp.protocol.tools import build_core_tools

        with TemporaryDirectory() as tmp:
            state, work = Path(tmp) / "state", Path(tmp) / "work"
            state.mkdir()
            work.mkdir()
            guard = WorkspaceGuard(workspace_roots=[work], restrict_to_workspace=True,
                                   state_root=state, tool_prefix="pc")
            policy = LiveRuntimePolicy(guard=guard, tier_key="tier3_workspace_dev", workspace=str(work),
                                       state_root=state, cfg_path=state / "test.json", auth_path=state / "absent.json",
                                       keep_awake=False, scan_host_global_skills=False, project_rules_mode="off")
            dispatcher = KernelDispatcher(policy)
            specs, _ = build_core_tools(guard=guard, proc_mgr=ProcessManager(guard=guard, state_root=state),
                                        policy=policy)
            dispatcher.register_tools(specs)
            srv = JsonRpcLiteServer(dispatcher)
            init = {"id": 1, "jsonrpc": "2.0", "method": "initialize"}
            for scopes, ro, allowed in [(["workspace"], False, False), (["mcp:tools"], False, True),
                                        (["server:read"], False, False), (["mcp:tools"], True, False)]:
                with self.subTest(scopes=scopes, readonly=ro):
                    status, msg = asyncio.run(srv.handle_jsonrpc_message(init, scopes=scopes, readonly_only=ro))
                    self.assertEqual(status, 200)
                    instr = msg["result"]["instructions"]
                    self.assertIn("pc_find_files", instr)
                    for tool in ("pc_bg_command", "pc_run_command", "pc_run_python", "onmac"):
                        self.assertEqual(tool in instr, allowed, tool)
                    self.assertEqual("pc_edit_file" in instr, allowed or scopes == ["workspace"])


class UsageStatsRegression(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.cc = cc = Path(tmp.name) / "fake-cc.db"
        fake_default = patch.object(usage, "_default_cc_switch_db_path", return_value=cc)
        fake_default.start()
        self.addCleanup(fake_default.stop)
        with closing(sqlite3.connect(cc)) as conn:
            conn.executescript("""
                CREATE TABLE model_pricing(model_id, input_cost_per_million, output_cost_per_million,
                    cache_read_cost_per_million, cache_creation_cost_per_million);
                INSERT INTO model_pricing VALUES ('test-model', '2', '5', '1', '0');
                CREATE TABLE proxy_request_logs(provider_type);
            """)
        usage.save_usage_settings(self.state, {"cc_switch_db_path": str(cc), "cc_switch_sync_enabled": False})

    def turn(self, at, size, model="test-model"):
        with patch.object(usage.time, "time", return_value=at):
            row = usage.ingest_browser_turn(self.state, {
                "session_id": SESSION, "account_label": "Synthetic", "model": model,
                "prompt_tokens": size, "visible_output_tokens": size * 2, "thought_tokens": size,
            })
        self.assertTrue(row["ok"])
        return row

    def overview(self, key, **filters):
        with patch.object(usage.time, "time", return_value=NOW):
            return usage.get_usage_overview(self.state, range_key=key, **filters)

    def test_account_excludes_old_turn_in_still_active_session(self):
        old = self.turn(NOW - 8 * 86400, 17)
        recent = self.turn(NOW - 3600, 41)
        for key, turns in [("all", [old, recent]), ("7d", [recent])]:
            with self.subTest(key=key):
                overview = self.overview(key, limit_calls=1)
                account, = overview["accounts"]
                self.assertEqual(account["account_label"], "Synthetic")
                self.assertEqual(account["session_count"], 1)
                self.assertEqual(overview["summary"]["total_calls"], len(turns))
                for name in ("input_tokens", "cache_read_tokens", "output_tokens", "reasoning_tokens", "total_cost_usd"):
                    expected = sum(Decimal(str(row[name])) for row in turns)
                    self.assertEqual(Decimal(str(overview["summary"][name])), expected, name)
                    self.assertEqual(Decimal(str(account[name])), expected, name)
                self.assertEqual(account["calls"], len(turns))

    def test_merged_mcp_does_not_imply_synced(self):
        with patch.object(usage.time, "time", return_value=NOW - 1):
            usage.record_mcp_call(self.state, tool_name="synthetic", base_name="synthetic", caller="agent",
                                  session_hint=SESSION, args={"n": 1}, result={"ok": True},
                                  is_error=True, duration_ms=3)
        turn = self.turn(NOW, 12)
        self.assertEqual(turn["mcp_calls_merged"], 1)
        self.assertFalse(turn["cc_switch_synced"])
        view = self.overview("all")
        self.assertEqual(view["cc_switch"]["chatgpt_dot_rows"], 0)
        self.assertNotIn("error", view["cc_switch"])
        statuses = {row["kind"]: row["cc_switch_synced"] for row in view["realtime"]}
        self.assertEqual(statuses, {"task_turn": False, "mcp_call": False})

        account, = view["accounts"]
        self.assertEqual(account["calls"], view["summary"]["total_calls"])
        self.assertEqual(account["failed"], view["summary"]["failed_count"])
        self.assertEqual((account["calls"], account["failed"]), (2, 1))
        for name in ("input_tokens", "output_tokens", "total_cost_usd"):
            self.assertEqual(account[name], turn[name], name)

        # Historical rows can still carry the old provisional sync bit after merge.
        with closing(sqlite3.connect(self.state / usage.USAGE_DB_FILENAME)) as local, local:
            local.execute("UPDATE mcp_tool_calls SET cc_switch_synced=1")
            local.execute("DELETE FROM task_turns WHERE request_id=?", (turn["request_id"],))
        orphan, = self.overview("all")["realtime"]
        self.assertEqual(orphan["kind"], "mcp_call")
        self.assertFalse(orphan["cc_switch_synced"])

    def test_pending_browser_unknown_source_is_retained_until_confirmed(self):
        from test_usage_tracker import _create_mock_cc_switch_db

        cc = self.cc.with_name("pending.db")
        _create_mock_cc_switch_db(cc)
        usage.save_usage_settings(self.state, {"cc_switch_db_path": str(cc)})
        old = self.turn(NOW - 1, 10)
        path = self.state / usage.USAGE_DB_FILENAME
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE task_turns SET source='' WHERE request_id=?", (old["request_id"],))
        fresh = self.turn(NOW, 15)
        for expected in (1, 0):
            status = usage.sync_unsynced_mcp_sessions_to_cc_switch(self.state)
            self.assertFalse(status["ok"])
            self.assertEqual(status["synced_count"], expected)
            self.assertIn("来源快照", status["error"])
            with closing(sqlite3.connect(cc)) as db:
                self.assertEqual(db.execute(
                    "SELECT request_id, provider_type FROM proxy_request_logs"
                ).fetchall(), [(fresh["request_id"], "chatgpt_dot")])
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(db.execute(
                "SELECT source, cc_switch_synced FROM task_turns ORDER BY id"
            ).fetchall(), [("", 0), ("chatgpt_dot_web", 1)])
            # Explicit correction, not an inference from a shared session or current model.
            db.execute("UPDATE task_turns SET source='ferdium_chatgpt_dot' WHERE request_id=?", (old["request_id"],))
        for count in (1, 0):
            self.assertEqual(usage.sync_unsynced_mcp_sessions_to_cc_switch(self.state),
                             {"ok": True, "synced_count": count})
        with closing(sqlite3.connect(cc)) as db:
            self.assertEqual(db.execute(
                "SELECT provider_type, app_type FROM proxy_request_logs"
            ).fetchall(), [("chatgpt_dot", "codex")] * 2)

    def test_shared_session_does_not_relabel_local_usage_as_browser(self):
        for name, platform in (("cli", "CLI"), ("dot", "OpenAI ChatGPT")):
            usage.record_mcp_call(self.state, tool_name=name, base_name=name, client_platform=platform,
                                  session_hint="shared", result="synthetic", recorded_ts=NOW - 1)
        with patch.object(usage.time, "time", return_value=NOW):
            turn = usage.ingest_browser_turn(self.state, {"session_id": "shared", "source": "chatgpt_dot_web",
                                                          "account_label": "Synthetic", "prompt_tokens": 3})
        self.assertEqual(turn["mcp_calls_merged"], 1)
        local, = self.overview("all", source_filter="mcp_only")["realtime"]
        self.assertEqual((local["tool_or_step"], local["account_label"], local["ingested"]), ("cli", "MCP Local", False))
        web = self.overview("all", source_filter="chatgpt_dot_web")["realtime"]
        self.assertEqual(len(web), 2)
        self.assertTrue(all(row["account_label"] == "Synthetic" for row in web))

    def test_pool_account_route_filters_labels_and_keeps_options(self):
        from types import SimpleNamespace
        from starlette.applications import Starlette
        from httpx import ASGITransport, AsyncClient
        from cosmos_mcp.studio.routes import mount_standalone_status_ui

        alias = "甲 & Team+1"
        (self.state / "dot_account_pool.json").write_text(json.dumps({"accounts": [
            {"id": "acc_a", "status": "active", "label": alias},
            {"id": "acc_b", "status": "ready", "label": "Beta"},
        ]}), encoding="utf-8")
        for tool, name in (("first", "ChatGPT"), ("second", "acc_b")):
            usage.record_mcp_call(self.state, tool_name=tool, base_name=tool, client_name=name,
                                  session_hint=SESSION, result="sample")
        policy = SimpleNamespace(state_root=self.state, eff_prefix="pc", refresh=lambda: None)
        app = Starlette()
        csrf, *_ = mount_standalone_status_ui(
            app, policy=policy, dispatcher=SimpleNamespace(get_spec=lambda _: object()),
            store=None, provider=SimpleNamespace(), port=18824, get_public_url=lambda: "", local_api_token="",
        )
        origin = "http://127.0.0.1:18824"

        async def fetch():
            transport = ASGITransport(app=app, client=("127.0.0.1", 51001))
            async with AsyncClient(transport=transport, base_url=origin) as client:
                res = await client.get("/api/studio/usage/overview", params={"account": alias, "range": "all"},
                                       headers={"Origin": origin, "X-Studio-CSRF": csrf})
                self.assertEqual(res.status_code, 200)
                return res.json()

        view = asyncio.run(fetch())
        self.assertEqual(set(view["filters"]["accounts"]), {alias, "Beta"})
        self.assertEqual(view["summary"]["mcp_call_count"], 1)
        self.assertEqual(view["realtime"][0]["tool_or_step"], "first")
        for key in ("sessions", "realtime", "accounts"):
            self.assertEqual([row["account_label"] for row in view[key]], [alias])

    def test_pool_ui_escapes_labels_and_rejects_stale_filter_results(self):
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the Studio usage UI test")
        js = (Path(__file__).parents[1] / "src/cosmos_mcp/studio/static/studio.js").read_text(encoding="utf-8")
        start = js.index("  var DEFAULT_USAGE_RANGE")
        section = js[start:js.index("  function switchUsageSubTab", start)]
        harness = r"""
const assert = require('node:assert/strict');
const alias = '主号 & Team+1 <tag>';
const select = {
  value: alias, options: [], appendChild(o) { this.options.push(o); }, set innerHTML(_) { this.options = []; }
};
const items = { 'usage-filter-account': select, 'usage-accounts-body': {}, 'usage-realtime-body': {},
                'chk-usage-mask-email': {checked:true} };
const $ = id => items[id];
const document = { createElement: () => ({}) };
const pending = [];
function apiFetch(url) { return new Promise(resolve => pending.push([url, resolve])); }
(async () => {
  const first = loadUsageOverview();
  const second = loadUsageOverview();
  assert.equal(new URL(pending[1][0], 'http://localhost').searchParams.get('account'), alias);
  const row = {account_label: alias, account_basis: 'active', pool_calls: 1, inferred_calls: 1,
               source: 'mcp_only', model: 'example', session_count: 1, calls: 1};
  pending[1][1]({ok:true,filters:{accounts:[alias,'team','ChatGPT Dot']},accounts:[row],realtime:[row]});
  await second;
  pending[0][1]({ok:true,filters:{accounts:['old']},accounts:[],realtime:[]});
  await first;
  assert.equal(select.value, alias);
  assert.deepEqual(select.options.map(o=>o.textContent), [alias,'team','ChatGPT Dot']);
  for (const key of ['usage-accounts-body','usage-realtime-body']) {
    assert.ok(items[key].innerHTML.includes('主号 &amp; Team+1 &lt;tag&gt;'));
    assert.ok(items[key].innerHTML.includes('推断'));
    assert.ok(!items[key].innerHTML.includes('<tag>'));
  }
  assert.ok(!renderUsageAccount({account_label:'person@example.com'}, false).includes('person@'));
  assert.ok(renderUsageAccount({account_label:'team',account_basis:'match'}, false).includes('匹配'));
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        subprocess.run([node, "-"], input=section + harness, text=True, timeout=15, check=True)

    def test_dot_pricing_uses_exact_cc_row_before_configured_fallback(self):
        usage.save_usage_settings(self.state, {
            "dot_pricing_target": "test-model", "model_pricing_map": {"generic-model": "test-model"},
        })
        fallback = self.turn(NOW - 1800, 5, "gpt-6.3-astra")
        self.assertEqual(fallback["pricing_model"], "test-model")

        with closing(sqlite3.connect(self.cc)) as cc, cc:
            cc.executemany("INSERT INTO model_pricing VALUES (?, '7', '13', '3', '0')",
                           [("gpt-6.3-astra",), ("generic-model",)])
        for model in ("gpt-6.3-astra", "ChatGPT Dot"):
            with self.subTest(model=model):
                exact = self.turn(NOW, 7, model)
                self.assertEqual(exact["pricing_model"], "gpt-6.3-astra")
                weighted_tokens = 7 * exact["input_tokens"] + 13 * exact["output_tokens"] + 3 * exact["cache_read_tokens"]
                self.assertEqual(Decimal(exact["total_cost_usd"]), Decimal(weighted_tokens) / 1_000_000)

        # Pricing for other models retains existing configurable alias overrides.
        generic = self.turn(NOW, 7, "generic-model")
        self.assertEqual(generic["pricing_model"], "test-model")
