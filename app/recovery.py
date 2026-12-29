"""Transport classification and durable connection state. Never replay a write."""

import random
import ssl
import time

import aiohttp
import httpx

from .database import SyncState, record
from .xianyu_client import Temporary

MAX_GAP = 900


def tls_failure(exc):
    """Separate a failed TLS session from a nonblocking socket waiting for I/O."""
    cause = exc
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        # A deadline in AnyIO can leave SSLWantReadError in the context of
        # CancelledError. Keep walking: a real verification failure still wins.
        if isinstance(cause, (ssl.SSLError, aiohttp.ClientSSLError)) and not isinstance(
            cause, (ssl.SSLWantReadError, ssl.SSLWantWriteError)
        ):
            return True
        cause = cause.__cause__ or cause.__context__
    return False


def temporary(exc):
    if tls_failure(exc):
        return False
    if isinstance(exc, aiohttp.WSServerHandshakeError):
        return exc.status in (408, 500, 502, 503, 504)
    return isinstance(
        exc,
        (
            Temporary,
            TimeoutError,
            ConnectionError,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            aiohttp.ClientConnectionError,
        ),
    )


def delay(attempt):
    base = min(300, 5 * 2 ** min(max(0, attempt - 1), 6))
    return min(300, random.uniform(base, base * 1.2))


def fresh(last_ok, now):
    return bool(last_ok and -5 <= now - last_ok <= MAX_GAP)


def continuity(last_ok, anchors, keys, more, now):
    if not fresh(last_ok, now):
        return "stale"
    if more and anchors.isdisjoint(keys):
        return "gap"
    return "ok"


class Connection:
    def __init__(self):
        self.due = None
        self.heartbeat = None
        self.manual = False
        self.needs_im = False

    async def restore(self, s):
        row = await s.get(SyncState, 1)
        self.manual = row.manual
        self.needs_im = row.needs_im
        if row.retry_at and not row.manual:
            self.due = time.monotonic() + max(0, min(300, row.retry_at - time.time()))

    async def failed(self, s, *, needs_im=False):
        row = await s.get(SyncState, 1)
        first = not row.failures
        now = time.time()
        row.lost_at = row.lost_at or now
        row.manual = self.manual = False
        row.needs_im = self.needs_im = needs_im or self.needs_im
        row.failures = min(row.failures + 1, 1000000)
        seconds = delay(row.failures)
        self.due = time.monotonic() + seconds
        row.retry_at = now + seconds
        if first:
            record(s, "network.lost")
        return first

    async def reset(self, s, *, manual=False):
        row = await s.get(SyncState, 1)
        was_down = bool(row.failures)
        row.manual = self.manual = manual
        self.due = None
        row.failures = 0
        row.needs_im = self.needs_im = False
        row.retry_at = row.lost_at = 0
        if was_down and not manual:
            record(s, "network.restored")
        return was_down

    def stats(self, row):
        return {
            "retry_at": row.retry_at or None,
            "lost_at": row.lost_at or None,
            "failures": row.failures,
            "manual": row.manual,
            "heartbeat": self.heartbeat,
            "last_ok": row.last_ok or None,
            "last_check": row.last_check or None,
            "coverage": row.coverage,
            "max_gap": MAX_GAP,
        }
