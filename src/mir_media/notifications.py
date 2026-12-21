"""Уведомления владельца: ТОЛЬКО критические ошибки, скорое истечение токена и первый подтверждённый доход."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests

from mir_media.config import AppConfig
from mir_media.filtering.quality import parse_iso_utc
from mir_media.security import scrub_secrets
from mir_media.storage import StateStore, utc_now_iso

logger = logging.getLogger("mir_media.notifications")


class AlertNotifier:
    """Отправляет бесплатные уведомления (Telegram, GitHub Issue, Webhook) без спама."""

    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.config = config
        self.store = store
        self.session = session or requests.Session()

    def _is_on_cooldown(self, alert_key: str) -> bool:
        cooldown_h = int(self.config.notifications.get("dedup_cooldown_hours", 6))
        meta = self.store.load_meta()
        last_iso = meta.get("alerts_sent", {}).get(alert_key)
        if not last_iso:
            return False
        last_dt = parse_iso_utc(last_iso)
        if last_dt is None:
            return False
        return (datetime.now(timezone.utc) - last_dt) < timedelta(hours=cooldown_h)

    def _mark_sent(self, alert_key: str) -> None:
        meta = self.store.load_meta()
        sent = dict(meta.get("alerts_sent", {}))
        sent[alert_key] = utc_now_iso()
        self.store.update_meta({"alerts_sent": sent})

    def send_critical(self, alert_key: str, title: str, body: str) -> Dict[str, Any]:
        """Отправляет критическое уведомление (с защитой от дублирования по alert_key)."""
        return self._dispatch(alert_key=alert_key, title=title, body=body, category="critical")

    def send_first_revenue_alert(self, amount: float, currency: str, source: str) -> Dict[str, Any]:
        """Отправляет разовое уведомление о первом подтверждённом доходе после подключения монетизации."""
        meta = self.store.load_meta()
        if meta.get("first_revenue_notified"):
            return {"sent": False, "reason": "already_notified"}
        title = f"[{self.config.project_name}] Зафиксирован первый подтверждённый доход!"
        body = (
            f"Проект «{self.config.project_name}» получил первый подтверждённый доход.\n"
            f"Сумма: {amount:.2f} {currency}\n"
            f"Источник: {source}\n"
            f"Время фиксации (UTC): {utc_now_iso()}"
        )
        res = self._dispatch(alert_key="first_confirmed_revenue", title=title, body=body, category="revenue")
        self.store.update_meta({"first_revenue_notified": True})
        return res

    def _dispatch(self, alert_key: str, title: str, body: str, category: str) -> Dict[str, Any]:
        if category == "critical" and self._is_on_cooldown(alert_key):
            return {"sent": False, "reason": "cooldown", "channels": []}

        safe_title = scrub_secrets(title)
        safe_body = scrub_secrets(body)
        channels_used: List[str] = []

        # 1. Telegram Bot API (бесплатно)
        tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        tg_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if tg_token and tg_chat:
            try:
                r = self.session.post(
                    f"https://api.telegram.org/bot{tg_token}/sendMessage",
                    json={"chat_id": tg_chat, "text": f"{safe_title}\n\n{safe_body}"},
                    timeout=12,
                )
                if 200 <= r.status_code < 300:
                    channels_used.append("telegram")
            except requests.RequestException as exc:
                logger.warning("Ошибка отправки Telegram-уведомления: %s", scrub_secrets(str(exc)))

        # 2. Webhook (Discord / Slack / custom, бесплатно)
        webhook_url = os.getenv("ALERT_WEBHOOK_URL", "").strip()
        if webhook_url:
            try:
                r = self.session.post(
                    webhook_url,
                    json={"content": f"**{safe_title}**\n{safe_body}", "title": safe_title, "text": safe_body},
                    timeout=12,
                )
                if 200 <= r.status_code < 300:
                    channels_used.append("webhook")
            except requests.RequestException as exc:
                logger.warning("Ошибка отправки Webhook-уведомления: %s", scrub_secrets(str(exc)))

        # 3. GitHub Issue (встроенный бесплатный канал в GitHub Actions)
        gh_token = os.getenv("GITHUB_TOKEN", "").strip()
        gh_repo = os.getenv("GITHUB_REPOSITORY", "").strip()
        if (
            self.config.notifications.get("create_github_issue_on_critical", True)
            and gh_token
            and gh_repo
        ):
            try:
                r = self.session.post(
                    f"https://api.github.com/repos/{gh_repo}/issues",
                    headers={
                        "Accept": "application/vnd.github+json",
                        "Authorization": f"Bearer {gh_token}",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    json={"title": safe_title[:120], "body": safe_body, "labels": ["alert", category]},
                    timeout=12,
                )
                if 200 <= r.status_code < 300:
                    channels_used.append("github_issue")
            except requests.RequestException as exc:
                logger.warning("Ошибка создания GitHub Issue: %s", scrub_secrets(str(exc)))

        if channels_used:
            self._mark_sent(alert_key)
        logger.warning("АЛЕРТ [%s] %s (каналы: %s)", category, safe_title, channels_used or ["log_only"])
        return {"sent": bool(channels_used), "channels": channels_used, "title": safe_title}
