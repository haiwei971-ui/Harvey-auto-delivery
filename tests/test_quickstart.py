"""Exercise the first-run path without Docker, network access or real secrets."""

import base64
import io
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import quickstart


class FirstRun(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        shutil.copy(quickstart.ROOT / ".env.example", self.root)
        self.env = self.root / ".env"
        self.enterContext(patch.object(quickstart, "ROOT", self.root))
        self.enterContext(patch.dict("os.environ", {}, clear=True))
        self.shell = self.enterContext(patch.object(quickstart, "run"))
        self.plan = '{"name":"demo","volumes":{"delivery-data":{"name":"demo_data"}}}'
        self.shell.side_effect = [self.plan, "other\n", ""]
        self.output = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))

    def test_first_run(self):
        with patch("quickstart.subprocess.run") as launch:
            quickstart.main([])
        self.assertIn("--wait", launch.call_args.args[0])
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o600)
        values = dict(
            line.split("=", 1)
            for line in self.env.read_text().splitlines()
            if line and not line.startswith("#")
        )
        self.assertEqual(values["MOCK_MODE"], "true")
        self.assertEqual(len(bytes.fromhex(values["ADMIN_TOKEN"])), 32)
        self.assertEqual(len(base64.urlsafe_b64decode(values["DATA_KEY"])), 32)
        self.assertNotIn(values["ADMIN_TOKEN"], self.output.getvalue())
        with self.assertRaises(SystemExit):
            quickstart.main(["token"])
        with patch.object(self.output, "isatty", return_value=True):
            quickstart.main(["token"])
        self.assertIn(values["ADMIN_TOKEN"], self.output.getvalue())
        self.assertNotIn(values["DATA_KEY"], self.output.getvalue())

    def test_preserve_config(self):
        self.env.write_text("MOCK_MODE=false")
        with self.assertRaises(SystemExit):
            quickstart.initialize()
        self.assertEqual(self.env.read_text(), "MOCK_MODE=false")
        self.shell.assert_not_called()

    def test_existing_or_unavailable_docker(self):
        for results in [
            [self.plan, "demo_data\n", ""],
            [self.plan, "", "old"],
            [OSError()],
        ]:
            with self.subTest(results=results), self.assertRaises(SystemExit):
                self.shell.side_effect = results
                quickstart.initialize()
            self.assertFalse(self.env.exists())
