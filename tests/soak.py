"""Offline logical-clock exercise. Use PYTHONPATH=. python tests/soak.py.

Each iteration performs a real heartbeat and poll against a synthetic server, SQLite
and the delivery engine. Logical time advances by 30 s. No real network or sleeps.
This is a repeated-cycle regression check, not a wall-time memory benchmark.
"""

import asyncio
import os
import time
import unittest
from unittest.mock import patch

from sqlalchemy import func, select, text
from test_goofish import KEY, PRODUCT, DirectFixture, sold

from app.database import CardKey, History, OrderLog, stock


class Soak(DirectFixture, unittest.TestCase):
    async def exercise(self, cycles):
        start = now = time.time()
        await self.asyncSetUp()
        try:
            with patch("time.time", new=lambda: now):
                await self.enable()
                sales = (cycles + 119) // 120
                imported = await self.c.post(
                    "/api/cards",
                    json={
                        "item_id": PRODUCT,
                        "lines": "\n".join(f"cycle-{i:04}" for i in range(sales)),
                    },
                )
                self.assertEqual(imported.status_code, 200)
                faults = 0
                restarts = 0
                for i in range(cycles):
                    now = start + (i + 1) * 30
                    if i and i % 720 == 0:
                        await self.close()
                        await self.start()
                        restarts += 1
                    if i % 120 == 0:
                        self.remote.rows.insert(
                            0, sold(str(900000 + i), createTime=int(now) - 1)
                        )
                        self.remote.rows = self.remote.rows[:10]
                    if i % 240 == 0:
                        faults += 1
                        self.remote.broken = 503
                        await self.svc.poll()
                        self.assertFalse(self.svc.online)
                        self.remote.broken = ""
                        self.svc.connection.due = time.monotonic() - 1
                        now += 7
                        await self.svc.reconnect()
                    await self.svc.probe()
                    await self.svc.poll()
                    await self.svc.step()
                    self.assertTrue(self.svc.online and self.svc.web.since)
                    if i % 480 == 0:
                        print("completed intervals", i + 1, flush=True)
                self.assertEqual(len(self.remote.sent), sales)
                self.assertEqual(len(set(self.remote.sent)), sales)
                self.assertEqual(self.remote.sent[0], "code " + KEY)
                self.assertEqual(
                    len({o["orderId"] for o in self.remote.consign}), sales
                )
                self.assertEqual(len(self.remote.consign), sales)
                async with self.svc.db.session() as s:
                    self.assertEqual(await stock(s, PRODUCT), 2)
                    self.assertEqual(
                        await s.scalar(
                            select(func.count())
                            .select_from(OrderLog)
                            .where(OrderLog.status == "sent")
                        ),
                        sales,
                    )
                    self.assertEqual(
                        await s.scalar(
                            select(func.count())
                            .select_from(CardKey)
                            .where(CardKey.status == "used")
                        ),
                        sales,
                    )
                    self.assertEqual(
                        await s.scalar(text("PRAGMA integrity_check")), "ok"
                    )
                    # Stable orders must not accumulate new history on every poll.
                    history = await s.scalar(select(func.count()).select_from(History))
                    self.assertLess(history, 20 + sales * 8 + faults * 3)
                print(
                    f"PASS cycles={cycles} logical_hours={cycles / 120:g} faults={faults} restarts={restarts} unique_sends={sales} history={history} integrity=ok"
                )
        finally:
            await self.asyncTearDown()


if __name__ == "__main__":
    cycles = int(os.environ.get("SOAK_CYCLES", "2880"))
    if not 1 <= cycles <= 86400:
        raise ValueError("SOAK_CYCLES must be 1–86400")
    asyncio.run(Soak().exercise(cycles))
