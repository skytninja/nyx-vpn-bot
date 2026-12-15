"""Count daily Telegram visitors and deliver the closed day's report."""

import asyncio
import logging
import os
import re
import ssl
from contextlib import closing
from datetime import date, datetime, time, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import aiosmtplib
import certifi
import psycopg2
from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.types import Update

from app.config import get_database_url, get_smtp_settings, load_env

logger = logging.getLogger(__name__)
EKB = ZoneInfo("Asia/Yekaterinburg")
REPORT_TIME = time(8, 45)
REPORT_LOCK_NAMESPACE = 746219
USERNAME = re.compile(r"[A-Za-z0-9_]{1,32}")


def _connect():
    return psycopg2.connect(
        get_database_url(),
        connect_timeout=3,
        options="-c statement_timeout=3000 -c lock_timeout=1500",
    )


def first_report_date() -> date | None:
    load_env()
    value = os.getenv("NYX_ATTENDANCE_FROM")
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        logger.error("NYX_ATTENDANCE_FROM must be a YYYY-MM-DD date")
        return None


class AttendanceMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: Update, data):
        message = event.message
        callback = event.callback_query
        if message and message.chat.type == ChatType.PRIVATE:
            user, seen_at = message.from_user, message.date
        elif callback and (
            callback.inline_message_id
            or (callback.message and callback.message.chat.type == ChatType.PRIVATE)
        ):
            user, seen_at = callback.from_user, datetime.now(EKB)
        else:
            return await handler(event, data)

        if user and not user.is_bot:
            try:
                await asyncio.to_thread(record_visit, user.id, user.username, seen_at)
            except Exception as exc:
                logger.warning("Bot attendance write failed (%s)", type(exc).__name__)
        return await handler(event, data)


def record_visit(tg_id: int, username: str | None, seen_at: datetime) -> None:
    visit_date = seen_at.astimezone(EKB).date()
    with closing(_connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO bot_daily_visitors (visit_date, tg_id, username, first_seen, last_seen)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (visit_date, tg_id) DO UPDATE
                SET first_seen = LEAST(bot_daily_visitors.first_seen, EXCLUDED.first_seen),
                    last_seen = GREATEST(bot_daily_visitors.last_seen, EXCLUDED.last_seen),
                    username = CASE WHEN EXCLUDED.last_seen >= bot_daily_visitors.last_seen
                        THEN EXCLUDED.username ELSE bot_daily_visitors.username END
            """,
            (visit_date, tg_id, username, seen_at, seen_at),
        )


def format_report(report_date: date) -> str:
    day_start = datetime.combine(report_date, time.min, tzinfo=EKB)
    with closing(_connect()) as conn, conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.tg_id, v.username,
                (u.created_at IS NULL OR u.created_at >= %s)
                AND NOT EXISTS (
                    SELECT 1 FROM bot_daily_visitors old
                    WHERE old.tg_id = v.tg_id AND old.visit_date < v.visit_date
                ) AS is_new
            FROM bot_daily_visitors v
            LEFT JOIN users u ON u.tg_id = v.tg_id
            WHERE v.visit_date = %s
            ORDER BY v.first_seen, v.tg_id
            """,
            (day_start, report_date),
        )
        visitors = cur.fetchall()

    new, returning = [], []
    for tg_id, username, is_new in visitors:
        profile = (
            f"https://t.me/{username}" if username and USERNAME.fullmatch(username)
            else f"tg://user?id={tg_id}"
        )
        (new if is_new else returning).append(f"Telegram ID {tg_id} — {profile}")
    return "\n".join([
        f"NYX VPN · {report_date.isoformat()} (Екатеринбург)",
        f"Всего посетителей: {len(visitors)}",
        f"Новых: {len(new)}",
        f"Вернувшихся: {len(returning)}",
        "", "Новые", *(new or ["—"]),
        "", "Вернувшиеся", *(returning or ["—"]),
    ])


async def send_report_email(report_date: date, body: str) -> None:
    settings = get_smtp_settings()
    message = EmailMessage()
    message["From"] = settings["login"]
    message["To"] = settings["to_email"]
    message["Subject"] = f"[NYX Analytics] {report_date.isoformat()}"
    sender_domain = settings["login"].rsplit("@", 1)[-1]
    message["Message-ID"] = f"<nyx-attendance-{report_date.isoformat()}@{sender_domain}>"
    message.set_content(body)
    refused, _ = await aiosmtplib.send(
        message,
        hostname=settings["host"],
        port=settings["port"],
        username=settings["login"],
        password=settings["password"],
        timeout=20,
        start_tls=True,
        tls_context=ssl.create_default_context(cafile=certifi.where()),
    )
    if refused:
        raise RuntimeError("Attendance report recipient was refused")


async def deliver_report(now: datetime | None = None, *, start_date: date | None = None) -> None:
    local_now = (now or datetime.now(EKB)).astimezone(EKB)
    report_date = local_now.date() - timedelta(days=1)
    if local_now.time() < REPORT_TIME or (start_date and report_date < start_date):
        return

    await asyncio.to_thread(_deliver_report, report_date)


def _deliver_report(report_date: date) -> None:
    try:
        with closing(_connect()) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_try_advisory_lock(%s, %s)",
                    (REPORT_LOCK_NAMESPACE, report_date.toordinal()),
                )
                if not cur.fetchone()[0]:
                    return
                cur.execute(
                    "SELECT 1 FROM bot_attendance_reports WHERE report_date = %s",
                    (report_date,),
                )
                if cur.fetchone():
                    return
                body = format_report(report_date)
                asyncio.run(send_report_email(report_date, body))
                cur.execute(
                    "INSERT INTO bot_attendance_reports (report_date) VALUES (%s)",
                    (report_date,),
                )
    except Exception as exc:
        logger.warning("Attendance report for %s failed (%s)", report_date, type(exc).__name__)
