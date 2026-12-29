"""Strict decoding of the personal seller's flat v5 sold-list response."""

import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .goofish_transport import NUMERIC, WebError


class PageOverlap(Exception):
    """An identical row moved between pages during this scan."""


def read_page(res, page):
    if not isinstance(res, dict):
        raise WebError("已售订单结构异常")
    flag = str(res.get("nextPage", "")).strip().lower()
    total = str(res.get("totalCount", "")).strip()
    if "totalCount" in res and not re.fullmatch(r"[0-9]{1,12}", total):
        raise WebError("已售订单总数异常")
    items = res.get("items")
    if total == "0" and not flag:
        flag = "false"
    if items is None and (total == "0" or (not total and flag in {"0", "false", "no"})):
        items = []
    more = flag in {"1", "true", "yes"}
    if (
        not isinstance(items, list)
        or len(items) > 10
        or (not more and flag not in {"0", "false", "no"})
        or (not items and more)
        or (not items and page == 1 and total not in {"0", ""})
        or (items and total == "0")
    ):
        raise WebError("已售订单分页结构异常，请核对网页端")
    if total:
        received = (page - 1) * 10 + len(items)
        if (
            int(total) < received
            or (more and int(total) <= received)
            or (not more and int(total) > received)
        ):
            raise WebError("已售订单总数与分页标志冲突")
    parsed = {}
    for row in items:
        if not isinstance(row, dict) or not NUMERIC.fullmatch(
            str(row.get("bizOrderId", ""))
        ):
            raise WebError("订单格式无法识别")
        key = str(row["bizOrderId"])
        if key in parsed:
            raise WebError("同页出现重复订单，请重新检测")
        if str(row.get("orderStatus")) not in set("12345678"):
            raise WebError("发现无法识别的订单状态")
        parsed[key] = row
    return parsed, more


def created(row):
    raw = str(row.get("createTime", ""))
    raw = raw.strip()
    if re.fullmatch(r"[0-9]{10}(?:[0-9]{3})?", raw):
        return int(raw) / (1000 if len(raw) == 13 else 1)
    # Full timestamps only. A bare date or an absent zone must not be
    # interpreted using the VPS host's local clock.
    if not re.fullmatch(
        r"[0-9]{4}([-\/])[0-9]{2}\1[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?",
        raw,
    ):
        return 0
    try:
        value = datetime.fromisoformat(raw.replace("/", "-"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone(timedelta(hours=8)))
        return value.timestamp()
    except (ValueError, OverflowError, OSError):
        return 0


def same_record(row, seller, key, item, buyer):
    return (
        str(row.get("bizOrderId")) == key
        and str(row.get("auctionId")) == item
        and str(row.get("buyerId")) == buyer
        and seller != buyer
        and str(row.get("sellerId", seller)) == seller
    )


def refund_clear(row):
    keys = ("fastRefund", "inRefund", "refundStatus", "isRefund")
    present = [key for key in keys if key in row]
    return (
        bool(present)
        and all(
            str(row[key]).strip().lower() in ("0", "false", "no") for key in present
        )
        and not any(
            tag in str(row.get("orderStatusMsg") or "")
            for tag in ("退款", "退货", "售后", "关闭", "取消", "维权", "纠纷", "仲裁")
        )
    )


def payment_label(label):
    # A fragment like "已付款" can be embedded in a denial or conditional text.
    if not isinstance(label, str):
        return False
    return bool(
        re.fullmatch(
            r"(?:(?:买家)?已(?:付款|支付|付)[，,、。 ]*)?(?:等待|待|等)(?:卖家|你|您)?(?:发货|寄出)|(?:买家)?已(?:付款|支付)",
            label.strip(),
        )
    )


def shipped(row, seller, key, item, buyer):
    if (
        not row
        or not same_record(row, seller, key, item, buyer)
        or not refund_clear(row)
    ):
        return False
    # The two numeric states have distinct meanings. Do not combine a
    # completed code with a waiting-for-receipt label (or the reverse).
    labels = {
        "3": r"(?:(?:卖家)?已(?:发货|发出|寄出)[，,、。 ]*)?(?:等待|待|等)(?:买家)?(?:确认)?收货|(?:卖家)?已(?:发货|发出|寄出)",
        "4": r"交易(?:成功|完成)|(?:买家)?已(?:确认收货|收货|完成)",
    }
    label, pattern = row.get("orderStatusMsg"), labels.get(str(row.get("orderStatus")))
    return bool(
        pattern and isinstance(label, str) and re.fullmatch(pattern, label.strip())
    )


def has_variation(row):
    # Only inspect known structured fields, never product titles or chat text.
    flags = {"issku", "ismultisku", "isbargain", "skuid"}
    prefixes = ("sku", "spec", "propname", "propvalue", "propertyname", "propertyvalue")
    for part in (row, row.get("itemInfo"), row.get("auctionInfo")):
        if part is None:
            continue
        if not isinstance(part, dict):
            return True
        for name, value in part.items():
            key = name.replace("_", "").lower()
            if key in flags:
                if value is not None and str(value).strip().lower() not in {
                    "",
                    "0",
                    "false",
                    "no",
                }:
                    return True
            elif key.startswith(prefixes) and value not in (None, "", [], {}):
                return True
        if str(part.get("idleTradeType", "")).strip().upper() == "BARGAIN":
            return True
    return False


def exclusion(row, seller, since):
    if str(row.get("orderStatus")) != "2":
        return "非待发货"
    if not refund_clear(row):
        return "退款或售后状态不明确"
    if str(row.get("buyAmount")) != "1":
        return "数量不等于一或未知"
    # This edition has no SKU-specific fulfilment. Never guess which code to send.
    if has_variation(row):
        return "规格或议价订单需人工核对"
    for part in (row.get("itemInfo"), row.get("auctionInfo")):
        if part and (
            (str(part.get("buyAmount", "1")) != "1")
            or any(
                str(part[key]) != str(row.get("auctionId"))
                for key in ("itemId", "auctionId")
                if key in part
            )
        ):
            return "商品或数量信息冲突"
    if not payment_label(row.get("orderStatusMsg")):
        return "付款状态不明确"
    if not since < created(row) <= time.time() + 5:
        return "不在自动发货时间内"
    price = str(row.get("totalFee", ""))
    if not re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,4})?", price) or Decimal(price) <= 0:
        return "金额异常或缺失"
    ids = [str(row.get(k, "")) for k in ("bizOrderId", "auctionId", "buyerId")]
    if not all(NUMERIC.fullmatch(v) for v in ids) or not same_record(row, seller, *ids):
        return "订单或买卖双方信息不完整"
    return ""


def eligible(row, seller, since):
    return not exclusion(row, seller, since)
