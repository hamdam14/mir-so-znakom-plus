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
