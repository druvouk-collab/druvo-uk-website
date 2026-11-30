"""Card checkout holds the item in DRUVO before Stripe, then confirms once or releases it."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import get_settings
from app.lib.druvo_api.errors import CatalogApiError
from app.services.order_service import CheckoutLine, WebsiteOrderService
from app.services.stripe_service import RESERVATION_MINUTES, StripeCheckoutService
from app.storage.checkout_store import mark_status

LINES = [CheckoutLine(sku="DRUVO-0001-L-CREAM", quantity=1, unit_price_gbp=20.0)]


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("app.storage.checkout_store.DEFAULT_DB_PATH", tmp_path / "checkout.db")
    for k, v in {"CATALOG_SOURCE": "druvo_api", "DRUVO_API_BASE_URL": "http://druvo.test", "DRUVO_API_KEY": "d" * 43,
                 "STRIPE_SECRET_KEY": "sk_test_fake", "STRIPE_PUBLISHABLE_KEY": "pk_test_fake",
                 "STRIPE_WEBHOOK_SECRET": "whsec_test_fake", "SITE_URL": "https://druvo.test"}.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _orders(order_log):
    orders = MagicMock(spec=WebsiteOrderService)
    orders.validate_stock = AsyncMock(return_value={"ok": True, "lines": []})

    async def reserve(request, *, external_order_id, shipping_gbp=0.0):
        order_log.append(("reserve", external_order_id))
        return {"status": "awaiting_payment", "duplicate": False}

    orders.reserve_for_payment = AsyncMock(side_effect=reserve)
    orders.release_reservation = AsyncMock(side_effect=lambda ref: order_log.append(("release", ref)) or True)
    orders.confirm_payment = AsyncMock(return_value={"status": "received", "duplicate": False})
    orders.submit_after_payment = AsyncMock()
    return orders


@pytest.mark.asyncio
async def test_item_is_held_before_stripe_and_checkout_expires_in_30_minutes():
    log = []
    service = StripeCheckoutService(order_service=_orders(log))

    def create(**kwargs):
        log.append(("stripe", kwargs["expires_at"]))
        return SimpleNamespace(id="cs_test_1", url="https://checkout.stripe.test/1")

    with patch("app.services.stripe_service.stripe.checkout.Session.create", side_effect=create):
        out = await service.create_checkout_session(
            customer_email="buyer@example.test", customer_name="Buyer", lines=LINES, external_order_id="web-hold-1")
    assert [step[0] for step in log] == ["reserve", "stripe"]
    assert abs(log[1][1] - (time.time() + RESERVATION_MINUTES * 60)) < 5
    assert out["session_id"] == "cs_test_1"


@pytest.mark.asyncio
async def test_hold_is_released_if_stripe_session_cannot_be_created():
    log = []
    service = StripeCheckoutService(order_service=_orders(log))
    with patch("app.services.stripe_service.stripe.checkout.Session.create", side_effect=RuntimeError("stripe down")):
        with pytest.raises(RuntimeError):
            await service.create_checkout_session(
                customer_email="b@example.test", customer_name="B", lines=LINES, external_order_id="web-hold-2")
    assert log == [("reserve", "web-hold-2"), ("release", "web-hold-2")]


@pytest.mark.asyncio
async def test_no_stripe_page_when_druvo_refuses_the_hold():
    log = []
    orders = _orders(log)
    orders.reserve_for_payment = AsyncMock(side_effect=CatalogApiError("rejected", cause="http_400"))
    service = StripeCheckoutService(order_service=orders)
    with patch("app.services.stripe_service.stripe.checkout.Session.create") as create:
        with pytest.raises(ValueError, match="no longer available"):
            await service.create_checkout_session(
                customer_email="b@example.test", customer_name="B", lines=LINES, external_order_id="web-hold-3")
    create.assert_not_called()


def _event(kind, ref):
    return {"type": kind, "data": {"object": {
        "id": "cs_test_9", "payment_status": "paid", "payment_intent": "pi_test_9",
        "client_reference_id": ref, "metadata": {"external_order_id": ref,
                                                 "lines_json": '[{"sku":"DRUVO-0001-L-CREAM","quantity":1,"unit_price_gbp":20.0}]'}}}}


@pytest.mark.asyncio
async def test_paid_webhook_confirms_held_order_once():
    from app.storage.checkout_store import save_pending

    log = []
    orders = _orders(log)
    service = StripeCheckoutService(order_service=orders)
    save_pending("web-hold-4", "buyer@example.test", "Buyer",
                 [{"sku": "DRUVO-0001-L-CREAM", "quantity": 1, "unit_price_gbp": 20.0}])
    with patch("app.services.stripe_service.stripe.Webhook.construct_event", return_value=_event("checkout.session.completed", "web-hold-4")):
        first = await service.handle_webhook(b"{}", "sig")
        second = await service.handle_webhook(b"{}", "sig")  # Stripe retries the same event
    assert first["handled"] and not first["duplicate"]
    assert second.get("duplicate") is True
    assert orders.confirm_payment.await_count == 1
    orders.submit_after_payment.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_webhook_releases_the_hold():
    log = []
    service = StripeCheckoutService(order_service=_orders(log))
    with patch("app.services.stripe_service.stripe.Webhook.construct_event", return_value=_event("checkout.session.expired", "web-hold-5")):
        out = await service.handle_webhook(b"{}", "sig")
    assert out["status"] == "expired"
    assert log == [("release", "web-hold-5")]


@pytest.mark.asyncio
async def test_payment_after_release_is_flagged_for_refund():
    log = []
    orders = _orders(log)
    orders.confirm_payment = AsyncMock(side_effect=CatalogApiError("expired", cause="reservation_expired"))
    service = StripeCheckoutService(order_service=orders)
    with patch("app.services.stripe_service.stripe.Webhook.construct_event", return_value=_event("checkout.session.completed", "web-hold-6")):
        with pytest.raises(RuntimeError, match="refund"):
            await service.handle_webhook(b"{}", "sig")
    orders.submit_after_payment.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeat_webhook_after_site_lost_its_records_is_still_one_order():
    # e.g. the website redeployed between Stripe's retries: DRUVO's own check answers "duplicate".
    log = []
    orders = _orders(log)
    orders.confirm_payment = AsyncMock(side_effect=[{"status": "received", "duplicate": False},
                                                    {"status": "received", "duplicate": True}])
    service = StripeCheckoutService(order_service=orders)
    with patch("app.services.stripe_service.stripe.Webhook.construct_event", return_value=_event("checkout.session.completed", "web-hold-7")):
        first = await service.handle_webhook(b"{}", "sig")
        second = await service.handle_webhook(b"{}", "sig")
    assert first["duplicate"] is False and second["duplicate"] is True
    orders.submit_after_payment.assert_not_awaited()
