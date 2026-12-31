"""Notification transports and external heartbeat client.

Only fixed, redacted event summaries are passed here. Never pass cards, cookies, or buyer data.
"""

import ipaddress
import json
import os
import re
from typing import Literal

import aiohttp
from aiohttp.resolver import ThreadedResolver
from yarl import URL

from . import VERSION

Channel = Literal["off", "telegram", "bark", "wecom", "webhook"]
CloudChannel = Literal["off", "bark", "wecom"]

DEFAULT_BARK_HOSTS = frozenset({"api.day.app"})
DEFAULT_HEARTBEAT_HOSTS = frozenset({"hc-ping.com", "healthchecks.io"})


def public_ip(host):
    ip = ipaddress.ip_address(host)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _valid_fqdn(host: str) -> bool:
    if not host or len(host) > 253 or not re.fullmatch(r"[a-zA-Z0-9.-]+\.[A-Za-z]{2,}", host):
        return False
    low = host.lower()
    if low.endswith((".localhost", ".local", ".internal", ".invalid", ".test", ".example")):
        return False
    if any(low == d or low.endswith("." + d) for d in ("example.com", "example.org", "example.net")):
        return False
    return True


def allowed_bark_hosts() -> set[str]:
    hosts = set(DEFAULT_BARK_HOSTS)
    extra = os.environ.get("HC_BARK_HOST", "").strip().lower()
    if extra and _valid_fqdn(extra):
        hosts.add(extra)
    return hosts


class PublicResolver(ThreadedResolver):
    async def resolve(self, *args, **kwargs):
        records = await super().resolve(*args, **kwargs)
        if not records or not all(public_ip(r["host"]) for r in records):
            raise OSError("仅允许公网通知地址")
        return records


def _parse_https_url(endpoint: str) -> URL:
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
    return url


def target(channel, endpoint, chat_id, message, *, cloud=False):
    if cloud and channel not in ("bark", "wecom"):
        raise ValueError("Cloud 仅支持 Bark 与企业微信通知")
    if channel == "telegram":
        if not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", endpoint) or not chat_id:
            raise ValueError("请填写 Bot Token 和 Chat ID")
        return URL(f"https://api.telegram.org/bot{endpoint}/sendMessage"), {
            "chat_id": chat_id,
            "text": message,
        }
    url = _parse_https_url(endpoint)
    if channel == "wecom":
        if (
            url.raw_host.lower() != "qyapi.weixin.qq.com"
            or url.path != "/cgi-bin/webhook/send"
            or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", url.query.get("key", ""))
        ) and (
            cloud
            or url.raw_host != "qyapi.weixin.qq.com"
            or url.path != "/cgi-bin/webhook/send"
            or not url.query.get("key")
        ):
            raise ValueError("企业微信机器人地址无效")
        return url, {"msgtype": "text", "text": {"content": message}}
    if channel == "bark":
        key_part = url.path.strip("/")
        if not key_part:
            raise ValueError("请填写包含设备 Key 的 Bark 地址")
        if cloud:
            if (
                url.raw_host.lower() not in allowed_bark_hosts()
                or url.query_string
                or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key_part)
            ):
                raise ValueError("Bark 仅允许受审域名（api.day.app）与单段设备 Key")
        return url, {"title": "Harvey", "body": message}
    if channel != "webhook":
        raise ValueError("未配置通知渠道")
    return url, {"text": message}


def heartbeat_target(endpoint: str) -> URL:
    """Validate an external dead-man's-switch HTTPS heartbeat URL (Healthchecks.io / Uptime Kuma)."""
    url = _parse_https_url(endpoint)
    host = url.raw_host.lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("外部心跳须使用已核实的 HTTPS 域名，不支持裸 IP")
    if not _valid_fqdn(host):
        raise ValueError("外部心跳域名不受支持")
    custom_host = os.environ.get("HC_HEARTBEAT_HOST", "").strip().lower()
    is_hc = host in DEFAULT_HEARTBEAT_HOSTS and bool(
        re.fullmatch(r"/(?:ping/)?[A-Za-z0-9_-]{12,128}/?", url.path)
    )
    is_kuma = bool(re.fullmatch(r"/api/push/[A-Za-z0-9_-]{6,128}", url.path))
    is_custom = bool(
        custom_host
        and _valid_fqdn(custom_host)
        and host == custom_host
        and re.fullmatch(r"/[A-Za-z0-9_./-]{4,160}", url.path)
        and ".." not in url.path
    )
    if not (is_hc or is_kuma or is_custom):
        raise ValueError("仅支持 Healthchecks.io（hc-ping.com）或 Uptime Kuma（/api/push/...）HTTPS 地址")
    return url


async def notify(channel, endpoint, chat_id, message, *, cloud=False):
    if channel == "off":
        return False
    try:
        url, payload = target(channel, endpoint, chat_id, message, cloud=cloud)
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


async def ping_heartbeat(endpoint: str) -> bool:
    if not endpoint:
        return False
    try:
        url = heartbeat_target(endpoint)
        connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
        async with aiohttp.ClientSession(
            connector=connector,
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=8),
            headers={"User-Agent": f"HarveyCloud-Heartbeat/{VERSION}"},
        ) as client:
            async with client.get(url, allow_redirects=False) as response:
                return 200 <= response.status < 300
    except Exception:
        return False
