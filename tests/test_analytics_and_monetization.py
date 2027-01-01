"""Тесты недельной аналитики/адаптации квот и опциональной монетизации."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

from mir_media.analytics import AnalyticsEngine
from mir_media.models import PublishedPostRecord
from mir_media.monetization import MonetizationManager
from mir_media.notifications import AlertNotifier


def _add_posts(store, rubric: str, count: int, likes: int, views: int) -> None:
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    for i in range(count):
        rec = PublishedPostRecord(
            id=f"{rubric}_{i}",
            idempotency_key=f"k_{rubric}_{i}",
            media_id=f"m_{rubric}_{i}",
            permalink="https://threads.net/t/1",
            rubric=rubric,
            title="Title",
            text="Text",
            source_url=None,
            source_name="Src",
            published_at=now_iso,
            published_local_hour=10 + (i % 6),
            format_name="fact_story",
            content_hash=f"h_{rubric}_{i}",
            dry_run=False,
            metrics={"views": views, "likes": likes, "replies": 2, "reposts": 1, "quotes": 0, "shares": 1},
        )
        store.record_published_post(rec)


def test_weekly_adaptation_waits_for_sufficient_data_then_adjusts_gently(app_config, store) -> None:
    engine = AnalyticsEngine(app_config, store)

    # Во время эксперимента роста квоты заморожены — проверка адаптации отдельно
    app_config.raw.setdefault("analytics", {}).setdefault("growth_experiment", {})["enabled"] = False
    app_config.raw["analytics"]["growth_experiment"]["freeze_quota_adaptation"] = False
    # Даём пространство для мягкого сдвига ±1 после эксперимента
    for rubric in ("ai_news", "ai_tools", "good_news", "viral_news", "business_news", "entertainment"):
        app_config.raw["rubrics"][rubric]["max_daily_limit"] = int(app_config.raw["rubrics"][rubric]["daily_limit"]) + 1
        app_config.raw["rubrics"][rubric]["min_daily_limit"] = max(1, int(app_config.raw["rubrics"][rubric]["daily_limit"]) - 1)
    app_config.raw["schedule"]["max_posts_per_day"] = 22

    # Мало данных -> квоты НЕ меняются
    _add_posts(store, "ai_news", 3, likes=100, views=5000)
    snap_small = engine.run_weekly_adaptation()
    assert snap_small["new_quotas"] == snap_small["previous_quotas"]
    assert "Недостаточно данных" in snap_small["note"]

    # Добираем достаточную выборку (>=10 на каждую регулируемую рубрику)
    _add_posts(store, "ai_news", 10, likes=80, views=3000)
    _add_posts(store, "ai_tools", 10, likes=70, views=2500)
    _add_posts(store, "good_news", 10, likes=40, views=1500)
    _add_posts(store, "viral_news", 10, likes=10, views=400)
    _add_posts(store, "business_news", 10, likes=30, views=900)
    _add_posts(store, "entertainment", 10, likes=25, views=800)
    _add_posts(store, "business_idea", 7, likes=50, views=2000)

    snap = engine.run_weekly_adaptation()
    assert snap["new_quotas"]["business_idea"] == 1
    assert sum(snap["new_quotas"].values()) <= 22
    assert snap["new_quotas"]["ai_news"] == snap["previous_quotas"]["ai_news"] + 1
    assert snap["new_quotas"]["viral_news"] == snap["previous_quotas"]["viral_news"] - 1


def test_monetization_disabled_by_default_and_enforces_approved_disclosure_and_first_revenue_alert(
    app_config, store, monkeypatch
) -> None:
    mon = MonetizationManager(app_config, store)
    assert mon.enabled is False
    assert mon.build_sponsored_post("c1", "ai_news", "Текст", "unknown") is None

    # Включаем монетизацию с 1 одобренным владельцем партнёром
    app_config.raw["monetization"]["enabled"] = True
    app_config.raw["monetization"]["approved_partners"] = [
        {"id": "partner_ok", "name": "Approved Tool", "url": "https://example.org/ref", "approved_by_owner": True},
        {"id": "partner_unapproved", "name": "Random", "url": "https://spam.org", "approved_by_owner": False},
    ]

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "111:SECRET")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "222")
    sess = MagicMock()
    sess.post.return_value = MagicMock(status_code=200)
    notifier = AlertNotifier(app_config, store, session=sess)
    mon = MonetizationManager(app_config, store, notifier=notifier)

    # Неодобренный партнёр отклонён
    assert mon.build_sponsored_post("c2", "ai_news", "Попробуйте сервис", "partner_unapproved") is None

    # Одобренный получает обязательную маркировку
    post = mon.build_sponsored_post("c3", "ai_news", "Полезный сервис для заметок.", "partner_ok", disclosure_type="affiliate")
    assert post is not None
    assert "Партнёрская ссылка" in post.text
    assert post.is_sponsored is True

    # Первый подтверждённый доход отправляет уведомление владельцу ровно один раз
    r1 = mon.record_confirmed_revenue(25.0, "EUR", "Approved Partner", "inv-001")
    assert r1["recorded"] is True
    assert r1["is_first"] is True
    assert r1["alert"]["sent"] is True

    r2 = mon.record_confirmed_revenue(30.0, "EUR", "Approved Partner", "inv-002")
    assert r2["recorded"] is True
    assert r2["is_first"] is False
    assert r2["alert"] is None
