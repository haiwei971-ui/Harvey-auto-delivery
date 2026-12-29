"""SQLite-backed queue. External I/O always happens outside a write transaction."""

import asyncio
import logging
import random
import time
from logging.handlers import RotatingFileHandler

from sqlalchemy import select

from .database import (
    Account,
    AutoReplyRule,
    CardKey,
    Database,
    History,
    Notice,
    OrderLog,
    ProductRule,
    record,
    stock,
)
from .goofish_client import GoofishClient, Hold, shipped
from .goofish_transport import WebError
from .notifier import notify
from .xianyu_client import Event, MockClient, NotSent, Offline, XianyuClient


async def note(s, message):
    account = await s.get(Account, 1)
    s.add(
        Notice(
            message=message, status="local" if account.channel == "off" else "pending"
        )
    )


class DeliveryService:
    def __init__(self, db: Database, client: XianyuClient):
        self.db = db
        self.client = client
        self.web = client if isinstance(client, GoofishClient) else None
        self.online = False
        self.reason = "正在检测"
        self.generation = 0
        self.control = asyncio.Lock()
        self.dispatch = asyncio.Lock()
        self.notification_lock = asyncio.Lock()
        self.tasks = []
        self.logger = logging.Logger("delivery")
        handler = RotatingFileHandler(
            db.root / "delivery.log",
            maxBytes=2_000_000,
            backupCount=4,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self.logger.addHandler(handler)

    async def start(self):
        await self.probe(refresh=True)
        for fn, interval in [
            (self.probe, self.db.config.heartbeat_seconds),
            (self.poll, 30 if self.web else 2),
            (self.step, 0.4),
            (self.push, 0.8),
        ]:
            if fn == self.poll and self.db.config.mock:
                continue
            self.tasks.append(
                asyncio.create_task(self.loop(fn, interval), name=fn.__name__)
            )

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.client.close()
        for h in self.logger.handlers:
            h.close()

    async def loop(self, fn, interval):
        failures = 0
        if fn == self.probe:
            await asyncio.sleep(interval)
        while True:
            try:
                busy = await fn()
                failures = 0
                await asyncio.sleep(0.02 if busy else interval)
            except Exception as exc:
                failures = min(failures + 1, 6)
                self.logger.error("task=%s error=%s", fn.__name__, type(exc).__name__)
                await asyncio.sleep(2**failures)

    async def pause(self, reason):
        changed = self.online or self.reason == "正在检测"
        self.online = False
        self.reason = reason
        self.generation += 1
        if self.web:
            self.web.im_checked = None
            await self.web.toggle(False)
        if changed:
            self.logger.warning("paused")
            async with self.db.write() as s:
                await note(s, "任务暂停 · " + reason)

    async def probe(self, refresh=False, cookie=None, blocked=None):
        if self.web and refresh and cookie == "":
            self.web.stopping.set()
        async with self.control:
            if not self.online and not refresh:
                return
            if refresh:
                self.generation += 1
                self.online = False
                self.reason = "正在检测"
                if isinstance(self.client, MockClient):
                    self.client.intercepted = bool(blocked)
                if self.web:
                    self.web.last_scan = None
                    self.web.im_checked = None
                if cookie is not None and (not self.web or not cookie):
                    async with self.db.write() as s:
                        (await s.get(Account, 1)).cookie = self.db.seal(cookie)
            try:
                async with self.db.session() as s:
                    account = await s.get(Account, 1)
                    current = self.db.open(account.cookie)
                if self.web:
                    if cookie is not None:
                        current = cookie
                    if not current:
                        self.web.api.values = {}
                        await self.pause("请配置闲鱼网页 Cookie")
                        return
                elif not self.db.config.mock and not (
                    self.db.config.gateway and self.db.config.gateway_token
                ):
                    await self.pause("未配置授权网关")
                    return
                await asyncio.wait_for(
                    self.client.heartbeat(current), 30 if self.web else 12
                )
            except WebError as exc:
                await self.pause(str(exc))
            except Offline:
                await self.pause("登录失效、未登录或平台拦截，请核对账号")
            except Exception:
                await self.pause("心跳未确认，请检查网络并重新检测")
            else:
                self.online = True
                if self.web:
                    self.reason = (
                        "直连 · 自动发货" if self.web.since else "直连 · 只读监听"
                    )
                else:
                    self.reason = "模拟在线" if self.db.config.mock else "网关在线"

    async def set_automatic(self, enabled: bool | None):
        if self.web and enabled is False:
            # Visible to a worker waiting for the remote chat before this call
            # gets the control lock. A submitted write cannot be unsent.
            self.web.stopping.set()
        return await self._set_automatic(enabled)

    async def _set_automatic(self, enabled):
        async with self.control:
            if not self.web or (enabled is not False and not self.online):
                return False
            if enabled:
                async with self.db.session() as s:
                    if not await s.scalar(
                        select(ProductRule.item_id)
                        .where(ProductRule.enabled.is_(True))
                        .limit(1)
                    ):
                        return False
            try:
                if enabled is None:
                    await asyncio.wait_for(self.web.check_im(), 20)
                    return True
                if enabled and not self.web.since:
                    self.web.stopping.clear()
                await asyncio.wait_for(self.web.toggle(enabled), 40)
            except WebError as exc:
                await self.pause(str(exc))
                return False
            except Exception:
                await self.pause("私信注册或订单复核未通过，请检查登录状态")
                return False
            if self.online:
                self.reason = "直连 · 自动发货" if enabled else "直连 · 只读监听"
            return True

    async def poll(self):
        if self.web:
            async with self.control:
                if not self.online:
                    return
                try:
                    batch = await asyncio.wait_for(self.client.poll("", ""), 30)
                    if batch.events:
                        async with self.db.write() as s:
                            for evt in batch.events:
                                await self.ingest(s, evt)
                except WebError as exc:
                    await self.pause(str(exc))
                except Exception:
                    await self.pause("订单查询或入队异常，请核对平台记录")
            return
        if not self.online:
            return
        version = self.generation
        async with self.db.session() as s:
            a = await s.get(Account, 1)
            cookie, cursor = self.db.open(a.cookie), self.db.open(a.cursor)
        try:
            batch = await asyncio.wait_for(self.client.poll(cookie, cursor), 15)
        except Offline:
            async with self.control:
                if version == self.generation:
                    await self.pause("事件监听遇到登录失效或拦截")
            return
        except Exception:
            async with self.control:
                if version == self.generation:
                    await self.pause("监听失败，请检查网关和事件格式")
            return
        async with self.control:
            if version != self.generation or not self.online:
                return
            async with self.db.write() as s:
                for evt in batch.events:
                    await self.ingest(s, evt)
                (await s.get(Account, 1)).cursor = self.db.seal(batch.cursor)

    async def submit(self, evt: Event):
        async with self.db.write() as s:
            return await self.ingest(s, evt)

    async def ingest(self, s, evt):
        key = evt.order_id if evt.kind == "paid" else "reply:" + evt.message_id
        old = await s.get(OrderLog, key)
        if old:
            if (old.item_id, old.buyer_id) != (evt.item_id, evt.buyer_id):
                if old.status in {"queued", "unmapped", "empty"}:
                    old.status = "held"
                # Do not turn repeated polls into a stream of identical alerts.
                if not await s.scalar(
                    select(History.id)
                    .where(History.order_id == key, History.action == "conflict")
                    .limit(1)
                ):
                    record(s, "conflict", order=key, item=old.item_id)
                    await note(s, "重复事件的商品或买家不一致，已拦截，请核对")
                return "conflict"
            return "duplicate"
        account = await s.get(Account, 1)
        state = "queued"
        if evt.kind == "paid":
            product = await s.get(ProductRule, evt.item_id)
            if product and product.enabled:
                mode, body = product.mode, product.template
            else:
                state, mode, body = "unmapped", "unmapped", ""
                await note(s, f"新付款 · 商品 {evt.item_id} 无启用规则，请核对")
            if state == "queued":
                await note(s, f"收到付款 · 商品 {evt.item_id}")
        else:
            rules = (
                await s.scalars(
                    select(AutoReplyRule)
                    .where(AutoReplyRule.enabled.is_(True))
                    .order_by(AutoReplyRule.match.desc(), AutoReplyRule.id)
                )
            ).all()
            text = evt.text.strip().casefold()
            rule = next(
                (
                    r
                    for r in rules
                    if (
                        text == r.keyword.casefold()
                        if r.match == "exact"
                        else r.keyword.casefold() in text
                    )
                ),
                None,
            )
            mode, body = "reply", rule.answer if rule else ""
            if not rule:
                state = "ignored"
        delay = random.uniform(account.delay_min, account.delay_max)
        s.add(
            OrderLog(
                order_id=key,
                item_id=evt.item_id,
                buyer_id=evt.buyer_id,
                mode=mode,
                body=body,
                status=state,
                due=time.time() + delay,
            )
        )
        await s.flush()
        return state

    async def next_ready(self, s, now):
        query = select(OrderLog).where(OrderLog.due <= now)
        queued = await s.scalar(
            query.where(OrderLog.status == "queued")
            .order_by(OrderLog.due, OrderLog.created_at, OrderLog.order_id)
            .limit(1)
        )
        if queued:
            return queued
        # A replenished job may have been held before it could consume a key.
        # Let the next waiting job use spare stock even without a second import.
        return await s.scalar(
            query.where(
                OrderLog.status == "empty",
                select(CardKey.id)
                .where(CardKey.item_id == OrderLog.item_id, CardKey.status == "unused")
                .exists(),
            )
            .order_by(OrderLog.created_at, OrderLog.order_id)
            .limit(1)
        )

    @staticmethod
    def rule_matches(db, product, job):
        return (
            product
            and product.enabled
            and product.mode == job.mode
            and db.open(product.template) == db.open(job.body)
        )

    async def claim(self, expected=None):
        async with self.db.write() as s:
            now = time.time()
            a = await s.get(Account, 1)
            if a.last_attempt + a.interval > now:
                return
            job = await self.next_ready(s, now)
            if not job or (expected and job.order_id != expected):
                return
            if self.web:
                if (
                    self.web.stopping.is_set()
                    or not self.web.since
                    or expected != job.order_id
                    or not self.web.prepared
                    or self.web.prepared[:3]
                    != (job.order_id, job.item_id, job.buyer_id)
                ):
                    return
                product = await s.get(ProductRule, job.item_id)
                if not self.rule_matches(self.db, product, job):
                    job.status = "held"
                    record(s, "rule.changed", order=job.order_id, item=job.item_id)
                    await note(s, f"商品 {job.item_id} 规则已变更，停止发货")
                    return
            body = self.db.open(job.body)
            if job.mode == "card":
                card = await s.scalar(
                    select(CardKey).where(CardKey.order_id == job.order_id)
                )
                if card is None:
                    card = await s.scalar(
                        select(CardKey)
                        .where(
                            CardKey.item_id == job.item_id, CardKey.status == "unused"
                        )
                        .order_by(CardKey.id)
                        .limit(1)
                    )
                    rule = await s.get(ProductRule, job.item_id)
                    if card is None:
                        job.status = "empty"
                        await note(s, f"商品 {job.item_id} 已缺货，补货后自动继续")
                        rule.low = True
                        return
                    card.status, card.order_id, card.buyer_id, card.used_at = (
                        "used",
                        job.order_id,
                        job.buyer_id,
                        now,
                    )
                    record(s, "card.bound", order=job.order_id, item=job.item_id)
                    await s.flush()
                    left = await stock(s, job.item_id)
                    if left < rule.threshold and not rule.low:
                        rule.low = True
                        await note(
                            s,
                            f"库存不足 · 商品 {job.item_id} 剩 {left} 张，阈值 {rule.threshold}",
                        )
                if card.buyer_id != job.buyer_id or card.item_id != job.item_id:
                    raise ValueError("卡密绑定异常")
                body = body.replace("{card}", self.db.open(card.secret))
            job.status = "sending"
            job.attempts += 1
            a.last_attempt = time.time()
            if self.web:
                await s.flush()
                if self.web.stopping.is_set():
                    raise Hold()  # roll back the key, audit entry and low-stock alert together
            return job, self.db.open(a.cookie), body

    async def candidate(self):
        # Read outside the write lock, then claim the exact same job in a transaction.
        async with self.db.session() as s:
            account = await s.get(Account, 1)
            if time.time() < account.last_attempt + account.interval:
                return
            job = await self.next_ready(s, time.time())
            if job:
                matches = self.rule_matches(
                    self.db, await s.get(ProductRule, job.item_id), job
                )
        if not job:
            return
        if not matches:
            await self.hold_before_send(job, "rule.changed")
            return
        try:
            await asyncio.wait_for(
                self.web.verify(job.order_id, job.item_id, job.buyer_id), 30
            )
        except Hold:
            async with self.db.write() as s:
                row = await s.get(OrderLog, job.order_id)
                if row.status in {"queued", "empty"}:
                    row.status = "held"
                    record(s, "order.mismatch", order=row.order_id, item=row.item_id)
                    await note(s, f"商品 {job.item_id} 订单复核不通过，未分配卡密")
            return
        except WebError as exc:
            await self.pause(str(exc))
            return
        except Exception:
            await self.pause("发货前读取订单失败，已停止取码")
            return
        return job

    async def hold_before_send(self, job, reason="preflight.failed"):
        async with self.db.write() as s:
            row = await s.get(OrderLog, job.order_id)
            if row and row.status in {"queued", "empty"}:
                row.status = "held"
                record(s, reason, order=row.order_id, item=row.item_id)
                await note(s, f"商品 {row.item_id} 规则、会话或订单核验未通过，未发货")

    async def step(self):
        async with self.dispatch, self.control:
            if not self.online:
                return
            if not self.web:
                claimed = await self.claim()
                if claimed:
                    return await self.finish(claimed, self.generation)
                return
            if not self.web.since or self.web.stopping.is_set():
                return
            job = await self.candidate()
            if not job:
                return
            # A stock-out must not open a chat. The check and transition are atomic.
            if job.mode == "card":
                async with self.db.write() as s:
                    if not await stock(s, job.item_id):
                        row = await s.get(OrderLog, job.order_id)
                        if row.status in {"queued", "empty"}:
                            row.status = "empty"
                            await note(s, f"商品 {job.item_id} 已缺货，补货后自动继续")
                        return
            if self.web.stopping.is_set():
                return
            try:
                async with self.web.prepare(job):
                    claimed = await self.claim(job.order_id)
                    if claimed:
                        return await self.finish(claimed, self.generation)
            except Hold:
                await self.hold_before_send(job)
            except Exception as exc:
                await self.hold_before_send(job)
                await self.pause(
                    str(exc)
                    if isinstance(exc, WebError)
                    else "发货检查异常，请核对订单和连接"
                )

    async def reconcile(self, order_id):
        """Only read seller state for an acknowledged IM. Never send or consign."""
        async with self.control:
            if not self.web or not self.online:
                return "offline"
            async with self.db.session() as s:
                job = await s.get(OrderLog, order_id)
                if not job or job.status != "im_only":
                    return "ineligible"
            try:
                rows = await asyncio.wait_for(self.web.scan(), 30)
                await self.web.persist()
            except Exception as exc:
                await self.pause(
                    str(exc) if isinstance(exc, WebError) else "平台订单复查未完成"
                )
                return "offline"
            matched = shipped(
                rows.get(order_id), self.web.seller, order_id, job.item_id, job.buyer_id
            )
            async with self.db.write() as s:
                current = await s.get(OrderLog, order_id)
                if current.status != "im_only":
                    return "ineligible"
                record(
                    s,
                    "check.matched" if matched else "check.pending",
                    order=order_id,
                    item=job.item_id,
                )
                if matched:
                    current.status = "sent"
                    current.finished_at = time.time()
            return "sent" if matched else "im_only"

    async def finish(self, claimed, version):
        job, cookie, body = claimed
        state = "review"
        try:
            await asyncio.wait_for(
                self.client.send(cookie, job.order_id, job.item_id, job.buyer_id, body),
                60 if self.web else 15,
            )
            state = "sent"
        except NotSent:
            if job.attempts < 4:
                state = "queued"
        except Hold:
            state = "review"
        except Offline as exc:
            if version == self.generation:
                await self.pause(
                    str(exc)
                    if isinstance(exc, WebError)
                    else "发送时登录失效或平台拦截"
                )
        except Exception as exc:
            self.logger.warning("unconfirmed=%s", type(exc).__name__)
            if self.web:
                await self.pause("私信或发货网络未确认，请核对平台记录")
        # Never call send again because a local ACK write failed.
        for attempt in range(4):
            try:
                async with self.db.write() as s:
                    current = await s.get(OrderLog, job.order_id)
                    if current.status not in {"sending", "im_ack"}:
                        return
                    if current.status == "im_ack" and state != "sent":
                        state = "im_only"
                    current.status = state
                    if state == "sent":
                        current.finished_at = time.time()
                    elif state == "im_only":
                        await note(
                            s,
                            f"商品 {job.item_id} 私信已受理，平台发货待核对，禁止重发",
                        )
                    elif state == "queued":
                        current.due = time.time() + 2**job.attempts
                    else:
                        await note(
                            s, f"发送待核对 · 商品 {job.item_id}，已停止自动重发"
                        )
                self.logger.info(
                    "mode=%s status=%s attempt=%d", job.mode, state, job.attempts
                )
                return True
            except Exception:
                if attempt == 3:
                    raise
                await asyncio.sleep(0.1 * 2**attempt)

    async def push(self):
        async with self.notification_lock:
            return await self.push_one()

    async def push_one(self):
        async with self.db.session() as s:
            n = await s.scalar(
                select(Notice)
                .where(Notice.status == "pending", Notice.due <= time.time())
                .order_by(Notice.id)
                .limit(1)
            )
            if not n:
                return
            a = await s.get(Account, 1)
            channel, endpoint, chat_id = (
                a.channel,
                self.db.open(a.endpoint),
                self.db.open(a.chat_id),
            )
        marker = "【模拟】" if self.db.config.mock else "【Harvey】"
        ok = await notify(channel, endpoint, chat_id, marker + n.message)
        async with self.db.write() as s:
            current = await s.get(Notice, n.id)
            if current.status != "pending":
                return
            current.attempts += 1
            if ok:
                current.status = "sent"
            elif channel == "off":
                current.status = "local"
            elif current.attempts >= 4:
                current.status = "failed"
            else:
                current.due = time.time() + 2**current.attempts
        return True
