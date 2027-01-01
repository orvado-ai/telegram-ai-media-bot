"""Telegram Stars (XTR) balance, invoice, pre_checkout_query (<10s), and successful_payment handlers."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, LabeledPrice, Message, PreCheckoutQuery

from media_bot.bot.i18n import I18n
from media_bot.bot.keyboards import stars_packs_keyboard
from media_bot.config import Settings
from media_bot.db.models import User
from media_bot.payments.stars import StarsPaymentProvider

router = Router(name="billing")


async def _send_balance_view(
    message: Message, db_user: User, lang: str, i18n: I18n, settings: Settings
) -> None:
    if not settings.is_commercial:
        await message.answer(i18n.t(lang, "balance_personal"))
        return
    text = i18n.t(
        lang,
        "balance_commercial",
        available=db_user.available_micro_usd / 1_000_000.0,
        reserved=db_user.reserved_micro_usd / 1_000_000.0,
        total=db_user.balance_micro_usd / 1_000_000.0,
    )
    await message.answer(text, reply_markup=stars_packs_keyboard(settings))


@router.message(Command("balance"))
async def cmd_balance(
    message: Message,
    db_user: User,
    lang: str,
    i18n: I18n,
    settings: Settings,
) -> None:
    await _send_balance_view(message, db_user, lang, i18n, settings)


@router.callback_query(F.data == "menu:balance")
async def cb_open_balance(
    callback: CallbackQuery,
    db_user: User,
    lang: str,
    i18n: I18n,
    settings: Settings,
) -> None:
    if callback.message:
        await _send_balance_view(callback.message, db_user, lang, i18n, settings)
    await callback.answer()


@router.callback_query(F.data.startswith("buy_stars:"))
async def cb_buy_stars(
    callback: CallbackQuery,
    db_user: User,
    lang: str,
    settings: Settings,
    stars_payments: StarsPaymentProvider,
) -> None:
    if not settings.is_commercial:
        await callback.answer("Personal mode: billing disabled.", show_alert=True)
        return
    try:
        stars_amount = int((callback.data or "").split(":", 1)[1])
    except ValueError:
        await callback.answer("Invalid pack.", show_alert=True)
        return

    if stars_amount not in settings.stars_packs_xtr:
        await callback.answer("Unknown Stars pack.", show_alert=True)
        return

    spec = stars_payments.build_invoice(user_id=db_user.id, stars_amount=stars_amount, lang=lang)
    if callback.message:
        await callback.message.answer_invoice(
            title=spec.title,
            description=spec.description,
            payload=spec.payload,
            currency="XTR",
            provider_token="",
            prices=[LabeledPrice(label=f"{stars_amount} Stars", amount=stars_amount)],
        )
    await callback.answer()


@router.pre_checkout_query()
async def on_pre_checkout_query(
    pre_checkout: PreCheckoutQuery,
    stars_payments: StarsPaymentProvider,
) -> None:
    """Respond quickly (<10s) to Telegram's pre_checkout_query."""
    ok, error_msg = stars_payments.validate_pre_checkout(
        currency=pre_checkout.currency,
        total_amount=pre_checkout.total_amount,
        payload=pre_checkout.invoice_payload,
    )
    await pre_checkout.answer(ok=ok, error_message=error_msg)


@router.message(F.successful_payment)
async def on_successful_payment(
    message: Message,
    db_user: User,
    lang: str,
    i18n: I18n,
    stars_payments: StarsPaymentProvider,
) -> None:
    sp = message.successful_payment
    if sp is None:
        return
    _, created, credit_micro = await stars_payments.handle_successful_payment(
        user_id=db_user.id,
        provider_order_id=sp.telegram_payment_charge_id,
        charge_minor=sp.total_amount,
        charge_currency=sp.currency,
        invoice_payload=sp.invoice_payload,
        raw_payload={
            "telegram_payment_charge_id": sp.telegram_payment_charge_id,
            "provider_payment_charge_id": sp.provider_payment_charge_id,
            "total_amount": sp.total_amount,
            "currency": sp.currency,
            "invoice_payload": sp.invoice_payload,
        },
    )
    if created:
        await message.answer(
            i18n.t(
                lang,
                "payment_success",
                credit=credit_micro / 1_000_000.0,
                stars=sp.total_amount,
                charge_id=sp.telegram_payment_charge_id,
            )
        )
    else:
        await message.answer(i18n.t(lang, "payment_duplicate"))
