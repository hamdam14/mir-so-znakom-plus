"""Доменные модели данных системы «Мир со знаком плюс»."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


VALID_RUBRICS = ("good_news", "innovations", "ai_news", "business_idea")


@dataclass
class SourceConfig:
    id: str
    name: str
    type: str  # "rss" | "hn_api" | "github_api"
    url: str
    rubric_hint: str
    language: str = "en"
    priority: int = 5
    is_primary_source: bool = False
    enabled: bool = True
    params: Dict[str, Any] = field(default_factory=dict)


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
    metrics: Dict[str, int] = field(default_factory=dict)
    metrics_updated_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PublishedPostRecord":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
