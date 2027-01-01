"""SQLAlchemy 2.0 ORM models with strict micro-USD ledger and delivery separation."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Declarative base for all media_bot tables."""


class JobStatus(StrEnum):
    """Exact Orvado-aligned job lifecycle states."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUBMISSION_UNKNOWN = "submission_unknown"
    RECONCILIATION_REQUIRED = "reconciliation_required"


ACTIVE_JOB_STATUSES = (
    JobStatus.QUEUED.value,
    JobStatus.RUNNING.value,
    JobStatus.SUBMISSION_UNKNOWN.value,
)

TERMINAL_JOB_STATUSES = (
    JobStatus.COMPLETED.value,
    JobStatus.FAILED.value,
    JobStatus.CANCELLED.value,
    JobStatus.RECONCILIATION_REQUIRED.value,
)


class DeliveryStatus(StrEnum):
    """Media delivery state tracked independently from billing settlement."""

    PENDING = "pending"
    DELIVERED = "delivered"
    LINK_SENT = "link_sent"
    FAILED = "failed"


class LedgerKind(StrEnum):
    """Append-only ledger entry types."""

    TOPUP = "topup"
    RESERVE = "reserve"
    SETTLE = "settle"
    RELEASE = "release"
    ADMIN_ADJUST = "admin_adjust"
    STARS_REFUND_HOLD = "stars_refund_hold"
    STARS_REFUND_SETTLE = "stars_refund_settle"
    STARS_REFUND_RELEASE = "stars_refund_release"
    STARS_REFUND_FORCE_DEBIT = "stars_refund_force_debit"


class PaymentStatus(StrEnum):
    """Payment order states."""

    PENDING = "pending"
    PAID = "paid"
    CANCELLED = "cancelled"
    REFUNDED = "refunded"
    MANUAL_REVIEW = "manual_review"


class User(Base):
    """Telegram user with micro-USD balance, reserved funds, preferences, and moderation state."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lang: Mapped[str] = mapped_column(String(8), nullable=False, default="en")

    # Money fields are strictly integer micro-USD (1 USD = 1_000_000).
    balance_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reserved_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

    settings_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    is_banned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ban_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Moderation safety counters
    consecutive_refusals: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_refusals: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    moderation_paused_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    accepted_terms_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    @property
    def available_micro_usd(self) -> int:
        """Return spendable balance excluding currently reserved funds."""
        return self.balance_micro_usd - self.reserved_micro_usd


class LedgerEntry(Base):
    """Append-only double-delta ledger.

    Invariants for every user at all times:
      SUM(balance_delta)  == users.balance_micro_usd
      SUM(reserved_delta) == users.reserved_micro_usd
    """

    __tablename__ = "ledger_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    balance_delta: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reserved_delta: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    ref_type: Mapped[str] = mapped_column(String(32), nullable=False)
    ref_id: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class PendingQuote(Base):
    """Short-lived generation quote bound to a Telegram inline confirmation button."""

    __tablename__ = "pending_quotes"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    modality: Mapped[str] = mapped_column(String(16), nullable=False)  # video | image
    operation: Mapped[str] = mapped_column(String(16), nullable=False)  # t2v | i2v | t2i | edit
    model_id: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    params_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    input_telegram_file_id: Mapped[str | None] = mapped_column(String(256), nullable=True)

    user_price_micro: Mapped[int] = mapped_column(BigInteger, nullable=False)
    provider_estimated_micro: Mapped[int] = mapped_column(BigInteger, nullable=False)
    markup_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    pricing_snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class GenerationJob(Base):
    """Durable generation job with immutable request payload, billing, and separate delivery state."""

    __tablename__ = "generation_jobs"
    __table_args__ = (
        Index("ix_generation_jobs_status_next_poll", "status", "next_poll_at"),
        Index("ix_generation_jobs_user_status", "user_id", "status"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    quote_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_status_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    modality: Mapped[str] = mapped_column(String(16), nullable=False)  # video | image
    operation: Mapped[str] = mapped_column(String(16), nullable=False)  # t2v | i2v | t2i | edit
    model_id: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    params_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    input_telegram_file_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    uploaded_input_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Immutable request payload saved BEFORE provider submission so retries are byte-identical.
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    request_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)

    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=JobStatus.QUEUED.value
    )
    billing_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    billing_settled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Strictly separated client price vs upstream provider cost
    user_price_micro: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    provider_held_micro: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    provider_final_micro: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    markup_bps: Mapped[int] = mapped_column(Integer, nullable=False, default=15000)
    pricing_snapshot_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")

    # Delivery state separated from billing so restarts never double-send or lose finished media
    delivery_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default=DeliveryStatus.PENDING.value
    )
    result_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_mime_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    telegram_file_id: Mapped[str | None] = mapped_column(String(256), nullable=True)

    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notified_30m: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    next_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class PaymentOrder(Base):
    """Payment orders with strict deduplication on (provider, provider_order_id)."""

    __tablename__ = "payment_orders"
    __table_args__ = (
        UniqueConstraint("provider", "provider_order_id", name="uq_payment_provider_order"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)  # stars
    provider_order_id: Mapped[str] = mapped_column(String(256), nullable=False)
    invoice_payload: Mapped[str | None] = mapped_column(String(256), nullable=True)

    credit_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    charge_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)  # integer Stars
    charge_currency: Mapped[str] = mapped_column(String(16), nullable=False, default="XTR")
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default=PaymentStatus.PENDING.value
    )
    raw_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ModerationReport(Base):
    """User abuse / safety report submitted via /report."""

    __tablename__ = "moderation_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    reporter_user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    job_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    details: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
