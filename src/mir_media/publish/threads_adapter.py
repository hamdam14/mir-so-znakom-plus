"""Тонкая обёртка над существующим Threads API для общей модели SharedEvent."""

from __future__ import annotations

from typing import Any, Dict, Optional

from mir_media.publish.base import PublishAdapter, SharedEvent


class ThreadsPublishAdapter(PublishAdapter):
    platform = "threads"

    def __init__(self, threads_client: Optional[Any] = None, dry_run: bool = True) -> None:
        self.client = threads_client
        self.dry_run = dry_run

    def is_ready(self) -> bool:
        if self.dry_run:
            return True
        return self.client is not None and getattr(self.client, "is_configured", False)

    def publish(self, event: SharedEvent) -> Dict[str, Any]:
        if self.dry_run or self.client is None:
            return {
                "ok": True,
                "platform": self.platform,
                "dry_run": True,
                "event_id": event.id,
                "text_preview": (event.body_short or "")[:120],
            }
        # Реальная публикация остаётся в pipeline/threads_api — адаптер не дублирует обход лимитов
        return {
            "ok": False,
            "platform": self.platform,
            "reason": "use_existing_pipeline_publisher",
            "event_id": event.id,
        }
