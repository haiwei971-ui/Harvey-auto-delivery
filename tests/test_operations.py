"""Trade terms, private protocol evidence and encrypted recovery drills."""

import asyncio
import json
import shutil
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet
from test_goofish import BUYER, KEY, ORDER, PRODUCT, TEST_COOKIE, DirectFixture, sold

from app import backup_store as store
from app.backups import offline
from app.database import Account
from app.terms import cents, sku
from app.xianyu_client import Event


class Operations(DirectFixture, unittest.IsolatedAsyncioTestCase):
    def rule(self, variant="991", **updates):
        return {
            "item_id": PRODUCT,
            "sku_id": variant,
            "title": "variant",
            "mode": "card",
            "template": "{sku} × {qty}\n{card}",
            "unit_price": "8.50",
            "fee_unit": "yuan",
            "max_qty": 3,
            **updates,
        }

    async def add(self, variant, lines):
        r = await self.c.post(
            "/api/cards", json={"item_id": PRODUCT, "sku_id": variant, "lines": lines}
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["added"]

    async def variants(self, unit="yuan"):
        self.assertTrue((await self.login())["online"])
        for variant in ("991", "992"):
            res = await self.c.put(
                "/api/products", json=self.rule(variant, fee_unit=unit)
            )
            self.assertEqual(res.status_code, 200, res.text)
        await self.add("991", "alpha\nbeta")
        await self.add("992", "other")
        async with self.svc.db.write() as s:
            a = await s.get(Account, 1)
            a.delay_min = a.delay_max = 0
        self.assertEqual(
            (await self.c.post("/api/account/automatic/true")).status_code, 200
        )

    def test_unambiguous_spec_and_exact_money(self):
        for r in (
            {"skuId": "x"},
            {"skuInfo": {"color": "red"}},
            {"skuId": 8, "itemInfo": {"skuId": 9}},
            {"skuId": 777, "orderItems": [1]},
            {"isBargain": True},
            {"skuIds": [999]},
        ):
            self.assertIsNone(sku(r))
        self.assertEqual(sku({"itemInfo": {"skuInfo": {"skuId": 99}}}), "99")
        self.assertEqual(cents(Decimal("0.29")), 29)
        self.assertEqual(cents("850", "fen"), 850)
        for v in (
            True,
            0,
            -1,
            0.1,
            "NaN",
            "0.001",
            "1.009",
            "1e2",
            "1 ",
            "01",
            [],
            None,
        ):
            with self.assertRaises(ValueError):
                cents(v)
        with self.assertRaises(ValueError):
            cents("850.0", "fen")

    async def test_rule_constraints(self):
        for bad in (
            self.rule("abc"),
            self.rule(unit_price=""),
            self.rule(unit_price="0.001"),
            self.rule(max_qty=11),
            self.rule(mode="fixed", template="ok"),
            {k: v for k, v in self.rule().items() if k != "fee_unit"},
        ):
            self.assertEqual(
                (await self.c.put("/api/products", json=bad)).status_code, 422
            )
        await self.variants()
        self.assertEqual(
            (await self.c.put("/api/products", json=self.rule(""))).status_code, 409
        )
        self.assertEqual(
            (await self.c.get("/api/products/" + PRODUCT)).status_code, 404
        )
        self.assertEqual(
            (await self.c.get("/api/products/" + PRODUCT + "?sku_id=992")).json()[
                "unit_price"
            ],
            "8.50",
        )

    async def test_exact_pool_and_single_delivery(self):
        await self.variants("fen")
        self.remote.rows = [sold(skuInfo={"skuId": 991}, totalFee=1700, buyAmount="2")]
        await self.svc.poll()
        await asyncio.gather(self.svc.step(), self.svc.step(), self.svc.poll())
        self.assertEqual(self.remote.sent, ["991 × 2\nalpha\nbeta"])
        self.assertEqual(len(self.remote.consign), 1)
        row = (await self.c.get("/api/orders/detail?order_id=" + ORDER)).json()
        self.assertEqual(
            (row["status"], row["paid_total"], row["expected_total"], row["card_ids"]),
            ("sent", "17.00", "17.00", [1, 2]),
        )
        self.assertNotIn("alpha", str(row))
        self.assertEqual((await self.dash())["stock"], 1)
        self.assertEqual(
            (
                await self.c.post(
                    "/api/cards/export?item_id=" + PRODUCT + "&sku_id=992"
                )
            ).text,
            "other\n",
        )
        await self.close()
        await self.start()
        await self.svc.poll()
        await self.svc.step()
        self.assertEqual(len(self.remote.sent), 1)

    async def test_shortage_no_partial_and_restock(self):
        await self.variants()
        self.remote.rows = [sold(skuId=991, totalFee="25.50", buyAmount=3)]
        await self.svc.poll()
        await self.svc.step()
        self.assertEqual((await self.dash())["jobs"][0]["status"], "empty")
        self.assertEqual((await self.dash())["stock"], 3)
        await self.add("992", "unrelated")
        await self.svc.step()
        self.assertFalse(self.remote.sent)
        await self.add("991", "third")
        await self.svc.step()
        self.assertEqual(self.remote.sent, ["991 × 3\nalpha\nbeta\nthird"])
        self.assertEqual((await self.dash())["stock"], 2)

    async def test_amount_quantity_and_unmapped_do_not_send(self):
        await self.variants()
        self.remote.rows = [
            sold(str(int(ORDER) + i), **{"skuId": 991, **r})
            for i, r in enumerate(
                [
                    {"totalFee": "8.49"},
                    {"totalFee": "8.51"},
                    {"totalFee": 850},
                    {"buyAmount": 4, "totalFee": "34.00"},
                    {"currency": "USD"},
                    {"totalFee": None},
                    {"skuId": 993},
                    {"skuId": 991, "itemInfo": {"skuId": 992}},
                ]
            )
        ]
        await self.svc.poll()
        self.assertEqual(
            [j["status"] for j in (await self.dash())["jobs"]], ["held"] * 4
        )
        await self.svc.step()
        self.assertFalse(self.remote.sent)
        self.assertEqual((await self.dash())["stock"], 3)

    async def test_recheck_drift_before_dispatch_and_consign(self):
        await self.variants()
        self.remote.rows = [sold(skuId=991, buyAmount=2, totalFee="17")]
        await self.svc.poll()
        self.remote.rows[0]["totalFee"] = "17.01"
        await self.svc.step()
        self.assertEqual((await self.dash())["stock"], 3)
        self.assertFalse(self.remote.sent)
        self.assertFalse(self.remote.consign)
        self.assertEqual((await self.dash())["jobs"][0]["status"], "held")

    async def test_changed_after_im_never_confirms_or_repeats(self):
        await self.enable()
        await self.enqueue()
        original = self.remote.send_json

        async def drift(req):
            await original(req)
            if self.remote.sent:
                self.remote.rows[0]["totalFee"] = "0.01"

        with patch.object(self.remote, "send_json", drift):
            await self.svc.step()
        await self.svc.step()
        self.assertEqual(len(self.remote.sent), 1)
        self.assertFalse(self.remote.consign)
        self.assertEqual((await self.dash())["jobs"][0]["status"], "im_only")

    async def test_diagnostics_never_replay_or_expose(self):
        await self.variants()
        self.remote.rows = [sold(skuId=991, totalFee="9.20", extra="sensitive-text")]
        res = await self.c.post("/api/diagnostics/probe")
        self.assertEqual(res.status_code, 200)
        self.assertIn("实付总额", res.text)
        self.assertEqual((await self.c.post("/api/diagnostics/probe")).status_code, 429)
        self.assertFalse(self.remote.sent)
        self.assertFalse((await self.dash())["jobs"])
        page = {"items": self.remote.rows, "nextPage": False}
        r = await self.c.post(
            "/api/diagnostics/analyze", json={"sample": json.dumps(page)}
        )
        self.assertEqual(r.json()["fields"]["totalFee"], {"字符串": 1})
        for word in (
            ORDER,
            BUYER,
            PRODUCT,
            KEY,
            TEST_COOKIE,
            "9.20",
            "sensitive-text",
            "synthetic-im",
            "extra",
        ):
            self.assertNotIn(word, res.text + r.text)
        page["nextPage"] = "sensitive-text"
        r = await self.c.post(
            "/api/diagnostics/analyze", json={"sample": json.dumps(page)}
        )
        self.assertTrue(r.json()["failure"])
        self.assertNotIn("sensitive-text", r.text)
        self.assertEqual(
            (
                await self.c.post(
                    "/api/diagnostics/analyze", json={"sample": '{"items":1,"items":2}'}
                )
            ).status_code,
            422,
        )
        self.assertEqual((await self.dash())["jobs"], [])

    async def test_live_malformed_page_stops_and_keeps_safe_report(self):
        await self.enable()
        self.remote.rows = [sold(orderStatus="PRIVATE")]
        await self.svc.poll()
        r = await self.c.get("/api/diagnostics")
        self.assertFalse(r.json()["online"])
        self.assertTrue(r.json()["snapshot"]["failure"])
        self.assertNotIn("PRIVATE", r.text)

    async def test_restore_does_not_recycle_or_replay(self):
        await self.enable()
        db = self.svc.db
        name = (await self.c.post("/api/backups")).json()["name"]
        with self.assertRaises(BlockingIOError):
            await offline(self.cfg, "restore", name=name, confirm="RESTORE")
        await self.enqueue()
        await self.svc.step()
        await self.close()
        try:
            await offline(self.cfg, "restore", name=name, confirm="RESTORE")
            with self.assertRaises(ValueError):
                await offline(self.cfg, "release", ids=[2, 1], confirm="VERIFIED")
            self.assertTrue(any(r["kind"] == "rollback" for r in store.inventory(db)))
        finally:
            await self.start()
        d = await self.dash()
        self.assertFalse(
            d["web"]["enabled"]
            or d["online"]
            or d["products"][0]["enabled"]
            or d["settings"]["cookie"]
        )
        self.assertEqual(d["stock"], 0)
        self.assertEqual((await self.c.get("/api/backups")).json()["quarantine"], 2)
        self.assertEqual(
            (await self.c.post("/api/cards/export?item_id=" + PRODUCT)).content, b""
        )
        self.assertEqual(
            await self.svc.submit(
                Event(kind="paid", item_id=PRODUCT, order_id=ORDER, buyer_id=BUYER)
            ),
            "duplicate",
        )
        await self.close()
        try:
            await offline(self.cfg, "release", ids=[2], confirm="VERIFIED")
        finally:
            await self.start()
        self.assertEqual((await self.dash())["stock"], 1)

    async def test_backup_verification_tamper_and_permissions(self):
        await self.enable()
        await self.enqueue()
        db = self.svc.db
        name = (await self.c.post("/api/backups")).json()["name"]
        base = "/api/backups/" + name
        session = (await self.c.post("/api/session")).json()["token"]
        for endpoint in ["/api/backups", base + "/verify", base + "/download"]:
            self.assertEqual(
                (
                    await self.c.post(
                        endpoint, headers={"Authorization": "Bearer " + session}
                    )
                ).status_code,
                403,
            )
        self.assertEqual((await self.c.post(base + "/verify")).json()["orders"], 1)
        blob = (await self.c.post(base + "/download")).content
        for word in (
            b"SQLite format",
            ORDER.encode(),
            KEY.encode(),
            TEST_COOKIE.encode(),
            db.key,
        ):
            self.assertNotIn(word, blob)
        path = store.location(db, name)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            store.location(db, "../store.db")
        path.write_bytes(blob[:-1] + bytes([blob[-1] ^ 1]))
        self.assertEqual((await self.c.post(base + "/verify")).status_code, 409)
        await self.close()
        try:
            with self.assertRaises(InvalidTag):
                await offline(self.cfg, "restore", name=name, confirm="RESTORE")
            path.write_bytes(blob)
            with self.assertRaises(InvalidTag):
                await offline(
                    replace(self.cfg, data_key=Fernet.generate_key().decode()),
                    "restore",
                    name=name,
                    confirm="RESTORE",
                )
            mock = replace(self.cfg, mock=True, data_key=db.key.decode())
            dest = mock.data_dir / "mock" / "backups"
            dest.mkdir(parents=True)
            shutil.copy(path, dest / name)
            with self.assertRaises(ValueError):
                await offline(mock, "restore", name=name, confirm="RESTORE")
        finally:
            await self.start()
        self.assertEqual((await self.dash())["jobs"][0]["status"], "queued")

    async def test_backup_schedule_and_retention(self):
        db = self.svc.db
        store.create(db)
        await self.svc.backup_tick()
        await self.svc.backup_tick()
        self.assertEqual(len(store.inventory(db)), 2)
        with (
            patch("app.backup_store.KEEP", 1),
            patch("app.backup_store.time.time", return_value=2100000000),
        ):
            await self.svc.backup_tick()
        self.assertEqual(
            sorted(r["kind"] for r in store.inventory(db)), ["auto", "manual"]
        )

    async def test_conflicting_secondary_fields_never_authorize(self):
        await self.enable()
        for changes in (
            {"payment": "7.99"},
            {"currencyCode": "USD"},
            {"itemInfo": {"quantity": 2}},
            {"skuInfo": {"skuList": [1]}},
        ):
            row = sold(**changes)
            self.assertTrue(self.svc.web.reason_for(row))
            self.assertFalse(self.svc.web.events({ORDER: row}))
        self.assertIn("另一单位", self.svc.web.reason_for(sold(totalFee=850)))

    async def test_restore_protects_keys_added_only_after_snapshot(self):
        await self.variants()
        name = store.create(self.svc.db)["name"]
        await self.add("991", "after-snapshot")
        self.remote.rows = [sold(skuId=991, buyAmount=3, totalFee="25.50")]
        await self.svc.poll()
        await self.svc.step()
        self.assertTrue(self.remote.sent)
        await self.close()
        try:
            await offline(self.cfg, "restore", name=name, confirm="RESTORE")
        finally:
            await self.start()
        self.assertEqual(await self.add("991", "after-snapshot"), 0)
        params = {"item_id": PRODUCT, "sku_id": "991", "status": "quarantine"}
        rows = (await self.c.get("/api/cards", params=params)).json()
        self.assertEqual([c["status"] for c in rows], ["blocked", "blocked"])
        self.assertEqual(
            (
                await self.c.get("/api/cards", params={**params, "status": "unused"})
            ).json(),
            [],
        )
        r = await self.c.post(
            "/api/cards/preview",
            json={"item_id": PRODUCT, "sku_id": "991", "lines": "after-snapshot"},
        )
        self.assertEqual(r.json()["new"], 0)

    async def test_restore_pending_jobs_and_key_on_empty_disk(self):
        await self.enable()
        await self.enqueue()
        db = self.svc.db
        name = store.create(db)["name"]
        cfg = replace(
            self.cfg, data_dir=self.cfg.data_dir / "clean", data_key=db.key.decode()
        )
        dest = cfg.data_dir / "web" / "backups"
        dest.mkdir(parents=True)
        shutil.copy(store.location(db, name), dest / name)
        await offline(cfg, "restore", name=name, confirm="RESTORE")
        from app.database import Database, OrderLog

        clean = Database(cfg)
        try:
            await clean.start()
            async with clean.session() as s:
                self.assertEqual((await s.get(OrderLog, ORDER)).status, "held")
                self.assertFalse((await s.get(Account, 1)).cookie)
        finally:
            await clean.stop()

    async def test_late_binding_requires_unchanged_raw_terms_and_exact_price(self):
        await self.enable()
        other = "9870001"
        self.remote.rows = [sold(auctionId=other, totalFee=850)]
        for _ in range(2):
            await self.svc.poll()
        self.assertEqual((await self.dash())["jobs"][0]["status"], "unmapped")
        rule = self.rule("", item_id=other, fee_unit="yuan")
        self.assertEqual(
            (await self.c.put("/api/products", json=rule)).status_code, 200
        )
        action = {"order_id": ORDER, "action": "bind"}
        self.assertEqual(
            (await self.c.post("/api/resolve", json=action)).status_code, 409
        )
        rule["fee_unit"] = "fen"
        self.assertEqual(
            (await self.c.put("/api/products", json=rule)).status_code, 200
        )
        self.assertEqual(
            (await self.c.post("/api/resolve", json=action)).status_code, 200
        )
        j = (await self.dash())["jobs"][0]
        self.assertEqual((j["status"], j["paid_total"]), ("queued", "8.50"))

    async def test_upgrade_legacy_seller_after_backup_and_rollback_on_failure(self):
        import sqlite3
        from contextlib import closing

        from app.database import Database

        await self.enable()
        await self.enqueue()
        await self.svc.step()
        await self.svc.submit(
            Event(
                kind="paid",
                item_id=PRODUCT,
                buyer_id=BUYER,
                order_id="5566",
                paid_amount="8.50",
            )
        )
        await self.close()
        db = Database(self.cfg)
        try:
            with closing(sqlite3.connect(db.root / "store.db")) as c:
                c.executescript("""
                 DROP INDEX pool;
                 ALTER TABLE products RENAME TO newer_products;
                 CREATE TABLE products AS SELECT item_id,title,mode,template,threshold,enabled,low FROM newer_products;
                 DROP TABLE newer_products;
                 ALTER TABLE cards RENAME TO newer_cards;
                 CREATE TABLE cards AS SELECT id,item_id,secret,fingerprint,status,order_id,buyer_id,used_at FROM newer_cards;
                 DROP TABLE newer_cards;
                 CREATE UNIQUE INDEX unique_order ON cards(order_id);
                 CREATE INDEX pool ON cards(item_id,status,id);
                 DROP TABLE recovery_blocks;
                """)
                for col in (
                    "sku_id",
                    "quantity",
                    "fee_raw",
                    "fee_unit",
                    "unit_cents",
                    "paid_cents",
                ):
                    c.execute(f"ALTER TABLE jobs DROP COLUMN {col}")
            with patch(
                "app.database.install_history", side_effect=RuntimeError("DDL failure")
            ):
                with self.assertRaises(RuntimeError):
                    await db.start()
            await db.stop()
            with closing(sqlite3.connect(db.root / "store.db")) as c:
                self.assertNotIn(
                    "sku_id", [v[1] for v in c.execute("PRAGMA table_info(products)")]
                )
                self.assertEqual(
                    c.execute("SELECT count(*) FROM cards").fetchone()[0], 2
                )
        finally:
            await db.stop()
            await self.start()
        d = await self.dash()
        self.assertFalse(d["web"]["enabled"])
        self.assertFalse(d["products"][0]["enabled"])
        self.assertEqual(d["stock"], 1)
        self.assertEqual(
            {j["order_id"]: j["status"] for j in d["jobs"]},
            {ORDER: "sent", "5566": "held"},
        )
        self.assertEqual(
            (await self.c.get("/api/orders/detail?order_id=" + ORDER)).json()[
                "card_ids"
            ],
            [1],
        )
        saved = store.inventory(self.svc.db)
        self.assertEqual([v["kind"] for v in saved], ["upgrade", "upgrade"])
        self.assertTrue(store.verify(self.svc.db, saved[0]["name"])["legacy"])
