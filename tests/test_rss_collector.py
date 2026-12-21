"""Тесты парсинга RSS/Atom и HTTP-сборщика."""

from __future__ import annotations

from unittest.mock import MagicMock

from mir_media.collectors.rss import fetch_rss_source, parse_feed_bytes
from mir_media.models import SourceConfig


SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Science Progress</title>
    <item>
      <title>New Solar Battery Reaches 34% Efficiency in Field Pilot</title>
      <link>https://example.org/solar-pilot?utm_source=rss&amp;utm_medium=feed</link>
      <description>&lt;p&gt;Engineers deployed a &lt;b&gt;perovskite-silicon&lt;/b&gt; panel outdoors.&lt;/p&gt;</description>
      <pubDate>Mon, 21 Dec 2026 09:00:00 GMT</pubDate>
    </item>
    <item>
      <title>Bad local link should be dropped</title>
      <link>http://127.0.0.1/admin</link>
      <description>SSRF attempt</description>
      <pubDate>Mon, 21 Dec 2026 09:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""


def _source() -> SourceConfig:
    return SourceConfig(
        id="test_rss",
        name="Test Science RSS",
        type="rss",
        url="https://example.org/feed.xml",
        rubric_hint="innovations",
        priority=9,
        is_primary_source=True,
    )


def test_parse_feed_bytes_extracts_clean_item_and_drops_unsafe_url() -> None:
    items = parse_feed_bytes(SAMPLE_RSS, source=_source(), max_items=5)
    assert len(items) == 1
    it = items[0]
    assert it.title == "New Solar Battery Reaches 34% Efficiency in Field Pilot"
    assert "<b>" not in it.summary
    assert it.canonical_url == "https://example.org/solar-pilot"
    assert it.published_at.startswith("2026-12-21T09:00:00")
    assert it.content_hash != ""
    assert len(it.tokens) >= 4


def test_fetch_rss_handles_304_not_modified() -> None:
    session = MagicMock()
    resp = MagicMock(status_code=304, headers={})
    session.get.return_value = resp

    items, meta = fetch_rss_source(
        _source(),
        session=session,
        cached_headers={"etag": '"abc123"'},
    )
    assert items == []
    assert meta["ok"] is True
    assert meta["not_modified"] is True


def test_fetch_rss_handles_404_gracefully() -> None:
    session = MagicMock()
    session.get.return_value = MagicMock(status_code=404, headers={})

    items, meta = fetch_rss_source(_source(), session=session, max_retries=1, retry_backoff=0.01)
    assert items == []
    assert meta["ok"] is False
    assert "404" in meta["error"]
