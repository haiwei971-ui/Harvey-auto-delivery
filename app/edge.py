"""Two separate processes. Public ingress never receives any operator secret."""

import asyncio
import os
import re
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from . import BUILD, VERSION
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from .cloud_store import MAINTENANCE_DETAIL, SLOTS, body, fail
from .ops_monitor import OpsMonitor
from .security import Access, SESSION_TTL

WEB = Path(__file__).resolve().parent.parent / "web"
SAFE = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Permissions-Policy": "microphone=(), camera=(), geolocation=()",
}


def panel(private, transport=None, operator=None, keys=None, ops_root=None, monitor_loop=None):
    if private:
        operator = operator or os.environ["HC_OPERATOR"]
        keys = keys or {s: os.environ["CONTROL_" + s] for s in SLOTS}
        if len(operator) < 40 or len({operator, *keys.values()}) != 6:
            raise ValueError("请初始化独立的运营密钥")
        access = Access(operator)
        if ops_root is None:
            ops_root = os.environ.get("HC_OPS_ROOT", "")
        if monitor_loop is None:
            monitor_loop = transport is None

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(65, connect=4, pool=3),
            # A throttled worker can close a pooled socket as the next request starts.
            # Keep one connection per in-flight exchange, never an idle write socket.
            limits=httpx.Limits(max_connections=48, max_keepalive_connections=0),
            headers={"Connection": "close"},
        ) as c:
            app.state.c = c
            if private:
                if monitor_loop:
                    app.state.monitor.start()
                try:
                    yield
                finally:
                    await app.state.monitor.stop()
            else:
                yield

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )

    @app.middleware("http")
    async def secure(request, call_next):
        try:
            enc = request.headers.getlist("content-encoding")
            if enc and (len(enc) != 1 or enc[0].lower() != "identity"):
                response = JSONResponse({"detail": "不接受压缩请求体"}, 415)
            else:
                response = await call_next(request)
        except Exception as exc:
            logging.error("edge %s", type(exc).__name__)
            response = JSONResponse({"detail": "服务暂不可用，请检查席位状态"}, 503)
        response.headers.update(SAFE)
        return response

    @app.get("/")
    async def index():
        return FileResponse(WEB / ("ops.html" if private else "index.html"))

    @app.get("/web/{asset}")
    async def static(asset: str):
        if asset not in ("harvey-f92c5692.webp", "harvey-h-v1.png") and asset not in (
            ("ops.js", "ops.css") if private else ("app.js", "styles.css", "cloud.css")
        ):
            fail(404, "资源不存在")
        return FileResponse(WEB / asset)

    @app.get("/healthz")
    async def health():
        return {
            "ok": True,
            "version": VERSION,
            "build": BUILD,
            "service": "ops" if private else "portal",
        }

    if private:

        @app.get("/healthz/stores")
        async def ready():
            async def one(slot):
                try:
                    res = await app.state.c.get(
                        f"http://{slot.lower()}:8000/healthz", timeout=5
                    )
                    data = res.json()
                    return (
                        res.status_code == 200
                        and data.get("ok") is True
                        and data.get("version") == VERSION
                        and data.get("build") == BUILD
                    )
                except (httpx.HTTPError, ValueError, AttributeError):
                    return False

            if not all(await asyncio.gather(*(one(slot) for slot in SLOTS))):
                fail(503, "工作区状态异常")
            return {"ok": True, "service": "stores", "version": VERSION, "build": BUILD}

        def identity(request):
            auth = request.headers.get("authorization", "")
            # Throttle guesses for the operator credential, independent of forwarded IPs.
            return access.authenticate(auth, "console")

        async def manage(slot, payload=None):
            try:
                r = await app.state.c.request(
                    "GET" if payload is None else "POST",
                    f"http://{slot.lower()}:8000/internal/seat",
                    headers={"Authorization": "Bearer " + keys[slot]},
                    json=payload,
                    timeout=55 if payload else 4,
                )
                if r.is_success:
                    return r.json()
                if payload is not None:
                    fail(r.status_code, r.json().get("detail", "操作未完成"))
            except httpx.HTTPError:
                pass
            if payload is not None:
                fail(503, "店铺暂时不可用，请检查容器")
            return dict(slot=slot, status="unreachable", healthy=False)

        async def all_stores():
            return await asyncio.gather(*(manage(slot) for slot in SLOTS))

        app.state.monitor = OpsMonitor(operator, all_stores, ops_root)

        @app.post("/operator/login")
        async def admin(request: Request):
            if not identity(request)["master"]:
                fail(403, "需要运营密钥")
            return {"token": access.issue(), "expires_in": SESSION_TTL}

        @app.delete("/operator/login")
        async def logout(request: Request):
            access.sessions.pop(identity(request)["session"], None)
            return {"ok": True}

        @app.get("/operator/stores")
        async def overview(request: Request):
            identity(request)
            return await all_stores()

        @app.post("/operator/stores/{slot}")
        async def change(slot: str, request: Request):
            identity(request)
            if slot not in SLOTS:
                fail(404, "仅开放五个席位")
            payload = await body(request)
            result = await manage(slot, payload)
            app.state.monitor.audit("seat.changed", slot=slot, action=payload.get("action", ""))
            return result

        @app.get("/operator/monitor")
        async def monitor_status(request: Request):
            identity(request)
            return app.state.monitor.view()

        @app.put("/operator/monitor")
        async def monitor_update(request: Request):
            identity(request)
            try:
                return await app.state.monitor.configure(await body(request))
            except ValueError as exc:
                fail(422, str(exc))

        @app.post("/operator/monitor/test")
        async def monitor_test(request: Request):
            identity(request)
            try:
                res = await app.state.monitor.test_channels()
            except LookupError as exc:
                fail(409, str(exc))
            if res["notify_ok"] is False or res["heartbeat_ok"] is False:
                fail(502, "运营告警或外部心跳测试未通过，请核对地址与出站网络")
            return res

        return app

    # A fixed service map. Ignore caller-supplied hosts, routing hints, cookies and redirect headers.
    @app.api_route("/{path:path}", methods=["GET", "POST", "DELETE", "PUT"])
    async def relay(path: str, request: Request):
        slot = request.headers.get("x-workspace", "")
        if (
            slot not in SLOTS
            or len(request.headers.getlist("x-workspace")) != 1
            or not (
                path in ("cloud/login", "cloud/confirm")
                or re.fullmatch(r"api/[A-Za-z0-9_./-]+", path)
            )
            or ".." in path
            or "//" in path
            or "/./" in path
            or (path == "api/session" and request.method != "DELETE")
        ):
            fail(404, "请检查工作区编号与入口")
        headers = {"Accept-Encoding": "identity"}
        for name in ("authorization", "content-type", "x-confirm"):
            if len(request.headers.getlist(name)) > 1:
                fail(400, "重复请求头")
            if request.headers.get(name):
                headers[name] = request.headers[name]
        limit = (
            4 * 1024**2 if path in ("api/cards", "api/cards/preview") else 128 * 1024
        )
        if path.startswith("cloud/"):
            limit = 4096
        payload = bytearray()
        async for piece in request.stream():
            if len(payload) + len(piece) > limit:
                fail(413, "请求过大")
            payload.extend(piece)
        address = httpx.URL(
            "http://" + slot.lower() + ":8000/" + path,
            query=request.scope["query_string"],
        )
        c = app.state.c
        # No automatic replay after a write, including ambiguous disconnects.
        dashboard = request.method == "GET" and path == "api/dashboard"
        for attempt in range(2):
            try:
                r = await c.send(
                    c.build_request(
                        request.method, address, headers=headers, content=bytes(payload)
                    ),
                    stream=True,
                )
                break
            except httpx.HTTPError as exc:
                # Connect failures occur before HTTP transmission. Only the dashboard
                # may retry a dropped response, and only before returning any headers.
                retry = attempt == 0 and (
                    isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                    or dashboard and isinstance(exc, (httpx.ReadError, httpx.RemoteProtocolError))
                )
                logging.warning(
                    "relay slot=%s method=%s transport=%s retry=%s",
                    slot, request.method, type(exc).__name__, retry,
                )
                if not retry:
                    fail(503, "店铺暂不可用，请核对操作记录后再试")
                await asyncio.sleep(0.1)
        if r.is_redirect or r.status_code >= 500:
            code = 503 if r.is_redirect else r.status_code
            maint = r.status_code == 503 and r.headers.get("x-harvey-maintenance") == "1"
            await r.aclose()
            logging.warning(
                "relay slot=%s method=%s upstream=%s maintenance=%s",
                slot, request.method, r.status_code, maint,
            )
            fail(
                code,
                MAINTENANCE_DETAIL
                if maint
                else "店铺服务异常，请核对工作台状态后再操作",
            )

        async def chunks():
            try:
                async for piece in r.aiter_bytes():
                    yield piece
            finally:
                await r.aclose()

        return StreamingResponse(
            chunks(),
            status_code=r.status_code,
            background=BackgroundTask(r.aclose),
            headers={
                k: r.headers[k]
                for k in ("content-type", "content-disposition", "retry-after")
                if k in r.headers
            },
        )

    return app


def portal():
    return panel(False)


def operations():
    return panel(True)
