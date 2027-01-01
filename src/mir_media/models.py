"""Доменные модели данных системы «Мир со знаком плюс»."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


# M1R NEWS 2.0 — docs/M1R_NEWS_2_0_SPEC.md §2
VALID_RUBRICS = (
    "viral_news",
    "ai_news",
    "business_news",
    "ai_tools",
    "entertainment",
    "good_news",
    "business_idea",
)
VALID_MEDIA_KINDS = ("text", "image", "video", "carousel")


@dataclass
class MediaAsset:
    """Проверенный медиафайл с обязательными метаданными лицензии и первоисточника."""

    kind: str  # "image" | "video" | "brand_card"
    url: str  # Публичный HTTPS URL (или локальный путь в DRY_RUN превью)
    license_name: str  # e.g. "Public Domain (NASA)", "CC BY-SA 3.0 IGO (ESA)", "CC BY 4.0", "Original (M1R NEWS)"
    license_url: str = ""
    source_credit: str = ""
    mime_type: str = "image/png"
    width: int = 0
    height: int = 0
    size_bytes: int = 0
    duration_seconds: Optional[float] = None
    local_path: Optional[str] = None
    verified: bool = False
    is_cta_slide: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MediaAsset":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class SourceConfig:
    id: str
    name: str
    type: str  # "rss" | "hn_api" | "github_api" | "telegram_candidate"
    url: str
    rubric_hint: str
    language: str = "en"
    priority: int = 5
    is_primary_source: bool = False
    enabled: bool = True
    params: Dict[str, Any] = field(default_factory=dict)
    # M1R NEWS 2.0 §9 — каталог источника
    topics: List[str] = field(default_factory=list)
    fetch_method: str = "rss"
    availability: str = "active"  # active | unavailable | disabled
    terms_notes: str = ""
    reliability: float = 0.7


@dataclass
class NewsItem:
    id: str
    source_id: str
    source_name: str
    title: str
    summary: str
    url: str
    canonical_url: str
    published_at: str  # ISO 8601 UTC
    fetched_at: str  # ISO 8601 UTC
    rubric_hint: str
    language: str = "en"
    source_priority: int = 5
    is_primary_source: bool = False
    content_hash: str = ""
    simhash: int = 0
    tokens: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "NewsItem":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class FilterAssessment:
    item_id: str
    accepted: bool
    rubric: str
    significance_score: float
    interest_score: float
    quality_score: float
    evidence_level: str = "confirmed"  # confirmed | early_research | unverified
    caution_note: str = ""
    reject_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class QueuedPost:
    id: str
    idempotency_key: str
    rubric: str
    text: str
    source_url: Optional[str]
    source_name: str
    source_item_id: Optional[str]
    title: str
    quality_score: float
    significance_score: float
    interest_score: float
    format_name: str
    created_at: str  # ISO 8601 UTC
    status: str = "queued"  # queued | container_created | published | expired | failed | dry_run
    creation_id: Optional[str] = None
    published_media_id: Optional[str] = None
    permalink: Optional[str] = None
    published_at: Optional[str] = None
    content_hash: str = ""
    attempts: int = 0
    last_error: str = ""
    is_sponsored: bool = False
    disclosure_label: str = ""
    partner_id: Optional[str] = None
    topic_tag: Optional[str] = None
    event_date: Optional[str] = None
    editorial_score: Optional[float] = None
    editorial_notes: str = ""
    # M1R NEWS 2.0: text | image | video | carousel (карусель — только реальные кадры)
    media_kind: str = "text"
    media_items: List[Dict[str, Any]] = field(default_factory=list)
    has_discussion_question: bool = False
    has_subscribe_cta: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "QueuedPost":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class PublishedPostRecord:
    id: str
    idempotency_key: str
    media_id: str
    permalink: str
    rubric: str
    title: str
    text: str
    source_url: Optional[str]
    source_name: str
    published_at: str  # ISO 8601 UTC
    published_local_hour: int
    format_name: str
    content_hash: str
    dry_run: bool = False
    is_sponsored: bool = False
    partner_id: Optional[str] = None
    # Официальные метрики Threads; отсутствующие ключи — null, не 0
    metrics: Dict[str, Optional[int]] = field(default_factory=dict)
    metrics_updated_at: Optional[str] = None
    # Снимки views/взаимодействий примерно через 24 / 48 / 72 часа после публикации
    metric_snapshots: Dict[str, Any] = field(default_factory=dict)
    media_kind: str = "text"
    media_items: List[Dict[str, Any]] = field(default_factory=list)
    topic_tag: Optional[str] = None
    has_discussion_question: bool = False
    has_subscribe_cta: bool = False
    # API не отдаёт unique viewers / follows с поста — явно null
    unique_viewers: Optional[int] = None
    follows_from_post: Optional[int] = None
    non_follower_views: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PublishedPostRecord":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
