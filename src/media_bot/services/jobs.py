"""Durable background job orchestration for async video and image generations."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import select, update

from media_bot.config import Settings
from media_bot.db.models import (
    ACTIVE_JOB_STATUSES,
    DeliveryStatus,
    GenerationJob,
    JobStatus,
    User,
    utcnow,
)
from media_bot.db.session import Database
from media_bot.providers.base import MediaProvider, ProviderError
from media_bot.services.ledger import LedgerService
from media_bot.services.media_relay import (
    FileTooLargeForDownloadError,
    I2VUnavailableError,
    MediaRelay,
    MediaRelayError,
)
from media_bot.services.moderation import ModerationService
from media_bot.services.send_queue import TelegramSendQueue

logger = structlog.get_logger(__name__)

# Exponential poll backoff schedule (seconds): 5s -> 10s -> 20s -> 30s -> 60s
_POLL_BACKOFF_SECONDS = (5, 10, 15, 20, 30, 60)
_LONG_WAIT_NOTICE_AGE = timedelta(minutes=30)
_RECONCILIATION_MAX_AGE = timedelta(hours=24)


def _backoff_delay(attempts: int) -> timedelta:
    idx = min(max(attempts, 0), len(_POLL_BACKOFF_SECONDS) - 1)
    return timedelta(seconds=_POLL_BACKOFF_SECONDS[idx])


def _ensure_aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


class JobWorker:
    """Processes queued video & image jobs outside Telegram handlers with crash recovery."""

    def __init__(
        self,
        *,
        db: Database,
        settings: Settings,
        provider: MediaProvider,
        ledger: LedgerService,
        moderation: ModerationService,
        media_relay: MediaRelay,
        send_queue: TelegramSendQueue,
        bot: Any,
        translator: Callable[[str, str], str] | None = None,
        on_admin_alert: Callable[[str], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._provider = provider
        self._ledger = ledger
        self._moderation = moderation
        self._media_relay = media_relay
        self._send_queue = send_queue
        self._bot = bot
        self._t = translator or (lambda _lang, key: key)
        self._on_admin_alert = on_admin_alert
        self._clock = clock or utcnow
        self._in_flight: set[str] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._stop_event = asyncio.Event()

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def recover_on_startup(self) -> dict[str, int]:
        """Recover interrupted jobs safely after a process restart without double-billing."""
        now = self._clock()
        recovered = {"image_marked_unknown": 0, "video_rescheduled": 0, "deliveries_pending": 0}
        async with self._db.write_tx() as session:
            # 1. Image jobs that were mid-flight ('running') MUST NOT be auto-retried (not idempotent).
            running_images = (
                await session.execute(
                    select(GenerationJob).where(
                        GenerationJob.modality == "image",
                        GenerationJob.status == JobStatus.RUNNING.value,
                    )
                )
            ).scalars().all()
            for img_job in running_images:
                img_job.status = JobStatus.SUBMISSION_UNKNOWN.value
                img_job.error_code = "worker_restarted_mid_flight"
                img_job.error_message = (
                    "Process restarted during image generation; held for manual reconciliation "
                    "to prevent double charge."
                )
                img_job.next_poll_at = None
                img_job.updated_at = now
                recovered["image_marked_unknown"] += 1

            # 2. Video jobs with active statuses get scheduled immediately for reattach/polling.
            active_videos = (
                await session.execute(
                    select(GenerationJob).where(
                        GenerationJob.modality == "video",
                        GenerationJob.status.in_(ACTIVE_JOB_STATUSES),
                    )
                )
            ).scalars().all()
            for vid_job in active_videos:
                vid_job.next_poll_at = now
                vid_job.updated_at = now
                recovered["video_rescheduled"] += 1

            # 3. Completed jobs whose media delivery did not finish before crash.
            undelivered = (
                await session.execute(
                    select(GenerationJob).where(
                        GenerationJob.status == JobStatus.COMPLETED.value,
                        GenerationJob.delivery_status == DeliveryStatus.PENDING.value,
                        GenerationJob.result_url.is_not(None),
                    )
                )
            ).scalars().all()
            recovered["deliveries_pending"] = len(undelivered)

        if recovered["image_marked_unknown"] > 0 and self._on_admin_alert:
            await self._on_admin_alert(
                f"Startup recovery flagged {recovered['image_marked_unknown']} mid-flight image "
                "job(s) as submission_unknown for reconciliation (not auto-retried)."
            )
        logger.info("job_worker_startup_recovery", **recovered)
        return recovered

    async def run_loop(self) -> None:
        """Main background polling loop until stop() is called."""
        await self.recover_on_startup()
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except Exception as exc:
                logger.exception("job_worker_tick_error", error=str(exc))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._settings.worker_poll_tick_seconds,
                )

    async def stop(self) -> None:
        """Gracefully stop the worker loop and wait for in-flight background tasks."""
        self._stop_event.set()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)

    async def tick(self) -> int:
        """Pick up due queued/active jobs and pending deliveries and dispatch them."""
        now = self._clock()
        dispatched = 0
        async with self._db.session() as session:
            # Due active jobs
            active_jobs = (
                await session.execute(
                    select(GenerationJob)
                    .where(
                        GenerationJob.status.in_(ACTIVE_JOB_STATUSES),
                        (GenerationJob.next_poll_at.is_(None))
                        | (GenerationJob.next_poll_at <= now),
                    )
                    .order_by(GenerationJob.created_at.asc())
                    .limit(20)
                )
            ).scalars().all()

            # Completed jobs with pending delivery (crash-safe delivery separation)
            pending_deliveries = (
                await session.execute(
                    select(GenerationJob)
                    .where(
                        GenerationJob.status == JobStatus.COMPLETED.value,
                        GenerationJob.delivery_status == DeliveryStatus.PENDING.value,
                        GenerationJob.result_url.is_not(None),
                    )
                    .limit(10)
                )
            ).scalars().all()

        for job in active_jobs:
            if job.id in self._in_flight:
                continue
            # Never auto-retry image jobs in submission_unknown (reconciliation only).
            if job.modality == "image" and job.status == JobStatus.SUBMISSION_UNKNOWN.value:
                continue
            self._in_flight.add(job.id)
            dispatched += 1
            self._spawn(self._run_job_guarded(job.id))

        for job in pending_deliveries:
            if job.id in self._in_flight:
                continue
            self._in_flight.add(job.id)
            dispatched += 1
            self._spawn(self._deliver_guarded(job.id))

        return dispatched

    async def _run_job_guarded(self, job_id: str) -> None:
        try:
            await self.process_job(job_id)
        except Exception as exc:
            logger.exception("job_processing_unhandled_error", job_id=job_id, error=str(exc))
        finally:
            self._in_flight.discard(job_id)

    async def _deliver_guarded(self, job_id: str) -> None:
        try:
            await self.deliver_completed_job(job_id)
        except Exception as exc:
            logger.exception("job_delivery_unhandled_error", job_id=job_id, error=str(exc))
        finally:
            self._in_flight.discard(job_id)

    async def process_job(self, job_id: str) -> None:
        """Process a single step of a video or image job."""
        async with self._db.session() as session:
            job = (
                await session.execute(select(GenerationJob).where(GenerationJob.id == job_id))
            ).scalar_one_or_none()
            if job is None:
                return
            user = (await session.execute(select(User).where(User.id == job.user_id))).scalar_one()

        if job.modality == "video":
            if job.provider_task_id is None:
                await self._submit_video_job(job, user.lang)
            else:
                await self._poll_video_job(job, user.lang)
        else:
            await self._execute_image_job(job, user.lang)

    def _build_video_request_json(self, job: GenerationJob, first_frame_url: str | None) -> str:
        params = json.loads(job.params_json or "{}")
        body: dict[str, Any] = {
            "model": job.model_id,
            "prompt": job.prompt,
            "duration": int(params.get("duration", 5)),
            "resolution": str(params.get("resolution", "720p")),
            "aspect_ratio": str(params.get("aspect_ratio", "16:9")),
        }
        if first_frame_url:
            body["content"] = [
                {
                    "type": "image_url",
                    "image_url": {"url": first_frame_url},
                    "role": "first_frame",
                }
            ]
        # Canonical deterministic serialization so retries send byte-identical JSON.
        return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    async def _submit_video_job(self, job: GenerationJob, lang: str) -> None:
        now = self._clock()
        age = now - _ensure_aware(job.created_at)
        if age >= _RECONCILIATION_MAX_AGE:
            await self._mark_reconciliation_required(
                job,
                lang,
                reason="Video submission unresolved after 24 hours; manual reconciliation required.",
            )
            return

        request_json = job.request_json

        # Step 1: Prepare immutable request_json BEFORE any submission attempt!
        if request_json is None:
            first_frame_url = job.uploaded_input_url
            if job.operation == "i2v" and first_frame_url is None:
                if not job.input_telegram_file_id:
                    await self._fail_and_release(
                        job,
                        lang,
                        error_code="missing_input_image",
                        error_message="Missing input image for I2V.",
                    )
                    return
                try:
                    first_frame_url = await self._media_relay.prepare_i2v_image_url(
                        self._bot, job.input_telegram_file_id
                    )
                except (I2VUnavailableError, FileTooLargeForDownloadError, MediaRelayError) as exc:
                    await self._fail_and_release(
                        job,
                        lang,
                        error_code="upload_failed",
                        error_message=str(exc),
                    )
                    return
                except ProviderError as exc:
                    if exc.definitely_rejected:
                        await self._fail_and_release(
                            job, lang, error_code=exc.error_code or "upload_rejected", error_message=exc.message
                        )
                        return
                    await self._schedule_submission_retry(job, error_message=exc.message)
                    return

            request_json = self._build_video_request_json(job, first_frame_url)
            # Persist immutable request_json + mark submission_unknown BEFORE touching network!
            async with self._db.write_tx() as session:
                await session.execute(
                    update(GenerationJob)
                    .where(GenerationJob.id == job.id, GenerationJob.request_json.is_(None))
                    .values(
                        uploaded_input_url=first_frame_url,
                        request_json=request_json,
                        status=JobStatus.SUBMISSION_UNKNOWN.value,
                        updated_at=now,
                    )
                )
        else:
            # Ensure status is submission_unknown while retrying with the exact saved request_json.
            async with self._db.write_tx() as session:
                await session.execute(
                    update(GenerationJob)
                    .where(GenerationJob.id == job.id, GenerationJob.provider_task_id.is_(None))
                    .values(status=JobStatus.SUBMISSION_UNKNOWN.value, updated_at=now)
                )

        # Step 2: Network submission (OUTSIDE DB transaction!) with exact Idempotency-Key & request_json.
        try:
            submit_res = await self._provider.submit_video_raw(job.idempotency_key, request_json)
        except ProviderError as exc:
            if exc.definitely_rejected:
                if exc.is_moderation_refusal:
                    await self._moderation.record_refusal(job.user_id)
                await self._fail_and_release(
                    job,
                    lang,
                    error_code=exc.error_code or f"http_{exc.status_code}",
                    error_message=exc.message,
                )
                return

            # HTTP 5xx, timeout, network error, or 409: DO NOT release reserve!
            logger.warning(
                "video_submit_unknown_keeping_reserve",
                job_id=job.id,
                status_code=exc.status_code,
                error_code=exc.error_code,
                error=exc.message,
            )
            await self._schedule_submission_retry(
                job,
                error_code=exc.error_code or "submission_unknown",
                error_message=exc.message,
            )
            return

        # Step 3: Save provider_task_id and initial billing info.
        if submit_res.status == "completed" and submit_res.result_url:
            settled = await self._ledger.settle_job(
                job.id,
                billing_status=submit_res.billing_status or "settled",
                provider_held_micro=submit_res.held_cost_micro,
                provider_final_micro=submit_res.final_cost_micro or submit_res.cost_micro,
                result_url=submit_res.result_url,
                result_mime_type="video/mp4",
            )
            async with self._db.write_tx() as session:
                await session.execute(
                    update(GenerationJob)
                    .where(GenerationJob.id == job.id)
                    .values(provider_task_id=submit_res.task_id, updated_at=self._clock())
                )
            if settled:
                await self.deliver_completed_job(job.id)
            return

        next_poll = self._clock() + timedelta(seconds=5)
        async with self._db.write_tx() as session:
            await session.execute(
                update(GenerationJob)
                .where(GenerationJob.id == job.id)
                .values(
                    provider_task_id=submit_res.task_id,
                    status=(
                        submit_res.status
                        if submit_res.status in ("queued", "running")
                        else JobStatus.RUNNING.value
                    ),
                    billing_status=submit_res.billing_status or "held",
                    provider_held_micro=submit_res.held_cost_micro,
                    next_poll_at=next_poll,
                    updated_at=self._clock(),
                )
            )
        await self._update_status_message(
            job,
            self._t(lang, "status_rendering").format(model=job.model_id),
        )

    async def _poll_video_job(self, job: GenerationJob, lang: str) -> None:
        assert job.provider_task_id is not None
        now = self._clock()
        age = now - _ensure_aware(job.created_at)

        if age >= _RECONCILIATION_MAX_AGE:
            await self._mark_reconciliation_required(
                job,
                lang,
                reason="Video job exceeded 24h without terminal settlement; held for reconciliation.",
            )
            return

        try:
            poll = await self._provider.poll_video(job.provider_task_id)
        except ProviderError as exc:
            # Transient poll error (5xx/timeout): keep polling, never release reserve!
            logger.warning(
                "video_poll_transient_error",
                job_id=job.id,
                task_id=job.provider_task_id,
                status_code=exc.status_code,
                error=exc.message,
            )
            await self._schedule_poll_retry(job, status_override=None, error_message=exc.message)
            return

        if poll.status == "completed":
            settled = await self._ledger.settle_job(
                job.id,
                billing_status=poll.billing_status or "settled",
                provider_held_micro=poll.held_cost_micro,
                provider_final_micro=poll.final_cost_micro or poll.cost_micro,
                result_url=poll.result_url,
                result_mime_type="video/mp4",
            )
            if settled:
                await self.deliver_completed_job(job.id)
            return

        if poll.status in ("failed", "cancelled"):
            if poll.is_moderation_refusal:
                await self._moderation.record_refusal(job.user_id)

            # P0: Release user reserve ONLY when billing_status == "refunded"!
            if (poll.billing_status or "").lower() == "refunded":
                target_status = (
                    JobStatus.CANCELLED if poll.status == "cancelled" else JobStatus.FAILED
                )
                await self._fail_and_release(
                    job,
                    lang,
                    final_status=target_status,
                    billing_status="refunded",
                    error_code=poll.error_code or poll.status,
                    error_message=poll.error_message or "Upstream generation failed.",
                    provider_held_micro=poll.held_cost_micro,
                    provider_final_micro=poll.final_cost_micro,
                )
                return

            # Upstream says failed/cancelled but billing_status is still "held" (not refunded yet):
            # Keep polling until authoritative refund confirmation or 24h reconciliation!
            logger.info(
                "video_failed_awaiting_refund_confirmation",
                job_id=job.id,
                task_id=job.provider_task_id,
                upstream_status=poll.status,
                billing_status=poll.billing_status,
            )
            await self._schedule_poll_retry(
                job,
                status_override=JobStatus.RUNNING.value,
                billing_status=poll.billing_status,
                error_code=poll.error_code,
                error_message=poll.error_message,
            )
            return

        # Queued, running, or unknown status: keep polling without releasing reserve!
        if poll.unknown_status:
            logger.warning(
                "video_poll_unknown_status_continuing",
                job_id=job.id,
                task_id=job.provider_task_id,
                upstream_status=poll.status,
            )

        next_status = JobStatus.RUNNING.value if poll.status == "running" else (
            JobStatus.QUEUED.value if poll.status == "queued" else job.status
        )
        await self._schedule_poll_retry(
            job,
            status_override=next_status,
            billing_status=poll.billing_status,
            provider_held_micro=poll.held_cost_micro,
        )

        # At 30 minutes, update user message text ONLY (never refund or cancel).
        if age >= _LONG_WAIT_NOTICE_AGE and not job.notified_30m:
            async with self._db.write_tx() as session:
                await session.execute(
                    update(GenerationJob)
                    .where(GenerationJob.id == job.id)
                    .values(notified_30m=True, updated_at=now)
                )
            await self._update_status_message(
                job,
                self._t(lang, "status_still_rendering_30m").format(model=job.model_id),
            )
        elif poll.status == "running" and job.status != JobStatus.RUNNING.value:
            await self._update_status_message(
                job,
                self._t(lang, "status_rendering").format(model=job.model_id),
            )

    async def _execute_image_job(self, job: GenerationJob, lang: str) -> None:
        """Run image generation/edit in background worker with n=1, 600s timeout, NO auto-retry."""
        now = self._clock()
        params = json.loads(job.params_json or "{}")
        size = str(params.get("size", "1024x1024"))
        quality = str(params.get("quality", "auto"))

        if job.operation == "t2i":
            payload = {
                "model": job.model_id,
                "prompt": job.prompt,
                "size": size,
                "quality": quality,
                "n": 1,
                "response_format": "url",
            }
            request_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        else:
            request_json = json.dumps(
                {
                    "model": job.model_id,
                    "operation": "edit",
                    "prompt": job.prompt,
                    "size": size,
                    "quality": quality,
                    "n": 1,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )

        # Transition queued -> running atomically BEFORE network call (prevents duplicate execution).
        async with self._db.write_tx() as session:
            res = await session.execute(
                update(GenerationJob)
                .where(
                    GenerationJob.id == job.id,
                    GenerationJob.status == JobStatus.QUEUED.value,
                )
                .values(
                    status=JobStatus.RUNNING.value,
                    request_json=request_json,
                    next_poll_at=None,
                    updated_at=now,
                )
            )
            if res.rowcount != 1:
                return

        await self._update_status_message(
            job,
            self._t(lang, "status_generating_image").format(model=job.model_id),
        )

        try:
            if job.operation == "edit":
                if not job.input_telegram_file_id:
                    await self._fail_and_release(
                        job,
                        lang,
                        error_code="missing_input_image",
                        error_message="Missing input image for edit.",
                    )
                    return
                try:
                    image_bytes = await self._media_relay.download_telegram_image(
                        self._bot, job.input_telegram_file_id
                    )
                except (FileTooLargeForDownloadError, MediaRelayError) as exc:
                    await self._fail_and_release(
                        job, lang, error_code="download_failed", error_message=str(exc)
                    )
                    return

                img_res = await self._provider.edit_image(
                    model_id=job.model_id,
                    prompt=job.prompt,
                    image_bytes=image_bytes,
                    filename="input.jpg",
                    content_type="image/jpeg",
                    size=size,
                    quality=quality,
                )
            else:
                img_res = await self._provider.generate_image_raw(request_json)
        except ProviderError as exc:
            if exc.definitely_rejected:
                if exc.is_moderation_refusal:
                    await self._moderation.record_refusal(job.user_id)
                await self._fail_and_release(
                    job,
                    lang,
                    error_code=exc.error_code or f"http_{exc.status_code}",
                    error_message=exc.message,
                )
                return

            # P0: Image API is NOT idempotent. On 5xx/timeout/network error, mark submission_unknown
            # and DO NOT retry automatically or release reserve blindly!
            async with self._db.write_tx() as session:
                await session.execute(
                    update(GenerationJob)
                    .where(GenerationJob.id == job.id)
                    .values(
                        status=JobStatus.SUBMISSION_UNKNOWN.value,
                        error_code=exc.error_code or "image_submission_unknown",
                        error_message=exc.message[:500],
                        next_poll_at=None,
                        updated_at=self._clock(),
                    )
                )
            await self._update_status_message(
                job,
                self._t(lang, "status_reconciliation_notice").format(job_id=job.id[:8]),
            )
            if self._on_admin_alert:
                await self._on_admin_alert(
                    f"Image job {job.id} ended in submission_unknown ({exc.message}). "
                    "Not auto-retried; requires reconciliation."
                )
            return

        # Success! Settle billing first, then deliver result independently.
        settled = await self._ledger.settle_job(
            job.id,
            billing_status="settled",
            provider_final_micro=img_res.provider_cost_micro,
            result_url=img_res.url,
            result_mime_type=img_res.mime_type,
        )
        if not settled:
            return

        if img_res.url:
            await self.deliver_completed_job(job.id)
        elif img_res.b64_json:
            await self._deliver_b64_image(job, lang, img_res.b64_json)

    async def deliver_completed_job(self, job_id: str) -> bool:
        """Deliver media for a settled completed job; safe to call again after restart."""
        async with self._db.session() as session:
            job = (
                await session.execute(select(GenerationJob).where(GenerationJob.id == job_id))
            ).scalar_one_or_none()
            if (
                job is None
                or job.status != JobStatus.COMPLETED.value
                or job.delivery_status != DeliveryStatus.PENDING.value
                or not job.result_url
            ):
                return False
            user = (await session.execute(select(User).where(User.id == job.user_id))).scalar_one()

        caption = self._format_result_caption(job, user.lang)
        outcome = await self._media_relay.deliver_from_url(
            bot=self._bot,
            chat_id=job.chat_id,
            modality=job.modality,
            result_url=job.result_url,
            caption=caption,
            link_button_text=self._t(user.lang, "btn_download_result"),
            link_expiry_notice=self._t(user.lang, "link_expiry_warning"),
        )

        async with self._db.write_tx() as session:
            await session.execute(
                update(GenerationJob)
                .where(
                    GenerationJob.id == job.id,
                    GenerationJob.delivery_status == DeliveryStatus.PENDING.value,
                )
                .values(
                    delivery_status=outcome.delivery_status.value,
                    telegram_file_id=outcome.telegram_file_id,
                    updated_at=self._clock(),
                )
            )
        await self._update_status_message(
            job,
            self._t(user.lang, "status_done").format(model=job.model_id),
        )
        return True

    async def _deliver_b64_image(self, job: GenerationJob, lang: str, b64_json: str) -> None:
        raw = self._media_relay.decode_b64_image(b64_json)
        outcome = await self._media_relay.deliver_image_bytes(
            bot=self._bot,
            chat_id=job.chat_id,
            image_bytes=raw,
            caption=self._format_result_caption(job, lang),
        )
        async with self._db.write_tx() as session:
            await session.execute(
                update(GenerationJob)
                .where(GenerationJob.id == job.id)
                .values(
                    delivery_status=outcome.delivery_status.value,
                    telegram_file_id=outcome.telegram_file_id,
                    updated_at=self._clock(),
                )
            )
        await self._update_status_message(
            job,
            self._t(lang, "status_done").format(model=job.model_id),
        )

    def _format_result_caption(self, job: GenerationJob, lang: str) -> str:
        prompt_preview = job.prompt[:180] + ("..." if len(job.prompt) > 180 else "")
        if self._settings.is_commercial and job.user_price_micro > 0:
            usd = job.user_price_micro / 1_000_000.0
            return f"✨ {job.model_id} (${usd:.3f})\n{prompt_preview}"
        return f"✨ {job.model_id}\n{prompt_preview}"

    async def _schedule_submission_retry(
        self,
        job: GenerationJob,
        *,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        now = self._clock()
        next_attempts = job.attempts + 1
        delay = _backoff_delay(next_attempts)
        async with self._db.write_tx() as session:
            await session.execute(
                update(GenerationJob)
                .where(GenerationJob.id == job.id)
                .values(
                    status=JobStatus.SUBMISSION_UNKNOWN.value,
                    attempts=next_attempts,
                    error_code=error_code,
                    error_message=(error_message[:500] if error_message else None),
                    next_poll_at=now + delay,
                    updated_at=now,
                )
            )

    async def _schedule_poll_retry(
        self,
        job: GenerationJob,
        *,
        status_override: str | None,
        billing_status: str | None = None,
        provider_held_micro: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        now = self._clock()
        next_attempts = job.attempts + 1
        delay = _backoff_delay(next_attempts)
        values: dict[str, Any] = {
            "attempts": next_attempts,
            "next_poll_at": now + delay,
            "updated_at": now,
        }
        if status_override is not None:
            values["status"] = status_override
        if billing_status is not None:
            values["billing_status"] = billing_status
        if provider_held_micro is not None:
            values["provider_held_micro"] = provider_held_micro
        if error_code is not None:
            values["error_code"] = error_code
        if error_message is not None:
            values["error_message"] = error_message[:500]
        async with self._db.write_tx() as session:
            await session.execute(
                update(GenerationJob).where(GenerationJob.id == job.id).values(**values)
            )

    async def _fail_and_release(
        self,
        job: GenerationJob,
        lang: str,
        *,
        final_status: JobStatus = JobStatus.FAILED,
        billing_status: str = "rejected",
        error_code: str | None = None,
        error_message: str | None = None,
        provider_held_micro: int | None = None,
        provider_final_micro: int | None = None,
    ) -> None:
        released = await self._ledger.release_job_reserve(
            job.id,
            final_status=final_status,
            billing_status=billing_status,
            error_code=error_code,
            error_message=error_message,
            provider_held_micro=provider_held_micro,
            provider_final_micro=provider_final_micro,
        )
        if released:
            key = "status_failed_refunded" if job.user_price_micro > 0 else "status_failed"
            text = self._t(lang, key).format(
                model=job.model_id,
                reason=(error_message or error_code or "Unknown error")[:220],
            )
            await self._update_status_message(job, text)

    async def _mark_reconciliation_required(
        self, job: GenerationJob, lang: str, *, reason: str
    ) -> None:
        now = self._clock()
        async with self._db.write_tx() as session:
            await session.execute(
                update(GenerationJob)
                .where(
                    GenerationJob.id == job.id,
                    GenerationJob.status.in_(ACTIVE_JOB_STATUSES),
                )
                .values(
                    status=JobStatus.RECONCILIATION_REQUIRED.value,
                    error_code="reconciliation_required",
                    error_message=reason[:500],
                    next_poll_at=None,
                    updated_at=now,
                )
            )
        await self._update_status_message(
            job,
            self._t(lang, "status_reconciliation_notice").format(job_id=job.id[:8]),
        )
        if self._on_admin_alert:
            await self._on_admin_alert(f"Job {job.id} requires reconciliation: {reason}")

    async def _update_status_message(self, job: GenerationJob, new_text: str) -> None:
        if not job.status_message_id or not self._bot:
            return
        changed = await self._send_queue.safe_edit_text(
            self._bot,
            chat_id=job.chat_id,
            message_id=job.status_message_id,
            text=new_text,
            previous_text=job.last_status_text,
        )
        if changed:
            async with self._db.write_tx() as session:
                await session.execute(
                    update(GenerationJob)
                    .where(GenerationJob.id == job.id)
                    .values(last_status_text=new_text, updated_at=self._clock())
                )
