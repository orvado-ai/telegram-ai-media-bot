"""P0 Tests #5 & #6: Duplicate successful_payment dedup and Stars refund policy for spent credits."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from media_bot.config import RefundSpentPolicy
from media_bot.db.models import PaymentOrder, PaymentStatus, User
from media_bot.payments.stars import StarsPaymentProvider
from media_bot.services.ledger import RefundSpentError
from tests.conftest import FakeTelegramBot


@pytest.mark.asyncio
async def test_p0_5_duplicate_successful_payment_credits_once(db_and_services) -> None:
    """P0 #5: Concurrent and repeated Telegram successful_payment events credit balance strictly once."""
    settings, db, ledger, _, _ = db_and_services
    stars = StarsPaymentProvider(ledger, settings)
    user = await ledger.get_or_create_user(tg_id=5001, username="heidi", lang="en")

    charge_id = "tg_charge_dup_001"

    async def _deliver() -> tuple[str, bool, int]:
        return await stars.handle_successful_payment(
            user_id=user.id,
            provider_order_id=charge_id,
            charge_minor=100,
            charge_currency="XTR",
            invoice_payload=f"stars:{user.id}:100:abc",
        )

    # Fire 10 concurrent identical payment notifications + 1 sequential replay.
    results = await asyncio.gather(*[_deliver() for _ in range(10)])
    seq_res = await _deliver()
    all_results = [*results, seq_res]

    newly_credited = [created for _, created, _ in all_results]
    assert newly_credited.count(True) == 1
    assert newly_credited.count(False) == 10

    expected_credit = settings.stars_to_micro_usd(100)  # 100 * $0.013 = $1.30 = 1_300_000
    assert expected_credit == 1_300_000

    async with db.session() as session:
        order_count = (await session.execute(select(func.count(PaymentOrder.id)))).scalar_one()
        fresh_user = (await session.execute(select(User).where(User.id == user.id))).scalar_one()

    assert order_count == 1
    assert fresh_user.balance_micro_usd == 1_300_000

    audit = await ledger.verify_user_ledger_invariant(user.id)
    assert audit.is_consistent


@pytest.mark.asyncio
async def test_p0_6_refund_already_spent_stars_follows_explicit_policy(db_and_services) -> None:
    """P0 #6: Refunding already-spent Stars rejects under default policy and debits cleanly under allow_negative."""
    settings, db, ledger, _, _ = db_and_services
    stars = StarsPaymentProvider(ledger, settings)
    bot = FakeTelegramBot()

    user = await ledger.get_or_create_user(tg_id=5002, username="ivan", lang="ru")
    charge_id = "tg_charge_spent_001"
    # User buys 100 Stars -> $1.30 credited.
    await stars.handle_successful_payment(
        user_id=user.id,
        provider_order_id=charge_id,
        charge_minor=100,
        charge_currency="XTR",
        invoice_payload=f"stars:{user.id}:100:xyz",
    )

    # User spends $0.80 on a video generation -> remaining balance is $0.50 (< $1.30).
    job, _ = await ledger.create_job_and_reserve(
        quote_id="q-ivan-spend",
        user_id=user.id,
        chat_id=5002,
        modality="video",
        operation="t2v",
        model_id="kling-4.0",
        prompt="Snowy forest",
        params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
        user_price_micro=800_000,
        markup_bps=15000,
        pricing_snapshot_json="{}",
    )
    await ledger.settle_job(job.id, provider_final_micro=535_000)

    # 1. Default policy = REJECT: MUST raise RefundSpentError and MUST NOT call Telegram refund API!
    with pytest.raises(RefundSpentError):
        await stars.refund_payment(bot=bot, charge_id=charge_id, policy=RefundSpentPolicy.REJECT)
    assert len(bot.refund_calls) == 0

    # Balance untouched ($0.50) and ledger invariant exact.
    audit = await ledger.verify_user_ledger_invariant(user.id)
    assert audit.is_consistent
    assert audit.user_balance_micro == 500_000
    assert audit.user_reserved_micro == 0

    # 2. Explicit policy = ALLOW_NEGATIVE: calls Telegram API, marks refunded, debits -$1.30 -> -$0.80 balance.
    outcome = await stars.refund_payment(
        bot=bot, charge_id=charge_id, policy=RefundSpentPolicy.ALLOW_NEGATIVE
    )
    assert outcome.refunded is True
    assert outcome.forced_negative is True
    assert bot.refund_calls == [(5002, charge_id)]

    async with db.session() as session:
        order = (
            await session.execute(
                select(PaymentOrder).where(PaymentOrder.provider_order_id == charge_id)
            )
        ).scalar_one()
    assert order.status == PaymentStatus.REFUNDED.value

    audit_after = await ledger.verify_user_ledger_invariant(user.id)
    assert audit_after.is_consistent
    assert audit_after.user_balance_micro == -800_000
    assert audit_after.user_reserved_micro == 0


@pytest.mark.asyncio
async def test_stars_refund_rolls_back_hold_when_telegram_api_fails(db_and_services) -> None:
    """Verify 2-phase refund releases balance hold cleanly if bot.refund_star_payment raises."""
    settings, db, ledger, _, _ = db_and_services
    stars = StarsPaymentProvider(ledger, settings)
    bot = FakeTelegramBot()
    bot.refund_exception = RuntimeError("Telegram temporary error")

    user = await ledger.get_or_create_user(tg_id=5003, username="judy", lang="en")
    charge_id = "tg_charge_fail_api"
    await stars.handle_successful_payment(
        user_id=user.id,
        provider_order_id=charge_id,
        charge_minor=100,
        charge_currency="XTR",
        invoice_payload=f"stars:{user.id}:100:fail",
    )

    with pytest.raises(RuntimeError, match="Telegram temporary error"):
        await stars.refund_payment(bot=bot, charge_id=charge_id)

    audit = await ledger.verify_user_ledger_invariant(user.id)
    assert audit.is_consistent
    assert audit.user_balance_micro == 1_300_000
    assert audit.user_reserved_micro == 0  # Hold rolled back!

    async with db.session() as session:
        order = (
            await session.execute(
                select(PaymentOrder).where(PaymentOrder.provider_order_id == charge_id)
            )
        ).scalar_one()
    assert order.status == PaymentStatus.PAID.value
