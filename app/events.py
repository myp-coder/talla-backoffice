"""Telling the world that something happened.

Every order move is written three times:
  1. order_events  - the audit trail (what, when, who)
  2. feed          - one plain sentence for the staff screen
  3. outbox        - an event for octwin, sent by a background loop and retried until it goes

octwin checks each push with its `octwin_v1` signature: HMAC-SHA256 (hex) of
"v1:<unix seconds>:<raw body>", sent in x-octwin-signature with the seconds in x-octwin-timestamp.
The secret is generated in octwin's console and set here as OCTWIN_INBOUND_SECRET. It never
appears in the code or the repository.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Feed, OrderEvent, Outbox, SessionLocal

log = logging.getLogger("talla.events")


def record(db: Session, order_id: str, kind: str, by: str, note: str = "", feed: str | None = None,
           push: dict | None = None) -> None:
    db.add(OrderEvent(order_id=order_id, kind=kind, by=by, note=note))
    if feed:
        db.add(Feed(text=feed, kind=kind))
    if push is not None:
        db.add(Outbox(payload={"event_id": f"{order_id}:{kind}:{int(time.time() * 1000)}", "type": kind,
                               "order_id": order_id, "by": by, **push}))


def say(db: Session, text: str, kind: str = "info") -> None:
    db.add(Feed(text=text, kind=kind))


def push_event(db: Session, kind: str, payload: dict) -> None:
    """An event that is not an order move (stock back, return decided, rating due)."""
    db.add(Outbox(payload={"event_id": f"{kind}:{int(time.time() * 1000)}", "type": kind, **payload}))


def sign(secret: str, ts: int, body: bytes) -> str:
    return hmac.new(secret.encode(), f"v1:{ts}:".encode() + body, hashlib.sha256).hexdigest()


def deliver_pending(limit: int = 20) -> int:
    """Send waiting events to octwin. Returns how many went. Safe to call often."""
    url = os.environ.get("OCTWIN_INBOUND_URL")
    secret = os.environ.get("OCTWIN_INBOUND_SECRET")
    if not url or not secret:
        return 0
    sent = 0
    with SessionLocal() as db:
        rows = db.scalars(select(Outbox).where(Outbox.sent.is_(False), Outbox.attempts < 8)
                          .order_by(Outbox.id).limit(limit)).all()
        for row in rows:
            body = json.dumps(row.payload, separators=(",", ":"), ensure_ascii=False).encode()
            ts = int(time.time())
            try:
                r = httpx.post(url, content=body, timeout=8, headers={
                    "content-type": "application/json",
                    "x-octwin-timestamp": str(ts),
                    "x-octwin-signature": sign(secret, ts, body)})
                row.attempts += 1
                if r.status_code < 300:
                    row.sent, row.last_error = True, ""
                    sent += 1
                else:
                    row.last_error = f"{r.status_code} {r.text[:200]}"
            except httpx.HTTPError as e:
                row.attempts += 1
                row.last_error = str(e)[:200]
        db.commit()
    return sent
