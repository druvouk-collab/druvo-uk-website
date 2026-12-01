"""Live card checkout must not tell customers it is in test mode."""

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.main import app


def _env(monkeypatch, secret: str, publishable: str) -> None:
    monkeypatch.setenv("CATALOG_SOURCE", "druvo_api")
    monkeypatch.delenv("ORDER_MODE", raising=False)
    monkeypatch.setenv("DRUVO_API_BASE_URL", "http://127.0.0.1:8790")
    monkeypatch.setenv("DRUVO_API_KEY", "d" * 43)
    monkeypatch.setenv("STRIPE_SECRET_KEY", secret)
    monkeypatch.setenv("STRIPE_PUBLISHABLE_KEY", publishable)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_fake")
    monkeypatch.setenv("STRIPE_LIVE_MODE_CONFIRM", "true")
    get_settings.cache_clear()


async def _checkout_html() -> str:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/checkout")
    get_settings.cache_clear()
    assert response.status_code == 200
    return response.text


@pytest.mark.asyncio
async def test_live_keys_show_no_test_mode_wording(monkeypatch):
    _env(monkeypatch, "sk_live_fake", "pk_live_fake")
    html = await _checkout_html()
    assert "Pay securely with Stripe" in html
    assert "(test mode)" not in html
    assert "test-mode card payment" not in html
    assert "Secure card payment via Stripe" in html
    assert 'data-stripe-test-mode="false"' in html


@pytest.mark.asyncio
async def test_sandbox_keys_say_test_mode(monkeypatch):
    _env(monkeypatch, "sk_test_fake", "pk_test_fake")
    html = await _checkout_html()
    assert "Pay securely with Stripe (test mode)" in html
    assert 'data-stripe-test-mode="true"' in html
