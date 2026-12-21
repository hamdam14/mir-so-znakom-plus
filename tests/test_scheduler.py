"""Тесты планировщика: окно Europe/Moscow 07:00-23:00, интервал >=40 мин, квоты, 1 бизнес-идея, без залпа."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from mir_media.models import PublishedPostRecord, QueuedPost
from mir_media.scheduler import PublicationScheduler


def _qpost(pid: str, rubric: str, quality: float = 80.0, created_utc: str = "2026-12-21T06:00:00+00:00") -> QueuedPost:
    return QueuedPost(
        id=pid,
        idempotency_key=f"key_{pid}",
        rubric=rubric,
        text=f"Русский текст публикации {pid} с достаточной длиной для проверки планировщика.",
        source_url="https://example.org/" + pid if rubric != "business_idea" else None,
        source_name="Test",
        source_item_id=pid,
        title=f"Title {pid}",
        quality_score=quality,
        significance_score=quality,
        interest_score=quality,
        format_name="fact_story",
        created_at=created_utc,
        content_hash=f"hash_{pid}",
    )


def _pub(pid: str, rubric: str, pub_utc: str, dry_run: bool = True) -> PublishedPostRecord:
    return PublishedPostRecord(
        id=pid,
        idempotency_key=f"key_{pid}",
        media_id=f"m_{pid}",
        permalink=f"https://threads.net/t/{pid}",
        rubric=rubric,
        title=f"Title {pid}",
        text="Текст",
        source_url=None,
        source_name="Test",
        published_at=pub_utc,
        published_local_hour=10,
        format_name="fact_story",
        content_hash=f"h_{pid}",
        dry_run=dry_run,
    )


def test_outside_active_window_moscow_blocks_publishing(app_config, store) -> None:
    store.enqueue_posts([_qpost("p1", "good_news")])
    sched = PublicationScheduler(app_config, store)

    # 03:30 UTC = 06:30 Europe/Moscow (до 07:00)
    early_utc = datetime(2026, 12, 21, 3, 30, tzinfo=timezone.utc)
    dec = sched.select_next_post(now_utc=early_utc)
    assert dec.can_publish is False
    assert "outside_active_window" in dec.reason

    # 20:30 UTC = 23:30 Europe/Moscow (после 23:00)
    late_utc = datetime(2026, 12, 21, 20, 30, tzinfo=timezone.utc)
    dec2 = sched.select_next_post(now_utc=late_utc)
    assert dec2.can_publish is False


def test_emergency_stop_blocks_everything(app_config, store) -> None:
    app_config.raw["project"]["emergency_stop"] = True
    store.enqueue_posts([_qpost("p1", "good_news")])
    sched = PublicationScheduler(app_config, store)
    dec = sched.select_next_post(now_utc=datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc))
    assert dec.can_publish is False
    assert dec.reason == "emergency_stop_active"


def test_min_interval_40_minutes_enforced(app_config, store) -> None:
    # Последний пост 25 минут назад -> нельзя; 55 минут назад -> можно
    now_utc = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)  # 12:00 MSK
    store.record_published_post(_pub("prev", "good_news", (now_utc - timedelta(minutes=25)).isoformat()))
    store.enqueue_posts([_qpost("next1", "ai_news")])
    sched = PublicationScheduler(app_config, store)

    dec_blocked = sched.select_next_post(now_utc=now_utc)
    assert dec_blocked.can_publish is False
    assert "interval_cooldown" in dec_blocked.reason

    dec_ok = sched.select_next_post(now_utc=now_utc + timedelta(minutes=50))
    assert dec_ok.can_publish is True
    assert dec_ok.selected_post is not None
    assert dec_ok.selected_post.id == "next1"


def test_daily_limit_20_and_business_idea_priority(app_config, store) -> None:
    now_utc = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)  # 12:00 MSK (окно бизнес-идеи 11:00-15:00)
    store.enqueue_posts([
        _qpost("news1", "ai_news", quality=95.0),
        _qpost("biz1", "business_idea", quality=85.0),
    ])
    sched = PublicationScheduler(app_config, store)
    dec = sched.select_next_post(now_utc=now_utc)
    assert dec.can_publish is True
    assert dec.selected_post is not None
    assert dec.selected_post.rubric == "business_idea"

    # Забиваем суточный лимит 20 публикациями -> дальнейшие публикации запрещены
    for i in range(20):
        ts = datetime(2026, 12, 21, 4, 30, tzinfo=timezone.utc) + timedelta(minutes=i * 10)
        store.record_published_post(_pub(f"d{i}", "good_news", ts.isoformat()))
    dec_full = sched.select_next_post(now_utc=datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc))
    assert dec_full.can_publish is False
    assert "daily_limit_reached" in dec_full.reason


def test_stale_queue_items_expire_preventing_burst_after_outage(app_config, store) -> None:
    old_ts = (datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc) - timedelta(hours=50)).isoformat()
    store.enqueue_posts([_qpost("old1", "good_news", created_utc=old_ts)])
    sched = PublicationScheduler(app_config, store)
    dec = sched.select_next_post(now_utc=datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc))
    assert dec.can_publish is False
    queue = store.load_queue()
    assert queue[0].status == "expired"
