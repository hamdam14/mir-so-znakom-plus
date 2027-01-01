"""Надёжное бесплатное постоянное JSON-хранилище с блокировкой и атомарной записью.

Защита от потери данных и гонок:
1. Межпроцессная файловая блокировка `fcntl.flock` на каталоге state.
2. Атомарная запись через временный файл + `fsync` + `os.replace`.
3. Полное разделение реальных публикаций (`published.json`) и тестовых прогонов
   (`dry_run_published.json`), чтобы DRY_RUN никогда не загрязнял боевую историю
   и аналитику.
4. В GitHub Actions дополнительно защищается `concurrency: cancel-in-progress: false`
   и сохраняется в выделенную ветку `state` с безопасным ретраем.
5. Автоматические ежедневные резервные копии и ротация старых записей.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from mir_media.models import NewsItem, PublishedPostRecord, QueuedPost
from mir_media.security import scrub_secrets


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


DEFAULT_FILES: Dict[str, Any] = {
    "seen_items.json": {"items": {}, "url_index": {}, "hash_index": {}},
    "queue.json": {"posts": []},
    "published.json": {"posts": [], "idempotency_keys": {}},
    "dry_run_published.json": {"posts": [], "idempotency_keys": {}},
    "usage.json": {"daily": {}, "llm_cache": {}, "gh_runs": {}},
    "sources_health.json": {"sources": {}},
    "errors.json": {"errors": []},
    "analytics.json": {
        "snapshots": [],
        "rubric_quotas": {},
        "last_weekly_adaptation": None,
        "follower_history": [],
    },
    "meta.json": {
        "token_updated_at": None,
        "token_expires_at": None,
        "last_publish_at": None,
        "last_dry_run_publish_at": None,
        "last_run_at": None,
        "alerts_sent": {},
        "monetization_revenue_count": 0,
        "monetization_revenue_refs": [],
        "first_revenue_notified": False,
        "business_idea_titles": [],
        "recent_formats": {},
    },
}


class StateStore:
    """Файловое хранилище состояния проекта."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.state_dir / ".state.lock"
        self.backups_dir = self.state_dir / "backups"

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """Эксклюзивная блокировка на время чтения-изменения-записи."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "w", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _path(self, filename: str) -> Path:
        return self.state_dir / filename

    def _read_json(self, filename: str) -> Dict[str, Any]:
        path = self._path(filename)
        if not path.exists():
            return json.loads(json.dumps(DEFAULT_FILES[filename]))
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in DEFAULT_FILES[filename].items():
                    data.setdefault(k, json.loads(json.dumps(v)))
                return data
        except (json.JSONDecodeError, OSError):
            corrupt = self.state_dir / f"{filename}.corrupt.{int(datetime.now().timestamp())}"
            try:
                shutil.copy2(path, corrupt)
            except OSError:
                pass
        return json.loads(json.dumps(DEFAULT_FILES[filename]))

    def _write_json_atomic(self, filename: str, data: Dict[str, Any]) -> None:
        target = self._path(filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def ensure_initialized(self) -> None:
        with self.locked():
            for fname, default in DEFAULT_FILES.items():
                if not self._path(fname).exists():
                    self._write_json_atomic(fname, default)

    # ---- Найденные новости и история дедупликации ----

    def load_seen(self) -> Dict[str, Any]:
        return self._read_json("seen_items.json")

    def save_seen_items(self, items: List[NewsItem], statuses: Optional[Dict[str, str]] = None) -> None:
        with self.locked():
            data = self._read_json("seen_items.json")
            for item in items:
                record = {
                    "id": item.id,
                    "source_id": item.source_id,
                    "title": item.title,
                    "canonical_url": item.canonical_url,
                    "content_hash": item.content_hash,
                    "simhash": item.simhash,
                    "tokens": item.tokens[:40],
                    "rubric_hint": item.rubric_hint,
                    "published_at": item.published_at,
                    "fetched_at": item.fetched_at,
                    "status": (statuses or {}).get(item.id, "seen"),
                }
                data["items"][item.id] = record
                data["url_index"][item.canonical_url] = item.id
                if item.content_hash:
                    data["hash_index"][item.content_hash] = item.id
            self._write_json_atomic("seen_items.json", data)

    def mark_seen_status(self, item_id: str, status: str, reason: str = "") -> None:
        with self.locked():
            data = self._read_json("seen_items.json")
            if item_id in data["items"]:
                data["items"][item_id]["status"] = status
                if reason:
                    data["items"][item_id]["reason"] = scrub_secrets(reason)
                self._write_json_atomic("seen_items.json", data)

    # ---- Очередь публикаций ----

    def load_queue(self) -> List[QueuedPost]:
        data = self._read_json("queue.json")
        return [QueuedPost.from_dict(p) for p in data.get("posts", [])]

    def save_queue(self, posts: List[QueuedPost]) -> None:
        with self.locked():
            self._write_json_atomic("queue.json", {"posts": [p.to_dict() for p in posts]})

    def enqueue_posts(self, new_posts: List[QueuedPost], include_dry_run_keys: bool = False) -> int:
        if not new_posts:
            return 0
        with self.locked():
            queue_data = self._read_json("queue.json")
            pub_data = self._read_json("published.json")
            existing_keys = {
                p.get("idempotency_key")
                for p in queue_data.get("posts", [])
                if p.get("status") in ("queued", "container_created", "published")
            }
            existing_keys.update(pub_data.get("idempotency_keys", {}).keys())
            if include_dry_run_keys:
                dry_data = self._read_json("dry_run_published.json")
                existing_keys.update(dry_data.get("idempotency_keys", {}).keys())

            added = 0
            for post in new_posts:
                if post.idempotency_key in existing_keys:
                    continue
                queue_data["posts"].append(post.to_dict())
                existing_keys.add(post.idempotency_key)
                added += 1
            self._write_json_atomic("queue.json", queue_data)
            return added

    def update_queued_post(self, updated: QueuedPost) -> None:
        with self.locked():
            data = self._read_json("queue.json")
            posts = data.get("posts", [])
            updated.last_error = scrub_secrets(updated.last_error)
            replaced = False
            for idx, raw in enumerate(posts):
                if raw.get("id") == updated.id:
                    posts[idx] = updated.to_dict()
                    replaced = True
                    break
            if not replaced:
                posts.append(updated.to_dict())
            data["posts"] = posts
            self._write_json_atomic("queue.json", data)

    # ---- История публикаций (реальные и DRY_RUN строго разделены!) ----

    def load_published(self, dry_run: bool = False) -> List[PublishedPostRecord]:
        """Возвращает реальные публикации (`published.json`) или отдельно симуляции (`dry_run_published.json`)."""
        fname = "dry_run_published.json" if dry_run else "published.json"
        data = self._read_json(fname)
        # Страховочный фильтр: реальная история никогда не возвращает записи с dry_run=True
        posts = [PublishedPostRecord.from_dict(p) for p in data.get("posts", [])]
        if not dry_run:
            return [p for p in posts if not p.dry_run]
        return posts

    def is_idempotency_key_published(self, key: str, dry_run: bool = False) -> bool:
        """Проверяет идемпотентность в соответствующем контуре (production никогда не блокируется DRY_RUN)."""
        fname = "dry_run_published.json" if dry_run else "published.json"
        data = self._read_json(fname)
        return key in data.get("idempotency_keys", {})

    def record_published_post(self, record: PublishedPostRecord) -> None:
        """Записывает публикацию в `published.json` (production) или `dry_run_published.json` (DRY_RUN)."""
        target_file = "dry_run_published.json" if record.dry_run else "published.json"
        with self.locked():
            data = self._read_json(target_file)
            if record.idempotency_key in data["idempotency_keys"]:
                return
            data["posts"].append(record.to_dict())
            data["idempotency_keys"][record.idempotency_key] = {
                "media_id": record.media_id,
                "published_at": record.published_at,
                "rubric": record.rubric,
                "dry_run": record.dry_run,
            }
            self._write_json_atomic(target_file, data)

            meta = self._read_json("meta.json")
            if record.dry_run:
                meta["last_dry_run_publish_at"] = record.published_at
            else:
                meta["last_publish_at"] = record.published_at
                if record.rubric == "business_idea" and record.title:
                    titles = meta.get("business_idea_titles", [])
                    if record.title not in titles:
                        titles.append(record.title)
                    meta["business_idea_titles"] = titles[-120:]
                recent_formats = meta.get("recent_formats", {})
                rubric_fmts = recent_formats.get(record.rubric, [])
                rubric_fmts.append(record.format_name)
                recent_formats[record.rubric] = rubric_fmts[-10:]
                meta["recent_formats"] = recent_formats
            self._write_json_atomic("meta.json", meta)

    def update_published_metrics(
        self,
        media_id: str,
        metrics: Dict[str, Any],
        snapshot_key: Optional[str] = None,
        snapshot_payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        with self.locked():
            data = self._read_json("published.json")
            changed = False
            for raw in data.get("posts", []):
                if raw.get("media_id") == media_id and not raw.get("dry_run", False):
                    raw["metrics"] = metrics
                    raw["metrics_updated_at"] = utc_now_iso()
                    # Метрики только из приложения Threads — явно null
                    raw["unique_viewers"] = None
                    raw["follows_from_post"] = None
                    raw["non_follower_views"] = None
                    if snapshot_key and snapshot_payload:
                        snaps = dict(raw.get("metric_snapshots") or {})
                        # Не перезаписываем уже снятый снимок того же окна
                        if snapshot_key not in snaps:
                            snaps[snapshot_key] = snapshot_payload
                            raw["metric_snapshots"] = snaps
                    changed = True
                    break
            if changed:
                self._write_json_atomic("published.json", data)
            return changed

    # ---- Использование API, кэш LLM и лимиты ----

    def load_usage(self) -> Dict[str, Any]:
        return self._read_json("usage.json")

    def save_usage(self, usage: Dict[str, Any]) -> None:
        with self.locked():
            self._write_json_atomic("usage.json", usage)

    # ---- Состояние источников (ETag, Last-Modified, здоровье) ----

    def load_sources_health(self) -> Dict[str, Any]:
        return self._read_json("sources_health.json")

    def update_source_health(self, source_id: str, patch: Dict[str, Any]) -> None:
        clean_patch = dict(patch)
        if "last_error" in clean_patch and isinstance(clean_patch["last_error"], str):
            clean_patch["last_error"] = scrub_secrets(clean_patch["last_error"])
        with self.locked():
            data = self._read_json("sources_health.json")
            entry = data["sources"].get(source_id, {})
            entry.update(clean_patch)
            data["sources"][source_id] = entry
            self._write_json_atomic("sources_health.json", data)

    # ---- Журнал ошибок ----

    def load_errors(self) -> List[Dict[str, Any]]:
        return self._read_json("errors.json").get("errors", [])

    def record_error(self, component: str, message: str, severity: str = "error", details: Optional[Dict[str, Any]] = None) -> None:
        with self.locked():
            data = self._read_json("errors.json")
            data["errors"].append(
                {
                    "timestamp": utc_now_iso(),
                    "component": component,
                    "severity": severity,
                    "message": scrub_secrets(message),
                    "details": {k: scrub_secrets(str(v)) for k, v in (details or {}).items()},
                }
            )
            data["errors"] = data["errors"][-500:]
            self._write_json_atomic("errors.json", data)

    # ---- Аналитика и метаданные ----

    def load_analytics(self) -> Dict[str, Any]:
        return self._read_json("analytics.json")

    def save_analytics(self, analytics: Dict[str, Any]) -> None:
        with self.locked():
            self._write_json_atomic("analytics.json", analytics)

    def load_meta(self) -> Dict[str, Any]:
        return self._read_json("meta.json")

    def update_meta(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self.locked():
            meta = self._read_json("meta.json")
            meta.update(patch)
            self._write_json_atomic("meta.json", meta)
            return meta

    # ---- Резервное копирование и очистка старых данных ----

    def create_daily_backup(self, keep_days: int = 7) -> Path:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        dest = self.backups_dir / today
        with self.locked():
            dest.mkdir(parents=True, exist_ok=True)
            for fname in DEFAULT_FILES:
                src = self._path(fname)
                if src.exists():
                    shutil.copy2(src, dest / fname)
            if self.backups_dir.exists():
                existing = sorted([p for p in self.backups_dir.iterdir() if p.is_dir()])
                for old in existing[:-keep_days]:
                    shutil.rmtree(old, ignore_errors=True)
        return dest

    def prune_old_records(self, keep_seen_days: int = 180, keep_error_days: int = 30) -> Dict[str, int]:
        now = datetime.now(timezone.utc)
        seen_cutoff = now - timedelta(days=keep_seen_days)
        err_cutoff = now - timedelta(days=keep_error_days)
        removed_seen = 0
        removed_errors = 0

        with self.locked():
            seen = self._read_json("seen_items.json")
            kept_items = {}
            new_url_idx = {}
            new_hash_idx = {}
            for item_id, rec in seen.get("items", {}).items():
                ts_str = rec.get("fetched_at") or rec.get("published_at")
                keep = True
                if ts_str:
                    try:
                        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        if ts < seen_cutoff:
                            keep = False
                    except ValueError:
                        pass
                if keep:
                    kept_items[item_id] = rec
                    if rec.get("canonical_url"):
                        new_url_idx[rec["canonical_url"]] = item_id
                    if rec.get("content_hash"):
                        new_hash_idx[rec["content_hash"]] = item_id
                else:
                    removed_seen += 1
            seen["items"] = kept_items
            seen["url_index"] = new_url_idx
            seen["hash_index"] = new_hash_idx
            self._write_json_atomic("seen_items.json", seen)

            err_data = self._read_json("errors.json")
            kept_errs = []
            for err in err_data.get("errors", []):
                keep = True
                ts_str = err.get("timestamp")
                if ts_str:
                    try:
                        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        if ts < err_cutoff:
                            keep = False
                    except ValueError:
                        pass
                if keep:
                    kept_errs.append(err)
                else:
                    removed_errors += 1
            err_data["errors"] = kept_errs
            self._write_json_atomic("errors.json", err_data)

            usage = self._read_json("usage.json")
            cache = usage.get("llm_cache", {})
            cache_cutoff = now - timedelta(days=14)
            new_cache = {}
            for k, v in cache.items():
                ts_str = v.get("cached_at") if isinstance(v, dict) else None
                keep = True
                if ts_str:
                    try:
                        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        if ts < cache_cutoff:
                            keep = False
                    except ValueError:
                        pass
                if keep:
                    new_cache[k] = v
            usage["llm_cache"] = new_cache
            self._write_json_atomic("usage.json", usage)

        return {"removed_seen": removed_seen, "removed_errors": removed_errors}


def _read_json_safe(path: Path, default: Any) -> Any:
    if not path.exists():
        return json.loads(json.dumps(default))
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return json.loads(json.dumps(default))


def _max_iso(a: Optional[str], b: Optional[str]) -> Optional[str]:
    if not a:
        return b
    if not b:
        return a
    return a if str(a) >= str(b) else b


def merge_state_directories(remote_dir: Path, local_dir: Path) -> Dict[str, Any]:
    """Семантически объединяет состояние из remote (`origin/state`) и local (`state/`),
    записывая объединённый результат в `local_dir`.

    Защищает от потери данных при редком параллельном пересечении разных GitHub Actions
    workflows (`pipeline.yml`, `analytics.yml`, `token_refresh.yml`, `healthcheck.yml`),
    поскольку `concurrency.group` в GitHub Actions изолирует только запуски одного workflow.
    """
    local_dir.mkdir(parents=True, exist_ok=True)
    merged_files: List[str] = []

    def write_local(filename: str, payload: Any) -> None:
        target = local_dir / filename
        tmp = local_dir / f".{filename}.merge.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
        merged_files.append(filename)

    # 1. seen_items.json: объединение словарей items/url_index/hash_index
    r_seen = _read_json_safe(remote_dir / "seen_items.json", DEFAULT_FILES["seen_items.json"])
    l_seen = _read_json_safe(local_dir / "seen_items.json", DEFAULT_FILES["seen_items.json"])
    merged_seen = {
        "items": {**r_seen.get("items", {}), **l_seen.get("items", {})},
        "url_index": {**r_seen.get("url_index", {}), **l_seen.get("url_index", {})},
        "hash_index": {**r_seen.get("hash_index", {}), **l_seen.get("hash_index", {})},
    }
    write_local("seen_items.json", merged_seen)

    # 2. published.json и dry_run_published.json: объединение по id + idempotency_keys
    for fname in ("published.json", "dry_run_published.json"):
        r_pub = _read_json_safe(remote_dir / fname, DEFAULT_FILES[fname])
        l_pub = _read_json_safe(local_dir / fname, DEFAULT_FILES[fname])
        by_id: Dict[str, Dict[str, Any]] = {}
        for rec in r_pub.get("posts", []):
            pid = rec.get("id") or rec.get("post_id")
            if pid:
                by_id[pid] = dict(rec)
        for rec in l_pub.get("posts", []):
            pid = rec.get("id") or rec.get("post_id")
            if not pid:
                continue
            if pid in by_id:
                merged_rec = dict(by_id[pid])
                merged_rec.update(rec)
                # Сохраняем самые свежие метрики, если они были собраны analytics.yml
                if by_id[pid].get("metrics_updated_at") and (
                    not rec.get("metrics_updated_at")
                    or str(by_id[pid]["metrics_updated_at"]) > str(rec["metrics_updated_at"])
                ):
                    merged_rec["metrics"] = by_id[pid].get("metrics", {})
                    merged_rec["metrics_updated_at"] = by_id[pid]["metrics_updated_at"]
                by_id[pid] = merged_rec
            else:
                by_id[pid] = dict(rec)
        posts_sorted = sorted(by_id.values(), key=lambda x: str(x.get("published_at", "")))
        idem = {**r_pub.get("idempotency_keys", {}), **l_pub.get("idempotency_keys", {})}
        write_local(fname, {"posts": posts_sorted, "idempotency_keys": idem})

    # 3. queue.json: объединение по id, приоритет более продвинутых статусов
    status_rank = {"queued": 0, "container_created": 1, "expired": 2, "failed": 3, "published": 4}
    r_q = _read_json_safe(remote_dir / "queue.json", DEFAULT_FILES["queue.json"])
    l_q = _read_json_safe(local_dir / "queue.json", DEFAULT_FILES["queue.json"])
    q_by_id: Dict[str, Dict[str, Any]] = {}
    for post in r_q.get("posts", []):
        pid = post.get("id") or post.get("post_id")
        if pid:
            q_by_id[pid] = dict(post)
    for post in l_q.get("posts", []):
        pid = post.get("id") or post.get("post_id")
        if not pid:
            continue
        if pid not in q_by_id:
            q_by_id[pid] = dict(post)
        else:
            prev = q_by_id[pid]
            if status_rank.get(post.get("status", ""), 0) >= status_rank.get(prev.get("status", ""), 0):
                merged_post = dict(prev)
                merged_post.update(post)
                # Сохраняем creation_id, если он уже был создан в любом из прогонов
                if prev.get("creation_id") and not post.get("creation_id") and post.get("status") in ("queued", "container_created"):
                    merged_post["creation_id"] = prev["creation_id"]
                q_by_id[pid] = merged_post
    write_local("queue.json", {"posts": list(q_by_id.values())})

    # 4. usage.json: максимум счётчиков за день + объединение llm_cache и gh_runs
    r_u = _read_json_safe(remote_dir / "usage.json", DEFAULT_FILES["usage.json"])
    l_u = _read_json_safe(local_dir / "usage.json", DEFAULT_FILES["usage.json"])
    merged_daily: Dict[str, Dict[str, Any]] = {}
    for day in set(r_u.get("daily", {})) | set(l_u.get("daily", {})):
        rd = r_u.get("daily", {}).get(day, {})
        ld = l_u.get("daily", {}).get(day, {})
        merged_day: Dict[str, Any] = {}
        for k in set(rd) | set(ld):
            rv, lv = rd.get(k), ld.get(k)
            if isinstance(rv, (int, float)) and isinstance(lv, (int, float)):
                merged_day[k] = max(rv, lv)
            else:
                merged_day[k] = lv if lv is not None else rv
        merged_daily[day] = merged_day
    merged_gh: Dict[str, Any] = {}
    for m in set(r_u.get("gh_runs", {})) | set(l_u.get("gh_runs", {})):
        rv = r_u.get("gh_runs", {}).get(m)
        lv = l_u.get("gh_runs", {}).get(m)
        if isinstance(rv, dict) or isinstance(lv, dict):
            rd = rv if isinstance(rv, dict) else {}
            ld = lv if isinstance(lv, dict) else {}
            merged_gh[m] = {
                "runs": max(int(rd.get("runs", 0)), int(ld.get("runs", 0))),
                "estimated_minutes": max(int(rd.get("estimated_minutes", 0)), int(ld.get("estimated_minutes", 0))),
            }
        else:
            merged_gh[m] = max(int(rv or 0), int(lv or 0))
    write_local(
        "usage.json",
        {
            "daily": merged_daily,
            "llm_cache": {**r_u.get("llm_cache", {}), **l_u.get("llm_cache", {})},
            "gh_runs": merged_gh,
        },
    )

    # 5. sources_health.json: объединение по source_id с приоритетом более свежей проверки
    r_sh = _read_json_safe(remote_dir / "sources_health.json", DEFAULT_FILES["sources_health.json"])
    l_sh = _read_json_safe(local_dir / "sources_health.json", DEFAULT_FILES["sources_health.json"])
    merged_sources: Dict[str, Any] = dict(r_sh.get("sources", {}))
    for sid, rec in l_sh.get("sources", {}).items():
        prev = merged_sources.get(sid)
        if not prev or str(rec.get("last_checked_at", "")) >= str(prev.get("last_checked_at", "")):
            merged_sources[sid] = rec
    write_local("sources_health.json", {"sources": merged_sources})

    # 6. errors.json: объединение без дубликатов (последние 300)
    r_err = _read_json_safe(remote_dir / "errors.json", DEFAULT_FILES["errors.json"])
    l_err = _read_json_safe(local_dir / "errors.json", DEFAULT_FILES["errors.json"])
    seen_err = set()
    merged_errs = []
    for err in list(r_err.get("errors", [])) + list(l_err.get("errors", [])):
        key = (err.get("timestamp"), err.get("component"), err.get("message"))
        if key not in seen_err:
            seen_err.add(key)
            merged_errs.append(err)
    merged_errs.sort(key=lambda e: str(e.get("timestamp", "")))
    write_local("errors.json", {"errors": merged_errs[-300:]})

    # 7. analytics.json: приоритет более свежей адаптации + объединение snapshots
    r_an = _read_json_safe(remote_dir / "analytics.json", DEFAULT_FILES["analytics.json"])
    l_an = _read_json_safe(local_dir / "analytics.json", DEFAULT_FILES["analytics.json"])
    use_local_quotas = str(l_an.get("last_weekly_adaptation") or "") >= str(
        r_an.get("last_weekly_adaptation") or ""
    )
    snaps_by_ts: Dict[str, Any] = {}
    for s in list(r_an.get("snapshots", [])) + list(l_an.get("snapshots", [])):
        ts = str(s.get("timestamp") or s.get("date") or len(snaps_by_ts))
        snaps_by_ts[ts] = s
    write_local(
        "analytics.json",
        {
            "snapshots": list(snaps_by_ts.values())[-52:],
            "rubric_quotas": l_an.get("rubric_quotas") if use_local_quotas and l_an.get("rubric_quotas") else r_an.get("rubric_quotas", {}),
            "last_weekly_adaptation": _max_iso(r_an.get("last_weekly_adaptation"), l_an.get("last_weekly_adaptation")),
            "follower_history": (
                l_an.get("follower_history", [])
                if len(l_an.get("follower_history", [])) >= len(r_an.get("follower_history", []))
                else r_an.get("follower_history", [])
            )[-365:],
        },
    )

    # 8. meta.json: бережное объединение меток времени, списков и счётчиков
    r_m = _read_json_safe(remote_dir / "meta.json", DEFAULT_FILES["meta.json"])
    l_m = _read_json_safe(local_dir / "meta.json", DEFAULT_FILES["meta.json"])
    merged_meta = dict(r_m)
    merged_meta.update({k: v for k, v in l_m.items() if v is not None})
    for ts_key in ("token_updated_at", "token_expires_at", "last_publish_at", "last_dry_run_publish_at", "last_run_at"):
        merged_meta[ts_key] = _max_iso(r_m.get(ts_key), l_m.get(ts_key))
    merged_meta["alerts_sent"] = {**r_m.get("alerts_sent", {}), **l_m.get("alerts_sent", {})}
    merged_meta["recent_formats"] = {**r_m.get("recent_formats", {}), **l_m.get("recent_formats", {})}
    merged_meta["monetization_revenue_count"] = max(
        int(r_m.get("monetization_revenue_count", 0)),
        int(l_m.get("monetization_revenue_count", 0)),
    )
    refs = list(dict.fromkeys(list(r_m.get("monetization_revenue_refs", [])) + list(l_m.get("monetization_revenue_refs", []))))
    merged_meta["monetization_revenue_refs"] = refs[-500:]
    merged_meta["first_revenue_notified"] = bool(r_m.get("first_revenue_notified") or l_m.get("first_revenue_notified"))
    ideas = list(dict.fromkeys(list(r_m.get("business_idea_titles", [])) + list(l_m.get("business_idea_titles", []))))
    merged_meta["business_idea_titles"] = ideas[-500:]
    write_local("meta.json", merged_meta)

    return {"merged_files": merged_files}

