"""RMB delivery cohorts in China Standard Time. Monetary aggregation stays in integer fen."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from .terms import money

CHINA = timezone(timedelta(hours=8))


def signed(n):
    return ("-" if n < 0 else "") + money(abs(n))


def bucket():
    return dict(
        orders=0,
        units=0,
        gross=0,
        refunds=0,
        cost=0,
        missing_price=0,
        missing_cost=0,
        consumed=0,
    )


def result(row):
    net = row["gross"] - row["refunds"]
    complete = not row["missing_price"] and not row["missing_cost"]
    return {
        **row,
        "gross": signed(row["gross"]),
        "refunds": signed(row["refunds"]),
        "cost": signed(row["cost"]),
        "net": signed(net),
        "profit": signed(net - row["cost"]) if complete else None,
    }


async def overview(s, days, now=None):
    today = (
        (now or datetime.now(CHINA))
        .astimezone(CHINA)
        .replace(hour=0, minute=0, second=0, microsecond=0)
    )
    start = today - timedelta(days=days - 1)
    params = {
        "start": start.timestamp(),
        "end": (today + timedelta(days=1)).timestamp(),
    }
    daily = [
        {"date": (start + timedelta(days=i)).date().isoformat(), **bucket()}
        for i in range(days)
    ]
    by_product = {}
    totals = bucket()

    def groups(row):
        key = (row.item_id, row.sku_id)
        if key not in by_product:
            by_product[key] = {
                "item_id": row.item_id,
                "sku_id": row.sku_id,
                "title": row.title or row.item_id,
                **bucket(),
            }
        return (daily[row.day], by_product[key], totals)

    # Group once per day and SKU. Unpriced historical/mock deliveries are counted separately.
    query = text("""
    SELECT CAST((f.sent_at-:start)/86400 AS INTEGER) AS day,j.item_id,j.sku_id,p.title,
      count(*) AS orders,sum(j.quantity) AS units,
      sum(CASE WHEN j.paid_cents=j.quantity*j.unit_cents THEN j.paid_cents ELSE 0 END) AS gross,
      sum(CASE WHEN j.paid_cents=j.quantity*j.unit_cents THEN coalesce(c.refund_cents,0) ELSE 0 END) AS refunds,
      sum(coalesce(f.unit_cost,0)*j.quantity) AS cost,
      sum(CASE WHEN j.paid_cents=j.quantity*j.unit_cents THEN 0 ELSE 1 END) AS missing_price,
      sum(f.unit_cost IS NULL) AS missing_cost
    FROM sale_facts f JOIN jobs j ON f.order_id=j.order_id
    LEFT JOIN service_cases c ON c.order_id=f.order_id
    LEFT JOIN products p ON j.item_id=p.item_id AND j.sku_id=p.sku_id
    WHERE f.sent_at>=:start AND f.sent_at<:end
    GROUP BY day,j.item_id,j.sku_id
    """)
    for row in await s.execute(query, params):
        for target in groups(row):
            for name in (
                "orders",
                "units",
                "gross",
                "refunds",
                "cost",
                "missing_price",
                "missing_cost",
            ):
                target[name] += getattr(row, name)
    query = text("""
    SELECT CAST((c.used_at-:start)/86400 AS INTEGER) AS day,c.item_id,c.sku_id,p.title,count(*) AS consumed
    FROM cards c LEFT JOIN products p ON c.item_id=p.item_id AND c.sku_id=p.sku_id
    WHERE c.used_at>=:start AND c.used_at<:end
    GROUP BY day,c.item_id,c.sku_id
    """)
    for row in await s.execute(query, params):
        for target in groups(row):
            target["consumed"] += row.consumed
    ranked = sorted(
        by_product.values(),
        key=lambda x: (x["gross"] - x["refunds"], x["units"], x["consumed"]),
        reverse=True,
    )
    return {
        "days": days,
        "totals": result(totals),
        "daily": [result(day) for day in daily],
        "ranking": [result(p) for p in ranked[:20]],
    }
