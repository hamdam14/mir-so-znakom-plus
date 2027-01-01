"""Соцсети через открытые официальные интерфейсы: Bluesky AppView и X oEmbed (без ключей, 0 €)."""

from __future__ import annotations

import hashlib
import html as html_lib
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import requests

from mir_media.filtering.dedup import enrich_dedup_fields
from mir_media.models import NewsItem, SourceConfig
from mir_media.security import is_safe_http_url, sanitize_untrusted_text, strip_html
from mir_media.storage import utc_now_iso

logger = logging.getLogger("mir_media.collectors.social")

X_POST_RE = re.compile(r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/(\w{1,20})/status/(\d+)", re.I)
OEMBED_DATE_RE = re.compile(r">([A-Z][a-z]+ \d{1,2}, \d{4})</a>")
SHORT_HOSTS = ("bit.ly", "buff.ly", "trib.al", "ow.ly", "t.co", "dlvr.it", "tinyurl.com")


def _make_item(source: SourceConfig, key: str, title: str, summary: str, url: str, published: str,
               extra: Dict[str, Any]) -> NewsItem:
    item = NewsItem(
        id=hashlib.sha256(f"{source.id}:{key}".encode("utf-8")).hexdigest()[:16],
        source_id=source.id, source_name=source.name, title=title, summary=summary, url=url,
        canonical_url="", published_at=published, fetched_at=utc_now_iso(),
        rubric_hint=source.rubric_hint, language=source.language, source_priority=source.priority,
        is_primary_source=source.is_primary_source, extra=extra,
    )
    enrich_dedup_fields(item)
    return item


def _expand_short_url(url: str, session: requests.Session, timeout: int) -> str:
    if not any(f"://{host}/" in url for host in SHORT_HOSTS):
        return url
    try:
        return session.head(url, timeout=timeout, allow_redirects=True).url or url
    except requests.RequestException:
        return ""


def fetch_bluesky_source(
    source: SourceConfig, session: requests.Session, timeout: int = 12, max_items: int = 8
) -> Tuple[List[NewsItem], Dict[str, Any]]:
    """Посты издания со ссылкой на статью. Факты потом берутся из статьи, медиа из поста не копируем."""
    try:
        resp = session.get(source.url, timeout=timeout)
        if resp.status_code != 200:
            return [], {"ok": False, "error": f"HTTP {resp.status_code}"}
        feed = resp.json().get("feed") or []
    except (requests.RequestException, ValueError, AttributeError) as exc:
        return [], {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    min_likes = int(source.params.get("min_likes", 0))
    rows = []
    for row in feed:
        post = row.get("post") or {}
        card = (post.get("embed") or {}).get("external") or {}
        likes = int(post.get("likeCount") or 0)
        if row.get("reason") or not card.get("uri") or likes < min_likes:
            continue
        rows.append((likes, post, card))
    rows.sort(key=lambda r: r[0], reverse=True)

    items: List[NewsItem] = []
    for likes, post, card in rows[:max_items]:
        url = _expand_short_url(str(card["uri"]), session, timeout)
        title = sanitize_untrusted_text(str(card.get("title") or ""), max_chars=260)
        if not title or not is_safe_http_url(url):
            continue
        record = post.get("record") or {}
        summary = sanitize_untrusted_text(f"{card.get('description') or ''} {record.get('text') or ''}", max_chars=1400)
        items.append(_make_item(source, str(post.get("uri")), title, summary, url,
                                str(record.get("createdAt") or ""), {"bluesky_likes": likes}))
    return items, {"ok": True, "status_code": 200, "items_fetched": len(items)}


def fetch_x_links_source(
    source: SourceConfig, session: requests.Session, root_dir: Path, timeout: int = 12, max_items: int = 8
) -> Tuple[List[NewsItem], Dict[str, Any]]:
    """Посты X, ссылки на которые владелец сам добавил в файл. Страницы X не обходим — только oEmbed."""
    path = root_dir / str(source.params.get("links_file", "config/x_posts.txt"))
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    links = [m.group(0) for m in (X_POST_RE.match(line.strip()) for line in lines) if m]
    items: List[NewsItem] = []
    for link in links[-max_items:]:
        try:
            resp = session.get(source.url, params={"url": link, "omit_script": "1"}, timeout=timeout)
            if resp.status_code != 200:
                continue
            data = resp.json()
        except (requests.RequestException, ValueError):
            continue
        block = str(data.get("html") or "")
        body = re.search(r"(?is)<p\b[^>]*>(.*?)</p>", block)
        date = OEMBED_DATE_RE.search(block)
        text = sanitize_untrusted_text(html_lib.unescape(strip_html(body.group(1))) if body else "", max_chars=1400)
        if not text or not date:
            continue
        published = datetime.strptime(date.group(1), "%B %d, %Y").replace(hour=12, tzinfo=timezone.utc).isoformat()
        author = sanitize_untrusted_text(str(data.get("author_name") or ""), max_chars=80)
        items.append(_make_item(source, link, text[:260], f"Пост в X, автор {author}: {text}", link, published,
                                {"needs_corroboration": True}))
    return items, {"ok": True, "status_code": 200, "items_fetched": len(items)}
