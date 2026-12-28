"""The business rules: stock, quotes, orders, tracking, changes, returns, customers.

Every function takes the database session `db`, does one job, and raises Problem with a short
code when the rule says no. The web routes in main.py turn a Problem into an HTTP answer.
Nothing here trusts a price, a total or a status sent by the chat or the browser: they are
always worked out again from the database.
"""
from __future__ import annotations

import json
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import events
from .db import (Base, Callback, Customer, Feed, Hold, Order, OrderEvent, Otp, Outbox, QuoteRow, ReturnRequest,
                 StockAlert, Switch, Variant, Verification, aware, engine, now_utc)
from .money import DUBAI, Line, Policy, add_delivery_days, aed, emirate_id, price_basket, refund_for

DATA = Path(__file__).resolve().parent.parent / "data"
POLICY_JSON = json.loads((DATA / "policies.json").read_text())
POLICY = Policy.from_json(POLICY_JSON)
HOLD_MINUTES = 10
LOW_STOCK = 5
CHANNELS = {"chat", "website", "staff"}
HYGIENE_CATEGORIES = {"lips", "eyes"}          # policies.json: lip and eye makeup cannot be returned


class Problem(Exception):
    def __init__(self, code: str, http: int = 400, **detail):
        super().__init__(code)
        self.code, self.http, self.detail = code, http, detail


# ---------------------------------------------------------------------------- small helpers

PHONE_RE = re.compile(r"^(?:\+?971|00971|0)?(5\d{8})$")


def norm_phone(raw: str | None) -> str:
    """'+971 50 000 0001', '0500000001' -> '0500000001'. Anything else is refused."""
    digits = re.sub(r"[\s\-()]", "", raw or "")
    m = PHONE_RE.match(digits)
    if not m:
        raise Problem("bad_phone")
    return "0" + m.group(1)


def clean_text(value: str | None, field: str, max_len: int, required: bool = True) -> str:
    """Customer text is only ever stored and shown back. It is never read as an instruction."""
    text = re.sub(r"[\x00-\x1f\x7f]", " ", value or "").strip()
    if required and len(text) < 2:
        raise Problem(f"missing_{field}")
    return text[:max_len]


def switch(db: Session, key: str, default=None):
    row = db.get(Switch, key)
    return row.value.get("v", default) if row else default


def set_switch(db: Session, key: str, value) -> None:
    row = db.get(Switch, key)
    if row:
        row.value = {"v": value}
    else:
        db.add(Switch(key=key, value={"v": value}))


def money(x) -> float:
    return float(aed(x))


def name_of(v: Variant) -> str:
    return v.name_en + (f", {v.shade_en}" if v.shade_en else "")


# ---------------------------------------------------------------------------- seed and reset

def reset(db: Session, now: datetime | None = None) -> None:
    """Back to the sample data: 96 variants, 6 demo orders, no holds, no customers, switches off."""
    now = now or now_utc()
    # End this session's open transaction first: on Postgres its read locks would make DROP TABLE wait forever.
    db.rollback()
    db.close()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    for v in json.loads((DATA / "catalog.json").read_text())["variants"]:
        db.add(Variant(sku=v["sku"], product_id=v["product_id"], category=v["category"], name_en=v["name_en"],
                       name_ar=v["name_ar"], shade_en=v["shade_en"], shade_ar=v["shade_ar"], size_en=v["size_en"],
                       price=v["price_aed"], sale_price=v["sale_price_aed"], on_hand=v["stock_qty"],
                       returnable=v["returnable"] == "yes", url_en=v["url_en"]))
    db.flush()
    status_map = {"placed": "placed", "shipped": "out_for_delivery", "out_for_delivery": "out_for_delivery",
                  "delivered": "delivered", "cancelled": "cancelled"}
    for o in json.loads((DATA / "demo-orders.json").read_text())["orders"]:
        created = now - timedelta(days=o["days_ago"], hours=2)
        lines = [_line(db, i["sku"], i["qty"]) for i in o["items"]]
        q = price_basket(lines, o["emirate"], POLICY, created, payment=o["payment"])
        status = status_map[o["status"]]
        db.add(Order(id=o["id"], phone=o["phone"], name=o["name"], emirate=o["emirate"], area="", address="(sample)",
                     payment=o["payment"], status=status, items=[_item(l) for l in lines], totals=q.as_dict(),
                     channel="website", eta=q.arrives_to.isoformat(), created_at=created,
                     delivered_at=created + timedelta(days=1) if status == "delivered" else None))
        db.add(OrderEvent(order_id=o["id"], kind=status, by="staff", note="sample order", at=created))
    db.add(Feed(text="Sample data loaded: 96 variants, 6 demo orders.", kind="reset"))
    db.commit()


def ensure_seeded(db: Session) -> None:
    Base.metadata.create_all(engine)
    if not db.scalar(select(func.count()).select_from(Variant)):
        reset(db)


def _line(db: Session, sku: str, qty: int) -> Line:
    v = db.get(Variant, sku)
    if v is None:
        raise Problem("unknown_sku", 404, sku=sku)
    pay = v.sale_price if v.sale_price is not None else v.price
    return Line(v.sku, name_of(v), qty, aed(pay), v.sale_price is not None)


def _item(l: Line) -> dict:
    return {"sku": l.sku, "name": l.name, "qty": l.qty, "unit_price": money(l.unit_price)}


# ---------------------------------------------------------------------------- stock

def available(db: Session, sku: str, now: datetime, exclude_quote: str | None = None) -> int:
    v = db.get(Variant, sku)
    if v is None:
        raise Problem("unknown_sku", 404, sku=sku)
    q = select(func.coalesce(func.sum(Hold.qty), 0)).where(Hold.sku == sku, Hold.released.is_(False),
                                                           Hold.expires_at > now)
    if exclude_quote:
        q = q.where(Hold.quote_id != exclude_quote)
    return max(0, v.on_hand - int(db.scalar(q)))


def stock_view(db: Session, sku: str, now: datetime) -> dict:
    v = db.get(Variant, sku)
    if v is None:
        raise Problem("unknown_sku", 404, sku=sku)
    n = available(db, sku, now)
    return {"sku": v.sku, "product_id": v.product_id, "name": v.name_en, "shade": v.shade_en, "size": v.size_en,
            "price": money(v.price), "sale_price": money(v.sale_price) if v.sale_price is not None else None,
            "pay": money(v.sale_price if v.sale_price is not None else v.price),
            "available": n, "in_stock": n > 0, "low": 0 < n <= LOW_STOCK}


def alternatives(db: Session, sku: str, now: datetime, n: int = 3) -> list[dict]:
    """Closest in stock: the same product in another shade first, then the same category."""
    v = db.get(Variant, sku)
    if v is None:
        return []
    same = db.scalars(select(Variant).where(Variant.product_id == v.product_id, Variant.sku != sku)).all()
    rest = db.scalars(select(Variant).where(Variant.category == v.category, Variant.product_id != v.product_id)).all()
    out = []
    for c in list(same) + list(rest):
        if available(db, c.sku, now) > 0:
            out.append(stock_view(db, c.sku, now))
        if len(out) >= n:
            break
    return out


# ---------------------------------------------------------------------------- quotes

def make_quote(db: Session, req: dict, channel: str, now: datetime, hold: bool = True) -> dict:
    items = req.get("items") or []
    if not items or len(items) > 10:
        raise Problem("bad_items")
    emirate = emirate_id(req.get("emirate"))
    if emirate is None:
        raise Problem("bad_emirate")
    payment = req.get("payment") or "card"
    if payment not in ("card", "wallet", "cod"):
        raise Problem("bad_payment")
    merged: dict[str, int] = {}
    for it in items:
        qty = int(it.get("qty") or 1)
        if not 1 <= qty <= 20:
            raise Problem("bad_qty")
        merged[str(it.get("sku", "")).upper()] = merged.get(str(it.get("sku", "")).upper(), 0) + qty
    lines = [_line(db, sku, qty) for sku, qty in merged.items()]
    short = []
    for l in lines:
        n = available(db, l.sku, now)
        if n < l.qty:
            short.append({"sku": l.sku, "name": l.name, "wanted": l.qty, "available": n,
                          "alternatives": alternatives(db, l.sku, now) if n == 0 else []})
    q = price_basket(lines, emirate, POLICY, now, code=req.get("code"), payment=payment,
                     gift_wrap=bool(req.get("gift_wrap")), same_day=bool(req.get("same_day")))
    result = q.as_dict()
    result["emirate"] = emirate
    result["emirate_name"] = POLICY.emirates[emirate]["name_en"]
    result["short"] = short
    if short:
        result["problems"].append("stock_short")
        result["ok"] = False
    qid = "Q-" + uuid.uuid4().hex[:12]
    held_until = None
    if hold and result["ok"]:
        held_until = now + timedelta(minutes=HOLD_MINUTES)
        for l in lines:
            db.add(Hold(quote_id=qid, sku=l.sku, qty=l.qty, expires_at=held_until))
    db.add(QuoteRow(id=qid, request={**req, "emirate": emirate, "payment": payment,
                                     "items": [{"sku": s, "qty": n} for s, n in merged.items()]},
                    result=result, channel=channel, created_at=now, held_until=held_until))
    db.commit()
    return {"quote_id": qid, "held_until": held_until.isoformat() if held_until else None, **result}


# ---------------------------------------------------------------------------- orders

def _next_order_id(db: Session) -> str:
    ids = db.scalars(select(Order.id).where(Order.id.like("TL-9002%"))).all()
    n = max([int(i[3:]) for i in ids] + [900200]) + 1
    return f"TL-{n}"


def order_view(o: Order, private: bool = True) -> dict:
    """private=False is what anyone could see: no name, no phone, no address."""
    view = {"order_id": o.id, "status": o.status, "delayed": o.delayed, "eta": o.eta, "emirate": o.emirate,
            "emirate_name": POLICY.emirates[o.emirate]["name_en"], "items": o.items,
            "total": o.totals.get("total"), "payment": o.payment, "channel": o.channel,
            "created_at": aware(o.created_at).isoformat(), "can_change": o.status in BEFORE_PACKED}
    if private:
        view.update({"name": o.name, "phone": o.phone, "area": o.area, "address": o.address, "totals": o.totals})
    return view


BEFORE_PACKED = {"awaiting_payment", "paid", "cod", "placed"}
NEXT = {"paid": "packed", "cod": "packed", "placed": "packed", "packed": "out_for_delivery",
        "out_for_delivery": "delivered"}
WORDS = {"awaiting_payment": "waiting for payment", "paid": "paid", "cod": "cash on delivery", "placed": "placed",
         "packed": "packed", "out_for_delivery": "out for delivery", "delivered": "delivered",
         "cancelled": "cancelled", "returned": "returned", "payment_failed": "payment failed"}


def place_order(db: Session, req: dict, channel: str, now: datetime) -> dict:
    key = clean_text(req.get("request_key"), "request_key", 80)
    existing = db.scalar(select(Order).where(Order.request_key == key))
    if existing:                                                     # the same confirm pressed twice
        return {"duplicate": True, **order_view(existing)}
    qrow = db.get(QuoteRow, req.get("quote_id") or "")
    if qrow is None:
        raise Problem("quote_needed", 409)
    phone = norm_phone(req.get("phone"))
    name = clean_text(req.get("name"), "name", 80)
    area = clean_text(req.get("area"), "area", 80, required=False)
    address = clean_text(req.get("address"), "address", 300)
    lang = "ar" if req.get("lang") == "ar" else "en"

    # Stock again: the hold must still be there, or the stock must still be free.
    hold_alive = qrow.held_until is not None and aware(qrow.held_until) > now
    for it in qrow.request["items"]:
        held = hold_alive and db.scalar(select(func.count()).select_from(Hold).where(
            Hold.quote_id == qrow.id, Hold.sku == it["sku"], Hold.released.is_(False)))
        if not held and available(db, it["sku"], now, exclude_quote=qrow.id) < it["qty"]:
            n = available(db, it["sku"], now, exclude_quote=qrow.id)
            raise Problem("out_of_stock", 409, sku=it["sku"], available=n,
                          alternatives=alternatives(db, it["sku"], now),
                          rest=[i for i in qrow.request["items"] if i["sku"] != it["sku"]])

    # Price again from today's prices. A different total means the customer must see it and confirm again.
    fresh = make_quote(db, {k: v for k, v in qrow.request.items()}, channel, now, hold=False)
    if fresh["total"] != qrow.result["total"]:
        raise Problem("price_changed", 409, old_total=qrow.result["total"], new_total=fresh["total"], quote=fresh)
    if not fresh["ok"] and fresh["problems"] != ["stock_short"]:
        raise Problem("quote_not_ok", 409, problems=fresh["problems"])

    status = "cod" if fresh["payment"] == "cod" else "awaiting_payment"
    oid = _next_order_id(db)
    order = Order(id=oid, request_key=key, quote_id=qrow.id, phone=phone, name=name, emirate=fresh["emirate"],
                  area=area, address=address, payment=fresh["payment"], status=status, items=fresh["lines"],
                  totals=fresh, channel=channel, eta=fresh["arrives_to"], created_at=now, lang=lang)
    db.add(order)
    for it in qrow.request["items"]:
        db.get(Variant, it["sku"]).on_hand -= it["qty"]
    db.execute(Hold.__table__.update().where(Hold.quote_id == qrow.id).values(released=True))
    em = POLICY.emirates[order.emirate]["name_en"]
    if status == "cod":
        events.record(db, oid, "placed", channel, feed=f"Order {oid} placed in {channel}, AED {fresh['total']:g}, {em}, cash on delivery",
                      push={"status": "cod", "phone": phone, "total": fresh["total"], "eta": order.eta, "lang": lang})
    else:
        events.record(db, oid, "awaiting_payment", channel,
                      feed=f"Order {oid} waiting for payment in {channel}, AED {fresh['total']:g}, {em}")
    _upsert_customer_seen(db, phone)
    db.commit()
    return {"duplicate": False, **order_view(order)}


def _upsert_customer_seen(db: Session, phone: str) -> None:
    if db.get(Customer, phone) is None:
        db.add(Customer(phone=phone, profile={}))


def simulate_payment(db: Session, order_id: str, result: str | None, by: str, now: datetime) -> dict:
    o = db.get(Order, order_id)
    if o is None:
        raise Problem("no_order", 404)
    if o.status != "awaiting_payment":
        raise Problem("not_waiting_for_payment", 409, status=o.status)
    result = result or switch(db, "payment_result", "paid")
    if result not in ("paid", "declined", "expired"):
        raise Problem("bad_result")
    em = POLICY.emirates[o.emirate]["name_en"]
    if result == "paid":
        o.status = "paid"
        events.record(db, o.id, "paid", by, feed=f"Order {o.id} placed in {o.channel}, AED {o.totals['total']:g}, {em}, paid by {o.payment} (demo)",
                      push={"status": "paid", "phone": o.phone, "total": o.totals["total"], "eta": o.eta, "lang": o.lang})
    else:
        o.status = "payment_failed"                      # nothing is ordered: the stock goes back
        for it in o.items:
            db.get(Variant, it["sku"]).on_hand += it["qty"]
        events.record(db, o.id, "payment_failed", by, note=result,
                      feed=f"Payment {result} for {o.id}. Nothing ordered, stock returned.")
    db.commit()
    return {"result": result, **order_view(o)}


def lookup(db: Session, order_id: str, phone: str, now: datetime) -> tuple[Order, str]:
    """Order number AND mobile must both match. The same answer whichever one is wrong."""
    try:
        p = norm_phone(phone)
    except Problem:
        raise Problem("no_match", 404)
    o = db.get(Order, (order_id or "").strip().upper())
    if o is None or o.phone != p or o.status == "payment_failed":
        raise Problem("no_match", 404)
    token = secrets.token_urlsafe(24)
    db.add(Verification(token=token, phone=p, how="order", expires_at=now + timedelta(hours=2)))
    db.commit()
    return o, token


def verified_phone(db: Session, token: str | None, now: datetime) -> str:
    v = db.get(Verification, token or "")
    if v is None or aware(v.expires_at) < now:
        raise Problem("not_verified", 403)
    return v.phone


def _owned(db: Session, order_id: str, phone: str) -> Order:
    o = db.get(Order, (order_id or "").upper())
    if o is None or o.phone != norm_phone(phone):
        raise Problem("no_match", 404)
    return o


def change_order(db: Session, order_id: str, phone: str, changes: dict, by: str, now: datetime) -> dict:
    o = _owned(db, order_id, phone)
    if o.status not in BEFORE_PACKED:
        raise Problem("already_packed", 409, status=o.status)
    note = []
    if changes.get("emirate"):
        em = emirate_id(changes["emirate"])
        if em is None:
            raise Problem("bad_emirate")
        if em != o.emirate:
            req = {"items": [{"sku": i["sku"], "qty": i["qty"]} for i in o.items], "emirate": em,
                   "payment": o.payment, "code": o.totals.get("code") if o.totals.get("code_ok") else None,
                   "gift_wrap": o.totals.get("gift_wrap", 0) > 0}
            lines = [_line(db, i["sku"], i["qty"]) for i in req["items"]]
            q = price_basket(lines, em, POLICY, aware(o.created_at), code=req["code"], payment=o.payment, gift_wrap=req["gift_wrap"])
            new = q.as_dict()
            if new["total"] != o.totals["total"] and not changes.get("accept_new_total"):
                raise Problem("total_changes", 409, old_total=o.totals["total"], new_total=new["total"])
            o.emirate, o.totals = em, {**new, "emirate": em}
            o.eta = price_basket(lines, em, POLICY, now, payment=o.payment).arrives_to.isoformat()
            note.append(f"emirate {POLICY.emirates[em]['name_en']}")
    if changes.get("area") is not None:
        o.area = clean_text(changes["area"], "area", 80, required=False)
        note.append("area")
    if changes.get("address"):
        o.address = clean_text(changes["address"], "address", 300)
        note.append("address")
    if not note:
        raise Problem("nothing_to_change")
    events.record(db, o.id, "changed", by, note=", ".join(note),
                  feed=f"Order {o.id}: {', '.join(note)} changed in {by}",
                  push={"status": o.status, "change": note, "phone": o.phone, "lang": o.lang})
    db.commit()
    return order_view(o)


def cancel_order(db: Session, order_id: str, phone: str | None, by: str, now: datetime) -> dict:
    o = _owned(db, order_id, phone) if by != "staff" else db.get(Order, order_id)
    if o is None:
        raise Problem("no_order", 404)
    if o.status not in BEFORE_PACKED:
        raise Problem("already_packed", 409, status=o.status)
    o.status = "cancelled"
    for it in o.items:
        db.get(Variant, it["sku"]).on_hand += it["qty"]
    events.record(db, o.id, "cancelled", by, feed=f"Order {o.id} cancelled in {by}",
                  push={"status": "cancelled", "phone": o.phone, "lang": o.lang})
    db.commit()
    return order_view(o)


def advance(db: Session, order_id: str, by: str, now: datetime) -> dict:
    o = db.get(Order, order_id)
    if o is None:
        raise Problem("no_order", 404)
    nxt = NEXT.get(o.status)
    if nxt is None:
        raise Problem("cannot_advance", 409, status=o.status)
    o.status, o.delayed = nxt, False
    if nxt == "delivered":
        o.delivered_at = now
    events.record(db, o.id, nxt, by, feed=f"Order {o.id} is {WORDS[nxt]}",
                  push={"status": nxt, "phone": o.phone, "eta": o.eta, "lang": o.lang})
    db.commit()
    return order_view(o)


def delay(db: Session, order_id: str, days: int, by: str, now: datetime) -> dict:
    o = db.get(Order, order_id)
    if o is None:
        raise Problem("no_order", 404)
    if o.status in ("delivered", "cancelled", "returned", "payment_failed"):
        raise Problem("cannot_delay", 409, status=o.status)
    from datetime import date
    base = max(date.fromisoformat(o.eta) if o.eta else now.astimezone(DUBAI).date(), now.astimezone(DUBAI).date())
    o.eta, o.delayed = add_delivery_days(base, max(1, days)).isoformat(), True
    can_cancel = o.status in BEFORE_PACKED
    events.record(db, o.id, "delayed", by, note=f"new day {o.eta}", feed=f"Courier delay on {o.id}: new day {o.eta}",
                  push={"status": o.status, "delayed": True, "eta": o.eta, "can_cancel": can_cancel,
                        "phone": o.phone, "lang": o.lang})
    db.commit()
    return order_view(o)


# ---------------------------------------------------------------------------- returns

def start_return(db: Session, req: dict, channel: str, now: datetime) -> dict:
    o = _owned(db, req.get("order_id"), req.get("phone"))
    sku = str(req.get("sku") or "").upper()
    item = next((i for i in o.items if i["sku"] == sku), None)
    if item is None:
        raise Problem("not_in_order", 404)
    reason = req.get("reason")
    if reason not in ("changed_mind", "faulty", "damaged", "wrong", "reaction"):
        raise Problem("bad_reason")
    if o.status != "delivered" or o.delivered_at is None:
        raise Problem("not_delivered", 409, status=o.status)
    if db.scalar(select(ReturnRequest).where(ReturnRequest.order_id == o.id, ReturnRequest.sku == sku,
                                             ReturnRequest.status != "refused")):
        raise Problem("already_returning", 409)
    v = db.get(Variant, sku)
    delivered = aware(o.delivered_at)
    days = (now - delivered).days
    opened = bool(req.get("opened"))
    refusal = None
    if reason == "changed_mind":
        if days > 14:
            refusal = "window_14_days"
        elif v.category in HYGIENE_CATEGORIES or not v.returnable:
            refusal = "hygiene"
        elif opened:
            refusal = "opened"
    elif reason in ("faulty", "damaged", "wrong") and days > 7:
        refusal = "window_7_days"
    elif reason == "reaction" and days > 30:
        refusal = "window_30_days"
    if refusal:
        return {"allowed": False, "refusal": refusal, "days_since_delivery": days}
    refund = refund_for(aed(item["unit_price"]), reason)
    photo = clean_text(req.get("photo_url"), "photo", 1000, required=False) or None
    if photo and not re.match(r"^https://[^\s\"'<>]+$", photo):
        raise Problem("bad_photo_url")                                  # only a plain https link is kept
    needs_staff = refund > 200 or reason != "changed_mind"
    rid = f"RT-{1000 + (db.scalar(select(func.count()).select_from(ReturnRequest)) or 0) + 1}"
    r = ReturnRequest(id=rid, order_id=o.id, sku=sku, reason=reason, note=clean_text(req.get("note"), "note", 500, required=False),
                      photo_url=photo, refund=float(refund), status="waiting_staff" if needs_staff else "approved",
                      channel=channel, created_at=now)
    db.add(r)
    events.record(db, o.id, "return_requested", channel, note=f"{rid} {sku} {reason}",
                  feed=f"Return {rid} for {o.id}: {item['name']}, {reason.replace('_', ' ')}, refund AED {float(refund):g}"
                       + (" (needs your decision)" if needs_staff else " (approved by the rules)"),
                  push={"return_id": rid, "return_status": r.status, "refund": float(refund), "phone": o.phone, "lang": o.lang})
    db.commit()
    return {"allowed": True, "return_id": rid, "status": r.status, "refund": float(refund),
            "pickup_fee": 15 if reason == "changed_mind" else 0, "needs_staff": needs_staff}


def decide_return(db: Session, rid: str, approve: bool, now: datetime) -> dict:
    r = db.get(ReturnRequest, rid)
    if r is None:
        raise Problem("no_return", 404)
    if r.status != "waiting_staff":
        raise Problem("already_decided", 409)
    r.status = "approved" if approve else "refused"
    o = db.get(Order, r.order_id)
    events.record(db, o.id, "return_" + r.status, "staff", note=rid,
                  feed=f"Return {rid} {r.status} by staff",
                  push={"return_id": rid, "return_status": r.status, "refund": float(r.refund), "phone": o.phone, "lang": o.lang})
    db.commit()
    return {"return_id": rid, "status": r.status}


# ---------------------------------------------------------------------------- customers

def otp_start(db: Session, phone: str, now: datetime) -> dict:
    p = norm_phone(phone)
    code = f"{secrets.randbelow(10**6):06d}"
    db.add(Otp(phone=p, code=code, expires_at=now + timedelta(minutes=10)))
    events.say(db, f"Demo sign-in code for {p[:3]}****{p[-3:]}: {code} (shown here because no SMS is sent)", "otp")
    db.commit()
    return {"sent": False, "shown_on_staff_screen": True}


def otp_verify(db: Session, phone: str, code: str, now: datetime) -> str:
    p = norm_phone(phone)
    row = db.scalar(select(Otp).where(Otp.phone == p, Otp.used.is_(False)).order_by(Otp.id.desc()))
    if row is None or aware(row.expires_at) < now or row.tries >= 5:
        raise Problem("bad_code", 403)
    row.tries += 1
    if not secrets.compare_digest(row.code, (code or "").strip()):
        db.commit()
        raise Problem("bad_code", 403)
    row.used = True
    token = secrets.token_urlsafe(24)
    db.add(Verification(token=token, phone=p, how="code", expires_at=now + timedelta(hours=2)))
    db.commit()
    return token


def customer_view(db: Session, phone: str) -> dict:
    c = db.get(Customer, phone)
    orders = db.scalars(select(Order).where(Order.phone == phone, Order.status != "payment_failed")
                        .order_by(Order.created_at.desc()).limit(5)).all()
    return {"phone": phone, "remembered": (c.profile if c and c.consent_at else {}),
            "consent": bool(c and c.consent_at), "reminders_ok": bool(c and c.reminders_ok),
            "orders": [order_view(o, private=False) for o in orders]}


def save_profile(db: Session, phone: str, profile: dict, consent: bool, now: datetime) -> dict:
    if not consent:
        raise Problem("consent_needed", 403)
    allowed = {k: clean_text(str(v), k, 60, required=False) for k, v in (profile or {}).items()
               if k in ("shade", "allergy", "skin_type", "name", "emirate") and v}
    c = db.get(Customer, phone) or Customer(phone=phone, profile={})
    c.profile, c.consent_at = {**(c.profile or {}), **allowed}, now
    if "reminders_ok" in (profile or {}):
        c.reminders_ok = bool(profile["reminders_ok"])
    db.merge(c)
    events.say(db, f"Customer {phone[:3]}****{phone[-3:]} agreed to be remembered: {', '.join(allowed) or 'nothing'}")
    db.commit()
    return customer_view(db, phone)


def forget(db: Session, phone: str) -> dict:
    db.execute(delete(Customer).where(Customer.phone == phone))
    db.execute(delete(StockAlert).where(StockAlert.phone == phone))
    events.say(db, f"Customer {phone[:3]}****{phone[-3:]} asked to be forgotten. Saved details deleted.")
    db.commit()
    return {"forgotten": True}


def add_callback(db: Session, req: dict, now: datetime) -> dict:
    p = norm_phone(req.get("phone"))
    cb = Callback(phone=p, name=clean_text(req.get("name"), "name", 80, required=False),
                  reason=clean_text(req.get("reason"), "reason", 500, required=False), created_at=now)
    db.add(cb)
    events.say(db, f"Callback requested by {cb.name or 'a customer'} ({p}): {cb.reason or 'no reason given'}", "callback")
    db.commit()
    return {"saved": True, "id": cb.id}


def add_stock_alert(db: Session, sku: str, phone: str) -> dict:
    p = norm_phone(phone)
    v = db.get(Variant, sku.upper())
    if v is None:
        raise Problem("unknown_sku", 404)
    if not db.scalar(select(StockAlert).where(StockAlert.sku == v.sku, StockAlert.phone == p, StockAlert.sent.is_(False))):
        db.add(StockAlert(sku=v.sku, phone=p))
    db.commit()
    return {"saved": True}


# ---------------------------------------------------------------------------- staff and demo controls

def restock(db: Session, sku: str, qty: int, now: datetime) -> dict:
    v = db.get(Variant, sku)
    if v is None:
        raise Problem("unknown_sku", 404)
    was_out = available(db, sku, now) == 0
    v.on_hand += max(0, qty)
    events.say(db, f"Restocked {name_of(v)} by {qty}: {v.on_hand} on hand")
    if was_out and v.on_hand > 0:
        for a in db.scalars(select(StockAlert).where(StockAlert.sku == sku, StockAlert.sent.is_(False))).all():
            a.sent = True
            events.push_event(db, "back_in_stock", {"sku": sku, "name": name_of(v), "phone": a.phone})
    db.commit()
    return stock_view(db, sku, now)


def sell_last_unit(db: Session, sku: str, now: datetime) -> dict:
    """Fault: someone else bought the last units. Stock to zero and any holds on it are lost."""
    v = db.get(Variant, sku)
    if v is None:
        raise Problem("unknown_sku", 404)
    v.on_hand = 0
    db.execute(Hold.__table__.update().where(Hold.sku == sku).values(released=True))
    events.say(db, f"Fault: last units of {name_of(v)} sold elsewhere. Stock 0.", "fault")
    db.commit()
    return stock_view(db, sku, now)


def change_price(db: Session, sku: str, new_price: float, now: datetime) -> dict:
    v = db.get(Variant, sku)
    if v is None:
        raise Problem("unknown_sku", 404)
    if v.sale_price is not None:
        v.sale_price = new_price
    else:
        v.price = new_price
    events.say(db, f"Fault: price of {name_of(v)} is now AED {new_price:g}", "fault")
    db.commit()
    return stock_view(db, sku, now)
