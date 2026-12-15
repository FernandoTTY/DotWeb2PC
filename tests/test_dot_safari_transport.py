"""Unit tests for dotctl.py Safari AppleScript transport (using fake osascript/ssh)."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shlex
import stat
import sys

import pytest


def _load_dotctl(module_name: str = "dotctl_safari_testmod"):
    dotctl_path = Path(__file__).resolve().parents[1] / "src/cosmos_mcp/bundled/dot_agent/dotctl.py"
    spec = importlib.util.spec_from_file_location(module_name, dotctl_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _install_fake_cli(bin_dir: Path, name: str, script_body: str) -> Path:
    if sys.platform == "win32":
        pytest.skip("the fake osascript/ssh executables require POSIX shebang execution")
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / name
    target.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


def _prepend_path(monkeypatch: pytest.MonkeyPatch, bin_dir: Path) -> None:
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def test_safari_osascript_argv_preserves_special_chars_and_never_inlines_js(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_dotctl("dotctl_safari_argv")
    log_file = tmp_path / "osascript_calls.jsonl"
    bin_dir = tmp_path / "fakebin"

    _install_fake_cli(
        bin_dir,
        "osascript",
        f"""
import json, sys
stdin_text = sys.stdin.read()
rec = {{"argv": sys.argv[1:], "stdin": stdin_text}}
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec, ensure_ascii=False) + "\\n")
print(json.dumps({{"status": "done", "ok": True, "value": {{"echo": "ok"}}}}))
""",
    )
    _prepend_path(monkeypatch, bin_dir)
    monkeypatch.delenv("DOTBOT_SAFARI_SSH", raising=False)

    driver = mod.SafariAppleScript()
    special_arg = """单引号' 双引号" 换行\n中文内容 反斜杠\\ 反引号`"""
    ctx = "https://chatgpt.com/dots/tab_special"
    driver._ctx_urls[ctx] = ctx

    res = asyncio.run(driver.fn(ctx, "(s) => ({echo: s})", special_arg))
    assert res == {"echo": "ok"}

    calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(calls) == 1
    argv = calls[0]["argv"]
    stdin_src = calls[0]["stdin"]
    assert argv[0] == "-"
    assert argv[1] == ctx
    assert argv[2] == "/dots/tab_special"
    js_arg = argv[3]
    # Special characters are passed via argv (JSON-encoded inside JS args) and never injected into AppleScript source.
    assert "中文内容" in js_arg
    assert "单引号'" in js_arg
    assert '双引号\\"' in js_arg
    assert "反斜杠\\\\" in js_arg
    assert "中文内容" not in stdin_src
    assert "单引号'" not in stdin_src
    assert "on run argv" in stdin_src


def test_safari_tab_matching_by_dot_url_and_ambiguous_multi_tab_exit5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_dotctl("dotctl_safari_tabs")
    bin_dir = tmp_path / "fakebin"
    tab_list = "\n".join(
        [
            "1\t1\thttps://chatgpt.com/",
            "1\t2\thttps://chatgpt.com/dots/dot_alpha?foo=1",
            "2\t1\thttps://chatgpt.com/dots/dot_beta/",
        ]
    )
    _install_fake_cli(
        bin_dir,
        "osascript",
        f"""
import sys
_ = sys.stdin.read()
print({tab_list!r})
""",
    )
    _prepend_path(monkeypatch, bin_dir)
    monkeypatch.delenv("DOTBOT_SAFARI_SSH", raising=False)
    monkeypatch.setattr(mod, "BROWSER", "safari")
    monkeypatch.setattr(mod, "CONF", tmp_path / "config-s1.json")
    monkeypatch.setattr(mod, "SAFARI_PROFILE", "工作号")

    # 1) Explicit slot dot_url matches ignoring query string and trailing slash.
    monkeypatch.setattr(mod, "SLOT_DOT_URL", "https://chatgpt.com/dots/dot_beta?bar=2")
    driver = mod.SafariAppleScript()
    ctx = asyncio.run(mod.find_dot_ctx(driver))
    assert ctx == "https://chatgpt.com/dots/dot_beta/"

    # 2) Multiple Dot tabs without dot_url -> raises NeedHuman (CLI exit 5).
    monkeypatch.setattr(mod, "SLOT_DOT_URL", "")
    with pytest.raises(mod.NeedHuman, match="Dot 页面地址"):
        asyncio.run(mod.find_dot_ctx(driver))

    # 3) Single Dot tab without dot_url -> auto-selects and persists to CONF.
    single_tab = "1\t1\thttps://chatgpt.com/dots/dot_only"
    _install_fake_cli(
        bin_dir,
        "osascript",
        f"""
import sys
_ = sys.stdin.read()
print({single_tab!r})
""",
    )
    ctx_only = asyncio.run(mod.find_dot_ctx(driver))
    assert ctx_only == "https://chatgpt.com/dots/dot_only"
    saved = json.loads((tmp_path / "config-s1.json").read_text(encoding="utf-8"))
    assert saved["dot_url"] == "https://chatgpt.com/dots/dot_only"

    # 4) Zero Dot tabs -> NeedHuman.
    monkeypatch.setattr(mod, "CONF", tmp_path / "config-empty.json")
    _install_fake_cli(bin_dir, "osascript", "import sys; sys.stdin.read(); print('1\\t1\\thttps://example.com')")
    with pytest.raises(mod.NeedHuman, match="未找到已打开的 Dot 标签页"):
        asyncio.run(mod.find_dot_ctx(driver))


def test_safari_async_polling_and_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_dotctl("dotctl_safari_async")
    bin_dir = tmp_path / "fakebin"
    counter_file = tmp_path / "poll_count.txt"

    # Succeeds on 3rd osascript call (1 kickoff pending + 1 poll pending + 1 poll done).
    _install_fake_cli(
        bin_dir,
        "osascript",
        f"""
import json, pathlib, sys
_ = sys.stdin.read()
p = pathlib.Path({str(counter_file)!r})
n = int(p.read_text()) if p.exists() else 0
n += 1
p.write_text(str(n))
if n < 3:
    print(json.dumps({{"status": "pending", "id": "r_mock"}}))
else:
    print(json.dumps({{"status": "done", "ok": True, "value": "async-result-ok"}}))
""",
    )
    _prepend_path(monkeypatch, bin_dir)
    monkeypatch.delenv("DOTBOT_SAFARI_SSH", raising=False)

    driver = mod.SafariAppleScript(poll_interval=0.02)
    ctx = "https://chatgpt.com/dots/dot_async"
    driver._ctx_urls[ctx] = ctx
    result = asyncio.run(driver.fn(ctx, "async () => 'async-result-ok'", timeout=2.0))
    assert result == "async-result-ok"
    assert int(counter_file.read_text()) == 3

    # Always pending -> times out with asyncio.TimeoutError.
    _install_fake_cli(
        bin_dir,
        "osascript",
        """
import json, sys
_ = sys.stdin.read()
print(json.dumps({"status": "pending", "id": "r_stuck"}))
""",
    )
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(driver.fn(ctx, "async () => 'never'", timeout=0.1))


@pytest.mark.parametrize(
    "stderr_msg,expected_hint",
    [
        ("execution error: Not authorized to send Apple events to Safari. (-1743)", "自动化"),
        (
            "execution error: Safari got an error: You must enable 'Allow JavaScript from Apple Events' in the Developer menu.",
            "允许来自 Apple 事件的 JavaScript",
        ),
    ],
)
def test_safari_error_mapping_to_need_human(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr_msg: str, expected_hint: str
) -> None:
    mod = _load_dotctl("dotctl_safari_err")
    bin_dir = tmp_path / "fakebin"
    _install_fake_cli(
        bin_dir,
        "osascript",
        f"""
import sys
_ = sys.stdin.read()
print({stderr_msg!r}, file=sys.stderr)
sys.exit(1)
""",
    )
    _prepend_path(monkeypatch, bin_dir)
    monkeypatch.delenv("DOTBOT_SAFARI_SSH", raising=False)

    driver = mod.SafariAppleScript()
    with pytest.raises(mod.NeedHuman, match=expected_hint):
        asyncio.run(driver.call("browsingContext.getTree", {"maxDepth": 0}))


def test_safari_ssh_transport_quotes_args_and_maps_ssh_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_dotctl("dotctl_safari_ssh")
    bin_dir = tmp_path / "fakebin"
    ssh_log = tmp_path / "ssh_calls.jsonl"

    _install_fake_cli(
        bin_dir,
        "ssh",
        f"""
import json, sys
rec = {{"argv": sys.argv[1:], "stdin": sys.stdin.read()}}
with open({str(ssh_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec, ensure_ascii=False) + "\\n")
print(json.dumps({{"status": "done", "ok": True, "value": 42}}))
""",
    )
    _prepend_path(monkeypatch, bin_dir)
    monkeypatch.setenv("DOTBOT_SAFARI_SSH", "my-mac-host")

    driver = mod.SafariAppleScript()
    ctx = "https://chatgpt.com/dots/dot_ssh"
    driver._ctx_urls[ctx] = ctx
    val = asyncio.run(driver.fn(ctx, "(x) => 42", "arg with 'quotes' & spaces"))
    assert val == 42

    calls = [json.loads(line) for line in ssh_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(calls) == 1
    argv = calls[0]["argv"]
    assert argv[:6] == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "my-mac-host", "osascript"]
    assert argv[6] == "-"
    # Each remote arg is shlex.quote'd and round-trips via shlex.split.
    unquoted = [shlex.split(a)[0] for a in argv[7:]]
    assert unquoted[0] == ctx
    assert unquoted[1] == "/dots/dot_ssh"
    assert "arg with 'quotes' & spaces" in unquoted[2]
    assert "on run argv" in calls[0]["stdin"]

    # SSH failure maps to NeedHuman mentioning DOTBOT_SAFARI_SSH.
    _install_fake_cli(
        bin_dir,
        "ssh",
        """
import sys
_ = sys.stdin.read()
print("ssh: connect to host my-mac-host port 22: Connection refused", file=sys.stderr)
sys.exit(255)
""",
    )
    with pytest.raises(mod.NeedHuman, match="DOTBOT_SAFARI_SSH"):
        asyncio.run(driver.call("browsingContext.getTree", {"maxDepth": 0}))


def test_safari_launch_restart_and_firefox_default_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_dotctl("dotctl_safari_modes")

    # Default Firefox mode still constructs Bidi.
    monkeypatch.setattr(mod, "BROWSER", "firefox")
    assert isinstance(mod.make_driver(), mod.Bidi)

    # Safari mode constructs SafariAppleScript; launch/restart print manual steps without invoking Popen.
    monkeypatch.setattr(mod, "BROWSER", "safari")
    monkeypatch.setattr(mod, "SAFARI_PROFILE", "测试描述文件")
    assert isinstance(mod.make_driver(), mod.SafariAppleScript)

    popen_called = False
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no Popen")))
    assert mod.cmd_launch() == mod.EXIT_DONE
    out = capsys.readouterr().out
    assert "测试描述文件" in out
    assert "允许来自 Apple 事件的 JavaScript" in out
    assert mod.cmd_restart() == mod.EXIT_DONE
    assert popen_called is False


def test_safari_pool_slot_from_studio_never_reuses_shared_dot_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Active slot resolved from Studio (no --account) must not attach to another slot's tab."""
    mod = _load_dotctl("dotctl_safari_shared_conf")
    bin_dir = tmp_path / "fakebin"
    tab_list = "\n".join(
        [
            "1\t1\thttps://chatgpt.com/dots/dot_alpha",
            "2\t1\thttps://chatgpt.com/dots/dot_beta",
        ]
    )
    _install_fake_cli(bin_dir, "osascript", f"import sys\n_ = sys.stdin.read()\nprint({tab_list!r})")
    _prepend_path(monkeypatch, bin_dir)
    monkeypatch.delenv("DOTBOT_SAFARI_SSH", raising=False)
    shared = tmp_path / "config.json"
    shared.write_text(json.dumps({"dot_url": "https://chatgpt.com/dots/dot_alpha"}), encoding="utf-8")
    monkeypatch.setattr(mod, "BROWSER", "safari")
    monkeypatch.setattr(mod, "CONF", shared)
    monkeypatch.setattr(mod, "SLOT_DOT_URL", "")
    driver = mod.SafariAppleScript()

    # Without a pool slot the remembered address is still used (single-account Safari).
    monkeypatch.setattr(mod, "POOL_SLOT_ID", "")
    assert asyncio.run(mod.find_dot_ctx(driver)) == "https://chatgpt.com/dots/dot_alpha"

    # Active pool slot B without its own Dot address: ask for it instead of reusing A's.
    monkeypatch.setattr(mod, "POOL_SLOT_ID", "slot_b")
    with pytest.raises(mod.NeedHuman, match="Dot 页面地址"):
        asyncio.run(mod.find_dot_ctx(driver))

    # A single tab is used but not written into the shared config.
    _install_fake_cli(
        bin_dir, "osascript", "import sys\n_ = sys.stdin.read()\nprint('1\\t1\\thttps://chatgpt.com/dots/dot_gamma')"
    )
    assert asyncio.run(mod.find_dot_ctx(driver)) == "https://chatgpt.com/dots/dot_gamma"
    assert json.loads(shared.read_text(encoding="utf-8"))["dot_url"] == "https://chatgpt.com/dots/dot_alpha"


def test_safari_applescript_fallback_requires_dot_id_boundary() -> None:
    mod = _load_dotctl("dotctl_safari_boundary")
    for script in (mod._APPLESCRIPT_DO_JS, mod._APPLESCRIPT_NAVIGATE):
        assert "u contains targetKey then" not in script
        assert '(u ends with targetKey)' in script
        assert '(u contains (targetKey & "/"))' in script
        assert '(u contains (targetKey & "?"))' in script
