"""Тесты самодиагностики, Hacker News API, GitHub Search API, fallback моделей Gemini и жёстких проверок Threads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from mir_media.budget import BudgetGuard
from mir_media.collectors.github_trending import fetch_github_source
from mir_media.collectors.hackernews import fetch_hackernews_source
from mir_media.diagnostics import SelfDiagnostics
from mir_media.llm.gemini_client import GeminiClient
from mir_media.models import SourceConfig
from mir_media.notifications import AlertNotifier
from mir_media.threads_api import ThreadsClient


def test_hackernews_api_collector_filters_by_score() -> None:
    src = SourceConfig(
        id="hn",
        name="Hacker News",
        type="hn_api",
        url="https://hacker-news.firebaseio.com/v0/topstories.json",
        rubric_hint="ai_news",
        params={"min_score": 100, "max_scan": 3},
    )
    sess = MagicMock()
    r_top = MagicMock(status_code=200)
    r_top.json.return_value = [101, 102]
    r_low = MagicMock(status_code=200)
    r_low.json.return_value = {"id": 101, "type": "story", "score": 40, "title": "Low score", "url": "https://a.org/1", "time": 1797840000}
    r_high = MagicMock(status_code=200)
    r_high.json.return_value = {"id": 102, "type": "story", "score": 250, "descendants": 80, "title": "Open weights AI model", "url": "https://a.org/2", "time": 1797840000}
    sess.get.side_effect = [r_top, r_low, r_high]

    items, meta = fetch_hackernews_source(src, session=sess, max_items=5)
    assert meta["ok"] is True
    assert len(items) == 1
    assert items[0].extra["hn_score"] == 250


def test_github_search_api_collector() -> None:
    src = SourceConfig(
        id="gh",
        name="GitHub AI",
        type="github_api",
        url="https://api.github.com/search/repositories",
        rubric_hint="ai_news",
        params={"query": "topic:ai stars:>200", "lookback_days": 7, "per_page": 3},
    )
    sess = MagicMock()
    resp = MagicMock(status_code=200)
    resp.json.return_value = {
        "items": [
            {
                "full_name": "open/agent-kit",
                "html_url": "https://github.com/open/agent-kit",
                "description": "Lightweight local AI agent toolkit",
                "stargazers_count": 1500,
                "language": "Python",
                "topics": ["ai", "agents"],
                "license": {"spdx_id": "MIT"},
                "pushed_at": "2026-12-21T07:00:00Z",
            }
        ]
    }
    sess.get.return_value = resp

    items, meta = fetch_github_source(src, session=sess, max_items=3)
    assert meta["ok"] is True
    assert len(items) == 1
    assert "open/agent-kit" in items[0].title
    assert items[0].extra["stars"] == 1500


def test_gemini_client_falls_back_to_second_free_model_on_429(app_config, store) -> None:
    app_config.raw["llm"]["min_seconds_between_calls"] = 0.0
    app_config.raw["llm"]["max_retries"] = 1
    budget = BudgetGuard(app_config, store)
    sess = MagicMock()

    r429 = MagicMock(status_code=429, text="Resource exhausted")
    r200 = MagicMock(status_code=200)
    r200.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "fallback ok"}]}}],
        "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10},
    }
    sess.post.side_effect = [r429, r200]

    client = GeminiClient(app_config, budget, api_key="key-123456", session=sess)
    out = client.generate_text("sys", "user", cache_namespace="fb", cache_key_seed="fb1")
    assert out == "fallback ok"
    assert "gemini-3.5-flash-lite" in sess.post.call_args_list[0].args[0]
    assert "gemini-3.1-flash-lite" in sess.post.call_args_list[1].args[0]


def test_threads_payload_validation_rejects_too_many_links_and_over_500_chars() -> None:
    with pytest.raises(ValueError, match="500"):
        ThreadsClient.validate_post_payload("А" * 501)

    many_links = " ".join(f"https://example.org/{i}" for i in range(6))
    with pytest.raises(ValueError, match="5"):
        ThreadsClient.validate_post_payload(many_links)


def test_self_diagnostics_alerts_on_expiring_threads_token(app_config, store) -> None:
    soon = (datetime.now(timezone.utc) + timedelta(days=5)).replace(microsecond=0).isoformat()
    store.update_meta({"token_expires_at": soon})
    budget = BudgetGuard(app_config, store)
    notifier = MagicMock(spec=AlertNotifier)
    diag = SelfDiagnostics(app_config, store, budget, notifier=notifier)

    report = diag.run_checks(live_api_probe=False)
    assert report["overall_status"] == "critical"
    assert any("истекает" in msg for msg in report["critical_issues"])
    notifier.send_critical.assert_called_once()
