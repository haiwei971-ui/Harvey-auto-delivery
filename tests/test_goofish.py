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
from app.database import Account, CardKey, OrderLog
from app.goofish_client import GoofishClient, eligible
from app.goofish_transport import CONSIGN, IM_TOKEN, LOGIN, SOLD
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

    def handler(self, req):
        assert req.url.host == "h5api.m.goofish.com"
        assert req.method == "POST"
        assert "fake-cookie" in req.headers["Cookie"]
        assert "Cookie" not in str(req.url)
        api = req.url.params["api"]
        body = json.loads(parse_qs(req.content.decode())["data"][0])
        self.reads.append(api)
        if self.broken == "redirect":
            return httpx.Response(307, headers={"Location": "https://example.com/"})
        if self.broken == "challenge":
            return httpx.Response(
                200,
                json={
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
        elif api == IM_TOKEN:
            self.device = body["deviceId"]
            data = {"accessToken": "synthetic-im"}
        elif api == CONSIGN:
            self.consign.append(body)
            assert self.sent and KEY not in str(body)
            if self.broken == "timeout":
                raise httpx.ReadTimeout("synthetic")
            if self.broken != "unchanged":
                self.rows[0]["orderStatus"] = 3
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
            pair["cid"] = "901@goofish"
            if self.broken == "recipient":
                pair["pairSecond"] = "118@goofish"
            if self.broken == "late-refund":
                self.rows[0]["fastRefund"] = True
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
            if self.broken == "after-ack":
                self.rows[0]["orderStatusMsg"] = "申请退款"
        else:
            raise AssertionError("unexpected RPC")
        self.frames.append({"headers": {"mid": mid}, "code": 200, "body": body})

    async def receive_json(self):
        if not self.frames:
            raise TimeoutError()
        return self.frames.pop(0)


class DirectTests(unittest.IsolatedAsyncioTestCase):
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
        self.assertEqual(len(self.remote.sent), sends)
        self.assertEqual(len(self.remote.consign), consigns)

    async def test_wrong_chat(self):
        await self.verify_failure("recipient", "review", 0, 0)

    async def test_refund_during_connect(self):
        await self.verify_failure("late-refund", "review", 0, 0)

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
        await self.svc.claim()
        async with self.svc.db.write() as s:
            (await s.get(OrderLog, ORDER)).status = "im_ack"
        await self.close()
        await self.start()
        await self.svc.poll()
        await self.svc.step()
        self.assertEqual((await self.dash())["jobs"][0]["status"], "im_only")
        self.assertFalse(self.remote.sent)
