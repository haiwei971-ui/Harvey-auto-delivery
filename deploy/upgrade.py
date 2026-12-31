"""In-place fleet upgrader for 0.2.0 mock fleets and 0.2.1+ mock/live fleets.

Never reinitializes membership, secrets, or .hc/live.json seller bindings.
"""

import hashlib
import json
import os
import re
import tempfile
import time
import zipfile
from pathlib import Path

from . import manager as m

VERSION = "0.2.2"
BUILD = "0.2.2-beta.4"

# Bind each accepted same-version build to its own distributed manifest.
PRIOR_BUILDS = {
    "0.2.2-beta.3": "84962b00eb114f067a9bfcd23e4cb54f2f23173c589cacd64d0faac91bf5026a",
    "0.2.2-beta.1": "ff38c56b22a616b8d44bf39e8c8348922dbb37202d4d714197adf148a61d0d7a",
    "0.2.2-beta.2": "ad8947543c2a1f2c898620e7696d17494e10c485771a791168c09a3e42117f86",
}

# Exact distributed 0.2.0 base configurations, with and without the v1 logo override.
OLD_CONFIGS = {
    "e911afafefe4e46d0119f2d673d1ac4f1b291056420d5daa4562e77e070f098c",
    "5731cc8dc35858d850a5442007c5908ab619dab9d90e98739508ab9958681cf0",
    "2f25008f977d13a35629ab1db308f04d34998e41aca0858fa2e7eaeb6dfb2cbe",
    "8bc328a8a120ad36574077f73b03cd6c7c1f0e35e8dbc5a43d9b8e475ed75175",
}
MODERN_CONFIGS = {
    # 0.2.1-beta.1 / 0.2.1-beta.2 compose.vps.yml
    "821e2283a2125c940c196bad60132202a48c0589525886eb40c4547ca12921ed",
    # 0.2.2 compose.vps.yml
    "1476398b41108d869755720ec3bad689f8d53f18dec6bf311092316b98fc1cb7",
}
OLD_IMAGE = "harveycloud-beta:0.2.0"
ROLLBACK_TAG = "harveycloud-rollback:previous"
WATCH = m.PROJECT + "-watch"
DRAIN_SECONDS = 65

SEAT_INSPECT_CODE = """
import hashlib, json, os, pathlib, sqlite3
root = pathlib.Path("/data")
out = {
    "slot": os.environ.get("HC_SLOT", ""),
    "live": bool(os.environ.get("HC_SELLER")),
    "binding": hashlib.sha256((os.environ.get("HC_RESERVED", "") + "/" + os.environ.get("HC_SELLER", "")).encode()).hexdigest(),
    "databases": {},
}
mem = root / "membership.json"
if mem.is_file():
    info = json.loads(mem.read_text())
    if info.get("slot") != out["slot"]:
        raise RuntimeError("席位归属错误")
    out["maintenance"] = bool(info.get("maintenance"))
    out["paused"] = bool(info.get("paused"))
else:
    if out["live"]:
        raise RuntimeError("实单席位缺少会员信息")
    out["maintenance"] = False
    out["paused"] = True
for mode in ("mock", "web"):
    p = root / mode / "store.db"
    if not p.is_file():
        continue
    uri = p.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"jobs", "cards", "withdrawals", "web_binding"}.issubset(tables):
            raise RuntimeError("缺少业务表")
        counts = dict(
            conn.execute(
                "SELECT status, count(*) FROM jobs WHERE status IN ('sending','im_ack','review','im_only') GROUP BY status"
            ).fetchall()
        ) if "jobs" in tables else {}
        since = 0.0
        if mode == "web" and "web_binding" in tables:
            row = conn.execute("SELECT since FROM web_binding WHERE id=1").fetchone()
            since = float(row[0] or 0) if row else 0.0
        out["databases"][mode] = {
            "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
            "orders": conn.execute("SELECT count(*) FROM jobs").fetchone()[0] if "jobs" in tables else 0,
            "cards": conn.execute("SELECT count(*) FROM cards").fetchone()[0],
            "used_cards": conn.execute("SELECT count(*) FROM cards WHERE status='used'").fetchone()[0] if "cards" in tables else 0,
            "withdrawals": conn.execute("SELECT count(*) FROM withdrawals").fetchone()[0] if "withdrawals" in tables else 0,
            "sending": counts.get("sending", 0),
            "im_ack": counts.get("im_ack", 0),
            "review": counts.get("review", 0),
            "im_only": counts.get("im_only", 0),
            "since": since,
        }
    finally:
        conn.close()
print(json.dumps(out))
"""

SEAT_MAINTENANCE_CODE = """
import json, os, sys, urllib.request
action = sys.argv[1]
req = urllib.request.Request(
    "http://127.0.0.1:8000/internal/seat",
    data=json.dumps({"action": action}).encode(),
    headers={
        "Authorization": "Bearer " + os.environ["HC_CONTROL"],
        "Content-Type": "application/json",
    },
    method="POST",
)
with urllib.request.urlopen(req, timeout=20) as r:
    body = json.loads(r.read(65536))
    if r.status != 200:
        raise SystemExit(1)
print(json.dumps({"maintenance": body["store"]["maintenance"]}))
"""

# The 0.2.1 service has no end_maintenance API. If a new worker marked
# the seat, release it with the candidate's Store only after all writers stop.
RELEASE_021_CODE = """
import asyncio, json, os, pathlib, sys
sys.path.insert(0, "/srv")
from app.cloud_store import Store

root = pathlib.Path(os.environ["HC_ROOT"])
slot = os.environ["HC_SLOT"]
path = root / "membership.json"
if slot != sys.argv[1] or path.is_symlink() or path.with_suffix(".new").is_symlink():
    raise RuntimeError("席位归属或维护文件路径异常")
if path.exists():
    store = Store(root, slot, os.environ["HC_CONTROL"], os.environ.get("HC_SELLER", ""))
    if store.in_maintenance():
        asyncio.run(store.change({"action": "end_maintenance"}))
    if Store(root, slot, os.environ["HC_CONTROL"]).in_maintenance():
        raise RuntimeError("维护标记仍然存在")
print(json.dumps({"slot": slot, "maintenance": False}))
"""


def release_021():
    for slot in m.STORES:
        raw = m.dc(
            "run", "-T", "--pull", "never", "--no-deps", "--rm", slot,
            "python", "-I", "-c", RELEASE_021_CODE, slot.upper(), capture=True,
        )
        m.need(json.loads(raw) == {"slot": slot.upper(), "maintenance": False},
               "未能核对席位维护状态")


OFFLINE_BACKUP_CODE = """
import asyncio, fcntl, json, os, pathlib, secrets, sqlite3, sys
sys.path.insert(0, "/srv")
from contextlib import closing
from cryptography.fernet import Fernet
from app import backup_store
from app.config import Config
from app.database import Database

root = pathlib.Path("/data")
key = os.environ["HC_DATA_KEY"]
results = {}
for mode in ("mock", "web"):
    db_path = root / mode / "store.db"
    if not db_path.is_file():
        continue
    lock_path = root / mode / "worker.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(sqlite3.connect(db_path, timeout=10)) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "jobs" in tables:
                bad = conn.execute(
                    "SELECT status, count(*) FROM jobs WHERE status IN ('sending','im_ack','review','im_only') GROUP BY status"
                ).fetchall()
                if bad:
                    raise RuntimeError("未决订单未排空: " + str(dict(bad)))
            if mode == "web" and "web_binding" in tables:
                if conn.execute("SELECT 1 FROM web_binding WHERE since != 0").fetchone():
                    raise RuntimeError("请先关闭自动发货")
            uv = conn.execute("PRAGMA user_version").fetchone()[0]
            orders = conn.execute("SELECT count(*) FROM jobs").fetchone()[0] if "jobs" in tables else 0
            cards = conn.execute("SELECT count(*) FROM cards").fetchone()[0]
            used_cards = conn.execute("SELECT count(*) FROM cards WHERE status='used'").fetchone()[0] if "cards" in tables else 0
            withdrawals = conn.execute("SELECT count(*) FROM withdrawals").fetchone()[0] if "withdrawals" in tables else 0
        cfg = Config(secrets.token_urlsafe(32), root, mock=(mode == "mock"), data_key=key)
        db = Database(cfg)
        db.key = key.encode()
        db.cipher = Fernet(db.key)
        try:
            snap = backup_store.create(db, "upgrade")
            verified = backup_store.verify(db, snap["name"])
            if verified["orders"] != orders or verified["cards"] != cards:
                raise RuntimeError("备份订单数复核不一致")
        finally:
            asyncio.run(db.engine.dispose())
        results[mode] = {
            "backup": snap["name"],
            "user_version": uv,
            "orders": orders,
            "cards": cards,
            "used_cards": used_cards,
            "withdrawals": withdrawals,
        }
print(json.dumps(results))
"""


def old_image_for(src_version: str) -> str:
    return OLD_IMAGE if src_version == "0.2.0" else f"harveycloud-beta:{src_version}"


def watch_finished():
    """Check the recorded 0.2.0 run, not wall-clock uptime. No watcher mutations."""
    state = m.command(
        "docker",
        "inspect",
        "-f",
        "{{.State.Status}} {{.State.ExitCode}} {{.RestartCount}}",
        WATCH,
        capture=True,
    )
    m.need(
        state == "exited 0 0",
        "72 小时观察尚未正常结束或曾重启。升级已停止，请用原版 report 检查",
    )
    logs = m.command("docker", "logs", "--tail", "200", WATCH, capture=True)
    pattern = re.compile(
        r"北京时间 \d{2}-\d{2} \d{2}:\d{2}:\d{2} · 已观察 (\d{1,6}) 秒 · "
        r"([1-9]\d{0,4}) 次检查 · 异常 0 次 · 全部在线"
    )
    previous = None
    invalid = "72 小时报告不完整、采样间隔异常或存在故障，需人工复核，未切换版本"
    for line in logs.splitlines():
        row = pattern.fullmatch(line)
        m.need(row, invalid)
        elapsed, count = map(int, row.groups())
        if previous is None:
            m.need(elapsed <= 60 and count == 1, invalid)
        else:
            seconds, samples = elapsed - previous[0], count - previous[1]
            m.need(0 < seconds <= 3750 and samples > 0, invalid)
            m.need((samples - 1) * 60 <= seconds <= samples * 75 + 1, invalid)
            m.need(seconds >= 3599 or elapsed >= 259200, invalid)
        previous = elapsed, count
    m.need(previous and 259200 <= previous[0] <= 259300, invalid)
    image = m.command("docker", "inspect", "-f", "{{.Image}}", WATCH, capture=True)
    m.need(
        image and image == Path(".hc/image").read_text().strip(),
        "观察容器与原版本镜像不符",
    )


def validate_live_overlay(mark) -> set[str]:
    m.need(not m.LIVE.is_symlink(), "实单配置文件路径异常")
    if not m.LIVE.exists():
        return set()
    try:
        data = json.loads(m.LIVE.read_text())
    except ValueError:
        raise RuntimeError("实单配置文件 JSON 无效") from None
    m.need(
        isinstance(data, dict)
        and set(data) == {"services", "networks"}
        and isinstance(data["services"], dict)
        and isinstance(data["networks"], dict),
        "实单配置文件结构异常",
    )
    live_slots = set()
    sellers = set()
    reserved = None
    for slot, item in data["services"].items():
        m.need(slot in m.STORES and isinstance(item, dict), "实单席位配置异常")
        env = item.get("environment") or {}
        m.need(
            set(item) == {"environment", "networks"} and isinstance(env, dict)
            and set(env) == {"HC_RESERVED", "HC_SELLER", "HC_ALLOW_LIVE"},
            "存在未授权的实单编排设置",
        )
        owner = env.get("HC_RESERVED", "")
        seller = env.get("HC_SELLER", "")
        if mark is not None:
            m.need(
                re.fullmatch(r"[1-9][0-9]{3,30}", owner),
                "同机原发货卖家保护配置无效",
            )
        else:
            m.need(
                owner == "standalone" or re.fullmatch(r"[1-9][0-9]{3,30}", owner),
                "实单保护卖家标识无效",
            )
        m.need(
            env.get("HC_ALLOW_LIVE") == "confirmed"
            and re.fullmatch(r"[1-9][0-9]{3,30}", seller)
            and seller != owner,
            f"{slot.upper()} 实单卖家授权配置无效",
        )
        if reserved is None:
            reserved = owner
        else:
            m.need(reserved == owner, "生产卖家保护设置不一致")
        m.need(seller not in sellers, "卖家重复绑定多个席位")
        net = "egress" + slot[-1]
        m.need(
            item.get("networks") == [net] and net in data["networks"],
            f"{slot.upper()} 独立出口网络配置异常",
        )
        sellers.add(seller)
        live_slots.add(slot)
    m.need(data["networks"] == {"egress" + s[-1]: {} for s in live_slots},
           "实单独立出口网络配置异常")
    return live_slots


def check_base_files():
    base = m.ROOT.resolve()
    for file in (
        ".hc",
        ".hc/version",
        ".hc/image",
        "compose.vps.yml",
        ".hc/ops.env",
        *(".hc/" + s.upper() + ".env" for s in m.STORES),
    ):
        p = Path(file)
        m.need(
            not p.is_symlink() and p.exists() and p.resolve() == base / file,
            "安装配置缺失或路径异常",
        )


def verify_running_containers(old_id: str, src_version: str):
    for name in m.ALL:
        flags = m.command(
            "docker",
            "inspect",
            "-f",
            '{{.Image}} {{.State.Health.Status}} {{range .Mounts}}{{if eq .Destination "/data"}}{{if and (eq .Type "volume") .RW}}{{.Name}}{{else}}invalid-mount{{end}}{{end}}{{end}}',
            m.PROJECT + "-" + name + "-1",
            capture=True,
        ).split()
        expected = [old_id, "healthy"]
        if name in m.STORES:
            expected.append(m.PROJECT + "_store" + name[-1])
            env = Path(".hc", name.upper() + ".env").read_text().splitlines()
            m.need(
                "HC_SLOT=" + name.upper() in env
                and not any(
                    r.startswith(("HC_SELLER=", "HC_ALLOW_LIVE=")) for r in env
                ),
                "请核对席位配置",
            )
            m.need(flags == expected, "旧工作区的镜像、状态或数据卷不匹配")
        elif name == "ops" and src_version == "0.2.2":
            m.need(
                flags == [*expected, m.PROJECT + "_ops"],
                "运营容器的镜像、状态或数据卷不匹配",
            )
        else:
            m.need(flags == expected, "旧工作区的镜像、状态或数据卷不匹配")


def preflight_020():
    watch_finished()
    m.need(
        not Path(".env").exists() and not m.LIVE.exists() and not m.LIVE.is_symlink(),
        "只支持 0.2.0 模拟席位，实单环境须单独安排升级",
    )
    check_base_files()
    m.need(Path(".hc/version").read_text().strip() == "0.2.0", "只支持从 0.2.0 升级")
    m.need(
        hashlib.sha256(Path("compose.vps.yml").read_bytes()).hexdigest() in OLD_CONFIGS,
        "已有自定义配置，停止以保留修改",
    )
    mark = m.original()
    m.need(mark, "旧版需要核实同机原发货服务")
    m.capacity(832)
    old_id = m.command(
        "docker", "image", "inspect", "-f", "{{.Id}}", OLD_IMAGE, capture=True
    )
    m.need(
        old_id and old_id == Path(".hc/image").read_text().strip(),
        "旧版镜像不一致，无法保证回退",
    )
    verify_running_containers(old_id, "0.2.0")
    return mark


def inspect_fleet_orders(live_slots: set[str]) -> dict[str, dict]:
    fleet = {}
    bindings = json.loads(m.LIVE.read_text())["services"] if m.LIVE.exists() else {}
    for slot in m.STORES:
        raw = m.dc(
            "exec",
            "-T",
            slot,
            "python",
            "-I",
            "-c",
            SEAT_INSPECT_CODE,
            capture=True,
        )
        info = json.loads(raw)
        m.need(
            info.get("slot") == slot.upper()
            and bool(info.get("live")) == (slot in live_slots),
            f"{slot.upper()} 容器实单状态与 .hc/live.json 不一致",
        )
        if slot in live_slots:
            env = bindings[slot]["environment"]
            expected = hashlib.sha256((env["HC_RESERVED"] + "/" + env["HC_SELLER"]).encode()).hexdigest()
            m.need(info.get("binding") == expected, f"{slot.upper()} 实单绑定与运行配置不一致")
        dbs = info.get("databases") or {}
        m.need("mock" in dbs and (slot not in live_slots or "web" in dbs),
               f"{slot.upper()} 缺少预期业务数据库")
        fleet[slot] = info
    return fleet


def summarize_pending(fleet: dict[str, dict]) -> tuple[list[str], list[str], list[str]]:
    inflight = []
    uncertain = []
    armed = []
    for slot, info in fleet.items():
        for mode, db in (info.get("databases") or {}).items():
            if db.get("sending", 0) or db.get("im_ack", 0):
                inflight.append(f"{slot.upper()}({mode})")
            if db.get("review", 0) or db.get("im_only", 0):
                uncertain.append(f"{slot.upper()}({mode})")
            if mode == "web" and db.get("since", 0) != 0:
                armed.append(slot.upper())
    return inflight, uncertain, armed


def check_no_watcher():
    running = m.command("docker", "ps", "-q", "--filter", f"name=^/{WATCH}$", capture=True)
    m.need(not running, "原观察任务仍在运行，禁止升级")


def preflight_modern(src_version: str):
    check_no_watcher()
    if src_version == VERSION:
        marker = Path(".hc/build")
        manifest = Path(".hc/manifest")
        m.need(
            not marker.is_symlink() and marker.is_file()
            and not manifest.is_symlink() and manifest.is_file()
            and PRIOR_BUILDS.get(marker.read_text().strip()) == manifest.read_text().strip(),
            "仅支持已核实的 0.2.2-beta.1、beta.2 或 beta.3 构建，禁止重复升级或降级",
        )
    m.need(not Path(".env").exists(), "存在非预期 .env 文件，停止升级")
    check_base_files()
    compose_hash = hashlib.sha256(Path("compose.vps.yml").read_bytes()).hexdigest()
    m.need(
        compose_hash in MODERN_CONFIGS,
        "compose.vps.yml 已被手动修改，停止以保留自定义配置",
    )
    mark = m.original()
    live_slots = validate_live_overlay(mark)
    m.capacity(832)
    old_tag = old_image_for(src_version)
    old_id = m.command(
        "docker", "image", "inspect", "-f", "{{.Id}}", old_tag, capture=True
    )
    m.need(
        old_id and old_id == Path(".hc/image").read_text().strip(),
        "当前运行镜像与 .hc/image 记录不一致，无法保证受控回退",
    )
    verify_running_containers(old_id, src_version)
    fleet = inspect_fleet_orders(live_slots)
    inflight, uncertain, armed = summarize_pending(fleet)
    m.need(
        not uncertain,
        "存在发送结果待核对订单（review / im_only）："
        + "、".join(uncertain)
        + "。请先人工核对平台订单后再升级",
    )
    m.need(not armed, "请先关闭自动发货再升级：" + "、".join(armed))
    m.need(not any(info.get("maintenance") for info in fleet.values()), "已有维护任务，请先核对席位状态")
    return mark, old_id, live_slots, fleet, inflight, armed


def preflight():
    ver_file = Path(".hc/version")
    if (
        not ver_file.is_symlink()
        and ver_file.is_file()
        and ver_file.read_text().strip() == "0.2.0"
    ):
        return "0.2.0", preflight_020(), None, set(), {}, [], []
    check_base_files()
    src_version = ver_file.read_text().strip()
    m.need(
        src_version in ("0.2.1", "0.2.2"),
        f"不支持从版本 {src_version or '未知'} 原地升级",
    )
    mark, old_id, live_slots, fleet, inflight, armed = preflight_modern(src_version)
    return src_version, mark, old_id, live_slots, fleet, inflight, armed


def stage_archive(archive, stage) -> str:
    with zipfile.ZipFile(archive) as z:
        raw_sums = z.read("SHA256SUMS")
        checks = {
            line[66:]: line[:64] for line in raw_sums.decode().splitlines()
        }
        m.need(
            set(z.namelist()) == set(checks) | {"SHA256SUMS"}
            and len(z.namelist()) == len(checks) + 1,
            "包内清单不匹配",
        )
        for name, digest in checks.items():
            p = Path(name)
            m.need(
                not p.is_absolute()
                and ".." not in p.parts
                and p.parts[0] not in (".hc", ".env")
                and hashlib.sha256(z.read(name)).hexdigest() == digest,
                "包内文件不完整",
            )
        z.extractall(stage)
    m.need(
        (stage / "compose.vps.yml").is_file() and (stage / "Dockerfile").is_file(),
        "升级包缺少必要文件",
    )
    for path in [stage / "tests", *(stage / "tests").rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    return hashlib.sha256(raw_sums).hexdigest()


def up(services=m.ALL):
    m.dc(
        "up",
        "-d",
        "--wait",
        "--wait-timeout",
        "180",
        "--no-build",
        "--pull",
        "never",
        "--no-deps",
        *services,
        timeout=250,
    )


def set_fleet_maintenance(enabled: bool):
    action = "maintenance" if enabled else "end_maintenance"
    for slot in m.STORES:
        raw = m.dc(
            "exec",
            "-T",
            slot,
            "python",
            "-I",
            "-c",
            SEAT_MAINTENANCE_CODE,
            action,
            capture=True,
        )
        m.need(json.loads(raw).get("maintenance") is enabled, f"{slot.upper()} 维护状态未确认")


def enter_maintenance_and_drain(src_version: str, live_slots: set[str]):
    """Freeze customer mutations, disarm live seats, and wait for in-flight writes."""
    if src_version != "0.2.1":
        set_fleet_maintenance(True)
    m.dc("stop", "portal", "ops")
    deadline = time.monotonic() + DRAIN_SECONDS
    while True:
        fleet = inspect_fleet_orders(live_slots)
        inflight, uncertain, armed = summarize_pending(fleet)
        m.need(not armed, "排空期间检测到自动发货已开启，升级中止")
        if uncertain:
            raise RuntimeError(
                "排空期间出现待人工核对订单（review / im_only）："
                + "、".join(uncertain)
                + "，已中止升级"
            )
        if not inflight:
            return fleet
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "等待在途订单完成超时：" + "、".join(inflight) + "，已中止升级"
            )
        time.sleep(1)


def backup_and_verify_seats(fleet) -> dict[str, dict]:
    watermarks = {}
    for slot in m.STORES:
        raw = m.dc(
            "run", "-T", "--pull", "never",
            "--no-deps",
            "--rm",
            slot,
            "python",
            "-I",
            "-c",
            OFFLINE_BACKUP_CODE,
            capture=True,
            timeout=240,
        )
        backups = json.loads(raw)
        verify_counts(slot, fleet[slot]["databases"], backups, snapshot=True)
        watermarks[slot] = backups
    return watermarks


def verify_counts(slot, before, after, *, snapshot=False):
    m.need(set(before) == set(after), f"{slot.upper()} 数据库覆盖不完整")
    for mode, db in after.items():
        if snapshot:
            m.need(re.fullmatch(r"upgrade-[0-9]{19}-[0-9a-f]{8}\.hdb", db.get("backup", "")),
                   f"{slot.upper()} 缺少升级快照")
        for key in ("orders", "cards", "used_cards", "withdrawals"):
            m.need(type(db.get(key)) is int and db[key] == before[mode][key],
                   f"{slot.upper()}({mode}) 业务数量不符，请核对 {key}")


def verify_post_upgrade(live_slots, watermarks):
    fleet = inspect_fleet_orders(live_slots)
    m.need(not any(summarize_pending(fleet)), "升级后存在未决订单或实单未停发")
    for slot, info in fleet.items():
        verify_counts(slot, watermarks[slot], info["databases"])
        active = "web" if slot in live_slots else "mock"
        for mode, db in info["databases"].items():
            # Only the active database is opened and migrated by the worker.
            expected = 202 if mode == active else watermarks[slot][mode]["user_version"]
            m.need(db.get("user_version") == expected,
                   f"{slot.upper()}({mode}) 数据库 user_version 不符")


def prepare_rollback():
    backup = Path(tempfile.mkdtemp(prefix="harvey-before-022-", dir=m.ROOT.parent))
    (backup / ".hc").mkdir(mode=0o700)
    return backup


def switch(stage, mark, *, modern=False, src_version="0.2.0", old_id="",
           live_slots=frozenset(), watermarks=None, backup=None):
    # Exchange only program files and metadata markers. Preserve .hc/*.env,
    # .hc/live.json, the original Compose project, all named volumes and the tunnel.
    backup = backup or prepare_rollback()
    markers = [
        ".hc/version",
        ".hc/build",
        ".hc/manifest",
        ".hc/image",
        ".hc/original-project",
    ]
    entries = [p.name for p in stage.iterdir() if p.name != ".hc"] + markers
    touched = []
    started = False
    release_before_021 = False
    print("旧版程序保留在", backup, flush=True)
    try:
        for name in entries:
            src = m.ROOT / name
            m.need(not src.is_symlink(), "安装文件异常")
            had_old = src.exists()
            if had_old:
                os.replace(src, backup / name)
            touched.append((name, had_old, True))
            os.replace(stage / name, src)
        m.check_image()
        m.dc("config", "-q")
        m.ensure_original(mark)
        started = True
        if modern:
            up(m.STORES)
            # Set before the loop, which may fail after changing only some seats.
            release_before_021 = src_version == "0.2.1"
            set_fleet_maintenance(True)
            verify_post_upgrade(live_slots, watermarks)
            up(("portal", "ops"))
        else:
            up()
        m.status()
        m.ensure_original(mark)
        if modern:
            set_fleet_maintenance(False)
    except BaseException:
        print("升级未完成，正在恢复旧版程序和镜像。请保留回退目录", flush=True)
        release_error = None
        if modern and started:
            m.dc("stop", timeout=180)
            if release_before_021:
                try:
                    release_021()
                except Exception as exc:
                    release_error = exc
        for name, had_old, from_stage in reversed(touched):
            src = m.ROOT / name
            if from_stage and src.exists():
                os.replace(src, stage / name)
            if had_old:
                os.replace(backup / name, src)
        if modern and old_id and old_image_for(src_version) == m.IMAGE:
            m.command("docker", "tag", old_id, m.IMAGE)
        if release_error is not None:
            raise RuntimeError(
                "旧程序已还原，未能确认维护状态已清除。服务保持停止，请保留回退目录并逐席位复核"
            ) from release_error
        if started or modern:
            up()
            if modern and src_version != "0.2.1":
                set_fleet_maintenance(False)
        m.ensure_original(mark)
        print("已回退并保持实单停发，运行 sh cloud.sh status 复核旧版", flush=True)
        raise


def upgrade(archive, apply):
    src_version, mark, old_id, live_slots, fleet, inflight, armed = preflight()
    if src_version == "0.2.0":
        if not apply:
            m.ensure_original(mark)
            print(f"{VERSION} 升级条件检查通过（来源 0.2.0 模拟环境），未执行升级")
            return
        with tempfile.TemporaryDirectory(
            dir=m.ROOT.parent, prefix="harvey-stage-"
        ) as tmp:
            stage = Path(tmp)
            manifest_sha = stage_archive(archive, stage)
            m.command("docker", "build", "-t", m.IMAGE, str(stage), timeout=900)
            image_id = m.command(
                "docker", "image", "inspect", "-f", "{{.Id}}", m.IMAGE, capture=True
            )
            m.need(image_id, "新镜像无法核实")
            (stage / ".hc").mkdir(mode=0o700)
            (stage / ".hc/version").write_text(f"{VERSION}\n")
            (stage / ".hc/build").write_text(f"{BUILD}\n")
            (stage / ".hc/manifest").write_text(f"{manifest_sha}\n")
            (stage / ".hc/image").write_text(image_id)
            (stage / ".hc/original-project").write_text(mark[0] + "\n")
            m.ensure_original(mark)
            watch_finished()
            switch(stage, mark)
        print(f"{VERSION}（{BUILD}）升级完成。请重新登录并核对席位和客户入口。原 72 小时报告保留。")
        return

    mock_slots = sorted(s.upper() for s in m.STORES if s not in live_slots)
    live_names = sorted(s.upper() for s in live_slots)
    print(
        f"已识别来源版本 {src_version} · 模拟席位 {','.join(mock_slots) or '无'} · "
        f"实单席位 {','.join(live_names) or '无'} · 当前开启发货 {','.join(armed) or '无'}",
        flush=True,
    )
    if not apply:
        m.need(
            not inflight,
            "当前存在在途订单（sending / im_ack）："
            + "、".join(inflight)
            + "。请等待发送完成后重新检查",
        )
        m.ensure_original(mark)
        print(f"{VERSION}（{BUILD}）升级条件检查通过，未执行升级")
        return

    with tempfile.TemporaryDirectory(dir=m.ROOT.parent, prefix="harvey-stage-") as tmp:
        stage = Path(tmp)
        manifest_sha = stage_archive(archive, stage)
        same_tag = old_image_for(src_version) == m.IMAGE
        candidate = "harveycloud-candidate:" + BUILD if same_tag else m.IMAGE
        m.command("docker", "build", "-t", candidate, str(stage), timeout=900)
        image_id = m.command("docker", "image", "inspect", "-f", "{{.Id}}", candidate, capture=True)
        m.need(image_id, "新镜像无法核实")
        (stage / ".hc").mkdir(mode=0o700)
        (stage / ".hc/version").write_text(f"{VERSION}\n")
        (stage / ".hc/build").write_text(f"{BUILD}\n")
        (stage / ".hc/manifest").write_text(f"{manifest_sha}\n")
        (stage / ".hc/image").write_text(image_id)
        (stage / ".hc/original-project").write_text((mark[0] if mark else "-") + "\n")
        check_no_watcher()
        m.ensure_original(mark)
        backup = prepare_rollback()
        if same_tag:
            m.command("docker", "tag", old_id, ROLLBACK_TAG)
        try:
            drained = enter_maintenance_and_drain(src_version, live_slots)
            m.dc("stop", timeout=180)
            try:
                watermarks = backup_and_verify_seats(drained)
            except Exception as exc:
                raise RuntimeError("升级前自动加密备份或完整性校验失败") from exc
            print(f"已完成并验证 {sum(map(len, watermarks.values()))} 份升级前加密数据库备份", flush=True)
            m.ensure_original(mark)
            if same_tag:
                m.command("docker", "tag", image_id, m.IMAGE)
        except BaseException:
            if same_tag:
                m.command("docker", "tag", old_id, m.IMAGE)
            up()
            if src_version != "0.2.1":
                set_fleet_maintenance(False)
            m.ensure_original(mark)
            raise
        switch(stage, mark, modern=True, src_version=src_version, old_id=old_id,
               live_slots=live_slots, watermarks=watermarks, backup=backup)
    print(
        f"{VERSION}（{BUILD}）升级完成。所有实单席位保持停发状态，请登录核对席位、库存与订单后再人工恢复发货。"
    )
