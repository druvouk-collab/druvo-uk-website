"""Order by email connected to DRUVO Website Orders (ORDER_MODE=email, payments off)."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.main import app
from app.routes import checkout_api
from app.services.order_service import WebsiteOrderService, clean_email_order_ref, new_email_order_ref

LINE = {"sku": "DRUVO-0002-XL-BEIGE", "quantity": 1, "unit_price_gbp": 27.99}
BODY = {
    "customer_email": "buyer@example.test",
    "customer_name": "Test Buyer",
    "delivery_postcode": "DN1 1AA",
    "phone": "07000 000000",
    "external_order_id": "DRUVO-W-TEST0BEIGE",
    "lines": [LINE],
}


class FakeDruvo:
    """Stands in for DRUVO's API: keeps orders by reference and one Beige XL in stock."""

    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.stock = {"DRUVO-0002-XL-BEIGE": 1}
        self.submitted: list[dict] = []

    async def get_order(self, ref):
        return self.orders.get(ref)

    async def check_stock(self, lines):
        results = [
            {"sku": l["sku"], "sufficient": self.stock.get(l["sku"], 0) >= l["quantity"]} for l in lines
        ]
        return {"ok": all(r["sufficient"] for r in results), "lines": results}

    async def submit_order(self, payload):
        self.submitted.append(payload)
        ref = payload["external_order_id"]
        if ref in self.orders:
            return {"status": "received", "duplicate": True}
        for line in payload["lines"]:
            self.stock[line["sku"]] -= line["quantity"]
        self.orders[ref] = {"status": "received"}
        return {"order_id": 1, "status": "received", "duplicate": False}


@pytest.fixture
def connected(monkeypatch):
    monkeypatch.setenv("CATALOG_SOURCE", "druvo_api")
    monkeypatch.setenv("ORDER_MODE", "email")
    monkeypatch.setenv("DRUVO_API_BASE_URL", "http://druvo.test")
    monkeypatch.setenv("DRUVO_API_KEY", "test-key-not-real")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_not_real")
    monkeypatch.setenv("STRIPE_PUBLISHABLE_KEY", "pk_test_not_real")
    get_settings.cache_clear()
    fake = FakeDruvo()
    monkeypatch.setattr(checkout_api, "orders", WebsiteOrderService(client=fake))
    yield fake
    get_settings.cache_clear()


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def test_email_mode_keeps_payments_off_even_with_stripe_keys(connected):
    settings = get_settings()
    assert settings.email_orders_enabled and settings.email_orders_connected
    assert settings.payments_enabled is False


def test_static_mode_is_email_but_not_connected(monkeypatch):
    monkeypatch.setenv("CATALOG_SOURCE", "static")
    get_settings.cache_clear()
    assert get_settings().email_orders_enabled and not get_settings().email_orders_connected


def test_order_refs_are_unique_and_validated():
    refs = {new_email_order_ref() for _ in range(200)}
    assert len(refs) == 200 and all(clean_email_order_ref(r) == r for r in refs)
    assert clean_email_order_ref("drop table; --") == ""
    assert clean_email_order_ref("druvo-w-abcde12345") == "DRUVO-W-ABCDE12345"


@pytest.mark.asyncio
async def test_email_order_reaches_druvo_once_on_retry(connected, client):
    first = await client.post("/api/checkout/email-order", json=BODY)
    assert first.status_code == 200, first.text
    assert first.json() == {"order_ref": "DRUVO-W-TEST0BEIGE", "duplicate": False, "status": "received"}
    sent = connected.submitted[0]
    assert sent["payment_provider"] == "email_order"
    assert sent["delivery_postcode"] == "DN1 1AA" and sent["phone"] == "07000 000000"
    assert connected.stock["DRUVO-0002-XL-BEIGE"] == 0

    retry = await client.post("/api/checkout/email-order", json=BODY)
    assert retry.status_code == 200
    assert retry.json()["duplicate"] is True
    assert len(connected.submitted) == 1  # retry never re-sent the order
    assert connected.stock["DRUVO-0002-XL-BEIGE"] == 0


@pytest.mark.asyncio
async def test_new_order_for_sold_item_is_refused(connected, client):
    await client.post("/api/checkout/email-order", json=BODY)
    other = dict(BODY, external_order_id="DRUVO-W-SECOND0001")
    response = await client.post("/api/checkout/email-order", json=other)
    assert response.status_code == 400
    assert "no longer available" in response.json()["detail"]


@pytest.mark.asyncio
async def test_bad_reference_is_replaced_and_postcode_required(connected, client):
    response = await client.post("/api/checkout/email-order", json=dict(BODY, external_order_id="<script>"))
    assert response.status_code == 200
    assert clean_email_order_ref(response.json()["order_ref"])
    missing = await client.post(
        "/api/checkout/email-order", json=dict(BODY, delivery_postcode="", external_order_id="")
    )
    assert missing.status_code == 400


@pytest.mark.asyncio
async def test_email_order_route_off_unless_connected(client):
    response = await client.post("/api/checkout/email-order", json=BODY)
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_checkout_page_shows_connected_form(connected, client, monkeypatch):
    from app.lib.druvo_api.client import DruvoApiClient

    async def up(self, timeout=3.0):
        return True

    monkeypatch.setattr(DruvoApiClient, "is_reachable", up)  # DRUVO answering
    page = await client.get("/checkout")
    assert page.status_code == 200
    assert 'id="email-order-form"' in page.text and 'id="email-order-submit"' in page.text
    assert "mailto:" in page.text  # written-email fallback still offered


@pytest.mark.asyncio
async def test_checkout_says_ordering_unavailable_when_druvo_is_offline(connected, client, monkeypatch):
    from app.lib.druvo_api.client import DruvoApiClient

    async def down(self, timeout=3.0):
        return False

    monkeypatch.setattr(DruvoApiClient, "is_reachable", down)
    page = await client.get("/checkout")
    assert page.status_code == 200
    assert 'id="ordering-unavailable"' in page.text
    assert "Ordering is temporarily unavailable" in page.text
    assert 'id="email-order-form"' not in page.text and 'id="email-order-submit"' not in page.text


@pytest.mark.asyncio
async def test_checkout_shows_form_when_druvo_answers(connected, client, monkeypatch):
    from app.lib.druvo_api.client import DruvoApiClient

    async def up(self, timeout=3.0):
        return True

    monkeypatch.setattr(DruvoApiClient, "is_reachable", up)
    page = await client.get("/checkout")
    assert 'id="email-order-form"' in page.text and 'id="ordering-unavailable"' not in page.text
    assert page.text.count('id="email-order-panel"') == 1


@pytest.mark.asyncio
async def test_product_page_is_temporarily_unavailable_not_404_when_druvo_offline(connected, client, monkeypatch):
    import httpx

    from app.lib.druvo_api.client import DruvoApiClient
    from app.lib.druvo_api.errors import CatalogApiError

    for failure in (CatalogApiError("Could not reach DRUVO API.", cause="ConnectError"),
                    httpx.HTTPStatusError("530", request=httpx.Request("GET", "http://x"), response=httpx.Response(530))):
        async def boom(self, slug, _f=failure):
            raise _f

        monkeypatch.setattr(DruvoApiClient, "get_product", boom)
        page = await client.get("/product/druvo-0002")
        assert page.status_code == 503
        assert page.headers.get("retry-after") == "300"
        assert "Temporarily unavailable" in page.text

    async def missing(self, slug):
        return None

    monkeypatch.setattr(DruvoApiClient, "get_product", missing)
    assert (await client.get("/product/no-such-item")).status_code == 404


@pytest.mark.asyncio
async def test_static_mode_checkout_has_one_order_panel(client, monkeypatch):
    monkeypatch.setenv("CATALOG_SOURCE", "static")
    get_settings.cache_clear()
    page = await client.get("/checkout")
    assert page.text.count('id="email-order-panel"') == 1
    assert page.text.count("No payment is taken on this website") == 1
    assert 'id="email-order-link"' in page.text
