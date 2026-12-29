"""Read-only acceptance, refund tracking, delivery cohorts and resource bounds."""

import asyncio
import json
import sqlite3
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select
from test_goofish import BUYER, ORDER, PRODUCT, DirectFixture, sold

from app import aftercare, analytics, backup_store
from app.acceptance import batch
from app.backups import offline
from app.database import CardKey, CaseEntry, Notice, SaleFact
from app.goofish_transport import SOLD
from app.sold_orders import eligible


class Business(DirectFixture, unittest.IsolatedAsyncioTestCase):
    async def detail(self):
        return (
            await self.c.get("/api/orders/detail", params={"order_id": ORDER})
        ).json()

    async def decision(self, action, version, refund="", memo="内部测试备注"):
        return await self.c.post(
            "/api/aftercare",
            json=dict(
                order_id=ORDER, action=action, version=version, refund=refund, memo=memo
            ),
        )

    async def totals(self):
        r = await self.c.get("/api/analytics?days=7")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["totals"]

    async def cost(self, price):
        rule = (await self.c.get("/api/products/" + PRODUCT)).json()
        rule["unit_cost"] = price
        return await self.c.put("/api/products", json=rule)

    async def validate(self, rows=None, **extra):
        data = {
            "source": "live" if rows is None else "sample",
            "tail": ORDER[-4:],
            "item_id": PRODUCT,
            "quantity": 1,
            "total": "8.50",
            "fee_unit": "yuan",
            "phase": "waiting",
        }
        if rows is not None:
            data["sample"] = json.dumps({"items": rows, "nextPage": False})
        return await self.c.post("/api/diagnostics/validate", json={**data, **extra})

    async def test_live_probe_only_query_and_never_ingest(self):
        self.assertEqual((await self.validate()).status_code, 409)
        await self.login()
        self.remote.rows = [sold(sellerId="123456789")]
        self.remote.reads.clear()
        r = await self.validate()
        self.assertTrue(r.json()["passed"], r.text)
        self.assertEqual(self.remote.reads, [SOLD])
        self.assertFalse((await self.dash())["jobs"])
        self.assertEqual((await self.validate()).status_code, 429)
        self.assertFalse(self.remote.sent or self.remote.consign)
        for secret in (PRODUCT, ORDER, BUYER, "8.50", "123456789"):
            self.assertNotIn(secret, r.text)

    async def test_active_automation_blocks_probe_and_wrong_seller_fails(self):
        await self.enable()
        self.remote.reads.clear()
        self.assertEqual((await self.validate()).status_code, 409)
        self.assertFalse(self.remote.reads)
        await self.svc.set_automatic(False)
        self.remote.rows = [sold(sellerId="114455")]
        r = await self.validate()
        self.assertFalse(r.json()["passed"])
        self.assertIn("不符", r.json()["seller_link"])

    async def test_multiple_independent_samples_and_unit_detection(self):
        cases = [
            (
                sold(
                    sellerId="123456789",
                    skuInfo={"skuId": 31},
                    buyAmount="2",
                    totalFee=1700,
                ),
                {"sku_id": "31", "quantity": 2, "total": "17.00", "fee_unit": "fen"},
            ),
            (
                sold(sellerId="83679", itemInfo={"sku_id": "32"}, totalFee=8.50),
                {"sku_id": "32"},
            ),
            (sold(orderStatus="3", orderStatusMsg="已发货"), {"phase": "shipped"}),
            (sold(orderStatus="4", orderStatusMsg="交易成功"), {"phase": "completed"}),
            (sold(orderStatus=6, orderStatusMsg="交易关闭"), {"phase": "closed"}),
            (
                sold(orderStatus=6, orderStatusMsg="退款成功"),
                {"phase": "refund_reported"},
            ),
            (sold(fastRefund=True), {"phase": "refunding"}),
        ]
        for row, data in cases:
            r = await self.validate([row], **data)
            self.assertTrue(r.json()["passed"], r.text)
        wrong = await self.validate([sold(totalFee=850)])
        self.assertFalse(wrong.json()["passed"])
        self.assertTrue(wrong.json()["unit_hint"])
        self.assertFalse(self.remote.reads or (await self.dash())["jobs"])

    async def test_incomplete_duplicate_and_conflicting_samples(self):
        for rows in ([], [sold(), sold("500" + ORDER[-4:])], [sold(), sold()]):
            self.assertEqual((await self.validate(rows)).status_code, 422)
        for change in (
            {"buyAmount": "2"},
            {"fastRefund": "unknown"},
            {"createTime": int(time.time()) + 300},
            {"itemInfo": {"skuId": 123}},
            {"payment": "1.00"},
            {"buyerId": None},
            {"currency": "USD"},
        ):
            result = await self.validate([sold(**change)])
            self.assertFalse(result.json()["passed"], change)
        self.assertEqual(
            (
                await self.validate([sold()], sample='{"items":[],"items":[]}')
            ).status_code,
            422,
        )
        self.assertEqual(
            (await self.validate([sold()], quantity=True)).status_code, 422
        )

    async def test_refund_blocks_before_send_and_detects_later_success(self):
        await self.enable()
        await self.enqueue()
        self.remote.rows[0]["fastRefund"] = True
        for _ in range(3):
            await self.svc.poll()
        await self.svc.step()
        j = await self.detail()
        self.assertEqual(
            (j["status"], j["case"]["signal"], j["case"]["version"]),
            ("held", "refunding", 1),
        )
        self.assertFalse(self.remote.sent)
        self.assertEqual((await self.dash())["stock"], 2)
        self.remote.rows[0].update(orderStatus=6, orderStatusMsg="退款成功")
        await self.svc.poll()
        c = (await self.detail())["case"]
        self.assertEqual(
            (c["signal"], c["version"], c["refund"]), ("refund_reported", 2, "0.00")
        )
        self.assertEqual((await self.totals())["orders"], 0)

    async def test_after_im_refund_is_tracked_before_another_poll(self):
        await self.enable()
        await self.enqueue()
        self.remote.broken = "after-ack"
        await self.svc.step()
        job = await self.detail()
        self.assertEqual(job["case"]["signal"], "refunding")
        self.assertEqual(job["status"], "im_only")
        self.assertEqual((await self.totals())["consumed"], 1)
        self.assertEqual((await self.totals())["orders"], 0)
        self.assertFalse(self.remote.consign)
        self.assertEqual(len(self.remote.sent), 1)

    async def test_concurrent_manual_hold_and_encrypted_history(self):
        await self.enable()
        await self.enqueue()
        r = await asyncio.gather(*(self.decision("investigate", 0) for _ in range(5)))
        self.assertEqual(sorted(i.status_code for i in r), [200] + [409] * 4)
        await self.svc.step()
        self.assertFalse(self.remote.sent)
        async with self.svc.db.session() as s:
            self.assertNotIn("内部测试备注", await s.scalar(select(CaseEntry.memo)))
        self.assertNotIn("内部测试备注", (await self.c.get("/api/aftercare")).text)
        self.assertEqual(
            (await self.detail())["case"]["entries"][0]["memo"], "内部测试备注"
        )
        self.assertEqual((await self.decision("resolve", 1)).status_code, 200)
        self.assertEqual((await self.detail())["status"], "confirmed")
        self.assertEqual((await self.totals())["orders"], 0)
        self.assertEqual((await self.decision("reopen", 2)).json()["state"], "working")
        self.assertFalse(self.remote.sent or self.remote.consign)

    async def test_cost_frozen_refunds_do_not_recycle_and_margin_can_be_negative(self):
        await self.enable()
        self.assertEqual((await self.cost("3.20")).status_code, 200)
        await self.enqueue()
        await self.cost("5.00")
        await self.svc.step()
        t = await self.totals()
        self.assertEqual(
            (t["orders"], t["cost"], t["profit"], t["net"]), (1, "3.20", "5.30", "8.50")
        )
        await self.decision("investigate", 0)
        r = await self.decision("record_refund", 1, "1.30")
        self.assertEqual(r.json()["refund"], "1.30")
        for refund in ("1.30", "1.29", "9.00", "1.311", "-1", "0"):
            self.assertEqual(
                (await self.decision("record_refund", 2, refund)).status_code, 409
            )
        self.assertEqual((await self.totals())["net"], "7.20")
        self.assertEqual(
            (await self.decision("record_refund", 2, "8.50")).status_code, 200
        )
        await self.decision("resolve", 3)
        self.assertEqual((await self.dash())["open_cases"], 0)
        await self.close()
        await self.start()
        t = await self.totals()
        self.assertEqual(
            (t["refunds"], t["net"], t["profit"]), ("8.50", "0.00", "-3.20")
        )
        self.assertEqual((await self.dash())["stock"], 1)
        self.assertEqual(len(self.remote.sent), 1)
        self.assertEqual(
            len((await self.c.get("/api/aftercare?status=resolved")).json()["cases"]), 1
        )

    async def test_resolved_signal_dedup_and_recurrence(self):
        await self.enable()
        await self.enqueue()
        await self.svc.step()
        self.remote.rows[0]["fastRefund"] = True
        await self.svc.poll()
        self.assertEqual((await self.decision("resolve", 1)).status_code, 200)
        await self.svc.poll()
        self.assertEqual((await self.dash())["open_cases"], 0)
        self.remote.rows[0]["fastRefund"] = False
        await self.svc.poll()
        self.remote.rows[0]["fastRefund"] = True
        await self.svc.poll()
        self.assertEqual((await self.dash())["open_cases"], 1)
        self.assertEqual((await self.detail())["case"]["version"], 3)
        self.assertEqual(len(self.remote.sent), 1)

    async def test_analytics_day_boundaries_and_unknown_cost(self):
        await self.enable()
        await self.enqueue()
        await self.svc.step()
        t = await self.totals()
        self.assertIsNone(t["profit"])
        self.assertEqual(t["missing_cost"], 1)
        self.assertEqual((await self.c.get("/api/analytics?days=91")).status_code, 422)
        now = datetime(2026, 8, 1, 0, 0, tzinfo=analytics.CHINA)
        async with self.svc.db.write() as s:
            (await s.get(SaleFact, ORDER)).sent_at = now.timestamp()
            (
                await s.scalar(select(CardKey).where(CardKey.order_id == ORDER))
            ).used_at = now.timestamp() - 1
        async with self.svc.db.session() as s:
            report = await analytics.overview(s, 2, now)
            self.assertEqual(
                [(d["orders"], d["consumed"]) for d in report["daily"]],
                [(0, 1), (1, 0)],
            )
            self.assertEqual(report["ranking"][0]["item_id"], PRODUCT)
            self.assertEqual(
                (await analytics.overview(s, 1, now + timedelta(days=1)))["totals"][
                    "orders"
                ],
                0,
            )

    async def test_multiple_items_and_zero_cost(self):
        await self.enable()
        rule = (await self.c.get("/api/products/" + PRODUCT)).json()
        for value in ("1.111", "nan", "-2", "1e3"):
            self.assertEqual((await self.cost(value)).status_code, 422)
        rule.update(unit_cost="0.00", max_qty=2)
        self.assertEqual(
            (await self.c.put("/api/products", json=rule)).status_code, 200
        )
        self.remote.rows = [sold(buyAmount=2, totalFee="17.00")]
        await self.svc.poll()
        await self.svc.step()
        t = await self.totals()
        self.assertEqual((t["profit"], t["units"], t["consumed"]), ("17.00", 2, 2))

    async def test_preflight_holds_in_same_transaction_even_without_worker(self):
        await self.enable()
        await self.enqueue()
        await aftercare.before_hold(
            self.svc.db, ORDER, sold(fastRefund=True), self.svc.web.seller
        )
        job = await self.detail()
        self.assertEqual((job["status"], job["case"]["signal"]), ("held", "refunding"))
        await self.svc.step()
        self.assertEqual((await self.dash())["stock"], 2)
        self.assertFalse(self.remote.sent or self.remote.consign)

    async def test_conflicting_amount_cannot_be_refunded_or_archived_from_stale_page(
        self,
    ):
        await self.enable()
        self.remote.rows = [sold(totalFee="7.00")]
        await self.svc.poll()
        self.assertEqual((await self.detail())["status"], "held")
        self.assertEqual((await self.decision("investigate", 0)).status_code, 200)
        self.assertEqual(
            (await self.decision("record_refund", 1, "2.00")).status_code, 409
        )
        stale = await self.c.post(
            "/api/resolve", json={"order_id": ORDER, "action": "confirm"}
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual((await self.detail())["case"]["state"], "working")

    async def test_restore_sales_refunds_and_private_history(self):
        await self.enable()
        await self.cost("1.20")
        await self.enqueue()
        await self.svc.step()
        await self.decision("investigate", 0)
        self.assertEqual(
            (await self.decision("record_refund", 1, "2.30")).status_code, 200
        )
        db = self.svc.db
        snap = await asyncio.to_thread(backup_store.create, db)
        with (
            closing(sqlite3.connect(":memory:")) as clone,
            closing(sqlite3.connect(db.root / "store.db")) as src,
        ):
            src.backup(clone)
            backup_store.check(clone, db)
            for statement in (
                "UPDATE service_cases SET refund_cents=0",
                "DELETE FROM case_entries WHERE version=1",
                "UPDATE sale_facts SET sent_at=NULL",
                "DROP TABLE product_costs",
            ):
                clone.execute("BEGIN")
                clone.execute(statement)
                with self.assertRaises(ValueError):
                    backup_store.check(clone, db)
                clone.rollback()
        await self.decision("resolve", 2)
        await self.close()
        try:
            await offline(self.cfg, "restore", name=snap["name"], confirm="RESTORE")
        finally:
            await self.start()
        current = (await self.detail())["case"]
        self.assertEqual(
            (current["version"], current["state"], current["refund"]),
            (2, "working", "2.30"),
        )
        self.assertEqual(current["entries"][0]["memo"], "内部测试备注")
        self.assertEqual((await self.totals())["profit"], "5.00")
        self.assertFalse(self.svc.web.since)
        self.assertEqual(len(self.remote.sent), 1)

    async def test_refund_metadata_and_contradictions(self):
        for change in (
            {"refundId": "321"},
            {"attributes": {"inRefund": True}},
            {"refundInfo": {"amount": 2}},
            {"refundStatusMsg": "申请退款"},
            {"afterSaleStatus": "open"},
            {"refundFee": "1.00"},
        ):
            self.assertFalse(
                eligible(sold(**change), "123456789", 0, detailed=True), change
            )

    async def test_resource_thresholds_and_hysteresis(self):
        m = self.svc.monitor
        sample = dict(rss=100, free=m.disk * 2, at=time.time(), fds=5, db=1, wal=0)

        async def tick(free, rss):
            with patch(
                "app.monitor.read_usage",
                return_value={**sample, "free": free, "rss": rss},
            ):
                await self.svc.metrics()

        await tick(m.disk, 100)
        for _ in range(2):
            await tick(1, m.growth + 101)
        self.assertEqual(m.active, {"disk"})
        await tick(1, m.growth + 101)
        self.assertEqual(m.active, {"disk", "memory"})
        await tick(m.disk, m.growth)
        self.assertEqual(m.active, {"disk", "memory"})
        await tick(m.disk * 2, 100)
        self.assertFalse(m.active)
        async with self.svc.db.session() as s:
            notes = list(
                await s.scalars(
                    select(Notice.message).where(Notice.message.contains("预警"))
                )
            )
            self.assertEqual(len(notes), 4)
        for _ in range(2000):
            m.observe(sample)
        self.assertEqual((len(m.samples), len(m.view()["recent"])), (1440, 60))
        r = await self.c.get("/api/diagnostics")
        self.assertNotIn(str(self.cfg.data_dir), r.text)
        self.assertEqual(r.json()["runtime"]["rss_delta"], 0)


class OfflineBatch(unittest.TestCase):
    def test_unknown_refunding_state_and_nested_refund_text_never_pass(self):
        data = json.loads(
            (Path(__file__).parent / "fixtures" / "synthetic-sales.json").read_bytes()
        )
        data[0]["page"]["items"][0]["attributes"] = {"orderStatusMsg": "退款处理中"}
        data[1]["page"]["items"][0].update(
            orderStatus=17, orderStatusMsg="退款中", inRefund=True
        )
        data[1]["expect"]["phase"] = "refunding"
        reports = batch(json.dumps(data))
        self.assertEqual([r["passed"] for r in reports], [False, False])
        for result in reports:
            self.assertFalse(result["checks"]["交易状态与售后证据"])

    def test_offline_batch_ignores_no_rows_and_never_discloses_values(self):
        content = (
            Path(__file__).parent / "fixtures" / "synthetic-sales.json"
        ).read_bytes()
        self.assertEqual([r["passed"] for r in batch(content)], [True, True])
        data = json.loads(content)
        data[0]["expect"]["source"] = "live"
        data[1]["page"]["items"][0]["orderStatus"] = "2"
        reports = batch(json.dumps(data))
        self.assertEqual([r["passed"] for r in reports], [False, False])
        for raw in ("800002", "900001", "9901", "8.50", "7000001", "600002"):
            self.assertNotIn(raw, json.dumps(reports))
        for invalid in (b"[]", b"{}", b'[{"a":1,"a":1}]', b" " * 1048577):
            with self.assertRaises(ValueError):
                batch(invalid)
