"""Wall-time run. Uses the normal scheduler with a local seller stub and real SQLite."""

import asyncio
import os
import secrets
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import text
from test_goofish import PRODUCT, TEST_COOKIE, Platform, sold

from app.config import Config
from app.goofish_client import GoofishClient
from app.main import create_app
from app.monitor import MIB, read_usage


async def run(seconds):
    remote = Platform()

    outages = 0
    healthy_after_outage = False

    def transport(request):
        nonlocal outages, healthy_after_outage
        response = remote.handler(request)
        if response.status_code == 503:
            outages += 1
        elif outages and response.is_success:
            healthy_after_outage = True
        return response

    def adapter(db):
        return GoofishClient(db, httpx.MockTransport(transport), remote.connect)

    with (
        tempfile.TemporaryDirectory() as root,
        patch("app.main.GoofishClient", side_effect=adapter),
    ):
        cfg = Config(secrets.token_hex(32), Path(root), False, heartbeat_seconds=10)
        app = create_app(cfg)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://local",
                headers={"Authorization": "Bearer " + cfg.admin_token},
            ) as c,
        ):
            assert (await c.post("/api/account", json={"cookie": TEST_COOKIE})).json()[
                "online"
            ]
            assert (
                await c.put(
                    "/api/products",
                    json={
                        "item_id": PRODUCT,
                        "title": "fixture",
                        "unit_price": "8.50",
                        "fee_unit": "yuan",
                        "template": "{card}",
                        "mode": "card",
                    },
                )
            ).is_success
            count = max(1, (seconds - 5) // 60)
            for start in range(0, count, 1000):
                codes = "\n".join(
                    "TEST-" + str(i) for i in range(start, min(count, start + 1000))
                )
                assert (
                    await c.post(
                        "/api/cards", json={"item_id": PRODUCT, "lines": codes}
                    )
                ).is_success
            assert (await c.post("/api/account/automatic/true")).is_success
            svc = app.state.service
            t0 = time.monotonic()
            usage = read_usage(svc.db.root)
            created = 0
            fault = False
            recovered = False
            print("START", seconds, "seconds", count, "orders", flush=True)
            while time.monotonic() - t0 < seconds:
                elapsed = time.monotonic() - t0
                if created < count and elapsed >= created * 60 + 1:
                    remote.rows.insert(0, sold(str(800001 + created)))
                    remote.rows = remote.rows[:10]
                    created += 1
                    print(
                        "t",
                        round(elapsed),
                        "queued at source",
                        created,
                        "delivered",
                        len(remote.sent),
                        flush=True,
                    )
                if not fault and elapsed > 41 and remote.sent:
                    remote.broken = 503
                    fault = True
                if outages and not svc.online:
                    remote.broken = ""
                    recovered = True
                if not (await c.get("/healthz")).is_success:
                    raise RuntimeError("worker unhealthy")
                if len(remote.reads) > 1000:
                    remote.reads.clear()
                await asyncio.sleep(1)
            latest = read_usage(svc.db.root)
            assert outages and healthy_after_outage
            assert svc.online and recovered and svc.web.since
            assert (
                len(remote.sent)
                == len(set(remote.sent))
                == len(remote.consign)
                == count
            )
            assert {r["orderId"] for r in remote.consign} == {
                str(800001 + i) for i in range(count)
            }
            stats = svc.monitor.view()
            assert stats["samples"] >= max(1, seconds // 60 - 1)
            if latest["rss"] is not None and usage["rss"] is not None:
                assert latest["rss"] - usage["rss"] < 128 * MIB
            if latest["fds"] is not None and usage["fds"] is not None:
                assert latest["fds"] - usage["fds"] < 32
            async with svc.db.session() as s:
                assert await s.scalar(text("PRAGMA integrity_check")) == "ok"
                assert (
                    await s.scalar(
                        text("SELECT COUNT(*) FROM jobs WHERE status='sent'")
                    )
                    == count
                )
            print(
                "PASS",
                round(time.monotonic() - t0),
                "seconds",
                count,
                "sends; recovered after HTTP 503; samples",
                stats["samples"],
                "RSS",
                usage["rss"],
                latest["rss"],
                "fds",
                usage["fds"],
                latest["fds"],
                "integrity ok",
                flush=True,
            )


if __name__ == "__main__":
    seconds = int(os.getenv("REALTIME_SECONDS", "600"))
    if not __debug__ or not 75 <= seconds <= 86400:
        raise SystemExit("Enable assertions and choose 75–86400 seconds")
    asyncio.run(run(seconds))
