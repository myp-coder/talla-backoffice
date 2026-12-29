"""The owner's dashboard: how the shop is doing, and how much of it the chat agent did.

Everything here is read from the same tables the staff screen uses. Nothing is stored twice.
Money is AED with VAT included, the same totals the customer was shown.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import shop
from .db import Callback, Order, OrderEvent, ReturnRequest, Variant, aware
from .money import DUBAI

NOT_SOLD = {"cancelled", "payment_failed", "awaiting_payment"}   # these never became a sale
CHANNELS = ("chat", "website", "staff")


def _money(x) -> float:
    return float(Decimal(str(x or 0)).quantize(Decimal("0.01")))


def stats(db: Session, now: datetime, days: int = 7) -> dict:
    today = now.astimezone(DUBAI).date()
    first = today - timedelta(days=days - 1)
    orders = db.scalars(select(Order)).all()

    def day_of(o: Order):
        return aware(o.created_at).astimezone(DUBAI).date()

    in_range = [o for o in orders if first <= day_of(o) <= today]
    sold = [o for o in in_range if o.status not in NOT_SOLD]

    # one row per day, split by channel, for the chart
    daily = {first + timedelta(d): {c: {"orders": 0, "revenue": 0.0} for c in CHANNELS} for d in range(days)}
    for o in sold:
        cell = daily[day_of(o)].setdefault(o.channel, {"orders": 0, "revenue": 0.0})
        cell["orders"] += 1
        cell["revenue"] += _money(o.totals.get("total"))

    by_channel = {}
    for c in CHANNELS:
        mine = [o for o in sold if o.channel == c]
        revenue = sum(_money(o.totals.get("total")) for o in mine)
        by_channel[c] = {"orders": len(mine), "revenue": round(revenue, 2),
                         "average": round(revenue / len(mine), 2) if mine else 0.0}

    revenue = round(sum(_money(o.totals.get("total")) for o in sold), 2)
    status = Counter(o.status for o in in_range)

    # card and wallet: how many asked the bank and how many the bank said no to
    online = [o for o in in_range if o.payment in ("card", "wallet") and o.status != "awaiting_payment"]
    declined = sum(1 for o in online if o.status == "payment_failed")

    units = Counter()
    names = {}
    for o in sold:
        for line in o.items:
            units[line["sku"]] += int(line.get("qty", 1))
            names[line["sku"]] = line.get("name", line["sku"])

    rets = db.scalars(select(ReturnRequest)).all()
    rets = [r for r in rets if first <= aware(r.created_at).astimezone(DUBAI).date() <= today]

    rated = db.scalars(select(OrderEvent).where(OrderEvent.kind == "rated")).all()
    scores = [int(e.note) for e in rated if e.note.isdigit()]

    variants = db.scalars(select(Variant)).all()
    stock = [(v, shop.available(db, v.sku, now)) for v in variants]

    callbacks = db.scalars(select(Callback)).all()
    open_orders = [o for o in orders if o.status in shop.NEXT]

    return {
        "as_of": now.astimezone(DUBAI).strftime("%a %d %b %Y, %H:%M"),
        "period": {"from": first.isoformat(), "to": today.isoformat(), "days": days},
        "sales": {"orders": len(sold), "revenue": revenue,
                  "average": round(revenue / len(sold), 2) if sold else 0.0,
                  "chat_share": round(by_channel["chat"]["revenue"] / revenue * 100) if revenue else 0},
        "by_channel": by_channel,
        "daily": [{"date": d.isoformat(), "label": d.strftime("%a %d"),
                   **{c: v.get(c, {"orders": 0, "revenue": 0.0}) for c in CHANNELS}} for d, v in daily.items()],
        "status": dict(status),
        "open_orders": len(open_orders),
        "delayed": sum(1 for o in open_orders if o.delayed),
        "payments": {"tried": len(online), "declined": declined,
                     "decline_rate": round(declined / len(online) * 100) if online else 0},
        "top_products": [{"sku": s, "name": names[s], "units": n} for s, n in units.most_common(5)],
        "returns": {"count": len(rets), "waiting_staff": sum(1 for r in rets if r.status == "waiting_staff"),
                    "refunds": round(sum(_money(r.refund) for r in rets if r.status == "approved"), 2),
                    "reasons": dict(Counter(r.reason for r in rets))},
        "ratings": {"count": len(scores), "average": round(sum(scores) / len(scores), 1) if scores else None,
                    "low": sum(1 for s in scores if s <= 2)},
        "stock": {"sold_out": sorted(shop.name_of(v) for v, a in stock if a <= 0),
                  "low": sorted(shop.name_of(v) for v, a in stock if 0 < a <= shop.LOW_STOCK)},
        "callbacks": len(callbacks),
    }
