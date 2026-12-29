"""Consistent online SQLite snapshots, encrypted with a mode-bound AEAD key."""

import fcntl
import hmac
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAGIC = b"HarveyDB1"
NAME = r"(?:auto|manual|upgrade|rollback)-[0-9]{19}-[0-9a-f]{8}\.hdb"
BLOCK = 1024 * 1024
KEEP = 7


def folder(db):
    dest = db.root / "backups"
    dest.mkdir(exist_ok=True, mode=0o700)
    if dest.is_symlink():
        raise ValueError("目录异常")
    return dest


def location(db, name):
    if not re.fullmatch(NAME, name):
        raise ValueError("文件名异常")
    path = folder(db) / name
    if path.is_symlink() or not path.is_file():
        raise ValueError("快照不存在")
    return path


def inventory(db):
    files = []
    for p in folder(db).iterdir():
        if not re.fullmatch(NAME, p.name) or p.is_symlink() or not p.is_file():
            continue
        try:
            size = p.stat().st_size
        except FileNotFoundError:
            continue
        kind, stamp, _ = p.name.split("-")
        files.append(dict(name=p.name, kind=kind, at=int(stamp) / 1e9, size=size))
    return sorted(files, key=lambda x: x["at"], reverse=True)


@contextmanager
def exclusive(db):
    with (db.root / "backup.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def sync_folder(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check(conn, db):
    if (
        conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or conn.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise ValueError("完整性检查失败")
    if (
        db.open(conn.execute("SELECT check_key FROM account WHERE id=1").fetchone()[0])
        != "harvey"
    ):
        raise ValueError("密钥不匹配")
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    legacy = "sku_id" not in {r[1] for r in conn.execute("PRAGMA table_info(products)")}
    required = {"account", "cards", "jobs", "products", "replies", "notices"}
    if not legacy:
        required.update(
            ("history", "web_binding", "sync_state", "order_checks", "recovery_blocks")
        )
    if not required <= tables:
        raise ValueError("表缺失")
    conditions = "" if legacy else " OR j.sku_id<>c.sku_id OR c.slot>j.quantity"
    if conn.execute(
        """SELECT 1 FROM cards c LEFT JOIN jobs j ON j.order_id=c.order_id WHERE c.status='used'
           AND (j.order_id IS NULL OR j.mode<>'card' OR j.item_id<>c.item_id OR j.buyer_id<>c.buyer_id"""
        + conditions
        + ") LIMIT 1"
    ).fetchone():
        raise ValueError("订单绑定异常")
    expected = "1" if legacy else "j.quantity"
    if conn.execute(f"""SELECT 1 FROM jobs j LEFT JOIN cards c ON c.order_id=j.order_id
        WHERE j.mode='card' GROUP BY j.order_id HAVING
        (count(c.id)>0 OR j.status IN ('sending','im_ack','im_only','review','sent')) AND count(c.id)<>{expected} LIMIT 1""").fetchone():
        raise ValueError("订单数量异常")
    return {
        "legacy": legacy,
        "orders": conn.execute("SELECT count(*) FROM jobs").fetchone()[0],
        "cards": conn.execute("SELECT count(*) FROM cards").fetchone()[0],
    }


def context(db):
    return MAGIC + b":" + db.root.name.encode() + b":"


def key(db):
    return hmac.digest(db.key, b"Harvey encrypted SQLite snapshot v1", "sha256")


def encrypt(db, src, dest):
    nonce = os.urandom(12)
    header = context(db) + nonce
    enc = Cipher(algorithms.AES(key(db)), modes.GCM(nonce)).encryptor()
    enc.authenticate_additional_data(header)
    with (
        src.open("rb") as inp,
        os.fdopen(
            os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as out,
    ):
        out.write(header)
        while block := inp.read(BLOCK):
            out.write(enc.update(block))
        out.write(enc.finalize())
        out.write(enc.tag)
        out.flush()
        os.fsync(out)


def decrypt(db, src, dest):
    # No SQLite operation on the plaintext until the complete tag verifies.
    prefix = context(db)
    with src.open("rb") as inp, dest.open("xb") as out:
        header = inp.read(len(prefix) + 12)
        if not header.startswith(prefix):
            raise ValueError("格式或运行模式不符")
        remaining = inp.seek(-16, os.SEEK_END) - len(header)
        dec = Cipher(
            algorithms.AES(key(db)), modes.GCM(header[-12:], inp.read(16))
        ).decryptor()
        dec.authenticate_additional_data(header)
        inp.seek(len(header))
        if remaining <= 0:
            raise ValueError("快照为空")
        while remaining:
            block = inp.read(min(BLOCK, remaining))
            if not block:
                raise ValueError("快照截断")
            remaining -= len(block)
            out.write(dec.update(block))
        out.write(dec.finalize())
    with closing(sqlite3.connect(dest)) as conn:
        return check(conn, db)


def verify(db, name):
    with exclusive(db), tempfile.TemporaryDirectory(dir=db.root) as tmp:
        return decrypt(db, location(db, name), Path(tmp) / "verify.db")


def create(db, kind="manual"):
    if kind not in ("manual", "auto", "rollback", "upgrade"):
        raise ValueError()
    with exclusive(db), tempfile.TemporaryDirectory(dir=db.root) as tmp:
        if kind == "auto" and any(
            0 <= time.time() - r["at"] < 86400 and r["kind"] == "auto"
            for r in inventory(db)
        ):
            return
        path = (db.root / "store.db").absolute()
        snap = Path(tmp) / "snap.db"
        deadline = time.monotonic() + 150

        def progress(*args):
            if time.monotonic() > deadline:
                raise TimeoutError()

        with (
            closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as src,
            closing(sqlite3.connect(snap)) as dst,
        ):
            src.backup(dst, pages=256, progress=progress, sleep=0.05)
            result = check(dst, db)
        name = f"{kind}-{time.time_ns()}-{os.urandom(4).hex()}.hdb"
        stage = Path(tmp) / name
        encrypt(db, snap, stage)
        snap.unlink()
        if decrypt(db, stage, snap) != result:
            raise ValueError("快照复核失败")
        dest = folder(db)
        os.replace(stage, dest / name)
        sync_folder(dest)
        if kind == "auto":
            for r in [r for r in inventory(db) if r["kind"] == "auto"][KEEP:]:
                location(db, r["name"]).unlink()
        return dict(name=name, **result)
