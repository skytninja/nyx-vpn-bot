"""Choose a subscription term and start a Platega checkout."""

import logging

import httpx
from psycopg2 import Error as DatabaseError

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.config import get_payment_amount, get_payment_days, sales_enabled
from app.keyboards.menu import main_menu_keyboard
from app.services import platega
from app.services.subscriptions import PurchaseUnavailable

router = Router()
logger = logging.getLogger(__name__)
PAYMENT_UNAVAILABLE = "Оплата временно недоступна. Попробуйте позже."


class PaymentStates(StatesGroup):
    months = State()


def purchase_text(months: int) -> str:
    if not 1 <= months <= 6:
        raise ValueError("Количество месяцев должно быть от 1 до 6")
    days = months * get_payment_days()
    amount = months * get_payment_amount()
    return (
        "📦 Тариф «NYX VPN»\n\n"
        "Доступ к VPN по единой ссылке подписки.\n"
        "Серверы: Россия, Нидерланды и Германия.\n\n"
        f"Срок: {months} мес. ({days} дней)\n"
        f"Стоимость: {amount} ₽\n\n"
        "Нажмите «Оплатить», чтобы перейти к оплате."
    )


def purchase_keyboard(months: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Оплатить", callback_data=f"checkout:pay:{months}")],
            [
                InlineKeyboardButton(
                    text="Изменить срок", callback_data="checkout:months"
                )
            ],
        ]
    )


async def show_purchase(message: Message, state: FSMContext):
    await state.set_state(PaymentStates.months)
    await message.answer(
        purchase_text(1)
        + "\n\nДля другого срока введите количество месяцев от 1 до 6. "
        "Для отмены — /cancel.",
        reply_markup=purchase_keyboard(1),
    )


@router.message(Command("buy", "extend"))
@router.message(F.text.in_({"💳 Купить подписку", "💳 Продлить подписку"}))
async def buy_handler(message: Message, state: FSMContext):
    await show_purchase(message, state)


@router.message(Command("cancel"), PaymentStates.months)
async def cancel_months(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Выбор срока отменён.", reply_markup=main_menu_keyboard())


@router.message(PaymentStates.months, F.text.regexp(r"^\s*[0-9]+\s*$"))
async def select_months(message: Message, state: FSMContext):
    raw = message.text.strip()
    if len(raw) > 1 or not 1 <= int(raw) <= 6:
        await message.answer("Введите количество месяцев от 1 до 6.")
        return
    await state.clear()
    months = int(raw)
    await message.answer(purchase_text(months), reply_markup=purchase_keyboard(months))


@router.callback_query(F.data == "checkout:months")
async def change_months(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await state.set_state(PaymentStates.months)
    await callback.message.answer(
        "Введите количество месяцев от 1 до 6.\n"
        f"1 месяц — {get_payment_days()} дней, {get_payment_amount()} ₽.\n"
        "Для отмены — /cancel."
    )


@router.callback_query(F.data == "checkout:pay")
async def outdated_checkout(callback: CallbackQuery):
    await callback.answer("Откройте «Купить подписку» заново.", show_alert=True)


@router.callback_query(F.data.regexp(r"^checkout:pay:[1-6]$"))
async def pay(callback: CallbackQuery, state: FSMContext):
    if not sales_enabled() or not platega.credentials():
        await callback.answer(PAYMENT_UNAVAILABLE, show_alert=True)
        return
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    months = int(callback.data[-1])
    try:
        bot = await callback.bot.me()
        entry = await platega.create_checkout(
            callback.from_user.id,
            callback.from_user.username,
            months,
            months * get_payment_days(),
            months * get_payment_amount(),
            f"https://t.me/{bot.username}",
        )
    except PurchaseUnavailable as exc:
        await callback.message.answer(str(exc))
        return
    except (httpx.HTTPError, DatabaseError, RuntimeError, ValueError, KeyError, TypeError):
        logger.exception("Could not create Platega checkout for %s", callback.from_user.id)
        await callback.message.answer(PAYMENT_UNAVAILABLE)
        return
    prefix = (
        "У вас уже есть счёт на другой срок. Новый срок можно выбрать после отмены счёта.\n"
        if entry["months"] != months
        else ""
    )
    await callback.message.answer(
        prefix + f"К оплате {entry['amount']} ₽ за {entry['days']} дней.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Оплатить через Platega", url=entry["checkout_url"])]
            ],
        ),
    )


@router.message(
    PaymentStates.months,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(
        {
            "🧪 Получить пробник",
            "👤 Личный кабинет",
            "👥 Пригласить друга",
            "ℹ️ Информация",
            "📡 Серверы",
            "🧑‍💻 Поддержка",
            "ПОЛИТИКА",
        }
    ),
)
async def invalid_months(message: Message):
    await message.answer("Введите целое количество месяцев от 1 до 6 или /cancel.")


@router.message(StateFilter(None, PaymentStates.months), F.photo)
async def retired_receipt(message: Message):
    await message.answer(
        "Фотографии чеков больше не принимаются. "
        "Откройте «💳 Купить подписку», чтобы выбрать тариф.",
        reply_markup=main_menu_keyboard(),
    )


@router.callback_query(F.data.startswith("order:"))
@router.callback_query(F.data.startswith("payment:"))
async def retired_payment(callback: CallbackQuery):
    await callback.answer(
        "Этот способ оплаты больше не используется. Откройте «Купить подписку».",
        show_alert=True,
    )


@router.callback_query(F.data == "renew:select")
async def renew_callback(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await show_purchase(callback.message, state)
