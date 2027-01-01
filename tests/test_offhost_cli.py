"""Exercise isolated interpreter commands with temporary data and no network."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from app import offhost_crypto
from app.cloud_store import Store
from app.config import Config
from app.database import Database
from app.offhost_crypto import parse_env_text
from deploy import manager, offhost, upgrade

ROOT = Path(__file__).resolve().parents[1]


def isolated(code, args=(), *, env=None, secret="", seat=None):
    script = code.replace("/srv", str(ROOT))
    if seat:
        script = script.replace("/data", str(seat))
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, *map(str, args)],
        env={**os.environ, **(env or {})}, input=secret + "\n", text=True,
        stdout=subprocess.PIPE, check=True, timeout=60,
    ).stdout


async def populate(root, env, live):
    store = Store(root, env["HC_SLOT"], env["HC_CONTROL"], "998877665" if live else "")
    if live:
        invite = (await store.change({"action": "invite", "label": "本地测试"}))["invitation"]
        await store.login({"password": "fictional-secret-123", "invitation": invite})
    for mock in ((True, False) if live else (True,)):
        db = Database(Config("test" * 8, root, mock=mock, data_key=env["HC_DATA_KEY"]))
        await db.start()
        await db.stop()


class BackupCliTests(unittest.TestCase):
    def test_docker_keeps_stdin_without_exposing_secret_in_argv(self):
        secret = "fictional-local-secret"
        with patch("deploy.offhost.subprocess.run") as run:
            run.return_value.returncode = 0
            offhost._run_container(["verify", "/in/a", "/in/b"], secret)
        args = run.call_args.args[0]
        self.assertIn("-i", args)
        self.assertNotIn(secret, " ".join(args))
        self.assertEqual(run.call_args.kwargs["input"], secret + "\n")

    def test_snapshot_workers_neither_attach_nor_read_stdin(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        for args in (["snapshot-seat", "HC01", temp, temp], ["snapshot-ops", temp, temp]):
            with self.subTest(cmd=args[0]), patch("deploy.offhost.subprocess.run") as run:
                run.return_value.returncode = 0
                offhost._run_container(args)
                self.assertNotIn("-i", run.call_args.args[0])
                self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
                self.assertIsNone(run.call_args.kwargs["input"])
            with (patch.object(sys, "stdin", None), patch.object(sys, "argv", ["worker", *args]),
                  patch.dict(os.environ, HC_DATA_KEY="test-only"),
                  patch.object(offhost_crypto, "snapshot_seat_volume", return_value=({}, {}))):
                offhost_crypto._cli()

    def test_full_isolated_export_and_drill(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        install = temp / "install"
        install.mkdir()
        config = install / ".hc"
        manager.generate(config)
        (config / "version").write_text(manager.VERSION)
        (install / "compose.vps.yml").write_bytes((ROOT / "compose.vps.yml").read_bytes())
        overlay = manager.overlay({"services": {}, "networks": {}}, "hc01", "standalone", "998877665")
        (config / "live.json").write_text(json.dumps(overlay))
        stage = temp / "stage"
        stage.mkdir()
        dest = temp / "output"
        for service in manager.STORES:
            slot = service.upper()
            env = parse_env_text((config / f"{slot}.env").read_text())
            directory = temp / slot
            live = slot == "HC01"
            asyncio.run(populate(directory, env, live))
            if live:
                env.update(overlay["services"][service]["environment"])
                inspected = json.loads(isolated(upgrade.SEAT_INSPECT_CODE, env=env, seat=directory))
                self.assertEqual(set(inspected["databases"]), {"mock", "web"})
                saved = json.loads(isolated(upgrade.OFFLINE_BACKUP_CODE, env=env, seat=directory))
                upgrade.verify_counts(service, inspected["databases"], saved, snapshot=True)
                (directory / "seat_audit.jsonl.1").write_text('{"slot": "HC01"}\n')
            isolated(offhost.CONTAINER_ENTRY, ["snapshot-seat", slot, directory, stage], env=env)
            self.assertFalse(list(directory.glob("*/backups/manual-*.hdb")))
        ops = temp / "ops"
        ops.mkdir()
        (ops / "ops_audit.jsonl").write_text('{"event": "test"}\n')
        (ops / "ops_monitor.json").write_text("{}")
        isolated(offhost.CONTAINER_ENTRY, ["snapshot-ops", ops, stage])
        password = "local-recovery-test-only"
        result = json.loads(isolated(
            offhost.CONTAINER_ENTRY, ["assemble", install, stage, dest], secret=password
        ))
        bundle, keys = dest / result["bundle"], dest / result["keys"]
        with zipfile.ZipFile(bundle) as archive:
            for item in ("index.hce", "config/ops_audit.hce", "seats/HC01/seat_audit.1.hce"):
                self.assertIn(item, archive.namelist())
        drill = json.loads(isolated(
            offhost.CONTAINER_ENTRY, ["verify", bundle, keys], secret=password
        ))
        self.assertEqual(drill["databases_verified"], 6)
        self.assertTrue(drill["authenticated_index"])
        cmd = [sys.executable, "-I", "-B", str(ROOT), "verify-bundle", str(bundle), str(keys)]
        proc = subprocess.run(cmd, text=True, input=password + "\n", capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("6 个业务数据库", proc.stdout)
