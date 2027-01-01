"""Private, networkless disaster recovery worker. Never starts a delivery loop."""

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time
import zipfile

from cryptography.fernet import Fernet

from . import BUILD, VERSION, backups, backup_store
from .cloud_store import SLOTS
from .config import Config
from .database import Database
from .offhost_crypto import open_key_file, open_metadata, verify_offhost_bundle, validate_live_config


def require(ok):
    if not ok:
        raise ValueError("恢复材料不完整或与席位不匹配，目标保持隔离")


def write(path, body):
    with path.open("xb") as out:
        out.write(body)
        os.fchmod(out.fileno(), 0o600)
        out.flush()
        os.fsync(out.fileno())


def config_files(root, envs):
    ops = envs["ops"]
    require(set(ops) == {"HC_OPERATOR", *("CONTROL_" + s for s in SLOTS)})
    require(len({envs[s]["HC_DATA_KEY"] for s in SLOTS}) == len(SLOTS))
    for name, env in envs.items():
        if name != "ops":
            require(set(env) == {"HC_SLOT", "HC_CONTROL", "HC_DATA_KEY"}
                    and env["HC_SLOT"] == name and env["HC_CONTROL"] == ops["CONTROL_" + name])
            Fernet(env["HC_DATA_KEY"].encode())
        for key, value in env.items():
            require(re.fullmatch("[A-Za-z0-9_=-]{1,160}", value))
            if key != "HC_SLOT":
                require(len(value) >= 40)
        if root:
            write(root / (name + ".env"), "".join(f"{k}={v}\n" for k, v in env.items()).encode())


def audit(z, prefix, target, key, tag):
    for suffix in ("", ".1"):
        name = prefix + suffix + ".hce"
        if name in z.namelist():
            raw = open_metadata(key, tag + suffix, z.read(name))
            if target:
                write(Path(str(target) + suffix), raw)


async def restore_db(root, mode, key, name, payload, seller, expected):
    db = Database(Config(secrets.token_urlsafe(32), root, mock=mode == "mock", data_key=key))
    db.key = key.encode()
    db.cipher = Fernet(db.key)
    try:
        src = backup_store.folder(db) / name
        write(src, payload)
        result = await backups.restore(db, name)
        require(all(result[k] == expected[k] for k in ("cards", "orders")))
        with closing(sqlite3.connect(db.root / "store.db")) as conn:
            require(conn.execute("SELECT cookie,channel FROM account WHERE id=1").fetchone() == ("", "off"))
            require(conn.execute("SELECT manual FROM sync_state WHERE id=1").fetchone() == (1,))
            for query in ("SELECT 1 FROM products WHERE enabled",
                          "SELECT 1 FROM cards WHERE status='unused' AND quarantine=0",
                          "SELECT 1 FROM jobs WHERE status IN ('sending','im_ack','queued')"):
                require(conn.execute(query).fetchone() is None)
            binding = conn.execute("SELECT seller,since FROM web_binding").fetchall()
            require(not binding or (mode == "web" and binding == [(seller, 0)]))
        # The external bundle remains the recovery source. Avoid a second raw
        # snapshot with the original session in the customer download list.
        src.unlink()
        backup_store.sync_folder(src.parent)
    finally:
        await db.engine.dispose()


def unpack(bundle, keys, password, stage=None, *, stale=False):
    checked = verify_offhost_bundle(bundle, keys, password)
    require(checked["authenticated_index"] and checked["installed_version"] == VERSION
            and checked["exporter_build"] in ("0.2.2-beta.5", BUILD))
    envs = open_key_file(keys.read_bytes(), password)["envs"]
    secret = envs["ops"]["HC_OPERATOR"]
    with zipfile.ZipFile(bundle) as z:
        meta = json.loads(z.read("manifest.json"))
        age = int(time.time()) - meta["created_at"]
        require(age >= -300 and (age <= 86400 or stale))
        require(set(meta["seats"]) == set(SLOTS))
        require(z.read("config/build").decode().strip() == meta["exporter_build"])
        require(z.read("config/version").decode().strip() == VERSION)
        hc = ops = None
        if stage:
            hc, ops = stage / ".hc", stage / "ops"
            hc.mkdir(mode=0o700)
            ops.mkdir(mode=0o700)
        config_files(hc, envs)
        sellers = {}
        require(meta["has_live"] == ("config/live.hce" in z.namelist()))
        if meta["has_live"]:
            live = json.loads(open_metadata(secret, "ops:live", z.read("config/live.hce")))
            sellers = validate_live_config(live)
            # Only re-materialize the fixed schema. Never deploy a supplied Compose file.
            require(live["networks"] == {"egress" + s[-1]: {} for s in sellers})
            for item in live["services"].values():
                require(set(item) == {"environment", "networks"}
                        and set(item["environment"]) == {"HC_RESERVED", "HC_SELLER", "HC_ALLOW_LIVE"})
            if hc:
                write(hc / "live.json", json.dumps(live).encode())
        if "config/ops_monitor.hce" in z.namelist():
            settings = open_metadata(secret, "ops:monitor", z.read("config/ops_monitor.hce"))
            if ops:
                write(hc / "ops_monitor.sealed", z.read("config/ops_monitor.hce"))
                # The previous host's heartbeat must never turn green on this machine.
                interval = json.loads(settings).get("heartbeat_interval", 60)
                write(ops / "ops_monitor.json", json.dumps(dict(channel="off", endpoint="",
                      heartbeat_url="", heartbeat_interval=interval)).encode())
        audit(z, "config/ops_audit", ops and ops / "ops_audit.jsonl", secret, "ops:audit")
        for slot in SLOTS:
            seat = meta["seats"][slot]
            key = envs[slot]["HC_DATA_KEY"]
            root = stage / ("store" + slot[-1]) if stage else None
            if root:
                root.mkdir(mode=0o700)
            if seat["membership"]:
                doc = json.loads(open_metadata(key, slot + ":membership",
                                               z.read(f"seats/{slot}/membership.hce")))
                require(doc["slot"] == slot and type(doc["until"]) in (int, float))
                doc.update(paused=True, maintenance=False, invitation="", deadline=0)
                if root:
                    write(root / "membership.json", json.dumps(doc, allow_nan=False).encode())
            audit(z, f"seats/{slot}/seat_audit", root and root / "seat_audit.jsonl", key, slot + ":audit")
            require(set(seat["databases"]) == ({"mock", "web"} if slot in sellers else {"mock"}))
            for mode, row in seat["databases"].items():
                if root:
                    name = row["snapshot"]
                    require(re.fullmatch(backup_store.NAME, name))
                    asyncio.run(restore_db(root, mode, key, name,
                                z.read(f"seats/{slot}/{mode}/{name}"), sellers.get(slot), row))
        return dict(build=checked["exporter_build"], databases=checked["databases_verified"],
                    live=sorted(sellers), age_seconds=age, key_id=checked["key_set_id"])


if __name__ == "__main__":
    os.umask(0o077)
    print(json.dumps(unpack(Path("/in/data.zip"), Path("/in/keys.hck"),
          sys.stdin.readline().strip(), Path("/stage") if sys.argv[1] == "restore" else None,
          stale=sys.argv[2] == "allow-stale")))
