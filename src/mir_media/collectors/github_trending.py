"""Сборщик заметных open-source AI-проектов через официальный GitHub Search API."""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Tuple

import requests

from mir_media.filtering.dedup import enrich_dedup_fields
from mir_media.models import NewsItem, SourceConfig
from mir_media.security import is_safe_http_url, sanitize_untrusted_text
from mir_media.storage import utc_now_iso

logger = logging.getLogger("mir_media.collectors.github")


def fetch_github_source(
    source: SourceConfig,
    session: requests.Session,
    timeout: int = 12,
    max_items: int = 8,
) -> Tuple[List[NewsItem], Dict[str, Any]]:
    """Ищет актуальные open-source репозитории через официальный GitHub REST API v3."""
    base_query = str(source.params.get("query", "topic:ai stars:>200"))
    lookback_days = int(source.params.get("lookback_days", 14))
    per_page = min(int(source.params.get("per_page", max_items)), max_items)

    since_date = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    full_query = f"{base_query} pushed:>={since_date}"

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    gh_token = os.getenv("GITHUB_TOKEN", "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    try:
        resp = session.get(
            source.url,
            params={"q": full_query, "sort": "updated", "order": "desc", "per_page": per_page},
            headers=headers,
            timeout=timeout,
        )
        if resp.status_code != 200:
            return [], {"ok": False, "error": f"HTTP {resp.status_code}"}
        payload = resp.json()
        repos = payload.get("items", []) if isinstance(payload, dict) else []
    except Exception as exc:
        return [], {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    items: List[NewsItem] = []
    fetched_iso = utc_now_iso()

    for repo in repos[:max_items]:
        url = str(repo.get("html_url") or "").strip()
        if not is_safe_http_url(url):
            continue
        full_name = sanitize_untrusted_text(str(repo.get("full_name") or ""), max_chars=120)
        desc = sanitize_untrusted_text(str(repo.get("description") or ""), max_chars=600)
        if not full_name or not desc:
            continue
        stars = int(repo.get("stargazers_count") or 0)
        lang = str(repo.get("language") or "не указан")
        topics = ", ".join((repo.get("topics") or [])[:5])
        license_info = (repo.get("license") or {}).get("spdx_id") or "open-source"

        title = f"Open-source проект {full_name}: {desc[:120]}"
        summary = (
            f"Репозиторий {full_name} на GitHub ({stars} звёзд, язык: {lang}, лицензия: {license_info}). "
            f"Описание: {desc}. Темы: {topics}."
        )
        pushed_at = str(repo.get("pushed_at") or repo.get("updated_at") or "")
        if pushed_at.endswith("Z"):
            pushed_at = pushed_at[:-1] + "+00:00"

        item_id = hashlib.sha256(f"{source.id}:{full_name}:{pushed_at[:10]}".encode("utf-8")).hexdigest()[:16]
        item = NewsItem(
            id=item_id,
            source_id=source.id,
            source_name=source.name,
            title=title,
            summary=summary,
            url=url,
            canonical_url="",
            published_at=pushed_at,
            fetched_at=fetched_iso,
            rubric_hint=source.rubric_hint,
            language=source.language,
            source_priority=source.priority,
            is_primary_source=source.is_primary_source,
            extra={"stars": stars, "language": lang, "license": license_info},
        )
        enrich_dedup_fields(item)
        items.append(item)

    return items, {"ok": True, "status_code": 200, "items_fetched": len(items)}
