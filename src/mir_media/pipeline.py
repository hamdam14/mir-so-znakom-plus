"""Главный автономный конвейер: сбор -> дедупликация -> фильтрация -> генерация -> планировщик -> публикация."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests

from mir_media.budget import BudgetGuard, QuotaExhaustedError
from mir_media.collectors.manager import CollectorManager
from mir_media.config import AppConfig
from mir_media.filtering.classifier import NOT_SCORED_YET, filter_and_score_items, is_github_content
from mir_media.filtering.dedup import DuplicateDetector
from mir_media.filtering.quality import check_freshness, verify_source_url_live
from mir_media.llm.gemini_client import GeminiClient
from mir_media.llm.generator import PostGenerator, infer_theme_cluster
from mir_media.models import QueuedPost
from mir_media.notifications import AlertNotifier
from mir_media.scheduler import PublicationScheduler
from mir_media.storage import StateStore, utc_now_iso
from mir_media.threads_api import ThreadsAuthError, ThreadsClient, ThreadsRateLimitError

logger = logging.getLogger("mir_media.pipeline")


class MediaPipeline:
    """Объединяет все подсистемы в единый безопасный цикл, запускаемый каждые 15 минут."""

    def __init__(
        self,
        config: AppConfig,
        store: Optional[StateStore] = None,
        gemini: Optional[GeminiClient] = None,
        threads: Optional[ThreadsClient] = None,
        notifier: Optional[AlertNotifier] = None,
    ) -> None:
        self.config = config
        self.store = store or StateStore(config.state_dir)
        self.store.ensure_initialized()
        self.budget = BudgetGuard(config, self.store)
        self.gemini = gemini if gemini is not None else GeminiClient(config, self.budget)
        self.threads = threads if threads is not None else ThreadsClient(config, self.store, self.budget)
        self.notifier = notifier if notifier is not None else AlertNotifier(config, self.store)
        self.collector = CollectorManager(config, self.store)
        self.generator = PostGenerator(config, self.store, self.gemini)
        self.scheduler = PublicationScheduler(config, self.store)

    def collect_and_enqueue(
        self,
        max_generate_per_run: int = 4,
        verify_live_urls: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Собирает свежие новости, отсеивает дубли/шум и добавляет лучшие посты в очередь."""
        raw_items, collect_stats = self.collector.collect_all()

        seen_state = self.store.load_seen()
        threshold = float(self.config.filtering.get("semantic_duplicate_threshold", 0.58))
        detector = DuplicateDetector(seen_state, threshold=threshold)

        max_age = int(self.config.collection.get("max_article_age_hours", 48))
        unique_items = []
        dup_count = 0
        stale_skipped = 0
        for item in raw_items:
            fresh_ok, _ = check_freshness(item, max_age_hours=max_age)
            if not fresh_ok:
                stale_skipped += 1
                continue
            is_dup, _ = detector.check_duplicate(item)
            if is_dup:
                dup_count += 1
                continue
            detector.remember(item)
            unique_items.append(item)

        # Балансируем кандидатов по рубрикам перед ограничением max_candidates, чтобы ни одна рубрика не вытесняла остальные
        max_candidates = int(self.config.collection.get("max_candidates_per_run", 60))
        by_hint: Dict[str, List[Any]] = {}
        for it in unique_items:
            by_hint.setdefault(it.rubric_hint, []).append(it)
        balanced_items = []
        while len(balanced_items) < max_candidates and any(by_hint.values()):
            news_hints = (
                "viral_news",
                "ai_news",
                "business_news",
                "entertainment",
                "good_news",
                "ai_tools",
            )
            for hint in news_hints:
                bucket = by_hint.get(hint)
                if bucket and len(balanced_items) < max_candidates:
                    balanced_items.append(bucket.pop(0))
            for hint, bucket in list(by_hint.items()):
                if hint not in news_hints and bucket and len(balanced_items) < max_candidates:
                    balanced_items.append(bucket.pop(0))
        unique_items = balanced_items

        # Сначала проверяем потребность очереди по рубрикам: если буфер уже полон, НЕ тратим запросы к LLM!
        existing_queue = [p for p in self.store.load_queue() if p.status == "queued"]
        queued_by_rubric: Dict[str, int] = {}
        for qp in existing_queue:
            queued_by_rubric[qp.rubric] = queued_by_rubric.get(qp.rubric, 0) + 1

        quotas = self.scheduler.get_effective_quotas()
        rubrics_needing_news = {
            r for r in (
                "viral_news",
                "ai_news",
                "business_news",
                "ai_tools",
                "entertainment",
                "good_news",
            )
            if quotas.get(r, 0) > 0 and queued_by_rubric.get(r, 0) < quotas.get(r, 0) + 1
        }
        skip_llm_scoring = len(rubrics_needing_news) == 0

        accepted, rejected = filter_and_score_items(
            unique_items,
            self.config,
            self.gemini,
            skip_llm=skip_llm_scoring,
        )

        # Сохраняем в seen_items ТОЛЬКО отклонённые фильтром новости.
        # Принятые кандидаты, до которых не дошла очередь из-за max_generate_per_run, НЕ сжигаем,
        # чтобы следующий 15-минутный цикл мог обработать их без потери свежих новостей!
        # Не прочитанные Gemini тоже не сжигаем: они дождутся своей пачки или устареют сами.
        rejected_items = [it for it, fa in rejected if fa.reject_reason != NOT_SCORED_YET]
        rejected_statuses: Dict[str, str] = {
            it.id: f"rejected:{fa.reject_reason}" for it, fa in rejected
        }
        if rejected_items:
            self.store.save_seen_items(rejected_items, statuses=rejected_statuses)

        should_verify_url = (
            bool(self.config.collection.get("verify_source_url_live", True))
            if verify_live_urls is None
            else verify_live_urls
        )

        # Выбираем лучших кандидатов равномерно по 3 новостным рубрикам (business_idea обрабатывается отдельно)
        accepted_by_rubric: Dict[str, List[Any]] = {}
        business_trend_candidates: List[Any] = []
        for pair in accepted:
            if pair[1].rubric == "business_idea":
                business_trend_candidates.append(pair)
            else:
                accepted_by_rubric.setdefault(pair[1].rubric, []).append(pair)
        ordered_candidates = []
        while any(accepted_by_rubric.values()):
            rubric_order = sorted(
                [r for r, lst in accepted_by_rubric.items() if lst],
                key=lambda r: queued_by_rubric.get(r, 0) / max(1, quotas.get(r, 1)),
            )
            for r in rubric_order:
                if accepted_by_rubric[r]:
                    ordered_candidates.append(accepted_by_rubric[r].pop(0))

        # Межрубричная защита от дублей: не используем один и тот же canonical_url повторно
        used_canonical_urls = {
            (p.source_url or "").split("?")[0].rstrip("/")
            for p in existing_queue
            if p.source_url
        }
        # Контроль лимита GitHub-проектов в ai_news по ДОМЕНУ И СОДЕРЖАНИЮ (не более 15% дневной квоты -> max 1 в очереди/сутки)
        ai_quota = max(1, int(quotas.get("ai_news", 7)))
        max_gh_share = float(self.config.style.get("max_github_share_in_ai_news", 0.15))
        max_gh_posts = max(1, int(ai_quota * max_gh_share))
        gh_in_ai_queue = sum(
            1 for p in existing_queue
            if p.rubric == "ai_news" and p.status in ("queued", "container_created")
            and is_github_content(p.text, p.source_url or "", "")
        )
        # Контроль тематического разнообразия по topic_tag внутри очереди
        topic_counts: Dict[str, int] = {}
        for p in existing_queue:
            if p.topic_tag:
                k = f"{p.rubric}:{p.topic_tag.lower()}"
                topic_counts[k] = topic_counts.get(k, 0) + 1

        # Разнообразие источников: не более N постов с одного источника (очередь + сегодняшние)
        max_per_source = int(self.config.style.get("max_posts_per_source_per_day", 3))
        source_counts: Dict[str, int] = {}
        for p in existing_queue:
            key = (p.source_name or "").lower().strip()
            if key:
                source_counts[key] = source_counts.get(key, 0) + 1
        for p in self.store.load_published(dry_run=self.config.dry_run):
            key = (p.source_name or "").lower().strip()
            if key:
                source_counts[key] = source_counts.get(key, 0) + 1

        new_posts: List[QueuedPost] = []
        generated_count = 0
        quota_paused = False
        sess = requests.Session()
        try:
            for item, assessment in ordered_candidates:
                if generated_count >= max_generate_per_run:
                    break
                rubric = assessment.rubric
                rubric_quota = quotas.get(rubric, 0)
                if rubric_quota <= 0:
                    continue
                if queued_by_rubric.get(rubric, 0) >= rubric_quota + 2:
                    continue

                canon_key = (item.canonical_url or item.url or "").split("?")[0].rstrip("/")
                if canon_key and canon_key in used_canonical_urls:
                    continue

                src_key = (item.source_name or item.source_id or "").lower().strip()
                if src_key and source_counts.get(src_key, 0) >= max_per_source:
                    continue

                is_gh = is_github_content(f"{item.title} {item.summary[:400]}", canon_key, item.source_id)
                if rubric == "viral_news" and is_gh:
                    continue
                if rubric == "ai_news" and is_gh and gh_in_ai_queue >= max_gh_posts:
                    continue

                if should_verify_url:
                    live_ok, live_msg = verify_source_url_live(item.url, session=sess)
                    if not live_ok:
                        self.store.save_seen_items([item], statuses={item.id: "rejected_dead_url"})
                        self.store.mark_seen_status(item.id, "rejected_dead_url", live_msg)
                        continue

                try:
                    post = self.generator.generate_news_post(item, assessment)
                except QuotaExhaustedError as exc:
                    logger.warning("Генерация приостановлена из-за бесплатного лимита LLM: %s", exc)
                    quota_paused = True
                    break
                except Exception as exc:
                    self.store.record_error("generator", f"Ошибка генерации {item.id}: {exc}")
                    continue

                if post is None:
                    self.store.save_seen_items([item], statuses={item.id: "rejected_by_quality_gate"})
                    continue

                if post is not None:
                    # Повторная проверка GitHub по готовому тексту публикации
                    post_is_gh = is_gh or is_github_content(post.text, post.source_url or "", item.source_id)
                    if rubric == "viral_news" and post_is_gh:
                        self.store.save_seen_items([item], statuses={item.id: "rejected_github_in_viral_news"})
                        continue
                    if rubric == "ai_news" and post_is_gh and gh_in_ai_queue >= max_gh_posts:
                        self.store.save_seen_items([item], statuses={item.id: "rejected_github_quota_exceeded"})
                        continue
                    # Ограничение однообразных тем внутри рубрики (viral: max 2; иначе max 2)
                    if post.topic_tag and not (rubric == "ai_news" and post.topic_tag.lower() == "искусственный интеллект"):
                        tk = f"{rubric}:{post.topic_tag.lower()}"
                        topic_cap = 2
                        if topic_counts.get(tk, 0) >= topic_cap:
                            self.store.save_seen_items([item], statuses={item.id: "rejected_topic_saturation"})
                            continue
                        topic_counts[tk] = topic_counts.get(tk, 0) + 1
                    # Тематические кластеры (космос/игры/…): не более 2 на viral_news за прогон
                    theme = infer_theme_cluster(post.title or item.title, post.topic_tag or "", post.text or "")
                    theme_key = f"{rubric}:theme:{theme}"
                    theme_cap = 2 if rubric == "viral_news" else 3
                    if theme != "other" and topic_counts.get(theme_key, 0) >= theme_cap:
                        self.store.save_seen_items([item], statuses={item.id: "rejected_theme_diversity"})
                        continue
                    if theme != "other":
                        topic_counts[theme_key] = topic_counts.get(theme_key, 0) + 1

                    new_posts.append(post)
                    queued_by_rubric[rubric] = queued_by_rubric.get(rubric, 0) + 1
                    generated_count += 1
                    if canon_key:
                        used_canonical_urls.add(canon_key)
                    if src_key:
                        source_counts[src_key] = source_counts.get(src_key, 0) + 1
                    if rubric == "ai_news" and post_is_gh:
                        gh_in_ai_queue += 1
                    self.store.save_seen_items([item], statuses={item.id: "queued"})
        finally:
            sess.close()

        # Генерируем 1 ежедневную «Бизнес-идею дня» преимущественно из профильных бизнес/e-commerce/потребительских источников
        biz_generated = False
        if not quota_paused and self.scheduler.needs_business_idea_today():
            biz_pool = [it for it, _ in business_trend_candidates] + [
                it for it, fa in accepted if fa.rubric in ("viral_news", "business_news", "good_news", "ai_news")
            ]
            biz_attempts = 0
            for cand_item in biz_pool:
                if biz_attempts >= 3:
                    break
                c_key = (cand_item.canonical_url or cand_item.url or "").split("?")[0].rstrip("/")
                if c_key and c_key in used_canonical_urls:
                    continue
                if should_verify_url:
                    ok_url, _ = verify_source_url_live(cand_item.url)
                    if not ok_url:
                        continue
                biz_attempts += 1
                try:
                    biz_post = self.generator.generate_business_idea(trend_item=cand_item)
                    if biz_post is not None:
                        new_posts.append(biz_post)
                        biz_generated = True
                        if c_key:
                            used_canonical_urls.add(c_key)
                        self.store.save_seen_items([cand_item], statuses={cand_item.id: "queued_business_idea"})
                        break
                except QuotaExhaustedError as exc:
                    logger.warning("Генерация бизнес-идеи отложена (бесплатный лимит LLM): %s", exc)
                    quota_paused = True
                    break
                except Exception as exc:
                    self.store.record_error("generator", f"Ошибка генерации бизнес-идеи: {exc}")
            # Если в DRY_RUN без ключа Gemini нет кандидатов из RSS — допускаем офлайн-превью
            if not biz_generated and not quota_paused and biz_attempts == 0 and self.config.dry_run and not self.gemini.is_configured:
                biz_post = self.generator.generate_business_idea(trend_item=None)
                if biz_post is not None:
                    new_posts.append(biz_post)
                    biz_generated = True

        enqueued = self.store.enqueue_posts(new_posts, include_dry_run_keys=self.config.dry_run)
        return {
            "collect": collect_stats,
            "stale_skipped": stale_skipped,
            "duplicates_skipped": dup_count,
            "llm_scoring_skipped_queue_full": skip_llm_scoring,
            "accepted_candidates": len(accepted),
            "rejected_candidates": len(rejected),
            "generated_news_posts": generated_count,
            "business_idea_generated": biz_generated,
            "enqueued": enqueued,
            "quota_paused": quota_paused,
        }

    def publish_due(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        """Публикует максимум 1 пост за цикл (защита от залпа), если расписание и лимиты позволяют."""
        decision = self.scheduler.select_next_post(now_utc=now_utc)
        if not decision.can_publish or decision.selected_post is None:
            return {
                "published": False,
                "reason": decision.reason,
                "published_today_total": decision.published_today_total,
            }

        post = decision.selected_post
        try:
            record = self.threads.publish_queued_post(post)
            return {
                "published": True,
                "reason": decision.reason,
                "media_id": record.media_id,
                "permalink": record.permalink,
                "rubric": record.rubric,
                "dry_run": record.dry_run,
                "text_preview": record.text[:140],
            }
        except ThreadsAuthError as exc:
            post.last_error = str(exc)
            self.store.update_queued_post(post)
            expired_auth = self.scheduler.expire_auth_blocked_queue_items()
            self.store.record_error("threads_api", str(exc), severity="critical")
            self.notifier.send_critical(
                alert_key="threads_auth_error",
                title=f"[{self.config.project_name}] Ошибка авторизации Threads API",
                body=(
                    f"Публикация остановлена: API access blocked / токен / разрешения.\n{exc}\n"
                    f"Снято из очереди просроченных после блокировки: {expired_auth}.\n"
                    "Нужна повторная авторизация приложения Threads в Meta Developer Console "
                    "и обновление секрета THREADS_ACCESS_TOKEN (workflow Refresh Threads Long-Lived Token)."
                ),
            )
            return {
                "published": False,
                "reason": "threads_auth_error",
                "error": str(exc),
                "expired_auth_blocked": expired_auth,
            }
        except ThreadsRateLimitError as exc:
            post.last_error = str(exc)
            self.store.update_queued_post(post)
            self.store.record_error("threads_api", str(exc), severity="warning")
            return {"published": False, "reason": "threads_rate_limit", "error": str(exc)}
        except Exception as exc:
            post.last_error = str(exc)
            if post.attempts >= 3:
                post.status = "failed"
            self.store.update_queued_post(post)
            self.store.record_error("threads_api", f"Ошибка публикации {post.id}: {exc}", severity="error")
            return {"published": False, "reason": "publish_error", "error": str(exc)}

    def run_full_cycle(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        """Полный 15-минутный автономный цикл работы."""
        ref_utc = now_utc or datetime.now(timezone.utc)
        gh_usage = self.budget.record_gh_actions_run(estimated_minutes=1)
        if gh_usage.get("private_limit_warning"):
            self.notifier.send_critical(
                alert_key="gh_actions_private_minutes_warning",
                title=f"[{self.config.project_name}] Приближение к бесплатному лимиту минут GitHub Actions",
                body=(
                    f"За месяц {gh_usage['month']} израсходовано ~{gh_usage['estimated_minutes']} мин "
                    f"в приватном репозитории. Чтобы гарантировать бюджет 0 €, переведите репозиторий в public "
                    f"или уменьшите частоту cron в .github/workflows/pipeline.yml."
                ),
            )

        # Если Threads API заблокирован, сначала освобождаем зависшую очередь — иначе генерация вечно skip_llm
        expired_auth = self.scheduler.expire_auth_blocked_queue_items(now_utc=ref_utc)
        collect_res = self.collect_and_enqueue()
        if expired_auth:
            collect_res = {**collect_res, "expired_auth_blocked_queue": expired_auth}
        publish_res = self.publish_due(now_utc=ref_utc)

        # Раз в сутки создаём бэкап и чистим устаревшие записи
        meta = self.store.load_meta()
        today_str = ref_utc.strftime("%Y-%m-%d")
        if meta.get("last_maintenance_date") != today_str:
            self.store.create_daily_backup(keep_days=int(self.config.storage.get("keep_daily_backups", 7)))
            self.store.prune_old_records(
                keep_seen_days=int(self.config.storage.get("keep_seen_days", 180)),
                keep_error_days=int(self.config.storage.get("keep_error_days", 30)),
            )
            self.store.update_meta({"last_maintenance_date": today_str})

        self.store.update_meta({"last_run_at": utc_now_iso()})
        return {
            "run_at": utc_now_iso(),
            "dry_run": self.config.dry_run,
            "emergency_stop": self.config.emergency_stop,
            "collect_and_enqueue": collect_res,
            "publish": publish_res,
            "budget": self.budget.daily_summary(),
        }
