"""P0 Tests #2, #3, #4: Crash recovery, byte-identical idempotent retries, and reserve safety on 5xx/unknown."""

from __future__ import annotations

import httpx
import pytest
import respx
from sqlalchemy import select

from media_bot.db.models import GenerationJob, JobStatus, User
from media_bot.providers.orvado import OrvadoProvider
from media_bot.services.jobs import JobWorker
from media_bot.services.media_relay import MediaRelay
from tests.conftest import FAKE_BOT_TOKEN, FAKE_ORVADO_KEY, FakeTelegramBot


@pytest.mark.asyncio
async def test_p0_2_crash_after_orvado_submit_reattaches_without_second_job(
    db_and_services,
) -> None:
    """P0 #2: Crash after Orvado accepted POST /v1/async/videos but before saving task_id reattaches safely."""
    settings, db, ledger, moderation, send_queue = db_and_services
    bot = FakeTelegramBot()

    user = await ledger.get_or_create_user(tg_id=4001, username="dave", lang="en")
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_dave_1",
        credit_micro_usd=5_000_000,
        charge_minor=385,
        charge_currency="XTR",
    )
    job, _ = await ledger.create_job_and_reserve(
        quote_id="q-crash-after-submit",
        user_id=user.id,
        chat_id=4001,
        modality="video",
        operation="t2v",
        model_id="kling-4.0",
        prompt="Neon cyberpunk alley in the rain",
        params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
        user_price_micro=802_500,
        markup_bps=15000,
        pricing_snapshot_json="{}",
    )

    # Simulate an idempotent Orvado server that tracks Idempotency-Key -> task_id and rejects body changes.
    upstream_tasks: dict[str, tuple[bytes, str]] = {}
    submit_attempts = 0

    def _handle_submit(request: httpx.Request) -> httpx.Response:
        nonlocal submit_attempts
        submit_attempts += 1
        idem_key = request.headers["Idempotency-Key"]
        raw_body = request.content

        if idem_key in upstream_tasks:
            saved_body, task_id = upstream_tasks[idem_key]
            assert raw_body == saved_body, "Idempotency retry sent different body!"
            return httpx.Response(
                202,
                json={
                    "id": task_id,
                    "status": "running",
                    "billing_status": "held",
                    "held_cost_usd": 0.535,
                },
            )

        # First call: server creates task at_task_001, then connection drops before client saves task_id!
        upstream_tasks[idem_key] = (raw_body, "at_task_001")
        raise httpx.ReadTimeout("Simulated process crash / socket reset after upstream accepted")

    with respx.mock(base_url="https://orvado.dev/v1") as mock:
        mock.post("/async/videos").mock(side_effect=_handle_submit)
        provider = OrvadoProvider(
            api_key=FAKE_ORVADO_KEY,
            base_url="https://orvado.dev/v1",
            bot_token_guard=FAKE_BOT_TOKEN,
        )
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

        # Attempt 1: transport fails after upstream created task -> job stays submission_unknown, reserve held.
        await worker.process_job(job.id)
        async with db.session() as session:
            after_crash = (
                await session.execute(select(GenerationJob).where(GenerationJob.id == job.id))
            ).scalar_one()
            fresh_user = (
                await session.execute(select(User).where(User.id == user.id))
            ).scalar_one()

        assert after_crash.status == JobStatus.SUBMISSION_UNKNOWN.value
        assert after_crash.provider_task_id is None
        assert after_crash.request_json is not None
        assert fresh_user.reserved_micro_usd == 802_500

        # Restart recovery + Attempt 2: retries with SAME Idempotency-Key & request_json, reattaching to at_task_001!
        await worker.recover_on_startup()
        await worker.process_job(job.id)

        async with db.session() as session:
            after_retry = (
                await session.execute(select(GenerationJob).where(GenerationJob.id == job.id))
            ).scalar_one()

        assert submit_attempts == 2
        assert len(upstream_tasks) == 1  # Strictly 1 task created on Orvado!
        assert after_retry.provider_task_id == "at_task_001"
        assert after_retry.status == JobStatus.RUNNING.value

        await relay.aclose()
        await provider.aclose()


@pytest.mark.asyncio
async def test_p0_3_retry_with_same_idempotency_key_sends_byte_identical_request_json(
    db_and_services,
) -> None:
    """P0 #3: Retries (including I2V with uploaded first_frame) send exact same Idempotency-Key & bytes."""
    settings, db, ledger, moderation, send_queue = db_and_services
    bot = FakeTelegramBot()
    user = await ledger.get_or_create_user(tg_id=4002, username="eve", lang="en")
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_eve_1",
        credit_micro_usd=5_000_000,
        charge_minor=385,
        charge_currency="XTR",
    )
    job, _ = await ledger.create_job_and_reserve(
        quote_id="q-i2v-byte-identical",
        user_id=user.id,
        chat_id=4002,
        modality="video",
        operation="i2v",
        model_id="kling-4.0",
        prompt="Slow camera zoom into the sunset",
        params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
        user_price_micro=802_500,
        markup_bps=15000,
        pricing_snapshot_json="{}",
        input_telegram_file_id="tg_photo_input_42",
    )

    captured_requests: list[tuple[str, bytes]] = []
    upload_calls = 0

    def _handle_upload(_request: httpx.Request) -> httpx.Response:
        nonlocal upload_calls
        upload_calls += 1
        return httpx.Response(
            200,
            json={"url": f"https://cdn.orvado.dev/uploads/signed-{upload_calls}.jpg"},
        )

    def _handle_submit(request: httpx.Request) -> httpx.Response:
        captured_requests.append((request.headers["Idempotency-Key"], request.content))
        if len(captured_requests) < 3:
            return httpx.Response(503, json={"error": {"code": "upstream_busy", "message": "Try again"}})
        return httpx.Response(
            202,
            json={
                "id": "at_i2v_777",
                "status": "queued",
                "billing_status": "held",
                "held_cost_usd": 0.535,
            },
        )

    with respx.mock(base_url="https://orvado.dev/v1") as mock:
        mock.post("/uploads").mock(side_effect=_handle_upload)
        mock.post("/async/videos").mock(side_effect=_handle_submit)

        provider = OrvadoProvider(
            api_key=FAKE_ORVADO_KEY,
            base_url="https://orvado.dev/v1",
            bot_token_guard=FAKE_BOT_TOKEN,
        )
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

        # 3 attempts (503 -> 503 -> 202)
        await worker.process_job(job.id)
        await worker.process_job(job.id)
        await worker.process_job(job.id)

        assert upload_calls == 1  # Never re-uploaded or re-signed on retry!
        assert len(captured_requests) == 3
        keys = {k for k, _ in captured_requests}
        bodies = {b for _, b in captured_requests}
        assert len(keys) == 1
        assert len(bodies) == 1  # Byte-identical request_json across all retries!
        assert b"https://cdn.orvado.dev/uploads/signed-1.jpg" in captured_requests[0][1]

        await relay.aclose()
        await provider.aclose()


@pytest.mark.asyncio
async def test_p0_4_http_5xx_and_unknown_status_do_not_release_reserve(db_and_services) -> None:
    """P0 #4: HTTP 5xx, unknown status, and failed-with-held billing MUST NOT prematurely release reserve."""
    settings, db, ledger, moderation, send_queue = db_and_services
    bot = FakeTelegramBot()
    user = await ledger.get_or_create_user(tg_id=4003, username="frank", lang="en")
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_frank_1",
        credit_micro_usd=5_000_000,
        charge_minor=385,
        charge_currency="XTR",
    )
    job, _ = await ledger.create_job_and_reserve(
        quote_id="q-5xx-unknown-status",
        user_id=user.id,
        chat_id=4003,
        modality="video",
        operation="t2v",
        model_id="seedance-2.6-flash",
        prompt="Drone shot over glacier",
        params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
        user_price_micro=592_500,
        markup_bps=15000,
        pricing_snapshot_json="{}",
    )

    submit_responses = [
        httpx.Response(502, json={"error": {"code": "bad_gateway", "message": "502"}}),
        httpx.Response(
            202,
            json={"id": "at_5xx_test", "status": "queued", "billing_status": "held", "held_cost_usd": 0.395},
        ),
    ]
    poll_responses = [
        httpx.Response(500, json={"error": {"code": "internal", "message": "500"}}),
        httpx.Response(200, json={"id": "at_5xx_test", "status": "mysterious_new_state", "billing_status": "held"}),
        # Upstream says failed, but billing_status is STILL 'held' (refund not confirmed yet)!
        httpx.Response(200, json={"id": "at_5xx_test", "status": "failed", "billing_status": "held"}),
        # Finally authoritative refund arrives!
        httpx.Response(
            200,
            json={
                "id": "at_5xx_test",
                "status": "failed",
                "billing_status": "refunded",
                "error": {"code": "provider_error", "message": "Render aborted"},
            },
        ),
    ]

    with respx.mock(base_url="https://orvado.dev/v1") as mock:
        mock.post("/async/videos").mock(side_effect=submit_responses)
        mock.get("/async/videos/at_5xx_test").mock(side_effect=poll_responses)

        provider = OrvadoProvider(
            api_key=FAKE_ORVADO_KEY,
            base_url="https://orvado.dev/v1",
            bot_token_guard=FAKE_BOT_TOKEN,
        )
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

        async def _reserved() -> int:
            async with db.session() as session:
                u = (await session.execute(select(User).where(User.id == user.id))).scalar_one()
                return u.reserved_micro_usd

        # 1. Submit HTTP 502 -> reserve MUST stay held!
        await worker.process_job(job.id)
        assert await _reserved() == 592_500

        # 2. Submit retry succeeds (202)
        await worker.process_job(job.id)
        assert await _reserved() == 592_500

        # 3. Poll HTTP 500 -> reserve MUST stay held!
        await worker.process_job(job.id)
        assert await _reserved() == 592_500

        # 4. Poll unknown status -> reserve MUST stay held!
        await worker.process_job(job.id)
        assert await _reserved() == 592_500

        # 5. Poll failed + billing_status="held" -> reserve MUST stay held!
        await worker.process_job(job.id)
        assert await _reserved() == 592_500

        # 6. Poll failed + billing_status="refunded" -> NOW reserve is released!
        await worker.process_job(job.id)
        assert await _reserved() == 0

        audit = await ledger.verify_user_ledger_invariant(user.id)
        assert audit.is_consistent
        assert audit.user_balance_micro == 5_000_000

        await relay.aclose()
        await provider.aclose()


@pytest.mark.asyncio
async def test_image_timeout_marks_submission_unknown_without_auto_retry(db_and_services) -> None:
    """Verify image timeout does NOT auto-retry and does NOT release reserve blindly."""
    settings, db, ledger, moderation, send_queue = db_and_services
    bot = FakeTelegramBot()
    user = await ledger.get_or_create_user(tg_id=4004, username="grace", lang="en")
    await ledger.credit_payment(
        user_id=user.id,
        provider="stars",
        provider_order_id="chg_grace_1",
        credit_micro_usd=1_000_000,
        charge_minor=77,
        charge_currency="XTR",
    )
    job, _ = await ledger.create_job_and_reserve(
        quote_id="q-img-timeout",
        user_id=user.id,
        chat_id=4004,
        modality="image",
        operation="t2i",
        model_id="gpt-image-2.6-sunburst",
        prompt="Editorial portrait in soft daylight",
        params={"size": "1024x1024", "quality": "auto", "n": 1},
        user_price_micro=30_000,
        markup_bps=15000,
        pricing_snapshot_json="{}",
    )

    image_calls = 0

    def _timeout(_request: httpx.Request) -> httpx.Response:
        nonlocal image_calls
        image_calls += 1
        raise httpx.ReadTimeout("600s client timeout")

    with respx.mock(base_url="https://orvado.dev/v1") as mock:
        mock.post("/images/generations").mock(side_effect=_timeout)
        provider = OrvadoProvider(
            api_key=FAKE_ORVADO_KEY,
            base_url="https://orvado.dev/v1",
            bot_token_guard=FAKE_BOT_TOKEN,
        )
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
        # Subsequent ticks MUST NOT re-dispatch the image job!
        dispatched = await worker.tick()
        assert dispatched == 0
        assert image_calls == 1

        async with db.session() as session:
            j = (await session.execute(select(GenerationJob).where(GenerationJob.id == job.id))).scalar_one()
            u = (await session.execute(select(User).where(User.id == user.id))).scalar_one()

        assert j.status == JobStatus.SUBMISSION_UNKNOWN.value
        assert u.reserved_micro_usd == 30_000  # Held for reconciliation!

        await relay.aclose()
        await provider.aclose()
