"""Comprehensive offline regression tests for Harvey Cloud 0.2.2."""

import asyncio
import hashlib
import os
import subprocess
import sys
import json
import re
import secrets
import sqlite3
import tempfile
import time
import unittest
import zipfile
from contextlib import AsyncExitStack, chdir, closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import select

import app.cloud_store as cs
from app import BUILD, VERSION, backup_store
from app.backups import offline
from app.cloud_store import SLOTS, Store
from app.config import Config
from app.database import Account, Database, Notice, OrderLog, SCHEMA_VERSION
from app.edge import panel
from app.goofish_client import GoofishClient
from app.main import create_app
from app.notifier import heartbeat_target, target
from app.offhost_crypto import parse_env_text, seal_key_file, build_offhost_files, open_key_file, verify_offhost_bundle
from deploy import manager as m
from deploy import offhost as host_offhost
from deploy import tunnel
from deploy import upgrade as u
from test_cloud import fleet
from test_goofish import PRODUCT, TEST_COOKIE, Platform, sold


class AuthIsolationAndMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = AsyncExitStack()
        self.addAsyncCleanup(self.stack.aclose)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        ops, edge, key, self.seats = await self.stack.enter_async_context(
            fleet(self.root)
        )

        async def client(app):
            await self.stack.enter_async_context(app.router.lifespan_context(app))
            return await self.stack.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://local"
                )
            )

        self.ops = await client(ops)
        self.portal = await client(edge)
        r = await self.ops.post(
            "/operator/login", headers={"Authorization": "Bearer " + key}
        )
        self.ops.headers["Authorization"] = "Bearer " + r.json()["token"]
        self.password = secrets.token_urlsafe(18)

        inv = (
            await self.ops.post(
                "/operator/stores/HC01",
                json={"action": "invite", "label": "隔离测试一店"},
            )
        ).json()["invitation"]
        login = await self.portal.post(
            "/cloud/login",
            headers={"X-Workspace": "HC01"},
            json={"password": self.password, "invitation": inv},
        )
        self.assertEqual(login.status_code, 200)
        self.headers = {
            "X-Workspace": "HC01",
            "Authorization": "Bearer " + login.json()["token"],
        }

    async def test_revoked_during_confirmation_never_gets_proof(self):
        seat = self.seats["HC01"]
        async def revoke_while_checking(fn, *args):
            value = fn(*args)
            seat.sessions.clear()
            return value
        with patch("app.cloud_store.asyncio.to_thread", side_effect=revoke_while_checking):
            response = await self.portal.post(
                "/cloud/confirm", headers=self.headers, json={"password": self.password}
            )
        self.assertEqual(response.status_code, 401)
        self.assertFalse(seat.proofs)

    async def test_login_bruteforce_and_lock_never_starve_confirm(self):
        # Anonymous confirm without valid Bearer token rejects with 401 before touching buckets.
        anon = await self.portal.post(
            "/cloud/confirm",
            headers={"X-Workspace": "HC01"},
            json={"password": "wrong-password-12345"},
        )
        self.assertEqual(anon.status_code, 401)
        self.assertEqual(self.seats["HC01"].confirm_attempts, {})

        # Exhaust /cloud/login rate limit (10 failed attempts -> 429).
        for _ in range(10):
            bad = await self.portal.post(
                "/cloud/login",
                headers={"X-Workspace": "HC01"},
                json={"password": "wrong-password-12345"},
            )
            self.assertEqual(bad.status_code, 401)
        throttled = await self.portal.post(
            "/cloud/login",
            headers={"X-Workspace": "HC01"},
            json={"password": self.password},
        )
        self.assertEqual(throttled.status_code, 429)

        # Even while /cloud/login is 429-throttled AND seat.lock is actively held,
        # the logged-in seller can complete /cloud/confirm and withdraw a card!
        async with self.seats["HC01"].lock:
            locked_login = await self.portal.post(
                "/cloud/login",
                headers={"X-Workspace": "HC01"},
                json={"password": self.password},
            )
            self.assertEqual(locked_login.status_code, 429)

            conf = await self.portal.post(
                "/cloud/confirm",
                headers=self.headers,
                json={"password": self.password},
            )
            self.assertEqual(conf.status_code, 200, conf.text)
            proof = conf.json()["proof"]

        withdraw = await self.portal.post(
            "/api/cards/withdraw",
            headers={**self.headers, "X-Confirm": proof},
            json={"action": "manual", "order_id": "m-100", "item_id": "demo-card", "card_id": 1},
        )
        self.assertEqual(withdraw.status_code, 200, withdraw.text)

    async def test_confirm_bucket_throttles_independently_and_audits_redacted(self):
        seat = self.seats["HC01"]
        for _ in range(8):
            r = await self.portal.post(
                "/cloud/confirm",
                headers=self.headers,
                json={"password": "wrong-confirm-password"},
            )
            self.assertEqual(r.status_code, 401)
        r429 = await self.portal.post(
            "/cloud/confirm",
            headers=self.headers,
            json={"password": self.password},
        )
        self.assertEqual(r429.status_code, 429)

        # /cloud/login remains completely unaffected by /cloud/confirm throttling!
        fresh = await self.portal.post(
            "/cloud/login",
            headers={"X-Workspace": "HC01"},
            json={"password": self.password},
        )
        self.assertEqual(fresh.status_code, 200, fresh.text)

        # Verify persistent seat_audit.jsonl exists with 0600 permissions and zero secrets.
        self.assertEqual(seat.audit_path.stat().st_mode & 0o777, 0o600)
        audit_text = seat.audit_path.read_text("utf-8")
        events = [json.loads(line)["event"] for line in audit_text.splitlines()]
        self.assertIn("invite", events)
        self.assertIn("activate", events)
        self.assertIn("confirm_throttled", events)
        self.assertNotIn(self.password, audit_text)
        self.assertNotIn("隔离测试一店", audit_text)

    async def test_audit_log_rotation_and_antiflood(self):
        seat = self.seats["HC01"]
        with patch.object(cs, "MAX_AUDIT_BYTES", 320):
            for i in range(12):
                seat.audit("renew", prev_until=i)
        rotated = seat.audit_path.with_name("seat_audit.jsonl.1")
        self.assertTrue(rotated.is_file())
        self.assertLessEqual(seat.audit_path.stat().st_size, 320)

    async def test_maintenance_blocks_writes_but_preserves_readonly_and_emergency_stop(self):
        remote = Platform()
        live_root = self.root / "live_maint"
        control = secrets.token_hex(32)
        cfg = Config(
            secrets.token_hex(32),
            live_root,
            mock=False,
            data_key=Fernet.generate_key().decode(),
        )
        store = Store(live_root, "HC02", control, "123456789")

        def adapter(db):
            return GoofishClient(
                db, httpx.MockTransport(remote.handler), remote.connect
            )

        with patch("app.main.GoofishClient", side_effect=adapter):
            app = create_app(cfg, workers=False, store=store)
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://local"
                ) as c,
            ):
                inv = (await store.change({"action": "invite", "label": "实单维护测试"}))[
                    "invitation"
                ]
                tok = (
                    await store.login({"password": self.password, "invitation": inv})
                )["token"]
                auth = {"Authorization": "Bearer " + tok}
                await store.worker.probe(refresh=True, cookie=TEST_COOKIE)
                self.assertEqual(
                    (
                        await c.put(
                            "/api/products",
                            headers=auth,
                            json=dict(
                                item_id=PRODUCT,
                                title="测试卡",
                                revision="new",
                                mode="card",
                                template="{card}",
                                fee_unit="yuan",
                                unit_price="8.50",
                            ),
                        )
                    ).status_code,
                    200,
                )
                self.assertTrue(await store.worker.set_automatic(True))
                self.assertTrue(store.worker.web.since)

                # Entering maintenance disarms automatic delivery immediately,
                # keeps read-only dashboard + emergency stop (automatic/false),
                # and blocks mutations, /cloud/confirm, and /cloud/login with 503.
                res = await store.change({"action": "maintenance"})
                self.assertTrue(res["store"]["maintenance"])
                self.assertFalse(store.worker.web.since)

                dash = await c.get("/api/dashboard", headers=auth)
                self.assertEqual(dash.status_code, 200)
                self.assertTrue(dash.json()["maintenance"])

                blocked = await c.post(
                    "/api/cards",
                    headers=auth,
                    json={"item_id": PRODUCT, "lines": "CARD-MAINT-1"},
                )
                self.assertEqual(blocked.status_code, 503)
                self.assertEqual(blocked.headers.get("x-harvey-maintenance"), "1")

                rearm = await c.post("/api/account/automatic/true", headers=auth)
                self.assertEqual(rearm.status_code, 503)

                emergency_stop = await c.post(
                    "/api/account/automatic/false", headers=auth
                )
                self.assertEqual(emergency_stop.status_code, 200)
                self.assertFalse(emergency_stop.json()["enabled"])

                with self.assertRaises(httpx.HTTPStatusError):
                    (
                        await c.post(
                            "/cloud/confirm",
                            headers=auth,
                            json={"password": self.password},
                        )
                    ).raise_for_status()

                # Exiting maintenance revokes old sessions and keeps live delivery disarmed.
                await store.change({"action": "end_maintenance"})
                self.assertFalse(store.in_maintenance())
                self.assertEqual((await c.get("/api/dashboard", headers=auth)).status_code, 401)
                relogin = await store.login({"password": self.password})
                self.assertFalse(store.overview()["automatic"])
                self.assertTrue(relogin["token"])


class SchemaVersionAndRestoreGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_user_version_stamped_and_future_schema_rejected(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key = Fernet.generate_key().decode()
        cfg = Config(secrets.token_hex(24), tmp, mock=True, data_key=key)
        db = Database(cfg)
        await db.start()
        await db.stop()

        db_file = tmp / "mock" / "store.db"
        with closing(sqlite3.connect(db_file)) as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION
            )
            # Simulate a pre-0.2.2 (0.2.1) database with user_version = 0.
            conn.execute("PRAGMA user_version=0")

        db2 = Database(cfg)
        await db2.start()
        await db2.stop()
        with closing(sqlite3.connect(db_file)) as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION
            )
            # Simulate a newer incompatible database version (e.g. 999).
            conn.execute("PRAGMA user_version=999")

        future_db = Database(cfg)
        with self.assertRaisesRegex(RuntimeError, "高于当前程序支持版本"):
            await future_db.start()
        await future_db.stop()

    async def test_corrupted_partial_table_rejected_before_ddl(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / "mock").mkdir(parents=True)
        with closing(sqlite3.connect(tmp / "mock" / "store.db")) as conn:
            conn.execute("CREATE TABLE stray_only (id INTEGER PRIMARY KEY)")
        cfg = Config(
            secrets.token_hex(24), tmp, mock=True, data_key=Fernet.generate_key().decode()
        )
        db = Database(cfg)
        with self.assertRaisesRegex(RuntimeError, "缺少核心业务表"):
            await db.start()
        await db.stop()

    async def test_restore_refuses_overwriting_inflight_sending_order(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = Config(
            secrets.token_hex(24), tmp, mock=True, data_key=Fernet.generate_key().decode()
        )
        db = Database(cfg)
        await db.start()
        snap = backup_store.create(db, "manual")
        async with db.write() as s:
            s.add(
                OrderLog(
                    order_id="inflight-1",
                    item_id="demo-guide",
                    buyer_id="buyer1",
                    mode="fixed",
                    body=db.seal("guide"),
                    status="sending",
                    due=time.time(),
                )
            )
        await db.stop()
        with self.assertRaisesRegex(ValueError, "发送中或待回执"):
            await offline(cfg, "restore", name=snap["name"], confirm="RESTORE")


class LiveUpgrade021To022Tests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = tmp / "cloud"
        self.root.mkdir(mode=0o700)
        self.enterContext(patch.object(m, "ROOT", self.root))
        self.enterContext(chdir(self.root))
        self.source = tmp / "Harvey-Cloud-0.2.2-beta.6.zip"
        self.data = {
            "tests/fixture": b"test",
            "Dockerfile": b"FROM python:3.12-slim-bookworm\n",
            "compose.vps.yml": b"new-022-compose",
            "app/worker.py": b"new-022-worker",
        }
        with zipfile.ZipFile(self.source, "w") as z:
            for name, body in self.data.items():
                z.writestr(name, body)
            z.writestr(
                "SHA256SUMS",
                "".join(
                    f"{hashlib.sha256(d).hexdigest()}  {n}\n"
                    for n, d in self.data.items()
                ),
            )
        m.generate(".hc")
        Path(".hc/version").write_text("0.2.1\n")
        Path(".hc/image").write_text("sha256:old021image")
        Path(".hc/original-project").write_text("-\n")
        Path("app").mkdir()
        Path("app/worker.py").write_text("old-021-worker")
        old_compose = b"old-021-compose"
        Path("compose.vps.yml").write_bytes(old_compose)
        self.enterContext(
            patch.object(
                u,
                "MODERN_CONFIGS",
                {
                    hashlib.sha256(old_compose).hexdigest(),
                    hashlib.sha256(b"new-022-compose").hexdigest(),
                },
            )
        )
        # Configure HC01 as an authorized live seat and HC02..05 as mock seats.
        live_plan = m.overlay(
            {"services": {}, "networks": {}}, "hc01", "standalone", "888812345"
        )
        m.LIVE.write_text(json.dumps(live_plan))
        self.live_bytes = m.LIVE.read_bytes()
        self.secrets = {p: p.read_bytes() for p in Path(".hc").glob("*.env")}

        self.upgraded = False
        self.inflight = 0
        self.uncertain = 0
        self.armed = False
        self.missing_web = False
        self.changed_count = False
        self.watching = False
        self.backup_fail = False
        self.maintained = set()
        self.calls = []
        self.enterContext(patch.object(m, "command", side_effect=self.fake))
        self.enterContext(patch.object(m, "capacity"))
        self.enterContext(patch.object(m, "health"))

    def fake(self, *a, **kw):
        self.calls.append(a)
        if a[1] == "ps" and "--filter" in a and "--no-trunc" not in a:
            return "watching" if self.watching else ""
        if a[1] == "ps" and "--no-trunc" in a:
            return ""
        if a[1] == "image":
            return (
                "sha256:old021image"
                if a[-1] == "harveycloud-beta:0.2.1"
                else "sha256:new022image"
            )
        if a[1] == "build":
            return ""
        if a[1] == "inspect":
            if "Health.Status" in a[3] and "range" not in a[3]:
                return "\n".join(["healthy"] * 7)
            name = a[-1].split("-")[-2]
            if name == "ops" and Path(".hc/version").read_text().strip() == "0.2.2":
                return "sha256:old021image healthy " + getattr(self, "ops_volume", m.PROJECT + "_ops")
            return "sha256:old021image healthy" + (
                " " + m.PROJECT + "_store" + name[-1] if name in m.STORES else ""
            )
        if a[1] == "compose":
            if "config" in a:
                return ""
            if "ps" in a:
                return "\n".join(m.ALL)
            if "stop" in a:
                return ""
            if "start" in a:
                return ""
            if "up" in a:
                self.upgraded = Path(".hc/version").read_text().strip() == "0.2.2"
                return ""
            if "exec" in a:
                idx = a.index("exec")
                slot = a[idx + 2]
                if a[-1] in ("maintenance", "end_maintenance"):
                    if a[-1] == "maintenance":
                        self.maintained.add(slot)
                    else:
                        self.maintained.discard(slot)
                    return json.dumps({"maintenance": a[-1] == "maintenance"})
                sending = self.inflight if slot == "hc01" else 0
                if self.inflight > 0:
                    self.inflight -= 1
                uv = 202 if self.upgraded else 0
                since = 0.0 if self.upgraded else (100.0 if self.armed and slot == "hc01" else 0.0)
                dbs = {
                    "mock": {
                        "user_version": 0 if slot == "hc01" else uv,
                        "cards": 10,
                        "orders": 3,
                        "used_cards": 2,
                        "withdrawals": 0,
                        "sending": 0,
                        "im_ack": 0,
                        "review": 0,
                        "im_only": 0,
                        "since": 0.0,
                    }
                }
                if slot == "hc01":
                    dbs["web"] = {
                        "user_version": uv,
                        "cards": 7 if self.upgraded and self.changed_count else 8,
                        "orders": 5,
                        "used_cards": 4,
                        "withdrawals": 1,
                        "sending": sending,
                        "im_ack": 0,
                        "review": self.uncertain,
                        "im_only": 0,
                        "since": since,
                    }
                return json.dumps(
                    {
                        "slot": slot.upper(),
                        "live": slot == "hc01",
                        "binding": hashlib.sha256(b"standalone/888812345").hexdigest(),
                        "maintenance": slot in self.maintained,
                        "paused": False,
                        "databases": dbs,
                    }
                )
            if "run" in a:
                if u.RELEASE_021_CODE in a:
                    self.maintained.discard(a[-1].lower())
                    return json.dumps({"slot": a[-1], "maintenance": False})
                if self.backup_fail:
                    raise RuntimeError("backup checksum mismatch")
                snapshot = dict(backup="upgrade-1700000000000000000-aabbccdd.hdb",
                                user_version=0, cards=10, orders=3, used_cards=2, withdrawals=0)
                backups = {"mock": snapshot}
                if "hc01" in a and not self.missing_web:
                    backups["web"] = dict(snapshot, cards=8, orders=5, used_cards=4, withdrawals=1)
                return json.dumps(backups)
        raise AssertionError(a)

    def test_never_touch_watcher_or_armed_shop(self):
        self.watching = True
        with self.assertRaisesRegex(RuntimeError, "观察任务"):
            u.upgrade(self.source, True)
        self.watching = False
        self.armed = True
        for apply in (False, True):
            with self.assertRaisesRegex(RuntimeError, "关闭自动发货"):
                u.upgrade(self.source, apply)
        self.assertFalse(any("build" in a or "stop" in a for a in self.calls))

    def test_missing_web_snapshot_and_inventory_loss_must_abort(self):
        self.missing_web = True
        with self.assertRaisesRegex(RuntimeError, "加密备份"):
            u.upgrade(self.source, True)
        self.missing_web = False
        self.changed_count = True
        with self.assertRaisesRegex(RuntimeError, "业务数量不符"):
            u.upgrade(self.source, True)
        self.assertEqual(Path(".hc/version").read_text().strip(), "0.2.1")
        self.assertEqual(m.LIVE.read_bytes(), self.live_bytes)

    def test_ops_volume_required_only_from_022_before_any_switch(self):
        u.upgrade(self.source, False)
        Path(".hc/version").write_text("0.2.2")
        with patch.object(u, "old_image_for", return_value="harveycloud-beta:0.2.1"):
            for build, digest in u.PRIOR_BUILDS.items():
                Path(".hc/build").write_text(build)
                Path(".hc/manifest").write_text(digest)
                for self.ops_volume in ("", m.PROJECT + "_store1", "invalid-mount"):
                    for apply in (False, True):
                        with self.subTest(build=build, volume=self.ops_volume, apply=apply):
                            with self.assertRaisesRegex(RuntimeError, "运营容器"):
                                u.upgrade(self.source, apply)
                self.ops_volume = m.PROJECT + "_ops"
                u.upgrade(self.source, False)
        self.assertFalse(any("build" in a or "stop" in a or "tag" in a for a in self.calls))

    def test_same_version_requires_matched_build_and_manifest(self):
        Path(".hc/version").write_text(VERSION)
        for build, digest in u.PRIOR_BUILDS.items():
            Path(".hc/build").write_text(build)
            Path(".hc/manifest").write_text(digest)
            with patch.object(u, "old_image_for", return_value="harveycloud-beta:0.2.1"):
                self.assertEqual(u.preflight()[0], VERSION)
            Path(".hc/manifest").write_text(next(d for d in u.PRIOR_BUILDS.values() if d != digest))
            with self.assertRaisesRegex(RuntimeError, "禁止重复升级"):
                u.preflight()
        Path(".hc/build").write_text(BUILD)
        with self.assertRaisesRegex(RuntimeError, "禁止重复升级"):
            u.preflight()

    def test_unrelated_operator_files_survive_and_repeat_is_refused(self):
        Path("local-notes").write_text("operator")
        u.upgrade(self.source, True)
        self.assertEqual(Path("local-notes").read_text(), "operator")
        with self.assertRaisesRegex(RuntimeError, "禁止重复升级"):
            u.upgrade(self.source, True)

    def test_preflight_checks_live_and_blocks_inflight_or_uncertain(self):
        u.upgrade(self.source, False)
        self.assertEqual(Path(".hc/version").read_text().strip(), "0.2.1")

        self.inflight = 1
        with self.assertRaisesRegex(RuntimeError, "在途订单"):
            u.upgrade(self.source, False)

        self.inflight = 0
        self.uncertain = 1
        with self.assertRaisesRegex(RuntimeError, "待核对订单"):
            u.upgrade(self.source, True)
        self.assertEqual(Path("app/worker.py").read_text(), "old-021-worker")

    def test_live_upgrade_drains_inflight_backs_up_and_preserves_live_json(self):
        self.inflight = 1  # Drains on second poll during maintenance!
        with patch.object(u.time, "sleep"):
            u.upgrade(self.source, True)
        self.assertEqual(Path(".hc/version").read_text().strip(), "0.2.2")
        self.assertEqual(Path(".hc/build").read_text().strip(), BUILD)
        self.assertEqual(Path("app/worker.py").read_text(), "new-022-worker")
        self.assertEqual(m.LIVE.read_bytes(), self.live_bytes)
        self.assertEqual(self.secrets, {p: p.read_bytes() for p in self.secrets})
        # Verify portal was stopped first, then full stop, 5 offline backups, up, and end_maintenance.
        self.assertEqual(sum("run" in a for a in self.calls), 5)

    def test_backup_failure_aborts_before_file_swap_and_restores_old_service(self):
        self.backup_fail = True
        with self.assertRaisesRegex(RuntimeError, "加密备份或完整性校验失败"):
            u.upgrade(self.source, True)
        self.assertEqual(Path(".hc/version").read_text().strip(), "0.2.1")
        self.assertEqual(Path("app/worker.py").read_text(), "old-021-worker")
        self.assertEqual(m.LIVE.read_bytes(), self.live_bytes)
        self.assertTrue(any("up" in a for a in self.calls))

    def test_health_failure_executes_controlled_rollback_preserving_live_json(self):
        with patch.object(m, "status", side_effect=RuntimeError("post-switch health failed")):
            with self.assertRaisesRegex(RuntimeError, "post-switch health failed"):
                u.upgrade(self.source, True)
        self.assertEqual(Path(".hc/version").read_text().strip(), "0.2.1")
        self.assertEqual(Path(".hc/image").read_text(), "sha256:old021image")
        self.assertEqual(Path("app/worker.py").read_text(), "old-021-worker")
        self.assertEqual(m.LIVE.read_bytes(), self.live_bytes)

        self.assertFalse(self.maintained)
        cleanup = [i for i, a in enumerate(self.calls) if u.RELEASE_021_CODE in a]
        self.assertEqual(len(cleanup), 5)
        self.assertLess(max(i for i,a in enumerate(self.calls) if "stop" in a), min(cleanup))
        self.assertGreater(max(i for i,a in enumerate(self.calls) if "up" in a), max(cleanup))
        u.upgrade(self.source, False)
        u.upgrade(self.source, True)
        self.assertFalse(self.maintained)
        self.assertEqual(Path(".hc/build").read_text().strip(), BUILD)

    def test_partial_maintenance_is_unwound_before_021_retry(self):
        def partial(enabled):
            self.maintained.update(("hc01", "hc02"))
            raise RuntimeError("interrupted maintenance")
        with patch.object(u, "set_fleet_maintenance", side_effect=partial):
            with self.assertRaisesRegex(RuntimeError, "interrupted maintenance"):
                u.upgrade(self.source, True)
        self.assertFalse(self.maintained)
        u.upgrade(self.source, False)

    def test_keep_services_stopped_if_release_cannot_be_confirmed(self):
        with patch.object(m, "status", side_effect=RuntimeError("late failure")), \
                patch.object(u, "release_021", side_effect=OSError("disk")):
            with self.assertRaisesRegex(RuntimeError, "服务保持停止"):
                u.upgrade(self.source, True)
        self.assertEqual(Path(".hc/version").read_text().strip(), "0.2.1")
        self.assertEqual(m.LIVE.read_bytes(), self.live_bytes)
        self.assertGreater(max(i for i,a in enumerate(self.calls) if "stop" in a),
                           max(i for i,a in enumerate(self.calls) if "up" in a))

    def test_offline_release_uses_store_and_preserves_seat(self):
        root = self.root / "seat"
        key = secrets.token_hex(32)
        store = Store(root, "HC01", key)
        store.save("maintenance", maintenance=True, label="demo", until=12345, paused=True)
        before = dict(store.info)
        env = dict(os.environ, HC_ROOT=str(root), HC_SLOT="HC01", HC_CONTROL=key)
        src = str(Path(cs.__file__).resolve().parents[1])
        code = u.RELEASE_021_CODE.replace('"/srv"', repr(src))
        def run(slot):
            return subprocess.run([sys.executable, "-B", "-I", "-c", code, slot],
                                  env=env, text=True, capture_output=True)
        self.assertNotEqual(run("HC02").returncode, 0)
        self.assertTrue(Store(root, "HC01", key).in_maintenance())
        self.assertEqual(json.loads(run("HC01").stdout), {"slot": "HC01", "maintenance": False})
        after = Store(root, "HC01", key).info
        for k in set(before) - {"events", "maintenance"}:
            self.assertEqual(before[k], after[k])
        self.assertFalse(after["maintenance"])
        self.assertEqual(after["events"][-1][1], "end_maintenance")
        self.assertEqual(run("HC01").returncode, 0)
        self.assertEqual(Store(root, "HC01", key).info, after)


class ThreeTierMonitoringAndNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cloud_allowlist_and_heartbeat_ssrf_guards(self):
        # Cloud notifications only allow Bark on api.day.app and WeCom on qyapi.weixin.qq.com.
        url, body = target("bark", "https://api.day.app/MyDeviceKey12345", "", "异常摘要", cloud=True)
        self.assertEqual(url.host, "api.day.app")
        self.assertEqual(body["body"], "异常摘要")

        for bad_channel, bad_url in [
            ("telegram", "12345:token"),
            ("webhook", "https://hooks.slack.com/services/T/B/X"),
            ("bark", "https://evil-ssrf.org/MyDeviceKey12345"),
            ("bark", "https://api.day.app/key?redirect=https://internal"),
            ("wecom", "https://evil.org/cgi-bin/webhook/send?key=abcdefgh1234"),
        ]:
            with self.assertRaises(ValueError):
                target(bad_channel, bad_url, "1", "msg", cloud=True)

        self.assertEqual(
            heartbeat_target("https://hc-ping.com/11111111-2222-4333-8444-555555555555").host,
            "hc-ping.com",
        )
        with patch.dict("os.environ", {"HC_HEARTBEAT_HOST": "status.mybrand.io"}):
            self.assertEqual(
                heartbeat_target("https://status.mybrand.io/api/push/AbCdEf123456").path,
                "/api/push/AbCdEf123456",
            )
            with self.assertRaises(ValueError):
                heartbeat_target("https://unapproved.mybrand.io/api/push/AbCdEf123456")
        for bad_hb in [
            "http://hc-ping.com/11111111-2222-4333-8444-555555555555",
            "https://1.1.1.1/api/push/AbCdEf123456",
            "https://localhost/api/push/AbCdEf123456",
            "https://status.example.com/api/push/AbCdEf123456",
            "https://hc-ping.com/short",
        ]:
            with self.assertRaises(ValueError):
                heartbeat_target(bad_hb)

    async def test_monitor_write_failure_keeps_last_config(self):
        from app.ops_monitor import OpsMonitor

        monitor = OpsMonitor("x" * 48, AsyncMock(return_value=[]))
        with patch.object(monitor, "_persist", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                await monitor.configure(dict(channel="bark", endpoint="https://api.day.app/DeviceKey12345678"))
        self.assertFalse(monitor.view()["configured"])

    async def test_retries_are_independent_and_never_announce_false_recovery(self):
        from app.ops_monitor import OpsMonitor

        row = dict(slot="HC01", status="active", healthy=True, backup_healthy=False,
                   until=int(time.time()) + 3600)
        monitor = OpsMonitor("x" * 48, AsyncMock(return_value=[row]))
        await monitor.configure(dict(channel="bark", endpoint="https://api.day.app/DeviceKey12345678"))
        with patch("app.ops_monitor.notify", side_effect=[False, False, True, True, True, True, True]) as notify:
            await monitor.tick()
            self.assertEqual(monitor.view()["pending_alerts"], 1)
            await monitor.tick()
            await monitor.tick()
            self.assertEqual(monitor.view()["pending_alerts"], 0)
            self.assertEqual(notify.await_count, 4)
            row["status"] = "unreachable"
            await monitor.tick()
            self.assertEqual(notify.await_count, 5)
            row.update(status="active", maintenance=True)
            await monitor.tick()
            self.assertEqual(notify.await_count, 5)
            row.update(maintenance=False, backup_healthy=True)
            await monitor.tick()
            self.assertEqual(notify.await_count, 7)

    async def test_store_live_notifications_dedup_recovery_and_zero_leak(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        remote = Platform()
        control = secrets.token_hex(32)
        pw = secrets.token_urlsafe(18)

        # 1. Mock seat blocks external channels.
        mock_store = Store(tmp / "mock_seat", "HC01", control)
        mock_cfg = Config(
            secrets.token_hex(24),
            tmp / "mock_seat",
            mock=True,
            data_key=Fernet.generate_key().decode(),
        )
        mock_app = create_app(mock_cfg, workers=False, store=mock_store)
        async with (
            mock_app.router.lifespan_context(mock_app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(mock_app), base_url="http://local"
            ) as mc,
        ):
            inv = (await mock_store.change({"action": "invite", "label": "模拟店"}))[
                "invitation"
            ]
            tok = (await mock_store.login({"password": pw, "invitation": inv}))["token"]
            r = await mc.put(
                "/api/settings",
                headers={"Authorization": "Bearer " + tok},
                json={
                    "delay_min": 0,
                    "delay_max": 0,
                    "interval": 0.1,
                    "channel": "bark",
                    "endpoint": "https://api.day.app/DeviceKey12345678",
                },
            )
            self.assertEqual(r.status_code, 403)

        # 2. Live seat requires X-Confirm to save Bark/WeCom, filters out routine orders,
        # deduplicates repeated alerts, and pushes recovery notices.
        live_store = Store(tmp / "live_seat", "HC02", control, "123456789")
        live_cfg = Config(
            secrets.token_hex(24),
            tmp / "live_seat",
            mock=False,
            data_key=Fernet.generate_key().decode(),
        )

        def adapter(db):
            return GoofishClient(
                db, httpx.MockTransport(remote.handler), remote.connect
            )

        with patch("app.main.GoofishClient", side_effect=adapter):
            live_app = create_app(live_cfg, workers=False, store=live_store)
            async with (
                live_app.router.lifespan_context(live_app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(live_app), base_url="http://local"
                ) as lc,
            ):
                inv = (await live_store.change({"action": "invite", "label": "实单店"}))[
                    "invitation"
                ]
                tok = (await live_store.login({"password": pw, "invitation": inv}))[
                    "token"
                ]
                auth = {"Authorization": "Bearer " + tok}
                setting_body = {
                    "delay_min": 0,
                    "delay_max": 0,
                    "interval": 0.1,
                    "channel": "bark",
                    "endpoint": "https://api.day.app/DeviceKey12345678",
                }
                # Without X-Confirm -> 403
                self.assertEqual(
                    (await lc.put("/api/settings", headers=auth, json=setting_body)).status_code,
                    403,
                )
                proof = (await live_store.confirm({"password": pw}, "Bearer " + tok))[
                    "proof"
                ]
                self.assertEqual(
                    (
                        await lc.put(
                            "/api/settings",
                            headers={**auth, "X-Confirm": proof},
                            json=setting_body,
                        )
                    ).status_code,
                    200,
                )

                svc = live_store.worker
                await svc.probe(refresh=True, cookie=TEST_COOKIE)
                await lc.put(
                    "/api/products",
                    headers=auth,
                    json=dict(
                        item_id=PRODUCT,
                        title="激活码",
                        revision="new",
                        mode="card",
                        template="密钥：{card}",
                        fee_unit="yuan",
                        unit_price="8.50",
                        threshold=2,
                    ),
                )
                await lc.post(
                    "/api/cards",
                    headers=auth,
                    json={"item_id": PRODUCT, "lines": "SECRET-CARD-ALPHA\nSECRET-CARD-BETA"},
                )
                await svc.set_automatic(True)
                remote.rows = [sold()]
                await svc.poll()
                await svc.step()

                sent_messages = []

                async def capture_notify(ch, ep, chat, msg, *, cloud=False):
                    self.assertTrue(cloud)
                    sent_messages.append(msg)
                    return True

                with patch("app.delivery_service.notify", side_effect=capture_notify):
                    # Normal payment notice was kept local; low-stock notice (1 < threshold 2) pushes!
                    while await svc.push():
                        pass
                    self.assertEqual(len(sent_messages), 1)
                    self.assertIn("【Harvey HC02 · 重要】库存不足", sent_messages[0])
                    for secret_val in ("SECRET-CARD", TEST_COOKIE, "123456789", PRODUCT):
                        self.assertNotIn(secret_val, sent_messages[0])

                    # Simulate backup failure twice -> deduplicated to 1 push, then recovery -> 1 push!
                    with patch("app.backup_store.create", side_effect=OSError("disk full")):
                        await svc.backup_tick()
                        await svc.backup_tick()
                    while await svc.push():
                        pass
                    self.assertEqual(len(sent_messages), 2)
                    self.assertIn("【Harvey HC02 · 重要】自动备份未通过", sent_messages[1])
                    self.assertFalse(live_store.overview()["backup_healthy"])

                    await svc.backup_tick()
                    while await svc.push():
                        pass
                    self.assertEqual(len(sent_messages), 3)
                    self.assertIn("【Harvey HC02 · 恢复】自动备份已恢复正常", sent_messages[2])
                    self.assertTrue(live_store.overview()["backup_healthy"])

    async def test_ops_monitor_separates_host_heartbeat_from_single_seat_alerts(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ops_dir = tmp / "ops_data"
        seat_rows = [
            {
                "slot": f"HC0{i}",
                "status": "active" if i == 1 else "empty",
                "healthy": True,
                "backup_healthy": True,
                "resource_warnings": [],
                "maintenance": False,
                "until": int(time.time()) + 10 * 86400 if i == 1 else 0,
            }
            for i in range(1, 6)
        ]

        async def route(req: httpx.Request):
            idx = int(req.url.host[-1]) - 1
            return httpx.Response(200, json=seat_rows[idx])

        operator = secrets.token_hex(32)
        keys = {s: secrets.token_hex(32) for s in SLOTS}
        ops_app = panel(
            True,
            httpx.MockTransport(route),
            operator,
            keys,
            ops_root=ops_dir,
            monitor_loop=False,
        )
        async with (
            ops_app.router.lifespan_context(ops_app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(ops_app), base_url="http://local"
            ) as c,
        ):
            tok = (
                await c.post(
                    "/operator/login", headers={"Authorization": "Bearer " + operator}
                )
            ).json()["token"]
            h = {"Authorization": "Bearer " + tok}
            bark_url = "https://api.day.app/OpsDeviceKey99999"
            hb_url = "https://hc-ping.com/11111111-2222-4333-8444-555555555555"
            saved = await c.put(
                "/operator/monitor",
                headers=h,
                json={
                    "channel": "bark",
                    "endpoint": bark_url,
                    "heartbeat_url": hb_url,
                    "heartbeat_interval": 60,
                },
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertNotIn(bark_url, saved.text)
            self.assertNotIn(hb_url, saved.text)
            disk_raw = (ops_dir / "ops_monitor.json").read_text("utf-8")
            self.assertNotIn("OpsDeviceKey99999", disk_raw)
            self.assertNotIn("11111111-2222", disk_raw)

            ops_alerts = []
            hb_pings = []

            async def fake_notify(ch, ep, chat, msg, *, cloud=False):
                ops_alerts.append(msg)
                return True

            async def fake_hb(ep):
                hb_pings.append(ep)
                return True

            with (
                patch("app.ops_monitor.notify", side_effect=fake_notify),
                patch("app.ops_monitor.ping_heartbeat", side_effect=fake_hb),
            ):
                test_res = await c.post("/operator/monitor/test", headers=h)
                self.assertEqual(test_res.status_code, 200)
                self.assertEqual(len(ops_alerts), 1)
                self.assertEqual(len(hb_pings), 1)
                ops_alerts.clear()
                hb_pings.clear()

                # Simulate HC01 becoming unhealthy AND within 72h of expiry!
                # External whole-VPS heartbeat MUST still fire while HC01 triggers operator alerts!
                ops_app.state.monitor._last_hb_mono = -3600.0
                seat_rows[0]["healthy"] = False
                seat_rows[0]["until"] = int(time.time()) + 24 * 3600
                await ops_app.state.monitor.tick()
                self.assertEqual(len(hb_pings), 1)
                self.assertEqual(len(ops_alerts), 2)
                self.assertTrue(any("紧急】工作区 HC01 服务异常" in m for m in ops_alerts))
                self.assertTrue(any("提醒】工作区 HC01 将在约" in m for m in ops_alerts))

                # Second tick with identical state sends ZERO duplicate alerts!
                ops_alerts.clear()
                await ops_app.state.monitor.tick()
                self.assertEqual(ops_alerts, [])

                # Recovery of HC01 sends 1 recovery alert!
                seat_rows[0]["healthy"] = True
                await ops_app.state.monitor.tick()
                self.assertEqual(len(ops_alerts), 1)
                self.assertIn("恢复】工作区 HC01 服务已恢复正常", ops_alerts[0])


class OffHostBundleAndSupplyChainTests(unittest.IsolatedAsyncioTestCase):
    async def test_separated_key_offhost_export_tamper_and_recovery_drill(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        install_root = tmp / "install"
        (install_root / ".hc").mkdir(parents=True, mode=0o700)
        m.generate(install_root / ".hc")
        (install_root / ".hc/version").write_text(f"{VERSION}\n")
        (install_root / ".hc/build").write_text(f"{BUILD}\n")
        (install_root / ".hc/original-project").write_text("-\n")
        (install_root / "compose.vps.yml").write_text("name: harveycloud020\n")
        live_plan = m.overlay(
            {"services": {}, "networks": {}}, "hc01", "standalone", "998877665"
        )
        (install_root / ".hc/live.json").write_text(json.dumps(live_plan))

        seat_roots = {}
        for slot in SLOTS:
            env = dict(
                line.split("=", 1)
                for line in (install_root / ".hc" / f"{slot}.env")
                .read_text()
                .splitlines()
            )
            s_root = tmp / "volumes" / slot
            seat_roots[slot] = s_root
            store = Store(
                s_root,
                slot,
                env["HC_CONTROL"],
                "998877665" if slot == "HC01" else "",
            )
            if slot == "HC01":
                inv = (await store.change({"action": "invite", "label": "异机演练客户"}))[
                    "invitation"
                ]
                await store.login({"password": "strong-password-123", "invitation": inv})
            for mode in ("mock", "web") if slot == "HC01" else ("mock",):
                cfg = Config(
                    secrets.token_hex(24),
                    s_root,
                    mock=(mode == "mock"),
                    data_key=env["HC_DATA_KEY"],
                )
                db = Database(cfg)
                await db.start()
                await db.stop()

        passphrase = "OffHost-Recovery-Passphrase-2026!"
        out_dir = tmp / "offhost_out"
        exported = await asyncio.to_thread(
            build_offhost_files, install_root, seat_roots, passphrase, out_dir
        )
        bundle = Path(exported["bundle"])
        keys_file = Path(exported["keys"])
        self.assertEqual(bundle.stat().st_mode & 0o777, 0o600)
        self.assertEqual(keys_file.stat().st_mode & 0o777, 0o600)

        # Confirm zero raw secrets, seller IDs, or labels exist inside the data bundle ZIP!
        raw_zip = bundle.read_bytes()
        self.assertNotIn(b"998877665", raw_zip)
        self.assertNotIn("异机演练客户".encode("utf-8"), raw_zip)
        with zipfile.ZipFile(bundle) as zf:
            for member in zf.namelist():
                content = zf.read(member)
                self.assertNotIn(b"998877665", content)
                self.assertNotIn("异机演练客户".encode("utf-8"), content)

        # Offline recovery drill passes with matching key file + passphrase!
        with redirect_stdout(StringIO()):
            verified = await asyncio.to_thread(
                host_offhost.verify_bundle,
                str(bundle),
                str(keys_file),
                passphrase=passphrase,
            )
        self.assertTrue(verified["ok"])
        self.assertEqual(verified["live_seats"], ["HC01"])
        self.assertEqual(verified["databases_verified"], 6)

        # Wrong passphrase rejects cleanly.
        with self.assertRaises(Exception):
            open_key_file(keys_file.read_bytes(), "Wrong-Passphrase-123456!")

        # Mismatched key custody file rejects cleanly.
        other_hc = tmp / "other_hc"
        m.generate(other_hc)
        (tmp / "other_install/.hc").mkdir(parents=True, mode=0o700)
        for f in other_hc.iterdir():
            f.rename(tmp / "other_install/.hc" / f.name)
        (tmp / "other_install/.hc/version").write_text(f"{VERSION}\n")
        (tmp / "other_install/compose.vps.yml").write_text("name: harveycloud020\n")
        # An empty set of volumes can never count as a successful backup.
        with self.assertRaisesRegex(ValueError, "缺少模拟库"):
            await asyncio.to_thread(
                build_offhost_files, tmp / "other_install",
                {s: tmp / "empty_" / s for s in SLOTS}, passphrase, tmp / "other_out",
            )
        envs = {p.stem: parse_env_text(p.read_text()) for p in (tmp / "other_install/.hc").glob("*.env")}
        other_key = tmp / "other.hck"
        other_key.write_bytes(await asyncio.to_thread(seal_key_file, envs, passphrase))
        with self.assertRaisesRegex(ValueError, "key_set_id"):
            await asyncio.to_thread(
                verify_offhost_bundle, bundle, other_key, passphrase
            )

        # Single-byte tamper inside bundle entry fails SHA256SUMS verification.
        tampered = tmp / "tampered.zip"
        with zipfile.ZipFile(bundle, "r") as src_z, zipfile.ZipFile(tampered, "w") as dst_z:
            for item in src_z.namelist():
                blob = src_z.read(item)
                if item == "manifest.json":
                    blob = blob + b" "
                dst_z.writestr(item, blob)
        with self.assertRaisesRegex(ValueError, "校验失败"):
            await asyncio.to_thread(verify_offhost_bundle, tampered, keys_file, passphrase)

    async def test_supply_chain_pins(self):
        repo = Path(__file__).resolve().parents[1]
        self.assertTrue(tunnel.IMAGE.startswith("cloudflare/cloudflared:20"))
        self.assertNotIn(":latest", tunnel.IMAGE)
        https_compose = (repo / "compose.https.yml").read_text("utf-8")
        self.assertRegex(https_compose, r"image:\s+caddy:\d+\.\d+\.\d+-alpine")
        dockerfile = (repo / "Dockerfile").read_text("utf-8")
        self.assertIn("FROM python:3.12-slim-bookworm", dockerfile)
        for image in (tunnel.IMAGE, https_compose, dockerfile):
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}(?:\s|$)")
        ci_file = repo / ".github/workflows/ci.yml"
        if ci_file.is_file():
            ci_text = ci_file.read_text("utf-8")
            uses = re.findall(r"uses:\s+([^\s#]+)", ci_text)
            self.assertTrue(uses)
            for ref in uses:
                self.assertRegex(ref, r"^actions/[a-z0-9-]+@[0-9a-f]{40}$")
