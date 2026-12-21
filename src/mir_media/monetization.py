"""Модуль монетизации (выключен по умолчанию; только одобренные владельцем партнёры и маркировка)."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from mir_media.config import AppConfig
from mir_media.models import QueuedPost
from mir_media.notifications import AlertNotifier
from mir_media.security import is_safe_http_url, threads_char_count, truncate_to_threads_limit
from mir_media.storage import StateStore, utc_now_iso

logger = logging.getLogger("mir_media.monetization")


class MonetizationManager:
    """Управляет одобренными партнёрскими программами, рекламными постами и учётом доходов.

    Правила:
    - Никогда не вставляет случайные или выдуманные партнёрские ссылки.
    - Использует исключительно программы из config.yaml -> monetization.approved_partners.
    - Всегда добавляет обязательную маркировку («Реклама» / «Партнёрская ссылка»).
    - Уведомляет владельца при первом подтверждённом доходе.
    """

    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        notifier: Optional[AlertNotifier] = None,
    ) -> None:
        self.config = config
        self.store = store
        self.notifier = notifier

    @property
    def enabled(self) -> bool:
        return bool(self.config.monetization.get("enabled", False))

    def get_approved_partners(self) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        partners = self.config.monetization.get("approved_partners", []) or []
        valid: List[Dict[str, Any]] = []
        for p in partners:
            if not isinstance(p, dict) or not p.get("approved_by_owner", False):
                continue
            url = str(p.get("url") or "").strip()
            if not is_safe_http_url(url):
                continue
            valid.append(p)
        return valid

    def build_sponsored_post(
        self,
        campaign_id: str,
        rubric: str,
        text: str,
        partner_id: str,
        url: Optional[str] = None,
        disclosure_type: str = "sponsored",
    ) -> Optional[QueuedPost]:
        """Формирует рекламный/партнёрский пост с обязательной маркировкой только для одобренного партнёра."""
        if not self.enabled:
            return None

        approved = {str(p.get("id")): p for p in self.get_approved_partners()}
        if partner_id not in approved:
            logger.warning("Отклонён неодобренный partner_id=%s", partner_id)
            return None

        partner = approved[partner_id]
        target_url = url or str(partner.get("url"))
        if not is_safe_http_url(target_url):
            return None

        label = (
            str(self.config.monetization.get("affiliate_disclosure", "Партнёрская ссылка"))
            if disclosure_type == "affiliate"
            else str(self.config.monetization.get("sponsored_disclosure", "Реклама"))
        )
        # Добавляем явную маркировку, если её ещё нет в тексте
        body = text.strip()
        if label.lower() not in body.lower():
            body = f"{body}\n\n{label}"
        max_len = min(500, int(self.config.style.get("max_post_length", 490)))
        if threads_char_count(body) > max_len:
            # Ужимаем основную часть, гарантированно сохраняя маркировку
            reserve = threads_char_count(f"\n\n{label}")
            short_main = truncate_to_threads_limit(text.strip(), max_chars=max(100, max_len - reserve))
            body = f"{short_main}\n\n{label}"

        idem_key = hashlib.sha256(f"campaign:{campaign_id}".encode("utf-8")).hexdigest()[:24]
        post_id = hashlib.sha256(f"{idem_key}:{utc_now_iso()}".encode("utf-8")).hexdigest()[:16]
        return QueuedPost(
            id=post_id,
            idempotency_key=idem_key,
            rubric=rubric,
            text=body,
            source_url=target_url,
            source_name=str(partner.get("name") or partner_id),
            source_item_id=None,
            title=f"Партнёрская интеграция {campaign_id}",
            quality_score=85.0,
            significance_score=80.0,
            interest_score=80.0,
            format_name="sponsored_disclosure",
            created_at=utc_now_iso(),
            content_hash=hashlib.sha256(body.encode("utf-8")).hexdigest()[:32],
            is_sponsored=True,
            disclosure_label=label,
            partner_id=partner_id,
        )

    def record_confirmed_revenue(
        self,
        amount: float,
        currency: str,
        source: str,
        reference_id: str,
    ) -> Dict[str, Any]:
        """Фиксирует подтверждённый доход (без хранения чувствительных сумм/инвойсов в публичном state)."""
        if amount <= 0:
            raise ValueError("Сумма подтверждённого дохода должна быть > 0")
        meta = self.store.load_meta()
        ref_hash = hashlib.sha256(reference_id.encode("utf-8")).hexdigest()[:24]
        refs: List[str] = list(meta.get("monetization_revenue_refs", []))
        if ref_hash in refs:
            return {"recorded": False, "reason": "duplicate_reference_id"}

        is_first = int(meta.get("monetization_revenue_count", 0)) == 0 and len(refs) == 0
        refs.append(ref_hash)
        self.store.update_meta(
            {
                "monetization_revenue_count": int(meta.get("monetization_revenue_count", 0)) + 1,
                "monetization_revenue_refs": refs[-500:],
            }
        )

        entry = {
            "reference_hash": ref_hash,
            "amount": round(float(amount), 2),
            "currency": currency.upper(),
            "source": source,
            "confirmed_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        }

        alert_result = None
        if (
            is_first
            and self.config.monetization.get("notify_on_first_confirmed_revenue", True)
            and self.notifier is not None
        ):
            alert_result = self.notifier.send_first_revenue_alert(
                amount=entry["amount"],
                currency=entry["currency"],
                source=source,
            )

        return {"recorded": True, "is_first": is_first, "entry": entry, "alert": alert_result}
