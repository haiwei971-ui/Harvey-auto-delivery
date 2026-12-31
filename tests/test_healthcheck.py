"""Exercise the actual image probe against a loopback-only HTTP fixture."""
import json
from pathlib import Path
import socket
import subprocess
import time
import unittest

from app import BUILD, VERSION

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
        self.assertIn("--interval=30s --timeout=8s --start-period=45s --retries=3", dockerfile)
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
