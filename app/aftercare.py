"""Platform evidence and human decisions. Never initiate a refund or return a card."""

import time

from sqlalchemy import select

from .database import (
    Account,
    CaseEntry,
    Notice,
    OrderCheck,
    OrderLog,
    ServiceCase,
    record,
)
from .sold_orders import refund_clear, same_record
from .terms import cents, money, same_terms

SIGNALS = {
    "refund_reported": "平台提示退款成功，金额待核实",
    "refunding": "退款或售后处理中",
    "closed": "交易已关闭",
    "unclear": "售后证据不完整",
    "identity": "订单身份冲突",
    "terms": "规格、数量或金额异常",
    "unknown_im": "私信送达待查",
    "elsewhere": "平台已有其他发货记录",
    "manual": "人工登记",
}
ACTIONS = {
    "investigate": "开始核查",
    "record_refund": "登记累计退款",
    "resolve": "完成核查",
    "reopen": "重新核查",
}
LABELS = {"open": "待核查", "working": "处理中", "resolved": "已结案"}
WAITING = {"queued", "empty", "unmapped"}


def refund_signal(row):
    msg = str(row.get("orderStatusMsg") or "")
    if msg.strip() in (
        "退款成功",
        "已退款",
        "交易关闭，退款成功",
        "退款成功，交易关闭",
        "退款完成",
    ):
        return "refund_reported"
    if str(row.get("orderStatus")) == "6":
        return "closed"
    if refund_clear(row):
        return ""
    if any(
        tag in msg for tag in ("退款", "退货", "售后", "纠纷", "仲裁", "维权")
    ) or any(
        str(row.get(k)).lower() in ("1", "true", "yes")
        for k in ("fastRefund", "inRefund", "isRefund")
    ):
        return "refunding"
    return "unclear"


def signal(job, row, seller, result=""):
    if not row:
        return ""
    if not same_record(row, seller, job.order_id, job.item_id, job.buyer_id):
        return "identity"
    return refund_signal(row) or (result if result in SIGNALS else "")


def append(s, case, action, memo=""):
    case.version += 1
    case.updated_at = time.time()
    s.add(
        CaseEntry(
            order_id=case.order_id,
            version=case.version,
            at=case.updated_at,
            action=action,
            refund_cents=case.refund_cents,
            memo=memo,
        )
    )
    record(s, "case." + action, order=case.order_id)


def create(s, key, reason):
    case = ServiceCase(
        order_id=key, version=0, state="open", signal=reason, refund_cents=0
    )
    s.add(case)
    return case


def observe(s, job, reason, case):
    if not reason or (case and case.signal == reason and case.continuous):
        return case, False
    if not case:
        case = create(s, job.order_id, reason)
    case.state = "open"
    case.continuous = True
    case.signal = reason
    append(s, case, reason)
    return case, True


async def before_hold(db, key, row, seller):
    """Catch a change inside the chat/consign window even before the next full scan."""
    async with db.write() as s:
        job = await s.get(OrderLog, key)
        if not job:
            return
        # Never commit a new case while leaving pre-dispatch work runnable.
        waiting = job.status in WAITING
        if waiting:
            job.status = "held"
            record(s, "preflight.failed", order=key, item=job.item_id)
        reason = signal(
            job, row, seller, "terms" if row and not same_terms(row, job) else ""
        )
        _, changed = observe(s, job, reason, await s.get(ServiceCase, key))
        if waiting or changed:
            a = await s.get(Account, 1)
            s.add(
                Notice(
                    message=(
                        "订单售后 · " + SIGNALS[reason] + "，请核对"
                        if reason
                        else "订单核验未通过，已暂停此单，请核对"
                    ),
                    status="pending" if a.channel != "off" else "local",
                )
            )


def summary(case):
    if not case:
        return None
    return {
        "version": case.version,
        "state": case.state,
        "label": LABELS[case.state],
        "reason": SIGNALS[case.signal],
        "signal": case.signal,
        "updated_at": case.updated_at,
        "refund": money(case.refund_cents),
    }


async def details(s, db, key):
    case = await s.get(ServiceCase, key)
    if not case:
        return None
    rows = await s.scalars(
        select(CaseEntry)
        .where(CaseEntry.order_id == key)
        .order_by(CaseEntry.version.desc())
        .limit(40)
    )
    return {
        **summary(case),
        "entries": [
            {
                "version": r.version,
                "at": r.at,
                "action": ACTIONS.get(r.action, SIGNALS.get(r.action, "核查")),
                "refund": money(r.refund_cents),
                "memo": db.open(r.memo),
            }
            for r in rows
        ],
    }


def close(s, case, job, check, memo=""):
    case.state = "resolved"
    if check:
        check.attention = False
    if job.status in {"held", "review", "im_only"}:
        job.status = "confirmed"
        job.finished_at = time.time()
    append(s, case, "resolve", memo)


async def update(s, db, data):
    job = await s.get(OrderLog, data.order_id)
    if not job or job.mode == "reply" or job.status in {"ignored", "sending", "im_ack"}:
        raise ValueError("当前订单不能登记售后")
    case = await s.get(ServiceCase, job.order_id)
    if data.version != (case.version if case else 0):
        raise ValueError("售后记录已更新，请重新打开订单")
    if not case and data.action != "investigate":
        raise ValueError("请先建立核查记录")
    if case and ((case.state == "resolved") != (data.action == "reopen")):
        raise ValueError("请先核对当前售后状态")
    if data.action != "record_refund" and data.refund:
        raise ValueError("仅登记退款时可填写金额")
    if not case:
        case = create(s, job.order_id, "manual")
    if data.action == "record_refund":
        value = cents(data.refund)
        if (
            not job.unit_cents
            or job.paid_cents != job.unit_cents * job.quantity
            or not case.refund_cents < value <= job.paid_cents
        ):
            raise ValueError("累计退款须大于已登记额且不超过已核实实付额")
        case.refund_cents = value
    if job.status in WAITING:
        job.status = "held"
    memo = db.seal(data.memo)
    if data.action == "resolve":
        close(s, case, job, await s.get(OrderCheck, job.order_id), memo)
    else:
        case.state = "working"
        append(s, case, data.action, memo)
    return summary(case)
