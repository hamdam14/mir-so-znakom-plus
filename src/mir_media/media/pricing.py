"""Проверка бесплатных тарифов ИИ-инструментов по официальной странице продукта (0 €).

Агрегаторы (There's An AI For That, Product Hunt и т.п.) только подсказывают кандидатов.
Факт бесплатности и лимиты подтверждаются на официальном сайте продукта.
Trial / «бесплатно на N дней» не считается постоянным бесплатным тарифом.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional, Tuple
from urllib.parse import urlparse

import requests

from mir_media.security import is_safe_http_url

logger = logging.getLogger("mir_media.media.pricing")

_TRIAL_RE = re.compile(
    r"(?i)(free\s+trial|trial\s+period|\d+\s*[- ]?\s*day\s+trial|бесплатн\w*\s+пробн|"
    r"пробн\w*\s+период|try\s+free\s+for)"
)
_FREE_PLAN_RE = re.compile(
    r"(?i)(free\s+plan|free\s+tier|forever\s+free|бесплатн\w*\s+(?:тариф|план|версия)|"
    r"open[\s-]?source|no\s+credit\s+card|\$0\b|0\s*€|gratis)"
)
_PAID_ONLY_RE = re.compile(
    r"(?i)(starts?\s+at\s+\$|from\s+\$\d|pricing\s+from|только\s+платн|paid\s+only|"
    r"no\s+free\s+(?:plan|tier)|enterprise\s+only)"
)
_AGGREGATOR_HOSTS = (
    "theresanaiforthat.com",
    "futurepedia.io",
    "toolify.ai",
    "producthunt.com",
    "alternativeto.net",
    "saasworthy.com",
)


@dataclass
class PricingVerdict:
    allowed: bool
    free_claim: str  # none | free_tier | trial_only | paid_only | unknown
    evidence: str
    official_url: str
    reason: str


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def is_aggregator_url(url: str) -> bool:
    host = _host(url)
    return any(host == d or host.endswith("." + d) for d in _AGGREGATOR_HOSTS)


def extract_official_candidate(page_html: str, page_url: str) -> Optional[str]:
    """Ищет ссылку на официальный сайт продукта со страницы агрегатора."""
    if not page_html:
        return None
    patterns = [
        re.compile(r'(?i)href=["\'](https?://[^"\']+)["\'][^>]*>\s*(?:Visit|Website|Official|Сайт)', re.I),
        re.compile(r'(?i)"(?:website|official_url|product_url)"\s*:\s*"(https?://[^"]+)"'),
        re.compile(r'(?i)rel=["\']noopener["\'][^>]+href=["\'](https?://[^"\']+)["\']'),
    ]
    for pat in patterns:
        for match in pat.finditer(page_html):
            cand = match.group(1).strip()
            if is_safe_http_url(cand) and not is_aggregator_url(cand):
                return cand
    return None


def classify_pricing_html(html: str) -> Tuple[str, str]:
    """Возвращает (free_claim, evidence_snippet)."""
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    if _TRIAL_RE.search(text) and not _FREE_PLAN_RE.search(text):
        m = _TRIAL_RE.search(text)
        return "trial_only", (m.group(0) if m else "trial")[:120]
    if _FREE_PLAN_RE.search(text):
        m = _FREE_PLAN_RE.search(text)
        return "free_tier", (m.group(0) if m else "free")[:120]
    if _PAID_ONLY_RE.search(text):
        m = _PAID_ONLY_RE.search(text)
        return "paid_only", (m.group(0) if m else "paid")[:120]
    return "unknown", ""


def verify_tool_pricing(
    source_url: str,
    session: Optional[requests.Session] = None,
    timeout: int = 12,
) -> PricingVerdict:
    """Проверяет официальный сайт. Агрегатор без официальной ссылки — reject."""
    if not is_safe_http_url(source_url):
        return PricingVerdict(False, "none", "", "", "unsafe_url")

    sess = session or requests.Session()
    headers = {"User-Agent": "MirSoZnakomPlusBot/2.0 (+https://github.com/hamdam14/mir-so-znakom-plus)"}
    official = source_url
    try:
        resp = sess.get(source_url, headers=headers, timeout=timeout, allow_redirects=True)
        if resp.status_code != 200:
            return PricingVerdict(False, "unknown", "", source_url, f"http_{resp.status_code}")
        html = resp.text[:150000]
        if is_aggregator_url(resp.url or source_url):
            found = extract_official_candidate(html, resp.url or source_url)
            if not found:
                return PricingVerdict(
                    False, "unknown", "", source_url, "aggregator_without_official_site"
                )
            official = found
            resp2 = sess.get(official, headers=headers, timeout=timeout, allow_redirects=True)
            if resp2.status_code != 200:
                return PricingVerdict(False, "unknown", "", official, f"official_http_{resp2.status_code}")
            html = resp2.text[:150000]
            official = resp2.url or official

        claim, evidence = classify_pricing_html(html)
        if claim == "trial_only":
            return PricingVerdict(False, claim, evidence, official, "trial_is_not_free_tier")
        if claim == "paid_only":
            return PricingVerdict(False, claim, evidence, official, "paid_only_product")
        if claim == "free_tier":
            return PricingVerdict(True, claim, evidence, official, "official_free_tier_confirmed")
        # unknown — можно публиковать только без утверждения «бесплатно»
        return PricingVerdict(True, claim, evidence, official, "pricing_unknown_avoid_free_claims")
    except Exception as exc:
        logger.debug("pricing check failed for %s: %s", source_url, exc)
        return PricingVerdict(False, "unknown", "", source_url, f"pricing_error:{type(exc).__name__}")
