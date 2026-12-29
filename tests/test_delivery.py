"""Isolated SQLite files and stub transports. No secrets, no external I/O."""

import asyncio
import json
import secrets
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select

from app.config import Config
from app.database import (
    Account,
    CardKey,
    Database,
    History,
    Notice,
    OrderLog,
    ProductRule,
    stock,
)
from app.delivery_service import DeliveryService
from app.main import create_app
from app.notifier import target
from app.xianyu_client import Event, GatewayClient, MockClient, NotSent, Offline


def paid(i="A", item="demo-card", buyer="buyer"):
    return Event(kind="paid", order_id=str(i), item_id=item, buyer_id=buyer)


class StoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.config = Config(secrets.token_hex(25), Path(self.folder.name))
        self.db = Database(self.config)
        await self.db.start()
        self.client = MockClient()
        self.client.send = AsyncMock()
        self.service = DeliveryService(self.db, self.client)
        await self.service.probe(refresh=True)
        async with self.db.write() as s:
            a = await s.get(Account, 1)
            a.delay_min = a.delay_max = a.interval = 0

    async def asyncTearDown(self):
        await self.service.stop()
        await self.db.stop()
        self.folder.cleanup()

    async def job(self, key="A"):
        async with self.db.session() as s:
            return await s.get(OrderLog, key)

    async def test_concurrent_replay_and_duplicate_buyer(self):
        results = await asyncio.gather(
            *(self.service.submit(paid()) for _ in range(36))
        )
        self.assertEqual(results.count("queued"), 1)
        self.assertEqual(results.count("duplicate"), 35)
        await asyncio.gather(*(self.service.step() for _ in range(10)))
        self.assertEqual(await self.service.submit(paid(buyer="other")), "conflict")
        self.assertEqual((await self.job()).status, "sent")
        self.client.send.assert_awaited_once()
        self.assertIn("DEMO-ONLY-0001", self.client.send.await_args.args[-1])
        async with self.db.session() as s:
            self.assertEqual(await stock(s, "demo-card"), 4)
            key = await s.scalar(select(CardKey).where(CardKey.order_id == "A"))
            self.assertEqual((key.buyer_id, key.status), ("buyer", "used"))
            notes = (await s.scalars(select(Notice))).all()
            self.assertEqual(sum("库存不足" in n.message for n in notes), 1)

    async def test_conflict_before_dispatch_holds_and_deduplicates_alerts(self):
        await self.service.submit(paid())
        for i in range(5):
            self.assertEqual(await self.service.submit(paid(buyer="other")), "conflict")
        await self.service.step()
        self.assertEqual((await self.job()).status, "held")
        self.client.send.assert_not_called()
        async with self.db.session() as s:
            self.assertEqual(await stock(s, "demo-card"), 5)
            notes = (await s.scalars(select(Notice.message))).all()
            self.assertEqual(sum("不一致" in n for n in notes), 1)

    async def test_partial_restocks_skip_blocked_job_without_stranding_next(self):
        for i in range(8):
            await self.service.submit(paid(i))
            await self.service.step()
        async with self.db.write() as s:
            self.assertEqual(await self.db.add_cards(s, "demo-card", ["ONE", "ONE"]), 1)
        self.assertEqual(
            [(await self.job(str(i))).status for i in (5, 6, 7)],
            ["queued", "empty", "empty"],
        )
        self.assertEqual(
            await self.service.submit(paid(5, item="demo-guide")), "conflict"
        )
        await self.service.step()
        self.assertEqual(
            [(await self.job(str(i))).status for i in (5, 6, 7)],
            ["held", "sent", "empty"],
        )
        self.assertIn("ONE", self.client.send.await_args.args[-1])
        self.assertEqual(self.client.send.await_count, 6)

    async def multi_rule(self):
        async with self.db.write() as s:
            rule = await s.get(ProductRule, ("demo-card", ""))
            rule.unit_cents = 29
            rule.max_qty = 2
            rule.template = self.db.seal("{card}")

    def multi_event(self, i):
        return Event(
            kind="paid",
            item_id="demo-card",
            buyer_id="buyer",
            order_id=str(i),
            quantity=2,
            paid_amount="0.58",
        )

    async def test_two_card_claims_are_atomic_under_contention(self):
        await self.multi_rule()
        await asyncio.gather(
            *(self.service.submit(self.multi_event(i)) for i in range(10))
        )
        result = await asyncio.gather(*(self.service.claim() for _ in range(10)))
        batches = [r[2].splitlines() for r in result if r]
        self.assertEqual([len(b) for b in batches], [2, 2])
        self.assertEqual(len(set(batches[0] + batches[1])), 4)
        async with self.db.session() as s:
            cards = list(await s.scalars(select(CardKey).order_by(CardKey.id)))
            self.assertEqual([c.slot for c in cards], [1, 2, 1, 2, None])
            self.assertEqual(cards[0].order_id, cards[1].order_id)
            self.assertNotEqual(cards[0].order_id, cards[2].order_id)

    async def test_confirmed_rejection_reuses_all_cards(self):
        await self.multi_rule()
        self.client.send.side_effect = [NotSent(), None]
        await self.service.submit(self.multi_event("a"))
        await self.service.step()
        async with self.db.write() as s:
            (await s.get(OrderLog, "a")).due = 0
        await self.service.step()
        calls = self.client.send.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(len(calls[0].args[-1].splitlines()), 2)

    async def test_order_total_or_price_change_holds_entire_group(self):
        await self.multi_rule()
        await self.service.submit(self.multi_event(1))
        self.assertEqual(
            await self.service.submit(
                self.multi_event(1).model_copy(update={"paid_amount": "0.57"})
            ),
            "conflict",
        )
        await self.service.submit(self.multi_event(2))
        async with self.db.write() as s:
            (await s.get(ProductRule, ("demo-card", ""))).unit_cents = 30
        await self.service.step()
        for i in ("1", "2"):
            self.assertEqual((await self.job(i)).status, "held")
        self.client.send.assert_not_awaited()

    async def test_concurrent_claims_and_replenishment(self):
        await asyncio.gather(*(self.service.submit(paid(i)) for i in range(12)))
        # Intentionally bypass the in-process dispatch lock and race SQLite connections.
        claims = await asyncio.gather(*(self.service.claim() for _ in range(12)))
        self.assertEqual(len({j[2] for j in claims if j}), 5)
        self.assertEqual(sum(x is None for x in claims), 7)
        async with self.db.write() as s:
            rows = (await s.scalars(select(CardKey))).all()
            self.assertEqual(len({k.order_id for k in rows}), 5)
            self.assertNotIn(None, {k.order_id for k in rows})
            self.assertEqual(
                await self.db.add_cards(
                    s, "demo-card", ["ONE", "ONE", "DEMO-ONLY-0001"]
                ),
                1,
            )
        await self.service.step()
        self.assertIn("ONE", self.client.send.await_args.args[-1])

    async def test_rollback_releases_inventory(self):
        await self.service.submit(paid())
        with patch("app.delivery_service.stock", side_effect=RuntimeError("rollback")):
            with self.assertRaises(RuntimeError):
                await self.service.claim()
        async with self.db.session() as s:
            self.assertEqual(await stock(s, "demo-card"), 5)
        self.assertEqual((await self.job()).status, "queued")
        await self.service.step()
        self.client.send.assert_awaited_once()

    async def test_timeout_no_resend_and_no_secret_log(self):
        self.client.send.side_effect = TimeoutError("DEMO-ONLY-0001 cookie-secret")
        await self.service.submit(paid())
        await self.service.step()
        self.assertEqual((await self.job()).status, "review")
        self.assertEqual(await self.service.submit(paid()), "duplicate")
        await self.service.step()
        self.client.send.assert_awaited_once()
        log = (self.db.root / "delivery.log").read_text()
        self.assertNotIn("DEMO-ONLY", log)
        self.assertNotIn("cookie-secret", log)

    async def test_confirmed_rejection_backoff_same_card(self):
        self.client.send.side_effect = [NotSent(), None]
        await self.service.submit(paid())
        await self.service.step()
        self.assertGreater((await self.job()).due, time.time() + 1)
        await self.service.step()
        self.client.send.assert_awaited_once()
        async with self.db.write() as s:
            (await s.get(OrderLog, "A")).due = 0
        await self.service.step()
        calls = self.client.send.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual((await self.job()).status, "sent")

    async def test_upgrade_without_history_preserves_inventory_and_recovers_once(self):
        await self.service.submit(paid())
        await self.service.claim()
        async with self.db.engine.begin() as conn:
            for name in ("history_received", "history_transition"):
                await conn.exec_driver_sql("DROP TRIGGER " + name)
            await conn.exec_driver_sql("DROP TABLE history")
        await self.db.stop()
        await self.db.start()
        await self.db.stop()
        await self.db.start()
        self.assertEqual((await self.job()).status, "review")
        async with self.db.session() as s:
            self.assertEqual(await stock(s, "demo-card"), 4)
            self.assertEqual(
                (await s.scalars(select(History.action))).all(), ["job.review"]
            )
        await self.service.step()
        self.client.send.assert_not_called()

    async def test_crash_recovery_and_single_writer(self):
        other = Database(self.config)
        with self.assertRaises(RuntimeError):
            await other.start()
        await other.stop()
        await self.service.submit(paid())
        await self.service.claim()
        await self.service.submit(paid("B"))
        await self.db.stop()
        await self.db.start()
        self.assertEqual((await self.job()).status, "review")
        await self.service.step()
        self.assertEqual((await self.job("B")).status, "sent")
        self.client.send.assert_awaited_once()
        self.assertEqual(self.client.send.await_args.args[1], "B")

    async def test_fixed_snapshot_and_offline_gate(self):
        await self.service.submit(paid(item="demo-guide"))
        async with self.db.write() as s:
            (await s.get(ProductRule, ("demo-guide", ""))).template = self.db.seal(
                "changed"
            )
        self.client.intercepted = True
        await self.service.probe()
        self.assertFalse(self.service.online)
        await self.service.step()
        self.client.send.assert_not_called()
        await self.service.probe(refresh=True, cookie="fake-session")
        await self.service.step()
        self.assertEqual(self.client.send.await_args.args[0], "fake-session")
        self.assertIn("example.com", self.client.send.await_args.args[-1])
        async with self.db.session() as s:
            self.assertEqual(await stock(s, "demo-card"), 5)
            self.assertNotIn("fake-session", (await s.get(Account, 1)).cookie)

    async def test_rate_limit_and_random_delay(self):
        async with self.db.write() as s:
            a = await s.get(Account, 1)
            a.delay_min, a.delay_max, a.interval = 3, 8, 60
        start = time.time()
        await self.service.submit(paid())
        self.assertTrue(start + 3 <= (await self.job()).due <= time.time() + 8)
        await self.service.step()
        self.client.send.assert_not_called()
        async with self.db.write() as s:
            a = await s.get(Account, 1)
            a.delay_min = a.delay_max = 0
        await self.service.submit(paid("B"))
        await self.service.submit(paid("C"))
        await self.service.step()
        await self.service.step()
        self.client.send.assert_awaited_once()

    async def test_notice_delivery_and_no_secret_in_payload(self):
        async with self.db.write() as s:
            account = await s.get(Account, 1)
            account.channel = "webhook"
            account.endpoint = self.db.seal("https://example.org/hook")
        await self.service.submit(paid())
        await self.service.step()
        with patch(
            "app.delivery_service.notify", new=AsyncMock(side_effect=[False, True])
        ) as send:
            await self.service.push()
            await self.service.push()
            self.assertEqual(send.await_count, 2)
            self.assertIn("库存不足", send.await_args.args[-1])
            self.assertNotIn("DEMO-ONLY", str(send.await_args_list))
        async with self.db.session() as s:
            self.assertEqual(
                (await s.scalars(select(Notice.status).order_by(Notice.id))).all(),
                ["pending", "sent"],
            )


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.cfg = Config(secrets.token_hex(25), Path(self.folder.name))
        self.app = create_app(self.cfg, workers=False)
        self.context = self.app.router.lifespan_context(self.app)
        await self.context.__aenter__()
        self.c = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://local",
            headers={"Authorization": "Bearer " + self.cfg.admin_token},
        )
        self.svc = self.app.state.service

    async def asyncTearDown(self):
        await self.c.aclose()
        await self.context.__aexit__(None, None, None)
        self.folder.cleanup()

    async def test_admin_session_revocation_expiry_and_export_gate(self):
        start = await self.c.post("/api/session")
        self.assertEqual(start.status_code, 200)
        self.assertNotIn(self.cfg.admin_token, start.text)
        token = start.json()["token"]
        self.assertNotIn(token, repr(self.app.state.access.sessions))
        auth = {"Authorization": "Bearer " + token}
        self.assertEqual(
            (await self.c.get("/api/dashboard", headers=auth)).status_code, 200
        )
        for path in ("session", "cards/export?item_id=demo-card"):
            r = await self.c.post("/api/" + path, headers=auth)
            self.assertEqual(r.status_code, 403)
            self.assertNotIn("DEMO-ONLY", r.text)
        self.assertEqual(
            (await self.c.delete("/api/session", headers=auth)).status_code, 200
        )
        self.assertEqual(
            (await self.c.get("/api/dashboard", headers=auth)).status_code, 401
        )
        token = (await self.c.post("/api/session")).json()["token"]
        access = self.app.state.access
        access.sessions[next(iter(access.sessions))] = time.monotonic() - 1
        self.assertEqual(
            (
                await self.c.get(
                    "/api/dashboard", headers={"Authorization": "Bearer " + token}
                )
            ).status_code,
            401,
        )

    async def test_auth_before_parsing_and_rate_limit(self):
        token = (await self.c.post("/api/session")).json()["token"]
        for i in range(12):
            r = await self.c.post(
                "/api/account",
                headers={"Authorization": "Bearer invalid"},
                content=b"not valid JSON",
            )
            self.assertEqual(r.status_code, 401)
            self.assertEqual(r.headers["cache-control"], "no-store")
        blocked = await self.c.post("/api/session")
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("retry-after", blocked.headers)
        self.assertEqual(
            (
                await self.c.get(
                    "/api/dashboard", headers={"Authorization": "Bearer " + token}
                )
            ).status_code,
            200,
        )

    async def test_body_limits_and_duplicate_auth(self):
        path = "/api/account"
        for body, code in [(b"text", 415), (b"x" * 131073, 413)]:
            self.assertEqual((await self.c.post(path, content=body)).status_code, code)

        async def chunks():
            yield b"a" * 65536
            yield b"a" * 65537

        r = await self.c.post(
            path, content=chunks(), headers={"Content-Type": "application/json"}
        )
        self.assertEqual(r.status_code, 413)
        duplicate = [("Authorization", "Bearer " + self.cfg.admin_token)] * 2
        self.assertEqual(
            (await self.c.post(path, json={}, headers=duplicate)).status_code, 400
        )
        self.assertEqual(
            (
                await self.c.post(path, json={}, headers={"Content-Encoding": "gzip"})
            ).status_code,
            415,
        )

    async def test_preview_no_mutation_or_secret_disclosure(self):
        payload = {
            "item_id": "demo-card",
            "lines": "\ufeffA-secret\nA-secret\nDEMO-ONLY-0001\nB-secret",
        }
        result = await self.c.post("/api/cards/preview", json=payload)
        self.assertEqual(
            result.json(), dict(total=4, new=2, in_file=1, in_db=1, waiting=0)
        )
        self.assertEqual((await self.c.get("/api/dashboard")).json()["stock"], 5)
        responses = await asyncio.gather(
            *(self.c.post("/api/cards", json=payload) for _ in range(3))
        )
        self.assertEqual(sum(r.json()["added"] for r in responses), 2)
        self.assertEqual(
            (await self.c.post("/api/cards/preview", json=payload)).json()["new"], 0
        )
        exported = await self.c.post("/api/cards/export?item_id=demo-card")
        self.assertEqual(exported.text.count("A-secret"), 1)
        dashboard = await self.c.get("/api/dashboard")
        self.assertEqual(dashboard.json()["stock"], 7)
        self.assertEqual(
            dashboard.json()["activity"][0]["action"], "cards.export.unused"
        )
        self.assertNotIn("A-secret", dashboard.text)
        self.assertNotIn("A-secret", (self.svc.db.root / "delivery.log").read_text())

    async def test_revision_blocks_stale_form_and_duplicate_create(self):
        product = (await self.c.get("/api/products/demo-card")).json()
        self.assertEqual(
            (
                await self.c.put("/api/products", json={**product, "title": "新版"})
            ).status_code,
            200,
        )
        for rev in (product["revision"], "new"):
            updated = await self.c.put(
                "/api/products", json={**product, "revision": rev}
            )
            self.assertEqual(updated.status_code, 409)
        self.assertEqual(
            (await self.c.get("/api/products/demo-card")).json()["title"], "新版"
        )

    async def test_literal_filter_pagination_and_private_history(self):
        async with self.svc.db.write() as s:
            for i in range(53):
                await self.svc.ingest(
                    s, paid("ID_" + str(i), item="no-rule", buyer="private-buyer")
                )
        page = (await self.c.get("/api/orders?scope=attention&q=ID_")).json()
        self.assertTrue(page["has_more"])
        self.assertEqual(len(page["jobs"]), 50)
        self.assertNotIn("private-buyer", str(page))
        self.assertFalse((await self.c.get("/api/orders?q=%25")).json()["jobs"])
        last = (await self.c.get("/api/orders?scope=attention&offset=50")).json()
        self.assertEqual(len(last["jobs"]), 3)
        self.assertFalse(last["has_more"])
        self.assertEqual((await self.c.get("/api/orders?offset=-1")).status_code, 422)
        await self.svc.submit(paid())
        async with self.svc.db.write() as s:
            (await s.get(OrderLog, "A")).due = 0
        await self.svc.step()
        r = await self.c.get("/api/orders/detail?order_id=A")
        self.assertIsNotNone(r.json()["card_id"])
        self.assertNotIn("DEMO-ONLY", r.text)
        self.assertEqual(
            {h["action"] for h in r.json()["history"]},
            {"job.queued", "card.bound", "job.sending", "job.sent"},
        )
        self.assertEqual(
            (await self.c.get("/api/orders?status=sent")).json()["jobs"][0]["order_id"],
            "A",
        )

    async def test_keyword_collision_ignores_case(self):
        payload = {"keyword": "TEST", "match": "exact", "answer": "ok"}
        self.assertEqual(
            (await self.c.put("/api/replies", json=payload)).status_code, 200
        )
        self.assertEqual(
            (
                await self.c.put("/api/replies", json={**payload, "keyword": "Test"})
            ).status_code,
            409,
        )

    async def test_signout_during_request_rejects_pending_body(self):
        token = (await self.c.post("/api/session")).json()["token"]
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        }

        async def chunks():
            yield b'{"item_id":"demo-card",'
            self.assertEqual(
                (await self.c.delete("/api/session", headers=headers)).status_code, 200
            )
            yield b'"lines":"unwanted"}'

        response = await self.c.post("/api/cards", headers=headers, content=chunks())
        self.assertEqual(response.status_code, 401)
        self.assertEqual((await self.c.get("/api/dashboard")).json()["stock"], 5)

    async def test_dead_background_task_is_not_reported_healthy(self):
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        self.svc.tasks.append(task)
        self.assertEqual((await self.c.get("/healthz")).status_code, 503)

    async def test_browser_cannot_submit_secrets_as_url_without_js(self):
        r = await self.c.get("/")
        self.assertIn("form-action 'none'", r.headers["content-security-policy"])
        self.assertGreater(r.text.count("<form "), 0)
        self.assertEqual(r.text.count("<form "), r.text.count('<form method="post"'))

    async def test_change_channel_waits_for_old_notification_and_retains_pending_locally(
        self,
    ):
        prefs = {
            "delay_min": 0,
            "delay_max": 0,
            "interval": 0.1,
            "channel": "webhook",
            "endpoint": "https://example.org/old",
        }
        self.assertEqual(
            (await self.c.put("/api/settings", json=prefs)).status_code, 200
        )
        await self.svc.submit(paid("first"))
        await self.svc.submit(paid("second"))
        entered, release = asyncio.Event(), asyncio.Event()

        async def send(channel, endpoint, chat, text):
            self.assertEqual(endpoint, prefs["endpoint"])
            entered.set()
            await release.wait()
            return True

        with patch("app.delivery_service.notify", side_effect=send) as notify:
            task = asyncio.create_task(self.svc.push())
            await asyncio.wait_for(entered.wait(), 5)
            change = asyncio.create_task(
                self.c.put(
                    "/api/settings",
                    json={**prefs, "endpoint": "https://example.org/new"},
                )
            )
            await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(task, 5)
            self.assertEqual((await change).status_code, 200)
            await self.svc.push()
            self.assertEqual(notify.await_count, 1)
        async with self.svc.db.session() as s:
            states = (await s.scalars(select(Notice.status).order_by(Notice.id))).all()
            self.assertEqual(states, ["sent", "local"])

    async def test_auth_static_validation_redaction(self):
        for path in ["/", "/web/app.js", "/web/styles.css", "/healthz"]:
            self.assertEqual((await self.c.get(path)).status_code, 200)
        self.assertEqual(
            (
                await self.c.get("/api/dashboard", headers={"Authorization": "wrong"})
            ).status_code,
            401,
        )
        self.assertEqual(
            (
                await self.c.post(
                    "/api/cards/export?item_id=demo-card", headers={"Authorization": ""}
                )
            ).status_code,
            401,
        )
        self.assertEqual(
            (await self.c.get("/web/../data/mock/store.db")).status_code, 404
        )
        res = await self.c.post(
            "/api/account", json={"cookie": "secret-session", "bad": "input"}
        )
        self.assertEqual(res.status_code, 422)
        self.assertNotIn("secret-session", res.text)
        await self.c.post("/api/account", json={"cookie": "secret-session"})
        dash = await self.c.get("/api/dashboard")
        self.assertNotIn("secret-session", dash.text)
        self.assertTrue(dash.json()["settings"]["cookie"])
        self.assertEqual(dash.headers["cache-control"], "no-store")

    async def test_import_export_and_templates(self):
        rule = dict(item_id="license", title="Test", mode="card", template="invalid")
        self.assertEqual(
            (await self.c.put("/api/products", json=rule)).status_code, 422
        )
        rule["template"] = "{card}"
        self.assertEqual(
            (await self.c.put("/api/products", json=rule)).status_code, 200
        )
        res = await self.c.post(
            "/api/cards",
            json={"item_id": "license", "lines": "alpha\nbeta\nalpha\nDEMO-ONLY-0002"},
        )
        self.assertEqual(res.json(), {"added": 2, "duplicates": 2})
        self.assertNotIn("alpha", (await self.c.get("/api/cards?item_id=license")).text)
        download = await self.c.post("/api/cards/export?item_id=license")
        self.assertEqual(set(download.text.splitlines()), {"alpha", "beta"})

    async def test_replies_exact_priority_and_dedup(self):
        await self.c.put(
            "/api/replies",
            json={"keyword": "怎么发货", "match": "exact", "answer": "exact"},
        )
        evt = {
            "kind": "message",
            "item_id": "demo-card",
            "message_id": "1",
            "buyer_id": "b",
            "text": "怎么发货",
        }
        cases = [
            ("1", "怎么发货", "queued"),
            ("1", "怎么发货", "duplicate"),
            ("2", "请问怎么发货", "queued"),
            ("3", "other", "ignored"),
        ]
        for mid, body, result in cases:
            evt.update(message_id=mid, text=body)
            self.assertEqual(
                (await self.c.post("/api/mock/event", json=evt)).json()["result"],
                result,
            )
        async with self.svc.db.session() as s:
            self.assertEqual(
                self.svc.db.open((await s.get(OrderLog, "reply:1")).body), "exact"
            )
            self.assertIn(
                "付款后", self.svc.db.open((await s.get(OrderLog, "reply:2")).body)
            )
        self.assertEqual((await self.c.get("/api/dashboard")).json()["today"], 0)

    async def test_notification_settings_offline_and_manual_binding(self):
        prefs = {
            "delay_min": 0,
            "delay_max": 0,
            "interval": 0.1,
            "channel": "webhook",
            "endpoint": "https://127.0.0.1/hook",
        }
        self.assertEqual(
            (await self.c.put("/api/settings", json=prefs)).status_code, 422
        )
        prefs["endpoint"] = "https://example.com/private-hook"
        self.assertEqual(
            (await self.c.put("/api/settings", json=prefs)).status_code, 200
        )
        with patch("app.main.notify", new=AsyncMock(return_value=True)):
            self.assertEqual((await self.c.post("/api/notify/test")).status_code, 200)
        self.assertNotIn("private-hook", (await self.c.get("/api/dashboard")).text)
        self.assertFalse((await self.c.post("/api/mock/offline")).json()["online"])
        event = paid(item="new").model_dump()
        self.assertEqual(
            (await self.c.post("/api/mock/event", json=event)).status_code, 409
        )
        await self.c.post("/api/account", json={})
        self.assertEqual(
            (await self.c.post("/api/mock/event", json=event)).json()["result"],
            "unmapped",
        )
        await self.c.put(
            "/api/products",
            json=dict(item_id="new", title="new", mode="fixed", template="hello"),
        )
        self.assertEqual(
            (
                await self.c.post(
                    "/api/resolve", json={"order_id": "A", "action": "bind"}
                )
            ).status_code,
            200,
        )
        await self.svc.step()
        self.assertEqual(
            (await self.c.get("/api/dashboard")).json()["jobs"][0]["status"], "sent"
        )

    async def test_live_isolation_without_gateway(self):
        app = create_app(
            Config(self.cfg.admin_token, self.cfg.data_dir, mock=False), workers=False
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://local",
                headers=self.c.headers,
            ) as c,
        ):
            dash = (await c.get("/api/dashboard")).json()
            self.assertFalse(dash["online"])
            self.assertEqual(dash["stock"], 0)
            self.assertEqual(
                (await c.post("/api/mock/event", json=paid().model_dump())).status_code,
                404,
            )
            self.assertFalse(
                (await c.post("/api/account", json={"cookie": "test"})).json()["online"]
            )

    async def test_gateway_contract_and_replayed_poll(self):
        cfg = Config(
            self.cfg.admin_token,
            self.cfg.data_dir,
            False,
            gateway="https://example.org",
            gateway_token="token",
        )
        client = GatewayClient(cfg)
        await client.close()
        calls = []

        def handler(req):
            data = json.loads(req.content)
            self.assertEqual(data["cookie"], "test")
            calls.append(data)
            if req.url.path == "/events":
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "cursor": "next",
                        "events": [paid().model_dump()] * 2,
                    },
                )
            if req.url.path == "/send":
                return httpx.Response(
                    200,
                    json={"status": "sent", "idempotency_key": data["idempotency_key"]},
                )
            return httpx.Response(200, json={"status": "online"})

        client.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        svc = DeliveryService(self.svc.db, client)
        try:
            async with svc.db.write() as s:
                a = await s.get(Account, 1)
                a.delay_min = a.delay_max = 0
            await svc.probe(refresh=True, cookie="test")
            await svc.poll()
            await svc.poll()
            self.assertTrue(svc.online)
            self.assertEqual(calls[2]["cursor"], "next")
            await svc.step()
            self.assertEqual(calls[-1]["idempotency_key"], "A")
            self.assertEqual((await self.c.get("/api/dashboard")).json()["stock"], 4)
            with patch.object(
                client.http, "post", new=AsyncMock(return_value=httpx.Response(403))
            ):
                with self.assertRaises(Offline):
                    await client.heartbeat("test")
        finally:
            await svc.stop()

    def test_public_notification_endpoints(self):
        for u in [
            "http://example.com",
            "https://localhost",
            "https://[::1]/",
            "https://169.254.169.254",
            "https://127.1",
            "https://user:pass@example.com",
            "https://example.com:4444",
        ]:
            with self.assertRaises(ValueError):
                target("webhook", u, "", "msg")
        self.assertEqual(
            target("telegram", "123:abcdef", "42", "msg")[1]["chat_id"], "42"
        )
        self.assertEqual(
            target("bark", "https://api.day.app/device", "", "msg")[1]["body"], "msg"
        )
        self.assertEqual(
            target(
                "wecom",
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=example",
                "",
                "msg",
            )[1]["text"]["content"],
            "msg",
        )
