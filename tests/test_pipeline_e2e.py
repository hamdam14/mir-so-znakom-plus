"""Сквозной тест полного цикла pipeline: сбор -> фильтр -> генерация -> публикация -> перезапуск без дублей."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

from mir_media.filtering.dedup import enrich_dedup_fields
from mir_media.models import NewsItem
from mir_media.pipeline import MediaPipeline


def test_full_pipeline_cycle_dry_run_no_double_publish_on_restart(app_config, store) -> None:
    now_utc = datetime.now(timezone.utc).replace(hour=9, minute=0, second=0, microsecond=0)
    published_at = (now_utc.replace(hour=7)).isoformat()
    fetched_at = (now_utc.replace(hour=8, minute=55)).isoformat()
    fake_items = [
        enrich_dedup_fields(
            NewsItem(
                id="f1",
                source_id="nasa_news",
                source_name="NASA News Releases",
                title="NASA unveils breakthrough autonomous lunar rover solar power system",
                summary="Engineers tested a durable solar power array designed to operate through harsh lunar conditions.",
                url="https://www.nasa.gov/lunar-solar-test",
                canonical_url="",
                published_at=published_at,
                fetched_at=fetched_at,
                rubric_hint="innovations",
                source_priority=10,
                is_primary_source=True,
            )
        ),
    ]

    pipeline = MediaPipeline(app_config, store=store)
    with patch.object(pipeline.collector, "collect_all", return_value=(fake_items, {"total_sources": 1, "ok_sources": 1, "failed_sources": 0, "items_collected": 1})), \
         patch("mir_media.pipeline.verify_source_url_live", return_value=(True, "HTTP 200")):
        res1 = pipeline.run_full_cycle(now_utc=now_utc)

    assert res1["dry_run"] is True
    assert res1["collect_and_enqueue"]["generated_news_posts"] == 1
    assert res1["collect_and_enqueue"]["business_idea_generated"] is True
    assert res1["publish"]["published"] is True
    assert res1["publish"]["dry_run"] is True
    first_media_id = res1["publish"]["media_id"]

    # Немедленный перезапуск системы:
    # 1) Новость уже в seen_items -> не дублируется
    # 2) Интервал 40 минут не прошёл -> второй пост не публикуется
    # 3) Опубликованный пост не публикуется повторно
    pipeline2 = MediaPipeline(app_config, store=store)
    with patch.object(pipeline2.collector, "collect_all", return_value=(fake_items, {"total_sources": 1, "ok_sources": 1, "failed_sources": 0, "items_collected": 1})), \
         patch("mir_media.pipeline.verify_source_url_live", return_value=(True, "HTTP 200")):
        res2 = pipeline2.run_full_cycle(now_utc=now_utc)

    assert res2["collect_and_enqueue"]["duplicates_skipped"] == 1
    assert res2["collect_and_enqueue"]["generated_news_posts"] == 0
    assert res2["collect_and_enqueue"]["business_idea_generated"] is False
    assert res2["publish"]["published"] is False
    assert "interval_cooldown" in res2["publish"]["reason"]
    # DRY_RUN строго изолирован: реальный published.json остаётся пустым, симуляция в dry_run_published.json
    assert len(store.load_published(dry_run=False)) == 0
    dry_published = store.load_published(dry_run=True)
    assert len(dry_published) == 1
    assert dry_published[0].media_id == first_media_id
