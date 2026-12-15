"""VPS SSH lifecycle regression tests: synthetic state, clock, probes and process handles only."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from cosmos_mcp.launcher import cli, daemon, tunnels


FORWARD_FAILED = "Error: remote port forwarding failed for listen port 18096"
PUBLIC = "https://tunnel.example.org"


@pytest.mark.parametrize("line,expected", [
    (FORWARD_FAILED, True),
    ("Warning: Remote PORT Forwarding Failed for listen port 1234", True),
    ("debug1: remote forward failure for: listen 127.0.0.1:18096", True),
    ("remote port forward request failed", True),
    ("cannot bind remote port 18096", True),
    ("remote listener 127.0.0.1:18096: Address already in use", True),
    ("bind [127.0.0.1]:18096: Address already in use", False),
    ("Local port forwarding failed for listen port 18096", False),
    ("Connection closed by remote host", False),
    ("Connection timed out", False),
    ("Permission denied (publickey).", False),
    ("remote forward success for: listen 127.0.0.1:18096", False),
    ("", False),
])
def test_classify_only_remote_forward_failures(line, expected):
    assert tunnels.is_vps_remote_forward_failure(line) is expected


def test_attempt_log_offset_and_cleanup_tail(tmp_path):
    log = tmp_path / "attempt.log"
    log.write_text(FORWARD_FAILED + "\n", encoding="utf-8")
    offset = log.stat().st_size
    extract = daemon.StandaloneSupervisorLoop._extract_ssh_log_error
    with log.open("a", encoding="utf-8") as out:
        out.write("Connection reset by peer\n")
    assert extract(log, offset, 255) == "Connection reset by peer"
    with log.open("a", encoding="utf-8") as out:
        out.write(FORWARD_FAILED + "\ncleanup\n" + "x" * 300 + "\nfinished\n")
    assert tunnels.is_vps_remote_forward_failure(extract(log, offset, 255))


@pytest.mark.parametrize("forward,base,cap", [(False, 5, 60), (True, 15, 300)])
def test_exponential_backoff_with_jitter_even_at_cap(monkeypatch, forward, base, cap):
    def delays():
        return [tunnels.vps_ssh_retry_delay(n, forward_failed=forward) for n in (1, 2, 3, 10**6)]

    monkeypatch.setattr(tunnels.random, "uniform", lambda lo, hi: lo)
    low = delays()
    assert low == [base, base * 2, base * 4, cap * 0.8]
    monkeypatch.setattr(tunnels.random, "uniform", lambda lo, hi: hi)
    high = delays()
    assert high == [base * 1.2, base * 2.4, base * 4.8, cap]
    assert all(a < b <= cap for a, b in zip(low, high))


def test_ssh_client_heartbeat_options_and_restricted_account(monkeypatch):
    def cmd():
        return tunnels.build_vps_ssh_reverse_tunnel_cmd("dotmcp@vps.example.org", 18096, 19000)

    monkeypatch.delenv("COSMOS_VPS_SERVER_ALIVE_INTERVAL", raising=False)
    monkeypatch.delenv("COSMOS_VPS_SERVER_ALIVE_COUNT_MAX", raising=False)
    default = cmd()
    for arg in ("-N", "-T", "ExitOnForwardFailure=yes", "ServerAliveInterval=10", "ServerAliveCountMax=2",
                "ControlPath=none", "ControlMaster=no", "ConnectionAttempts=1", "BatchMode=yes"):
        assert arg in default
    assert default[-4:] == ["-R", "127.0.0.1:18096:127.0.0.1:19000", "--", "dotmcp@vps.example.org"]
    monkeypatch.setenv("COSMOS_VPS_SERVER_ALIVE_INTERVAL", "15")
    monkeypatch.setenv("COSMOS_VPS_SERVER_ALIVE_COUNT_MAX", "3")
    assert "ServerAliveInterval=15" in cmd() and "ServerAliveCountMax=3" in cmd()
    assert "ServerAliveInterval=10" not in cmd()
    monkeypatch.setenv("COSMOS_VPS_SERVER_ALIVE_INTERVAL", "0")
    monkeypatch.setenv("COSMOS_VPS_SERVER_ALIVE_COUNT_MAX", "invalid")
    assert cmd() == default


def test_sshd_template_and_cli_caddy_comments(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    snippet = tunnels.generate_vps_sshd_snippet()
    assert snippet.splitlines() == ["Match User dotmcp", "    ClientAliveInterval 15", "    ClientAliveCountMax 3"]
    assert tunnels.generate_vps_sshd_snippet("tunnel_2").startswith("Match User tunnel_2\n")
    with pytest.raises(ValueError):
        tunnels.generate_vps_sshd_snippet("*")
    assert cli.main(["vps-caddy-snippet", "--domain", "tunnel.example.org", "--json"]) == 0
    caddy = json.loads(capsys.readouterr().out)["caddyfile"]
    assert "reverse_proxy 127.0.0.1:18096" in caddy
    assert all("# " + line in caddy.splitlines() for line in snippet.splitlines())
    assert not any(line.strip() in caddy.splitlines() for line in snippet.splitlines())


class FakeSSH:
    pid = 0  # Synthetic handle only; there is no OS process.

    def __init__(self, rc=None, *, stubborn=False, unkillable=False):
        self.rc = rc
        self.stubborn = stubborn
        self.unkillable = unkillable
        self.events = []

    def poll(self):
        return self.rc

    def terminate(self):
        self.events.append("term")
        if not self.stubborn:
            self.rc = -15

    def wait(self, timeout):
        self.events.append(("wait", timeout))
        if self.rc is None:
            raise subprocess.TimeoutExpired("mock", timeout)
        return self.rc

    def kill(self):
        self.events.append("kill")
        if not self.unkillable:
            self.rc = -9


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    sup = daemon.StandaloneSupervisorLoop(
        state_root=tmp_path, runtime_python=sys.executable, mode="vps", no_tray=True,
        vps_ssh="dotmcp@vps.example.org", public_url=PUBLIC,
    )
    slot = sup._gateway_slots["self_hosted"]
    slot.enabled, slot.submode, slot.public_url = True, "vps", PUBLIC
    rig = SimpleNamespace(sup=sup, slot=slot, now=100.0, calls=[], error=FORWARD_FAILED, workers=[])

    def popen(cmd, **kwargs):
        rig.calls.append(cmd)
        if isinstance(rig.error, Exception):
            raise rig.error
        if rig.error:
            kwargs["stdout"].write(rig.error + "\n")
        return FakeSSH(255 if rig.error else None)

    monkeypatch.setattr(daemon, "subprocess", SimpleNamespace(**{**vars(subprocess), "Popen": popen}))
    monkeypatch.setattr(daemon, "shutil", SimpleNamespace(which=lambda name: "fake-ssh"))
    monkeypatch.setattr(daemon, "time", SimpleNamespace(**{
        **vars(daemon.time), "monotonic": lambda: rig.now, "sleep": lambda sec: setattr(rig, "now", rig.now + sec),
    }))
    monkeypatch.setattr(daemon, "_LocalTunnelIngressShim",
                        lambda *a, **kw: SimpleNamespace(start=lambda: 19000, stop=lambda: None))
    monkeypatch.setattr(daemon, "assign_win32_job_kill_on_close", lambda *a, **kw: None)
    monkeypatch.setattr(daemon, "hot_refresh_public_url", lambda *a, **kw: None)
    monkeypatch.setattr(daemon, "wait_tunnel_dns_and_https_ready", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(daemon, "threading", SimpleNamespace(
        Thread=lambda *, target, **kw: SimpleNamespace(start=lambda: rig.workers.append(target)),
    ))
    monkeypatch.setattr(tunnels.random, "uniform", lambda lo, hi: lo)
    try:
        yield rig
    finally:
        sup._stop_ssh_tunnel()
        sup._sup_logger.removeHandler(sup._sup_log_handler)
        sup._sup_log_handler.close()


def test_retry_storm_threshold_status_log_and_no_shortcut(rig):
    sup = rig.sup
    for attempt, delay in enumerate((15, 30, 60, 120, 240, 240), 1):
        sup._ensure_vps_ssh_alive()
        assert sup._ssh_retry_not_before == rig.now + delay
        info = json.loads(daemon.daemon_status_path(sup.state_root).read_text(encoding="utf-8"))
        gateway = info["gateways"]["self_hosted"]
        assert not gateway["ready"] and gateway["last_error"] == info["last_error"]
        assert gateway["consecutive_failures"] == attempt
        assert ("ClientAliveInterval 15" in gateway["last_error"]) == (attempt >= 3)
        if attempt >= 3:
            for text in ("ClientAliveCountMax 3", "PermitListen", "sshd -t", "18096"):
                assert text in gateway["last_disconnect_reason_zh"]
        rig.now += delay - 0.1
        sup._ensure_vps_ssh_alive()
        sup._sync_self_hosted_slot({"enabled": True, "submode": "vps", "public_url": PUBLIC}, {}, initial=False)
        assert len(rig.calls) == attempt
        rig.now = sup._ssh_retry_not_before
    log = Path(sup._sup_log_handler.baseFilename).read_text(encoding="utf-8")
    assert "ClientAliveInterval 15" in log and "ClientAliveCountMax 3" in log


def test_late_exit_and_stale_probe_do_not_reset_backoff(rig):
    sup = rig.sup
    sup._ensure_vps_ssh_alive()
    rig.now = sup._ssh_retry_not_before
    rig.error = None
    sup._ensure_vps_ssh_alive()
    assert sup._ssh_failure_count == 1  # outliving the first 350ms is not a handshake
    sup._verify_slot_public_ready_async(rig.slot, PUBLIC)
    assert not rig.workers  # during handshake an older listener may still answer at this URL
    rig.now = rig.slot.next_reprobe_mono
    sup._poll_tunnel_readiness()
    with (sup.state_root / "logs" / "vps_ssh.log").open("a", encoding="utf-8") as out:
        out.write(FORWARD_FAILED + "\n")
    sup._ssh_proc.rc = 255
    sup._ensure_vps_ssh_alive()
    assert sup._ssh_retry_not_before == rig.now + 30
    rig.now = sup._ssh_retry_not_before
    sup._ensure_vps_ssh_alive()
    rig.now += 10
    sup._verify_slot_public_ready_async(rig.slot, PUBLIC)
    rig.workers.pop(0)()  # old URL and new URL are identical, process identities are not
    assert sup._ssh_failure_count == 2 and rig.slot.probing_url == PUBLIC and not rig.slot.ready
    rig.workers.pop(0)()
    assert rig.slot.ready and not rig.slot.last_error
    assert (sup._ssh_retry_not_before, sup._ssh_failure_count, sup._ssh_forward_failures) == (0, 0, 0)
    sup._ssh_proc.rc = 255
    sup._ensure_vps_ssh_alive()
    assert sup._ssh_retry_not_before == rig.now + 5  # older log contents must not be reclassified


def test_ssh_only_reset_requires_sustained_uptime(rig):
    rig.slot.public_url = ""
    rig.sup._ensure_vps_ssh_alive()
    rig.error = None
    rig.now = rig.sup._ssh_retry_not_before
    rig.sup._ensure_vps_ssh_alive()
    assert rig.sup._ssh_failure_count == 1
    rig.now += 30
    rig.sup._ensure_vps_ssh_alive()
    assert rig.sup._ssh_failure_count == 0


@pytest.mark.parametrize("error", ["Connection reset by peer", "Permission denied (publickey).", OSError("spawn")])
def test_non_forward_failures_also_back_off_without_heartbeat_warning(rig, error):
    rig.error = error
    for delay in (5, 10, 20, 40, 48):
        rig.sup._ensure_vps_ssh_alive()
        assert rig.sup._ssh_retry_not_before == rig.now + delay
        assert rig.sup._ssh_forward_failures == 0 and "ClientAlive" not in rig.slot.last_error
        rig.now += delay


def test_change_target_manual_reconnect_and_disable_clear_deadline(rig):
    sup = rig.sup
    sup._ensure_vps_ssh_alive()
    sup.vps_remote_port = 19123
    cfg = {"enabled": True, "submode": "vps", "public_url": PUBLIC}
    sup._sync_self_hosted_slot(cfg, {}, initial=False)
    assert len(rig.calls) == 2 and sup._ssh_failure_count == 1
    assert "127.0.0.1:19123:127.0.0.1:19000" in rig.calls[-1]
    sup._consume_gateway_reconnect_requests({"gateway_reconnect_requested_at": {"self_hosted": 1}})
    assert sup._ssh_retry_not_before == 0
    sup._ensure_vps_ssh_alive()
    assert len(rig.calls) == 3
    sup._sync_self_hosted_slot(dict(cfg, enabled=False), {}, initial=False)
    assert sup._ssh_failure_count == 0 and sup._ssh_retry_not_before == 0
    assert rig.slot.state == "disabled" and not rig.slot.last_error


def test_public_probe_heal_scheduled_from_supervisor_only(rig, monkeypatch):
    rig.error = None
    rig.sup._ensure_vps_ssh_alive()
    proc = rig.sup._ssh_proc
    monkeypatch.setattr(daemon, "wait_tunnel_dns_and_https_ready", lambda *a, **k: {"ok": False})
    for _ in range(3):
        rig.sup._verify_slot_public_ready_async(rig.slot, PUBLIC)
        rig.workers.pop(0)()
    assert not proc.events and rig.sup._ssh_heal_requested
    rig.sup._ensure_vps_ssh_alive()
    assert proc.events == ["term", ("wait", 3.0)]
    assert rig.sup._ssh_retry_not_before == rig.now + 5


@pytest.mark.parametrize("stubborn", [False, True])
def test_stop_sends_term_then_kill_only_after_timeout(rig, stubborn):
    proc = rig.sup._ssh_proc = FakeSSH(stubborn=stubborn)
    rig.sup._ssh_job = SimpleNamespace(close=lambda: proc.events.append("close"))
    rig.sup._stop_ssh_tunnel()
    expected = ["term", ("wait", 3.0)]
    if stubborn:
        expected += ["kill", ("wait", 2.0)]
    assert proc.events == expected + ["close"]
    assert rig.sup._ssh_proc is None and rig.sup._ssh_job is None


def test_no_replacement_while_old_process_unreaped(rig):
    proc = rig.sup._ssh_proc = FakeSSH(stubborn=True, unkillable=True)
    rig.sup._stop_ssh_tunnel()
    rig.sup._ensure_vps_ssh_alive()
    assert not rig.calls and "正在等待" in rig.slot.last_error
    proc.rc = -9
    rig.sup._ensure_vps_ssh_alive()
    assert len(rig.calls) == 1


def test_same_url_switch_from_other_transport_does_not_inherit_green_status(rig):
    rig.slot.submode = "custom"
    rig.sup._verify_slot_public_ready_async(rig.slot, PUBLIC)
    rig.slot.ready = True
    rig.slot.ready_url = PUBLIC
    rig.slot.submode = "vps"
    rig.error = None
    rig.sup._ensure_vps_ssh_alive()
    assert not rig.slot.ready and not rig.slot.probing_url
    rig.sup._verify_slot_public_ready_async(rig.slot, PUBLIC)
    rig.workers.pop(0)()
    assert not rig.slot.ready and rig.slot.probing_url == PUBLIC
    rig.workers.pop(0)()
    assert rig.slot.ready


def test_mixed_disconnects_do_not_trigger_false_heartbeat_diagnosis(rig):
    for i, error in enumerate((FORWARD_FAILED, "Connection reset", FORWARD_FAILED, FORWARD_FAILED), 1):
        rig.error = error
        rig.sup._ensure_vps_ssh_alive()
        assert rig.sup._ssh_failure_count == i
        assert "ClientAlive" not in rig.slot.last_error
        rig.now = rig.sup._ssh_retry_not_before
    assert rig.sup._ssh_forward_failures == 2


def test_studio_gateway_view_receives_error_and_heartbeat_command(rig, monkeypatch):
    from cosmos_mcp.core.config import LiveRuntimePolicy
    from cosmos_mcp.studio import routes

    monkeypatch.setattr(routes, "_probe_public_gateway_cached", lambda *a, **kw: False)
    policy = LiveRuntimePolicy(
        state_root=rig.sup.state_root, cfg_path=daemon.service_cfg_path(rig.sup.state_root),
        workspace_roots=[str(rig.sup.state_root)], eff_prefix="pc",
    )
    for _ in range(3):
        rig.sup._ensure_vps_ssh_alive()
        rig.now = rig.sup._ssh_retry_not_before
    doc = json.loads(daemon.daemon_status_path(rig.sup.state_root).read_text(encoding="utf-8"))
    view = routes._resolve_studio_gateways_view(
        policy=policy, extra_cfg={"tunnel_mode": "vps", "public_base": PUBLIC,
                                 "selected_gateway": "self_hosted", "gateways": doc["gateways"]},
        d_doc=doc,
    )
    slot = view["gateways"]["self_hosted"]
    assert slot["status"] == "error" and not slot["public_https_ready"]
    for detail in ("ClientAliveInterval 15", "ClientAliveCountMax 3", "sudo sshd -t"):
        assert detail in slot["last_error"]
