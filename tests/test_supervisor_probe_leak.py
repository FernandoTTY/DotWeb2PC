"""Regression suite: probes the resident supervisor repeats for its whole lifetime must not accumulate memory.

Each leaked `ssl.SSLContext` pins ~335 KB of native CA data that the cyclic GC cannot see, so the checks run with the
GC disabled and require every context to be released by reference counting alone.
"""
from __future__ import annotations

import contextlib
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ssl
import threading
from typing import Any, Callable, Iterator, Tuple

import pytest

from cosmos_mcp.launcher import daemon, tunnels


@contextlib.contextmanager
def _serve(status: int, body: bytes) -> Iterator[int]:
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _leaked_ssl_contexts(probe: Callable[[], Any], rounds: int = 5) -> int:
    def _alive() -> int:
        return sum(1 for obj in gc.get_objects() if isinstance(obj, ssl.SSLContext))

    probe()
    gc.collect()
    gc.disable()
    try:
        before = _alive()
        for _ in range(rounds):
            probe()
        return _alive() - before
    finally:
        gc.enable()
        gc.collect()


def test_local_healthz_probe_does_not_accumulate_ssl_contexts() -> None:
    with _serve(200, b'{"status":"ok","inflight":3}') as port:
        assert daemon.probe_local_healthz(port, timeout_sec=2.0) == {"status": "ok", "inflight": 3}
        assert _leaked_ssl_contexts(lambda: daemon.probe_local_healthz(port, timeout_sec=2.0)) == 0


@pytest.mark.parametrize(
    "reply",
    [(503, b'{"status":"ok"}'), (302, b""), (200, b"not json"), (200, b'{"status":"degraded"}')],
)
def test_local_healthz_probe_rejects_unhealthy_replies(reply: Tuple[int, bytes]) -> None:
    with _serve(*reply) as port:
        assert daemon.probe_local_healthz(port, timeout_sec=2.0) is None


def test_public_healthz_probe_releases_openers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tunnels, "detect_configured_proxy", lambda *_a, **_k: "")
    with _serve(200, b'{"status":"ok"}') as port:
        base = f"http://127.0.0.1:{port}"
        assert tunnels.probe_public_healthz_end_to_end(base, timeout_sec=2.0)["ok"] is True
        assert _leaked_ssl_contexts(lambda: tunnels.probe_public_healthz_end_to_end(base, timeout_sec=2.0)) == 0


def test_public_healthz_probe_releases_openers_on_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tunnels, "detect_configured_proxy", lambda *_a, **_k: "")
    with _serve(502, b"bad gateway") as port:
        base = f"http://127.0.0.1:{port}"
        res = tunnels.probe_public_healthz_end_to_end(base, timeout_sec=2.0)
        assert (res["ok"], res["status_code"], res["body"]) == (False, 502, "bad gateway")
        assert _leaked_ssl_contexts(lambda: tunnels.probe_public_healthz_end_to_end(base, timeout_sec=2.0)) == 0


def test_doh_probe_releases_openers(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_system_dns(*_a: Any, **_k: Any) -> Any:
        raise OSError("system DNS disabled for this test")

    monkeypatch.setattr(tunnels, "detect_configured_proxy", lambda *_a, **_k: "")
    with _serve(200, b'{"Status":0,"Answer":[{"type":1,"data":"203.0.113.7"}]}') as port:
        endpoint = f"http://127.0.0.1:{port}/dns-query"

        def _probe() -> Tuple[bool, str]:
            with monkeypatch.context() as mp:
                real = tunnels.socket.getaddrinfo
                mp.setattr(
                    tunnels.socket,
                    "getaddrinfo",
                    lambda host, *a, **k: real(host, *a, **k) if host == "127.0.0.1" else _no_system_dns(),
                )
                return tunnels.probe_doh_hostname_resolved("leak.example.com", doh_endpoints=[endpoint], timeout_sec=2.0)

        assert _probe() == (True, endpoint)
        assert _leaked_ssl_contexts(_probe) == 0
