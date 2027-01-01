"""Live Orvado pricing cache, flagship v1.0 model catalog, and staleness protection."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog

from media_bot.config import Settings
from media_bot.providers.base import MediaProvider, ModelPricingInfo, PricingCatalog

logger = structlog.get_logger(__name__)


class StalePricingError(RuntimeError):
    """Raised in commercial mode when cached /v1/pricing is missing or older than max age."""


class UnsupportedModelError(ValueError):
    """Raised when a model or parameter combination is outside the strict v1.0 catalog."""


@dataclass(slots=True, frozen=True)
class ModelSpec:
    """Static capabilities for one of the 4 flagship v1.0 models."""

    model_id: str
    display_name: str
    modality: str  # video | image
    vendor: str
    supports_i2v: bool = False
    supports_edit: bool = False
    durations: tuple[int, ...] = ()
    resolutions: tuple[str, ...] = ()
    aspect_ratios: tuple[str, ...] = ("16:9", "9:16", "1:1")
    image_sizes: tuple[str, ...] = ()
    image_qualities: tuple[str, ...] = ()
    default_params: dict[str, Any] | None = None
    note_key: str | None = None


# Strictly 4 flagship models in v1.0 (Opus 5.6 P0 scope):
# - Video: kling-4.0, seedance-2.6-flash (durations capped at 10s, 720p/1080p)
# - Image: gpt-image-2.6-sunburst (1K safe edits), nano-banana-3 (1K/2K, no masks/4K)
FLAGSHIP_MODELS: dict[str, ModelSpec] = {
    "kling-4.0": ModelSpec(
        model_id="kling-4.0",
        display_name="Kling 4.0",
        modality="video",
        vendor="kling",
        supports_i2v=True,
        durations=(5, 10),
        resolutions=("720p", "1080p"),
        aspect_ratios=("16:9", "9:16", "1:1"),
        default_params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
        note_key="model_note_kling_i2v",
    ),
    "seedance-2.6-flash": ModelSpec(
        model_id="seedance-2.6-flash",
        display_name="Seedance 2.6 Flash",
        modality="video",
        vendor="bytedance",
        supports_i2v=True,
        durations=(5, 10),
        resolutions=("720p", "1080p"),
        aspect_ratios=("16:9", "9:16", "1:1"),
        default_params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
    ),
    "gpt-image-2.6-sunburst": ModelSpec(
        model_id="gpt-image-2.6-sunburst",
        display_name="GPT Image 2.6",
        modality="image",
        vendor="openai",
        supports_edit=True,
        # 1K-tier sizes keep both T2I and Edit predictable ($0.02 base) in v1.0.
        image_sizes=("1024x1024", "1024x1536", "1536x1024"),
        image_qualities=("auto", "medium", "high"),
        default_params={"size": "1024x1024", "quality": "auto"},
    ),
    "nano-banana-3": ModelSpec(
        model_id="nano-banana-3",
        display_name="Nano Banana 3",
        modality="image",
        vendor="google",
        supports_edit=True,
        # Exclude 4K and mask edits in v1.0 per Opus 5.6 margin/size guardrails.
        image_sizes=("1024x1024", "1536x1536"),
        image_qualities=("auto",),
        default_params={"size": "1024x1024", "quality": "auto"},
    ),
}

# Reference prices used ONLY for display in personal mode if live /v1/pricing is unreachable.
# Commercial mode NEVER uses fallback prices when live pricing is stale!
PERSONAL_FALLBACK_PRICING: dict[str, ModelPricingInfo] = {
    "kling-4.0": ModelPricingInfo(
        model_id="kling-4.0",
        vendor="kling",
        modality="video",
        unit="per_second",
        base_price_usd=0.107,
        resolution_prices_usd={"720p": 0.107, "1080p": 0.15},
    ),
    "seedance-2.6-flash": ModelPricingInfo(
        model_id="seedance-2.6-flash",
        vendor="bytedance",
        modality="video",
        unit="per_second",
        base_price_usd=0.079,
        resolution_prices_usd={"720p": 0.079, "1080p": 0.157},
    ),
    "gpt-image-2.6-sunburst": ModelPricingInfo(
        model_id="gpt-image-2.6-sunburst",
        vendor="openai",
        modality="image",
        unit="per_image",
        base_price_usd=0.02,
        size_prices_usd={"1k": 0.02},
        quality_size_prices_usd={
            "auto": {"1k": 0.02},
            "low": {"1k": 0.02},
            "medium": {"1k": 0.02},
            "high": {"1k": 0.02},
        },
    ),
    "nano-banana-3": ModelPricingInfo(
        model_id="nano-banana-3",
        vendor="google",
        modality="image",
        unit="per_image",
        base_price_usd=0.025,
        size_prices_usd={"1k": 0.025, "2k": 0.03},
    ),
}


@dataclass(slots=True, frozen=True)
class PriceQuote:
    """Computed price snapshot stored on PendingQuote and GenerationJob."""

    model_id: str
    modality: str
    operation: str
    provider_estimated_micro: int
    user_price_micro: int
    user_price_stars: int
    markup_bps: int
    pricing_snapshot_json: str


def _image_size_tier(size: str) -> str:
    """Map WxH pixel dimensions to Orvado pricing size tier (1k / 2k)."""
    normalized = size.strip().lower()
    if normalized in ("1k", "2k"):
        return normalized
    if "x" in normalized:
        try:
            w, h = (int(part) for part in normalized.split("x", 1))
            max_dim = max(w, h)
            if max_dim <= 1536 and min(w, h) <= 1024:
                return "1k"
            return "2k"
        except ValueError:
            return "1k"
    return "1k"


class PricingService:
    """Fetches, caches, and validates live Orvado pricing with strict staleness guard."""

    def __init__(
        self,
        provider: MediaProvider,
        settings: Settings,
        *,
        on_stale_alert: Callable[[str], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._provider = provider
        self._settings = settings
        self._on_stale_alert = on_stale_alert
        self._clock = clock or (lambda: datetime.now(UTC))
        self._catalog: PricingCatalog | None = None
        self._stale_alert_sent: bool = False

    @property
    def catalog(self) -> PricingCatalog | None:
        """Return the last successfully fetched live catalog."""
        return self._catalog

    def set_catalog_for_test(self, catalog: PricingCatalog | None) -> None:
        """Inject a PricingCatalog snapshot (primarily for unit tests)."""
        self._catalog = catalog
        if catalog is not None:
            self._stale_alert_sent = False

    def age_seconds(self) -> float | None:
        """Return age of cached live pricing in seconds, or None if never fetched."""
        if self._catalog is None:
            return None
        return max(0.0, (self._clock() - self._catalog.fetched_at).total_seconds())

    def is_stale(self) -> bool:
        """Return True if live pricing is missing or older than PRICING_MAX_AGE_SECONDS."""
        age = self.age_seconds()
        if age is None:
            return True
        return age > self._settings.pricing_max_age_seconds

    async def refresh(self) -> bool:
        """Refresh pricing from Orvado /v1/pricing; preserve last valid cache on transient failure."""
        try:
            catalog = await self._provider.fetch_pricing()
            self._catalog = catalog
            self._stale_alert_sent = False
            logger.info(
                "pricing_refreshed",
                model_count=len(catalog.models),
                updated_at=catalog.updated_at,
            )
            return True
        except Exception as exc:
            logger.warning("pricing_refresh_failed", error=str(exc))
            if self._settings.is_commercial and self.is_stale():
                await self._notify_stale_once(f"Pricing refresh failed and cache is stale: {exc}")
            return False

    async def _notify_stale_once(self, reason: str) -> None:
        if self._stale_alert_sent:
            return
        self._stale_alert_sent = True
        logger.error("commercial_pricing_stale_paused", reason=reason)
        if self._on_stale_alert is not None:
            try:
                await self._on_stale_alert(reason)
            except Exception as exc:
                logger.warning("stale_pricing_admin_alert_failed", error=str(exc))

    def validate_params(self, model_id: str, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        """Validate model and parameters against v1.0 flagship limits and return normalized params."""
        spec = FLAGSHIP_MODELS.get(model_id)
        if spec is None:
            raise UnsupportedModelError(f"Model {model_id!r} is not enabled in v1.0")

        if spec.modality == "video":
            if operation not in ("t2v", "i2v"):
                raise UnsupportedModelError(f"Invalid video operation: {operation}")
            if operation == "i2v" and not spec.supports_i2v:
                raise UnsupportedModelError(f"Model {model_id} does not support I2V")

            duration = int(params.get("duration", 5))
            if duration > self._settings.max_video_duration_seconds or duration not in spec.durations:
                raise UnsupportedModelError(
                    f"Duration {duration}s is not supported for {model_id} (allowed: {spec.durations})"
                )

            resolution = str(params.get("resolution", "720p")).lower()
            if resolution not in spec.resolutions:
                raise UnsupportedModelError(
                    f"Resolution {resolution} is not supported for {model_id}"
                )

            aspect_ratio = str(params.get("aspect_ratio", "16:9"))
            if aspect_ratio not in spec.aspect_ratios:
                aspect_ratio = "16:9"

            return {
                "duration": duration,
                "resolution": resolution,
                "aspect_ratio": aspect_ratio,
            }

        # Image modality
        if operation not in ("t2i", "edit"):
            raise UnsupportedModelError(f"Invalid image operation: {operation}")
        if operation == "edit" and not spec.supports_edit:
            raise UnsupportedModelError(f"Model {model_id} does not support image editing")

        size = str(params.get("size", "1024x1024")).lower()
        if size not in spec.image_sizes:
            raise UnsupportedModelError(
                f"Size {size} is not enabled in v1.0 for {model_id} (allowed: {spec.image_sizes})"
            )

        quality = str(params.get("quality", "auto")).lower()
        if quality not in spec.image_qualities:
            quality = spec.image_qualities[0] if spec.image_qualities else "auto"

        return {"size": size, "quality": quality, "n": 1}

    async def quote(
        self, model_id: str, operation: str, params: dict[str, Any]
    ) -> PriceQuote:
        """Calculate immutable integer micro-USD quote for client and provider."""
        spec = FLAGSHIP_MODELS.get(model_id)
        if spec is None:
            raise UnsupportedModelError(f"Model {model_id!r} is not enabled in v1.0")

        norm_params = self.validate_params(model_id, operation, params)

        if self._settings.is_commercial and self.is_stale():
            age = self.age_seconds()
            reason = (
                "Live pricing has not been loaded yet."
                if age is None
                else f"Live pricing is stale ({int(age)}s > {self._settings.pricing_max_age_seconds}s)."
            )
            await self._notify_stale_once(reason)
            raise StalePricingError(reason)

        pricing_info = (
            self._catalog.models.get(model_id) if self._catalog is not None else None
        )
        source = "live"
        if pricing_info is None:
            if self._settings.is_commercial:
                reason = f"Model {model_id} missing from live Orvado /v1/pricing catalog."
                await self._notify_stale_once(reason)
                raise StalePricingError(reason)
            pricing_info = PERSONAL_FALLBACK_PRICING[model_id]
            source = "personal_fallback"

        provider_usd = self._compute_provider_usd(spec, pricing_info, norm_params)
        provider_micro = int(round(provider_usd * 1_000_000))

        markup_bps = self._settings.markup_bps if self._settings.is_commercial else 10_000
        if self._settings.is_commercial:
            # Integer ceiling multiplication: never round down operator margin.
            user_price_micro = (provider_micro * markup_bps + 9_999) // 10_000
        else:
            user_price_micro = 0

        snapshot = {
            "source": source,
            "fetched_at": self._catalog.fetched_at.isoformat() if self._catalog else None,
            "updated_at": self._catalog.updated_at if self._catalog else None,
            "model_id": model_id,
            "operation": operation,
            "params": norm_params,
            "provider_usd": round(provider_usd, 6),
            "provider_micro": provider_micro,
            "markup_bps": markup_bps,
            "stars_usd_rate": self._settings.stars_usd_rate,
            "user_price_micro": user_price_micro,
        }

        return PriceQuote(
            model_id=model_id,
            modality=spec.modality,
            operation=operation,
            provider_estimated_micro=provider_micro,
            user_price_micro=user_price_micro,
            user_price_stars=self._settings.micro_usd_to_stars(user_price_micro),
            markup_bps=markup_bps,
            pricing_snapshot_json=json.dumps(snapshot, sort_keys=True),
        )

    @staticmethod
    def _compute_provider_usd(
        spec: ModelSpec, pricing: ModelPricingInfo, params: dict[str, Any]
    ) -> float:
        if spec.modality == "video":
            duration = int(params["duration"])
            resolution = str(params["resolution"]).lower()
            per_sec = pricing.resolution_prices_usd.get(resolution, pricing.base_price_usd)
            return per_sec * duration

        size_tier = _image_size_tier(str(params["size"]))
        quality = str(params.get("quality", "auto")).lower()
        if pricing.quality_size_prices_usd:
            qual_map = pricing.quality_size_prices_usd.get(quality) or pricing.quality_size_prices_usd.get("auto") or {}
            if size_tier in qual_map:
                return qual_map[size_tier]
        if size_tier in pricing.size_prices_usd:
            return pricing.size_prices_usd[size_tier]
        return pricing.base_price_usd
