"""Exercise the actual image probe against a loopback-only HTTP fixture."""
import json
from pathlib import Path
import socket
import subprocess
import time
import unittest

from unittest.mock import patch

import httpx
from app import BUILD, VERSION
from app.edge import panel
from deploy import manager, upgrade

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "deploy/healthcheck.sh").read_text()
CMD = ["/bin/bash", "--noprofile", "--norc", "-p"]


def response(body, status=b"200 OK", length=None, extra=b""):
    n = len(body) if length is None else length
    return (b"HTTP/1.1 " + status + b"\r\n" + extra + b"Content-Length: "
            + str(n).encode() + b"\r\n\r\n" + body)


def ready(**extras):
    return json.dumps(dict(ok=True, version=VERSION, build=BUILD) | extras,
                      separators=(",", ":")).encode()


class HealthcheckTests(unittest.TestCase):
    def probe(self, data, *, stall=False):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            server.settimeout(3)
            script = SCRIPT.replace("/8000\n", f"/{server.getsockname()[1]}\n")
            with subprocess.Popen(CMD + ["-c", script], stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT) as proc:
                try:
                    client, _ = server.accept()
                    with client:
                        client.settimeout(2)
                        buf = b""
                        while b"\r\n\r\n" not in buf:
                            chunk = client.recv(256)
                            self.assertTrue(chunk)
                            buf += chunk
                        self.assertTrue(buf.startswith(b"GET /healthz HTTP/1.1\r\n"))
                        client.sendall(data)
                        if stall:
                            start = time.monotonic()
                            proc.wait(timeout=7.7)
                            self.assertGreater(time.monotonic() - start, 3)
                    out, _ = proc.communicate(timeout=2)
                    self.assertNotIn(b"private-body", out)
                    return proc.returncode
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_image_contract(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        self.assertIn(json.dumps(CMD + ["/srv/healthcheck.sh"], separators=(",", ":")), dockerfile)
        self.assertIn("--interval=30s --timeout=8s --start-period=300s --start-interval=10s --retries=3", dockerfile)
        self.assertIn("!deploy/healthcheck.sh", (ROOT / ".dockerignore").read_text())
        self.assertIn("/dev/tcp/127.0.0.1/8000", SCRIPT)

    def test_all_three_services(self):
        for kw in ({}, {"service": "portal"}, {"service": "ops"}):
            self.assertEqual(self.probe(response(ready(**kw))), 0)

    def test_no_redirect_or_false_success(self):
        for status in (b"503 Service Unavailable", b"302 Found", b"2000 OK"):
            self.assertNotEqual(self.probe(response(ready(), status)), 0)
        for body in (ready(ok=False), ready(build="other"), b"private-body", ready(service="other")):
            self.assertNotEqual(self.probe(response(body)), 0)

    def test_truncated_duplicate_oversized_and_malformed(self):
        for data in (response(ready())[:-1], response(ready(), length=257),
                     response(ready(), extra=b"content-length: 2\r\n"),
                     response(ready(), extra=b"Transfer-Encoding: chunked\r\n"),
                     b"HTTP/1.1 200 OK\r\n\r\n", b""):
            self.assertNotEqual(self.probe(data), 0)

    def test_stalled_body_fails_before_docker_kill(self):
        self.assertNotEqual(self.probe(response(ready())[:-1], stall=True), 0)

    def test_install_and_upgrade_wait_for_real_readiness(self):
        with patch.object(manager, "dc") as dc:
            manager.up_wait(*manager.ALL)
            upgrade.up(manager.STORES)
            upgrade.up(("portal", "ops"))
            self.assertEqual(dc.call_count, 3)
            for call in dc.call_args_list:
                args = call.args
                self.assertIn("--wait", args)
                self.assertEqual(args[args.index("--wait-timeout") + 1], "420")
                self.assertEqual(call.kwargs["timeout"], 510)
                self.assertIn("--no-build", args)
                self.assertIn("never", args)
            self.assertEqual(dc.call_args.args[-2:], ("portal", "ops"))

    def test_timeout_stops_only_this_project_and_never_reports_ready(self):
        with (
            patch.object(manager, "check_image"),
            patch.object(manager, "capacity"),
            patch.object(manager, "free_ports"),
            patch.object(manager, "ensure_original"),
            patch.object(manager, "status") as status,
            patch.object(manager, "dc", side_effect=[None, TimeoutError(), None]) as dc,
        ):
            with self.assertRaises(TimeoutError):
                manager.start(None)
            status.assert_not_called()
            self.assertEqual(dc.call_args.args, ("stop",))


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def relay(self, method, path, responses, count, code):
        seen = []

        async def upstream(request):
            self.assertEqual(request.headers["connection"], "close")
            self.assertEqual(request.url.host, "hc01")
            self.assertEqual(request.headers["authorization"], "Bearer test-private")
            seen.append((request.method, request.url.path, request.content))
            outcome = responses[len(seen) - 1]
            if isinstance(outcome, type):
                raise outcome("test-private")
            return httpx.Response(
                outcome, json={"ok": True},
                headers={"X-Harvey-Maintenance": "1"} if outcome == 503 else {},
            )

        portal = panel(False, httpx.MockTransport(upstream))
        data = b"" if method == "GET" else b'{"token":"test-private"}'
        async with portal.router.lifespan_context(portal), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=portal), base_url="http://portal"
        ) as c:
            with self.assertLogs(level="WARNING") as logs:
                result = await c.request(
                    method, path, content=data,
                    headers={"X-Workspace": "HC01", "Authorization": "Bearer test-private"},
                )
        self.assertNotIn("test-private", str(logs.output))
        self.assertEqual(seen, [(method, path, data)] * count)
        self.assertEqual(result.status_code, code)
        self.assertNotIn("test-private", result.text)
        return result

    async def test_retry_once_only_before_transmission(self):
        await self.relay("POST", "/api/mock/event", [httpx.ConnectError, 200], 2, 200)
        await self.relay("POST", "/api/mock/event", [httpx.ConnectTimeout] * 2, 2, 503)

    async def test_dashboard_disconnect_only(self):
        await self.relay("GET", "/api/dashboard", [httpx.RemoteProtocolError, 200], 2, 200)
        await self.relay("GET", "/api/dashboard", [httpx.ReadError] * 2, 2, 503)
        await self.relay("GET", "/api/backups", [httpx.ReadError], 1, 503)

    async def test_ambiguous_writes_never_replayed(self):
        for error in [httpx.RemoteProtocolError, httpx.ReadError, httpx.ReadTimeout,
                      httpx.WriteError, httpx.WriteTimeout, httpx.PoolTimeout]:
            with self.subTest(error=error):
                await self.relay("POST", "/api/mock/event", [error], 1, 503)

    async def test_maintenance_and_upstream_errors_are_not_retried(self):
        for method, path in [("POST", "/api/mock/event"), ("GET", "/api/dashboard")]:
            result = await self.relay(method, path, [503], 1, 503)
            self.assertIn("维护", result.text)
            await self.relay(method, path, [500], 1, 500)
