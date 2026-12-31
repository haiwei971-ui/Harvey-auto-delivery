"""Strict decoding of the personal seller's flat v5 sold-list response."""

import re
import time
from datetime import datetime, timedelta, timezone

from .goofish_transport import NUMERIC, WebError
from .terms import MAX_QTY, evidence_parts, line_error, sku

KNOWN_STATES = frozenset("12345678")
REVIEW_STATUS = "状态码待核对，不自动处理"
NO_MORE = {"0", "false", "no"}


class PageOverlap(Exception):
    """An identical row moved between pages during this scan."""


def status_code(row):
    """Only bounded decimal codes may be exposed in a redacted report."""
    value = row.get("orderStatus")
    if type(value) not in (int, str):
        return ""
    code = str(value)
    return code if re.fullmatch(r"0|[1-9][0-9]{0,2}", code) else ""


def needs_tail_check(res):
    # Some personal seller responses use zero as a placeholder even with rows.
    return (
        isinstance(res, dict)
        and str(res.get("totalCount", "")).strip() == "0"
        and str(res.get("nextPage", "")).strip().lower() in NO_MORE
        and isinstance(res.get("items"), list)
        and 0 < len(res["items"]) <= 10
    )


def verify_flags(res, more):
    # A secondary pagination hint may veto, but never authorize, an order scan.
    expected = {"1", "true", "yes"} if more else NO_MORE
    for key in ("hasMore", "hasNext", "hasNextPage"):
        if key in res and str(res[key]).lower().strip() not in expected:
            raise WebError("已售订单分页标志冲突，请核对网页端")


def confirmed_empty_tail(res):
    if not isinstance(res, dict):
        return False
    verify_flags(res, False)
    count = str(res.get("totalCount", "")).strip()
    return (
        str(res.get("nextPage", "")).strip().lower() in NO_MORE
        and ("totalCount" not in res or count == "0")
        and (res.get("items") == [] or ("items" not in res and count == "0"))
    )


def read_page(res, page, *, second_page=None):
    if not isinstance(res, dict):
        raise WebError("已售订单结构异常")
    flag = str(res.get("nextPage", "")).strip().lower()
    total = str(res.get("totalCount", "")).strip()
    if "totalCount" in res and not re.fullmatch(r"[0-9]{1,12}", total):
        raise WebError("已售订单总数异常")
    items = res.get("items")
    if page == 1 and needs_tail_check(res):
        if not confirmed_empty_tail(second_page):
            raise WebError("已售总数为零但有订单，需要第二页确认为空且无下页")
        # Discard only this inconsistent count, never any row or identity check.
        total = ""
    if total == "0" and not flag and not items:
        flag = "false"
    if items is None and (total == "0" or (not total and flag in NO_MORE)):
        items = []
    more = flag in {"1", "true", "yes"}
    if (
        not isinstance(items, list)
        or len(items) > 10
        or (not more and flag not in NO_MORE)
        or (not items and more)
        or (not items and page == 1 and total not in {"0", ""})
        or (items and total == "0")
    ):
        raise WebError("已售订单分页结构异常，请核对网页端")
    verify_flags(res, more)
    if total:
        if more and len(items) != 10:
            raise WebError("已售订单非末页不足十笔，同步已中止")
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
        if not status_code(row):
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


def consistent_evidence(row, seller):
    """Secondary fields can veto a trade, never supply missing primary proof."""
    fields = {
        "bizorderid": row.get("bizOrderId"),
        "orderid": row.get("bizOrderId"),
        "buyerid": row.get("buyerId"),
        "sellerid": seller,
        "orderstatus": row.get("orderStatus"),
        "orderstatusmsg": row.get("orderStatusMsg"),
    }
    for part in evidence_parts(row):
        if not isinstance(part, dict):
            return False
        for name, value in part.items():
            key = name.replace("_", "").lower()
            if key not in fields:
                continue
            expected = fields[key]
            if type(value) not in (int, str) or expected is None:
                return False
            if str(value).strip() != str(expected).strip():
                return False
    return True


def same_record(row, seller, key, item, buyer):
    return (
        str(row.get("bizOrderId")) == key
        and str(row.get("auctionId")) == item
        and str(row.get("buyerId")) == buyer
        and seller != buyer
        and str(row.get("sellerId", seller)) == seller
        and consistent_evidence(row, seller)
    )


def refund_clear(row):
    keys = ("fastRefund", "inRefund", "refundStatus", "isRefund")
    flags = {k.lower() for k in keys}
    details = {
        "refundid",
        "refundamount",
        "refundfee",
        "refundinfo",
        "refundstatusmsg",
        "aftersaleid",
        "aftersalestatus",
        "aftersaleinfo",
    }
    for part in evidence_parts(row):
        if not isinstance(part, dict):
            return False
        for name, value in part.items():
            key = name.replace("_", "").lower()
            word = str(value).strip().lower()
            if key == "orderstatusmsg" and any(
                tag in word
                for tag in (
                    "退款",
                    "退货",
                    "售后",
                    "关闭",
                    "取消",
                    "维权",
                    "纠纷",
                    "仲裁",
                )
            ):
                return False
            if key in flags and word not in ("0", "false", "no"):
                return False
            if (
                key in details
                and value not in (None, "", {}, [])
                and word not in ("0", "0.00", "false", "no")
            ):
                return False
    return any(key in row for key in keys)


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


def exclusion(row, seller, since, *, detailed=False):
    state = status_code(row)
    if state not in KNOWN_STATES:
        return REVIEW_STATUS
    if state != "2":
        return "非待发货"
    if not refund_clear(row):
        return "退款或售后状态不明确"
    qty = str(row.get("buyAmount"))
    if (
        not re.fullmatch(r"[1-9][0-9]?", qty)
        or int(qty) > MAX_QTY
        or (not detailed and qty != "1")
    ):
        return "数量超限或未知"
    variant = sku(row)
    if variant is None or (variant and not detailed):
        return "规格不明确、混合或议价订单"
    if problem := line_error(row):
        return problem
    if not payment_label(row.get("orderStatusMsg")):
        return "付款状态不明确"
    if not since < created(row) <= time.time() + 5:
        return "不在自动发货时间内"
    ids = [str(row.get(k, "")) for k in ("bizOrderId", "auctionId", "buyerId")]
    if not all(NUMERIC.fullmatch(v) for v in ids) or not same_record(row, seller, *ids):
        return "订单或买卖双方信息不完整"
    return ""


def eligible(row, seller, since, *, detailed=False):
    return not exclusion(row, seller, since, detailed=detailed)
