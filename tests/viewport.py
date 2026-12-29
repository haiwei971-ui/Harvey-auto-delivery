"""Optional local Chromium checks. Use PYTHONPATH=. python tests/viewport.py."""

import asyncio
import os
import secrets
import socket
import tempfile
from pathlib import Path

import uvicorn
from playwright.async_api import async_playwright, expect

from app.config import Config
from app.main import create_app


async def check_page(page, cfg, port):
    errors = []
    page.on("pageerror", lambda e: errors.append(type(e).__name__))
    page.set_default_timeout(8000)
    await page.goto(f"http://127.0.0.1:{port}")
    duplicates = await page.evaluate("""() => {
        const ids = [...document.querySelectorAll('[id]')].map(el => el.id);
        return ids.filter((id, i) => ids.indexOf(id) !== i);
    }""")
    if duplicates:
        raise AssertionError(f"duplicate ids: {duplicates}")
    headers = {"Authorization": "Bearer " + cfg.admin_token}
    for endpoint, payload in (
        (
            "products",
            {
                "item_id": "demo-card",
                "mode": "card",
                "title": "演示激活码",
                "template": "{card}",
                "unit_price": "8.50",
                "unit_cost": "2.45",
            },
        ),
        (
            "settings",
            {"delay_min": 0, "delay_max": 0, "interval": 0.1, "channel": "off"},
        ),
    ):
        r = await page.request.put(
            f"http://127.0.0.1:{port}/api/{endpoint}", headers=headers, data=payload
        )
        if not r.ok:
            raise AssertionError(r.status)
    page.on("dialog", lambda dialog: dialog.accept())
    await page.fill("#auth input", cfg.admin_token)
    await page.click("#auth button")
    await page.wait_for_selector("#home")
    await page.click("#simulate")
    await page.click("#event button.primary")
    await page.wait_for_selector("#orders tr button")
    await expect(page.locator("#orders")).to_contain_text("已发送")
    await page.click("#orders tr button")
    await page.click("#caseBox summary")
    await page.fill("#decision textarea", "演示售后")
    await page.click("#decision button.primary")
    await expect(page.locator("#caseEntries")).to_contain_text("演示售后")
    await page.select_option("#decision select", "record_refund")
    await page.fill("#decision input", "1.50")
    await page.fill("#decision textarea", "已核实部分退款")
    await page.click("#decision button.primary")
    await expect(page.locator("#caseEntries")).to_contain_text("已核实部分退款")
    await page.click("#detail [data-close]")
    for width in (1440, 390, 320, 768, 1024, 1280):
        await page.set_viewport_size(dict(width=width, height=845))
        for view in (
            "home",
            "sales",
            "care",
            "products",
            "cards",
            "replies",
            "settings",
            "operations",
        ):
            nav = page.locator('nav button[data-view="' + view + '"]')
            if not await nav.is_visible():
                await page.click("#navMore")
                await expect(page.locator("#navMore")).to_have_attribute(
                    "aria-expanded", "true"
                )
            await nav.click()
            await expect(nav).to_be_enabled()
            await expect(page.locator("#" + view)).to_be_visible()
            if width <= 390:
                await expect(page.locator("nav button:visible")).to_have_count(5)
                await expect(page.locator("#navMore")).to_have_attribute(
                    "aria-expanded", "false"
                )
            if view == "sales":
                await expect(page.locator("#net")).to_have_text("¥7.00")
                await expect(page.locator("#profit")).to_have_text("¥4.55")
                await expect(page.locator("#trend svg text").first).to_have_text("7")
                await page.locator("#trend svg rect").first.click()
                await expect(page.locator("#dayPicker")).to_have_value("0")
                await page.select_option("#salesRange", "30")
                await expect(page.locator("#dayPicker")).to_have_attribute("max", "29")
                await page.select_option("#salesRange", "7")
                await expect(page.locator("#dayPicker")).to_have_attribute("max", "6")
            if view == "care":
                await expect(page.locator("#caseList")).to_contain_text("1.50")
            if view == "products" and width == 390:
                group = page.locator("#productList .productGroup").filter(
                    has_text="demo-card"
                )
                await group.get_by_role("button", name="复制", exact=True).click()
                await expect(page.locator("#editorHeading")).to_have_text(
                    "复制为新规则"
                )
                await expect(
                    page.locator('#product [name="enabled"]')
                ).not_to_be_checked()
                await expect(page.locator('#product [name="item_id"]')).to_be_editable()
                await page.click("#product button[type=reset]")
                await group.locator("input[type=checkbox]").check()
                await page.click("#editBatch")
                await page.fill('#batchForm [name="threshold"]', "9")
                await page.fill('#batchForm [name="unit_cost"]', "2.80")
                await page.click("#batchForm button.primary")
                await expect(group).to_contain_text("2.80")
                await expect(page.locator("#ruleBatch")).not_to_be_visible()
            if view == "operations":
                await page.click("#verifyLedger summary")
                await page.click("#demoCheck")
                await page.click("#accept button.primary")
                await expect(page.locator("#verdict")).to_contain_text("已核对字段一致")
                await expect(page.locator("#sample")).to_have_value("")
                await page.fill('form#accept input[name="total"]', "2.50")
                await expect(page.locator("#verdict")).to_be_empty()
                await page.click("#verifyLedger summary")
                await page.click("#replay summary")
                await page.click("#demoSample")
                await page.click("#analyze")
                await page.wait_for_selector("#sampleResult h3")
                await expect(page.locator("#sample")).to_have_value("")
            if await page.evaluate("document.documentElement.scrollWidth>innerWidth"):
                raise AssertionError(f"page overflow at {width} in {view}")
            if view == "operations":
                await page.click("#replay summary")
        print(f"PASS width={width} views=8")
    await page.set_viewport_size(dict(width=320, height=680))
    await page.click("nav button[data-view=home]")
    await page.click("#orders tr button")
    await page.wait_for_selector("#detail[open]")
    if await page.locator("#detail").evaluate("el=>el.scrollWidth>el.clientWidth"):
        raise AssertionError("detail overflow")
    await page.click("#detail [data-close]")
    await page.click("#navMore")
    await page.click("nav button[data-view=operations]")
    await page.click("#backupNow")
    await page.fill("#verify input", cfg.admin_token)
    await page.click("#verify button.primary")
    await expect(page.locator("#backupList")).to_contain_text("手动备份")
    if errors:
        raise AssertionError(errors)


async def main():
    with tempfile.TemporaryDirectory() as root, socket.socket() as sock:
        cfg = Config(secrets.token_hex(32), Path(root), mock=True)
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(create_app(cfg), log_level="warning", access_log=False)
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        raise RuntimeError("test server stopped")
                    await asyncio.sleep(0.05)
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    executable_path=os.getenv("CHROMIUM_PATH")
                )
                try:
                    await check_page(
                        await browser.new_page(), cfg, sock.getsockname()[1]
                    )
                finally:
                    await browser.close()
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    asyncio.run(main())
