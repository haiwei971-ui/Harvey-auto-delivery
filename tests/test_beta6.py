"""Release gates, all data generated in disposable directories."""
import asyncio
from collections import Counter
from contextlib import closing
import http.server
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from cryptography.exceptions import InvalidTag
from unittest.mock import patch

from app import BUILD, VERSION, backup_store as store, cloud_watch, offhost_crypto as off
from app.cloud_store import SLOTS, Store
from app.config import Config
from app.database import Database, Account, WebBinding
from app.delivery_service import DeliveryService
from app.restore_bundle import unpack
from deploy import manager as m, restore, upgrade as u

ROOT = Path(__file__).resolve().parents[1]


class Release(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_release_identity(self):
        self.assertEqual((VERSION, BUILD), (m.VERSION, m.BUILD))
        self.assertEqual((VERSION, BUILD), (u.VERSION, u.BUILD))
        self.assertNotIn(BUILD, u.PRIOR_BUILDS)
        self.assertEqual(u.PRIOR_BUILDS["0.2.2-beta.5"],
                         "c6762fdc00c5ae312676061bd3abc38c68f8c000637b684355ea0e017b604205")
        self.assertIn(f'"version":"{VERSION}","build":"{BUILD}"', (ROOT / "deploy/healthcheck.sh").read_text())

    def test_orphan_volumes(self):
        def docker(*args, **kw):
            if args[1] == "version":
                return "29.10.0"
            return name if args[1:] == ("volume", "ls", "-q") else ""
        with patch.object(m, "ROOT", self.temp/"install"), patch.object(m, "original"), \
                patch.object(m, "capacity"), patch.object(m, "used_ports", return_value=set()), \
                patch.object(m, "command", side_effect=docker):
            for short in restore.VOLUMES:
                name = m.PROJECT + "_" + short
                with self.assertRaisesRegex(RuntimeError, "旧数据卷"):
                    m.check()
            name = m.PROJECT + "_ops_other"
            m.check()

    def test_exact_watch(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = json.dumps(dict(ok=True, version=VERSION, build=self.server.build,
                                       service="portal")).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as httpd:
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                httpd.build = "0.2.2-beta.5"
                self.assertFalse(cloud_watch.check(httpd.server_port, "portal"))
                self.assertTrue(cloud_watch.check(httpd.server_port))
                httpd.build = BUILD
                self.assertTrue(cloud_watch.check(httpd.server_port, "portal"))
                self.assertFalse(cloud_watch.check(httpd.server_port, "ops"))
            finally:
                httpd.shutdown()
                t.join()

    def test_archive_only_finished(self):
        (self.temp / ".hc").mkdir()
        name = m.PROJECT + "-watch"
        state = dict(Running=True, Status="running", StartedAt="A", FinishedAt="B", ExitCode=0, OOMKilled=False)
        info = dict(State=state, Name="/"+name, Config=dict(Cmd=["python","-I","-u","/srv/app/cloud_watch.py","259200"]),
                    RestartCount=0, Image="fixture")
        with patch.object(m, "ROOT", self.temp), patch.object(m, "command") as cmd:
            cmd.side_effect = ["a"*64,json.dumps(info)]
            with self.assertRaises(RuntimeError):
                m.archive_watch(name)
            state.update(Running=False, Status="exited")
            cmd.side_effect = ["a"*64,json.dumps(info),"finished",None]
            m.archive_watch(name)
            self.assertEqual(cmd.call_args.args[1], "rename")
            self.assertIn("finished", next((self.temp/".hc/watch-history").glob("*.json")).read_text())

    def test_stagger_direct_only(self):
        for n in range(1, 6):
            svc = SimpleNamespace(web=True, store=SimpleNamespace(slot=f"HC0{n}"))
            self.assertEqual(DeliveryService.poll_offset(svc), (n-1)*6)
            svc.web = False
            self.assertEqual(DeliveryService.poll_offset(svc), 0)

    def test_retention_and_staging(self):
        db = Database(Config(secrets.token_urlsafe(24), self.temp))
        asyncio.run(db.start())
        asyncio.run(db.stop())
        for kind, count in (("manual",10),("upgrade",5),("rollback",5)):
            for _ in range(count):
                store.create(db, kind)
        before = store.inventory(db)
        self.assertEqual(Counter(f["kind"] for f in before), dict(manual=10,upgrade=3,rollback=3))
        with self.assertRaises(store.CapacityError):
            store.create(db)
        snap, blob = store.create(db, transient=True)
        self.assertTrue(blob)
        self.assertEqual(before, store.inventory(db))
        with patch.object(store, "MAX_BYTES", 1), self.assertRaises(store.CapacityError):
            store.create(db, "upgrade")
        with patch.object(store, "decrypt", side_effect=ValueError), self.assertRaises(ValueError):
            store.create(db, "rollback")
        with patch.object(store.shutil, "disk_usage", return_value=SimpleNamespace(free=1)), \
                self.assertRaises(store.CapacityError):
            store.create(db, "auto")
        self.assertEqual(before, store.inventory(db))
        manual = [f["name"] for f in before if f["kind"] == "manual"]
        for name in (manual[0], before[0]["name"]):
            with self.assertRaises(store.CapacityError):
                store.remove_manual(db, name)
        store.remove_manual(db, manual[-1])
        store.create(db)

    def test_export_age_and_incomplete_recovery(self):
        (self.temp/".hc").mkdir()
        with patch.object(m, "ROOT", self.temp):
            with self.assertRaises(RuntimeError):
                restore.manage("backup-age", [], self.temp)
            (self.temp/".hc/last-export").write_text('{"time":0}')
            with self.assertRaises(RuntimeError):
                restore.manage("backup-age", [], self.temp)
            with patch.object(m,"start") as start, self.assertRaises(RuntimeError):
                restore.release([])
            start.assert_not_called()

    def test_lost_source_six_databases(self):
        source = self.temp / "A"
        source.mkdir()
        config = source / ".hc"
        m.generate(config)
        for name, data in (("version", VERSION), ("build", BUILD), ("original-project", "-")):
            (config / name).write_text(data)
        shutil.copyfile(ROOT/"compose.vps.yml",source/"compose.vps.yml")
        seller = "998877665"
        overlay = m.overlay({"services":{}, "networks":{}}, "hc01", "standalone", seller)
        (config/"live.json").write_text(json.dumps(overlay))
        roots = {s:source/s for s in SLOTS}

        async def populate():
            for slot, root in roots.items():
                env = off.parse_env_text((config/(slot+".env")).read_text())
                seat = Store(root, slot, env["HC_CONTROL"], seller if slot == "HC01" else "")
                invite = await seat.change(dict(action="invite",label="test "+slot))
                await seat.login(dict(password=secrets.token_urlsafe(24),invitation=invite["invitation"]))
                for mock in ([True, False] if slot == "HC01" else [True]):
                    db = Database(Config(secrets.token_urlsafe(24), root, mock=mock, data_key=env["HC_DATA_KEY"]))
                    await db.start()
                    if not mock:
                        async with db.write() as sql:
                            sql.add(WebBinding(id=1,seller=seller,device="test",since=42))
                            (await sql.get(Account,1)).cookie=db.seal("fake-session")
                    await db.stop()
        asyncio.run(populate())
        ops = source/"ops"
        ops.mkdir()
        (ops/"ops_monitor.json").write_text("{}")
        (ops/"ops_audit.jsonl").write_text('{"action":"fixture"}')
        pw = secrets.token_urlsafe(24)
        out = off.build_offhost_files(source, roots, pw, self.temp/"transfer", ops_root=ops)
        data, keys = Path(out["bundle"]), Path(out["keys"])
        shutil.rmtree(source)
        target = self.temp/"B"
        target.mkdir()
        with self.assertRaises(InvalidTag):
            unpack(data, keys, "incorrect-password-for-fixture", target)
        with patch("app.restore_bundle.time.time",return_value=4000000000), self.assertRaises(ValueError):
            unpack(data, keys, pw)
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(unpack(data, keys, pw)["databases"],6)
        result = unpack(data, keys, pw, target)
        self.assertEqual(result["live"], ["HC01"])
        self.assertFalse(json.loads((target/"ops/ops_monitor.json").read_text())["heartbeat_url"])
        for file in (target/".hc").iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        for i in range(1,6):
            root = target/f"store{i}"
            self.assertTrue(json.loads((root/"membership.json").read_text())["paused"])
            with closing(sqlite3.connect(root/"mock/store.db")) as c:
                self.assertEqual(c.execute("SELECT count(*) FROM cards WHERE quarantine=1").fetchone(), (5,))
        with closing(sqlite3.connect(target/"store1/web/store.db")) as c:
            self.assertEqual(c.execute("SELECT since FROM web_binding").fetchone(),(0,))
            self.assertEqual(c.execute("SELECT cookie FROM account").fetchone(),("",))
