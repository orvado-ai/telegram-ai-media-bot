"""Handlers for text prompts, photos (I2V / Edit), live quote previews, and idempotent confirm."""

from __future__ import annotations

import html
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message
from sqlalchemy import delete, select

from media_bot.bot.handlers.common import load_user_prefs, save_user_prefs
from media_bot.bot.i18n import I18n
from media_bot.bot.keyboards import photo_action_keyboard, quote_keyboard
from media_bot.config import Settings
from media_bot.db.models import PendingQuote, User, utcnow
from media_bot.db.session import Database
from media_bot.services.jobs import JobWorker
from media_bot.services.ledger import (
    ConcurrencyLimitError,
    DailyLimitExceededError,
    InsufficientBalanceError,
    LedgerService,
    UserRestrictedError,
)
from media_bot.services.media_relay import MediaRelay
from media_bot.services.moderation import ModerationService
from media_bot.services.pricing import (
    FLAGSHIP_MODELS,
    PriceQuote,
    PricingService,
    StalePricingError,
    UnsupportedModelError,
)

router = Router(name="media")

_QUOTE_TTL = timedelta(minutes=15)


def _render_quote_card(
    i18n: I18n,
    lang: str,
    *,
    quote: PriceQuote,
    prompt: str,
    params: dict[str, Any],
    is_commercial: bool,
) -> str:
    spec = FLAGSHIP_MODELS[quote.model_id]
    safe_prompt = html.escape(prompt[:300] + ("..." if len(prompt) > 300 else ""))
    if is_commercial:
        price_line = i18n.t(
            lang,
            "price_commercial",
            usd=quote.user_price_micro / 1_000_000.0,
            stars=quote.user_price_stars,
        )
    else:
        price_line = i18n.t(
            lang,
            "price_personal",
            provider_usd=quote.provider_estimated_micro / 1_000_000.0,
        )

    op_labels = {
        "t2v": "Text → Video",
        "i2v": "Image → Video (I2V)",
        "t2i": "Text → Image",
        "edit": "Photo Edit",
    }
    if quote.modality == "video":
        note_line = (
            i18n.t(lang, spec.note_key)
            if (quote.operation == "i2v" and spec.note_key)
            else ""
        )
        return i18n.t(
            lang,
            "quote_card_video",
            model_name=spec.display_name,
            operation_label=op_labels[quote.operation],
            duration=params.get("duration", 5),
            resolution=params.get("resolution", "720p"),
            aspect_ratio=params.get("aspect_ratio", "16:9"),
            prompt=safe_prompt,
            note_line=note_line,
            price_line=price_line,
        )

    return i18n.t(
        lang,
        "quote_card_image",
        model_name=spec.display_name,
        operation_label=op_labels[quote.operation],
        size=params.get("size", "1024x1024"),
        quality=params.get("quality", "auto"),
        prompt=safe_prompt,
        price_line=price_line,
    )


async def _create_and_send_quote(
    *,
    message: Message,
    db: Database,
    db_user: User,
    lang: str,
    i18n: I18n,
    settings: Settings,
    pricing: PricingService,
    moderation: ModerationService,
    operation: str,
    model_id: str,
    prompt: str,
    params: dict[str, Any],
    input_file_id: str | None = None,
) -> None:
    reason = moderation.check_prompt(prompt)
    if reason == "prohibited_content":
        await message.answer(i18n.t(lang, "prompt_rejected_prohibited"))
        return
    if reason == "prompt_too_long":
        await message.answer(
            i18n.t(lang, "prompt_too_long", max_len=settings.max_prompt_length)
        )
        return
    if reason == "empty_prompt":
        return

    try:
        quote = await pricing.quote(model_id, operation, params)
    except StalePricingError:
        await message.answer(i18n.t(lang, "pricing_stale_user"))
        return
    except UnsupportedModelError as exc:
        await message.answer(f"⚠️ {html.escape(str(exc))}")
        return

    quote_id = str(uuid.uuid4())
    norm_params = json.loads(quote.pricing_snapshot_json)["params"]
    now = utcnow()
    async with db.write_tx() as session:
        session.add(
            PendingQuote(
                id=quote_id,
                user_id=db_user.id,
                chat_id=message.chat.id,
                modality=quote.modality,
                operation=operation,
                model_id=model_id,
                prompt=prompt.strip(),
                params_json=json.dumps(norm_params, sort_keys=True),
                input_telegram_file_id=input_file_id,
                user_price_micro=quote.user_price_micro,
                provider_estimated_micro=quote.provider_estimated_micro,
                markup_bps=quote.markup_bps,
                pricing_snapshot_json=quote.pricing_snapshot_json,
                expires_at=now + _QUOTE_TTL,
                created_at=now,
            )
        )

    card = _render_quote_card(
        i18n,
        lang,
        quote=quote,
        prompt=prompt.strip(),
        params=norm_params,
        is_commercial=settings.is_commercial,
    )
    kb = quote_keyboard(
        i18n,
        lang,
        quote_id=quote_id,
        quote=quote,
        params=norm_params,
        is_commercial=settings.is_commercial,
    )
    await message.answer(card, reply_markup=kb)


@router.message(F.photo)
async def on_photo_message(
    message: Message,
    db: Database,
    db_user: User,
    lang: str,
    i18n: I18n,
    settings: Settings,
    pricing: PricingService,
    moderation: ModerationService,
    media_relay: MediaRelay,
) -> None:
    if not message.photo:
        return
    largest = message.photo[-1]
    prefs = load_user_prefs(db_user)
    caption = (message.caption or "").strip()

    if not caption:
        prefs["pending_photo_file_id"] = largest.file_id
        prefs["pending_photo_action"] = "edit" if prefs.get("mode") == "edit" else None
        await save_user_prefs(db, db_user.id, prefs)
        await message.answer(
            i18n.t(lang, "ask_photo_prompt"),
            reply_markup=photo_action_keyboard(
                i18n, lang, i2v_available=media_relay.i2v_supported
            ),
        )
        return

    # Photo with caption: route to Edit if user selected edit mode (or if I2V unavailable), else I2V.
    if prefs.get("mode") == "edit" or not media_relay.i2v_supported:
        operation = "edit"
        model_id = prefs["image_model"]
        params = {"size": prefs["image_size"], "quality": prefs["image_quality"]}
    else:
        operation = "i2v"
        model_id = prefs["video_model"]
        params = {
            "duration": prefs["duration"],
            "resolution": prefs["resolution"],
            "aspect_ratio": prefs["aspect_ratio"],
        }

    await _create_and_send_quote(
        message=message,
        db=db,
        db_user=db_user,
        lang=lang,
        i18n=i18n,
        settings=settings,
        pricing=pricing,
        moderation=moderation,
        operation=operation,
        model_id=model_id,
        prompt=caption,
        params=params,
        input_file_id=largest.file_id,
    )


@router.callback_query(F.data.startswith("photo:"))
async def cb_photo_action(
    callback: CallbackQuery,
    db: Database,
    db_user: User,
    lang: str,
    i18n: I18n,
    media_relay: MediaRelay,
) -> None:
    action = (callback.data or "").split(":", 1)[1]
    if action == "i2v" and not media_relay.i2v_supported:
        await callback.answer(i18n.t(lang, "i2v_unavailable"), show_alert=True)
        return
    if action not in ("i2v", "edit"):
        await callback.answer()
        return

    prefs = load_user_prefs(db_user)
    prefs["pending_photo_action"] = action
    await save_user_prefs(db, db_user.id, prefs)
    if callback.message:
        await callback.message.answer(i18n.t(lang, "ask_prompt_for_action"))
    await callback.answer()


@router.message(F.text & ~F.text.startswith("/"))
async def on_text_prompt(
    message: Message,
    db: Database,
    db_user: User,
    lang: str,
    i18n: I18n,
    settings: Settings,
    pricing: PricingService,
    moderation: ModerationService,
    media_relay: MediaRelay,
) -> None:
    prompt = (message.text or "").strip()
    if not prompt:
        return
    prefs = load_user_prefs(db_user)

    pending_file_id = prefs.get("pending_photo_file_id")
    pending_action = prefs.get("pending_photo_action")

    if pending_file_id:
        # Consume stored photo reference cleanly.
        prefs["pending_photo_file_id"] = None
        prefs["pending_photo_action"] = None
        await save_user_prefs(db, db_user.id, prefs)

        if pending_action == "i2v" and not media_relay.i2v_supported:
            await message.answer(i18n.t(lang, "i2v_unavailable"))
            return
        if pending_action == "i2v" or (pending_action is None and media_relay.i2v_supported):
            operation = "i2v"
            model_id = prefs["video_model"]
            params = {
                "duration": prefs["duration"],
                "resolution": prefs["resolution"],
                "aspect_ratio": prefs["aspect_ratio"],
            }
        else:
            operation = "edit"
            model_id = prefs["image_model"]
            params = {"size": prefs["image_size"], "quality": prefs["image_quality"]}
        input_file_id = str(pending_file_id)
    elif prefs.get("mode") == "image":
        operation = "t2i"
        model_id = prefs["image_model"]
        params = {"size": prefs["image_size"], "quality": prefs["image_quality"]}
        input_file_id = None
    else:
        operation = "t2v"
        model_id = prefs["video_model"]
        params = {
            "duration": prefs["duration"],
            "resolution": prefs["resolution"],
            "aspect_ratio": prefs["aspect_ratio"],
        }
        input_file_id = None

    await _create_and_send_quote(
        message=message,
        db=db,
        db_user=db_user,
        lang=lang,
        i18n=i18n,
        settings=settings,
        pricing=pricing,
        moderation=moderation,
        operation=operation,
        model_id=model_id,
        prompt=prompt,
        params=params,
        input_file_id=input_file_id,
    )


@router.callback_query(F.data.startswith("qt:"))
async def cb_tune_quote(
    callback: CallbackQuery,
    db: Database,
    db_user: User,
    lang: str,
    i18n: I18n,
    settings: Settings,
    pricing: PricingService,
) -> None:
    parts = (callback.data or "").split(":", 3)
    if len(parts) != 4:
        await callback.answer()
        return
    _, quote_id, param_key, param_val = parts

    async with db.session() as session:
        pq = (
            await session.execute(
                select(PendingQuote).where(
                    PendingQuote.id == quote_id,
                    PendingQuote.user_id == db_user.id,
                )
            )
        ).scalar_one_or_none()
    if pq is None:
        await callback.answer(i18n.t(lang, "quote_expired"), show_alert=True)
        return

    model_id = pq.model_id
    params = json.loads(pq.params_json or "{}")
    if param_key == "m" and param_val in FLAGSHIP_MODELS:
        model_id = param_val
        spec = FLAGSHIP_MODELS[model_id]
        if spec.modality == "image" and params.get("size") not in spec.image_sizes:
            params["size"] = spec.image_sizes[0]
            params["quality"] = spec.image_qualities[0]
    elif param_key == "d":
        params["duration"] = int(param_val)
    elif param_key == "r":
        params["resolution"] = param_val
    elif param_key == "ar":
        params["aspect_ratio"] = param_val
    elif param_key == "sz":
        params["size"] = param_val

    try:
        quote = await pricing.quote(model_id, pq.operation, params)
    except StalePricingError:
        await callback.answer(i18n.t(lang, "pricing_stale_user"), show_alert=True)
        return
    except UnsupportedModelError as exc:
        await callback.answer(str(exc), show_alert=True)
        return

    norm_params = json.loads(quote.pricing_snapshot_json)["params"]
    async with db.write_tx() as session:
        row = (
            await session.execute(select(PendingQuote).where(PendingQuote.id == quote_id))
        ).scalar_one_or_none()
        if row is not None:
            row.model_id = model_id
            row.params_json = json.dumps(norm_params, sort_keys=True)
            row.user_price_micro = quote.user_price_micro
            row.provider_estimated_micro = quote.provider_estimated_micro
            row.markup_bps = quote.markup_bps
            row.pricing_snapshot_json = quote.pricing_snapshot_json

    card = _render_quote_card(
        i18n,
        lang,
        quote=quote,
        prompt=pq.prompt,
        params=norm_params,
        is_commercial=settings.is_commercial,
    )
    kb = quote_keyboard(
        i18n,
        lang,
        quote_id=quote_id,
        quote=quote,
        params=norm_params,
        is_commercial=settings.is_commercial,
    )
    if callback.message:
        await callback.message.edit_text(card, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("qcancel:"))
async def cb_cancel_quote(
    callback: CallbackQuery, db: Database, db_user: User, lang: str, i18n: I18n
) -> None:
    quote_id = (callback.data or "").split(":", 1)[1]
    async with db.write_tx() as session:
        await session.execute(
            delete(PendingQuote).where(
                PendingQuote.id == quote_id,
                PendingQuote.user_id == db_user.id,
            )
        )
    if callback.message:
        await callback.message.edit_text(i18n.t(lang, "quote_cancelled"))
    await callback.answer()


@router.callback_query(F.data.startswith("gen:"))
async def cb_confirm_generate(
    callback: CallbackQuery,
    db: Database,
    db_user: User,
    lang: str,
    i18n: I18n,
    settings: Settings,
    pricing: PricingService,
    ledger: LedgerService,
    job_worker: JobWorker,
) -> None:
    quote_id = (callback.data or "").split(":", 1)[1]
    async with db.session() as session:
        pq = (
            await session.execute(
                select(PendingQuote).where(
                    PendingQuote.id == quote_id,
                    PendingQuote.user_id == db_user.id,
                )
            )
        ).scalar_one_or_none()
    if pq is None:
        await callback.answer(i18n.t(lang, "quote_expired"), show_alert=True)
        return

    exp = pq.expires_at if pq.expires_at.tzinfo else pq.expires_at.replace(tzinfo=UTC)
    if exp < datetime.now(UTC):
        await callback.answer(i18n.t(lang, "quote_expired"), show_alert=True)
        return

    # Pricing staleness guard on commercial launches right before reserving funds.
    if settings.is_commercial and pricing.is_stale():
        await callback.answer(i18n.t(lang, "pricing_stale_user"), show_alert=True)
        return

    params = json.loads(pq.params_json or "{}")
    try:
        job, created = await ledger.create_job_and_reserve(
            quote_id=pq.id,
            user_id=db_user.id,
            chat_id=pq.chat_id,
            modality=pq.modality,
            operation=pq.operation,
            model_id=pq.model_id,
            prompt=pq.prompt,
            params=params,
            user_price_micro=pq.user_price_micro,
            markup_bps=pq.markup_bps,
            pricing_snapshot_json=pq.pricing_snapshot_json,
            input_telegram_file_id=pq.input_telegram_file_id,
            status_message_id=callback.message.message_id if callback.message else None,
        )
    except InsufficientBalanceError as exc:
        await callback.answer(
            i18n.t(
                lang,
                "insufficient_balance",
                required=exc.required_micro / 1_000_000.0,
                available=exc.available_micro / 1_000_000.0,
            ),
            show_alert=True,
        )
        return
    except ConcurrencyLimitError:
        await callback.answer(
            i18n.t(lang, "concurrency_limit", limit=settings.max_concurrent_jobs_per_user),
            show_alert=True,
        )
        return
    except DailyLimitExceededError:
        await callback.answer(
            i18n.t(
                lang,
                "daily_limit_exceeded",
                limit=settings.new_user_daily_limit_micro_usd / 1_000_000.0,
                support=settings.support_contact,
            ),
            show_alert=True,
        )
        return
    except UserRestrictedError:
        await callback.answer(i18n.t(lang, "user_moderation_paused"), show_alert=True)
        return

    if not created:
        # Duplicate tap deduplicated cleanly by UNIQUE(quote_id)!
        await callback.answer("⏳")
        return

    status_text = i18n.t(lang, "status_queued", model=job.model_id)
    if callback.message:
        await callback.message.edit_text(status_text)
    await callback.answer("🚀")

    # Wake background worker immediately (never run generation synchronously in handler!).
    await job_worker.tick()
