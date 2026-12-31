"""Five simultaneous isolated workspaces over HTTP. No seller network or production files."""

import asyncio
import secrets
import tempfile
import time
import unittest
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from app.cloud_store import SLOTS, Store
from app.main import create_app
from app.edge import panel
from app.config import Config
from app.worker import build


@asynccontextmanager
async def fleet(root):
    async with AsyncExitStack() as stack:
        keys = {s: secrets.token_hex(32) for s in SLOTS}
        operator = secrets.token_hex(32)
        hosts = {}
        seats = {}
        for slot in SLOTS:
            store = Store(root / slot, slot, keys[slot])
            cfg = Config(
                secrets.token_hex(32),
                root / slot,
                data_key=Fernet.generate_key().decode(),
            )
            app = create_app(cfg, store=store)
            await stack.enter_async_context(app.router.lifespan_context(app))
            hosts[slot.lower()] = httpx.ASGITransport(app)
            seats[slot] = store

        async def route(req):
            return await hosts[req.url.host].handle_async_request(req)

        transport = httpx.MockTransport(route)
        ops = panel(True, transport, operator, keys)
        edge = panel(False, transport)
        yield ops, edge, operator, seats


class TestCloud(unittest.IsolatedAsyncioTestCase):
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
        self.assertEqual((await self.ops.get("/operator/stores")).status_code, 401)
        r = await self.ops.post(
            "/operator/login", headers={"Authorization": "Bearer " + key}
        )
        self.ops.headers["Authorization"] = "Bearer " + r.json()["token"]
        self.password = secrets.token_hex(16)

    async def change(self, slot, action):
        data = {"action": action, "label": "test " + slot}
        if action == "renew":
            data["expected_until"] = int(self.seats[slot].info["until"])
        return await self.ops.post("/operator/stores/" + slot, json=data)

    async def enter(self, slot, invitation=""):
        return await self.portal.post(
            "/cloud/login",
            headers={"X-Workspace": slot},
            json={"password": self.password, "invitation": invitation},
        )

    async def activate(self, slot):
        r = await self.change(slot, "invite")
        self.assertEqual(r.status_code, 200, r.text)
        invitation = r.json()["invitation"]
        r = await self.enter(slot, invitation)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((await self.enter(slot, invitation)).status_code, 401)
        return {"X-Workspace": slot, "Authorization": "Bearer " + r.json()["token"]}

    async def test_five_independent(self):
        self.assertEqual((await self.ops.get("/healthz/stores")).status_code, 200)
        self.assertEqual((await self.portal.get("/healthz/stores")).status_code, 404)
        accounts = await asyncio.gather(*(self.activate(s) for s in SLOTS))
        r = await self.ops.get("/operator/stores")
        self.assertEqual([x["status"] for x in r.json()], ["active"] * 5)
        self.assertNotIn(self.password, r.text)
        self.assertEqual((await self.change("HC06", "invite")).status_code, 404)
        self.assertEqual((await self.change("HC01", "invite")).status_code, 409)
        self.assertEqual(len({s.worker.db.key for s in self.seats.values()}), 5)
        for h in accounts:
            for slot in SLOTS:
                r = await self.portal.get(
                    "/api/dashboard", headers={**h, "X-Workspace": slot}
                )
                if slot == h["X-Workspace"]:
                    self.assertEqual(r.status_code, 200, r.text)
                    self.assertTrue(r.json()["mock"])
                else:
                    self.assertEqual(r.status_code, 401)

        async def simulate(i, h):
            r = await self.portal.put(
                "/api/settings",
                headers=h,
                json={
                    "delay_min": 0,
                    "delay_max": 0,
                    "interval": 0.1,
                    "channel": "off",
                },
            )
            self.assertEqual(r.status_code, 200)
            order = {
                "kind": "paid",
                "order_id": "same-order",
                "buyer_id": "buyer",
                "item_id": "demo-card",
                "quantity": 1,
            }
            for _ in range(2):
                r = await self.portal.post("/api/mock/event", headers=h, json=order)
                self.assertEqual(r.status_code, 200, r.text)
            r = await self.portal.post(
                "/api/cards",
                headers=h,
                json={"lines": "fixture-" + str(i), "item_id": "demo-card"},
            )
            self.assertEqual(r.json()["added"], 1)
            for _ in range(24):
                d = (await self.portal.get("/api/dashboard", headers=h)).json()
                if d["jobs"][0]["status"] == "sent":
                    break
                await asyncio.sleep(0.15)
            self.assertEqual([j["status"] for j in d["jobs"]], ["sent"])
            self.assertEqual(d["stock"], 5)
            addr = "/api/cards/export?item_id=demo-card"
            self.assertEqual((await self.portal.post(addr, headers=h)).status_code, 403)
            r = await self.portal.post(
                "/cloud/confirm", headers=h, json={"password": self.password}
            )
            confirm = {**h, "X-Confirm": r.json()["proof"]}
            result = await self.portal.post(addr, headers=confirm)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(
                [v for v in result.text.splitlines() if v.startswith("fixture-")],
                ["fixture-" + str(i)],
            )
            self.assertEqual(
                (await self.portal.post(addr, headers=confirm)).status_code, 403
            )

        await asyncio.gather(*(simulate(i, h) for i, h in enumerate(accounts)))

    async def test_management(self):
        h = await self.activate("HC01")
        for p in ["/operator/stores", "/internal/seat", "/web/ops.js"]:
            self.assertEqual((await self.portal.get(p, headers=h)).status_code, 404)
        self.assertEqual(
            (await self.portal.post("/api/session", headers=h)).status_code, 404
        )
        self.assertEqual(
            (
                await self.portal.post(
                    "/api/account", headers=h, json={"cookie": "test-only"}
                )
            ).status_code,
            403,
        )
        self.assertEqual((await self.change("HC01", "pause")).status_code, 200)
        self.assertEqual((await self.enter("HC01")).status_code, 403)
        await self.change("HC01", "resume")
        self.assertEqual(
            (await self.portal.get("/api/dashboard", headers=h)).status_code, 401
        )
        self.assertEqual((await self.enter("HC01")).status_code, 200)
        store = self.seats["HC01"]
        store.info["until"] = int(time.time()) - 1
        self.assertEqual((await self.enter("HC01")).status_code, 403)
        await self.change("HC01", "renew")
        self.assertEqual((await self.enter("HC01")).status_code, 200)
        invitation = (await self.change("HC01", "reset")).json()["invitation"]
        self.assertEqual((await self.enter("HC01")).status_code, 401)
        self.assertEqual((await self.enter("HC01", invitation)).status_code, 200)
        self.assertNotIn(invitation, store.path.read_text())
        self.assertNotIn(self.password, store.path.read_text())
        self.assertTrue(Store(self.root / "HC01", "HC01", store.control).active())
        self.assertRaises(ValueError, Store, self.root / "HC01", "HC02", store.control)

    async def test_revoke_before_send(self):
        h = await self.activate("HC03")
        store = self.seats["HC03"]
        async with store.worker.dispatch:
            r = await self.portal.post(
                "/api/mock/event",
                headers=h,
                json={
                    "kind": "paid",
                    "order_id": "pending",
                    "buyer_id": "buyer",
                    "item_id": "demo-card",
                },
            )
            self.assertEqual(r.json()["result"], "queued")
            await self.change("HC03", "pause")
        await store.worker.step()
        from app.database import stock

        async with store.worker.db.session() as s:
            self.assertEqual(await stock(s, "demo-card"), 5)

    async def test_one_confirmation_per_manual_withdrawal(self):
        h = await self.activate("HC01")
        route = "/api/cards/withdraw"
        data = dict(action="manual", order_id="first", item_id="demo-card", card_id=1)
        self.assertEqual(
            (await self.portal.post(route, headers=h, json=data)).status_code, 403
        )
        r = await self.portal.post(
            "/cloud/confirm", headers=h, json={"password": self.password}
        )
        proof = {**h, "X-Confirm": r.json()["proof"]}
        result = await self.portal.post(route, headers=proof, json=data)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["code"])
        self.assertEqual(
            (await self.portal.post(route, headers=proof, json=data)).status_code, 403
        )
        self.assertEqual(
            (await self.portal.get("/api/dashboard", headers=h)).json()["stock"], 4
        )

    async def test_protect_active_seller(self):
        env = dict(
            HC_ROOT=str(self.root),
            HC_RESERVED="111111",
            HC_SELLER="111111",
            HC_ALLOW_LIVE="confirmed",
        )
        with patch.dict("os.environ", env, clear=True):
            with self.assertRaises(ValueError):
                build()
        env.pop("HC_RESERVED")
        with patch.dict("os.environ", env, clear=True):
            with self.assertRaises(ValueError):
                build()

    async def test_allowed_seller_expiry_and_restart(self):
        from test_goofish import Platform, TEST_COOKIE, PRODUCT
        from app.goofish_client import GoofishClient

        remote = Platform()
        root = self.root / "direct"
        control = secrets.token_hex(32)
        cfg = Config(
            secrets.token_hex(32),
            root,
            mock=False,
            data_key=Fernet.generate_key().decode(),
        )

        def make():
            return Store(root, "HC02", control, "123456789")

        def adapter(db):
            return GoofishClient(
                db, httpx.MockTransport(remote.handler), remote.connect
            )

        with patch("app.main.GoofishClient", side_effect=adapter):
            store = make()
            app = create_app(cfg, workers=False, store=store)
            async with app.router.lifespan_context(app):
                invite = await store.change(dict(action="invite", label="fixture"))
                auth = await store.login(
                    dict(invitation=invite["invitation"], password=self.password)
                )
                svc = store.worker
                await svc.probe(
                    refresh=True, cookie=TEST_COOKIE.replace("123456789", "222222222")
                )
                self.assertFalse(svc.online)
                self.assertEqual(remote.reads, [])
                await svc.probe(refresh=True, cookie=TEST_COOKIE)
                self.assertTrue(svc.online, svc.reason)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://localhost"
                ) as c:
                    response = await c.put(
                        "/api/products",
                        headers={"Authorization": "Bearer " + auth["token"]},
                        json=dict(
                            item_id=PRODUCT,
                            title="Example",
                            revision="new",
                            mode="card",
                            template="{card}",
                            fee_unit="yuan",
                            unit_price="8.50",
                        ),
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(await svc.set_automatic(True))
                self.assertTrue(svc.web.since)
                store.info["until"] = int(time.time()) - 5
                self.assertFalse(await svc.set_automatic(True))
                await store.change(
                    dict(action="renew", expected_until=store.info["until"])
                )
                self.assertFalse(svc.web.since)
                self.assertTrue(await svc.set_automatic(True))
                await store.change(dict(action="pause"))
                self.assertFalse(store.active())
                self.assertFalse(svc.web.since)
                await store.change(dict(action="resume"))
                self.assertTrue(await svc.set_automatic(True))
            store = make()
            app = create_app(cfg, workers=False, store=store)
            async with app.router.lifespan_context(app):
                self.assertTrue(store.active())
                self.assertFalse(store.worker.web.since)
                self.assertFalse(store.overview()["automatic"])
                self.assertFalse(remote.sent or remote.consign)
