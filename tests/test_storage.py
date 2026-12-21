"""Тесты постоянного хранилища: атомарность, восстановление, идемпотентность, бэкапы и очистка."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from mir_media.filtering.dedup import enrich_dedup_fields
from mir_media.models import NewsItem, PublishedPostRecord, QueuedPost


def test_store_enqueue_dedup_and_idempotency(store) -> None:
    p1 = QueuedPost(
        id="p1",
        idempotency_key="same_key",
        rubric="ai_news",
        text="Тестовый пост",
        source_url="https://example.org/1",
        source_name="Example",
        source_item_id="i1",
        title="Title",
        quality_score=80,
        significance_score=80,
        interest_score=80,
        format_name="release_brief",
        created_at="2026-12-21T08:00:00+00:00",
    )
    p2 = QueuedPost(**{**p1.to_dict(), "id": "p2"})
    assert store.enqueue_posts([p1, p2]) == 1

    rec = PublishedPostRecord(
        id="p1",
        idempotency_key="same_key",
        media_id="m1",
        permalink="https://threads.net/t/m1",
        rubric="ai_news",
        title="Title",
        text="Тестовый пост",
        source_url="https://example.org/1",
        source_name="Example",
        published_at="2026-12-21T09:00:00+00:00",
        published_local_hour=12,
        format_name="release_brief",
        content_hash="abc",
    )
    store.record_published_post(rec)
    store.record_published_post(rec)  # Повторная запись не должна дублироваться
    assert len(store.load_published()) == 1
    assert store.is_idempotency_key_published("same_key") is True


def test_store_backup_pruning_and_corrupt_recovery(store) -> None:
    old_iso = (datetime.now(timezone.utc) - timedelta(days=200)).replace(microsecond=0).isoformat()
    fresh_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    old_item = enrich_dedup_fields(
        NewsItem(
            id="old",
            source_id="s",
            source_name="S",
            title="Old news title",
            summary="Summary",
            url="https://example.org/old",
            canonical_url="",
            published_at=old_iso,
            fetched_at=old_iso,
            rubric_hint="good_news",
        )
    )
    fresh_item = enrich_dedup_fields(
        NewsItem(
            id="fresh",
            source_id="s",
            source_name="S",
            title="Fresh news title",
            summary="Summary",
            url="https://example.org/fresh",
            canonical_url="",
            published_at=fresh_iso,
            fetched_at=fresh_iso,
            rubric_hint="good_news",
        )
    )
    store.save_seen_items([old_item, fresh_item])
    backup_dir = store.create_daily_backup(keep_days=3)
    assert (backup_dir / "seen_items.json").exists()

    pruned = store.prune_old_records(keep_seen_days=180, keep_error_days=30)
    assert pruned["removed_seen"] == 1
    seen = store.load_seen()
    assert "fresh" in seen["items"]
    assert "old" not in seen["items"]

    # Имитируем повреждённый JSON — хранилище должно восстановиться без падения
    (store.state_dir / "errors.json").write_text("{broken json", encoding="utf-8")
    assert store.load_errors() == []
