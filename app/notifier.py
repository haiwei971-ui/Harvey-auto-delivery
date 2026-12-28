"""Notification transports. Only fixed event summaries are passed here."""

import ipaddress
import json
import re
from typing import Literal

import aiohttp
from aiohttp.resolver import ThreadedResolver
from yarl import URL

Channel = Literal["off", "telegram", "bark", "wecom", "webhook"]


def public_ip(host):
    ip = ipaddress.ip_address(host)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class PublicResolver(ThreadedResolver):
    async def resolve(self, *args, **kwargs):
        records = await super().resolve(*args, **kwargs)
        if not records or not all(public_ip(r["host"]) for r in records):
            raise OSError("仅允许公网通知地址")
        return records


def target(channel, endpoint, chat_id, message):
    if channel == "telegram":
        if not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", endpoint) or not chat_id:
            raise ValueError("请填写 Bot Token 和 Chat ID")
        return URL(f"https://api.telegram.org/bot{endpoint}/sendMessage"), {
            "chat_id": chat_id,
            "text": message,
        }
    if not endpoint or any(ord(c) <= 32 for c in endpoint) or "\\" in endpoint:
        raise ValueError("地址无效")
    url = URL(endpoint)
    if (
        url.scheme != "https"
        or not url.raw_host
        or url.user is not None
        or url.port != 443
        or url.fragment
        or "%" in url.raw_host
    ):
        raise ValueError("仅允许公网 HTTPS 443")
    try:
        ip = ipaddress.ip_address(url.raw_host)
    except ValueError:
        if not re.fullmatch(r"[a-zA-Z0-9.-]+\.[A-Za-z]{2,}", url.raw_host):
            raise ValueError("无效域名") from None
    else:
        if not public_ip(ip):
            raise ValueError("仅允许公网地址")
    if channel == "wecom":
        if (
            url.raw_host != "qyapi.weixin.qq.com"
            or url.path != "/cgi-bin/webhook/send"
            or not url.query.get("key")
        ):
            raise ValueError("企业微信机器人地址无效")
        return url, {"msgtype": "text", "text": {"content": message}}
    if channel == "bark":
        if not url.path.strip("/"):
            raise ValueError("请填写包含设备 Key 的 Bark 地址")
        return url, {"title": "Harvey", "body": message}
    if channel != "webhook":
        raise ValueError("未配置通知渠道")
    return url, {"text": message}


async def notify(channel, endpoint, chat_id, message):
    if channel == "off":
        return False
    try:
        url, payload = target(channel, endpoint, chat_id, message)
        connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
        async with aiohttp.ClientSession(
            connector=connector, trust_env=False, timeout=aiohttp.ClientTimeout(total=8)
        ) as client:
            async with client.post(
                url, json=payload, allow_redirects=False
            ) as response:
                if not 200 <= response.status < 300:
                    return False
                if channel == "webhook":
                    return True
                raw = bytearray()
                async for chunk in response.content.iter_chunked(4096):
                    raw.extend(chunk)
                    if len(raw) > 65536:
                        return False
                data = json.loads(raw)
                return {
                    "telegram": data.get("ok") is True,
                    "bark": data.get("code") == 200,
                    "wecom": data.get("errcode") == 0,
                }[channel]
    except Exception:
        # HTTP errors may include the entire token-bearing URL.
        return False
