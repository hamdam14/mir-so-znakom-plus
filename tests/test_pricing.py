"""Проверка: trial ≠ бесплатный тариф; агрегатор без официального сайта отклоняется."""

from __future__ import annotations

from mir_media.media.pricing import classify_pricing_html, extract_official_candidate, is_aggregator_url, verify_tool_pricing


def test_trial_is_not_free_tier():
    claim, _ = classify_pricing_html("<html>Start your 7-day free trial today</html>")
    assert claim == "trial_only"


def test_free_plan_detected():
    claim, evidence = classify_pricing_html("<html>Includes a Free plan forever. No credit card.</html>")
    assert claim == "free_tier"
    assert evidence


def test_aggregator_detection():
    assert is_aggregator_url("https://theresanaiforthat.com/ai/foo")
    assert not is_aggregator_url("https://ollama.com/")


def test_extract_official_from_aggregator_html():
    html = '<a href="https://example-tool.com/" rel="noopener">Visit Website</a>'
    assert extract_official_candidate(html, "https://theresanaiforthat.com/x") == "https://example-tool.com/"


def test_verify_rejects_aggregator_without_official(monkeypatch):
    class Resp:
        status_code = 200
        text = "<html>No outbound official link</html>"
        url = "https://theresanaiforthat.com/ai/demo"

        def __init__(self, *a, **k):
            pass

    class Sess:
        def get(self, *a, **k):
            return Resp()

    verdict = verify_tool_pricing("https://theresanaiforthat.com/ai/demo", session=Sess())
    assert not verdict.allowed
    assert verdict.reason == "aggregator_without_official_site"
