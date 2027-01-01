"""Operator /admin dashboard: revenue, provider cost, margin, ban/unban, credit adjust, Stars refund."""

from __future__ import annotations

import html

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy import func, select

from media_bot import ORVADO_DASHBOARD_UTM
from media_bot.config import RefundSpentPolicy, Settings
from media_bot.db.models import (
    ACTIVE_JOB_STATUSES,
    GenerationJob,
    JobStatus,
    PaymentOrder,
    PaymentStatus,
    User,
)
from media_bot.db.session import Database
from media_bot.payments.stars import StarsPaymentProvider
from media_bot.services.ledger import LedgerService, RefundError, RefundSpentError
from media_bot.services.moderation import ModerationService
from media_bot.services.pricing import PricingService

router = Router(name="admin")


def _is_admin(tg_id: int, settings: Settings) -> bool:
    return tg_id in settings.admin_user_ids


@router.message(Command("admin"))
async def cmd_admin(
    message: Message,
    bot: Bot,
    db: Database,
    db_user: User,
    settings: Settings,
    ledger: LedgerService,
    moderation: ModerationService,
    pricing: PricingService,
    stars_payments: StarsPaymentProvider,
) -> None:
    if not _is_admin(db_user.tg_id, settings):
        await message.answer("🔒 Admin access required.")
        return

    parts = (message.text or "").strip().split()
    if len(parts) == 1:
        await message.answer(await _build_admin_dashboard(db, settings, pricing))
        return

    subcmd = parts[1].lower()

    if subcmd == "ban" and len(parts) >= 3:
        target_tg_id = int(parts[2])
        reason = " ".join(parts[3:]) or "Banned by admin"
        updated = await moderation.set_banned(target_tg_id, banned=True, reason=reason)
        if updated is None:
            await message.answer(f"User tg_id={target_tg_id} not found.")
        else:
            await message.answer(f"🚫 Banned tg_id={target_tg_id} ({html.escape(reason)}).")
        return

    if subcmd == "unban" and len(parts) >= 3:
        target_tg_id = int(parts[2])
        updated = await moderation.set_banned(target_tg_id, banned=False)
        if updated is None:
            await message.answer(f"User tg_id={target_tg_id} not found.")
        else:
            await message.answer(f"✅ Unbanned tg_id={target_tg_id}.")
        return

    if subcmd == "adjust" and len(parts) >= 4:
        target_tg_id = int(parts[2])
        delta_usd = float(parts[3])
        reason = " ".join(parts[4:]) or "Manual admin adjustment"
        async with db.session() as session:
            target = (
                await session.execute(select(User).where(User.tg_id == target_tg_id))
            ).scalar_one_or_none()
        if target is None:
            await message.answer(f"User tg_id={target_tg_id} not found.")
            return
        delta_micro = int(round(delta_usd * 1_000_000))
        new_bal = await ledger.admin_adjust_balance(
            user_id=target.id,
            delta_micro_usd=delta_micro,
            reason=reason,
            admin_tg_id=db_user.tg_id,
        )
        await message.answer(
            f"✅ Adjusted tg_id={target_tg_id} by ${delta_usd:+.2f}. "
            f"New balance: ${new_bal / 1_000_000:.2f}."
        )
        return

    if subcmd == "refund" and len(parts) >= 3:
        charge_id = parts[2]
        force = len(parts) >= 4 and parts[3].lower() == "force"
        policy = RefundSpentPolicy.ALLOW_NEGATIVE if force else settings.refund_spent_policy
        try:
            outcome = await stars_payments.refund_payment(
                bot=bot, charge_id=charge_id, policy=policy
            )
            await message.answer(
                f"{'✅' if outcome.refunded else '⚠️'} {html.escape(outcome.message)}\n"
                f"Order: <code>{outcome.order_id}</code>"
            )
        except RefundSpentError as exc:
            await message.answer(
                f"⛔ {html.escape(str(exc))}\n"
                f"To force refund and allow a negative user balance, run:\n"
                f"<code>/admin refund {html.escape(charge_id)} force</code>"
            )
        except RefundError as exc:
            await message.answer(f"❌ Refund error: {html.escape(str(exc))}")
        return

    if subcmd == "reconcile_stars":
        count = await stars_payments.reconcile_star_transactions(bot)
        await message.answer(f"🔄 Stars reconciliation finished. Newly credited: {count}.")
        return

    if subcmd == "ledger_check" and len(parts) >= 3:
        target_tg_id = int(parts[2])
        async with db.session() as session:
            target = (
                await session.execute(select(User).where(User.tg_id == target_tg_id))
            ).scalar_one_or_none()
        if target is None:
            await message.answer(f"User tg_id={target_tg_id} not found.")
            return
        audit = await ledger.verify_user_ledger_invariant(target.id)
        icon = "✅" if audit.is_consistent else "🚨"
        await message.answer(
            f"{icon} <b>Ledger Audit</b> (tg_id={target_tg_id})\n"
            f"Balance: user={audit.user_balance_micro} vs ledger={audit.ledger_balance_sum}\n"
            f"Reserved: user={audit.user_reserved_micro} vs ledger={audit.ledger_reserved_sum}"
        )
        return

    await message.answer(
        "<b>Admin commands:</b>\n"
        "<code>/admin</code> — Stats & margin dashboard\n"
        "<code>/admin ban &lt;tg_id&gt; [reason]</code>\n"
        "<code>/admin unban &lt;tg_id&gt;</code>\n"
        "<code>/admin adjust &lt;tg_id&gt; &lt;usd_delta&gt; [reason]</code>\n"
        "<code>/admin refund &lt;charge_id&gt; [force]</code>\n"
        "<code>/admin reconcile_stars</code>\n"
        "<code>/admin ledger_check &lt;tg_id&gt;</code>"
    )


async def _build_admin_dashboard(
    db: Database, settings: Settings, pricing: PricingService
) -> str:
    async with db.session() as session:
        user_count = int((await session.execute(select(func.count(User.id)))).scalar_one())
        total_user_bal = int(
            (await session.execute(select(func.coalesce(func.sum(User.balance_micro_usd), 0)))).scalar_one()
        )
        total_user_res = int(
            (await session.execute(select(func.coalesce(func.sum(User.reserved_micro_usd), 0)))).scalar_one()
        )
        active_jobs = int(
            (
                await session.execute(
                    select(func.count(GenerationJob.id)).where(
                        GenerationJob.status.in_(ACTIVE_JOB_STATUSES)
                    )
                )
            ).scalar_one()
        )
        recon_jobs = int(
            (
                await session.execute(
                    select(func.count(GenerationJob.id)).where(
                        GenerationJob.status.in_(
                            [JobStatus.RECONCILIATION_REQUIRED.value, JobStatus.SUBMISSION_UNKNOWN.value]
                        )
                    )
                )
            ).scalar_one()
        )
        completed_jobs, rev_micro, prov_cost_micro = (
            await session.execute(
                select(
                    func.count(GenerationJob.id),
                    func.coalesce(func.sum(GenerationJob.user_price_micro), 0),
                    func.coalesce(
                        func.sum(
                            func.coalesce(
                                GenerationJob.provider_final_micro,
                                GenerationJob.provider_held_micro,
                                0,
                            )
                        ),
                        0,
                    ),
                ).where(GenerationJob.status == JobStatus.COMPLETED.value)
            )
        ).one()
        stars_paid_xtr, stars_credit_micro = (
            await session.execute(
                select(
                    func.coalesce(func.sum(PaymentOrder.charge_minor), 0),
                    func.coalesce(func.sum(PaymentOrder.credit_micro_usd), 0),
                ).where(
                    PaymentOrder.provider == "stars",
                    PaymentOrder.status == PaymentStatus.PAID.value,
                )
            )
        ).one()

    rev_usd = int(rev_micro) / 1_000_000.0
    cost_usd = int(prov_cost_micro) / 1_000_000.0
    margin_usd = rev_usd - cost_usd
    margin_pct = (margin_usd / rev_usd * 100.0) if rev_usd > 0 else 0.0
    pricing_age = pricing.age_seconds()
    pricing_status = (
        f"{int(pricing_age)}s ago ({'STALE ⚠️' if pricing.is_stale() else 'fresh ✅'})"
        if pricing_age is not None
        else "not loaded ⚠️"
    )

    return (
        f"📊 <b>Admin Dashboard</b> (<code>{settings.bot_mode.value}</code>)\n\n"
        f"👥 Users: <b>{user_count}</b>\n"
        f"💳 User Balances: <b>${total_user_bal / 1_000_000:.2f}</b> "
        f"(reserved: ${total_user_res / 1_000_000:.2f})\n"
        f"⭐ Stars Top-Ups: <b>{int(stars_paid_xtr)} XTR</b> "
        f"(${int(stars_credit_micro) / 1_000_000:.2f} credited)\n\n"
        f"🎬 Completed Jobs: <b>{int(completed_jobs)}</b> | Active: <b>{active_jobs}</b> | "
        f"Reconciliation: <b>{recon_jobs}</b>\n"
        f"💰 Client Revenue: <b>${rev_usd:.2f}</b>\n"
        f"🏭 Provider Cost: <b>${cost_usd:.2f}</b>\n"
        f"📈 Gross Margin: <b>${margin_usd:.2f}</b> ({margin_pct:.1f}%)\n\n"
        f"🏷 Pricing Cache: {pricing_status}\n"
        f"⚙️ Markup: {settings.markup_multiplier:.2f}x ({settings.markup_bps} bps) | "
        f"Stars rate: ${settings.stars_usd_rate:.4f}\n"
        f"🔑 Top up Orvado key: {ORVADO_DASHBOARD_UTM}"
    )
