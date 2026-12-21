"""Контроль расходов и бесплатных лимитов (жёсткий бюджет: 0 евро)."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from mir_media.config import AppConfig
from mir_media.storage import StateStore, utc_now_iso


class QuotaExhaustedError(RuntimeError):
    """Возникает при достижении безопасного бесплатного лимита (без перехода на платный тариф)."""


class BudgetGuard:
    """Отслеживает использование Gemini API, Threads API и GitHub Actions в рамках 0 €."""

    def __init__(self, config: AppConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        self._run_llm_requests = 0

    def _today_key(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _month_key(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m")

    def _ensure_day(self, usage: Dict[str, Any], day_key: str) -> Dict[str, Any]:
        daily = usage.setdefault("daily", {})
        day = daily.setdefault(
            day_key,
            {
                "llm_requests": 0,
                "llm_input_tokens": 0,
                "llm_output_tokens": 0,
                "llm_cache_hits": 0,
                "threads_publish_calls": 0,
                "threads_read_calls": 0,
                "quota_pauses": 0,
            },
        )
        return day

    def can_call_llm(self, estimated_input_tokens: int = 800) -> tuple[bool, str]:
        guards = self.config.llm.get("free_tier_guards", {})
        max_day = int(guards.get("max_requests_per_day", 120))
        max_run = int(guards.get("max_requests_per_run", 8))
        max_tokens = int(guards.get("max_input_tokens_per_day", 250000))

        if self._run_llm_requests >= max_run:
            return False, f"Достигнут лимит запросов к LLM за один запуск ({max_run})"

        usage = self.store.load_usage()
        day = self._ensure_day(usage, self._today_key())
        if int(day.get("llm_requests", 0)) >= max_day:
            return False, f"Достигнут дневной лимит бесплатных запросов к LLM ({max_day})"
        if int(day.get("llm_input_tokens", 0)) + estimated_input_tokens > max_tokens:
            return False, f"Достигнут дневной лимит входных токенов LLM ({max_tokens})"

        return True, ""

    def record_llm_call(self, input_tokens: int, output_tokens: int) -> None:
        self._run_llm_requests += 1
        usage = self.store.load_usage()
        day = self._ensure_day(usage, self._today_key())
        day["llm_requests"] = int(day.get("llm_requests", 0)) + 1
        day["llm_input_tokens"] = int(day.get("llm_input_tokens", 0)) + max(0, int(input_tokens))
        day["llm_output_tokens"] = int(day.get("llm_output_tokens", 0)) + max(0, int(output_tokens))
        self.store.save_usage(usage)

    def record_quota_pause(self) -> None:
        usage = self.store.load_usage()
        day = self._ensure_day(usage, self._today_key())
        day["quota_pauses"] = int(day.get("quota_pauses", 0)) + 1
        self.store.save_usage(usage)

    def record_threads_call(self, is_publish: bool = False) -> None:
        usage = self.store.load_usage()
        day = self._ensure_day(usage, self._today_key())
        field = "threads_publish_calls" if is_publish else "threads_read_calls"
        day[field] = int(day.get(field, 0)) + 1
        self.store.save_usage(usage)

    def record_gh_actions_run(self, estimated_minutes: int = 1) -> Dict[str, Any]:
        """Учитывает ориентировочный расход минут GitHub Actions за текущий месяц."""
        usage = self.store.load_usage()
        month = self._month_key()
        gh_runs = usage.setdefault("gh_runs", {})
        rec = gh_runs.setdefault(month, {"runs": 0, "estimated_minutes": 0})
        rec["runs"] = int(rec.get("runs", 0)) + 1
        rec["estimated_minutes"] = int(rec.get("estimated_minutes", 0)) + max(1, int(estimated_minutes))
        self.store.save_usage(usage)

        visibility = str(self.config.cost_control.get("github_actions_repo_visibility", "public")).lower()
        warn_threshold = int(self.config.cost_control.get("github_actions_monthly_minute_warn_threshold", 1700))
        warning = (
            visibility == "private" and rec["estimated_minutes"] >= warn_threshold
        )
        return {
            "month": month,
            "runs": rec["runs"],
            "estimated_minutes": rec["estimated_minutes"],
            "repo_visibility": visibility,
            "private_limit_warning": warning,
        }

    # ---- Кэш ответов LLM (экономия запросов) ----

    @staticmethod
    def make_cache_key(namespace: str, payload: str) -> str:
        digest = hashlib.sha256(f"{namespace}:{payload}".encode("utf-8")).hexdigest()
        return digest[:32]

    def get_cached_llm(self, cache_key: str) -> Optional[str]:
        if not self.config.llm.get("free_tier_guards", {}).get("enable_response_cache", True):
            return None
        usage = self.store.load_usage()
        entry = usage.get("llm_cache", {}).get(cache_key)
        if not entry:
            return None
        day = self._ensure_day(usage, self._today_key())
        day["llm_cache_hits"] = int(day.get("llm_cache_hits", 0)) + 1
        self.store.save_usage(usage)
        return str(entry.get("value", ""))

    def set_cached_llm(self, cache_key: str, value: str) -> None:
        if not self.config.llm.get("free_tier_guards", {}).get("enable_response_cache", True):
            return
        usage = self.store.load_usage()
        cache = usage.setdefault("llm_cache", {})
        cache[cache_key] = {"value": value, "cached_at": utc_now_iso()}
        # Держим не более 1000 свежих записей в кэше
        if len(cache) > 1000:
            keys = sorted(cache.keys(), key=lambda k: cache[k].get("cached_at", ""))
            for old_k in keys[:-1000]:
                cache.pop(old_k, None)
        self.store.save_usage(usage)

    def daily_summary(self) -> Dict[str, Any]:
        usage = self.store.load_usage()
        today = self._today_key()
        day = self._ensure_day(usage, today)
        guards = self.config.llm.get("free_tier_guards", {})
        return {
            "date": today,
            "llm_requests": day["llm_requests"],
            "llm_requests_limit": int(guards.get("max_requests_per_day", 120)),
            "llm_input_tokens": day["llm_input_tokens"],
            "llm_output_tokens": day["llm_output_tokens"],
            "llm_cache_hits": day["llm_cache_hits"],
            "threads_publish_calls": day["threads_publish_calls"],
            "threads_read_calls": day["threads_read_calls"],
            "estimated_cost_eur": 0.0,
        }
