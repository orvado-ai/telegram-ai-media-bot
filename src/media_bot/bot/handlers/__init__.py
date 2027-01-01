"""Bot command and callback routers."""

from media_bot.bot.handlers.admin import router as admin_router
from media_bot.bot.handlers.billing import router as billing_router
from media_bot.bot.handlers.common import router as common_router
from media_bot.bot.handlers.media import router as media_router

__all__ = ["admin_router", "billing_router", "common_router", "media_router"]
