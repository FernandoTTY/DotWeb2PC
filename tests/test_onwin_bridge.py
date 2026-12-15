"""Offline onwin entry-point tests: never resolve a real SSH or PowerShell executable."""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import runpy
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ONWIN = Path(__file__).resolve().parents[1] / "src" / "cosmos_mcp" / "bundled" / "dot_agent" / "onwin"


class OnwinBridgeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fake_bin = self.root / "bin"
        self.fake_bin.mkdir()
        self.shared = self.root / "shared"
        self.proj = self.shared / "my-app"
        self.proj.mkdir(parents=True)
        self.outside = self.root / "shared_other"
        self.outside.mkdir()
        self.record = self.root / "record.json"

    def _make_fake_ssh(self, *, stdout_bytes=b"", stderr_bytes=b"", exit_code=0):
        self.shim = ("ssh", stdout_bytes, stderr_bytes, exit_code)

    def _make_fake_powershell(self, *, stdout_bytes=b"", stderr_bytes=b"", exit_code=0):
        self.shim = ("powershell.exe", stdout_bytes, stderr_bytes, exit_code)

    def _run_onwin(self, args: list[str], env_overrides: dict[str, str | None] | None = None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ONWIN_")}
        env["PATH"] = os.pathsep.join((str(self.fake_bin), env.get("PATH", "")))
        env["ONWIN_LOCAL_ROOT"] = self.shared.as_posix()
        env["ONWIN_REMOTE_ROOT"] = r"C:\Users\user"
        for key, value in (env_overrides or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value

        def fake_process(cmd, **kw):
            expected, out, err, code = self.shim
            self.assertEqual(cmd[0], expected)
            self.assertEqual(kw, dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            self.record.write_text(json.dumps(cmd[1:]), encoding="utf-8")
            return SimpleNamespace(stdout=io.BytesIO(out), stderr=io.BytesIO(err), wait=lambda: code)

        # onwin is a POSIX-to-Windows bridge. Model the source host's paths
        # even on Windows CI, without depending on a shebang, PATHEXT or bash.
        main = runpy.run_path(str(ONWIN))["main"]
        out, err = io.StringIO(), io.StringIO()
        paths = SimpleNamespace(realpath=lambda raw: Path(raw).resolve().as_posix())
        argv = [a.replace(os.sep, "/") if a.startswith(str(self.root)) else a for a in args]
        with patch.dict(main.__globals__, os=SimpleNamespace(environ=env, path=paths),
                        sys=SimpleNamespace(stdout=out, stderr=err)), patch.object(
                            subprocess, "Popen", side_effect=fake_process):
            code = main(argv)
        return subprocess.CompletedProcess(args, code, out.getvalue().encode(), err.getvalue().encode())

    @staticmethod
    def _decode_encoded_command(cmd_text: str) -> str:
        marker = "-EncodedCommand "
        idx = cmd_text.index(marker)
        b64 = cmd_text[idx + len(marker) :].strip()
        return base64.b64decode(b64).decode("utf-16-le")

    def test_onwin_is_executable(self):
        self.assertTrue(ONWIN.is_file())
        self.assertTrue(ONWIN.read_bytes().startswith(b"#!"))
        if os.name != "nt":
            self.assertTrue(bool(ONWIN.stat().st_mode & stat.S_IXUSR))

    def test_ssh_encoded_command_quoting_and_path_mapping(self):
        self._make_fake_ssh(stdout_bytes=b"ok\r\n", exit_code=0)
        res = self._run_onwin([
            str(self.proj),
            "dotnet",
            "build",
            str(self.proj / "src" / "app.csproj"),
            str(self.outside / "keep.txt"),
            "arg with space",
            "it's $HOME \"quoted\" 中文",
        ])
        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
        self.assertEqual(res.stdout, b"ok\n")

        argv = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(
            argv[:7],
            ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30", "win"],
        )
        remote_cmd = argv[7]
        self.assertTrue(remote_cmd.startswith("powershell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand "))
        ps_script = self._decode_encoded_command(remote_cmd)

        self.assertIn(r"Set-Location -LiteralPath 'C:\Users\user\my-app'", ps_script)
        self.assertIn(r"'C:\Users\user\my-app\src\app.csproj'", ps_script)
        self.assertIn(f"'{(self.outside / 'keep.txt').as_posix()}'", ps_script)
        self.assertIn("'arg with space'", ps_script)
        self.assertIn("'it''s $HOME \"quoted\" 中文'", ps_script)
        self.assertIn("$LASTEXITCODE", ps_script)

    def test_output_reverse_mapping_stdout_stderr_and_boundaries(self):
        stdout_raw = (
            b"C:\\Users\\user\\my-app\\a.cs(3,1): error CS0103\r\n"
            b"c:\\Users\\user\\my-app\\b.cs:10: warning\r\n"
            b"C:/Users/user/my-app/c.cs ok\r\n"
            b"C:\\Users\\username\\stay.cs untouched\r\n"
            b"root=C:\\Users\\user done"
        )
        stderr_raw = b"fatal: C:\\Users\\user\\my-app\\err.cs(9,2): failed\r\n"
        self._make_fake_ssh(stdout_bytes=stdout_raw, stderr_bytes=stderr_raw, exit_code=7)

        res = self._run_onwin(
            [str(self.proj), "msbuild"],
            env_overrides={"ONWIN_REMOTE_ROOT": "C:/Users/user"},
        )
        self.assertEqual(res.returncode, 7)
        shared_real = self.shared.resolve().as_posix()
        expected_out = (
            f"{shared_real}/my-app/a.cs(3,1): error CS0103\n"
            f"{shared_real}/my-app/b.cs:10: warning\n"
            f"{shared_real}/my-app/c.cs ok\n"
            f"C:\\Users\\username\\stay.cs untouched\n"
            f"root={shared_real} done"
        ).encode("utf-8")
        expected_err = f"fatal: {shared_real}/my-app/err.cs(9,2): failed\n".encode("utf-8")
        self.assertEqual(res.stdout, expected_out)
        self.assertEqual(res.stderr, expected_err)

    def test_local_mode_runs_powershell_exe_without_ssh(self):
        self._make_fake_powershell(stdout_bytes=b"C:\\Users\\user\\my-app\\out.txt\r\n", exit_code=0)
        res = self._run_onwin(
            [str(self.proj), "cmd", "/c", "ver"],
            env_overrides={"ONWIN_SSH_HOST": "local"},
        )
        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
        shared_real = self.shared.resolve().as_posix()
        self.assertEqual(res.stdout, f"{shared_real}/my-app/out.txt\n".encode("utf-8"))

        argv = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(
            argv[:6],
            ["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand"],
        )
        ps_script = base64.b64decode(argv[6]).decode("utf-16-le")
        self.assertIn(r"Set-Location -LiteralPath 'C:\Users\user\my-app'", ps_script)
        self.assertIn("& 'cmd' '/c' 'ver'", ps_script)

    def test_vsdevshell_and_pwsh_options(self):
        self._make_fake_ssh(stdout_bytes=b"cl ok\r\n", exit_code=0)
        res = self._run_onwin(
            [str(self.proj), "cl.exe", "/version"],
            env_overrides={"ONWIN_VSDEVSHELL": "1", "ONWIN_SHELL": "pwsh", "ONWIN_SSH_HOST": "winbox"},
        )
        self.assertEqual(res.returncode, 0)
        argv = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(argv[6], "winbox")
        self.assertTrue(argv[7].startswith("pwsh -NoLogo "))
        ps_script = self._decode_encoded_command(argv[7])
        self.assertIn("vswhere.exe", ps_script)
        self.assertIn("Enter-VsDevShell", ps_script)

    def test_validation_errors_exit_2(self):
        # Missing ONWIN_LOCAL_ROOT
        r1 = self._run_onwin([str(self.proj), "ver"], env_overrides={"ONWIN_LOCAL_ROOT": None})
        self.assertEqual(r1.returncode, 2)
        self.assertIn(b"ONWIN_LOCAL_ROOT", r1.stderr)

        # Missing ONWIN_REMOTE_ROOT
        r2 = self._run_onwin([str(self.proj), "ver"], env_overrides={"ONWIN_REMOTE_ROOT": None})
        self.assertEqual(r2.returncode, 2)
        self.assertIn(b"ONWIN_REMOTE_ROOT", r2.stderr)

        # Missing CMD argument
        r3 = self._run_onwin([str(self.proj)])
        self.assertEqual(r3.returncode, 2)
        self.assertIn(b"usage:", r3.stderr)

        # DIR outside ONWIN_LOCAL_ROOT
        r4 = self._run_onwin([str(self.outside), "ver"])
        self.assertEqual(r4.returncode, 2)
        self.assertIn(b"not under", r4.stderr)

        # Invalid ONWIN_SHELL
        r5 = self._run_onwin([str(self.proj), "ver"], env_overrides={"ONWIN_SHELL": "cmd;calc"})
        self.assertEqual(r5.returncode, 2)
        self.assertIn(b"ONWIN_SHELL", r5.stderr)

    def test_review_fixes_exit_code_case_insensitive_mapping_and_cmdline_limit(self):
        # Native exit code is passed through exactly; $? only decides cmdlet failures
        # (Windows PowerShell 5.1 flips $? when a native program writes to stderr).
        self._make_fake_ssh(
            stdout_bytes=b"c:\\users\\USER\\my-app\\src\\main.cpp(12): error C2065\r\n",
            exit_code=0,
        )
        res = self._run_onwin([str(self.proj), "cl", "/c", "main.cpp"])
        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
        shared_real = self.shared.resolve().as_posix()
        self.assertEqual(
            res.stdout,
            f"{shared_real}/my-app/src/main.cpp(12): error C2065\n".encode("utf-8"),
        )
        argv = json.loads(self.record.read_text(encoding="utf-8"))
        ps_script = self._decode_encoded_command(argv[7])
        self.assertIn("$global:LASTEXITCODE = $null", ps_script)
        self.assertIn("if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }", ps_script)
        self.assertNotIn("$LASTEXITCODE -ne 0", ps_script)
        self.assertIn("UTF8Encoding $false", ps_script)

        # Over the cmd.exe command-line limit: refuse with exit 2 before calling ssh.
        self.record.unlink()
        res = self._run_onwin(
            [str(self.proj), "cl", *(["/DLONG_DEFINE_VALUE_X"] * 400)],
            env_overrides={"ONWIN_VSDEVSHELL": "1"},
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn(b"ONWIN_MAX_CMDLINE", res.stderr)
        self.assertFalse(self.record.exists())

        # Raising ONWIN_MAX_CMDLINE (DefaultShell = PowerShell) lets it through.
        res = self._run_onwin(
            [str(self.proj), "cl", *(["/DLONG_DEFINE_VALUE_X"] * 400)],
            env_overrides={"ONWIN_VSDEVSHELL": "1", "ONWIN_MAX_CMDLINE": "32000"},
        )
        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
        self.assertTrue(self.record.exists())


if __name__ == "__main__":
    unittest.main()
