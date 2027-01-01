"""Shared pytest fixtures for real file-backed SQLite WAL tests and fake Telegram Bot."""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from PIL import Image
from pydantic import SecretStr

from media_bot.config import BotMode, RefundSpentPolicy, Settings
from media_bot.db.session import Database
from media_bot.providers.base import ModelPricingInfo, PricingCatalog
from media_bot.services.ledger import LedgerService
from media_bot.services.moderation import ModerationService
from media_bot.services.send_queue import TelegramSendQueue

FAKE_BOT_TOKEN = "123456789:AAFakeSecretTelegramBotTokenForTestsXYZ"
FAKE_ORVADO_KEY = "sk-orvado-secret-key-for-tests-99999"


def make_test_jpeg_bytes(size: tuple[int, int] = (64, 64)) -> bytes:
    """Create a minimal valid JPEG in memory for I2V / Edit tests."""
    img = Image.new("RGB", size, color=(40, 120, 220))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


@dataclass
class FakeFileObj:
    file_path: str
    file_size: int


@dataclass
class FakeMediaObj:
    file_id: str


@dataclass
class FakeSentMessage:
    message_id: int = 1
    photo: list[FakeMediaObj] = field(default_factory=list)
    document: FakeMediaObj | None = None
    video: FakeMediaObj | None = None
    text: str | None = None
    reply_markup: Any = None


class FakeTelegramBot:
    """Controllable async double for aiogram.Bot supporting downloads, uploads, refunds, and 429 injection."""

    def __init__(self, *, download_bytes: bytes | None = None, download_size: int | None = None) -> None:
        self.download_bytes = download_bytes or make_test_jpeg_bytes()
        self.download_size = download_size if download_size is not None else len(self.download_bytes)
        self.sent_videos: list[dict[str, Any]] = []
        self.sent_photos: list[dict[str, Any]] = []
        self.sent_documents: list[dict[str, Any]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.refund_calls: list[tuple[int, str]] = []
        self.refund_should_succeed: bool = True
        self.refund_exception: Exception | None = None
        self.send_video_side_effects: list[Exception | None] = []
        self.send_photo_side_effects: list[Exception | None] = []
        self._msg_seq = 100

    async def get_file(self, file_id: str) -> FakeFileObj:
        return FakeFileObj(file_path=f"photos/{file_id}.jpg", file_size=self.download_size)

    async def download_file(self, file_path: str, destination: io.BytesIO) -> None:
        destination.write(self.download_bytes)

    async def send_video(self, *, chat_id: int, video: Any, caption: str = "", **kwargs: Any) -> FakeSentMessage:
        if self.send_video_side_effects:
            eff = self.send_video_side_effects.pop(0)
            if eff is not None:
                raise eff
        self._msg_seq += 1
        fid = f"tg_video_{self._msg_seq}"
        self.sent_videos.append({"chat_id": chat_id, "caption": caption, "file_id": fid})
        return FakeSentMessage(message_id=self._msg_seq, video=FakeMediaObj(file_id=fid))

    async def send_photo(self, *, chat_id: int, photo: Any, caption: str = "", **kwargs: Any) -> FakeSentMessage:
        if self.send_photo_side_effects:
            eff = self.send_photo_side_effects.pop(0)
            if eff is not None:
                raise eff
        self._msg_seq += 1
        fid = f"tg_photo_{self._msg_seq}"
        self.sent_photos.append({"chat_id": chat_id, "caption": caption, "file_id": fid})
        return FakeSentMessage(message_id=self._msg_seq, photo=[FakeMediaObj(file_id=fid)])

    async def send_document(self, *, chat_id: int, document: Any, caption: str = "", **kwargs: Any) -> FakeSentMessage:
        self._msg_seq += 1
        fid = f"tg_doc_{self._msg_seq}"
        self.sent_documents.append({"chat_id": chat_id, "caption": caption, "file_id": fid})
        return FakeSentMessage(message_id=self._msg_seq, document=FakeMediaObj(file_id=fid))

    async def send_message(self, *, chat_id: int, text: str, reply_markup: Any = None, **kwargs: Any) -> FakeSentMessage:
        self._msg_seq += 1
        self.sent_messages.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return FakeSentMessage(message_id=self._msg_seq, text=text, reply_markup=reply_markup)

    async def edit_message_text(
        self, *, chat_id: int, message_id: int, text: str, reply_markup: Any = None, **kwargs: Any
    ) -> FakeSentMessage:
        self.edited_messages.append({"chat_id": chat_id, "message_id": message_id, "text": text})
        return FakeSentMessage(message_id=message_id, text=text)

    async def refund_star_payment(self, user_id: int, telegram_payment_charge_id: str) -> bool:
        self.refund_calls.append((user_id, telegram_payment_charge_id))
        if self.refund_exception is not None:
            raise self.refund_exception
        return self.refund_should_succeed

    async def get_star_transactions(self, offset: int | None = None, limit: int | None = None) -> Any:
        return type("Txs", (), {"transactions": []})()


def sample_pricing_catalog(fetched_at: datetime | None = None) -> PricingCatalog:
    """Build a realistic Orvado /v1/pricing snapshot with all 4 flagship v1.0 models."""
    ts = fetched_at or datetime.now(UTC)
    return PricingCatalog(
        fetched_at=ts,
        updated_at=ts.isoformat(),
        models={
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
        },
    )


@pytest.fixture
def make_settings(tmp_path: Path):
    """Factory creating isolated Settings backed by a temporary SQLite WAL file."""

    def _factory(**overrides: Any) -> Settings:
        db_file = tmp_path / "test_bot.db"
        defaults: dict[str, Any] = {
            "bot_token": SecretStr(FAKE_BOT_TOKEN),
            "orvado_api_key": SecretStr(FAKE_ORVADO_KEY),
            "orvado_base_url": "https://orvado.dev/v1",
            "bot_mode": BotMode.COMMERCIAL,
            "allowed_user_ids": [1001],
            "admin_user_ids": [9999],
            "database_url": f"sqlite+aiosqlite:///{db_file}",
            "media_temp_dir": tmp_path / "tmp",
            "markup_bps": 15000,
            "stars_usd_rate": 0.013,
            "refund_spent_policy": RefundSpentPolicy.REJECT,
            "max_concurrent_jobs_per_user": 3,
            "new_user_daily_limit_micro_usd": 50_000_000,
        }
        defaults.update(overrides)
        return Settings(**defaults)

    return _factory


@pytest_asyncio.fixture
async def db_and_services(make_settings):
    """Real file-backed SQLite WAL database + LedgerService + ModerationService."""
    settings = make_settings()
    db = Database(settings.database_url, busy_timeout_ms=5000)
    await db.init_models()
    ledger = LedgerService(db, settings)
    moderation = ModerationService(db, settings)

    async def _noop_sleep(_seconds: float) -> None:
        return None

    send_queue = TelegramSendQueue(min_interval_per_chat_seconds=0.0, sleep_fn=_noop_sleep)
    try:
        yield settings, db, ledger, moderation, send_queue
    finally:
        await db.close()
