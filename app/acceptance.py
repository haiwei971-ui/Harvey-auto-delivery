"""Cross-check a single known sale against operator inputs. No authorization side effects."""

import json
import sys
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .aftercare import refund_signal
from .diagnostics import unpack, validate_page
from .goofish_transport import NUMERIC, decode
from .sold_orders import (
    KNOWN_STATES,
    created,
    payment_label,
    refund_clear,
    same_record,
    shipped,
    status_code,
)
from .terms import cents, line_error, sku


class Expectation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source: Literal["sample", "live"]
    sample: str = Field(default="", max_length=131072)
    tail: str = Field(pattern="^[0-9]{4}$")
    item_id: str = Field(pattern="^[1-9][0-9]{0,39}$")
    sku_id: str = Field(default="", pattern="^(?:[1-9][0-9]{0,39})?$")
    quantity: int = Field(strict=True, ge=1, le=10)
    total: str = Field(min_length=1, max_length=14)
    fee_unit: Literal["yuan", "fen"]
    phase: Literal[
        "waiting", "shipped", "completed", "refunding", "refund_reported", "closed"
    ]


def sample_page(text):
    _, rows, failure = unpack(text)
    if failure:
        raise ValueError(failure)
    return {str(row["bizOrderId"]): row for row in rows}


def evaluate(expected, rows, owner=""):
    matches = [row for key, row in rows.items() if key.endswith(expected.tail)]
    if len(matches) != 1:
        raise ValueError("订单尾号有重复" if matches else "当前查询窗口没有匹配的订单")
    row = matches[0]
    seller = owner or str(row.get("sellerId", ""))
    buyer = str(row.get("buyerId", ""))
    key = str(row["bizOrderId"])
    item = str(row.get("auctionId", ""))
    phase = expected.phase
    amount = cents(expected.total)

    def matches_unit(unit):
        try:
            return cents(row.get("totalFee"), unit) == amount
        except ValueError:
            return False

    fee = matches_unit(expected.fee_unit)
    other = matches_unit("fen" if expected.fee_unit == "yuan" else "yuan")
    identity = bool(
        NUMERIC.fullmatch(buyer)
        and (not seller or NUMERIC.fullmatch(seller))
        and same_record(row, seller, key, item, buyer)
    )
    if phase == "waiting":
        ok = (
            str(row.get("orderStatus")) == "2"
            and payment_label(row.get("orderStatusMsg"))
            and refund_clear(row)
        )
    elif phase in ("shipped", "completed"):
        ok = str(row.get("orderStatus")) == (
            "3" if phase == "shipped" else "4"
        ) and shipped(row, seller, key, item, buyer)
    else:
        ok = refund_signal(row) == phase
        # A status text claiming that a refund finished cannot by itself
        # establish a completed refund on an order still awaiting shipment.
        if phase == "refund_reported":
            ok = ok and str(row.get("orderStatus")) == "6"
    checks = {
        "订单身份字段": identity,
        "商品编号": item == expected.item_id,
        "规格一致": sku(row) == expected.sku_id,
        "购买件数": str(row.get("buyAmount")) == str(expected.quantity),
        "币种与金额字段": not line_error(row),
        "实付总额与单位": fee,
        "创建时间": 0 < created(row) <= time.time() + 5,
        "交易状态与售后证据": status_code(row) in KNOWN_STATES and ok,
    }
    return {
        "source": expected.source,
        "checks": checks,
        "passed": all(checks.values()),
        "unit_hint": "仅另一单位能匹配，请回平台复核" if not fee and other else "",
        "seller_link": "已登录账号与订单卖家一致"
        if owner and str(row.get("sellerId")) == owner
        else "订单卖家与登录账号不符"
        if owner and "sellerId" in row
        else "订单未提供独立卖家证据"
        if owner
        else "离线样本，未验证账号",
    }


def batch(payload):
    """Offline only. Return ordinals and allow-listed summaries, never the input."""
    if len(payload) > 1048576:
        raise ValueError()
    items = decode(payload)
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError()
    results = []
    for n, entry in enumerate(items, 1):
        try:
            if (
                not isinstance(entry, dict)
                or set(entry) != {"expect", "page"}
                or not isinstance(entry["expect"], dict)
                or {"source", "sample"} & entry["expect"].keys()
            ):
                raise ValueError()
            expected = Expectation(source="sample", **entry["expect"])
            _, rows, failure = validate_page(entry["page"])
            if failure:
                raise ValueError()
            report = evaluate(expected, {str(r["bizOrderId"]): r for r in rows})
        except (ValueError, TypeError, RecursionError, OverflowError):
            report = {"passed": False, "error": "样本、期望值或订单唯一性未通过检查"}
        results.append({"index": n, **report})
    return results


def main():
    try:
        results = batch(sys.stdin.buffer.read(1048577))
    except (ValueError, OverflowError, RecursionError):
        print("需要 1 至 100 组脱敏验收数据，合计不超过 1 MiB", file=sys.stderr)
        return 2
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
