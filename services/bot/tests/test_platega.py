"""Exercise checkout and callbacks with local PostgreSQL and fake provider HTTP."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import order_storage as orders
from app import storage
from app.services import platega, subscriptions
from test_remna import NOW, Panel, account

TRANSACTION_ID = "50f9f8fb-3681-4b81-82d5-92a9253c7f38"
REPLACEMENT_ID = "03a75132-2e56-4e48-995a-aa32f6bfaffc"
RETURN_URL = "https://t.me/nyx_example_bot"
CHECKOUT_URL = "https://pay.example.test/checkout"
HEADERS = {"X-MerchantId": "test-merchant", "X-Secret": "test-key"}


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("PLATEGA_MERCHANT_ID", HEADERS["X-MerchantId"])
    monkeypatch.setenv("PLATEGA_API_KEY", HEADERS["X-Secret"])
    state = SimpleNamespace(status="PENDING", amount=570, payload=None, posts=0, fee={})

    def reply(request):
        assert request.headers["X-MerchantId"] == HEADERS["X-MerchantId"]
        assert request.headers["X-Secret"] == HEADERS["X-Secret"]
        if request.method == "POST":
            assert request.url.path == "/v2/transaction/process"
            body = json.loads(request.content)
            assert body["paymentDetails"] == {"amount": 570, "currency": "RUB"}
            assert body["metadata"] == {"user_email": "100@telegram.org", "userId": "100"}
            assert body["return"] == body["failedUrl"] == RETURN_URL
            transaction_id = TRANSACTION_ID if state.posts == 0 else REPLACEMENT_ID
            state.posts += 1
            if transaction_id == TRANSACTION_ID:
                state.payload = body["payload"]
            return httpx.Response(
                200,
                json={"transactionId": transaction_id, "url": CHECKOUT_URL, "status": "PENDING"},
            )

        assert request.method == "GET"
        assert request.url.path == f"/transaction/{TRANSACTION_ID}"
        return httpx.Response(
            200, json={
                "id": TRANSACTION_ID,
                "status": state.status,
                "payload": state.payload,
                "paymentDetails": {"amount": state.amount, "currency": "RUB"},
                **state.fee,
            }
        )

    transport = httpx.MockTransport(reply)
    client_cls = httpx.AsyncClient
    monkeypatch.setattr(
        platega.httpx, "AsyncClient",
        lambda **kwargs: client_cls(transport=transport, **kwargs),
    )
    return state


async def create_checkout():
    return await platega.create_checkout(100, "test", 3, 90, 570, RETURN_URL)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_fee", [False, True])
async def test_payment_confirms_and_extends_existing_subscription_once(provider, monkeypatch, with_fee):
    panel = Panel(account())
    monkeypatch.setattr(subscriptions, "RemnawaveClient", lambda: panel)
    storage.ensure_user(100, "test")
    storage.ensure_user(200, "referrer")
    storage.set_referrer(100, 200)
    subscriptions.save_user(100, panel, panel.user)
    bot = SimpleNamespace(send_message=AsyncMock())

    checkout = await create_checkout()
    assert checkout["checkout_url"] == CHECKOUT_URL
    duplicate = await create_checkout()
    assert duplicate["id"] == checkout["id"] and provider.posts == 1
    assert checkout["status"] == "draft" and panel.patch_calls == 0

    async with TestClient(TestServer(platega.webhook_app())) as client:
        body = {"id": TRANSACTION_ID, "status": "CONFIRMED"}
        provider.status = "CONFIRMED"
        if with_fee:
            provider.amount = 615.6
            provider.fee = {"comissionType": 0, "comission": 45.6, "paidAmount": 615.6}
        assert (await client.post(platega.WEBHOOK_PATH, json=body)).status == 401
        assert orders.order(checkout["id"])["status"] == "draft"
        for _ in range(2):
            result = await client.post(platega.WEBHOOK_PATH, json=body, headers=HEADERS)
            assert result.status == 200
            await platega.deliver_orders(bot)

    assert orders.order(checkout["id"])["status"] == "approved"
    assert storage.get_subscription_meta(100)["end_at"] == NOW + timedelta(days=100)
    assert storage.get_referral_info(200)["referral_balance"] == 75
    assert panel.patch_calls == 1
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_webhook_requires_matching_authoritative_payment(provider, monkeypatch):
    panel = Panel()
    monkeypatch.setattr(subscriptions, "RemnawaveClient", lambda: panel)
    checkout = await create_checkout()
    bot = SimpleNamespace(send_message=AsyncMock())

    async with TestClient(TestServer(platega.webhook_app())) as client:
        body = {"id": TRANSACTION_ID, "status": "CONFIRMED"}
        result = await client.post(platega.WEBHOOK_PATH, json=body, headers=HEADERS)
        assert result.status == 503
        assert orders.order(checkout["id"])["status"] == "draft"

        provider.status = "CONFIRMED"
        provider.amount = 569
        result = await client.post(platega.WEBHOOK_PATH, json=body, headers=HEADERS)
        assert result.status == 503
        assert orders.order(checkout["id"])["status"] == "draft"

        provider.status = "CANCELED"
        provider.amount = 570
        result = await client.post(
            platega.WEBHOOK_PATH, json={**body, "status": "CANCELED"}, headers=HEADERS
        )
        assert result.status == 200
        assert orders.order(checkout["id"])["status"] == "rejected"

    await platega.deliver_orders(bot)
    assert not panel.create_calls
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_confirmation_applies_with_replacement_checkout(provider, monkeypatch):
    panel = Panel(account())
    monkeypatch.setattr(subscriptions, "RemnawaveClient", lambda: panel)
    storage.ensure_user(100, "test")
    subscriptions.save_user(100, panel, panel.user)
    original = await create_checkout()
    provider.status = "CANCELED"
    replacement = await create_checkout()
    assert original["id"] != replacement["id"] and provider.posts == 2
    assert orders.order(original["id"])["status"] == "rejected"

    provider.status = "CONFIRMED"
    async with TestClient(TestServer(platega.webhook_app())) as client:
        result = await client.post(
            platega.WEBHOOK_PATH,
            json={"id": TRANSACTION_ID, "status": "CONFIRMED"},
            headers=HEADERS,
        )
        assert result.status == 200

    await platega.deliver_orders(SimpleNamespace(send_message=AsyncMock()))
    assert orders.order(original["id"])["status"] == "approved"
    assert orders.order(replacement["id"])["status"] == "draft"
    assert storage.get_subscription_meta(100)["end_at"] == NOW + timedelta(days=100)
