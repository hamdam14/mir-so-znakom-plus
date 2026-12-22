"""Сборщик новостей из RSS и Atom лент с кэшированием ETag/Last-Modified и ретраями."""

from __future__ import annotations

import calendar
import hashlib
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import feedparser
import requests
from dateutil import parser as date_parser

from mir_media.filtering.dedup import enrich_dedup_fields
from mir_media.models import NewsItem, SourceConfig
from mir_media.security import is_safe_http_url, sanitize_untrusted_text
from mir_media.storage import utc_now_iso

logger = logging.getLogger("mir_media.collectors.rss")


def parse_entry_datetime(entry: Any) -> Optional[datetime]:
    """Извлекает дату публикации из RSS/Atom записи в UTC."""
    for field in ("published_parsed", "updated_parsed", "created_parsed"):
        struct = entry.get(field)
        if struct:
            try:
                ts = calendar.timegm(struct)
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                pass
    for field in ("published", "updated", "created"):
        raw = entry.get(field)
        if raw and isinstance(raw, str):
            try:
                dt = date_parser.parse(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except (ValueError, TypeError, OverflowError):
                pass
    return None


def parse_feed_bytes(
    content: bytes,
    source: SourceConfig,
    max_items: int = 8,
    max_summary_chars: int = 1400,
) -> List[NewsItem]:
    """Парсит сырые байты RSS/Atom в список NewsItem (удобно для модульного тестирования)."""
    parsed = feedparser.parse(content)
    items: List[NewsItem] = []
    fetched_iso = utc_now_iso()

    for entry in parsed.entries[:max_items]:
        raw_link = str(entry.get("link") or "").strip()
        if not raw_link and entry.get("links"):
            raw_link = str(entry["links"][0].get("href") or "").strip()
        if not is_safe_http_url(raw_link):
            continue

        raw_title = str(entry.get("title") or "").strip()
        title = sanitize_untrusted_text(raw_title, max_chars=280)
        if not title or len(title) < 8:
            continue

        raw_summary = ""
        if entry.get("summary"):
            raw_summary = str(entry["summary"])
        elif entry.get("description"):
            raw_summary = str(entry["description"])
        elif entry.get("content") and isinstance(entry["content"], list):
            raw_summary = str(entry["content"][0].get("value") or "")
        summary = sanitize_untrusted_text(raw_summary, max_chars=max_summary_chars)

        pub_dt = parse_entry_datetime(entry)
        published_iso = pub_dt.replace(microsecond=0).isoformat() if pub_dt else ""

        # Извлекаем кандидатов медиа из RSS (media:content, media:thumbnail, enclosure)
        # ВАЖНО: само наличие URL в RSS не даёт права на публикацию — лицензия проверяется отдельно в media/extractor.py!
        media_candidates: List[Dict[str, Any]] = []
        seen_media_urls = set()

        def _add_media_cand(u: str, mtype: str = "", origin: str = "rss", width: int = 0, height: int = 0) -> None:
            clean_u = (u or "").strip()
            if not clean_u or clean_u in seen_media_urls or not is_safe_http_url(clean_u):
                return
            seen_media_urls.add(clean_u)
            media_candidates.append({
                "url": clean_u,
                "mime_type": (mtype or "").lower().strip(),
                "origin": origin,
                "width": int(width or 0),
                "height": int(height or 0),
            })

        for mc in entry.get("media_content") or []:
            if isinstance(mc, dict):
                _add_media_cand(
                    str(mc.get("url") or ""),
                    str(mc.get("type") or mc.get("medium") or ""),
                    origin="rss_media_content",
                    width=int(mc.get("width") or 0) if str(mc.get("width") or "").isdigit() else 0,
                    height=int(mc.get("height") or 0) if str(mc.get("height") or "").isdigit() else 0,
                )
        for mt in entry.get("media_thumbnail") or []:
            if isinstance(mt, dict):
                _add_media_cand(
                    str(mt.get("url") or ""),
                    "image",
                    origin="rss_media_thumbnail",
                    width=int(mt.get("width") or 0) if str(mt.get("width") or "").isdigit() else 0,
                    height=int(mt.get("height") or 0) if str(mt.get("height") or "").isdigit() else 0,
                )
        for enc in entry.get("enclosures") or []:
            if isinstance(enc, dict):
                _add_media_cand(
                    str(enc.get("href") or enc.get("url") or ""),
                    str(enc.get("type") or ""),
                    origin="rss_enclosure",
                )

        item_id = hashlib.sha256(f"{source.id}:{raw_link}".encode("utf-8")).hexdigest()[:16]
        item = NewsItem(
            id=item_id,
            source_id=source.id,
            source_name=source.name,
            title=title,
            summary=summary,
            url=raw_link,
            canonical_url="",
            published_at=published_iso,
            fetched_at=fetched_iso,
            rubric_hint=source.rubric_hint,
            language=source.language,
            source_priority=source.priority,
            is_primary_source=source.is_primary_source,
            extra={"media_candidates": media_candidates} if media_candidates else {},
        )
        enrich_dedup_fields(item)
        items.append(item)

    return items


def fetch_rss_source(
    source: SourceConfig,
    session: requests.Session,
    timeout: int = 12,
    max_retries: int = 2,
    retry_backoff: float = 1.5,
    max_items: int = 8,
    max_summary_chars: int = 1400,
    cached_headers: Optional[Dict[str, str]] = None,
) -> Tuple[List[NewsItem], Dict[str, Any]]:
    """Загружает RSS/Atom источник с ETag/Last-Modified и экспоненциальными повторами."""
    req_headers: Dict[str, str] = {
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }
    if cached_headers:
        if cached_headers.get("etag"):
            req_headers["If-None-Match"] = cached_headers["etag"]
        if cached_headers.get("last_modified"):
            req_headers["If-Modified-Since"] = cached_headers["last_modified"]

    last_error = ""
    for attempt in range(max_retries + 1):
        try:
            resp = session.get(source.url, headers=req_headers, timeout=timeout, allow_redirects=True)
            if resp.status_code == 304:
                return [], {
                    "ok": True,
                    "status_code": 304,
                    "not_modified": True,
                    "etag": cached_headers.get("etag") if cached_headers else None,
                    "last_modified": cached_headers.get("last_modified") if cached_headers else None,
                }
            if resp.status_code == 200:
                items = parse_feed_bytes(
                    resp.content,
                    source=source,
                    max_items=max_items,
                    max_summary_chars=max_summary_chars,
                )
                return items, {
                    "ok": True,
                    "status_code": 200,
                    "items_fetched": len(items),
                    "etag": resp.headers.get("ETag"),
                    "last_modified": resp.headers.get("Last-Modified"),
                }
            last_error = f"HTTP {resp.status_code}"
            if resp.status_code in (403, 404, 410):
                break
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"

        if attempt < max_retries:
            time.sleep(retry_backoff * (2 ** attempt))

    logger.warning("Источник RSS %s недоступен: %s", source.id, last_error)
    return [], {"ok": False, "error": last_error}
