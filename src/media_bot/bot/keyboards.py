"""Clean, compact Telegram inline keyboards with clear emoji hierarchy and 1-tap toggles."""

from __future__ import annotations

from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from media_bot.bot.i18n import I18n
from media_bot.config import Settings
from media_bot.services.pricing import FLAGSHIP_MODELS, PriceQuote


def main_menu_keyboard(i18n: I18n, lang: str, *, is_commercial: bool) -> InlineKeyboardMarkup:
    """Compact main menu keyboard shown on /start."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text=i18n.t(lang, "btn_mode_video"), callback_data="mode:video"),
            InlineKeyboardButton(text=i18n.t(lang, "btn_mode_image"), callback_data="mode:image"),
        ],
        [
            InlineKeyboardButton(text=i18n.t(lang, "btn_mode_edit"), callback_data="mode:edit"),
            InlineKeyboardButton(text=i18n.t(lang, "btn_settings"), callback_data="menu:settings"),
        ],
    ]
    if is_commercial:
        rows.append(
            [InlineKeyboardButton(text=i18n.t(lang, "btn_balance"), callback_data="menu:balance")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def photo_action_keyboard(
    i18n: I18n, lang: str, *, i2v_available: bool
) -> InlineKeyboardMarkup:
    """Offer 1-tap Animate (I2V) or Edit Photo after a user sends a photo without caption."""
    buttons: list[InlineKeyboardButton] = []
    if i2v_available:
        buttons.append(
            InlineKeyboardButton(text=i18n.t(lang, "btn_animate_photo"), callback_data="photo:i2v")
        )
    buttons.append(
        InlineKeyboardButton(text=i18n.t(lang, "btn_edit_photo"), callback_data="photo:edit")
    )
    return InlineKeyboardMarkup(inline_keyboard=[buttons])


def quote_keyboard(
    i18n: I18n,
    lang: str,
    *,
    quote_id: str,
    quote: PriceQuote,
    params: dict[str, Any],
    is_commercial: bool,
) -> InlineKeyboardMarkup:
    """Interactive parameter tuning & confirm keyboard embedding quote_id for idempotency."""
    rows: list[list[InlineKeyboardButton]] = []

    if quote.modality == "video":
        # Row 1: Video model switcher
        vid_models = ("kling-4.0", "seedance-2.6-flash")
        rows.append(
            [
                InlineKeyboardButton(
                    text=("● " if mid == quote.model_id else "") + FLAGSHIP_MODELS[mid].display_name,
                    callback_data=f"qt:{quote_id}:m:{mid}",
                )
                for mid in vid_models
            ]
        )
        # Row 2: Duration (5s / 10s) & Resolution (720p / 1080p)
        cur_dur = int(params.get("duration", 5))
        cur_res = str(params.get("resolution", "720p"))
        rows.append(
            [
                InlineKeyboardButton(
                    text=("● " if d == cur_dur else "") + f"{d}s",
                    callback_data=f"qt:{quote_id}:d:{d}",
                )
                for d in (5, 10)
            ]
            + [
                InlineKeyboardButton(
                    text=("● " if r == cur_res else "") + r,
                    callback_data=f"qt:{quote_id}:r:{r}",
                )
                for r in ("720p", "1080p")
            ]
        )
        # Row 3: Aspect ratio (shown for T2V; Kling I2V follows input photo ratio)
        if quote.operation == "t2v":
            cur_ar = str(params.get("aspect_ratio", "16:9"))
            rows.append(
                [
                    InlineKeyboardButton(
                        text=("● " if ar == cur_ar else "") + ar,
                        callback_data=f"qt:{quote_id}:ar:{ar}",
                    )
                    for ar in ("16:9", "9:16", "1:1")
                ]
            )
    else:
        # Row 1: Image model switcher
        img_models = ("gpt-image-2.6-sunburst", "nano-banana-3")
        rows.append(
            [
                InlineKeyboardButton(
                    text=("● " if mid == quote.model_id else "") + FLAGSHIP_MODELS[mid].display_name,
                    callback_data=f"qt:{quote_id}:m:{mid}",
                )
                for mid in img_models
            ]
        )
        # Row 2: Image sizes enabled for this model in v1.0
        spec = FLAGSHIP_MODELS[quote.model_id]
        cur_size = str(params.get("size", "1024x1024"))
        rows.append(
            [
                InlineKeyboardButton(
                    text=("● " if sz == cur_size else "") + sz,
                    callback_data=f"qt:{quote_id}:sz:{sz}",
                )
                for sz in spec.image_sizes
            ]
        )

    # Confirm + Cancel row (carries quote_id so double-clicks deduplicate via UNIQUE(quote_id))
    if is_commercial:
        price_label = f"${quote.user_price_micro / 1_000_000:.3f} · ~{quote.user_price_stars}⭐"
        gen_text = i18n.t(lang, "btn_generate", price_label=price_label)
    else:
        gen_text = i18n.t(lang, "btn_generate_personal")

    rows.append(
        [
            InlineKeyboardButton(text=gen_text, callback_data=f"gen:{quote_id}"),
            InlineKeyboardButton(text=i18n.t(lang, "btn_cancel"), callback_data=f"qcancel:{quote_id}"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def stars_packs_keyboard(settings: Settings) -> InlineKeyboardMarkup:
    """Telegram Stars top-up buttons showing Stars price and exact USD credit at payout rate."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for stars in settings.stars_packs_xtr:
        usd = settings.stars_to_micro_usd(stars) / 1_000_000.0
        row.append(
            InlineKeyboardButton(
                text=f"⭐ {stars} Stars (${usd:.2f})",
                callback_data=f"buy_stars:{stars}",
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_keyboard(i18n: I18n, lang: str, user_prefs: dict[str, Any]) -> InlineKeyboardMarkup:
    """Settings keyboard for toggling language and default models."""
    cur_v = user_prefs.get("video_model", "kling-4.0")
    cur_i = user_prefs.get("image_model", "gpt-image-2.6-sunburst")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=("● " if lang == "en" else "") + i18n.t(lang, "btn_lang_en"),
                    callback_data="set:lang:en",
                ),
                InlineKeyboardButton(
                    text=("● " if lang == "ru" else "") + i18n.t(lang, "btn_lang_ru"),
                    callback_data="set:lang:ru",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=("● " if cur_v == "kling-4.0" else "") + "🎬 Kling 4.0",
                    callback_data="set:vmodel:kling-4.0",
                ),
                InlineKeyboardButton(
                    text=("● " if cur_v == "seedance-2.6-flash" else "") + "🎬 Seedance 2.6 Flash",
                    callback_data="set:vmodel:seedance-2.6-flash",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=("● " if cur_i == "gpt-image-2.6-sunburst" else "") + "🖼 GPT Image 2.6",
                    callback_data="set:imodel:gpt-image-2.6-sunburst",
                ),
                InlineKeyboardButton(
                    text=("● " if cur_i == "nano-banana-3" else "") + "🖼 Nano Banana 3",
                    callback_data="set:imodel:nano-banana-3",
                ),
            ],
        ]
    )
