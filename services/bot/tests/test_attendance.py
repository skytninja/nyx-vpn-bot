from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update

from app import attendance, order_storage
from app.storage import ensure_user


@pytest.fixture(autouse=True)
def reset_attendance():
    order_storage.query("TRUNCATE bot_daily_visitors, bot_attendance_reports")


def test_daily_visitors_across_ekb_midnight():
    ensure_user(20, "old_user")
    order_storage.query(
        "UPDATE users SET created_at='2025-01-01T00:00:00Z' WHERE tg_id=20"
    )
    before = datetime.fromisoformat("2026-01-02T18:59:00+00:00")
    after = datetime.fromisoformat("2026-01-02T19:00:00+00:00")
    attendance.record_visit(10, "new_user", before)
    attendance.record_visit(10, "new_user", before)
    attendance.record_visit(10, None, after)
    attendance.record_visit(20, None, after)
    attendance.record_visit(30, None, after)

    report = attendance.format_report(after.astimezone(attendance.EKB).date())
    assert "Всего посетителей: 3" in report
    assert "Новых: 1" in report
    assert "Вернувшихся: 2" in report
    assert "Telegram ID 30 — tg://user?id=30" in report

    report = attendance.format_report(before.astimezone(attendance.EKB).date())
    assert "Всего посетителей: 1" in report
    assert "Новых: 1" in report
    assert "Telegram ID 10 — https://t.me/new_user" in report


@pytest.mark.asyncio
async def test_middleware_counts_message_and_callback_and_passes_through(monkeypatch):
    visit = AsyncMock()
    monkeypatch.setattr(attendance.asyncio, "to_thread", visit)
    middleware = attendance.AttendanceMiddleware()
    handler = AsyncMock(return_value="handled")
    user = {"id": 41, "is_bot": False, "first_name": "Test"}
    message = {
        "message_id": 1, "date": 1767376800,
        "chat": {"id": 41, "type": "private"}, "from": user, "text": "/start",
    }
    callback = {"id": "1", "from": user, "message": message,
                "chat_instance": "1", "data": "ignored"}
    for kind, body in [("message", message), ("callback_query", callback)]:
        update = Update.model_validate({"update_id": 1, kind: body})
        assert await middleware(handler, update, {}) == "handled"
    service = Update.model_validate({"update_id": 2})
    assert await middleware(handler, service, {}) == "handled"
    assert visit.await_count == 2
    assert handler.await_count == 3


@pytest.mark.asyncio
async def test_send_retries_and_marks_success(monkeypatch):
    send = AsyncMock(side_effect=[OSError("offline"), None])
    monkeypatch.setattr(attendance, "send_report_email", send)
    now = datetime.fromisoformat("2026-01-03T08:45:00+05:00")
    await attendance.deliver_report(now)
    await attendance.deliver_report(now)
    await attendance.deliver_report(now)
    assert send.await_count == 2
    day, body = send.await_args.args
    assert day.isoformat() == "2026-01-02"
    assert "Всего посетителей: 0" in body


def test_latest_username_even_if_update_arrives_out_of_order():
    later = datetime.fromisoformat("2026-01-03T18:00:00+05:00")
    earlier = datetime.fromisoformat("2026-01-03T10:00:00+05:00")
    attendance.record_visit(10, "latest", later)
    attendance.record_visit(10, "old_name", earlier)

    report = attendance.format_report(later.date())
    assert "Telegram ID 10 — https://t.me/latest" in report


@pytest.mark.asyncio
async def test_delivery_window_and_email(monkeypatch):
    smtp = AsyncMock(return_value=({}, "accepted"))
    monkeypatch.setattr(attendance.aiosmtplib, "send", smtp)
    monkeypatch.setattr(attendance, "get_smtp_settings", lambda: {
        "host": "smtp.example.test", "port": 587, "login": "sender@example.test",
        "password": "test", "to_email": "recipient@example.test",
    })
    early = datetime.fromisoformat("2026-01-03T08:44:00+05:00")
    valid = datetime.fromisoformat("2026-01-03T08:45:00+05:00")

    await attendance.deliver_report(early)
    await attendance.deliver_report(valid, start_date=valid.date())
    smtp.assert_not_awaited()

    await attendance.deliver_report(valid)
    smtp.assert_awaited_once()
    message = smtp.await_args.args[0]
    assert message["Subject"] == "[NYX Analytics] 2026-01-02"
    assert message["To"] == "recipient@example.test"
    assert "Всего посетителей: 0" in message.get_content()


@pytest.mark.asyncio
async def test_concurrent_deliveries_only_send_once(monkeypatch):
    from asyncio import create_task, to_thread
    from threading import Event

    sending, release = Event(), Event()

    async def hold_send(*_):
        sending.set()
        assert await to_thread(release.wait, 5)

    send = AsyncMock(side_effect=hold_send)
    monkeypatch.setattr(attendance, "send_report_email", send)
    now = datetime.fromisoformat("2026-01-03T08:45:00+05:00")
    first = create_task(attendance.deliver_report(now))
    try:
        assert await to_thread(sending.wait, 5)
        await attendance.deliver_report(now)
        send.assert_awaited_once()
    finally:
        release.set()
        await first
