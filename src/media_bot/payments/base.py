"""PaymentProvider Protocol designed for Telegram Stars in v1.0 and external adapters in v1.1."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(slots=True, frozen=True)
class InvoiceSpec:
    """Provider-agnostic payment invoice specification."""

    provider: str
    payload: str
    title: str
    description: str
    currency: str
    amount_minor: int
    credit_micro_usd: int


@dataclass(slots=True, frozen=True)
class RefundOutcome:
    """Outcome of a provider refund operation."""

    order_id: str
    charge_id: str
    refunded: bool
    forced_negative: bool
    message: str


@runtime_checkable
class PaymentProvider(Protocol):
    """Protocol implemented by Telegram Stars in v1.0 and optional v1.1 adapters."""

    @property
    def name(self) -> str:
        """Unique provider slug (e.g. 'stars')."""
        ...

    def build_invoice(self, *, user_id: int, stars_amount: int, lang: str = "en") -> InvoiceSpec:
        """Create an invoice specification for a top-up pack."""
        ...

    async def handle_successful_payment(
        self,
        *,
        user_id: int,
        provider_order_id: str,
        charge_minor: int,
        charge_currency: str,
        invoice_payload: str,
        raw_payload: dict | None = None,
    ) -> tuple[str, bool, int]:
        """Credit balance idempotently. Returns (order_id, newly_credited, credit_micro_usd)."""
        ...
