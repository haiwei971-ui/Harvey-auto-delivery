"""Seller snapshots with an inconsistent count or an unrecognized status."""

import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from test_goofish import ORDER, DirectFixture, sold

from app.goofish_transport import WebError
from app.sold_orders import read_page


def zero_page(items):
    return {"items": items, "totalCount": 0, "nextPage": False}


class PageFormat(unittest.TestCase):
    def test_untrusted_or_missing_codes_still_fail_closed(self):
        for code in (None, {}, True, " 2", "02", 2.0, -1, "999999999", "secret"):
            with self.subTest(code=code), self.assertRaises(WebError):
                read_page({"items": [sold(orderStatus=code)], "nextPage": False}, 1)

    def test_zero_count_does_not_allow_an_unconfirmed_page(self):
        with self.assertRaises(WebError):
            read_page(zero_page([sold()]), 1)


class SoldSnapshots(DirectFixture, unittest.IsolatedAsyncioTestCase):
    async def test_zero_with_orders_is_cross_checked_and_unknown_code_is_isolated(self):
        await self.enable()
        other = sold("83651", orderStatus=12, orderStatusMsg="private label")
        pages = [zero_page([sold(), other]), zero_page([])]
        api = self.svc.web.api
        with patch.object(api, "post", new=AsyncMock(side_effect=pages)) as post:
            await self.svc.poll()
        self.assertEqual(
            [
                (a.args[1]["offsetRow"], a.args[1]["rowsPerPage"])
                for a in post.await_args_list
            ],
            [(0, 10), (2, 2)],
        )
        d = await self.dash()
        self.assertTrue(d["online"])
        self.assertEqual([j["order_id"] for j in d["jobs"]], [ORDER])
        self.assertEqual(d["web"]["review_count"], 1)
        self.assertEqual(d["web"]["waiting"], 1)
        self.assertEqual(d["stock"], 2)
        self.assertFalse(self.remote.sent or self.remote.consign)
        diag = (await self.c.get("/api/diagnostics")).json()["snapshot"]
        self.assertTrue(diag["zero_verified"])
        self.assertEqual(diag["detail"][1]["status"], "12")
        self.assertIn("待核对", diag["detail"][1]["reason"])
        self.assertNotIn("private label", str(diag) + str(d))
        self.assertNotIn("83651", str(diag))

    async def test_short_page_probe_must_see_adjacent_orders(self):
        await self.enable()
        before = (await self.dash())["connection"]["last_ok"]
        rows = [sold(str(i)) for i in range(71000, 71003)]

        async def short_page(api, body):
            start = body["offsetRow"]
            return zero_page(rows[start : start + min(2, body["rowsPerPage"])])

        with patch.object(self.svc.web.api, "post", side_effect=short_page):
            await self.svc.poll()
        d = await self.dash()
        self.assertFalse(d["online"] or d["jobs"])
        self.assertEqual(before, d["connection"]["last_ok"])

    async def test_late_nested_conflicting_payment_preserves_inventory(self):
        await self.enable()
        await self.enqueue()
        self.remote.rows[0]["itemInfo"] = {"attrs": {"paidAmount": "1.23"}}
        await self.svc.step()
        d = await self.dash()
        self.assertEqual(d["stock"], 2)
        self.assertFalse(self.remote.sent or self.remote.consign)
        self.assertNotEqual(d["jobs"][0]["status"], "sent")

    async def test_nested_conflicts_cannot_authorize_delivery(self):
        await self.enable()
        for attrs in (
            {"in_refund": True},
            {"qty": 2},
            {"paid_amount": "1.23"},
            {"skuInfo": {"skuId": 77, "sku_id": 78}},
            {"skuList": [1, 2]},
        ):
            with self.subTest(attrs=attrs):
                self.remote.rows = [sold(itemInfo={"attrs": attrs})]
                await self.svc.poll()
                await self.svc.step()
                self.assertFalse(self.remote.sent or self.remote.consign)
                self.assertEqual((await self.dash())["stock"], 2)

    async def test_unknown_status_cannot_send_even_with_paid_label(self):
        await self.enable()
        await self.enqueue()
        self.remote.rows = [sold(orderStatus="12", orderStatusMsg="买家已付款")]
        await self.svc.poll()
        await self.svc.step()
        d = await self.dash()
        self.assertTrue(d["online"])
        self.assertEqual(d["jobs"][0]["status"], "held")
        self.assertEqual(d["web"]["review_count"], 1)
        self.assertFalse(self.remote.sent or self.remote.consign)
        self.assertEqual(d["stock"], 2)

    async def test_zero_count_conflicts_cannot_advance_or_enqueue(self):
        await self.enable()
        for tail in (
            zero_page([sold("41234")]),
            {**zero_page([]), "hasMore": True},
            {**zero_page([]), "hasNextPage": "unknown"},
            {"items": [], "nextPage": True, "totalCount": 0},
            {"items": [], "nextPage": False, "totalCount": 5},
            {},
            httpx.ReadTimeout("tail"),
        ):
            with self.subTest(tail=tail):
                self.assertTrue((await self.login(None))["online"])
                self.assertTrue(await self.svc.set_automatic(True))
                before = (await self.dash())["connection"]["last_ok"]
                with patch.object(
                    self.svc.web.api, "post", side_effect=[zero_page([sold()]), tail]
                ):
                    await self.svc.poll()
                d = await self.dash()
                self.assertFalse(d["online"] or d["jobs"])
                self.assertEqual(before, d["connection"]["last_ok"])
                self.assertEqual(
                    bool(d["connection"]["retry_at"]), isinstance(tail, Exception)
                )

    async def test_diagnostics_redact_unknown_labels_and_need_actual_page_two(self):
        sample = zero_page([sold(orderStatus="12", orderStatusMsg="private label")])
        r = await self.c.post(
            "/api/diagnostics/analyze", json={"sample": json.dumps(sample)}
        )
        self.assertTrue(r.json()["failure"])
        self.assertEqual(r.json()["detail"][0]["status"], "12")
        self.assertNotIn("private label", r.text)
        self.assertFalse(self.remote.reads)
