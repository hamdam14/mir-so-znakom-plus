"""Самодиагностика системы: источники, токены, API, очередь, дневные лимиты и бюджет 0 €."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from mir_media.budget import BudgetGuard
from mir_media.config import AppConfig
from mir_media.filtering.quality import parse_iso_utc
from mir_media.llm.gemini_client import GeminiClient
from mir_media.notifications import AlertNotifier
from mir_media.scheduler import PublicationScheduler
from mir_media.storage import StateStore, utc_now_iso
from mir_media.threads_api import ThreadsClient

logger = logging.getLogger("mir_media.diagnostics")


class SelfDiagnostics:
    """Проверяет здоровье всех узлов и сигнализирует владельцу ТОЛЬКО при критических проблемах."""

    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        budget: BudgetGuard,
        gemini: Optional[GeminiClient] = None,
        threads: Optional[ThreadsClient] = None,
        notifier: Optional[AlertNotifier] = None,
    ) -> None:
        self.config = config
        self.store = store
        self.budget = budget
        self.gemini = gemini
        self.threads = threads
        self.notifier = notifier

    def run_checks(self, live_api_probe: bool = True) -> Dict[str, Any]:
        issues_critical: List[str] = []
        issues_warning: List[str] = []
        report: Dict[str, Any] = {
            "checked_at": utc_now_iso(),
            "project": self.config.project_name,
            "dry_run": self.config.dry_run,
            "emergency_stop": self.config.emergency_stop,
            "checks": {},
        }

        # 1. Здоровье источников
        enabled_sources = self.config.enabled_sources()
        health_map = self.store.load_sources_health().get("sources", {})
        failing_sources = [
            sid for sid, st in health_map.items()
            if int(st.get("consecutive_failures", 0)) >= 3
        ]
        report["checks"]["sources"] = {
            "enabled_count": len(enabled_sources),
            "failing_consecutive_3plus": failing_sources,
        }
        if len(enabled_sources) > 0 and len(failing_sources) >= max(5, len(enabled_sources) // 2):
            issues_critical.append(
                f"Большинство источников недоступно ({len(failing_sources)}/{len(enabled_sources)})"
            )
        elif failing_sources:
            issues_warning.append(f"Недоступны источники (>=3 ошибок подряд): {', '.join(failing_sources[:8])}")

        # 2. Состояние очереди и дневных лимитов
        queue = self.store.load_queue()
        queued = [p for p in queue if p.status == "queued"]
        in_flight = [p for p in queue if p.status == "container_created"]
        failed = [p for p in queue if p.status == "failed"]
        scheduler = PublicationScheduler(self.config, self.store)
        quotas = scheduler.get_effective_quotas()
        report["checks"]["queue"] = {
            "queued_count": len(queued),
            "in_flight_containers": len(in_flight),
            "failed_count": len(failed),
            "effective_quotas": quotas,
        }
        if len(failed) >= 5:
            issues_warning.append(f"В очереди накопилось {len(failed)} постов со статусом failed")

        # 3. Контроль расходов и бесплатных лимитов
        daily_usage = self.budget.daily_summary()
        report["checks"]["budget"] = daily_usage
        if daily_usage["llm_requests"] >= daily_usage["llm_requests_limit"]:
            issues_warning.append("Исчерпан дневной бесплатный лимит запросов к Gemini API (генерация на паузе)")

        # 4. Проверка токена Threads и его срока действия
        meta = self.store.load_meta()
        token_info: Dict[str, Any] = {
            "configured": bool(self.threads and self.threads.is_configured),
            "token_expires_at": meta.get("token_expires_at"),
        }
        warn_days = int(self.config.threads.get("token_refresh_warning_days", 14))
        if meta.get("token_expires_at"):
            exp_dt = parse_iso_utc(meta["token_expires_at"])
            if exp_dt is not None:
                days_left = (exp_dt - datetime.now(timezone.utc)).total_seconds() / 86400.0
                token_info["days_until_expiry"] = round(days_left, 1)
                if days_left <= 0:
                    issues_critical.append("Срок действия токена Threads ИСТЁК — требуется переавторизация")
                elif days_left <= warn_days:
                    issues_critical.append(
                        f"Токен Threads истекает через {days_left:.1f} дн. — запустите refresh-token"
                    )

        if live_api_probe and self.threads and self.threads.is_configured:
            try:
                profile = self.threads.verify_token_and_profile()
                limit = self.threads.get_publishing_limit()
                token_info["live_ok"] = True
                token_info["username"] = profile.get("username")
                token_info["quota_usage_24h"] = limit.get("quota_usage")
                token_info["quota_total_24h"] = limit.get("quota_total")
            except Exception as exc:
                token_info["live_ok"] = False
                token_info["error"] = str(exc)
                if not self.config.dry_run:
                    issues_critical.append(f"Ошибка проверки Threads API: {exc}")
                else:
                    issues_warning.append(f"Threads API недоступен (режим DRY_RUN): {exc}")
        elif not self.config.dry_run:
            issues_critical.append("В рабочем режиме (DRY_RUN=false) не заданы THREADS_USER_ID / THREADS_ACCESS_TOKEN")
        report["checks"]["threads"] = token_info

        # 4b. Проверка срока действия GH_SECRETS_PAT (предупреждение за 30 дней)
        gh_pat = os.getenv("GH_SECRETS_PAT", "").strip()
        gh_repo = os.getenv("GITHUB_REPOSITORY", "").strip()
        gh_pat_info: Dict[str, Any] = {
            "configured": bool(gh_pat),
            "expires_at": meta.get("gh_pat_expires_at"),
        }
        if live_api_probe and gh_pat and gh_repo:
            try:
                import requests as _req

                resp = _req.get(
                    f"https://api.github.com/repos/{gh_repo}/actions/secrets/public-key",
                    headers={
                        "Authorization": f"Bearer {gh_pat}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    timeout=15,
                )
                gh_pat_info["live_status"] = resp.status_code
                exp_hdr = resp.headers.get("github-authentication-token-expiration")
                if exp_hdr:
                    # Формат GitHub: "2027-12-20 21:00:00 UTC"
                    exp_clean = exp_hdr.replace(" UTC", "+00:00").replace(" ", "T")
                    gh_pat_info["expires_at"] = exp_clean
                    self.store.update_meta({"gh_pat_expires_at": exp_clean})
                if resp.status_code != 200:
                    issues_critical.append(
                        f"GH_SECRETS_PAT не имеет доступа к секретам репозитория (HTTP {resp.status_code})"
                    )
            except Exception as exc:
                gh_pat_info["error"] = str(exc)

        if gh_pat_info.get("expires_at"):
            pat_exp_dt = parse_iso_utc(str(gh_pat_info["expires_at"]))
            if pat_exp_dt is not None:
                pat_days_left = (pat_exp_dt - datetime.now(timezone.utc)).total_seconds() / 86400.0
                gh_pat_info["days_until_expiry"] = round(pat_days_left, 1)
                if pat_days_left <= 0:
                    issues_critical.append("Срок действия GH_SECRETS_PAT ИСТЁК — автопродление токена Threads остановлено")
                elif pat_days_left <= 30:
                    issues_critical.append(
                        f"GH_SECRETS_PAT истекает через {pat_days_left:.1f} дн. — обновите Fine-Grained PAT"
                    )
        report["checks"]["gh_secrets_pat"] = gh_pat_info

        # 5. Проверка Gemini API
        gemini_info: Dict[str, Any] = {
            "configured": bool(self.gemini and self.gemini.is_configured),
            "primary_model": self.config.llm.get("primary_model"),
        }
        if live_api_probe and self.gemini and self.gemini.is_configured:
            ok, msg = self.gemini.check_health()
            gemini_info["live_ok"] = ok
            gemini_info["message"] = msg
            if not ok and not self.config.dry_run:
                issues_critical.append(f"Gemini API недоступен: {msg}")
        elif not self.config.dry_run:
            issues_critical.append("В рабочем режиме (DRY_RUN=false) не задан GEMINI_API_KEY")
        report["checks"]["gemini"] = gemini_info

        report["critical_issues"] = issues_critical
        report["warnings"] = issues_warning
        report["overall_status"] = (
            "critical" if issues_critical else ("warning" if issues_warning else "healthy")
        )

        # Уведомляем владельца ТОЛЬКО при критических проблемах
        if issues_critical and self.notifier is not None:
            self.notifier.send_critical(
                alert_key="healthcheck_critical",
                title=f"[{self.config.project_name}] Критические проблемы самодиагностики",
                body="\n".join(f"- {m}" for m in issues_critical),
            )

        return report
