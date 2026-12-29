"""Talla back office: the web routes.

Three kinds of caller, three doors:
  - the octwin agent    -> sends AGENT_KEY in the X-Talla-Key header   -> channel "chat"
  - the store's website -> comes from STORE_ORIGIN (CORS), rate limited -> channel "website"
  - staff               -> signs in on /staff with STAFF_PASSWORD        -> channel "staff"

All keys come from the host's settings (environment variables), never from the code.
"""
from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from . import events, owner, shop
from .db import Callback, Feed, Hold, Order, OrderEvent, Otp, Outbox, ReturnRequest, SessionLocal, Variant, aware, now_utc
from .money import DUBAI
from .shop import Problem

log = logging.getLogger("talla")
AGENT_KEY = os.environ.get("AGENT_KEY", "")
STAFF_PASSWORD = os.environ.get("STAFF_PASSWORD", "")
SECRET_KEY = os.environ.get("SECRET_KEY") or os.urandom(32).hex()
STORE_ORIGINS = [o.strip() for o in os.environ.get("STORE_ORIGIN", "https://myp-coder.github.io").split(",") if o.strip()]
NIGHTLY_RESET = os.environ.get("NIGHTLY_RESET", "on") != "off"

@asynccontextmanager
async def lifespan(_app):
    with SessionLocal() as db:
        shop.ensure_seeded(db)
    if os.environ.get("BACKGROUND", "on") != "off":
        threading.Thread(target=_loop, daemon=True).start()
    yield


app = FastAPI(title="Talla back office", version="1.0.0", docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, same_site="strict", https_only=os.environ.get("HTTPS_ONLY", "1") == "1")
app.add_middleware(CORSMiddleware, allow_origins=STORE_ORIGINS, allow_methods=["GET", "POST", "PATCH"],
                   allow_headers=["content-type"], allow_credentials=False)


def now() -> datetime:
    return datetime.now(timezone.utc)


def db_session():
    with SessionLocal() as db:
        yield db


@app.exception_handler(Problem)
async def problem_handler(_: Request, p: Problem):
    return JSONResponse({"ok": False, "error": p.code, **p.detail}, status_code=p.http)


# ---------------------------------------------------------------------------- doors

_hits: dict[str, deque] = defaultdict(deque)


def _rate_limit(ip: str, per_minute: int = 60) -> None:
    q, t = _hits[ip], time.time()
    while q and q[0] < t - 60:
        q.popleft()
    if len(q) >= per_minute:
        raise HTTPException(429, "too many requests")
    q.append(t)


def _paused(db) -> bool:
    return bool(shop.switch(db, "down", False))


def caller(request: Request, x_talla_key: str | None = Header(default=None), db=Depends(db_session)) -> str:
    """'chat' for the agent, 'website' for the store. Anyone else is turned away."""
    if _paused(db):
        raise HTTPException(503, "ordering paused")
    if AGENT_KEY and x_talla_key and hmac.compare_digest(x_talla_key, AGENT_KEY):
        return "chat"
    origin = request.headers.get("origin", "")
    if origin in STORE_ORIGINS:
        _rate_limit(request.client.host if request.client else "?")
        return "website"
    raise HTTPException(401, "not allowed")


def agent_only(who: str = Depends(caller)) -> str:
    if who != "chat":
        raise HTTPException(401, "agent only")
    return who


def staff_only(request: Request) -> str:
    if not request.session.get("staff"):
        raise HTTPException(401, "staff only")
    return "staff"


# ---------------------------------------------------------------------------- health

@app.get("/api/health")
def health(db=Depends(db_session)):
    if _paused(db):
        return JSONResponse({"ok": False, "ordering": "paused"}, status_code=503)
    n = db.query(Variant).count()
    return {"ok": True, "variants": n, "time_dubai": now().astimezone(DUBAI).strftime("%a %d %b %H:%M")}


# ---------------------------------------------------------------------------- stock and quotes

@app.get("/api/stock/{sku}")
def stock_one(sku: str, who: str = Depends(caller), db=Depends(db_session)):
    view = shop.stock_view(db, sku.upper(), now())
    if not view["in_stock"]:
        view["alternatives"] = shop.alternatives(db, sku.upper(), now())
    return view


@app.get("/api/stock")
def stock_many(skus: str = "", product: str = "", all: int = 0, who: str = Depends(caller), db=Depends(db_session)):
    """Live stock for a list of SKUs, one product's shades, or (all=1) every variant for the store's pages."""
    if all:
        t = now()
        return {"items": [{"sku": v.sku, "available": shop.available(db, v.sku, t)} for v in db.scalars(select(Variant)).all()]}
    wanted = [s.strip().upper() for s in skus.split(",") if s.strip()][:60]
    if product:
        wanted += [v.sku for v in db.scalars(select(Variant).where(Variant.product_id == product.upper())).all()]
    return {"items": [shop.stock_view(db, s, now()) for s in dict.fromkeys(wanted)]}


@app.post("/api/quotes")
def quote(req: dict = Body(...), who: str = Depends(caller), db=Depends(db_session)):
    return shop.make_quote(db, req, who, now(), hold=bool(req.get("hold", True)))


# ---------------------------------------------------------------------------- orders

@app.post("/api/orders")
def order(req: dict = Body(...), who: str = Depends(caller), db=Depends(db_session)):
    return shop.place_order(db, req, who, now())


@app.post("/api/orders/lookup")
def order_lookup(req: dict = Body(...), who: str = Depends(caller), db=Depends(db_session)):
    o, token = shop.lookup(db, req.get("order_id", ""), req.get("phone", ""), now())
    view = shop.order_view(o, private=False)
    view["events"] = [{"kind": e.kind, "at": aware(e.at).isoformat(), "by": e.by}
                      for e in db.scalars(select(OrderEvent).where(OrderEvent.order_id == o.id).order_by(OrderEvent.id)).all()]
    return {**view, "verification": token} if who == "chat" else view


@app.patch("/api/orders/{order_id}")
def order_change(order_id: str, req: dict = Body(...), who: str = Depends(caller), db=Depends(db_session)):
    return shop.change_order(db, order_id, req.get("phone", ""), req, who, now())


@app.post("/api/orders/{order_id}/cancel")
def order_cancel(order_id: str, req: dict = Body(...), who: str = Depends(caller), db=Depends(db_session)):
    return shop.cancel_order(db, order_id, req.get("phone", ""), who, now())


@app.post("/api/payments/{order_id}/simulate")
def payment(order_id: str, req: dict = Body(default={}), who: str = Depends(caller), db=Depends(db_session)):
    return shop.simulate_payment(db, order_id, req.get("result"), who, now())


@app.post("/api/returns")
def returns(req: dict = Body(...), who: str = Depends(caller), db=Depends(db_session)):
    return shop.start_return(db, req, who, now())


# ---------------------------------------------------------------------------- customers (agent only, after proof)

@app.post("/api/otp/start")
def otp_start(req: dict = Body(...), who: str = Depends(agent_only), db=Depends(db_session)):
    return shop.otp_start(db, req.get("phone", ""), now())


@app.post("/api/otp/verify")
def otp_verify(req: dict = Body(...), who: str = Depends(agent_only), db=Depends(db_session)):
    return {"verification": shop.otp_verify(db, req.get("phone", ""), req.get("code", ""), now())}


@app.get("/api/customers/me")
def customer_me(verification: str, who: str = Depends(agent_only), db=Depends(db_session)):
    return shop.customer_view(db, shop.verified_phone(db, verification, now()))


@app.put("/api/customers/me")
def customer_save(req: dict = Body(...), who: str = Depends(agent_only), db=Depends(db_session)):
    phone = shop.verified_phone(db, req.get("verification"), now())
    return shop.save_profile(db, phone, req.get("profile") or {}, bool(req.get("consent")), now())


@app.post("/api/customers/me/forget")
def customer_forget(req: dict = Body(...), who: str = Depends(agent_only), db=Depends(db_session)):
    return shop.forget(db, shop.verified_phone(db, req.get("verification"), now()))


@app.post("/api/callbacks")
def callback(req: dict = Body(...), who: str = Depends(caller), db=Depends(db_session)):
    return shop.add_callback(db, req, now())


@app.post("/api/stock-alerts")
def stock_alert(req: dict = Body(...), who: str = Depends(caller), db=Depends(db_session)):
    return shop.add_stock_alert(db, req.get("sku", ""), req.get("phone", ""))


@app.post("/api/ratings")
def rating(req: dict = Body(...), who: str = Depends(agent_only), db=Depends(db_session)):
    o = shop._owned(db, req.get("order_id"), req.get("phone"))
    score = int(req.get("score") or 0)
    if not 1 <= score <= 5:
        raise Problem("bad_score")
    events.record(db, o.id, "rated", who, note=str(score),
                  feed=f"Rating {score}/5 for {o.id}" + (" - staff case opened" if score <= 2 else ""),
                  push={"score": score, "phone": o.phone, "staff_case": score <= 2, "lang": o.lang} if score <= 2 else None)
    db.commit()
    return {"saved": True, "staff_case": score <= 2}


# ---------------------------------------------------------------------------- staff screen

STAFF_HTML = (Path(__file__).parent / "staff.html").read_text()
OWNER_HTML = (Path(__file__).parent / "owner.html").read_text()
LOGIN_HTML = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Talla staff</title>
<style>body{font:16px system-ui;background:#f6f0ee;display:grid;place-items:center;height:100vh;margin:0}
form{background:#fff;padding:2rem;border-radius:12px;box-shadow:0 8px 30px #0001;display:grid;gap:.8rem;width:18rem}
button{background:#6A0F28;color:#fff;border:0;padding:.7rem;border-radius:8px;font-weight:600}input{padding:.6rem;border:1px solid #ccc;border-radius:8px}</style>
<form method=post action=/staff/login><b>Talla back office</b><small>Sample data only</small>
<input type=password name=password placeholder=Password autofocus required><button>Sign in</button>%s</form>"""


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/staff")


@app.get("/staff", response_class=HTMLResponse, include_in_schema=False)
def staff_page(request: Request):
    if not request.session.get("staff"):
        return HTMLResponse(LOGIN_HTML % "")
    return HTMLResponse(STAFF_HTML)


@app.post("/staff/login", include_in_schema=False)
async def staff_login(request: Request):
    form = await request.form()
    _rate_limit("login:" + (request.client.host if request.client else "?"), 10)
    if STAFF_PASSWORD and hmac.compare_digest(str(form.get("password", "")), STAFF_PASSWORD):
        request.session["staff"] = True
        return RedirectResponse("/staff", status_code=303)
    return HTMLResponse(LOGIN_HTML % "<small style=color:#b00>Wrong password.</small>", status_code=401)


@app.post("/staff/logout", include_in_schema=False)
def staff_logout(request: Request):
    request.session.clear()
    return RedirectResponse("/staff", status_code=303)


@app.get("/owner", response_class=HTMLResponse, include_in_schema=False)
def owner_page(request: Request):
    """The owner's dashboard. Same sign-in as the staff screen."""
    if not request.session.get("staff"):
        return RedirectResponse("/staff", status_code=303)
    return HTMLResponse(OWNER_HTML)


@app.get("/staff/api/owner")
def owner_stats(days: int = 7, who: str = Depends(staff_only), db=Depends(db_session)):
    return owner.stats(db, now(), max(1, min(days, 30)))


@app.get("/staff/api/state")
def staff_state(who: str = Depends(staff_only), db=Depends(db_session)):
    t = now()
    feed = db.scalars(select(Feed).order_by(Feed.id.desc()).limit(40)).all()
    orders = db.scalars(select(Order).order_by(Order.created_at.desc()).limit(40)).all()
    variants = db.scalars(select(Variant).order_by(Variant.sku)).all()
    rets = db.scalars(select(ReturnRequest).order_by(ReturnRequest.created_at.desc()).limit(20)).all()
    cbs = db.scalars(select(Callback).order_by(Callback.id.desc()).limit(10)).all()
    out = db.query(Outbox).filter(Outbox.sent.is_(False)).count()
    return {
        "time_dubai": t.astimezone(DUBAI).strftime("%a %d %b %H:%M:%S"),
        "feed": [{"text": f.text, "kind": f.kind, "at": aware(f.at).astimezone(DUBAI).strftime("%H:%M:%S")} for f in feed],
        "orders": [{**shop.order_view(o), "next": shop.NEXT.get(o.status), "status_words": shop.WORDS.get(o.status, o.status)} for o in orders],
        "stock": [{"sku": v.sku, "name": shop.name_of(v), "on_hand": v.on_hand, "available": shop.available(db, v.sku, t),
                   "price": float(v.sale_price if v.sale_price is not None else v.price)} for v in variants],
        "returns": [{"id": r.id, "order_id": r.order_id, "sku": r.sku, "reason": r.reason, "refund": float(r.refund),
                     "status": r.status, "photo_url": r.photo_url, "note": r.note,
                     "at": aware(r.created_at).astimezone(DUBAI).strftime("%d %b %H:%M")} for r in rets],
        "callbacks": [{"name": c.name, "phone": c.phone, "reason": c.reason,
                       "at": aware(c.created_at).astimezone(DUBAI).strftime("%d %b %H:%M")} for c in cbs],
        "switches": {"down": bool(shop.switch(db, "down", False)), "payment_result": shop.switch(db, "payment_result", "paid")},
        "outbox_waiting": out, "octwin_connected": bool(os.environ.get("OCTWIN_INBOUND_URL")),
    }


@app.post("/staff/api/orders/{order_id}/{action}")
def staff_order(order_id: str, action: str, req: dict = Body(default={}), who: str = Depends(staff_only), db=Depends(db_session)):
    if action == "advance":
        return shop.advance(db, order_id, "staff", now())
    if action == "cancel":
        return shop.cancel_order(db, order_id, None, "staff", now())
    if action == "delay":
        return shop.delay(db, order_id, int(req.get("days") or 1), "staff", now())
    raise Problem("bad_action")


@app.post("/staff/api/returns/{rid}/{action}")
def staff_return(rid: str, action: str, who: str = Depends(staff_only), db=Depends(db_session)):
    if action not in ("approve", "refuse"):
        raise Problem("bad_action")
    return shop.decide_return(db, rid, action == "approve", now())


@app.post("/staff/api/restock")
def staff_restock(req: dict = Body(...), who: str = Depends(staff_only), db=Depends(db_session)):
    return shop.restock(db, str(req.get("sku", "")).upper(), int(req.get("qty") or 0), now())


@app.post("/staff/api/fault")
@app.post("/api/demo/fault")
def staff_fault(req: dict = Body(...), who: str = Depends(staff_only), db=Depends(db_session)):
    kind = req.get("kind")
    if kind == "last_unit":
        return shop.sell_last_unit(db, str(req.get("sku", "")).upper(), now())
    if kind == "price":
        return shop.change_price(db, str(req.get("sku", "")).upper(), float(req.get("price")), now())
    if kind == "payment":
        shop.set_switch(db, "payment_result", req.get("value") or "paid")
        events.say(db, f"Fault: card and wallet payments now come back '{req.get('value') or 'paid'}'", "fault")
        db.commit()
        return {"payment_result": req.get("value") or "paid"}
    if kind == "down":
        shop.set_switch(db, "down", bool(req.get("value")))
        events.say(db, "Fault: back office switched OFF for the agent and website" if req.get("value") else "Back office back ON", "fault")
        db.commit()
        return {"down": bool(req.get("value"))}
    if kind == "delay":
        return shop.delay(db, str(req.get("order_id", "")).upper(), int(req.get("days") or 1), "staff", now())
    raise Problem("bad_fault")


@app.post("/staff/api/advance")
@app.post("/api/demo/advance")
def demo_advance(req: dict = Body(...), who: str = Depends(staff_only), db=Depends(db_session)):
    return shop.advance(db, str(req.get("order_id", "")).upper(), "staff", now())


@app.post("/staff/api/reset")
@app.post("/api/demo/reset")
def demo_reset(who: str = Depends(staff_only), db=Depends(db_session)):
    shop.reset(db)
    return {"reset": True}


# ---------------------------------------------------------------------------- background work

def _housekeeping(t: datetime) -> None:
    with SessionLocal() as db:
        db.query(Hold).filter(Hold.released.is_(False), Hold.expires_at <= t).update({"released": True})
        # One rating request, three days after delivery.
        due = db.scalars(select(Order).where(Order.status == "delivered", Order.delivered_at <= t - timedelta(days=3))).all()
        for o in due:
            asked = db.scalar(select(OrderEvent).where(OrderEvent.order_id == o.id, OrderEvent.kind == "rating_asked"))
            if not asked:
                events.record(db, o.id, "rating_asked", "staff", push={"phone": o.phone, "rating_due": True, "lang": o.lang})
        db.commit()


def _loop() -> None:
    last_reset_day = None
    while True:
        try:
            t = now()
            events.deliver_pending()
            _housekeeping(t)
            local = t.astimezone(DUBAI)
            if NIGHTLY_RESET and local.hour == 3 and last_reset_day != local.date():
                with SessionLocal() as db:
                    shop.reset(db)
                last_reset_day = local.date()
        except Exception:                      # never let the loop die
            log.exception("background loop")
        time.sleep(10)

