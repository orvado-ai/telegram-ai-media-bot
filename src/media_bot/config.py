"""Application settings with strict validation and Stars economics guards."""

from __future__ import annotations

import math
from enum import StrEnum
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class BotMode(StrEnum):
    """Operating mode for the Telegram bot."""

    PERSONAL = "personal"
    COMMERCIAL = "commercial"


class RefundSpentPolicy(StrEnum):
    """Policy when an admin tries to refund Telegram Stars already spent by a user."""

    REJECT = "reject"
    ALLOW_NEGATIVE = "allow_negative"


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Core Telegram & Orvado credentials
    bot_token: SecretStr = Field(..., description="Telegram Bot API token from @BotFather")
    orvado_api_key: SecretStr = Field(
        ..., description="Orvado API key (use a dedicated bot key with spend limits)"
    )
    orvado_base_url: str = Field(
        default="https://orvado.dev/v1",
        description="Base URL for Orvado API",
    )

    # Operating mode & access control
    bot_mode: BotMode = Field(
        default=BotMode.PERSONAL,
        description="personal (whitelist, zero billing) or commercial (Telegram Stars)",
    )
    allowed_user_ids: Annotated[list[int], NoDecode] = Field(
        default_factory=list,
        description="Comma-separated Telegram user IDs allowed in personal mode",
    )
    admin_user_ids: Annotated[list[int], NoDecode] = Field(
        default_factory=list,
        description="Comma-separated Telegram user IDs with /admin access",
    )

    # Database & filesystem
    database_url: str = Field(
        default="sqlite+aiosqlite:///./data/bot.db",
        description="Async SQLAlchemy database URL (SQLite WAL by default)",
    )
    media_temp_dir: Path = Field(
        default=Path("./data/tmp"),
        description="Temporary directory for streaming media downloads and uploads",
    )
    sqlite_busy_timeout_ms: int = Field(default=5000, ge=500, le=60000)

    # Pricing & margin protection
    markup_bps: int = Field(
        default=15000,
        ge=10000,
        le=100000,
        description="Markup in basis points (10000 = 1.0x, 15000 = 1.5x, 20000 = 2.0x)",
    )
    pricing_refresh_seconds: int = Field(default=1800, ge=60, le=86400)
    pricing_max_age_seconds: int = Field(
        default=21600,
        ge=300,
        le=172800,
        description="Pause commercial launches when cached pricing exceeds this age (default 6h)",
    )
    stars_usd_rate: float = Field(
        default=0.013,
        gt=0.0,
        le=0.1,
        description="Developer payout value per Telegram Star in USD (default $0.013)",
    )
    stars_min_margin_pct: float = Field(
        default=10.0,
        ge=0.0,
        le=95.0,
        description="Warn on startup if effective margin after Stars payout rate is below this %",
    )
    refund_spent_policy: RefundSpentPolicy = Field(
        default=RefundSpentPolicy.REJECT,
        description="reject (default) or allow_negative when refunding already-spent Stars",
    )
    stars_packs_xtr: Annotated[list[int], NoDecode] = Field(
        default_factory=lambda: [100, 250, 500, 1000],
        description="Comma-separated Telegram Stars top-up package sizes",
    )

    # Concurrency, rate limits, and new-user spend caps
    max_concurrent_jobs_per_user: int = Field(default=2, ge=1, le=20)
    max_video_duration_seconds: int = Field(
        default=10,
        ge=5,
        le=10,
        description="Hard cap on video duration in v1.0 (Telegram 50 MB upload safety)",
    )
    max_prompt_length: int = Field(default=1000, ge=50, le=4000)
    rate_limit_requests_per_minute: int = Field(default=20, ge=1, le=120)
    new_user_age_days: int = Field(default=7, ge=0, le=90)
    new_user_daily_limit_micro_usd: int = Field(
        default=5_000_000,
        ge=0,
        description="Daily spend limit in micro-USD for new users in commercial mode ($5 default)",
    )

    # Moderation & compliance
    moderation_max_consecutive_refusals: int = Field(default=3, ge=1, le=20)
    moderation_pause_minutes: int = Field(default=60, ge=5, le=10080)
    support_contact: str = Field(
        default="@support",
        description="Operator support handle shown in /paysupport, /terms, and /privacy",
    )
    data_retention_hours: int = Field(default=24, ge=1, le=720)

    # Optional I2V upload fallback (if Orvado /v1/uploads is not yet enabled)
    public_base_url: str | None = Field(
        default=None,
        description="Optional public HTTPS base URL if hosting signed media relay yourself",
    )
    media_relay_secret: SecretStr | None = Field(
        default=None,
        description="Optional HMAC secret for signed temporary media URLs when PUBLIC_BASE_URL is set",
    )
    s3_endpoint_url: str | None = Field(default=None)
    s3_bucket: str | None = Field(default=None)
    s3_access_key_id: SecretStr | None = Field(default=None)
    s3_secret_access_key: SecretStr | None = Field(default=None)
    s3_region: str = Field(default="auto")
    s3_public_base_url: str | None = Field(default=None)

    # Worker timeouts and polling intervals
    image_request_timeout_seconds: float = Field(default=600.0, ge=30.0, le=900.0)
    video_submit_timeout_seconds: float = Field(default=30.0, ge=5.0, le=120.0)
    video_poll_timeout_seconds: float = Field(default=20.0, ge=5.0, le=60.0)
    worker_poll_tick_seconds: float = Field(default=2.0, ge=0.2, le=30.0)
    log_level: str = Field(default="INFO")
    default_lang: str = Field(default="en")

    @field_validator("allowed_user_ids", "admin_user_ids", "stars_packs_xtr", mode="before")
    @classmethod
    def _parse_int_list(cls, value: object) -> list[int]:
        if value is None or value == "":
            return []
        if isinstance(value, list):
            return [int(v) for v in value]
        if isinstance(value, int):
            return [value]
        if isinstance(value, str):
            return [int(part.strip()) for part in value.split(",") if part.strip()]
        raise ValueError(f"Cannot parse integer list from {type(value).__name__}")

    @field_validator("orvado_base_url")
    @classmethod
    def _normalize_base_url(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("default_lang")
    @classmethod
    def _normalize_lang(cls, value: str) -> str:
        lang = value.strip().lower()
        return "ru" if lang.startswith("ru") else "en"

    @model_validator(mode="after")
    def _ensure_admin_in_allowed(self) -> Settings:
        if self.admin_user_ids:
            merged = list(dict.fromkeys([*self.allowed_user_ids, *self.admin_user_ids]))
            self.allowed_user_ids = merged
        return self

    @property
    def is_commercial(self) -> bool:
        """Return True when the bot runs with commercial Stars billing enabled."""
        return self.bot_mode == BotMode.COMMERCIAL

    @property
    def markup_multiplier(self) -> float:
        """Return markup multiplier as float for display (billing math uses integer markup_bps)."""
        return self.markup_bps / 10_000.0

    def effective_margin_pct(self) -> float:
        """Estimate effective gross margin percentage after Stars payout conversion."""
        # User pays in Stars valued at stars_usd_rate; operator earns stars_usd_rate per Star.
        # Since Stars prices are rounded up from user_price_usd / stars_usd_rate,
        # effective margin approaches (markup_bps - 10000) / markup_bps when stars_usd_rate == 0.013.
        # If an operator configures a rate above the real $0.013 payout, net revenue drops proportionally.
        real_payout_rate = 0.013
        payout_ratio = real_payout_rate / self.stars_usd_rate
        revenue_per_cost = (self.markup_bps / 10_000.0) * payout_ratio
        if revenue_per_cost <= 0:
            return -100.0
        return ((revenue_per_cost - 1.0) / revenue_per_cost) * 100.0

    def micro_usd_to_stars(self, micro_usd: int) -> int:
        """Convert micro-USD price to integer Telegram Stars, always rounding UP."""
        if micro_usd <= 0:
            return 0
        usd = micro_usd / 1_000_000.0
        return max(1, math.ceil(usd / self.stars_usd_rate))

    def stars_to_micro_usd(self, stars: int) -> int:
        """Convert purchased Telegram Stars into internal micro-USD balance at payout rate."""
        if stars <= 0:
            return 0
        return int(round(stars * self.stars_usd_rate * 1_000_000))
