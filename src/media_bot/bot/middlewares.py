"""aiogram 3 middlewares for user loading, personal-mode whitelist, bans, and rate limiting."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from media_bot.bot.i18n import I18n
from media_bot.config import Settings
from media_bot.services.ledger import LedgerService


class SlidingWindowRateLimiter:
    """In-memory per-user sliding window rate limiter (requests per 60 seconds)."""

    def __init__(self, max_requests_per_minute: int) -> None:
        self._limit = max_requests_per_minute
        self._buckets: dict[int, deque[float]] = {}

    def allow(self, tg_id: int) -> bool:
        now = time.monotonic()
        bucket = self._buckets.get(tg_id)
        if bucket is None:
            bucket = deque()
            self._buckets[tg_id] = bucket
        cutoff = now - 60.0
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self._limit:
            return False
        bucket.append(now)
        return True


class AccessAndUserMiddleware(BaseMiddleware):
    """Loads DB user, enforces personal-mode whitelist, ban check, and rate limit."""

    def __init__(
        self,
        *,
        settings: Settings,
        ledger: LedgerService,
        i18n: I18n,
    ) -> None:
        self._settings = settings
        self._ledger = ledger
        self._i18n = i18n
        self._limiter = SlidingWindowRateLimiter(settings.rate_limit_requests_per_minute)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        tg_user = data.get("event_from_user")
        if tg_user is None:
            return await handler(event, data)

        tg_id = int(tg_user.id)
        lang_hint = getattr(tg_user, "language_code", None)

        # Personal mode whitelist check (admins are automatically merged into allowed_user_ids).
        if (
            not self._settings.is_commercial
            and self._settings.allowed_user_ids
            and tg_id not in self._settings.allowed_user_ids
        ):
                await self._reply(
                    event,
                    self._i18n.t(lang_hint, "access_denied_personal", tg_id=tg_id),
                )
                return None

        user = await self._ledger.get_or_create_user(
            tg_id=tg_id,
            username=getattr(tg_user, "username", None),
            lang=lang_hint,
        )

        # Never block successful_payment delivery or /paysupport!
        is_payment_event = isinstance(event, Message) and event.successful_payment is not None
        is_support_cmd = isinstance(event, Message) and (event.text or "").startswith("/paysupport")

        if user.is_banned and not is_payment_event and not is_support_cmd:
            await self._reply(event, self._i18n.t(user.lang, "user_banned"))
            return None

        if not is_payment_event and not self._limiter.allow(tg_id):
            await self._reply(event, self._i18n.t(user.lang, "rate_limited"))
            return None

        data["db_user"] = user
        data["lang"] = user.lang
        return await handler(event, data)

    @staticmethod
    async def _reply(event: TelegramObject, text: str) -> None:
        if isinstance(event, Message):
            await event.answer(text)
        elif isinstance(event, CallbackQuery):
            await event.answer(text, show_alert=True)
