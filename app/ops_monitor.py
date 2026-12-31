"""Operations-tier alerting and external dead-man's-switch heartbeat monitor.

Separates whole-VPS control-plane liveness (external heartbeat) from per-seat
operational anomalies (Bark / WeCom alerts) so one store anomaly never looks like
a full host outage, while a host outage is caught independently off-VPS.
"""

import asyncio
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .cloud_store import DAY, SLOTS
from .notifier import heartbeat_target, notify, ping_heartbeat, target

MAGIC = b"HarveyOps1:"
MAX_OPS_AUDIT_BYTES = 256 * 1024
EXPIRY_WARN_SECONDS = 3 * DAY


def _derive_key(operator_secret: str) -> bytes:
    return hmac.digest(
        operator_secret.encode("utf-8"),
        b"Harvey operations monitor settings v1",
        "sha256",
    )


def _seal(operator_secret: str, value: str) -> str:
    if not value:
        return ""
    nonce = os.urandom(12)
    header = MAGIC + nonce
    enc = Cipher(algorithms.AES(_derive_key(operator_secret)), modes.GCM(nonce)).encryptor()
    enc.authenticate_additional_data(header)
    blob = header + enc.update(value.encode("utf-8")) + enc.finalize() + enc.tag
    return blob.hex()


def _open(operator_secret: str, token_hex: str) -> str:
    if not token_hex:
        return ""
    blob = bytes.fromhex(token_hex)
    if len(blob) < len(MAGIC) + 12 + 16 or not blob.startswith(MAGIC):
        raise ValueError("运营监控配置校验失败")
    header = blob[: len(MAGIC) + 12]
    dec = Cipher(
        algorithms.AES(_derive_key(operator_secret)),
        modes.GCM(header[-12:], blob[-16:]),
    ).decryptor()
    dec.authenticate_additional_data(header)
    return (dec.update(blob[len(header) : -16]) + dec.finalize()).decode("utf-8")


class OpsMonitor:
    def __init__(self, operator_secret: str, fetch_seats, root: str | Path = ""):
        self.secret = operator_secret
        self.fetch_seats = fetch_seats
        self.root = Path(root) if root else None
        self.config_path = (self.root / "ops_monitor.json") if self.root else None
        self.audit_path = (self.root / "ops_audit.jsonl") if self.root else None
        self.lock = asyncio.Lock()
        self.channel = "off"
        self.endpoint = ""
        self.heartbeat_url = ""
        self.heartbeat_interval = 60
        self.heartbeat_last_ok = 0.0
        self.heartbeat_last_try = 0.0
        self.heartbeat_ok = None
        self.last_scan = 0.0
        self.active_issues: dict[str, set[str]] = {s: set() for s in SLOTS}
        self.expiry_notified: dict[str, tuple[int, str]] = {}
        self._last_hb_mono = -3600.0
        self._task = None
        self._heartbeat_task = None
        self._announced = {s: set() for s in SLOTS}
        self._load()

    def _load(self):
        if not self.config_path or not self.config_path.is_file():
            return
        if self.config_path.is_symlink():
            raise ValueError("运营监控配置路径异常")
        data = json.loads(self.config_path.read_text("utf-8"))
        ch = data.get("channel", "off")
        if ch in ("off", "bark", "wecom"):
            self.channel = ch
        self.endpoint = _open(self.secret, data.get("endpoint", ""))
        self.heartbeat_url = _open(self.secret, data.get("heartbeat_url", ""))
        interval = data.get("heartbeat_interval", 60)
        if isinstance(interval, int) and 60 <= interval <= 3600:
            self.heartbeat_interval = interval

    def _persist(self, channel, endpoint, heartbeat_url, interval):
        if not self.config_path:
            return
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.config_path.is_symlink():
            raise ValueError("运营监控配置路径异常")
        payload = {
            "channel": channel,
            "endpoint": _seal(self.secret, endpoint),
            "heartbeat_url": _seal(self.secret, heartbeat_url),
            "heartbeat_interval": interval,
        }
        tmp = self.config_path.with_suffix(".new")
        with os.fdopen(
            os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600), "w"
        ) as f:
            json.dump(payload, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.config_path)

    def audit(self, event: str, **meta):
        if not self.audit_path:
            return
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.audit_path.is_symlink():
            raise ValueError("运营审计日志路径异常")
        entry = {"at": int(time.time()), "event": event}
        for k, v in meta.items():
            if k in {"slot", "action", "channel", "heartbeat", "heartbeat_interval"}:
                entry[k] = v
        line = (json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        if (
            self.audit_path.exists()
            and self.audit_path.stat().st_size + len(line) > MAX_OPS_AUDIT_BYTES
        ):
            rot = self.audit_path.with_name(self.audit_path.name + ".1")
            if rot.is_symlink():
                raise ValueError("运营审计轮转路径异常")
            os.replace(self.audit_path, rot)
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

    def view(self) -> dict:
        alerts = [
            f"{slot}:{kind}"
            for slot in SLOTS
            for kind in sorted(self.active_issues.get(slot, ()))
        ]
        return {
            "channel": self.channel,
            "configured": bool(self.channel != "off" and self.endpoint),
            "heartbeat_configured": bool(self.heartbeat_url),
            "heartbeat_interval": self.heartbeat_interval,
            "heartbeat_last_ok": self.heartbeat_last_ok,
            "heartbeat_ok": self.heartbeat_ok,
            "last_scan": self.last_scan,
            "active_alerts": alerts,
            "pending_alerts": sum(
                len(self.active_issues[s] ^ self._announced[s]) for s in SLOTS
            ) if self.channel != "off" else 0,
        }

    async def configure(self, payload: dict) -> dict:
        channel = payload.get("channel", "off")
        if channel not in ("off", "bark", "wecom"):
            raise ValueError("运营告警仅支持关闭、Bark 或企业微信")
        raw_ep = payload.get("endpoint", "")
        raw_hb = payload.get("heartbeat_url", "")
        clear_hb = bool(payload.get("clear_heartbeat", False))
        interval = payload.get("heartbeat_interval", self.heartbeat_interval)
        if (
            not isinstance(raw_ep, str)
            or not isinstance(raw_hb, str)
            or type(interval) is not int
            or not 60 <= interval <= 3600
        ):
            raise ValueError("心跳间隔须为 60 至 3600 秒的整数")

        async with self.lock:
            endpoint = ""
            if channel != "off":
                endpoint = raw_ep.strip() or (self.endpoint if channel == self.channel else "")
                target(channel, endpoint, "", "Harvey 运营配置校验", cloud=True)
            if clear_hb:
                hb = ""
            elif raw_hb.strip():
                hb = raw_hb.strip()
                heartbeat_target(hb)
            else:
                hb = self.heartbeat_url

            # A disk error must leave the last durable channel in service.
            self._persist(channel, endpoint, hb, interval)
            if (channel, endpoint) != (self.channel, self.endpoint):
                self._announced = {s: set() for s in SLOTS}
                self.expiry_notified.clear()
            if self.heartbeat_url != hb:
                self.heartbeat_last_ok = self.heartbeat_last_try = 0.0
                self.heartbeat_ok = None
                self._last_hb_mono = -3600.0
            self.channel = channel
            self.endpoint = endpoint
            self.heartbeat_url = hb
            self.heartbeat_interval = interval
            if not hb:
                self.heartbeat_ok = None
            self.audit(
                "monitor.saved",
                channel=self.channel,
                heartbeat=bool(self.heartbeat_url),
                heartbeat_interval=self.heartbeat_interval,
            )
            return self.view()

    async def test_channels(self) -> dict:
        async with self.lock:
            ch, ep, hb = self.channel, self.endpoint, self.heartbeat_url
        if ch == "off" and not hb:
            raise LookupError("请先保存运营告警渠道或外部心跳地址")
        notify_ok = None
        hb_ok = None
        if ch != "off":
            notify_ok = await notify(
                ch, ep, "", "【Harvey 运营】告警通道测试成功，仅推送脱敏状态摘要。", cloud=True
            )
        if hb:
            hb_ok = await ping_heartbeat(hb)
            if hb == self.heartbeat_url:
                if hb_ok:
                    self.heartbeat_last_ok = time.time()
                    self._last_hb_mono = time.monotonic()
                self.heartbeat_ok = hb_ok
        self.audit("monitor.tested", channel=ch, heartbeat=bool(hb))
        return {"notify_ok": notify_ok, "heartbeat_ok": hb_ok, "monitor": self.view()}

    async def _send_alert(self, severity: str, text: str):
        if self.channel == "off" or not self.endpoint:
            return False
        channel, endpoint = self.channel, self.endpoint
        sent = await notify(
            channel,
            self.endpoint,
            "",
            f"【Harvey 运营 · {severity}】{text}",
            cloud=True,
        )
        return sent and (channel, endpoint) == (self.channel, self.endpoint)

    async def _heartbeat(self):
        # 1. External whole-host control-plane liveness heartbeat (independent of single-seat business errors).
        mono = time.monotonic()
        if self.heartbeat_url and mono - self._last_hb_mono >= self.heartbeat_interval:
            self.heartbeat_last_try = time.time()
            url = self.heartbeat_url
            ok = await ping_heartbeat(url)
            if self.heartbeat_url != url:
                return
            self.heartbeat_ok = ok
            if ok:
                self.heartbeat_last_ok = self.heartbeat_last_try
                self._last_hb_mono = mono

    async def tick(self):
        if self._heartbeat_task is None:
            await self._heartbeat()
        # 2. Per-seat operational & expiry scan.
        rows = await self.fetch_seats()
        now = time.time()
        self.last_scan = now

        for row in rows:
            slot = row.get("slot", "")
            if slot not in SLOTS:
                continue
            if row.get("maintenance"):
                continue
            prev = self._announced[slot]
            current = set()
            unreachable = row.get("status") == "unreachable"
            if unreachable or not row.get("healthy", False):
                current.add("service")
            if unreachable:
                current.update(self.active_issues[slot] - {"service"})
            else:
                if not row.get("backup_healthy", True):
                    current.add("backup")
                if row.get("resource_warnings"):
                    current.add("resource")

            labels = {
                "service": ("紧急", f"工作区 {slot} 服务异常或容器不可达，请登录运营中心核查", f"工作区 {slot} 服务已恢复正常"),
                "backup": ("重要", f"工作区 {slot} 自动加密备份失败，请检查磁盘空间与快照", f"工作区 {slot} 自动加密备份已恢复正常"),
                "resource": ("重要", f"工作区 {slot} 资源使用触发预警，请核查负载与磁盘", f"工作区 {slot} 资源预警已解除"),
            }
            for kind, (sev, warn_msg, ok_msg) in labels.items():
                if unreachable and kind != "service":
                    continue
                if kind in current and kind not in prev:
                    if await self._send_alert(sev, warn_msg):
                        prev.add(kind)
                elif kind not in current and kind in prev:
                    if await self._send_alert("恢复", ok_msg):
                        prev.discard(kind)
            self.active_issues[slot] = current

            status = row.get("status", "")
            until = int(row.get("until") or 0)
            if status not in ("empty", "unreachable") and until > 0:
                stage = (
                    "expired"
                    if until <= now or status == "expired"
                    else "72h"
                    if until - now <= EXPIRY_WARN_SECONDS
                    else ""
                )
                if stage and self.expiry_notified.get(slot) != (until, stage):
                    if stage == "expired":
                        msg = f"工作区 {slot} 已到期并自动停发"
                    else:
                        hours = max(1, int((until - now) // 3600))
                        msg = f"工作区 {slot} 将在约 {hours} 小时内到期，请确认是否续期"
                    if await self._send_alert("提醒", msg):
                        self.expiry_notified[slot] = (until, stage)
                elif not stage and self.expiry_notified.get(slot, (0, ""))[0] != until:
                    self.expiry_notified.pop(slot, None)

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="ops_monitor")
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="ops_heartbeat")

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            self._heartbeat_task.cancel()
            await asyncio.gather(self._task, self._heartbeat_task, return_exceptions=True)
            self._task = self._heartbeat_task = None

    async def _heartbeat_loop(self):
        # A slow alert endpoint must never starve the independent host heartbeat.
        while True:
            try:
                await self._heartbeat()
            except Exception:
                self.heartbeat_ok = False
            await asyncio.sleep(5)

    async def _loop(self):
        while True:
            try:
                await self.tick()
            except Exception:
                pass
            await asyncio.sleep(30)
