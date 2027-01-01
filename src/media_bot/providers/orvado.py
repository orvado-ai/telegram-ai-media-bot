"""Orvado API provider implementation with strict idempotency, safety, and no BOT_TOKEN leaks."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
import structlog

from media_bot import USER_AGENT
from media_bot.providers.base import (
    ImageGenerateResult,
    ModelPricingInfo,
    PricingCatalog,
    ProviderError,
    UnsafeUrlError,
    UploadResult,
    UploadUnsupportedError,
    VideoPollResult,
    VideoSubmitResult,
)

logger = structlog.get_logger(__name__)

KNOWN_VIDEO_STATUSES = frozenset({"queued", "running", "completed", "failed", "cancelled"})

_TELEGRAM_BOT_FILE_RE = re.compile(r"api\.telegram\.org/(?:file/)?bot", re.IGNORECASE)
_MODERATION_KEYWORDS = (
    "content_policy",
    "safety",
    "moderation",
    "nsfw",
    "prohibited",
    "policy_violation",
    "inappropriate",
    "sensitive_content",
    "blocked",
)


def usd_to_micro(value: float | int | str | None) -> int | None:
    """Convert a USD decimal/float amount to integer micro-USD."""
    if value is None:
        return None
    try:
        return int(round(float(value) * 1_000_000))
    except (TypeError, ValueError):
        return None


def _is_moderation_error(code: str | None, message: str | None) -> bool:
    haystack = f"{code or ''} {message or ''}".lower()
    return any(kw in haystack for kw in _MODERATION_KEYWORDS)


def _extract_error_info(resp: httpx.Response) -> tuple[str | None, str]:
    try:
        payload = resp.json()
    except ValueError:
        text = resp.text.strip()
        return None, text[:300] if text else f"HTTP {resp.status_code}"

    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            code = err.get("code") or err.get("type")
            msg = err.get("message") or str(err)
            return (str(code) if code else None), str(msg)[:300]
        if isinstance(err, str):
            return None, err[:300]
        if "message" in payload:
            return (
                str(payload.get("code")) if payload.get("code") else None,
                str(payload["message"])[:300],
            )
    return None, f"HTTP {resp.status_code}"


def _extract_video_result_url(payload: dict[str, Any]) -> str | None:
    result = payload.get("result")
    if isinstance(result, dict):
        videos = result.get("videos")
        if isinstance(videos, list) and videos:
            first = videos[0]
            if isinstance(first, dict) and first.get("url"):
                return str(first["url"])
        if result.get("url"):
            return str(result["url"])
    if payload.get("video_url"):
        return str(payload["video_url"])
    return None


class OrvadoProvider:
    """Official Orvado HTTP client implementing the MediaProvider Protocol."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://orvado.dev/v1",
        bot_token_guard: str | None = None,
        image_timeout_seconds: float = 600.0,
        video_submit_timeout_seconds: float = 30.0,
        video_poll_timeout_seconds: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip("/")
        self._bot_token_guard = bot_token_guard.strip() if bot_token_guard else None
        self._image_timeout = image_timeout_seconds
        self._video_submit_timeout = video_submit_timeout_seconds
        self._video_poll_timeout = video_poll_timeout_seconds
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers={"User-Agent": USER_AGENT},
            transport=transport,
        )

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "User-Agent": USER_AGENT,
        }
        if extra:
            headers.update(extra)
        return headers

    def _assert_no_bot_token_leak(self, payload: str) -> None:
        """Guardrail ensuring BOT_TOKEN or Telegram file bot URLs never leave the process."""
        if _TELEGRAM_BOT_FILE_RE.search(payload):
            raise UnsafeUrlError()
        if (
            self._bot_token_guard
            and len(self._bot_token_guard) >= 8
            and self._bot_token_guard in payload
        ):
            raise UnsafeUrlError("Refusing to include BOT_TOKEN in outgoing Orvado request")

    async def fetch_pricing(self) -> PricingCatalog:
        """Fetch public retail pricing from GET /v1/pricing (no API key required)."""
        try:
            resp = await self._client.get("/pricing", timeout=15.0)
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Failed to fetch Orvado pricing: {exc}",
                retryable=True,
                definitely_rejected=False,
            ) from exc

        if resp.status_code != 200:
            code, msg = _extract_error_info(resp)
            raise ProviderError(
                f"Orvado /pricing returned HTTP {resp.status_code}: {msg}",
                status_code=resp.status_code,
                error_code=code,
                retryable=resp.status_code >= 500 or resp.status_code == 429,
            )

        body = resp.json()
        models: dict[str, ModelPricingInfo] = {}
        for item in body.get("data", []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            pricing = item.get("pricing") or {}
            unit = str(pricing.get("unit") or "")
            base_price = float(
                pricing.get("per_second_usd")
                or pricing.get("per_image_usd")
                or 0.0
            )
            res_prices = {
                str(k).lower(): float(v)
                for k, v in (pricing.get("resolution_prices_usd") or {}).items()
            }
            size_prices = {
                str(k).lower(): float(v)
                for k, v in (pricing.get("size_prices_usd") or {}).items()
            }
            qs_prices: dict[str, dict[str, float]] = {}
            for qual, sizes in (pricing.get("quality_size_prices_usd") or {}).items():
                if isinstance(sizes, dict):
                    qs_prices[str(qual).lower()] = {
                        str(sk).lower(): float(sv) for sk, sv in sizes.items()
                    }

            model_id = str(item["id"])
            models[model_id] = ModelPricingInfo(
                model_id=model_id,
                vendor=str(item.get("vendor") or ""),
                modality=str(item.get("modality") or ""),
                unit=unit,
                base_price_usd=base_price,
                resolution_prices_usd=res_prices,
                size_prices_usd=size_prices,
                quality_size_prices_usd=qs_prices,
                raw=item,
            )

        return PricingCatalog(
            fetched_at=datetime.now(UTC),
            updated_at=body.get("updated_at"),
            models=models,
        )

    async def upload_media(
        self, data: bytes, filename: str, content_type: str
    ) -> UploadResult:
        """Upload reference media via POST /v1/uploads and return a signed HTTPS URL."""
        try:
            resp = await self._client.post(
                "/uploads",
                headers=self._auth_headers(),
                files={"file": (filename, data, content_type)},
                timeout=60.0,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Upload request failed: {exc}",
                retryable=True,
                definitely_rejected=False,
            ) from exc

        if resp.status_code in (404, 405, 501):
            raise UploadUnsupportedError(
                f"Orvado /v1/uploads unavailable (HTTP {resp.status_code})"
            )

        if resp.status_code not in (200, 201):
            code, msg = _extract_error_info(resp)
            raise ProviderError(
                f"Upload failed with HTTP {resp.status_code}: {msg}",
                status_code=resp.status_code,
                error_code=code,
                retryable=resp.status_code >= 500 or resp.status_code == 429,
                definitely_rejected=400 <= resp.status_code < 500 and resp.status_code != 429,
            )

        payload = resp.json()
        url = payload.get("url") or (payload.get("data") or {}).get("url")
        if not url or not str(url).startswith(("http://", "https://")):
            raise ProviderError(
                "Upload response did not include a valid HTTPS URL",
                status_code=resp.status_code,
                retryable=False,
                definitely_rejected=True,
            )

        expires_at: datetime | None = None
        raw_exp = payload.get("expires_at")
        if isinstance(raw_exp, str):
            try:
                expires_at = datetime.fromisoformat(raw_exp.replace("Z", "+00:00"))
            except ValueError:
                expires_at = None
        elif isinstance(raw_exp, (int, float)):
            expires_at = datetime.fromtimestamp(float(raw_exp), tz=UTC)

        return UploadResult(url=str(url), expires_at=expires_at)

    async def submit_video_raw(
        self, idempotency_key: str, request_json: str
    ) -> VideoSubmitResult:
        """Submit immutable serialized JSON to POST /v1/async/videos with Idempotency-Key."""
        self._assert_no_bot_token_leak(request_json)
        self._assert_no_bot_token_leak(idempotency_key)

        try:
            resp = await self._client.post(
                "/async/videos",
                headers=self._auth_headers(
                    {
                        "Content-Type": "application/json",
                        "Idempotency-Key": idempotency_key,
                    }
                ),
                content=request_json.encode("utf-8"),
                timeout=self._video_submit_timeout,
            )
        except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPError) as exc:
            # Timeout or network error does NOT prove rejection: job may exist upstream.
            raise ProviderError(
                f"Video submission transport error: {exc}",
                retryable=True,
                definitely_rejected=False,
            ) from exc

        if resp.status_code in (200, 201, 202):
            payload = resp.json()
            task_id = str(payload.get("id") or "")
            if not task_id:
                raise ProviderError(
                    "Orvado /async/videos response missing task id",
                    status_code=resp.status_code,
                    retryable=True,
                    definitely_rejected=False,
                )
            err_obj = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            return VideoSubmitResult(
                task_id=task_id,
                status=str(payload.get("status") or "queued"),
                billing_status=payload.get("billing_status"),
                held_cost_micro=usd_to_micro(payload.get("held_cost_usd")),
                final_cost_micro=usd_to_micro(payload.get("final_cost_usd")),
                cost_micro=usd_to_micro(payload.get("cost_usd")),
                result_url=_extract_video_result_url(payload),
                error_code=err_obj.get("code"),
                error_message=err_obj.get("message"),
            )

        code, msg = _extract_error_info(resp)
        # HTTP 5xx, 408, 429, or 409 idempotency_conflict MUST NOT release reserve automatically.
        is_definitely_rejected = resp.status_code in (400, 401, 402, 403, 404, 413, 422)
        retryable = resp.status_code >= 500 or resp.status_code in (408, 429)
        raise ProviderError(
            f"Orvado /async/videos HTTP {resp.status_code}: {msg}",
            status_code=resp.status_code,
            error_code=code,
            retryable=retryable,
            definitely_rejected=is_definitely_rejected,
            is_moderation_refusal=_is_moderation_error(code, msg),
        )

    async def poll_video(self, task_id: str) -> VideoPollResult:
        """Poll GET /v1/async/videos/{task_id} and preserve unknown statuses safely."""
        encoded = quote(task_id, safe="")
        try:
            resp = await self._client.get(
                f"/async/videos/{encoded}",
                headers=self._auth_headers(),
                timeout=self._video_poll_timeout,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Video poll transport error: {exc}",
                retryable=True,
                definitely_rejected=False,
            ) from exc

        if resp.status_code != 200:
            code, msg = _extract_error_info(resp)
            raise ProviderError(
                f"Orvado poll HTTP {resp.status_code}: {msg}",
                status_code=resp.status_code,
                error_code=code,
                retryable=resp.status_code >= 500 or resp.status_code in (408, 429),
                definitely_rejected=False,
            )

        payload = resp.json()
        raw_status = str(payload.get("status") or "").strip().lower()
        unknown_status = raw_status not in KNOWN_VIDEO_STATUSES
        err_obj = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        err_code = err_obj.get("code")
        err_msg = err_obj.get("message")

        return VideoPollResult(
            task_id=str(payload.get("id") or task_id),
            status=raw_status or "unknown",
            billing_status=payload.get("billing_status"),
            held_cost_micro=usd_to_micro(payload.get("held_cost_usd")),
            final_cost_micro=usd_to_micro(payload.get("final_cost_usd")),
            cost_micro=usd_to_micro(payload.get("cost_usd")),
            result_url=_extract_video_result_url(payload),
            error_code=str(err_code) if err_code else None,
            error_message=str(err_msg) if err_msg else None,
            unknown_status=unknown_status,
            is_moderation_refusal=_is_moderation_error(
                str(err_code) if err_code else None,
                str(err_msg) if err_msg else None,
            ),
        )

    async def generate_image_raw(self, request_json: str) -> ImageGenerateResult:
        """Call POST /v1/images/generations with n=1, 600s timeout, and NO automatic retry."""
        self._assert_no_bot_token_leak(request_json)
        # Validate n == 1 invariant before dispatch.
        parsed = json.loads(request_json)
        if parsed.get("n", 1) != 1:
            raise ProviderError(
                "v1.0 image generation strictly enforces n=1",
                error_code="invalid_n",
                definitely_rejected=True,
            )

        try:
            resp = await self._client.post(
                "/images/generations",
                headers=self._auth_headers({"Content-Type": "application/json"}),
                content=request_json.encode("utf-8"),
                timeout=self._image_timeout,
            )
        except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPError) as exc:
            # Never auto-retry image generation after timeout/network error (not idempotent).
            raise ProviderError(
                f"Image generation transport error (do not retry automatically): {exc}",
                retryable=False,
                definitely_rejected=False,
            ) from exc

        return self._parse_image_response(resp)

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
        """Call POST /v1/images/edits via multipart upload (n=1, 600s timeout, no retry)."""
        self._assert_no_bot_token_leak(prompt)
        data = {
            "model": model_id,
            "prompt": prompt,
            "n": "1",
            "size": size,
            "quality": quality,
            "response_format": "url",
        }
        try:
            resp = await self._client.post(
                "/images/edits",
                headers=self._auth_headers(),
                data=data,
                files={"image": (filename, image_bytes, content_type)},
                timeout=self._image_timeout,
            )
        except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPError) as exc:
            raise ProviderError(
                f"Image edit transport error (do not retry automatically): {exc}",
                retryable=False,
                definitely_rejected=False,
            ) from exc

        return self._parse_image_response(resp)

    def _parse_image_response(self, resp: httpx.Response) -> ImageGenerateResult:
        if resp.status_code != 200:
            code, msg = _extract_error_info(resp)
            is_definitely_rejected = resp.status_code in (400, 401, 402, 403, 404, 413, 422)
            raise ProviderError(
                f"Orvado image API HTTP {resp.status_code}: {msg}",
                status_code=resp.status_code,
                error_code=code,
                retryable=False,
                definitely_rejected=is_definitely_rejected,
                is_moderation_refusal=_is_moderation_error(code, msg),
            )

        payload = resp.json()
        items = payload.get("data") or []
        if not items or not isinstance(items[0], dict):
            raise ProviderError(
                "Orvado image API returned empty data array",
                status_code=resp.status_code,
                retryable=False,
                definitely_rejected=False,
            )

        first = items[0]
        url = first.get("url")
        b64_json = first.get("b64_json")
        if not url and not b64_json:
            raise ProviderError(
                "Orvado image API response contained neither url nor b64_json",
                status_code=resp.status_code,
                retryable=False,
                definitely_rejected=False,
            )

        cost_micro = usd_to_micro(payload.get("cost_usd"))
        return ImageGenerateResult(
            url=str(url) if url else None,
            b64_json=str(b64_json) if b64_json else None,
            mime_type="image/jpeg",
            provider_cost_micro=cost_micro,
        )

    async def aclose(self) -> None:
        """Close the underlying httpx AsyncClient."""
        await self._client.aclose()
