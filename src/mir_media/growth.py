"""Снимки метрик 24/48/72ч, базовая линия эксперимента и сравнение постов одного возраста."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from mir_media.filtering.quality import parse_iso_utc
from mir_media.models import PublishedPostRecord

API_METRIC_KEYS = ("views", "likes", "replies", "reposts", "quotes", "shares")
# Метрики только из приложения Threads — в API всегда null
APP_ONLY_KEYS = ("unique_viewers", "follows_from_post", "non_follower_views")


def nullable_metrics(raw: Dict[str, Any]) -> Dict[str, Optional[int]]:
    """Нормализует ответ Insights: известные ключи int или null, без подстановки 0 за отсутствие."""
    out: Dict[str, Optional[int]] = {k: None for k in API_METRIC_KEYS}
    for key in API_METRIC_KEYS:
        if key not in raw:
            continue
        val = raw.get(key)
        if val is None:
            out[key] = None
        else:
            try:
                out[key] = int(val)
            except (TypeError, ValueError):
                out[key] = None
    for key in APP_ONLY_KEYS:
        out[key] = None
    return out


def interactions_from(metrics: Dict[str, Optional[int]]) -> Optional[int]:
    vals = []
    for key in ("likes", "replies", "reposts", "quotes", "shares"):
        if metrics.get(key) is None:
            continue
        vals.append(int(metrics[key] or 0))
    if not vals and all(metrics.get(k) is None for k in ("likes", "replies", "reposts", "quotes", "shares")):
        return None
    return sum(int(metrics.get(k) or 0) for k in ("likes", "replies", "reposts", "quotes", "shares"))


def engagement_rate(metrics: Dict[str, Optional[int]]) -> Optional[float]:
    views = metrics.get("views")
    inter = interactions_from(metrics)
    if views is None or inter is None:
        return None
    if views <= 0:
        return 0.0
    return round(inter / views, 4)


def snapshot_slot(published_at: str, now: Optional[datetime] = None) -> Optional[str]:
    """Возвращает h24 / h48 / h72, если пост достаточно стар для снимка."""
    dt = parse_iso_utc(published_at)
    if dt is None:
        return None
    now = now or datetime.now(timezone.utc)
    age_h = (now - dt).total_seconds() / 3600.0
    if age_h >= 72:
        return "h72"
    if age_h >= 48:
        return "h48"
    if age_h >= 24:
        return "h24"
    return None


def build_metric_snapshot(metrics: Dict[str, Optional[int]], captured_at: str) -> Dict[str, Any]:
    return {
        "captured_at": captured_at,
        "views": metrics.get("views"),
        "likes": metrics.get("likes"),
        "replies": metrics.get("replies"),
        "reposts": metrics.get("reposts"),
        "quotes": metrics.get("quotes"),
        "shares": metrics.get("shares"),
        "interactions": interactions_from(metrics),
        "engagement_rate": engagement_rate(metrics),
        "unique_viewers": None,
        "follows_from_post": None,
        "non_follower_views": None,
    }


def post_analytics_row(rec: PublishedPostRecord) -> Dict[str, Any]:
    metrics = rec.metrics or {}
    snaps = rec.metric_snapshots or {}
    return {
        "id": rec.id,
        "media_id": rec.media_id,
        "permalink": rec.permalink or None,
        "published_at": rec.published_at,
        "published_local_hour": rec.published_local_hour,
        "rubric": rec.rubric,
        "topic_tag": rec.topic_tag,
        "media_kind": rec.media_kind or "text",
        "has_discussion_question": bool(rec.has_discussion_question),
        "has_subscribe_cta": bool(rec.has_subscribe_cta),
        "metrics": {k: metrics.get(k) for k in API_METRIC_KEYS},
        "interactions": interactions_from(metrics),
        "engagement_rate": engagement_rate(metrics),
        "unique_viewers": None,
        "follows_from_post": None,
        "non_follower_views": None,
        "views_h24": (snaps.get("h24") or {}).get("views"),
        "views_h48": (snaps.get("h48") or {}).get("views"),
        "views_h72": (snaps.get("h72") or {}).get("views"),
        "snapshot_h24": snaps.get("h24"),
        "snapshot_h48": snaps.get("h48"),
        "snapshot_h72": snaps.get("h72"),
    }


def compare_same_age(
    posts: List[PublishedPostRecord],
    age_hours: int = 48,
    baseline: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Сравнивает посты, у которых есть снимок нужного возраста; не делает выводов по крошечной выборке."""
    key = f"h{int(age_hours)}"
    rows = []
    for rec in posts:
        if rec.dry_run:
            continue
        snap = (rec.metric_snapshots or {}).get(key)
        if not snap:
            continue
        rows.append(
            {
                "id": rec.id,
                "rubric": rec.rubric,
                "media_kind": rec.media_kind or "text",
                "topic_tag": rec.topic_tag,
                "published_local_hour": rec.published_local_hour,
                "has_discussion_question": rec.has_discussion_question,
                "has_subscribe_cta": rec.has_subscribe_cta,
                "views": snap.get("views"),
                "interactions": snap.get("interactions"),
                "engagement_rate": snap.get("engagement_rate"),
            }
        )

    by_rubric: Dict[str, List[Dict[str, Any]]] = {}
    by_kind: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        by_rubric.setdefault(row["rubric"], []).append(row)
        by_kind.setdefault(row["media_kind"], []).append(row)

    def _avg_views(items: List[Dict[str, Any]]) -> Optional[float]:
        vals = [int(i["views"]) for i in items if i.get("views") is not None]
        if not vals:
            return None
        return round(sum(vals) / len(vals), 2)

    sample_note = (
        "Выборка маленькая — не меняйте стратегию ежедневно."
        if len(rows) < 12
        else "Выборка достаточна для мягких рекомендаций внутри окна эксперимента."
    )
    return {
        "age_hours": age_hours,
        "posts_compared": len(rows),
        "baseline": baseline or {},
        "avg_views_by_rubric": {k: _avg_views(v) for k, v in by_rubric.items()},
        "avg_views_by_format": {k: _avg_views(v) for k, v in by_kind.items()},
        "top_posts": sorted(rows, key=lambda r: (r.get("views") is not None, r.get("views") or -1), reverse=True)[:10],
        "sample_note": sample_note,
        "rows": rows,
    }


def days_into_experiment(started_at: str, now: Optional[datetime] = None) -> Optional[float]:
    dt = parse_iso_utc(started_at)
    if dt is None:
        return None
    now = now or datetime.now(timezone.utc)
    return round((now - dt).total_seconds() / 86400.0, 2)


def experiment_due_report(started_at: str, duration_days: int = 7, now: Optional[datetime] = None) -> bool:
    age = days_into_experiment(started_at, now=now)
    return age is not None and age >= float(duration_days)
