"""Check host identity, single-slot transitions and watcher failures without Docker."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import cloud_watch
from deploy import manager as m
from deploy.original import discover


class HostGuard(unittest.TestCase):
    cid = "a" * 64
    row = (
        cid
        + ' 2026-12-31T00:00:00Z 0 true my-shop [{"HostIp":"127.0.0.1","HostPort":"8000"}]'
    )

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / ".hc").mkdir()
        self.pin = self.root / ".hc/original-project"

    def test_new_host_and_pinned_host(self):
        health = Mock()
        run = Mock(return_value="")
        self.assertIsNone(discover(run, health, self.root))
        (self.root / ".hc/version").write_text("0.2.0")
        with self.assertRaises(RuntimeError):
            discover(run, health, self.root)
        self.pin.write_text("-")
        self.assertIsNone(discover(run, health, self.root))
        health.assert_not_called()
        self.pin.write_text("my-shop")
        with self.assertRaises(RuntimeError):
            discover(run, health, self.root)
        run = Mock(side_effect=[self.cid, self.row])
        self.assertEqual(discover(run, health, self.root)[:2], ("my-shop", self.cid))
        self.assertIn(
            "label=com.docker.compose.service=delivery", run.call_args_list[0].args
        )
        self.assertIn("label=com.docker.compose.project", run.call_args_list[0].args)
        health.assert_called_once_with()

    def test_conflicts_abort_before_health(self):
        self.pin.write_text("my-shop")
        health = Mock()
        for response in (
            [self.cid + "\n" + "b" * 64],
            [self.cid, self.row.replace("true", "false")],
            [self.cid, self.row.replace("my-shop", "other")],
            [self.cid, self.row.replace("127.0.0.1", "0.0.0.0")],
            [self.cid, self.row.replace(self.cid, "b" * 64)],
        ):
            with self.assertRaises(RuntimeError):
                discover(Mock(side_effect=response), health, self.root)
        health.assert_not_called()

    def test_dedicated_host_avoids_port_8000_and_refuses_gaps(self):
        with (
            patch.object(cloud_watch, "check", return_value=True) as health,
            patch.object(cloud_watch.time, "monotonic", side_effect=[0, 155]),
        ):
            self.assertEqual(cloud_watch.watch(150, cohost=False), 1)
            self.assertEqual(
                [c.args[0] for c in health.call_args_list], [18721, 18722, 18722]
            )

    def test_dedicated_host_still_prevents_duplicate_seller(self):
        data = m.overlay(
            {"services": {}, "networks": {}}, "hc01", "standalone", "123456"
        )
        with self.assertRaises(RuntimeError):
            m.overlay(data, "hc02", "standalone", "123456")
        with self.assertRaises(RuntimeError):
            m.overlay(data, "hc02", "555555", "654321")


class Switch(unittest.TestCase):
    def setUp(self):
        self.live = Path(self.enterContext(tempfile.TemporaryDirectory())) / "live.json"
        self.enterContext(patch.object(m, "LIVE", self.live))
        self.enterContext(patch.object(m, "status"))
        self.enterContext(patch.object(m, "ensure_original"))
        self.dc = self.enterContext(patch.object(m, "dc"))
        data = m.overlay(
            {"services": {}, "networks": {}}, "hc02", "standalone", "123456"
        )
        self.old = json.dumps(data, indent=2).encode()
        self.live.write_bytes(self.old)
        self.plan = m.overlay(data, "hc01", "standalone", "654321")

    def test_validate_before_replacing_existing_slot(self):
        def fail(*args, plan, **kwargs):
            self.assertEqual(self.live.read_bytes(), self.old)
            self.assertEqual(json.loads(plan.read_text()), self.plan)
            raise RuntimeError("invalid")

        self.dc.side_effect = fail
        with self.assertRaisesRegex(RuntimeError, "invalid"):
            m.apply_slot("hc01", self.plan, None)
        self.dc.assert_called_once()
        self.assertEqual(self.live.read_bytes(), self.old)
        self.assertEqual(list(self.live.parent.iterdir()), [self.live])

    def test_timeout_then_restore_only_new_slot(self):
        self.dc.side_effect = [None, TimeoutError(), None, None]
        with self.assertRaisesRegex(RuntimeError, "已恢复"):
            m.apply_slot("hc01", self.plan, None)
        self.assertEqual(self.live.read_bytes(), self.old)
        self.assertEqual(
            [c.args[-1] for c in self.dc.call_args_list if c.args[0] == "up"],
            ["hc01", "hc01"],
        )
        self.assertEqual(self.dc.call_args.args[-1], "mock")

    def test_unconfirmed_rollback(self):
        self.live.unlink()
        self.dc.side_effect = [None, TimeoutError(), TimeoutError()]
        with self.assertRaisesRegex(RuntimeError, "回退未确认"):
            m.apply_slot("hc01", self.plan, None)
        self.assertFalse(self.live.exists())

    def test_success_checks_mode_and_preserves_other_slot(self):
        m.apply_slot("hc01", self.plan, None)
        self.assertEqual(self.dc.call_args.args[-1], "live")
        self.assertEqual(json.loads(self.live.read_text()), self.plan)
        self.assertEqual(self.live.stat().st_mode & 0o777, 0o600)
