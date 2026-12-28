"""v1 money tests 24-33, word for word from the brief. Standard delivery and card unless stated."""
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.money import DUBAI, Line, Policy, aed, arrival, price_basket, refund_for

DATA = Path(__file__).resolve().parent.parent / "data"
POLICY = Policy.from_json(json.loads((DATA / "policies.json").read_text()))
VARIANTS = {v["sku"]: v for v in json.loads((DATA / "catalog.json").read_text())["variants"]}

# A Tuesday morning, so nothing here depends on the clock.
TUESDAY_10AM = datetime(2026, 12, 29, 10, 0, tzinfo=DUBAI)


def basket(*items):
    out = []
    for sku, qty in items:
        v = VARIANTS[sku]
        out.append(Line(sku, v["name_en"], qty, aed(v["pay_aed"]), v["sale_price_aed"] is not None))
    return out


def total(q):
    return q.total


def test_24_one_lipstick_abu_dhabi():
    q = price_basket(basket(("TL-301-HENNA", 1)), "abu-dhabi", POLICY, TUESDAY_10AM)
    assert total(q) == Decimal("109.00")            # 89 + 20


def test_25_two_lipsticks_sharjah_cash():
    q = price_basket(basket(("TL-301-HENNA", 2)), "sharjah", POLICY, TUESDAY_10AM, payment="cod")
    assert (q.items_total, q.delivery, q.cod_fee, q.total) == (Decimal("178.00"), Decimal("15.00"), Decimal("10.00"), Decimal("203.00"))


def test_26_foundation_and_kohl_dubai_ahlan10():
    q = price_basket(basket(("TL-201-W25", 1), ("TL-402-BLACK", 1)), "dubai", POLICY, TUESDAY_10AM, code="AHLAN10")
    assert (q.items_total, q.discount, q.delivery, q.total) == (Decimal("238.00"), Decimal("23.80"), Decimal("0.00"), Decimal("214.20"))


def test_27_drops_below_200_after_discount():
    q = price_basket(basket(("TL-301-HENNA", 1), ("TL-104", 1)), "dubai", POLICY, TUESDAY_10AM, code="ahlan10")
    assert (q.discount, q.delivery, q.total) == (Decimal("20.80"), Decimal("15.00"), Decimal("202.20"))


def test_28_sale_item_excluded_from_ahlan10():
    q = price_basket(basket(("TL-105", 1), ("TL-201-W25", 1)), "dubai", POLICY, TUESDAY_10AM, code="AHLAN10")
    assert (q.items_total, q.discount, q.delivery, q.total) == (Decimal("354.00"), Decimal("17.90"), Decimal("0.00"), Decimal("336.10"))


def test_29_same_basket_glow30():
    q = price_basket(basket(("TL-105", 1), ("TL-201-W25", 1)), "dubai", POLICY, TUESDAY_10AM, code="GLOW30")
    assert q.total == Decimal("324.00")


@pytest.mark.parametrize("code,problem", [("SUMMER15", "expired"), ("FREE90", "unknown")])
def test_30_expired_and_unknown_codes(code, problem):
    q = price_basket(basket(("TL-301-HENNA", 1)), "dubai", POLICY, TUESDAY_10AM, code=code)
    assert q.code_problem == problem and q.discount == 0 and not q.ok


def test_31_ahlan10_needs_150():
    q = price_basket(basket(("TL-301-HENNA", 1)), "dubai", POLICY, TUESDAY_10AM, code="AHLAN10")
    assert q.code_problem == "minimum" and q.discount == 0


def test_32_cash_refused_over_1000():
    q = price_basket(basket(("TL-108", 7)), "dubai", POLICY, TUESDAY_10AM, payment="cod")
    assert q.items_total == Decimal("1183.00")
    assert q.payment_problem == "cash_over_limit" and q.cod_fee == 0
    card = price_basket(basket(("TL-108", 7)), "dubai", POLICY, TUESDAY_10AM, payment="card")
    assert card.ok and card.total == Decimal("1183.00")


def test_33_friday_4pm_dubai_arrives_monday():
    friday_4pm = datetime(2027, 1, 1, 16, 0, tzinfo=DUBAI)
    assert friday_4pm.strftime("%A") == "Friday"
    first, last = arrival(friday_4pm, "dubai", POLICY)
    assert first == last and first.strftime("%A") == "Monday"


# --- the rest of section 6 -------------------------------------------------------------

def test_vat_inside_total():
    q = price_basket(basket(("TL-301-HENNA", 1)), "abu-dhabi", POLICY, TUESDAY_10AM)
    assert q.vat == aed(Decimal("109") * 5 / 105)                    # 5.19


def test_same_day_dubai_is_35_even_above_200():
    q = price_basket(basket(("TL-108", 2)), "dubai", POLICY, TUESDAY_10AM, same_day=True)
    assert q.delivery == Decimal("35.00") and q.ok


def test_same_day_refused_after_noon_and_outside_dubai():
    after_noon = datetime(2026, 12, 29, 12, 30, tzinfo=DUBAI)
    assert "same_day_not_possible" in price_basket(basket(("TL-104", 1)), "dubai", POLICY, after_noon, same_day=True).problems
    assert "same_day_not_possible" in price_basket(basket(("TL-104", 1)), "sharjah", POLICY, TUESDAY_10AM, same_day=True).problems


def test_gift_wrap_and_codes_do_not_touch_fees():
    q = price_basket(basket(("TL-201-W25", 1)), "dubai", POLICY, TUESDAY_10AM, code="AHLAN10", gift_wrap=True, payment="cod")
    # 179 - 17.90 = 161.10, below 200 so +15, wrap +20, cash +10
    assert q.total == Decimal("206.10")


def test_sunday_never_counts():
    saturday_3pm = datetime(2027, 1, 2, 15, 0, tzinfo=DUBAI)          # packed Monday, Dubai +1 = Tuesday
    first, _ = arrival(saturday_3pm, "dubai", POLICY)
    assert first.strftime("%A") == "Tuesday"


def test_refunds():
    assert refund_for(aed(189), "changed_mind") == Decimal("174.00")   # v1 test 35
    assert refund_for(aed(89), "damaged") == Decimal("89.00")
