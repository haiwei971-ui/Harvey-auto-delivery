"""Withdrawal, concurrency and database recovery on synthetic inventory."""

import asyncio
import sqlite3
from contextlib import closing
import unittest
from unittest.mock import patch

from app.backup_store import check
from app.backups import offline
from app.database import OrderLog, RecoveryBlock, Withdrawal
from test_goofish import DirectFixture, KEY, ORDER, PRODUCT, sold


class Withdrawals(DirectFixture, unittest.IsolatedAsyncioTestCase):
    async def prepare(self):
        await self.enable()
        self.path = "/api/cards/withdraw"
        self.payload = dict(item_id=PRODUCT, card_id=1, action="manual", order_id=ORDER)

    async def test_export_is_readonly_then_manual_handoff(self):
        await self.prepare()
        await self.svc.set_automatic(False)
        self.remote.rows = [sold()]
        await self.svc.poll()
        exp = await self.c.post("/api/cards/export", params={"item_id": PRODUCT})
        self.assertIn(KEY, exp.text.splitlines())
        self.assertEqual((await self.dash())["stock"], 2)
        result = await self.c.post(self.path, json=self.payload)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["code"], KEY)
        self.assertFalse(self.remote.sent or self.remote.consign)
        self.assertTrue(await self.svc.set_automatic(True))
        self.remote.rows.insert(0, sold("77770012"))
        await self.svc.poll()
        await self.svc.step()
        self.assertEqual(self.remote.sent, ["code extra"])
        self.assertEqual((await self.dash())["stock"], 0)
        self.assertEqual(
            (
                await self.c.post(
                    "/api/cards/export", params={"item_id": PRODUCT, "status": "all"}
                )
            ).text,
            "extra\n",
        )
        self.assertEqual(
            (
                await self.c.post("/api/cards", json={"item_id": PRODUCT, "lines": KEY})
            ).json()["added"],
            0,
        )
        view = await self.c.get("/api/cards", params={"item_id": PRODUCT})
        self.assertNotIn(KEY, view.text)
        self.assertEqual(view.json()[-1]["status"], "manual")

    async def test_replay_same_request_vs_second_card(self):
        await self.prepare()
        responses = await asyncio.gather(
            *(self.c.post(self.path, json=self.payload) for _ in range(3))
        )
        self.assertEqual(
            sorted(r.json()["duplicate"] for r in responses), [False, True, True]
        )
        self.assertEqual(
            (
                await self.c.post(self.path, json={**self.payload, "card_id": 2})
            ).status_code,
            409,
        )
        self.assertEqual((await self.dash())["stock"], 1)
        await self.close()
        await self.start()
        self.remote.rows = [sold()]
        await self.svc.poll()
        await self.svc.step()
        self.assertFalse(self.remote.sent or self.remote.consign)
        async with self.svc.db.session() as s:
            self.assertIsNone(await s.get(OrderLog, ORDER))
            self.assertIsNotNone(await s.get(RecoveryBlock, ("order", ORDER)))
            self.assertIsNotNone(await s.get(Withdrawal, 1))

    async def test_void_by_code_and_old_snapshot(self):
        await self.prepare()
        snapshot = (await self.c.post("/api/backups")).json()["name"]
        payload = dict(item_id=PRODUCT, code=KEY, action="void")
        for repeat in (False, True):
            result = await self.c.post(self.path, json=payload)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["duplicate"], repeat)
            self.assertNotIn(KEY, result.text)
        self.assertEqual(
            (await self.c.post(self.path, json=self.payload)).status_code, 409
        )
        self.assertEqual((await self.c.post("/api/backups")).status_code, 200)
        await self.close()
        try:
            await offline(self.cfg, "restore", name=snapshot, confirm="RESTORE")
            with self.assertRaises(ValueError):
                await offline(self.cfg, "release", ids=[1], confirm="VERIFIED")
        finally:
            await self.start()
        rows = (await self.c.get("/api/cards", params={"item_id": PRODUCT})).json()
        self.assertEqual(rows[-1]["status"], "blocked")

    async def test_backup_rejects_withdrawal_without_order_block(self):
        await self.prepare()
        self.assertEqual(
            (await self.c.post(self.path, json=self.payload)).status_code, 200
        )
        db = self.svc.db
        with (
            closing(sqlite3.connect(db.root / "store.db")) as source,
            closing(sqlite3.connect(":memory:")) as snapshot,
        ):
            source.backup(snapshot)
            check(snapshot, db)
            snapshot.execute(
                "DELETE FROM recovery_blocks WHERE kind='order' AND value=?", (ORDER,)
            )
            with self.assertRaisesRegex(ValueError, "出库"):
                check(snapshot, db)

    async def test_wrong_sku_and_unconfirmed_session(self):
        await self.prepare()
        token = (await self.c.post("/api/session")).json()["token"]
        r = await self.c.post(
            self.path, json=self.payload, headers={"Authorization": "Bearer " + token}
        )
        self.assertEqual(r.status_code, 403)
        for extra in (
            {"sku_id": "22"},
            {"item_id": "111"},
            {"card_id": True},
            {"order_id": None},
            {"action": "void"},
            {"code": KEY},
        ):
            r = await self.c.post(self.path, json={**self.payload, **extra})
            self.assertIn(r.status_code, (404, 422))
        self.assertEqual((await self.dash())["stock"], 2)

    async def test_concurrent_manual_and_automatic_same_card(self):
        await self.prepare()
        await self.enqueue()
        manual, _ = await asyncio.gather(
            self.c.post(self.path, json=self.payload), self.svc.step()
        )
        self.assertEqual(manual.status_code, 409)
        self.assertEqual(len(self.remote.sent), 1)
        self.assertEqual((await self.dash())["stock"], 1)
        self.assertEqual(
            (
                await self.c.post(
                    self.path, json={"item_id": PRODUCT, "card_id": 1, "action": "void"}
                )
            ).status_code,
            409,
        )

    async def test_recovery_backpressure_until_db_returns(self):
        await self.prepare()
        await self.enqueue()
        with (
            patch.object(self.svc, "_finish", side_effect=RuntimeError("synthetic")),
            patch.object(
                self.svc.db, "recover_dispatch", side_effect=RuntimeError("busy")
            ),
        ):
            await self.svc.step()
            self.assertEqual((await self.c.get("/healthz")).status_code, 503)
            self.assertFalse((await self.dash())["online"])
            self.assertFalse(await self.svc.set_automatic(True))
        await self.svc.step()
        self.assertEqual((await self.dash())["jobs"][0]["status"], "review")
        self.assertFalse(self.svc.web.since or self.remote.sent)
        self.assertEqual((await self.c.get("/healthz")).status_code, 200)

    async def test_conflict_after_intake_before_claim(self):
        await self.prepare()
        await self.enqueue()
        self.remote.rows[0]["itemInfo"] = {"attrs": {"order_status": "1"}}
        await self.svc.step()
        self.assertEqual((await self.dash())["stock"], 2)
        self.assertFalse(self.remote.sent or self.remote.consign)
