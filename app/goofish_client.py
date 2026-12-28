"""Single-seller Cookie adapter. Live reads and writes are isolated from the gateway."""

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import update

from .database import Account, OrderLog, WebBinding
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
from .xianyu_client import Batch, Event, XianyuClient


class Hold(Exception):
    """Order is no longer verifiably deliverable."""


def created(row):
    raw = str(row.get("createTime", ""))
    if raw.isdigit() and len(raw) in (10, 13):
        return int(raw) / (1000 if len(raw) == 13 else 1)
    try:
        return (
            datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
            .replace(tzinfo=timezone(timedelta(hours=8)))
            .timestamp()
        )
    except ValueError:
        return 0


def same_record(row, seller, key, item, buyer):
    return (
        str(row.get("bizOrderId")) == key
        and str(row.get("auctionId")) == item
        and str(row.get("buyerId")) == buyer
        and seller != buyer
        and str(row.get("sellerId", seller)) == seller
    )


def eligible(row, seller, since):
    if str(row.get("orderStatus")) != "2" or str(row.get("buyAmount")) != "1":
        return False
    if not any(
        k in row for k in ("fastRefund", "inRefund", "refundStatus", "isRefund")
    ):
        return False
    for key in ("fastRefund", "inRefund", "refundStatus", "isRefund"):
        if key in row and str(row[key]).lower() not in ("0", "false"):
            return False
    label = str(row.get("orderStatusMsg") or "")
    if not any(
        word in label
        for word in (
            "待发货",
            "待卖家发货",
            "已付款",
            "已支付",
            "等你发货",
            "待你发货",
            "等待发货",
            "等待您发货",
            "等你寄出",
            "待寄出",
            "买家已付",
        )
    ):
        return False
    if any(
        word in label
        for word in (
            "退款",
            "售后",
            "关闭",
            "取消",
            "已发货",
            "未付款",
            "待付款",
            "维权",
            "交易成功",
        )
    ):
        return False
    if not since < created(row) <= time.time() + 60:
        return False
    try:
        price = Decimal(str(row.get("totalFee", "")))
        if not price.is_finite() or price <= 0:
            return False
    except InvalidOperation:
        return False
    ids = [str(row.get(k, "")) for k in ("bizOrderId", "auctionId", "buyerId")]
    return all(NUMERIC.fullmatch(v) for v in ids) and same_record(row, seller, *ids)


class GoofishClient(XianyuClient):
    """Caller serializes all client operations including Cookie replacement."""

    def __init__(self, db, transport=None, connect=socket):
        self.db = db
        self.api = MTop(transport)
        self.connect = connect
        self.seller = self.device = ""
        self.since = 0
        self.last_scan = None
        self.im_checked = None
        self.preview = []
        self.baseline = set()
        self.scanned = self.pending = self.excluded = 0
        self.more = False

    @property
    def summary(self):
        return {
            "seller": "••••" + self.seller[-4:] if self.seller else "",
            "enabled": bool(self.since),
            "since": self.since,
            "last_scan": self.last_scan,
            "im_checked": self.im_checked,
            "scanned": self.scanned,
            "waiting": self.pending,
            "excluded": self.excluded,
            "more": self.more,
            "recent": self.preview,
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
        if not self.last_scan:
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
            baseline = set(await self.scan())
            await self.persist()
        else:
            baseline = set()
        since = time.time() if enabled else 0
        async with self.db.write() as s:
            pin = await s.get(WebBinding, 1)
            if pin:
                pin.since = since
                pin.baseline = json.dumps(sorted(baseline))
            if not enabled:
                await s.execute(
                    update(OrderLog)
                    .where(OrderLog.status.in_(["queued", "empty", "unmapped"]))
                    .values(status="held")
                )
        self.since = since
        self.baseline = baseline

    async def scan(self):
        rows = {}
        more = False
        for page in range(1, 4):
            res = await self.api.post(
                SOLD,
                {
                    "pageNumber": page,
                    "orderStatus": "ALL",
                    "offsetRow": (page - 1) * 10,
                    "rowsPerPage": 10,
                },
            )
            items = res.get("items")
            flag = str(res.get("nextPage", "")).lower()
            if str(res.get("totalCount")) == "0" and not items and not flag:
                flag = "false"
            if items is None and (
                str(res.get("totalCount")) == "0" or flag in ("false", "0")
            ):
                items = []
            if (
                not isinstance(items, list)
                or len(items) > 10
                or flag not in ("0", "false", "1", "true")
                or (not items and flag in ("1", "true"))
            ):
                raise WebError("已售订单分页结构异常，请核对网页端")
            for row in items:
                if not isinstance(row, dict) or not NUMERIC.fullmatch(
                    str(row.get("bizOrderId", ""))
                ):
                    raise WebError("订单格式无法识别")
                key = str(row["bizOrderId"])
                if key in rows and rows[key] != row:
                    raise WebError("订单分页期间状态变化，请重新检测")
                if str(row.get("orderStatus")) not in set("12345678"):
                    raise WebError("发现无法识别的订单状态")
                rows[key] = row
            more = flag in ("1", "true")
            if not more or (
                self.since and items and 0 < created(items[-1]) <= self.since
            ):
                break
        self.preview = [
            {
                "tail": key[-4:],
                "item_id": str(r["auctionId"])
                if NUMERIC.fullmatch(str(r.get("auctionId", "")))
                else "—",
                "state": str(r["orderStatus"]),
                "created": created(r),
            }
            for key, r in list(rows.items())[:5]
        ]
        self.last_scan = time.time()
        self.scanned = len(rows)
        self.more = more
        self.pending = sum(str(r.get("orderStatus")) == "2" for r in rows.values())
        self.excluded = self.pending - sum(
            k not in self.baseline and eligible(r, self.seller, self.since)
            for k, r in rows.items()
        )
        return rows

    async def poll(self, cookie, cursor):
        rows = await self.scan()
        await self.persist()
        events = []
        if self.since:
            for key, row in rows.items():
                if key not in self.baseline and eligible(row, self.seller, self.since):
                    events.append(
                        Event(
                            kind="paid",
                            order_id=key,
                            item_id=str(row["auctionId"]),
                            buyer_id=str(row["buyerId"]),
                        )
                    )
        return Batch(cursor="", events=events)

    async def verify(self, key, item, buyer):
        if not self.since or key in self.baseline:
            raise Hold()
        rows = await self.scan()
        row = rows.get(key)
        if (
            not row
            or not same_record(row, self.seller, key, item, buyer)
            or not eligible(row, self.seller, self.since)
        ):
            raise Hold()

    @asynccontextmanager
    async def chat(self):
        response = await self.api.post(
            IM_TOKEN, {"appKey": IM_APP, "deviceId": self.device}
        )
        await self.persist()
        token = response.get("accessToken")
        if not isinstance(token, str) or not token:
            raise WebError("私信授权未确认")
        async with self.connect() as ws:
            chat = Chat(ws)
            await chat.register(token, self.device)
            self.im_checked = time.time()
            yield chat

    async def send(self, cookie, key, item_id, buyer_id, body):
        if not self.since or not body or not NUMERIC.fullmatch(key):
            raise Hold()
        async with self.chat() as chat:
            cid = await chat.conversation(self.seller, buyer_id, item_id, key)
            # Re-read after connecting. A buyer may have opened a refund while we waited.
            await self.verify(key, item_id, buyer_id)
            await chat.deliver(cid, self.seller, buyer_id, body)
            # Crash after IM must never trigger another plaintext send.
            async with self.db.write() as s:
                job = await s.get(OrderLog, key)
                if not job or job.status != "sending":
                    raise Hold()
                job.status = "im_ack"
        await self.verify(key, item_id, buyer_id)
        # The secret belongs only in the buyer's IM, never in a public proof field.
        await self.api.post(
            CONSIGN,
            {"orderId": key, "newUnconsign": True, "picList": [], "tradeText": ""},
        )
        # Only read again to accommodate delayed status propagation. Never repeat CONSIGN.
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            updated = (await self.scan()).get(key)
            if not updated or str(updated.get("orderStatus")) != "2":
                break
            if not eligible(updated, self.seller, self.since):
                break
        await self.persist()
        if (
            not updated
            or not same_record(updated, self.seller, key, item_id, buyer_id)
            or str(updated.get("orderStatus")) not in ("3", "4")
        ):
            raise Hold()

    async def close(self):
        await self.api.http.aclose()
