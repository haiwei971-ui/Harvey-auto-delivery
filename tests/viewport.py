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
    await page.fill("#auth input", cfg.admin_token)
    await page.click("#auth button")
    await page.wait_for_selector("#home")
    await page.click("#simulate")
    await page.click("#event button.primary")
    await page.wait_for_selector("#orders tr button")
    for width in (1440, 390, 320, 768, 1024, 1280):
        await page.set_viewport_size(dict(width=width, height=845))
        for view in ("home", "products", "cards", "replies", "settings", "operations"):
            nav = page.locator('nav button[data-view="' + view + '"]')
            await nav.click()
            await expect(nav).to_be_enabled()
            await expect(page.locator("#" + view)).to_be_visible()
            if view == "operations":
                await page.click("#replay summary")
                await page.click("#demoSample")
                await page.click("#analyze")
                await page.wait_for_selector("#sampleResult h3")
                await expect(page.locator("#sample")).to_have_value("")
            if await page.evaluate("document.documentElement.scrollWidth>innerWidth"):
                raise AssertionError(f"page overflow at {width} in {view}")
            if view == "operations":
                await page.click("#replay summary")
        print(f"PASS width={width} views=6")
    await page.set_viewport_size(dict(width=320, height=680))
    await page.click("nav button[data-view=home]")
    await page.click("#orders tr button")
    await page.wait_for_selector("#detail[open]")
    if await page.locator("#detail").evaluate("el=>el.scrollWidth>el.clientWidth"):
        raise AssertionError("detail overflow")
    await page.click("#detail [data-close]")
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
