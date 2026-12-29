"""Experimental Goofish Web transport. Fixed TLS destinations, no redirects."""

import asyncio
import base64
import hashlib
import json
import re
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from decimal import Decimal
from urllib.parse import unquote

import aiohttp
import httpx

from .recovery import tls_failure
from .xianyu_client import Offline, Temporary

WEB = "https://www.goofish.com"
H5 = "https://h5api.m.goofish.com/h5"
IM = "wss://wss-goofish.dingtalk.com/"
# Public application identifiers, not seller credentials.
APP_ID = "34839810"
IM_APP = "444e9908a51d1cb236a27862abc769c9"
LOGIN = "mtop.taobao.idlemessage.pc.loginuser.get"
SOLD = "mtop.taobao.idle.trade.sold.get"
IM_TOKEN = "mtop.taobao.idlemessage.pc.login.token"
CONSIGN = "mtop.taobao.idle.logistic.consign.dummy"
CLIENT = "Harvey-auto-delivery/1.0"
NUMERIC = re.compile(r"[1-9][0-9]{0,39}")


class WebError(Offline):
    """Only fixed public descriptions may be returned to users."""


def cookie_fields(raw):
    if not raw or not raw.isascii() or not raw.isprintable():
        raise WebError("请提供有效的单行网页 Cookie")
    values = {}
    for part in raw.strip().rstrip(";").split(";"):
        name, sep, value = part.strip().partition("=")
        if (
            not sep
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
            or (name in values and values[name] != value)
        ):
            raise WebError("Cookie 格式或重复字段有误")
        values[name] = value
    if (
        not NUMERIC.fullmatch(values.get("unb", ""))
        or not values.get("_m_h5_tk", "").partition("_")[0]
    ):
        raise WebError("缺少卖家标识或网页会话凭据")
    return values


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def decode(payload):
    def unique(items):
        result = {}
        for k, v in items:
            if k in result:
                raise ValueError("duplicate")
            result[k] = v
        return result

    def invalid(v):
        raise ValueError("invalid number")

    return json.loads(
        payload,
        parse_float=lambda token: token if "e" in token.lower() else Decimal(token),
        parse_constant=invalid,
        object_pairs_hook=unique,
    )


class MTop:
    """Use the logged-in user's session. No password, challenge solving or relogin."""

    def __init__(self, transport=None):
        self.http = httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False, timeout=7
        )
        self.values = {}
        self.trace = deque(maxlen=24)

    @property
    def cookie(self):
        return "; ".join(f"{k}={v}" for k, v in self.values.items())

    async def post(self, api, body):
        stage = {
            LOGIN: "账号校验",
            SOLD: "已售列表",
            IM_TOKEN: "私信授权",
            CONSIGN: "发货确认",
        }.get(api, "其他")
        started = time.monotonic()
        self.status = None
        outcome = "未完成"
        try:
            obj = await self._post(api, body)
            outcome = "业务响应通过"
            return obj
        except WebError as exc:
            outcome = str(exc)
            raise
        except (Temporary, httpx.HTTPError, TimeoutError) as exc:
            # Diagnostics are exportable. Never include exception text or URLs.
            if tls_failure(exc):
                outcome = "TLS 连接或证书校验失败"
            elif isinstance(exc, httpx.ReadTimeout):
                outcome = "读取超时"
            elif isinstance(exc, httpx.ConnectTimeout):
                outcome = "连接超时"
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)):
                outcome = "请求超时"
            else:
                outcome = "网络或上游暂时不可用"
            raise
        finally:
            self.trace.append(
                {
                    "at": time.time(),
                    "stage": stage,
                    "http": self.status,
                    "ms": int((time.monotonic() - started) * 1000),
                    "outcome": outcome,
                }
            )

    async def _post(self, api, body):
        if api not in (LOGIN, SOLD, IM_TOKEN, CONSIGN):
            raise WebError("不支持的操作")
        version = "5.0" if api == SOLD else "1.0"
        origin = "https://h5.m.goofish.com" if api == SOLD else WEB
        referer = origin + ("/im" if api in (LOGIN, IM_TOKEN) else "/")
        data = compact(body)
        for attempt in range(2):
            token = self.values["_m_h5_tk"].split("_", 1)[0]
            stamp = str(int(time.time() * 1000))
            # Standard Web request format. Never retry a platform write.
            signature = hashlib.md5(
                f"{token}&{stamp}&{APP_ID}&{data}".encode(), usedforsecurity=False
            ).hexdigest()
            query = {
                "api": api,
                "v": version,
                "appKey": APP_ID,
                "t": stamp,
                "sign": signature,
                "jsv": "2.7.2",
                "type": "originaljson",
                "dataType": "json",
                "accountSite": "xianyu",
                "sessionOption": "AutoLoginOnly",
                "timeout": "20000",
            }
            if api == SOLD:
                query["valueType"] = "original"
            try:
                async with self.http.stream(
                    "POST",
                    f"{H5}/{api}/{version}/",
                    params=query,
                    data={"data": data},
                    headers={
                        "Cookie": self.cookie,
                        "Origin": origin,
                        "Referer": referer,
                        "Accept": "application/json",
                        "User-Agent": CLIENT,
                    },
                ) as resp:
                    self.status = resp.status_code
                    if resp.status_code in {408, 500, 502, 503, 504}:
                        raise Temporary()
                    if resp.status_code != 200:
                        raise WebError("平台拒绝或网络异常，请在闲鱼客户端核实")
                    payload = bytearray()
                    async for chunk in resp.aiter_bytes(65536):
                        payload.extend(chunk)
                        if len(payload) > 4_194_304:
                            raise WebError("接口响应过大，已暂停")
                    result = decode(payload)
            except (
                httpx.NetworkError,
                httpx.TimeoutException,
                httpx.RemoteProtocolError,
            ):
                raise
            except (
                ValueError,
                httpx.HTTPError,
                UnicodeError,
                RecursionError,
                OverflowError,
            ):
                raise WebError("平台响应未确认，请检查网络和登录状态") from None
            if not isinstance(result, dict) or result.get("api", api) != api:
                raise WebError("平台接口标识不匹配")
            codes = result.get("ret")
            if (
                not isinstance(codes, list)
                or not codes
                or not all(isinstance(c, str) for c in codes)
            ):
                raise WebError("缺少平台业务状态")
            flags = {c.split("::", 1)[0] for c in codes}
            obj = result.get("data")
            if isinstance(obj, dict) and (obj.get("url") or obj.get("needVerify")):
                raise WebError("平台要求验证，请在闲鱼客户端处理后重新检测")
            for change in resp.cookies.jar:
                if (
                    change.name in {"_m_h5_tk", "_m_h5_tk_enc", "_m_h5_c"}
                    and change.value
                ):
                    self.values[change.name] = change.value
            if flags == {"SUCCESS"}:
                if (
                    result.get("api") != api
                    or not isinstance(obj, dict)
                    or obj.get("error")
                    or (
                        "success" in obj
                        and str(obj["success"]).lower() not in ("true", "1")
                    )
                ):
                    raise WebError("平台业务结果未确认")
                return obj
            if (
                api != CONSIGN
                and attempt == 0
                and flags.issubset(
                    {
                        "FAIL_SYS_TOKEN_EXOIRED",
                        "FAIL_SYS_TOKEN_EXPIRED",
                        "FAIL_SYS_TOKEN_EMPTY",
                    }
                )
                and token != self.values["_m_h5_tk"].split("_", 1)[0]
            ):
                continue
            if "PERMISSION_EXCEPTION" in flags:
                raise WebError("当前账号没有该接口权限")
            raise WebError("会话失效、平台限制或业务拒绝，请人工核对")


async def reject_redirect(*args):
    raise WebError("私信端点发生重定向，已中止")


@asynccontextmanager
async def socket():
    # The Web cookie never goes to the IM host. Register with an IM token only.
    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(reject_redirect)
    async with aiohttp.ClientSession(
        trace_configs=[trace],
        trust_env=False,
        cookie_jar=aiohttp.DummyCookieJar(),
        headers={"User-Agent": CLIENT},
    ) as session:
        # Bound connection setup separately from sending and acknowledgement.
        async with asyncio.timeout(12):
            ws = await session.ws_connect(IM, origin=WEB, max_msg_size=2**20)
        try:
            yield ws
        finally:
            try:
                async with asyncio.timeout(5):
                    await ws.close()
            except (TimeoutError, aiohttp.ClientConnectionError):
                pass


class Chat:
    """Short-lived, single-flight IM RPCs. Do not log frames or message bodies."""

    def __init__(self, ws):
        self.ws = ws

    async def call(self, path, body=None, **headers):
        mid = f"{time.time_ns()} 0"
        frame = {"lwp": path, "headers": {"mid": mid, **headers}}
        if body is not None:
            frame["body"] = body
        async with asyncio.timeout(6):
            await self.ws.send_json(frame)
            for _ in range(80):
                msg = await self.ws.receive_json()
                if not isinstance(msg, dict) or not isinstance(
                    msg.get("headers"), dict
                ):
                    continue
                h = msg["headers"]
                if str(msg.get("lwp", "")).startswith("/s/"):
                    if h.get("mid"):
                        await self.ws.send_json(
                            {
                                "code": 200,
                                "headers": {k: h[k] for k in ("mid", "sid") if k in h},
                            }
                        )
                    continue
                if h.get("mid") != mid:
                    continue
                if str(msg.get("code")) != "200" or msg.get("error") or h.get("error"):
                    raise WebError("私信服务未接受请求")
                result = msg.get("body")
                if result is None and path == "/reg":
                    return {}
                if (
                    not isinstance(result, dict)
                    or result.get("error")
                    or (
                        "success" in result
                        and str(result["success"]).lower() not in ("true", "1")
                    )
                ):
                    raise WebError("私信回执异常")
                return result
        raise WebError("缺少对应的私信回执")

    async def register(self, token, device):
        await self.call(
            "/reg",
            **{
                "cache-header": "app-key token ua wv",
                "app-key": IM_APP,
                "token": unquote(token),
                "ua": CLIENT,
                "dt": "j",
                "wv": "im:3,au:3,sy:6",
                "sync": "0,0;0;0;",
                "did": device,
            },
        )

    async def conversation(self, seller, buyer, item, order):
        pair = [x + "@goofish" for x in sorted([seller, buyer], key=int)]
        result = await self.call(
            "/r/SingleChatConversation/create",
            [
                {
                    "pairFirst": pair[0],
                    "pairSecond": pair[1],
                    "bizType": "1",
                    "extension": {"itemId": item, "orderId": order, "source": ""},
                    "ctx": {"appVersion": "1.0", "platform": "web"},
                }
            ],
        )
        chat = result.get("singleChatConversation") or {}
        cid = chat.get("cid")
        ext = chat.get("extension") or {}
        if (
            not isinstance(cid, str)
            or not re.fullmatch(r"[0-9A-Za-z_-]{1,100}@goofish", cid)
            or {chat.get("pairFirst"), chat.get("pairSecond")} != set(pair)
            or str(ext.get("itemId", "")) != item
            or str(ext.get("orderId", "")) != order
        ):
            raise WebError("私信会话与买卖双方或订单不符")
        return cid

    async def deliver(self, cid, seller, buyer, body):
        encoded = base64.b64encode(
            compact({"contentType": 1, "text": {"text": body}}).encode()
        ).decode()
        envelope = {
            "uuid": str(uuid.uuid4()),
            "cid": cid,
            "conversationType": 1,
            "content": {"contentType": 101, "custom": {"type": 1, "data": encoded}},
            "redPointPolicy": 0,
            "extension": {"extJson": "{}"},
            "ctx": {"appVersion": "1.0", "platform": "web"},
            "mtags": {},
            "msgReadStatusSetting": 1,
        }
        result = await self.call(
            "/r/MessageSend/sendByReceiverScope",
            [envelope, {"actualReceivers": [buyer + "@goofish", seller + "@goofish"]}],
        )
        sender = (result.get("extension") or {}).get("senderUserId")
        ident = result.get("messageId")
        if (
            type(ident) not in (int, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(ident))
            or str(ident).lower() in {"0", "null", "none", "false", "undefined"}
            or str(ident).startswith("-")
            or result.get("cid") != cid
            or str(sender).removesuffix("@goofish") != seller
        ):
            raise WebError("私信缺少可核实的消息编号或会话不符")
