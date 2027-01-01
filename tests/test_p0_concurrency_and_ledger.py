"""P0 Tests #1 & #8: SQLite WAL concurrency, 20-click dedup, and double-delta ledger invariants."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from media_bot.db.models import GenerationJob, JobStatus, LedgerEntry, User
from media_bot.services.ledger import ConcurrencyLimitError, InsufficientBalanceError


@pytest.mark.asyncio
async def test_sqlite_wal_busy_timeout_and_foreign_keys_enabled(db_and_services) -> None:
    """Verify SQLite engine explicitly enables WAL, busy_timeout>=5000, and foreign_keys=ON."""
    _, db, _, _, _ = db_and_services
    pragmas = await db.check_sqlite_pragmas()
    assert pragmas["journal_mode"] == "wal"
    assert pragmas["busy_timeout"] >= 5000
    assert pragmas["foreign_keys"] == 1


@pytest.mark.asyncio
async def test_p0_1_twenty_concurrent_clicks_create_one_job_and_one_reserve(db_and_services) -> None:
    """P0 #1: 20 concurrent button clicks with the same quote_id create strictly 1 job and 1 reserve."""
    _, db, ledger, _, _ = db_and_services
    user = await ledger.get_or_create_user(tg_id=1001, username="alice", lang="en")
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_initial_topup",
        credit_micro_usd=10_000_000,  # $10.00
        charge_minor=769,
        charge_currency="XTR",
    )

    quote_id = "quote-double-click-race-001"
    price_micro = 802_500  # Kling 4.0 5s 720p @ 1.5x

    async def _click() -> tuple[str, bool]:
        job, created = await ledger.create_job_and_reserve(
            quote_id=quote_id,
            user_id=user.id,
            chat_id=1001,
            modality="video",
            operation="t2v",
            model_id="kling-4.0",
            prompt="Cinematic sunrise over alpine mountains",
            params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
            user_price_micro=price_micro,
            markup_bps=15000,
            pricing_snapshot_json='{"model_id":"kling-4.0"}',
        )
        return job.id, created

    results = await asyncio.gather(*[_click() for _ in range(20)])
    created_flags = [created for _, created in results]
    job_ids = {jid for jid, _ in results}

    assert created_flags.count(True) == 1
    assert created_flags.count(False) == 19
    assert len(job_ids) == 1

    async with db.session() as session:
        job_count = (await session.execute(select(func.count(GenerationJob.id)))).scalar_one()
        reserve_entries = (
            await session.execute(
                select(func.count(LedgerEntry.id)).where(LedgerEntry.kind == "reserve")
            )
        ).scalar_one()
        fresh_user = (await session.execute(select(User).where(User.id == user.id))).scalar_one()

    assert job_count == 1
    assert reserve_entries == 1
    assert fresh_user.balance_micro_usd == 10_000_000
    assert fresh_user.reserved_micro_usd == price_micro

    audit = await ledger.verify_user_ledger_invariant(user.id)
    assert audit.is_consistent


@pytest.mark.asyncio
async def test_concurrent_distinct_quotes_enforce_balance_and_concurrency_caps(db_and_services) -> None:
    """Verify atomic conditional UPDATE prevents negative available balance under concurrent distinct jobs."""
    _, db, ledger, _, _ = db_and_services
    user = await ledger.get_or_create_user(tg_id=2002, username="bob", lang="en")
    # Fund for strictly 2 jobs ($2.00 total, each job $1.00; max_concurrent_jobs_per_user=3).
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_bob_2usd",
        credit_micro_usd=2_000_000,
        charge_minor=154,
        charge_currency="XTR",
    )

    async def _try_job(idx: int) -> str:
        try:
            _, created = await ledger.create_job_and_reserve(
                quote_id=f"bob-quote-{idx}",
                user_id=user.id,
                chat_id=2002,
                modality="video",
                operation="t2v",
                model_id="kling-4.0",
                prompt=f"Prompt {idx}",
                params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
                user_price_micro=1_000_000,
                markup_bps=15000,
                pricing_snapshot_json="{}",
            )
            return "created" if created else "dup"
        except InsufficientBalanceError:
            return "insufficient"
        except ConcurrencyLimitError:
            return "concurrency"

    outcomes = await asyncio.gather(*[_try_job(i) for i in range(10)])
    assert outcomes.count("created") == 2
    assert outcomes.count("insufficient") == 8

    async with db.session() as session:
        fresh_user = (await session.execute(select(User).where(User.id == user.id))).scalar_one()
    assert fresh_user.balance_micro_usd == 2_000_000
    assert fresh_user.reserved_micro_usd == 2_000_000
    assert fresh_user.available_micro_usd == 0

    audit = await ledger.verify_user_ledger_invariant(user.id)
    assert audit.is_consistent


@pytest.mark.asyncio
async def test_p0_8_ledger_invariants_across_full_lifecycle(db_and_services) -> None:
    """P0 #8: SUM(balance_delta) == balance_micro_usd and SUM(reserved_delta) == reserved_micro_usd at every step."""
    _, _, ledger, _, _ = db_and_services
    user = await ledger.get_or_create_user(tg_id=3003, username="charlie", lang="ru")

    async def _assert_invariant(expected_bal: int, expected_res: int) -> None:
        audit = await ledger.verify_user_ledger_invariant(user.id)
        assert audit.is_consistent, f"Ledger drift detected: {audit}"
        assert audit.user_balance_micro == expected_bal
        assert audit.user_reserved_micro == expected_res

    await _assert_invariant(0, 0)

    # 1. Stars top-up (+$5.00)
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_charlie_1",
        credit_micro_usd=5_000_000,
        charge_minor=385,
        charge_currency="XTR",
    )
    await _assert_invariant(5_000_000, 0)

    # 2. Reserve job 1 ($0.80)
    job1, _ = await ledger.create_job_and_reserve(
        quote_id="q-lifecycle-1",
        user_id=user.id,
        chat_id=3003,
        modality="video",
        operation="t2v",
        model_id="kling-4.0",
        prompt="Ocean waves at dusk",
        params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
        user_price_micro=800_000,
        markup_bps=15000,
        pricing_snapshot_json="{}",
    )
    await _assert_invariant(5_000_000, 800_000)

    # 3. Reserve job 2 ($0.03)
    job2, _ = await ledger.create_job_and_reserve(
        quote_id="q-lifecycle-2",
        user_id=user.id,
        chat_id=3003,
        modality="image",
        operation="t2i",
        model_id="gpt-image-2.6-sunburst",
        prompt="Minimalist studio lamp",
        params={"size": "1024x1024", "quality": "auto", "n": 1},
        user_price_micro=30_000,
        markup_bps=15000,
        pricing_snapshot_json="{}",
    )
    await _assert_invariant(5_000_000, 830_000)

    # 4. Settle job 1 (completed -> balance -0.80, reserved -0.80)
    assert await ledger.settle_job(
        job1.id, provider_held_micro=535_000, provider_final_micro=535_000
    )
    # Repeat settle is a safe no-op
    assert not await ledger.settle_job(job1.id)
    await _assert_invariant(4_200_000, 30_000)

    # 5. Release job 2 (confirmed rejection -> reserved -0.03, balance unchanged)
    assert await ledger.release_job_reserve(
        job2.id, final_status=JobStatus.FAILED, billing_status="refunded"
    )
    assert not await ledger.release_job_reserve(job2.id)
    await _assert_invariant(4_200_000, 0)

    # 6. Admin credit adjustment (+$1.00)
    await ledger.admin_adjust_balance(
        user_id=user.id,
        delta_micro_usd=1_000_000,
        reason="Support credit",
        admin_tg_id=9999,
    )
    await _assert_invariant(5_200_000, 0)

    # 7. Stars refund hold -> cancel -> re-hold -> settle (-$5.00)
    hold1 = await ledger.hold_stars_refund(charge_id="chg_charlie_1")
    await _assert_invariant(5_200_000, 5_000_000)
    await ledger.cancel_stars_refund_hold(hold1)
    await _assert_invariant(5_200_000, 0)

    # Need a fresh order for final settle since idempotency_key for refund:order:hold is unique per order
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_charlie_2",
        credit_micro_usd=1_300_000,
        charge_minor=100,
        charge_currency="XTR",
    )
    await _assert_invariant(6_500_000, 0)
    hold2 = await ledger.hold_stars_refund(charge_id="chg_charlie_2")
    await _assert_invariant(6_500_000, 1_300_000)
    await ledger.finalize_stars_refund(hold2)
    await _assert_invariant(5_200_000, 0)
