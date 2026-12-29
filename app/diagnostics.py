"""Allow-listed structural reports. Never keep a response body or account identifiers."""

import time
from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import defer

from .database import ProductRule
from .goofish_transport import NUMERIC, SOLD, WebError, decode
from .sold_orders import KNOWN_STATES, REVIEW_STATUS, exclusion, read_page, status_code
from .terms import REASONS, cents, sku, terms_error

FIELDS = (
    "bizOrderId",
    "auctionId",
    "buyerId",
    "sellerId",
    "orderStatus",
    "orderStatusMsg",
    "createTime",
    "buyAmount",
    "totalFee",
    "currency",
    "currencyCode",
    "actualPay",
    "actualPayFee",
    "payment",
    "paidAmount",
    "payFee",
    "skuInfo",
    "skuId",
    "fastRefund",
    "isRefund",
    "inRefund",
    "refundStatus",
    "refundAmount",
    "refundId",
    "refundFee",
    "refundInfo",
    "refundStatusMsg",
    "afterSaleStatus",
)


async def policies(db):
    async with db.session() as s:
        return {
            (r.item_id, r.sku_id): r
            for r in await s.scalars(
                select(ProductRule).options(defer(ProductRule.template))
            )
        }


def reason_for(row, rules, seller, since):
    reason = exclusion(row, seller, since, detailed=True)
    if reason:
        return reason
    rule = rules.get((str(row["auctionId"]), sku(row)))
    qty = int(row["buyAmount"])
    error = terms_error(rule, qty, str(row["totalFee"]), real=True)
    if error in ("mismatch", "amount") and rule and rule.unit_cents:
        try:
            other = "yuan" if rule.fee_unit == "fen" else "fen"
            if cents(row["totalFee"], other) == qty * rule.unit_cents:
                return "总额仅按另一单位匹配，请核对元与分"
        except ValueError:
            pass
    return REASONS.get(error, "")


def report(
    rows, rules, *, seller="", since=0, baseline=(), failure="", zero_verified=False
):
    fields = {k: Counter() for k in FIELDS}
    reasons = Counter()
    variants = Counter()
    detail = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            row = {}
        for name, counts in fields.items():
            val = row.get(name)
            kind = (
                "缺失"
                if name not in row
                else "空"
                if val is None
                else "布尔"
                if isinstance(val, bool)
                else "字符串"
                if isinstance(val, str)
                else "嵌套"
                if isinstance(val, (list, dict))
                else "数字"
            )
            counts[kind] += 1
        variant = sku(row)
        label = "不明确" if variant is None else "单一 SKU" if variant else "无规格"
        variants[label] += 1
        code = status_code(row)
        # An offline sample has no authenticated identity. Only check internal consistency.
        owner = seller or str(row.get("sellerId", ""))
        reason = (
            "卖家标识无效"
            if owner and not NUMERIC.fullmatch(owner)
            else REVIEW_STATUS
            if code not in KNOWN_STATES
            else "开启前已有订单"
            if str(row.get("bizOrderId")) in baseline
            else reason_for(row, rules, owner, since)
        )
        reason = reason or ("整页已拦截" if failure else "字段与规则相符")
        reasons[reason] += 1
        if i <= 10:
            detail.append({"row": i, "spec": label, "reason": reason, "status": code})
    return {
        "at": time.time(),
        "total": len(rows),
        "failure": failure,
        "zero_verified": zero_verified,
        "review_count": reasons[REVIEW_STATUS],
        "fields": fields,
        "reasons": reasons,
        "variants": variants,
        "detail": detail,
    }


def unpack(text):
    try:
        obj = decode(text)
    except (ValueError, RecursionError, OverflowError):
        raise ValueError("JSON 无效、字段重复或嵌套过深") from None
    return validate_page(obj)


def validate_page(obj):
    if not isinstance(obj, dict):
        raise ValueError("需要单页已售订单 JSON 对象")
    page = obj.get("data", obj)
    failure = ""
    if "data" in obj and (
        obj.get("api") != SOLD
        or not isinstance(obj.get("ret"), list)
        or not obj["ret"]
        or not all(
            isinstance(v, str) and v.split("::", 1)[0] == "SUCCESS" for v in obj["ret"]
        )
        or not isinstance(page, dict)
        or page.get("error")
        or page.get("url")
        or page.get("needVerify")
        or str(page.get("success", True)).lower() not in ("true", "1")
    ):
        failure = "接口标识、权限或业务回执未通过"
    try:
        batch, more = read_page(page, 1)
        if more and len(batch) != 10:
            raise WebError("非末页不足十笔，不能按固定步长翻页")
    except WebError as exc:
        failure = failure or str(exc)
    rows = page.get("items") if isinstance(page, dict) else []
    if not isinstance(rows, list):
        rows = []
    if len(rows) > 10:
        raise ValueError("每次仅支持一页，最多 10 行")
    return page, rows, failure


def analyze(text, rules):
    _, rows, failure = unpack(text)
    return report(rows, rules, failure=failure)
