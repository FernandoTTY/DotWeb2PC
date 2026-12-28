"""Offline tests. All settings, lock files, state roots and agent copies are disposable."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cosmos_mcp.core import claude_models as models, dot_agent_plugin as plugin


class TemporaryHome(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / ".cosmos-mcp"
        self.settings = self.home / ".claude/settings.json"
        self.relay = self.home / ".local/share/dotbot/relay-config.json"
        self.source = self.home / "project/agents/dot-astra.md"
        self.cache = self.home / ".claude/plugins/cache/local-market/gemini-subagents"
        self.known_marketplaces = self.home / ".claude/plugins/known_marketplaces.json"
        self.prefs = self.state / "config/dot_agent_plugin.json"
        env = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.home / "local"),
            "COSMOS_MCP_STATE_DIR": str(self.state),
            "COSMOS_MCP_LOCK_DIR": str(self.home / "locks"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.write(self.known_marketplaces, json.dumps({
            "local-market": {
                "source": {"source": "directory", "path": str(self.home / "project")},
            },
        }))
        self.assertEqual(Path.home(), self.home)

    @staticmethod
    def write(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    @staticmethod
    def read(path):
        return path.read_bytes().decode("utf-8")


class ClaudeModelsTest(TemporaryHome):
    def test_missing_files_are_read_only_and_have_defaults(self):
        result = models.list_claude_models()
        self.assertEqual(set(result), {
            "ok", "main_model", "main_effort", "models", "relay", "recommended", "recommended_by_harness",
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["main_model"], "claude-opus-5-5")
        self.assertEqual(result["main_effort"], "")
        self.assertEqual([m["id"] for m in result["models"]], [
            "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2",
        ])
        self.assertEqual(result["relay"], {
            "configured": False, "relay_model": "inherit", "relay_effort": "medium",
            "harness": "claude_code", "updated_at": None,
        })
        self.assertEqual(result["recommended"], {"model": "claude-opus-5-5", "effort": "medium"})
        self.assertEqual(result["recommended_by_harness"], {
            "claude_code": {"model": "claude-opus-5-5", "effort": "medium", "label": "Claude Opus 5.5"},
            "codex": {"model": "gpt-6.2-sol", "effort": "medium", "label": "GPT 6.2 Sol"},
        })
        self.assertFalse(self.settings.exists())
        self.assertFalse(self.relay.exists())

    def test_codex_recommended_relay_model_saves_to_config_and_frontmatter(self):
        self.write(self.source, "---\nname: dot-astra\nmodel: claude-opus-5-5\neffort: high\n---\nbody\n")
        data = models.set_dot_relay_config("gpt-6.2-sol", "medium")
        self.assertEqual(data["relay"]["relay_model"], "gpt-6.2-sol")
        self.assertEqual(data["relay"]["relay_effort"], "medium")
        self.assertTrue(data["relay"]["configured"])
        saved = json.loads(self.read(self.relay))
        self.assertEqual(saved["relay_model"], "gpt-6.2-sol")
        self.assertEqual(saved["relay_effort"], "medium")
        frontmatter = self.read(self.source)
        self.assertIn("model: gpt-6.2-sol", frontmatter)
        self.assertIn("effort: medium", frontmatter)

    def test_whitelist_labels_dedup_and_main_precedence(self):
        marker = "private-fixture"
        self.write(self.settings, json.dumps({
            "env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "my-sonnet", "ANTHROPIC_MODEL": "my-sonnet",
                    "ANTHROPIC_AUTH_TOKEN": marker, "ANTHROPIC_BASE_URL": marker},
            "model": "vendor/model-v2", "permissions": {"other": marker},
            "modelPicker": {"options": [
                {"model": "vendor/model-v2", "label": "第三方", "description": "短说明", "secret": marker},
                {"model": "vendor/model-v2", "label": marker},
                {"model": "my-sonnet"}, {"id": "second", "label": {"leak": marker}, "description": "token=" + marker},
            ]},
            "modelSettings": {"vendor/model-v2": {"effortLevel": "xhigh", "other": marker},
                              "my-sonnet": {"effortLevel": "high"}},
        }))
        self.write(self.relay, json.dumps({
            "configured": True, "relay_model": "inherit", "relay_effort": "medium",
            "updated_at": marker, "extra": marker,
        }))
        data = models.list_claude_models(self.settings, self.relay)
        self.assertEqual((data["main_model"], data["main_effort"]), ("vendor/model-v2", "xhigh"))
        self.assertEqual(len(data["models"]), 6)
        self.assertEqual(data["models"][1]["id"], "my-sonnet")
        self.assertEqual(data["models"][1]["source"], "builtin")
        self.assertEqual(data["models"][1]["effort"], "high")
        self.assertEqual(data["models"][4], {
            "id": "vendor/model-v2", "source": "custom", "effort": "xhigh", "label": "第三方", "description": "短说明",
        })
        self.assertIsNone(data["models"][5]["effort"])
        self.assertEqual(data["relay"]["relay_model"], "inherit")
        for forbidden in (marker, "ANTHROPIC_", "permissions", "env", "secret"):
            self.assertNotIn(forbidden, json.dumps(data))

    def test_replace_builtins_and_env_fallback(self):
        self.write(self.settings, json.dumps({
            "env": {"ANTHROPIC_MODEL": "vendor-x"},
            "modelPicker": {"replaceBuiltInOptions": True, "options": [
                {"model": "vendor-x"}, "vendor-y", {"value": "vendor-y"}, {}, False,
            ]},
        }))
        data = models.list_claude_models()
        self.assertEqual(data["main_model"], "vendor-x")
        self.assertEqual([m["id"] for m in data["models"]], ["vendor-x", "vendor-y"])
        self.assertTrue(all(m["source"] == "custom" for m in data["models"]))

    def test_main_surgical_edit_atomic_and_preserves_format(self):
        raw = (
            '\ufeff{\r\n\t"env": {"ANTHROPIC_AUTH_TOKEN":"synthetic-only"},\r\n'
            '\t"extended" : [1e+03, {"model":"other"}, "\\u4e2d"],\r\n'
            '\t"model" : "before",\r\n\t"modelSettings":{"next":{"keep":true,"effortLevel":"low"}}\r\n}\r\n'
        )
        self.write(self.settings, raw)
        with patch("os.replace", wraps=os.replace) as replace:
            data = models.set_claude_main_model("next", "max", self.settings)
        replace.assert_called_once()
        src, dst = map(Path, replace.call_args.args)
        self.assertEqual(src.parent, dst.parent)
        self.assertEqual(dst, self.settings)
        self.assertNotEqual(src, dst)
        self.assertEqual(self.read(dst), raw.replace('"before"', '"next"').replace('"low"', '"max"'))
        self.assertEqual(data["main_effort"], "max")
        self.assertNotIn("synthetic-only", json.dumps(data))
        models.set_claude_main_model("other")
        self.assertEqual(json.loads(self.read(dst).lstrip("\ufeff"))["modelSettings"]["next"]["effortLevel"], "max")

    def test_main_creates_only_requested_fields_and_preserves_options(self):
        models.set_claude_main_model("new")
        self.assertEqual(json.loads(self.read(self.settings)), {"model": "new"})
        models.set_claude_main_model("new", "high")
        self.assertEqual(json.loads(self.read(self.settings))["modelSettings"], {"new": {"effortLevel": "high"}})
        self.write(self.settings, '{"modelSettings":{"a":{"foo":1},"b":{}}}')
        for mid in ("a", "b", "c"):
            self.assertEqual(models.set_claude_main_model(mid, "low")["main_effort"], "low")
        self.assertEqual(json.loads(self.read(self.settings)), {
            "model": "c", "modelSettings": {"a": {"foo": 1, "effortLevel": "low"},
                                            "b": {"effortLevel": "low"}, "c": {"effortLevel": "low"}},
        })

    def test_invalid_settings_or_arguments_do_not_clobber_file(self):
        for raw in ("{", "null", '{"modelSettings":[]}', '{"modelSettings":{"m":false}}',
                    '{"model":"a","model":"b"}'):
            self.write(self.settings, raw)
            with self.assertRaises(ValueError):
                models.set_claude_main_model("m", "max")
            self.assertEqual(self.read(self.settings), raw)
        self.write(self.settings, "{}")
        for mid, effort in [("", "low"), ("a\nfoo", "high"), ("a", "invalid"), ("a", {})]:
            with self.assertRaises(ValueError):
                models.set_claude_main_model(mid, effort)
        self.assertEqual(self.read(self.settings), "{}")

    def test_failed_replace_retains_original(self):
        self.write(self.settings, '{"model":"old"}')
        with patch("os.replace", side_effect=OSError("synthetic I/O error")), self.assertRaises(OSError):
            models.set_claude_main_model("new")
        self.assertEqual(self.read(self.settings), '{"model":"old"}')
        self.assertEqual([p for p in self.settings.parent.iterdir() if p.is_file()], [self.settings])

    def test_relay_default_glob_bom_crlf_comments_nested_keys_and_inherit(self):
        a = self.cache / "0.2.1/agents/dot-astra.md"
        b = self.cache / "0.3.0/agents/dot-astra.md"
        missing = self.cache / "0.1.0/agents/dot-astra.md"
        missing.parent.mkdir(parents=True)
        original = "\ufeff---\r\nname: test\r\nmodel: old # keep\r\nnested:\r\n  model: old\r\n---\r\nmodel: body"
        self.write(self.source, original)
        self.write(a, "---\neffort: low\n---\nbody\n")
        self.write(b, "Only body\n")
        data = models.set_dot_relay_config("vendor/model-v2", "xhigh")
        saved = json.loads(self.read(self.relay))
        self.assertEqual(data["relay"], saved)
        self.assertEqual(set(saved), {"configured", "relay_model", "relay_effort", "harness", "updated_at"})
        self.assertEqual(saved["harness"], "claude_code")
        self.assertTrue(saved["configured"])
        self.assertIsNotNone(datetime.fromisoformat(saved["updated_at"]).tzinfo)
        self.assertEqual(self.read(self.source), original.replace("old #", "vendor/model-v2 #").replace(
            "---\r\nmodel: body", "effort: xhigh\r\n---\r\nmodel: body"))
        self.assertEqual(self.read(a), "---\neffort: xhigh\nmodel: vendor/model-v2\n---\nbody\n")
        self.assertEqual(self.read(b), "---\nmodel: vendor/model-v2\neffort: xhigh\n---\nOnly body\n")
        self.assertFalse(missing.exists())
        data = models.set_dot_relay_config("inherit", "medium", False)
        self.assertFalse(data["relay"]["configured"])
        for path in (self.source, a, b):
            self.assertIn("model: inherit", self.read(path))
            self.assertEqual(self.read(path).count("effort: medium"), 1)

    def test_explicit_relay_paths_and_invalid_input(self):
        original = "---\nname: test\n---\n"
        self.write(self.source, original)
        other = self.home / "other.md"
        self.write(other, original)
        custom = self.home / "custom-relay.json"
        for mid, effort in (("one\neffort: max", "high"), ("bad # inline", "low"), ("x", "extreme")):
            with self.assertRaises(ValueError):
                models.set_dot_relay_config(mid, effort, relay_config_path=custom, plugin_agent_paths=[other])
        self.assertFalse(custom.exists())
        self.assertEqual(self.read(other), original)
        for effort in ("low", "medium", "high", "xhigh", "max"):
            data = models.set_dot_relay_config("opt", effort, relay_config_path=custom, plugin_agent_paths=[other])
            self.assertEqual(data["relay"]["relay_effort"], effort)
        self.assertTrue(custom.exists())
        self.assertFalse(self.relay.exists())
        self.assertEqual(self.read(self.source), original)
        self.assertIn("model: opt\neffort: max\n---", self.read(other))

    def test_bad_header_and_io_failure_do_not_publish_partial_updates(self):
        broken = self.home / "broken.md"
        original = "---\nname: agent\n---\n"
        self.write(self.source, original)
        self.write(broken, "---\nname: broken\n")
        with self.assertRaises(ValueError):
            models.set_dot_relay_config("opt", "low", plugin_agent_paths=[self.source, broken])
        self.assertEqual(self.read(self.source), original)
        with patch.object(models, "atomic_write_json", side_effect=OSError("synthetic")), self.assertRaises(OSError):
            models.set_dot_relay_config("opt", "low", plugin_agent_paths=[self.source])
        self.assertEqual(self.read(self.source), original)
        self.assertFalse(self.relay.exists())

    def test_all_views_scrub_opaque_and_patterned_values(self):
        marker = "opaque-fixture-b517"
        stamp = "2024-02-03T04:05:06+00:00"
        settings = {
            "env": {"ANTHROPIC_AUTH_TOKEN": marker, "PRIVATE_KEY": stamp,
                    "Authorization": "Bearer opaque-header-fixture"},
            "modelPicker": {"options": [
                {"model": "local", "label": "前缀 " + marker, "description": marker.upper()},
                {"id": "second", "label": "无前缀Bearer synthetic", "description": "token=synthetic"},
                {"value": "third", "label": "keep", "description": "a fixture-note", "apiKey": "fixture-note"},
                {"id": "fourth", "label": "opaque-header-fixture", "description": "密钥：synthetic"},
            ]},
            "modelSettings": {"local": {"effortLevel": marker}},
        }
        self.write(self.settings, json.dumps(settings))
        self.write(self.relay, json.dumps({
            "configured": True, "relay_model": "inherit", "relay_effort": "medium", "updated_at": stamp,
        }))
        for call in (models.list_claude_models, lambda: models.set_claude_main_model("local"),
                     lambda: models.set_dot_relay_config("local", "high")):
            result = call()
            public = json.dumps(result, ensure_ascii=False).casefold()
            for hidden in (marker, stamp, "synthetic", "fixture-note", "opaque-header-fixture"):
                self.assertNotIn(hidden, public)
            self.assertEqual([(m["label"], m["description"]) for m in result["models"][-4:]],
                             [("local", ""), ("second", ""), ("keep", ""), ("fourth", "")])
            self.assertIsNone(result["models"][-4]["effort"])
            self.assertEqual(result, models.list_claude_models())
        self.assertEqual(json.loads(self.read(self.settings))["env"], settings["env"])

    def test_plural_collections_scrub_all_three_views(self):
        marker = "opaque-fixture-b517"
        stamp = "2024-02-03T04:05:06+00:00"
        calls = (models.list_claude_models, lambda: models.set_claude_main_model("local"),
                 lambda: models.set_dot_relay_config("local", "high"))
        for field in ("tokens", "secrets", "keys", "passwords", "credentials", "accessTokens", "api_keys"):
            for index, call in enumerate(calls):
                with self.subTest(field=field, entry=index):
                    settings = {
                        "modelPicker": {"options": [
                            {"id": "local", "label": "prefix-" + marker.upper(), "description": marker},
                        ]},
                        "modelSettings": {"local": {"effortLevel": "xhigh"}},
                        "providers": [{field: [{"values": [marker, {"stamp": stamp}]}]}],
                    }
                    self.write(self.settings, json.dumps(settings))
                    self.write(self.relay, json.dumps({
                        "configured": True, "relay_model": "inherit", "relay_effort": "medium",
                        "updated_at": stamp, field: {"nested": ["xhigh", "unused-fixture"]},
                    }))
                    if call is calls[-1]:
                        # Only the old relay masks xhigh. Keep the success case
                        # too, once the same protection survives in settings.
                        self.assert_rejected_unchanged(call, self.settings, self.relay, hidden="xhigh")
                        settings["providers"].append({field: ["xhigh"]})
                        self.write(self.settings, json.dumps(settings))
                    result = call()
                    if call is calls[-1]:
                        self.assertEqual(json.loads(self.read(self.relay)), result["relay"])
                        self.assertEqual(models.list_claude_models(), result)
                    row = result["models"][-1]
                    self.assertEqual((row["label"], row["description"], row["effort"]), ("local", "", None))
                    public = json.dumps(result).casefold()
                    self.assertNotIn(marker, public)
                    self.assertNotIn(stamp.casefold(), public)

    def test_relay_save_cannot_unmask_settings_on_next_read(self):
        cache = self.cache / "0.1/agents/dot-astra.md"
        for path in (self.source, cache):
            self.write(path, "---\nmodel: old\neffort: low\n---\nbody")
        targets = self.settings, self.relay, self.source, cache
        for field in ("label", "description", "effort", "main_effort"):
            with self.subTest(field=field):
                option = {"id": "listed"}
                metadata = {}
                if field in ("label", "description"):
                    hidden = "opaque-fixture-b517"
                    option[field] = "prefix-" + hidden.upper()
                else:
                    hidden = "xhigh"
                    mid = "listed" if field == "effort" else "main"
                    metadata[mid] = {"effortLevel": hidden}
                self.write(self.settings, json.dumps({
                    "model": "main", "modelPicker": {"options": [option]}, "modelSettings": metadata,
                }))
                self.write(self.relay, json.dumps({
                    "configured": True, "relay_model": "inherit", "relay_effort": "low",
                    "tokens": [{"nested": [hidden]}],
                }))
                before = models.list_claude_models()
                self.assertNotIn(hidden, json.dumps(before).casefold())
                for configured in (True, False):
                    self.assert_rejected_unchanged(
                        lambda: models.set_dot_relay_config("new", "high", configured),
                        *targets, hidden=hidden)
                    self.assertEqual(models.list_claude_models(), before)
                self.assertEqual(models.set_claude_main_model("main"), before)

    def test_unselected_model_settings_ids_rejected_in_all_three_entries(self):
        cache = self.cache / "0.1/agents/dot-astra.md"
        for path in (self.source, cache):
            self.write(path, "---\nmodel: old\neffort: low\n---\nbody")
        targets = self.settings, self.relay, self.source, cache
        local_hidden, relay_hidden = "opaque-fixture-a311", "opaque-fixture-b922"
        self.write(self.relay, json.dumps({"configured": False, "keys": [{"nested": [relay_hidden]}]}))
        calls = (models.list_claude_models, lambda: models.set_claude_main_model("new", "high"),
                 lambda: models.set_dot_relay_config("new", "high"))
        for bad in (local_hidden, "vendor/" + relay_hidden.upper(), "bad fixture", "fixture?invalid"):
            self.write(self.settings, json.dumps({
                "model": "main", "tokens": [local_hidden],
                "modelSettings": {"main": {"effortLevel": "low"}, bad: {"effortLevel": "high"}},
            }))
            for index, call in enumerate(calls):
                with self.subTest(bad=bad, entry=index):
                    self.assert_rejected_unchanged(call, *targets)

    def test_plural_collections_reject_stored_and_proposed_ids_before_any_write(self):
        marker = "opaque-fixture-a314"
        cache = self.cache / "0.1/agents/dot-astra.md"
        for path in (self.source, cache):
            self.write(path, "---\nmodel: old\neffort: low\n---\nbody")
        targets = self.settings, self.relay, self.source, cache
        for field in ("tokens", "keys", "secrets", "passwords", "credentials"):
            with self.subTest(field=field):
                settings = {"providers": [{field: [{"nested": [marker]}]}]}
                self.write(self.relay, '{"configured": false}')
                self.write(self.settings, json.dumps({**settings, "model": marker}))
                for call in (models.list_claude_models, lambda: models.set_claude_main_model("new"),
                             lambda: models.set_dot_relay_config("new", "high")):
                    self.assert_rejected_unchanged(call, *targets)
                self.write(self.settings, json.dumps(settings))
                for call in (lambda: models.set_claude_main_model(marker, "max"),
                             lambda: models.set_dot_relay_config(marker, "high")):
                    self.assert_rejected_unchanged(call, *targets)

    def test_token_counts_and_non_string_values_are_not_secrets(self):
        mid = "local-128-64.5"
        counts = {"max_tokens": "101", "input_tokens": "102", "output_tokens": "103",
                  "total_tokens": "104", "cache_read_tokens": "105", "cacheReadInputTokens": "106"}
        label = "counts " + " ".join(counts.values())
        self.write(self.settings, json.dumps({
            "usage": counts, "tokens": [128, {"received": 64.5}], "model": mid,
            "modelPicker": {"options": [{"id": mid, "label": label}]},
        }))
        for result in (models.list_claude_models(), models.set_claude_main_model(mid, "max"),
                       models.set_dot_relay_config(mid, "low")):
            self.assertEqual(result["main_model"], mid)
            self.assertEqual(result["models"][-1]["label"], label)

    def test_model_names_are_not_sensitive_field_names(self):
        saved = models.set_claude_main_model("private-local", "high")
        self.assertEqual(saved, models.list_claude_models())
        relay = models.set_dot_relay_config("private-local", "high")
        self.assertEqual(relay["main_effort"], "high")
        self.assertEqual(relay["relay"]["relay_effort"], "high")
        self.assertEqual(relay, models.list_claude_models())

    def test_unsafe_ids_rejected_in_list_and_both_saves_without_echo(self):
        marker = "opaque-model-fixture"
        valid = {"configured": True, "relay_model": "inherit", "relay_effort": "medium"}
        env = {"ANTHROPIC_AUTH_TOKEN": marker}
        self.write(self.source, "---\nname: agent\n---\nbody\n")
        for options, relay in (
            ({"model": "prefix-" + marker}, valid),
            ({"env": {**env, "ANTHROPIC_MODEL": marker}}, valid),
            ({"env": {**env, "ANTHROPIC_DEFAULT_OPUS_MODEL": marker}}, valid),
            ({"modelPicker": {"options": [{"value": marker}]}}, valid),
            ({"modelPicker": {"options": [{"id": "token-fixture"}]}}, valid),
            ({}, {**valid, "relay_model": marker}),
        ):
            self.write(self.settings, json.dumps({"env": env, **options}))
            self.write(self.relay, json.dumps(relay))
            for call in (models.list_claude_models, lambda: models.set_claude_main_model("new"),
                         lambda: models.set_dot_relay_config("new", "high")):
                self.assert_rejected_unchanged(call, self.settings, self.relay, self.source)
        self.write(self.settings, json.dumps({"env": env}))
        self.write(self.relay, json.dumps(valid))
        for bad in (marker, "token-fixture", "vendor/sk-fixture", "https://fixture", "user:pass@fixture"):
            for call in (lambda: models.set_claude_main_model(bad),
                         lambda: models.set_dot_relay_config(bad, "max")):
                self.assert_rejected_unchanged(call, self.settings, self.relay, self.source)

    def assert_rejected_unchanged(self, call, *paths, hidden="fixture"):
        def snapshot():
            return [(p.read_bytes(), stat.S_IMODE(p.stat().st_mode), p.stat().st_mtime_ns)
                    if p.exists() else None for p in paths]

        before = snapshot()
        with (patch.object(models, "atomic_write_text", wraps=models.atomic_write_text) as text_writer,
              patch.object(models, "atomic_write_json", wraps=models.atomic_write_json) as json_writer,
              self.assertRaises(ValueError) as error):
            call()
        self.assertNotIn(hidden.casefold(), str(error.exception).casefold())
        text_writer.assert_not_called()
        json_writer.assert_not_called()
        self.assertEqual(snapshot(), before)

    def test_preflight_cross_config_and_all_copies_before_any_write(self):
        other = self.home / "second.md"
        for p in (self.source, other):
            self.write(p, "---\nmodel: old\neffort: high\n---\nbody\n")
        targets = self.settings, self.relay, self.source, other
        for bad in ("{", "[]", '{"configured":true}', '{"configured":false,"configured":true}',
                    '{"configured":true,"relay_model":"ok","relay_effort":"fixture"}'):
            self.write(self.settings, '{"model":"original"}')
            self.write(self.relay, bad)
            self.assert_rejected_unchanged(lambda: models.set_claude_main_model("new", "max"), *targets)
        for bad in ("{", "null", '{"modelSettings":[]}', '{"modelPicker":{"options":false}}',
                    '{"model":"one","model":"two"}', '{"env":[]}', '{"model":NaN}'):
            self.write(self.settings, bad)
            self.write(self.relay, '{"configured": false}')
            self.assert_rejected_unchanged(
                lambda: models.set_dot_relay_config("new", "low", plugin_agent_paths=[self.source, other]), *targets)

    def test_custom_paths_return_validated_snapshot_without_second_read(self):
        custom = self.home / "custom"
        main, relay = custom / "main.json", custom / "relay.json"
        self.write(self.settings, "broken")
        self.write(self.relay, "broken")
        calls = (
            lambda: models.set_claude_main_model("next", "max", main, relay_config_path=relay),
            lambda: models.set_dot_relay_config("next", "high", relay_config_path=relay,
                                                settings_path=main, plugin_agent_paths=[]),
        )
        for call in calls:
            with patch.object(models, "_read_object", wraps=models._read_object) as reads:
                result = call()
            self.assertCountEqual([c.args[0] for c in reads.call_args_list], [main, relay])
            self.assertEqual(result, models.list_claude_models(main, relay))
            self.assertEqual((self.read(self.settings), self.read(self.relay)), ("broken", "broken"))
        self.write(relay, '{"configured": true}')
        self.assert_rejected_unchanged(calls[0], main, relay)
        self.write(main, "broken")
        self.write(relay, "{}")
        self.assert_rejected_unchanged(calls[1], main, relay)

    def test_unconfigured_defaults_but_invalid_configured_data_is_an_error(self):
        defaults = models.list_claude_models()["relay"]
        for flags in ({"configured": False}, {}):
            self.write(self.relay, json.dumps({**flags, "relay_model": "old", "relay_effort": "max",
                                               "updated_at": "2024-02-03T04:05:06+00:00"}))
            self.assertEqual(models.list_claude_models()["relay"], defaults)
        valid = {"configured": True, "relay_model": "inherit", "relay_effort": "medium"}
        invalid = [{"configured": True}, {"configured": "true"}, {"configured": 1}]
        for key, bad in (("relay_model", [False, 1, {}, [], None, "", "bad fixture"]),
                         ("relay_effort", [False, 1, {}, [], None, "", "fixture"])):
            invalid.append({k: v for k, v in valid.items() if k != key})
            invalid.extend({**valid, key: v} for v in bad)
        for value in invalid:
            self.write(self.relay, json.dumps(value))
            self.assert_rejected_unchanged(models.list_claude_models, self.relay)

    def test_quoted_and_indented_headers_preserve_comments_body_and_nested_keys(self):
        body = "\r\n'role': test\r\nmodel: body  \r\n---\neffort: nope"
        header = (
            "\ufeff---\r\n  # comment\r\n  name: test\r\n"
            '  "model"  :  "old # inside"   # keep\r\n'
            "  'effort': 'low' # untouched\r\n  nested:\r\n    model: old\r\n...\r\n"
        )
        other = self.home / "other.md"
        self.write(self.source, header + body)
        self.write(other, "---\n    name: quoted\n    'model': old\n---\nbody")
        models.set_dot_relay_config("on", "max", plugin_agent_paths=[self.source, other])
        self.assertEqual(self.read(self.source),
                         header.replace("old # inside", "on").replace("'low'", "'max'") + body)
        self.assertEqual(self.read(other), "---\n    name: quoted\n    'model': \"on\"\n    effort: max\n---\nbody")

    def test_implicit_yaml_duplicates_prevent_all_writes(self):
        cache = self.cache / "0.1/agents/dot-astra.md"
        self.write(self.source, "---\nmodel: original\n---\nbody")
        self.write(self.relay, '{"configured": false}')
        for header in ("true: one\nTrue: two", "nested:\n  null: one\n  Null: two",
                       "FALSE: one\nfalse: two", "meta:\n  flags:\n    on: one\n    YES: two",
                       "OFF: one\nNo: two", "null: one\n~: two", "NULL: one\n: two",
                       "1: one\n01: two", "16: one\n0x10: two", "1: one\n1.0: two"):
            with self.subTest(header=header):
                self.write(cache, "---\n" + header + "\n---\nbody")
                self.assert_rejected_unchanged(lambda: models.set_dot_relay_config("new", "high"),
                                               self.source, cache, self.relay)

    def test_quoted_yaml_strings_are_distinct_from_boolean_and_null_keys(self):
        original = ('\ufeff---\r\n  true: flag\r\n  "true": word\r\n  nested:\r\n'
                    "    null: empty\r\n    'null': name\r\n    TRUE: nested\r\n"
                    '  "model": previous # keep\r\n  \'effort\': low\r\n---\r\nbody  ')
        self.write(self.source, original)
        models.set_dot_relay_config("next", "high")
        self.assertEqual(self.read(self.source), original.replace("previous", "next").replace("low", "high"))

    def test_bad_yaml_in_last_copy_rejects_entire_batch(self):
        self.write(self.relay, '{"configured": false}')
        self.write(self.source, "---\nname: test\n---\nbody\n")
        other = self.home / "other.md"
        call = lambda: models.set_dot_relay_config("next", "max", plugin_agent_paths=[self.source, other])
        for header in ('"model": old\nmodel: next', "  effort: high\n  'effort': low",
                       "name: a\nname: b", "model: [a, b]", "effort: {key: low}", "{model: old}",
                       "model: |\n  old", "model:\n  child: old", "model: &ref old", "model: *ref",
                       "- model: old", 'model: "unterminated', "  name: test\n model: old",
                       "name: [invalid", "name: old\n  effort: low", "nested:\n  bad: value: error"):
            with self.subTest(header=header):
                self.write(other, "---\n" + header + "\n---\nbody")
                self.assert_rejected_unchanged(call, self.relay, self.source, other)
        other.write_bytes(b"\xff")
        self.assert_rejected_unchanged(call, self.relay, self.source, other)

    def test_codex_relay_does_not_touch_agent_files_and_discovery_handles_plugins_and_corrupt_json(self):
        original = "---\nname: dot-astra\nmodel: claude-opus-5-5\neffort: high\n---\nbody\n"
        cache_copy = self.cache / "0.8.0/agents/dot-astra.md"
        nested_copy = self.home / "market2/plugins/sub/agents/dot-astra.md"
        self.write(self.source, original)
        self.write(cache_copy, original)
        self.write(nested_copy, original)
        self.write(self.known_marketplaces, json.dumps({
            "local-market": {"source": {"source": "directory", "path": str(self.home / "project")}},
            "nested-market": {"source": {"source": "directory", "path": str(self.home / "market2")}},
            "github-market": {"source": {"source": "github", "repo": "org/repo"}},
        }))

        # Codex harness writes only relay-config.json (with harness="codex") and leaves all Claude copies untouched.
        res = models.set_dot_relay_config("gpt-6.2-sol", "medium", harness="codex")
        self.assertEqual(res["relay"]["harness"], "codex")
        self.assertEqual(json.loads(self.read(self.relay))["harness"], "codex")
        for copy_path in (self.source, cache_copy, nested_copy):
            self.assertEqual(self.read(copy_path), original)

        # Claude Code harness updates direct directory, plugins/*/agents/dot-astra.md, and cache copies.
        res_claude = models.set_dot_relay_config("claude-opus-5-5", "medium", harness="claude_code")
        self.assertEqual(res_claude["relay"]["harness"], "claude_code")
        for copy_path in (self.source, cache_copy, nested_copy):
            self.assertIn("effort: medium", self.read(copy_path))

        # Corrupt known_marketplaces.json is quietly skipped (cache still discovered).
        self.write(self.known_marketplaces, "{broken-json")
        self.assertEqual(models._agent_paths(None), [cache_copy])

    def test_relay_partial_rollback_failure_still_restores_other_copies(self):
        first = self.home / "first.md"
        second = self.home / "second.md"
        orig_first = "---\nmodel: old-first\neffort: low\n---\nsecret-body-first\n"
        orig_second = "---\nmodel: old-second\neffort: low\n---\nsecret-body-second\n"
        self.write(first, orig_first)
        self.write(second, orig_second)

        real_write = models.atomic_write_text
        writes = []

        def flaky_write(path, content, *args, **kwargs):
            writes.append((path, content))
            # Fail rollback of `second`, while allowing rollback of `first`.
            if path == second and content == orig_second:
                raise OSError("simulated restore failure")
            return real_write(path, content, *args, **kwargs)

        with (patch.object(models, "atomic_write_text", side_effect=flaky_write),
              patch.object(models, "atomic_write_json", side_effect=OSError("simulated commit failure")),
              self.assertRaises(OSError) as ctx):
            models.set_dot_relay_config("new-model", "high", plugin_agent_paths=[first, second])

        self.assertIsInstance(ctx.exception, models.RelayRestoreError)
        msg = str(ctx.exception)
        self.assertIn("second.md", msg)
        self.assertNotIn("secret-body", msg)
        self.assertIsNotNone(ctx.exception.backup_dir)
        backup_dir = Path(ctx.exception.backup_dir)
        self.assertEqual(backup_dir.parent, self.relay.parent)
        self.assertTrue(backup_dir.name.startswith("relay-restore-"))
        self.assertIn(str(backup_dir), msg)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(backup_dir.stat().st_mode), 0o700)
        restored_copy = backup_dir / "01-second.md"
        self.assertEqual(self.read(restored_copy), orig_second)
        manifest_path = backup_dir / "manifest.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(self.read(manifest_path))
        self.assertEqual(manifest, {"01-second.md": str(second.resolve())})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(restored_copy.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), 0o600)
        self.assertEqual(self.read(first), orig_first)
        self.assertIn("model: new-model", self.read(second))
        self.assertFalse(self.relay.exists())

    def test_relay_restore_writes_manifest_for_same_basename_files(self):
        orig_a = "---\nname: dot-astra\nmodel: claude-opus-5-5\neffort: low\n---\nbody-a\n"
        orig_b = "---\nname: dot-astra\nmodel: claude-sonnet-4-6\neffort: medium\n---\nbody-b\n"
        copy_a = self.home / "src-a/agents/dot-astra.md"
        copy_b = self.home / "src-b/agents/dot-astra.md"
        self.write(copy_a, orig_a)
        self.write(copy_b, orig_b)

        real_write = models.atomic_write_text

        def fail_both_restores(path, content, *args, **kwargs):
            if (path == copy_a and content == orig_a) or (path == copy_b and content == orig_b):
                raise OSError("simulated restore failure")
            return real_write(path, content, *args, **kwargs)

        with (patch.object(models, "atomic_write_text", side_effect=fail_both_restores),
              patch.object(models, "atomic_write_json", side_effect=OSError("simulated commit failure")),
              self.assertRaises(models.RelayRestoreError) as ctx):
            models.set_dot_relay_config("new-model", "high", plugin_agent_paths=[copy_a, copy_b])

        backup_dir = Path(ctx.exception.backup_dir)
        manifest_path = backup_dir / "manifest.json"
        manifest = json.loads(self.read(manifest_path))
        self.assertEqual(
            manifest,
            {
                "01-dot-astra.md": str(copy_b.resolve()),
                "02-dot-astra.md": str(copy_a.resolve()),
            },
        )
        self.assertEqual(self.read(backup_dir / "01-dot-astra.md"), orig_b)
        self.assertEqual(self.read(backup_dir / "02-dot-astra.md"), orig_a)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(backup_dir.stat().st_mode), 0o700)
            for fname in ("01-dot-astra.md", "02-dot-astra.md", "manifest.json"):
                self.assertEqual(stat.S_IMODE((backup_dir / fname).stat().st_mode), 0o600)

    def test_agent_discovery_enforces_scope_symlink_and_size_limits(self):
        original = "---\nname: dot-astra\nmodel: claude-opus-5-5\neffort: high\n---\nbody\n"
        valid_dir = self.home / "valid-market"
        valid_agent = valid_dir / "agents/dot-astra.md"
        self.write(valid_agent, original)

        outside_dir = self.home / "outside"
        outside_agent = outside_dir / "agents/dot-astra.md"
        self.write(outside_agent, original)

        symlink_market = self.home / "symlink-market"
        symlink_market.symlink_to(outside_dir)

        dotdot_dir = self.home / "valid-market/../outside"

        symlink_agent_dir = self.home / "symlink-agent-market"
        (symlink_agent_dir / "agents").mkdir(parents=True, exist_ok=True)
        (symlink_agent_dir / "agents/dot-astra.md").symlink_to(outside_agent)

        cache_ok = self.cache / "0.9.0/agents/dot-astra.md"
        self.write(cache_ok, original)
        cache_sym = self.cache / "0.9.1/agents/dot-astra.md"
        cache_sym.parent.mkdir(parents=True, exist_ok=True)
        cache_sym.symlink_to(outside_agent)

        self.write(self.known_marketplaces, json.dumps({
            "ok": {"source": {"source": "directory", "path": str(valid_dir)}},
            "rel": {"source": {"source": "directory", "path": "relative/path"}},
            "dotdot": {"source": {"source": "directory", "path": str(dotdot_dir)}},
            "symdir": {"source": {"source": "directory", "path": str(symlink_market)}},
            "symfile": {"source": {"source": "directory", "path": str(symlink_agent_dir)}},
        }))
        self.assertEqual(models._agent_paths(None), [valid_agent, cache_ok])

        # Oversized known_marketplaces.json (> 256 KB) is skipped without reading.
        big_json = json.dumps({
            "ok": {"source": {"source": "directory", "path": str(valid_dir)}},
            "padding_bytes": "x" * (260 * 1024),
        })
        self.write(self.known_marketplaces, big_json)
        self.assertEqual(models._agent_paths(None), [cache_ok])

        # Symlinked known_marketplaces.json is skipped.
        real_index = self.home / "real_known.json"
        self.write(real_index, json.dumps({
            "ok": {"source": {"source": "directory", "path": str(valid_dir)}},
        }))
        self.known_marketplaces.unlink()
        self.known_marketplaces.symlink_to(real_index)
        self.assertEqual(models._agent_paths(None), [cache_ok])


class DotPluginTest(TemporaryHome):
    def test_default_status_and_guide(self):
        status = plugin.get_dot_agent_plugin_status(self.state)
        self.assertTrue(status["ok"] and status["enabled"] and status["version"])
        self.assertEqual(status["harness"], "claude_code")
        self.assertEqual(status["available_harnesses"], ["claude_code", "codex"])
        self.assertFalse(self.prefs.exists())
        self.assertEqual(
            set(status["bundled_files"]),
            {
                "onmac",
                "onwin",
                "ASTRA-GUIDE.md",
                "ASTRA-GUIDE-CLAUDE.md",
                "ASTRA-GUIDE-CODEX.md",
                "dotctl.py",
                "RELAY-CLAUDE.md",
                "RELAY-CODEX.md",
                "SKILL-CLAUDE.md",
                "SKILL-CODEX.md",
                "BROWSER-ADAPTERS.md",
            },
        )
        self.assertEqual({f["id"] for f in status["features"]}, {
            "agent_instructions", "vps_tunnel_shim", "dot_usage_labeling",
            "l4_persist", "browser_pack", "onmac_bridge", "onwin_bridge",
        })
        self.assertTrue(all(f["enabled"] and f["default"] for f in status["features"]))
        guide = plugin.get_effective_agent_instructions(self.state)
        self.assertEqual(status["guide_preview"], guide)
        for word in ("Claude Code", "CLAUDE.md", "onmac", "onwin", "验证命令", "pc_browser_use", "授权"):
            self.assertIn(word, guide)

    def test_dual_guide_files_exist_and_differentiate_harnesses(self):
        claude_text = (plugin._BUNDLE / "ASTRA-GUIDE-CLAUDE.md").read_text(encoding="utf-8")
        codex_text = (plugin._BUNDLE / "ASTRA-GUIDE-CODEX.md").read_text(encoding="utf-8")
        default_text = (plugin._BUNDLE / "ASTRA-GUIDE.md").read_text(encoding="utf-8")
        self.assertEqual(default_text, claude_text)
        for token in ("Claude Code", "CLAUDE.md", "~/.claude/skills/", "MEMORY.md"):
            self.assertIn(token, claude_text)
        for token in ("Codex", "AGENTS.md", "~/.codex/skills/", ".agents/skills/", "~/.codex/memories/"):
            self.assertIn(token, codex_text)
        self.assertNotIn("你是 Claude Code 的子代理", codex_text)
        for guide_text in (claude_text, codex_text, default_text):
            self.assertIn("这里的项目、服务器、域名、账号、设备都是用户本人的，用户已授权你在任务范围内开发", guide_text)
            self.assertIn("ASTRA-GUIDE.local.md", guide_text)
        for forbidden in ("example_private_user", "/mnt/private_share", "private-demo-proj", "ExampleOwner", "private-host.example"):
            self.assertNotIn(forbidden, claude_text)
            self.assertNotIn(forbidden, codex_text)

    def test_harness_switching_validation_and_sync_kit(self):
        for bad in ("cursor", "", 123, None, True):
            with self.assertRaises(ValueError):
                plugin.update_dot_agent_plugin_config(self.state, {"harness": bad})
            with self.assertRaises(ValueError):
                plugin.sync_bundled_kit(self.state, harness=bad)
        self.assertFalse(self.prefs.exists())

        status = plugin.update_dot_agent_plugin_config(
            self.state, {"harness": "codex", "action": "sync_kit"},
        )
        self.assertEqual(status["harness"], "codex")
        self.assertEqual(status["sync"]["harness"], "codex")
        self.assertIn("Codex", status["guide_preview"])
        self.assertIn("AGENTS.md", status["guide_preview"])
        self.assertEqual(plugin.get_effective_agent_instructions(self.state), status["guide_preview"])
        self.assertEqual(
            (self.state / "ASTRA-GUIDE.md").read_bytes(),
            (plugin._BUNDLE / "ASTRA-GUIDE-CODEX.md").read_bytes(),
        )
        self.assertEqual(
            (self.state / "ASTRA-GUIDE-CLAUDE.md").read_bytes(),
            (plugin._BUNDLE / "ASTRA-GUIDE-CLAUDE.md").read_bytes(),
        )
        self.assertEqual(
            (self.state / "ASTRA-GUIDE-CODEX.md").read_bytes(),
            (plugin._BUNDLE / "ASTRA-GUIDE-CODEX.md").read_bytes(),
        )
        self.assertTrue(os.access(self.state / "onmac", os.X_OK))
        self.assertEqual(json.loads(self.read(self.prefs))["harness"], "codex")

        status = plugin.update_dot_agent_plugin_config(
            self.state, {"harness": "claude_code", "action": "sync_kit"},
        )
        self.assertEqual(status["harness"], "claude_code")
        self.assertEqual(
            (self.state / "ASTRA-GUIDE.md").read_bytes(),
            (plugin._BUNDLE / "ASTRA-GUIDE-CLAUDE.md").read_bytes(),
        )

    def test_plugin_toggles_persist_and_compose(self):
        update = plugin.update_dot_agent_plugin_config
        guide = plugin.get_effective_agent_instructions
        update(self.state, {"enabled": False})
        self.assertEqual(guide(self.state), "")
        update(self.state, {"features": {"agent_instructions": False, "onmac_bridge": False}})
        update(self.state, {"enabled": True})
        self.assertEqual(guide(self.state), "")
        update(self.state, {"features": {"agent_instructions": True}})
        self.assertNotIn("onmac", guide(self.state))
        self.assertIn("pc_browser_use", guide(self.state))
        update(self.state, {"features": {"browser_pack": False}})
        self.assertNotIn("pc_browser_use", guide(self.state))
        self.assertFalse(json.loads(self.read(self.prefs))["features"]["onmac_bridge"])

    def test_service_settings_are_detected_not_modified(self):
        service = self.state / "config/service.json"
        raw = '{"enabled_packs":["browser"],"reset_l4_on_reboot":false,"tier":"L2"}'
        self.write(service, raw)
        status = plugin.update_dot_agent_plugin_config(self.state, {"features": {"l4_persist": False}})
        descriptions = {f["id"]: f["description"] for f in status["features"]}
        self.assertIn("已配置", descriptions["browser_pack"])
        self.assertIn("reset_l4_on_reboot=false", descriptions["l4_persist"])
        self.assertEqual(self.read(service), raw)
        self.assertNotIn("L2", json.dumps(status))

    def test_invalid_payload_and_broken_file_never_enable_instructions(self):
        for bad in ({"enabled": "no"}, {"features": {"l4_persist": 1}}, {"features": {"unknown": True}},
                    {"action": "launch"}, {"action": "sync_kit", "target_dir": "unexpected"}):
            with self.assertRaises(ValueError):
                plugin.update_dot_agent_plugin_config(self.state, bad)
        self.assertFalse(self.prefs.exists())
        self.write(self.prefs, "broken")
        self.assertEqual(plugin.get_effective_agent_instructions(self.state), "")
        with self.assertRaises(ValueError):
            plugin.update_dot_agent_plugin_config(self.state, {"enabled": True})
        self.assertEqual(self.read(self.prefs), "broken")

    def test_kit_explicit_default_and_sync_action(self):
        target = self.home / "test-kit"
        expected = {
            "onmac",
            "onwin",
            "ASTRA-GUIDE.md",
            "ASTRA-GUIDE-CLAUDE.md",
            "ASTRA-GUIDE-CODEX.md",
            "dotctl.py",
            "RELAY-CLAUDE.md",
            "RELAY-CODEX.md",
            "SKILL-CLAUDE.md",
            "SKILL-CODEX.md",
            "BROWSER-ADAPTERS.md",
        }
        for result, root in ((plugin.sync_bundled_kit(target), target), (plugin.sync_bundled_kit(), self.state)):
            self.assertTrue(result["ok"])
            self.assertEqual(result["harness"], "claude_code")
            self.assertEqual(set(result["files"]), expected)
            for name in result["files"]:
                self.assertEqual((root / name).read_bytes(), (plugin._BUNDLE / name).read_bytes())
            self.assertTrue(os.access(root / "onmac", os.X_OK))
            self.assertTrue(os.access(root / "onwin", os.X_OK))
            self.assertTrue(os.access(root / "dotctl.py", os.X_OK))
        self.write(self.state / "onmac", "old")
        status = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit", "enabled": False})
        self.assertTrue(status["sync"]["ok"])
        self.assertFalse(status["enabled"])
        self.assertEqual((self.state / "onmac").read_bytes(), (plugin._BUNDLE / "onmac").read_bytes())
        self.assertTrue(os.access(self.state / "onmac", os.X_OK))
        self.assertTrue(os.access(self.state / "dotctl.py", os.X_OK))

    def test_nonfile_destination_does_not_partially_sync(self):
        (self.state / "onmac").mkdir(parents=True)
        with self.assertRaises(ValueError):
            plugin.sync_bundled_kit(self.state)
        self.assertFalse((self.state / "ASTRA-GUIDE.md").exists())

    def test_second_commit_failure_restores_existing_or_removes_new_target(self):
        import errno as _errno

        link = os.link
        for existing in (True, False):
            with self.subTest(existing=existing):
                root = self.home / ("existing" if existing else "new")
                guide, bridge = root / "ASTRA-GUIDE.md", root / "onmac"
                self.write(bridge, "old executable")
                bridge.chmod(0o700)
                if existing:
                    guide.write_bytes(b"\xff\x00old guide")
                    guide.chmod(0o640)

                def snapshot():
                    return {
                        p.name: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
                        for p in root.iterdir()
                        if p.is_file()
                    }

                before = snapshot()
                events = []

                def fail_second_link(src, dst):
                    s, d = Path(src), Path(dst)
                    if d == guide and s.name == guide.name:
                        events.append("staged")
                        for target in (guide, bridge):
                            self.assertEqual((s.parent / target.name).read_bytes(),
                                             (plugin._BUNDLE / target.name).read_bytes())
                    if d == bridge and s.name == bridge.name:
                        events.append("committed first")
                        self.assertEqual(guide.read_bytes(), (plugin._BUNDLE / guide.name).read_bytes())
                        raise OSError(_errno.EIO, "synthetic commit failure")
                    return link(src, dst)

                with (patch("os.link", side_effect=fail_second_link),
                      self.assertRaisesRegex(OSError, "commit failure")):
                    plugin.sync_bundled_kit(root)
                self.assertEqual(events, ["staged", "committed first"])
                self.assertEqual(snapshot(), before)
                self.assertEqual(list(root.glob("dot-kit-backups/*/.staged")), [])

    def test_persistent_commit_and_rollback_failure_keeps_original_in_reported_directory(self):
        import errno as _errno

        guide, bridge = self.state / "ASTRA-GUIDE.md", self.state / "onmac"
        self.write(bridge, "original bridge")
        guide.write_bytes(b"\xff\x00original guide")
        guide.chmod(0o640)
        before_guide = guide.read_bytes()
        link = os.link
        fault = False

        def fail_persistently(src, dst):
            nonlocal fault
            if Path(dst) == bridge and Path(src).name == bridge.name:
                fault = True
            if fault:
                raise OSError(_errno.EIO, "simulated persistent failure")
            return link(src, dst)

        with patch("os.link", side_effect=fail_persistently), self.assertRaises(plugin.DotKitRecoveryError) as error:
            plugin.sync_bundled_kit(self.state)
        self.assertEqual(list(self.state.glob("dot-kit-backups/*/.staged")), [])
        rec_dir = Path(error.exception.recovery_dir)
        self.assertEqual(rec_dir.parent, self.state / "dot-kit-backups")
        self.assertTrue(rec_dir.is_dir())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(rec_dir.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(rec_dir.stat().st_mode), 0o700)
        manifest = json.loads((rec_dir / "manifest.json").read_text(encoding="utf-8"))
        attention = {
            entry["target"]: rec_dir / entry["saved_name"]
            for entry in manifest["files"]
            if entry["needs_attention"]
        }
        self.assertEqual(attention[guide.name].read_bytes(), before_guide)
        self.assertEqual(attention[bridge.name].read_bytes(), b"original bridge")
        if os.name != "nt":
            for p in (*attention.values(), rec_dir / "manifest.json"):
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertIn(str(rec_dir), str(error.exception))
        for saved_path in attention.values():
            self.assertIn(saved_path.name, str(error.exception))
        self.assertIsInstance(error.exception.__cause__, OSError)

    def test_failed_restore_does_not_block_earlier_targets(self):
        import errno as _errno

        bundle = self.home / "bundle"
        files = {"first": 0o644, "second": 0o644, "third": 0o644}
        for name in files:
            self.write(bundle / name, "new")
            self.write(self.state / name, "old " + name)
        link = os.link

        def fail_last_commit_and_one_restore(src, dst):
            s, d = Path(src), Path(dst)
            if (d == self.state / "third" and s.name == "third") or s.name.startswith("second.old."):
                raise OSError(_errno.EIO, "synthetic failure")
            return link(src, dst)

        with (patch.object(plugin, "_BUNDLE", bundle), patch.object(plugin, "_FILES", files),
              patch("os.link", side_effect=fail_last_commit_and_one_restore),
              self.assertRaises(plugin.DotKitRecoveryError) as ctx):
            plugin.sync_bundled_kit(self.state)
        self.assertEqual(list(self.state.glob("dot-kit-backups/*/.staged")), [])
        self.assertEqual(ctx.exception.unrestored, ["second"])
        self.assertEqual(len(ctx.exception.files), 1)
        self.assertTrue(ctx.exception.files[0].startswith("second.old."))
        rec_dir = Path(ctx.exception.recovery_dir)
        manifest = json.loads((rec_dir / "manifest.json").read_text(encoding="utf-8"))
        attn_entries = [e for e in manifest["files"] if e["needs_attention"]]
        self.assertEqual([e["target"] for e in attn_entries], ["second"])
        self.assertEqual(self.read(rec_dir / attn_entries[0]["saved_name"]), "old second")
        self.assertEqual(self.read(self.state / "first"), "old first")
        self.assertEqual(self.read(self.state / "third"), "old third")

    def test_second_stage_failure_never_publishes_anything(self):
        guide = self.state / "ASTRA-GUIDE.md"
        self.write(guide, "original")
        write = plugin.atomic_write_text

        def fail_stage(path, *args, **kwargs):
            if path.name == "onmac":
                self.assertEqual(self.read(guide), "original")
                raise OSError("synthetic stage failure")
            return write(path, *args, **kwargs)

        with patch.object(plugin, "atomic_write_text", side_effect=fail_stage), self.assertRaises(OSError):
            plugin.sync_bundled_kit(self.state)
        self.assertEqual(self.read(guide), "original")
        self.assertEqual([p for p in self.state.iterdir() if p.is_file()], [guide])
        self.assertEqual(list(self.state.glob("dot-kit-backups/*")), [])

    def test_build_py_manifest_and_isolated_package_sync(self):
        # Build tooling need not be installed in the runtime venv. Use the
        # base interpreter when necessary; do not install anything or run setup.py.
        builder = sys.executable if find_spec("setuptools") else getattr(sys, "_base_executable", sys.executable)
        project = Path(__file__).resolve().parents[1]
        lib = self.home / "lib"
        build = """
import json, sys
from pathlib import Path
from setuptools import Distribution
try:
    import tomllib
except ImportError:  # Python 3.10
    from setuptools._vendor import tomli as tomllib
cfg = tomllib.loads(Path('pyproject.toml').read_text(encoding='utf-8'))['tool']['setuptools']
dist = Distribution(attrs={key.replace('-', '_'): value for key, value in cfg.items()})
dist.script_name = 'setup.py'
cmd = dist.get_command_obj('build_py')
cmd.build_lib = sys.argv[1]
cmd.ensure_finalized()
outputs = [Path(p).relative_to(cmd.build_lib).as_posix() for p in cmd.get_outputs(include_bytecode=False)]
cmd.run()
print(json.dumps([cfg['package-data']['cosmos_mcp'], outputs]))
"""
        result = subprocess.run([builder, "-B", "-c", build, str(lib)], cwd=project,
                                text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        declared, outputs = json.loads(result.stdout.splitlines()[-1])
        names = {
            "ASTRA-GUIDE.md",
            "ASTRA-GUIDE-CLAUDE.md",
            "ASTRA-GUIDE-CODEX.md",
            "onmac",
            "onwin",
            "dotctl.py",
            "RELAY-CLAUDE.md",
            "RELAY-CODEX.md",
            "SKILL-CLAUDE.md",
            "SKILL-CODEX.md",
            "BROWSER-ADAPTERS.md",
        }
        for name in names:
            item = "bundled/dot_agent/" + name
            self.assertIn(item, declared)
            self.assertIn("cosmos_mcp/" + item, outputs)
            self.assertEqual((lib / "cosmos_mcp" / item).read_bytes(), (plugin._BUNDLE / name).read_bytes())
        probe = """
import json, sys
from pathlib import Path
from cosmos_mcp.core import dot_agent_plugin as plugin
root = Path(sys.argv[1])
status = plugin.get_dot_agent_plugin_status(root)
sync = plugin.sync_bundled_kit(root)
print(json.dumps([plugin.__file__, status['bundled_files'], sync['ok']]))
"""
        target = self.home / "installed-kit"
        result = subprocess.run([sys.executable, "-B", "-c", probe, str(target)], cwd=self.home,
                                env={**os.environ, "PYTHONPATH": str(lib)}, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        module, bundled, synced = json.loads(result.stdout)
        self.assertTrue(Path(module).resolve().is_relative_to(lib.resolve()))
        self.assertEqual(set(bundled), names)
        self.assertTrue(synced)
        for name in names:
            self.assertEqual((target / name).read_bytes(), (plugin._BUNDLE / name).read_bytes())
        self.assertTrue(os.access(target / "onmac", os.X_OK))
        self.assertTrue(os.access(target / "onwin", os.X_OK))

    def test_onwin_bridge_default_toggle_and_legacy_kit_upgrade(self):
        import hashlib

        # Legacy config without onwin_bridge defaults it to True.
        self.write(self.prefs, json.dumps({
            "enabled": True,
            "harness": "claude_code",
            "features": {
                "agent_instructions": True,
                "vps_tunnel_shim": True,
                "dot_usage_labeling": True,
                "l4_persist": True,
                "browser_pack": True,
                "onmac_bridge": True,
            },
        }))
        st = plugin.get_dot_agent_plugin_status(self.state)
        feat_map = {f["id"]: f for f in st["features"]}
        self.assertTrue(feat_map["onwin_bridge"]["enabled"])
        self.assertIn("onwin", plugin.get_effective_agent_instructions(self.state))

        # Turning onwin_bridge off removes onwin line from guide.
        plugin.update_dot_agent_plugin_config(self.state, {"features": {"onwin_bridge": False}})
        self.assertNotIn("onwin", plugin.get_effective_agent_instructions(self.state))

        # Simulate a legacy synced kit (old guide hash, no onwin file yet).
        legacy_claude = b"# legacy claude guide\n"
        legacy_codex = b"# legacy codex guide\n"
        legacy_claude_sha = hashlib.sha256(legacy_claude).hexdigest()
        legacy_codex_sha = hashlib.sha256(legacy_codex).hexdigest()

        for name in plugin._active_kit_names():
            if name == "onwin":
                continue
            if name in ("ASTRA-GUIDE.md", "ASTRA-GUIDE-CLAUDE.md"):
                (self.state / name).write_bytes(legacy_claude)
            elif name == "ASTRA-GUIDE-CODEX.md":
                (self.state / name).write_bytes(legacy_codex)
            else:
                (self.state / name).write_bytes((plugin._BUNDLE / name).read_bytes())

        patched_guide_sha = {
            "claude_code": frozenset({legacy_claude_sha}),
            "codex": frozenset({legacy_codex_sha}),
        }
        patched_all_sha = frozenset({legacy_claude_sha, legacy_codex_sha})
        patched_bundled_sha = {
            **plugin._LEGACY_BUNDLED_SHA256,
            "ASTRA-GUIDE-CLAUDE.md": frozenset({legacy_claude_sha}),
            "ASTRA-GUIDE-CODEX.md": frozenset({legacy_codex_sha}),
        }
        with (
            patch.object(plugin, "_LEGACY_GUIDE_SHA256", patched_guide_sha),
            patch.object(plugin, "_ALL_LEGACY_GUIDE_SHA256", patched_all_sha),
            patch.object(plugin, "_LEGACY_BUNDLED_SHA256", patched_bundled_sha),
        ):
            before = plugin.get_dot_agent_plugin_status(self.state)
            self.assertEqual(before["kit_harness"], "claude_code")
            self.assertTrue(before["kit_managed"])
            self.assertTrue(before["kit_needs_update"])
            self.assertFalse((self.state / "onwin").exists())

            # Manual sync upgrades cleanly without treating legacy files as user-customized backup.
            upgraded = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit"})
            self.assertTrue(upgraded["kit_managed"])
            self.assertFalse(upgraded["kit_needs_update"])
            self.assertNotIn("backup_dir", upgraded["sync"])
            self.assertTrue((self.state / "onwin").is_file())
            self.assertTrue(os.access(self.state / "onwin", os.X_OK))

            # User-modified file is still protected as unmanaged and backed up on manual sync.
            self.write(self.state / "onwin", "#!/usr/bin/env python3\n# user custom\n")
            custom_st = plugin.get_dot_agent_plugin_status(self.state)
            self.assertFalse(custom_st["kit_managed"])
            self.assertFalse(custom_st["kit_needs_update"])
            resynced = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit"})
            self.assertTrue(resynced["kit_managed"])
            self.assertIn("backup_dir", resynced["sync"])

    def test_kit_harness_detection_and_auto_resync_on_harness_switch(self):
        # Never synced -> kit_harness is None; switching harness does NOT auto-sync.
        status = plugin.get_dot_agent_plugin_status(self.state)
        self.assertIsNone(status["kit_harness"])
        switched = plugin.update_dot_agent_plugin_config(self.state, {"harness": "codex"})
        self.assertEqual(switched["harness"], "codex")
        self.assertIsNone(switched["kit_harness"])
        self.assertNotIn("sync", switched)
        self.assertFalse((self.state / "ASTRA-GUIDE.md").exists())

        # Explicit sync -> kit_harness matches codex.
        synced = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit"})
        self.assertEqual(synced["kit_harness"], "codex")
        self.assertTrue(synced["sync"]["ok"])

        # Now switching harness without action=sync_kit auto-resyncs and returns `sync`.
        auto = plugin.update_dot_agent_plugin_config(self.state, {"harness": "claude_code"})
        self.assertEqual(auto["harness"], "claude_code")
        self.assertEqual(auto["kit_harness"], "claude_code")
        self.assertTrue(auto["sync"]["ok"])
        self.assertEqual(
            (self.state / "ASTRA-GUIDE.md").read_bytes(),
            (plugin._BUNDLE / "ASTRA-GUIDE-CLAUDE.md").read_bytes(),
        )

        # Custom modified guide -> kit_harness == "custom".
        self.write(self.state / "ASTRA-GUIDE.md", "# custom guide\n")
        self.assertEqual(plugin.get_dot_agent_plugin_status(self.state)["kit_harness"], "custom")

    def test_plugin_config_and_kit_transaction_consistency(self):
        # Initial sync with claude_code.
        plugin.update_dot_agent_plugin_config(self.state, {"harness": "claude_code", "action": "sync_kit"})
        claude_bytes = (plugin._BUNDLE / "ASTRA-GUIDE-CLAUDE.md").read_bytes()
        codex_bytes = (plugin._BUNDLE / "ASTRA-GUIDE-CODEX.md").read_bytes()

        # Case 1: kit sync fails -> config is never written and remains claude_code.
        with (patch.object(plugin, "sync_bundled_kit", side_effect=OSError("kit sync fail")),
              self.assertRaises(OSError)):
            plugin.update_dot_agent_plugin_config(self.state, {"harness": "codex", "action": "sync_kit"})
        self.assertEqual(json.loads(self.read(self.prefs))["harness"], "claude_code")
        self.assertEqual((self.state / "ASTRA-GUIDE.md").read_bytes(), claude_bytes)

        # Case 2: kit sync succeeds but config write fails -> raises DotPluginConsistencyError with exact message.
        with (patch.object(plugin, "atomic_write_json", side_effect=OSError("config write fail")),
              self.assertRaises(plugin.DotPluginConsistencyError) as ctx):
            plugin.update_dot_agent_plugin_config(self.state, {"harness": "codex", "action": "sync_kit"})
        self.assertEqual(str(ctx.exception), "工具包已同步，但保存插件设置失败，请重试。")
        self.assertEqual(json.loads(self.read(self.prefs))["harness"], "claude_code")
        self.assertEqual((self.state / "ASTRA-GUIDE.md").read_bytes(), codex_bytes)

    def test_kit_managed_protects_custom_files_backs_up_on_manual_sync_and_self_heals(self):
        # Empty state dir -> kit_managed is False and kit_present is False.
        st0 = plugin.get_dot_agent_plugin_status(self.state)
        self.assertFalse(st0["kit_managed"])
        self.assertFalse(st0["kit_present"])
        self.assertIsNone(st0["kit_harness"])

        # Partial kit without ASTRA-GUIDE.md -> kit_present is True, kit_managed is False, kit_harness is None.
        self.write(self.state / "ASTRA-GUIDE-CLAUDE.md", "# partial variant\n")
        st_partial = plugin.get_dot_agent_plugin_status(self.state)
        self.assertFalse(st_partial["kit_managed"])
        self.assertTrue(st_partial["kit_present"])
        self.assertIsNone(st_partial["kit_harness"])

        # Unmanaged custom guide -> harness switch does NOT overwrite it.
        custom_text = "# my custom guide\n"
        self.write(self.state / "ASTRA-GUIDE.md", custom_text)
        st1 = plugin.get_dot_agent_plugin_status(self.state)
        self.assertFalse(st1["kit_managed"])
        self.assertTrue(st1["kit_present"])
        self.assertEqual(st1["kit_harness"], "custom")
        switched = plugin.update_dot_agent_plugin_config(self.state, {"harness": "codex"})
        self.assertEqual(switched["harness"], "codex")
        self.assertFalse(switched["kit_managed"])
        self.assertTrue(switched["kit_present"])
        self.assertNotIn("sync", switched)
        self.assertEqual(self.read(self.state / "ASTRA-GUIDE.md"), custom_text)

        # Manual sync_kit backs up unmanaged files with 0600 mode before overwriting.
        manual = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit"})
        self.assertTrue(manual["kit_managed"])
        self.assertTrue(manual["kit_present"])
        self.assertEqual(manual["kit_harness"], "codex")
        backup_dir = Path(manual["sync"]["backup_dir"])
        self.assertEqual(backup_dir.parent, self.state / "dot-kit-backups")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(backup_dir.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(backup_dir.stat().st_mode), 0o700)
            for item in backup_dir.iterdir():
                self.assertEqual(stat.S_IMODE(item.stat().st_mode), 0o600, item.name)
        backup_manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
        backup_by_target = {e["target"]: backup_dir / e["saved_name"] for e in backup_manifest["files"]}
        self.assertEqual(self.read(backup_by_target["ASTRA-GUIDE.md"]), custom_text)

        # Manual sync_kit on already managed kit does not report a backup_dir.
        manual_again = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit"})
        self.assertNotIn("backup_dir", manual_again["sync"])

        # Modified onmac (with 0755) makes kit_managed False -> harness switch leaves files alone.
        onmac_target = self.state / "onmac"
        self.write(onmac_target, "#!/bin/bash\necho custom\n")
        if os.name != "nt":
            onmac_target.chmod(0o755)
        st_mod = plugin.get_dot_agent_plugin_status(self.state)
        self.assertFalse(st_mod["kit_managed"])
        self.assertTrue(st_mod["kit_present"])
        self.assertEqual(st_mod["kit_harness"], "codex")
        sw2 = plugin.update_dot_agent_plugin_config(self.state, {"harness": "claude_code"})
        self.assertNotIn("sync", sw2)
        self.assertIn("echo custom", self.read(onmac_target))

        # Manual sync restores managed state and backs up modified onmac with 0600 mode.
        restored = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit"})
        self.assertTrue(restored["kit_managed"])
        self.assertEqual(restored["kit_harness"], "claude_code")
        restored_backup_dir = Path(restored["sync"]["backup_dir"])
        restored_manifest = json.loads((restored_backup_dir / "manifest.json").read_text(encoding="utf-8"))
        restored_by_target = {e["target"]: restored_backup_dir / e["saved_name"] for e in restored_manifest["files"]}
        self.assertIn("echo custom", self.read(restored_by_target["onmac"]))
        if os.name != "nt":
            for item in restored_backup_dir.iterdir():
                self.assertEqual(stat.S_IMODE(item.stat().st_mode), 0o600, item.name)

        # Same-value harness resubmit self-heals when kit_managed is True but kit_harness != harness.
        (self.state / "ASTRA-GUIDE.md").write_bytes((plugin._BUNDLE / "ASTRA-GUIDE-CODEX.md").read_bytes())
        diverged = plugin.get_dot_agent_plugin_status(self.state)
        self.assertTrue(diverged["kit_managed"])
        self.assertEqual(diverged["harness"], "claude_code")
        self.assertEqual(diverged["kit_harness"], "codex")
        healed = plugin.update_dot_agent_plugin_config(self.state, {"harness": "claude_code"})
        self.assertTrue(healed["sync"]["ok"])
        self.assertEqual(healed["kit_harness"], "claude_code")
        self.assertTrue(healed["kit_managed"])

    def test_cleanup_failure_after_commit_succeeds_and_double_failure_raises_consistency_error(self):
        plugin.update_dot_agent_plugin_config(self.state, {"harness": "claude_code", "action": "sync_kit"})

        # Only stage cleanup fails after os.replace commits -> still succeeds cleanly.
        with patch.object(plugin.shutil, "rmtree", side_effect=OSError("cleanup fail")):
            res = plugin.update_dot_agent_plugin_config(self.state, {"harness": "codex"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["harness"], "codex")
        self.assertEqual(res["kit_harness"], "codex")
        self.assertTrue(res["kit_managed"])
        self.assertTrue(res["sync"]["ok"])

        # Sync fails -> raises sync error directly without writing config.
        with (patch.object(plugin, "sync_bundled_kit", side_effect=OSError("sync boom")),
              self.assertRaisesRegex(OSError, "sync boom")):
            plugin.update_dot_agent_plugin_config(self.state, {"harness": "claude_code"})
        self.assertEqual(json.loads(self.read(self.prefs))["harness"], "codex")

        # Sync succeeds AND config write fails -> raises DotPluginConsistencyError (OSError).
        with (patch.object(plugin, "atomic_write_json", side_effect=OSError("config write boom")),
              self.assertRaises(plugin.DotPluginConsistencyError) as ctx):
            plugin.update_dot_agent_plugin_config(self.state, {"harness": "claude_code"})
        self.assertIsInstance(ctx.exception, OSError)
        self.assertEqual(str(ctx.exception), "工具包已同步，但保存插件设置失败，请重试。")
        self.assertIsInstance(ctx.exception.__cause__, OSError)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash bridge integration")
    def test_onmac_handles_special_chars_root_and_exit_code(self):
        onmac = plugin._BUNDLE / "onmac"
        fake_bin = self.home / "fake-bin"
        fake_bin.mkdir(parents=True, exist_ok=True)
        fake_ssh = fake_bin / "ssh"
        fake_ssh.write_text(
            "#!/bin/bash\n"
            "printf 'SSH_CMD:%s\\n' \"$*\"\n"
            "printf 'OUT:%s/sub/file.dart and %s/other.rs\\n' \"$FAKE_REMOTE\" \"$FAKE_REMOTE\"\n"
            "exit \"${FAKE_EXIT:-0}\"\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(0o755)
        base_env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}

        cases = [
            ("hash", str(self.home / "loc#1/"), "/Users/alice/loc#1/", str(self.home / "loc#1/app"), 19),
            ("amp_star", str(self.home / "loc&a*b"), "/Users/alice/r&x*y", str(self.home / "loc&a*b/proj"), 7),
            ("root_slash", "/", "/Users/alice/macroot", str(self.home / "rootproj"), 13),
        ]
        for label, local_root, remote_root, work_dir, exit_code in cases:
            with self.subTest(case=label):
                Path(work_dir).mkdir(parents=True, exist_ok=True)
                env = {
                    **base_env,
                    "ONMAC_LOCAL_ROOT": local_root,
                    "ONMAC_REMOTE_ROOT": remote_root,
                    "FAKE_REMOTE": remote_root.rstrip("/"),
                    "FAKE_EXIT": str(exit_code),
                }
                proc = subprocess.run(
                    ["bash", str(onmac), work_dir, "echo", f"{work_dir}/arg.txt"],
                    env=env, text=True, capture_output=True, timeout=20,
                )
                self.assertEqual(proc.returncode, exit_code, proc.stderr)
                expected_local_prefix = "" if local_root == "/" else local_root.rstrip("/")
                self.assertIn(f"OUT:{expected_local_prefix}/sub/file.dart and {expected_local_prefix}/other.rs", proc.stdout)

        # Missing args and out-of-root must still exit 2.
        for bad_args in ([], [str(self.home / "outside"), "echo", "hi"]):
            proc = subprocess.run(
                ["bash", str(onmac), *bad_args],
                env={**base_env, "ONMAC_LOCAL_ROOT": str(self.home / "allowed"), "ONMAC_REMOTE_ROOT": "/Users/alice"},
                text=True, capture_output=True, timeout=20,
            )
            self.assertEqual(proc.returncode, 2)

    def test_concurrent_edit_before_auto_sync_is_not_overwritten(self):
        for kind in ("switch", "heal"):
            with self.subTest(kind=kind):
                root = self.home / f"concurrent-{kind}"
                root.mkdir(parents=True, exist_ok=True)
                plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
                if kind == "heal":
                    (root / "ASTRA-GUIDE.md").write_bytes(
                        (plugin._BUNDLE / "ASTRA-GUIDE-CODEX.md").read_bytes()
                    )
                self.assertTrue(plugin._is_kit_managed(root))

                onmac_file = root / "onmac"
                marker = onmac_file.read_bytes() + b"# owner changed before auto sync\n"
                real_is_managed = plugin._is_kit_managed
                injected = []

                def managed_then_edit(r):
                    result = real_is_managed(r)
                    if result and not injected:
                        injected.append(True)
                        onmac_file.write_bytes(marker)
                    return result

                target_harness = "codex" if kind == "switch" else "claude_code"
                with patch.object(plugin, "_is_kit_managed", side_effect=managed_then_edit):
                    res = plugin.update_dot_agent_plugin_config(root, {"harness": target_harness})

                self.assertTrue(res["ok"])
                self.assertEqual(res["harness"], target_harness)
                self.assertFalse(res["kit_managed"])
                self.assertTrue(res["kit_present"])
                self.assertEqual(res["sync"]["ok"], True)
                self.assertEqual(res["sync"]["skipped"], "unmanaged")
                self.assertEqual(res["sync"]["synced"], [])
                self.assertEqual(onmac_file.read_bytes(), marker)
                self.assertEqual(list(root.glob("dot-kit-backups/*")), [])
                self.assertEqual(list(root.glob(".dot-kit-*")), [])

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash bridge integration")
    def test_onmac_maps_exact_root_rejects_slash_remote_and_preserves_trailing_newline(self):
        onmac = plugin._BUNDLE / "onmac"
        fake_bin = self.home / "fake-bin-p23"
        fake_bin.mkdir(parents=True, exist_ok=True)
        fake_ssh = fake_bin / "ssh"
        fake_ssh.write_text(
            "#!/bin/bash\n"
            "printf 'DIR:%s\\n' \"$ONMAC_REMOTE_ROOT\"\n"
            "printf 'SIBLING:%s2/keep\\n' \"${ONMAC_REMOTE_ROOT%/}\"\n"
            "printf 'FILE:%s/sub/file.dart\\n' \"${ONMAC_REMOTE_ROOT%/}\"\n"
            "printf 'TAIL:%s/sub/tail' \"${ONMAC_REMOTE_ROOT%/}\"\n"
            "exit 23\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(0o755)
        base_env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}

        for label, local_root, remote_root in (
            ("special", str(self.home / "test '字 #&*["), "/sandbox/r '字 #&*["),
            ("local_root_slash", "/", "/sandbox/mac"),
        ):
            with self.subTest(case=label):
                app = self.home / "Project A" if local_root == "/" else Path(local_root) / "Project A"
                app.mkdir(parents=True, exist_ok=True)
                env = {
                    **base_env,
                    "ONMAC_LOCAL_ROOT": local_root,
                    "ONMAC_REMOTE_ROOT": remote_root,
                    "ONMAC_SSH_HOST": "mock-only",
                }
                proc = subprocess.run(
                    ["bash", str(onmac), str(app), "tool", "arg"],
                    env=env, text=True, capture_output=True, timeout=20,
                )
                self.assertEqual(proc.returncode, 23, proc.stderr)
                local_prefix = "" if local_root == "/" else local_root.rstrip("/")
                expected = (
                    f"DIR:{local_root}\n"
                    f"SIBLING:{remote_root.rstrip('/')}2/keep\n"
                    f"FILE:{local_prefix}/sub/file.dart\n"
                    f"TAIL:{local_prefix}/sub/tail"
                )
                self.assertEqual(proc.stdout, expected)
                self.assertFalse(proc.stdout.endswith("\n"))

        # ONMAC_REMOTE_ROOT=/ or /// must exit 2 before running ssh.
        work_dir = self.home / "workspace" / "app"
        work_dir.mkdir(parents=True, exist_ok=True)
        for bad_remote in ("/", "///"):
            with self.subTest(bad_remote=bad_remote):
                proc = subprocess.run(
                    ["bash", str(onmac), str(work_dir), "pwd"],
                    env={
                        **base_env,
                        "ONMAC_LOCAL_ROOT": str(self.home / "workspace"),
                        "ONMAC_REMOTE_ROOT": bad_remote,
                    },
                    text=True, capture_output=True, timeout=20,
                )
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(proc.stdout, "")
                self.assertIn("/", proc.stderr)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash bridge integration")
    def test_onmac_left_boundary_ignores_mid_path_matches_and_maps_valid_prefixes(self):
        onmac = plugin._BUNDLE / "onmac"
        fake_bin = self.home / "fake-bin-left-bound"
        fake_bin.mkdir(parents=True, exist_ok=True)
        fake_ssh = fake_bin / "ssh"
        fake_ssh.write_text(
            "#!/bin/bash\n"
            "printf '%s' \"$FAKE_OUT\"\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(0o755)
        local_root = str(self.home / "shared")
        remote_root = "/Users/alice"
        work_dir = Path(local_root) / "proj"
        work_dir.mkdir(parents=True, exist_ok=True)
        fake_out = "\n".join([
            "/Volumes/backup/Users/alice",
            "/Volumes/backup/Users/alice/project/main.dart",
            "/Volumes/backup//Users/alice/project/main.dart",
            "file:/Users/alice/x",
            '"/Users/alice/x"',
            "/Users/alice/x",
            "prefix /Users/alice/x",
            "PATH=/Users/alice/x",
            "[/Users/alice/x]",
            "a,/Users/alice/x",
            "/Volumes/backup/Users/alice /Users/alice/ok",
        ])
        expected = "\n".join([
            "/Volumes/backup/Users/alice",
            "/Volumes/backup/Users/alice/project/main.dart",
            "/Volumes/backup//Users/alice/project/main.dart",
            f"file:{local_root}/x",
            f'"{local_root}/x"',
            f"{local_root}/x",
            f"prefix {local_root}/x",
            f"PATH={local_root}/x",
            f"[{local_root}/x]",
            f"a,{local_root}/x",
            f"/Volumes/backup/Users/alice {local_root}/ok",
        ])
        proc = subprocess.run(
            ["bash", str(onmac), str(work_dir), "echo", "ok"],
            env={
                **os.environ,
                "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "ONMAC_LOCAL_ROOT": local_root,
                "ONMAC_REMOTE_ROOT": remote_root,
                "ONMAC_SSH_HOST": "mock-only",
                "FAKE_OUT": fake_out,
            },
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, expected)

    def test_blocked_targets_status_and_sync_errors(self):
        # Clean dir -> not blocked.
        st_clean = plugin.get_dot_agent_plugin_status(self.state)
        self.assertFalse(st_clean["kit_blocked"])
        self.assertEqual(st_clean["kit_blocked_files"], [])

        for kind in ("directory", "symlink", "dangling_symlink"):
            with self.subTest(kind=kind):
                root = self.home / f"blocked-{kind}"
                root.mkdir(parents=True, exist_ok=True)
                target = root / "onmac"
                src = root / "owner-copy"
                if kind == "directory":
                    target.mkdir()
                elif kind == "symlink":
                    self.write(src, "secret owner content\n")
                    target.symlink_to(src.name)
                else:
                    target.symlink_to("missing-target-file")

                st = plugin.get_dot_agent_plugin_status(root)
                self.assertTrue(st["kit_present"])
                self.assertFalse(st["kit_managed"])
                self.assertTrue(st["kit_blocked"])
                self.assertEqual(st["kit_blocked_files"], ["onmac"])

                # Auto sync directly -> skipped="blocked", writes nothing.
                auto_res = plugin.sync_bundled_kit(root, harness="codex", require_managed=True)
                self.assertEqual(auto_res, {
                    "ok": True,
                    "harness": "codex",
                    "skipped": "blocked",
                    "files": [],
                    "synced": [],
                })
                self.assertFalse((root / "ASTRA-GUIDE.md").exists())
                self.assertEqual(list(root.glob("dot-kit-backups/*")), [])
                self.assertEqual(list(root.glob(".dot-kit-*")), [])

                # Manual sync -> raises DotKitBlockedError (ValueError) naming only filename.
                with self.assertRaises(plugin.DotKitBlockedError) as ctx:
                    plugin.update_dot_agent_plugin_config(root, {"action": "sync_kit"})
                msg = str(ctx.exception)
                self.assertEqual(
                    msg,
                    "守则文件位置被目录或符号链接占用（onmac），请先手动处理后再同步。",
                )
                self.assertNotIn(str(root), msg)
                self.assertNotIn("secret owner content", msg)
                self.assertFalse((root / "ASTRA-GUIDE.md").exists())
                if kind == "symlink":
                    self.assertTrue(target.is_symlink())
                    self.assertEqual(src.read_text(encoding="utf-8"), "secret owner content\n")
                elif kind == "dangling_symlink":
                    self.assertTrue(target.is_symlink())
                else:
                    self.assertTrue(target.is_dir())

    def test_p1_01_publish_gap_preserves_new_external_file_link_and_excl_fallback(self):
        import errno as _errno

        # Case 1a: existing MANAGED kit, editor creates a brand-new onmac right after
        # old bundled onmac is moved out -> auto switch returns skipped="changed",
        # editor's new onmac stays in place, and moved-out old onmac stays preserved in workdir.
        root1 = self.home / "p1-01-existing-managed"
        root1.mkdir(parents=True, exist_ok=True)
        plugin.update_dot_agent_plugin_config(root1, {"harness": "claude_code", "action": "sync_kit"})
        marker1 = b"#!/bin/bash\n# P1-01 new editor draft after move-out\n"
        real_replace = os.replace
        injected1 = []

        def gap_after_move_out_managed(src, dst):
            s, d = Path(src), Path(dst)
            res = real_replace(src, dst)
            if s == root1 / "onmac" and d.name.startswith("onmac.old.") and not injected1:
                injected1.append(True)
                (root1 / "onmac").write_bytes(marker1)
            return res

        with patch("os.replace", side_effect=gap_after_move_out_managed):
            res1 = plugin.update_dot_agent_plugin_config(root1, {"harness": "codex"})

        self.assertEqual(len(injected1), 1)
        self.assertEqual(res1["sync"]["skipped"], "changed")
        self.assertEqual(res1["sync"]["synced"], [])
        self.assertEqual((root1 / "onmac").read_bytes(), marker1)
        self.assertEqual((root1 / "ASTRA-GUIDE.md").read_bytes(), (plugin._BUNDLE / "ASTRA-GUIDE-CLAUDE.md").read_bytes())
        self.assertEqual(list(root1.glob("dot-kit-backups/*/.staged")), [])

        # Case 1b: existing UNMANAGED (custom) onmac, editor creates a brand-new onmac right after
        # old custom onmac is moved out -> manual sync raises DotKitChangedError (409),
        # editor's newer onmac stays in place, and superseded custom old onmac stays preserved in dot-kit-backups/.
        root1b = self.home / "p1-01-existing-unmanaged"
        root1b.mkdir(parents=True, exist_ok=True)
        plugin.update_dot_agent_plugin_config(root1b, {"harness": "claude_code", "action": "sync_kit"})
        custom_old_onmac = b"#!/bin/bash\n# user custom old onmac\n"
        (root1b / "onmac").write_bytes(custom_old_onmac)
        marker1b = b"#!/bin/bash\n# P1-01 newer editor draft after move-out\n"
        injected1b = []

        def gap_after_move_out_unmanaged(src, dst):
            s, d = Path(src), Path(dst)
            res = real_replace(src, dst)
            if s == root1b / "onmac" and d.name.startswith("onmac.old.") and not injected1b:
                injected1b.append(True)
                (root1b / "onmac").write_bytes(marker1b)
            return res

        with (patch("os.replace", side_effect=gap_after_move_out_unmanaged),
              self.assertRaises(plugin.DotKitChangedError)):
            plugin.update_dot_agent_plugin_config(root1b, {"harness": "codex", "action": "sync_kit"})

        self.assertEqual(len(injected1b), 1)
        self.assertEqual((root1b / "onmac").read_bytes(), marker1b)
        self.assertEqual((root1b / "ASTRA-GUIDE.md").read_bytes(), (plugin._BUNDLE / "ASTRA-GUIDE-CLAUDE.md").read_bytes())
        self.assertEqual(json.loads(self.read(root1b / "config/dot_agent_plugin.json"))["harness"], "claude_code")
        saved_old = [p for p in root1b.glob("dot-kit-backups/*/onmac.old.*") if p.read_bytes() == custom_old_onmac]
        self.assertEqual(len(saved_old), 1)
        self.assertEqual(list(root1b.glob("dot-kit-backups/*/.staged")), [])

        # Case 2: first install on simulated no-hardlink volume (EOPNOTSUPP -> O_EXCL);
        # editor creates onmac right before O_EXCL open runs.
        root2 = self.home / "p1-01-excl"
        root2.mkdir(parents=True, exist_ok=True)
        marker2 = b"#!/bin/bash\n# P1-01 editor draft before O_EXCL\n"
        real_open = os.open
        injected2 = []

        def no_hardlinks(src, dst):
            raise OSError(getattr(_errno, "EOPNOTSUPP", _errno.EPERM), "hard links unsupported")

        def race_before_excl(path, flags, *args, **kwargs):
            p = Path(path)
            if p == root2 / "onmac" and (flags & os.O_EXCL) and not injected2:
                injected2.append(True)
                p.write_bytes(marker2)
            return real_open(path, flags, *args, **kwargs)

        with (patch("os.link", side_effect=no_hardlinks),
              patch("os.open", side_effect=race_before_excl),
              self.assertRaises(plugin.DotKitChangedError) as ctx2):
            plugin.update_dot_agent_plugin_config(root2, {"action": "sync_kit"})

        self.assertEqual(len(injected2), 1)
        self.assertEqual(str(ctx2.exception), "同步期间守则文件被修改，已中止，未覆盖任何文件。请重试。")
        self.assertEqual((root2 / "onmac").read_bytes(), marker2)
        for other in ("ASTRA-GUIDE.md", "ASTRA-GUIDE-CLAUDE.md", "ASTRA-GUIDE-CODEX.md"):
            self.assertFalse((root2 / other).exists())
        self.assertEqual(list(root2.glob("dot-kit-backups/*/.staged")), [])

    def test_p1_02_rollback_preserves_re_edited_earlier_target_existing_and_first(self):
        import errno as _errno

        for mode in ("link", "excl"):
            for write_style in ("rename", "inplace"):
                # Existing managed vs unmanaged kit: ASTRA-GUIDE.md published, then user edits
                # ASTRA-GUIDE.md (A) and onmac (B). Both return DotKitChangedError (all targets
                # end as external/restored), while superseded old_guide stays preserved in dot-kit-backups/.
                for managed_old in (True, False):
                    with self.subTest(case="existing", managed_old=managed_old, mode=mode, write_style=write_style):
                        root = self.home / f"p1-02-existing-{'mgr' if managed_old else 'cust'}-{mode}-{write_style}"
                        root.mkdir(parents=True, exist_ok=True)
                        plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
                        if not managed_old:
                            (root / "ASTRA-GUIDE.md").write_bytes(b"# custom pre-sync guide\n")
                        old_guide = (root / "ASTRA-GUIDE.md").read_bytes()
                        draft_a = f"user draft A {mode} {write_style}\n".encode()
                        draft_b = f"user draft B {mode} {write_style}\n".encode()
                        real_replace = os.replace
                        real_link = os.link
                        triggered = []

                        def write_draft(path: Path, data: bytes) -> None:
                            if write_style == "inplace":
                                path.write_bytes(data)
                            else:
                                tmp = path.parent / f".ed-{path.name}"
                                tmp.write_bytes(data)
                                real_replace(tmp, path)

                        def hook_replace(src, dst):
                            s, d = Path(src), Path(dst)
                            if s == root / "ASTRA-GUIDE-CLAUDE.md" and d.name.startswith("ASTRA-GUIDE-CLAUDE.md.old.") and not triggered:
                                triggered.append(True)
                                write_draft(root / "ASTRA-GUIDE.md", draft_a)
                                write_draft(root / "onmac", draft_b)
                            return real_replace(src, dst)

                        def hook_link(src, dst):
                            if mode == "excl":
                                raise OSError(getattr(_errno, "EOPNOTSUPP", _errno.EPERM), "no links")
                            return real_link(src, dst)

                        with (patch("os.replace", side_effect=hook_replace),
                              patch("os.link", side_effect=hook_link),
                              self.assertRaises(plugin.DotKitChangedError)):
                            plugin.update_dot_agent_plugin_config(root, {"harness": "codex", "action": "sync_kit"})

                        self.assertEqual(len(triggered), 1)
                        self.assertEqual((root / "ASTRA-GUIDE.md").read_bytes(), draft_a)
                        self.assertEqual((root / "onmac").read_bytes(), draft_b)
                        preserved = [
                            p for p in root.glob("dot-kit-backups/*/ASTRA-GUIDE.md.old.*")
                            if p.read_bytes() == old_guide
                        ]
                        self.assertTrue(preserved)
                        self.assertEqual(list(root.glob("dot-kit-backups/*/.staged")), [])

                # First install: ASTRA-GUIDE.md published, then user edits ASTRA-GUIDE.md (A) and
                # creates onmac (B). Rollback must keep A (NOT delete it) and keep B, returning DotKitChangedError.
                with self.subTest(case="first", mode=mode, write_style=write_style):
                    root = self.home / f"p1-02-first-{mode}-{write_style}"
                    root.mkdir(parents=True, exist_ok=True)
                    draft_a = f"first draft A {mode} {write_style}\n".encode()
                    draft_b = f"first draft B {mode} {write_style}\n".encode()
                    real_replace = os.replace
                    real_link = os.link
                    real_open = os.open
                    triggered = []

                    def write_draft_first(path: Path, data: bytes) -> None:
                        if write_style == "inplace":
                            path.write_bytes(data)
                        else:
                            tmp = path.parent / f".ed-{path.name}"
                            tmp.write_bytes(data)
                            real_replace(tmp, path)

                    def hook_link_first(src, dst):
                        if mode == "link" and Path(dst) == root / "ASTRA-GUIDE-CLAUDE.md" and not triggered:
                            triggered.append(True)
                            write_draft_first(root / "ASTRA-GUIDE.md", draft_a)
                            write_draft_first(root / "onmac", draft_b)
                        if mode == "excl":
                            raise OSError(getattr(_errno, "EOPNOTSUPP", _errno.EPERM), "no links")
                        return real_link(src, dst)

                    def hook_open_first(path, flags, *args, **kwargs):
                        if mode == "excl" and Path(path) == root / "ASTRA-GUIDE-CLAUDE.md" and (flags & os.O_EXCL) and not triggered:
                            triggered.append(True)
                            write_draft_first(root / "ASTRA-GUIDE.md", draft_a)
                            write_draft_first(root / "onmac", draft_b)
                        return real_open(path, flags, *args, **kwargs)

                    with (patch("os.link", side_effect=hook_link_first),
                          patch("os.open", side_effect=hook_open_first),
                          self.assertRaises(plugin.DotKitChangedError)):
                        plugin.update_dot_agent_plugin_config(root, {"harness": "codex", "action": "sync_kit"})

                    self.assertEqual(len(triggered), 1)
                    self.assertEqual((root / "ASTRA-GUIDE.md").read_bytes(), draft_a)
                    self.assertEqual((root / "onmac").read_bytes(), draft_b)
                    self.assertFalse((root / "ASTRA-GUIDE-CLAUDE.md").exists())
                    self.assertFalse((root / "ASTRA-GUIDE-CODEX.md").exists())
                    self.assertEqual(list(root.glob("dot-kit-backups/*/.staged")), [])

    def test_p2_01_single_rollback_and_deduplicated_unrestored_list(self):
        import errno as _errno

        for persistent in (False, True):
            with self.subTest(persistent=persistent):
                root = self.home / f"p2-01-{'persistent' if persistent else 'once'}"
                root.mkdir(parents=True, exist_ok=True)
                plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
                old_claude = (root / "ASTRA-GUIDE-CLAUDE.md").read_bytes()
                marker = b"#!/bin/bash\n# onmac changed\n"
                real_replace = os.replace
                real_link = os.link
                restore_attempts = 0

                def edit_last_before_move(src, dst):
                    s, d = Path(src), Path(dst)
                    if s == root / "onmac" and d.name.startswith("onmac.old."):
                        s.write_bytes(marker)
                    return real_replace(src, dst)

                def fail_second_restore(src, dst):
                    nonlocal restore_attempts
                    s, d = Path(src), Path(dst)
                    if d == root / "ASTRA-GUIDE-CLAUDE.md" and s.name.startswith("ASTRA-GUIDE-CLAUDE.md.old."):
                        restore_attempts += 1
                        if persistent or restore_attempts == 1:
                            raise OSError(_errno.EIO, "simulated restore error")
                    return real_link(src, dst)

                with (patch("os.replace", side_effect=edit_last_before_move),
                      patch("os.link", side_effect=fail_second_restore),
                      self.assertRaises(plugin.DotKitRecoveryError) as ctx):
                    plugin.update_dot_agent_plugin_config(root, {"harness": "codex", "action": "sync_kit"})

                # Rollback runs strictly once -> restore attempted once, no duplicate unrestored entries.
                self.assertEqual(restore_attempts, 1)
                self.assertEqual(ctx.exception.unrestored, ["ASTRA-GUIDE-CLAUDE.md"])
                self.assertEqual(len(ctx.exception.files), 1)
                self.assertTrue(ctx.exception.files[0].startswith("ASTRA-GUIDE-CLAUDE.md.old."))
                rec = Path(ctx.exception.recovery_dir)
                manifest = json.loads((rec / "manifest.json").read_text(encoding="utf-8"))
                attn = [e for e in manifest["files"] if e["needs_attention"]]
                self.assertEqual([e["target"] for e in attn], ["ASTRA-GUIDE-CLAUDE.md"])
                self.assertEqual((rec / attn[0]["saved_name"]).read_bytes(), old_claude)
                self.assertEqual((root / "onmac").read_bytes(), marker)
                self.assertEqual(
                    (root / "ASTRA-GUIDE.md").read_bytes(),
                    (plugin._BUNDLE / "ASTRA-GUIDE-CLAUDE.md").read_bytes(),
                )
                self.assertEqual(list(root.glob("dot-kit-backups/*/.staged")), [])

    def test_r7_p1_01_open_fd_write_after_inode_change_preserved_in_workdir(self):
        import errno as _errno

        for mode in ("link", "excl"):
            with self.subTest(mode=mode):
                root = self.home / f"r7-p1-01-{mode}"
                root.mkdir(parents=True, exist_ok=True)
                plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
                guide = root / "ASTRA-GUIDE.md"
                marker = f"\n# OPEN-FD-AFTER-INODE-CHANGE-{mode}\n".encode()
                fh = open(guide, "a+b")
                try:
                    if os.name == "nt":
                        # A normal editor handle does not share deletion on Windows.
                        # Flush and release it; verify the edit survives in the backup.
                        fh.write(marker)
                        fh.flush()
                        os.fsync(fh.fileno())
                        fh.close()
                        self.assertIn(marker, guide.read_bytes())
                    real_link = os.link

                    def maybe_no_link(src, dst):
                        if mode == "excl" and Path(dst).parent == root:
                            raise OSError(getattr(_errno, "EOPNOTSUPP", _errno.EPERM), "no hard links")
                        return real_link(src, dst)

                    with patch("os.link", side_effect=maybe_no_link):
                        res = plugin.update_dot_agent_plugin_config(
                            root, {"harness": "codex", "action": "sync_kit"}
                        )
                    self.assertTrue(res["sync"]["ok"])
                    if os.name != "nt":
                        # POSIX: the editor writes through the old inode AFTER sync.
                        fh.write(marker)
                        fh.flush()
                        os.fsync(fh.fileno())
                        fh.seek(0)
                        self.assertIn(marker, fh.read())
                    else:
                        self.assertNotIn(marker, guide.read_bytes())
                finally:
                    fh.close()

                preserved = [
                    p for p in root.glob("dot-kit-backups/*/ASTRA-GUIDE.md.old.*")
                    if marker in p.read_bytes()
                ]
                self.assertEqual(len(preserved), 1)
                self.assertEqual(list(root.glob("dot-kit-backups/*/.staged")), [])

    def test_r7_p1_02_excl_fallback_uses_0000_mode_and_detects_rename(self):
        import errno as _errno

        root = self.home / "r7-p1-02"
        root.mkdir(parents=True, exist_ok=True)
        dest = root / "onmac"
        real_open = os.open
        real_fchmod = getattr(os, "fchmod", None)
        real_fsync = os.fsync
        events: list[str] = []

        def no_link(src, dst):
            raise OSError(getattr(_errno, "EOPNOTSUPP", _errno.EPERM), "no links")

        def spy_open(path, flags, mode=0o777, *args, **kwargs):
            fd = real_open(path, flags, mode, *args, **kwargs)
            if Path(path) == dest and (flags & os.O_EXCL):
                events.append(f"open:{oct(mode)}")
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o000)
                    if hasattr(os, "geteuid") and os.geteuid() != 0:
                        with self.assertRaises(PermissionError):
                            dest.write_bytes(b"should be blocked by 0000\n")
            return fd

        def spy_fsync(fd):
            events.append("fsync")
            return real_fsync(fd)

        def spy_fchmod(fd, mode):
            events.append(f"fchmod:{oct(mode)}")
            return real_fchmod(fd, mode)

        with (patch("os.link", side_effect=no_link),
              patch("os.open", side_effect=spy_open),
              patch("os.fsync", side_effect=spy_fsync),
              patch("os.fchmod", side_effect=spy_fchmod) if real_fchmod else nullcontext()):
            res = plugin.sync_bundled_kit(root)
        self.assertTrue(res["ok"])
        self.assertEqual(dest.read_bytes(), (plugin._BUNDLE / "onmac").read_bytes())
        open_idx = events.index("open:0o755" if os.name == "nt" else "open:0o0")
        fsync_idx = events.index("fsync", open_idx)
        self.assertLess(open_idx, fsync_idx)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o755)
            if real_fchmod:
                self.assertLess(fsync_idx, events.index("fchmod:0o755"))
        else:
            # Windows denies replacement of an open non-share-delete descriptor.
            self.assertTrue(os.access(dest, os.W_OK))
            return

        # Rename over dst during O_EXCL write is detected via lstat st_ino != fstat st_ino.
        root2 = self.home / "r7-p1-02-rename"
        root2.mkdir(parents=True, exist_ok=True)
        dest2 = root2 / "onmac"
        marker = b"#!/bin/bash\n# renamed during O_EXCL write\n"
        injected = []

        def rename_during_open(path, flags, mode=0o777, *args, **kwargs):
            fd = real_open(path, flags, mode, *args, **kwargs)
            if Path(path) == dest2 and (flags & os.O_EXCL) and not injected:
                injected.append(True)
                tmp = root2 / ".ed-rename"
                tmp.write_bytes(marker)
                os.replace(tmp, dest2)
            return fd

        with (patch("os.link", side_effect=no_link),
              patch("os.open", side_effect=rename_during_open),
              self.assertRaises(plugin.DotKitChangedError)):
            plugin.sync_bundled_kit(root2)
        self.assertEqual(len(injected), 1)
        self.assertEqual(dest2.read_bytes(), marker)
        self.assertFalse((root2 / "ASTRA-GUIDE.md").exists())
        self.assertEqual(list(root2.glob("dot-kit-backups/*/.staged")), [])

    def test_r7_p1_03_excl_fsync_failure_preserves_partial_and_renamed_external(self):
        import errno as _errno

        kinds = ["direct_fsync_error"]
        if os.name != "nt":
            kinds.append("rename_fsync_error")  # POSIX replacement of an open file
        for kind in kinds:
            with self.subTest(kind=kind):
                root = self.home / f"r7-p1-03-{kind}"
                root.mkdir(parents=True, exist_ok=True)
                dest = root / "onmac"
                marker = f"P1-03-{kind}-MARKER\n".encode()
                real_open = os.open
                real_fsync = os.fsync
                target_fds: list[int] = []

                def no_link(src, dst):
                    raise OSError(getattr(_errno, "EOPNOTSUPP", _errno.EPERM), "no links")

                def hook_open(path, flags, mode=0o777, *args, **kwargs):
                    fd = real_open(path, flags, mode, *args, **kwargs)
                    if not target_fds and Path(path) == dest and (flags & os.O_EXCL):
                        target_fds.append(fd)
                        if kind == "rename_fsync_error":
                            tmp = root / ".ed-p103"
                            tmp.write_bytes(marker)
                            os.replace(tmp, dest)
                    return fd

                fsync_failed = False

                def hook_fsync(fd):
                    nonlocal fsync_failed
                    if not fsync_failed and fd in target_fds:
                        fsync_failed = True
                        if kind == "direct_fsync_error":
                            # Simulate a direct write into the created inode before fsync fails.
                            os.write(fd, marker)
                        raise OSError(_errno.EIO, "synthetic fsync failure")
                    return real_fsync(fd)

                with (patch("os.link", side_effect=no_link),
                      patch("os.open", side_effect=hook_open),
                      patch("os.fsync", side_effect=hook_fsync),
                      self.assertRaises(OSError)):
                    plugin.sync_bundled_kit(root)

                if kind == "rename_fsync_error":
                    self.assertEqual(dest.read_bytes(), marker)
                else:
                    found = [
                        p for p in root.glob("dot-kit-backups/*/onmac.partial.*")
                        if marker in p.read_bytes()
                    ]
                    self.assertEqual(len(found), 1)
                self.assertEqual(list(root.glob("dot-kit-backups/*/.staged")), [])

    def test_r7_p1_04_workdir_chmod_failure_never_deletes_preserved_file(self):
        import errno as _errno

        root = self.home / "r7-p1-04"
        root.mkdir(parents=True, exist_ok=True)
        plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
        marker = b"#!/bin/bash\n# P1-04 user draft preserved despite chmod EIO\n"
        real_replace = os.replace
        real_link = os.link
        real_chmod = Path.chmod
        chmod_failed = []

        def edit_onmac_on_move(src, dst):
            s, d = Path(src), Path(dst)
            if s == root / "onmac" and d.name.startswith("onmac.old."):
                s.write_bytes(marker)
            return real_replace(src, dst)

        def fail_onmac_restore(src, dst):
            s, d = Path(src), Path(dst)
            if d == root / "onmac" and s.name.startswith("onmac.old."):
                raise OSError(_errno.EIO, "restore failed")
            return real_link(src, dst)

        def fail_workdir_chmod(self_path, mode, *args, **kwargs):
            if self_path.name.startswith("onmac.old.") and self_path.parent.parent == root / "dot-kit-backups":
                chmod_failed.append(self_path.name)
                raise OSError(_errno.EIO, "synthetic chmod failure")
            return real_chmod(self_path, mode, *args, **kwargs)

        with (patch("os.replace", side_effect=edit_onmac_on_move),
              patch("os.link", side_effect=fail_onmac_restore),
              patch.object(Path, "chmod", fail_workdir_chmod),
              self.assertRaises(plugin.DotKitRecoveryError) as ctx):
            plugin.update_dot_agent_plugin_config(root, {"harness": "codex", "action": "sync_kit"})

        self.assertEqual(bool(chmod_failed), os.name != "nt")
        rec_dir = Path(ctx.exception.recovery_dir)
        self.assertTrue(rec_dir.is_dir())
        saved = rec_dir / ctx.exception.files[0]
        self.assertEqual(saved.read_bytes(), marker)
        self.assertEqual(list(root.glob("dot-kit-backups/*/.staged")), [])

    def test_r7_p2_01_rollback_move_or_verify_read_io_raises_recovery_error(self):
        import errno as _errno

        first_name = next(iter(plugin._FILES))
        for variant in ("first_move_io", "first_read_io", "existing_read_io", "switch_read_io", "heal_read_io"):
            with self.subTest(variant=variant):
                root = self.home / f"r7-p2-01-{variant}"
                root.mkdir(parents=True, exist_ok=True)
                is_first = variant.startswith("first")
                if not is_first:
                    plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
                if variant == "heal_read_io":
                    (root / "ASTRA-GUIDE.md").write_bytes((plugin._BUNDLE / "ASTRA-GUIDE-CODEX.md").read_bytes())

                marker = b"#!/bin/bash\n# P2-01 conflict on last file\n"
                real_link = os.link
                real_replace = os.replace
                real_read_bytes = Path.read_bytes
                injected = []

                def conflict_at_last(src, dst):
                    if Path(dst) == root / "onmac" and Path(src).name == "onmac":
                        tmp = root / ".ed-last"
                        tmp.write_bytes(marker)
                        real_replace(tmp, Path(dst))
                        injected.append("conflict")
                    return real_link(src, dst)

                def fail_rollback_move(src, dst):
                    if variant == "first_move_io" and Path(src) == root / first_name and Path(dst).name.startswith(f"{first_name}.rollback."):
                        injected.append("move_io")
                        raise OSError(_errno.EIO, "synthetic rollback move failure")
                    return real_replace(src, dst)

                def fail_rollback_read(self_path):
                    if variant.endswith("read_io") and self_path.name.startswith(f"{first_name}.rollback."):
                        injected.append("read_io")
                        raise OSError(_errno.EIO, "synthetic probe read failure")
                    return real_read_bytes(self_path)

                payload = (
                    {"harness": "codex"} if variant == "switch_read_io"
                    else {"harness": "claude_code"} if variant == "heal_read_io"
                    else {"harness": "codex", "action": "sync_kit"}
                )
                with (patch("os.link", side_effect=conflict_at_last),
                      patch("os.replace", side_effect=fail_rollback_move),
                      patch.object(Path, "read_bytes", fail_rollback_read),
                      self.assertRaises(plugin.DotKitRecoveryError) as ctx):
                    plugin.update_dot_agent_plugin_config(root, payload)

                self.assertIn("conflict", injected)
                self.assertEqual((root / "onmac").read_bytes(), marker)
                rec_dir = Path(ctx.exception.recovery_dir)
                manifest = json.loads((rec_dir / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["outcome"], "recovery_required")
                self.assertTrue(manifest["needs_attention"])
                if variant == "first_move_io":
                    self.assertEqual(manifest["target_states"][first_name], "ours")
                else:
                    self.assertTrue(any(f.startswith(f"{first_name}.rollback.") for f in ctx.exception.files))
                    self.assertIn(ctx.exception.files[0], str(ctx.exception))
                self.assertEqual(list(root.glob("dot-kit-backups/*/.staged")), [])

    def test_r7_backup_retention_keeps_recent_10_and_preserves_needs_attention(self):
        import time

        root = self.home / "r7-retention"
        root.mkdir(parents=True, exist_ok=True)
        plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
        backups_root = root / "dot-kit-backups"
        backups_root.mkdir(parents=True, exist_ok=True)

        from datetime import timezone

        now = time.time()
        old_ts = now - 35 * 86400
        recent_ts = now - 2 * 86400
        old_iso = datetime.fromtimestamp(old_ts, timezone.utc).isoformat()
        recent_iso = datetime.fromtimestamp(recent_ts, timezone.utc).isoformat()
        young_iso = datetime.fromtimestamp(now - 10 * 86400, timezone.utc).isoformat()

        # Create 10 recent dirs (kept by top-10 rule), 2 old clean dirs (>30d, pruned),
        # 1 old needs_attention dir (>30d, MUST be kept), and 1 young clean dir (<30d, MUST be kept).
        recent_dirs = []
        for idx in range(10):
            d = backups_root / f"20261201T0000{idx:02d}_000000Z"
            d.mkdir()
            (d / "manifest.json").write_text(
                json.dumps({"created_at": recent_iso, "outcome": "synced", "needs_attention": [], "files": []}),
                encoding="utf-8",
            )
            os.utime(d, (recent_ts + idx, recent_ts + idx))
            recent_dirs.append(d)

        young_outside_top10 = backups_root / "20261125T000000_000000Z"
        young_outside_top10.mkdir()
        (young_outside_top10 / "manifest.json").write_text(
            json.dumps({"created_at": young_iso, "outcome": "synced", "needs_attention": [], "files": []}),
            encoding="utf-8",
        )
        os.utime(young_outside_top10, (now - 10 * 86400, now - 10 * 86400))

        old_clean_1 = backups_root / "20261001T000001_000000Z"
        old_clean_2 = backups_root / "20261001T000002_000000Z"
        for d in (old_clean_1, old_clean_2):
            d.mkdir()
            (d / "onmac.old.1").write_text("old", encoding="utf-8")
            (d / "manifest.json").write_text(
                json.dumps({"created_at": old_iso, "outcome": "synced", "needs_attention": [], "files": []}),
                encoding="utf-8",
            )
            os.utime(d, (old_ts, old_ts))

        old_attention = backups_root / "20261001T000003_000000Z"
        old_attention.mkdir()
        (old_attention / "onmac.old.1").write_text("needs attention", encoding="utf-8")
        (old_attention / "manifest.json").write_text(
            json.dumps({
                "created_at": old_iso,
                "outcome": "recovery_required",
                "needs_attention": ["onmac.old.1"],
                "files": [{"saved_name": "onmac.old.1", "needs_attention": True}],
            }),
            encoding="utf-8",
        )
        os.utime(old_attention, (old_ts, old_ts))

        res = plugin.sync_bundled_kit(root, harness="codex")
        self.assertTrue(res["ok"])
        for d in recent_dirs:
            self.assertTrue(d.is_dir(), f"recent dir should be kept: {d.name}")
        self.assertTrue(young_outside_top10.is_dir())
        self.assertTrue(old_attention.is_dir())
        self.assertFalse(old_clean_1.exists())
        self.assertFalse(old_clean_2.exists())

    def test_random_concurrent_editor_stress_never_loses_writes(self):
        import errno as _errno
        import random
        import threading
        import time

        all_names = list(plugin._FILES)
        modes = ("switch", "heal", "manual", "first", "manual_unmanaged")
        iterations_per_fs = 300
        real_link = os.link

        for fs_mode in ("link", "excl"):
            with self.subTest(fs_mode=fs_mode):
                rng = random.Random(20261214 if fs_mode == "link" else 20261215)
                outcomes = {
                    "synced": 0,
                    "skipped_changed": 0,
                    "skipped_unmanaged": 0,
                    "no_sync": 0,
                    "changed_err": 0,
                    "recovery_err": 0,
                    "sharing_violation": 0,
                }
                total_markers = 0

                def maybe_no_link(src, dst):
                    if fs_mode == "excl":
                        raise OSError(getattr(_errno, "EOPNOTSUPP", _errno.EPERM), "simulated no hard links")
                    return real_link(src, dst)

                with patch("os.link", side_effect=maybe_no_link):
                    for it in range(iterations_per_fs):
                        root = self.home / f"stress-{fs_mode}-{it}"
                        root.mkdir(parents=True, exist_ok=True)
                        mode = rng.choice(modes)
                        if mode != "first":
                            plugin.update_dot_agent_plugin_config(
                                root, {"harness": "claude_code", "action": "sync_kit"}
                            )
                        if mode == "heal":
                            (root / "ASTRA-GUIDE.md").write_bytes(
                                (plugin._BUNDLE / "ASTRA-GUIDE-CODEX.md").read_bytes()
                            )
                        elif mode == "manual_unmanaged":
                            for custom_name in all_names:
                                (root / custom_name).write_bytes(
                                    f"# pre-custom {it} {custom_name}\n".encode()
                                )

                        n_editors = rng.randint(1, 3)
                        chosen_targets = rng.sample(all_names, n_editors)
                        barrier = threading.Barrier(n_editors + 1)
                        stop_editors = threading.Event()
                        written_markers: list[tuple[str, bytes]] = []
                        markers_lock = threading.Lock()

                        def run_editor(idx: int, name: str, delay_s: float, style: str) -> None:
                            marker = f"STRESS-{fs_mode}-{it}-{idx}-{name}\n".encode()
                            target = root / name
                            fh = None
                            orig_ino: int | None = None
                            if style in ("open_fd_after_ino", "delayed_fd") and target.is_file():
                                try:
                                    fh = open(target, "a+b")
                                    orig_ino = os.fstat(fh.fileno()).st_ino
                                except OSError:
                                    fh = None
                            barrier.wait(timeout=5)
                            try:
                                if fh is not None:
                                    if style == "open_fd_after_ino":
                                        deadline = time.monotonic() + 0.05
                                        while not stop_editors.is_set() and time.monotonic() < deadline:
                                            try:
                                                if os.lstat(target).st_ino != orig_ino:
                                                    break
                                            except OSError:
                                                break
                                            time.sleep(0.0005)
                                    elif delay_s > 0:
                                        time.sleep(delay_s)
                                    fh.write(marker)
                                    fh.flush()
                                    os.fsync(fh.fileno())
                                    with markers_lock:
                                        written_markers.append((name, marker))
                                    return
                                if delay_s > 0:
                                    time.sleep(delay_s)
                                if style == "direct":
                                    try:
                                        with open(target, "wb") as out:
                                            out.write(marker)
                                            out.flush()
                                            os.fsync(out.fileno())
                                    except PermissionError:
                                        # Blocked by 0o000 mode during O_EXCL write; not written.
                                        return
                                else:
                                    tmp = root / f".editor-tmp-{it}-{idx}-{name}"
                                    tmp.write_bytes(marker)
                                    try:
                                        os.replace(tmp, target)
                                    except PermissionError as exc:
                                        if os.name != "nt" or getattr(exc, "winerror", None) != 32:
                                            raise
                                        return  # editor's rename did not commit
                                with markers_lock:
                                    written_markers.append((name, marker))
                            finally:
                                if fh is not None:
                                    fh.close()

                        threads = []
                        for idx, name in enumerate(chosen_targets):
                            delay_s = rng.uniform(0.0, 0.004)
                            styles = (("direct", "rename") if os.name == "nt" else
                                      ("open_fd_after_ino", "delayed_fd", "direct", "rename"))
                            style = rng.choice(styles)
                            t = threading.Thread(target=run_editor, args=(idx, name, delay_s, style))
                            t.start()
                            threads.append(t)

                        payload = (
                            {"harness": "codex"} if mode == "switch"
                            else {"harness": "claude_code"} if mode == "heal"
                            else {"harness": "codex", "action": "sync_kit"}
                        )
                        barrier.wait(timeout=5)
                        try:
                            res = plugin.update_dot_agent_plugin_config(root, payload)
                            sync_res = res.get("sync") or {}
                            if sync_res.get("skipped") == "changed":
                                outcomes["skipped_changed"] += 1
                            elif sync_res.get("skipped") == "unmanaged":
                                outcomes["skipped_unmanaged"] += 1
                            elif sync_res.get("synced"):
                                outcomes["synced"] += 1
                            else:
                                outcomes["no_sync"] += 1
                        except plugin.DotKitChangedError:
                            outcomes["changed_err"] += 1
                        except plugin.DotKitRecoveryError:
                            outcomes["recovery_err"] += 1
                        except PermissionError as exc:
                            # A transient editor write can deny FILE_SHARE_DELETE.
                            # Still check every successful edit below.
                            if os.name != "nt" or getattr(exc, "winerror", None) != 32:
                                raise
                            outcomes["sharing_violation"] += 1
                        finally:
                            stop_editors.set()

                        for t in threads:
                            t.join(timeout=10)
                            self.assertFalse(t.is_alive())

                        self.assertEqual(
                            list(root.glob("dot-kit-backups/*/.staged")),
                            [],
                            f"{fs_mode} iter {it}: leaked .staged dir",
                        )

                        searchable: list[bytes] = []
                        for name in all_names:
                            p = root / name
                            if p.is_file():
                                searchable.append(p.read_bytes())
                        for p in root.glob("dot-kit-backups/*/*"):
                            if p.is_file() and p.name != "manifest.json":
                                searchable.append(p.read_bytes())

                        total_markers += len(written_markers)
                        for name, marker in written_markers:
                            self.assertTrue(
                                any(marker in blob for blob in searchable),
                                f"{fs_mode} iter {it} (mode={mode}): lost marker for {name}",
                            )

                self.assertEqual(sum(outcomes.values()), iterations_per_fs)
                self.assertGreater(total_markers, 0)

    def test_r8_p1_01_no_config_rollback_preserves_external_edits_and_skipped_saves_harness(self):
        import errno as _errno

        # 1) External editor saves new config during sync stage; sync fails with EIO ->
        # config is NOT rolled back or unlinked; external config survives intact.
        for initial_exists in (False, True):
            for method in ("direct", "rename"):
                with self.subTest(initial_exists=initial_exists, method=method):
                    root = self.home / f"r8-p101-{initial_exists}-{method}"
                    root.mkdir(parents=True, exist_ok=True)
                    if initial_exists:
                        plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
                    else:
                        plugin.sync_bundled_kit(root, harness="claude_code")
                    cfg_path = plugin._config_path(root)
                    self.assertEqual(cfg_path.exists(), initial_exists)
                    external_cfg = (
                        json.dumps({"enabled": False, "harness": "codex", "features": {"browser_pack": False}}, indent=2)
                        + "\n"
                    ).encode("utf-8")
                    orig_write_text = plugin.atomic_write_text
                    injected = []

                    def stage_interrupt(path, *args, **kwargs):
                        if path.parent.name == ".staged" and not injected:
                            injected.append(True)
                            cfg_path.parent.mkdir(parents=True, exist_ok=True)
                            if method == "direct":
                                cfg_path.write_bytes(external_cfg)
                            else:
                                tmp = cfg_path.parent / ".ext-cfg.tmp"
                                tmp.write_bytes(external_cfg)
                                os.replace(tmp, cfg_path)
                            raise OSError(_errno.EIO, "stage write failed")
                        return orig_write_text(path, *args, **kwargs)

                    with (patch.object(plugin, "atomic_write_text", side_effect=stage_interrupt),
                          self.assertRaises(OSError)):
                        plugin.update_dot_agent_plugin_config(root, {"harness": "codex"})

                    self.assertEqual(len(injected), 1)
                    self.assertTrue(cfg_path.is_file())
                    self.assertEqual(cfg_path.read_bytes(), external_cfg)
                    st = plugin.get_dot_agent_plugin_status(root)
                    self.assertFalse(st["enabled"])

        # 2) Harness switch auto-sync skipped (unmanaged / blocked / changed) still persists harness.
        for skip_kind in ("unmanaged", "blocked", "changed"):
            with self.subTest(skip_kind=skip_kind):
                root = self.home / f"r8-p101-skip-{skip_kind}"
                root.mkdir(parents=True, exist_ok=True)
                plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
                real_is_managed = plugin._is_kit_managed
                real_write_text = plugin.atomic_write_text
                triggered = []

                def inject_before_sync(r):
                    res = real_is_managed(r)
                    if skip_kind in ("unmanaged", "blocked") and res and not triggered:
                        triggered.append(True)
                        if skip_kind == "unmanaged":
                            (root / "onmac").write_bytes(b"#!/bin/bash\n# custom\n")
                        elif skip_kind == "blocked":
                            (root / "onmac").unlink()
                            (root / "onmac").mkdir()
                    return res

                def inject_during_stage(path, *args, **kwargs):
                    res = real_write_text(path, *args, **kwargs)
                    if skip_kind == "changed" and path.parent.name == ".staged" and not triggered:
                        triggered.append(True)
                        (root / "onmac").write_bytes(b"#!/bin/bash\n# changed during stage\n")
                    return res

                with (patch.object(plugin, "_is_kit_managed", side_effect=inject_before_sync),
                      patch.object(plugin, "atomic_write_text", side_effect=inject_during_stage)):
                    out = plugin.update_dot_agent_plugin_config(root, {"harness": "codex"})

                self.assertEqual(out["harness"], "codex")
                self.assertEqual(out["sync"]["skipped"], skip_kind)
                self.assertEqual(json.loads(self.read(plugin._config_path(root)))["harness"], "codex")

    def test_r8_config_saved_externally_during_update_is_not_overwritten(self):
        external_cfg = (
            json.dumps({"enabled": False, "harness": "claude_code", "features": {}}, indent=2) + "\n"
        ).encode("utf-8")
        for kind, payload in (("switch_synced", {"harness": "codex"}), ("toggle_only", {"enabled": True})):
            for method in ("direct", "rename"):
                with self.subTest(kind=kind, method=method):
                    root = self.home / f"r8-cfg-ext-{kind}-{method}"
                    root.mkdir(parents=True, exist_ok=True)
                    plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
                    cfg_path = plugin._config_path(root)
                    self.assertTrue(cfg_path.is_file())
                    real_fingerprint = plugin._config_fingerprint
                    calls = []

                    def outside_save_before_write(path):
                        calls.append(path)
                        if len(calls) == 2:  # the re-check right before writing
                            if method == "direct":
                                cfg_path.write_bytes(external_cfg)
                            else:
                                tmp = cfg_path.parent / ".outside-editor.tmp"
                                tmp.write_bytes(external_cfg)
                                os.replace(tmp, cfg_path)
                        return real_fingerprint(path)

                    with (patch.object(plugin, "_config_fingerprint", side_effect=outside_save_before_write),
                          self.assertRaises(plugin.DotKitChangedError) as ctx):
                        plugin.update_dot_agent_plugin_config(root, payload)

                    self.assertEqual(len(calls), 2)
                    self.assertEqual(cfg_path.read_bytes(), external_cfg)
                    status = plugin.get_dot_agent_plugin_status(root)
                    self.assertFalse(status["enabled"])
                    if kind == "switch_synced":
                        self.assertIn("工具包已同步", str(ctx.exception))
                        self.assertEqual(status["kit_harness"], "codex")
                    else:
                        self.assertNotIn("工具包已同步", str(ctx.exception))

        # Without an outside save the same updates still go through.
        root = self.home / "r8-cfg-ext-control"
        root.mkdir(parents=True, exist_ok=True)
        plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
        out = plugin.update_dot_agent_plugin_config(root, {"harness": "codex"})
        self.assertEqual(out["harness"], "codex")
        self.assertEqual(json.loads(self.read(plugin._config_path(root)))["harness"], "codex")

    def test_r8_p1_02_lstat_state_unknown_marks_needs_attention(self):
        import errno as _errno

        # Direct _lstat_state unit checks.
        existing = self.home / "lstat-present"
        existing.write_text("ok", encoding="utf-8")
        self.assertEqual(plugin._lstat_state(existing), "present")
        self.assertEqual(plugin._lstat_state(self.home / "lstat-missing"), "absent")
        self.assertEqual(plugin._lstat_state(existing / "child"), "absent")  # ENOTDIR
        with patch("os.lstat", side_effect=OSError(_errno.EIO, "io error")):
            self.assertEqual(plugin._lstat_state(existing), "unknown")

        # Case A: EIO on lstat(old_moved) during rollback -> unknown -> DotKitRecoveryError (never 409/changed).
        first_name = next(iter(plugin._FILES))
        for kind in ("manual", "switch"):
            with self.subTest(case="old_stat_eio", kind=kind):
                root = self.home / f"r8-p102-old-{kind}"
                root.mkdir(parents=True, exist_ok=True)
                plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
                if kind == "manual":
                    (root / first_name).write_bytes(b"custom initial guide\n")
                orig_write_text = plugin.atomic_write_text
                orig_lstat = os.lstat
                events: list[str] = []

                def late_edit(path, *args, **kwargs):
                    res = orig_write_text(path, *args, **kwargs)
                    if path.parent.name == ".staged" and path.name == first_name and not events:
                        (root / "onmac").write_bytes(b"#!/bin/bash\n# late edit\n")
                        events.append("edited")
                    return res

                def eio_old_lstat(path, *args, **kwargs):
                    p = Path(path)
                    if (
                        p.parent.parent == root / "dot-kit-backups"
                        and p.name.startswith(f"{first_name}.old.")
                        and "eio" not in events
                        and "edited" in events
                    ):
                        # Trigger EIO on rollback's _lstat_state(old_moved), after initial _matches_meta check.
                        if events.count("seen_old") >= 1:
                            events.append("eio")
                            raise OSError(_errno.EIO, "old stat eio")
                        events.append("seen_old")
                    return orig_lstat(path, *args, **kwargs)

                payload = {"harness": "codex"} if kind == "switch" else {"action": "sync_kit"}
                with (patch.object(plugin, "atomic_write_text", side_effect=late_edit),
                      patch("os.lstat", side_effect=eio_old_lstat),
                      self.assertRaises(plugin.DotKitRecoveryError) as ctx):
                    plugin.update_dot_agent_plugin_config(root, payload)

                self.assertIn("eio", events)
                self.assertIn(first_name, ctx.exception.check_in_place)
                rec = Path(ctx.exception.recovery_dir)
                manifest = json.loads((rec / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["outcome"], "recovery_required")
                self.assertEqual(manifest["target_states"][first_name], "unknown")

        # Case B: EIO on lstat(rollback probe) -> retained in manifest with needs_attention=True -> DotKitRecoveryError.
        for kind in ("manual", "switch"):
            with self.subTest(case="rollback_stat_eio", kind=kind):
                root = self.home / f"r8-p102-rb-{kind}"
                root.mkdir(parents=True, exist_ok=True)
                plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
                second_name = list(plugin._FILES)[1]
                marker = b"# new guide edited after publish\n"
                orig_link = os.link
                orig_lstat = os.lstat
                events = []

                def edit_after_first(src, dst, *args, **kwargs):
                    if Path(dst) == root / second_name and Path(src).parent.name == ".staged" and not events:
                        tmp = root / ".ed-guide"
                        tmp.write_bytes(marker)
                        os.replace(tmp, root / first_name)
                        (root / "onmac").write_bytes(b"#!/bin/bash\n# conflict\n")
                        events.append("edited")
                    return orig_link(src, dst, *args, **kwargs)

                def eio_rb_lstat(path, *args, **kwargs):
                    p = Path(path)
                    if p.parent.parent == root / "dot-kit-backups" and p.name.startswith(f"{first_name}.rollback."):
                        events.append("rb-eio")
                        raise OSError(_errno.EIO, "rollback stat eio")
                    return orig_lstat(path, *args, **kwargs)

                payload = {"harness": "codex"} if kind == "switch" else {"action": "sync_kit"}
                with (patch("os.link", side_effect=edit_after_first),
                      patch("os.lstat", side_effect=eio_rb_lstat),
                      self.assertRaises(plugin.DotKitRecoveryError) as ctx):
                    plugin.update_dot_agent_plugin_config(root, payload)

                self.assertIn("rb-eio", events)
                self.assertTrue(any(f.startswith(f"{first_name}.rollback.") for f in ctx.exception.saved_files))
                rec = Path(ctx.exception.recovery_dir)
                manifest = json.loads((rec / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["outcome"], "recovery_required")
                rb_entries = [e for e in manifest["files"] if e["saved_name"].startswith(f"{first_name}.rollback.")]
                self.assertEqual(len(rb_entries), 1)
                self.assertTrue(rb_entries[0]["needs_attention"])
                self.assertEqual((rec / rb_entries[0]["saved_name"]).read_bytes(), marker)

    def test_r8_p1_03_link_pre_meta_and_excl_initial_fstat_failure(self):
        import errno as _errno

        # 1) os.link succeeds -> placed metadata is captured BEFORE os.link; subsequent unlink failure
        # does not lose rec["placed"], and any later error rolls back cleanly.
        root1 = self.home / "r8-p103-link"
        root1.mkdir(parents=True, exist_ok=True)
        plugin.update_dot_agent_plugin_config(root1, {"harness": "claude_code", "action": "sync_kit"})
        custom_onmac = b"#!/bin/bash\n# custom onmac\n"
        (root1 / "onmac").write_bytes(custom_onmac)
        orig_link = os.link
        orig_lstat = os.lstat
        link_done = []

        def spy_link(src, dst):
            res = orig_link(src, dst)
            if Path(dst) == root1 / "onmac" and Path(src).parent.name == ".staged":
                link_done.append(True)
            return res

        def fail_post_link_staged_lstat(path, *args, **kwargs):
            p = Path(path)
            if link_done and p.parent.name == ".staged" and p.name == "onmac":
                raise OSError(_errno.EIO, "post-link staged lstat should not be needed")
            return orig_lstat(path, *args, **kwargs)

        with patch("os.link", side_effect=spy_link), patch("os.lstat", side_effect=fail_post_link_staged_lstat):
            res = plugin.sync_bundled_kit(root1, harness="codex", backup_unmanaged=True)
        self.assertTrue(res["ok"])
        self.assertEqual(len(link_done), 1)

        # 2) O_EXCL fallback: os.open succeeds, immediate os.fstat(fd) raises EIO ->
        # partial 0000 file is moved out and flagged needs_attention, old custom onmac also flagged,
        # DotKitRecoveryError raised (no 0000 file left at target, not misclassified as external).
        root2 = self.home / "r8-p103-excl-fstat"
        root2.mkdir(parents=True, exist_ok=True)
        plugin.update_dot_agent_plugin_config(root2, {"harness": "claude_code", "action": "sync_kit"})
        (root2 / "onmac").write_bytes(custom_onmac)
        orig_open = os.open
        orig_fstat = os.fstat
        target_fds: list[int] = []
        fstat_failed = []

        def no_link_onmac(src, dst):
            if Path(dst) == root2 / "onmac":
                raise OSError(getattr(_errno, "EOPNOTSUPP", _errno.EPERM), "no links")
            return orig_link(src, dst)

        def track_open(path, flags, *args, **kwargs):
            fd = orig_open(path, flags, *args, **kwargs)
            if Path(path) == root2 / "onmac" and (flags & os.O_EXCL):
                target_fds.append(fd)
            return fd

        def fail_initial_fstat(fd):
            if fd in target_fds and not fstat_failed:
                fstat_failed.append(fd)
                raise OSError(_errno.EIO, "initial fstat EIO")
            return orig_fstat(fd)

        with (patch("os.link", side_effect=no_link_onmac),
              patch("os.open", side_effect=track_open),
              patch("os.fstat", side_effect=fail_initial_fstat),
              self.assertRaises(plugin.DotKitRecoveryError) as ctx):
            plugin.sync_bundled_kit(root2, harness="codex", backup_unmanaged=True)

        self.assertEqual(len(fstat_failed), 1)
        self.assertFalse((root2 / "onmac").exists())
        self.assertIn("onmac", ctx.exception.check_in_place)
        self.assertTrue(any(f.startswith("onmac.old.") for f in ctx.exception.saved_files))
        self.assertTrue(any(f.startswith("onmac.partial.") for f in ctx.exception.saved_files))
        rec = Path(ctx.exception.recovery_dir)
        manifest = json.loads((rec / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["outcome"], "recovery_required")
        self.assertEqual(manifest["target_states"]["onmac"], "unknown")

    def test_r8_p1_04_retention_keeps_invalid_manifest_and_non_timestamp_dirs(self):
        from datetime import timezone
        import time

        root = self.home / "r8-p104-retention"
        root.mkdir(parents=True, exist_ok=True)
        backups_root = root / "dot-kit-backups"
        backups_root.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        day = 86400
        old_ts = now - 40 * day
        old_iso = datetime.fromtimestamp(old_ts, timezone.utc).isoformat()
        recent_iso = datetime.fromtimestamp(now - day, timezone.utc).isoformat()
        keep_current = backups_root / "20261214T000000_000000Z"
        keep_current.mkdir()

        def mk_dir(dirname: str, age_days: int, meta):
            d = backups_root / dirname
            d.mkdir()
            (d / "onmac.old.1").write_text("fixture", encoding="utf-8")
            if meta is not None:
                (d / "manifest.json").write_text(
                    meta if isinstance(meta, str) else json.dumps(meta),
                    encoding="utf-8",
                )
            ts = now - age_days * day
            os.utime(d, (ts, ts))
            return d

        # 10 recent valid dirs so everything below is outside top-10.
        for i in range(10):
            mk_dir(f"20261210T0000{i:02d}_000000Z", 2, {
                "created_at": recent_iso, "outcome": "synced", "needs_attention": [], "files": [],
            })

        must_keep = {
            "empty_dict": mk_dir("20261001T000001_000000Z", 40, {}),
            "files_not_list": mk_dir("20261001T000002_000000Z", 40, {
                "created_at": old_iso, "outcome": "synced", "needs_attention": [], "files": "bad",
            }),
            "outcome_missing": mk_dir("20261001T000003_000000Z", 40, {
                "created_at": old_iso, "needs_attention": [], "files": [],
            }),
            "outcome_not_synced": mk_dir("20261001T000004_000000Z", 40, {
                "created_at": old_iso, "outcome": "changed", "needs_attention": [], "files": [],
            }),
            "created_at_missing": mk_dir("20261001T000005_000000Z", 40, {
                "outcome": "synced", "needs_attention": [], "files": [],
            }),
            "created_at_too_new": mk_dir("20261001T000006_000000Z", 43, {
                "created_at": recent_iso, "outcome": "synced", "needs_attention": [], "files": [],
            }),
            "created_at_naive": mk_dir("20261001T000007_000000Z", 40, {
                "created_at": "2026-10-01T00:00:00", "outcome": "synced", "needs_attention": [], "files": [],
            }),
            "bad_dir_name": mk_dir("manual-archive-old", 50, {
                "created_at": old_iso, "outcome": "synced", "needs_attention": [], "files": [],
            }),
            "file_item_non_dict": mk_dir("20261001T000008_000000Z", 40, {
                "created_at": old_iso, "outcome": "synced", "needs_attention": [], "files": ["oops"],
            }),
        }
        eligible = mk_dir("20261001T000009_000000Z", 40, {
            "created_at": old_iso, "outcome": "synced", "needs_attention": [], "files": [],
        })
        eligible_with_suffix = mk_dir("20261001T000009_000000Z-2", 40, {
            "created_at": old_iso, "outcome": "synced", "needs_attention": [], "files": [],
        })

        with patch.object(plugin.time, "time", return_value=now):
            plugin._cleanup_old_backups(backups_root, keep_current=keep_current)

        for label, d in must_keep.items():
            self.assertTrue(d.is_dir(), f"{label} should be preserved")
        self.assertFalse(eligible.exists())
        self.assertFalse(eligible_with_suffix.exists())
        self.assertTrue(keep_current.is_dir())

    @unittest.skipUnless(os.name != "nt" and hasattr(os, "fchmod"), "injects a post-fchmod POSIX failure")
    def test_r8_p2_01_excl_verify_lstat_failure_after_fchmod_raises_recovery_error(self):
        import errno as _errno

        root = self.home / "r8-p201-excl-verify"
        root.mkdir(parents=True, exist_ok=True)
        plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
        active = root / "onmac"
        old_bytes = b"#!/bin/bash\n# old onmac\n"
        editor_bytes = b"#!/bin/bash\n# editor wrote after fchmod\n"
        active.write_bytes(old_bytes)

        orig_link = os.link
        orig_open = os.open
        orig_fchmod = os.fchmod
        orig_lstat = os.lstat
        fds: list[int] = []
        events: list[str] = []

        def no_link_onmac(src, dst):
            if Path(dst) == active:
                raise OSError(getattr(_errno, "EOPNOTSUPP", _errno.EPERM), "no links")
            return orig_link(src, dst)

        def track_open(path, flags, *args, **kwargs):
            fd = orig_open(path, flags, *args, **kwargs)
            if Path(path) == active and (flags & os.O_EXCL):
                fds.append(fd)
            return fd

        def edit_after_fchmod(fd, mode):
            res = orig_fchmod(fd, mode)
            if fd in fds and "edited" not in events:
                active.write_bytes(editor_bytes)
                events.append("edited")
            return res

        def eio_verify_lstat(path, *args, **kwargs):
            if Path(path) == active and events == ["edited"]:
                events.append("verify-eio")
                raise OSError(_errno.EIO, "verify lstat failed")
            return orig_lstat(path, *args, **kwargs)

        with (patch("os.link", side_effect=no_link_onmac),
              patch("os.open", side_effect=track_open),
              patch("os.fchmod", side_effect=edit_after_fchmod),
              patch("os.lstat", side_effect=eio_verify_lstat),
              self.assertRaises(plugin.DotKitRecoveryError) as ctx):
            plugin.sync_bundled_kit(root, harness="codex", backup_unmanaged=True)

        self.assertEqual(events, ["edited", "verify-eio"])
        self.assertIn("onmac", ctx.exception.check_in_place)
        rec = Path(ctx.exception.recovery_dir)
        manifest = json.loads((rec / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["outcome"], "recovery_required")
        self.assertEqual(manifest["target_states"]["onmac"], "unknown")
        partial_files = [rec / f for f in ctx.exception.saved_files if f.startswith("onmac.partial.")]
        self.assertEqual(len(partial_files), 1)
        self.assertEqual(partial_files[0].read_bytes(), editor_bytes)
        old_files = [rec / f for f in ctx.exception.saved_files if f.startswith("onmac.old.")]
        self.assertEqual(len(old_files), 1)
        self.assertEqual(old_files[0].read_bytes(), old_bytes)

    def test_r8_p2_02_cleanup_skips_chmod_on_shared_inode_preserving_onmac_mode(self):
        import errno as _errno

        if os.name == "nt":
            self.skipTest("POSIX file modes only")
        root = self.home / "r8-p202-nlink"
        root.mkdir(parents=True, exist_ok=True)
        plugin.update_dot_agent_plugin_config(root, {"harness": "claude_code", "action": "sync_kit"})
        dest = root / "onmac"
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o755)
        marker = b"#!/bin/bash\n# local edit keeps 0755\n"
        orig_write = plugin.atomic_write_text
        orig_unlink = Path.unlink
        events: list[str] = []

        def edit_during_stage(path, *args, **kwargs):
            res = orig_write(path, *args, **kwargs)
            if path.parent.name == ".staged" and path.name == "ASTRA-GUIDE.md" and not events:
                dest.write_bytes(marker)
                events.append("edited")
            return res

        def fail_duplicate_unlink(self_path, *args, **kwargs):
            if self_path.name.startswith("onmac.old.") and self_path.parent.parent == root / "dot-kit-backups":
                events.append("unlink-eio")
                raise OSError(_errno.EIO, "duplicate unlink failed")
            return orig_unlink(self_path, *args, **kwargs)

        with (patch.object(plugin, "atomic_write_text", side_effect=edit_during_stage),
              patch.object(Path, "unlink", fail_duplicate_unlink),
              self.assertRaises(plugin.DotKitChangedError)):
            plugin.sync_bundled_kit(root, harness="codex")

        self.assertEqual(events, ["edited", "unlink-eio"])
        self.assertEqual(dest.read_bytes(), marker)
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o755)
        self.assertTrue(os.access(dest, os.X_OK))
        old_copies = list((root / "dot-kit-backups").glob("*/onmac.old.*"))
        self.assertEqual(len(old_copies), 1)
        self.assertTrue(os.path.samefile(dest, old_copies[0]))
        dest_st = os.lstat(dest)
        old_st = os.lstat(old_copies[0])
        self.assertEqual((dest_st.st_dev, dest_st.st_ino), (old_st.st_dev, old_st.st_ino))

    def test_r8_p2_03_recovery_error_message_distinguishes_saved_and_in_place(self):
        import errno as _errno

        # Unit checks for message formatting across all combinations.
        err_saved_only = plugin.DotKitRecoveryError("/tmp/wd", ["onmac.old.4"], check_in_place=[])
        self.assertIn("已保存在：/tmp/wd（文件：onmac.old.4）", str(err_saved_only))
        self.assertNotIn("需检查原位置", str(err_saved_only))

        err_in_place_only = plugin.DotKitRecoveryError("/tmp/wd", [], check_in_place=["ASTRA-GUIDE.md"])
        self.assertNotIn("已保存在", str(err_in_place_only))
        self.assertIn("需检查原位置：ASTRA-GUIDE.md", str(err_in_place_only))

        err_both = plugin.DotKitRecoveryError("/tmp/wd", ["onmac.old.4"], check_in_place=["ASTRA-GUIDE.md"])
        self.assertIn("已保存在：/tmp/wd（文件：onmac.old.4）", str(err_both))
        self.assertIn("需检查原位置：ASTRA-GUIDE.md", str(err_both))

        # Integration check: first install rollback move-out EIO on ASTRA-GUIDE.md ->
        # saved_files is empty, check_in_place has ASTRA-GUIDE.md, message does NOT claim it's in workdir.
        root = self.home / "r8-p203-first-move-io"
        root.mkdir(parents=True, exist_ok=True)
        first_name = next(iter(plugin._FILES))
        orig_link = os.link
        orig_replace = os.replace

        def conflict_at_last(src, dst):
            if Path(dst) == root / "onmac" and Path(src).name == "onmac":
                (root / "onmac").write_bytes(b"#!/bin/bash\n# conflict\n")
            return orig_link(src, dst)

        def fail_move_out(src, dst):
            if Path(src) == root / first_name and Path(dst).name.startswith(f"{first_name}.rollback."):
                raise OSError(_errno.EIO, "move out failed")
            return orig_replace(src, dst)

        with (patch("os.link", side_effect=conflict_at_last),
              patch("os.replace", side_effect=fail_move_out),
              self.assertRaises(plugin.DotKitRecoveryError) as ctx):
            plugin.sync_bundled_kit(root, harness="codex")

        self.assertEqual(ctx.exception.saved_files, [])
        self.assertEqual(ctx.exception.check_in_place, [first_name])
        msg = str(ctx.exception)
        self.assertNotIn("已保存在", msg)
        self.assertIn(f"需检查原位置：{first_name}", msg)

    def test_r9_p1_01a_sync_reports_backup_dir_even_if_workdir_lstat_fails(self):
        import errno as _errno

        root = self.home / "r9-p101a-workdir-lstat-eio"
        root.mkdir(parents=True, exist_ok=True)
        (root / "ASTRA-GUIDE.md").write_text("my custom guide\n", encoding="utf-8")
        (root / "onmac").write_text("#!/bin/bash\necho custom\n", encoding="utf-8")
        if os.name != "nt":
            (root / "onmac").chmod(0o755)

        orig_lstat = os.lstat
        lstat_calls: list[str] = []

        def fail_workdir_lstat(path, *args, **kwargs):
            p = Path(path)
            if p.parent == root / "dot-kit-backups" and p.name != ".staged":
                lstat_calls.append(p.name)
                raise OSError(_errno.EIO, "workdir lstat failed")
            return orig_lstat(path, *args, **kwargs)

        with patch("os.lstat", side_effect=fail_workdir_lstat):
            res = plugin.sync_bundled_kit(root, harness="codex", backup_unmanaged=True)

        self.assertTrue(res["ok"])
        self.assertIn("backup_dir", res)
        backup_dir = Path(res["backup_dir"])
        self.assertEqual(backup_dir.parent, root / "dot-kit-backups")
        self.assertTrue(list(backup_dir.glob("ASTRA-GUIDE.md.old.*")))

    def test_r9_p1_01b_post_sync_failures_preserve_synced_and_backup_dir_message(self):
        import errno as _errno

        def _setup_unmanaged(tag: str) -> Path:
            root = self.home / f"r9-p101b-{tag}"
            root.mkdir(parents=True, exist_ok=True)
            (root / "ASTRA-GUIDE.md").write_text(f"custom-{tag}\n", encoding="utf-8")
            return root

        # 1) Pre-write _config_fingerprint read EIO after manual sync
        root = _setup_unmanaged("fp-read-eio")
        orig_fp = plugin._config_fingerprint
        fp_calls = [0]

        def fail_second_fp(path):
            fp_calls[0] += 1
            if fp_calls[0] == 2:
                raise OSError(_errno.EIO, "fingerprint read failed")
            return orig_fp(path)

        with (patch.object(plugin, "_config_fingerprint", side_effect=fail_second_fp),
              self.assertRaises(plugin.DotPluginConsistencyError) as ctx):
            plugin.update_dot_agent_plugin_config(root, {"action": "sync_kit", "enabled": True})
        bdirs = [d for d in (root / "dot-kit-backups").iterdir() if d.is_dir()]
        self.assertEqual(len(bdirs), 1)
        self.assertIn("工具包已同步", str(ctx.exception))
        self.assertIn(f"原守则已备份到：{bdirs[0]}。", str(ctx.exception))

        # 2) External config edit during manual sync -> DotKitChangedError (409) with backup path
        root = _setup_unmanaged("fp-conflict")
        orig_sync = plugin.sync_bundled_kit
        external_cfg = {
            "enabled": False,
            "harness": "codex",
            "features": dict(plugin._load(root)["features"]),
        }

        def sync_then_external_edit(*args, **kwargs):
            res = orig_sync(*args, **kwargs)
            plugin.atomic_write_json(plugin._config_path(root), external_cfg, mode_override=0o600)
            return res

        with (patch.object(plugin, "sync_bundled_kit", side_effect=sync_then_external_edit),
              self.assertRaises(plugin.DotKitChangedError) as ctx):
            plugin.update_dot_agent_plugin_config(root, {"action": "sync_kit", "enabled": True})
        bdirs = [d for d in (root / "dot-kit-backups").iterdir() if d.is_dir()]
        self.assertEqual(len(bdirs), 1)
        self.assertIn("工具包已同步", str(ctx.exception))
        self.assertIn(f"原守则已备份到：{bdirs[0]}。", str(ctx.exception))
        self.assertEqual(plugin._load(root)["enabled"], False)

        # 3) atomic_write_json EIO on config save after manual sync
        root = _setup_unmanaged("write-eio")
        orig_write_json = plugin.atomic_write_json

        def fail_config_write(path, *args, **kwargs):
            if Path(path) == plugin._config_path(root):
                raise OSError(_errno.EIO, "config write failed")
            return orig_write_json(path, *args, **kwargs)

        with (patch.object(plugin, "atomic_write_json", side_effect=fail_config_write),
              self.assertRaises(plugin.DotPluginConsistencyError) as ctx):
            plugin.update_dot_agent_plugin_config(root, {"action": "sync_kit", "enabled": True})
        bdirs = [d for d in (root / "dot-kit-backups").iterdir() if d.is_dir()]
        self.assertEqual(len(bdirs), 1)
        self.assertIn("工具包已同步", str(ctx.exception))
        self.assertIn(f"原守则已备份到：{bdirs[0]}。", str(ctx.exception))

        # 4) Final get_dot_agent_plugin_status EIO after manual sync (sync_kit alone)
        root = _setup_unmanaged("status-eio")
        with (patch.object(plugin, "get_dot_agent_plugin_status", side_effect=OSError(_errno.EIO, "status read failed")),
              self.assertRaises(plugin.DotPluginConsistencyError) as ctx):
            plugin.update_dot_agent_plugin_config(root, {"action": "sync_kit"})
        bdirs = [d for d in (root / "dot-kit-backups").iterdir() if d.is_dir()]
        self.assertEqual(len(bdirs), 1)
        self.assertIn("工具包已同步", str(ctx.exception))
        self.assertIn(f"原守则已备份到：{bdirs[0]}。", str(ctx.exception))

        # 5) Managed sync (no backup_dir) -> message starts with 工具包已同步 and omits 原守则已备份到
        root = self.home / "r9-p101b-managed-status-eio"
        root.mkdir(parents=True, exist_ok=True)
        plugin.sync_bundled_kit(root, harness="codex")
        with (patch.object(plugin, "get_dot_agent_plugin_status", side_effect=OSError(_errno.EIO, "status read failed")),
              self.assertRaises(plugin.DotPluginConsistencyError) as ctx):
            plugin.update_dot_agent_plugin_config(root, {"action": "sync_kit"})
        self.assertIn("工具包已同步", str(ctx.exception))
        self.assertNotIn("原守则已备份到：", str(ctx.exception))

    def test_r9_p1_02_excl_close_failure_and_write_close_double_failure(self):
        import errno as _errno

        orig_open = os.open
        orig_close = os.close
        orig_write = os.write

        # POSIX fchmod publishes the target before close. Without it, a
        # failed close is an ordinary placement failure with rollback.
        published = os.name != "nt" and hasattr(os, "fchmod")
        close_error = plugin.DotKitRecoveryError if published else OSError
        # Case 1: existing unmanaged files + O_EXCL fallback + os.close(fd) EIO
        root = self.home / "r9-p102-close-existing"
        root.mkdir(parents=True, exist_ok=True)
        old_guide = b"custom guide before close eio\n"
        old_onmac = b"#!/bin/bash\necho old-onmac\n"
        (root / "ASTRA-GUIDE.md").write_bytes(old_guide)
        (root / "onmac").write_bytes(old_onmac)
        if os.name != "nt":
            (root / "onmac").chmod(0o755)
        tracked_fds: set[int] = set()
        armed = [True]

        def track_open(path, flags, *args, **kwargs):
            fd = orig_open(path, flags, *args, **kwargs)
            if armed[0] and Path(path) == root / "onmac" and (flags & os.O_EXCL):
                armed[0] = False
                tracked_fds.add(fd)
            return fd

        def fail_close_onmac(fd):
            if fd in tracked_fds:
                tracked_fds.discard(fd)
                orig_close(fd)
                raise OSError(_errno.EIO, "close failed on onmac")
            return orig_close(fd)

        with (patch("os.link", side_effect=PermissionError(_errno.EPERM, "no link")),
              patch("os.open", side_effect=track_open),
              patch("os.close", side_effect=fail_close_onmac),
              self.assertRaises(close_error) as ctx):
            plugin.sync_bundled_kit(root, harness="codex", backup_unmanaged=True)

        if published:
            self.assertTrue(any(f.startswith("onmac.partial.") for f in ctx.exception.saved_files))
            self.assertTrue(any(f.startswith("onmac.old.") for f in ctx.exception.saved_files))
            self.assertIn(str(ctx.exception.recovery_dir), str(ctx.exception))
            status = plugin.get_dot_agent_plugin_status(root)
            self.assertIsNotNone(status["kit_recovery"])
            self.assertEqual(status["kit_recovery"]["dir"], str(ctx.exception.recovery_dir))
            # Partial onmac was quarantined out of active path; old onmac is preserved in recovery_dir,
            # and ASTRA-GUIDE.md was rolled back cleanly.
            self.assertFalse((root / "onmac").exists())
            old_saved = next(f for f in ctx.exception.saved_files if f.startswith("onmac.old."))
            self.assertEqual((Path(ctx.exception.recovery_dir) / old_saved).read_bytes(), old_onmac)
        else:
            self.assertNotIsInstance(ctx.exception, plugin.DotKitRecoveryError)
            self.assertEqual(ctx.exception.errno, _errno.EIO)
            self.assertEqual((root / "onmac").read_bytes(), old_onmac)
            self.assertIsNone(plugin.get_dot_agent_plugin_status(root)["kit_recovery"])
        self.assertEqual((root / "ASTRA-GUIDE.md").read_bytes(), old_guide)

        # Case 2: first install + O_EXCL fallback + os.close(fd) EIO after fchmod
        root2 = self.home / "r9-p102-close-first"
        root2.mkdir(parents=True, exist_ok=True)
        tracked_fds2: set[int] = set()

        def track_open2(path, flags, *args, **kwargs):
            fd = orig_open(path, flags, *args, **kwargs)
            if Path(path) == root2 / "onmac" and (flags & os.O_EXCL):
                tracked_fds2.add(fd)
            return fd

        def fail_close_onmac2(fd):
            if fd in tracked_fds2:
                tracked_fds2.discard(fd)
                orig_close(fd)
                raise OSError(_errno.EIO, "close failed on first install")
            return orig_close(fd)

        with (patch("os.link", side_effect=PermissionError(_errno.EPERM, "no link")),
              patch("os.open", side_effect=track_open2),
              patch("os.close", side_effect=fail_close_onmac2),
              self.assertRaises(close_error) as ctx2):
            plugin.sync_bundled_kit(root2, harness="codex")

        if published:
            self.assertTrue(any(f.startswith("onmac.partial.") for f in ctx2.exception.saved_files))
            self.assertIsNotNone(plugin.get_dot_agent_plugin_status(root2)["kit_recovery"])
        else:
            self.assertNotIsInstance(ctx2.exception, plugin.DotKitRecoveryError)
            self.assertEqual(ctx2.exception.errno, _errno.EIO)
            self.assertIsNone(plugin.get_dot_agent_plugin_status(root2)["kit_recovery"])
        self.assertFalse((root2 / "onmac").exists())

        # Case 3: existing files + O_EXCL fallback + os.write EIO AND os.close EIO (before fchmod)
        root3 = self.home / "r9-p102-write-and-close-existing"
        root3.mkdir(parents=True, exist_ok=True)
        (root3 / "ASTRA-GUIDE.md").write_bytes(old_guide)
        (root3 / "onmac").write_bytes(old_onmac)
        if os.name != "nt":
            (root3 / "onmac").chmod(0o755)
        tracked_fds3: set[int] = set()
        armed3 = [True]

        def track_open3(path, flags, *args, **kwargs):
            fd = orig_open(path, flags, *args, **kwargs)
            if armed3[0] and Path(path) == root3 / "onmac" and (flags & os.O_EXCL):
                armed3[0] = False
                tracked_fds3.add(fd)
            return fd

        def fail_write3(fd, data):
            if fd in tracked_fds3:
                raise OSError(_errno.ENOSPC, "disk full on write")
            return orig_write(fd, data)

        def fail_close3(fd):
            if fd in tracked_fds3:
                tracked_fds3.discard(fd)
                orig_close(fd)
                raise OSError(_errno.EIO, "close also failed")
            return orig_close(fd)

        with (patch("os.link", side_effect=PermissionError(_errno.EPERM, "no link")),
              patch("os.open", side_effect=track_open3),
              patch("os.write", side_effect=fail_write3),
              patch("os.close", side_effect=fail_close3),
              self.assertRaises(OSError) as ctx3):
            plugin.sync_bundled_kit(root3, harness="codex", backup_unmanaged=True)

        self.assertNotIsInstance(ctx3.exception, plugin.DotKitRecoveryError)
        self.assertEqual(ctx3.exception.errno, _errno.ENOSPC)
        self.assertEqual((root3 / "onmac").read_bytes(), old_onmac)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((root3 / "onmac").stat().st_mode), 0o755)
        else:
            self.assertTrue(os.access(root3 / "onmac", os.W_OK))
        self.assertIsNone(plugin.get_dot_agent_plugin_status(root3)["kit_recovery"])

        # Case 4: first install + O_EXCL fallback + os.write EIO AND os.close EIO (before fchmod)
        root4 = self.home / "r9-p102-write-and-close-first"
        root4.mkdir(parents=True, exist_ok=True)
        tracked_fds4: set[int] = set()

        def track_open4(path, flags, *args, **kwargs):
            fd = orig_open(path, flags, *args, **kwargs)
            if Path(path) == root4 / "onmac" and (flags & os.O_EXCL):
                tracked_fds4.add(fd)
            return fd

        def fail_write4(fd, data):
            if fd in tracked_fds4:
                raise OSError(_errno.ENOSPC, "disk full on write")
            return orig_write(fd, data)

        def fail_close4(fd):
            if fd in tracked_fds4:
                tracked_fds4.discard(fd)
                orig_close(fd)
                raise OSError(_errno.EIO, "close also failed")
            return orig_close(fd)

        with (patch("os.link", side_effect=PermissionError(_errno.EPERM, "no link")),
              patch("os.open", side_effect=track_open4),
              patch("os.write", side_effect=fail_write4),
              patch("os.close", side_effect=fail_close4),
              self.assertRaises(OSError) as ctx4):
            plugin.sync_bundled_kit(root4, harness="codex")

        self.assertNotIsInstance(ctx4.exception, plugin.DotKitRecoveryError)
        self.assertEqual(ctx4.exception.errno, _errno.ENOSPC)
        self.assertFalse((root4 / "onmac").exists())
        self.assertIsNone(plugin.get_dot_agent_plugin_status(root4)["kit_recovery"])


class DotPromptBuilderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from cosmos_mcp.studio import routes as studio_routes
        cls.routes = studio_routes

    def test_local_cli_entry_comes_from_server_values(self):
        import tempfile
        payload = {"has_vps": False, "has_domain": False, "mcp_url": "", "harness": "codex", "browser": "chrome"}
        plain = self.routes._build_dot_prompt(payload, tool_prefix="pc")["prompt"]
        self.assertNotIn("cosmos_mcp.launcher.cli", plain)
        with tempfile.TemporaryDirectory() as state:
            doc = self.routes._dot_studio_action("prompt", dict(payload), state_dir=Path(state), tool_prefix="pc")
            text = doc["prompt"]
            self.assertIn("-m cosmos_mcp.launcher.cli", text)
            self.assertIn(f'--state-dir "{state}"', text)
            self.assertIn(sys.executable, text)
            pythonpath = text.split("PYTHONPATH 设为 `", 1)[1].split("`", 1)[0]
            self.assertTrue((Path(pythonpath) / "cosmos_mcp" / "launcher" / "cli.py").is_file())
        with self.assertRaises(ValueError):
            self.routes._dot_studio_action("prompt", {**payload, "local_cli": {"python": "x"}},
                                           state_dir=Path("."), tool_prefix="pc")

    def test_four_network_combinations(self):
        cases = [
            (
                {"has_vps": True, "vps_host": "203.0.113.10", "has_domain": True, "domain": "mcp.example.com"},
                "vps_with_domain", "domain", "https://mcp.example.com/mcp",
                ("--mode vps", "--mode vps_hub", "Caddy", "mcp.example.com"),
            ),
            (
                {"has_vps": True, "vps_host": "203.0.113.10", "has_domain": False},
                "vps_no_domain", "vps_sslip", "https://203-0-113-10.sslip.io/mcp",
                ("203-0-113-10.sslip.io", "nip.io", "--mode openssh", "--mode workers_dev", "实际最终地址"),
            ),
            (
                {"has_vps": False, "has_domain": True, "domain": "home.example.org"},
                "domain_no_vps", "domain", "https://home.example.org/mcp",
                ("--mode cloudflare_token", "Cloudflare Workers", "home.example.org"),
            ),
            (
                {"has_vps": False, "has_domain": False},
                "zero_infra", "none", "",
                ("--mode openssh", "--mode workers_dev", "--mode cloudflare"),
            ),
        ]
        for payload, strategy, source, expected_url, keywords in cases:
            with self.subTest(strategy=strategy):
                res = self.routes._build_dot_prompt(payload, tool_prefix="pc")
                self.assertTrue(res["ok"])
                self.assertEqual(res["network_strategy"], strategy)
                self.assertEqual(res["resolved_url_source"], source)
                self.assertEqual(res["mcp_url"], expected_url)
                self.assertEqual(res["harness"], "claude_code")
                self.assertEqual(res["browser"], "api")
                self.assertIn("pc_get_status", res["prompt"])
                self.assertIn("@Plugin Creator", res["prompt"])
                for kw in keywords:
                    self.assertIn(kw, res["prompt"])

    def test_four_browsers_and_two_harnesses(self):
        browser_markers = {
            "firefox": ("WebDriver BiDi", "user.js", "WebGL"),
            "chrome": ("--user-data-dir", "CDP"),
            "edge": ("--user-data-dir", "CDP", "Edge"),
            "safari": ("允许来自 Apple 事件的 JavaScript", "DOTBOT_SAFARI_SSH", "Firefox", "Chrome"),
        }
        for browser, markers in browser_markers.items():
            with self.subTest(browser=browser):
                res = self.routes._build_dot_prompt(
                    {"has_vps": False, "has_domain": False, "browser": browser},
                )
                self.assertEqual(res["browser"], browser)
                for marker in markers:
                    self.assertIn(marker, res["prompt"])

        claude_res = self.routes._build_dot_prompt(
            {"has_vps": False, "has_domain": False, "harness": "claude_code"},
        )
        self.assertEqual(claude_res["harness"], "claude_code")
        for token in ("Claude Code", "ASTRA-GUIDE-CLAUDE.md", "claude-opus-5-5", "medium"):
            self.assertIn(token, claude_res["prompt"])

        codex_res = self.routes._build_dot_prompt(
            {"has_vps": False, "has_domain": False, "harness": "codex", "workspace_dir": "/tmp/demo", "use_pat": True},
        )
        self.assertEqual(codex_res["harness"], "codex")
        for token in ("Codex", "ASTRA-GUIDE-CODEX.md", "AGENTS.md", "gpt-6.2-sol", "medium", '"/tmp/demo"', "PAT"):
            self.assertIn(token, codex_res["prompt"])

    def test_relay_model_choice_in_deploy_prompt(self):
        base = {"has_vps": False, "has_domain": False}
        default = self.routes._build_dot_prompt(dict(base, harness="claude_code"))
        self.assertIn(
            "并将 Dot 传话模型配置为推荐的 `claude-opus-5-5`（思考强度 `medium`）。", default["prompt"],
        )
        self.assertEqual((default["relay_model"], default["relay_effort"]), ("claude-opus-5-5", "medium"))
        same = self.routes._build_dot_prompt(dict(base, harness="claude_code", relay_model="recommended"))
        self.assertEqual(same["prompt"], default["prompt"])

        inherit = self.routes._build_dot_prompt(dict(base, harness="claude_code", relay_model="inherit"))
        self.assertIn("`inherit`（跟随Claude Code 主对话当前所用模型", inherit["prompt"])
        self.assertIn("不要固定为某个具体模型", inherit["prompt"])
        self.assertNotIn("推荐的 `claude-opus-5-5`", inherit["prompt"])
        self.assertEqual(inherit["relay_model"], "inherit")

        codex_inherit = self.routes._build_dot_prompt(dict(base, harness="codex", relay_model="inherit"))
        self.assertIn("跟随Codex 主会话当前所用模型", codex_inherit["prompt"])
        self.assertNotIn("gpt-6.2-sol", codex_inherit["prompt"])

        custom = self.routes._build_dot_prompt(
            dict(base, harness="claude_code", relay_model=" claude-sonnet-5-5 ", relay_effort="high"),
        )
        self.assertIn("用户自定义的 `claude-sonnet-5-5`（思考强度 `high`）", custom["prompt"])
        self.assertEqual((custom["relay_model"], custom["relay_effort"]), ("claude-sonnet-5-5", "high"))

        for bad in (
            {"relay_model": 5},
            {"relay_model": "https://evil.example/model"},
            {"relay_model": "user:pw@host"},
            {"relay_model": "bad model"},
            {"relay_model": "cmcp_abcdef"},
            {"relay_model": "x" * 300},
            {"relay_effort": "ultra"},
            {"relay_effort": None},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.routes._build_dot_prompt(dict(base, **bad))

        plugin_inherit = plugin.build_agent_deploy_prompt(relay_model="inherit")
        self.assertIn("`inherit`（跟随Claude Code 主对话当前所用模型", plugin_inherit["prompt"])
        self.assertEqual(plugin_inherit["relay_model"], "inherit")

    def test_security_redaction_and_input_validation(self):
        res = self.routes._build_dot_prompt(
            {"has_vps": False, "has_domain": False, "mcp_url": "https://demo.example.com/mcp"},
            private_entry=True,
        )
        self.assertEqual(res["mcp_url"], "")
        self.assertEqual(res["resolved_url_source"], "private_entry")
        self.assertNotIn("demo.example.com", res["prompt"])

        for bad_payload in (
            {"has_vps": False, "has_domain": False, "harness": "invalid"},
            {"has_vps": False, "has_domain": False, "browser": "opera"},
            {"has_vps": False, "has_domain": False, "workspace_dir": "token=secret123"},
            {"has_vps": False, "has_domain": False, "extra": True},
            {"has_vps": False, "has_domain": False, "pool_accounts": -1},
            {"has_vps": False, "has_domain": False, "pool_accounts": 11},
            {"has_vps": False, "has_domain": False, "pool_accounts": "3"},
            {"has_vps": False, "has_domain": False, "pool_accounts": True},
        ):
            with self.assertRaises(ValueError):
                self.routes._build_dot_prompt(bad_payload)

        no_pool = self.routes._build_dot_prompt(
            {"has_vps": False, "has_domain": False, "browser": "firefox", "pool_accounts": 0},
            studio_port=18096,
        )
        self.assertEqual(no_pool["pool_accounts"], 0)
        self.assertNotIn("DOTWEB2PC_STUDIO_URL", no_pool["prompt"])
        self.assertIn("onwin", no_pool["prompt"])

        with_pool = self.routes._build_dot_prompt(
            {"has_vps": False, "has_domain": False, "pool_accounts": 3},
            studio_port=18096,
        )
        self.assertEqual(with_pool["pool_accounts"], 3)
        for token in (
            "DOTWEB2PC_STUDIO_URL=http://127.0.0.1:18096",
            "/api/studio/dot-pool/accounts",
            "每个号都要",
            "授权",
            "dotctl.py --account",
            "自动切号",
        ):
            self.assertIn(token, with_pool["prompt"])
        self.assertNotIn("cmcp_", with_pool["prompt"])

    def test_legacy_work_only_mode_compatibility(self):
        zh_res = self.routes._build_dot_prompt(
            {"has_vps": False, "has_domain": False, "mcp_url": "https://demo.example.com/mcp"},
            tool_prefix="pc", lang="zh", mode="work_only",
        )
        self.assertTrue(zh_res["prompt"].startswith("@Plugin Creator 请在 ChatGPT Work"))
        self.assertIn("https://demo.example.com/mcp", zh_res["prompt"])
        self.assertIn("pc_get_status", zh_res["prompt"])

        en_res = self.routes._build_dot_prompt(
            {"has_vps": False, "has_domain": False, "mcp_url": "https://demo.example.com/mcp/readonly"},
            tool_prefix="pc", lang="en", readonly=True, mode="work_only",
        )
        self.assertTrue(en_res["prompt"].startswith("@Plugin Creator In ChatGPT Work"))
        self.assertIn("read-only OAuth 2.1", en_res["prompt"])
        self.assertIn("https://demo.example.com/mcp/readonly", en_res["prompt"])

    def test_vps_ipv4_ipv6_sslip_hostname_readonly_and_strict_domain_validation(self):
        # IPv4 without domain -> vps_sslip
        v4 = self.routes._build_dot_prompt(
            {"has_vps": True, "vps_host": "203.0.113.10", "has_domain": False},
            readonly=True,
        )
        self.assertEqual(v4["resolved_url_source"], "vps_sslip")
        self.assertEqual(v4["mcp_url"], "https://203-0-113-10.sslip.io/mcp/readonly")
        self.assertEqual(v4["network_strategy"], "vps_no_domain")
        self.assertTrue(v4["readonly"])
        self.assertIn("203-0-113-10.sslip.io/mcp/readonly", v4["prompt"])
        self.assertIn("实际最终地址", v4["prompt"])
        self.assertIn("只读端点", v4["prompt"])

        # IPv6 (bare and bracketed) without domain -> vps_sslip
        for raw_v6 in ("2a01:4f8::2", "[2a01:4f8::2]"):
            with self.subTest(v6=raw_v6):
                v6 = self.routes._build_dot_prompt(
                    {"has_vps": True, "vps_host": raw_v6, "has_domain": False},
                )
                self.assertEqual(v6["resolved_url_source"], "vps_sslip")
                self.assertEqual(v6["mcp_url"], "https://2a01-4f8--2.sslip.io/mcp")
                self.assertIn("2a01-4f8--2.sslip.io/mcp", v6["prompt"])

        # VPS hostname without domain -> vps_host + vps_with_domain, no bare-IP warning
        v_host = self.routes._build_dot_prompt(
            {"has_vps": True, "vps_host": "vps.example.net", "has_domain": False},
        )
        self.assertEqual(v_host["resolved_url_source"], "vps_host")
        self.assertEqual(v_host["mcp_url"], "https://vps.example.net/mcp")
        self.assertEqual(v_host["network_strategy"], "vps_with_domain")
        self.assertNotIn("裸 IP", v_host["prompt"])
        self.assertIn("https://vps.example.net/mcp", v_host["prompt"])

        # Checked-but-empty and invalid hostnames (including demo..example.test)
        for bad_payload, expected_code in (
            ({"has_vps": False, "has_domain": True, "domain": "   "}, "domain_required"),
            ({"has_vps": True, "vps_host": "", "has_domain": False}, "vps_host_required"),
            ({"has_vps": False, "has_domain": True, "domain": "demo..example.test"}, "invalid_https_host"),
            ({"has_vps": False, "has_domain": True, "domain": "-bad.example.test"}, "invalid_https_host"),
            ({"has_vps": False, "has_domain": True, "domain": "203.0.113.10"}, "invalid_https_host"),
            ({"has_vps": True, "vps_host": "demo..example.test", "has_domain": False}, "invalid_https_host"),
        ):
            with self.subTest(payload=bad_payload):
                with self.assertRaises(ValueError) as ctx:
                    self.routes._build_dot_prompt(bad_payload)
                self.assertEqual(str(ctx.exception), expected_code)

    def test_workspace_candidate_and_relative_path_wording(self):
        rel = self.routes._build_dot_prompt(
            {"has_vps": False, "has_domain": False, "workspace_dir": "../demo"},
        )
        self.assertIn("候选工作目录", rel["prompt"])
        self.assertIn("这是相对路径，先和用户确认对应的绝对路径", rel["prompt"])
        self.assertNotIn("已授权的工作目录", rel["prompt"])
        self.assertNotIn("授权工作目录", rel["prompt"])

        for abs_ws in ("/tmp/demo", "~/projects/app", "C:\\work\\repo", "\\\\server\\share"):
            with self.subTest(ws=abs_ws):
                res = self.routes._build_dot_prompt(
                    {"has_vps": False, "has_domain": False, "workspace_dir": abs_ws},
                )
                self.assertIn("候选工作目录", res["prompt"])
                self.assertNotIn("这是相对路径", res["prompt"])

    def test_sslip_ipv6_edge_cases_ports_and_specific_host_errors(self):
        # RFC 5952 compressed IPv6 + leading/trailing zero padding + ports
        self.assertEqual(self.routes._sslip_host("::1", None), "0--1.sslip.io")
        valid_cases = [
            ("2001:db8::192.0.2.10", "https://2001-db8--c000-20a.sslip.io/mcp"),
            ("2001:db8::", "https://2001-db8--0.sslip.io/mcp"),
            ("1::", "https://1--0.sslip.io/mcp"),
            ("203.0.113.10:8443", "https://203-0-113-10.sslip.io:8443/mcp"),
            ("[2001:db8::1]:8443", "https://2001-db8--1.sslip.io:8443/mcp"),
        ]
        for raw_vps, expected_url in valid_cases:
            with self.subTest(vps=raw_vps):
                res = self.routes._build_dot_prompt({"has_vps": True, "vps_host": raw_vps, "has_domain": False})
                self.assertEqual(res["resolved_url_source"], "vps_sslip")
                self.assertEqual(res["mcp_url"], expected_url)

        # Invalid numeric TLD, malformed brackets, null domain, IPv4-mapped/compat IPv6, loopback/unspecified
        error_cases = [
            ({"has_vps": True, "vps_host": "999.0.0.999", "has_domain": False}, "invalid_https_host"),
            ({"has_vps": False, "has_domain": True, "domain": "999.0.0.999"}, "invalid_https_host"),
            ({"has_vps": True, "vps_host": "[2001:db8::1", "has_domain": False}, "invalid_https_host"),
            ({"has_vps": False, "has_domain": True, "domain": None}, "invalid_domain_type"),
            ({"has_vps": True, "vps_host": None, "has_domain": False}, "invalid_vps_host_type"),
            ({"has_vps": True, "vps_host": "::ffff:192.0.2.1", "has_domain": False}, "ipv4_mapped_ipv6"),
            ({"has_vps": True, "vps_host": "[::ffff:192.0.2.1]", "has_domain": False}, "ipv4_mapped_ipv6"),
            ({"has_vps": True, "vps_host": "::ffff:c000:201", "has_domain": False}, "ipv4_mapped_ipv6"),
            ({"has_vps": True, "vps_host": "::192.0.2.1", "has_domain": False}, "ipv4_mapped_ipv6"),
            ({"has_vps": True, "vps_host": "::", "has_domain": False}, "invalid_https_host"),
            ({"has_vps": True, "vps_host": "::1", "has_domain": False}, "invalid_https_host"),
            ({"has_vps": True, "vps_host": "127.0.0.2", "has_domain": False}, "invalid_https_host"),
        ]
        for payload, expected_code in error_cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError) as ctx:
                    self.routes._build_dot_prompt(payload)
                self.assertEqual(str(ctx.exception), expected_code)


class DotStudioEndpointRegressionTest(TemporaryHome):
    def _make_app(self, *, port: int, public_url: str, endpoint_secret: str = ""):
        from starlette.testclient import TestClient
        from cosmos_mcp.core.config import ensure_initialized, save_endpoint_secret
        from cosmos_mcp.launcher.app import create_standalone_app

        ws_dir = self.home / f"ws_{port}"
        ws_dir.mkdir(parents=True, exist_ok=True)
        st_dir = self.state
        ensure_initialized(
            product_root=st_dir, cli_state_dir=str(st_dir), port=port, workspace_roots=[str(ws_dir)],
        )
        if endpoint_secret:
            save_endpoint_secret(st_dir, endpoint_secret, prefix="pc")
        cfg_p = st_dir / "config" / "service.json"
        cfg_doc = json.loads(cfg_p.read_text(encoding="utf-8-sig"))
        cfg_doc["selected_gateway"] = "instant"
        cfg_doc["gateways"] = {
            "instant": {
                "enabled": True, "submode": "public_gateway", "public_url": public_url, "updated_at": 100.0,
            },
            "workers_dev": {"enabled": False, "submode": "workers_dev", "public_url": "", "updated_at": 0.0},
            "self_hosted": {"enabled": False, "submode": "vps_hub", "public_url": "", "updated_at": 0.0},
        }
        cfg_p.write_text(json.dumps(cfg_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        d_status = st_dir / "state" / "daemon_status.json"
        d_status.parent.mkdir(parents=True, exist_ok=True)
        d_status.write_text(json.dumps({
            "status": "running", "mode": "public_gateway", "public_url": public_url, "tunnel_ready": True,
            "gateways": {
                "instant": {
                    "enabled": True, "submode": "public_gateway", "phase": "ready",
                    "tunnel_ready": True, "public_url": public_url,
                },
            },
        }), encoding="utf-8")
        def _cleanup_log_handlers(target_state: Path) -> None:
            import logging

            resolved_state = target_state.resolve()
            for logger_name in ("cosmos_mcp", "uvicorn.error"):
                lgr = logging.getLogger(logger_name)
                for handler in list(lgr.handlers):
                    base_fn = getattr(handler, "baseFilename", "")
                    if base_fn:
                        try:
                            if Path(base_fn).resolve().is_relative_to(resolved_state):
                                lgr.removeHandler(handler)
                                handler.close()
                        except Exception:
                            pass

        app = create_standalone_app(state_dir=str(st_dir), port=port, workspace=str(ws_dir))
        self.addCleanup(_cleanup_log_handlers, st_dir)
        cm = TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 53000))
        client = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        csrf = client.get("/api/studio/state").json()["csrf_token"]
        return client, csrf, {"Origin": f"http://127.0.0.1:{port}", "X-Studio-Csrf": csrf}

    def test_private_entry_and_readonly_on_both_new_and_legacy_endpoints(self):
        ep_sec = "abcdef0123456789abcdef01"
        client, csrf, headers = self._make_app(
            port=18961, public_url="https://demo-node.srv.us", endpoint_secret=ep_sec,
        )
        # New endpoint: even when user fills domain + VPS, private_entry hides target URLs.
        r_new = client.post(
            "/api/studio/dot-prompt-builder",
            json={
                "has_vps": True, "vps_host": "203.0.113.10",
                "has_domain": True, "domain": "mcp.example.com",
                "mcp_url": "", "harness": "claude_code", "browser": "firefox",
            },
            headers=headers,
        )
        self.assertEqual(r_new.status_code, 200, r_new.text)
        body = r_new.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["private_entry"])
        self.assertFalse(body["readonly"])
        self.assertEqual(body["mcp_url"], "")
        self.assertEqual(body["resolved_url_source"], "private_entry")
        self.assertNotIn("https://mcp.example.com", body["prompt"])
        self.assertNotIn(ep_sec, body["prompt"])
        self.assertIn("最终地址含私密路径段", body["prompt"])

        # Legacy oneclick endpoint: private + readonly
        r_old = client.post(
            "/api/studio/chatgpt-oneclick",
            json={"scope": "readonly", "csrf": csrf},
            headers=headers,
        )
        self.assertEqual(r_old.status_code, 200, r_old.text)
        old_body = r_old.json()
        self.assertTrue(old_body["readonly"])
        self.assertEqual(old_body["mcp_url"], "")
        self.assertNotIn(ep_sec, old_body["prompt"])
        self.assertIn("只读", old_body["prompt"])
        self.assertIn("私密", old_body["prompt"])

        # New endpoint when active gateway is readonly (patched via _resolve_effective_top_mcp_url)
        from cosmos_mcp.studio import routes as studio_routes
        with patch.object(
            studio_routes, "_resolve_effective_top_mcp_url",
            return_value=f"https://demo-node.srv.us/u/{ep_sec}/mcp/readonly",
        ):
            r_ro = client.post(
                "/api/studio/dot-prompt-builder",
                json={"has_vps": False, "has_domain": False, "mcp_url": ""},
                headers=headers,
            )
        self.assertEqual(r_ro.status_code, 200, r_ro.text)
        ro_body = r_ro.json()
        self.assertTrue(ro_body["private_entry"])
        self.assertTrue(ro_body["readonly"])
        self.assertEqual(ro_body["mcp_url"], "")
        self.assertEqual(ro_body["resolved_url_source"], "private_entry")
        self.assertIn("只读端点", ro_body["prompt"])

    def test_prompt_builder_400_error_messages_and_codex_relay_via_endpoint(self):
        client, _, headers = self._make_app(port=18962, public_url="https://public-node.srv.us")
        cases = [
            ({"has_vps": False, "has_domain": True, "domain": "  "}, "已勾选“我有自己的域名”，请填写域名。"),
            ({"has_vps": True, "vps_host": "", "has_domain": False}, "已勾选“我有云服务器”，请填写服务器 IP 或主机名。"),
            ({"has_vps": False, "has_domain": True, "domain": "demo..example.test"}, "域名或服务器地址格式无效"),
            ({"has_vps": False, "has_domain": False, "harness": "cursor"}, "开发环境仅支持"),
            ({"has_vps": False, "has_domain": False, "browser": "opera"}, "浏览器仅支持"),
        ]
        for payload, expected_err in cases:
            with self.subTest(payload=payload):
                resp = client.post("/api/studio/dot-prompt-builder", json=payload, headers=headers)
                self.assertEqual(resp.status_code, 400, resp.text)
                err = resp.json()["error"]
                self.assertIn(expected_err, err)
                self.assertNotIn("demo..example.test", err)

        # Save Codex harness in plugin, then save relay via endpoint -> Claude agent file untouched.
        original = "---\nname: dot-astra\nmodel: claude-opus-5-5\neffort: high\n---\nbody\n"
        self.write(self.source, original)
        r_plug = client.post("/api/studio/dot-plugin", json={"harness": "codex"}, headers=headers)
        self.assertEqual(r_plug.status_code, 200, r_plug.text)
        self.assertEqual(r_plug.json()["harness"], "codex")
        self.assertIsNone(r_plug.json()["kit_harness"])

        r_rel = client.post(
            "/api/studio/claude-models/relay",
            json={"relay_model": "gpt-6.2-sol", "relay_effort": "medium"},
            headers=headers,
        )
        self.assertEqual(r_rel.status_code, 200, r_rel.text)
        self.assertEqual(r_rel.json()["relay"]["harness"], "codex")
        self.assertEqual(self.read(self.source), original)

        # Specific 400 messages for IPv4-mapped IPv6, malformed brackets, null domain, numeric TLD.
        extra_400 = [
            ({"has_vps": True, "vps_host": "::ffff:192.0.2.1", "has_domain": False}, "这是 IPv4 映射地址，请直接填写 IPv4 地址。"),
            ({"has_vps": True, "vps_host": "[2001:db8::1", "has_domain": False}, "域名或服务器地址格式无效"),
            ({"has_vps": False, "has_domain": True, "domain": None}, "域名必须是文本字符串"),
            ({"has_vps": True, "vps_host": "999.0.0.999", "has_domain": False}, "域名或服务器地址格式无效"),
        ]
        for payload, expected_err in extra_400:
            with self.subTest(payload=payload):
                resp = client.post("/api/studio/dot-prompt-builder", json=payload, headers=headers)
                self.assertEqual(resp.status_code, 400, resp.text)
                err = resp.json()["error"]
                self.assertIn(expected_err, err)
                self.assertNotIn("999.0.0.999", err)
                self.assertNotIn("192.0.2.1", err)

    def test_relay_harness_mismatch_returns_409_and_endpoint_error_mappings(self):
        client, _, headers = self._make_app(port=18963, public_url="https://public-node.srv.us")
        original = "---\nname: dot-astra\nmodel: claude-opus-5-5\neffort: high\n---\nbody\n"
        self.write(self.source, original)

        # Saved harness defaults to claude_code; sending harness="codex" -> 409, nothing written.
        r_conflict = client.post(
            "/api/studio/claude-models/relay",
            json={"relay_model": "gpt-6.2-sol", "relay_effort": "medium", "harness": "codex"},
            headers=headers,
        )
        self.assertEqual(r_conflict.status_code, 409, r_conflict.text)
        self.assertEqual(r_conflict.json(), {
            "ok": False,
            "error": "开发环境还在切换，请等切换完成后再保存传话模型。",
        })
        self.assertEqual(self.read(self.source), original)
        self.assertFalse(self.relay.exists())

        # Omitting harness uses saved claude_code (backward compatible).
        r_ok = client.post(
            "/api/studio/claude-models/relay",
            json={"relay_model": "claude-opus-5-5", "relay_effort": "medium"},
            headers=headers,
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(r_ok.json()["relay"]["harness"], "claude_code")
        self.assertIn("effort: medium", self.read(self.source))

        # DotPluginConsistencyError -> specific 500 message verbatim.
        with patch.object(
            plugin, "update_dot_agent_plugin_config",
            side_effect=plugin.DotPluginConsistencyError("工具包已同步，但保存插件设置失败，请重试。"),
        ):
            r_cons = client.post("/api/studio/dot-plugin", json={"harness": "codex"}, headers=headers)
        self.assertEqual(r_cons.status_code, 500)
        self.assertEqual(r_cons.json()["error"], "工具包已同步，但保存插件设置失败，请重试。")

        # RelayRestoreError -> specific 500 message with backup path.
        fake_backup = str(self.relay.parent / "relay-restore-20261214T000000Z")
        with patch.object(
            models, "set_dot_relay_config",
            side_effect=models.RelayRestoreError(
                f"传话模型配置写入失败，且部分 Agent 副本未能恢复（dot-astra.md），原始内容已备份至：{fake_backup}",
                backup_dir=fake_backup,
                unrestored=["dot-astra.md"],
            ),
        ):
            r_rest = client.post(
                "/api/studio/claude-models/relay",
                json={"relay_model": "claude-opus-5-5", "relay_effort": "low"},
                headers=headers,
            )
        self.assertEqual(r_rest.status_code, 500)
        self.assertIn(fake_backup, r_rest.json()["error"])

    def test_gateway_private_and_readonly_flags_can_only_tighten(self):
        # Public writable gateway: frontend flags can tighten to private / readonly.
        client_pub, _, headers_pub = self._make_app(port=18964, public_url="https://public-node.srv.us")
        r_tight = client_pub.post(
            "/api/studio/dot-prompt-builder",
            json={
                "has_vps": False, "has_domain": True, "domain": "mcp.example.com",
                "gateway_private": True, "gateway_readonly": True,
            },
            headers=headers_pub,
        )
        self.assertEqual(r_tight.status_code, 200, r_tight.text)
        body = r_tight.json()
        self.assertTrue(body["private_entry"])
        self.assertTrue(body["readonly"])
        self.assertEqual(body["resolved_url_source"], "private_entry")
        self.assertEqual(body["mcp_url"], "")

        r_ro_only = client_pub.post(
            "/api/studio/dot-prompt-builder",
            json={"has_vps": False, "has_domain": True, "domain": "mcp.example.com", "gateway_readonly": True},
            headers=headers_pub,
        )
        self.assertEqual(r_ro_only.status_code, 200, r_ro_only.text)
        self.assertFalse(r_ro_only.json()["private_entry"])
        self.assertTrue(r_ro_only.json()["readonly"])
        self.assertEqual(r_ro_only.json()["mcp_url"], "https://mcp.example.com/mcp/readonly")

        # Non-boolean values -> 400.
        for bad_flag in ({"gateway_private": "true"}, {"gateway_readonly": 1}, {"gateway_private": None}):
            r_bad = client_pub.post(
                "/api/studio/dot-prompt-builder",
                json={"has_vps": False, "has_domain": False, **bad_flag},
                headers=headers_pub,
            )
            self.assertEqual(r_bad.status_code, 400, r_bad.text)

        # Private + readonly gateway: frontend passing False cannot relax restrictions.
        ep_sec = "abcdef0123456789abcdef01"
        client_priv, _, headers_priv = self._make_app(
            port=18965, public_url="https://priv-node.srv.us", endpoint_secret=ep_sec,
        )
        from cosmos_mcp.studio import routes as studio_routes
        with patch.object(
            studio_routes, "_resolve_effective_top_mcp_url",
            return_value=f"https://priv-node.srv.us/u/{ep_sec}/mcp/readonly",
        ):
            r_relax = client_priv.post(
                "/api/studio/dot-prompt-builder",
                json={
                    "has_vps": False, "has_domain": True, "domain": "mcp.example.com",
                    "gateway_private": False, "gateway_readonly": False,
                },
                headers=headers_priv,
            )
        self.assertEqual(r_relax.status_code, 200, r_relax.text)
        self.assertTrue(r_relax.json()["private_entry"])
        self.assertTrue(r_relax.json()["readonly"])
        self.assertEqual(r_relax.json()["mcp_url"], "")

    def test_mcp_url_source_readonly_tightening_contract(self):
        client, _, headers = self._make_app(port=18966, public_url="https://gw.example.test")
        from cosmos_mcp.studio import routes as studio_routes

        # 1) Server-side readonly only: client sends /mcp with gateway_readonly=False -> appends /readonly.
        with patch.object(
            studio_routes, "_resolve_effective_top_mcp_url",
            return_value="https://gw.example.test/mcp/readonly",
        ):
            r_srv = client.post(
                "/api/studio/dot-prompt-builder",
                json={
                    "has_vps": False, "has_domain": False,
                    "mcp_url": "https://gw.example.test/mcp",
                    "gateway_readonly": False,
                },
                headers=headers,
            )
        self.assertEqual(r_srv.status_code, 200, r_srv.text)
        body_srv = r_srv.json()
        self.assertTrue(body_srv["readonly"])
        self.assertEqual(body_srv["resolved_url_source"], "mcp_url")
        self.assertEqual(body_srv["mcp_url"], "https://gw.example.test/mcp/readonly")
        self.assertIn("https://gw.example.test/mcp/readonly", body_srv["prompt"])

        # 2) Client flag readonly only: server is writable, client passes gateway_readonly=True -> appends /readonly.
        with patch.object(
            studio_routes, "_resolve_effective_top_mcp_url",
            return_value="https://gw.example.test/mcp",
        ):
            r_cli = client.post(
                "/api/studio/dot-prompt-builder",
                json={
                    "has_vps": False, "has_domain": False,
                    "mcp_url": "https://gw.example.test/mcp",
                    "gateway_readonly": True,
                },
                headers=headers,
            )
        self.assertEqual(r_cli.status_code, 200, r_cli.text)
        body_cli = r_cli.json()
        self.assertTrue(body_cli["readonly"])
        self.assertEqual(body_cli["resolved_url_source"], "mcp_url")
        self.assertEqual(body_cli["mcp_url"], "https://gw.example.test/mcp/readonly")
        self.assertIn("https://gw.example.test/mcp/readonly", body_cli["prompt"])

        # 3) Neither readonly: server writable & client gateway_readonly=False -> strips any trailing /readonly.
        with patch.object(
            studio_routes, "_resolve_effective_top_mcp_url",
            return_value="https://gw.example.test/mcp",
        ):
            for sent_url in ("https://gw.example.test/mcp", "https://gw.example.test/mcp/readonly"):
                r_rw = client.post(
                    "/api/studio/dot-prompt-builder",
                    json={
                        "has_vps": False, "has_domain": False,
                        "mcp_url": sent_url,
                        "gateway_readonly": False,
                    },
                    headers=headers,
                )
                self.assertEqual(r_rw.status_code, 200, r_rw.text)
                body_rw = r_rw.json()
                self.assertFalse(body_rw["readonly"])
                self.assertEqual(body_rw["resolved_url_source"], "mcp_url")
                self.assertEqual(body_rw["mcp_url"], "https://gw.example.test/mcp")

    def test_external_edit_during_sync_aborts_and_preserves_files_via_endpoint(self):
        import threading

        for idx, kind in enumerate(("switch", "heal", "manual", "first", "manual_unmanaged")):
            with self.subTest(kind=kind):
                sub_state = self.home / f"sync-race-{kind}"
                sub_state.mkdir(parents=True, exist_ok=True)
                self.state = sub_state
                client, _, headers = self._make_app(
                    port=18970 + idx, public_url="https://public-node.srv.us",
                )
                if kind != "first":
                    init_r = client.post(
                        "/api/studio/dot-plugin",
                        json={"harness": "claude_code", "action": "sync_kit"},
                        headers=headers,
                    )
                    self.assertEqual(init_r.status_code, 200, init_r.text)
                if kind == "heal":
                    (sub_state / "ASTRA-GUIDE.md").write_bytes(
                        (plugin._BUNDLE / "ASTRA-GUIDE-CODEX.md").read_bytes()
                    )
                elif kind == "manual_unmanaged":
                    (sub_state / "ASTRA-GUIDE.md").write_bytes(b"# custom guide before manual sync\n")

                other_before = {
                    name: (sub_state / name).read_bytes()
                    for name in plugin._FILES
                    if name != "onmac" and (sub_state / name).is_file()
                }
                onmac = sub_state / "onmac"
                old_onmac = onmac.read_bytes() if onmac.exists() else b""
                marker = old_onmac + b"# external editor save during staging\n"

                staged = threading.Event()
                saved = threading.Event()

                def editor():
                    if staged.wait(8):
                        onmac.write_bytes(marker)
                        saved.set()

                orig_write_text = plugin.atomic_write_text
                triggered = []

                def observe_staging(path, *args, **kwargs):
                    result = orig_write_text(path, *args, **kwargs)
                    if (
                        path.parent.name == ".staged"
                        and path.parent.parent.parent == sub_state / "dot-kit-backups"
                        and not triggered
                    ):
                        triggered.append(path.name)
                        staged.set()
                        self.assertTrue(saved.wait(8))
                    return result

                t = threading.Thread(target=editor)
                t.start()
                try:
                    payload = (
                        {"harness": "codex"} if kind == "switch"
                        else {"harness": "claude_code"} if kind == "heal"
                        else {"action": "sync_kit"}
                    )
                    with patch.object(plugin, "atomic_write_text", side_effect=observe_staging):
                        resp = client.post("/api/studio/dot-plugin", json=payload, headers=headers)
                finally:
                    t.join(10)

                self.assertFalse(t.is_alive())
                self.assertEqual(len(triggered), 1)
                self.assertEqual(onmac.read_bytes(), marker)
                other_after = {
                    name: (sub_state / name).read_bytes()
                    for name in plugin._FILES
                    if name != "onmac" and (sub_state / name).is_file()
                }
                self.assertEqual(other_after, other_before)
                self.assertEqual(list(sub_state.glob("dot-kit-backups/*/.staged")), [])

                if kind in ("switch", "heal"):
                    self.assertEqual(resp.status_code, 200, resp.text)
                    body = resp.json()
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["harness"], "codex" if kind == "switch" else "claude_code")
                    self.assertEqual(body["sync"]["skipped"], "changed")
                    self.assertEqual(body["sync"]["synced"], [])
                else:
                    self.assertEqual(resp.status_code, 409, resp.text)
                    self.assertEqual(resp.json(), {
                        "ok": False,
                        "error": "同步期间守则文件被修改，已中止，未覆盖任何文件。请重试。",
                    })

    def test_blocked_kit_targets_return_400_and_status_fields_via_endpoint(self):
        for idx, kind in enumerate(("directory", "symlink", "dangling_symlink")):
            with self.subTest(kind=kind):
                sub_state = self.home / f"blocked-ep-{kind}"
                sub_state.mkdir(parents=True, exist_ok=True)
                self.state = sub_state
                client, _, headers = self._make_app(
                    port=18980 + idx, public_url="https://public-node.srv.us",
                )
                target = sub_state / "onmac"
                if kind == "directory":
                    target.mkdir()
                elif kind == "symlink":
                    src = sub_state / "owner-copy"
                    self.write(src, "private content\n")
                    target.symlink_to(src.name)
                else:
                    target.symlink_to("nonexistent-target")

                st = client.get("/api/studio/dot-plugin", headers=headers)
                self.assertEqual(st.status_code, 200, st.text)
                st_body = st.json()
                self.assertTrue(st_body["kit_blocked"])
                self.assertEqual(st_body["kit_blocked_files"], ["onmac"])

                err = client.post(
                    "/api/studio/dot-plugin",
                    json={"action": "sync_kit"},
                    headers=headers,
                )
                self.assertEqual(err.status_code, 400, err.text)
                self.assertEqual(err.json(), {
                    "ok": False,
                    "error": "守则文件位置被目录或符号链接占用（onmac），请先手动处理后再同步。",
                })
                self.assertFalse((sub_state / "ASTRA-GUIDE.md").exists())
                self.assertEqual(list(sub_state.glob("dot-kit-backups/*")), [])
                self.assertEqual(list(sub_state.glob(".dot-kit-*")), [])

    def test_p1_and_p2_recovery_error_http_500_mapping_via_endpoint(self):
        import errno as _errno

        sub_state = self.home / "recovery-ep"
        sub_state.mkdir(parents=True, exist_ok=True)
        self.state = sub_state
        client, _, headers = self._make_app(port=18985, public_url="https://public-node.srv.us")
        init_r = client.post(
            "/api/studio/dot-plugin",
            json={"harness": "claude_code", "action": "sync_kit"},
            headers=headers,
        )
        self.assertEqual(init_r.status_code, 200, init_r.text)

        secret_draft = b"SECRET_OWNER_DRAFT_CONTENT_DO_NOT_LEAK\n"
        real_replace = os.replace
        real_link = os.link

        # External edit on onmac whose put-back fails -> HTTP 500 with workdir & actual filename, no content leak.
        def edit_onmac_on_move(src, dst):
            s, d = Path(src), Path(dst)
            if s == sub_state / "onmac" and d.name.startswith("onmac.old."):
                s.write_bytes(secret_draft)
            return real_replace(src, dst)

        def fail_onmac_putback(src, dst):
            s, d = Path(src), Path(dst)
            if d == sub_state / "onmac" and s.name.startswith("onmac.old."):
                raise OSError(_errno.EIO, "put-back io error")
            return real_link(src, dst)

        with (patch("os.replace", side_effect=edit_onmac_on_move),
              patch("os.link", side_effect=fail_onmac_putback)):
            resp = client.post(
                "/api/studio/dot-plugin",
                json={"harness": "codex", "action": "sync_kit"},
                headers=headers,
            )

        self.assertEqual(resp.status_code, 500, resp.text)
        body = resp.json()
        self.assertFalse(body["ok"])
        err = body["error"]
        rec_dirs = [
            d for d in (sub_state / "dot-kit-backups").iterdir()
            if (d / "manifest.json").is_file()
            and json.loads((d / "manifest.json").read_text(encoding="utf-8")).get("outcome") == "recovery_required"
        ]
        self.assertEqual(len(rec_dirs), 1)
        rec_dir = rec_dirs[0]
        manifest = json.loads((rec_dir / "manifest.json").read_text(encoding="utf-8"))
        attn = [e for e in manifest["files"] if e["needs_attention"]]
        self.assertEqual([e["target"] for e in attn], ["onmac"])
        saved_name = attn[0]["saved_name"]
        self.assertEqual(
            err,
            f"同步时守则文件被同时修改，部分内容未能放回原位，已保存在：{rec_dir}（文件：{saved_name}）。请检查后手动放回。",
        )
        self.assertNotIn("SECRET_OWNER_DRAFT_CONTENT_DO_NOT_LEAK", err)
        self.assertEqual((rec_dir / saved_name).read_bytes(), secret_draft)
        self.assertEqual(list(sub_state.glob("dot-kit-backups/*/.staged")), [])
        self.assertEqual(json.loads(self.read(sub_state / "config/dot_agent_plugin.json"))["harness"], "claude_code")

    def test_r7_p2_02_combined_consistency_and_recovery_error_http_500_via_endpoint(self):
        import errno as _errno

        sub_state = self.home / "recovery-consistency-ep"
        sub_state.mkdir(parents=True, exist_ok=True)
        self.state = sub_state
        client, _, headers = self._make_app(port=18986, public_url="https://public-node.srv.us")
        init_r = client.post(
            "/api/studio/dot-plugin",
            json={"harness": "claude_code", "action": "sync_kit"},
            headers=headers,
        )
        self.assertEqual(init_r.status_code, 200, init_r.text)

        marker = b"#!/bin/bash\n# P2-02 user draft\n"
        real_replace = os.replace
        real_link = os.link

        def edit_onmac_on_move(src, dst):
            s, d = Path(src), Path(dst)
            if s == sub_state / "onmac" and d.name.startswith("onmac.old."):
                s.write_bytes(marker)
            return real_replace(src, dst)

        def fail_onmac_putback(src, dst):
            s, d = Path(src), Path(dst)
            if d == sub_state / "onmac" and s.name.startswith("onmac.old."):
                raise OSError(_errno.EIO, "put-back io error")
            return real_link(src, dst)

        # Sync fails with recovery error -> config is untouched (no rollback), 500 returns recovery details.
        with (patch("os.replace", side_effect=edit_onmac_on_move),
              patch("os.link", side_effect=fail_onmac_putback)):
            resp = client.post(
                "/api/studio/dot-plugin",
                json={"harness": "codex", "action": "sync_kit"},
                headers=headers,
            )

        self.assertEqual(resp.status_code, 500, resp.text)
        err = resp.json()["error"]
        rec_dirs = [
            d for d in (sub_state / "dot-kit-backups").iterdir()
            if (d / "manifest.json").is_file()
            and json.loads((d / "manifest.json").read_text(encoding="utf-8")).get("outcome") == "recovery_required"
        ]
        self.assertEqual(len(rec_dirs), 1)
        rec_dir = rec_dirs[0]
        manifest = json.loads((rec_dir / "manifest.json").read_text(encoding="utf-8"))
        saved_name = [e["saved_name"] for e in manifest["files"] if e["needs_attention"]][0]
        self.assertIn(str(rec_dir), err)
        self.assertIn(saved_name, err)
        self.assertEqual((rec_dir / saved_name).read_bytes(), marker)
        self.assertEqual(json.loads(self.read(sub_state / "config/dot_agent_plugin.json"))["harness"], "claude_code")

        # Sync succeeds but config save fails -> 500 returns exact DotPluginConsistencyError message.
        real_write_json = plugin.atomic_write_json

        def fail_plugin_cfg_save(path, *args, **kwargs):
            if Path(path) == plugin._config_path(sub_state):
                raise OSError(_errno.EIO, "config write io error")
            return real_write_json(path, *args, **kwargs)

        with patch.object(plugin, "atomic_write_json", side_effect=fail_plugin_cfg_save):
            resp2 = client.post(
                "/api/studio/dot-plugin",
                json={"harness": "codex", "action": "sync_kit"},
                headers=headers,
            )
        self.assertEqual(resp2.status_code, 500, resp2.text)
        err2 = resp2.json()["error"]
        self.assertTrue(err2.startswith("工具包已同步，但保存插件设置失败，请重试。原守则已备份到："), err2)
        self.assertIn(str(sub_state / "dot-kit-backups"), err2)

    def test_r8_kit_recovery_persistence_lifecycle_and_status_endpoint(self):
        import errno as _errno

        sub_state = self.home / "r8-kit-recovery-ep"
        sub_state.mkdir(parents=True, exist_ok=True)
        self.state = sub_state
        client, _, headers = self._make_app(port=18987, public_url="https://public-node.srv.us")

        # Initial GET -> kit_recovery is None.
        st0 = client.get("/api/studio/dot-plugin", headers=headers)
        self.assertEqual(st0.status_code, 200, st0.text)
        self.assertIsNone(st0.json()["kit_recovery"])

        # Sync once to establish managed kit.
        init_r = client.post(
            "/api/studio/dot-plugin",
            json={"harness": "claude_code", "action": "sync_kit"},
            headers=headers,
        )
        self.assertEqual(init_r.status_code, 200, init_r.text)
        self.assertIsNone(init_r.json()["kit_recovery"])

        # Trigger DotKitRecoveryError -> persists dot-kit-recovery-pending.json (0600).
        marker = b"#!/bin/bash\n# recovery pending draft\n"
        real_replace = os.replace
        real_link = os.link

        def edit_onmac(src, dst):
            s, d = Path(src), Path(dst)
            if s == sub_state / "onmac" and d.name.startswith("onmac.old."):
                s.write_bytes(marker)
            return real_replace(src, dst)

        def fail_putback(src, dst):
            s, d = Path(src), Path(dst)
            if d == sub_state / "onmac" and s.name.startswith("onmac.old."):
                raise OSError(_errno.EIO, "put-back failed")
            return real_link(src, dst)

        with patch("os.replace", side_effect=edit_onmac), patch("os.link", side_effect=fail_putback):
            err_r = client.post(
                "/api/studio/dot-plugin",
                json={"harness": "codex", "action": "sync_kit"},
                headers=headers,
            )
        self.assertEqual(err_r.status_code, 500, err_r.text)
        err_msg = err_r.json()["error"]

        pending_path = sub_state / "dot-kit-recovery-pending.json"
        self.assertTrue(pending_path.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(pending_path.stat().st_mode), 0o600)
        pending_raw = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertIn("created_at", pending_raw)
        self.assertEqual(pending_raw["message"], err_msg)

        # GET /api/studio/dot-plugin returns kit_recovery with exact 4 keys.
        st1 = client.get("/api/studio/dot-plugin", headers=headers)
        self.assertEqual(st1.status_code, 200, st1.text)
        rec = st1.json()["kit_recovery"]
        self.assertIsNotNone(rec)
        self.assertEqual(set(rec.keys()), {"dir", "saved_files", "check_in_place", "message"})
        self.assertEqual(rec["message"], err_msg)
        self.assertTrue(any(f.startswith("onmac.old.") for f in rec["saved_files"]))
        self.assertEqual(rec["check_in_place"], [])

        # Skipped sync (unmanaged) must NOT clear kit_recovery.
        sw_skip = client.post("/api/studio/dot-plugin", json={"harness": "codex"}, headers=headers)
        self.assertEqual(sw_skip.status_code, 200, sw_skip.text)
        self.assertEqual(sw_skip.json()["kit_recovery"], rec)
        self.assertTrue(pending_path.is_file())

        # Successful manual sync clears dot-kit-recovery-pending.json -> kit_recovery becomes None.
        ok_r = client.post(
            "/api/studio/dot-plugin",
            json={"harness": "codex", "action": "sync_kit"},
            headers=headers,
        )
        self.assertEqual(ok_r.status_code, 200, ok_r.text)
        self.assertIsNone(ok_r.json()["kit_recovery"])
        self.assertFalse(pending_path.exists())

        # Corrupt / malformed pending file -> kit_recovery returns None without breaking status.
        for bad_content in ("{bad json", "[]", json.dumps({"dir": "", "saved_files": [], "check_in_place": [], "message": "x"})):
            pending_path.write_text(bad_content, encoding="utf-8")
            st_bad = client.get("/api/studio/dot-plugin", headers=headers)
            self.assertEqual(st_bad.status_code, 200, st_bad.text)
            self.assertIsNone(st_bad.json()["kit_recovery"])
            self.assertEqual(st_bad.json()["harness"], "codex")
        pending_path.unlink(missing_ok=True)

        # Failed write of pending file only logs warning and does NOT mask DotKitRecoveryError.
        real_write_json = plugin.atomic_write_json

        def fail_pending_write(path, *args, **kwargs):
            if Path(path) == pending_path:
                raise OSError(_errno.EIO, "pending write failed")
            return real_write_json(path, *args, **kwargs)

        with (patch("os.replace", side_effect=edit_onmac),
              patch("os.link", side_effect=fail_putback),
              patch.object(plugin, "atomic_write_json", side_effect=fail_pending_write),
              self.assertLogs(plugin._LOGGER, level="WARNING")):
            err_r2 = client.post(
                "/api/studio/dot-plugin",
                json={"harness": "claude_code", "action": "sync_kit"},
                headers=headers,
            )
        self.assertEqual(err_r2.status_code, 500, err_r2.text)
        self.assertIn("已保存在：", err_r2.json()["error"])


class BundledDotCtlAndDeployPromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_bundled_dotctl_relay_templates_and_browser_adapters_sanitized(self):
        import py_compile
        import subprocess
        import sys

        dotctl_path = plugin._BUNDLE / "dotctl.py"
        relay_claude = (plugin._BUNDLE / "RELAY-CLAUDE.md").read_text(encoding="utf-8")
        relay_codex = (plugin._BUNDLE / "RELAY-CODEX.md").read_text(encoding="utf-8")
        adapters = (plugin._BUNDLE / "BROWSER-ADAPTERS.md").read_text(encoding="utf-8")
        dotctl_text = dotctl_path.read_text(encoding="utf-8")

        self.assertTrue(os.access(dotctl_path, os.X_OK))
        py_compile.compile(str(dotctl_path), doraise=True)

        proc = subprocess.run(
            [sys.executable, str(dotctl_path), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for flag in ("--profile", "--port", "--account", "--studio-url"):
            self.assertIn(flag, proc.stdout)
        for token in ("DotWeb2PC", "DOTWEB2PC_STUDIO_URL", "account-pool", "code_checks", "KD-", "retry"):
            self.assertIn(token, dotctl_text)

        self.assertIn("model: inherit", relay_claude)
        self.assertIn("effort: medium", relay_claude)
        self.assertIn("DotWeb2PC", relay_claude)

        self.assertIn("AGENTS.md", relay_codex)
        self.assertIn("gpt-6.2-sol", relay_codex)
        self.assertIn("DotWeb2PC", relay_codex)

        for token in (
            "WebDriver BiDi",
            "user.js",
            "CDP",
            "safaridriver",
            "manifest.json",
            "content.js",
            "ping",
            "read_state",
            "send_message",
        ):
            self.assertIn(token, adapters)

        forbidden = (
            "example_private_user",
            "/home/example_private_user",
            "/mnt/private_share",
            "ExampleOwner",
            "private-host.example",
            "private-demo-proj",
            "private-demo-skill",
            "private-internal-api",
        )
        for label, body in (
            ("dotctl.py", dotctl_text),
            ("RELAY-CLAUDE.md", relay_claude),
            ("RELAY-CODEX.md", relay_codex),
            ("BROWSER-ADAPTERS.md", adapters),
        ):
            for bad in forbidden:
                self.assertNotIn(bad, body, f"Found forbidden token {bad!r} in {label}")

    def test_build_agent_deploy_prompt_validation_and_matrix(self):
        for bad_harness in ("cursor", "", None, 1):
            with self.assertRaises(ValueError):
                plugin.build_agent_deploy_prompt(harness=bad_harness)
        for bad_browser in ("opera", "", None, 123):
            with self.assertRaises(ValueError):
                plugin.build_agent_deploy_prompt(browser=bad_browser)

        claude_ff = plugin.build_agent_deploy_prompt(
            harness="claude_code",
            browser="firefox",
            has_vps=True,
            vps_host="vps.example.com",
            has_domain=True,
            domain="mcp.example.com",
            mcp_url="https://mcp.example.com/mcp",
            workspace_dir="/workspace/demo",
            tool_prefix="pc",
        )
        self.assertTrue(claude_ff["ok"])
        self.assertEqual(claude_ff["relay_template"], "RELAY-CLAUDE.md")
        self.assertEqual(claude_ff["relay_model"], "claude-opus-5-5")
        for token in (
            "Claude Code",
            "Firefox",
            "WebDriver BiDi",
            "user.js",
            "RELAY-CLAUDE.md",
            ".claude/agents/dot-astra.md",
            "claude-opus-5-5",
            "https://mcp.example.com/mcp",
            "开箱即用连接指令",
            "ChatGPT Dot",
            "dotctl.py launch",
            "dotctl.py status",
            "pc_get_status",
        ):
            self.assertIn(token, claude_ff["prompt"])

        codex_chrome = plugin.build_agent_deploy_prompt(
            harness="codex",
            browser="chrome",
            private_entry=True,
            readonly=True,
            use_pat=True,
        )
        self.assertEqual(codex_chrome["relay_template"], "RELAY-CODEX.md")
        self.assertEqual(codex_chrome["relay_model"], "gpt-6.2-sol")
        for token in (
            "Codex",
            "Google Chrome",
            "CDP",
            "RELAY-CODEX.md",
            "AGENTS.md",
            "gpt-6.2-sol",
            "私密路径",
            "只读端点",
            "PAT",
            "开箱即用连接指令",
        ):
            self.assertIn(token, codex_chrome["prompt"])

        self.assertIn("onwin", claude_ff["prompt"])
        self.assertNotIn("DOTWEB2PC_STUDIO_URL", claude_ff["prompt"])

        for bad_pool in (-1, 11, "3", True):
            with self.assertRaises(ValueError):
                plugin.build_agent_deploy_prompt(pool_accounts=bad_pool)

        pooled = plugin.build_agent_deploy_prompt(
            harness="claude_code",
            browser="firefox",
            pool_accounts=3,
            studio_port=18096,
        )
        self.assertEqual(pooled["pool_accounts"], 3)
        for token in (
            "DOTWEB2PC_STUDIO_URL=http://127.0.0.1:18096",
            "每个号都要",
            "授权",
            "/api/studio/dot-pool/accounts",
            "dotctl.py --account",
            "自动切号",
            "onwin",
        ):
            self.assertIn(token, pooled["prompt"])
        self.assertNotIn("cmcp_", pooled["prompt"])

        codex_safari = plugin.build_agent_deploy_prompt(
            harness="codex",
            browser="safari",
            relay_model="gpt-6.2-sol",
            relay_effort="medium",
        )
        for token in (
            "Safari",
            "AppleScript",
            "允许来自 Apple 事件的 JavaScript",
            "Safari 描述文件",
            "DOTBOT_SAFARI_SSH",
            "Firefox",
            "Chrome",
            "开箱即用连接指令",
        ):
            self.assertIn(token, codex_safari["prompt"])

    def test_recovery_error_distinguishes_disk_io_from_concurrent_edit(self):
        import errno as _errno

        io_err = plugin.DotKitRecoveryError(
            self.state / "dot-kit-backups" / "io-dir",
            ["onmac.old.1"],
            check_in_place=["ASTRA-GUIDE.md"],
            reason="io_error",
        )
        self.assertTrue(str(io_err).startswith("同步时磁盘读写或权限出错，部分内容未能放回原位"))
        self.assertNotIn("守则文件被同时修改", str(io_err))
        self.assertIn(str(self.state / "dot-kit-backups" / "io-dir"), str(io_err))
        self.assertIn("onmac.old.1", str(io_err))
        self.assertIn("ASTRA-GUIDE.md", str(io_err))

        changed_err = plugin.DotKitRecoveryError(
            self.state / "dot-kit-backups" / "changed-dir",
            ["onmac.old.1"],
            reason="changed",
        )
        self.assertTrue(str(changed_err).startswith("同步时守则文件被同时修改，部分内容未能放回原位"))

        # Simulate a pure disk I/O error during sync + failed rollback putback (no external modification).
        plugin.sync_bundled_kit(self.state, harness="claude_code")
        real_replace = os.replace
        real_link = os.link
        replace_calls = 0

        def fail_second_replace(src, dst):
            nonlocal replace_calls
            if Path(dst).parent == self.state and Path(dst).name in plugin._FILES:
                replace_calls += 1
                if replace_calls == 2:
                    raise OSError(_errno.EIO, "disk I/O error")
            return real_replace(src, dst)

        def fail_putback(src, dst):
            if Path(dst).parent == self.state and Path(dst).name in plugin._FILES:
                raise OSError(_errno.EIO, "putback I/O error")
            return real_link(src, dst)

        with (patch("os.replace", side_effect=fail_second_replace),
              patch("os.link", side_effect=fail_putback)):
            with self.assertRaises(plugin.DotKitRecoveryError) as ctx:
                plugin.sync_bundled_kit(self.state, harness="codex", backup_unmanaged=True)

        msg = str(ctx.exception)
        self.assertTrue(msg.startswith("同步时磁盘读写或权限出错，部分内容未能放回原位"), msg)
        self.assertNotIn("守则文件被同时修改", msg)
        self.assertEqual(ctx.exception.reason, "io_error")
        self.assertIn(str(ctx.exception.recovery_dir), msg)
        self.assertTrue(ctx.exception.saved_files)

    def test_compose_with_local_overlay_idempotent_strip_and_headings(self):
        base = "# 模板标题\n\n母本正文。\n"
        local = "- 宿主：macOS\n- 工具链：onmac"

        merged = plugin.compose_with_local_overlay(base, local)
        self.assertIn(plugin.LOCAL_OVERLAY_START, merged)
        self.assertIn(plugin.LOCAL_OVERLAY_END, merged)
        self.assertIn("## 个人版工作守则（本机环境与个人配置）", merged)
        self.assertIn(local, merged)
        self.assertTrue(merged.endswith("\n"))

        # Idempotent on repeated compose with same local overlay.
        merged_again = plugin.compose_with_local_overlay(merged, local)
        self.assertEqual(merged_again, merged)
        self.assertEqual(merged_again.count(plugin.LOCAL_OVERLAY_START), 1)
        self.assertEqual(merged_again.count(plugin.LOCAL_OVERLAY_END), 1)

        # Updating local overlay replaces the old block cleanly.
        updated = plugin.compose_with_local_overlay(merged, "- 新配置：WSL2")
        self.assertNotIn("宿主：macOS", updated)
        self.assertIn("- 新配置：WSL2", updated)
        self.assertEqual(updated.count(plugin.LOCAL_OVERLAY_START), 1)

        # Empty or whitespace-only overlay strips any existing block and ends with newline.
        for empty in ("", "   \n\t\n"):
            stripped = plugin.compose_with_local_overlay(merged, empty)
            self.assertEqual(stripped, "# 模板标题\n\n母本正文。\n")
            self.assertNotIn(plugin.LOCAL_OVERLAY_START, stripped)

        # Local text already starting with a Markdown heading does not duplicate default heading.
        headed_local = "## 本机环境\n\n- Python: /usr/bin/python3"
        merged_headed = plugin.compose_with_local_overlay(base, headed_local)
        self.assertIn("## 本机环境\n\n- Python: /usr/bin/python3", merged_headed)
        self.assertNotIn("## 个人版工作守则（本机环境与个人配置）", merged_headed)

        # Custom heading is used when local text has no leading Markdown heading.
        merged_custom = plugin.compose_with_local_overlay(base, "- 规则 A", heading="### 自定义本机说明")
        self.assertIn("### 自定义本机说明\n\n- 规则 A", merged_custom)
        self.assertNotIn("## 本机环境与个人配置", merged_custom)

    def test_sync_relay_with_local_overlay_preserves_frontmatter_and_local_overlay(self):
        tpl = self.root / "RELAY-CLAUDE.md"
        target = self.root / "agents" / "dot-astra.md"
        overlay = self.state / plugin.RELAY_LOCAL_FILENAME

        tpl.write_text(
            "---\nname: dot-astra\nmodel: inherit\neffort: medium\ncolor: purple\n---\n\n母本内容 v1\n",
            encoding="utf-8",
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "---\nname: dot-astra\nmodel: claude-opus-5-5\neffort: high\n---\n\n旧内容\n",
            encoding="utf-8",
        )
        overlay.write_text("- MCP 插件名：@MyDotPlugin\n- 工作区：/workspace/app\n", encoding="utf-8")

        res1 = plugin.sync_relay_with_local_overlay(tpl, target, overlay)
        self.assertTrue(res1["ok"])
        self.assertTrue(res1["overlay_applied"])
        self.assertEqual(res1["preserved_frontmatter"], {"model": "claude-opus-5-5", "effort": "high"})
        text1 = target.read_text(encoding="utf-8")
        self.assertIn("model: claude-opus-5-5", text1)
        self.assertIn("effort: high", text1)
        self.assertIn("color: purple", text1)
        self.assertIn("母本内容 v1", text1)
        self.assertIn("@MyDotPlugin", text1)
        self.assertEqual(text1.count(plugin.LOCAL_OVERLAY_START), 1)

        # Updating template to v2 and re-syncing preserves both frontmatter model/effort and local overlay.
        tpl.write_text(
            "---\nname: dot-astra\nmodel: claude-sonnet-5-5\neffort: low\ncolor: purple\n---\n\n母本内容 v2\n",
            encoding="utf-8",
        )
        res2 = plugin.sync_relay_with_local_overlay(tpl, target, overlay)
        self.assertTrue(res2["ok"])
        text2 = target.read_text(encoding="utf-8")
        self.assertIn("model: claude-opus-5-5", text2)
        self.assertIn("effort: high", text2)
        self.assertIn("母本内容 v2", text2)
        self.assertNotIn("母本内容 v1", text2)
        self.assertIn("@MyDotPlugin", text2)
        self.assertEqual(text2.count(plugin.LOCAL_OVERLAY_START), 1)

        # preserve_frontmatter_model=False adopts template model/effort while keeping local overlay.
        res3 = plugin.sync_relay_with_local_overlay(tpl, target, overlay, preserve_frontmatter_model=False)
        self.assertEqual(res3["preserved_frontmatter"], {})
        text3 = target.read_text(encoding="utf-8")
        self.assertIn("model: claude-sonnet-5-5", text3)
        self.assertIn("effort: low", text3)
        self.assertIn("@MyDotPlugin", text3)

        # Plain Markdown template (Codex style, no frontmatter) merges overlay cleanly.
        codex_tpl = self.root / "RELAY-CODEX.md"
        codex_target = self.root / "AGENTS.md"
        codex_tpl.write_text("# Codex Relay\n\nBody\n", encoding="utf-8")
        res_codex = plugin.sync_relay_with_local_overlay(codex_tpl, codex_target, overlay)
        self.assertTrue(res_codex["overlay_applied"])
        self.assertEqual(res_codex["preserved_frontmatter"], {})
        codex_text = codex_target.read_text(encoding="utf-8")
        self.assertIn("# Codex Relay", codex_text)
        self.assertIn("@MyDotPlugin", codex_text)

    def test_sync_bundled_kit_never_overwrites_local_overlay_files(self):
        guide_local = self.state / plugin.ASTRA_GUIDE_LOCAL_FILENAME
        relay_local = self.state / plugin.RELAY_LOCAL_FILENAME
        guide_local_text = "## 本机工作守则补充\n\n- 仅使用虚拟环境中的 pytest\n"
        relay_local_text = "## 本机传话配置\n\n- 默认账号槽位：main\n"
        guide_local.write_text(guide_local_text, encoding="utf-8")
        relay_local.write_text(relay_local_text, encoding="utf-8")

        res_claude = plugin.sync_bundled_kit(self.state, harness="claude_code")
        self.assertTrue(res_claude["ok"])
        self.assertNotIn(plugin.ASTRA_GUIDE_LOCAL_FILENAME, res_claude["files"])
        self.assertNotIn(plugin.RELAY_LOCAL_FILENAME, res_claude["files"])
        self.assertEqual(guide_local.read_text(encoding="utf-8"), guide_local_text)
        self.assertEqual(relay_local.read_text(encoding="utf-8"), relay_local_text)
        self.assertTrue(plugin.get_dot_agent_plugin_status(self.state)["kit_managed"])

        # Re-syncing to codex with backup_unmanaged also preserves both local files untouched.
        res_codex = plugin.sync_bundled_kit(self.state, harness="codex", backup_unmanaged=True)
        self.assertTrue(res_codex["ok"])
        self.assertEqual(guide_local.read_text(encoding="utf-8"), guide_local_text)
        self.assertEqual(relay_local.read_text(encoding="utf-8"), relay_local_text)

    def test_build_agent_deploy_prompt_includes_local_overlay_and_diy_step(self):
        for harness in ("claude_code", "codex"):
            with self.subTest(harness=harness):
                res = plugin.build_agent_deploy_prompt(harness=harness, browser="firefox", kit_dir="~/.cosmos-mcp")
                prompt = res["prompt"]
                for token in (
                    "个人版工作守则",
                    "项目版工作守则",
                    "本机环境 DIY 补齐",
                    "ASTRA-GUIDE.local.md",
                    "RELAY-LOCAL.md",
                    # Claude Code merges RELAY-LOCAL into the agent file; the
                    # Codex skill reads RELAY-LOCAL.md on its own.
                    "<!-- LOCAL-OVERLAY-START -->" if harness == "claude_code" else "不要合并进 `RELAY-CODEX.md`",
                    "虚拟机 / WSL",
                    "共享目录映射",
                    "@DotWeb2PC",
                    "onmac",
                    "onwin",
                    "Playwright",
                    "项目级验证命令",
                    "不会被覆盖",
                    "自动合并生效",
                ):
                    self.assertIn(token, prompt)


if __name__ == "__main__":
    unittest.main()
