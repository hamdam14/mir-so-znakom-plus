"""Bluesky, ссылки X, проверка фактов и подпись к медиа — без сети."""

from __future__ import annotations

from unittest.mock import MagicMock

from mir_media.collectors.social import fetch_bluesky_source, fetch_x_links_source
from mir_media.llm.generator import check_facts_against_source
from mir_media.media.composer import MediaComposer
from mir_media.media.extractor import _commons_search_query, search_wikimedia_commons
from mir_media.models import NewsItem, QueuedPost, SourceConfig


def _resp(payload, code=200):
    r = MagicMock(status_code=code)
    r.json.return_value = payload
    return r


def _source(**params):
    return SourceConfig(id="s", name="S", type="x", url="https://example.org/api", rubric_hint="viral_news", params=params)


def _bsky(likes, uri, **extra):
    return {"post": {"uri": f"at://{uri}", "likeCount": likes, "record": {"text": "t", "createdAt": "2027-01-01T10:00:00Z"},
                     "embed": {"external": {"uri": uri, "title": "Title " + uri, "description": "d"}}}, **extra}


def test_bluesky_keeps_popular_original_links() -> None:
    session = MagicMock()
    session.get.return_value = _resp({"feed": [
        _bsky(5, "https://example.org/low"), _bsky(500, "https://example.org/top"),
        _bsky(900, "https://example.org/repost", reason={"by": "x"}),
    ]})
    items, meta = fetch_bluesky_source(_source(min_likes=100), session)
    assert meta["ok"] and [i.url for i in items] == ["https://example.org/top"]


def test_x_links_use_oembed_only_and_need_second_source(tmp_path) -> None:
    (tmp_path / "links.txt").write_text("# c\nhttps://x.com/jack/status/20?s=1\nhttps://evil.org/status/1\n")
    session = MagicMock()
    session.get.return_value = _resp({
        "author_name": "jack",
        "html": '<blockquote><p lang="en">just setting up</p>&mdash; jack <a href="u">March 21, 2006</a></blockquote>',
    })
    items, _ = fetch_x_links_source(_source(links_file="links.txt"), session, tmp_path)
    assert len(items) == 1 and session.get.call_count == 1
    assert session.get.call_args.args[0] == "https://example.org/api"
    assert items[0].published_at.startswith("2006-03-21") and items[0].extra["needs_corroboration"]


def test_facts_must_be_in_source() -> None:
    src = "Losses hit $9.06 billion in 2026, and the median loss fell to $125,000 from 640,000."
    ok = [{"fact": "f", "quote": "the median loss fell to $125,000"}]
    assert check_facts_against_source("Потеряли 9,06 млрд, медиана 125 000.", ok, src, "business_news")[0]
    assert not check_facts_against_source("Потеряли 9,06 млрд.", [{"quote": "average loss"}], src, "business_news")[0]
    assert not check_facts_against_source("Украли 77 млрд.", ok, src, "business_news")[0]


def test_busy_commons_is_retried(monkeypatch) -> None:
    monkeypatch.setattr("mir_media.media.extractor.time.sleep", lambda s: None)
    page = {"index": 1, "imageinfo": [{"url": "https://upload.wikimedia.org/a.jpg", "mime": "image/jpeg"}]}
    session = MagicMock()
    session.get.side_effect = [_resp({"error": {"code": "busy"}}), _resp({"query": {"pages": {"1": page}}})]
    assert search_wikimedia_commons("European wildcat", session=session) == ["https://upload.wikimedia.org/a.jpg"]


def test_query_comes_from_editor() -> None:
    item = NewsItem(id="1", source_id="i", source_name="Igromania", title="Skyblivion date", summary="", url="",
                    canonical_url="", published_at="", fetched_at="", rubric_hint="entertainment")
    assert "Roman" not in _commons_search_query(item)
    item.extra["media_query"] = "European wildcat"
    assert _commons_search_query(item) == "European wildcat"
    item.extra["media_query"] = ""
    assert _commons_search_query(item) == ""


def _post(text):
    return QueuedPost(id="p", idempotency_key="k", rubric="good_news", text=text, source_url=None, source_name="s",
                      source_item_id=None, title="t", quality_score=90, significance_score=70,
                      interest_score=80, format_name="f", created_at="2027-01-01T00:00:00+00:00", media_kind="image", media_items=[
                          {"kind": "image", "url": "u", "license_name": "CC BY-SA 4.0", "source_credit": "Ann Lee"}])


def test_cc_photo_is_credited_or_dropped() -> None:
    assert _post_credit("Кот").text == "Кот\nФото: Ann Lee, CC BY-SA 4.0"
    dropped = _post_credit("я" * 495)
    assert dropped.media_kind == "text" and not dropped.media_items and len(dropped.text) == 495


def _post_credit(text):
    return MediaComposer._add_credit(_post(text))
