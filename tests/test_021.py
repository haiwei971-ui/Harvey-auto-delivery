"""Regression tests for Cloud 0.2.1. Offline fixtures only."""

import asyncio
import json
import secrets
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

import test_cloud
from test_goofish import DirectFixture, sold, CONSIGN
from app.cloud_store import Store, DAY
from app.database import WebBinding


class Seats(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.key = secrets.token_hex(30)
        self.pw = secrets.token_urlsafe(24)
        self.seat = Store(self.root, "HC01", self.key)
        self.now = int(time.time())
        self.enterContext(
            patch(
                "app.cloud_store.time",
                SimpleNamespace(time=lambda: self.now, monotonic=time.monotonic),
            )
        )
        self.inv = await self.seat.change(dict(action="invite", label="local"))
        self.end = self.inv["store"]["until"]

    async def reject(self, action, status=409, **args):
        before = self.seat.path.read_bytes()
        with self.assertRaises(HTTPException) as exc:
            await self.seat.change(dict(action=action, **args))
        self.assertEqual(exc.exception.status_code, status)
        self.assertEqual(self.seat.path.read_bytes(), before)

    async def test_renew_once_across_restart(self):
        for val in [None, True, float(self.end), str(self.end), self.end - 1]:
            await self.reject("renew", expected_until=val)
        await self.reject("renew")
        payload = dict(action="renew", expected_until=self.end)
        result = await asyncio.gather(
            *(self.seat.change(payload) for _ in range(8)), return_exceptions=True
        )
        self.assertEqual(sum(isinstance(r, dict) for r in result), 1)
        self.assertEqual(
            sum(isinstance(r, HTTPException) and r.status_code == 409 for r in result),
            7,
        )
        self.seat = Store(self.root, "HC01", self.key)
        await self.reject("renew", expected_until=self.end)
        self.assertEqual(self.seat.info["until"], self.end + 30 * DAY)
        self.assertEqual(len(self.seat.info["events"]), 2)
        await self.seat.change(dict(action="renew", expected_until=self.end + 30 * DAY))
        self.assertEqual(self.seat.info["until"], self.end + 60 * DAY)

    async def test_late_renewal(self):
        self.now = self.end + 2 * DAY
        r = await self.seat.change(dict(action="renew", expected_until=self.end))
        self.assertEqual(r["store"]["until"], self.now + 30 * DAY)
        await self.reject("renew", expected_until=self.end)

    async def test_short_invite_preserved_after_renew(self):
        self.now = self.end - 300
        r = await self.seat.change(dict(action="reset"))
        self.assertEqual(r["store"]["deadline"], self.end)
        await self.seat.change(dict(action="renew", expected_until=self.end))
        self.now = self.end
        with self.assertRaises(HTTPException) as e:
            await self.seat.login(dict(password=self.pw, invitation=r["invitation"]))
        self.assertEqual(e.exception.status_code, 401)
        r = await self.seat.change(dict(action="reset"))
        self.assertEqual(r["store"]["deadline"], self.now + DAY)
        self.assertTrue(
            (await self.seat.login(dict(password=self.pw, invitation=r["invitation"])))[
                "mock"
            ]
        )

    async def test_last_second_and_inactive(self):
        self.now = self.end - 1
        r = await self.seat.change(dict(action="reset"))
        await self.seat.login(dict(password=self.pw, invitation=r["invitation"]))
        await self.seat.change(dict(action="pause"))
        await self.reject("reset")
        await self.seat.change(dict(action="resume"))
        self.now = self.end
        await self.reject("reset")
        self.assertTrue(self.seat.info["password"])

    async def test_legacy_deadline(self):
        old = dict(self.seat.info, deadline=self.end + 600)
        self.seat.path.write_text(json.dumps(old))
        self.seat = Store(self.root, "HC01", self.key)
        self.assertEqual(self.seat.overview()["deadline"], self.end)
        self.now = self.end + 1
        await self.seat.change(dict(action="renew", expected_until=self.end))
        self.assertEqual(self.seat.overview()["status"], "stale")
        with self.assertRaises(HTTPException):
            await self.seat.login(
                dict(password=self.pw, invitation=self.inv["invitation"])
            )


async def wait_ready(svc):
    async with asyncio.timeout(9):
        while not svc.dispatch_ready():
            await asyncio.sleep(0.04)


class Fleet(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_cloud.TestCloud.asyncSetUp
    change = test_cloud.TestCloud.change
    activate = test_cloud.TestCloud.activate
    enter = test_cloud.TestCloud.enter

    async def test_repeated_renew_from_two_consoles(self):
        h = await self.activate("HC01")
        old = self.seats["HC01"].info["until"]

        async def post():
            return await self.ops.post(
                "/operator/stores/HC01", json=dict(action="renew", expected_until=old)
            )

        responses = await asyncio.gather(post(), post())
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        self.assertEqual(self.seats["HC01"].info["until"], old + 30 * DAY)
        self.assertEqual(
            (await self.portal.get("/api/dashboard", headers=h)).status_code, 401
        )
        h["Authorization"] = "Bearer " + (await self.enter("HC01")).json()["token"]
        self.assertEqual((await post()).status_code, 409)
        self.assertEqual(
            (await self.portal.get("/api/dashboard", headers=h)).status_code, 200
        )

    async def test_dispatch_restart(self):
        h = await self.activate("HC01")
        s = self.seats["HC01"]
        svc = s.worker
        other = self.seats["HC02"].worker._dispatcher
        await self.portal.put(
            "/api/settings",
            headers=h,
            json=dict(delay_min=0, delay_max=0, interval=0.1, channel="off"),
        )

        async def post(key):
            return await self.portal.post(
                "/api/mock/event",
                headers=h,
                json=dict(
                    kind="paid", order_id=key, buyer_id="test", item_id="demo-card"
                ),
            )

        async with svc.dispatch:
            self.assertEqual((await post("first")).json()["result"], "queued")
            task = svc._dispatcher
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.assertFalse(s.overview()["healthy"])
            self.assertFalse(s.overview()["online"])
            self.assertEqual((await self.ops.get("/healthz/stores")).status_code, 503)
            self.assertEqual((await post("rejected")).status_code, 503)
        await wait_ready(svc)
        self.assertIsNot(task, svc._dispatcher)
        self.assertEqual((await post("first")).json()["result"], "duplicate")
        self.assertEqual((await post("second")).status_code, 200)
        async with asyncio.timeout(8):
            while True:
                d = (await self.portal.get("/api/dashboard", headers=h)).json()
                if len(d["jobs"]) == 2 and all(
                    x["status"] == "sent" for x in d["jobs"]
                ):
                    break
                await asyncio.sleep(0.1)
        self.assertEqual(d["stock"], 3)
        self.assertTrue(all(x["attempts"] == 1 for x in d["jobs"]))
        self.assertEqual((await self.ops.get("/healthz/stores")).status_code, 200)
        self.assertTrue(any("发货任务异常退出" in n["message"] for n in d["notices"]))
        self.assertIs(other, self.seats["HC02"].worker._dispatcher)
        self.assertEqual(sum(t.get_name() == "step" for t in svc.tasks), 1)

    async def test_recovery_retry_and_shutdown(self):
        svc = self.seats["HC02"].worker
        original = svc.db.recover_dispatch
        calls = []

        async def once(*args):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("simulated unavailable database")
            return await original(*args)

        with patch.object(svc.db, "recover_dispatch", side_effect=once):
            svc._dispatcher.cancel()
            await wait_ready(svc)
            self.assertEqual(len(calls), 2)
        new = svc._dispatcher
        new.cancel()
        await svc.stop()
        self.assertIs(svc._dispatcher, new)
        self.assertTrue(svc._watcher.done())
        self.assertTrue(all(t.done() for t in svc.tasks))


class UncertainDelivery(DirectFixture, unittest.IsolatedAsyncioTestCase):
    async def interrupt(self, ack):
        await self.enable()
        self.remote.rows = [sold(), sold("99123")]
        await self.svc.poll()
        svc = self.svc
        entered = asyncio.Event()
        api = svc.web.api
        original = api.post

        async def block(*args, **kwargs):
            if ack and args[0] != CONSIGN:
                return await original(*args, **kwargs)
            entered.set()
            await asyncio.Event().wait()

        with patch.object(
            api if ack else svc.web, "post" if ack else "send", side_effect=block
        ):
            await svc.start()
            await asyncio.wait_for(entered.wait(), 8)
            svc._dispatcher.cancel()
            await wait_ready(svc)
        await svc.step()
        d = await self.dash()
        self.assertEqual(
            {x["status"] for x in d["jobs"]}, {"im_only" if ack else "review", "held"}
        )
        self.assertFalse(svc.web.since or self.remote.consign)
        self.assertEqual(d["stock"], 1)
        self.assertEqual(len(self.remote.sent), int(ack))
        async with svc.db.session() as session:
            self.assertFalse((await session.get(WebBinding, 1)).since)

    async def test_during_send(self):
        await self.interrupt(False)

    async def test_after_im_receipt(self):
        await self.interrupt(True)
