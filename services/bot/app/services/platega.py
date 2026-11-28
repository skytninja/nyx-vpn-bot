"""Platega checkout, confirmation, and delivery via the durable VPN order flow."""

import logging
import os
from decimal import Decimal
from hmac import compare_digest
from json import JSONDecodeError
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from aiohttp import web

from app import order_storage as orders
from app.config import load_env
from app.services.subscriptions import PurchaseUnavailable, apply_order, check_purchase
from app.storage import ensure_user

logger = logging.getLogger(__name__)
API_URL = "https://api.payplatform.cc"
WEBHOOK_PATH = "/payments/platega/callback"


def credentials():
    load_env()
    merchant = os.getenv("PLATEGA_MERCHANT_ID", "").strip()
    secret = os.getenv("PLATEGA_API_KEY", "").strip()
    return {"X-MerchantId": merchant, "X-Secret": secret} if merchant and secret else None


async def request(method, path, **kwargs):
    headers = credentials()
    if not headers:
        raise RuntimeError("Platega credentials are missing")
    async with httpx.AsyncClient(base_url=API_URL, headers=headers, timeout=10) as client:
        response = await client.request(method, path, **kwargs)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Invalid Platega response")
    return data


async def create_checkout(tg_id, username, months, days, amount, return_url):
    if amount <= 0 or days <= 0:
        raise ValueError("Invalid tariff")
    ensure_user(tg_id, username)
    with orders.user_lock(tg_id):
        existing = orders.open_order(tg_id)
        if existing:
            if not existing["provider_transaction_id"]:
                raise PurchaseUnavailable("У вас есть незавершённый заказ. Напишите @nyxsupportvpn.")
            if existing["status"] == "draft":
                await reconcile(existing)
                existing = orders.order(existing["id"])
            if existing["status"] == "draft":
                return existing
            if existing["status"] != "rejected":
                raise PurchaseUnavailable("Оплата подтверждена. Ожидайте активации подписки.")

        await check_purchase(tg_id)
        payload = f"nyx-{uuid4()}"
        data = await request(
            "POST", "/v2/transaction/process",
            json={
                "paymentDetails": {"amount": amount, "currency": "RUB"},
                "description": f"NYX VPN, {months} мес.",
                "return": return_url,
                "failedUrl": return_url,
                "payload": payload,
                "metadata": {"user_email": f"{tg_id}@telegram.org", "userId": str(tg_id)},
            },
        )
        transaction_id = str(UUID(data["transactionId"]))
        checkout_url = data["url"]
        parsed = urlsplit(checkout_url)
        if data["status"] != "PENDING" or parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("Invalid Platega checkout")
        return orders.query(
            """INSERT INTO vpn_orders
               (tg_id, kind, months, days, amount, provider_transaction_id, provider_payload, checkout_url)
               VALUES (%s,'payment',%s,%s,%s,%s,%s,%s) RETURNING *""",
            (tg_id, months, days, amount, transaction_id, payload, checkout_url),
        )


def matches_amount(data, expected):
    amount = data["paymentDetails"]["amount"]
    if type(amount) not in (int, float):
        return False
    if amount == expected:
        return True
    # Platega can include the buyer's fee in paymentDetails.amount.
    commission = data.get("comission")
    paid = data.get("paidAmount")
    if (
        data.get("status") != "CONFIRMED"
        or data.get("comissionType") != 0
        or type(commission) not in (int, float)
        or type(paid) not in (int, float)
        or not 0 < commission < amount
        or paid != amount
    ):
        return False
    return Decimal(str(amount)) - Decimal(str(commission)) == expected


async def reconcile(entry):
    transaction_id = str(entry["provider_transaction_id"])
    data = await request("GET", f"/transaction/{transaction_id}")
    details = data["paymentDetails"]
    if (
        str(UUID(data["id"])) != transaction_id
        or data["payload"] != entry["provider_payload"]
        or details["currency"] != "RUB"
        or not matches_amount(data, entry["amount"])
    ):
        raise ValueError("Platega transaction does not match order")
    status = data["status"]
    if status == "CONFIRMED":
        orders.query(
            """UPDATE vpn_orders SET status='submitted', updated_at=NOW()
               WHERE id=%s AND status IN ('draft','rejected')""",
            (entry["id"],),
        )
    elif status in {"CANCELED", "CHARGEBACK", "CHARGEBACKED"}:
        orders.query(
            """UPDATE vpn_orders SET status='rejected', updated_at=NOW()
               WHERE id=%s AND status IN ('draft','submitted')""",
            (entry["id"],),
        )
    return status


async def webhook(request):
    headers = credentials()
    if not headers or not all(
        compare_digest(request.headers.get(key, "").encode(), value.encode())
        for key, value in headers.items()
    ):
        return web.Response(status=401)
    try:
        data = await request.json()
        transaction_id = str(UUID(data["id"]))
    except (JSONDecodeError, ValueError, TypeError, KeyError, AttributeError):
        return web.Response(status=400)

    entry = orders.query(
        "SELECT * FROM vpn_orders WHERE provider_transaction_id=%s",
        (transaction_id,),
    )
    if entry and entry["status"] in ("draft", "submitted", "rejected"):
        try:
            with orders.user_lock(entry["tg_id"]):
                status = await reconcile(orders.order(entry["id"]))
                if data.get("status") == "CONFIRMED" and status in {"PENDING", "CANCELED"}:
                    return web.Response(status=503)
        except Exception:
            logger.exception("Platega confirmation failed for order %s", entry["id"])
            return web.Response(status=503)
    if entry and data.get("status") in {"CHARGEBACK", "CHARGEBACKED", "PARTIALLY_REFUNDED"}:
        logger.warning("Review Platega refund for order %s (%s)", entry["id"], transaction_id)
    return web.Response(status=200)


def webhook_app():
    app = web.Application(client_max_size=16 * 1024)
    app.router.add_post(WEBHOOK_PATH, webhook)
    return app


async def reconcile_pending():
    entries = orders.query(
        """SELECT id, tg_id FROM vpn_orders
           WHERE provider_transaction_id IS NOT NULL AND status='draft'
             AND updated_at < NOW() - INTERVAL '2 minutes'
           ORDER BY updated_at LIMIT 15""",
        one=False,
    )
    for entry in entries:
        try:
            with orders.user_lock(entry["tg_id"]):
                current = orders.order(entry["id"])
                if current["status"] == "draft":
                    orders.query(
                        "UPDATE vpn_orders SET updated_at=NOW() WHERE id=%s",
                        (entry["id"],),
                    )
                    await reconcile(current)
        except Exception:
            logger.exception("Platega reconciliation failed for order %s", entry["id"])


async def deliver_orders(bot):
    entries = orders.query(
        """SELECT id, tg_id FROM vpn_orders
           WHERE provider_transaction_id IS NOT NULL AND status IN ('submitted','applying')
           ORDER BY updated_at LIMIT 50""",
        one=False,
    )
    for entry in entries:
        try:
            _, user, _ = await apply_order(entry["id"])
            if user:
                await bot.send_message(
                    entry["tg_id"],
                    "Оплата подтверждена. Подписка активна. Ссылка доступна в личном кабинете.",
                )
        except Exception:
            # Move failed deliveries to the back of the queue. The saved target date
            # makes retries safe if Remnawave already applied the extension.
            orders.query(
                "UPDATE vpn_orders SET updated_at=NOW() WHERE id=%s",
                (entry["id"],),
            )
            logger.exception("Platega delivery failed for order %s", entry["id"])
