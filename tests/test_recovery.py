"""Protocol fixtures, interruption boundaries and durable read-only reconciliation."""

import asyncio
import ssl
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select
from test_goofish import BUYER, KEY, ORDER, PRODUCT, DirectFixture, sold

from app.database import History, OrderLog, SyncState
from app.goofish_transport import IM_TOKEN, LOGIN, SOLD, WebError
from app.recovery import continuity, delay, temporary
from app.sold_orders import created, eligible, read_page, shipped

SELLER = "123456789"


def dispatched(**updates):
    return sold(
        **{
            "orderStatus": 3,
            "orderStatusMsg": "卖家已发货，等待买家确认收货",
            **updates,
        }
    )


class Formats(unittest.TestCase):
    def test_time_formats_independent_of_vps_timezone(self):
        for v in (
            1704067200,
            "1704067200000",
            "2024-01-01T00:00:00Z",
            "2024-01-01T08:00:00+08:00",
            "2024/01/01 08:00:00",
            "2024-01-01 08:00:00.000000000",
        ):
            self.assertEqual(created(sold(createTime=v)), 1704067200, v)
        for v in (
            True,
            1,
            "2024-01-01",
            "2024-01-01T08:00:00+08:99",
            "2024/01-01 08:00:00",
            [],
            None,
        ):
            self.assertEqual(created(sold(createTime=v)), 0, v)

    def test_pagination_forms_and_omitted_zero_rows(self):
        for v in (True, "true", 1, "1", " yes ", "YES"):
            rows, more = read_page({"nextPage": v, "items": [sold()]}, 1)
            self.assertTrue(more)
            self.assertEqual(list(rows), [ORDER])
        for v in (False, "false", 0, "0", "no", "NO"):
            self.assertEqual(read_page({"nextPage": v}, 1), ({}, False))
        self.assertEqual(read_page({"totalCount": "0"}, 1), ({}, False))
        for bad in (
            {},
            {"items": [sold()], "nextPage": "maybe"},
            {"items": [sold()], "totalCount": 0},
            {"items": [], "nextPage": 1},
            {"nextPage": "no", "totalCount": 3},
            {"items": [sold()], "nextPage": False, "totalCount": -1},
            {"items": [sold()], "nextPage": "yes", "totalCount": 1},
            {"items": [sold()], "nextPage": "no", "totalCount": 5},
        ):
            with self.assertRaises(WebError):
                read_page(bad, 1)

    def test_nested_sku_and_quantity_conflicts_are_not_silent(self):
        for extra in (
            {"specName": "颜色"},
            {"sku_text": "尺寸:L"},
            {"sku_props": [1]},
            {"itemInfo": {"specValue": "S"}},
            {"auctionInfo": {"buyAmount": "2"}},
            {"itemInfo": {"itemId": 123}},
            {"is_sku": True},
        ):
            self.assertFalse(eligible(sold(**extra), SELLER, 1), extra)
        self.assertTrue(
            eligible(
                sold(itemInfo={"itemId": PRODUCT, "skuInfo": []}, skuId=0), SELLER, 1
            )
        )

    def test_distinguish_completed_from_dispatched(self):
        def check(row):
            return shipped(row, SELLER, ORDER, PRODUCT, BUYER)

        self.assertTrue(check(dispatched()))
        self.assertTrue(check(sold(orderStatus="4", orderStatusMsg="交易成功")))
        self.assertFalse(check(dispatched(orderStatus=4)))
        self.assertFalse(check(dispatched(orderStatusMsg="交易成功")))
        self.assertFalse(check(dispatched(orderStatusMsg="退款成功")))
        self.assertFalse(check(dispatched(orderStatus=6)))

    def test_certificate_failure_excluded_from_transient_retries(self):
        try:
            try:
                raise ssl.SSLCertVerificationError("synthetic")
            except ssl.SSLError as cert:
                raise httpx.ConnectError("synthetic") from cert
        except httpx.ConnectError as err:
            self.assertFalse(temporary(err))
        self.assertTrue(temporary(httpx.ReadTimeout("read")))
        self.assertFalse(temporary(WebError("verification")))
        self.assertFalse(temporary(ValueError("shape")))

    def test_backoff_caps_and_clock_bounds(self):
        for attempt in range(1, 200):
            base = min(300, 5 * 2 ** (attempt - 1))
            self.assertTrue(base <= delay(attempt) <= min(300, base * 1.2))
        self.assertEqual(continuity(0, set(), [], False, 100), "stale")
        self.assertEqual(continuity(110, set(), [], False, 100), "stale")
        self.assertEqual(continuity(10, set(), [], False, 911), "stale")
        self.assertEqual(continuity(10, {"x"}, ["x"], True, 20), "ok")
        self.assertEqual(continuity(10, {"y"}, ["x"], True, 20), "gap")


class RecoveryTests(DirectFixture, unittest.IsolatedAsyncioTestCase):
    async def retry_now(self):
        self.assertIsNotNone(self.svc.connection.due)
        self.svc.connection.due = time.monotonic() - 1
        await self.svc.reconnect()

    async def post_check(self):
        return await self.c.post("/api/orders/reconcile")

    async def test_disconnect_then_recover_queued_order_once(self):
        await self.enable()
        await self.enqueue()
        self.remote.broken = "disconnect"
        await self.svc.step()
        d = await self.dash()
        self.assertEqual(
            (d["online"], d["stock"], d["jobs"][0]["status"]), (False, 2, "queued")
        )
        self.assertTrue(d["web"]["enabled"])
        self.assertEqual(d["connection"]["failures"], 1)
        self.remote.reads.clear()
        await self.svc.poll()
        await self.svc.step()
        await self.svc.reconnect()
        self.assertFalse(self.remote.reads)
        await self.retry_now()
        d = await self.dash()
        self.assertEqual(d["connection"]["failures"], 2)
        self.assertEqual(sum("网络中断" in n["message"] for n in d["notices"]), 1)
        self.remote.broken = ""
        self.remote.reads.clear()
        await self.retry_now()
        self.assertEqual(self.remote.reads, [LOGIN, SOLD])
        self.assertFalse(self.remote.sent or self.remote.consign)
        await asyncio.gather(*(self.svc.step() for _ in range(4)))
        self.assertEqual(self.remote.sent, ["code " + KEY])
        self.assertEqual(len(self.remote.consign), 1)
        d = await self.dash()
        self.assertEqual((d["stock"], d["connection"]["failures"]), (1, 0))
        self.assertEqual(sum("连接已恢复" in n["message"] for n in d["notices"]), 1)

    async def test_restore_timer_after_restart_and_catch_new_sale(self):
        await self.enable()
        self.remote.broken = 503
        await self.svc.probe()
        self.assertFalse(self.svc.online)
        await self.close()
        self.remote.reads.clear()
        self.remote.broken = ""
        self.remote.rows = [sold()]
        await self.start()
        self.assertFalse(self.remote.reads)
        self.assertFalse(self.svc.online)
        await self.retry_now()
        self.assertEqual(self.remote.reads, [LOGIN, SOLD])
        self.assertEqual((await self.dash())["today"], 1)
        await self.svc.step()
        self.assertEqual(len(self.remote.sent), 1)

    async def test_im_outage_must_revalidate_before_claim(self):
        await self.enable()
        await self.enqueue()
        self.remote.broken = "im-down"
        await self.svc.step()
        self.assertFalse(self.svc.online)
        self.assertEqual((await self.dash())["stock"], 2)
        self.remote.reads.clear()
        await self.retry_now()
        self.assertEqual(self.remote.reads, [LOGIN, IM_TOKEN])
        self.assertFalse(self.svc.online)
        self.assertEqual((await self.dash())["connection"]["failures"], 2)
        self.remote.broken = ""
        await self.retry_now()
        await self.svc.step()
        self.assertEqual(len(self.remote.sent), 1)

    async def test_bad_new_cookie_never_retries_with_previous_cookie(self):
        await self.enable()
        self.remote.broken = "disconnect"
        await self.login()
        self.assertIsNone(self.svc.connection.due)
        self.assertFalse((await self.dash())["web"]["enabled"])
        self.assertTrue((await self.dash())["connection"]["manual"])

    async def test_auth_and_rate_limit_require_manual_recovery_even_after_restart(self):
        for fault in [403, 429, "challenge", "shape"]:
            await self.enable(False)
            self.remote.broken = fault
            await self.svc.poll()
            d = await self.dash()
            self.assertTrue(d["connection"]["manual"])
            self.assertFalse(d["web"]["enabled"] or d["connection"]["retry_at"])
            self.remote.broken = ""
            self.remote.reads.clear()
            await self.close()
            await self.start()
            await self.svc.reconnect()
            self.assertFalse(self.svc.online or self.remote.reads)

    async def test_stop_while_offline_prevents_automatic_rearm(self):
        await self.enable()
        await self.enqueue()
        self.remote.broken = 502
        await self.svc.poll()
        self.assertTrue(await self.svc.set_automatic(False))
        self.remote.broken = ""
        await self.retry_now()
        await self.svc.step()
        d = await self.dash()
        self.assertTrue(d["online"])
        self.assertEqual(d["jobs"][0]["status"], "held")
        self.assertFalse(d["web"]["enabled"] or self.remote.sent)

    async def test_clear_cookie_cancels_old_reconnect_ticket(self):
        await self.enable()
        self.remote.broken = 504
        await self.svc.poll()
        ticket = self.svc.connection.due
        self.assertIsNotNone(ticket)
        await self.login("")
        self.remote.reads.clear()
        await self.svc.probe(refresh=True, retry_ticket=ticket)
        self.assertFalse(self.remote.reads or self.svc.online)
        self.assertIsNone(self.svc.connection.due)

    async def test_recovery_rejects_changed_seller(self):
        await self.enable()
        await self.enqueue()
        self.remote.broken = 500
        await self.svc.poll()
        self.remote.broken = "mismatch"
        await self.retry_now()
        d = await self.dash()
        self.assertFalse(
            d["online"] or d["web"]["enabled"] or d["connection"]["retry_at"]
        )
        self.assertEqual(d["jobs"][0]["status"], "held")

    async def test_stale_checkpoint_forces_observe_only(self):
        await self.enable()
        await self.enqueue()
        async with self.svc.db.write() as s:
            (await s.get(SyncState, 1)).last_ok = time.time() - 901
        self.remote.rows.append(sold("99000"))
        await self.svc.poll()
        await self.svc.step()
        d = await self.dash()
        self.assertTrue(d["online"])
        self.assertEqual(d["connection"]["coverage"], "stale")
        self.assertFalse(d["web"]["enabled"] or self.remote.sent)
        self.assertEqual((d["jobs"][0]["status"], d["today"]), ("held", 1))

    async def test_second_page_failure_does_not_advance_checkpoint(self):
        await self.enable()
        before = (await self.dash())["connection"]["last_ok"]
        self.remote.rows = [sold()] + [
            sold(str(400 + i), orderStatus=1) for i in range(12)
        ]
        self.remote.broken = "second"
        await self.svc.poll()
        d = await self.dash()
        self.assertFalse(d["jobs"] or d["online"])
        self.assertEqual(d["connection"]["last_ok"], before)
        self.remote.broken = ""
        await self.retry_now()
        self.assertEqual((await self.dash())["today"], 1)

    async def test_old_anchor_and_late_page_verification(self):
        self.remote.rows = [sold("82001", orderStatus=1)]
        await self.enable()
        self.remote.rows = [sold(str(90000 + i), orderStatus=1) for i in range(37)] + [
            sold(),
            *self.remote.rows,
        ]
        await self.svc.poll()
        d = await self.dash()
        self.assertEqual(d["web"]["scanned"], 39)
        self.assertEqual(d["jobs"][0]["order_id"], ORDER)
        self.assertIsNotNone(await self.svc.candidate())

    async def test_excess_backlog_never_processes_partial_window(self):
        await self.enable()
        self.remote.rows = [sold(str(10000 + i)) for i in range(101)]
        self.remote.reads.clear()
        await self.svc.poll()
        d = await self.dash()
        self.assertEqual(len(self.remote.reads), 10)
        self.assertEqual(d["connection"]["coverage"], "gap")
        self.assertFalse(d["jobs"] or self.remote.sent or d["web"]["enabled"])
        report = (await self.post_check()).json()
        self.assertTrue(report["more"])
        self.assertEqual(len(report["untracked"]), 100)

    async def test_clean_restart_after_one_overlap_never_combines_pages(self):
        await self.enable()
        first = [sold(str(i + 1000), orderStatus=1) for i in range(10)]
        clean = [sold()]
        api = self.svc.web.api
        with patch.object(
            api,
            "post",
            new=AsyncMock(
                side_effect=[
                    {"items": first, "nextPage": "yes"},
                    {"items": first[-1:], "nextPage": "no"},
                    {"items": clean, "nextPage": 0},
                ]
            ),
        ) as post:
            await self.svc.poll()
            self.assertEqual(post.await_count, 3)
        d = await self.dash()
        self.assertEqual(d["web"]["scanned"], 1)
        self.assertEqual(d["jobs"][0]["order_id"], ORDER)

    async def test_repeated_overlap_is_bounded_and_retried_later(self):
        await self.enable()
        page = [sold(str(i + 1000)) for i in range(10)]
        with patch.object(
            self.svc.web.api,
            "post",
            new=AsyncMock(return_value={"items": page, "nextPage": 1}),
        ) as post:
            await self.svc.poll()
            self.assertEqual(post.await_count, 4)
        self.assertFalse(self.svc.online or (await self.dash())["jobs"])
        self.assertIsNotNone(self.svc.connection.due)

    async def test_write_timeout_then_verified_read_only_recovery(self):
        await self.enable()
        await self.enqueue()
        self.remote.broken = "timeout"
        await self.svc.step()
        self.assertEqual((await self.dash())["jobs"][0]["status"], "im_only")
        self.remote.broken = ""
        self.remote.rows = [dispatched()]
        self.remote.reads.clear()
        await self.retry_now()
        await self.svc.poll()
        await self.svc.step()
        d = await self.dash()
        self.assertEqual(d["jobs"][0]["status"], "sent")
        self.assertEqual(
            (len(self.remote.sent), len(self.remote.consign), d["stock"]), (1, 1, 1)
        )
        self.assertFalse(d["web"]["enabled"])
        self.assertEqual(set(self.remote.reads), {LOGIN, SOLD})

    async def test_unknown_im_not_promoted_by_shipment(self):
        await self.enable()
        await self.enqueue()
        self.remote.broken = "ack-lost"
        await self.svc.step()
        self.remote.broken = ""
        self.remote.rows = [dispatched()]
        await self.retry_now()
        await self.svc.poll()
        d = await self.dash()
        self.assertEqual(d["jobs"][0]["status"], "review")
        self.assertEqual(d["jobs"][0]["check"]["result"], "unknown_im")
        self.assertEqual(len(self.remote.sent), 1)
        self.assertFalse(self.remote.consign)

    async def test_closed_after_delivery_warns_once_and_can_archive(self):
        await self.enable()
        await self.enqueue()
        await self.svc.step()
        self.remote.rows = [sold(orderStatus=6, orderStatusMsg="交易关闭")]
        await self.svc.poll()
        await self.svc.poll()
        d = await self.dash()
        self.assertEqual(d["discrepancies"], 1)
        self.assertEqual(sum("订单对账" in n["message"] for n in d["notices"]), 1)
        issues = (await self.c.get("/api/orders?scope=differences")).json()["jobs"]
        self.assertEqual(issues[0]["check"]["result"], "closed")
        self.assertEqual(issues[0]["status"], "sent")
        self.assertEqual(
            (
                await self.c.post(
                    "/api/resolve", json={"order_id": ORDER, "action": "confirm"}
                )
            ).status_code,
            200,
        )
        await self.svc.poll()
        self.assertEqual((await self.dash())["discrepancies"], 0)
        self.assertEqual(len(self.remote.sent), 1)

    async def test_untracked_reports_masked_order_no_inventory_change(self):
        await self.login()
        self.remote.rows = [sold()]
        self.remote.reads.clear()
        r = await self.post_check()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["untracked"][0]["tail"], ORDER[-4:])
        for value in (ORDER, BUYER, KEY):
            self.assertNotIn(value, r.text)
        self.assertEqual((await self.post_check()).status_code, 429)
        self.assertEqual(self.remote.reads, [SOLD])
        self.assertFalse((await self.dash())["jobs"])

    async def test_bulk_discrepancies_do_not_trigger_writes(self):
        await self.enable()
        self.remote.rows = [sold(str(200 + i)) for i in range(6)]
        await self.svc.poll()
        async with self.svc.db.write() as s:
            for job in await s.scalars(select(OrderLog)):
                if job.order_id != "205":
                    job.status = "im_only"
        self.remote.rows = [
            dispatched(bizOrderId="200"),
            dispatched(bizOrderId="201", buyerId="999"),
            sold("202", fastRefund=True),
            sold("203"),
            sold("205", orderStatus=6),
        ]
        self.remote.reads.clear()
        result = (await self.post_check()).json()
        self.assertEqual(
            (
                result["compared"],
                result["resolved"],
                result["flagged"],
                result["outside"],
                result["held"],
            ),
            (6, 1, 5, 1, 1),
        )
        d = await self.dash()
        self.assertEqual(d["discrepancies"], 5)
        self.assertEqual(d["stock"], 2)
        self.assertFalse(self.remote.sent or self.remote.consign)
        self.assertEqual(self.remote.reads, [SOLD])
        async with self.svc.db.session() as s:
            actions = set(await s.scalars(select(History.action)))
            self.assertTrue(
                {
                    "check.matched",
                    "check.identity",
                    "check.outside",
                    "check.closed",
                    "check.refund",
                }
                <= actions
            )

    async def test_slow_or_repeatedly_failed_worker_reports_unhealthy(self):
        task = asyncio.create_task(asyncio.sleep(10), name="poll")
        self.svc.tasks.append(task)
        for deadline, failures in [
            (time.monotonic() - 1, 0),
            (time.monotonic() + 100, 5),
        ]:
            self.svc.workers["poll"] = (deadline, failures)
            self.assertEqual((await self.c.get("/healthz")).status_code, 503)
        self.svc.workers["poll"] = (time.monotonic() + 100, 0)
        self.assertEqual((await self.c.get("/healthz")).status_code, 200)

    async def test_suspended_worker_cannot_win_race_against_first_fresh_poll(self):
        await self.enable()
        await self.enqueue()
        async with self.svc.db.write() as s:
            (await s.get(SyncState, 1)).last_ok = time.time() - 902
        self.remote.reads.clear()
        await self.svc.step()
        self.assertFalse(self.remote.reads or self.remote.sent)
        d = await self.dash()
        self.assertEqual(
            (d["stock"], d["jobs"][0]["status"], d["connection"]["coverage"]),
            (2, "held", "stale"),
        )

    async def test_crash_during_send_also_freezes_unstarted_jobs(self):
        await self.enable()
        self.remote.rows = [sold(), sold("99123")]
        await self.svc.poll()
        job = await self.svc.candidate()
        async with self.svc.web.prepare(job):
            self.assertIsNotNone(await self.svc.claim(job.order_id))
        await self.close()
        await self.start()
        await self.svc.poll()
        await self.svc.step()
        d = await self.dash()
        self.assertFalse(d["web"]["enabled"] or self.remote.sent)
        self.assertEqual(set(j["status"] for j in d["jobs"]), {"held", "review"})
        self.assertEqual(d["stock"], 1)

    async def test_background_reconnect_uses_real_clock_and_one_dispatch(self):
        await self.enable()
        self.remote.broken = 503
        await self.svc.poll()
        self.remote.broken = ""
        self.remote.rows = [sold()]
        await self.svc.start()
        async with asyncio.timeout(16):
            while not (
                self.remote.consign
                and (await self.dash())["jobs"][0]["status"] == "sent"
            ):
                await asyncio.sleep(0.15)
        await asyncio.sleep(0.5)
        self.assertEqual((len(self.remote.sent), len(self.remote.consign)), (1, 1))
        self.assertEqual((await self.dash())["stock"], 1)
        self.assertEqual((await self.c.get("/healthz")).status_code, 200)
