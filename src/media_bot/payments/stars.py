"""Telegram Stars (XTR) native payment provider with payout-rate math and safe 2-phase refunds."""

from __future__ import annotations

import uuid
from typing import Any, Protocol

import structlog

from media_bot.config import RefundSpentPolicy, Settings
from media_bot.payments.base import InvoiceSpec, RefundOutcome
from media_bot.services.ledger import LedgerService

logger = structlog.get_logger(__name__)


class StarRefundBot(Protocol):
    """Minimal Bot interface needed for Telegram Stars refund and reconciliation."""

    async def refund_star_payment(
        self, user_id: int, telegram_payment_charge_id: str
    ) -> bool: ...

    async def get_star_transactions(
        self, offset: int | None = None, limit: int | None = None
    ) -> Any: ...


class StarsPaymentProvider:
    """Native Telegram Stars (XTR) payment adapter (v1.0 default for commercial mode)."""

    def __init__(self, ledger: LedgerService, settings: Settings) -> None:
        self._ledger = ledger
        self._settings = settings

    @property
    def name(self) -> str:
        return "stars"

    def build_invoice(self, *, user_id: int, stars_amount: int, lang: str = "en") -> InvoiceSpec:
        """Build an XTR Stars invoice converting Stars at STARS_USD_RATE ($0.013 default)."""
        if stars_amount <= 0:
            raise ValueError("stars_amount must be positive")
        credit_micro = self._settings.stars_to_micro_usd(stars_amount)
        usd_display = credit_micro / 1_000_000.0
        payload = f"stars:{user_id}:{stars_amount}:{uuid.uuid4().hex[:12]}"
        if lang == "ru":
            title = f"Пополнение баланса: {stars_amount} ⭐"
            desc = f"Зачисление ${usd_display:.2f} на баланс генераций AI-видео и фото."
        else:
            title = f"Balance Top-Up: {stars_amount} ⭐"
            desc = f"Adds ${usd_display:.2f} in AI video & image generation credits."
        return InvoiceSpec(
            provider=self.name,
            payload=payload,
            title=title,
            description=desc,
            currency="XTR",
            amount_minor=stars_amount,
            credit_micro_usd=credit_micro,
        )

    def validate_pre_checkout(self, *, currency: str, total_amount: int, payload: str) -> tuple[bool, str | None]:
        """Fast (<10s) validation for Telegram pre_checkout_query without DB/network delays."""
        if not self._settings.is_commercial:
            return False, "Payments are disabled in personal mode."
        if currency != "XTR":
            return False, "Only Telegram Stars (XTR) are accepted."
        if total_amount <= 0:
            return False, "Invalid Stars amount."
        if not payload.startswith("stars:"):
            return False, "Invalid invoice payload."
        return True, None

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
        """Idempotently credit a Telegram Stars successful_payment by telegram_payment_charge_id."""
        if charge_currency != "XTR":
            raise ValueError(f"Unsupported Stars currency: {charge_currency}")
        credit_micro = self._settings.stars_to_micro_usd(charge_minor)
        order, created = await self._ledger.credit_payment(
            user_id=user_id,
            provider=self.name,
            provider_order_id=provider_order_id,
            credit_micro_usd=credit_micro,
            charge_minor=charge_minor,
            charge_currency="XTR",
            invoice_payload=invoice_payload,
            raw_payload=raw_payload,
        )
        logger.info(
            "stars_payment_processed",
            order_id=order.id,
            user_id=user_id,
            charge_stars=charge_minor,
            credit_micro_usd=credit_micro,
            newly_credited=created,
        )
        return order.id, created, credit_micro

    async def refund_payment(
        self,
        *,
        bot: StarRefundBot,
        charge_id: str,
        policy: RefundSpentPolicy | None = None,
    ) -> RefundOutcome:
        """Execute safe 2-phase Stars refund: lock balance -> refundStarPayment -> settle/rollback."""
        hold = await self._ledger.hold_stars_refund(charge_id=charge_id, policy=policy)
        try:
            ok = await bot.refund_star_payment(
                user_id=hold.user_tg_id,
                telegram_payment_charge_id=hold.charge_id,
            )
            if not ok:
                await self._ledger.cancel_stars_refund_hold(hold)
                return RefundOutcome(
                    order_id=hold.order_id,
                    charge_id=hold.charge_id,
                    refunded=False,
                    forced_negative=False,
                    message="Telegram declined refund_star_payment.",
                )
        except Exception as exc:
            await self._ledger.cancel_stars_refund_hold(hold)
            logger.warning(
                "stars_refund_telegram_api_failed",
                order_id=hold.order_id,
                error=str(exc),
            )
            raise

        await self._ledger.finalize_stars_refund(hold)
        return RefundOutcome(
            order_id=hold.order_id,
            charge_id=hold.charge_id,
            refunded=True,
            forced_negative=not hold.held_from_balance,
            message=(
                "Refund completed (balance forced negative per policy)."
                if not hold.held_from_balance
                else "Refund completed and balance debited."
            ),
        )

    async def reconcile_star_transactions(
        self,
        bot: StarRefundBot,
        *,
        limit: int = 100,
    ) -> int:
        """Reconcile missed incoming Stars transactions via Telegram getStarTransactions."""
        credited_count = 0
        try:
            txs = await bot.get_star_transactions(offset=0, limit=limit)
        except Exception as exc:
            logger.warning("stars_reconcile_fetch_failed", error=str(exc))
            return 0

        items = getattr(txs, "transactions", None) or []
        for tx in items:
            source = getattr(tx, "source", None)
            if source is None:
                continue
            tg_user = getattr(source, "user", None)
            payload = getattr(source, "invoice_payload", None) or ""
            amount = int(getattr(tx, "amount", 0) or 0)
            charge_id = str(getattr(tx, "id", "") or "")
            if not tg_user or not charge_id or amount <= 0 or not payload.startswith("stars:"):
                continue

            user = await self._ledger.get_or_create_user(
                tg_id=int(tg_user.id),
                username=getattr(tg_user, "username", None),
                lang=getattr(tg_user, "language_code", None),
            )
            _, created, _ = await self.handle_successful_payment(
                user_id=user.id,
                provider_order_id=charge_id,
                charge_minor=amount,
                charge_currency="XTR",
                invoice_payload=payload,
                raw_payload={"reconciled": True, "tx_id": charge_id, "amount": amount},
            )
            if created:
                credited_count += 1
        return credited_count
