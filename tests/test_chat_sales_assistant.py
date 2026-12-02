"""DRUVO UK Assistant sales answers: offers (active/expired), find my size (incl. sold out), delivery dates."""
from dataclasses import dataclass, field
from datetime import datetime

import pytest

from app.services.chat_sales_service import UK_TZ, ChatSalesService, delivery_window
from app.services.promotion_service import Promotion
from app.types.commerce import Product, ProductVariant


@dataclass
class _Policies:
    delivery_summary: str = "Standard UK delivery: 2–4 working days — £3.99 (free on orders over £75.00), dispatched within 1–2 working days."
    returns_summary: str = "You can cancel and return any item within 14 days of receiving it, for any reason."


@dataclass
class _Snap:
    live_products: list
    promotions: list = field(default_factory=list)
    policies: _Policies = field(default_factory=_Policies)
    site_url: str = "https://druvo.uk"
    degraded: bool = False


def _jacket(stock_l=1, stock_m=2, sale=False):
    return Product(
        id="18", slug="druvo-0002", name="Men's Corduroy Shacket Jacket", description="", category_slug="jackets",
        category_name="Jackets", brand="", condition="New", images=[],
        variants=[ProductVariant("J-L-GREEN", "L", "Green", stock_l, 25.0 if sale else 31.43),
                  ProductVariant("J-M-GREEN", "M", "Green", stock_m, 25.0 if sale else 31.43)],
        catalog_status="live", is_on_sale=sale, sale_price_gbp=25.0 if sale else None,
        compare_at_price_gbp=31.43 if sale else None)


NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UK_TZ)  # Wednesday


def _promo(end_at):
    return Promotion(id=1, name="Winter Sale", discount_type="percentage", discount_value=20,
                     min_spend_gbp=30, promo_code="WINTER20", start_at="2026-12-01T00:00:00Z", end_at=end_at)


# ---- offers ----
def test_active_offer_shows_benefit_conditions_expiry_and_sale_prices():
    snap = _Snap([_jacket(sale=True)], [_promo("2026-12-07T23:59:00Z")])
    r = ChatSalesService().offers_reply(snap, NOW)
    assert "Winter Sale" in r.text and "20% off" in r.text
    assert "orders over £30.00" in r.text and "WINTER20" in r.text
    assert "Ends Mon 7 Dec at 23:59" in r.text
    assert "now £25.00, was £31.43" in r.text and "save £6.43" in r.text
    assert r.products and r.products[0].slug == "druvo-0002"


def test_expired_offer_is_not_shown_and_says_no_offers():
    snap = _Snap([_jacket()], [_promo("2026-12-01T23:59:00Z")])
    r = ChatSalesService().offers_reply(snap, NOW)
    assert "no offers running right now" in r.text and "Winter Sale" not in r.text


def test_offer_question_detection():
    s = ChatSalesService()
    for q in ("What's on sale?", "Any offers?", "got any discount codes", "Shop offers"):
        assert s.is_offers_question(q.lower()), q


# ---- find my size ----
def test_find_my_size_without_size_lists_sizes_in_stock():
    r = ChatSalesService().size_reply("Find my size", _Snap([_jacket()]))
    assert "What size are you after?" in r.text and "L (1 item)" in r.text and "M (1 item)" in r.text


def test_size_in_stock_shows_product_price_and_link():
    r = ChatSalesService().size_reply("Anything in size L?", _Snap([_jacket()]))
    assert "In stock in size L" in r.text and "£31.43" in r.text and "/product/druvo-0002" in r.text


def test_size_sold_out_says_so_and_offers_other_sizes():
    r = ChatSalesService().size_reply("Do you have size L?", _Snap([_jacket(stock_l=0)]))
    assert "nothing is in stock in size L" in r.text
    assert "sold out in L" in r.text and "still available in M" in r.text
    assert r.products == []


# ---- delivery dates ----
def test_delivery_window_skips_weekends():
    earliest, latest = delivery_window(NOW)  # Wed 2 Dec: dispatch Thu–Fri, +2..4 working days
    assert (earliest.isoformat(), latest.isoformat()) == ("2026-12-07", "2026-12-10")


def test_by_friday_is_estimate_and_unlikely_this_week():
    r = ChatSalesService().delivery_date_reply("Will it arrive by Friday?", _Snap([]), NOW)
    assert "unlikely to arrive by Friday" in r.text
    assert "estimate, not guaranteed" in r.text and "can't guarantee" in r.text


def test_next_week_friday_is_likely_but_still_an_estimate():
    r = ChatSalesService().delivery_date_reply("Will it arrive by 11 December?", _Snap([]), NOW)
    assert r.text.startswith("Yes — it should arrive by") and "estimate" in r.text


def test_christmas_bank_holidays_push_dates_back():
    late = datetime(2026, 12, 22, 9, 0, tzinfo=UK_TZ)  # Tue before Christmas
    earliest, latest = delivery_window(late)
    assert earliest.isoformat() == "2026-12-29" and latest.isoformat() == "2027-01-04"
    r = ChatSalesService().delivery_date_reply("Will it get here before Christmas?", _Snap([]), late)
    assert "unlikely" in r.text


def test_abroad_and_remote_destinations():
    s = ChatSalesService()
    assert "only deliver to UK addresses" in s.delivery_date_reply("Can it arrive in France by Friday?", _Snap([]), NOW).text
    assert "Northern Ireland" in s.delivery_date_reply("When will it arrive in Belfast?", _Snap([]), NOW).text
    assert "Where is it going" in s.delivery_date_reply("When will it arrive?", _Snap([]), NOW).text


def test_delivery_and_returns_combined_answer_has_tracking():
    r = ChatSalesService().delivery_and_returns_reply(_Snap([]))
    assert "**Delivery:**" in r.text and "**Returns:**" in r.text and "/account/orders" in r.text


# ---- existing orders ----
def test_where_is_my_order_points_to_secure_tracking_page():
    import asyncio
    from types import SimpleNamespace
    from app.services.chat_order_tracking_service import ChatOrderTrackingService

    settings = SimpleNamespace(email_orders_enabled=False, contact_email="x@y.z", openai_api_key="", chat_model="")
    orders = SimpleNamespace(live_orders_enabled=True)
    presentation = SimpleNamespace(present=lambda text, locale: asyncio.sleep(0, result=text))
    svc = ChatOrderTrackingService(settings=settings, orders=orders, presentation=presentation)
    r = asyncio.run(svc.handle("Where is my order?", [], "en-GB"))
    assert "order number" in r.reply and "/account/orders" in r.reply


def test_budget_question_after_quick_button_is_not_filtered_by_button_words():
    from types import SimpleNamespace
    from app.services.chat_commerce_service import ChatCommerceService

    svc = ChatCommerceService.__new__(ChatCommerceService)
    snap = _Snap([_jacket()])
    hist = [SimpleNamespace(role="user", content="Find my size"),
            SimpleNamespace(role="user", content="Any offers?")]
    assert svc._catalogue_tokens("Find my size", snap) == []
    assert svc._catalogue_tokens("any jackets?", snap) == ["jackets"]
    svc._knowledge = SimpleNamespace(product_by_slug=lambda s, slug: None)
    assert svc._build_category_context("", hist, [], snap) == ""
    r = svc._under_price_answer(35, snap, "")
    assert "Corduroy" in r.text
