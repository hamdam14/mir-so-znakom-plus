"""Независимые адаптеры публикации (Threads сейчас, Telegram позже — SPEC §23)."""

from mir_media.publish.base import PublishAdapter, SharedEvent
from mir_media.publish.threads_adapter import ThreadsPublishAdapter
from mir_media.publish.telegram_adapter import TelegramPublishAdapter

__all__ = [
    "PublishAdapter",
    "SharedEvent",
    "ThreadsPublishAdapter",
    "TelegramPublishAdapter",
]
