"""Atomic micro-USD ledger service with double-delta invariants and BEGIN IMMEDIATE safety."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, timedelta
from typing import Any

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from media_bot.config import RefundSpentPolicy, Settings
from media_bot.db.models import (
    ACTIVE_JOB_STATUSES,
    DeliveryStatus,
    GenerationJob,
    JobStatus,
    LedgerEntry,
    LedgerKind,
    PaymentOrder,
    PaymentStatus,
    User,
    utcnow,
)
from media_bot.db.session import Database

logger = structlog.get_logger(__name__)


class LedgerError(Exception):
    """Base error for ledger and billing operations."""


class InsufficientBalanceError(LedgerError):
    """Raised when available (balance - reserved) micro-USD is less than job price."""

    def __init__(self, required_micro: int, available_micro: int) -> None:
        super().__init__(
            f"Insufficient balance: required {required_micro}, available {available_micro}"
        )
        self.required_micro = required_micro
        self.available_micro = available_micro


class ConcurrencyLimitError(LedgerError):
    """Raised when user already has max_concurrent_jobs_per_user active jobs."""


class DailyLimitExceededError(LedgerError):
    """Raised when a new user exceeds NEW_USER_DAILY_LIMIT_MICRO_USD."""


class UserRestrictedError(LedgerError):
    """Raised when a user is banned or temporarily paused due to moderation refusals."""


class RefundError(LedgerError):
    """Base error for Telegram Stars refund flow."""


class RefundSpentError(RefundError):
    """Raised when REFUND_SPENT_POLICY=reject and user has already spent the credited balance."""


@dataclass(slots=True, frozen=True)
class RefundHoldResult:
    """Result of Phase 1 of a Stars refund before calling Telegram's refund_star_payment API."""

    order_id: str
    user_id: int
    user_tg_id: int
    charge_id: str
    credit_micro_usd: int
    charge_stars: int
    held_from_balance: bool


@dataclass(slots=True, frozen=True)
class LedgerAuditResult:
    """Verification result comparing user balance columns against SUM(ledger_entries)."""

    user_id: int
    user_balance_micro: int
    ledger_balance_sum: int
    user_reserved_micro: int
    ledger_reserved_sum: int

    @property
    def is_consistent(self) -> bool:
        """Return True iff both balance and reserved sums match the user row."""
        return (
            self.user_balance_micro == self.ledger_balance_sum
            and self.user_reserved_micro == self.ledger_reserved_sum
        )


class LedgerService:
    """Handles all balance mutations inside short BEGIN IMMEDIATE transactions (no network I/O)."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self._db = db
        self._settings = settings

    async def get_or_create_user(
        self,
        tg_id: int,
        *,
        username: str | None = None,
        lang: str | None = None,
    ) -> User:
        """Fetch an existing user or create one safely under concurrency."""
        normalized_lang = (
            "ru"
            if (lang or self._settings.default_lang).lower().startswith("ru")
            else "en"
        )
        async with self._db.write_tx() as session:
            user = (
                await session.execute(select(User).where(User.tg_id == tg_id))
            ).scalar_one_or_none()
            if user is not None:
                if username is not None and user.username != username:
                    user.username = username
                    user.updated_at = utcnow()
                return user

            user = User(
                tg_id=tg_id,
                username=username,
                lang=normalized_lang,
                balance_micro_usd=0,
                reserved_micro_usd=0,
            )
            session.add(user)
            try:
                await session.flush()
            except IntegrityError:
                await session.rollback()
                # Another concurrent request created the row first.
                user = (
                    await session.execute(select(User).where(User.tg_id == tg_id))
                ).scalar_one()
            return user

    async def create_job_and_reserve(
        self,
        *,
        quote_id: str,
        user_id: int,
        chat_id: int,
        modality: str,
        operation: str,
        model_id: str,
        prompt: str,
        params: dict[str, Any],
        user_price_micro: int,
        markup_bps: int,
        pricing_snapshot_json: str,
        input_telegram_file_id: str | None = None,
        status_message_id: int | None = None,
    ) -> tuple[GenerationJob, bool]:
        """Atomically create a job for quote_id and reserve funds in one BEGIN IMMEDIATE tx.

        Returns (job, created). If quote_id already exists (e.g. double-click / 20 concurrent
        taps), returns (existing_job, False) without creating a duplicate job or second reserve.
        """
        now = utcnow()
        try:
            async with self._db.write_tx() as session:
                existing = (
                    await session.execute(
                        select(GenerationJob).where(GenerationJob.quote_id == quote_id)
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    return existing, False

                user = (
                    await session.execute(select(User).where(User.id == user_id))
                ).scalar_one()

                if user.is_banned:
                    raise UserRestrictedError("User is banned")
                if user.moderation_paused_until is not None:
                    paused_until = user.moderation_paused_until
                    if paused_until.tzinfo is None:
                        paused_until = paused_until.replace(tzinfo=UTC)
                    if paused_until > now:
                        raise UserRestrictedError(
                            f"User temporarily paused until {paused_until.isoformat()}"
                        )

                active_count = (
                    await session.execute(
                        select(func.count(GenerationJob.id)).where(
                            GenerationJob.user_id == user_id,
                            GenerationJob.status.in_(ACTIVE_JOB_STATUSES),
                        )
                    )
                ).scalar_one()
                if int(active_count) >= self._settings.max_concurrent_jobs_per_user:
                    raise ConcurrencyLimitError(
                        f"Max concurrent jobs ({self._settings.max_concurrent_jobs_per_user}) reached"
                    )

                effective_price = user_price_micro if self._settings.is_commercial else 0

                if self._settings.is_commercial and effective_price > 0:
                    # Enforce daily spend limit for new accounts to protect against chargebacks.
                    if (
                        self._settings.new_user_age_days > 0
                        and self._settings.new_user_daily_limit_micro_usd > 0
                    ):
                        user_created = user.created_at
                        if user_created.tzinfo is None:
                            user_created = user_created.replace(tzinfo=UTC)
                        account_age = now - user_created
                        if account_age < timedelta(days=self._settings.new_user_age_days):
                            day_ago = now - timedelta(hours=24)
                            spent_24h = (
                                await session.execute(
                                    select(
                                        func.coalesce(func.sum(GenerationJob.user_price_micro), 0)
                                    ).where(
                                        GenerationJob.user_id == user_id,
                                        GenerationJob.created_at >= day_ago,
                                        GenerationJob.status.notin_(
                                            [JobStatus.FAILED.value, JobStatus.CANCELLED.value]
                                        ),
                                    )
                                )
                            ).scalar_one()
                            if (
                                int(spent_24h) + effective_price
                                > self._settings.new_user_daily_limit_micro_usd
                            ):
                                raise DailyLimitExceededError(
                                    "Daily spend limit for new accounts exceeded"
                                )

                    # Atomic conditional reserve: single SQL UPDATE prevents races / overdrafts.
                    res = await session.execute(
                        update(User)
                        .where(
                            User.id == user_id,
                            (User.balance_micro_usd - User.reserved_micro_usd) >= effective_price,
                        )
                        .values(
                            reserved_micro_usd=User.reserved_micro_usd + effective_price,
                            updated_at=now,
                        )
                    )
                    if res.rowcount != 1:
                        available = user.balance_micro_usd - user.reserved_micro_usd
                        raise InsufficientBalanceError(effective_price, available)

                job_id = str(uuid.uuid4())
                job = GenerationJob(
                    id=job_id,
                    quote_id=quote_id,
                    user_id=user_id,
                    chat_id=chat_id,
                    status_message_id=status_message_id,
                    modality=modality,
                    operation=operation,
                    model_id=model_id,
                    prompt=prompt,
                    params_json=json.dumps(params, sort_keys=True),
                    input_telegram_file_id=input_telegram_file_id,
                    idempotency_key=f"tg-{job_id}",
                    status=JobStatus.QUEUED.value,
                    billing_settled=False,
                    user_price_micro=effective_price,
                    markup_bps=markup_bps,
                    pricing_snapshot_json=pricing_snapshot_json,
                    delivery_status=DeliveryStatus.PENDING.value,
                    next_poll_at=now,
                    created_at=now,
                    updated_at=now,
                )
                session.add(job)

                if effective_price > 0:
                    session.add(
                        LedgerEntry(
                            user_id=user_id,
                            kind=LedgerKind.RESERVE.value,
                            balance_delta=0,
                            reserved_delta=effective_price,
                            ref_type="job",
                            ref_id=job_id,
                            idempotency_key=f"job:{job_id}:reserve",
                            note=f"Reserve for {model_id} ({operation})",
                            created_at=now,
                        )
                    )

                await session.flush()
                return job, True
        except IntegrityError:
            # Concurrent insert with same quote_id lost the unique constraint race.
            async with self._db.session() as session:
                existing = (
                    await session.execute(
                        select(GenerationJob).where(GenerationJob.quote_id == quote_id)
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    return existing, False
            raise

    async def settle_job(
        self,
        job_id: str,
        *,
        billing_status: str = "settled",
        provider_held_micro: int | None = None,
        provider_final_micro: int | None = None,
        result_url: str | None = None,
        result_mime_type: str | None = None,
    ) -> bool:
        """Atomically mark a job completed and settle reserved funds against user balance."""
        now = utcnow()
        async with self._db.write_tx() as session:
            job = (
                await session.execute(
                    select(GenerationJob).where(GenerationJob.id == job_id)
                )
            ).scalar_one_or_none()
            if job is None or job.billing_settled:
                return False

            res = await session.execute(
                update(GenerationJob)
                .where(
                    GenerationJob.id == job_id,
                    GenerationJob.billing_settled.is_(False),
                    GenerationJob.status.in_(ACTIVE_JOB_STATUSES),
                )
                .values(
                    status=JobStatus.COMPLETED.value,
                    billing_status=billing_status,
                    billing_settled=True,
                    provider_held_micro=(
                        provider_held_micro
                        if provider_held_micro is not None
                        else GenerationJob.provider_held_micro
                    ),
                    provider_final_micro=(
                        provider_final_micro
                        if provider_final_micro is not None
                        else GenerationJob.provider_final_micro
                    ),
                    result_url=(
                        result_url if result_url is not None else GenerationJob.result_url
                    ),
                    result_mime_type=(
                        result_mime_type
                        if result_mime_type is not None
                        else GenerationJob.result_mime_type
                    ),
                    next_poll_at=None,
                    updated_at=now,
                )
            )
            if res.rowcount != 1:
                return False

            price = job.user_price_micro
            if price > 0:
                u_res = await session.execute(
                    update(User)
                    .where(
                        User.id == job.user_id,
                        User.reserved_micro_usd >= price,
                    )
                    .values(
                        balance_micro_usd=User.balance_micro_usd - price,
                        reserved_micro_usd=User.reserved_micro_usd - price,
                        consecutive_refusals=0,
                        updated_at=now,
                    )
                )
                if u_res.rowcount != 1:
                    raise LedgerError(
                        f"Failed to settle reserved balance for user {job.user_id} job {job_id}"
                    )
                session.add(
                    LedgerEntry(
                        user_id=job.user_id,
                        kind=LedgerKind.SETTLE.value,
                        balance_delta=-price,
                        reserved_delta=-price,
                        ref_type="job",
                        ref_id=job_id,
                        idempotency_key=f"job:{job_id}:settle",
                        note=f"Settle {job.model_id}",
                        created_at=now,
                    )
                )
            else:
                await session.execute(
                    update(User)
                    .where(User.id == job.user_id)
                    .values(consecutive_refusals=0, updated_at=now)
                )
            return True

    async def release_job_reserve(
        self,
        job_id: str,
        *,
        final_status: JobStatus = JobStatus.FAILED,
        billing_status: str = "refunded",
        error_code: str | None = None,
        error_message: str | None = None,
        provider_held_micro: int | None = None,
        provider_final_micro: int | None = None,
    ) -> bool:
        """Atomically release reserved funds ONLY after confirmed refund or pre-submission rejection."""
        if final_status not in (JobStatus.FAILED, JobStatus.CANCELLED):
            raise ValueError("release_job_reserve requires FAILED or CANCELLED status")
        now = utcnow()
        async with self._db.write_tx() as session:
            job = (
                await session.execute(
                    select(GenerationJob).where(GenerationJob.id == job_id)
                )
            ).scalar_one_or_none()
            if job is None or job.billing_settled:
                return False

            res = await session.execute(
                update(GenerationJob)
                .where(
                    GenerationJob.id == job_id,
                    GenerationJob.billing_settled.is_(False),
                    GenerationJob.status.in_(ACTIVE_JOB_STATUSES),
                )
                .values(
                    status=final_status.value,
                    billing_status=billing_status,
                    billing_settled=True,
                    provider_held_micro=(
                        provider_held_micro
                        if provider_held_micro is not None
                        else GenerationJob.provider_held_micro
                    ),
                    provider_final_micro=(
                        provider_final_micro
                        if provider_final_micro is not None
                        else GenerationJob.provider_final_micro
                    ),
                    error_code=error_code,
                    error_message=error_message,
                    next_poll_at=None,
                    updated_at=now,
                )
            )
            if res.rowcount != 1:
                return False

            price = job.user_price_micro
            if price > 0:
                u_res = await session.execute(
                    update(User)
                    .where(
                        User.id == job.user_id,
                        User.reserved_micro_usd >= price,
                    )
                    .values(
                        reserved_micro_usd=User.reserved_micro_usd - price,
                        updated_at=now,
                    )
                )
                if u_res.rowcount != 1:
                    raise LedgerError(
                        f"Failed to release reserved funds for user {job.user_id} job {job_id}"
                    )
                session.add(
                    LedgerEntry(
                        user_id=job.user_id,
                        kind=LedgerKind.RELEASE.value,
                        balance_delta=0,
                        reserved_delta=-price,
                        ref_type="job",
                        ref_id=job_id,
                        idempotency_key=f"job:{job_id}:release",
                        note=f"Release reserve ({billing_status}): {error_code or 'failed'}",
                        created_at=now,
                    )
                )
            return True

    async def credit_payment(
        self,
        *,
        user_id: int,
        provider: str,
        provider_order_id: str,
        credit_micro_usd: int,
        charge_minor: int,
        charge_currency: str,
        invoice_payload: str | None = None,
        raw_payload: dict[str, Any] | None = None,
    ) -> tuple[PaymentOrder, bool]:
        """Idempotently record a paid order and credit balance strictly once."""
        now = utcnow()
        try:
            async with self._db.write_tx() as session:
                existing = (
                    await session.execute(
                        select(PaymentOrder).where(
                            PaymentOrder.provider == provider,
                            PaymentOrder.provider_order_id == provider_order_id,
                        )
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    if existing.status in (PaymentStatus.PAID.value, PaymentStatus.REFUNDED.value):
                        return existing, False
                    existing.status = PaymentStatus.PAID.value
                    existing.paid_at = now
                    if raw_payload is not None:
                        existing.raw_payload_json = json.dumps(raw_payload, sort_keys=True)
                    order = existing
                else:
                    order = PaymentOrder(
                        id=str(uuid.uuid4()),
                        user_id=user_id,
                        provider=provider,
                        provider_order_id=provider_order_id,
                        invoice_payload=invoice_payload,
                        credit_micro_usd=credit_micro_usd,
                        charge_minor=charge_minor,
                        charge_currency=charge_currency,
                        status=PaymentStatus.PAID.value,
                        raw_payload_json=(
                            json.dumps(raw_payload, sort_keys=True) if raw_payload else None
                        ),
                        created_at=now,
                        paid_at=now,
                    )
                    session.add(order)
                    await session.flush()

                await session.execute(
                    update(User)
                    .where(User.id == user_id)
                    .values(
                        balance_micro_usd=User.balance_micro_usd + credit_micro_usd,
                        updated_at=now,
                    )
                )
                session.add(
                    LedgerEntry(
                        user_id=user_id,
                        kind=LedgerKind.TOPUP.value,
                        balance_delta=credit_micro_usd,
                        reserved_delta=0,
                        ref_type="payment",
                        ref_id=order.id,
                        idempotency_key=f"payment:{provider}:{provider_order_id}:topup",
                        note=f"Top-up {charge_minor} {charge_currency}",
                        created_at=now,
                    )
                )
                return order, True
        except IntegrityError:
            async with self._db.session() as session:
                existing = (
                    await session.execute(
                        select(PaymentOrder).where(
                            PaymentOrder.provider == provider,
                            PaymentOrder.provider_order_id == provider_order_id,
                        )
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    return existing, False
            raise

    async def admin_adjust_balance(
        self,
        *,
        user_id: int,
        delta_micro_usd: int,
        reason: str,
        admin_tg_id: int,
        idempotency_key: str | None = None,
    ) -> int:
        """Apply a signed manual balance adjustment and return the new user balance."""
        now = utcnow()
        key = idempotency_key or f"admin:{admin_tg_id}:{uuid.uuid4()}"
        async with self._db.write_tx() as session:
            existing = (
                await session.execute(
                    select(LedgerEntry).where(LedgerEntry.idempotency_key == key)
                )
            ).scalar_one_or_none()
            if existing is not None:
                user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
                return user.balance_micro_usd

            await session.execute(
                update(User)
                .where(User.id == user_id)
                .values(
                    balance_micro_usd=User.balance_micro_usd + delta_micro_usd,
                    updated_at=now,
                )
            )
            session.add(
                LedgerEntry(
                    user_id=user_id,
                    kind=LedgerKind.ADMIN_ADJUST.value,
                    balance_delta=delta_micro_usd,
                    reserved_delta=0,
                    ref_type="admin",
                    ref_id=str(admin_tg_id),
                    idempotency_key=key,
                    note=reason[:200],
                    created_at=now,
                )
            )
            user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
            return user.balance_micro_usd

    async def hold_stars_refund(
        self,
        *,
        charge_id: str,
        policy: RefundSpentPolicy | None = None,
    ) -> RefundHoldResult:
        """Phase 1 of Stars refund: verify paid order and lock balance BEFORE Telegram API call."""
        effective_policy = policy or self._settings.refund_spent_policy
        now = utcnow()
        async with self._db.write_tx() as session:
            order = (
                await session.execute(
                    select(PaymentOrder).where(
                        PaymentOrder.provider == "stars",
                        PaymentOrder.provider_order_id == charge_id,
                    )
                )
            ).scalar_one_or_none()
            if order is None:
                raise RefundError(f"Stars payment order not found for charge_id={charge_id}")
            if order.status == PaymentStatus.REFUNDED.value:
                raise RefundError("Payment order has already been refunded")
            if order.status != PaymentStatus.PAID.value:
                raise RefundError(f"Cannot refund order in status={order.status}")

            user = (
                await session.execute(select(User).where(User.id == order.user_id))
            ).scalar_one()

            # Try locking the refund amount in reserved_micro_usd first.
            res = await session.execute(
                update(User)
                .where(
                    User.id == order.user_id,
                    (User.balance_micro_usd - User.reserved_micro_usd) >= order.credit_micro_usd,
                )
                .values(
                    reserved_micro_usd=User.reserved_micro_usd + order.credit_micro_usd,
                    updated_at=now,
                )
            )
            if res.rowcount == 1:
                session.add(
                    LedgerEntry(
                        user_id=order.user_id,
                        kind=LedgerKind.STARS_REFUND_HOLD.value,
                        balance_delta=0,
                        reserved_delta=order.credit_micro_usd,
                        ref_type="payment",
                        ref_id=order.id,
                        idempotency_key=f"refund:{order.id}:hold",
                        note=f"Hold balance for Stars refund {charge_id}",
                        created_at=now,
                    )
                )
                return RefundHoldResult(
                    order_id=order.id,
                    user_id=order.user_id,
                    user_tg_id=user.tg_id,
                    charge_id=charge_id,
                    credit_micro_usd=order.credit_micro_usd,
                    charge_stars=order.charge_minor,
                    held_from_balance=True,
                )

            # User has already spent part or all of the credited balance.
            if effective_policy == RefundSpentPolicy.REJECT:
                raise RefundSpentError(
                    "Credits from this Stars purchase have already been spent "
                    "(REFUND_SPENT_POLICY=reject)."
                )

            return RefundHoldResult(
                order_id=order.id,
                user_id=order.user_id,
                user_tg_id=user.tg_id,
                charge_id=charge_id,
                credit_micro_usd=order.credit_micro_usd,
                charge_stars=order.charge_minor,
                held_from_balance=False,
            )

    async def finalize_stars_refund(self, hold: RefundHoldResult) -> None:
        """Phase 2a of Stars refund: write final debit after Telegram confirms refundStarPayment."""
        now = utcnow()
        async with self._db.write_tx() as session:
            res = await session.execute(
                update(PaymentOrder)
                .where(
                    PaymentOrder.id == hold.order_id,
                    PaymentOrder.status == PaymentStatus.PAID.value,
                )
                .values(status=PaymentStatus.REFUNDED.value, refunded_at=now)
            )
            if res.rowcount != 1:
                return

            if hold.held_from_balance:
                await session.execute(
                    update(User)
                    .where(
                        User.id == hold.user_id,
                        User.reserved_micro_usd >= hold.credit_micro_usd,
                    )
                    .values(
                        balance_micro_usd=User.balance_micro_usd - hold.credit_micro_usd,
                        reserved_micro_usd=User.reserved_micro_usd - hold.credit_micro_usd,
                        updated_at=now,
                    )
                )
                session.add(
                    LedgerEntry(
                        user_id=hold.user_id,
                        kind=LedgerKind.STARS_REFUND_SETTLE.value,
                        balance_delta=-hold.credit_micro_usd,
                        reserved_delta=-hold.credit_micro_usd,
                        ref_type="payment",
                        ref_id=hold.order_id,
                        idempotency_key=f"refund:{hold.order_id}:settle",
                        note=f"Stars refund settled ({hold.charge_stars} XTR)",
                        created_at=now,
                    )
                )
            else:
                # Policy = allow_negative: debit balance directly even if it goes below zero.
                await session.execute(
                    update(User)
                    .where(User.id == hold.user_id)
                    .values(
                        balance_micro_usd=User.balance_micro_usd - hold.credit_micro_usd,
                        updated_at=now,
                    )
                )
                session.add(
                    LedgerEntry(
                        user_id=hold.user_id,
                        kind=LedgerKind.STARS_REFUND_FORCE_DEBIT.value,
                        balance_delta=-hold.credit_micro_usd,
                        reserved_delta=0,
                        ref_type="payment",
                        ref_id=hold.order_id,
                        idempotency_key=f"refund:{hold.order_id}:force_debit",
                        note=f"Stars refund force debit ({hold.charge_stars} XTR, allow_negative)",
                        created_at=now,
                    )
                )

    async def cancel_stars_refund_hold(self, hold: RefundHoldResult) -> None:
        """Phase 2b of Stars refund: release balance hold if Telegram refund API call failed."""
        if not hold.held_from_balance:
            return
        now = utcnow()
        async with self._db.write_tx() as session:
            await session.execute(
                update(User)
                .where(
                    User.id == hold.user_id,
                    User.reserved_micro_usd >= hold.credit_micro_usd,
                )
                .values(
                    reserved_micro_usd=User.reserved_micro_usd - hold.credit_micro_usd,
                    updated_at=now,
                )
            )
            session.add(
                LedgerEntry(
                    user_id=hold.user_id,
                    kind=LedgerKind.STARS_REFUND_RELEASE.value,
                    balance_delta=0,
                    reserved_delta=-hold.credit_micro_usd,
                    ref_type="payment",
                    ref_id=hold.order_id,
                    idempotency_key=f"refund:{hold.order_id}:release:{uuid.uuid4().hex[:8]}",
                    note="Released Stars refund hold after Telegram API failure",
                    created_at=now,
                )
            )

    async def verify_user_ledger_invariant(self, user_id: int) -> LedgerAuditResult:
        """Verify SUM(balance_delta) == balance_micro_usd and SUM(reserved_delta) == reserved_micro_usd."""
        async with self._db.session() as session:
            user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
            bal_sum, res_sum = (
                await session.execute(
                    select(
                        func.coalesce(func.sum(LedgerEntry.balance_delta), 0),
                        func.coalesce(func.sum(LedgerEntry.reserved_delta), 0),
                    ).where(LedgerEntry.user_id == user_id)
                )
            ).one()
            return LedgerAuditResult(
                user_id=user_id,
                user_balance_micro=int(user.balance_micro_usd),
                ledger_balance_sum=int(bal_sum),
                user_reserved_micro=int(user.reserved_micro_usd),
                ledger_reserved_sum=int(res_sum),
            )
