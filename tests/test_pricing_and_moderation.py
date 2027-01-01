"""Additional unit tests for pricing freshness guard, Stars math, v1.0 scope, and moderation auto-pause."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from media_bot.config import BotMode
from media_bot.providers.orvado import OrvadoProvider
from media_bot.services.ledger import UserRestrictedError
from media_bot.services.pricing import (
    FLAGSHIP_MODELS,
    PricingService,
    StalePricingError,
    UnsupportedModelError,
)
from tests.conftest import FAKE_BOT_TOKEN, FAKE_ORVADO_KEY, sample_pricing_catalog


@pytest.mark.asyncio
async def test_pricing_freshness_guard_pauses_commercial_and_alerts_admin(make_settings) -> None:
    """Commercial mode MUST pause launches and alert admin when cached pricing exceeds PRICING_MAX_AGE_SECONDS."""
    settings = make_settings(bot_mode=BotMode.COMMERCIAL, pricing_max_age_seconds=3600)
    provider = OrvadoProvider(api_key=FAKE_ORVADO_KEY, bot_token_guard=FAKE_BOT_TOKEN)
    alerts: list[str] = []

    async def _on_alert(msg: str) -> None:
        alerts.append(msg)

    now = datetime.now(UTC)
    pricing = PricingService(provider, settings, on_stale_alert=_on_alert, clock=lambda: now)

    # Fresh catalog works and computes exact Kling 4.0 5s 720p @ 1.5x -> $0.8025 -> 62 Stars @ $0.013!
    pricing.set_catalog_for_test(sample_pricing_catalog(fetched_at=now - timedelta(minutes=10)))
    quote = await pricing.quote("kling-4.0", "t2v", {"duration": 5, "resolution": "720p"})
    assert quote.provider_estimated_micro == 535_000
    assert quote.user_price_micro == 802_500
    assert quote.user_price_stars == 62  # ceil(0.8025 / 0.013) == 62 Stars!

    # Stale catalog (> 3600s) MUST raise StalePricingError and fire admin alert once!
    pricing.set_catalog_for_test(sample_pricing_catalog(fetched_at=now - timedelta(hours=7)))
    with pytest.raises(StalePricingError):
        await pricing.quote("kling-4.0", "t2v", {"duration": 5, "resolution": "720p"})
    assert len(alerts) == 1

    await provider.aclose()


@pytest.mark.asyncio
async def test_strict_v1_catalog_and_duration_cap(make_settings) -> None:
    """Verify v1.0 ships strictly 4 flagship models and caps video duration at 10s."""
    assert set(FLAGSHIP_MODELS.keys()) == {
        "kling-4.0",
        "seedance-2.6-flash",
        "gpt-image-2.6-sunburst",
        "nano-banana-3",
    }
    settings = make_settings(bot_mode=BotMode.PERSONAL)
    provider = OrvadoProvider(api_key=FAKE_ORVADO_KEY, bot_token_guard=FAKE_BOT_TOKEN)
    pricing = PricingService(provider, settings)
    pricing.set_catalog_for_test(sample_pricing_catalog())

    # Reject unknown / deferred v1.1 models (e.g. magi-2, runway-gen-4.5)
    with pytest.raises(UnsupportedModelError):
        await pricing.quote("magi-2", "t2v", {"duration": 5, "resolution": "1080p"})

    # Reject video duration > 10s
    with pytest.raises(UnsupportedModelError):
        await pricing.quote("kling-4.0", "t2v", {"duration": 15, "resolution": "720p"})

    # Reject 4K images in v1.0
    with pytest.raises(UnsupportedModelError):
        await pricing.quote("nano-banana-3", "t2i", {"size": "4096x4096"})

    await provider.aclose()


def test_stars_margin_calculation_detects_loss_making_rate(make_settings) -> None:
    """Verify effective_margin_pct flags misconfigured STARS_USD_RATE=0.020 at 1.5x markup."""
    safe_cfg = make_settings(markup_bps=15000, stars_usd_rate=0.013)
    assert safe_cfg.effective_margin_pct() > 30.0  # ~33.3% gross margin

    bad_cfg = make_settings(markup_bps=15000, stars_usd_rate=0.020)
    assert bad_cfg.effective_margin_pct() < 0.0  # Losing money!


@pytest.mark.asyncio
async def test_moderation_auto_pauses_after_consecutive_refusals(db_and_services) -> None:
    """Verify consecutive upstream refusals auto-pause the user and block new reservations."""
    settings, _, ledger, moderation, _ = db_and_services
    user = await ledger.get_or_create_user(tg_id=8001, username="mallory", lang="en")
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_mallory_1",
        credit_micro_usd=5_000_000,
        charge_minor=385,
        charge_currency="XTR",
    )

    assert moderation.check_prompt("please undress her in this photo") == "prohibited_content"

    # 3 consecutive upstream refusals trigger auto-pause.
    assert await moderation.record_refusal(user.id) is False
    assert await moderation.record_refusal(user.id) is False
    assert await moderation.record_refusal(user.id) is True

    with pytest.raises(UserRestrictedError):
        await ledger.create_job_and_reserve(
            quote_id="q-paused-user",
            user_id=user.id,
            chat_id=8001,
            modality="image",
            operation="t2i",
            model_id="gpt-image-2.6-sunburst",
            prompt="Normal landscape",
            params={"size": "1024x1024", "quality": "auto", "n": 1},
            user_price_micro=30_000,
            markup_bps=15000,
            pricing_snapshot_json="{}",
        )
