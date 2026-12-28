"""「同步插件」 refreshes the relay / skill copies the deploy prompt installed.

Everything runs in a throwaway HOME; nothing touches the real ~/.claude or ~/.codex.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cosmos_mcp.core import claude_models as models, dot_agent_plugin as plugin

BUNDLE = plugin._BUNDLE
START, END = plugin.LOCAL_OVERLAY_START, plugin.LOCAL_OVERLAY_END
USER_FRONTMATTER = (
    "---\n"
    "name: dot-astra\n"
    "description: my own wording of when to use Dot\n"
    "tools: Bash, Read, Grep, Glob\n"
    "model: claude-sonnet-5-5\n"
    "effort: xhigh\n"
    "color: green\n"
    "---\n"
)


def template_body(name: str) -> str:
    text = (BUNDLE / name).read_text(encoding="utf-8")
    return plugin._split_yaml_frontmatter(text)[3]


def old_body(name: str) -> str:
    """A stand-in for an earlier release: the current body minus its last section."""
    body = template_body(name)
    return body[: body.rstrip().rfind("\n## ")] + "\n"


def block(text: str) -> str:
    return f"{START}\n{text}\n{END}"


class InstalledCopiesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / ".cosmos-mcp"
        env = patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.home / "local"),
            "COSMOS_MCP_STATE_DIR": str(self.state),
            "COSMOS_MCP_LOCK_DIR": str(self.home / "locks"),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CODEX_HOME", None)
        self.assertEqual(Path.home(), self.home)
        legacy = {
            name: frozenset({*digests, plugin._installed_body_digest(old_body(name))})
            for name, digests in plugin._LEGACY_INSTALLED_BODY_SHA256.items()
        }
        legacy_patch = patch.object(plugin, "_LEGACY_INSTALLED_BODY_SHA256", legacy)
        legacy_patch.start()
        self.addCleanup(legacy_patch.stop)

    @staticmethod
    def write(path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    @staticmethod
    def read(path: Path) -> str:
        return path.read_bytes().decode("utf-8")

    def project(self, name: str, *, claude: bool = True, codex: bool = False) -> Path:
        root = self.home / "work" / name
        root.mkdir(parents=True, exist_ok=True)
        if claude:
            claude_json = self.home / ".claude.json"
            data = json.loads(self.read(claude_json)) if claude_json.exists() else {"projects": {}}
            data["projects"][str(root)] = {"allowedTools": []}
            self.write(claude_json, json.dumps(data))
        if codex:
            config = self.home / ".codex/config.toml"
            previous = self.read(config) if config.exists() else ""
            self.write(config, previous + f'[projects."{root}"]\ntrust_level = "trusted"\n')
        return root

    def test_discovery_covers_user_project_and_plugin_copies_only_named_dot_astra(self):
        user_relay = self.write(self.home / ".claude/agents/dot-astra.md", USER_FRONTMATTER + old_body("RELAY-CLAUDE.md"))
        proj = self.project("alpha", codex=True)
        proj_relay = self.write(proj / ".claude/agents/dot-astra.md", USER_FRONTMATTER + old_body("RELAY-CLAUDE.md"))
        user_skill = self.write(self.home / ".claude/skills/dot-astra/SKILL.md", "---\nname: dot-astra\n---\n" + old_body("SKILL-CLAUDE.md"))
        codex_skill = self.write(self.home / ".codex/skills/dot-astra/SKILL.md", "---\nname: dot-astra\n---\n" + old_body("SKILL-CODEX.md"))
        proj_codex_skill = self.write(proj / ".agents/skills/dot-astra/SKILL.md", "---\nname: dot-astra\n---\n" + old_body("SKILL-CODEX.md"))
        # Same file name, someone else's agent: never touched or reported.
        self.write(self.project("beta") / ".claude/agents/dot-astra.md", "---\nname: something-else\n---\nmine\n")

        found = {(t, p) for t, p in plugin._installed_copy_candidates()}
        self.assertTrue({("RELAY-CLAUDE.md", user_relay), ("RELAY-CLAUDE.md", proj_relay),
                         ("SKILL-CLAUDE.md", user_skill), ("SKILL-CODEX.md", codex_skill),
                         ("SKILL-CODEX.md", proj_codex_skill)} <= found)
        status = plugin.get_installed_copies_status(self.state)
        self.assertEqual(len(status["outdated"]), 5)
        self.assertEqual(status["customized"], [])
        self.assertTrue(all(p.startswith("~/") for p in status["outdated"]))

    def test_sync_keeps_frontmatter_and_personal_block_and_backs_up(self):
        self.write(self.state / plugin.RELAY_LOCAL_FILENAME, "## 本机\n\n- 工作区：/data/work\n")
        relay = self.write(
            self.home / ".claude/agents/dot-astra.md",
            USER_FRONTMATTER + old_body("RELAY-CLAUDE.md") + "\n" + block("## 本机\n\n- 工作区：/old/path") + "\n",
        )
        skill_text = "---\nname: dot-astra\ndescription: 我自己写的触发说明\n---\n" + old_body("SKILL-CLAUDE.md")
        skill = self.write(self.home / ".claude/skills/dot-astra/SKILL.md", skill_text)
        hand_edited = self.write(
            self.project("gamma") / ".claude/agents/dot-astra.md",
            USER_FRONTMATTER + template_body("RELAY-CLAUDE.md") + "\nMy own extra rule.\n",
        )
        before = {p: p.read_bytes() for p in (relay, skill, hand_edited)}

        result = plugin.sync_installed_copies(self.state)

        self.assertEqual(sorted(result["updated"]), ["~/.claude/agents/dot-astra.md", "~/.claude/skills/dot-astra/SKILL.md"])
        self.assertEqual(result["customized"], ["~/work/gamma/.claude/agents/dot-astra.md"])
        self.assertEqual(hand_edited.read_bytes(), before[hand_edited])
        new_relay = self.read(relay)
        self.assertTrue(new_relay.startswith(USER_FRONTMATTER), "frontmatter (model/effort/description) must stay byte for byte")
        self.assertIn(template_body("RELAY-CLAUDE.md").strip(), new_relay)
        # The copy keeps its own block; RELAY-LOCAL.md is never pulled in by a sync.
        self.assertIn("/old/path", new_relay)
        self.assertNotIn("/data/work", new_relay)
        self.assertEqual(new_relay.splitlines().count(START), 1)
        self.assertEqual(plugin._extract_frontmatter_model_effort(new_relay),
                         {"model": "model: claude-sonnet-5-5", "effort": "effort: xhigh"})
        new_skill = self.read(skill)
        self.assertTrue(new_skill.startswith("---\nname: dot-astra\ndescription: 我自己写的触发说明\n---\n"))
        self.assertIn(template_body("SKILL-CLAUDE.md").strip(), new_skill)

        backup = Path(result["backup_dir"])
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        backed_up = {Path(target): (backup / name).read_bytes() for name, target in manifest.items()}
        self.assertEqual(backed_up, {relay: before[relay], skill: before[skill]})
        if os.name != "nt":
            self.assertEqual((backup / "manifest.json").stat().st_mode & 0o777, 0o600)

        again = plugin.sync_installed_copies(self.state)
        self.assertEqual(again["updated"], [])
        self.assertIsNone(again["backup_dir"])
        self.assertEqual(again["current"], 2)

    def test_without_relay_local_each_copy_keeps_its_own_block(self):
        relay = self.write(
            self.home / ".claude/agents/dot-astra.md",
            USER_FRONTMATTER + old_body("RELAY-CLAUDE.md") + "\n" + block("- 插件名：@MyDot") + "\n",
        )
        plugin.sync_installed_copies(self.state)
        text = self.read(relay)
        self.assertIn("- 插件名：@MyDot", text)
        self.assertTrue(text.rstrip().endswith(END))
        self.assertFalse((self.state / plugin.RELAY_LOCAL_FILENAME).exists())

    def test_copy_without_block_never_gains_personal_notes(self):
        self.write(self.state / plugin.RELAY_LOCAL_FILENAME, "- 工作区：/private/path\n")
        relay = self.write(self.project("team") / ".claude/agents/dot-astra.md",
                           USER_FRONTMATTER + old_body("RELAY-CLAUDE.md"))
        result = plugin.sync_installed_copies(self.state)
        self.assertEqual(result["updated"], ["~/work/team/.claude/agents/dot-astra.md"])
        text = self.read(relay)
        self.assertNotIn("/private/path", text)
        self.assertNotIn(START, text.splitlines())

    def test_crlf_copy_with_block_updates_and_two_blocks_are_left_alone(self):
        crlf = self.write(
            self.home / ".claude/agents/dot-astra.md",
            (USER_FRONTMATTER + old_body("RELAY-CLAUDE.md") + "\n" + block("- 盘符：D:\\work") + "\n").replace("\n", "\r\n"),
        )
        two = self.write(
            self.project("eps") / ".claude/agents/dot-astra.md",
            USER_FRONTMATTER + old_body("RELAY-CLAUDE.md") + "\n" + block("a") + "\n\n" + block("b") + "\n",
        )
        two_before = two.read_bytes()
        result = plugin.sync_installed_copies(self.state)
        self.assertEqual(result["updated"], ["~/.claude/agents/dot-astra.md"])
        self.assertEqual(result["customized"], ["~/work/eps/.claude/agents/dot-astra.md"])
        self.assertEqual(two.read_bytes(), two_before)
        text = self.read(crlf)
        self.assertTrue(text.startswith(USER_FRONTMATTER.replace("\n", "\r\n")))
        self.assertIn("- 盘符：D:\\work", text)
        self.assertIn(template_body("RELAY-CLAUDE.md").strip(), text)
        self.assertEqual(plugin.sync_installed_copies(self.state)["updated"], [])

    def test_current_copy_is_left_byte_identical(self):
        text = USER_FRONTMATTER + plugin.compose_with_local_overlay(template_body("RELAY-CLAUDE.md"), "")
        relay = self.write(self.home / ".claude/agents/dot-astra.md", text)
        result = plugin.sync_installed_copies(self.state)
        self.assertEqual(result["updated"], [])
        self.assertEqual(result["current"], 1)
        self.assertEqual(self.read(relay), text)

    def test_manual_sync_kit_also_refreshes_installed_copies(self):
        relay = self.write(self.home / ".claude/agents/dot-astra.md", USER_FRONTMATTER + old_body("RELAY-CLAUDE.md"))
        status = plugin.get_dot_agent_plugin_status(self.state)
        self.assertEqual(status["installed_copies"]["outdated"], ["~/.claude/agents/dot-astra.md"])

        status = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit"})

        self.assertEqual(status["installed_sync"]["updated"], ["~/.claude/agents/dot-astra.md"])
        self.assertEqual(status["installed_copies"]["outdated"], [])
        self.assertTrue(self.read(relay).startswith(USER_FRONTMATTER))
        # Switching harness alone (auto sync) never rewrites installed copies.
        self.write(relay, USER_FRONTMATTER + old_body("RELAY-CLAUDE.md"))
        status = plugin.update_dot_agent_plugin_config(self.state, {"harness": "codex"})
        self.assertNotIn("installed_sync", status)
        self.assertIn(old_body("RELAY-CLAUDE.md"), self.read(relay))

    def test_codex_kit_relay_with_merged_block_is_managed_and_block_is_kept(self):
        plugin.update_dot_agent_plugin_config(self.state, {"harness": "codex", "action": "sync_kit"})
        kit_relay = self.state / "RELAY-CODEX.md"
        bundled = (BUNDLE / "RELAY-CODEX.md").read_text(encoding="utf-8")
        # What the old deploy prompt told Codex agents to do.
        self.write(kit_relay, plugin.compose_with_local_overlay(bundled, "## 本机\n\n- 宿主：macOS"))
        self.assertTrue(plugin._is_kit_managed(self.state))
        self.assertTrue(plugin._is_kit_needs_update(self.state))

        status = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit"})

        self.assertEqual(self.read(kit_relay), bundled)
        local = self.state / plugin.RELAY_LOCAL_FILENAME
        self.assertIn("- 宿主：macOS", self.read(local))
        self.assertEqual(status["sync"]["relay_local_created"], str(local))
        self.assertFalse(status["kit_needs_update"])

        # An existing RELAY-LOCAL.md is the user's and is never rewritten; a
        # different block in the relay file is kept in a backup and reported.
        self.write(local, "mine\n")
        old_kit = plugin.compose_with_local_overlay(bundled, "other")
        self.write(kit_relay, old_kit)
        status = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit"})
        self.assertEqual(self.read(local), "mine\n")
        self.assertEqual(self.read(kit_relay), bundled)
        backup = Path(status["sync"]["relay_block_backup"])
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        (name, target), = manifest.items()
        self.assertEqual(Path(target), kit_relay)
        self.assertEqual((backup / name).read_text(encoding="utf-8"), old_kit)

        # Same content as RELAY-LOCAL.md (the normal Codex deploy): no backup needed.
        self.write(kit_relay, plugin.compose_with_local_overlay(bundled, "mine"))
        status = plugin.update_dot_agent_plugin_config(self.state, {"action": "sync_kit"})
        self.assertNotIn("relay_block_backup", status["sync"])
        self.assertEqual(self.read(kit_relay), bundled)

    def test_harness_switch_keeps_block_merged_into_the_other_relay_file(self):
        plugin.update_dot_agent_plugin_config(self.state, {"harness": "codex", "action": "sync_kit"})
        kit_relay = self.state / "RELAY-CODEX.md"
        bundled = (BUNDLE / "RELAY-CODEX.md").read_text(encoding="utf-8")
        self.write(kit_relay, plugin.compose_with_local_overlay(bundled, "- 宿主：Windows").replace("\n", "\r\n"))
        status = plugin.update_dot_agent_plugin_config(self.state, {"harness": "claude_code"})
        self.assertEqual(status["harness"], "claude_code")
        self.assertIn("- 宿主：Windows", self.read(self.state / plugin.RELAY_LOCAL_FILENAME))
        self.assertEqual(self.read(kit_relay), bundled)

    def test_studio_relay_model_save_reaches_plain_installs(self):
        relay = self.write(self.home / ".claude/agents/dot-astra.md", USER_FRONTMATTER + template_body("RELAY-CLAUDE.md"))
        proj = self.project("delta")
        proj_relay = self.write(proj / ".claude/agents/dot-astra.md", USER_FRONTMATTER + template_body("RELAY-CLAUDE.md"))
        self.assertEqual(set(models.installed_relay_agent_paths()), {relay, proj_relay})

        models.set_dot_relay_config("claude-opus-5-5", "high")

        for path in (relay, proj_relay):
            text = self.read(path)
            self.assertIn("model: claude-opus-5-5\n", text)
            self.assertIn("effort: high\n", text)
            self.assertIn("description: my own wording of when to use Dot\n", text)

    def test_studio_relay_model_save_skips_foreign_and_unparsable_project_copies(self):
        relay = self.write(self.home / ".claude/agents/dot-astra.md", USER_FRONTMATTER + template_body("RELAY-CLAUDE.md"))
        foreign_text = "---\nname: something-else\nmodel: haiku\n---\nnot ours\n"
        foreign = self.write(self.project("f1") / ".claude/agents/dot-astra.md", foreign_text)
        odd_text = "---\nname: dot-astra\ntools: [Bash, Read]\nmodel: inherit\n---\nbody\n"
        odd = self.write(self.project("f2") / ".claude/agents/dot-astra.md", odd_text)
        bare = self.write(self.project("f3") / ".claude/agents/dot-astra.md", "no frontmatter at all\n")

        models.set_dot_relay_config("claude-opus-5-5", "high")

        self.assertIn("model: claude-opus-5-5\n", self.read(relay))
        self.assertEqual(self.read(foreign), foreign_text)
        self.assertEqual(self.read(bare), "no frontmatter at all\n")
        odd_now = self.read(odd)
        self.assertTrue(odd_now == odd_text or "model: claude-opus-5-5" in odd_now)

    def test_legacy_body_digests_are_earlier_releases_not_the_current_one(self):
        for name, digests in plugin._LEGACY_INSTALLED_BODY_SHA256.items():
            current = plugin._installed_body_digest((BUNDLE / name).read_text(encoding="utf-8"))
            self.assertNotIn(current, digests - {plugin._installed_body_digest(old_body(name))}, name)
            self.assertTrue(all(len(d) == 64 for d in digests))
        # Line-ending and trailing-space noise from copying does not count as an edit.
        body = template_body("SKILL-CODEX.md")
        noisy = "---\nname: dot-astra\n---\n" + body.replace("\n", "  \r\n")
        self.assertEqual(plugin._installed_body_digest(noisy),
                         hashlib.sha256(plugin._installed_body(body).encode("utf-8")).hexdigest())


class DeployPromptTest(unittest.TestCase):
    def test_api_deploy_prompt_installs_local_flaresolverr_safely(self):
        for harness in ("claude_code", "codex"):
            prompt = plugin.build_agent_deploy_prompt(harness=harness, browser="api")["prompt"]
            self.assertIn("FlareSolverr", prompt)
            self.assertIn("127.0.0.1:8191:8191", prompt)
            self.assertIn("LOG_LEVEL=warning", prompt)
            self.assertIn("flaresolverr_url", prompt)
        browser_prompt = plugin.build_agent_deploy_prompt(harness="claude_code", browser="firefox")["prompt"]
        self.assertNotIn("FlareSolverr", browser_prompt)

    def test_codex_prompt_keeps_relay_local_separate(self):
        codex = plugin.build_agent_deploy_prompt(harness="codex", browser="api")["prompt"]
        self.assertIn("不要合并进 `RELAY-CODEX.md`", codex)
        claude = plugin.build_agent_deploy_prompt(harness="claude_code", browser="api")["prompt"]
        self.assertIn(START, claude)
        for prompt in (codex, claude):
            self.assertIn("同步插件", prompt)


if __name__ == "__main__":
    unittest.main()
