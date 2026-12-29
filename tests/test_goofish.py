"""Synthetic, offline protocol fixtures. No request leaves the test process."""

import asyncio
import base64
import json
import secrets
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
from sqlalchemy import select

from app.config import Config
from app.database import Account, CardKey, OrderLog, stock
from app.goofish_client import GoofishClient, eligible
from app.goofish_transport import CONSIGN, IM_TOKEN, LOGIN, SOLD, Chat
from app.main import create_app

TEST_COOKIE = "unb=123456789; _m_h5_tk=test-only_001; session=fake-cookie"
KEY = "not-a-real-activation-code"
PRODUCT = "55522211"
ORDER = "12345678912345678901"
BUYER = "987654321"


def sold(key=ORDER, **change):
    return {
        "bizOrderId": key,
        "auctionId": PRODUCT,
        "buyerId": BUYER,
        "createTime": int(time.time() * 1000) + 1000,
        "orderStatus": 2,
        "orderStatusMsg": "等待卖家发货",
        "fastRefund": False,
        "totalFee": "8.50",
        "buyAmount": 1,
        **change,
    }


class Platform:
    def __init__(self):
        self.rows = []
        self.reads = []
        self.consign = []
        self.sent = []
        self.frames = []
        self.broken = ""
        self.rotated = False

    def order(self, key):
        # Several orders can share one buyer, item and conversation.
        matches = [r for r in self.rows if str(r["bizOrderId"]) == str(key)]
        if len(matches) != 1:
            raise AssertionError("synthetic order missing or ambiguous")
        return matches[0]

    def handler(self, req):
        assert req.url.host == "h5api.m.goofish.com"
        assert req.method == "POST"
        assert "fake-cookie" in req.headers["Cookie"]
        assert "Cookie" not in str(req.url)
        api = req.url.params["api"]
        body = json.loads(parse_qs(req.content.decode())["data"][0])
        self.reads.append(api)
        if self.broken == "disconnect" or (
            self.broken == "im-down" and api == IM_TOKEN
        ):
            raise httpx.ConnectError("test disconnected")
        if self.broken in (403, 429, 500, 502, 503, 504):
            return httpx.Response(self.broken)
        if self.broken == "second" and api == SOLD and body["offsetRow"] == 10:
            raise httpx.ReadTimeout("second page")
        if self.broken == "redirect":
            return httpx.Response(307, headers={"Location": "https://example.com/"})
        if self.broken == "challenge":
            return httpx.Response(
                200,
                json={
                    "api": api,
                    "ret": ["RGV587_ERROR::blocked"],
                    "data": {"url": "https://example.org/verify"},
                },
            )
        if self.broken == "rotate" and not self.rotated:
            self.rotated = True
            return httpx.Response(
                200,
                headers={"set-cookie": "_m_h5_tk=fresh_002; Path=/; Secure"},
                json={"ret": ["FAIL_SYS_TOKEN_EXOIRED::expired"]},
            )
        if self.rotated:
            assert "_m_h5_tk=fresh_002" in req.headers["Cookie"]
        if api == LOGIN:
            data = {"userId": 123456789 if self.broken != "mismatch" else 22334455}
        elif api == SOLD:
            offset = body["offsetRow"]
            assert req.url.params["v"] == "5.0"
            data = {
                "items": self.rows[offset : offset + 10],
                "nextPage": len(self.rows) > offset + 10,
            }
            if self.broken == "shape":
                data = {"items": "wrong"}
            if self.broken == "missing-items":
                data = {"nextPage": False, "totalCount": 4}
            if self.broken == "missing-api":
                return httpx.Response(200, json={"ret": ["SUCCESS::ok"], "data": data})
            if self.broken == "business-error":
                data["success"] = "FALSE"
        elif api == IM_TOKEN:
            self.device = body["deviceId"]
            data = {"accessToken": "synthetic-im"}
        elif api == CONSIGN:
            self.consign.append(body)
            assert self.sent and KEY not in str(body)
            if self.broken == "timeout":
                raise httpx.ReadTimeout("synthetic")
            if self.broken != "unchanged":
                row = self.order(body["orderId"])
                row["orderStatus"] = 3
                if self.broken != "contradiction":
                    row["orderStatusMsg"] = "卖家已发货，等待买家确认收货"
            data = {}
        else:
            raise AssertionError("unexpected API")
        return httpx.Response(
            200, json={"api": api, "ret": ["SUCCESS::调用成功"], "data": data}
        )

    @asynccontextmanager
    async def connect(self):
        yield self

    async def send_json(self, request):
        if "lwp" not in request:
            return
        path = request["lwp"]
        mid = request["headers"]["mid"]
        body = {}
        if path == "/reg":
            assert request["headers"]["did"] == self.device
            assert request["headers"]["token"] == "synthetic-im"
            assert "fake-cookie" not in str(request)
        elif path == "/r/SingleChatConversation/create":
            pair = request["body"][0].copy()
            self.chat_order = pair["extension"]["orderId"]
            pair["cid"] = "901@goofish"
            if self.broken == "recipient":
                pair["pairSecond"] = "118@goofish"
            if self.broken == "late-refund":
                self.order(self.chat_order)["fastRefund"] = True
            if self.broken == "missing-order":
                pair["extension"].pop("orderId")
            if self.broken == "missing-item":
                pair["extension"].pop("itemId")
            body = {"singleChatConversation": pair}
        elif path == "/r/MessageSend/sendByReceiverScope":
            msg, people = request["body"]
            assert people["actualReceivers"] == [
                BUYER + "@goofish",
                "123456789@goofish",
            ]
            decoded = json.loads(base64.b64decode(msg["content"]["custom"]["data"]))
            self.sent.append(decoded["text"]["text"])
            self.frames.extend(
                [
                    {"lwp": "/s/push", "headers": {"mid": mid}, "code": 200},
                    {
                        "headers": {"mid": "unrelated"},
                        "code": 200,
                        "body": {"messageId": "other"},
                    },
                ]
            )
            if self.broken == "ack-lost":
                return
            if self.broken != "missing-id":
                body = {
                    "messageId": "456",
                    "cid": msg["cid"],
                    "extension": {"senderUserId": "123456789"},
                }
            if self.broken == "missing-sender":
                del body["extension"]
            if self.broken == "missing-cid":
                del body["cid"]
            if self.broken == "after-ack":
                self.order(self.chat_order)["orderStatusMsg"] = "申请退款"
        else:
            raise AssertionError("unexpected RPC")
        self.frames.append({"headers": {"mid": mid}, "code": 200, "body": body})

    async def receive_json(self):
        if not self.frames:
            raise TimeoutError()
        return self.frames.pop(0)


class DirectFixture:
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(secrets.token_hex(32), Path(self.tmp.name), mock=False)
        self.remote = Platform()
        await self.start()

    async def start(self):
        def adapter(db):
            return GoofishClient(
                db, httpx.MockTransport(self.remote.handler), self.remote.connect
            )

        with patch("app.main.GoofishClient", side_effect=adapter):
            self.app = create_app(self.cfg, workers=False)
            self.lifespan = self.app.router.lifespan_context(self.app)
            await self.lifespan.__aenter__()
        self.svc = self.app.state.service
        self.c = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://local",
            headers={"Authorization": "Bearer " + self.cfg.admin_token},
        )

    async def close(self):
        await self.c.aclose()
        await self.lifespan.__aexit__(None, None, None)

    async def asyncTearDown(self):
        await self.close()
        self.tmp.cleanup()

    async def dash(self):
        return (await self.c.get("/api/dashboard")).json()

    async def login(self, cookie=TEST_COOKIE):
        return (await self.c.post("/api/account", json={"cookie": cookie})).json()

    async def enable(self, card=True):
        self.assertTrue((await self.login())["online"])
        rule = {
            "item_id": PRODUCT,
            "title": "fixture",
            "unit_price": "8.50",
            "fee_unit": "yuan",
            "mode": "card" if card else "fixed",
            "template": "code {card}" if card else "guide",
        }
        self.assertEqual(
            (await self.c.put("/api/products", json=rule)).status_code, 200
        )
        if card:
            res = await self.c.post(
                "/api/cards", json={"item_id": PRODUCT, "lines": KEY + "\nextra"}
            )
            self.assertEqual(res.json()["added"], 2)
        res = await self.c.put(
            "/api/settings",
            json={"delay_min": 0, "delay_max": 0, "interval": 0.1, "channel": "off"},
        )
        self.assertEqual(res.status_code, 200)
        res = await self.c.post("/api/account/automatic/true")
        self.assertEqual(res.status_code, 200, res.text)

    async def enqueue(self):
        self.remote.rows = [sold()]
        await self.svc.poll()
        self.assertEqual((await self.dash())["jobs"][0]["status"], "queued")


class DirectTests(DirectFixture, unittest.IsolatedAsyncioTestCase):
    async def test_web_end_to_end_and_restart(self):
        await self.enable()
        await self.enqueue()
        await asyncio.gather(self.svc.poll(), self.svc.step(), self.svc.step())
        self.assertEqual(self.remote.sent, ["code " + KEY])
        self.assertEqual(len(self.remote.consign), 1)
        self.assertEqual(self.remote.consign[0]["orderId"], ORDER)
        self.assertEqual(self.remote.consign[0]["tradeText"], "")
        self.assertEqual((await self.dash())["jobs"][0]["status"], "sent")
        await self.close()
        await self.start()
        self.remote.rows = [sold()]
        await self.svc.poll()
        await self.svc.step()
        d = await self.dash()
        self.assertTrue(d["web"]["enabled"])
        self.assertEqual(
            (len(self.remote.sent), len(self.remote.consign), d["stock"]), (1, 1, 1)
        )
        async with self.svc.db.session() as s:
            card = await s.scalar(select(CardKey).where(CardKey.order_id == ORDER))
            self.assertEqual(card.buyer_id, BUYER)
        for needle in (KEY, "fake-cookie", "synthetic-im"):
            self.assertNotIn(needle, str(d))
            self.assertNotIn(needle, (self.svc.db.root / "delivery.log").read_text())

    async def test_observe_and_exclude_old_orders(self):
        self.remote.rows = [sold()]
        await self.login()
        await self.svc.poll()
        d = await self.dash()
        self.assertTrue(d["online"])
        self.assertEqual(d["web"]["waiting"], 1)
        self.assertFalse(d["web"]["enabled"])
        self.assertNotIn(BUYER, str(d))
        self.assertNotIn(ORDER, str(d))
        self.assertNotIn(IM_TOKEN, self.remote.reads)
        await self.enable()
        self.remote.rows.append(sold("81234", createTime=1000000000))
        await self.svc.poll()
        self.assertFalse((await self.dash())["jobs"])

    async def test_read_only_im_check(self):
        self.assertEqual((await self.c.post("/api/account/test-im")).status_code, 409)
        await self.login()
        result = await self.c.post("/api/account/test-im")
        self.assertEqual(result.status_code, 200)
        d = await self.dash()
        self.assertTrue(d["web"]["im_checked"])
        self.assertFalse(d["web"]["enabled"])
        self.assertFalse(self.remote.sent or self.remote.consign)
        self.assertEqual(self.remote.reads, [LOGIN, SOLD, IM_TOKEN])

    async def test_missing_evidence_holds(self):
        for missing in (
            "fastRefund",
            "orderStatusMsg",
            "buyerId",
            "auctionId",
            "totalFee",
            "buyAmount",
            "createTime",
        ):
            row = sold()
            del row[missing]
            self.assertFalse(eligible(row, "123456789", time.time() - 10), missing)
        self.assertFalse(
            eligible(sold(orderStatusMsg="未知平台状态"), "123456789", time.time() - 10)
        )

    async def test_bad_identifiers_and_cookie_replacement(self):
        for cookie in ("fake", "unb=123456789", "unb=1; unb=2; _m_h5_tk=t_3"):
            self.assertFalse((await self.login(cookie))["online"])
        self.assertFalse(self.remote.reads)
        self.remote.broken = "mismatch"
        self.assertFalse((await self.login())["online"])
        self.remote.broken = ""
        self.assertTrue((await self.login())["online"])
        self.assertFalse(
            (await self.login(TEST_COOKIE.replace("123456789", "777")))["online"]
        )
        async with self.svc.db.session() as s:
            stored = self.svc.db.open((await s.get(Account, 1)).cookie)
            self.assertEqual(stored, TEST_COOKIE)
        self.assertTrue((await self.login(None))["online"])
        await self.login("")
        self.assertFalse((await self.dash())["settings"]["cookie"])

    async def test_token_update_and_failed_challenge(self):
        self.remote.broken = "rotate"
        self.assertTrue((await self.login())["online"])
        self.assertEqual(self.remote.reads, [LOGIN, LOGIN, SOLD])
        async with self.svc.db.session() as s:
            self.assertIn(
                "_m_h5_tk=fresh_002", self.svc.db.open((await s.get(Account, 1)).cookie)
            )
        self.remote.broken = "challenge"
        await self.svc.probe()
        self.assertFalse(self.svc.online)
        self.assertNotIn("example.org", str(await self.dash()))

    async def test_redirect_and_unknown_payload_stop(self):
        for failure in ("redirect", "shape"):
            self.remote.broken = failure
            self.assertFalse((await self.login())["online"])
        self.assertEqual(self.remote.reads, [LOGIN, LOGIN, SOLD])

    async def test_pending_only_and_pagination(self):
        await self.enable(False)
        self.remote.rows = [sold(str(250 + i), orderStatus=1) for i in range(10)] + [
            sold()
        ]
        await self.svc.poll()
        self.assertEqual((await self.dash())["today"], 1)
        self.remote.rows = [sold()]
        await self.svc.step()
        self.assertEqual(self.remote.sent, ["guide"])
        self.assertEqual((await self.dash())["jobs"][0]["status"], "sent")

    def test_unpaid_refunded_cross_seller_quantity_and_price(self):
        for changes in (
            {"orderStatus": 1},
            {"orderStatus": 3},
            {"fastRefund": "true"},
            {"refundStatus": 1},
            {"orderStatusMsg": "退款中"},
            {"sellerId": "111"},
            {"buyAmount": 2},
            {"buyAmount": None},
            {"totalFee": 0},
            {"totalFee": "NaN"},
            {"createTime": "?"},
            {"buyerId": "123456789"},
        ):
            with self.subTest(input=changes):
                self.assertFalse(
                    eligible(sold(**changes), "123456789", time.time() - 60)
                )

    async def test_refund_before_claim_no_key_consumed(self):
        await self.enable()
        await self.enqueue()
        self.remote.rows[0]["fastRefund"] = True
        await self.svc.step()
        d = await self.dash()
        self.assertEqual((d["jobs"][0]["status"], d["stock"]), ("held", 2))
        self.assertFalse(self.remote.sent)

    async def test_disarm_freezes_queued_orders(self):
        await self.enable()
        await self.enqueue()
        await self.c.post("/api/account/automatic/false")
        await self.svc.step()
        d = await self.dash()
        self.assertEqual((d["jobs"][0]["status"], d["stock"]), ("held", 2))
        self.assertFalse(d["web"]["enabled"])

    async def verify_failure(self, mode, state, sends, consigns):
        await self.enable()
        await self.enqueue()
        self.remote.broken = mode
        await self.svc.step()
        await self.svc.step()
        self.assertEqual((await self.dash())["jobs"][0]["status"], state)
        if not sends:
            self.assertEqual((await self.dash())["stock"], 2)
            self.assertIsNone(
                (
                    await self.c.get("/api/orders/detail", params={"order_id": ORDER})
                ).json()["card_id"]
            )
        self.assertEqual(len(self.remote.sent), sends)
        self.assertEqual(len(self.remote.consign), consigns)

    async def test_wrong_chat(self):
        await self.verify_failure("recipient", "held", 0, 0)

    async def test_refund_during_connect(self):
        await self.verify_failure("late-refund", "held", 0, 0)

    async def test_unrelated_ack_does_not_count(self):
        await self.verify_failure("ack-lost", "review", 1, 0)

    async def test_missing_message_id_does_not_count(self):
        await self.verify_failure("missing-id", "review", 1, 0)

    async def test_no_consign_on_refund_after_im(self):
        await self.verify_failure("after-ack", "im_only", 1, 0)

    async def test_consign_timeout_no_redelivery(self):
        await self.verify_failure("timeout", "im_only", 1, 1)

    async def test_consign_success_without_status_change(self):
        await self.verify_failure("unchanged", "im_only", 1, 1)

    async def test_crash_after_im_never_resends(self):
        await self.enable()
        await self.enqueue()
        job = await self.svc.candidate()
        async with self.svc.web.prepare(job):
            self.assertIsNotNone(await self.svc.claim(ORDER))
        async with self.svc.db.write() as s:
            (await s.get(OrderLog, ORDER)).status = "im_ack"
        await self.close()
        await self.start()
        await self.svc.poll()
        await self.svc.step()
        self.assertEqual((await self.dash())["jobs"][0]["status"], "im_only")
        self.assertFalse(self.remote.sent)

    async def test_missing_chat_item(self):
        await self.verify_failure("missing-item", "held", 0, 0)

    async def test_missing_chat_order(self):
        await self.verify_failure("missing-order", "held", 0, 0)

    async def test_missing_im_sender_stays_unknown(self):
        await self.verify_failure("missing-sender", "review", 1, 0)

    async def test_missing_im_cid_stays_unknown(self):
        await self.verify_failure("missing-cid", "review", 1, 0)

    async def test_inconsistent_shipment_status(self):
        await self.verify_failure("contradiction", "im_only", 1, 1)

    async def test_recheck_only_reads_matching_order_never_resends(self):
        await self.verify_failure("timeout", "im_only", 1, 1)
        self.remote.broken = ""
        self.assertTrue((await self.login())["online"])
        self.remote.reads.clear()

        async def check():
            return await self.c.post("/api/orders/recheck", json={"order_id": ORDER})

        row = sold(orderStatus=3, orderStatusMsg="已发货")
        for rows in (
            [],
            [sold()],
            [{**row, "buyerId": "8888"}],
            [{**row, "auctionId": "8888"}],
            [{**row, "inRefund": True}],
            [{**row, "orderStatusMsg": "交易关闭"}],
        ):
            self.remote.rows = rows
            self.assertEqual((await check()).json(), {"status": "im_only"})
        self.remote.rows = [row]
        self.assertEqual((await check()).json(), {"status": "sent"})
        self.assertEqual((await check()).status_code, 409)
        self.assertEqual(set(self.remote.reads), {SOLD})
        self.assertEqual((len(self.remote.sent), len(self.remote.consign)), (1, 1))
        self.assertEqual((await self.dash())["stock"], 1)

    async def test_disarm_during_chat_preflight(self):
        await self.enable()
        await self.enqueue()
        entered, release = asyncio.Event(), asyncio.Event()
        original = Chat.conversation

        async def delayed(chat, *args):
            result = await original(chat, *args)
            entered.set()
            await release.wait()
            return result

        with patch.object(Chat, "conversation", delayed):
            worker = asyncio.create_task(self.svc.step())
            await asyncio.wait_for(entered.wait(), 5)
            stop = asyncio.create_task(self.svc.set_automatic(False))
            await asyncio.wait_for(self.svc.web.stopping.wait(), 5)
            release.set()
            await asyncio.wait_for(asyncio.gather(stop, worker), 5)
        d = await self.dash()
        self.assertEqual((d["jobs"][0]["status"], d["stock"]), ("held", 2))
        self.assertFalse(self.remote.sent or self.remote.consign or d["web"]["enabled"])

    async def test_stop_after_private_message_blocks_consign(self):
        await self.enable()
        await self.enqueue()
        deliver = Chat.deliver

        async def halt(chat, *args):
            await deliver(chat, *args)
            self.svc.web.stopping.set()

        with patch.object(Chat, "deliver", halt):
            await self.svc.step()
        self.assertEqual((await self.dash())["jobs"][0]["status"], "im_only")
        self.assertEqual(len(self.remote.sent), 1)
        self.assertFalse(self.remote.consign)

    async def test_cannot_skip_chat_verification_by_claiming_directly(self):
        await self.enable()
        await self.enqueue()
        self.assertIsNone(await self.svc.claim(ORDER))
        self.assertIsNone(await self.svc.claim())
        self.assertEqual((await self.dash())["stock"], 2)

    async def test_invalidated_rule_stops_before_contact(self):
        await self.enable()
        await self.enqueue()
        rule = (await self.c.get("/api/products/" + PRODUCT)).json()
        result = await self.c.put("/api/products", json={**rule, "enabled": False})
        self.assertEqual(result.status_code, 200)
        self.remote.reads.clear()
        await self.svc.step()
        self.assertFalse(self.remote.reads or self.remote.sent)
        d = await self.dash()
        self.assertEqual((d["jobs"][0]["status"], d["stock"]), ("held", 2))

    async def test_session_can_stop_but_cannot_arm(self):
        await self.enable()
        token = (await self.c.post("/api/session")).json()["token"]
        h = {"Authorization": "Bearer " + token}
        self.assertEqual(
            (await self.c.post("/api/account/automatic/false", headers=h)).status_code,
            200,
        )
        self.assertEqual(
            (await self.c.post("/api/account/automatic/true", headers=h)).status_code,
            403,
        )
        self.assertFalse((await self.dash())["web"]["enabled"])

    async def test_conflicting_or_ambiguous_orders(self):
        await self.enable()
        cases = [
            {"skuId": "100"},
            {"skuInfo": {"color": "red"}},
            {"isBargain": True},
            {"orderStatusMsg": "未确认是否已付款"},
            {"orderStatusMsg": "买家已付定金"},
            {"orderStatusMsg": "已付款后等待核实"},
            {"totalFee": "1e3"},
            {"fastRefund": False, "refundStatus": "pending"},
            {"createTime": int(time.time()) + 100},
        ]
        self.remote.rows = [sold(str(900 + i), **x) for i, x in enumerate(cases)]
        await self.svc.poll()
        d = await self.dash()
        self.assertEqual(d["web"]["excluded"], len(cases))
        self.assertTrue(all(row["excluded"] for row in d["web"]["recent"]))
        self.assertFalse(d["jobs"])

    async def test_identical_page_duplicates_stop_poll(self):
        await self.enable()
        r = sold()
        self.remote.rows = [r, r]
        await self.svc.poll()
        d = await self.dash()
        self.assertFalse(d["online"] or d["jobs"] or d["web"]["enabled"])

    async def test_stop_inside_claim_rolls_back_stock_and_audit(self):
        await self.enable()
        await self.enqueue()

        async def interrupt(s, item, sku_id=""):
            result = await stock(s, item, sku_id)
            if result == 1:
                self.svc.web.stopping.set()
            return result

        with patch("app.delivery_service.stock", side_effect=interrupt):
            await self.svc.step()
        d = await self.dash()
        self.assertEqual(
            (d["stock"], d["jobs"][0]["status"], d["jobs"][0]["attempts"]),
            (2, "held", 0),
        )
        detail = (
            await self.c.get("/api/orders/detail", params={"order_id": ORDER})
        ).json()
        self.assertNotIn("card.bound", [e["action"] for e in detail["history"]])
        self.assertFalse(self.remote.sent or self.remote.consign)

    async def test_session_cannot_edit_running_delivery_template(self):
        await self.enable()
        token = (await self.c.post("/api/session")).json()["token"]
        headers = {"Authorization": "Bearer " + token}
        rule = (await self.c.get("/api/products/" + PRODUCT, headers=headers)).json()
        r = await self.c.put(
            "/api/products", headers=headers, json={**rule, "template": "wrong {card}"}
        )
        self.assertEqual(r.status_code, 403)
        self.assertEqual((await self.c.get("/api/products/" + PRODUCT)).json(), rule)

    async def test_old_queued_order_held_after_disarm_enable_and_restart(self):
        await self.enable()
        await self.enqueue()
        self.assertTrue(await self.svc.set_automatic(False))
        self.assertTrue(await self.svc.set_automatic(True))
        await self.close()
        await self.start()
        await self.svc.poll()
        await self.svc.step()
        d = await self.dash()
        self.assertEqual((d["stock"], d["jobs"][0]["status"]), (2, "held"))
        self.assertFalse(self.remote.sent or self.remote.consign)

    async def test_ambiguous_list_or_business_rejection_cannot_start_listening(self):
        for broken in ("missing-items", "missing-api", "business-error"):
            self.remote.broken = broken
            self.assertFalse((await self.login())["online"], broken)
            self.assertFalse((await self.dash())["settings"]["cookie"], broken)
        self.assertFalse(self.remote.sent or self.remote.consign)

    async def test_clear_session_during_verification_never_sends(self):
        await self.enable()
        await self.enqueue()
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.svc.web.scan

        async def delayed():
            entered.set()
            await release.wait()
            return await original()

        with patch.object(self.svc.web, "scan", delayed):
            worker = asyncio.create_task(self.svc.step())
            await asyncio.wait_for(entered.wait(), 5)
            clear = asyncio.create_task(self.login(""))
            await asyncio.wait_for(self.svc.web.stopping.wait(), 5)
            release.set()
            await asyncio.wait_for(asyncio.gather(clear, worker), 5)
        d = await self.dash()
        self.assertEqual((d["jobs"][0]["status"], d["stock"]), ("held", 2))
        self.assertFalse(
            d["settings"]["cookie"] or self.remote.sent or self.remote.consign
        )
