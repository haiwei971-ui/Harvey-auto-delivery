"""Cloud regressions from 7bf1410. No account, network or real Docker required."""

import asyncio
import contextlib
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import event
from app.acceptance import Expectation, evaluate
from test_goofish import DirectFixture, ORDER, PRODUCT, sold


class DeliveryReview(DirectFixture, unittest.IsolatedAsyncioTestCase):
    async def observe(self, **extra):
        await self.enable()
        row = sold(sellerId="123456789", **extra)
        self.remote.rows = [row]
        expected = Expectation(
            source="live",
            tail=ORDER[-4:],
            item_id=PRODUCT,
            quantity=1,
            total="8.50",
            fee_unit="yuan",
            phase="waiting",
        )
        accepted = evaluate(expected, {ORDER: row}, "123456789")["passed"]
        await self.svc.poll()
        await self.svc.step()
        dash = await self.dash()
        # 依次为逐单验收、私信数、平台发货请求数和剩余卡数。
        return accepted, len(self.remote.sent), len(self.remote.consign), dash["stock"]

    async def test_normal_control(self):
        self.assertEqual(await self.observe(), (True, 1, 1, 1))

    async def test_closing_control(self):
        self.assertEqual(
            await self.observe(
                attributes={"orderStatus": 6, "orderStatusMsg": "交易关闭"}
            ),
            (False, 0, 0, 2),
        )

    async def test_amount_control(self):
        self.assertEqual(
            await self.observe(attributes={"actualPay": "1.00"}), (False, 0, 0, 2)
        )

    async def test_conflicting_payment(self):
        self.assertEqual(
            await self.observe(
                attributes={"orderStatus": 1, "orderStatusMsg": "等待买家付款"}
            ),
            (False, 0, 0, 2),
        )

    async def test_conflicting_parties(self):
        self.assertEqual(
            await self.observe(
                itemInfo={"buyerId": "55555555", "sellerId": "33333333"}
            ),
            (False, 0, 0, 2),
        )

    async def test_final_write_recovers_without_process_restart(self):
        await self.enable()
        await self.enqueue()
        engine = self.svc.db.engine.sync_engine
        failures = 0
        reached = asyncio.Event()

        def fail_four_writes(conn, cursor, sql, params, context, many):
            nonlocal failures
            if sql.startswith("UPDATE jobs") and "sent" in params and failures < 4:
                failures += 1
                if failures == 4:
                    reached.set()
                raise sqlite3.OperationalError("synthetic write interruption")

        event.listen(engine, "before_cursor_execute", fail_four_writes)
        try:
            await self.svc.start()
            await asyncio.wait_for(reached.wait(), timeout=25)
            async with self.svc.control:
                pass  # 上一轮派发已结束。
        finally:
            event.remove(engine, "before_cursor_execute", fail_four_writes)
        await self.login()
        await self.svc.reconcile()
        await self.svc.poll()
        await self.svc.step()
        dash = await self.dash()
        health = (await self.c.get("/healthz")).status_code
        status = dash["jobs"][0]["status"]
        self.assertEqual(health, 200)
        self.assertFalse(dash["web"]["enabled"])
        self.assertEqual(
            (len(self.remote.sent), len(self.remote.consign), dash["stock"]), (1, 1, 1)
        )
        self.assertIn(status, {"sent", "im_only", "review", "held"})


class CloudReview(unittest.TestCase):
    def test_invalid_compose_plan_preserves_initial_mock_config(self):
        from deploy import manager as m

        def fake_compose(*args, **kwargs):
            if args[0] == "config":
                raise RuntimeError("synthetic Compose validation failure")
            return ""

        with tempfile.TemporaryDirectory() as temp:
            live = Path(temp) / "live.json"
            with (
                patch.object(m, "LIVE", live),
                patch.object(m, "dc", side_effect=fake_compose),
                patch.object(
                    m, "command", side_effect=RuntimeError("unexpected engine call")
                ),
                patch.object(m, "check_image"),
                patch.object(m, "original"),
                patch.object(m, "status"),
                patch.object(m, "prompt", side_effect=["", "ALLOW HC01"]),
                patch.object(
                    m.getpass, "getpass", side_effect=["12345678", "98765432"]
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaisesRegex(RuntimeError, "synthetic Compose"):
                    m.connect("hc01")
                self.assertFalse(live.exists(), "配置验证失败后仍写入了 live.json")

    def test_sparse_observation_is_not_a_full_run(self):
        from deploy import manager as m, upgrade as u

        summary = "北京时间 12-31 12:00:00 · 已观察 259200 秒 · 2 次检查 · 异常 0 次 · 全部在线"
        with patch.object(m, "command", side_effect=["exited 0 0", summary]):
            with self.assertRaises(
                RuntimeError, msg="仅两次采样的报告不能证明连续观察"
            ):
                u.watch_finished()


if __name__ == "__main__":
    unittest.main()
