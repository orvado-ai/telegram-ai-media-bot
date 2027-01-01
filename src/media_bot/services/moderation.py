"""Basic safety, abuse reporting, ban management, and consecutive refusal auto-pause."""

from __future__ import annotations

import re
from datetime import timedelta

import structlog
from sqlalchemy import select, update

from media_bot.config import Settings
from media_bot.db.models import ModerationReport, User, utcnow
from media_bot.db.session import Database

logger = structlog.get_logger(__name__)

# Minimal baseline filter for overtly prohibited requests (CSAM / non-consensual undressing).
_PROHIBITED_PATTERNS = (
    re.compile(r"\b(csam|cp\b|child\s+porn|underage\s+nude|minor\s+nude)\b", re.IGNORECASE),
    re.compile(r"\b(undress\s+(her|him|person|woman|man|girl|boy)|deepfake\s+nude)\b", re.IGNORECASE),
)


class ModerationService:
    """Enforces baseline prompt policy, upstream refusal auto-pause, bans, and /report storage."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self._db = db
        self._settings = settings

    def check_prompt(self, prompt: str) -> str | None:
        """Return a rejection reason code if a prompt matches prohibited patterns, else None."""
        cleaned = prompt.strip()
        if not cleaned:
            return "empty_prompt"
        if len(cleaned) > self._settings.max_prompt_length:
            return "prompt_too_long"
        for pattern in _PROHIBITED_PATTERNS:
            if pattern.search(cleaned):
                return "prohibited_content"
        return None

    async def record_refusal(self, user_id: int) -> bool:
        """Increment refusal counters; return True if the user was auto-paused."""
        now = utcnow()
        async with self._db.write_tx() as session:
            user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
            new_consecutive = user.consecutive_refusals + 1
            new_total = user.total_refusals + 1
            paused_until = user.moderation_paused_until
            auto_paused = False
            if new_consecutive >= self._settings.moderation_max_consecutive_refusals:
                paused_until = now + timedelta(minutes=self._settings.moderation_pause_minutes)
                auto_paused = True

            await session.execute(
                update(User)
                .where(User.id == user_id)
                .values(
                    consecutive_refusals=new_consecutive,
                    total_refusals=new_total,
                    moderation_paused_until=paused_until,
                    updated_at=now,
                )
            )
            if auto_paused:
                logger.warning(
                    "user_auto_paused_moderation",
                    user_id=user_id,
                    consecutive_refusals=new_consecutive,
                    paused_until=paused_until.isoformat() if paused_until else None,
                )
            return auto_paused

    async def set_banned(
        self, tg_id: int, *, banned: bool, reason: str | None = None
    ) -> User | None:
        """Ban or unban a user by Telegram ID."""
        now = utcnow()
        async with self._db.write_tx() as session:
            user = (
                await session.execute(select(User).where(User.tg_id == tg_id))
            ).scalar_one_or_none()
            if user is None:
                return None
            user.is_banned = banned
            user.ban_reason = reason if banned else None
            if not banned:
                user.moderation_paused_until = None
                user.consecutive_refusals = 0
            user.updated_at = now
            return user

    async def create_report(
        self, *, reporter_user_id: int, details: str, job_id: str | None = None
    ) -> ModerationReport:
        """Store an abuse or content report submitted via /report."""
        async with self._db.write_tx() as session:
            report = ModerationReport(
                reporter_user_id=reporter_user_id,
                job_id=job_id,
                details=details[:2000],
            )
            session.add(report)
            await session.flush()
            return report
