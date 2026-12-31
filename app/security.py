"""Admin access for a single-process console. Tokens never go into URLs or cookies."""

import hashlib
import hmac
import secrets
import time
from collections import OrderedDict, deque

from fastapi import HTTPException, Request
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

SESSION_TTL = 1800
MAX_SESSIONS = 32
MAX_FAILURES = 12
WINDOW = 60


class Access:
    def __init__(self, admin_token):
        self.master = admin_token.encode()
        self.sessions = OrderedDict()
        self.failures = OrderedDict()

    def issue(self):
        token = secrets.token_urlsafe(40)
        self.sessions[hashlib.sha256(token.encode()).digest()] = (
            time.monotonic() + SESSION_TTL
        )
        if len(self.sessions) > MAX_SESSIONS:
            self.sessions.popitem(last=False)
        return token

    def authenticate(self, authorization, ip):
        now = time.monotonic()
        key = authorization.removeprefix("Bearer ").encode()
        if not authorization.startswith("Bearer "):
            key = b""
        digest = hashlib.sha256(key).digest()
        if self.sessions.get(digest, 0) > now:
            return {"master": False, "session": digest}
        self.sessions.pop(digest, None)
        # Keep active sessions usable while throttling guesses from the same source.
        history = self.failures.get(ip, deque())
        while history and history[0] <= now - WINDOW:
            history.popleft()
        if len(history) >= MAX_FAILURES:
            raise HTTPException(
                429,
                "尝试过于频繁，请稍后再试",
                headers={
                    "Retry-After": str(max(1, int(history[0] + WINDOW - now) + 1))
                },
            )
        if not hmac.compare_digest(key, self.master):
            if key:
                history.append(now)
                self.failures[ip] = history
                self.failures.move_to_end(ip)
                if len(self.failures) > 2048:
                    self.failures.popitem(last=False)
            raise HTTPException(401, "登录无效或已过期")
        self.failures.pop(ip, None)
        return {"master": True, "session": None}


def require_master(request: Request):
    if not request.state.master:
        raise HTTPException(403, "请重新验证身份以确认此操作")


class ApiGuard:
    """Authenticate before the framework parses JSON. Bound even chunked requests."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)

        async def deny(code, reason, extra=None):
            await JSONResponse({"detail": reason}, code, headers=extra)(
                scope, receive, send
            )

        try:
            if len(headers.getlist("authorization")) > 1:
                return await deny(400, "重复鉴权头")
            access = scope["app"].state.access
            identity = access.authenticate(
                headers.get("authorization", ""), (scope.get("client") or ("local",))[0]
            )
            if hasattr(access, "check_proof"):
                access.check_proof(identity, headers.get("x-confirm", ""))
        except HTTPException as exc:
            return await deny(exc.status_code, exc.detail, exc.headers)
        scope.setdefault("state", {}).update(identity)
        if scope["method"] in {"POST", "PUT", "PATCH", "DELETE"}:
            if getattr(access, "in_maintenance", lambda: False)() and (
                scope["method"],
                scope["path"],
            ) not in {
                ("POST", "/api/account/automatic/false"),
                ("DELETE", "/api/session"),
            }:
                return await deny(
                    503,
                    "系统正在维护升级，已暂停变更操作，仅保留紧急停发",
                    {"X-Harvey-Maintenance": "1"},
                )
            limit = (
                4 * 1024 * 1024
                if scope["path"] in {"/api/cards", "/api/cards/preview"}
                else 128 * 1024
            )
            try:
                length = int(headers.get("content-length", "0"))
            except ValueError:
                return await deny(400, "请求长度无效")
            if length < 0 or length > limit:
                return await deny(413, "请求过大，请分批提交")
            if headers.get("content-encoding", "identity").lower() != "identity":
                return await deny(415, "不接受压缩请求体")
            payload = bytearray()
            while True:
                chunk = await receive()
                if chunk["type"] == "http.disconnect":
                    return
                data = chunk.get("body", b"")
                if len(payload) + len(data) > limit:
                    return await deny(413, "请求过大，请分批提交")
                payload.extend(data)
                if not chunk.get("more_body"):
                    break
            if (
                payload
                and headers.get("content-type", "").partition(";")[0].strip().lower()
                != "application/json"
            ):
                return await deny(415, "只接受 JSON 请求")
            if (
                not identity["master"]
                and access.sessions.get(identity["session"], 0) <= time.monotonic()
            ):
                return await deny(401, "登录无效或已过期")
            if hasattr(access, "active") and (
                not access.active()
                or access.sessions.get(identity["session"], 0) <= time.monotonic()
            ):
                return await deny(401, "席位或会话失效")
            delivered = False

            async def replay():
                nonlocal delivered
                if delivered:
                    return await receive()
                delivered = True
                return {
                    "type": "http.request",
                    "body": bytes(payload),
                    "more_body": False,
                }

            return await self.app(scope, replay, send)
        await self.app(scope, receive, send)
