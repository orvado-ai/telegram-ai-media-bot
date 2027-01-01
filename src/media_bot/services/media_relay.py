"""Safe media upload (zero BOT_TOKEN leak) and Telegram-limit-aware streaming delivery."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import io
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import structlog
from aiogram.exceptions import TelegramEntityTooLarge
from aiogram.types import BufferedInputFile, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from PIL import Image, ImageOps

from media_bot import USER_AGENT
from media_bot.config import Settings
from media_bot.db.models import DeliveryStatus
from media_bot.providers.base import MediaProvider, UploadUnsupportedError
from media_bot.services.send_queue import TelegramSendQueue

logger = structlog.get_logger(__name__)

# Official Telegram Bot API limits (verified against Telegram Bot API docs):
TELEGRAM_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB download from user
TELEGRAM_MAX_PHOTO_URL_BYTES = 5 * 1024 * 1024  # 5 MB photo via URL
TELEGRAM_MAX_VIDEO_URL_BYTES = 20 * 1024 * 1024  # 20 MB video via URL
TELEGRAM_MAX_PHOTO_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB multipart send_photo
TELEGRAM_MAX_FILE_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB multipart send_document / send_video

# Default 24h TTL for signed temporary relay links (never one-time, survives provider failover).
SIGNED_RELAY_TTL_SECONDS = 24 * 3600


class MediaRelayError(Exception):
    """Base error for media download, upload, or delivery."""


class FileTooLargeForDownloadError(MediaRelayError):
    """Raised when a user uploads a file exceeding Telegram's 20 MB Bot API download limit."""


class I2VUnavailableError(MediaRelayError):
    """Raised when Orvado /v1/uploads is unavailable and no S3/PUBLIC_BASE_URL fallback is configured."""


@dataclass(slots=True, frozen=True)
class DeliveryOutcome:
    """Result of delivering a finished image or video to a Telegram chat."""

    delivery_status: DeliveryStatus
    telegram_file_id: str | None = None
    size_bytes: int | None = None
    used_document: bool = False


def strip_exif_to_jpeg(raw_bytes: bytes, *, quality: int = 90, max_dimension: int = 2048) -> bytes:
    """Decode an image, apply EXIF orientation, strip metadata, and re-encode as clean JPEG."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        if max(img.size) > max_dimension:
            img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()


class MediaRelay:
    """Handles EXIF-stripped reference uploads (never leaking BOT_TOKEN) and safe streaming delivery."""

    def __init__(
        self,
        *,
        provider: MediaProvider,
        settings: Settings,
        send_queue: TelegramSendQueue,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._provider = provider
        self._settings = settings
        self._send_queue = send_queue
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0),
        )
        self._i2v_uploads_supported: bool | None = None
        self._settings.media_temp_dir.mkdir(parents=True, exist_ok=True)

    @property
    def i2v_supported(self) -> bool:
        """Return False only if /v1/uploads returned 404/501 and no fallback is configured."""
        if self._i2v_uploads_supported is not False:
            return True
        return self._has_s3_fallback() or self._has_public_relay_fallback()

    def _has_s3_fallback(self) -> bool:
        return bool(
            self._settings.s3_endpoint_url
            and self._settings.s3_bucket
            and self._settings.s3_access_key_id
            and self._settings.s3_secret_access_key
        )

    def _has_public_relay_fallback(self) -> bool:
        return bool(self._settings.public_base_url and self._settings.media_relay_secret)

    async def download_telegram_image(self, bot: Any, telegram_file_id: str) -> bytes:
        """Download user photo from Telegram (max 20 MB), strip EXIF, and return clean JPEG bytes."""
        tg_file = await bot.get_file(telegram_file_id)
        file_size = getattr(tg_file, "file_size", None)
        if file_size is not None and int(file_size) > TELEGRAM_MAX_DOWNLOAD_BYTES:
            raise FileTooLargeForDownloadError(
                f"Input file exceeds Telegram's 20 MB Bot API limit ({file_size} bytes)."
            )

        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=buf)
        raw = buf.getvalue()
        if len(raw) > TELEGRAM_MAX_DOWNLOAD_BYTES:
            raise FileTooLargeForDownloadError("Downloaded file exceeded 20 MB limit.")

        try:
            return strip_exif_to_jpeg(raw)
        except Exception as exc:
            raise MediaRelayError(f"Unsupported or corrupted input image: {exc}") from exc

    async def prepare_i2v_image_url(self, bot: Any, telegram_file_id: str) -> str:
        """Upload user photo to Orvado /v1/uploads (or fallback) so BOT_TOKEN is never exposed."""
        jpeg_bytes = await self.download_telegram_image(bot, telegram_file_id)
        filename = f"frame-{uuid.uuid4().hex[:12]}.jpg"

        # Primary path: Orvado POST /v1/uploads (24h signed URL, zero external infra!)
        try:
            upload = await self._provider.upload_media(jpeg_bytes, filename, "image/jpeg")
            self._i2v_uploads_supported = True
            return upload.url
        except UploadUnsupportedError:
            self._i2v_uploads_supported = False
            logger.warning("orvado_uploads_endpoint_unavailable_checking_fallback")

        # Fallback 1: S3 / R2 presigned URL (24h TTL)
        if self._has_s3_fallback():
            return self._upload_to_s3(jpeg_bytes, filename)

        # Fallback 2: Self-hosted HMAC-signed relay URL (24h TTL, multi-read safe)
        if self._has_public_relay_fallback():
            return self._save_to_signed_local_relay(jpeg_bytes, filename)

        raise I2VUnavailableError(
            "Image-to-Video requires Orvado /v1/uploads or configured S3 / PUBLIC_BASE_URL. "
            "Telegram file URLs are never forwarded directly to avoid leaking BOT_TOKEN."
        )

    def _upload_to_s3(self, data: bytes, filename: str) -> str:
        try:
            import boto3
        except ImportError as exc:
            raise I2VUnavailableError(
                "S3 fallback configured but optional dependency 'boto3' is not installed."
            ) from exc

        client = boto3.client(
            "s3",
            endpoint_url=self._settings.s3_endpoint_url,
            aws_access_key_id=self._settings.s3_access_key_id.get_secret_value(),
            aws_secret_access_key=self._settings.s3_secret_access_key.get_secret_value(),
            region_name=self._settings.s3_region,
        )
        key = f"media-bot-i2v/{filename}"
        client.put_object(
            Bucket=self._settings.s3_bucket,
            Key=key,
            Body=data,
            ContentType="image/jpeg",
        )
        if self._settings.s3_public_base_url:
            return f"{self._settings.s3_public_base_url.rstrip('/')}/{key}"
        return str(
            client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self._settings.s3_bucket, "Key": key},
                ExpiresIn=SIGNED_RELAY_TTL_SECONDS,
            )
        )

    def _save_to_signed_local_relay(self, data: bytes, filename: str) -> str:
        assert self._settings.public_base_url is not None
        assert self._settings.media_relay_secret is not None
        relay_dir = self._settings.media_temp_dir / "relay"
        relay_dir.mkdir(parents=True, exist_ok=True)
        path = relay_dir / filename
        path.write_bytes(data)

        exp = int(time.time()) + SIGNED_RELAY_TTL_SECONDS
        sig = hmac.new(
            self._settings.media_relay_secret.get_secret_value().encode(),
            f"{filename}:{exp}".encode(),
            hashlib.sha256,
        ).hexdigest()
        base = self._settings.public_base_url.rstrip("/")
        return f"{base}/media/tmp/{filename}?exp={exp}&sig={sig}"

    async def deliver_image_bytes(
        self,
        *,
        bot: Any,
        chat_id: int,
        image_bytes: bytes,
        caption: str,
        filename: str = "image.jpg",
    ) -> DeliveryOutcome:
        """Deliver in-memory image bytes (e.g. b64_json fallback) respecting 10 MB / 50 MB limits."""
        payload = image_bytes
        if len(payload) > TELEGRAM_MAX_PHOTO_UPLOAD_BYTES:
            with contextlib.suppress(Exception):
                payload = strip_exif_to_jpeg(payload, quality=88, max_dimension=4096)

        if len(payload) <= TELEGRAM_MAX_PHOTO_UPLOAD_BYTES:
            msg = await self._send_queue.execute(
                chat_id,
                lambda: bot.send_photo(
                    chat_id=chat_id,
                    photo=BufferedInputFile(payload, filename=filename),
                    caption=caption,
                ),
                op_name="send_photo_bytes",
            )
            file_id = msg.photo[-1].file_id if getattr(msg, "photo", None) else None
            return DeliveryOutcome(
                delivery_status=DeliveryStatus.DELIVERED,
                telegram_file_id=file_id,
                size_bytes=len(payload),
            )

        if len(payload) <= TELEGRAM_MAX_FILE_UPLOAD_BYTES:
            msg = await self._send_queue.execute(
                chat_id,
                lambda: bot.send_document(
                    chat_id=chat_id,
                    document=BufferedInputFile(payload, filename=filename),
                    caption=caption,
                ),
                op_name="send_document_bytes",
            )
            file_id = msg.document.file_id if getattr(msg, "document", None) else None
            return DeliveryOutcome(
                delivery_status=DeliveryStatus.DELIVERED,
                telegram_file_id=file_id,
                size_bytes=len(payload),
                used_document=True,
            )

        return DeliveryOutcome(delivery_status=DeliveryStatus.FAILED, size_bytes=len(payload))

    async def deliver_from_url(
        self,
        *,
        bot: Any,
        chat_id: int,
        modality: str,
        result_url: str,
        caption: str,
        link_button_text: str,
        link_expiry_notice: str,
    ) -> DeliveryOutcome:
        """Stream media to disk with a hard 50 MB cap; send natively or fall back to download button."""
        tmp_path = self._settings.media_temp_dir / f"dl-{uuid.uuid4().hex}"
        try:
            downloaded_size, content_type, too_large = await self._stream_download_bounded(
                result_url, tmp_path, max_bytes=TELEGRAM_MAX_FILE_UPLOAD_BYTES
            )
            if too_large:
                logger.info(
                    "media_exceeds_50mb_sending_link",
                    chat_id=chat_id,
                    modality=modality,
                    size_bytes=downloaded_size,
                )
                await self._send_download_link(
                    bot=bot,
                    chat_id=chat_id,
                    result_url=result_url,
                    caption=caption,
                    button_text=link_button_text,
                    expiry_notice=link_expiry_notice,
                )
                return DeliveryOutcome(
                    delivery_status=DeliveryStatus.LINK_SENT,
                    size_bytes=downloaded_size,
                )

            if modality == "image":
                return await self._deliver_downloaded_image(
                    bot=bot,
                    chat_id=chat_id,
                    tmp_path=tmp_path,
                    size_bytes=downloaded_size,
                    content_type=content_type,
                    result_url=result_url,
                    caption=caption,
                    link_button_text=link_button_text,
                    link_expiry_notice=link_expiry_notice,
                )

            return await self._deliver_downloaded_video(
                bot=bot,
                chat_id=chat_id,
                tmp_path=tmp_path,
                size_bytes=downloaded_size,
                result_url=result_url,
                caption=caption,
                link_button_text=link_button_text,
                link_expiry_notice=link_expiry_notice,
            )
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass

    async def _stream_download_bounded(
        self, url: str, dest_path: Path, *, max_bytes: int
    ) -> tuple[int, str, bool]:
        """Stream a URL to dest_path, aborting cleanly if size exceeds max_bytes."""
        total = 0
        async with self._http.stream("GET", url) as resp:
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            declared_len = resp.headers.get("content-length")
            if declared_len and declared_len.isdigit() and int(declared_len) > max_bytes:
                return int(declared_len), content_type, True

            with dest_path.open("wb") as fh:
                async for chunk in resp.aiter_bytes(chunk_size=128 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        return total, content_type, True
                    fh.write(chunk)
        return total, content_type, False

    async def _deliver_downloaded_image(
        self,
        *,
        bot: Any,
        chat_id: int,
        tmp_path: Path,
        size_bytes: int,
        content_type: str,
        result_url: str,
        caption: str,
        link_button_text: str,
        link_expiry_notice: str,
    ) -> DeliveryOutcome:
        upload_path = tmp_path
        converted_path: Path | None = None
        final_size = size_bytes

        # Default to JPEG for large PNGs (e.g. Nano Banana 3 high-res PNGs) so Telegram send_photo succeeds.
        if content_type == "image/png" or final_size > TELEGRAM_MAX_PHOTO_UPLOAD_BYTES:
            try:
                jpeg_bytes = strip_exif_to_jpeg(
                    tmp_path.read_bytes(), quality=90, max_dimension=4096
                )
                converted_path = tmp_path.with_suffix(".jpg")
                converted_path.write_bytes(jpeg_bytes)
                upload_path = converted_path
                final_size = len(jpeg_bytes)
            except Exception:
                pass

        try:
            if final_size <= TELEGRAM_MAX_PHOTO_UPLOAD_BYTES:
                msg = await self._send_queue.execute(
                    chat_id,
                    lambda: bot.send_photo(
                        chat_id=chat_id,
                        photo=FSInputFile(upload_path, filename="generated.jpg"),
                        caption=caption,
                    ),
                    op_name="send_photo",
                )
                file_id = msg.photo[-1].file_id if getattr(msg, "photo", None) else None
                return DeliveryOutcome(
                    delivery_status=DeliveryStatus.DELIVERED,
                    telegram_file_id=file_id,
                    size_bytes=final_size,
                )

            msg = await self._send_queue.execute(
                chat_id,
                lambda: bot.send_document(
                    chat_id=chat_id,
                    document=FSInputFile(upload_path, filename="generated.jpg"),
                    caption=caption,
                ),
                op_name="send_document_image",
            )
            file_id = msg.document.file_id if getattr(msg, "document", None) else None
            return DeliveryOutcome(
                delivery_status=DeliveryStatus.DELIVERED,
                telegram_file_id=file_id,
                size_bytes=final_size,
                used_document=True,
            )
        except TelegramEntityTooLarge:
            await self._send_download_link(
                bot=bot,
                chat_id=chat_id,
                result_url=result_url,
                caption=caption,
                button_text=link_button_text,
                expiry_notice=link_expiry_notice,
            )
            return DeliveryOutcome(
                delivery_status=DeliveryStatus.LINK_SENT,
                size_bytes=final_size,
            )
        finally:
            if converted_path and converted_path.exists():
                with contextlib.suppress(OSError):
                    converted_path.unlink()

    async def _deliver_downloaded_video(
        self,
        *,
        bot: Any,
        chat_id: int,
        tmp_path: Path,
        size_bytes: int,
        result_url: str,
        caption: str,
        link_button_text: str,
        link_expiry_notice: str,
    ) -> DeliveryOutcome:
        try:
            msg = await self._send_queue.execute(
                chat_id,
                lambda: bot.send_video(
                    chat_id=chat_id,
                    video=FSInputFile(tmp_path, filename="generated.mp4"),
                    caption=caption,
                    supports_streaming=True,
                ),
                op_name="send_video",
            )
            file_id = msg.video.file_id if getattr(msg, "video", None) else None
            return DeliveryOutcome(
                delivery_status=DeliveryStatus.DELIVERED,
                telegram_file_id=file_id,
                size_bytes=size_bytes,
            )
        except TelegramEntityTooLarge:
            await self._send_download_link(
                bot=bot,
                chat_id=chat_id,
                result_url=result_url,
                caption=caption,
                button_text=link_button_text,
                expiry_notice=link_expiry_notice,
            )
            return DeliveryOutcome(
                delivery_status=DeliveryStatus.LINK_SENT,
                size_bytes=size_bytes,
            )

    async def _send_download_link(
        self,
        *,
        bot: Any,
        chat_id: int,
        result_url: str,
        caption: str,
        button_text: str,
        expiry_notice: str,
    ) -> None:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=button_text, url=result_url)]]
        )
        full_text = f"{caption}\n\n{expiry_notice}"
        await self._send_queue.execute(
            chat_id,
            lambda: bot.send_message(chat_id=chat_id, text=full_text, reply_markup=kb),
            op_name="send_download_link",
        )

    @staticmethod
    def decode_b64_image(b64_data: str) -> bytes:
        """Decode base64 image payload safely."""
        return base64.b64decode(b64_data)

    async def aclose(self) -> None:
        """Close owned HTTP client."""
        if self._owns_client:
            await self._http.aclose()
