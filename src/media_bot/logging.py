"""Structured logging with mandatory secret scrubbing (BOT_TOKEN, ORVADO_API_KEY, etc.)."""

from __future__ import annotations

import logging
import re
from typing import Any

import structlog

_TELEGRAM_FILE_TOKEN_RE = re.compile(r"(https?://api\.telegram\.org/(?:file/)?bot)[^/\s\"']+")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)


class SecretScrubber:
    """Structlog processor that redacts configured secrets and Telegram bot URL tokens."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        self._secrets: list[str] = [s for s in (secrets or []) if s and len(s) >= 6]

    def add_secret(self, secret: str) -> None:
        """Register an additional secret value to redact from all log events."""
        if secret and len(secret) >= 6 and secret not in self._secrets:
            self._secrets.append(secret)

    def scrub_text(self, text: str) -> str:
        """Remove all known secret substrings and bot-token URL segments from a string."""
        cleaned = _TELEGRAM_FILE_TOKEN_RE.sub(r"\1[REDACTED]", text)
        cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
        for secret in self._secrets:
            if secret in cleaned:
                cleaned = cleaned.replace(secret, "[REDACTED]")
        return cleaned

    def _scrub_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.scrub_text(value)
        if isinstance(value, dict):
            return {k: self._scrub_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._scrub_value(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self._scrub_value(v) for v in value)
        return value

    def __call__(
        self,
        logger: Any,
        method_name: str,
        event_dict: dict[str, Any],
    ) -> dict[str, Any]:
        return self._scrub_value(event_dict)


_active_scrubber = SecretScrubber()


def configure_logging(log_level: str = "INFO", secrets: list[str] | None = None) -> SecretScrubber:
    """Configure structlog and stdlib logging with secret redaction."""
    global _active_scrubber
    _active_scrubber = SecretScrubber(secrets=secrets)

    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(level=level, format="%(message)s")
    # Prevent httpx from logging full request URLs at INFO level.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _active_scrubber,
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )
    return _active_scrubber


def get_active_scrubber() -> SecretScrubber:
    """Return the currently configured SecretScrubber instance."""
    return _active_scrubber
