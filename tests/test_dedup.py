"""Тесты точной и смысловой дедупликации новостей."""

from __future__ import annotations

from mir_media.filtering.dedup import DuplicateDetector, canonicalize_url, enrich_dedup_fields
from mir_media.models import NewsItem


def _item(iid: str, title: str, url: str, summary: str = "") -> NewsItem:
    return enrich_dedup_fields(
        NewsItem(
            id=iid,
            source_id="src",
            source_name="Source",
            title=title,
            summary=summary,
            url=url,
            canonical_url="",
            published_at="2026-12-21T08:00:00+00:00",
            fetched_at="2026-12-21T09:00:00+00:00",
            rubric_hint="innovations",
        )
    )


def test_canonicalize_url_strips_utm_and_www() -> None:
    a = canonicalize_url("https://www.Example.org/news/solar/?utm_source=twitter&id=42&fbclid=xyz#top")
    b = canonicalize_url("https://example.org/news/solar?id=42")
    assert a == b


def test_duplicate_detector_catches_url_and_semantic_duplicates() -> None:
    det = DuplicateDetector({"items": {}, "url_index": {}, "hash_index": {}}, threshold=0.55)

    first = _item(
        "1",
        "NASA launches new cryo-propellant satellite mission to test deep space fuel storage",
        "https://www.nasa.gov/mission/cryo-test?utm_campaign=rss",
        "NASA engineers launched a satellite demonstrating cryogenic propellant storage in orbit.",
    )
    assert det.check_duplicate(first)[0] is False
    det.remember(first)

    # Точный URL дубликат с другими UTM-метками
    same_url = _item(
        "2",
        "Completely different headline",
        "https://nasa.gov/mission/cryo-test?utm_source=feed",
    )
    is_dup, reason = det.check_duplicate(same_url)
    assert is_dup is True
    assert "url" in reason

    # Смысловой дубликат на другом сайте (пересказ той же новости)
    semantic_dup = _item(
        "3",
        "NASA launches cryo-propellant satellite to test fuel storage in deep space",
        "https://space.com/nasa-cryo-propellant-mission",
        "Cryogenic propellant storage satellite launched by NASA engineers in orbit.",
    )
    is_dup2, reason2 = det.check_duplicate(semantic_dup)
    assert is_dup2 is True
    assert "semantic" in reason2

    # Совершенно другая новость должна пройти
    unrelated = _item(
        "4",
        "Coral reef restoration project doubles fish biodiversity in Indonesia",
        "https://goodnewsnetwork.org/coral-reef-indonesia",
        "Marine biologists installed reef stars across 40 hectares of damaged seabed.",
    )
    assert det.check_duplicate(unrelated)[0] is False
