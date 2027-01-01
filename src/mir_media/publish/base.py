"""Общая база событий и интерфейс адаптеров публикации (SPEC §23)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class SharedEvent:
    """Единая карточка события до адаптации под площадку."""

    id: str
    rubric: str
    title: str
    body_short: str  # Threads ≤500
    body_long: str = ""  # будущий Telegram / расширенный формат
    source_url: str = ""
    source_name: str = ""
    event_date: Optional[str] = None
    topic_tag: Optional[str] = None
    media_items: List[Dict[str, Any]] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)


class PublishAdapter(ABC):
    platform: str

    @abstractmethod
    def publish(self, event: SharedEvent) -> Dict[str, Any]:
        """Публикует событие или возвращает dry-run результат. Не обходит лимиты платформы."""

    @abstractmethod
    def is_ready(self) -> bool:
        """True, если адаптер сконфигурирован и можно публиковать."""
