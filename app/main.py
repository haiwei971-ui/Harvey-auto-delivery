"""Authenticated administration API and static single-page console."""

import asyncio
import hashlib
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import defer

from . import acceptance, aftercare, analytics, backup_store
from .config import Config
from . import BUILD, VERSION
from .database import (
    Account,
    AutoReplyRule,
    CardKey,
    Database,
    History,
    Notice,
    OrderCheck,
    OrderLog,
    ProductCost,
    ProductRule,
    RecoveryBlock,
    Withdrawal,
    SaleFact,
    ServiceCase,
    SyncState,
    record,
    stock,
)
from .delivery_service import DeliveryService, note
from .diagnostics import analyze, policies
from .goofish_client import GoofishClient
from .notifier import Channel, notify, target
from .reconciliation import view as check_view
from .security import SESSION_TTL, Access, ApiGuard, require_master
from .terms import REASONS, cents, money, terms_error
from .xianyu_client import Event, GatewayClient, Identifier, MockClient, Sku

WEB = Path(__file__).resolve().parent.parent / "web"
CHINA = timezone(timedelta(hours=8))


class Input(BaseModel):
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, allow_inf_nan=False
    )


class Product(Input):
    revision: str | None = Field(default=None, pattern=r"^(new|[0-9a-f]{64})$")
    item_id: Identifier
    sku_id: Sku = ""
    unit_cost: str = Field(default="", max_length=14)
    unit_price: str = Field(default="", max_length=14)
    fee_unit: Literal["yuan", "fen"] = "yuan"
    max_qty: int = Field(ge=1, le=10, default=1)
    title: str = Field(min_length=1, max_length=100)
    mode: Literal["fixed", "card"]
    template: str = Field(min_length=1, max_length=4000)
    threshold: int = Field(ge=0, le=1000000, default=5)
    enabled: bool = True


class RuleVersion(Input):
    item_id: Identifier
    sku_id: Sku = ""
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class RuleBatch(Input):
    rules: list[RuleVersion] = Field(min_length=1, max_length=100)
    threshold: int | None = Field(default=None, strict=True, ge=0, le=1000000)
    unit_cost: str | None = Field(default=None, max_length=14)


def unit_cost_cents(value):
    if value in ("0", "0.0", "0.00"):
        return 0
    return cents(value) if value else None


async def store_cost(s, product, value):
    cost = await s.get(ProductCost, (product.item_id, product.sku_id))
    if value is None:
        if cost:
            await s.delete(cost)
        return
    if not cost:
        cost = ProductCost(item_id=product.item_id, sku_id=product.sku_id)
        s.add(cost)
    cost.cents = value


class Cards(Input):
    item_id: Identifier
    sku_id: Sku = ""
    lines: str = Field(min_length=1, max_length=1024000)


class Withdraw(Input):
    action: Literal["manual", "void"]
    item_id: Identifier
    sku_id: Sku = ""
    card_id: int | None = Field(default=None, strict=True, ge=1, le=2**63 - 1)
    code: str = Field(default="", max_length=512, repr=False)
    order_id: Identifier | None = None


class Reply(Input):
    id: int | None = Field(default=None, ge=1)
    match: Literal["exact", "contains"]
    keyword: str = Field(min_length=1, max_length=128)
    answer: str = Field(min_length=1, max_length=2000)
    enabled: bool = True


class Settings(Input):
    delay_min: float = Field(ge=0, le=600)
    delay_max: float = Field(ge=0, le=600)
    interval: float = Field(ge=0.1, le=600)
    channel: Channel
    endpoint: str = Field(default="", max_length=2048)
    chat_id: str = Field(default="", max_length=128)


class Sample(Input):
    sample: str = Field(min_length=2, max_length=131072)


class Login(Input):
    cookie: str | None = Field(default=None, max_length=16384)


class OrderRef(Input):
    order_id: str = Field(min_length=1, max_length=110)


class Decision(OrderRef):
    version: int = Field(strict=True, ge=0)
    action: Literal["investigate", "resolve", "reopen", "record_refund"]
    memo: str = Field(min_length=1, max_length=300)
    refund: str = Field(default="", max_length=14)


class Resolve(OrderRef):
    action: Literal["confirm", "bind"]


def create_app(config=None, client=None, workers=True, store=None):
    @asynccontextmanager
    async def lifespan(app):
        cfg = config or Config.load()
        app.state.access = store or Access(cfg.admin_token)
        db = Database(cfg)
        service = None
        try:
            await db.start()
            adapter = client or (
                MockClient()
                if cfg.mock
                else GoofishClient(db)
                if cfg.direct
                else GatewayClient(cfg)
            )
            service = DeliveryService(db, adapter)
            app.state.service = service
            if store:
                if not cfg.data_key or bool(store.seller) != cfg.direct or cfg.gateway:
                    raise RuntimeError("席位配置不一致")
                store.worker = service
                service.store = store
                if service.web:
                    service.web.store = store
                    # Never resume previously armed delivery on a cloud restart.
                    await service.web.toggle(False)
            if workers:
                await service.start()
            else:
                await service.boot()
            yield
        finally:
            if service:
                await service.stop()
            await db.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    if store:
        store.routes(app)
    app.add_middleware(ApiGuard)

    @app.middleware("http")
    async def secure(request, call_next):
        try:
            response = await call_next(request)
        except Exception as exc:
            logging.error("request failed (%s)", type(exc).__name__)
            response = JSONResponse({"detail": "操作失败，请检查服务状态"}, 500)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            }
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"detail": "输入格式有误，请检查必填值、长度和范围"}, 422)

    @app.exception_handler(SQLAlchemyError)
    async def db_error(request, exc):
        if isinstance(exc, IntegrityError):
            return JSONResponse({"detail": "记录重复或不满足约束"}, 409)
        logging.error("database error (%s)", type(exc).__name__)
        return JSONResponse({"detail": "数据库操作异常，请核对记录后再试"}, 503)

    @app.get("/")
    async def index():
        return FileResponse(WEB / "index.html")

    @app.get("/healthz")
    async def health():
        if not app.state.service.dispatch_ready() or any(
            not x["healthy"] for x in app.state.service.worker_status()
        ):
            raise HTTPException(503, "后台任务延迟或停止")
        async with app.state.service.db.session() as s:
            await s.execute(select(1))
        return {"ok": True, "version": VERSION, "build": BUILD}

    def auth(request: Request):
        if not hasattr(request.state, "master"):
            raise HTTPException(401, "需要管理员登录")
        return request.app.state.service

    api = APIRouter(prefix="/api")
    service_dep = Depends(auth)

    @api.post("/session")
    async def start_session(request: Request, svc=service_dep):
        if store:
            raise HTTPException(403, "请从内测入口登录")
        require_master(request)
        return {"token": app.state.access.issue(), "expires_in": SESSION_TTL}

    @api.delete("/session")
    async def logout(request: Request, svc=service_dep):
        app.state.access.sessions.pop(request.state.session, None)
        return {"ok": True}

    attention = ("review", "im_only", "held", "empty", "unmapped")
    done = ("sent", "confirmed", "ignored")
    discrepancy = OrderLog.order_id.in_(
        select(OrderCheck.order_id).where(OrderCheck.attention.is_(True))
    )
    open_cases = OrderLog.order_id.in_(
        select(ServiceCase.order_id).where(ServiceCase.state != "resolved")
    )
    needs_action = OrderLog.status.in_(attention) | discrepancy | open_cases

    def history_view(e):
        return {"at": e.at, "action": e.action, "item_id": e.item_id, "count": e.count}

    @api.get("/dashboard")
    async def dashboard(catalog: bool = False, svc=service_dep):
        start = (
            datetime.now(CHINA)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        async with svc.db.session() as s:
            # SQLite's legacy driver may not begin a transaction for SELECT.
            # Read all counters and recent rows from one snapshot.
            await (await s.connection()).exec_driver_sql("BEGIN")
            a = await s.get(Account, 1)
            listing = select(ProductRule).order_by(
                ProductRule.item_id, ProductRule.sku_id
            )
            if not catalog:
                listing = listing.options(defer(ProductRule.template))
            items = (await s.scalars(listing)).all()
            costs = (
                {
                    (r.item_id, r.sku_id): r.cents
                    for r in await s.scalars(select(ProductCost))
                }
                if catalog
                else {}
            )
            counts = {
                (item, sku): n
                for item, sku, n in await s.execute(
                    select(CardKey.item_id, CardKey.sku_id, func.count())
                    .where(CardKey.status == "unused", CardKey.quarantine == 0)
                    .group_by(CardKey.item_id, CardKey.sku_id)
                )
            }
            jobs = (
                await s.scalars(
                    select(OrderLog)
                    .options(defer(OrderLog.body))
                    .where(OrderLog.status != "ignored")
                    .order_by(OrderLog.created_at.desc(), OrderLog.order_id.desc())
                    .limit(51)
                )
            ).all()
            alerts = (
                await s.scalars(select(Notice).order_by(Notice.id.desc()).limit(30))
            ).all()
            today = await s.scalar(
                select(func.count())
                .select_from(OrderLog)
                .where(OrderLog.created_at >= start, OrderLog.mode != "reply")
            )
            pending = await s.scalar(
                select(func.count())
                .select_from(OrderLog)
                .where(OrderLog.status.not_in(["sent", "ignored", "confirmed"]))
            )
            return {
                "attention": await s.scalar(
                    select(func.count()).select_from(OrderLog).where(needs_action)
                ),
                "activity": [
                    history_view(row)
                    for row in await s.scalars(
                        select(History)
                        .where(History.order_id.is_(None))
                        .order_by(History.id.desc())
                        .limit(15)
                    )
                ],
                "connection": svc.connection.stats(await s.get(SyncState, 1)),
                "workers": svc.worker_status(),
                "resource_warnings": svc.monitor.view()["warnings"],
                "open_cases": await s.scalar(
                    select(func.count())
                    .select_from(ServiceCase)
                    .where(ServiceCase.state != "resolved")
                ),
                "discrepancies": await s.scalar(
                    select(func.count())
                    .select_from(OrderCheck)
                    .where(OrderCheck.attention.is_(True))
                ),
                "mock": svc.db.config.mock,
                "maintenance": bool(store and store.in_maintenance()),
                "web": svc.web.summary if svc.web else None,
                "online": svc.online and svc.dispatch_ready(),
                "reason": svc.reason
                if svc.dispatch_ready()
                else "发货任务异常，正在尝试恢复，请稍后刷新",
                "today": today,
                "pending": pending,
                "stock": sum(counts.values()),
                "deliverable_stock": sum(
                    counts.get((p.item_id, p.sku_id), 0)
                    for p in items
                    if p.enabled and p.mode == "card"
                ),
                "settings": {
                    "channel": a.channel,
                    "configured": bool(a.endpoint),
                    "cookie": bool(a.cookie),
                    "delay_min": a.delay_min,
                    "delay_max": a.delay_max,
                    "interval": a.interval,
                },
                "products": [
                    {
                        "item_id": p.item_id,
                        "sku_id": p.sku_id,
                        "max_qty": p.max_qty,
                        "unit_price": money(p.unit_cents),
                        "fee_unit": p.fee_unit,
                        "title": p.title,
                        "mode": p.mode,
                        "enabled": p.enabled,
                        "threshold": p.threshold,
                        "stock": counts.get((p.item_id, p.sku_id), 0),
                        **(
                            {
                                "revision": revision(p),
                                "unit_cost": money(costs.get((p.item_id, p.sku_id))),
                            }
                            if catalog
                            else {}
                        ),
                    }
                    for p in items
                ],
                "jobs": await jobs_view(s, jobs[:50]),
                "has_more": len(jobs) > 50,
                "notices": [
                    {
                        "message": n.message,
                        "status": n.status,
                        "created_at": n.created_at,
                    }
                    for n in alerts
                ],
            }

    def job_view(j):
        return {
            "order_id": j.order_id,
            "item_id": j.item_id,
            "sku_id": j.sku_id,
            "quantity": j.quantity,
            "paid_total": money(j.paid_cents),
            "expected_total": money(
                j.unit_cents * j.quantity if j.unit_cents else None
            ),
            "buyer_id": "•••" + j.buyer_id[-4:] if len(j.buyer_id) > 4 else "•••",
            "mode": j.mode,
            "status": j.status,
            "attempts": j.attempts,
            "created_at": j.created_at,
            "due": j.due,
            "finished_at": j.finished_at,
        }

    async def jobs_view(s, jobs):
        if not jobs:
            return []
        checks = {
            r.order_id: check_view(r)
            for r in await s.scalars(
                select(OrderCheck).where(
                    OrderCheck.attention.is_(True),
                    OrderCheck.order_id.in_([j.order_id for j in jobs]),
                )
            )
        }
        return [{**job_view(j), "check": checks.get(j.order_id)} for j in jobs]

    @api.get("/orders")
    async def orders(
        q: str = Query("", max_length=110),
        scope: Literal["all", "pending", "attention", "differences"] = "all",
        status: Literal[
            "all",
            "sent",
            "queued",
            "sending",
            "im_ack",
            "im_only",
            "held",
            "review",
            "empty",
            "confirmed",
            "unmapped",
        ] = "all",
        offset: int = Query(0, ge=0, le=10000000),
        svc=service_dep,
    ):
        query = (
            select(OrderLog)
            .options(defer(OrderLog.body))
            .where(OrderLog.status != "ignored")
        )
        if scope == "attention":
            query = query.where(needs_action)
        if scope == "differences":
            query = query.where(discrepancy)
        if scope == "pending":
            query = query.where(OrderLog.status.not_in(done))
        if status != "all":
            query = query.where(OrderLog.status == status)
        if q.strip():
            query = query.where(
                (func.instr(OrderLog.order_id, q.strip()) > 0)
                | (func.instr(OrderLog.item_id, q.strip()) > 0)
                | (func.instr(OrderLog.sku_id, q.strip()) > 0)
            )
        async with svc.db.session() as s:
            rows = (
                await s.scalars(
                    query.order_by(OrderLog.created_at.desc(), OrderLog.order_id.desc())
                    .offset(offset)
                    .limit(51)
                )
            ).all()
            return {
                "jobs": await jobs_view(s, rows[:50]),
                "has_more": len(rows) > 50,
            }

    @api.get("/orders/detail")
    async def order_detail(
        order_id: str = Query(min_length=1, max_length=110), svc=service_dep
    ):
        async with svc.db.session() as s:
            await (await s.connection()).exec_driver_sql("BEGIN")
            row = await s.get(OrderLog, order_id, options=[defer(OrderLog.body)])
            if not row or row.status == "ignored":
                raise HTTPException(404, "未找到订单")
            timeline = await s.scalars(
                select(History)
                .where(History.order_id == order_id)
                .order_by(History.id.desc())
                .limit(40)
            )
            return {
                **job_view(row),
                "case": await aftercare.details(s, svc.db, order_id),
                "check": check_view(await s.get(OrderCheck, order_id)),
                "card_ids": list(
                    await s.scalars(
                        select(CardKey.id)
                        .where(CardKey.order_id == order_id)
                        .order_by(CardKey.slot)
                    )
                ),
                "card_id": await s.scalar(
                    select(CardKey.id).where(CardKey.order_id == order_id)
                ),
                "history": [history_view(e) for e in timeline],
            }

    @api.post("/orders/reconcile")
    async def reconcile(svc=service_dep):
        if not svc.web:
            raise HTTPException(404)
        result = await svc.reconcile()
        if result == "cooldown":
            raise HTTPException(429, "请在上次批量核对开始 30 秒后再试")
        if result == "offline":
            raise HTTPException(409, "未完成平台对账，请检查连接状态")
        return result

    @api.post("/orders/recheck")
    async def recheck(data: OrderRef, svc=service_dep):
        result = await svc.reconcile(data.order_id)
        if result == "offline":
            raise HTTPException(409, "请先恢复网页直连，再核对订单")
        if result == "ineligible":
            raise HTTPException(409, "仅支持私信已受理、平台状态待核对的订单")
        return {"status": result}

    @api.get("/pending")
    async def pending(offset: int = Query(0, ge=0, le=10000000), svc=service_dep):
        async with svc.db.session() as s:
            rows = await s.scalars(
                select(OrderLog)
                .where(OrderLog.status.not_in(["sent", "ignored", "confirmed"]))
                .order_by(OrderLog.created_at)
                .offset(max(0, offset))
                .limit(50)
            )
            return [job_view(row) for row in rows]

    @api.post("/resolve")
    async def resolve(data: Resolve, svc=service_dep):
        async with svc.control, svc.db.write() as s:
            job = await s.get(OrderLog, data.order_id)
            if not job:
                raise HTTPException(404, "未找到订单")
            check = await s.get(OrderCheck, job.order_id)
            case = await s.get(ServiceCase, job.order_id)
            if case and (
                data.action == "bind" or case.state != "open" or case.version != 1
            ):
                raise HTTPException(409, "请在售后记录中核对最新版本")
            if (
                job.status in {"review", "im_only", "held"}
                or (job.status == "sent" and check and check.attention)
            ) and data.action == "confirm":
                if check:
                    check.attention = False
                if case and case.state != "resolved":
                    aftercare.close(s, case, job, check)
                record(s, "manual.confirm", order=job.order_id, item=job.item_id)
                job.status = "confirmed"
                job.finished_at = time.time()
            elif job.status == "unmapped" and data.action == "bind":
                rule = await s.get(ProductRule, (job.item_id, job.sku_id))
                if not rule or not rule.enabled:
                    raise HTTPException(409, "请先启用对应商品")
                problem = terms_error(
                    rule, job.quantity, job.fee_raw, real=not svc.db.config.mock
                )
                if problem:
                    raise HTTPException(409, REASONS[problem])
                cost = await s.get(ProductCost, (job.item_id, job.sku_id))
                s.add(
                    SaleFact(
                        order_id=job.order_id, unit_cost=cost.cents if cost else None
                    )
                )
                job.unit_cents, job.fee_unit = rule.unit_cents, rule.fee_unit
                if rule.unit_cents:
                    job.paid_cents = cents(job.fee_raw, rule.fee_unit)
                record(s, "manual.bind", order=job.order_id, item=job.item_id)
                job.mode, job.body, job.status = rule.mode, rule.template, "queued"
            else:
                raise HTTPException(409, "状态已变化，请刷新")
        return {"ok": True}

    @api.get("/aftercare")
    async def service_cases(
        status: Literal["active", "open", "working", "resolved", "all"] = "active",
        offset: int = Query(0, ge=0, le=10000000),
        svc=service_dep,
    ):
        q = (
            select(ServiceCase, OrderLog)
            .join(OrderLog, ServiceCase.order_id == OrderLog.order_id)
            .options(defer(OrderLog.body))
        )
        if status == "active":
            q = q.where(ServiceCase.state != "resolved")
        elif status != "all":
            q = q.where(ServiceCase.state == status)
        async with svc.db.session() as s:
            rows = (
                await s.execute(
                    q.order_by(ServiceCase.updated_at.desc(), ServiceCase.order_id)
                    .offset(offset)
                    .limit(51)
                )
            ).all()
            return {
                "cases": [
                    {**job_view(j), "case": aftercare.summary(c)} for c, j in rows[:50]
                ],
                "more": len(rows) > 50,
            }

    @api.post("/aftercare")
    async def handle_case(data: Decision, svc=service_dep):
        try:
            async with svc.control, svc.db.write() as s:
                return await aftercare.update(s, svc.db, data)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @api.get("/analytics")
    async def sales(days: int = Query(7, ge=1, le=90), svc=service_dep):
        async with svc.db.session() as s:
            await (await s.connection()).exec_driver_sql("BEGIN")
            return await analytics.overview(s, days)

    def revision(p):
        # Each save re-encrypts the template with a fresh IV, including metadata changes.
        return hashlib.sha256(p.template.encode()).hexdigest() if p else "new"

    @api.get("/backups")
    async def backups(svc=service_dep):
        rows = await asyncio.to_thread(backup_store.inventory, svc.db)
        async with svc.db.session() as s:
            isolated = await s.scalar(
                select(func.count()).select_from(CardKey).where(CardKey.quarantine != 0)
            )
        return {"files": rows, "quarantine": isolated, "mode": svc.db.root.name}

    async def backup_action(request, svc, fn, *args):
        require_master(request)
        try:
            return await asyncio.to_thread(fn, svc.db, *args)
        except backup_store.CapacityError as exc:
            raise HTTPException(409, str(exc)) from None
        except BlockingIOError:
            raise HTTPException(409, "备份任务正在执行") from None
        except Exception:
            raise HTTPException(
                409, "备份或完整性验证未通过，请核对密钥、文件和可用空间"
            ) from None

    @api.post("/backups")
    async def backup(request: Request, svc=service_dep):
        return await backup_action(request, svc, backup_store.create)

    @api.post("/backups/{name}/verify")
    async def verify_backup(name: str, request: Request, svc=service_dep):
        return await backup_action(request, svc, backup_store.verify, name)

    @api.post("/backups/{name}/remove")
    async def remove_backup(name: str, request: Request, svc=service_dep):
        return await backup_action(request, svc, backup_store.remove_manual, name)

    @api.post("/backups/{name}/download")
    async def download(name: str, request: Request, svc=service_dep):
        path = await backup_action(request, svc, backup_store.location, name)
        return FileResponse(path, filename=name, media_type="application/octet-stream")

    @api.get("/diagnostics")
    async def diagnostics(svc=service_dep):
        web = svc.web
        return {
            "direct": bool(web),
            "online": svc.online and svc.dispatch_ready(),
            "runtime": svc.monitor.view(),
            "snapshot": web.diagnostic if web else None,
            "trace": list(reversed(web.api.trace)) if web else [],
            "im": web.im_stage if web else "未连接直连适配器",
            "workers": svc.worker_status(),
        }

    @api.post("/diagnostics/analyze")
    async def sample(data: Sample, svc=service_dep):
        try:
            return analyze(data.sample, await policies(svc.db))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @api.post("/diagnostics/validate")
    async def validate(data: acceptance.Expectation, svc=service_dep):
        try:
            cents(data.total)
            if data.source == "sample":
                return acceptance.evaluate(data, acceptance.sample_page(data.sample))
            if data.sample:
                raise HTTPException(422, "实单检查不能同时提交样本")
            async with svc.control:
                if not svc.web or not svc.online or svc.web.since:
                    raise HTTPException(409, "仅限网页直连在线且处于只读监听时验收")
                rows = await scan_for_diagnosis(svc)
                return acceptance.evaluate(data, rows, svc.web.seller)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    async def scan_for_diagnosis(svc):
        if svc.manual_scan > time.monotonic():
            raise HTTPException(429, "请在 30 秒后再次查询")
        svc.manual_scan = time.monotonic() + 30
        try:
            rows = await asyncio.wait_for(svc.web.scan(), 30)
            await svc.web.persist()
            return rows
        except Exception as exc:
            await svc.read_error(exc, "订单诊断未通过")
            raise HTTPException(409, "诊断未完成，已暂停，请检查最新接口记录") from None

    @api.post("/diagnostics/probe")
    async def inspect_orders(svc=service_dep):
        async with svc.control:
            if not svc.web or not svc.online:
                raise HTTPException(409, "请先在直连模式完成账号检测")
            await scan_for_diagnosis(svc)
            return await diagnostics(svc)

    @api.get("/products/{item_id}")
    async def product(item_id: Identifier, sku_id: Sku = "", svc=service_dep):
        async with svc.db.session() as s:
            p = await s.get(ProductRule, (item_id, sku_id))
            if not p:
                raise HTTPException(404, "未找到商品")
            cost = await s.get(ProductCost, (p.item_id, p.sku_id))
            return {
                "unit_cost": money(cost.cents if cost else None),
                "template": svc.db.open(p.template),
                "revision": revision(p),
                "title": p.title,
                "item_id": p.item_id,
                "sku_id": p.sku_id,
                "max_qty": p.max_qty,
                "unit_price": money(p.unit_cents),
                "fee_unit": p.fee_unit,
                "mode": p.mode,
                "threshold": p.threshold,
                "enabled": p.enabled,
            }

    @api.put("/products/batch")
    async def batch_rules(data: RuleBatch, request: Request, svc=service_dep):
        keys = {(r.item_id, r.sku_id) for r in data.rules}
        if len(keys) != len(data.rules):
            raise HTTPException(422, "不能重复选择同一规格")
        if data.threshold is None and data.unit_cost is None:
            raise HTTPException(422, "请选择需要修改的字段")
        try:
            cost = unit_cost_cents(data.unit_cost)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if data.unit_cost is not None and cost is None:
            raise HTTPException(422, "批量设置成本不能为空")
        async with svc.control, svc.db.write() as s:
            if svc.web and svc.web.since:
                require_master(request)
            products = []
            for item in data.rules:
                p = await s.get(ProductRule, (item.item_id, item.sku_id))
                if not p or item.revision != revision(p):
                    raise HTTPException(409, "商品已变更，整批未保存，请刷新后重新选择")
                if data.threshold is not None and p.mode != "card":
                    raise HTTPException(422, "库存阈值只能用于卡密商品，整批未保存")
                products.append(p)
            for p in products:
                if data.threshold is not None:
                    p.threshold = data.threshold
                    remaining = await stock(s, p.item_id, p.sku_id)
                    p.low = p.low and remaining < p.threshold
                if cost is not None:
                    await store_cost(s, p, cost)
                # Keep single-rule and bulk optimistic concurrency in sync.
                p.template = svc.db.seal(svc.db.open(p.template))
            record(s, "product.batch", count=len(products))
        return {"updated": len(products)}

    @api.put("/products")
    async def save_product(data: Product, request: Request, svc=service_dep):
        if svc.web and (
            not data.item_id.isdigit()
            or data.item_id.startswith("0")
            or len(data.item_id) > 40
        ):
            raise HTTPException(422, "网页直连请填写数字商品 ID")
        if (
            svc.web
            and data.sku_id
            and (
                not data.sku_id.isdigit()
                or data.sku_id.startswith("0")
                or len(data.sku_id) > 40
            )
        ):
            raise HTTPException(422, "直连 SKU 须为非零数字 ID")
        if data.mode == "fixed" and data.max_qty != 1:
            raise HTTPException(422, "固定内容仅支持单件")
        try:
            price = cents(data.unit_price) if data.unit_price else None
            unit_cost = unit_cost_cents(data.unit_cost)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if (
            data.enabled
            and (not svc.db.config.mock or data.sku_id or data.max_qty > 1)
            and not price
        ):
            raise HTTPException(422, "请先填写每件实付单价（元）")
        if (
            data.enabled
            and not svc.db.config.mock
            and "fee_unit" not in data.model_fields_set
        ):
            raise HTTPException(422, "需明确选择平台总金额单位")
        if data.template.count("{card}") != int(data.mode == "card"):
            raise HTTPException(422, "卡密模板必须恰含一个 {card}，固定话术不能包含它")
        async with svc.control, svc.db.write() as s:
            if svc.web and svc.web.since:
                require_master(request)
            if data.revision is None and not request.state.master:
                raise HTTPException(409, "请重新打开当前商品后再保存")
            p = await s.get(ProductRule, (data.item_id, data.sku_id))
            if data.revision is not None and data.revision != revision(p):
                raise HTTPException(409, "商品已存在或已被修改，请重新打开最新规则")
            record(
                s,
                "product.saved" if data.enabled else "product.disabled",
                item=data.item_id,
            )
            if data.enabled and await s.scalar(
                select(ProductRule.item_id)
                .where(
                    ProductRule.item_id == data.item_id,
                    ProductRule.enabled.is_(True),
                    (ProductRule.sku_id == "")
                    if data.sku_id
                    else (ProductRule.sku_id != ""),
                )
                .limit(1)
            ):
                raise HTTPException(409, "同商品不能同时启用无规格和有规格规则")
            if not p:
                p = ProductRule(item_id=data.item_id, sku_id=data.sku_id)
            p.max_qty, p.unit_cents, p.fee_unit = data.max_qty, price, data.fee_unit
            p.mode, p.title, p.threshold, p.enabled = (
                data.mode,
                data.title,
                data.threshold,
                data.enabled,
            )
            if "unit_cost" in data.model_fields_set:
                await store_cost(s, p, unit_cost)
            p.template = svc.db.seal(data.template)
            s.add(p)
            if await stock(s, p.item_id, p.sku_id) >= p.threshold:
                p.low = False
        return {"ok": True}

    def card_query(item_id, status, sku_id):
        q = select(CardKey).where(CardKey.item_id == item_id, CardKey.sku_id == sku_id)
        if status == "quarantine":
            q = q.where(CardKey.quarantine != 0)
        elif status != "all":
            q = q.where(CardKey.status == status, CardKey.quarantine == 0)
        return q.order_by(CardKey.id.desc())

    @api.get("/cards")
    async def cards(
        item_id: Identifier,
        sku_id: Sku = "",
        status: Literal["all", "used", "unused", "quarantine"] = "all",
        offset: int = Query(0, ge=0, le=10000000),
        limit: int = Query(50, ge=1, le=51),
        svc=service_dep,
    ):
        async with svc.db.session() as s:
            rows = await s.execute(
                card_query(item_id, status, sku_id)
                .outerjoin(Withdrawal, Withdrawal.card_id == CardKey.id)
                .add_columns(Withdrawal)
                .options(defer(CardKey.secret))
                .offset(offset)
                .limit(limit)
            )
            return [
                {
                    "id": c.id,
                    "status": entry.action
                    if entry
                    else "blocked"
                    if c.quarantine == 2
                    else "quarantine"
                    if c.quarantine
                    else c.status,
                    "slot": c.slot,
                    "order_id": entry.order_id if entry else c.order_id,
                    "buyer_id": "•••" + c.buyer_id[-4:]
                    if c.buyer_id and len(c.buyer_id) > 4
                    else ("•••" if c.buyer_id else None),
                    "used_at": entry.at if entry else c.used_at,
                }
                for c, entry in rows
            ]

    @api.post("/cards/withdraw")
    async def withdraw(data: Withdraw, request: Request, svc=service_dep):
        """Lock out one card and its manual order before returning any plaintext."""
        require_master(request)
        manual = data.action == "manual"
        if bool(data.card_id) == bool(data.code) or manual != bool(data.order_id):
            raise HTTPException(
                422, "请选择一张卡密。手工出库须提供订单号，作废不填订单号"
            )
        if (
            manual
            and svc.web
            and (
                not data.order_id.isdigit()
                or data.order_id.startswith("0")
                or len(data.order_id) > 40
            )
        ):
            raise HTTPException(422, "请填写完整的闲鱼数字订单号")
        async with svc.control, svc.db.write() as s:
            card = await s.scalar(
                select(CardKey).where(
                    CardKey.item_id == data.item_id,
                    CardKey.sku_id == data.sku_id,
                    CardKey.id == data.card_id
                    if data.card_id
                    else CardKey.fingerprint == svc.db.fingerprint(data.code),
                )
            )
            if not card:
                raise HTTPException(404, "当前商品或规格下未找到该卡密")
            previous = await s.get(Withdrawal, card.id)
            if previous:
                if (previous.action, previous.order_id) != (data.action, data.order_id):
                    raise HTTPException(409, "该卡密已经出库或作废")
            else:
                if card.status != "unused" or card.quarantine:
                    raise HTTPException(409, "卡密已被占用或隔离，请刷新库存")
                if manual:
                    key = data.order_id
                    if await s.get(RecoveryBlock, ("order", key)) or await s.get(
                        OrderLog, key
                    ):
                        raise HTTPException(
                            409, "此订单已有记录，请先核对原订单，禁止重复出库"
                        )
                    s.add(RecoveryBlock(kind="order", value=key))
                # Level 2 cannot be released by offline restore. Carry the block
                # across rollback to a snapshot taken before this withdrawal.
                card.quarantine = 2
                s.add(RecoveryBlock(kind="card", value=card.fingerprint))
                s.add(
                    Withdrawal(
                        card_id=card.id, action=data.action, order_id=data.order_id
                    )
                )
                record(
                    s,
                    "cards." + data.action,
                    order=data.order_id,
                    item=card.item_id,
                    count=1,
                )
                await s.flush()
                rule = await s.get(ProductRule, (card.item_id, card.sku_id))
                left = await stock(s, card.item_id, card.sku_id)
                if rule and left < rule.threshold and not rule.low:
                    rule.low = True
                    await svc.note(s, f"库存不足 · 商品 {card.item_id} 剩 {left} 张")
            result = {
                "card_id": card.id,
                "duplicate": bool(previous),
                "action": data.action,
            }
            if manual:
                result["code"] = svc.db.open(card.secret)
        return result

    def parse_cards(data):
        lines = [
            line.strip()
            for line in data.lines.lstrip("\ufeff").splitlines()
            if line.strip()
        ]
        if not 1 <= len(lines) <= 2000 or any(len(line) > 512 for line in lines):
            raise HTTPException(422, "每次导入 1–2000 行，每行最多 512 字符")
        return lines

    @api.post("/cards/preview")
    async def preview_cards(data: Cards, svc=service_dep):
        lines = parse_cards(data)
        async with svc.db.session() as s:
            p = await s.get(ProductRule, (data.item_id, data.sku_id))
            if not p or p.mode != "card":
                raise HTTPException(409, "请选择卡密商品")
            waiting = await s.scalar(
                select(func.count())
                .select_from(OrderLog)
                .where(
                    OrderLog.item_id == data.item_id,
                    OrderLog.sku_id == data.sku_id,
                    OrderLog.status == "empty",
                )
            )
            return {**await svc.db.preview_cards(s, lines), "waiting": waiting}

    @api.post("/cards")
    async def add_cards(data: Cards, svc=service_dep):
        lines = parse_cards(data)
        async with svc.db.write() as s:
            p = await s.get(ProductRule, (data.item_id, data.sku_id))
            if not p or p.mode != "card":
                raise HTTPException(409, "请选择卡密商品")
            count = await svc.db.add_cards(s, p.item_id, lines, p.sku_id)
        return {"added": count, "duplicates": len(lines) - count}

    @api.post("/cards/export")
    async def export(
        request: Request,
        item_id: Identifier,
        sku_id: Sku = "",
        status: Literal["all", "used", "unused"] = "unused",
        svc=service_dep,
    ):
        require_master(request)
        async with svc.db.write() as s:
            record(s, "cards.export." + status, item=item_id)

        async def stream():
            async with svc.db.session() as s:
                records = await s.stream_scalars(
                    card_query(item_id, status, sku_id)
                    .where(CardKey.quarantine == 0)
                    .execution_options(yield_per=100)
                )
                async for row in records:
                    yield svc.db.open(row.secret) + "\n"

        return StreamingResponse(
            stream(),
            media_type="text/plain",
            headers={
                "Content-Disposition": f'attachment; filename="{item_id}{("-" + sku_id) if sku_id else ""}-{status}.txt"'
            },
        )

    @api.get("/replies")
    async def replies(svc=service_dep):
        async with svc.db.session() as s:
            rows = await s.scalars(select(AutoReplyRule).order_by(AutoReplyRule.id))
            return [
                {
                    "id": r.id,
                    "keyword": r.keyword,
                    "match": r.match,
                    "enabled": r.enabled,
                    "answer": svc.db.open(r.answer),
                }
                for r in rows
            ]

    @api.put("/replies")
    async def save_reply(data: Reply, svc=service_dep):
        async with svc.db.write() as s:
            r = await s.get(AutoReplyRule, data.id) if data.id else AutoReplyRule()
            if not r:
                raise HTTPException(404, "规则不存在")
            peers = await s.execute(
                select(AutoReplyRule.id, AutoReplyRule.keyword).where(
                    AutoReplyRule.match == data.match
                )
            )
            if any(
                ident != data.id and word.casefold() == data.keyword.casefold()
                for ident, word in peers
            ):
                raise HTTPException(409, "相同匹配方式的关键词已存在，忽略大小写")
            record(s, "reply.saved")
            r.keyword, r.match, r.enabled = data.keyword, data.match, data.enabled
            r.answer = svc.db.seal(data.answer)
            s.add(r)
        return {"ok": True}

    @api.delete("/replies/{rid}")
    async def remove_reply(rid: int, svc=service_dep):
        async with svc.db.write() as s:
            r = await s.get(AutoReplyRule, rid)
            if r:
                record(s, "reply.removed")
                await s.delete(r)
        return {"ok": True}

    @api.put("/settings")
    async def settings(data: Settings, request: Request, svc=service_dep):
        if store and data.channel != "off":
            if svc.db.config.mock:
                raise HTTPException(
                    403, "模拟工作区未开放外网推送，接入实单后可配置 Bark 或企业微信告警"
                )
            if data.channel not in ("bark", "wecom"):
                raise HTTPException(403, "Cloud 实单工作区仅支持 Bark 与企业微信异常通知")
            require_master(request)
        if data.delay_min > data.delay_max:
            raise HTTPException(422, "最小延时不能大于最大延时")
        async with svc.notification_lock, svc.db.write() as s:
            record(s, "settings.saved")
            a = await s.get(Account, 1)
            if store and a.channel != "off" and data.channel == "off":
                require_master(request)
            endpoint = chat = ""
            if data.channel != "off":
                endpoint = data.endpoint
                chat = data.chat_id if data.channel == "telegram" else ""
                if a.channel == data.channel:
                    endpoint = endpoint or svc.db.open(a.endpoint)
                    chat = chat or svc.db.open(a.chat_id)
                try:
                    target(
                        data.channel,
                        endpoint,
                        chat,
                        "test",
                        cloud=bool(store),
                    )
                except (ValueError, UnicodeError):
                    raise HTTPException(
                        422, "通知地址或凭据格式无效，请填写受审的 Bark 或企业微信 HTTPS 地址"
                    ) from None
            e, c = svc.db.seal(endpoint), svc.db.seal(chat)
            if (data.channel, endpoint, chat) != (
                a.channel,
                svc.db.open(a.endpoint),
                svc.db.open(a.chat_id),
            ):
                await s.execute(
                    update(Notice)
                    .where(Notice.status == "pending")
                    .values(status="local")
                )
            a.delay_min, a.delay_max, a.interval = (
                data.delay_min,
                data.delay_max,
                data.interval,
            )
            a.channel, a.endpoint, a.chat_id = data.channel, e, c
        return {"ok": True}

    @api.post("/notify/test")
    async def test_notice(svc=service_dep):
        async with svc.notification_lock:
            return await send_test(svc)

    async def send_test(svc):
        async with svc.db.session() as s:
            a = await s.get(Account, 1)
        if a.channel == "off":
            raise HTTPException(409, "请先保存通知渠道")
        prefix = f"Harvey {store.slot}" if store else "Harvey"
        if not await notify(
            a.channel,
            svc.db.open(a.endpoint),
            svc.db.open(a.chat_id),
            f"{prefix} · 异常通知通道测试成功（仅推送脱敏摘要）",
            cloud=bool(store),
        ):
            raise HTTPException(502, "通知未确认，请核对渠道和网络")
        return {"ok": True}

    @api.post("/account")
    async def login(data: Login, svc=service_dep):
        if store and svc.db.config.mock and data.cookie:
            raise HTTPException(403, "模拟环境禁止提交凭据")
        if data.cookie and ("\n" in data.cookie or "\r" in data.cookie):
            raise HTTPException(422, "Cookie 应为单行")
        await svc.probe(refresh=True, cookie=data.cookie)
        if data.cookie is not None:
            async with svc.db.write() as s:
                record(
                    s,
                    ("account.checked" if svc.online else "account.failed")
                    if data.cookie
                    else "account.cleared",
                )
        return {"online": svc.online, "reason": svc.reason}

    @api.post("/account/test-im")
    async def test_im(svc=service_dep):
        if not svc.web:
            raise HTTPException(404)
        if not await svc.set_automatic(None):
            raise HTTPException(409, svc.reason)
        return {"ok": True, "checked": svc.web.im_checked}

    @api.post("/account/automatic/{enabled}")
    async def automatic(enabled: bool, request: Request, svc=service_dep):
        if not svc.web:
            raise HTTPException(404)
        if enabled:
            require_master(request)
            async with svc.db.session() as s:
                if not await s.scalar(
                    select(ProductRule.item_id)
                    .where(ProductRule.enabled.is_(True))
                    .limit(1)
                ):
                    raise HTTPException(409, "请先添加并启用虚拟商品规则")
        if not await svc.set_automatic(enabled):
            raise HTTPException(409, svc.reason)
        return {"enabled": bool(svc.web.since)}

    @api.post("/mock/event")
    async def simulate(data: Event, svc=service_dep):
        if not svc.db.config.mock:
            raise HTTPException(404)
        if not svc.dispatch_ready():
            raise HTTPException(503, "发货任务正在恢复，请稍后核对订单")
        if not svc.online:
            raise HTTPException(409, "当前已暂停，请先恢复心跳")
        return {"result": await svc.submit(data)}

    @api.post("/mock/offline")
    async def disconnect(svc=service_dep):
        if not svc.db.config.mock:
            raise HTTPException(404)
        await svc.probe(refresh=True, blocked=True)
        return {"online": svc.online}

    app.include_router(api)
    app.mount("/web", StaticFiles(directory=WEB), name="web")
    return app
