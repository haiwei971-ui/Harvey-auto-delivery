"""SQLite-backed queue. External I/O always happens outside a write transaction."""

import asyncio
import json
import logging
import random
import time
from logging.handlers import RotatingFileHandler

from sqlalchemy import func, select

from . import backup_store, monitor
from .database import (
    Account,
    AutoReplyRule,
    CardKey,
    Database,
    History,
    Notice,
    OrderLog,
    ProductCost,
    ProductRule,
    RecoveryBlock,
    SaleFact,
    ServiceCase,
    SyncState,
    WebBinding,
    record,
    stock,
)
from .goofish_client import GoofishClient, Hold
from .goofish_transport import WebError
from .notifier import notify
from .reconciliation import compare
from .recovery import Connection, continuity, fresh, temporary, tls_failure
from .terms import REASONS, cents, terms_error
from .xianyu_client import Event, MockClient, NotSent, Offline, XianyuClient


DEDUP_WINDOW = 900


def classify_cloud_notice(message: str) -> str:
    if message.startswith("收到付款 ·"):
        return "local"
    if message.startswith(("连接已恢复", "预警解除", "自动备份已恢复")):
        return "恢复"
    if "库存不足" in message or message.startswith(("资源预警", "自动备份未通过")):
        return "重要"
    return "紧急"


def cloud_summary(message: str) -> str:
    """Never send interpolated product, order, cookie or exception text to a phone."""
    for start, summary in (
        ("自动备份未通过", "自动备份未通过，请检查磁盘与快照"),
        ("自动备份已恢复", "自动备份已恢复正常"),
        ("连接已恢复", "连接已恢复，请核对发货状态"),
        ("资源预警", "资源预警，请检查工作区负载"),
        ("预警解除", "资源预警已解除"),
        ("网络中断", "网络中断，任务已暂停"),
        ("任务暂停", "任务暂停，请核对登录状态"),
    ):
        if message.startswith(start):
            return summary
    if "库存不足" in message:
        return "库存不足，请登录工作区检查库存"
    if "只读" in message:
        return "已转只读，请检查登录状态及积压订单"
    return "发货异常，请登录工作区核对订单"


async def note(s, message, *, cloud=False):
    account = await s.get(Account, 1)
    status = "local" if account.channel == "off" else "pending"
    if cloud and status == "pending":
        level = classify_cloud_notice(message)
        if level == "local":
            status = "local"
        elif level != "恢复":
            cutoff = time.time() - DEDUP_WINDOW
            # A new outage after recovery must alert even inside the dedup window.
            recovery = None
            if message.startswith("自动备份未通过"):
                recovery = "自动备份已恢复"
            elif message.startswith(("网络中断", "任务暂停")):
                recovery = "连接已恢复"
            elif message.startswith("资源预警"):
                recovery = message.replace("资源预警", "预警解除", 1)
            if recovery:
                last_ok = await s.scalar(
                    select(Notice.created_at).where(Notice.message.startswith(recovery))
                    .order_by(Notice.id.desc()).limit(1)
                )
                cutoff = max(cutoff, last_ok or 0)
            recent = await s.scalar(
                select(Notice.id)
                .where(
                    Notice.message == message,
                    Notice.status.in_(("pending", "sent")),
                    Notice.created_at >= cutoff,
                )
                .limit(1)
            )
            if recent is not None:
                status = "local"
    s.add(Notice(message=message, status=status))


class DeliveryService:
    def __init__(self, db: Database, client: XianyuClient):
        self.db = db
        self.store = None
        self.monitor = monitor.Monitor(db.config)
        self.client = client
        self.web = client if isinstance(client, GoofishClient) else None
        self.online = False
        self.reason = "正在检测"
        self.generation = 0
        self.control = asyncio.Lock()
        self.dispatch = asyncio.Lock()
        self.notification_lock = asyncio.Lock()
        self.tasks = []
        self._dispatcher = None
        self._watcher = None
        self._closing = False
        self._receipt_pending = False
        self.backup_healthy = True
        self.connection = Connection()
        self.workers = {}
        self.manual_scan = 0
        self.logger = logging.Logger("delivery")
        handler = RotatingFileHandler(
            db.root / "delivery.log",
            maxBytes=2_000_000,
            backupCount=4,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self.logger.addHandler(handler)

    async def note(self, s, message):
        await note(s, message, cloud=bool(self.store))

    def poll_offset(self):
        if self.web and self.store:
            return (int(self.store.slot[-1]) - 1) * 6
        return 0

    async def boot(self):
        if not self.db.config.mock:
            async with self.db.session() as s:
                await self.connection.restore(s)
                if self.web:
                    pin = await s.get(WebBinding, 1)
                    if pin:
                        self.web.since = pin.since
            if self.connection.manual:
                self.reason = "需要人工核对账号并重新检测"
                return
            if self.connection.due is not None:
                self.reason = "网络暂时不可用，等待自动复查"
                return
        if not self.store or self.store.active() or self.db.config.mock:
            await self.probe(refresh=True)
        else:
            self.reason = "请重新检测登录状态"

    async def start(self):
        if self.tasks:
            raise RuntimeError("后台任务已启动")
        # Only a cold start may delay the first direct probe. Delivery is disarmed
        # before start(). Periodic probe/poll inherit this phase, retries do not.
        if self.poll_offset() and self.store.active():
            await asyncio.sleep(self.poll_offset())
        await self.boot()
        for fn, interval in [
            (self.reconnect, 1),
            (self.probe, self.db.config.heartbeat_seconds),
            (self.poll, 30 if self.web else 2),
            (self.step, 0.4),
            (self.push, 0.8),
            (self.backup_tick, 3600),
            (self.metrics, monitor.INTERVAL),
        ]:
            if fn in (self.poll, self.reconnect) and self.db.config.mock:
                continue
            task = asyncio.create_task(self.loop(fn, interval), name=fn.__name__)
            self.tasks.append(task)
            if fn == self.step:
                self._dispatcher = task
                self._watcher = asyncio.create_task(
                    self._watch_dispatch(interval), name="dispatch_supervisor"
                )

    def dispatch_ready(self):
        if self._receipt_pending:
            return False
        # No scheduler in manual mode (tests and administrative tools).
        if self._dispatcher is None:
            return True
        return (
            not self._closing
            and not self._dispatcher.done()
            and not self._dispatcher.cancelling()
            and not self._watcher.done()
            and all(w["healthy"] for w in self.worker_status() if w["name"] == "step")
        )

    async def _watch_dispatch(self, interval):
        """Only replace an exited dispatcher. Never race a slow in-flight write."""
        delay = 0.5
        while not self._closing:
            old = self._dispatcher
            started = time.monotonic()
            await asyncio.wait([old])
            if self._closing:
                return
            if not old.cancelled():
                old.exception()  # retrieve without logging sensitive transport details
            self.logger.error("dispatch exited unexpectedly")
            if time.monotonic() - started >= 60:
                delay = 0.5
            while not self._closing:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
                try:
                    async with self.dispatch, self.control:
                        if self._closing:
                            return
                        async with self.db.write() as s:
                            account = await s.get(Account, 1)
                            uncertain = await self.db.recover_dispatch(s, account)
                            record(s, "dispatch.recovered")
                            await self.note(
                                s,
                                "发货任务异常退出，已安排重启。"
                                + (
                                    "发送结果不明的订单已转人工核对，禁止重发。"
                                    if uncertain
                                    else "请核对待处理订单。"
                                ),
                            )
                        self._receipt_pending = False
                        if self.web and uncertain:
                            # Mirror the atomic WebBinding update in recover_dispatch.
                            self.web.stopping.set()
                            self.web.since = 0
                            self.web.baseline = set()
                            self.reason = "发货中断，已转只读，请人工核对"
                        if self._closing:
                            return
                        self.workers.pop("step", None)
                        self._dispatcher = asyncio.create_task(
                            self.loop(self.step, interval), name="step"
                        )
                        self.tasks[self.tasks.index(old)] = self._dispatcher
                        break
                except Exception as exc:
                    self.logger.error(
                        "dispatch recovery deferred: %s", type(exc).__name__
                    )

    async def metrics(self):
        sample = await asyncio.to_thread(monitor.read_usage, self.db.root)
        m = self.monitor
        current = m.observe(sample)
        if current == m.active:
            return
        async with self.db.write() as s:
            for name in sorted(current ^ m.active):
                active = name in current
                record(s, "resource." + name + (".warn" if active else ".ok"))
                await self.note(
                    s,
                    ("资源预警 · " if active else "预警解除 · ") + monitor.LABELS[name],
                )
        m.active = current

    async def backup_tick(self):
        try:
            await asyncio.to_thread(backup_store.create, self.db, "auto")
        except BlockingIOError:
            return
        except Exception as exc:
            was_healthy = self.backup_healthy
            self.backup_healthy = False
            self.logger.error("auto backup failed: %s", type(exc).__name__)
            if was_healthy:
                async with self.db.write() as s:
                    record(s, "backup.failed")
                    await self.note(s, "自动备份未通过，请检查磁盘空间与快照状态")
            return
        if not self.backup_healthy:
            self.backup_healthy = True
            async with self.db.write() as s:
                record(s, "backup.recovered")
                await self.note(s, "自动备份已恢复正常")

    async def stop(self):
        self._closing = True
        if self._watcher:
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.client.close()
        for h in self.logger.handlers:
            h.close()

    def worker_status(self):
        now = time.monotonic()
        return [
            {
                "name": task.get_name(),
                "failures": failures,
                "healthy": not task.done() and now <= deadline and failures < 5,
            }
            for task in self.tasks
            for deadline, failures in [self.workers.get(task.get_name(), (now + 1, 0))]
        ]

    async def loop(self, fn, interval):
        failures = 0
        name = fn.__name__
        if fn == self.probe:
            self.workers[name] = (time.monotonic() + interval + 15, 0)
            await asyncio.sleep(interval)
        while True:
            # Include time queued behind a serialized account operation.
            self.workers[name] = (time.monotonic() + 240, failures)
            try:
                if (
                    self.store
                    and not self.store.active()
                    and fn not in (self.metrics, self.backup_tick)
                    and not (fn == self.step and self._receipt_pending)
                ):
                    if self.web and self.web.since and fn == self.step:
                        await self.store.disarm()
                    busy = False
                else:
                    busy = await fn()
                failures = 0
                wait = 0.02 if busy else interval
            except Exception as exc:
                failures = min(failures + 1, 6)
                self.logger.error("task=%s error=%s", name, type(exc).__name__)
                wait = 2**failures
            self.workers[name] = (time.monotonic() + wait + 30, failures)
            await asyncio.sleep(wait)

    async def reconnect(self):
        due = self.connection.due
        if due is not None and time.monotonic() >= due:
            await self.probe(refresh=True, retry_ticket=due)

    async def interrupted(self, *, after_write=False, needs_im=False):
        self.online = False
        self.generation += 1
        self.reason = "网络暂时不可用，等待自动复查"
        if self.web:
            self.web.im_checked = None
            if after_write:
                # Never re-arm automatically following an ambiguous remote write.
                await self.web.toggle(False)
        async with self.db.write() as s:
            if await self.connection.failed(s, needs_im=needs_im):
                await self.note(s, "网络中断 · 任务暂停，将自动复查登录和订单")
                self.logger.warning("transport interrupted")

    async def read_error(self, exc, fallback):
        if temporary(exc) and not self.db.config.mock:
            await self.interrupted()
        elif tls_failure(exc):
            await self.pause("TLS 连接或证书校验失败，请核对网络和系统时间")
        else:
            await self.pause(str(exc) if isinstance(exc, WebError) else fallback)

    async def pause(self, reason):
        changed = self.online or self.reason == "正在检测"
        self.online = False
        self.reason = reason
        self.generation += 1
        if self.web:
            self.web.im_checked = None
            await self.web.toggle(False)
        async with self.db.write() as s:
            await self.connection.reset(s, manual=not self.db.config.mock)
            if changed:
                self.logger.warning("paused")
                await self.note(s, "任务暂停 · " + reason)

    async def probe(self, refresh=False, cookie=None, blocked=None, retry_ticket=None):
        if self.web and refresh and cookie == "":
            self.web.stopping.set()
        async with self.control:
            if self._receipt_pending:
                return
            if retry_ticket is not None and retry_ticket != self.connection.due:
                return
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
                    self.web.im_stage = "尚未检测"
                    self.web.diagnostic = None
                    self.web.preview = []
                    self.web.untracked_snapshot = None
                    self.web.scanned = self.web.pending = self.web.excluded = 0
                    self.web.more = False
                    if cookie is not None:
                        self.web.api.trace.clear()
                        self.web.seller = ""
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
                self.connection.heartbeat = time.time()
                if refresh and self.web and self.web.since:
                    # Validate the persisted seller and recover the missed window
                    # under the same lock, before the first new claim is possible.
                    if self.connection.needs_im:
                        await asyncio.wait_for(self.web.check_im(), 20)
                    await self.sync_orders()
            except Exception as exc:
                if cookie is not None and temporary(exc):
                    await self.pause("新登录信息未验证，请检查网络后重新提交")
                else:
                    await self.read_error(
                        exc,
                        "登录失效、未登录或平台拦截，请核对账号"
                        if isinstance(exc, Offline)
                        else "心跳未确认，请检查网络并重新检测",
                    )
                return
            if refresh:
                async with self.db.write() as s:
                    if await self.connection.reset(s):
                        await self.note(
                            s,
                            "连接已恢复 · "
                            + (
                                "只读监听，请核对平台订单"
                                if self.web and not self.web.since
                                else "登录态已复核"
                            ),
                        )
            self.online = True
            if self.web:
                self.reason = "直连 · 自动发货" if self.web.since else "直连 · 只读监听"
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
            if enabled and (
                not self.dispatch_ready()
                or (self.store and (not self.store.active() or self.store.in_maintenance()))
            ):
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
            except Exception as exc:
                await self.read_error(exc, "私信注册或订单复核未通过，请检查登录状态")
                return False
            if self.online:
                self.reason = "直连 · 自动发货" if enabled else "直连 · 只读监听"
            return True

    async def freeze_window(self, coverage):
        await self.web.toggle(False)
        self.reason = "直连 · 只读监听"
        async with self.db.write() as s:
            (await s.get(SyncState, 1)).coverage = coverage
            reason = (
                "订单窗口未衔接"
                if coverage == "gap"
                else "上一次同步时间缺失、过久或时钟异常"
            )
            record(s, "sync." + coverage)
            await self.note(s, reason + " · 已转只读，请核对积压订单后再开启")

    async def sync_orders(self):
        """One snapshot, one atomic local commit for orders and poll progress."""
        async with self.db.session() as s:
            previous = await s.get(SyncState, 1)
            anchors = set(json.loads(previous.anchors))
            last_ok = previous.last_ok
        web = self.web
        rows = await asyncio.wait_for(
            web.scan(pages=10, anchors=anchors) if web.since else web.scan(), 45
        )
        await web.persist()
        now = time.time()
        coverage = (
            continuity(last_ok, anchors, rows, web.more, now)
            if web.since
            else "readonly"
        )
        if coverage in {"stale", "gap"}:
            await self.freeze_window(coverage)
        async with self.db.write() as s:
            progress = await s.get(SyncState, 1)
            if coverage != "readonly" or progress.coverage not in {"stale", "gap"}:
                progress.coverage = coverage
            await compare(s, rows, web.seller, web.since)
            if coverage == "ok" and self.dispatch_ready() and not web.stopping.is_set():
                for evt in web.events(rows, include_unmapped=True):
                    await self.ingest(s, evt)
            progress.last_ok = now
            progress.anchors = json.dumps(list(rows)[:5])
            await s.flush()
            known = set(
                await s.scalars(
                    select(OrderLog.order_id).where(OrderLog.order_id.in_(list(rows)))
                )
            )
            snapshot = {
                "at": now,
                "more": web.more,
                "orders": web.untracked(rows, known),
            }
        web.untracked_snapshot = snapshot

    async def poll(self):
        if not self.dispatch_ready():
            return
        if self.web:
            async with self.control:
                if not self.online:
                    return
                try:
                    await self.sync_orders()
                except Exception as exc:
                    await self.read_error(exc, "订单查询或入队异常，请核对平台记录")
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
        except Exception as exc:
            async with self.control:
                if version == self.generation:
                    await self.read_error(exc, "监听失败，请检查网关和事件格式")
            return
        async with self.control:
            if version != self.generation or not self.online:
                return
            async with self.db.write() as s:
                for evt in batch.events:
                    await self.ingest(s, evt)
                if batch.cursor != cursor:
                    (await s.get(Account, 1)).cursor = self.db.seal(batch.cursor)
                (await s.get(SyncState, 1)).last_ok = time.time()

    async def submit(self, evt: Event):
        async with self.db.write() as s:
            return await self.ingest(s, evt)

    async def ingest(self, s, evt):
        key = evt.order_id if evt.kind == "paid" else "reply:" + evt.message_id
        old = await s.get(OrderLog, key)
        if not old and await s.get(RecoveryBlock, ("order", key)):
            return "duplicate"
        if old:
            changed = (old.item_id, old.buyer_id, old.sku_id, old.quantity) != (
                evt.item_id,
                evt.buyer_id,
                evt.sku_id,
                evt.quantity,
            )
            if old.fee_raw != evt.paid_amount:
                try:
                    changed = changed or cents(old.fee_raw, old.fee_unit) != cents(
                        evt.paid_amount, old.fee_unit
                    )
                except ValueError:
                    changed = True
            if changed:
                if old.status in {"queued", "unmapped", "empty"}:
                    old.status = "held"
                # Do not turn repeated polls into a stream of identical alerts.
                if not await s.scalar(
                    select(History.id)
                    .where(History.order_id == key, History.action == "conflict")
                    .limit(1)
                ):
                    record(s, "conflict", order=key, item=old.item_id)
                    await self.note(
                        s, "重复事件的商品、数量、金额或买家不一致，已拦截，请核对"
                    )
                return "conflict"
            return "duplicate"
        account = await s.get(Account, 1)
        state = "queued"
        product = None
        paid = None
        if evt.kind == "paid":
            product = await s.get(ProductRule, (evt.item_id, evt.sku_id))
            deferred = None
            if self.web:
                # Keep first observations across restarts and restore. A later
                # product edit must never silently release a previously excluded order.
                deferred = await s.get(RecoveryBlock, ("sku_review", key))
                if not product and evt.sku_id:
                    if not deferred:
                        s.add(RecoveryBlock(kind="sku_review", value=key))
                        record(s, "sku.review", order=key, item=evt.item_id)
                        await self.note(
                            s,
                            f"商品 {evt.item_id} / {evt.sku_id} 无规则，请人工核对，新增规则不会自动补发",
                        )
                    return "excluded"
            problem = terms_error(
                product, evt.quantity, evt.paid_amount, real=not self.db.config.mock
            )
            if product and product.enabled:
                mode, body = product.mode, product.template
                if evt.paid_amount:
                    try:
                        paid = cents(evt.paid_amount, product.fee_unit)
                    except ValueError:
                        problem = "amount"
                if deferred:
                    state = "held"
                    record(s, "sku.review", order=key, item=evt.item_id)
                    await self.note(
                        s,
                        f"商品 {evt.item_id} / {evt.sku_id} 首次收单时没有对应规则，请人工核实",
                    )
                if problem:
                    state = "held"
                    record(s, "terms." + problem, order=key, item=evt.item_id)
            else:
                state, mode, body = ("held" if deferred else "unmapped"), "unmapped", ""
            if problem:
                await self.note(s, f"新付款 · 商品 {evt.item_id} {REASONS[problem]}，请核对")
            elif not deferred:
                await self.note(s, f"收到付款 · 商品 {evt.item_id} × {evt.quantity}")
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
        if evt.kind == "paid" and product and product.enabled:
            cost = await s.get(ProductCost, (evt.item_id, evt.sku_id))
            s.add(SaleFact(order_id=key, unit_cost=cost.cents if cost else None))
        delay = random.uniform(account.delay_min, account.delay_max)
        s.add(
            OrderLog(
                order_id=key,
                item_id=evt.item_id,
                buyer_id=evt.buyer_id,
                sku_id=evt.sku_id,
                quantity=evt.quantity,
                fee_raw=evt.paid_amount,
                paid_cents=paid,
                unit_cents=product.unit_cents if product else None,
                fee_unit=product.fee_unit if product else "yuan",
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
                select(func.count())
                .select_from(CardKey)
                .where(
                    CardKey.item_id == OrderLog.item_id,
                    CardKey.sku_id == OrderLog.sku_id,
                    CardKey.status == "unused",
                    CardKey.quarantine == 0,
                )
                .correlate(OrderLog)
                .scalar_subquery()
                >= OrderLog.quantity,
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
            and product.unit_cents == job.unit_cents
            and product.fee_unit == job.fee_unit
            and not terms_error(
                product, job.quantity, job.fee_raw, real=not db.config.mock
            )
            and (
                job.unit_cents is None
                or job.paid_cents == job.quantity * job.unit_cents
            )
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
            if await s.get(ServiceCase, job.order_id):
                job.status = "held"
                record(s, "preflight.failed", order=job.order_id, item=job.item_id)
                await self.note(s, "此单存在售后记录，已暂停发货，请人工核实")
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
                product = await s.get(ProductRule, (job.item_id, job.sku_id))
                if not self.rule_matches(self.db, product, job):
                    job.status = "held"
                    record(s, "rule.changed", order=job.order_id, item=job.item_id)
                    await self.note(s, f"商品 {job.item_id} 规则已变更，停止发货")
                    return
            if (
                not self.web
                and job.mode != "reply"
                and (
                    not self.db.config.mock
                    or job.quantity > 1
                    or job.sku_id
                    or job.unit_cents is not None
                )
            ):
                rule = await s.get(ProductRule, (job.item_id, job.sku_id))
                if not self.rule_matches(self.db, rule, job):
                    job.status = "held"
                    record(s, "rule.changed", order=job.order_id, item=job.item_id)
                    await self.note(s, f"商品 {job.item_id} 规则已变更，停止发货")
                    return
            body = (
                self.db.open(job.body)
                .replace("{qty}", str(job.quantity))
                .replace("{sku}", job.sku_id)
            )
            if job.mode == "card":
                bound = list(
                    await s.scalars(
                        select(CardKey)
                        .where(CardKey.order_id == job.order_id)
                        .order_by(CardKey.slot)
                    )
                )
                if bound:
                    if len(bound) != job.quantity or any(
                        (c.slot, c.item_id, c.sku_id, c.buyer_id, c.status)
                        != (i, job.item_id, job.sku_id, job.buyer_id, "used")
                        for i, c in enumerate(bound, 1)
                    ):
                        job.status = "held"
                        await self.note(s, f"商品 {job.item_id} 原卡密绑定不完整，停止发货")
                        return
                else:
                    bound = list(
                        await s.scalars(
                            select(CardKey)
                            .where(
                                CardKey.item_id == job.item_id,
                                CardKey.sku_id == job.sku_id,
                                CardKey.status == "unused",
                                CardKey.quarantine == 0,
                            )
                            .order_by(CardKey.id)
                            .limit(job.quantity)
                        )
                    )
                    rule = await s.get(ProductRule, (job.item_id, job.sku_id))
                    if len(bound) < job.quantity:
                        job.status = "empty"
                        await self.note(
                            s,
                            f"商品 {job.item_id} 需 {job.quantity} 张，库存不足，未扣卡",
                        )
                        rule.low = True
                        return
                payload = body.replace(
                    "{card}", "\n".join(self.db.open(c.secret) for c in bound)
                )
                if len(payload) > 4000:
                    job.status = "held"
                    record(s, "terms.length", order=job.order_id, item=job.item_id)
                    await self.note(s, f"商品 {job.item_id} 交付内容过长，已停止")
                    return
                body = payload
                if bound[0].status == "unused":
                    for i, card in enumerate(bound, 1):
                        (
                            card.status,
                            card.order_id,
                            card.buyer_id,
                            card.used_at,
                            card.slot,
                        ) = "used", job.order_id, job.buyer_id, now, i
                    record(
                        s,
                        "card.bound",
                        order=job.order_id,
                        item=job.item_id,
                        count=len(bound),
                    )
                    await s.flush()
                    left = await stock(s, job.item_id, job.sku_id)
                    if left < rule.threshold and not rule.low:
                        rule.low = True
                        label = job.item_id + (" / " + job.sku_id if job.sku_id else "")
                        await self.note(
                            s,
                            f"库存不足 · 商品 {label} 剩 {left} 张，阈值 {rule.threshold}",
                        )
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
                last_ok = (await s.get(SyncState, 1)).last_ok
                matches = self.rule_matches(
                    self.db, await s.get(ProductRule, (job.item_id, job.sku_id)), job
                )
        if not job:
            return
        if not fresh(last_ok, time.time()):
            await self.freeze_window("stale")
            return
        if not matches:
            await self.hold_before_send(job, "rule.changed")
            return
        try:
            await asyncio.wait_for(self.web.verify(job), 30)
        except Hold:
            async with self.db.write() as s:
                row = await s.get(OrderLog, job.order_id)
                if row.status in {"queued", "empty"}:
                    row.status = "held"
                    record(s, "order.mismatch", order=row.order_id, item=row.item_id)
                    await self.note(s, f"商品 {job.item_id} 订单复核不通过，未分配卡密")
            return
        except Exception as exc:
            await self.read_error(exc, "发货前读取订单失败，已停止取码")
            return
        return job

    async def hold_before_send(self, job, reason="preflight.failed"):
        async with self.db.write() as s:
            row = await s.get(OrderLog, job.order_id)
            if row and row.status in {"queued", "empty"}:
                row.status = "held"
                record(s, reason, order=row.order_id, item=row.item_id)
                await self.note(s, f"商品 {row.item_id} 规则、会话或订单核验未通过，未发货")

    async def recover_receipt(self):
        # Both locks are held. No send can still be running. Only repair local
        # evidence, even if the original transaction committed before raising.
        async with self.db.write() as s:
            account = await s.get(Account, 1)
            await self.db.recover_dispatch(s, account, disarm=True)
            record(s, "dispatch.receipt_recovered")
        self._receipt_pending = False
        if self.web:
            self.reason = "回执写入中断，已转只读，请核对订单"

    async def step(self):
        async with self.dispatch, self.control:
            if self._receipt_pending:
                await self.recover_receipt()
                return
            if (
                not self.online
                or (self.store and (not self.store.active() or self.store.in_maintenance()))
            ):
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
                    if await stock(s, job.item_id, job.sku_id) < job.quantity:
                        row = await s.get(OrderLog, job.order_id)
                        if row.status in {"queued", "empty"}:
                            row.status = "empty"
                            label = job.item_id + (
                                " / " + job.sku_id if job.sku_id else ""
                            )
                            await self.note(
                                s,
                                f"商品 {label} 需 {job.quantity} 张，库存不足，补货后自动继续",
                            )
                        return
            if self.web.stopping.is_set():
                return
            try:
                async with self.web.prepare(job):
                    async with self.db.session() as s:
                        last_ok = (await s.get(SyncState, 1)).last_ok
                    if not fresh(last_ok, time.time()):
                        await self.freeze_window("stale")
                        return
                    claimed = await self.claim(job.order_id)
                    if claimed:
                        return await self.finish(claimed, self.generation)
            except Hold:
                await self.hold_before_send(job)
            except Exception as exc:
                if temporary(exc):
                    await self.interrupted(needs_im=True)
                else:
                    await self.hold_before_send(job)
                    await self.read_error(exc, "发货检查异常，请核对订单和连接")

    async def reconcile(self, order_id=None):
        """This entry point never ingests a sale, sends an IM or calls consign."""
        async with self.control:
            if not self.web or not self.online:
                return "offline"
            if order_id:
                async with self.db.session() as s:
                    job = await s.get(OrderLog, order_id)
                    if not job or job.status != "im_only":
                        return "ineligible"
            else:
                if self.manual_scan > time.monotonic():
                    return "cooldown"
                self.manual_scan = time.monotonic() + 30
            try:
                targets = {order_id} if order_id else None
                rows = await asyncio.wait_for(
                    self.web.scan(pages=10, anchors=targets), 45
                )
                await self.web.persist()
            except Exception as exc:
                await self.read_error(exc, "平台订单复查未完成")
                return "offline"
            async with self.db.write() as s:
                if order_id:
                    current = await s.get(OrderLog, order_id)
                    if not current or current.status != "im_only":
                        return "ineligible"
                result = await compare(
                    s, rows, self.web.seller, self.web.since, manual=True, only=order_id
                )
                if not order_id:
                    known = set(
                        await s.scalars(
                            select(OrderLog.order_id).where(
                                OrderLog.order_id.in_(list(rows))
                            )
                        )
                    )
                    result["untracked"] = self.web.untracked(rows, known)
            if order_id:
                return "sent" if result["resolved"] else "im_only"
            return {**result, "scanned": len(rows), "more": self.web.more}

    async def finish(self, claimed, version):
        try:
            return await self._finish(claimed, version)
        except Exception as exc:
            # Even persisting an error (pause/notice) can fail after sending.
            # Never retry the platform write. The next step retries recovery
            # before considering another order, even if the store is offline.
            self._receipt_pending = True
            if self.web:
                self.web.stopping.set()
                self.web.since = 0
                self.web.baseline = set()
            self.logger.error("receipt recovery required: %s", type(exc).__name__)
            try:
                await self.recover_receipt()
            except Exception as retry:
                self.logger.error("receipt recovery deferred: %s", type(retry).__name__)
            return False

    async def _finish(self, claimed, version):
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
                if temporary(exc):
                    await self.interrupted(after_write=True)
                else:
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
                        await self.note(
                            s,
                            f"商品 {job.item_id} 私信已受理，平台发货待核对，禁止重发",
                        )
                    elif state == "queued":
                        current.due = time.time() + 2**job.attempts
                    else:
                        await self.note(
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
        if self.store:
            level = classify_cloud_notice(n.message)
            tag = "恢复" if level == "恢复" else "重要" if level == "重要" else "紧急"
            marker = f"【Harvey {self.store.slot} · {tag}】"
            ok = await notify(channel, endpoint, chat_id, marker + cloud_summary(n.message), cloud=True)
        else:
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
