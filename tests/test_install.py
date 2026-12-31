"""Installer tests. Every action uses a temporary directory or a fake engine."""

import json, os, tempfile, unittest, zipfile
from pathlib import Path
from contextlib import chdir, redirect_stdout
from io import StringIO
from unittest.mock import patch
from deploy import manager as m
from app import cloud_watch


class Deployment(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(redirect_stdout(StringIO()))
        self.oldmask = os.umask(0o077)
        self.addCleanup(os.umask, self.oldmask)
        self.root = Path(self.tmp) / "dedicated"
        self.enterContext(patch.object(m, "ROOT", self.root))

    def test_package_empty_config_and_nonreplacement(self):
        source = Path(self.tmp) / "input.zip"
        with zipfile.ZipFile(source, "w") as z:
            z.writestr("tests/demo.py", "pass")
            z.writestr("app/worker.py", "pass")
        with chdir(self.tmp):
            m.extract(source)
            keys = []
            for name in m.STORES:
                file = Path(".hc") / (name.upper() + ".env")
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)
                keys.append(
                    next(
                        s
                        for s in file.read_text().splitlines()
                        if s.startswith("HC_DATA_KEY=")
                    )
                )
            self.assertEqual(len(set(keys)), 5)
            self.assertFalse(m.LIVE.exists())
            with self.assertRaises(FileExistsError):
                m.extract(source)
            with self.assertRaises(SystemExit):
                m.generate(".hc")

    def test_unsafe_source_stops_before_creating_dir(self):
        source = Path(self.tmp) / "source.zip"
        with zipfile.ZipFile(source, "w") as z:
            z.writestr("../out", "data")
        with self.assertRaises(RuntimeError):
            m.extract(source)
        self.assertFalse(self.root.exists())

    def test_seat_binding(self):
        data = {"services": {}, "networks": {}}
        owner = "123456"
        for index, slot in enumerate(m.STORES):
            m.overlay(data, slot, owner, str(500000 + index))
        for args in (
            ("hc01", owner, owner),
            ("hc01", owner, "500003"),
            ("hc06", owner, "500100"),
            ("hc01", owner, "500150"),
            ("hc05", "666666", "500004"),
            ("hc02", owner, ""),
        ):
            with self.assertRaises(RuntimeError):
                m.overlay(data, *args)
        self.assertEqual(len(data["services"]), 5)
        self.assertNotIn("admin", json.dumps(data))

    def test_production_restart_guard(self):
        with patch.object(m, "original", return_value="different"):
            with self.assertRaises(RuntimeError):
                m.ensure_original("before")

    def test_bound_ports(self):
        with patch.object(
            m,
            "command",
            side_effect=[
                "tcp LISTEN 0 128 127.0.0.1:18722 0.0.0.0:*",
                "0.0.0.0:18721->8000/tcp",
            ],
        ):
            with self.assertRaises(RuntimeError):
                m.free_ports(18721, 18722)

    def test_capacity(self):
        with (
            patch.object(m, "command", return_value=self.tmp),
            patch.object(m.os, "sched_getaffinity", return_value={1, 2}, create=True),
            patch.object(m, "available", return_value=m.NEED - 1),
            patch.object(m.shutil, "disk_usage") as disk,
        ):
            disk.return_value.free = 5 * 1024**3
            with self.assertRaises(RuntimeError):
                m.capacity()

    def test_check_only(self):
        calls = []

        def mock(*args, **kwargs):
            calls.append(args)
            if args[:2] == ("docker", "version"):
                return "29.0"
            if args[:3] == ("docker", "compose", "version"):
                return "5.0"
            if args[:2] == ("docker", "ps") and "--no-trunc" in args:
                return "a" * 64
            if args[:2] == ("docker", "inspect"):
                return (
                    "a" * 64
                    + ' 2026 0 true custom-project [{"HostIp":"127.0.0.1","HostPort":"8000"}]'
                )
            if args[0] == "ss" or "ls" in args or "ps" in args:
                return ""
            raise AssertionError(args)

        with (
            patch.object(m, "command", side_effect=mock),
            patch.object(m, "capacity"),
            patch.object(m, "health") as health,
        ):
            self.assertEqual(m.check(), ("custom-project", "a" * 64, "2026", "0"))
            self.assertFalse(self.root.exists())
            health.assert_called_once_with(8000)
            self.assertTrue(all("up" not in a and "build" not in a for a in calls))

    def test_failed_start_stops_only_cloud(self):
        with (
            patch.object(m, "check_image"),
            patch.object(m, "capacity"),
            patch.object(m, "free_ports"),
            patch.object(m, "ensure_original"),
            patch.object(m, "dc") as dc,
            patch.object(m, "status", side_effect=RuntimeError("failed")),
        ):
            with self.assertRaises(RuntimeError):
                m.start("before")
            dc.assert_called_with("stop")
            self.assertEqual(dc.call_count, 3)

    def test_watch(self):
        with patch.object(cloud_watch, "check", return_value=True):
            self.assertEqual(cloud_watch.watch(0), 0)
        with patch.object(cloud_watch, "check", side_effect=[True, False, True, True]):
            self.assertEqual(cloud_watch.watch(0), 1)
