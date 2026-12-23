"""Планировщик публикаций: часовой пояс Europe/Moscow, 07:00-23:00, >=40 мин, без залпов после сбоя."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from mir_media.config import AppConfig
from mir_media.filtering.quality import parse_iso_utc
from mir_media.models import PublishedPostRecord, QueuedPost
from mir_media.storage import StateStore

logger = logging.getLogger("mir_media.scheduler")


@dataclass
class ScheduleDecision:
    can_publish: bool
    reason: str
    selected_post: Optional[QueuedPost] = None
    published_today_total: int = 0
    published_today_by_rubric: Optional[Dict[str, int]] = None
    effective_quotas: Optional[Dict[str, int]] = None


def _parse_hhmm(value: str) -> dt_time:
    parts = value.strip().split(":")
    return dt_time(int(parts[0]), int(parts[1]))


class PublicationScheduler:
    """Управляет расписанием, дневными квотами, интервалами и приоритетами очереди."""

    def __init__(self, config: AppConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        self.tz = ZoneInfo(config.timezone_name)

    def get_effective_quotas(self) -> Dict[str, int]:
        """Возвращает действующие суточные лимиты рубрик (с учётом недельной адаптации)."""
        quotas: Dict[str, int] = {}
        analytics = self.store.load_analytics()
        adapted = analytics.get("rubric_quotas", {}) or {}
        max_total = int(self.config.schedule.get("max_posts_per_day", 20))

        for rubric, rcfg in self.config.rubrics.items():
            if not rcfg.get("enabled", True):
                quotas[rubric] = 0
                continue
            default_lim = int(rcfg.get("daily_limit", 0))
            if rcfg.get("fixed_daily_quota", False):
                quotas[rubric] = default_lim
                continue
            min_lim = int(rcfg.get("min_daily_limit", default_lim))
            max_lim = int(rcfg.get("max_daily_limit", default_lim))
            val = int(adapted.get(rubric, default_lim))
            quotas[rubric] = max(min_lim, min(max_lim, val))

        # Гарантируем, что сумма квот никогда не превышает общий суточный лимит
        while sum(quotas.values()) > max_total:
            adjustable = [
                r for r, q in quotas.items()
                if not self.config.rubrics[r].get("fixed_daily_quota", False)
                and q > int(self.config.rubrics[r].get("min_daily_limit", 1))
            ]
            if not adjustable:
                break
            highest = max(adjustable, key=lambda r: quotas[r])
            quotas[highest] -= 1

        return quotas

    def is_within_active_window(self, now_local: datetime) -> bool:
        start_t = _parse_hhmm(str(self.config.schedule.get("active_window_start", "07:00")))
        end_t = _parse_hhmm(str(self.config.schedule.get("active_window_end", "23:00")))
        cur_t = now_local.time()
        if start_t <= end_t:
            return start_t <= cur_t <= end_t
        return cur_t >= start_t or cur_t <= end_t

    def _today_publications(
        self,
        published: List[PublishedPostRecord],
        now_local: datetime,
        include_dry_run: bool,
    ) -> List[PublishedPostRecord]:
        today_date = now_local.date()
        result: List[PublishedPostRecord] = []
        for rec in published:
            if not include_dry_run and rec.dry_run:
                continue
            dt_utc = parse_iso_utc(rec.published_at)
            if dt_utc is None:
                continue
            if dt_utc.astimezone(self.tz).date() == today_date:
                result.append(rec)
        return result

    def expire_stale_queue_items(self, now_utc: datetime) -> int:
        """Помечает просроченные элементы очереди как expired (защита от залпа старых новостей)."""
        max_age_h = int(self.config.schedule.get("max_queue_item_age_hours", 36))
        cutoff = now_utc - timedelta(hours=max_age_h)
        queue = self.store.load_queue()
        expired_count = 0
        changed = False
        for post in queue:
            if post.status != "queued":
                continue
            dt = parse_iso_utc(post.created_at)
            if dt is not None and dt < cutoff:
                post.status = "expired"
                post.last_error = f"Истёк срок актуальности в очереди (> {max_age_h} ч)"
                expired_count += 1
                changed = True
        if changed:
            self.store.save_queue(queue)
        return expired_count

    def expire_auth_blocked_queue_items(self, now_utc: Optional[datetime] = None) -> int:
        """Снимает зависшие посты после Threads auth block, чтобы очередь не блокировала новую генерацию.

        Не публикует ничего: только помечает queued→expired, если last_error указывает на блокировку API
        и пост старше короткого окна (по умолчанию 6 ч). Свежие посты сохраняются на случай быстрого восстановления токена.
        """
        ref = now_utc or datetime.now(timezone.utc)
        grace_h = int(self.config.schedule.get("auth_block_queue_grace_hours", 6))
        cutoff = ref - timedelta(hours=grace_h)
        markers = ("API access blocked", "threads_auth", "Invalid OAuth", "code=190", "code=200")
        queue = self.store.load_queue()
        expired_count = 0
        changed = False
        for post in queue:
            if post.status != "queued":
                continue
            err = post.last_error or ""
            if not any(m.lower() in err.lower() for m in markers):
                continue
            dt = parse_iso_utc(post.created_at)
            if dt is not None and dt > cutoff:
                continue
            post.status = "expired"
            post.last_error = f"Снят из очереди после блокировки Threads API (> {grace_h} ч)"
            expired_count += 1
            changed = True
        if changed:
            self.store.save_queue(queue)
        return expired_count

    def needs_business_idea_today(self, now_utc: Optional[datetime] = None) -> bool:
        """Проверяет, нужно ли сгенерировать сегодняшнюю «Бизнес-идею дня»."""
        if not self.config.rubrics.get("business_idea", {}).get("enabled", True):
            return False
        ref_utc = now_utc or datetime.now(timezone.utc)
        now_local = ref_utc.astimezone(self.tz)
        published_today = self._today_publications(
            self.store.load_published(dry_run=self.config.dry_run),
            now_local,
            include_dry_run=self.config.dry_run,
        )
        if any(p.rubric == "business_idea" for p in published_today):
            return False
        for q in self.store.load_queue():
            if q.rubric == "business_idea" and q.status in ("queued", "container_created"):
                dt = parse_iso_utc(q.created_at)
                if dt and dt.astimezone(self.tz).date() == now_local.date():
                    return False
        return True

    def _compute_required_spacing_minutes(
        self,
        now_local: datetime,
        remaining_quota: int,
    ) -> float:
        """Рассчитывает равномерный интервал до следующей публикации (не меньше min_interval_minutes)."""
        min_interval = float(self.config.schedule.get("min_interval_minutes", 40))
        if not self.config.schedule.get("even_distribution", True) or remaining_quota <= 1:
            return min_interval

        end_t = _parse_hhmm(str(self.config.schedule.get("active_window_end", "23:00")))
        end_dt = now_local.replace(hour=end_t.hour, minute=end_t.minute, second=0, microsecond=0)
        remaining_minutes = max(0.0, (end_dt - now_local).total_seconds() / 60.0)
        # Равномерное распределение с учётом 15-минутного cron и возможного джиттера GitHub Actions:
        # при 20 постах за 960 мин (48 мин/пост) даёт 40 мин, позволяя уверенно публиковать до 20 постов/сутки.
        even_step = remaining_minutes / max(1, remaining_quota)
        return max(min_interval, min(even_step * 0.78, 60.0))

    def select_next_post(self, now_utc: Optional[datetime] = None) -> ScheduleDecision:
        """Принимает решение, можно ли публиковать сейчас и какой именно пост выбрать.

        Гарантии:
        - Уважает emergency_stop.
        - Работает строго в окне active_window_start..active_window_end (Europe/Moscow).
        - Не превышает max_posts_per_day (<=20) и квоту каждой рубрики.
        - Соблюдает минимальный интервал (>=40 мин) и равномерность.
        - Возвращает максимум ОДИН пост за вызов (запрет массовой публикации очереди после сбоя).
        - Не возвращает уже опубликованные посты (idempotency_key).
        """
        ref_utc = now_utc or datetime.now(timezone.utc)
        now_local = ref_utc.astimezone(self.tz)

        if self.config.emergency_stop:
            return ScheduleDecision(can_publish=False, reason="emergency_stop_active")

        if not self.is_within_active_window(now_local):
            return ScheduleDecision(
                can_publish=False,
                reason=f"outside_active_window({now_local.strftime('%H:%M')} {self.config.timezone_name})",
            )

        self.expire_stale_queue_items(ref_utc)

        published_all = self.store.load_published(dry_run=self.config.dry_run)
        published_today = self._today_publications(
            published_all,
            now_local,
            include_dry_run=self.config.dry_run,
        )
        effective_quotas = self.get_effective_quotas()
        max_daily = int(self.config.schedule.get("max_posts_per_day", 20))

        by_rubric: Dict[str, int] = {r: 0 for r in self.config.rubrics}
        sponsored_today = 0
        for rec in published_today:
            by_rubric[rec.rubric] = by_rubric.get(rec.rubric, 0) + 1
            if rec.is_sponsored:
                sponsored_today += 1

        total_today = len(published_today)
        if total_today >= max_daily:
            return ScheduleDecision(
                can_publish=False,
                reason=f"daily_limit_reached({total_today}/{max_daily})",
                published_today_total=total_today,
                published_today_by_rubric=by_rubric,
                effective_quotas=effective_quotas,
            )

        # Проверяем интервал от последней реальной (или dry_run в режиме DRY_RUN) публикации
        last_pub_dt: Optional[datetime] = None
        for rec in reversed(published_all):
            if not self.config.dry_run and rec.dry_run:
                continue
            dt = parse_iso_utc(rec.published_at)
            if dt is not None:
                last_pub_dt = dt
                break

        remaining_quota = max_daily - total_today
        required_spacing = self._compute_required_spacing_minutes(now_local, remaining_quota)
        if last_pub_dt is not None:
            elapsed_min = (ref_utc - last_pub_dt).total_seconds() / 60.0
            if elapsed_min < required_spacing:
                return ScheduleDecision(
                    can_publish=False,
                    reason=f"interval_cooldown({elapsed_min:.1f}m<{required_spacing:.1f}m)",
                    published_today_total=total_today,
                    published_today_by_rubric=by_rubric,
                    effective_quotas=effective_quotas,
                )

        # Собираем допустимых кандидатов из очереди
        max_sponsored = int(self.config.monetization.get("max_sponsored_posts_per_day", 1))
        queue = self.store.load_queue()
        eligible: List[QueuedPost] = []
        for post in queue:
            if post.status not in ("queued", "container_created"):
                continue
            if self.store.is_idempotency_key_published(post.idempotency_key, dry_run=self.config.dry_run):
                continue
            rubric_limit = effective_quotas.get(post.rubric, 0)
            if by_rubric.get(post.rubric, 0) >= rubric_limit:
                continue
            if post.is_sponsored and sponsored_today >= max_sponsored:
                continue
            eligible.append(post)

        if not eligible:
            return ScheduleDecision(
                can_publish=False,
                reason="queue_empty_for_available_quotas",
                published_today_total=total_today,
                published_today_by_rubric=by_rubric,
                effective_quotas=effective_quotas,
            )

        # Приоритет для «Бизнес-идеи дня» в её целевом окне (11:00–15:00 МСК) или если она ещё не вышла после 15:00
        biz_start = _parse_hhmm(str(self.config.schedule.get("business_idea_window_start", "11:00")))
        if now_local.time() >= biz_start:
            biz_posts = [p for p in eligible if p.rubric == "business_idea"]
            if biz_posts:
                return ScheduleDecision(
                    can_publish=True,
                    reason="business_idea_scheduled",
                    selected_post=biz_posts[0],
                    published_today_total=total_today,
                    published_today_by_rubric=by_rubric,
                    effective_quotas=effective_quotas,
                )

        # Если есть недозавершённый контейнер после сетевого сбоя — доводим его до конца в первую очередь
        in_flight = [p for p in eligible if p.status == "container_created"]
        if in_flight:
            return ScheduleDecision(
                can_publish=True,
                reason="resume_in_flight_container",
                selected_post=in_flight[0],
                published_today_total=total_today,
                published_today_by_rubric=by_rubric,
                effective_quotas=effective_quotas,
            )

        # Не публикуем бизнес-идею раньше её целевого окна, если есть новости других рубрик
        non_biz = [p for p in eligible if p.rubric != "business_idea"]
        pool = non_biz if (now_local.time() < biz_start and non_biz) else eligible

        # Ранжируем по важности новости + балансируем заполнение рубрик, чтобы лента была разнообразной
        def priority_key(post: QueuedPost) -> Tuple[float, float]:
            quota = max(1, effective_quotas.get(post.rubric, 1))
            fill_ratio = by_rubric.get(post.rubric, 0) / quota
            balance_bonus = (1.0 - fill_ratio) * 18.0
            importance = post.quality_score * 0.6 + post.significance_score * 0.4
            return (round(importance + balance_bonus, 2), post.significance_score)

        pool.sort(key=priority_key, reverse=True)
        chosen = pool[0]
        return ScheduleDecision(
            can_publish=True,
            reason="selected_top_priority",
            selected_post=chosen,
            published_today_total=total_today,
            published_today_by_rubric=by_rubric,
            effective_quotas=effective_quotas,
        )
