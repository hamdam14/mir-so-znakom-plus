"""Тесты контроля расходов (0 евро), кэширования LLM, паузы по квотам и уведомлений."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from mir_media.budget import BudgetGuard, QuotaExhaustedError
from mir_media.llm.gemini_client import GeminiClient
from mir_media.notifications import AlertNotifier


def test_budget_guard_enforces_daily_and_per_run_limits_and_cache(app_config, store) -> None:
    app_config.raw["llm"]["free_tier_guards"]["max_requests_per_run"] = 2
    app_config.raw["llm"]["free_tier_guards"]["max_requests_per_day"] = 3
    app_config.raw["llm"]["min_seconds_between_calls"] = 0.0
    budget = BudgetGuard(app_config, store)

    session = MagicMock()
    resp = MagicMock(status_code=200)
    resp.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}],
        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20},
    }
    session.post.return_value = resp

    client = GeminiClient(app_config, budget, api_key="test-key-abcdef", session=session)

    # 1-й вызов идёт в API
    out1 = client.generate_text("sys", "prompt A", cache_namespace="t", cache_key_seed="seedA")
    assert out1 == '{"ok": true}'
    assert session.post.call_count == 1

    # Повторный с тем же seed берётся из кэша (0 обращений к API!)
    out1_cached = client.generate_text("sys", "prompt A", cache_namespace="t", cache_key_seed="seedA")
    assert out1_cached == '{"ok": true}'
    assert session.post.call_count == 1
    assert budget.daily_summary()["llm_cache_hits"] == 1

    # 2-й уникальный вызов проходит
    client.generate_text("sys", "prompt B", cache_namespace="t", cache_key_seed="seedB")
    assert session.post.call_count == 2

    # 3-й уникальный вызов в том же запуске останавливается защитой (max_requests_per_run=2)
    with pytest.raises(QuotaExhaustedError):
        client.generate_text("sys", "prompt C", cache_namespace="t", cache_key_seed="seedC")
    assert budget.daily_summary()["estimated_cost_eur"] == 0.0


def test_github_actions_private_repo_minute_warning(app_config, store) -> None:
    app_config.raw["cost_control"]["github_actions_repo_visibility"] = "private"
    app_config.raw["cost_control"]["github_actions_monthly_minute_warn_threshold"] = 2
    budget = BudgetGuard(app_config, store)

    r1 = budget.record_gh_actions_run(1)
    assert r1["private_limit_warning"] is False
    r2 = budget.record_gh_actions_run(1)
    assert r2["private_limit_warning"] is True


def test_alert_notifier_dedup_cooldown_and_secret_scrubbing(app_config, store, monkeypatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCDEF_SECRET_TG")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999999")
    session = MagicMock()
    session.post.return_value = MagicMock(status_code=200)

    notifier = AlertNotifier(app_config, store, session=session)
    res1 = notifier.send_critical("auth_err", "Ошибка токена", "Токен 123456:ABCDEF_SECRET_TG сломался")
    assert res1["sent"] is True
    assert "telegram" in res1["channels"]
    sent_text = session.post.call_args.kwargs["json"]["text"]
    assert "123456:ABCDEF_SECRET_TG" not in sent_text

    # Повторный алерт с тем же ключом в пределах cooldown не отправляется
    res2 = notifier.send_critical("auth_err", "Ошибка токена", "Повтор")
    assert res2["sent"] is False
    assert res2["reason"] == "cooldown"
