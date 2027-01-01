"""Голос канала доходит до автора и редактора, готовых вопросов больше нет."""

from __future__ import annotations

from unittest.mock import MagicMock

from mir_media.llm.generator import PostGenerator


def test_voice_reaches_editor(app_config, store) -> None:
    gemini = MagicMock(is_configured=True)
    gemini.generate_json.return_value = {"approved": False, "reject_reason": "x"}
    gen = PostGenerator(app_config, store, gemini)
    gen._run_independent_editor_review("черновик", "источник", "good_news", 300, "seed")
    prompt = gemini.generate_json.call_args.kwargs["system_prompt"]
    assert "ГОЛОС M1R NEWS" in prompt
    assert "НЕ ЗАСУШИВАЙ" in prompt


def test_question_is_written_by_model_not_appended(app_config, store) -> None:
    app_config.raw["style"]["discussion_question_probability"] = 1.0
    app_config.raw["style"]["soft_subscribe_cta_probability"] = 0.0
    gen = PostGenerator(app_config, store)
    body = "Орган молчал несколько лет. Починил его школьник."
    assert gen._maybe_add_engagement_hooks(body, "good_news") == (body, False, False)
    assert "вопросом" in gen._question_hint()
    app_config.raw["style"]["discussion_question_probability"] = 0.0
    assert "не задавай" in gen._question_hint()


def test_voice_reaches_writer(app_config, store) -> None:
    from mir_media.models import FilterAssessment, NewsItem

    gemini = MagicMock(is_configured=True)
    gemini.generate_json.return_value = {}
    item = NewsItem(
        id="i1", source_id="s", source_name="Demo", title="Teen repairs church organ",
        summary="A teen repaired an organ.", url="https://example.org/a",
        canonical_url="https://example.org/a", published_at="2027-01-01T10:00:00+00:00",
        fetched_at="2027-01-01T10:05:00+00:00", rubric_hint="good_news",
    )
    assessment = MagicMock(spec=FilterAssessment, rubric="good_news", caution_note="", evidence_level="confirmed")
    assert PostGenerator(app_config, store, gemini).generate_news_post(item, assessment) is None
    assert "ГОЛОС M1R NEWS" in gemini.generate_json.call_args.kwargs["system_prompt"]


def test_json_with_raw_newline_is_parsed() -> None:
    from mir_media.llm.gemini_client import extract_json_payload

    assert extract_json_payload('{"text": "a\nb"}') == {"text": "a\nb"}


def test_model_is_told_todays_date(app_config) -> None:
    from datetime import datetime, timezone

    from mir_media.llm.gemini_client import GeminiClient

    session = MagicMock()
    session.post.return_value.status_code = 200
    session.post.return_value.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "ок"}]}}]
    }
    budget = MagicMock()
    budget.get_cached_llm.return_value = None
    budget.can_call_llm.return_value = (True, "")
    client = GeminiClient(app_config, budget, api_key="test", session=session)
    assert client.generate_text("правила", "текст") == "ок"
    text = session.post.call_args.kwargs["json"]["system_instruction"]["parts"][0]["text"]
    assert datetime.now(timezone.utc).strftime("%Y-%m-%d") in text and "правила" in text


def _item(n: int, source: str, rubric: str):
    from mir_media.models import NewsItem

    return NewsItem(
        id=f"{source}{n}", source_id=source, source_name=source, title=f"Story {source} {n}",
        summary="text", url=f"https://example.org/{source}/{n}",
        canonical_url=f"https://example.org/{source}/{n}", published_at="", fetched_at="",
        rubric_hint=rubric,
    )


def test_llm_batch_is_shared_between_rubrics_and_sources() -> None:
    from mir_media.filtering.classifier import pick_for_llm

    items = [_item(n, "games", "entertainment") for n in range(20)]
    items += [_item(n, "nasa", "viral_news") for n in range(5)] + [_item(0, "odd", "viral_news")]
    items += [_item(0, "ai", "ai_news")]
    fas = {i.id: MagicMock(rubric=i.rubric_hint) for i in items}
    picked = [i.source_id for i in pick_for_llm(items, fas, 6)]
    assert picked.count("games") <= 3
    assert {"nasa", "odd", "ai"} <= set(picked)
    assert len(pick_for_llm(items + items, fas, 100)) == len(items)


def test_article_body_skips_menu_and_subscription() -> None:
    from mir_media.collectors.article import extract_article_body

    fact = "The organ had been silent for years until a teenager repaired it by himself. " * 5
    page = (
        "<nav><p>Home News Sport and a very long navigation line here</p></nav><article>"
        f"<p>{fact}</p><p>Subscribe to our newsletter for more stories like this one</p></article>"
    )
    body = extract_article_body(page)
    assert "teenager repaired it" in body
    assert "newsletter" not in body and "navigation" not in body


def test_article_text_reaches_writer(app_config, store, monkeypatch) -> None:
    gemini = MagicMock(is_configured=True)
    gemini.generate_json.return_value = {}
    monkeypatch.setattr("mir_media.llm.generator.fetch_article_body", lambda *a, **k: "Деталь из статьи")
    assessment = MagicMock(rubric="good_news", caution_note="", evidence_level="confirmed")
    PostGenerator(app_config, store, gemini).generate_news_post(_item(1, "s", "good_news"), assessment)
    assert "Деталь из статьи" in gemini.generate_json.call_args.kwargs["user_prompt"]
