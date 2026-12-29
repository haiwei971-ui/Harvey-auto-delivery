"""Compare a bounded seller snapshot against local evidence, without remote writes."""

import time

from sqlalchemy import select

from . import aftercare
from .database import (
    Account,
    Notice,
    OrderCheck,
    OrderLog,
    ServiceCase,
    SyncState,
    record,
)
from .sold_orders import eligible, refund_clear, same_record, shipped
from .terms import same_terms

WAITING = ("queued", "empty", "unmapped")
UNCERTAIN = ("im_only", "review")
LABELS = {
    "terms": "规格、数量或金额发生变化",
    "matched": "已核实私信受理和平台发货",
    "unknown_im": "平台已发货，私信是否送达仍需人工确认",
    "elsewhere": "平台已发货，本地未确认投递",
    "identity": "买家、卖家或商品信息不一致",
    "closed": "平台订单已关闭",
    "refund": "退款或售后证据异常",
    "unverified": "平台字段不足或状态矛盾",
    "pending": "平台仍待发货，请先核对买家会话",
    "outside": "本次查询范围内未找到，不能判定是否发货",
    "held": "本地已暂停此单，请人工核实",
    "waiting": "平台仍待发货，本地尚未投递",
}


def observation(job, row, seller, since):
    if not row:
        return "outside"
    if not same_record(row, seller, job.order_id, job.item_id, job.buyer_id):
        return "identity"
    if str(row.get("orderStatus")) == "6":
        return "closed"
    if not refund_clear(row):
        return "refund"
    if not same_terms(row, job):
        return "terms"
    if shipped(row, seller, job.order_id, job.item_id, job.buyer_id):
        if job.status in ("im_only", "sent"):
            return "matched"
        return "unknown_im" if job.status == "review" else "elsewhere"
    if eligible(row, seller, since if job.status in WAITING else 0, detailed=True):
        if job.status in WAITING:
            return "waiting"
        return "held" if job.status == "held" else "pending"
    return "unverified"


def view(check):
    if not check:
        return None
    return {
        "order_id": check.order_id,
        "result": check.result,
        "label": LABELS[check.result],
        "at": check.checked_at,
        "attention": check.attention,
    }


async def compare(s, rows, seller, since, *, manual=False, only=None):
    """Caller owns the service lock and transaction. Query by id, never infer a buyer."""
    now = time.time()
    query = select(OrderLog).where(
        OrderLog.order_id.in_([only] if only else list(rows)),
        OrderLog.status.not_in(("sending", "im_ack", "ignored")),
        OrderLog.mode != "reply",
    )
    jobs = {j.order_id: j for j in await s.scalars(query)}
    if manual and not only:
        # Rotate through outstanding local uncertainties beyond this window.
        missing = await s.scalars(
            select(OrderLog)
            .outerjoin(OrderCheck, OrderCheck.order_id == OrderLog.order_id)
            .where(OrderLog.status.in_(UNCERTAIN), OrderLog.order_id.not_in(list(rows)))
            .order_by(OrderCheck.checked_at, OrderLog.created_at, OrderLog.order_id)
            .limit(100)
        )
        jobs.update((j.order_id, j) for j in missing)
    previous = {
        c.order_id: c
        for c in await s.scalars(
            select(OrderCheck).where(OrderCheck.order_id.in_(list(jobs)))
        )
    }
    cases = {
        r.order_id: r
        for r in await s.scalars(
            select(ServiceCase).where(ServiceCase.order_id.in_(list(jobs)))
        )
    }
    counts = {
        "compared": len(jobs),
        "resolved": 0,
        "flagged": 0,
        "outside": 0,
        "held": 0,
    }
    new_issues = 0
    for key, job in jobs.items():
        row = rows.get(key)
        result = observation(job, row, seller, since)
        evidence = aftercare.signal(
            job,
            row,
            seller,
            "" if job.status == "confirmed" and result == "elsewhere" else result,
        )
        if (
            not evidence
            and key in cases
            and result in {"matched", "waiting", "pending", "held", "elsewhere"}
        ):
            cases[key].continuous = False
        case, opened = aftercare.observe(s, job, evidence, cases.get(key))
        if job.status == "confirmed" and not opened:
            continue
        old = previous.get(key)
        changed = old is None or old.result != result
        # A remote shipping flag alone cannot prove an IM with a key was received.
        if job.status == "im_only" and result == "matched":
            job.status = "sent"
            job.finished_at = now
            record(s, "check.matched", order=key, item=job.item_id)
            counts["resolved"] += 1
        elif job.status in WAITING and result not in ("waiting", "outside"):
            job.status = "held"
            counts["held"] += 1
        if result == "outside":
            counts["outside"] += 1
        attention = result not in ("matched", "waiting")
        if case and case.state == "resolved" and not opened:
            attention = False
        if attention:
            counts["flagged"] += 1
            if changed or opened:
                record(s, "check." + result, order=key, item=job.item_id)
                if opened or not old or not old.attention:
                    new_issues += 1
        if not old:
            old = OrderCheck(order_id=key)
            s.add(old)
        old.result = result
        old.attention = attention
        old.checked_at = now
    if new_issues:
        account = await s.get(Account, 1)
        s.add(
            Notice(
                message=f"订单对账 · 新增 {new_issues} 笔需核对，请检查工作台，勿重复发货",
                status="local" if account.channel == "off" else "pending",
            )
        )
    if manual:
        record(
            s,
            "check.batch" if not only else "check.single",
            order=only,
            count=len(jobs),
        )
    (await s.get(SyncState, 1)).last_check = now
    return counts
