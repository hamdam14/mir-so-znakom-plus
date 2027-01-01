"""Менеджер сбора новостей со всех активных источников."""

from __future__ import annotations

import concurrent.futures
import logging
from typing import Any, Dict, List, Tuple

import requests

from mir_media.collectors.github_trending import fetch_github_source
from mir_media.collectors.hackernews import fetch_hackernews_source
from mir_media.collectors.rss import fetch_rss_source
from mir_media.collectors.social import fetch_bluesky_source, fetch_x_links_source
from mir_media.config import AppConfig
from mir_media.models import NewsItem, SourceConfig
from mir_media.storage import StateStore, utc_now_iso

logger = logging.getLogger("mir_media.collectors.manager")


class CollectorManager:
    """Координирует параллельный опрос всех включённых RSS и API источников."""

    def __init__(self, config: AppConfig, store: StateStore) -> None:
        self.config = config
        self.store = store

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        ua = str(self.config.collection.get("user_agent", "MirSoZnakomPlusBot/1.0"))
        session.headers.update({"User-Agent": ua})
        return session

    def _fetch_one(
        self,
        source: SourceConfig,
        cached_health: Dict[str, Any],
    ) -> Tuple[SourceConfig, List[NewsItem], Dict[str, Any]]:
        session = self._build_session()
        timeout = int(self.config.collection.get("request_timeout_seconds", 12))
        max_retries = int(self.config.collection.get("max_retries", 2))
        backoff = float(self.config.collection.get("retry_backoff_seconds", 1.5))
        max_items = int(self.config.collection.get("max_items_per_source_per_run", 8))
        max_chars = int(self.config.filtering.get("max_source_text_chars", 1400))

        try:
            if source.type == "rss":
                items, meta = fetch_rss_source(
                    source=source,
                    session=session,
                    timeout=timeout,
                    max_retries=max_retries,
                    retry_backoff=backoff,
                    max_items=max_items,
                    max_summary_chars=max_chars,
                    cached_headers=cached_health,
                )
            elif source.type == "hn_api":
                items, meta = fetch_hackernews_source(
                    source=source,
                    session=session,
                    timeout=timeout,
                    max_items=max_items,
                )
            elif source.type == "github_api":
                items, meta = fetch_github_source(
                    source=source,
                    session=session,
                    timeout=timeout,
                    max_items=max_items,
                )
            elif source.type == "bluesky":
                items, meta = fetch_bluesky_source(source, session, timeout=timeout, max_items=max_items)
            elif source.type == "x_links":
                items, meta = fetch_x_links_source(
                    source, session, self.config.root_dir, timeout=timeout, max_items=max_items
                )
            else:
                items, meta = [], {"ok": False, "error": f"Unknown source type: {source.type}"}
        finally:
            session.close()

        return source, items, meta

    def collect_all(self, max_workers: int = 8) -> Tuple[List[NewsItem], Dict[str, Any]]:
        """Опрашивает все активные источники, обновляет их health-статус и возвращает список новостей."""
        sources = self.config.enabled_sources()
        health_state = self.store.load_sources_health().get("sources", {})
        all_items: List[NewsItem] = []
        ok_count = 0
        fail_count = 0
        not_modified_count = 0

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(self._fetch_one, src, health_state.get(src.id, {})): src
                for src in sources
            }
            for future in concurrent.futures.as_completed(futures):
                src = futures[future]
                now_iso = utc_now_iso()
                try:
                    _, items, meta = future.result()
                except Exception as exc:
                    items, meta = [], {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

                prev = health_state.get(src.id, {})
                if meta.get("ok"):
                    ok_count += 1
                    if meta.get("not_modified"):
                        not_modified_count += 1
                    self.store.update_source_health(
                        src.id,
                        {
                            "name": src.name,
                            "url": src.url,
                            "type": src.type,
                            "last_checked_at": now_iso,
                            "last_ok_at": now_iso,
                            "consecutive_failures": 0,
                            "last_error": "",
                            "last_items_count": len(items),
                            "etag": meta.get("etag") or prev.get("etag"),
                            "last_modified": meta.get("last_modified") or prev.get("last_modified"),
                        },
                    )
                    all_items.extend(items)
                else:
                    fail_count += 1
                    failures = int(prev.get("consecutive_failures", 0)) + 1
                    err_msg = str(meta.get("error", "Unknown error"))
                    self.store.update_source_health(
                        src.id,
                        {
                            "name": src.name,
                            "url": src.url,
                            "type": src.type,
                            "last_checked_at": now_iso,
                            "consecutive_failures": failures,
                            "last_error": err_msg,
                        },
                    )
                    if failures >= 3:
                        self.store.record_error(
                            "collector",
                            f"Источник {src.id} ({src.name}) недоступен {failures} раз(а) подряд: {err_msg}",
                            severity="warning",
                        )

        # Сортируем по приоритету источника и новизне публикации
        all_items.sort(
            key=lambda it: (it.source_priority, 1 if it.is_primary_source else 0, it.published_at),
            reverse=True,
        )
        summary = {
            "total_sources": len(sources),
            "ok_sources": ok_count,
            "failed_sources": fail_count,
            "not_modified_sources": not_modified_count,
            "items_collected": len(all_items),
        }
        logger.info(
            "Сбор завершён: источников %d/%d OK (304: %d), собрано %d записей",
            ok_count,
            len(sources),
            not_modified_count,
            len(all_items),
        )
        return all_items, summary
