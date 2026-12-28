"""All money and arrival-day rules for Talla, in one place.

Nothing else in the system adds up prices. The chat agent and the website only show
what this file works out. The rules follow the v1 brief, section 6, in this order:

  1. items at the price to pay (the sale price when there is one)
  2. one discount code; its minimum is checked on the items BEFORE the discount
  3. delivery: free when the total after the discount is AED 200 or more, else the
     emirate's fee; same-day Dubai is always AED 35
  4. gift wrap AED 20
  5. cash on delivery AED 10, only when the total before the cash fee is AED 1,000 or less
  6. prices include 5% VAT; the VAT inside the total is total x 5 / 105

Money is kept as Decimal so 0.1 + 0.2 is exactly 0.3.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

DUBAI = ZoneInfo("Asia/Dubai")
CENT = Decimal("0.01")


def aed(x) -> Decimal:
    """Any number to dirhams with two decimals, rounded half up (0.005 becomes 0.01)."""
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------- inputs

@dataclass
class Line:
    sku: str
    name: str
    qty: int
    unit_price: Decimal          # the price to pay (sale price when there is one)
    on_sale: bool


@dataclass
class Policy:
    """The parts of policies.json the maths needs."""
    emirates: dict               # id -> {"fee": Decimal, "min_days": int, "max_days": int, "name_en", "name_ar"}
    codes: dict                  # CODE -> {"type", "value", "min_order", "excludes_sale", "expires"}
    free_threshold: Decimal = Decimal("200")
    same_day_fee: Decimal = Decimal("35")
    gift_wrap_fee: Decimal = Decimal("20")
    cod_fee: Decimal = Decimal("10")
    cod_max: Decimal = Decimal("1000")
    vat_percent: Decimal = Decimal("5")

    @classmethod
    def from_json(cls, p: dict) -> "Policy":
        em = {}
        for e in p["delivery"]["emirates"]:
            em[e["id"]] = {"fee": aed(e["fee_aed"]), "min_days": e["min_days"], "max_days": e["max_days"],
                           "name_en": e["name_en"], "name_ar": e["name_ar"]}
        codes = {}
        for c in p["discount_codes"]:
            codes[c["code"].upper()] = {"type": c["type"], "value": aed(c["value"]), "min_order": aed(c["min_order_aed"]),
                                        "excludes_sale": bool(c["excludes_sale_items"]), "expires": c["expires"]}
        cod = next(m for m in p["payment"]["methods"] if m["id"] == "cod")
        return cls(emirates=em, codes=codes,
                   free_threshold=aed(p["delivery"]["free_delivery_threshold_aed"]),
                   same_day_fee=aed(p["delivery"]["same_day"]["fee_aed"]),
                   gift_wrap_fee=aed(p["gift_wrap"]["fee_aed"]),
                   cod_fee=aed(cod["fee_aed"]), cod_max=aed(cod["max_order_aed"]),
                   vat_percent=aed(p["vat"]["rate_percent"]))


EMIRATE_WORDS = {
    "dubai": "dubai", "دبي": "dubai",
    "sharjah": "sharjah", "sharja": "sharjah", "الشارقة": "sharjah", "شارقة": "sharjah",
    "ajman": "ajman", "عجمان": "ajman",
    "abu dhabi": "abu-dhabi", "abu-dhabi": "abu-dhabi", "abudhabi": "abu-dhabi", "abu_dhabi": "abu-dhabi",
    "أبوظبي": "abu-dhabi", "ابوظبي": "abu-dhabi", "al ain": "abu-dhabi", "العين": "abu-dhabi",
    "umm al quwain": "umm-al-quwain", "umm-al-quwain": "umm-al-quwain", "umm_al_quwain": "umm-al-quwain", "أم القيوين": "umm-al-quwain",
    "ras al khaimah": "ras-al-khaimah", "ras-al-khaimah": "ras-al-khaimah", "ras_al_khaimah": "ras-al-khaimah", "rak": "ras-al-khaimah",
    "رأس الخيمة": "ras-al-khaimah",
    "fujairah": "fujairah", "fujeirah": "fujairah", "الفجيرة": "fujairah",
}


def emirate_id(text: str | None) -> str | None:
    """'Abu Dhabi', 'abu_dhabi', 'أبوظبي' -> 'abu-dhabi'. Unknown -> None."""
    if not text:
        return None
    return EMIRATE_WORDS.get(" ".join(text.strip().lower().split()))


# ---------------------------------------------------------------------------- arrival day

def is_delivery_day(d: date) -> bool:
    return d.weekday() != 6          # Monday=0 ... Sunday=6. Sunday is never a delivery day.


def add_delivery_days(start: date, n: int) -> date:
    d = start
    while n > 0:
        d += timedelta(days=1)
        if is_delivery_day(d):
            n -= 1
    return d


def pack_day(now: datetime) -> date:
    """Before 2 pm on a delivery day: packed today. Otherwise the next delivery day."""
    local = now.astimezone(DUBAI)
    today = local.date()
    if local.hour < 14 and is_delivery_day(today):
        return today
    return add_delivery_days(today, 1)


def arrival(now: datetime, emirate: str, policy: Policy, same_day: bool = False) -> tuple[date, date]:
    """(earliest, latest) arrival date."""
    if same_day:
        d = now.astimezone(DUBAI).date()
        return d, d
    e = policy.emirates[emirate]
    p = pack_day(now)
    return add_delivery_days(p, e["min_days"]), add_delivery_days(p, e["max_days"])


def same_day_allowed(now: datetime, emirate: str) -> bool:
    local = now.astimezone(DUBAI)
    return emirate == "dubai" and local.hour < 12 and is_delivery_day(local.date())


# ---------------------------------------------------------------------------- the quote

@dataclass
class Quote:
    lines: list
    items_total: Decimal
    code: str | None
    code_ok: bool
    code_problem: str | None      # "unknown", "expired", "minimum", "nothing_eligible"
    discount: Decimal
    delivery: Decimal
    delivery_kind: str            # "standard", "free", "same_day"
    gift_wrap: Decimal
    cod_fee: Decimal
    payment: str
    payment_problem: str | None   # "cash_over_limit", "same_day_not_possible"
    total: Decimal
    vat: Decimal
    arrives_from: date
    arrives_to: date
    problems: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict:
        m = lambda x: float(x)
        return {
            "lines": [{"sku": l.sku, "name": l.name, "qty": l.qty, "unit_price": m(l.unit_price),
                       "line_total": m(l.unit_price * l.qty), "on_sale": l.on_sale} for l in self.lines],
            "items_total": m(self.items_total),
            "code": self.code, "code_ok": self.code_ok, "code_problem": self.code_problem,
            "discount": m(self.discount),
            "delivery": m(self.delivery), "delivery_kind": self.delivery_kind,
            "gift_wrap": m(self.gift_wrap), "cod_fee": m(self.cod_fee),
            "payment": self.payment, "payment_problem": self.payment_problem,
            "total": m(self.total), "vat_included": m(self.vat),
            "arrives_from": self.arrives_from.isoformat(), "arrives_to": self.arrives_to.isoformat(),
            "problems": self.problems, "ok": self.ok,
        }


def price_basket(lines: list[Line], emirate: str, policy: Policy, now: datetime, *,
                 code: str | None = None, payment: str = "card", gift_wrap: bool = False,
                 same_day: bool = False) -> Quote:
    problems: list[str] = []
    items_total = aed(sum((l.unit_price * l.qty for l in lines), Decimal(0)))

    # 2. Discount code: one per order, minimum checked before the discount.
    discount, code_ok, code_problem, free_delivery_code = Decimal(0), False, None, False
    code = code.strip().upper() if code else None
    if code:
        c = policy.codes.get(code)
        if c is None:
            code_problem = "unknown"
        elif c["expires"] and date.fromisoformat(c["expires"]) < now.astimezone(DUBAI).date():
            code_problem = "expired"
        elif items_total < c["min_order"]:
            code_problem = "minimum"
        else:
            eligible = aed(sum((l.unit_price * l.qty for l in lines if not (c["excludes_sale"] and l.on_sale)), Decimal(0)))
            if c["type"] == "percent":
                discount = aed(eligible * c["value"] / 100)
            elif c["type"] == "fixed":
                discount = min(c["value"], eligible)
            elif c["type"] == "free_delivery":
                free_delivery_code = True
            if c["type"] != "free_delivery" and discount == 0:
                code_problem = "nothing_eligible"
            else:
                code_ok = True
        if code_problem:
            problems.append(f"code_{code_problem}")
    after_discount = items_total - discount

    # 3. Delivery.
    if same_day:
        if not same_day_allowed(now, emirate):
            problems.append("same_day_not_possible")
        delivery, kind = policy.same_day_fee, "same_day"
    elif after_discount >= policy.free_threshold or free_delivery_code:
        delivery, kind = Decimal(0), "free"
    else:
        delivery, kind = policy.emirates[emirate]["fee"], "standard"

    # 4. Gift wrap.
    wrap = policy.gift_wrap_fee if gift_wrap else Decimal(0)

    # 5. Cash on delivery: limit checked before the cash fee.
    before_cash = after_discount + delivery + wrap
    cod, payment_problem = Decimal(0), None
    if payment == "cod":
        if before_cash > policy.cod_max:
            payment_problem = "cash_over_limit"
            problems.append("cash_over_limit")
        else:
            cod = policy.cod_fee

    total = aed(before_cash + cod)
    vat = aed(total * policy.vat_percent / (100 + policy.vat_percent))
    a_from, a_to = arrival(now, emirate, policy, same_day=same_day)
    return Quote(lines, items_total, code, code_ok, code_problem, aed(discount), aed(delivery), kind,
                 aed(wrap), aed(cod), payment, payment_problem, total, vat, a_from, a_to, problems)


# ---------------------------------------------------------------------------- returns

def refund_for(unit_price: Decimal, reason: str, pickup_fee: Decimal = Decimal("15")) -> Decimal:
    """Changed mind: AED 15 pickup comes off the refund. Faulty, damaged, wrong or a skin reaction: free pickup."""
    return aed(unit_price - pickup_fee) if reason == "changed_mind" else aed(unit_price)
