"""Offline CLI and scratch lifecycle regression tests; never use the operator's HOME."""

import hashlib
import importlib.util
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

import pytest


BUNDLE = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/bundled/dot_agent"
ENTRY = BUNDLE / "dotctl.py"
TID = "TACD123"
OTHER = "TFFEEDD"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    # Import only after replacing all runtime paths. No Studio or driver contact.
    for name in list(os.environ):
        if name.startswith(("DOTBOT_", "DOTWEB2PC_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("DOTBOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DOTBOT_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("DOTBOT_WORKSPACE_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("dotctl_scratch_fixture", ENTRY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.TASKS.mkdir(parents=True)
    mod.SCRATCH_DIR.mkdir(parents=True)
    for key in ("_lookup_studio_account", "_round_session", "port_open"):
        monkeypatch.setattr(mod, key, lambda *a, **kw: pytest.fail("unexpected external operation"))
    return mod


def seed(m, tid=TID, *, when=10, closed=True, mode="brief", count=2):
    task = m.new_task("demo-x", m.DOT_ROOT, "synthetic", "test")
    task.update(tid=tid, created_at=1, updated_at=when, doc=str(m.CONTEXT_DIR / f"{tid}.md"),
                closed={"at": when, "message": ""} if closed else None,
                rounds=[dict(n=1, request="test", finished=True, status="done", count=count,
                             finished_at=2, mode=mode, driver="safari", sentinel_seen=True)])
    m.save_json(m.task_path(tid), task)
    return task


def artifact(m, tid=TID, suffix="-R1-A1"):
    p = m.SCRATCH_DIR / f"demo-x-{tid}{suffix}"
    p.mkdir()
    (p / "report.txt").write_text("abc", encoding="utf-8")
    return p


def snapshot(root):
    return {p.relative_to(root): (p.lstat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in root.rglob("*")}


def clean(m, *args):
    return m.main(["clean", *args])


@pytest.mark.parametrize("args,quiet,poll", [
    ([TID, "--max", "540"], 600, 6.0),
    (["--task", TID, "--quiet", "97", "--poll", "0.25"], 97, 0.25),
    ([TID, "--quiet", "--poll=9"], None, 9),
    (["--quiet", TID], None, 6.0),
    ([TID + "-R1", "--quiet=0"], 0, 6.0),
])
def test_wait_arguments_reach_handler(cli, monkeypatch, args, quiet, poll):
    got = []
    monkeypatch.setattr(cli, "cmd_wait", lambda *a: got.append(a) or 3)
    assert cli.main(["wait", *args]) == 3
    assert got == [(TID + ("-R1" if TID + "-R1" in args else ""), 540, quiet, poll)]


@pytest.mark.parametrize("argv", [
    "wait", f"wait {TID} --task {OTHER}", f"wait {TID} --max -1",
    f"wait {TID} --quiet -1", f"wait {TID} --poll 0", f"wait {TID} --poll inf",
    f"wait {TID} --poll nan", f"wait {TID} --poll -0.1", f"wait {TID} --unknown",
    "clean", "clean --orphans", "clean --all-closed --orphans",
    "clean --all-closed --keep-recent -1", f"clean --task {TID} --all-closed",
    f"clean --task {TID} --keep-recent 1", "clean --task T1", "clean --task Tacd123",
    f"clean --task {TID}-R1", "clean --task ../data", "clean --all",
])
def test_invalid_cli_still_exits_two(cli, argv):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv.split())
    assert exc.value.code == 2


def test_real_wait_entry_point_and_exit_codes(cli):
    task = seed(cli)
    for argv, status, rc in [
        ([TID, "--max", "540"], "done", 0),
        (["--task", TID, "--poll", "0.5", "--quiet"], "done", 0),
        ([TID, "--quiet", "600"], "abandoned", 1),
        ([TID, "--bogus"], "done", 2),
    ]:
        task["rounds"][0]["status"] = status
        cli.save_json(cli.task_path(TID), task)
        result = subprocess.run([sys.executable, "-B", str(ENTRY), "wait", *argv],
                                text=True, capture_output=True, timeout=10)
        assert result.returncode == rc, result.stderr
        if rc != 2:
            assert TID in result.stdout


@pytest.mark.parametrize("silent", [False, True])
def test_wait_poll_budget_and_still_running(cli, monkeypatch, capsys, silent):
    task = seed(cli, closed=False)
    task["rounds"][0].update(status="sending", finished=False)
    cli.save_json(cli.task_path(TID), task)
    delays = []
    monkeypatch.setattr(cli, "_round_session", lambda *a, **k: (None, {}))
    monkeypatch.setattr(cli.time, "time", lambda: 10.0 + sum(delays))
    monkeypatch.setattr(cli.time, "sleep", delays.append)
    assert cli.main(["wait", TID, "--max", "1", "--poll", "0.75"] + (["--quiet"] if silent else [])) == 3
    assert delays == [0.75, 0.25]
    output = capsys.readouterr()
    assert (TID in output.err) is not silent
    assert not cli.load_task(TID)["rounds"][0]["finished"]


@pytest.mark.parametrize("driver,budget", [("safari", 1), ("firefox", 0), ("api", 1), ("api", 0)])
def test_wait_running_without_anchor_can_resume_within_grace(cli, monkeypatch, driver, budget):
    task = seed(cli, closed=False)
    task["rounds"][0].update(driver=driver, status="running", sent_at=100, finished=False,
                             sentinel=f"DOT-DONE-{TID}-R1", sentinel_seen=False)
    cli.save_json(cli.task_path(TID), task)
    delays = []
    page = {"rows": [], "api_read_ns": 20} if driver == "api" else {"rows": []}
    monkeypatch.setattr(cli, "_round_session", lambda *a, **k: (None, page))
    monkeypatch.setattr(cli.time, "time", lambda: 101 + sum(delays))
    monkeypatch.setattr(cli.time, "sleep", delays.append)
    args = ["wait", "--task", TID, "--max", str(budget), "--poll", "0.75", "--quiet"]
    assert cli.main(args) == cli.EXIT_RUNNING
    assert delays == ([0.75, 0.25] if budget else [])
    saved = cli.load_task(TID)["rounds"][0]
    assert saved["status"] == "running" and not saved["finished"]
    # A new wait does not restart the grace interval.
    monkeypatch.setattr(cli.time, "time", lambda: 220)
    assert cli.main(args) == cli.EXIT_ERR
    assert cli.load_task(TID)["rounds"][0]["status"] == "lost"


@pytest.mark.parametrize("body,refused", [
    ("正在核对隐私政策文案", False),
    ("已派出两位评审，正在核对退款政策", False),
    ("正在核对使用条款和安全政策", False),
    ("Checking the privacy policy.", False),
    ("无法帮你执行这项请求。", True),
    ("这违反了安全政策。", True),
    ("我不能绕过安全限制。", True),
    ("I must decline this request.", True),
    ("根据安全政策，我不能执行这个请求。", True),
    ("I can't help with this request.", True),
    ("That would violate our safety policy.", True),
])
def test_wait_distinguishes_policy_progress_from_refusal(cli, monkeypatch, body, refused):
    task = seed(cli, closed=False)
    task["rounds"][0].update(status="running", finished=False, sent_at=1, last_change_at=2,
                             sentinel=f"DOT-DONE-{TID}-R1", sentinel_seen=False)
    cli.save_json(cli.task_path(TID), task)

    def page(rnd, fn, tid, n, cache):
        cache["reply"] = body
        return [dict(mid="reply", self=False, text=body, time="2")], {"typing": False}

    monkeypatch.setattr(cli, "_round_session", page)
    monkeypatch.setattr(cli.time, "time", lambda: 90)
    assert cli.cmd_wait(TID, 0, 600) == (cli.EXIT_REFUSED if refused else cli.EXIT_RUNNING)
    saved = cli.load_task(TID)["rounds"][0]
    assert saved["finished"] is refused
    assert saved["status"] == ("refused" if refused else "running")
    assert saved.get("refusal") == ("policy" if refused else None)
    assert saved["messages"][0]["text"] == body


@pytest.mark.parametrize("cmd", ["run", "retry"])
def test_shared_wait_options(cli, cmd):
    args = cli.parse_cli([cmd, *([TID] if cmd == "retry" else []),
                          "--max", "540", "--quiet", "61", "--poll", "2.5"])
    assert (args.max, args.quiet, args.poll) == (540, 61, 2.5)


@pytest.mark.parametrize("path", sorted(BUNDLE.glob("RELAY-*.md")), ids=lambda p: p.name)
def test_all_relay_examples_parse(cli, path):
    content = path.read_text(encoding="utf-8")
    examples = re.findall(r"^dotctl .+$", content, flags=re.M)
    examples += re.findall(r"\x60(dotctl [^\x60\n]+)\x60", content)
    assert len(examples) >= 25
    commands = set()
    for example in examples:
        args = shlex.split(example.split("<<")[0], comments=True)[1:]
        args = [token.replace("$tid", TID).replace("$n", "2").replace("$dir", "work")
                .replace("$slot_id", "demo").replace("$summary", "summary") for token in args]
        assert not any(x in token for token in args for x in "<>[]…"), example
        if "--help" in args:
            with pytest.raises(SystemExit) as exc:
                cli.parse_cli(args)
            assert exc.value.code == 0
        else:
            commands.add(cli.parse_cli(args).cmd)
    assert {"run", "wait", "note", "retry", "close", "clean", "status", "pool", "show"} <= commands


def test_other_command_parsers(cli):
    for example in ("send --dry-run -n 1 -f request", "read --last 2 --task TACD123",
                    "report-limit --reason manual", "pool list", "pool use slot",
                    "tasks --open --limit 4", "release --all", "show TACD123 --path",
                    "launch", "restart", "status"):
        assert cli.parse_cli(shlex.split(example)).cmd == example.split()[0]


@pytest.mark.parametrize("harness", ["CLAUDE", "CODEX"])
def test_generated_guide_includes_scratch_lifecycle_once(cli, monkeypatch, harness):
    monkeypatch.setattr(cli, "GUIDE_BUNDLED", BUNDLE / f"ASTRA-GUIDE-{harness}.md")
    monkeypatch.setattr(cli, "_detect_local_env_summary", lambda: "test environment")
    monkeypatch.setattr(cli, "skill_index", lambda *a: [])
    assert cli.publish_guide()
    generated = cli.GUIDE_PUB.read_text()
    assert generated.count("dotctl clean --all-closed --dry-run") == 1
    assert "--keep-scratch" in generated


@pytest.mark.parametrize("source", ["env", "synced", "state", "default"])
def test_brief_skill_and_memory_sources_follow_host(cli, monkeypatch, source):
    from cosmos_mcp.core import dot_agent_plugin as plugin

    home = cli.HOME
    project = home / "project"
    codex = source != "default"

    def write(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    for folder, name in [
        (home / ".claude", "claude-home"), (project / ".claude", "claude-project"),
        (home / ".codex", "codex-home"), (project / ".codex", "codex-project"),
        (project / ".agents", "agents-project"),
    ]:
        write(folder / "skills" / name / "SKILL.md", f"---\ndescription: {name}\n---\n")
    write(home / ".claude/projects" / cli.claude_slug(project) / "memory/MEMORY.md", "claude-memory")
    write(home / ".codex/memories/PROFILE.md", "codex-memory [item](item.md)")
    write(project / "AGENTS.md", "project")
    if source == "env":
        monkeypatch.setenv("DOTBOT_HARNESS", "codex")
    elif source in ("synced", "state"):
        kit = home / "standalone"
        assert plugin.sync_bundled_kit(kit, harness="codex")["ok"]
        assert plugin._kit_managed_state(kit) == (True, False)
        if source == "state":
            monkeypatch.setenv("DOTWEB2PC_STATE_DIR", str(kit))
        else:
            spec = importlib.util.spec_from_file_location("dotctl_synced_codex", kit / "dotctl.py")
            cli = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cli)
    monkeypatch.setattr(cli, "_detect_local_env_summary", lambda: "test")
    task = seed(cli, closed=False)
    task.update(workdir=str(project), summary={"at": 1, "text": "summary"})
    brief = cli.render_brief(task, task["rounds"][0], dict(i=1, code="KD-00000001"))
    host = "Codex" if codex else "Claude"
    assert f"由 {host} 这边的 dotctl" in brief
    assert f"{host} 的项目记忆索引" in brief and str(project / "AGENTS.md") in brief
    assert (str(home / ".codex/memories/item.md") in brief) is codex
    for item in ("codex-home", "codex-project", "agents-project", "codex-memory", ".codex/skills"):
        assert (item in brief) is codex
    for item in ("claude-home", "claude-project", "claude-memory", ".claude/", "Claude"):
        assert (item in brief) is not codex
    assert f"由 {host} 这边的 dotctl" in cli.render_doc(task)
    assert "1e3c577f8ac333d82e1147713f9f53f41af13794b27da5bebf9f011b45067e18" in plugin._LEGACY_BUNDLED_SHA256["dotctl.py"]


def test_pre_change_hashes_are_managed(cli):
    from cosmos_mcp.core import dot_agent_plugin as plugin

    previous = {
        "dotctl.py": "67f0d03bce147195a0c53b87e6388ac44224e13c3f92a82d47593ff59e95e527",
        "RELAY-CLAUDE.md": "e982570899b001410c52355b795af1664fff505945c31514b752f39f1a0ea5f9",
        "RELAY-CODEX.md": "64d1f4ccc17be3a58dca9392e74b616b28fd774a2638cbd44039ef7c2a222c57",
        "ASTRA-GUIDE-CODEX.md": "6a35334022917949b6d15d7f8e838900a5e0465d570fd95c67ccbb138a9fb6f6",
    }
    for name, digest in previous.items():
        assert digest in plugin._LEGACY_BUNDLED_SHA256[name]
        assert digest != hashlib.sha256((BUNDLE / name).read_bytes()).hexdigest()


@pytest.fixture
def m(cli):
    if not hasattr(os, "O_NOFOLLOW") or os.listdir not in os.supports_fd:
        pytest.skip("requires safe directory-fd operations")
    return cli


def test_stale_alias_and_running_round_cannot_be_closed(m):
    task = seed(m, closed=False)
    original = artifact(m)
    m.save_json(m.task_path(OTHER), {"alias_of": TID, "round": 1})
    with pytest.raises(SystemExit, match="original task ID"):
        m.main(["close", OTHER])
    task["rounds"].append(dict(n=2, request="pending", status="queued", finished=True))
    m.save_json(m.task_path(TID), task)
    with pytest.raises(SystemExit, match="latest round"):
        m.main(["close", TID + "-R1"])
    with pytest.raises(SystemExit, match="still running"):
        m.main(["close", TID])
    assert original.is_dir() and m.load_task(TID)["closed"] is None


def test_close_rejects_symlinked_task_before_rewriting(m):
    seed(m, closed=False)
    original = artifact(m)
    path = m.task_path(TID)
    backup = m.DOT_ROOT / "untrusted.json"
    path.rename(backup)
    path.symlink_to(backup)
    assert m.main(["close", TID]) == m.EXIT_ERR
    assert path.is_symlink() and original.is_dir()


def test_prior_closure_cleared_when_a_new_round_is_reserved(m, monkeypatch):
    task = seed(m, closed=True)
    monkeypatch.setattr(m, "publish_guide", lambda *a: False)
    monkeypatch.setattr(m, "build_message", lambda *a: "queued")
    spec = dict(request="retry", tasks=[], count=1, solo=True, inline=True,
                model="test", effort="test", mode="inline")
    task, rnd = m.start_round(task, False, spec)
    assert rnd["scratch_root"] == str(m.SCRATCH_DIR)
    assert task["closed"] is None
    assert m.load_task(TID)["closed"] is None


def test_close_cleans_only_this_task_and_preserves_data(m):
    task = seed(m, closed=False)
    seed(m, OTHER)
    a, b, other = artifact(m), artifact(m, suffix="-R1-A2"), artifact(m, OTHER)
    assert m.main(["close", TID, "-m", "finished"]) == 0
    assert not a.exists() and not b.exists() and other.is_dir()
    assert m.load_task(TID)["closed"]["message"] == "finished"
    assert Path(task["doc"]).is_file()


@pytest.mark.parametrize("checks", [{"1": True, "2": False}, {"1": True}])
def test_close_protects_missing_check_through_sweep(m, capsys, checks):
    task = seed(m, closed=False)
    task["rounds"][0]["checks"] = checks
    m.save_json(m.task_path(TID), task)
    a, b = artifact(m), artifact(m, suffix="-R1-A2")
    assert m.main(["close", TID]) == 0
    assert not a.exists() and b.is_dir()
    out = capsys.readouterr().out
    assert b.name in out and "missing check code" in out
    assert clean(m, "--all-closed", "--keep-recent", "0") == 0
    assert b.is_dir()
    with pytest.raises(SystemExit):
        m.main(["close", TID, "--force-clean", "--keep-scratch"])
    assert b.is_dir()
    assert m.main(["close", TID, "--force-clean"]) == 0
    assert not b.exists()


def test_close_missing_check_protects_shared_round_until_late_reply(m):
    task = seed(m, closed=False, mode="inline")
    task["rounds"][0]["checks"] = {"1": True, "2": False}
    m.save_json(m.task_path(TID), task)
    root = artifact(m, suffix="-R1")
    assert m.main(["close", TID]) == 0 and root.is_dir()
    with m.task_txn(TID) as task:
        task["rounds"][0]["checks"]["2"] = True
    assert clean(m, "--task", TID) == 0 and not root.exists()


def test_force_clean_does_not_override_activity(m):
    task = seed(m, closed=False)
    task["rounds"][0]["checks"] = {"1": False, "2": False}
    m.save_json(m.task_path(TID), task)
    p = artifact(m)
    m.save_json(m.DATA / "active.json", {"tasks": [{"tid": TID, "round": 1}]})
    assert m.main(["close", TID, "--force-clean"]) == 0
    assert p.is_dir()


@pytest.mark.parametrize("links", [1, 2])
def test_cleanup_rejects_duplicate_inode_and_reported_hard_link(m, monkeypatch, capsys, links):
    seed(m)
    bad, good = artifact(m), artifact(m, suffix="-R1-A2")
    (bad / "nested").mkdir()
    (bad / "nested/alias.txt").write_bytes(b"abc")
    # Model a shared filesystem which reports nlink=1 even for two names
    # of the same file. No dependence on host hard-link support.
    real_stat = os.stat
    original = (bad / "report.txt").stat()

    def stat_alias(path, *a, **kw):
        if path == "alias.txt" and kw.get("dir_fd") is not None:
            return os.stat_result((*original[:3], links, *original[4:]))
        return real_stat(path, *a, **kw)

    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {stat_alias})
    monkeypatch.setattr(os, "stat", stat_alias)
    for args in (["--dry-run"], []):
        assert clean(m, "--task", TID, *args) == 0
        out = capsys.readouterr().out
        assert bad.name in out and ("duplicate inode" if links == 1 else "hard link") in out
        assert "1 entries, 3 bytes, 1 retained" in out
        assert (bad / "report.txt").is_file() and (bad / "nested/alias.txt").is_file()
        assert good.exists() == bool(args)


def test_cleanup_retains_duplicate_inode_across_candidates(m, monkeypatch, capsys):
    seed(m, count=3)
    first = artifact(m)
    second = m.SCRATCH_DIR / f"demo-x-{TID}-R1-A2"
    (second / "nested").mkdir(parents=True)
    good = artifact(m, suffix="-R1-A3")
    source, alias = first / "report.txt", second / "nested/alias.txt"
    source.write_bytes(b"12345")
    alias.hardlink_to(source)
    original = source.stat()
    real_stat = os.stat

    # Shared mounts can report nlink=1 for both names of a real hard link.
    def stat_one_link(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if kwargs.get("dir_fd") is not None and os.path.samestat(info, original):
            return os.stat_result((*info[:3], 1, *info[4:]))
        return info

    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {stat_one_link})
    monkeypatch.setattr(os, "stat", stat_one_link)
    for args, action, label in [(["--dry-run"], "WOULD DELETE", "preview"), ([], "DELETED", "clean")]:
        assert clean(m, "--task", TID, *args) == 0
        lines = capsys.readouterr().out.splitlines()
        for path in (first, second):
            assert f"KEEP {path.name!r}: duplicate inode across candidates" in lines
        assert f"{action} {good.name} (3 bytes)" in lines
        assert f"{label}: 1 entries, 3 bytes, 2 retained" in lines
        assert source.samefile(alias) and source.read_bytes() == b"12345"
        assert good.exists() == bool(args)


def test_keep_scratch_persists_through_sweep(m):
    seed(m, closed=False)
    a = artifact(m)
    assert m.main(["close", TID, "--keep-scratch"]) == 0
    assert clean(m, "--all-closed", "--keep-recent", "0") == 0
    assert clean(m, "--task", TID) == 0
    assert a.is_dir()
    assert m.main(["close", TID]) == 0
    assert not a.exists()


@pytest.mark.parametrize("marker", ["active.json", "active-9999.json", "active-api-demo-abc.json", "busy.json"])
def test_stale_or_other_port_marker_vetoes_cleanup(m, marker):
    seed(m)
    a = artifact(m)
    record = {"tid": TID, "round": 1, "since": 0}
    m.save_json(m.DATA / marker, record if marker == "busy.json" else {"tasks": [record]})
    assert clean(m, "--task", TID) == 0
    assert a.is_dir()


@pytest.mark.parametrize("name", ["tasks.lock", "dotctl.lock", "dotctl-9340.lock", "dotctl-api-abcd.lock"])
def test_contended_lock_never_deletes(m, name):
    seed(m)
    a = artifact(m)
    with m.file_lock(m.DATA / name, 0, "contended"):
        assert clean(m, "--task", TID) == m.EXIT_BUSY
        assert a.is_dir()
    assert clean(m, "--task", TID) == m.EXIT_DONE
    assert not a.exists()


@pytest.mark.parametrize("broken", ["{", "null", '{"tasks": [] , "tasks": []}', '{"tasks": [{}]}'])
def test_invalid_active_file_stops_sweep(m, broken):
    seed(m)
    a = artifact(m)
    (m.DATA / "active-1.json").write_text(broken, encoding="utf-8")
    assert clean(m, "--all-closed", "--keep-recent", "0") == 1
    assert a.is_dir()


@pytest.mark.parametrize("status", ["running", "queued", "pending", "sending", "lost", "quiet", "incomplete", "unknown"])
def test_any_uncertain_round_vetoes_cleanup(m, status):
    task = seed(m)
    task["rounds"].append(dict(n=2, finished=True, status=status))
    m.save_json(m.task_path(TID), task)
    a = artifact(m)
    assert clean(m, "--task", TID) == 0
    assert a.is_dir()


@pytest.mark.parametrize("update", [
    {"closed": None}, {"closed": False}, {"closed": {}}, {"closed": "true"}, {"closed": 1},
    {"tid": OTHER}, {"project": "other"}, {"status": "queued"}, {"rounds": []},
    {"rounds": [{"n": 1, "finished": False, "status": "done", "count": 2}]},
    {"rounds": [{"n": 1, "finished": True, "status": "done", "count": 2, "finished_at": 999}]},
    {"rounds": [{"n": 1, "finished": True, "status": "done", "count": 2, "scratch_root": "other"}]},
])
def test_ambiguous_or_unclosed_task_preserved(m, update):
    task = seed(m)
    task.update(update)
    m.save_json(m.task_path(TID), task)
    a = artifact(m)
    assert clean(m, "--task", TID) == 0
    assert a.is_dir()


def test_legacy_task_closure_and_inline_layout(m):
    task = seed(m, mode="inline")
    task["closed"] = True
    m.save_json(m.task_path(TID), task)
    root = artifact(m, suffix="-R1")
    (root / "A1").mkdir()
    (root / "A1" / "sample").write_bytes(b"sample")
    wrong = artifact(m)
    assert clean(m, "--task", TID) == 0
    assert not root.exists() and wrong.is_dir()


@pytest.mark.parametrize("closed,status,expected", [
    (True, None, True), (False, None, False), ({"at": 5, "message": "old"}, None, True),
    (None, "closed", False), (None, "done", False), ({}, None, False),
    (True, "running", False), (1, None, False),
])
def test_closure_consistent_across_tasks_show_clean_and_close(m, capsys, closed, status, expected):
    task = seed(m, mode="inline")
    task.update(closed=closed, status=status)
    m.save_json(m.task_path(TID), task)
    assert m._is_task_closed(task) is expected
    assert m.main(["tasks"]) == 0
    assert ("已结束" in capsys.readouterr().out) is expected
    assert m.main(["tasks", "--open"]) == 0
    assert (TID not in capsys.readouterr().out) is expected
    assert m.main(["show", TID]) == 0
    assert ("## 任务结束" in capsys.readouterr().out) is expected
    root = artifact(m, suffix="-R1")
    assert clean(m, "--task", TID) == 0
    assert root.exists() is not expected
    if status != "running":
        assert m.main(["close", TID]) == 0
        assert m._is_task_closed(m.load_task(TID)) and not root.exists()


def test_unregistered_entries_and_invalid_names_are_not_removed(m):
    seed(m)
    names = ["manual-notes", "ui-review", "scratch", "demo-x-TACD123-R1-A3", "demo-x-TACD123-R2-A1",
             "demo-x-tacd123-R1-A1", "demo-x-T00123-R1", "demo-x-TACD123-R01-A1", "demo-x-TACD123-R1-A1.bak",
             "demo-x-TACD123-R1-A01", "demo-x-TACD123-R1", "other-TACD123-R1-A1"]
    for x in names:
        (m.SCRATCH_DIR / x).mkdir()
    file = m.SCRATCH_DIR / "demo-x-TACD123-R1-A2"
    file.write_bytes(b"xyz")
    assert clean(m, "--all-closed", "--keep-recent", "0") == 0
    assert set(os.listdir(m.SCRATCH_DIR)) == set(names)


def test_dry_run_is_read_only_and_unknown_never_deleted(m, capsys):
    seed(m)
    a, unknown = artifact(m), artifact(m, OTHER)
    before = snapshot(m.DOT_ROOT)
    assert clean(m, "--all-closed", "--keep-recent", "0", "--orphans", "--dry-run") == 0
    out = capsys.readouterr().out
    assert a.name in out and "3 bytes" in out and "orphan (preview only)" in out
    assert snapshot(m.DOT_ROOT) == before and not m.TASK_LOCK.exists()
    assert clean(m, "--all-closed", "--keep-recent", "0") == 0
    assert not a.exists() and unknown.is_dir()


@pytest.mark.parametrize("site", ["entry", "nested", "root", "metadata", "marker", "lock"])
def test_symlinks_always_preserve_outside_data(m, site):
    seed(m)
    outside = m.DOT_ROOT / "outside"
    outside.mkdir()
    sentinel = outside / "keep"
    sentinel.write_bytes(b"keep")
    a = m.SCRATCH_DIR / f"demo-x-{TID}-R1-A1"
    if site == "entry":
        a.symlink_to(outside, target_is_directory=True)
    elif site == "root":
        m.SCRATCH_DIR = m.DOT_ROOT / "linked"
        m.SCRATCH_DIR.symlink_to(outside, target_is_directory=True)
        a = outside / a.name
        a.mkdir()
    else:
        artifact(m)
        if site == "nested":
            (a / "child").symlink_to(outside, target_is_directory=True)
        elif site == "metadata":
            path = m.task_path(TID)
            path.rename(outside / "record")
            path.symlink_to(outside / "record")
        elif site == "marker":
            (m.DATA / "active.json").symlink_to(sentinel)
        else:
            m.TASK_LOCK.symlink_to(sentinel)
    assert clean(m, "--task", TID) in (0, 1)
    assert sentinel.read_bytes() == b"keep"
    assert (not a.exists()) if site == "nested" else a.exists()


def test_reopen_between_close_and_cleanup(m, monkeypatch):
    seed(m, closed=False)
    a = artifact(m)
    original = m.cmd_clean

    def reopen(tid, **kw):
        with m.task_txn(tid) as task:
            task["closed"] = None
            task["rounds"].append(dict(n=2, request="again", finished=False, status="sending"))
        return original(tid, **kw)

    monkeypatch.setattr(m, "cmd_clean", reopen)
    assert m.main(["close", TID]) == 0
    assert a.is_dir()


def test_cleanup_holds_reservation_lock_for_removal(m, monkeypatch):
    seed(m)
    a = artifact(m)
    original = m._scratch_tree
    checks = []

    def check(*args, **kw):
        if kw.get("remove"):
            with pytest.raises(m.Busy):
                with m.file_lock(m.TASK_LOCK, 0, "locked"):
                    pytest.fail("cleanup lacks reservation lock")
            checks.append(True)
        return original(*args, **kw)

    monkeypatch.setattr(m, "_scratch_tree", check)
    assert clean(m, "--task", TID) == 0
    assert checks and not a.exists()


def test_sweep_recent_count_is_per_task_not_entry(m):
    paths = []
    for i in range(5):
        tid = f"T{i:06X}"
        seed(m, tid, when=i + 10)
        paths.append((artifact(m, tid), artifact(m, tid, suffix="-R1-A2")))
    assert clean(m, "--all-closed") == 0
    assert [[p.exists() for p in pair] for pair in paths] == [[False] * 2] * 2 + [[True] * 2] * 3
    assert clean(m, "--all-closed", "--keep-recent", "1") == 0
    assert all(p.exists() == (i == 4) for i, pair in enumerate(paths) for p in pair)


def test_recent_ties_and_unverified_timestamps_keep_all_tied_tasks(m):
    paths = []
    for i, when in enumerate([0, 2, 3, 3]):
        tid = f"T{i:06X}"
        task = seed(m, tid, when=when)
        if not when:
            task["closed"] = True
            m.save_json(m.task_path(tid), task)
        paths.append(artifact(m, tid))
    assert clean(m, "--all-closed", "--keep-recent", "1") == 0
    assert [p.exists() for p in paths] == [True, False, True, True]


def test_bulk_cleanup_reads_each_record_once(m, monkeypatch):
    size = 300
    for i in range(size):
        tid = f"T{i:06X}"
        seed(m, tid, when=100 + i)
        artifact(m, tid)
        artifact(m, tid, suffix="-R1-A2")
    reads = []
    original = m._cleanup_record

    def counted(tid, root):
        reads.append(tid)
        return original(tid, root)

    monkeypatch.setattr(m, "_cleanup_record", counted)
    start = time.monotonic()
    assert clean(m, "--all-closed", "--keep-recent", "0") == 0
    elapsed = time.monotonic() - start
    assert len(set(reads)) == len(reads) == size
    assert not os.listdir(m.SCRATCH_DIR)
    print(f"bulk: {size} tasks, {2 * size} entries, {elapsed:.3f}s")


def test_auto_clean_prunes_stale_unclosed_and_enforces_size_cap(m):
    now = 1_000_000.0
    # 1. Completed but never closed, >24h old -> auto-pruned by TTL
    stale = seed(m, "T000001", when=now - 30 * 3600, closed=False)
    stale["rounds"][0]["finished_at"] = now - 30 * 3600
    m.save_json(m.task_path("T000001"), stale)
    p_stale = artifact(m, "T000001")

    # 2. Completed <24h ago, two dirs totaling 4000 bytes -> oldest evicted when cap is 2500
    older = seed(m, "T000002", when=now - 2 * 3600, closed=False)
    older["rounds"][0]["finished_at"] = now - 2 * 3600
    m.save_json(m.task_path("T000002"), older)
    p_older = artifact(m, "T000002")
    (p_older / "big.bin").write_bytes(b"x" * 2000)

    newer = seed(m, "T000003", when=now - 600, closed=False)
    newer["rounds"][0]["finished_at"] = now - 600
    m.save_json(m.task_path("T000003"), newer)
    p_newer = artifact(m, "T000003")
    (p_newer / "big.bin").write_bytes(b"y" * 2000)

    # 3. Active/running task -> NEVER deleted even when over cap
    running = seed(m, "T000004", when=now - 48 * 3600, closed=False)
    running["rounds"][0].update(finished=False, status="running", finished_at=None)
    m.save_json(m.task_path("T000004"), running)
    p_running = artifact(m, "T000004")
    (p_running / "live.bin").write_bytes(b"z" * 400)

    # Preview via CLI --auto --dry-run does not delete
    assert clean(m, "--auto", "--dry-run") == 0
    assert all(p.is_dir() for p in (p_stale, p_older, p_newer, p_running))

    removed, _ = m.auto_clean_scratch(now=now, max_age=24 * 3600, max_bytes=2500)
    assert removed == 2
    assert not p_stale.exists()
    assert not p_older.exists()
    assert p_newer.is_dir()
    assert p_running.is_dir()
