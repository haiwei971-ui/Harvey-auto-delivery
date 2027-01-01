"""Run with python3 -B operations/test_inspect.py. All inputs are synthetic."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch
import inspect_beta6 as h


class Inspection(unittest.TestCase):
    def setUp(self):
        self.image = "sha256:" + "a" * 64
        self.start = "2026-01-01T00:00:00.000000000Z"
        self.w = ["watch", self.start, 0, self.image]
        self.row = ["id", self.start, 0, self.image]
        self.report = ("北京时间 01-04 08:00:00 · 已观察 259200 秒 · 4321 次检查 · "
                       "异常 0 次 · 全部在线 · Cloud 0.2.2-beta.6 · 最大间隔 60.1 秒 · "
                       "RSS 21100 KiB · 峰值 22000 KiB")
        self.live = False
        self.state = "exited"
        self.result = "success"
        self.exit_code = 0
        self.gap = 0
        self.files = {"manifest": h.MANIFEST, "version": h.VERSION, "build": h.BUILD,
                      "image": self.image, "installed.json": json.dumps([self.row]*9),
                      "new.json": json.dumps(self.w),
                      "passed.json": json.dumps(dict(result="BETA6_72H_OK", watch=self.w,
                                                       report=self.report))}

    def command(self, *args):
        if args[0:2] == ("docker", "logs"):
            return "2026-01-04T00:00:00.012345678Z " + self.report
        if args[0:2] == ("docker", "stats"):
            return "13MiB"
        self.assertEqual(args[:2], ("systemctl", "show"))
        return (f"ActiveState=active\nSubState={self.state}\nResult={self.result}\n"
                f"ExecMainStatus=0\nMainPID={4 if self.state=='running' else 0}")

    def probe(self):
        def inspect(name, health=False):
            if name == h.WATCH:
                return self.w, "running" if self.live else "exited", self.exit_code
            return self.row, "running", 0
        buf = io.StringIO()
        with patch.object(h, "run", self.command), patch.object(h, "inspect", inspect), \
             patch.object(h, "endpoint"), patch.object(h, "resources"), \
             patch.object(h, "read", lambda p: self.files[p.name]), \
             patch.object(h.time, "time", return_value=h.timestamp(self.start)+259201+self.gap), \
             contextlib.redirect_stdout(buf):
            h.check()
        return buf.getvalue().strip().splitlines()[-1]

    def test_finished(self):
        self.assertEqual(self.probe(), "BETA6_72H_OK")

    def test_wait_for_monitor(self):
        self.state = "running"
        self.assertEqual(self.probe(), "AWAITING_FINAL_RECORD")

    def test_running_is_not_pass(self):
        self.state, self.live = "running", True
        self.assertEqual(self.probe(), "OBSERVING")

    def test_expired_log(self):
        data = "2026-01-01T00:00:00Z " + self.report
        with self.assertRaises(h.CheckError):
            h.observation(data, "running", 0, h.timestamp(self.start)+7300, self.start)

    def test_wrong_watch(self):
        self.files["new.json"] = "[]"
        self.assertRaises(h.CheckError, self.probe)

    def test_replaced_slot(self):
        self.files["installed.json"] = "[]"
        self.assertRaises(h.CheckError, self.probe)

    def test_missing_final_proof(self):
        self.files["passed.json"] = "{}"
        self.assertRaises(h.CheckError, self.probe)

    def test_monitor_failed(self):
        self.result = "exit-code"
        self.assertRaises(h.CheckError, self.probe)

    def test_killed(self):
        self.exit_code = 137
        self.assertRaises(h.CheckError, self.probe)

    def test_early_missing_sample_or_other_build(self):
        original = self.report
        for before, after in [("259200", "259199"), ("60.1", "120.1"),
                              ("异常 0", "异常 1"), ("beta.6", "beta.5"), ("4321", "1")]:
            with self.subTest(before=before):
                self.report = original.replace(before, after)
                self.files["passed.json"] = json.dumps(dict(
                    result="BETA6_72H_OK", watch=self.w, report=self.report))
                self.assertRaises(h.CheckError, self.probe)

    def test_oom_or_restart(self):
        for changes in ({5:"true"}, {2:"1"}, {7:"unhealthy"}):
            row = ["id", self.start, "0", self.image, "running", "false", "0", "healthy"]
            for i,v in changes.items():
                row[i] = v
            with patch.object(h, "run", return_value="|".join(row)):
                self.assertRaises(h.CheckError, h.inspect, "container", True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
