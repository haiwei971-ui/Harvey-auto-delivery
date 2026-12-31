import os, json, base64, tempfile, uuid, stat, unittest, io, contextlib
from unittest.mock import patch
from pathlib import Path

from fastapi.testclient import TestClient
from app.edge import portal
from deploy import tunnel as c

DUMMY_ID = "11111111-2222-4333-8444-555555555555"


def token(uid=DUMMY_ID):
    return base64.b64encode(
        json.dumps({"a": "5" * 32, "s": "A" * 44, "t": uid}).encode()
    ).decode()


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.calls = []
        self.cid = "e" * 64
        self.created = False
        self.isrunning = False
        self.mismatch = False
        self.foreign = False
        self.healthy = True
        self.expose = False
        self.wrongservice = False
        self.crash = False
        self.broken = False
        self.ct = TestClient(portal())
        self.ct.__enter__()
        self.out = io.StringIO()
        self.home = Path(self.tmp.name)
        # Simulate root ownership only within the credential directory.
        lstat = Path.lstat

        def fakeroot(path):
            st = lstat(path)
            if path == self.home:
                from types import SimpleNamespace

                return SimpleNamespace(st_uid=0, st_mode=st.st_mode)
            return st

        self.sm = patch.object(Path, "lstat", fakeroot)
        self.sm.start()
        self.mock = patch.multiple(
            c,
            ID=DUMMY_ID,
            DOMAIN="cloud.example.org",
            URL="https://cloud.example.org",
            HOME=self.home,
            TOKEN=self.home / "token",
            UID=os.geteuid(),
            fetch=self.fetch,
            private_input=token,
            run=self.fake,
        )
        self.mock.start()
        self.uid = patch.object(os, "geteuid", return_value=0)
        self.uid.start()
        self.fch = patch.object(os, "fchown")
        self.fch.start()
        self.std = contextlib.redirect_stdout(self.out)
        self.std.__enter__()

    def tearDown(self):
        self.std.__exit__(None, None, None)
        self.fch.stop()
        self.uid.stop()
        self.mock.stop()
        self.ct.__exit__(None, None, None)
        self.sm.stop()
        self.tmp.cleanup()
        self.assertNotIn(token(), str(self.calls) + self.out.getvalue())

    def fake(self, *a, **kwargs):
        self.calls.append(a)
        if a[0] == "nsenter":
            return "200" if self.healthy else "503"
        assert a[0] == "docker"
        if a[1] == "container":
            if a[-1] == c.PORTAL:
                return (
                    "portal"
                    if "service" in a[-2]
                    else json.dumps({c.NET: {"Aliases": ["portal"]}})
                )
            if a[-1] == c.MANAGED:
                return self.cid + " " + ("foreign" if self.foreign else c.ID)
            if "Pid" in a[-2]:
                return "123"
            if "Running" in a[-2]:
                return str(self.isrunning).lower()
            if "NetworkSettings" in a[-2]:
                return json.dumps({c.NET: {}})
            return "running 0"
        if a[1] == "network":
            names = (
                [c.PORTAL]
                + ([c.MANAGED] if self.created else [])
                + (["other"] if self.mismatch else [])
            )
            return json.dumps(
                [
                    {
                        "Containers": {n: {"Name": n} for n in names},
                        "Labels": {
                            "com.docker.compose.project": "harveycloud020",
                            "com.docker.compose.network": "front",
                        },
                        "Driver": "bridge",
                    }
                ]
            )
        if a[1] == "ps":
            return c.MANAGED if self.created and "--no-trunc" not in a else ""
        if a[1] == "image":
            return "sha256:" + "a" * 64
        if a[1] == "run":
            return "cloudflared version 2026.4.0 (built here)"
        if a[1] == "pull":
            return ""
        if a[1] == "create":
            assert not self.created
            assert a[a.index("--network") + 1] == c.NET
            assert "--token-file" in a and "--token" not in a and "-p" not in a
            assert c.TOKEN.read_text() == token()
            assert stat.S_IMODE(c.TOKEN.stat().st_mode) == 0o400
            if self.crash:
                raise c.Problem("create failed")
            self.created = True
            return self.cid
        if a[1] == "start":
            assert a[2] == self.cid
            self.isrunning = True
            return ""
        if a[1] == "stop":
            assert a[-1] == self.cid
            self.isrunning = False
            return ""
        raise RuntimeError(a)

    def fetch(self, address):
        if address.startswith(c.URL):
            if self.expose and "/operator" in address:
                return 200, b"bad"
            if self.wrongservice:
                return 200, b'{"ok":true,"service":"ops","version":"0.2.2"}'
            r = self.ct.get(address[len(c.URL) :])
            return r.status_code, r.content[:4096]
        if ":18721/" in address:
            return 200, self.ct.get("/healthz").content
        return 200, json.dumps(dict(ok=True, service="ops", version="0.2.2")).encode()

    def test_no_default_public_host(self):
        from deploy import manager

        for checker in [c.check_domain, manager.check_domain]:
            for host in (
                "",
                "*",
                "localhost",
                "a.example.com",
                "a.test",
                "foo:22",
                "http://malformed",
                "host/a",
                "127.0.0.1",
                "two..dots.com",
                "xn--a.123",
            ):
                self.assertFalse(checker(host))
            self.assertTrue(checker("cloud.brand-name.com"))

    def test_portal_real_routes(self):
        c.verify()

    def test_get_token(self):
        for v in [
            token(),
            "docker run cloudflare/cloudflared:latest tunnel --no-autoupdate run --token "
            + token(),
            "sudo cloudflared service install " + token(),
        ]:
            self.assertEqual(c.parse(v), token())

    def test_foreign_token(self):
        for v in [
            token(str(uuid.uuid4())),
            "",
            "broken",
            token() + " " + token(),
            "eyJ" + "A" * 102,
        ]:
            with self.assertRaises(c.Problem):
                c.parse(v)

    def test_start_twice(self):
        c.start()
        c.start()
        self.assertEqual(sum(x[1] == "create" for x in self.calls), 1)
        self.assertEqual(sum(x[1] == "start" for x in self.calls), 1)
        self.assertIn("公网验证通过", self.out.getvalue())

    def test_foreign(self):
        self.foreign = True
        self.created = True
        with self.assertRaises(c.Problem):
            c.start()
        self.assertFalse(self.isrunning)

    def test_unsafe_network(self):
        self.mismatch = True
        with self.assertRaises(c.Problem):
            c.start()
        self.assertFalse(c.TOKEN.exists())

    def test_keep_other_token(self):
        c.TOKEN.write_text("old")
        with self.assertRaises(c.Problem):
            c.start()
        self.assertEqual(c.TOKEN.read_text(), "old")

    def test_failed_create(self):
        self.crash = True
        with self.assertRaises(c.Problem):
            c.start()
        self.assertFalse(c.TOKEN.exists())

    def test_timeout(self):
        self.healthy = False
        with patch.object(c, "time") as tick:
            tick.monotonic.side_effect = [1, 200]
            with self.assertRaises(c.Problem):
                c.start()
        self.assertTrue(self.created)

    def test_no_ops(self):
        self.expose = True
        with self.assertRaises(c.Problem):
            c.verify()

    def test_wrong_identity(self):
        self.wrongservice = True
        with self.assertRaises(c.Problem):
            c.verify()

    def test_stop_restart(self):
        self.assertTrue(c.IMAGE.startswith("cloudflare/cloudflared:20"))
        self.assertNotIn(":latest", c.IMAGE)
        c.start()
        with (
            patch.object(c.sys, "platform", "linux"),
            patch.object(c.shutil, "which", return_value=True),
            patch.object(c.sys, "argv", ["tunnel", "stop"]),
        ):
            c.main()
        self.assertFalse(self.isrunning)
        c.start()
        self.assertTrue(self.isrunning)


if __name__ == "__main__":
    unittest.main(verbosity=2)
