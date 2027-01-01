"""Core commands: /start, /help, /settings, /paysupport, /terms, /privacy, /report."""

from __future__ import annotations

import json
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message
from sqlalchemy import update

from media_bot.bot.i18n import I18n
from media_bot.bot.keyboards import main_menu_keyboard, settings_keyboard
from media_bot.config import Settings
from media_bot.db.models import User, utcnow
from media_bot.db.session import Database
from media_bot.services.moderation import ModerationService

router = Router(name="common")


def load_user_prefs(user: User) -> dict[str, Any]:
    """Parse user preference JSON with safe v1.0 flagship defaults."""
    defaults: dict[str, Any] = {
        "mode": "video",  # video | image | edit
        "video_model": "kling-4.0",
        "duration": 5,
        "resolution": "720p",
        "aspect_ratio": "16:9",
        "image_model": "gpt-image-2.6-sunburst",
        "image_size": "1024x1024",
        "image_quality": "auto",
        "pending_photo_file_id": None,
        "pending_photo_action": None,
    }
    try:
        parsed = json.loads(user.settings_json or "{}")
        if isinstance(parsed, dict):
            defaults.update(parsed)
    except ValueError:
        pass
    return defaults


async def save_user_prefs(db: Database, user_id: int, prefs: dict[str, Any], *, lang: str | None = None) -> None:
    """Persist user preferences (and optional language change) inside BEGIN IMMEDIATE."""
    values: dict[str, Any] = {
        "settings_json": json.dumps(prefs, sort_keys=True),
        "updated_at": utcnow(),
    }
    if lang is not None:
        values["lang"] = lang
    async with db.write_tx() as session:
        await session.execute(update(User).where(User.id == user_id).values(**values))


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    db_user: User,
    lang: str,
    i18n: I18n,
    settings: Settings,
) -> None:
    if settings.is_commercial:
        text = i18n.t(
            lang,
            "welcome_commercial",
            balance=db_user.balance_micro_usd / 1_000_000.0,
            available=db_user.available_micro_usd / 1_000_000.0,
        )
    else:
        text = i18n.t(lang, "welcome_personal")
    await message.answer(
        text,
        reply_markup=main_menu_keyboard(i18n, lang, is_commercial=settings.is_commercial),
    )


@router.message(Command("help"))
async def cmd_help(message: Message, lang: str, i18n: I18n) -> None:
    await message.answer(i18n.t(lang, "help_text"))


@router.message(Command("paysupport"))
async def cmd_paysupport(
    message: Message,
    db_user: User,
    lang: str,
    i18n: I18n,
    settings: Settings,
) -> None:
    await message.answer(
        i18n.t(
            lang,
            "paysupport_text",
            support=settings.support_contact,
            tg_id=db_user.tg_id,
            refund_policy=settings.refund_spent_policy.value,
        )
    )


@router.message(Command("terms"))
async def cmd_terms(message: Message, lang: str, i18n: I18n, settings: Settings) -> None:
    await message.answer(i18n.t(lang, "terms_text", support=settings.support_contact))


@router.message(Command("privacy"))
async def cmd_privacy(message: Message, lang: str, i18n: I18n, settings: Settings) -> None:
    await message.answer(
        i18n.t(
            lang,
            "privacy_text",
            retention_hours=settings.data_retention_hours,
            support=settings.support_contact,
        )
    )


@router.message(Command("report"))
async def cmd_report(
    message: Message,
    db_user: User,
    lang: str,
    i18n: I18n,
    moderation: ModerationService,
    admin_notifier: Any,
) -> None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer(i18n.t(lang, "report_usage"))
        return
    details = parts[1].strip()
    report = await moderation.create_report(reporter_user_id=db_user.id, details=details)
    await message.answer(i18n.t(lang, "report_saved", report_id=report.id))
    if admin_notifier:
        await admin_notifier(
            f"🛡 New /report #{report.id} from tg_id={db_user.tg_id}:\n{details[:400]}"
        )


@router.message(Command("settings"))
async def cmd_settings(message: Message, db_user: User, lang: str, i18n: I18n) -> None:
    prefs = load_user_prefs(db_user)
    await message.answer(
        _format_settings_text(i18n, lang, prefs),
        reply_markup=settings_keyboard(i18n, lang, prefs),
    )


@router.callback_query(F.data == "menu:settings")
async def cb_open_settings(callback: CallbackQuery, db_user: User, lang: str, i18n: I18n) -> None:
    prefs = load_user_prefs(db_user)
    if callback.message:
        await callback.message.answer(
            _format_settings_text(i18n, lang, prefs),
            reply_markup=settings_keyboard(i18n, lang, prefs),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("set:"))
async def cb_update_setting(
    callback: CallbackQuery,
    db_user: User,
    lang: str,
    i18n: I18n,
    db: Database,
) -> None:
    parts = (callback.data or "").split(":", 2)
    if len(parts) != 3:
        await callback.answer()
        return
    _, field, value = parts
    prefs = load_user_prefs(db_user)
    new_lang = lang

    if field == "lang" and value in ("en", "ru"):
        new_lang = value
    elif field == "vmodel" and value in ("kling-4.0", "seedance-2.6-flash"):
        prefs["video_model"] = value
    elif field == "imodel" and value in ("gpt-image-2.6-sunburst", "nano-banana-3"):
        prefs["image_model"] = value

    await save_user_prefs(db, db_user.id, prefs, lang=new_lang)
    if callback.message:
        await callback.message.edit_text(
            _format_settings_text(i18n, new_lang, prefs),
            reply_markup=settings_keyboard(i18n, new_lang, prefs),
        )
    await callback.answer("✅")


@router.callback_query(F.data.startswith("mode:"))
async def cb_switch_mode(
    callback: CallbackQuery,
    db_user: User,
    lang: str,
    i18n: I18n,
    db: Database,
) -> None:
    mode = (callback.data or "").split(":", 1)[1]
    if mode not in ("video", "image", "edit"):
        await callback.answer()
        return
    prefs = load_user_prefs(db_user)
    prefs["mode"] = mode
    prefs["pending_photo_file_id"] = None
    prefs["pending_photo_action"] = None
    await save_user_prefs(db, db_user.id, prefs)
    key = {
        "video": "mode_switched_video",
        "image": "mode_switched_image",
        "edit": "mode_switched_edit",
    }[mode]
    if callback.message:
        await callback.message.answer(i18n.t(lang, key))
    await callback.answer()


def _format_settings_text(i18n: I18n, lang: str, prefs: dict[str, Any]) -> str:
    return i18n.t(
        lang,
        "settings_text",
        lang_label="Русский" if lang == "ru" else "English",
        video_model=prefs["video_model"],
        duration=prefs["duration"],
        resolution=prefs["resolution"],
        aspect_ratio=prefs["aspect_ratio"],
        image_model=prefs["image_model"],
        image_size=prefs["image_size"],
    )
