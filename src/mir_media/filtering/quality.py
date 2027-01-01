"""Фильтрация качества: свежесть, кликбейт, спам, слухи, негатив, доступность и научная осторожность."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

import requests

from mir_media.models import NewsItem
from mir_media.security import is_safe_http_url, is_x_url

logger = logging.getLogger("mir_media.filtering.quality")


CLICKBAIT_PATTERNS = [
    re.compile(r"(?i)\byou\s+won['’]?t\s+believe\b"),
    re.compile(r"(?i)\bshocking\b|\bmind[\s-]?blowing\b|\bjaw[\s-]?dropping\b"),
    re.compile(r"(?i)\bthis\s+one\s+trick\b|\bdoctors\s+hate\b"),
    re.compile(r"(?i)\bgift\s+guide\b|\bhost\s+gifts\b|\bgifts\s+to\s+(bring|buy|ditch)\b"),
    re.compile(r"(?i)\bblack\s+friday\b|\bcyber\s+monday\b|\bpromo\s+code\b|\bcoupon\b|\b\d+%\s*off\b"),
    re.compile(r"(?i)\bsponsored\b|\bpartner\s+content\b|\badvertorial\b"),
    re.compile(r"(?i)\bastrology\s+apps\b|\bhoroscope\b|\bzodiac\b"),
    re.compile(r"(?i)вы\s+не\s+поверите|шок!|сенсация!|срочно\s+читать|скидк[аи]\s+\d+%"),
    re.compile(r"(?i)\bgood\s+news\s+in\s+history\b"),
    re.compile(r"(?i)\bworst\s+technologies\b|\bwhy\s+people\s+hate\b"),
    re.compile(r"(?i)^apod\s*:"),
]

SPAM_PATTERNS = [
    re.compile(r"(?i)\bbuy\s+now\b|\blimited\s+time\s+offer\b|\bsubscribe\s+now\b"),
    re.compile(r"(?i)\bcrypto\s+(airdrop|giveaway|pump)\b|\bcasino\b|\bbetting\b"),
    re.compile(r"(?i)промокод|розыгрыш\s+призов|купить\s+со\s+скидкой"),
]

UNVERIFIED_PATTERNS = [
    re.compile(r"(?i)\brumou?r(ed|s)?\b|\bunconfirmed\b|\bleaked\s+screenshot\b"),
    re.compile(r"(?i)\ballegedly\s+might\b|\banonymous\s+sources?\s+claim\b"),
    re.compile(r"(?i)по\s+неподтвержд[её]нным\s+данным|ходят\s+слухи|инсайдеры\s+утверждают"),
]

DOOM_PATTERNS = [
    re.compile(r"(?i)\bmass\s+shooting\b|\bterrorist\s+attack\b|\bairstrike\b|\bbombing\b"),
    re.compile(r"(?i)\bdeath\s+toll\b|\bkilled\s+in\b|\bmore\s+children\s+are\s+going\s+to\s+die\b"),
    re.compile(r"(?i)\bgenocide\b|\bmurder\b|\bhomicide\b|\bsuicide\b|\bfamine\s+threatens\b"),
    re.compile(r"(?i)\bwar\s+crimes?\b|\bmissile\s+strike\b|\bcatastrophic\s+collapse\b"),
    re.compile(r"(?i)теракт|обстрел|погибли\s+люди|массовое\s+убийство"),
]

# Малозначимые инфоповоды: обычные сбои сервисов, routine outage/restored
TRIVIAL_NEWS_PATTERNS = [
    re.compile(
        r"(?i)\b(xbox\s*live|playstation\s*network|psn|steam|discord|instagram|facebook|"
        r"whatsapp|icloud|aws|azure|gcp|google\s+cloud|cloudflare)\b.{0,80}\b"
        r"(outage|down|restored|back\s+online|is\s+back|service\s+disruption|not\s+working)\b"
    ),
    re.compile(
        r"(?i)\b(outage|downtime|service\s+disruption)\b.{0,60}\b"
        r"(restored|resolved|back\s+online|fixed|mitigated)\b"
    ),
    re.compile(r"(?i)(сбой|недоступн\w*|упал[аи]?)\s+.{0,40}(восстановлен|снова\s+в\s+строю|заработал)"),
    re.compile(r"(?i)(xbox\s*live|playstation|steam|discord).{0,60}(сбой|недоступ|восстанов)"),
]

EARLY_RESEARCH_PATTERNS = [
    re.compile(r"(?i)\bin\s+mice\b|\bin\s+rats\b|\banimal\s+(model|trial|study)\b"),
    re.compile(r"(?i)\bpreprint\b|\barxiv\b|\bbiorxiv\b|\bmedrxiv\b|\bnot\s+yet\s+peer[\s-]?reviewed\b"),
    re.compile(r"(?i)\bproof[\s-]?of[\s-]?concept\b|\blab(oratory)?\s+prototype\b|\bpreliminary\s+(study|results?|findings?)\b"),
    re.compile(r"(?i)\bearly[\s-]?stage\b|\bexperimental\s+(model|drug|treatment|prototype)\b|\bphase\s+1\b"),
    re.compile(r"(?i)на\s+мышах|препринт|лабораторный\s+прототип|предварительное\s+исследование"),
]


def parse_iso_utc(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def check_freshness(item: NewsItem, max_age_hours: int = 48, now: Optional[datetime] = None) -> Tuple[bool, str]:
    """Проверяет дату публикации: не старше max_age_hours и не из далёкого будущего."""
    if not item.published_at:
        return False, "missing_published_date"
    dt = parse_iso_utc(item.published_at)
    if dt is None:
        return False, "invalid_published_date"
    ref = now or datetime.now(timezone.utc)
    if dt > ref + timedelta(hours=3):
        return False, "future_published_date"
    age = ref - dt
    if age > timedelta(hours=max_age_hours):
        return False, f"too_old({int(age.total_seconds() // 3600)}h>{max_age_hours}h)"
    return True, ""


def detect_scientific_caution(item: NewsItem) -> Tuple[str, str]:
    """Определяет уровень доказательности (confirmed | early_research | unverified) и пометку."""
    text = f"{item.title} {item.summary}"
    for pat in UNVERIFIED_PATTERNS:
        if pat.search(text):
            return "unverified", "Информация носит неподтверждённый характер"
    for pat in EARLY_RESEARCH_PATTERNS:
        if pat.search(text):
            return (
                "early_research",
                "Ранняя стадия / эксперимент или исследование — подчеркнуть, что это ещё не готовая массовая технология",
            )
    if "arxiv.org" in item.canonical_url:
        return "early_research", "Препринт на arXiv — предварительное научное исследование"
    return "confirmed", ""


def check_content_safety_and_quality(item: NewsItem) -> Tuple[bool, str]:
    """Отсеивает кликбейт, спам, неподтверждённые слухи, чрезмерный КАПС и трагический негатив."""
    title = item.title or ""
    text = f"{title} {item.summary or ''}"

    if not is_safe_http_url(item.url):
        return False, "unsafe_url"

    if len(title.strip()) < 12:
        return False, "title_too_short"

    # Проверка злоупотребления КАПСОМ или восклицательными знаками
    letters = [c for c in title if c.isalpha()]
    if len(letters) >= 12:
        upper_ratio = sum(1 for c in letters if c.isupper()) / len(letters)
        if upper_ratio > 0.65:
            return False, "all_caps_clickbait"
    if title.count("!") >= 3 or "???" in title:
        return False, "excessive_punctuation_clickbait"

    for pat in SPAM_PATTERNS:
        if pat.search(text):
            return False, "spam_or_promo"

    for pat in CLICKBAIT_PATTERNS:
        if pat.search(text):
            return False, "clickbait_or_offtopic"

    for pat in UNVERIFIED_PATTERNS:
        if pat.search(title):
            return False, "unverified_rumor"

    for pat in DOOM_PATTERNS:
        if pat.search(text):
            return False, "negative_or_tragedy"

    for pat in TRIVIAL_NEWS_PATTERNS:
        if pat.search(text):
            return False, "trivial_service_outage_or_routine"

    return True, ""


def verify_source_url_live(
    url: str,
    session: Optional[requests.Session] = None,
    timeout: int = 8,
) -> Tuple[bool, str]:
    """Проверяет фактическую доступность ссылки первоисточника (не 404/410/5xx)."""
    if not is_safe_http_url(url):
        return False, "unsafe_url"
    if is_x_url(url):
        return True, "x_oembed_checked"
    own_session = session is None
    sess = session or requests.Session()
    headers = {"User-Agent": "Mozilla/5.0 (compatible; MirSoZnakomPlusBot/1.0)"}
    try:
        try:
            r = sess.head(url, headers=headers, timeout=timeout, allow_redirects=True)
            if r.status_code < 400:
                return True, f"HTTP {r.status_code}"
            # Многие сайты запрещают HEAD (405/403) — перепроверяем лёгким GET
            if r.status_code not in (403, 405, 406):
                return False, f"HTTP {r.status_code}"
        except requests.RequestException:
            pass

        r = sess.get(url, headers=headers, timeout=timeout, allow_redirects=True, stream=True)
        try:
            code = r.status_code
        finally:
            r.close()
        if code < 400:
            return True, f"HTTP {code}"
        # 401 означает авторизацию/пейволл — недоступно обычным читателям;
        # 403/429 часто возвращает Cloudflare антибот-защита на живых медиа.
        if code in (403, 429):
            return True, f"HTTP {code} (bot_limited_assumed_live)"
        return False, f"HTTP {code}"
    except requests.RequestException as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        if own_session:
            sess.close()
