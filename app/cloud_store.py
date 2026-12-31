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
MAX_AUDIT_BYTES = 256 * 1024
MAINTENANCE_HEADERS = {"X-Harvey-Maintenance": "1"}
MAINTENANCE_DETAIL = "系统正在维护升级，已暂停变更操作，仅保留紧急停发"


EXPIRY_SOON = 3 * DAY


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def derive(password, salt):
    # One derivation at a time per lock bucket. 32 MiB per call.
    return hashlib.scrypt(
        password.encode(),
        salt=bytes.fromhex(salt),
        n=2**15,
        r=8,
        p=3,
        maxmem=64 * 1024 * 1024,
        dklen=32,
    ).hex()


def fail(code, why, headers=None):
    raise HTTPException(code, why, headers=headers)


def valid_password(password):
    return (
        isinstance(password, str)
        and 12 <= len(password) <= 128
        and password.isprintable()
        and password == password.strip()
    )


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
        self.audit_path = Path(root) / "seat_audit.jsonl"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.info = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else {
                "slot": slot,
                "label": "",
                "until": 0,
                "paused": True,
                "maintenance": False,
                "password": "",
                "salt": "",
                "invitation": "",
                "deadline": 0,
                "events": [],
            }
        )
        if self.info["slot"] != slot:
            raise ValueError("客户卷对应错误")
        self.info.setdefault("maintenance", False)
        # Older builds could issue an invitation past the end of membership.
        # Clamp before renewing too, so a later renewal cannot revive it.
        self.info["deadline"] = min(self.info["deadline"], self.info["until"])
        self.proofs = {}
        self.lock = asyncio.Lock()
        self.confirm_lock = asyncio.Lock()
        self.login_attempts = []
        self.confirm_attempts = {}
        self._throttle_audit_at = {}
        self.worker = None

    @property
    def attempts(self):
        return self.login_attempts

    @attempts.setter
    def attempts(self, value):
        self.login_attempts = list(value)

    def active(self):
        d = self.info
        return bool(d["password"] and not d["paused"] and time.time() < d["until"])

    def in_maintenance(self):
        return bool(self.info.get("maintenance"))

    def audit(self, event, *, throttle_key=None, **meta):
        now = int(time.time())
        if throttle_key is not None:
            mono = time.monotonic()
            if self._throttle_audit_at.get(throttle_key, -60.0) > mono - 60:
                return
            self._throttle_audit_at[throttle_key] = mono
            if len(self._throttle_audit_at) > 128:
                cutoff = mono - 60
                self._throttle_audit_at = {
                    k: v for k, v in self._throttle_audit_at.items() if v > cutoff
                }
        entry = {
            "at": now,
            "slot": self.slot,
            "mode": "web" if self.seller else "mock",
            "event": event,
            "until": int(self.info.get("until", 0)),
        }
        for key, val in meta.items():
            if key in {"prev_until", "deadline", "paused", "maintenance"}:
                entry[key] = val
        line = (json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        if self.audit_path.is_symlink():
            raise ValueError("审计日志路径异常")
        if self.audit_path.exists() and self.audit_path.stat().st_size + len(line) > MAX_AUDIT_BYTES:
            rotated = self.audit_path.with_name(self.audit_path.name + ".1")
            if rotated.is_symlink():
                raise ValueError("审计轮转路径异常")
            os.replace(self.audit_path, rotated)
        fd = os.open(
            self.audit_path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "ab") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

    def save(self, action, *, revoke_sessions=True, audit_meta=None, **changes):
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
        if revoke_sessions:
            self.sessions.clear()
            self.confirm_attempts.clear()
        self.proofs.clear()
        self.audit(action, **(audit_meta or {}))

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
            maintenance=bool(d.get("maintenance")),
            label=d["label"],
            status=status,
            until=d["until"],
            near_expiry=bool(d["label"] and d["until"] <= time.time() + DAY),
            expiring_soon=bool(d["label"] and 0 < d["until"] - time.time() <= EXPIRY_SOON),
            events=d["events"][-5:],
            deadline=d["deadline"],
            mode="web" if self.seller else "mock",
            online=bool(self.active() and ready and svc.online),
            healthy=bool(ready and all(w["healthy"] for w in svc.worker_status())),
            backup_healthy=bool(not svc or svc.backup_healthy),
            resource_warnings=list(svc.monitor.view()["warnings"]) if svc else [],
            automatic=bool(self.active() and ready and svc.web and svc.web.since),
        )

    async def change(self, data):
        action = data.get("action")
        code = None
        async with self.lock:
            now = int(time.time())
            d = self.info
            if action in ("maintenance", "end_maintenance"):
                entering = action == "maintenance"
                if entering:
                    await self.disarm()
                if bool(d.get("maintenance")) != entering:
                    self.save(
                        action,
                        revoke_sessions=not entering,
                        audit_meta={"maintenance": entering},
                        maintenance=entering,
                    )
                else:
                    self.proofs.clear()
                    if not entering:
                        self.sessions.clear()
                        self.confirm_attempts.clear()
                return {"store": self.overview(), "invitation": None}
            if d.get("maintenance"):
                fail(409, "当前席位处于维护模式，请先结束维护")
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
                deadline = now + DAY
                self.save(
                    action,
                    audit_meta={"deadline": deadline},
                    label=label.strip(),
                    until=now + 30 * DAY,
                    paused=False,
                    invitation=digest(code),
                    deadline=deadline,
                )
            elif not d["label"]:
                fail(409, "请先邀请客户")
            elif action == "reset":
                if d["until"] <= now:
                    fail(409, "席位已到期，请先续期再重发邀请")
                if d["paused"]:
                    fail(409, "席位已暂停，请先恢复再重发邀请")
                code = secrets.token_urlsafe(24)
                deadline = min(now + DAY, d["until"])
                self.save(
                    action,
                    audit_meta={"deadline": deadline},
                    password="",
                    salt="",
                    invitation=digest(code),
                    deadline=deadline,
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
                prev_until = d["until"]
                self.save(
                    action,
                    audit_meta={"prev_until": prev_until},
                    until=max(d["until"], int(time.time())) + 30 * DAY,
                )
            elif action in ("pause", "resume"):
                if action == "resume" and d["until"] <= now:
                    fail(409, "请先续期")
                if action == "resume":
                    await self.disarm()
                self.save(
                    action,
                    audit_meta={"paused": action == "pause"},
                    paused=action == "pause",
                )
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

    async def confirm(self, data, authorization):
        # Verify active authenticated session BEFORE touching any lock or rate-limit bucket,
        # so anonymous traffic can never starve or lock out an authenticated seller's confirmation.
        identity = self.authenticate(authorization or "", None)
        password = data.get("password")
        invite = data.get("invitation", "")
        if not valid_password(password) or not isinstance(invite, str):
            fail(422, "密码须为 12 至 128 个字符，首尾不能含空格")
        if self.in_maintenance():
            fail(503, MAINTENANCE_DETAIL, MAINTENANCE_HEADERS)
        if invite:
            fail(401, "账号、密码或邀请码无效")
        try:
            async with asyncio.timeout(5):
                async with self.confirm_lock:
                    if self.in_maintenance():
                        fail(503, MAINTENANCE_DETAIL, MAINTENANCE_HEADERS)
                    if not self.active() or self.sessions.get(identity["session"], 0) <= time.monotonic():
                        fail(401, "请重新登录")
                    now = time.time()
                    self.confirm_attempts = {
                        sess: [t for t in times if t > now - 60]
                        for sess, times in self.confirm_attempts.items()
                        if sess in self.sessions
                    }
                    bucket = self.confirm_attempts.get(identity["session"], [])
                    if len(bucket) >= 8:
                        self.audit(
                            "confirm_throttled",
                            throttle_key=("confirm", identity["session"]),
                        )
                        fail(429, "二次确认尝试过于频繁，请稍后再试")
                    d = self.info
                    if not d["password"] or not hmac.compare_digest(
                        await asyncio.to_thread(derive, password, d["salt"]),
                        d["password"],
                    ):
                        bucket.append(now)
                        self.confirm_attempts[identity["session"]] = bucket
                        fail(401, "账号、密码或邀请码无效")
                    if not self.active():
                        fail(403, "席位不可用")
                    # Password derivation yields to logout, revocation and maintenance.
                    if self.in_maintenance():
                        fail(503, MAINTENANCE_DETAIL, MAINTENANCE_HEADERS)
                    self.authenticate(authorization or "", None)
                    self.confirm_attempts.pop(identity["session"], None)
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
        except TimeoutError:
            fail(429, "确认请求正在处理，请稍后再试")

    async def login(self, data, authorization=None):
        if authorization is not None:
            return await self.confirm(data, authorization)
        password = data.get("password")
        invite = data.get("invitation", "")
        if not valid_password(password) or not isinstance(invite, str):
            fail(422, "密码须为 12 至 128 个字符，首尾不能含空格")
        if self.in_maintenance():
            fail(503, MAINTENANCE_DETAIL, MAINTENANCE_HEADERS)
        if self.lock.locked():
            fail(429, "有操作正在处理，请稍后再试")
        async with self.lock:
            if self.in_maintenance():
                fail(503, MAINTENANCE_DETAIL, MAINTENANCE_HEADERS)
            now = time.time()
            self.login_attempts = [t for t in self.login_attempts if t > now - 60]
            if len(self.login_attempts) >= 10:
                self.audit("login_throttled", throttle_key="login")
                fail(429, "尝试过于频繁，请稍后再试")
            self.login_attempts.append(now)
            d = self.info
            if d["paused"] or d["until"] <= now:
                fail(403, "席位未开通、暂停或已到期")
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
            self.login_attempts.clear()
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
            return await self.confirm(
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
