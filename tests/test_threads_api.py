"""Тесты официального Threads API с моками: публикация, антидубли, квоты, токен, метрики, DRY_RUN."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from mir_media.budget import BudgetGuard
from mir_media.models import QueuedPost
from mir_media.threads_api import ThreadsAuthError, ThreadsClient, ThreadsRateLimitError


def _post(pid: str = "p1") -> QueuedPost:
    return QueuedPost(
        id=pid,
        idempotency_key=f"idem_{pid}",
        rubric="good_news",
        text="Учёные восстановили участок кораллового рифа в Индонезии — биоразнообразие выросло вдвое за три года.",
        source_url="https://example.org/coral",
        source_name="Good News Network",
        source_item_id="i1",
        title="Coral reef restored",
        quality_score=85,
        significance_score=84,
        interest_score=86,
        format_name="fact_story",
        created_at="2026-12-21T08:00:00+00:00",
        content_hash="hash1",
    )


def _resp(status: int, payload: dict) -> MagicMock:
    r = MagicMock(status_code=status, content=b"{}", text=str(payload))
    r.json.return_value = payload
    return r


def test_dry_run_makes_zero_network_calls_and_prevents_duplicate(app_config, store) -> None:
    session = MagicMock()
    budget = BudgetGuard(app_config, store)
    client = ThreadsClient(app_config, store, budget, user_id="", access_token="", session=session)

    post = _post("dry1")
    store.enqueue_posts([post])
    rec = client.publish_queued_post(post, dry_run=True)

    assert rec.dry_run is True
    assert rec.media_id.startswith("dry_")
    assert session.request.call_count == 0

    # Повторная публикация того же поста блокируется idempotency_key
    with pytest.raises(RuntimeError, match="уже был опубликован"):
        client.publish_queued_post(post, dry_run=True)


def test_real_publish_two_step_flow_and_resume_without_double_post(app_config, store) -> None:
    app_config.raw["project"]["dry_run"] = False
    app_config.raw["threads"]["container_poll_interval_seconds"] = 0
    budget = BudgetGuard(app_config, store)
    session = MagicMock()

    # 1) limit check -> 2) create container -> 3) status FINISHED -> 4) publish -> 5) verify permalink
    session.request.side_effect = [
        _resp(200, {"data": [{"quota_usage": 3, "config": {"quota_total": 250, "quota_duration": 86400}}]}),
        _resp(200, {"id": "cont_999"}),
        _resp(200, {"id": "cont_999", "status": "FINISHED"}),
        _resp(200, {"id": "media_777"}),
        _resp(200, {"id": "media_777", "permalink": "https://www.threads.net/@mir/post/abc"}),
    ]

    client = ThreadsClient(app_config, store, budget, user_id="12345", access_token="TH_VALID_TOKEN_123456", session=session)
    post = _post("live1")
    store.enqueue_posts([post])
    rec = client.publish_queued_post(post, dry_run=False)

    assert rec.dry_run is False
    assert rec.media_id == "media_777"
    assert rec.permalink == "https://www.threads.net/@mir/post/abc"
    assert store.is_idempotency_key_published(post.idempotency_key) is True

    # Проверка сценария восстановления: если creation_id уже есть (container_created), новый контейнер НЕ создаётся!
    session2 = MagicMock()
    session2.request.side_effect = [
        _resp(200, {"data": [{"quota_usage": 4, "config": {"quota_total": 250, "quota_duration": 86400}}]}),
        _resp(200, {"id": "cont_existing", "status": "PUBLISHED"}),
        _resp(200, {"id": "media_888"}),
        _resp(200, {"id": "media_888", "permalink": "https://www.threads.net/@mir/post/def"}),
    ]
    client2 = ThreadsClient(app_config, store, budget, user_id="12345", access_token="TH_VALID_TOKEN_123456", session=session2)
    post2 = _post("resume1")
    post2.creation_id = "cont_existing"
    post2.status = "container_created"
    store.enqueue_posts([post2])
    rec2 = client2.publish_queued_post(post2, dry_run=False)
    assert rec2.media_id == "media_888"
    # Всего 4 вызова (без POST /{user_id}/threads!)
    assert session2.request.call_count == 4


def test_threads_auth_error_rate_limit_refresh_and_insights(app_config, store) -> None:
    budget = BudgetGuard(app_config, store)
    session = MagicMock()
    client = ThreadsClient(app_config, store, budget, user_id="12345", access_token="TH_OLD_TOKEN_12345678", session=session)

    # Истёкший токен (OAuth code 190) -> ThreadsAuthError
    session.request.return_value = _resp(400, {"error": {"code": 190, "message": "Session has expired"}})
    with pytest.raises(ThreadsAuthError):
        client.verify_token_and_profile()

    # Лимит API (HTTP 429) -> ThreadsRateLimitError
    session.request.return_value = _resp(429, {"error": {"code": 4, "message": "Rate limit reached"}})
    with pytest.raises(ThreadsRateLimitError):
        client.get_publishing_limit()

    # Продление долгоживущего токена на 60 дней
    session.get.return_value = _resp(200, {"access_token": "TH_NEW_TOKEN_9876543210", "expires_in": 5184000})
    refreshed = client.refresh_long_lived_token()
    assert refreshed["access_token"] == "TH_NEW_TOKEN_9876543210"
    assert store.load_meta()["token_expires_at"] is not None

    # Сбор метрик поста и числа подписчиков
    session.request.side_effect = [
        _resp(200, {"data": [{"name": "views", "values": [{"value": 1200}]}, {"name": "likes", "values": [{"value": 45}]}]}),
        _resp(200, {"data": [{"name": "followers_count", "total_value": {"value": 310}}]}),
    ]
    metrics = client.get_media_insights("media_777")
    assert metrics == {"views": 1200, "likes": 45}
    assert client.get_user_followers_count() == 310
