"""Offline seller regression cases. All checks are required on every build."""

import asyncio
import unittest
from unittest.mock import patch

from test_goofish import BUYER, ORDER, PRODUCT, DirectFixture, sold


class SellerReview(DirectFixture, unittest.IsolatedAsyncioTestCase):
    async def dispatch(self, **changes):
        await self.enable()
        self.remote.rows = [sold(**changes)]
        await self.svc.poll()
        await self.svc.step()
        return await self.dash()

    def stopped(self, d):
        actual = (
            len(self.remote.sent),
            len(self.remote.consign),
            d["stock"],
        )
        self.assertEqual(actual, (0, 0, 2), "IM count, consign count, unspent cards")

    async def test_01_normal_and_replay(self):
        d = await self.dispatch()
        await self.svc.poll()
        await self.svc.step()
        self.assertEqual(d["jobs"][0]["status"], "sent")
        self.assertEqual((await self.dash())["stock"], 1)
        self.assertEqual((len(self.remote.sent), len(self.remote.consign)), (1, 1))

    async def test_02_positive_primary_refund_flag(self):
        self.stopped(await self.dispatch(fastRefund=True))

    async def test_03_primary_underpayment(self):
        d = await self.dispatch(totalFee="1.00")
        self.stopped(d)
        self.assertEqual(d["jobs"][0]["status"], "held")

    async def test_04_unknown_status(self):
        d = await self.dispatch(orderStatus=12, orderStatusMsg="买家已付款")
        self.stopped(d)
        self.assertEqual(d["web"]["review_count"], 1)

    async def test_05_conflicting_refund_object(self):
        self.stopped(
            await self.dispatch(refundInfo={"status": "REFUNDING", "amount": "8.50"})
        )

    async def test_06_conflicting_refund_message(self):
        self.stopped(await self.dispatch(refundStatusMsg="申请退款"))

    async def test_07_conflicting_nested_refund(self):
        self.stopped(await self.dispatch(attributes={"inRefund": True}))

    async def test_secondary_status_message_unblocks_no_cards(self):
        self.stopped(
            await self.dispatch(itemInfo={"skuInfo": {"orderStatusMsg": "售后处理中"}})
        )

    async def test_08_unverified_secondary_amount(self):
        self.stopped(await self.dispatch(attributes={"actualPay": "1.00"}))

    async def test_09_unverified_secondary_quantity(self):
        self.stopped(await self.dispatch(attrs={"quantity": 2}))

    async def test_10_incomplete_page_does_not_advance(self):
        await self.enable()
        initial = (await self.dash())["connection"]["last_ok"]
        pages = [
            {"items": [sold("710000")], "nextPage": True, "totalCount": 11},
            {"items": [sold("710010")], "nextPage": False, "totalCount": 11},
        ]
        with patch.object(self.svc.web.api, "post", side_effect=pages):
            await self.svc.poll()
        d = await self.dash()
        self.assertEqual(
            (d["connection"]["last_ok"] != initial, len(d["jobs"])),
            (False, 0),
            "checkpoint advanced, orders admitted from an incomplete scan",
        )

    async def missing_sku(self):
        await self.enable()
        self.remote.rows = [sold(auctionId="98210001", skuId="712")]
        await self.svc.poll()
        return await self.dash()

    async def test_11_no_retroactive_send_after_new_rule(self):
        await self.missing_sku()
        result = await self.c.put(
            "/api/products",
            json={
                "item_id": "98210001",
                "sku_id": "712",
                "title": "Synthetic SKU",
                "unit_price": "8.50",
                "fee_unit": "yuan",
                "mode": "fixed",
                "template": "synthetic text",
            },
        )
        self.assertEqual(result.status_code, 200)
        await self.svc.poll()
        await self.svc.step()
        self.stopped(await self.dash())

    async def test_12_disabled_pool_not_reported_as_deliverable(self):
        await self.enable()
        product = (await self.c.get("/api/products/" + PRODUCT)).json()
        product["enabled"] = False
        saved = await self.c.put("/api/products", json=product)
        self.assertEqual(saved.status_code, 200)
        d = await self.dash()
        # A separate physical count can remain two. The actionable value must be zero.
        self.assertEqual(d.get("deliverable_stock", d["stock"]), 0)

    async def test_missing_sku_snapshot_and_restart(self):
        d = await self.missing_sku()
        scan = d["web"]["untracked_snapshot"]
        self.assertEqual(len(scan["orders"]), 1)
        self.assertEqual(scan["orders"][0]["sku_id"], "712")
        self.assertNotIn(ORDER, str(scan["orders"]))
        self.assertNotIn(BUYER, str(scan["orders"]))
        await self.svc.poll()
        self.assertEqual(
            sum(
                "新增规则不会自动补发" in n["message"]
                for n in (await self.dash())["notices"]
            ),
            1,
        )
        await self.close()
        await self.start()
        await self.svc.probe(refresh=True)
        self.assertTrue(self.svc.web.since)
        r = await self.c.put(
            "/api/products",
            json=dict(
                item_id="98210001",
                sku_id="712",
                mode="fixed",
                template="guide",
                title="test",
                unit_price="8.50",
                fee_unit="yuan",
            ),
        )
        self.assertEqual(r.status_code, 200)
        await self.svc.poll()
        await self.svc.step()
        d = await self.dash()
        self.assertEqual(d["jobs"][0]["status"], "held")
        self.assertFalse(d["web"]["untracked_snapshot"]["orders"])
        self.stopped(d)

    async def test_inconsistent_page_totals_do_not_publish_partial_results(self):
        await self.enable()
        await self.svc.poll()
        d = await self.dash()
        pages = [
            dict(
                items=[sold(str(720000 + i)) for i in range(10)],
                nextPage=True,
                totalCount=11,
            ),
            dict(items=[sold("720010"), sold("720011")], nextPage=False, totalCount=12),
        ]
        with patch.object(self.svc.web.api, "post", side_effect=pages):
            await self.svc.poll()
        after = await self.dash()
        self.assertEqual(
            d["web"]["untracked_snapshot"], after["web"]["untracked_snapshot"]
        )
        self.assertFalse(after["jobs"] or after["web"]["enabled"])
        self.assertEqual(after["connection"]["last_ok"], d["connection"]["last_ok"])

    async def test_short_nonterminal_without_total_is_not_usable(self):
        import json

        await self.enable()
        page = {"items": [sold()], "nextPage": True}
        r = await self.c.post(
            "/api/diagnostics/analyze", json={"sample": json.dumps(page)}
        )
        self.assertTrue(r.json()["failure"])
        with patch.object(self.svc.web.api, "post", side_effect=[page]) as call:
            await self.svc.poll()
        self.assertEqual(call.await_count, 1)
        self.assertFalse((await self.dash())["jobs"])

    async def test_first_scan_cannot_override_refund_before_claim(self):
        await self.enable()
        await self.enqueue()
        self.remote.rows = [sold(attrs={"refundStatusMsg": "申请退款"})]
        await self.svc.step()
        d = await self.dash()
        self.stopped(d)
        self.assertEqual(d["jobs"][0]["status"], "held")
        self.assertEqual(d["open_cases"], 1)

    async def catalog(self):
        return (await self.c.get("/api/dashboard?catalog=true")).json()["products"]

    async def batch_setup(self):
        await self.enable()
        r = await self.c.put(
            "/api/products",
            json=dict(
                item_id="98210002",
                sku_id="731",
                mode="card",
                template="test {card}",
                title="test",
                unit_price="9.50",
                fee_unit="yuan",
            ),
        )
        self.assertEqual(r.status_code, 200)
        items = await self.catalog()
        self.assertNotIn("template", items[0])
        self.assertNotIn("revision", (await self.dash())["products"][0])
        self.assertEqual(len(items), 2)
        return [{k: p[k] for k in ("item_id", "sku_id", "revision")} for p in items]

    async def test_batch_cost_threshold_and_stale_update(self):
        items = await self.batch_setup()
        op = {"rules": items, "threshold": 21, "unit_cost": "2.15"}
        resp = await self.c.put("/api/products/batch", json=op)
        self.assertEqual(resp.json(), {"updated": 2})
        updated = await self.catalog()
        self.assertEqual(
            [(x["threshold"], x["unit_cost"]) for x in updated], [(21, "2.15")] * 2
        )
        self.assertTrue(
            all(x["revision"] != v["revision"] for x, v in zip(updated, items))
        )
        items[0]["revision"] = updated[0]["revision"]
        resp = await self.c.put("/api/products/batch", json={**op, "threshold": 7})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(await self.catalog(), updated)

    async def test_batch_requires_valid_selection_and_live_confirmation(self):
        items = await self.batch_setup()
        for args in (
            {"rules": items},
            {"rules": [items[0]] * 2, "threshold": 2},
            {"rules": items, "unit_cost": ""},
            {"rules": items, "threshold": True},
            {"rules": items, "unit_cost": "0.001"},
        ):
            r = await self.c.put("/api/products/batch", json=args)
            self.assertEqual(r.status_code, 422)
        auth = (await self.c.post("/api/session")).json()["token"]
        r = await self.c.put(
            "/api/products/batch",
            json={"rules": items, "threshold": 2},
            headers={"Authorization": "Bearer " + auth},
        )
        self.assertEqual(r.status_code, 403)
        self.assertEqual((await self.catalog())[0]["threshold"], 5)

    async def test_mixed_page_same_buyer_only_shipping_eligible_order(self):
        await self.enable()
        self.remote.rows = [
            sold("810001", attrs={"refundInfo": {"status": "open"}}),
            sold("810002"),
        ]
        for _ in range(2):
            await self.svc.poll()
            await self.svc.step()
        d = await self.dash()
        self.assertEqual([v["orderId"] for v in self.remote.consign], ["810002"])
        self.assertEqual((len(self.remote.sent), d["deliverable_stock"]), (1, 1))
        self.assertEqual(
            [(j["order_id"], j["status"]) for j in d["jobs"]], [("810002", "sent")]
        )
        self.assertEqual(
            [o["tail"] for o in d["web"]["untracked_snapshot"]["orders"]], ["0001"]
        )
        self.assertEqual([r["orderStatus"] for r in self.remote.rows], [2, 3])

    async def test_switching_to_fixed_preserves_only_physical_stock(self):
        await self.enable()
        for mode, expected in (("fixed", 0), ("card", 2)):
            rule = (await self.c.get("/api/products/" + PRODUCT)).json()
            rule.update(
                mode=mode, template="test {card}" if mode == "card" else "guide"
            )
            r = await self.c.put("/api/products", json=rule)
            self.assertEqual(r.status_code, 200)
            d = await self.dash()
            self.assertEqual((d["stock"], d["deliverable_stock"]), (2, expected))

    async def test_simultaneous_batch_edits_commit_only_one_full_selection(self):
        items = await self.batch_setup()

        async def save(n):
            r = await self.c.put(
                "/api/products/batch",
                json=dict(rules=items, threshold=n, unit_cost=f"{n}.10"),
            )
            return r.status_code

        values = [3, 8]
        result = await asyncio.gather(*(save(n) for n in values))
        self.assertEqual(sorted(result), [200, 409])
        n = values[result.index(200)]
        self.assertEqual(
            [(p["threshold"], p["unit_cost"]) for p in await self.catalog()],
            [(n, f"{n}.10")] * 2,
        )
