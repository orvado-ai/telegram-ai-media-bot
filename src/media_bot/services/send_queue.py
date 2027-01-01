"""Rate-limited Telegram outbound send queue with automatic 429 RetryAfter handling."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import structlog
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

logger = structlog.get_logger(__name__)

T = TypeVar("T")


class TelegramSendQueue:
    """Enforces per-chat pacing (~1 msg/sec) and obeys Telegram 429 RetryAfter responses."""

    def __init__(
        self,
        *,
        min_interval_per_chat_seconds: float = 1.0,
        max_retries: int = 5,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._min_interval = min_interval_per_chat_seconds
        self._max_retries = max_retries
        self._sleep = sleep_fn
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._chat_last_sent: dict[int, float] = {}
        self._retry_events: int = 0

    @property
    def retry_events(self) -> int:
        """Total number of 429 RetryAfter events handled (useful for monitoring & tests)."""
        return self._retry_events

    def _lock_for_chat(self, chat_id: int) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        return lock

    async def execute(
        self,
        chat_id: int,
        operation: Callable[[], Awaitable[T]],
        *,
        op_name: str = "telegram_call",
    ) -> T:
        """Execute a Telegram Bot API call with per-chat throttling and RetryAfter backoff."""
        lock = self._lock_for_chat(chat_id)
        async with lock:
            attempt = 0
            while True:
                now = time.monotonic()
                last = self._chat_last_sent.get(chat_id)
                if last is not None and self._min_interval > 0:
                    delta = now - last
                    if delta < self._min_interval:
                        await self._sleep(self._min_interval - delta)

                try:
                    result = await operation()
                    self._chat_last_sent[chat_id] = time.monotonic()
                    return result
                except TelegramRetryAfter as exc:
                    attempt += 1
                    self._retry_events += 1
                    wait_seconds = max(0.0, float(exc.retry_after)) + 0.25
                    logger.warning(
                        "telegram_retry_after",
                        chat_id=chat_id,
                        op_name=op_name,
                        retry_after=exc.retry_after,
                        attempt=attempt,
                    )
                    if attempt > self._max_retries:
                        raise
                    await self._sleep(wait_seconds)
                    self._chat_last_sent[chat_id] = time.monotonic()

    async def safe_edit_text(
        self,
        bot: Any,
        *,
        chat_id: int,
        message_id: int,
        text: str,
        previous_text: str | None = None,
        reply_markup: Any = None,
    ) -> bool:
        """Edit a status message only when text actually changed; ignore benign 'not modified' errors."""
        if previous_text is not None and previous_text == text:
            return False
        try:
            await self.execute(
                chat_id,
                lambda: bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    reply_markup=reply_markup,
                ),
                op_name="edit_message_text",
            )
            return True
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return False
            logger.warning(
                "telegram_edit_message_failed",
                chat_id=chat_id,
                message_id=message_id,
                error=str(exc),
            )
            return False
