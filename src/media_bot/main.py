"""Application entrypoint: single-container long polling + background workers + clean shutdown."""

from __future__ import annotations

import asyncio
import contextlib

import structlog
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from media_bot import __version__
from media_bot.bot.handlers import admin_router, billing_router, common_router, media_router
from media_bot.bot.i18n import I18n
from media_bot.bot.middlewares import AccessAndUserMiddleware
from media_bot.config import Settings
from media_bot.db.session import Database
from media_bot.logging import configure_logging
from media_bot.payments.stars import StarsPaymentProvider
from media_bot.providers.orvado import OrvadoProvider
from media_bot.services.jobs import JobWorker
from media_bot.services.ledger import LedgerService
from media_bot.services.media_relay import MediaRelay
from media_bot.services.moderation import ModerationService
from media_bot.services.pricing import PricingService
from media_bot.services.send_queue import TelegramSendQueue

logger = structlog.get_logger(__name__)


async def _register_commands(bot: Bot) -> None:
    commands = [
        BotCommand(command="start", description="Start & main menu"),
        BotCommand(command="help", description="How to generate video & images"),
        BotCommand(command="balance", description="Balance & Telegram Stars top-up"),
        BotCommand(command="settings", description="Language & default models"),
        BotCommand(command="paysupport", description="Telegram Stars payment support"),
        BotCommand(command="terms", description="Terms of use & safety rules"),
        BotCommand(command="privacy", description="Privacy & data retention"),
        BotCommand(command="report", description="Report an issue or output"),
    ]
    await bot.set_my_commands(commands)


async def _pricing_refresh_loop(
    pricing: PricingService, interval_seconds: int, stop_event: asyncio.Event
) -> None:
    while not stop_event.is_set():
        await pricing.refresh()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)


async def run_bot(settings: Settings | None = None) -> None:
    """Initialize all services, validate margin economics, and run polling + background workers."""
    cfg = settings or Settings()

    secrets_to_scrub = [
        cfg.bot_token.get_secret_value(),
        cfg.orvado_api_key.get_secret_value(),
    ]
    if cfg.media_relay_secret:
        secrets_to_scrub.append(cfg.media_relay_secret.get_secret_value())
    if cfg.s3_secret_access_key:
        secrets_to_scrub.append(cfg.s3_secret_access_key.get_secret_value())
    configure_logging(cfg.log_level, secrets=secrets_to_scrub)

    # Warn loudly on startup if commercial Stars margin drops below configured threshold (<10% default).
    if cfg.is_commercial:
        eff_margin = cfg.effective_margin_pct()
        if eff_margin < cfg.stars_min_margin_pct:
            logger.warning(
                "low_stars_effective_margin",
                effective_margin_pct=round(eff_margin, 2),
                threshold_pct=cfg.stars_min_margin_pct,
                markup_bps=cfg.markup_bps,
                stars_usd_rate=cfg.stars_usd_rate,
                hint="Increase MARKUP_BPS or keep STARS_USD_RATE=0.013 (Telegram payout rate).",
            )

    db = Database(cfg.database_url, busy_timeout_ms=cfg.sqlite_busy_timeout_ms)
    await db.init_models()
    pragmas = await db.check_sqlite_pragmas()
    logger.info("database_initialized", version=__version__, mode=cfg.bot_mode.value, pragmas=pragmas)

    bot = Bot(
        token=cfg.bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    i18n = I18n(default_lang=cfg.default_lang)
    send_queue = TelegramSendQueue()

    async def notify_admins(text: str) -> None:
        for admin_id in cfg.admin_user_ids:
            try:
                await send_queue.execute(
                    admin_id,
                    lambda aid=admin_id: bot.send_message(chat_id=aid, text=f"🚨 {text}"),
                    op_name="admin_alert",
                )
            except Exception as exc:
                logger.warning("admin_alert_send_failed", admin_id=admin_id, error=str(exc))

    provider = OrvadoProvider(
        api_key=cfg.orvado_api_key.get_secret_value(),
        base_url=cfg.orvado_base_url,
        bot_token_guard=cfg.bot_token.get_secret_value(),
        image_timeout_seconds=cfg.image_request_timeout_seconds,
        video_submit_timeout_seconds=cfg.video_submit_timeout_seconds,
        video_poll_timeout_seconds=cfg.video_poll_timeout_seconds,
    )
    pricing = PricingService(provider, cfg, on_stale_alert=notify_admins)
    ledger = LedgerService(db, cfg)
    moderation = ModerationService(db, cfg)
    stars_payments = StarsPaymentProvider(ledger, cfg)
    media_relay = MediaRelay(provider=provider, settings=cfg, send_queue=send_queue)
    job_worker = JobWorker(
        db=db,
        settings=cfg,
        provider=provider,
        ledger=ledger,
        moderation=moderation,
        media_relay=media_relay,
        send_queue=send_queue,
        bot=bot,
        translator=i18n.t,
        on_admin_alert=notify_admins,
    )

    dp = Dispatcher()
    access_mw = AccessAndUserMiddleware(settings=cfg, ledger=ledger, i18n=i18n)
    dp.message.middleware(access_mw)
    dp.callback_query.middleware(access_mw)

    dp.include_router(admin_router)
    dp.include_router(billing_router)
    dp.include_router(common_router)
    dp.include_router(media_router)

    dp.workflow_data.update(
        {
            "db": db,
            "settings": cfg,
            "i18n": i18n,
            "pricing": pricing,
            "ledger": ledger,
            "moderation": moderation,
            "stars_payments": stars_payments,
            "media_relay": media_relay,
            "job_worker": job_worker,
            "admin_notifier": notify_admins,
        }
    )

    stop_event = asyncio.Event()
    await pricing.refresh()
    with contextlib.suppress(Exception):
        await _register_commands(bot)

    worker_task = asyncio.create_task(job_worker.run_loop(), name="job_worker")
    pricing_task = asyncio.create_task(
        _pricing_refresh_loop(pricing, cfg.pricing_refresh_seconds, stop_event),
        name="pricing_refresher",
    )

    logger.info("bot_polling_starting", mode=cfg.bot_mode.value)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        logger.info("bot_shutting_down")
        stop_event.set()
        await job_worker.stop()
        for task in (worker_task, pricing_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await media_relay.aclose()
        await provider.aclose()
        await bot.session.close()
        await db.close()


def run() -> None:
    """CLI entrypoint for `media-bot`."""
    asyncio.run(run_bot())


if __name__ == "__main__":
    run()
