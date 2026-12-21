"""Сборщик новостей через официальный публичный Hacker News Firebase API."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

import requests

from mir_media.filtering.dedup import enrich_dedup_fields
from mir_media.models import NewsItem, SourceConfig
from mir_media.security import is_safe_http_url, sanitize_untrusted_text
from mir_media.storage import utc_now_iso

logger = logging.getLogger("mir_media.collectors.hackernews")

HN_ITEM_URL = "https://hacker-news.firebaseio.com/v0/item/{item_id}.json"


def fetch_hackernews_source(
    source: SourceConfig,
    session: requests.Session,
    timeout: int = 12,
    max_items: int = 8,
) -> Tuple[List[NewsItem], Dict[str, Any]]:
    """Собирает популярные статьи с Hacker News (официальный бесплатный API без ключа)."""
    min_score = int(source.params.get("min_score", 120))
    max_scan = int(source.params.get("max_scan", 30))

    try:
        resp = session.get(source.url, timeout=timeout)
        if resp.status_code != 200:
            return [], {"ok": False, "error": f"HTTP {resp.status_code}"}
        story_ids = resp.json()
        if not isinstance(story_ids, list):
            return [], {"ok": False, "error": "Invalid JSON array"}
    except Exception as exc:
        return [], {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    items: List[NewsItem] = []
    fetched_iso = utc_now_iso()

    for sid in story_ids[:max_scan]:
        if len(items) >= max_items:
            break
        try:
            r = session.get(HN_ITEM_URL.format(item_id=sid), timeout=min(timeout, 8))
            if r.status_code != 200:
                continue
            story = r.json()
            if not isinstance(story, dict) or story.get("type") != "story":
                continue
            score = int(story.get("score") or 0)
            if score < min_score:
                continue
            url = str(story.get("url") or "").strip()
            if not is_safe_http_url(url):
                continue
            title = sanitize_untrusted_text(str(story.get("title") or ""), max_chars=260)
            if not title:
                continue
            ts = int(story.get("time") or 0)
            pub_iso = (
                datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat()
                if ts > 0
                else ""
            )
            comments = int(story.get("descendants") or 0)
            summary = f"Обсуждение на Hacker News (рейтинг {score}, комментариев: {comments}). Заголовок: {title}"

            item_id = hashlib.sha256(f"{source.id}:{sid}".encode("utf-8")).hexdigest()[:16]
            item = NewsItem(
                id=item_id,
                source_id=source.id,
                source_name=source.name,
                title=title,
                summary=summary,
                url=url,
                canonical_url="",
                published_at=pub_iso,
                fetched_at=fetched_iso,
                rubric_hint=source.rubric_hint,
                language=source.language,
                source_priority=source.priority,
                is_primary_source=source.is_primary_source,
                extra={"hn_score": score, "hn_comments": comments, "hn_id": sid},
            )
            enrich_dedup_fields(item)
            items.append(item)
        except Exception as exc:
            logger.debug("Ошибка чтения HN item %s: %s", sid, exc)
            continue

    return items, {"ok": True, "status_code": 200, "items_fetched": len(items)}
