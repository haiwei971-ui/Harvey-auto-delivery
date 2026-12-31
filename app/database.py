"""Durable jobs, inventory and transactional outbox. One database per mode."""

import asyncio
import fcntl
import hashlib
import hmac
import os
import time
from contextlib import asynccontextmanager

from cryptography.fernet import Fernet
from sqlalchemy import (
    CheckConstraint,
    Index,
    UniqueConstraint,
    event,
    func,
    select,
    text,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from . import backup_store
from .config import Config

SCHEMA_VERSION = backup_store.SCHEMA_VERSION
COMPATIBLE_SCHEMA_VERSIONS = backup_store.COMPATIBLE_SCHEMA_VERSIONS


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "account"
    id: Mapped[int] = mapped_column(primary_key=True)
    check_key: Mapped[str]
    cookie: Mapped[str] = mapped_column(default="")
    channel: Mapped[str] = mapped_column(default="off")
    endpoint: Mapped[str] = mapped_column(default="")
    chat_id: Mapped[str] = mapped_column(default="")
    delay_min: Mapped[float] = mapped_column(default=3)
    delay_max: Mapped[float] = mapped_column(default=8)
    interval: Mapped[float] = mapped_column(default=1)
    cursor: Mapped[str] = mapped_column(default="")
    last_attempt: Mapped[float] = mapped_column(default=0)


class WebBinding(Base):
    __tablename__ = "web_binding"
    id: Mapped[int] = mapped_column(primary_key=True)
    seller: Mapped[str]
    device: Mapped[str]
    since: Mapped[float] = mapped_column(default=0)
    baseline: Mapped[str] = mapped_column(default="[]")


class SyncState(Base):
    """One durable, non-secret checkpoint per single-seller database."""

    __tablename__ = "sync_state"
    id: Mapped[int] = mapped_column(primary_key=True)
    last_ok: Mapped[float] = mapped_column(default=0)
    anchors: Mapped[str] = mapped_column(default="[]")
    coverage: Mapped[str] = mapped_column(default="initial")
    lost_at: Mapped[float] = mapped_column(default=0)
    retry_at: Mapped[float] = mapped_column(default=0)
    failures: Mapped[int] = mapped_column(default=0)
    manual: Mapped[bool] = mapped_column(default=False)
    needs_im: Mapped[bool] = mapped_column(default=False)
    last_check: Mapped[float] = mapped_column(default=0)


class OrderCheck(Base):
    """One latest platform observation per local order, no raw response data."""

    __tablename__ = "order_checks"
    order_id: Mapped[str] = mapped_column(primary_key=True)
    result: Mapped[str]
    checked_at: Mapped[float]
    attention: Mapped[bool]
    __table_args__ = (Index("open_checks", "attention", "checked_at"),)


class ProductRule(Base):
    __tablename__ = "products"
    item_id: Mapped[str] = mapped_column(primary_key=True)
    sku_id: Mapped[str] = mapped_column(primary_key=True, default="")
    unit_cents: Mapped[int | None]
    max_qty: Mapped[int] = mapped_column(default=1)
    fee_unit: Mapped[str] = mapped_column(default="yuan")
    title: Mapped[str]
    mode: Mapped[str]
    template: Mapped[str]
    threshold: Mapped[int] = mapped_column(default=5)
    enabled: Mapped[bool] = mapped_column(default=True)
    low: Mapped[bool] = mapped_column(default=False)
    __table_args__ = (CheckConstraint("mode IN ('card','fixed')"),)


class RecoveryBlock(Base):
    __tablename__ = "recovery_blocks"
    kind: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str] = mapped_column(primary_key=True)


class CardKey(Base):
    __tablename__ = "cards"
    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[str]
    sku_id: Mapped[str] = mapped_column(default="")
    slot: Mapped[int | None]
    quarantine: Mapped[int] = mapped_column(default=0)
    secret: Mapped[str]
    fingerprint: Mapped[str] = mapped_column(unique=True)
    status: Mapped[str] = mapped_column(default="unused")
    order_id: Mapped[str | None]
    buyer_id: Mapped[str | None]
    used_at: Mapped[float | None]
    __table_args__ = (
        Index("pool", "item_id", "sku_id", "status", "quarantine", "id"),
        UniqueConstraint("order_id", "slot"),
        CheckConstraint(
            "(status='unused' AND slot IS NULL) OR (status='used' AND slot BETWEEN 1 AND 10 AND slot IS NOT NULL AND quarantine=0)"
        ),
        CheckConstraint(
            "(status='unused' AND order_id IS NULL AND buyer_id IS NULL AND used_at IS NULL) OR "
            "(status='used' AND order_id IS NOT NULL AND buyer_id IS NOT NULL AND used_at IS NOT NULL)"
        ),
    )


class Withdrawal(Base):
    """An immutable local withdrawal, separate from confirmed platform sales."""

    __tablename__ = "withdrawals"
    card_id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[str | None] = mapped_column(unique=True)
    action: Mapped[str]
    at: Mapped[float] = mapped_column(default=time.time)
    __table_args__ = (
        CheckConstraint(
            "(action='manual' AND order_id IS NOT NULL) OR "
            "(action='void' AND order_id IS NULL)"
        ),
    )


class OrderLog(Base):
    __tablename__ = "jobs"
    # 'reply:' is reserved. Platform IDs cannot contain ':'.
    order_id: Mapped[str] = mapped_column(primary_key=True)
    item_id: Mapped[str]
    buyer_id: Mapped[str]
    sku_id: Mapped[str] = mapped_column(default="")
    quantity: Mapped[int] = mapped_column(default=1)
    fee_raw: Mapped[str] = mapped_column(default="")
    fee_unit: Mapped[str] = mapped_column(default="yuan")
    unit_cents: Mapped[int | None]
    paid_cents: Mapped[int | None]
    mode: Mapped[str]
    body: Mapped[str]
    status: Mapped[str]
    attempts: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[float] = mapped_column(default=time.time, index=True)
    due: Mapped[float]
    finished_at: Mapped[float | None]
    __table_args__ = (Index("due_jobs", "status", "due"),)


class ProductCost(Base):
    __tablename__ = "product_costs"
    item_id: Mapped[str] = mapped_column(primary_key=True)
    sku_id: Mapped[str] = mapped_column(primary_key=True)
    cents: Mapped[int]


class SaleFact(Base):
    """Immutable unit cost at intake and first successful delivery time."""

    __tablename__ = "sale_facts"
    order_id: Mapped[str] = mapped_column(primary_key=True)
    unit_cost: Mapped[int | None]
    sent_at: Mapped[float | None] = mapped_column(index=True)


class ServiceCase(Base):
    __tablename__ = "service_cases"
    order_id: Mapped[str] = mapped_column(primary_key=True)
    signal: Mapped[str]
    continuous: Mapped[bool] = mapped_column(default=True)
    state: Mapped[str]
    version: Mapped[int]
    refund_cents: Mapped[int]
    updated_at: Mapped[float]
    __table_args__ = (
        Index("case_state", "state", "updated_at"),
        CheckConstraint("refund_cents>=0 AND version>0"),
    )


class CaseEntry(Base):
    __tablename__ = "case_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[str]
    version: Mapped[int]
    at: Mapped[float]
    action: Mapped[str]
    refund_cents: Mapped[int]
    memo: Mapped[str]
    __table_args__ = (UniqueConstraint("order_id", "version"),)


class AutoReplyRule(Base):
    __tablename__ = "replies"
    id: Mapped[int] = mapped_column(primary_key=True)
    keyword: Mapped[str]
    match: Mapped[str]
    answer: Mapped[str]
    enabled: Mapped[bool] = mapped_column(default=True)
    __table_args__ = (UniqueConstraint("keyword", "match"),)


class History(Base):
    """Only fixed action codes, counts and local identifiers. Never store payloads."""

    __tablename__ = "history"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[float] = mapped_column(default=time.time)
    action: Mapped[str]
    order_id: Mapped[str | None]
    item_id: Mapped[str | None]
    count: Mapped[int | None]
    __table_args__ = (Index("history_by_order", "order_id", "id"),)


def record(s, action, *, order=None, item=None, count=None):
    s.add(History(action=action, order_id=order, item_id=item, count=count))


# Triggers cover bulk changes (restock, account stop and startup recovery) too.
async def install_history(conn):
    for name, operation, condition in [
        ("received", "INSERT", "NEW.status <> 'ignored'"),
        ("transition", "UPDATE OF status", "NEW.status <> OLD.status"),
    ]:
        await conn.exec_driver_sql(f"""
          CREATE TRIGGER IF NOT EXISTS history_{name} AFTER {operation} ON jobs
          WHEN {condition}
          BEGIN
            INSERT INTO history(at,action,order_id,item_id)
            VALUES ((julianday('now')-2440587.5)*86400,'job.'||NEW.status,NEW.order_id,NEW.item_id);
          END
        """)


async def install_sales(conn, first):
    # A later manual archive must neither erase a sale nor shift it to another day.
    await conn.exec_driver_sql("""
        CREATE TRIGGER IF NOT EXISTS record_sale AFTER UPDATE OF status ON jobs
        WHEN NEW.status='sent' AND OLD.status<>'sent' AND NEW.mode IN ('card','fixed')
        BEGIN
            INSERT INTO sale_facts(order_id,sent_at)
            VALUES(NEW.order_id,coalesce(NEW.finished_at,(julianday('now')-2440587.5)*86400))
            ON CONFLICT(order_id) DO UPDATE SET sent_at=excluded.sent_at WHERE sale_facts.sent_at IS NULL;
        END
    """)
    if first:
        await conn.exec_driver_sql("""
            INSERT OR IGNORE INTO sale_facts(order_id,sent_at)
            SELECT order_id,finished_at FROM jobs WHERE status='sent' AND mode IN ('card','fixed') AND finished_at IS NOT NULL
        """)
    await conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS consumption ON cards(used_at) WHERE used_at IS NOT NULL"
    )


class Notice(Base):
    __tablename__ = "notices"
    id: Mapped[int] = mapped_column(primary_key=True)
    message: Mapped[str]
    status: Mapped[str]
    created_at: Mapped[float] = mapped_column(default=time.time)
    due: Mapped[float] = mapped_column(default=time.time)
    attempts: Mapped[int] = mapped_column(default=0)
    __table_args__ = (Index("due_notices", "status", "due"),)


async def stock(s, item_id, sku_id=""):
    return await s.scalar(
        select(func.count())
        .select_from(CardKey)
        .where(
            CardKey.item_id == item_id,
            CardKey.sku_id == sku_id,
            CardKey.quarantine == 0,
            CardKey.status == "unused",
        )
    )


class Database:
    def __init__(self, config: Config):
        self.config = config
        self.root = config.data_dir / (
            "mock" if config.mock else "web" if config.direct else "live"
        )
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.engine = create_async_engine(
            URL.create("sqlite+aiosqlite", database=str(self.root / "store.db")),
            hide_parameters=True,
            connect_args={"timeout": 15},
        )
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)

        @event.listens_for(self.engine.sync_engine, "connect")
        def setup(connection, _):
            cur = connection.cursor()
            cur.execute("PRAGMA busy_timeout=15000")
            cur.execute("PRAGMA synchronous=FULL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    @asynccontextmanager
    async def write(self):
        async with self.session() as s:
            try:
                await s.execute(text("BEGIN IMMEDIATE"))
                yield s
                await s.commit()
            except BaseException:
                await s.rollback()
                raise

    def seal(self, value):
        return self.cipher.encrypt(value.encode()).decode() if value else ""

    def open(self, value):
        return self.cipher.decrypt(value.encode()).decode() if value else ""

    def fingerprint(self, value):
        return hmac.new(self.key, value.encode(), hashlib.sha256).hexdigest()

    async def preview_cards(self, s, values):
        unique = list(dict.fromkeys(values))
        ids = [self.fingerprint(x) for x in unique]
        existing = 0
        for start in range(0, len(ids), 400):
            existing += len(
                set(
                    await s.scalars(
                        select(CardKey.fingerprint)
                        .where(CardKey.fingerprint.in_(ids[start : start + 400]))
                        .union(
                            select(RecoveryBlock.value).where(
                                RecoveryBlock.kind == "card",
                                RecoveryBlock.value.in_(ids[start : start + 400]),
                            )
                        )
                    )
                )
            )
        return {
            "total": len(values),
            "new": len(ids) - existing,
            "in_file": len(values) - len(ids),
            "in_db": existing,
        }

    async def add_cards(self, s, item, values, sku_id=""):
        rows = [
            dict(
                item_id=item,
                sku_id=sku_id,
                secret=self.seal(value),
                fingerprint=self.fingerprint(value),
            )
            for value in dict.fromkeys(values)
        ]
        blocked = set()
        for start in range(0, len(rows), 400):
            blocked.update(
                await s.scalars(
                    select(RecoveryBlock.value).where(
                        RecoveryBlock.kind == "card",
                        RecoveryBlock.value.in_(
                            [r["fingerprint"] for r in rows[start : start + 400]]
                        ),
                    )
                )
            )
        rows = [r for r in rows if r["fingerprint"] not in blocked]
        if not rows:
            return 0
        before = await stock(s, item, sku_id)
        await s.execute(
            insert(CardKey).on_conflict_do_nothing(index_elements=["fingerprint"]), rows
        )
        remaining = await stock(s, item, sku_id)
        rule = await s.get(ProductRule, (item, sku_id))
        if remaining >= rule.threshold:
            rule.low = False
        if remaining > before:
            record(s, "cards.import", item=item, count=remaining - before)
            # Do not wake every backlogged order on a small replenishment.
            waiting = await s.scalars(
                select(OrderLog)
                .where(
                    OrderLog.item_id == item,
                    OrderLog.sku_id == sku_id,
                    OrderLog.status == "empty",
                    OrderLog.quantity <= remaining,
                )
                .order_by(OrderLog.created_at, OrderLog.order_id)
                .limit(remaining)
            )
            budget = remaining
            for job in waiting:
                if job.quantity <= budget:
                    job.status = "queued"
                    budget -= job.quantity
                if not budget:
                    break
        return remaining - before

    async def recover_dispatch(self, s, account, *, disarm=False):
        """Resolve interrupted writes only when the previous dispatcher is gone."""
        # A previous process may have sent successfully before crashing.
        res = await s.execute(
            update(OrderLog).where(OrderLog.status == "sending").values(status="review")
        )
        accepted = await s.execute(
            update(OrderLog).where(OrderLog.status == "im_ack").values(status="im_only")
        )
        if self.config.direct and (disarm or accepted.rowcount or res.rowcount):
            # Crash while a remote write may be in flight. Restoring a
            # database flag must not arm the rest of the queue.
            await s.execute(update(WebBinding).values(since=0, baseline="[]"))
            await s.execute(
                update(OrderLog)
                .where(OrderLog.status.in_(("queued", "unmapped", "empty")))
                .values(status="held")
            )
            record(s, "web.interrupted")
        if accepted.rowcount:
            s.add(
                Notice(
                    message=f"有 {accepted.rowcount} 笔私信已受理，平台发货待核实，禁止重发",
                    status="local" if account.channel == "off" else "pending",
                )
            )
        if res.rowcount:
            s.add(
                Notice(
                    message=f"上次中断，有 {res.rowcount} 笔发送结果待核对",
                    status="local" if account.channel == "off" else "pending",
                )
            )
        return bool(res.rowcount or accepted.rowcount)

    async def start(self):
        self.lock_file = (self.root / "worker.lock").open("a")
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("同一数据目录只允许一个进程运行") from None
        path = self.root / "data.key"
        if self.config.data_key:
            self.key = self.config.data_key.encode()
        else:
            if not path.exists():
                if (self.root / "store.db").exists():
                    raise RuntimeError("数据库已存在，缺少原 DATA_KEY 或 data.key")
                with os.fdopen(
                    os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
                ) as f:
                    f.write(Fernet.generate_key())
            self.key = path.read_bytes().strip()
        self.cipher = Fernet(self.key)
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
            await verify_existing_schema(conn)
            await migrate(conn, self)
            first = not (
                await conn.exec_driver_sql("PRAGMA table_info(sale_facts)")
            ).first()
            await conn.run_sync(Base.metadata.create_all)
            await install_sales(conn, first)
            await install_history(conn)
            await finalize_schema(conn)
        async with self.write() as s:
            if not await s.get(SyncState, 1):
                s.add(SyncState(id=1))
            account = await s.get(Account, 1)
            if account:
                if self.open(account.check_key) != "harvey":
                    raise RuntimeError("密钥不匹配")
                await self.recover_dispatch(s, account)
                return
            s.add(Account(id=1, check_key=self.seal("harvey")))
            if self.config.mock:
                s.add_all(
                    [
                        ProductRule(
                            item_id="demo-card",
                            title="演示激活码",
                            mode="card",
                            template=self.seal(
                                "感谢购买，您的激活码为 {card}，请妥善保管。"
                            ),
                        ),
                        ProductRule(
                            item_id="demo-guide",
                            title="入门教程",
                            mode="fixed",
                            template=self.seal(
                                "感谢购买，教程地址 https://example.com/guide"
                            ),
                        ),
                        AutoReplyRule(
                            keyword="怎么发货",
                            match="contains",
                            answer=self.seal("付款后将通过订单消息自动发货。"),
                        ),
                        AutoReplyRule(
                            keyword="在吗",
                            match="exact",
                            answer=self.seal("在的，请问想了解哪款商品？"),
                        ),
                    ]
                )
                await s.flush()
                await self.add_cards(
                    s, "demo-card", [f"DEMO-ONLY-{i:04d}" for i in range(1, 6)]
                )

    async def stop(self):
        await self.engine.dispose()
        if hasattr(self, "lock_file"):
            self.lock_file.close()


async def verify_existing_schema(conn):
    """Validate user_version and existing table layout before running any DDL."""
    version = (await conn.exec_driver_sql("PRAGMA user_version")).scalar() or 0
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库结构版本 {version} 高于当前程序支持版本 {SCHEMA_VERSION}，禁止降级读写"
        )
    if version not in COMPATIBLE_SCHEMA_VERSIONS:
        raise RuntimeError(f"未知数据库结构版本 {version}，停止启动")
    tables = {
        r[0]
        for r in await conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if not tables:
        return
    core = {
        "account": {"id", "check_key"},
        "products": {"item_id", "title", "mode", "template"},
        "cards": {"id", "item_id", "secret", "fingerprint", "status"},
        "jobs": {"order_id", "item_id", "buyer_id", "mode", "body", "status"},
        "replies": {"id", "keyword", "match", "answer"},
        "notices": {"id", "message", "status"},
    }
    if not set(core) <= tables:
        raise RuntimeError("数据库缺少核心业务表，拒绝自动建表覆盖")
    cols_by_table = {}
    for name, expected_cols in core.items():
        cols = {
            r[1] for r in await conn.exec_driver_sql(f"PRAGMA table_info({name})")
        }
        if not expected_cols <= cols:
            raise RuntimeError(f"业务表 {name} 结构异常，停止迁移")
        cols_by_table[name] = cols
    if "sku_id" in cols_by_table["products"] and (
        "quarantine" not in cols_by_table["cards"]
        or not {"sku_id", "quantity"} <= cols_by_table["jobs"]
    ):
        raise RuntimeError("数据库表结构不完整或与版本不一致")


async def finalize_schema(conn):
    tables = {
        r[0]
        for r in await conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if not set(Base.metadata.tables) <= tables:
        raise RuntimeError("数据库迁移后表结构不完整")
    await conn.exec_driver_sql(f"PRAGMA user_version={SCHEMA_VERSION}")


async def migrate(conn, db):
    """Rebuild only legacy tables whose uniqueness constraints need to change."""
    info = await conn.exec_driver_sql("PRAGMA table_info(products)")
    names = {r[1] for r in info}
    if not names or "sku_id" in names:
        return
    check = (
        await conn.exec_driver_sql("SELECT check_key FROM account WHERE id=1")
    ).scalar()
    if not check or db.open(check) != "harvey":
        raise RuntimeError("密钥不匹配，取消升级")
    await asyncio.to_thread(backup_store.create, db, "upgrade")
    # SQLite DDL is inside the explicit BEGIN IMMEDIATE above. Index names
    # are global, so release the legacy index before creating the new pool.
    await conn.exec_driver_sql("DROP INDEX IF EXISTS pool")
    for table in (ProductRule.__table__, CardKey.__table__):
        await conn.exec_driver_sql(
            f"ALTER TABLE {table.name} RENAME TO old_{table.name}"
        )
        await conn.run_sync(table.create)
    enabled = "enabled" if db.config.mock else "0"
    await conn.exec_driver_sql(f"""INSERT INTO products (item_id,sku_id,title,mode,template,threshold,enabled,low,max_qty,fee_unit)
        SELECT item_id,'',title,mode,template,threshold,{enabled},low,1,'yuan' FROM old_products""")
    await conn.exec_driver_sql("""INSERT INTO cards(id,item_id,sku_id,slot,quarantine,secret,fingerprint,status,order_id,buyer_id,used_at)
        SELECT id,item_id,'',CASE WHEN status='used' THEN 1 ELSE NULL END,0,secret,fingerprint,status,order_id,buyer_id,used_at FROM old_cards""")
    for table in ("products", "cards"):
        await conn.exec_driver_sql(f"DROP TABLE old_{table}")
    for definition in (
        "sku_id TEXT NOT NULL DEFAULT ''",
        "quantity INTEGER NOT NULL DEFAULT 1",
        "fee_raw TEXT NOT NULL DEFAULT ''",
        "fee_unit TEXT NOT NULL DEFAULT 'yuan'",
        "unit_cents INTEGER",
        "paid_cents INTEGER",
    ):
        await conn.exec_driver_sql("ALTER TABLE jobs ADD COLUMN " + definition)
    if not db.config.mock:
        await conn.exec_driver_sql(
            "UPDATE jobs SET status='held' WHERE status IN ('queued','empty','unmapped')"
        )
        if (await conn.exec_driver_sql("PRAGMA table_info(web_binding)")).first():
            await conn.exec_driver_sql("UPDATE web_binding SET since=0,baseline='[]'")
