"""Optional end-to-end test on disposable, loopback-only test servers."""

import asyncio
import os
import secrets
import socket
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from playwright.async_api import async_playwright, expect
from test_cloud import fleet


@asynccontextmanager
async def host(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", access_log=False)
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        raise RuntimeError("server start failed")
                    await asyncio.sleep(0.05)
            yield "http://127.0.0.1:" + str(sock.getsockname()[1])
        finally:
            server.should_exit = True
            await task


async def check(page):
    for width in (390, 1366):
        await page.set_viewport_size({"width": width, "height": 900})
        assert await page.evaluate(
            "document.documentElement.scrollWidth<=innerWidth"
        ), "horizontal overflow " + str(width)


async def test():
    with tempfile.TemporaryDirectory() as tmp:
        async with (
            fleet(Path(tmp)) as (ops, portal, operator, seats),
            host(ops) as admin,
            host(portal) as shop,
            async_playwright() as p,
        ):
            browser = await p.chromium.launch(
                executable_path=os.getenv("CHROMIUM_PATH")
            )
            try:
                a = await browser.new_page()
                b = await browser.new_page()
                errors = []
                for pg in (a, b):
                    pg.set_default_timeout(6000)
                    pg.on("pageerror", lambda e: errors.append(str(e)[:90]))
                await a.goto(admin)
                await a.fill("#secret", operator)
                await a.click("#access button")
                await expect(a.locator("#stores .row")).to_have_count(5)
                await check(a)
                await a.locator("#stores .row button").first.click()
                await a.fill("#label", "隔离测试店")
                await a.click("#submit")
                await a.wait_for_selector("#issued[open]")
                invitation = (await a.inner_text("#code")).splitlines()[2].split(" ")[1]
                await a.click("#done")
                await b.goto(shop)
                await check(b)
                await b.click("#switchAccess")
                await check(b)
                password = secrets.token_urlsafe(20)
                for name, value in {
                    "slot": "HC01",
                    "invitation": invitation,
                    "token": password,
                    "repeat": password,
                }.items():
                    await b.fill(f"#auth input[name={name}]", value)
                await b.click("#enter")
                await expect(b.locator("#stock")).to_have_text("5")
                await check(b)
                await b.click("#simulate")
                await b.click("#event button.primary")
                await expect(b.locator("#stock")).to_have_text("4", timeout=18000)
                await b.click("nav button[data-view=operations]")
                await b.click("#backupNow")
                await b.fill("#verify input", password)
                await b.click("#verify button.primary")
                await expect(b.locator("#backupList")).to_contain_text("手动备份")
                await b.click("#logout")
                await b.wait_for_selector("#login")
                await b.fill("#auth input[name=slot]", "HC01")
                await b.fill("#auth input[name=token]", password)
                await b.click("#enter")
                await expect(b.locator("#stock")).to_have_text("4")
                await b.click("nav button[data-view=cards]")
                await b.locator("#cardRows button").first.click()
                await check(b)
                await b.fill("#withdrawForm input[name=order_id]", "manual-001")
                await b.click("#withdrawForm button.primary")
                await b.fill("#verify input", password)
                await b.click("#verify button.primary")
                await expect(b.locator("#withdrawReceipt")).to_be_visible()
                await check(b)
                assert await b.input_value("#receiptCode")
                await b.click("#withdrawReceipt [data-close]")
                await expect(b.locator("#receiptCode")).to_have_value("")
                await expect(b.locator("#cardRows")).to_contain_text("manual-001")
                await b.get_by_role("button", name="出库或作废").first.click()
                await b.select_option("#withdrawForm select", "void")
                await b.click("#withdrawForm button.primary")
                await b.fill("#verify input", password)
                await b.click("#verify button.primary")
                await expect(b.locator("#cardRows")).to_contain_text("已作废")
                await check(b)
                await a.click("#reload")
                await expect(a.locator("#active")).to_have_text("1")
                await a.get_by_text("暂停", exact=True).click()
                await a.click("#submit")
                await b.click("#refresh")
                await expect(b.locator("#login")).to_be_visible()
                # A paused account must not get an unusable reset code.
                row = a.locator("#stores .row").first
                await expect(row.get_by_text("恢复", exact=True)).to_be_visible()
                await expect(row.get_by_text("重发邀请", exact=True)).to_have_count(0)
                await row.get_by_text("恢复", exact=True).click()
                await a.click("#submit")
                await expect(row.get_by_text("暂停", exact=True)).to_be_visible()
                seat = seats["HC01"]
                seat.info["until"] = int(time.time()) + 300
                # Reproduce the window between clicking refresh and receiving new expiry.
                pending, release = asyncio.Event(), asyncio.Event()

                async def hold_refresh(route):
                    pending.set()
                    await release.wait()
                    await route.continue_()

                await a.route("**/operator/stores", hold_refresh, times=1)
                await a.click("#reload")
                try:
                    await asyncio.wait_for(pending.wait(), 6)
                    await expect(row.get_by_text("重发邀请", exact=True)).to_be_disabled()
                finally:
                    release.set()
                await expect(row).to_contain_text("不足一天，建议先续期")
                await expect(row).to_contain_text("使用中")
                await row.get_by_text("重发邀请", exact=True).click()
                await expect(a.locator("#text")).to_contain_text("建议先续期")
                await a.click("#submit")
                await expect(a.locator("#code")).to_contain_text(
                    "邀请码将随席位到期失效"
                )
                await expect(a.locator("#code")).to_contain_text("席位到期（北京时间）")
                await check(a)
                await a.click("#done")
                await expect(row).to_contain_text("邀请截止")
                await row.get_by_text("续期 30 天", exact=True).click()
                old = seat.info["until"]
                await seat.change(dict(action="renew", expected_until=old))
                await a.click("#submit")
                await expect(a.locator("#error")).to_contain_text("本次未续期")
                assert seat.info["until"] == old + 30 * 86400
                await row.get_by_text("续期 30 天", exact=True).click()
                await a.click("#submit")
                await expect(a.locator("#events")).to_contain_text("续期")
                await expect(a.locator("#dialog")).not_to_be_visible()
                assert seat.info["until"] == old + 60 * 86400
                seat.info["until"] = int(time.time()) - 1
                await a.click("#reload")
                await expect(row).to_contain_text("请先续期")
                await expect(row.get_by_text("重发邀请", exact=True)).to_have_count(0)
                print(
                    "PASS shortened invitation, paused and expired restrictions, stale renewal and intentional renewal"
                )
                assert not errors, errors
                print(
                    "PASS ops + portal, mobile/desktop, invite, login, mock delivery, backup, logout, pause"
                )
            finally:
                await browser.close()


if __name__ == "__main__":
    asyncio.run(test())
