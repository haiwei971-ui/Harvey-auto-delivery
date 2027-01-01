"""Offline restore utility. Run with python -m app.backups."""

import argparse
import asyncio
import fcntl
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from cryptography.fernet import Fernet

from . import backup_store as store
from .config import Config
from .database import Database


def checkpoint(conn):
    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise RuntimeError("数据库使用中")
    if conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
        raise RuntimeError("无法关闭 WAL")


def isolate(conn, prior):
    conn.execute(
        "UPDATE account SET cookie='',endpoint='',channel='off',chat_id='',cursor=''"
    )
    conn.execute(
        "UPDATE sync_state SET manual=1,last_ok=0,anchors='[]',coverage='initial',retry_at=0,failures=0,lost_at=0,needs_im=0"
    )
    conn.execute("UPDATE web_binding SET since=0,baseline='[]'")
    conn.execute("UPDATE notices SET status='local' WHERE status='pending'")
    conn.execute(
        "UPDATE jobs SET status='held' WHERE status IN ('queued','empty','unmapped')"
    )
    conn.execute("UPDATE products SET enabled=0")
    conn.execute("UPDATE cards SET quarantine=1 WHERE status='unused' AND quarantine=0")
    if prior:
        conn.execute("ATTACH DATABASE ? AS pre", (str(prior),))
        if conn.execute(
            "SELECT 1 FROM pre.jobs WHERE status IN ('sending','im_ack') LIMIT 1"
        ).fetchone():
            raise ValueError("当前数据库存在发送中或待回执订单，禁止覆盖恢复旧快照")
        target = None
        for prefix in ("main", "pre"):
            if not conn.execute(
                f"SELECT 1 FROM {prefix}.sqlite_master WHERE name='web_binding'"
            ).fetchone():
                continue
            owner = conn.execute(
                f"SELECT seller FROM {prefix}.web_binding WHERE id=1"
            ).fetchone()
            if prefix == "main":
                target = owner
            elif owner and owner != target:
                raise ValueError("卖家不匹配")
        if conn.execute(
            "SELECT 1 FROM pre.sqlite_master WHERE name='recovery_blocks'"
        ).fetchone():
            conn.execute(
                "INSERT OR IGNORE INTO main.recovery_blocks SELECT * FROM pre.recovery_blocks"
            )
        conn.execute(
            "INSERT OR IGNORE INTO main.recovery_blocks(kind,value) SELECT 'order',order_id FROM pre.jobs"
        )
        conn.execute(
            "INSERT OR IGNORE INTO main.recovery_blocks(kind,value) SELECT 'card',fingerprint FROM pre.cards WHERE status='used'"
        )
    conn.execute(
        "UPDATE main.cards SET quarantine=2 WHERE status='unused' AND fingerprint IN (SELECT value FROM main.recovery_blocks WHERE kind='card')"
    )
    conn.execute(
        "INSERT INTO main.history(at,action) VALUES (?,'backup.restored')",
        (time.time(),),
    )


async def restore(db, name):
    path = db.root / "store.db"
    with tempfile.TemporaryDirectory(dir=db.root) as tmp:
        stage = Database(
            replace(db.config, data_dir=Path(tmp), data_key=db.key.decode())
        )
        target = stage.root / "store.db"
        store.decrypt(db, store.location(db, name), target)
        # Upgrade a legacy snapshot and settle interrupted writes only inside staging.
        try:
            await stage.start()
        finally:
            await stage.stop()
        prior = None
        if path.exists():
            store.create(db, "rollback", protect=name)
            with closing(sqlite3.connect(path)) as old:
                checkpoint(old)
            prior = path
        if any(
            Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
        ):
            raise ValueError("存在未清理的数据库日志")
        with closing(sqlite3.connect(target)) as conn:
            with conn:
                isolate(conn, prior)
            checkpoint(conn)
            result = store.check(conn, db)
        target.chmod(0o600)
        with target.open("rb") as f:
            os.fsync(f.fileno())
        os.replace(target, path)
        store.sync_folder(db.root)
        return result


async def offline(config, cmd, *, name="", ids=(), confirm=""):
    db = Database(config)
    try:
        with (db.root / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            db.key = (
                config.data_key.encode() or (db.root / "data.key").read_bytes().strip()
            )
            db.cipher = Fernet(db.key)
            if cmd == "restore" and confirm == "RESTORE":
                return await restore(db, name)
            if (
                cmd == "release"
                and confirm == "VERIFIED"
                and 0 < len(set(ids)) == len(ids) <= 500
                and all(type(i) is int and i > 0 for i in ids)
            ):
                path = (db.root / "store.db").absolute()
                with (
                    closing(
                        sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
                    ) as conn,
                    conn,
                ):
                    store.check(conn, db)
                    for card in ids:
                        if (
                            conn.execute(
                                "UPDATE cards SET quarantine=0 WHERE id=? AND status='unused' AND quarantine=1",
                                (card,),
                            ).rowcount
                            != 1
                        ):
                            raise ValueError("不可解除隔离")
                    conn.execute(
                        "INSERT INTO history(at,action,count) VALUES (?,'backup.released',?)",
                        (time.time(), len(ids)),
                    )
                    return {"released": len(ids)}
            raise ValueError("确认词或操作不对")
    finally:
        await db.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="停机后恢复或解除隔离")
    subs = parser.add_subparsers(dest="cmd", required=True)
    recover = subs.add_parser("restore")
    recover.add_argument("name")
    recover.add_argument("--confirm", required=True, choices=["RESTORE"])
    release = subs.add_parser("release")
    release.add_argument("--ids", nargs="+", type=int, required=True)
    release.add_argument("--confirm", required=True, choices=["VERIFIED"])
    try:
        print(asyncio.run(offline(Config.load(), **vars(parser.parse_args()))))
    except BlockingIOError:
        parser.exit(1, "数据库仍在使用，请先停机。\n")
    except Exception as exc:
        parser.exit(
            1,
            f"操作未通过（{type(exc).__name__}），请核对模式、原密钥、文件、卖家或隔离编号。\n",
        )
