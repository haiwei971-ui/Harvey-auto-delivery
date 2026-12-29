"""Exact trade terms for one order line. No float arithmetic or SKU fallback."""

import re
from decimal import Decimal

MAX_QTY = 10


def cents(value, unit="yuan"):
    if type(value) not in (str, int, Decimal) or unit not in ("yuan", "fen"):
        raise ValueError("金额单位或格式无效")
    raw = str(value)
    if not re.fullmatch(
        r"(?:0|[1-9][0-9]{0,10})" + (r"(?:\.[0-9]{1,2})?" if unit == "yuan" else ""),
        raw,
    ):
        raise ValueError("金额须为正数，元最多两位小数，分必须为整数")
    value = int(Decimal(raw) * (100 if unit == "yuan" else 1))
    if value <= 0:
        raise ValueError("金额须大于零")
    return value


def money(value):
    return f"{value // 100}.{value % 100:02d}" if value is not None else ""


def terms_error(rule, qty, amount, *, real):
    if not rule or not rule.enabled:
        return "unmapped"
    if not 1 <= qty <= rule.max_qty or (qty > 1 and rule.mode != "card"):
        return "quantity"
    if rule.unit_cents is None:
        return "price" if real or rule.sku_id or qty != 1 else ""
    try:
        paid = cents(amount, rule.fee_unit)
    except ValueError:
        return "amount"
    return "" if paid == qty * rule.unit_cents else "mismatch"


REASONS = {
    "unmapped": "没有启用的精确规则",
    "quantity": "超出规则允许数量",
    "price": "未设置单价",
    "amount": "缺少金额或金额单位不符",
    "mismatch": "实付总额与单价乘数量不符",
}


def sku(row):
    """Return the one explicit SKU id, empty for no variation, None if ambiguous."""
    identities = set()
    has_spec = False
    for name in (
        "items",
        "orderItems",
        "subOrders",
        "subOrderList",
        "itemList",
        "skuList",
    ):
        if row.get(name) not in (None, [], {}, ""):
            return None
    for part in (
        row,
        row.get("itemInfo"),
        row.get("auctionInfo"),
        row.get("attributes"),
        row.get("attrs"),
    ):
        if part is None:
            continue
        if not isinstance(part, dict):
            return None
        if (
            str(part.get("priceType", "")).upper() == "BARGAIN"
            or str(part.get("idleTradeType", "")).upper() == "BARGAIN"
        ):
            return None
        for name, v in part.items():
            k = name.replace("_", "").lower()
            if v in (None, "", [], {}):
                continue
            if k in ("isbargain", "issku", "ismultisku", "skuid") and str(
                v
            ).strip().lower() in ("0", "false", "no"):
                continue
            if k == "isbargain":
                return None
            if k == "skuid":
                identities.add(str(v))
            elif k.startswith(
                (
                    "sku",
                    "spec",
                    "issku",
                    "ismultisku",
                    "propname",
                    "propvalue",
                    "propertyname",
                    "propertyvalue",
                )
            ):
                has_spec = True
                if k in ("skuinfo", "sku") and not isinstance(v, dict):
                    return None
                if k in ("skuinfo", "sku") and isinstance(v, dict):
                    if any(
                        v.get(key)
                        for key in ("skuList", "skuIds", "subOrders", "items")
                    ):
                        return None
                    identities.update(
                        str(v[key]) for key in ("skuId", "sku_id") if key in v
                    )
                if k in ("skulist", "skuids"):
                    return None
    if not identities:
        return None if has_spec else ""
    if len(identities) != 1:
        return None
    result = identities.pop()
    return result if re.fullmatch(r"[1-9][0-9]{0,39}", result) else None


def evidence_parts(row):
    """Check the same optional containers for refund, amount and quantity conflicts."""
    yield row
    for name in ("itemInfo", "auctionInfo", "attributes", "attrs", "skuInfo", "sku"):
        value = row.get(name)
        if value is None or (name == "sku" and value in ({}, [], "")):
            continue
        yield value
        if isinstance(value, dict):
            for nested in ("skuInfo", "sku"):
                child = value.get(nested)
                if child not in (None, {}, [], ""):
                    yield child


def line_error(row):
    """Reject contradictory independent evidence even on final shipped reads."""
    qty = str(row.get("buyAmount"))
    try:
        total = cents(row.get("totalFee"))
    except ValueError:
        return "金额异常或缺失"
    for part in evidence_parts(row):
        if part is None:
            continue
        if not isinstance(part, dict):
            return "商品结构不明确"
        if any(
            str(part[key]) != qty
            for key in ("buyAmount", "quantity", "buyNum")
            if key in part
        ) or any(
            str(part[key]) != str(row.get("auctionId"))
            for key in ("itemId", "auctionId")
            if key in part
        ):
            return "商品或数量信息冲突"
        if any(
            str(part[k]).upper() not in ("CNY", "RMB", "156")
            for k in ("currency", "currencyCode")
            if k in part
        ):
            return "非人民币订单"
        for name in (
            "actualPay",
            "actualPayFee",
            "payment",
            "paidAmount",
            "payFee",
            "totalFee",
        ):
            if name not in part:
                continue
            try:
                if cents(part[name]) != total:
                    return "订单金额字段冲突"
            except ValueError:
                return "金额异常或缺失"
    return ""


def same_terms(row, job):
    if (
        not row
        or line_error(row)
        or sku(row) != job.sku_id
        or str(row.get("buyAmount")) != str(job.quantity)
    ):
        return False
    # An unbound job has no unit yet. Retain its raw evidence until an
    # explicit binding validates both the price and the unit.
    if job.status == "unmapped" and job.paid_cents is None:
        return str(row.get("totalFee")) == job.fee_raw
    try:
        return cents(row.get("totalFee"), job.fee_unit) == job.paid_cents
    except ValueError:
        return False
