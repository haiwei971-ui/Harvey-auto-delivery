"""Dry-run the ZIP upgrade with a fake Docker engine and temporary source tree."""

import hashlib
import tempfile
import unittest
import zipfile
from contextlib import chdir, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from deploy import manager as m
from deploy import upgrade as u


class UpgradeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = tmp / "cloud"
        self.root.mkdir()
        self.enterContext(patch.object(m, "ROOT", self.root))
        self.enterContext(chdir(self.root))
        self.source = tmp / "new.zip"
        self.old = "old"
        self.data = {
            "tests/fixture": b"test",
            "Dockerfile": b"new image",
            "compose.vps.yml": b"new",
            "app/worker.py": b"new worker",
        }
        with zipfile.ZipFile(self.source, "w") as z:
            for name, data in self.data.items():
                z.writestr(name, data)
            z.writestr(
                "SHA256SUMS",
                "".join(
                    f"{hashlib.sha256(d).hexdigest()}  {n}\n"
                    for n, d in self.data.items()
                ),
            )
        m.generate(".hc")
        Path(".hc/version").write_text("0.2.0")
        Path(".hc/image").write_text("oldimage")
        Path("app").mkdir()
        Path("app/worker.py").write_text("old worker")
        Path("compose.vps.yml").write_text("old")
        self.secrets = {p: p.read_bytes() for p in Path(".hc").glob("*.env")}
        self.enterContext(
            patch.object(u, "OLD_CONFIGS", {hashlib.sha256(b"old").hexdigest()})
        )
        self.state = "exited 0 0"
        self.line = "\n".join(
            f"北京时间 01-{1 + hour // 24:02d} {hour % 24:02d}:00:00 · 已观察 {hour * 3600} 秒 · {hour * 60 + 1} 次检查 · 异常 0 次 · 全部在线"
            for hour in range(73)
        )
        self.calls = []
        self.enterContext(patch.object(m, "command", side_effect=self.fake))
        self.enterContext(patch.object(m, "capacity"))
        self.enterContext(patch.object(m, "health"))

    def fake(self, *a, **kw):
        self.calls.append(a)
        if a[-1] == u.WATCH:
            if a[1] == "inspect":
                return "oldimage" if a[3] == "{{.Image}}" else self.state
            if a[1] == "logs":
                return self.line
        if a[1] == "image":
            return "oldimage" if a[-1] == u.OLD_IMAGE else "newimage"
        if a[1] == "build":
            return ""
        if a[1] == "ps" and "--no-trunc" in a:
            return "a" * 64
        if a[-1] == "a" * 64:
            return (
                "a" * 64
                + ' 2026 0 true custom-project [{"HostIp":"127.0.0.1","HostPort":"8000"}]'
            )
        if a[1] == "inspect":
            if "Health.Status" in a[3] and "range" not in a[3]:
                return "\n".join(["healthy"] * 7)
            name = a[-1].split("-")[-2]
            return "oldimage healthy" + (
                " " + m.PROJECT + "_store" + name[-1] if name in m.STORES else ""
            )
        if a[1] == "compose":
            self.assertIn(m.PROJECT, a)
            if "ps" in a:
                return "\n".join(m.ALL)
            if "up" in a:
                self.assertEqual(a[-7:], m.ALL)
                self.assertIn("--no-deps", a)
                return ""
            if "config" in a:
                return ""
        raise AssertionError(a[:2])

    def test_no_changes_while_watching(self):
        for state in [
            "running 0 0",
            "exited 0 1",
            "exited 1 0",
            "paused 0 0",
            "restarting 1 1",
        ]:
            self.state = state
            self.calls.clear()
            with self.assertRaises(RuntimeError):
                u.upgrade(self.source, True)
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self.calls[0][1], "inspect")
        self.assertEqual(Path("app/worker.py").read_text(), "old worker")

    def test_incomplete_and_failed_report(self):
        good = self.line
        for line in [
            "",
            good.replace("259200", "259199"),
            good.splitlines()[-1],
            "\n".join(good.splitlines()[:20] + good.splitlines()[21:]),
            good.replace("4321 次检查", "4262 次检查"),
            good.replace("61 次检查", "1 次检查"),
            good.replace("异常 0", "异常 1"),
            good.replace("全部在线", "工作区 异常"),
        ]:
            self.line = line
            with self.assertRaises(RuntimeError):
                u.upgrade(self.source, True)
        self.assertTrue(all(c[1] in ("inspect", "logs") for c in self.calls))

    def test_report_from_different_image(self):
        Path(".hc/image").write_text("another")
        with self.assertRaisesRegex(RuntimeError, "镜像"):
            u.watch_finished()

    def test_refuse_live_or_altered(self):
        m.LIVE.write_text("{}")
        with self.assertRaises(RuntimeError):
            u.upgrade(self.source, True)
        m.LIVE.unlink()
        Path("compose.vps.yml").write_text("custom")
        with self.assertRaises(RuntimeError):
            u.upgrade(self.source, True)
        self.assertTrue(all(c[1] in ("inspect", "logs") for c in self.calls))

    def test_preflight_only(self):
        u.upgrade(self.source, False)
        self.assertFalse(any("build" in a or "up" in a for a in self.calls))
        self.assertEqual(Path(".hc/version").read_text(), "0.2.0")

    def test_apply_mock_project_only(self):
        u.upgrade(self.source, True)
        self.assertEqual(Path(".hc/version").read_text().strip(), "0.2.2")
        self.assertEqual(Path(".hc/build").read_text().strip(), "0.2.2-beta.1")
        self.assertTrue(Path(".hc/manifest").read_text().strip())
        self.assertEqual(Path("app/worker.py").read_text(), "new worker")
        self.assertEqual(self.secrets, {p: p.read_bytes() for p in self.secrets})
        self.assertEqual(len([a for a in self.calls if "up" in a]), 1)

    def test_rollback_on_health_failure(self):
        with patch.object(m, "status", side_effect=RuntimeError("fixture")):
            with self.assertRaisesRegex(RuntimeError, "fixture"):
                u.upgrade(self.source, True)
        self.assertEqual(Path("app/worker.py").read_text(), "old worker")
        self.assertEqual(Path(".hc/version").read_text(), "0.2.0")
        self.assertEqual(Path(".hc/image").read_text(), "oldimage")
        self.assertEqual(Path("compose.vps.yml").read_text(), "old")
        self.assertEqual(self.secrets, {p: p.read_bytes() for p in self.secrets})
        self.assertEqual(len([a for a in self.calls if "up" in a]), 2)
