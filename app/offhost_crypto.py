"""Cryptographic primitives and offline recovery drill for off-host backup bundles.

Data bundles never contain HC_DATA_KEY, HC_OPERATOR, or plaintext seller/seat metadata.
Recovery keys are sealed separately with an operator passphrase (scrypt + AES-256-GCM).
"""

import asyncio
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import BUILD, VERSION, backup_store
from .cloud_store import SLOTS
from .config import Config
from .database import Database

KEY_MAGIC = b"HarveyKeys1"
META_MAGIC = b"HarveyMeta1"
MIN_PASSPHRASE = 16


def _aead_encrypt(key_bytes: bytes, context: bytes, plaintext: bytes) -> bytes:
    nonce = os.urandom(12)
    header = context + nonce
    enc = Cipher(algorithms.AES(key_bytes), modes.GCM(nonce)).encryptor()
    enc.authenticate_additional_data(header)
    body = enc.update(plaintext) + enc.finalize()
    return header + body + enc.tag


def _aead_decrypt(key_bytes: bytes, context: bytes, blob: bytes) -> bytes:
    if len(blob) < len(context) + 12 + 16 or not blob.startswith(context):
        raise ValueError("加密头或上下文不匹配")
    header = blob[: len(context) + 12]
    nonce = header[-12:]
    tag = blob[-16:]
    ciphertext = blob[len(header) : -16]
    dec = Cipher(algorithms.AES(key_bytes), modes.GCM(nonce, tag)).decryptor()
    dec.authenticate_additional_data(header)
    return dec.update(ciphertext) + dec.finalize()


def _passphrase_key(passphrase: str, salt: bytes) -> bytes:
    if (
        not isinstance(passphrase, str)
        or len(passphrase.strip()) < MIN_PASSPHRASE
        or passphrase != passphrase.strip()
    ):
        raise ValueError(f"密钥包口令至少 {MIN_PASSPHRASE} 个字符，首尾不能含空格")
    return hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=2**15,
        r=8,
        p=3,
        maxmem=64 * 1024 * 1024,
        dklen=32,
    )


def _derive_subkey(secret_material: str, purpose: str) -> bytes:
    return hmac.digest(
        secret_material.encode("utf-8"),
        f"Harvey off-host v1:{purpose}".encode("utf-8"),
        "sha256",
    )


def parse_env_text(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError("环境配置格式异常")
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def compute_key_set_id(envs: dict[str, dict[str, str]]) -> str:
    canonical = json.dumps(
        {
            "ops": envs["ops"]["HC_OPERATOR"],
            "seats": {s: envs[s]["HC_DATA_KEY"] for s in SLOTS},
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.digest(
        envs["ops"]["HC_OPERATOR"].encode("utf-8"),
        b"HarveyKeySetId:" + canonical,
        "sha256",
    ).hex()


def seal_key_file(envs: dict[str, dict[str, str]], passphrase: str) -> bytes:
    if set(envs) != {"ops", *SLOTS}:
        raise ValueError("席位或运营密钥不完整")
    if len(envs["ops"].get("HC_OPERATOR", "")) < 40:
        raise ValueError("运营密钥无效")
    for slot in SLOTS:
        item = envs[slot]
        if item.get("HC_SLOT") != slot or len(item.get("HC_CONTROL", "")) < 40:
            raise ValueError(f"{slot} 控制密钥异常")
        Fernet(item["HC_DATA_KEY"].encode("utf-8"))
    salt = os.urandom(16)
    key = _passphrase_key(passphrase, salt)
    payload = json.dumps(
        {
            "format": 1,
            "key_set_id": compute_key_set_id(envs),
            "envs": envs,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _aead_encrypt(key, KEY_MAGIC + b":" + salt, payload)


def open_key_file(blob: bytes, passphrase: str) -> dict:
    prefix = KEY_MAGIC + b":"
    if len(blob) < len(prefix) + 16 + 12 + 16 or not blob.startswith(prefix):
        raise ValueError("密钥包文件头不匹配")
    salt = blob[len(prefix) : len(prefix) + 16]
    key = _passphrase_key(passphrase, salt)
    raw = _aead_decrypt(key, prefix + salt, blob)
    data = json.loads(raw.decode("utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("format") != 1
        or set(data.get("envs", {})) != {"ops", *SLOTS}
        or compute_key_set_id(data["envs"]) != data.get("key_set_id")
    ):
        raise ValueError("密钥包结构或校验标识异常")
    return data


def seal_metadata(secret_material: str, context_tag: str, payload: bytes) -> bytes:
    key = _derive_subkey(secret_material, context_tag)
    return _aead_encrypt(key, META_MAGIC + b":" + context_tag.encode("ascii") + b":", payload)


def open_metadata(secret_material: str, context_tag: str, blob: bytes) -> bytes:
    key = _derive_subkey(secret_material, context_tag)
    return _aead_decrypt(key, META_MAGIC + b":" + context_tag.encode("ascii") + b":", blob)


def snapshot_seat_volume(seat_root: Path, slot: str, data_key: str) -> tuple[dict, dict[str, bytes]]:
    """Create fresh verified encrypted snapshots + sealed seat metadata for one seat."""
    if slot not in SLOTS:
        raise ValueError("工作区编号异常")
    Fernet(data_key.encode("utf-8"))
    files: dict[str, bytes] = {}
    seat_summary = {"slot": slot, "membership": False, "audit": False, "databases": {}}

    membership = seat_root / "membership.json"
    if membership.is_symlink():
        raise ValueError(f"{slot} membership 路径异常")
    if membership.is_file():
        raw = membership.read_bytes()
        parsed = json.loads(raw.decode("utf-8"))
        if parsed.get("slot") != slot:
            raise ValueError(f"{slot} membership 卷归属不匹配")
        files[f"seats/{slot}/membership.hce"] = seal_metadata(
            data_key, f"{slot}:membership", raw
        )
        seat_summary["membership"] = True

    for suffix in ("", ".1"):
        audit = seat_root / ("seat_audit.jsonl" + suffix)
        if audit.is_symlink():
            raise ValueError(f"{slot} 审计日志路径异常")
        if audit.is_file():
            files[f"seats/{slot}/seat_audit{suffix}.hce"] = seal_metadata(
                data_key, f"{slot}:audit{suffix}", audit.read_bytes()
            )
            seat_summary["audit" + suffix] = True

    for mode in ("mock", "web"):
        db_file = seat_root / mode / "store.db"
        if db_file.parent.is_symlink() or db_file.is_symlink():
            raise ValueError(f"{slot} {mode} 数据库路径异常")
        if not db_file.is_file():
            continue
        cfg = Config(
            secrets.token_urlsafe(32),
            seat_root,
            mock=(mode == "mock"),
            data_key=data_key,
        )
        db = Database(cfg)
        db.key = data_key.encode("utf-8")
        db.cipher = Fernet(db.key)
        try:
            snap = backup_store.create(db, "manual")
            snap_path = backup_store.location(db, snap["name"])
            try:
                files[f"seats/{slot}/{mode}/{snap['name']}"] = snap_path.read_bytes()
            finally:
                # Do not accumulate a new full manual copy on every off-host export.
                snap_path.unlink(missing_ok=True)
            seat_summary["databases"][mode] = {
                "snapshot": snap["name"],
                "orders": snap["orders"],
                "cards": snap["cards"],
                "legacy": snap["legacy"],
            }
        finally:
            asyncio.run(db.engine.dispose())
    return seat_summary, files


def _require_databases(slot, summary, live):
    dbs = summary.get("databases", {})
    if summary.get("slot") != slot or "mock" not in dbs or set(dbs) - {"mock", "web"}:
        raise ValueError(f"{slot} 缺少模拟库或清单异常")
    if live and (not summary.get("membership") or "web" not in dbs):
        raise ValueError(f"{slot} 缺少实单库或会员信息")


def _read_staged_seat(stage, slot, summary):
    names = []
    if summary.get("membership"):
        names.append("membership.hce")
    for suffix in ("", ".1"):
        if summary.get("audit" + suffix):
            names.append(f"seat_audit{suffix}.hce")
    for mode, info in summary["databases"].items():
        name = info.get("snapshot", "")
        if not re.fullmatch(backup_store.NAME, name):
            raise ValueError("暂存快照名称异常")
        names.append(f"{mode}/{name}")
    files = {}
    for name in names:
        entry = f"seats/{slot}/{name}"
        path = stage / entry
        if not path.is_file() or path.resolve() != stage.resolve() / entry:
            raise ValueError(f"{slot} 暂存快照缺失或路径异常")
        files[entry] = path.read_bytes()
    return files


def build_offhost_files(
    install_root: Path,
    seat_roots: dict[str, Path],
    passphrase: str,
    dest_dir: Path,
    *,
    ops_root: Path | None = None,
    stamp: str = "",
    staged: Path | None = None,
) -> dict:
    """Export separated encrypted data bundle (.zip) and key custody file (.hck)."""
    hc = install_root / ".hc"
    if hc.is_symlink() or not hc.is_dir():
        raise ValueError("缺少 .hc 配置目录")
    envs = {"ops": parse_env_text((hc / "ops.env").read_text("utf-8"))}
    for slot in SLOTS:
        envs[slot] = parse_env_text((hc / f"{slot}.env").read_text("utf-8"))
        if envs[slot].get("HC_CONTROL") != envs["ops"].get("CONTROL_" + slot):
            raise ValueError(f"{slot} 控制密钥与运营配置不匹配")
    key_blob = seal_key_file(envs, passphrase)
    key_set_id = compute_key_set_id(envs)
    operator_secret = envs["ops"]["HC_OPERATOR"]

    entries: dict[str, bytes] = {}
    for rel, target in (
        ("config/version", hc / "version"),
        ("config/build", hc / "build"),
        ("config/original-project", hc / "original-project"),
        ("config/compose.vps.yml", install_root / "compose.vps.yml"),
    ):
        if target.is_symlink():
            raise ValueError(f"配置文件异常: {target.name}")
        if target.is_file():
            entries[rel] = target.read_bytes()
    if "config/version" not in entries or "config/compose.vps.yml" not in entries:
        raise ValueError("缺少核心安装版本或编排文件")

    live_path = hc / "live.json"
    if live_path.is_symlink():
        raise ValueError("live.json 路径异常")
    live_sellers = {}
    has_live = live_path.is_file()
    if has_live:
        live_raw = live_path.read_bytes()
        live_sellers = validate_live_config(json.loads(live_raw.decode("utf-8")))
        entries["config/live.hce"] = seal_metadata(operator_secret, "ops:live", live_raw)

    has_ops_state = False
    if ops_root is not None:
        ops_cfg = ops_root / "ops_monitor.json"
        if ops_cfg.is_symlink():
            raise ValueError("ops_monitor.json 路径异常")
        if ops_cfg.is_file():
            entries["config/ops_monitor.hce"] = seal_metadata(
                operator_secret, "ops:monitor", ops_cfg.read_bytes()
            )
            has_ops_state = True


        for suffix in ("", ".1"):
            audit = ops_root / ("ops_audit.jsonl" + suffix)
            if audit.is_symlink():
                raise ValueError("运营审计路径异常")
            if audit.is_file():
                entries[f"config/ops_audit{suffix}.hce"] = seal_metadata(
                    operator_secret, f"ops:audit{suffix}", audit.read_bytes()
                )

    seats_manifest = {}
    for slot in SLOTS:
        if staged is not None:
            summary = json.loads((staged / f"{slot}.json").read_text("utf-8"))
            _require_databases(slot, summary, slot in live_sellers)
            seat_files = _read_staged_seat(staged, slot, summary)
        else:
            if slot not in seat_roots:
                raise ValueError(f"缺少 {slot} 数据目录")
            summary, seat_files = snapshot_seat_volume(
                seat_roots[slot], slot, envs[slot]["HC_DATA_KEY"]
            )
            _require_databases(slot, summary, slot in live_sellers)
        seats_manifest[slot] = summary
        entries.update(seat_files)

    created_at = int(time.time())
    manifest = {
        "format": 2,
        "created_at": created_at,
        "exporter_version": VERSION,
        "exporter_build": BUILD,
        "installed_version": entries["config/version"].decode("utf-8").strip(),
        "key_set_id": key_set_id,
        "has_live": has_live,
        "has_ops_monitor": has_ops_state,
        "seats": seats_manifest,
    }
    entries["manifest.json"] = (
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")

    # Guard against accidental secret inclusion in the data bundle.
    forbidden = [operator_secret.encode("utf-8")] + [
        envs[s]["HC_DATA_KEY"].encode("utf-8") for s in SLOTS
    ] + [envs[s]["HC_CONTROL"].encode("utf-8") for s in SLOTS]
    for name, body in entries.items():
        for secret_bytes in forbidden:
            if secret_bytes in body:
                raise RuntimeError(f"安全拦截：数据备份包 {name} 意外包含密钥材料")

    sums = "".join(
        f"{hashlib.sha256(entries[name]).hexdigest()}  {name}\n"
        for name in sorted(entries)
    ).encode("utf-8")
    entries["SHA256SUMS"] = sums
    entries["index.hce"] = seal_metadata(operator_secret, "ops:index", sums)

    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if dest_dir.is_symlink():
        raise ValueError("导出目录不能为符号链接")
    tag = stamp or time.strftime("%Y%m%d-%H%M%S", time.gmtime(created_at)) + "-" + secrets.token_hex(3)
    bundle_path = dest_dir / f"harvey-offhost-{tag}.zip"
    keys_path = dest_dir / f"harvey-keys-{tag}.hck"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, (2026, 12, 31, 0, 0, 0))
            info.external_attr = 0o100600 << 16
            info.create_system = 3
            zf.writestr(info, entries[name], compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    bundle_bytes = buf.getvalue()

    for out_path, payload in ((bundle_path, bundle_bytes), (keys_path, key_blob)):
        fd = os.open(
            out_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())

    return {
        "bundle": str(bundle_path),
        "bundle_sha256": hashlib.sha256(bundle_bytes).hexdigest(),
        "keys": str(keys_path),
        "keys_sha256": hashlib.sha256(key_blob).hexdigest(),
        "key_set_id": key_set_id[:16],
        "seats": seats_manifest,
    }


def validate_live_config(data: dict) -> dict[str, str]:
    if (
        not isinstance(data, dict)
        or set(data) != {"services", "networks"}
        or not isinstance(data["services"], dict)
        or not isinstance(data["networks"], dict)
    ):
        raise ValueError("实单配置文件结构异常")
    sellers = {}
    reserved = None
    for slot, item in data["services"].items():
        if slot not in {s.lower() for s in SLOTS} or not isinstance(item, dict):
            raise ValueError("实单席位名称异常")
        env = item.get("environment") or {}
        owner = env.get("HC_RESERVED", "")
        seller = env.get("HC_SELLER", "")
        if (
            env.get("HC_ALLOW_LIVE") != "confirmed"
            or not re.fullmatch(r"(?:standalone|[1-9][0-9]{3,30})", owner)
            or not re.fullmatch(r"[1-9][0-9]{3,30}", seller)
            or owner == seller
        ):
            raise ValueError(f"{slot} 实单卖家绑定参数无效")
        if reserved is None:
            reserved = owner
        elif reserved != owner:
            raise ValueError("生产卖家保护标识不一致")
        if seller in sellers.values():
            raise ValueError("同一卖家重复绑定多个工作区")
        expected_net = "egress" + slot[-1]
        if item.get("networks") != [expected_net] or expected_net not in data["networks"]:
            raise ValueError(f"{slot} 独立出口网络配置异常")
        sellers[slot.upper()] = seller
    return sellers


async def _drill_database(db_bytes: bytes, slot: str, mode: str, data_key: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / slot
        cfg = Config(
            secrets.token_urlsafe(32),
            root,
            mock=(mode == "mock"),
            data_key=data_key,
        )
        db = Database(cfg)
        db.key = data_key.encode("utf-8")
        db.cipher = Fernet(db.key)
        src_hdb = Path(tmp) / "input.hdb"
        src_hdb.write_bytes(db_bytes)
        restored = db.root / "store.db"
        try:
            summary = backup_store.decrypt(db, src_hdb, restored)
            # Rehearse actual Database.start() schema verification & recovery in isolation.
            await db.start()
        finally:
            await db.stop()
        return summary


def verify_offhost_bundle(bundle_path: Path, keys_path: Path, passphrase: str) -> dict:
    """Verify SHA256SUMS, separated key custody, metadata AEAD, and offline DB recovery drill."""
    if bundle_path.is_symlink() or not bundle_path.is_file():
        raise ValueError("未找到数据备份包")
    if keys_path.is_symlink() or not keys_path.is_file():
        raise ValueError("未找到独立密钥包")
    key_data = open_key_file(keys_path.read_bytes(), passphrase)
    envs = key_data["envs"]
    operator_secret = envs["ops"]["HC_OPERATOR"]

    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = zf.namelist()
        if "SHA256SUMS" not in names or "manifest.json" not in names:
            raise ValueError("数据备份包缺少清单或校验文件")
        if len(set(names)) != len(names):
            raise ValueError("数据备份包存在重复条目")
        sums = zf.read("SHA256SUMS")
        checks = {}
        for line in sums.decode("utf-8").splitlines():
            if len(line) < 67 or line[64:66] != "  ":
                raise ValueError("SHA256SUMS 格式无效")
            if line[66:] in checks or line[66:] in ("SHA256SUMS", "index.hce"):
                raise ValueError("SHA256SUMS 包含重复或保留文件名")
            checks[line[66:]] = line[:64]
        indexed = "index.hce" in names
        extras = {"SHA256SUMS", "index.hce"} if indexed else {"SHA256SUMS"}
        if set(names) != set(checks) | extras:
            raise ValueError("包内文件列表与 SHA256SUMS 不一致")
        blobs = {}
        for name, expected_hash in checks.items():
            p = Path(name)
            if p.is_absolute() or ".." in p.parts:
                raise ValueError("包内存在非法路径")
            raw = zf.read(name)
            if hashlib.sha256(raw).hexdigest() != expected_hash:
                raise ValueError(f"文件校验失败: {name}")
            blobs[name] = raw

        manifest = json.loads(blobs["manifest.json"].decode("utf-8"))
        if not hmac.compare_digest(manifest.get("key_set_id", ""), key_data["key_set_id"]):
            raise ValueError("密钥包与数据备份包不匹配（key_set_id 不一致）")
        if indexed and manifest.get("format") == 2:
            index = open_metadata(operator_secret, "ops:index", zf.read("index.hce"))
            if not hmac.compare_digest(index, sums):
                raise ValueError("备份包清单认证失败")
        elif indexed or manifest.get("format") != 1 or manifest.get("exporter_build") != "0.2.2-beta.1":
            raise ValueError("备份包格式或认证清单异常")

    live_sellers = {}
    if manifest.get("has_live") or "config/live.hce" in blobs:
        if "config/live.hce" not in blobs:
            raise ValueError("缺少实单绑定加密配置")
        live_plain = open_metadata(operator_secret, "ops:live", blobs["config/live.hce"])
        live_sellers = validate_live_config(json.loads(live_plain.decode("utf-8")))

    if manifest.get("has_ops_monitor") or "config/ops_monitor.hce" in blobs:
        if "config/ops_monitor.hce" not in blobs:
            raise ValueError("缺少运营监控加密配置")
        from .ops_monitor import _open

        state = json.loads(open_metadata(operator_secret, "ops:monitor", blobs["config/ops_monitor.hce"]))
        for key in ("endpoint", "heartbeat_url"):
            _open(operator_secret, state.get(key, ""))

    for suffix in ("", ".1"):
        key = f"config/ops_audit{suffix}.hce"
        if key in blobs:
            for row in open_metadata(operator_secret, f"ops:audit{suffix}", blobs[key]).splitlines():
                if row.strip() and not isinstance(json.loads(row), dict):
                    raise ValueError("运营审计记录异常")
    verified_seats = {}
    total_dbs = 0
    for slot in SLOTS:
        data_key = envs[slot]["HC_DATA_KEY"]
        seat_meta = manifest.get("seats", {}).get(slot)
        if not isinstance(seat_meta, dict):
            raise ValueError(f"清单缺少 {slot} 记录")
        _require_databases(slot, seat_meta, slot in live_sellers)
        m_key = f"seats/{slot}/membership.hce"
        has_membership = m_key in blobs
        if has_membership != bool(seat_meta.get("membership")):
            raise ValueError(f"{slot} membership 状态与清单不一致")
        if has_membership:
            m_plain = json.loads(
                open_metadata(data_key, f"{slot}:membership", blobs[m_key]).decode("utf-8")
            )
            if m_plain.get("slot") != slot:
                raise ValueError(f"{slot} membership 席位标识不符")
        for suffix in ("", ".1"):
            a_key = f"seats/{slot}/seat_audit{suffix}.hce"
            if (a_key in blobs) != bool(seat_meta.get("audit" + suffix)):
                raise ValueError(f"{slot} 审计清单异常")
            if a_key in blobs:
                audit = open_metadata(data_key, f"{slot}:audit{suffix}", blobs[a_key])
                for row in audit.splitlines():
                    if row.strip() and json.loads(row).get("slot") != slot:
                        raise ValueError(f"{slot} 审计日志归属不符")

        db_results = {}
        for mode, info in (seat_meta.get("databases") or {}).items():
            if mode not in ("mock", "web"):
                raise ValueError(f"{slot} 存在未知数据库模式")
            snap_name = info.get("snapshot", "")
            if not re.fullmatch(backup_store.NAME, snap_name):
                raise ValueError(f"{slot} 快照文件名无效")
            entry_name = f"seats/{slot}/{mode}/{snap_name}"
            if entry_name not in blobs:
                raise ValueError(f"缺少快照文件 {entry_name}")
            checked = asyncio.run(_drill_database(blobs[entry_name], slot, mode, data_key))
            if checked["orders"] != info.get("orders") or checked["cards"] != info.get("cards"):
                raise ValueError(f"{slot} {mode} 快照订单或卡密数量与清单不一致")
            db_results[mode] = checked
            total_dbs += 1
        verified_seats[slot] = {
            "membership": has_membership,
            "live": slot in live_sellers,
            "databases": db_results,
        }

    return {
        "ok": True,
        "authenticated_index": indexed,
        "installed_version": manifest.get("installed_version"),
        "exporter_build": manifest.get("exporter_build"),
        "key_set_id": key_data["key_set_id"][:16],
        "live_seats": sorted(live_sellers),
        "databases_verified": total_dbs,
        "seats": verified_seats,
    }


def _cli():
    cmd = sys.argv[1]
    passphrase = sys.stdin.readline().rstrip("\r\n")
    if cmd == "snapshot-seat":
        slot, seat_dir, out_dir = sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
        data_key = os.environ["HC_DATA_KEY"]
        summary, files = snapshot_seat_volume(seat_dir, slot, data_key)
        for rel, content in files.items():
            target = out_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            target.write_bytes(content)
        (out_dir / f"{slot}.json").write_text(json.dumps(summary), "utf-8")
        return
    if cmd == "snapshot-ops":
        source, dest = Path(sys.argv[2]), Path(sys.argv[3])
        for name in ("ops_monitor.json", "ops_audit.jsonl", "ops_audit.jsonl.1"):
            file = source / name
            if file.is_symlink():
                raise ValueError("运营配置路径异常")
            if file.is_file():
                shutil.copyfile(file, dest / name)
        return
    if cmd == "assemble":
        install, stage, dest = map(Path, sys.argv[2:5])
        result = build_offhost_files(
            install, {}, passphrase, dest, ops_root=stage, staged=stage
        )
        for key in ("bundle", "keys"):
            result[key] = Path(result[key]).name
        print(json.dumps(result))
        return
    if cmd == "verify":
        res = verify_offhost_bundle(Path(sys.argv[2]), Path(sys.argv[3]), passphrase)
        print(json.dumps(res, ensure_ascii=False))
        return
    raise SystemExit("未知子命令")


if __name__ == "__main__":
    _cli()
