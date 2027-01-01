"""Тесты снимков метрик 24/48/72ч, null вместо 0 и базовой линии эксперимента."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from mir_media.growth import (
    build_metric_snapshot,
    compare_same_age,
    nullable_metrics,
    post_analytics_row,
    snapshot_slot,
)
from mir_media.models import PublishedPostRecord


def _rec(**kwargs) -> PublishedPostRecord:
    base = dict(
        id="p1",
        idempotency_key="k1",
        media_id="m1",
        permalink="https://www.threads.net/@m1r_news/post/x",
        rubric="ai_news",
        title="t",
        text="текст",
        source_url="https://example.org/a",
        source_name="ex",
        published_at=datetime.now(timezone.utc).isoformat(),
        published_local_hour=12,
        format_name="release_brief",
        content_hash="h",
        dry_run=False,
    )
    base.update(kwargs)
    return PublishedPostRecord(**base)


def test_nullable_metrics_missing_keys_are_null_not_zero():
    out = nullable_metrics({"views": 10, "likes": 0})
    assert out["views"] == 10
    assert out["likes"] == 0
    assert out["replies"] is None
    assert out["unique_viewers"] is None
    assert out["follows_from_post"] is None


def test_snapshot_slot_by_age():
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    assert snapshot_slot((now - timedelta(hours=10)).isoformat(), now=now) is None
    assert snapshot_slot((now - timedelta(hours=30)).isoformat(), now=now) == "h24"
    assert snapshot_slot((now - timedelta(hours=50)).isoformat(), now=now) == "h48"
    assert snapshot_slot((now - timedelta(hours=80)).isoformat(), now=now) == "h72"


def test_post_row_keeps_null_and_flags():
    rec = _rec(
        metrics={"views": 58, "likes": None, "replies": None, "reposts": None, "quotes": None, "shares": None},
        metric_snapshots={"h24": build_metric_snapshot({"views": 40, "likes": 0, "replies": None, "reposts": None, "quotes": None, "shares": None}, "t")},
        has_discussion_question=True,
        has_subscribe_cta=False,
        topic_tag="ИИ",
        media_kind="image",
    )
    row = post_analytics_row(rec)
    assert row["permalink"].startswith("https://")
    assert row["has_discussion_question"] is True
    assert row["views_h24"] == 40
    assert row["views_h48"] is None
    assert row["unique_viewers"] is None
    assert row["metrics"]["likes"] is None


def test_same_age_comparison_uses_baseline_and_avoids_overclaim():
    now = datetime.now(timezone.utc)
    posts = [
        _rec(
            id="a",
            rubric="ai_tools",
            media_kind="image",
            published_at=(now - timedelta(hours=50)).isoformat(),
            metric_snapshots={"h48": {"views": 40, "interactions": 2, "engagement_rate": 0.05}},
        ),
        _rec(
            id="b",
            rubric="good_news",
            media_kind="text",
            published_at=(now - timedelta(hours=50)).isoformat(),
            metric_snapshots={"h48": {"views": 8, "interactions": 0, "engagement_rate": 0.0}},
        ),
    ]
    cmp = compare_same_age(posts, age_hours=48, baseline={"views": 81, "interactions": 0})
    assert cmp["posts_compared"] == 2
    assert cmp["baseline"]["views"] == 81
    assert "маленькая" in cmp["sample_note"].lower()
    assert cmp["avg_views_by_rubric"]["ai_tools"] == 40.0
