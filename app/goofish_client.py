"""Single-seller Cookie adapter. Live reads and writes are isolated from the gateway."""

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager

from sqlalchemy import update

from .aftercare import before_hold
from .database import Account, OrderLog, SyncState, WebBinding, record
from .diagnostics import policies, reason_for, report
from .goofish_transport import (
    CONSIGN,
    IM_APP,
    IM_TOKEN,
    LOGIN,
    NUMERIC,
    SOLD,
    Chat,
    MTop,
    WebError,
    cookie_fields,
    socket,
)
from .sold_orders import (
    KNOWN_STATES,
    PageOverlap,
    created,
    needs_tail_check,
    read_page,
    same_record,
    status_code,
)
from .sold_orders import eligible as eligible
from .sold_orders import shipped as shipped
from .terms import same_terms, sku
from .xianyu_client import Batch, Event, Temporary, XianyuClient


class Hold(Exception):
    """Order is no longer verifiably deliverable."""


class GoofishClient(XianyuClient):
    """Caller serializes all client operations including Cookie replacement."""

    def __init__(self, db, transport=None, connect=socket):
        self.db = db
        self.store = None
        self.api = MTop(transport)
        self.connect = connect
        self.seller = self.device = ""
        self.since = 0
        self.last_scan = None
        self.im_checked = None
        self.preview = []
        self.policies = {}
        self.diagnostic = None
        self.im_stage = "尚未检测"
        self.baseline = set()
        self.stopping = asyncio.Event()
        self.prepared = None
        self.scanned = self.pending = self.excluded = 0
        self.more = False
        # Publish only a masked, committed sync result. Lookups during a chat
        # and diagnostics must never replace it with partial evidence.
        self.untracked_snapshot = None

    @property
    def summary(self):
        snapshot = self.diagnostic or {}
        return {
            "seller": "••••" + self.seller[-4:] if self.seller else "",
            "enabled": bool(self.since),
            "since": self.since,
            "last_scan": self.last_scan,
            "im_checked": self.im_checked,
            "scanned": self.scanned,
            "waiting": self.pending,
            "excluded": self.excluded,
            "review_count": snapshot.get("review_count", 0),
            "zero_verified": snapshot.get("zero_verified", False),
            "more": self.more,
            "recent": self.preview,
            "untracked_snapshot": self.untracked_snapshot,
        }

    async def persist(self):
        async with self.db.write() as s:
            a = await s.get(Account, 1)
            if self.api.cookie != self.db.open(a.cookie):
                a.cookie = self.db.seal(self.api.cookie)
            if not await s.get(WebBinding, 1):
                s.add(WebBinding(id=1, seller=self.seller, device=self.device, since=0))

    async def heartbeat(self, cookie):
        values = cookie_fields(cookie)
        if self.store and (
            not self.store.active() or self.store.seller != values["unb"]
        ):
            raise WebError("该账号未获本席位授权")
        async with self.db.session() as s:
            pin = await s.get(WebBinding, 1)
        if pin and pin.seller != values["unb"]:
            raise WebError("卖家与已绑定账号不同，拒绝换号")
        self.api.values = values
        profile = await self.api.post(LOGIN, {})
        uid = str(profile.get("userId", ""))
        if uid != values["unb"]:
            raise WebError("无法确认网页登录账号与卖家一致")
        self.seller = uid
        self.device = pin.device if pin else f"{uuid.uuid4()}-{uid}"
        self.since = pin.since if pin else 0
        self.baseline = set(json.loads(pin.baseline)) if pin else set()
        if not self.last_scan and not self.since:
            await self.scan()
        await self.persist()

    async def check_im(self):
        async with self.chat():
            pass

    async def toggle(self, enabled):
        if enabled:
            if self.since:
                return
            await self.check_im()
            sample = await self.scan()
            baseline = set(sample)
            await self.persist()
        else:
            baseline = set()
        since = time.time() if enabled else 0
        async with self.db.write() as s:
            pin = await s.get(WebBinding, 1)
            if pin:
                pin.since = since
                pin.baseline = json.dumps(sorted(baseline))
                record(s, "web.enabled" if enabled else "web.stopped")
            if enabled:
                checkpoint = await s.get(SyncState, 1)
                checkpoint.last_ok = since
                checkpoint.anchors = json.dumps(list(sample)[:5])
                checkpoint.coverage = "ok"
            if not enabled:
                await s.execute(
                    update(OrderLog)
                    .where(OrderLog.status.in_(["queued", "empty", "unmapped"]))
                    .values(status="held")
                )
        self.since = since
        self.baseline = baseline

    async def sold_page(self, page, *, size=10):
        return await self.api.post(
            SOLD,
            {
                "pageNumber": page,
                "orderStatus": "ALL",
                "offsetRow": (page - 1) * size,
                "rowsPerPage": size,
            },
        )

    async def pages(self, limit, anchors):
        rows = {}
        zero_verified = False
        total_seen = None
        for page in range(1, limit + 1):
            res = await self.sold_page(page)
            try:
                if page == 1 and needs_tail_check(res):
                    # The adjacent offset must follow the actual last item.
                    # A fixed offset of ten can skip orders on a short first page.
                    tail = await self.sold_page(2, size=len(res["items"]))
                    batch, more = read_page(res, page, second_page=tail)
                    zero_verified = True
                else:
                    batch, more = read_page(res, page)
                if more and len(batch) != 10:
                    raise WebError("非末页不足十笔，不能按固定步长翻页")
                if "totalCount" in res and not zero_verified:
                    count = int(str(res["totalCount"]).strip())
                    if total_seen is not None and total_seen != count:
                        raise WebError("翻页期间已售订单总数发生变化")
                    total_seen = count
                if (
                    total_seen is not None
                    and not more
                    and len(rows) + len(batch) != total_seen
                ):
                    raise WebError("已售订单实收数量与平台总数不符")
            except WebError as exc:
                bad = res.get("items") if isinstance(res, dict) else []
                self.diagnostic = report(
                    bad[:10] if isinstance(bad, list) else [],
                    self.policies,
                    seller=self.seller,
                    failure=str(exc),
                )
                raise
            for key, row in batch.items():
                if key in rows:
                    if rows[key] != row:
                        raise WebError("订单跨页信息冲突，已停止")
                    # New sales can move an identical row over a page boundary.
                    raise PageOverlap()
                rows[key] = row
            if not more or (
                page >= 3 and anchors is not None and not anchors.isdisjoint(rows)
            ):
                break
        return rows, more, zero_verified

    async def scan(self, *, pages=3, anchors=None):
        self.policies = await policies(self.db)
        self.diagnostic = None
        try:
            rows, more, zero_verified = await self.pages(pages, anchors)
        except PageOverlap:
            # Never combine two different snapshots or ingest a partial page.
            try:
                rows, more, zero_verified = await self.pages(pages, anchors)
            except PageOverlap:
                raise Temporary() from None
        self.diagnostic = report(
            list(rows.values()),
            self.policies,
            seller=self.seller,
            since=self.since,
            baseline=self.baseline,
            zero_verified=zero_verified,
        )
        self.preview = [
            {
                "tail": key[-4:],
                "item_id": str(r["auctionId"])
                if NUMERIC.fullmatch(str(r.get("auctionId", "")))
                else "—",
                "state": status_code(r),
                "needs_review": status_code(r) not in KNOWN_STATES,
                "created": created(r),
                "excluded": "开启前已有订单"
                if key in self.baseline and status_code(r) in KNOWN_STATES
                else self.reason_for(r),
            }
            for key, r in list(rows.items())[:5]
        ]
        self.last_scan = time.time()
        self.scanned = len(rows)
        self.more = more
        self.pending = sum(str(r.get("orderStatus")) == "2" for r in rows.values())
        self.excluded = self.pending - sum(
            k not in self.baseline and not self.reason_for(r) for k, r in rows.items()
        )
        return rows

    def untracked(self, rows, known):
        report = []
        for key, r in rows.items():
            if key in known or str(r["orderStatus"]) != "2":
                continue
            item = str(r.get("auctionId", ""))
            report.append(
                {
                    "tail": key[-4:] if len(key) > 4 else "—",
                    "sku_id": sku(r) or "",
                    "item_id": item if NUMERIC.fullmatch(item) else "—",
                    "reason": "开启前已有订单"
                    if key in self.baseline
                    else (
                        self.reason_for(r)
                        or (
                            "等待轮询，请先核对" if self.since else "只读监听期间未入队"
                        )
                    ),
                }
            )
        return report

    def reason_for(self, row):
        return reason_for(row, self.policies, self.seller, self.since)

    def events(self, rows, *, include_unmapped=False):
        events = []
        for key, row in rows.items():
            if (
                not self.since
                or key in self.baseline
                or not eligible(row, self.seller, self.since, detailed=True)
            ):
                continue
            variant = sku(row)
            item = str(row["auctionId"])
            if (
                not include_unmapped
                and variant
                and (item, variant) not in self.policies
            ):
                continue
            events.append(
                Event(
                    kind="paid",
                    order_id=key,
                    item_id=item,
                    buyer_id=str(row["buyerId"]),
                    sku_id=variant,
                    quantity=int(row["buyAmount"]),
                    paid_amount=str(row["totalFee"]),
                )
            )
        return events

    async def poll(self, cookie, cursor):
        rows = await self.scan()
        await self.persist()
        return Batch(cursor="", events=self.events(rows))

    async def lookup(self, key):
        rows = await self.scan()
        if key not in rows and self.more:
            rows = await self.scan(pages=10, anchors={key})
        return rows.get(key)

    async def verify(self, job):
        key, item, buyer = job.order_id, job.item_id, job.buyer_id
        if self.stopping.is_set() or not self.since or key in self.baseline:
            raise Hold()
        row = await self.lookup(key)
        if (
            self.stopping.is_set()
            or not row
            or not same_record(row, self.seller, key, item, buyer)
            or not eligible(row, self.seller, self.since, detailed=True)
            or not same_terms(row, job)
        ):
            await before_hold(self.db, key, row, self.seller)
            raise Hold()

    @asynccontextmanager
    async def chat(self):
        self.im_stage = "私信授权未完成"
        response = await self.api.post(
            IM_TOKEN, {"appKey": IM_APP, "deviceId": self.device}
        )
        await self.persist()
        token = response.get("accessToken")
        if not isinstance(token, str) or not token:
            raise WebError("私信授权未确认")
        self.im_stage = "连接或注册未完成"
        async with self.connect() as ws:
            chat = Chat(ws)
            await chat.register(token, self.device)
            self.im_checked = time.time()
            self.im_stage = "注册通过"
            yield chat

    @asynccontextmanager
    async def prepare(self, job):
        # Single dispatch lock held by the worker. No inventory is claimed until
        # both the chat participants and a fresh seller order read agree.
        async with self.chat() as chat:
            self.im_stage = "会话核对未完成"
            cid = await chat.conversation(
                self.seller, job.buyer_id, job.item_id, job.order_id
            )
            self.im_stage = "会话通过"
            await asyncio.wait_for(self.verify(job), 30)
            await self.persist()
            self.prepared = (job.order_id, job.item_id, job.buyer_id, chat, cid)
            try:
                yield
            finally:
                self.prepared = None

    async def send(self, cookie, key, item_id, buyer_id, body):
        prepared, self.prepared = self.prepared, None
        if (
            self.stopping.is_set()
            or not self.since
            or not body
            or not prepared
            or prepared[:3] != (key, item_id, buyer_id)
        ):
            raise Hold()
        chat, cid = prepared[3:]
        self.im_stage = "消息回执未确认"
        if self.store and (not self.store.active() or self.seller != self.store.seller):
            raise Hold()
        await chat.deliver(cid, self.seller, buyer_id, body)
        self.im_stage = "消息回执通过"
        async with self.db.write() as s:
            job = await s.get(OrderLog, key)
            if not job or job.status != "sending":
                raise Hold()
            job.status = "im_ack"
        await self.verify(job)
        # The secret belongs only in the buyer's IM, never in a public proof field.
        if self.store and (not self.store.active() or self.stopping.is_set()):
            raise Hold()
        await self.api.post(
            CONSIGN,
            {"orderId": key, "newUnconsign": True, "picList": [], "tradeText": ""},
        )
        # Only read again to accommodate delayed status propagation. Never repeat CONSIGN.
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            updated = await self.lookup(key)
            if not updated or str(updated.get("orderStatus")) != "2":
                break
            if not eligible(
                updated, self.seller, self.since, detailed=True
            ) or not same_terms(updated, job):
                break
        await self.persist()
        if not shipped(updated, self.seller, key, item_id, buyer_id) or not same_terms(
            updated, job
        ):
            await before_hold(self.db, key, updated, self.seller)
            raise Hold()

    async def close(self):
        await self.api.http.aclose()
