"""One isolated seller. The edge never selects a database or holds a store's key."""

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from fastapi import HTTPException, Request

from .security import Access, SESSION_TTL

SLOTS = tuple(f"HC0{i}" for i in range(1, 6))
DAY = 86400


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def derive(password, salt):
    # One derivation at a time per store. 32 MiB per call.
    return hashlib.scrypt(
        password.encode(),
        salt=bytes.fromhex(salt),
        n=2**15,
        r=8,
        p=3,
        maxmem=64 * 1024 * 1024,
        dklen=32,
    ).hex()


def fail(code, why):
    raise HTTPException(code, why)


async def body(request):
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        fail(415, "仅支持 JSON")
    raw = bytearray()
    async for piece in request.stream():
        raw.extend(piece)
        if len(raw) > 4096:
            fail(413, "输入过长")
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    fail(422, "输入格式无效")


class Store(Access):
    def __init__(self, root, slot, control, seller=""):
        if slot not in SLOTS or len(control) < 40:
            raise ValueError("请先初始化内测环境")
        super().__init__(secrets.token_urlsafe(64))
        self.control = control
        self.slot = slot
        self.seller = seller
        self.path = Path(root) / "membership.json"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.info = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else {
                "slot": slot,
                "label": "",
                "until": 0,
                "paused": True,
                "password": "",
                "salt": "",
                "invitation": "",
                "deadline": 0,
                "events": [],
            }
        )
        if self.info["slot"] != slot:
            raise ValueError("客户卷对应错误")
        # Older builds could issue an invitation past the end of membership.
        # Clamp before renewing too, so a later renewal cannot revive it.
        self.info["deadline"] = min(self.info["deadline"], self.info["until"])
        self.proofs = {}
        self.lock = asyncio.Lock()
        self.attempts = []
        self.worker = None

    def active(self):
        d = self.info
        return bool(d["password"] and not d["paused"] and time.time() < d["until"])

    def save(self, action, **changes):
        events = [*self.info["events"], [int(time.time()), action]][-40:]
        updated = dict(self.info, **changes, events=events)
        temp = self.path.with_suffix(".new")
        with os.fdopen(
            os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"
        ) as f:
            json.dump(updated, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, self.path)
        self.info = updated
        self.sessions.clear()
        self.proofs.clear()

    def overview(self):
        d = self.info
        status = (
            "empty"
            if not d["label"]
            else "expired"
            if d["until"] <= time.time()
            else "paused"
            if d["paused"]
            else "active"
            if d["password"]
            else "invited"
            if d["deadline"] > time.time()
            else "stale"
        )
        svc = self.worker
        ready = bool(svc and svc.dispatch_ready())
        return dict(
            slot=self.slot,
            paused=d["paused"],
            label=d["label"],
            status=status,
            until=d["until"],
            near_expiry=d["until"] <= time.time() + DAY,
            events=d["events"][-5:],
            deadline=d["deadline"],
            mode="web" if self.seller else "mock",
            online=bool(self.active() and ready and svc.online),
            healthy=bool(ready and all(w["healthy"] for w in svc.worker_status())),
            automatic=bool(self.active() and ready and svc.web and svc.web.since),
        )

    async def change(self, data):
        action = data.get("action")
        code = None
        async with self.lock:
            now = int(time.time())
            d = self.info
            if action == "invite":
                label = data.get("label", "")
                if d["label"]:
                    fail(409, "此席位已有客户。禁止将原有库存转给其他客户")
                if (
                    not isinstance(label, str)
                    or not 1 <= len(label.strip()) <= 30
                    or not label.isprintable()
                ):
                    fail(422, "请填写 1 到 30 个字的客户备注")
                code = secrets.token_urlsafe(24)
                self.save(
                    action,
                    label=label.strip(),
                    until=now + 30 * DAY,
                    paused=False,
                    invitation=digest(code),
                    deadline=now + DAY,
                )
            elif not d["label"]:
                fail(409, "请先邀请客户")
            elif action == "reset":
                if d["until"] <= now:
                    fail(409, "席位已到期，请先续期再重发邀请")
                if d["paused"]:
                    fail(409, "席位已暂停，请先恢复再重发邀请")
                code = secrets.token_urlsafe(24)
                self.save(
                    action,
                    password="",
                    salt="",
                    invitation=digest(code),
                    deadline=min(now + DAY, d["until"]),
                )
            elif action == "renew":
                # The displayed expiry is a persistent, strictly increasing revision.
                # Check it under the write lock before any side effects.
                expected = data.get("expected_until")
                if type(expected) is not int or expected != d["until"]:
                    fail(
                        409,
                        "到期时间已变化或页面过旧，本次未续期。请刷新核对，避免重复续期",
                    )
                if d["until"] <= now:
                    await self.disarm()
                self.save(action, until=max(d["until"], int(time.time())) + 30 * DAY)
            elif action in ("pause", "resume"):
                if action == "resume" and d["until"] <= now:
                    fail(409, "请先续期")
                if action == "resume":
                    await self.disarm()
                self.save(action, paused=action == "pause")
            else:
                fail(422, "未知操作")
            if action in ("pause", "reset"):
                await self.disarm()
            return {"store": self.overview(), "invitation": code}

    async def disarm(self):
        svc = self.worker
        if svc and svc.web:
            svc.web.stopping.set()
            if not await svc.set_automatic(False):
                fail(503, "停发状态待人工核查，恢复前请检查店铺服务")

    def authenticate(self, authorization, ip):
        if not self.active():
            fail(401, "账号未开通、已暂停或到期，请联系管理员")
        # Only per-process user sessions are accepted, never the operations key.
        key = digest(authorization.removeprefix("Bearer "))
        session = bytes.fromhex(key)
        if (
            not authorization.startswith("Bearer ")
            or self.sessions.get(session, 0) <= time.monotonic()
        ):
            fail(401, "请重新登录")
        return {"master": False, "session": session}

    def check_proof(self, identity, proof):
        if not proof:
            return
        session, until = self.proofs.pop(digest(proof), (None, 0))
        if session != identity["session"] or time.monotonic() >= until:
            fail(403, "确认已失效，请重新验证")
        identity["master"] = True

    async def login(self, data, authorization=None):
        password = data.get("password")
        invite = data.get("invitation", "")
        if (
            not isinstance(password, str)
            or not 12 <= len(password) <= 128
            or not password.isprintable()
            or password != password.strip()
            or not isinstance(invite, str)
        ):
            fail(422, "密码须为 12 至 128 个字符，首尾不能含空格")
        if self.lock.locked():
            fail(429, "有操作正在处理，请稍后再试")
        async with self.lock:
            now = time.time()
            self.attempts = [t for t in self.attempts if t > now - 60]
            if len(self.attempts) >= 10:
                fail(429, "尝试过于频繁，请稍后再试")
            self.attempts.append(now)
            d = self.info
            if d["paused"] or d["until"] <= now:
                fail(403, "席位未开通、暂停或已到期")
            if authorization is not None:
                identity = self.authenticate(authorization, None)
            error = "账号、密码或邀请码无效"
            if not d["password"]:
                if (
                    not invite
                    or now >= d["deadline"]
                    or not hmac.compare_digest(digest(invite), d["invitation"])
                ):
                    fail(401, error)
                salt = secrets.token_hex(16)
                hashed = await asyncio.to_thread(derive, password, salt)
                if time.time() >= min(d["deadline"], d["until"]):
                    fail(401, error)
                self.save(
                    "activate", password=hashed, salt=salt, invitation="", deadline=0
                )
            elif invite or not hmac.compare_digest(
                await asyncio.to_thread(derive, password, d["salt"]), d["password"]
            ):
                fail(401, error)
            if not self.active():
                fail(403, "席位不可用")
            self.attempts.clear()
            if authorization is not None:
                proof = secrets.token_urlsafe(32)
                self.proofs = {
                    k: v
                    for k, v in self.proofs.items()
                    if v[1] > time.monotonic() and v[0] != identity["session"]
                }
                self.proofs[digest(proof)] = (
                    identity["session"],
                    time.monotonic() + 30,
                )
                return {"proof": proof}
            return {
                "token": self.issue(),
                "expires_in": SESSION_TTL,
                "slot": self.slot,
                "until": d["until"],
                "mock": not self.seller,
            }

    def routes(self, app):
        @app.post("/cloud/login")
        async def login(request: Request):
            return await self.login(await body(request))

        @app.post("/cloud/confirm")
        async def confirm(request: Request):
            return await self.login(
                await body(request), request.headers.get("authorization", "")
            )

        @app.api_route("/internal/seat", methods=["GET", "POST"])
        async def manage(request: Request):
            if not secrets.compare_digest(
                request.headers.get("authorization", "").encode(),
                ("Bearer " + self.control).encode(),
            ):
                fail(403, "管理凭证无效")
            if request.method == "GET":
                return self.overview()
            return await self.change(await body(request))
