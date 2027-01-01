"""P0 Tests #7 & #9: >20MB/>50MB limits, 429 RetryAfter resilience, and zero BOT_TOKEN leaks."""

from __future__ import annotations

import httpx
import pytest
import respx
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendVideo
from sqlalchemy import select

from media_bot.db.models import DeliveryStatus, GenerationJob
from media_bot.logging import SecretScrubber
from media_bot.providers.base import UnsafeUrlError
from media_bot.providers.orvado import OrvadoProvider
from media_bot.services.jobs import JobWorker
from media_bot.services.media_relay import (
    TELEGRAM_MAX_DOWNLOAD_BYTES,
    TELEGRAM_MAX_FILE_UPLOAD_BYTES,
    FileTooLargeForDownloadError,
    I2VUnavailableError,
    MediaRelay,
)
from tests.conftest import FAKE_BOT_TOKEN, FAKE_ORVADO_KEY, FakeTelegramBot


@pytest.mark.asyncio
async def test_p0_7_large_files_and_retry_after_do_not_lose_results(db_and_services) -> None:
    """P0 #7: >20 MB input, >50 MB output, and Telegram 429 RetryAfter never lose results."""
    settings, db, ledger, moderation, send_queue = db_and_services

    provider = OrvadoProvider(
        api_key=FAKE_ORVADO_KEY,
        base_url="https://orvado.dev/v1",
        bot_token_guard=FAKE_BOT_TOKEN,
    )
    relay = MediaRelay(provider=provider, settings=settings, send_queue=send_queue)

    # Part A: >20 MB user upload is rejected cleanly before download.
    oversized_bot = FakeTelegramBot(download_size=TELEGRAM_MAX_DOWNLOAD_BYTES + 1024)
    with pytest.raises(FileTooLargeForDownloadError):
        await relay.download_telegram_image(oversized_bot, "huge_input_file_id")

    # Part B: >50 MB generated video falls back to clean download button + 24h link expiry warning!
    bot = FakeTelegramBot()
    large_video_url = "https://cdn.orvado.dev/results/huge-60mb-video.mp4"
    with respx.mock as mock:
        mock.get(large_video_url).mock(
            return_value=httpx.Response(
                200,
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Length": str(TELEGRAM_MAX_FILE_UPLOAD_BYTES + 10_000_000),
                },
                content=b"",
            )
        )
        outcome_large = await relay.deliver_from_url(
            bot=bot,
            chat_id=7001,
            modality="video",
            result_url=large_video_url,
            caption="✨ kling-4.0",
            link_button_text="⬇️ Download Full File",
            link_expiry_notice="Link expires in 24 hours.",
        )

    assert outcome_large.delivery_status == DeliveryStatus.LINK_SENT
    assert len(bot.sent_messages) == 1
    assert "24 hours" in bot.sent_messages[0]["text"]
    kb = bot.sent_messages[0]["reply_markup"]
    assert kb.inline_keyboard[0][0].url == large_video_url

    # Part C: Normal video (<50 MB) encountering Telegram 429 RetryAfter retries and delivers cleanly!
    bot_429 = FakeTelegramBot()
    bot_429.send_video_side_effects = [
        TelegramRetryAfter(
            method=SendVideo(chat_id=7002, video="x"),
            message="Too Many Requests: retry after 2",
            retry_after=2,
        ),
        None,
    ]
    normal_video_url = "https://cdn.orvado.dev/results/normal-video.mp4"
    with respx.mock as mock:
        mock.get(normal_video_url).mock(
            return_value=httpx.Response(
                200,
                headers={"Content-Type": "video/mp4"},
                content=b"\x00\x00\x00\x18ftypmp42" + b"0" * 4096,
            )
        )
        outcome_ok = await relay.deliver_from_url(
            bot=bot_429,
            chat_id=7002,
            modality="video",
            result_url=normal_video_url,
            caption="✨ kling-4.0",
            link_button_text="⬇️ Download Full File",
            link_expiry_notice="Link expires in 24 hours.",
        )

    assert outcome_ok.delivery_status == DeliveryStatus.DELIVERED
    assert outcome_ok.telegram_file_id is not None
    assert len(bot_429.sent_videos) == 1
    assert send_queue.retry_events == 1

    # Part D: Separation of billing settlement and delivery survives restart without double-charging!
    user = await ledger.get_or_create_user(tg_id=7003, username="kate", lang="en")
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_kate_1",
        credit_micro_usd=2_000_000,
        charge_minor=154,
        charge_currency="XTR",
    )
    job, _ = await ledger.create_job_and_reserve(
        quote_id="q-restart-before-delivery",
        user_id=user.id,
        chat_id=7003,
        modality="video",
        operation="t2v",
        model_id="kling-4.0",
        prompt="Sunset surf",
        params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
        user_price_micro=800_000,
        markup_bps=15000,
        pricing_snapshot_json="{}",
    )
    # Billing settles first; imagine crash happens before Telegram delivery!
    await ledger.settle_job(job.id, result_url=normal_video_url, result_mime_type="video/mp4")

    bot_restart = FakeTelegramBot()
    worker = JobWorker(
        db=db,
        settings=settings,
        provider=provider,
        ledger=ledger,
        moderation=moderation,
        media_relay=relay,
        send_queue=send_queue,
        bot=bot_restart,
    )
    recovered = await worker.recover_on_startup()
    assert recovered["deliveries_pending"] == 1

    with respx.mock as mock:
        mock.get(normal_video_url).mock(
            return_value=httpx.Response(
                200,
                headers={"Content-Type": "video/mp4"},
                content=b"\x00\x00\x00\x18ftypmp42" + b"1" * 2048,
            )
        )
        assert await worker.deliver_completed_job(job.id) is True
        # Second delivery call MUST be a no-op (never double-send!).
        assert await worker.deliver_completed_job(job.id) is False

    assert len(bot_restart.sent_videos) == 1
    async with db.session() as session:
        delivered_job = (
            await session.execute(select(GenerationJob).where(GenerationJob.id == job.id))
        ).scalar_one()
    assert delivered_job.delivery_status == DeliveryStatus.DELIVERED.value
    assert delivered_job.telegram_file_id is not None

    audit = await ledger.verify_user_ledger_invariant(user.id)
    assert audit.is_consistent
    assert audit.user_balance_micro == 1_200_000

    await relay.aclose()
    await provider.aclose()


@pytest.mark.asyncio
async def test_p0_9_bot_token_never_leaks_in_requests_or_logs(db_and_services) -> None:
    """P0 #9: BOT_TOKEN never appears in outgoing Orvado requests, I2V fallback errors, or structlog output."""
    settings, db, ledger, moderation, send_queue = db_and_services
    bot = FakeTelegramBot()

    # 1. Structlog SecretScrubber scrubs BOT_TOKEN, ORVADO_API_KEY, and Telegram file URLs.
    scrubber = SecretScrubber(secrets=[FAKE_BOT_TOKEN, FAKE_ORVADO_KEY])
    dirty_event = {
        "event": "upstream_debug",
        "url": f"https://api.telegram.org/file/bot{FAKE_BOT_TOKEN}/photos/file_1.jpg",
        "auth": f"Bearer {FAKE_ORVADO_KEY}",
        "nested": {"raw": f"token={FAKE_BOT_TOKEN} key={FAKE_ORVADO_KEY}"},
    }
    cleaned = scrubber(None, "info", dirty_event)
    serialized = str(cleaned)
    assert FAKE_BOT_TOKEN not in serialized
    assert FAKE_ORVADO_KEY not in serialized
    assert "[REDACTED]" in serialized

    # 2. Direct attempt to pass api.telegram.org/file/bot<TOKEN> to OrvadoProvider is blocked pre-network!
    provider = OrvadoProvider(
        api_key=FAKE_ORVADO_KEY,
        base_url="https://orvado.dev/v1",
        bot_token_guard=FAKE_BOT_TOKEN,
    )
    leaked_payload = (
        f'{{"model":"kling-4.0","prompt":"hi","content":[{{"type":"image_url",'
        f'"image_url":{{"url":"https://api.telegram.org/file/bot{FAKE_BOT_TOKEN}/photos/1.jpg"}},"role":"first_frame"}}]}}'
    )
    with pytest.raises(UnsafeUrlError):
        await provider.submit_video_raw("tg-unsafe-1", leaked_payload)

    # 3. Full I2V flow uploads via POST /v1/uploads and NEVER sends BOT_TOKEN in any outgoing request.
    outgoing_bodies: list[bytes] = []
    outgoing_headers: list[dict[str, str]] = []

    def _capture_upload(request: httpx.Request) -> httpx.Response:
        outgoing_bodies.append(request.content)
        outgoing_headers.append(dict(request.headers))
        return httpx.Response(200, json={"url": "https://cdn.orvado.dev/uploads/clean-frame.jpg"})

    def _capture_submit(request: httpx.Request) -> httpx.Response:
        outgoing_bodies.append(request.content)
        outgoing_headers.append(dict(request.headers))
        return httpx.Response(
            202,
            json={"id": "at_clean_i2v", "status": "queued", "billing_status": "held", "held_cost_usd": 0.535},
        )

    user = await ledger.get_or_create_user(tg_id=9001, username="leo", lang="en")
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_leo_1",
        credit_micro_usd=5_000_000,
        charge_minor=385,
        charge_currency="XTR",
    )
    job, _ = await ledger.create_job_and_reserve(
        quote_id="q-clean-i2v",
        user_id=user.id,
        chat_id=9001,
        modality="video",
        operation="i2v",
        model_id="kling-4.0",
        prompt="Gentle breeze moves the trees",
        params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
        user_price_micro=802_500,
        markup_bps=15000,
        pricing_snapshot_json="{}",
        input_telegram_file_id="photo_file_99",
    )

    with respx.mock(base_url="https://orvado.dev/v1") as mock:
        mock.post("/uploads").mock(side_effect=_capture_upload)
        mock.post("/async/videos").mock(side_effect=_capture_submit)

        relay = MediaRelay(provider=provider, settings=settings, send_queue=send_queue)
        worker = JobWorker(
            db=db,
            settings=settings,
            provider=provider,
            ledger=ledger,
            moderation=moderation,
            media_relay=relay,
            send_queue=send_queue,
            bot=bot,
        )
        await worker.process_job(job.id)

        assert len(outgoing_bodies) == 2
        for body in outgoing_bodies:
            assert FAKE_BOT_TOKEN.encode() not in body
            assert b"api.telegram.org" not in body
        for hdrs in outgoing_headers:
            assert FAKE_BOT_TOKEN not in str(hdrs)
            assert hdrs.get("user-agent", "").startswith("telegram-ai-media-bot/")

        # 4. If POST /v1/uploads returns 404/501 and no S3/PUBLIC_BASE_URL is set, fail cleanly without leaking!
        mock.post("/uploads").mock(return_value=httpx.Response(404, json={"error": "not found"}))
        with pytest.raises(I2VUnavailableError):
            await relay.prepare_i2v_image_url(bot, "photo_file_100")
        assert relay.i2v_supported is False

        await relay.aclose()
        await provider.aclose()
