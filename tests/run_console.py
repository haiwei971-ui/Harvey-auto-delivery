"""Exercise the actual SPA with jsdom, a local API, and disposable accounts."""

import asyncio
import os
import secrets
import socket
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
from test_goofish import Platform, sold

from app.config import Config
from app.goofish_client import GoofishClient
from app.main import create_app


async def check(root, mock):
    platform = Platform()
    platform.rows = [
        sold(),
        sold("52006007", orderStatus=12, orderStatusMsg="private-label"),
    ]

    def offline_adapter(db):
        return GoofishClient(
            db, httpx.MockTransport(platform.handler), platform.connect
        )

    cfg = Config(secrets.token_hex(32), root, mock)
    with (
        socket.socket() as sock,
        patch("app.main.GoofishClient", side_effect=offline_adapter),
    ):
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(create_app(cfg), log_level="warning", access_log=False)
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Server did not start")
                    await asyncio.sleep(0.05)
            proc = await asyncio.create_subprocess_exec(
                "node",
                "tests/console.cjs",
                str(sock.getsockname()[1]),
                "mock" if mock else "web",
                env={**os.environ, "TEST_TOKEN": cfg.admin_token},
            )
            try:
                if await asyncio.wait_for(proc.wait(), 45):
                    raise RuntimeError("Console test failed")
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        finally:
            server.should_exit = True
            await task
        if platform.sent or platform.consign:
            raise AssertionError("Read-only and baseline orders must not send")


async def run():
    with tempfile.TemporaryDirectory() as root:
        for mock in (True, False):
            await check(Path(root), mock)


if __name__ == "__main__":
    asyncio.run(run())
