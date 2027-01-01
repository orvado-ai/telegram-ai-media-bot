"""Pluggable MediaProvider Protocol and strongly typed DTOs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable


class ProviderError(Exception):
    """Typed error raised by a MediaProvider implementation."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        retryable: bool = False,
        definitely_rejected: bool = False,
        is_moderation_refusal: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.retryable = retryable
        self.definitely_rejected = definitely_rejected
        self.is_moderation_refusal = is_moderation_refusal


class UploadUnsupportedError(ProviderError):
    """Raised when the upstream provider does not expose POST /v1/uploads."""

    def __init__(self, message: str = "Upstream /v1/uploads endpoint is not available") -> None:
        super().__init__(
            message,
            status_code=404,
            error_code="upload_unsupported",
            retryable=False,
            definitely_rejected=True,
        )


class UnsafeUrlError(ProviderError):
    """Raised when an outgoing payload attempts to leak a Telegram Bot API token URL."""

    def __init__(self, message: str = "Refusing to send Telegram BOT_TOKEN URL to external API") -> None:
        super().__init__(
            message,
            error_code="unsafe_url",
            retryable=False,
            definitely_rejected=True,
        )


@dataclass(slots=True, frozen=True)
class ModelPricingInfo:
    """Live pricing entry for one model from GET /v1/pricing."""

    model_id: str
    vendor: str
    modality: str
    unit: str  # per_second | per_image
    base_price_usd: float
    resolution_prices_usd: dict[str, float] = field(default_factory=dict)
    size_prices_usd: dict[str, float] = field(default_factory=dict)
    quality_size_prices_usd: dict[str, dict[str, float]] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class PricingCatalog:
    """Snapshot returned by GET /v1/pricing."""

    fetched_at: datetime
    updated_at: str | None
    models: dict[str, ModelPricingInfo]


@dataclass(slots=True, frozen=True)
class UploadResult:
    """Signed HTTPS URL returned by POST /v1/uploads."""

    url: str
    expires_at: datetime | None = None


@dataclass(slots=True, frozen=True)
class VideoSubmitResult:
    """Response from POST /v1/async/videos."""

    task_id: str
    status: str
    billing_status: str | None = None
    held_cost_micro: int | None = None
    final_cost_micro: int | None = None
    cost_micro: int | None = None
    result_url: str | None = None
    error_code: str | None = None
    error_message: str | None = None


@dataclass(slots=True, frozen=True)
class VideoPollResult:
    """Response from GET /v1/async/videos/{task_id}."""

    task_id: str
    status: str
    billing_status: str | None = None
    held_cost_micro: int | None = None
    final_cost_micro: int | None = None
    cost_micro: int | None = None
    result_url: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    unknown_status: bool = False
    is_moderation_refusal: bool = False


@dataclass(slots=True, frozen=True)
class ImageGenerateResult:
    """Response from POST /v1/images/generations or POST /v1/images/edits."""

    url: str | None = None
    b64_json: str | None = None
    mime_type: str = "image/jpeg"
    provider_cost_micro: int | None = None


@runtime_checkable
class MediaProvider(Protocol):
    """Abstract contract for AI media providers (Orvado is the zero-config default)."""

    async def fetch_pricing(self) -> PricingCatalog:
        """Fetch live pricing catalog."""
        ...

    async def upload_media(
        self, data: bytes, filename: str, content_type: str
    ) -> UploadResult:
        """Upload user reference media and return a signed HTTPS URL (24h TTL)."""
        ...

    async def submit_video_raw(
        self, idempotency_key: str, request_json: str
    ) -> VideoSubmitResult:
        """Submit an immutable serialized video request with Idempotency-Key."""
        ...

    async def poll_video(self, task_id: str) -> VideoPollResult:
        """Poll an async video task by provider task ID."""
        ...

    async def generate_image_raw(self, request_json: str) -> ImageGenerateResult:
        """Generate a single image (n=1, 600s timeout, no automatic retry)."""
        ...

    async def edit_image(
        self,
        *,
        model_id: str,
        prompt: str,
        image_bytes: bytes,
        filename: str,
        content_type: str,
        size: str = "1024x1024",
        quality: str = "auto",
    ) -> ImageGenerateResult:
        """Edit an image via multipart upload (n=1, 600s timeout, no automatic retry)."""
        ...

    async def aclose(self) -> None:
        """Close underlying HTTP connections."""
        ...
