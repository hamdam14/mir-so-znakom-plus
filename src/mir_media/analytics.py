"""Аналитика официальных метрик Threads и мягкая еженедельная адаптация квот рубрик."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from mir_media.config import AppConfig
from mir_media.filtering.quality import parse_iso_utc
from mir_media.models import PublishedPostRecord
from mir_media.storage import StateStore, utc_now_iso
from mir_media.threads_api import ThreadsClient

logger = logging.getLogger("mir_media.analytics")


def compute_engagement_score(metrics: Dict[str, int], weights: Dict[str, float]) -> float:
    """Считает взвешенную оценку вовлечённости поста по доступным метрикам Threads."""
    score = 0.0
    for key, weight in weights.items():
        score += float(metrics.get(key, 0) or 0) * float(weight)
    return round(score, 2)


class AnalyticsEngine:
    """Собирает метрики Threads, строит отчёты по рубрикам/часам и мягко адаптирует квоты."""

    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        threads: Optional[ThreadsClient] = None,
    ) -> None:
        self.config = config
        self.store = store
        self.threads = threads

    def refresh_metrics_from_threads(self, lookback_days: int = 7) -> Dict[str, Any]:
        """Подтягивает свежие официальные метрики по постам и числу подписчиков."""
        if not self.config.analytics.get("enabled", True):
            return {"updated_posts": 0, "followers_count": None, "skipped": "disabled"}

        if self.threads is None or not self.threads.is_configured or self.config.dry_run:
            return {"updated_posts": 0, "followers_count": None, "skipped": "dry_run_or_unconfigured"}

        cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
        published = self.store.load_published()
        updated = 0
        errors = 0

        for rec in published:
            if rec.dry_run:
                continue
            dt = parse_iso_utc(rec.published_at)
            if dt is None or dt < cutoff:
                continue
            try:
                metrics = self.threads.get_media_insights(rec.media_id)
                if metrics:
                    self.store.update_published_metrics(rec.media_id, metrics)
                    updated += 1
            except Exception as exc:
                errors += 1
                logger.warning("Не удалось получить метрики поста %s: %s", rec.media_id, exc)

        followers: Optional[int] = None
        try:
            followers = self.threads.get_user_followers_count()
        except Exception as exc:
            logger.warning("Не удалось получить число подписчиков: %s", exc)

        analytics = self.store.load_analytics()
        if followers is not None:
            history = analytics.setdefault("follower_history", [])
            history.append({"timestamp": utc_now_iso(), "followers_count": followers})
            analytics["follower_history"] = history[-104:]
            self.store.save_analytics(analytics)

        return {"updated_posts": updated, "errors": errors, "followers_count": followers}

    def summarize_performance(
        self,
        published: List[PublishedPostRecord],
        lookback_days: Optional[int] = None,
        include_dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Агрегирует эффективность каждой рубрики и каждого часа публикации."""
        days = int(lookback_days or self.config.analytics.get("lookback_days", 7))
        weights = dict(self.config.analytics.get("weights", {}))
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)

        rubric_stats: Dict[str, Dict[str, Any]] = {}
        hour_stats: Dict[str, Dict[str, Any]] = {}

        for rec in published:
            if rec.dry_run and not include_dry_run:
                continue
            dt = parse_iso_utc(rec.published_at)
            if dt is None or dt < cutoff:
                continue

            eng = compute_engagement_score(rec.metrics or {}, weights)
            r_entry = rubric_stats.setdefault(
                rec.rubric,
                {
                    "posts": 0,
                    "views": 0,
                    "likes": 0,
                    "replies": 0,
                    "reposts": 0,
                    "quotes": 0,
                    "shares": 0,
                    "total_engagement": 0.0,
                },
            )
            r_entry["posts"] += 1
            for m in ("views", "likes", "replies", "reposts", "quotes", "shares"):
                r_entry[m] += int((rec.metrics or {}).get(m, 0) or 0)
            r_entry["total_engagement"] += eng

            h_key = f"{int(rec.published_local_hour):02d}:00"
            h_entry = hour_stats.setdefault(h_key, {"posts": 0, "total_engagement": 0.0})
            h_entry["posts"] += 1
            h_entry["total_engagement"] += eng

        for r_entry in rubric_stats.values():
            r_entry["avg_engagement"] = round(
                r_entry["total_engagement"] / max(1, r_entry["posts"]), 2
            )
        for h_entry in hour_stats.values():
            h_entry["avg_engagement"] = round(
                h_entry["total_engagement"] / max(1, h_entry["posts"]), 2
            )

        analytics = self.store.load_analytics()
        f_hist = analytics.get("follower_history", [])
        follower_delta: Optional[int] = None
        if len(f_hist) >= 2:
            follower_delta = int(f_hist[-1]["followers_count"]) - int(f_hist[0]["followers_count"])

        return {
            "generated_at": utc_now_iso(),
            "lookback_days": days,
            "rubrics": rubric_stats,
            "hours": hour_stats,
            "follower_delta": follower_delta,
        }

    def run_weekly_adaptation(self) -> Dict[str, Any]:
        """Раз в неделю мягко корректирует дневные квоты на основе накопленной статистики.

        Ограничения безопасности:
        - Всегда анализирует ТОЛЬКО реальные публикации (DRY_RUN полностью исключён).
        - Не принимает решений при недостаточной выборке (< min_posts_per_rubric_for_adaptation).
        - Сохраняет все 4 рубрики и фиксированную 1 «Бизнес-идею дня».
        - Сдвигает квоту максимум на +/- max_weekly_quota_delta (по умолчанию 1) за неделю.
        - Никогда не превышает schedule.max_posts_per_day (20).
        """
        published = self.store.load_published(dry_run=False)
        summary = self.summarize_performance(published, include_dry_run=False)
        min_posts = int(self.config.analytics.get("min_posts_per_rubric_for_adaptation", 10))
        max_delta = int(self.config.analytics.get("max_weekly_quota_delta", 1))
        max_total = int(self.config.schedule.get("max_posts_per_day", 20))

        analytics = self.store.load_analytics()
        current_quotas: Dict[str, int] = {}
        adjustable_rubrics: List[str] = []

        for rubric, rcfg in self.config.rubrics.items():
            default_lim = int(rcfg.get("daily_limit", 0))
            if rcfg.get("fixed_daily_quota", False):
                current_quotas[rubric] = default_lim
            else:
                current_quotas[rubric] = int(analytics.get("rubric_quotas", {}).get(rubric, default_lim))
                if rcfg.get("enabled", True):
                    adjustable_rubrics.append(rubric)

        # Проверяем достаточность выборки для ВСЕХ настраиваемых рубрик
        sufficient = all(
            summary["rubrics"].get(r, {}).get("posts", 0) >= min_posts
            for r in adjustable_rubrics
        )

        new_quotas = dict(current_quotas)
        adjustment_note = "Недостаточно данных для корректировки — квоты сохранены без изменений"

        if sufficient and len(adjustable_rubrics) >= 2:
            ranked = sorted(
                adjustable_rubrics,
                key=lambda r: summary["rubrics"][r]["avg_engagement"],
                reverse=True,
            )
            best_r = ranked[0]
            worst_r = ranked[-1]
            best_score = summary["rubrics"][best_r]["avg_engagement"]
            worst_score = summary["rubrics"][worst_r]["avg_engagement"]

            # Меняем распределение только при заметной разнице (>= 20%), без резких скачков
            if worst_score >= 0 and best_score >= max(worst_score * 1.2, worst_score + 2.0):
                best_max = int(self.config.rubrics[best_r].get("max_daily_limit", current_quotas[best_r]))
                worst_min = int(self.config.rubrics[worst_r].get("min_daily_limit", current_quotas[worst_r]))
                step = min(max_delta, best_max - current_quotas[best_r], current_quotas[worst_r] - worst_min)
                if step >= 1:
                    new_quotas[best_r] += step
                    new_quotas[worst_r] -= step
                    adjustment_note = f"Мягкий сдвиг квот: {best_r} +{step}, {worst_r} -{step}"
                else:
                    adjustment_note = "Квоты уже у безопасных границ — без изменений"
            else:
                adjustment_note = "Разница между рубриками статистически незначительна — квоты сохранены"

        # Страховочная проверка: сумма квот <= max_total, бизнес-идея == 1
        if "business_idea" in new_quotas and self.config.rubrics["business_idea"].get("enabled", True):
            new_quotas["business_idea"] = 1
        while sum(new_quotas.values()) > max_total:
            cand = max(adjustable_rubrics, key=lambda r: new_quotas[r])
            new_quotas[cand] -= 1

        snapshot = {
            "timestamp": utc_now_iso(),
            "summary": summary,
            "previous_quotas": current_quotas,
            "new_quotas": new_quotas,
            "note": adjustment_note,
        }
        analytics["rubric_quotas"] = new_quotas
        analytics["last_weekly_adaptation"] = utc_now_iso()
        snaps = analytics.setdefault("snapshots", [])
        snaps.append(snapshot)
        analytics["snapshots"] = snaps[-52:]
        self.store.save_analytics(analytics)
        report_md = self.build_weekly_report(snapshot)
        try:
            (self.store.state_dir / "weekly_report.md").write_text(report_md, encoding="utf-8")
        except Exception as exc:
            logger.warning("Не удалось записать weekly_report.md: %s", exc)
        snapshot["report_markdown"] = report_md
        logger.info("Еженедельная аналитика завершена: %s", adjustment_note)
        return snapshot

    @staticmethod
    def build_weekly_report(snapshot: Dict[str, Any]) -> str:
        """Формирует понятный еженедельный аналитический отчёт с рекомендациями по росту."""
        summary = snapshot.get("summary", {})
        rubrics = summary.get("rubrics", {})
        hours = summary.get("hours", {})
        follower_delta = summary.get("follower_delta")
        lines = [
            f"# Еженедельный отчёт «Мир со знаком плюс» ({snapshot.get('timestamp', '')[:10]})",
            "",
            f"- **Изменение квот:** {snapshot.get('note', '—')}",
            f"- **Новые квоты/сутки:** `{snapshot.get('new_quotas', {})}`",
            f"- **Динамика подписчиков за окно:** {follower_delta if follower_delta is not None else 'накапливаются данные'}",
            "",
            "## Эффективность рубрик",
        ]
        if rubrics:
            ranked = sorted(rubrics.items(), key=lambda kv: kv[1].get("avg_engagement", 0), reverse=True)
            for r, st in ranked:
                lines.append(
                    f"- **{r}**: постов {st.get('posts', 0)}, средняя вовлечённость **{st.get('avg_engagement', 0)}**, "
                    f"просмотры {st.get('views', 0)}, лайки {st.get('likes', 0)}, репосты {st.get('reposts', 0)}"
                )
        else:
            lines.append("- Пока недостаточно реальных публикаций за последние 7 дней.")

        lines.append("")
        lines.append("## Лучшие часы публикации (МСК)")
        if hours:
            top_hours = sorted(hours.items(), key=lambda kv: kv[1].get("avg_engagement", 0), reverse=True)[:3]
            for h, st in top_hours:
                lines.append(f"- **{h}:00 МСК** — средняя вовлечённость {st.get('avg_engagement', 0)} (постов: {st.get('posts', 0)})")
        else:
            lines.append("- Статистика по часам появится после первой недели публикаций.")

        lines.append("")
        lines.append("## Рекомендации по развитию аккаунта")
        if rubrics:
            ranked = sorted(rubrics.items(), key=lambda kv: kv[1].get("avg_engagement", 0), reverse=True)
            top_r = ranked[0][0]
            lines.append(f"- Лидер недели — рубрика **{top_r}**: сохраняйте короткий фактический хук в первой строке и 2–3 абзаца.")
            if len(ranked) > 1:
                low_r = ranked[-1][0]
                lines.append(f"- Рубрика **{low_r}** показала меньший отклик: усильте практическую пользу в 3-м абзаце.")
        else:
            lines.append("- Продолжайте стабильный выпуск по расписанию (07:00–23:00 МСК, интервал ≥ 40 мин) для набора первой недельной выборки.")
        return "\n".join(lines) + "\n"
