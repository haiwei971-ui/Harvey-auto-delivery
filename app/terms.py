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


# Restrict traversal to documented trade containers. Arbitrary metadata and
# free text never become evidence. Check *every* alias, including collisions.
_CONTAINERS = {"iteminfo", "auctioninfo", "attributes", "attrs", "skuinfo", "sku"}
_MULTI = {
    "items",
    "orderitems",
    "suborders",
    "suborderlist",
    "itemlist",
    "skulist",
    "skuids",
}
_PAYMENTS = {"actualpay", "actualpayfee", "payment", "paidamount", "payfee", "totalfee"}
_FALSE = {"0", "false", "no"}


def evidence_parts(row, depth=0):
    """Walk only known trade containers. Invalid child shapes fail closed."""
    if depth > 4 or not isinstance(row, dict):
        yield None
        return
    yield row
    for name, value in row.items():
        key = name.replace("_", "").lower()
        if key not in _CONTAINERS or value is None:
            continue
        if key in {"sku", "skuinfo"} and value in ("", [], {}):
            continue
        yield from evidence_parts(value, depth + 1)


def trade_fields(row):
    for part in evidence_parts(row):
        if part is None:
            raise ValueError("商品结构不明确")
        for name, value in part.items():
            yield name.replace("_", "").lower(), value


def sku(row):
    """Return an explicit SKU, empty for no variation, None on conflict."""
    identities = set()
    has_spec = denies_spec = False
    try:
        for key, value in trade_fields(row):
            if value in (None, "", [], {}):
                continue
            if key in ("sku", "skuinfo") and not isinstance(value, dict):
                return None
            if key in _MULTI:
                return None
            if (
                key in ("pricetype", "idletradetype")
                and str(value).strip().upper() == "BARGAIN"
            ):
                return None
            if key in ("isbargain", "issku", "ismultisku", "skuid"):
                if str(value).strip().lower() in _FALSE:
                    # A single SKU can legitimately have isMultiSku=false.
                    denies_spec |= key in ("issku", "skuid")
                    continue
                if key == "isbargain":
                    return None
                if key == "skuid":
                    if not re.fullmatch(r"[1-9][0-9]{0,39}", str(value)):
                        return None
                    identities.add(str(value))
                    continue
            if key.startswith(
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
    except ValueError:
        return None
    if not identities:
        return None if has_spec else ""
    return identities.pop() if len(identities) == 1 and not denies_spec else None


def line_error(row):
    """Compare independent evidence on first read and on final verification."""
    qty = str(row.get("buyAmount"))
    try:
        total = cents(row.get("totalFee"))
        for key, value in trade_fields(row):
            if key in ("buyamount", "quantity", "buynum", "qty") and str(value) != qty:
                return "商品或数量信息冲突"
            if key in ("itemid", "auctionid") and str(value) != str(
                row.get("auctionId")
            ):
                return "商品或数量信息冲突"
            if key in ("currency", "currencycode") and str(value).upper() not in (
                "CNY",
                "RMB",
                "156",
            ):
                return "非人民币订单"
            if key in _PAYMENTS and cents(value) != total:
                return "订单金额字段冲突"
    except ValueError:
        return "金额异常或结构不明确"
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
