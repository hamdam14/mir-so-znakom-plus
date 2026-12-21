"""Тесты генерации публикаций (4 рубрики, бизнес-идея дня, лимит Threads 500 симв., мок Gemini)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from mir_media.budget import BudgetGuard
from mir_media.filtering.dedup import enrich_dedup_fields
from mir_media.llm.gemini_client import GeminiClient
from mir_media.llm.generator import PostGenerator, clean_post_text, validate_generated_post
from mir_media.models import FilterAssessment, NewsItem
from mir_media.security import threads_char_count


def test_clean_post_strips_banned_openings_ctas_and_extra_emojis(app_config) -> None:
    raw = (
        "Вы не поверите! **Учёные** собрали новый фильтр воды 🚀🌍🔥 "
        "Он очищает воду от микропластика за секунды. Ставьте лайк и пишите в комментариях!"
    )
    cleaned = clean_post_text(raw, app_config)
    assert not cleaned.lower().startswith("вы не поверите")
    assert "**" not in cleaned
    assert "ставьте лайк" not in cleaned.lower()
    assert threads_char_count(cleaned) <= 490


def test_business_idea_rejects_fabricated_financial_claims() -> None:
    bad = (
        "Идея: Бот для резюме.\nПроблема: сложно писать резюме.\nАудитория: соискатели.\n"
        "MVP: телеграм-бот.\nМонетизация: принесёт $10 000/мес за первый месяц.\nСложность: низкая."
    )
    ok, reason = validate_generated_post(bad, rubric="business_idea")
    assert ok is False
    assert reason == "fabricated_financial_claim"


def test_post_generator_with_mocked_gemini_news_and_business_idea(app_config, store) -> None:
    budget = BudgetGuard(app_config, store)
    session = MagicMock()

    news_post_json = json.dumps(
        {
            "text": (
                "Инженеры MIT испытали биоразлагаемый фильтр из целлюлозы, который задерживает до 99% микропластика.\n\n"
                "Мембрана работает без дорогих реагентов и разлагается в почве после использования. "
                "Пока технология прошла лабораторные и пилотные тесты — если её удастся масштабировать, "
                "очистка питьевой воды станет заметно дешевле."
            ),
            "format": "how_it_works",
        },
        ensure_ascii=False,
    )
    biz_post_json = json.dumps(
        {
            "title": "Проверка договоров для фрилансеров",
            "text": (
                "Всё больше дизайнеров и разработчиков работают напрямую с зарубежными и локальными заказчиками без юриста, "
                "из-за чего регулярно попадают на скрытые штрафы в договорах.\n\n"
                "Гипотеза: простой сервис предварительной проверки контракта перед подписью, который подсвечивает "
                "рискованные пункты понятным языком с честной пометкой, что это не юридическая консультация.\n\n"
                "Спрос легко проверить вручную на 20 знакомых исполнителях до написания кода."
            ),
            "format": "trend_hypothesis",
            "scores": {
                "relevance": 9,
                "credibility": 9,
                "interest": 9,
                "usefulness": 9,
                "naturalness": 9,
            },
        },
        ensure_ascii=False,
    )

    resp1 = MagicMock(status_code=200)
    resp1.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": news_post_json}]}}],
        "usageMetadata": {"promptTokenCount": 320, "candidatesTokenCount": 140},
    }
    resp2 = MagicMock(status_code=200)
    resp2.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": biz_post_json}]}}],
        "usageMetadata": {"promptTokenCount": 250, "candidatesTokenCount": 150},
    }
    session.post.side_effect = [resp1, resp2]

    gemini = GeminiClient(app_config, budget, api_key="test-key-123456", session=session)
    app_config.raw["llm"]["min_seconds_between_calls"] = 0.0
    app_config.raw["style"]["enable_independent_editor_review"] = False
    gen = PostGenerator(app_config, store, gemini=gemini)

    item = enrich_dedup_fields(
        NewsItem(
            id="n1",
            source_id="mit_news",
            source_name="MIT News",
            title="Biodegradable filter removes microplastics",
            summary="Lab and pilot tests show 99% removal.",
            url="https://news.mit.edu/filter",
            canonical_url="",
            published_at="2026-12-21T08:00:00+00:00",
            fetched_at="2026-12-21T09:00:00+00:00",
            rubric_hint="innovations",
        )
    )
    assessment = FilterAssessment(
        item_id="n1",
        accepted=True,
        rubric="innovations",
        significance_score=84,
        interest_score=82,
        quality_score=83,
        evidence_level="early_research",
        caution_note="Пилотное испытание",
    )

    post = gen.generate_news_post(item, assessment)
    assert post is not None
    assert post.rubric == "innovations"
    assert threads_char_count(post.text) <= 500
    assert post.source_url == "https://news.mit.edu/filter"

    biz = gen.generate_business_idea(local_date_str="2026-12-21", trend_item=item)
    assert biz is not None
    assert biz.rubric == "business_idea"
    assert threads_char_count(biz.text) <= 500
    assert "Источник: https://news.mit.edu/filter" in biz.text
    assert "MVP:" not in biz.text

    # Проверяем, что использовался заголовок x-goog-api-key (а не ключ в URL)
    call_kwargs = session.post.call_args_list[0].kwargs
    assert call_kwargs["headers"]["x-goog-api-key"] == "test-key-123456"
    assert "test-key-123456" not in session.post.call_args_list[0].args[0]
