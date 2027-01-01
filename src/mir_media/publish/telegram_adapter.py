"""Адаптер Telegram (SPEC §23) — заготовка без подключения канала и без токена."""

from __future__ import annotations

from typing import Any, Dict

from mir_media.publish.base import PublishAdapter, SharedEvent


class TelegramPublishAdapter(PublishAdapter):
    """Будущая публикация в POSVPN News. Пока намеренно не активен."""

    platform = "telegram"

    def __init__(self, bot_token: str = "", chat_id: str = "") -> None:
        self.bot_token = (bot_token or "").strip()
        self.chat_id = (chat_id or "").strip()

    def is_ready(self) -> bool:
        # Explicitly disabled until owner connects POSVPN News
        return False

    def publish(self, event: SharedEvent) -> Dict[str, Any]:
        return {
            "ok": False,
            "platform": self.platform,
            "reason": "telegram_adapter_not_connected",
            "event_id": event.id,
            "would_use_body": "long" if event.body_long else "short",
        }
