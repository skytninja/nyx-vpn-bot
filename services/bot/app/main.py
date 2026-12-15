import asyncio
import logging
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import BotCommand
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.attendance import AttendanceMiddleware, EKB, deliver_report, first_report_date
from app.config import get_bot_token, get_redis_url
from app.notifications import notify_subscriptions
from app.preflight import run_preflight
from app.services import platega
from app.services.server_monitor import check_all_servers
from app.storage import init_db


async def main():
    logging.basicConfig(level=logging.INFO)
    token = get_bot_token()

    await run_preflight()
    init_db()
    bot = Bot(token=token)
    scheduler = AsyncIOScheduler()
    scheduler.add_job(notify_subscriptions, "interval", hours=1, args=[bot])
    scheduler.add_job(check_all_servers, "interval", hours=5)
    attendance_start = first_report_date()
    if attendance_start:
        scheduler.add_job(
            deliver_report, "cron", minute="*/5", timezone=EKB,
            kwargs={"start_date": attendance_start}, max_instances=1,
        )
    scheduler.start()

    # Run initial server check in background so cache is warm
    asyncio.create_task(check_all_servers())

    from app.handlers import admin, cabinet, payment, referral, servers, start

    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Start"),
                BotCommand(command="help", description="Help"),
            ]
        )
    except Exception:
        logging.warning("Failed to set bot commands (will retry later)")
    dp = Dispatcher(storage=RedisStorage.from_url(get_redis_url()))
    dp.update.outer_middleware(AttendanceMiddleware())
    dp.include_router(start.router)
    dp.include_router(payment.router)
    dp.include_router(referral.router)
    dp.include_router(cabinet.router)
    dp.include_router(servers.router)
    dp.include_router(admin.router)
    webhook_runner = web.AppRunner(platega.webhook_app())
    try:
        await webhook_runner.setup()
        await web.TCPSite(webhook_runner, "0.0.0.0", 8082).start()
        if platega.credentials():
            scheduler.add_job(platega.reconcile_pending, "interval", minutes=1)
            scheduler.add_job(platega.deliver_orders, "interval", seconds=15, args=[bot])
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await webhook_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
