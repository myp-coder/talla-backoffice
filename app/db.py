"""The database: one table per thing the business keeps.

Locally and in tests it is a SQLite file. On Railway, DATABASE_URL points at Postgres.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, Numeric, String, Text, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: datetime | None) -> datetime | None:
    """SQLite hands times back without a time zone. They are all UTC, so say so."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _url() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./talla.db")
    url = url.replace("postgres://", "postgresql://", 1)        # Railway's older style of address
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg2://", 1)   # the driver in requirements.txt
    return url


engine = create_engine(_url(), connect_args={"check_same_thread": False} if _url().startswith("sqlite") else {},
                       pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Variant(Base):
    """One thing you can buy: a product in one shade and size. Stock lives here."""
    __tablename__ = "variants"
    sku: Mapped[str] = mapped_column(String(40), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(20), index=True)
    category: Mapped[str] = mapped_column(String(20))
    name_en: Mapped[str] = mapped_column(String(120))
    name_ar: Mapped[str] = mapped_column(String(120))
    shade_en: Mapped[str | None] = mapped_column(String(60), nullable=True)
    shade_ar: Mapped[str | None] = mapped_column(String(60), nullable=True)
    size_en: Mapped[str] = mapped_column(String(30))
    price: Mapped[float] = mapped_column(Numeric(10, 2))
    sale_price: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    on_hand: Mapped[int] = mapped_column(Integer)
    returnable: Mapped[bool] = mapped_column(Boolean)
    url_en: Mapped[str] = mapped_column(String(200))


class Hold(Base):
    """Stock kept aside for a confirmed quote for 10 minutes. An expired hold counts for nothing."""
    __tablename__ = "holds"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    quote_id: Mapped[str] = mapped_column(String(40), index=True)
    sku: Mapped[str] = mapped_column(String(40), index=True)
    qty: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    released: Mapped[bool] = mapped_column(Boolean, default=False)


class QuoteRow(Base):
    __tablename__ = "quotes"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    request: Mapped[dict] = mapped_column(JSON)          # what was asked for
    result: Mapped[dict] = mapped_column(JSON)           # what money.py worked out
    channel: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    held_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)          # TL-900212
    request_key: Mapped[str | None] = mapped_column(String(80), unique=True, nullable=True)
    quote_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    phone: Mapped[str] = mapped_column(String(20), index=True)             # 05XXXXXXXX
    name: Mapped[str] = mapped_column(String(80))
    emirate: Mapped[str] = mapped_column(String(30))
    area: Mapped[str] = mapped_column(String(80), default="")
    address: Mapped[str] = mapped_column(Text, default="")
    payment: Mapped[str] = mapped_column(String(10))                       # card, wallet, cod
    status: Mapped[str] = mapped_column(String(30), index=True)
    items: Mapped[list] = mapped_column(JSON)
    totals: Mapped[dict] = mapped_column(JSON)
    channel: Mapped[str] = mapped_column(String(10))                       # chat, website, staff
    eta: Mapped[str | None] = mapped_column(String(10), nullable=True)     # ISO date
    delayed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lang: Mapped[str] = mapped_column(String(2), default="en")


class OrderEvent(Base):
    """Every move of every order: what, when and who did it (chat, website or staff)."""
    __tablename__ = "order_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[str] = mapped_column(String(20), ForeignKey("orders.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    by: Mapped[str] = mapped_column(String(10))
    note: Mapped[str] = mapped_column(Text, default="")
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class Feed(Base):
    """The staff screen's live feed, in plain words."""
    __tablename__ = "feed"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(20), default="info")
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class ReturnRequest(Base):
    __tablename__ = "returns"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)         # RT-1001
    order_id: Mapped[str] = mapped_column(String(20), ForeignKey("orders.id"))
    sku: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(String(20))      # changed_mind, faulty, damaged, wrong, reaction
    note: Mapped[str] = mapped_column(Text, default="")
    photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    refund: Mapped[float] = mapped_column(Numeric(10, 2))
    status: Mapped[str] = mapped_column(String(20))      # approved, waiting_staff, refused
    channel: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class Customer(Base):
    """What a customer agreed to let us remember. Nothing is saved without consent."""
    __tablename__ = "customers"
    phone: Mapped[str] = mapped_column(String(20), primary_key=True)
    profile: Mapped[dict] = mapped_column(JSON, default=dict)            # {"shade": "W25", "allergy": "nuts", "name": ...}
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reminders_ok: Mapped[bool] = mapped_column(Boolean, default=False)


class Verification(Base):
    """Proof that this chat belongs to this phone: from order number + mobile, or a one-time code."""
    __tablename__ = "verifications"
    token: Mapped[str] = mapped_column(String(64), primary_key=True)
    phone: Mapped[str] = mapped_column(String(20))
    how: Mapped[str] = mapped_column(String(20))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Otp(Base):
    __tablename__ = "otps"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phone: Mapped[str] = mapped_column(String(20), index=True)
    code: Mapped[str] = mapped_column(String(6))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    tries: Mapped[int] = mapped_column(Integer, default=0)


class Callback(Base):
    __tablename__ = "callbacks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phone: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(80), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class StockAlert(Base):
    """'Tell me when it is back.' One message, once."""
    __tablename__ = "stock_alerts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sku: Mapped[str] = mapped_column(String(40), index=True)
    phone: Mapped[str] = mapped_column(String(20))
    sent: Mapped[bool] = mapped_column(Boolean, default=False)


class Switch(Base):
    """Demo fault switches for Phase 5, set from the staff screen."""
    __tablename__ = "switches"
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)


class Outbox(Base):
    """Events waiting to be sent to octwin. Retried until they go."""
    __tablename__ = "outbox"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    sent: Mapped[bool] = mapped_column(Boolean, default=False)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
