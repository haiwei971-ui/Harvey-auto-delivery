"""Replaceable transport. The HTTPS contract below is project-defined."""

from abc import ABC, abstractmethod
from typing import Annotated, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import Config

Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,96}$")]


Sku = Annotated[str, Field(pattern=r"^(?:[A-Za-z0-9_-]{1,64})?$")]


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["paid", "message"]
    item_id: Identifier
    buyer_id: Identifier
    sku_id: Sku = ""
    quantity: int = Field(default=1, ge=1, le=10, strict=True)
    paid_amount: str = Field(
        default="", max_length=20, pattern=r"^(?:[0-9]+(?:\.[0-9]{1,2})?)?$"
    )
    order_id: Identifier | None = None
    message_id: Identifier | None = None
    text: str = Field(default="", max_length=4000)

    @model_validator(mode="after")
    def validate_ids(self) -> Self:
        if self.kind == "paid" and (not self.order_id or self.message_id or self.text):
            raise ValueError("付款事件需要订单号")
        if self.kind == "message" and (
            not self.message_id
            or self.order_id
            or not self.text.strip()
            or self.quantity != 1
            or self.sku_id
            or self.paid_amount
        ):
            raise ValueError("消息事件需要消息号和内容")
        return self


class Batch(BaseModel):
    cursor: str = Field(max_length=1024)
    events: list[Event] = Field(max_length=100)


class Temporary(Exception):
    """Transient transport interruption. Never authorizes repeating a write."""


class Offline(Exception):
    """Stop all new sends until the operator refreshes credentials."""


class NotSent(Exception):
    """Only a definitive, pre-delivery rejection permits an automatic retry."""


class XianyuClient(ABC):
    @abstractmethod
    async def heartbeat(self, cookie: str) -> None:
        """Raise Offline on expiry, risk control or unavailable credentials."""

    @abstractmethod
    async def poll(self, cookie: str, cursor: str) -> Batch:
        """Replayable page of verified payments or inbound buyer messages only."""

    @abstractmethod
    async def send(
        self, cookie: str, key: str, item_id: str, buyer_id: str, body: str
    ) -> None:
        """Return on explicit acknowledgement only. Unknown outcome must raise."""

    async def close(self):
        pass


class MockClient(XianyuClient):
    def __init__(self):
        self.intercepted = False

    async def heartbeat(self, cookie):
        if self.intercepted:
            raise Offline()

    async def poll(self, cookie, cursor):
        return Batch(cursor=cursor, events=[])

    async def send(self, cookie, key, item_id, buyer_id, body):
        await self.heartbeat(cookie)
        if not body:
            raise ValueError("空消息")
        # No network or plaintext message storage. The worker records the receipt.


class GatewayClient(XianyuClient):
    """HTTPS adapter for an operator-controlled authorized bridge, not a platform URL."""

    def __init__(self, config: Config):
        self.url = config.gateway
        self.token = config.gateway_token
        self.http = httpx.AsyncClient(
            timeout=10, follow_redirects=False, trust_env=False
        )

    async def request(self, path, cookie, **payload):
        if not self.url or not self.token or not cookie:
            raise Offline()
        response = await self.http.post(
            self.url + "/" + path,
            headers={"Authorization": "Bearer " + self.token},
            json={"cookie": cookie, **payload},
        )
        if response.status_code in {401, 403, 423, 429}:
            raise Offline()
        if response.status_code in {408, 500, 502, 503, 504}:
            raise Temporary()
        response.raise_for_status()
        data = response.json()
        if data.get("status") in {"expired", "blocked", "risk"}:
            raise Offline()
        return data

    async def heartbeat(self, cookie):
        if (await self.request("heartbeat", cookie)).get("status") != "online":
            raise Offline()

    async def poll(self, cookie, cursor):
        data = await self.request("events", cookie, cursor=cursor)
        if data.get("status") != "ok":
            raise ValueError("未确认的事件页")
        return Batch.model_validate(data)

    async def send(self, cookie, key, item_id, buyer_id, body):
        data = await self.request(
            "send",
            cookie,
            idempotency_key=key,
            item_id=item_id,
            buyer_id=buyer_id,
            body=body,
        )
        if data.get("idempotency_key") != key:
            raise ValueError("回执编号不匹配")
        if data.get("status") == "not_sent":
            raise NotSent()
        if data.get("status") != "sent":
            raise ValueError("回执未确认")

    async def close(self):
        await self.http.aclose()
