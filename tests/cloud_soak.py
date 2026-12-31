"""Five independent synthetic stores and a disposable proxy. Never loads real keys."""

import asyncio, sys, time, secrets, tempfile
from pathlib import Path
import httpx
from test_cloud import fleet, SLOTS


def check(ok):
    if not ok:
        raise RuntimeError("五店模拟检查未通过")


async def simulate(seconds):
    with tempfile.TemporaryDirectory() as tmp:
        async with (
            fleet(Path(tmp)) as (_, edge, _, stores),
            edge.router.lifespan_context(edge),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(edge), base_url="http://local"
            ) as c,
        ):
            users = {s: secrets.token_hex(20) for s in SLOTS}
            headers = {}

            async def enter(s, invite=""):
                h = {"X-Workspace": s}
                r = await c.post(
                    "/cloud/login",
                    json={"password": users[s], "invitation": invite},
                    headers=h,
                )
                check(r.status_code == 200 and r.json()["mock"])
                headers[s] = {**h, "Authorization": "Bearer " + r.json()["token"]}

            for s in SLOTS:
                code = (
                    await stores[s].change({"action": "invite", "label": "测试" + s})
                )["invitation"]
                await enter(s, code)
                r = await c.put(
                    "/api/settings",
                    headers=headers[s],
                    json={
                        "delay_min": 0,
                        "delay_max": 0,
                        "interval": 0.1,
                        "channel": "off",
                    },
                )
                check(r.status_code == 200)

            async def dash(s):
                r = await c.get("/api/dashboard", headers=headers[s])
                check(r.status_code == 200)
                d = r.json()
                check(
                    d["mock"]
                    and d["online"]
                    and all(x["healthy"] for x in d["workers"])
                )
                return d

            async def order(s, n):
                key = f"shared-{n}"
                h = headers[s]
                event = {
                    "kind": "paid",
                    "order_id": key,
                    "buyer_id": "synthetic",
                    "item_id": "demo-card",
                    "quantity": 1,
                }
                added = await c.post(
                    "/api/cards",
                    headers=h,
                    json={"item_id": "demo-card", "lines": f"{s}-fixture-{n}"},
                )
                check(added.status_code == 200 and added.json()["added"] == 1)
                for _ in range(2):
                    res = await c.post("/api/mock/event", headers=h, json=event)
                    check(res.status_code == 200)
                async with asyncio.timeout(40):
                    while True:
                        d = await dash(s)
                        sent = [
                            j
                            for j in d["jobs"]
                            if j["order_id"] == key and j["status"] == "sent"
                        ]
                        if sent:
                            break
                        await asyncio.sleep(0.5)
                check(len(sent) == 1 and d["stock"] == 5 and sent[0]["attempts"] == 1)

            start = time.monotonic()
            end = start + seconds
            refresh = start + 1200
            sale = report = start
            n = reads = 0
            while True:
                now = time.monotonic()
                if now >= refresh:
                    for s in SLOTS:
                        await enter(s)
                    refresh = now + 1200
                if now >= sale:
                    n += 1
                    await asyncio.gather(*(order(s, n) for s in SLOTS))
                    sale = now + (300 if seconds > 300 else 10)
                views = await asyncio.gather(*(dash(s) for s in SLOTS))
                check(all(d["stock"] == 5 for d in views))
                reads += 5
                now = time.monotonic()
                if now >= report or now >= end:
                    print(
                        f"5 店模拟 · {int(now - start)} 秒 · 定时读取 {reads} 次 · {5 * n} 笔订单，每笔提交两次 · 每店结余 5 张",
                        flush=True,
                    )
                    report = now + 3600
                if now >= end:
                    break
                await asyncio.sleep(min(3, end - now))
            print("通过 · 仅使用一次性模拟数据", flush=True)


if __name__ == "__main__":
    asyncio.run(simulate(int(sys.argv[1]) if len(sys.argv) > 1 else 30))
