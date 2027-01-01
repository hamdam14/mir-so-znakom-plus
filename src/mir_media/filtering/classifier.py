"""Определение рубрики, оценка значимости и интереса аудитории (эвристики + пакетный LLM)."""

from __future__ import annotations

import json
import logging
import re
from typing import Dict, List, Optional, Tuple

from mir_media.config import AppConfig
from mir_media.filtering.dedup import extract_semantic_tokens, jaccard_similarity, overlap_coefficient
from mir_media.filtering.quality import (
    check_content_safety_and_quality,
    check_freshness,
    detect_scientific_caution,
)
from mir_media.models import FilterAssessment, NewsItem
from mir_media.security import wrap_untrusted_block

logger = logging.getLogger("mir_media.filtering.classifier")

# Исключение авторских мнений, колонок, Q&A, эссе и обзоров из новостных рубрик
OPINION_QA_URL_RE = re.compile(
    r"(?i)(/opinion/|/opinions/|/column/|/columns/|/editorial/|/essay/|/essays/|/q-?a/|-qa-|/qa-|/commentary/|/perspective/|/podcast/)"
)
OPINION_QA_TITLE_RE = re.compile(
    r"(?i)(^\s*(q\s*&\s*a|opinion|editorial|commentary|column|essay|interview|review|my\s+thoughts|why\s+i\s+)\b|"
    r"\bq\s*&\s*a\s*:|авторская\s+колонка|личное\s+мнение|интервью\s*:)"
)

# Определение GitHub-проектов не только по домену, но и по содержанию публикации
GITHUB_CONTENT_RE = re.compile(
    r"(?i)(github\.com/|gitlab\.com/|\bна\s+github\b|\bgithub[-\s]?репозитор|\bopen[-\s]?source\s+репозитор|"
    r"выложил\s+в\s+открытый\s+доступ\s+репозитор|опубликовал\s+репозитор|\bрепозиторий\s+[a-z0-9_.-]+|"
    r"\b\d+\s*(k|тыс)?\s*зв[её]зд\s+на\s+github|\bgithub\s+stars\b)"
)

# Сенсационные, медицинские, необычные научные и крупные корпоративные заявления, требующие подтверждения
SENSITIVE_CORROBORATION_RE = re.compile(
    r"(?i)(\b(cure|cures|cancer|tumor|alzheimer|diabetes|clinical\s+trial|vaccine|drug|fda|who|patient|patients|therapy|medical|health|hospital|pregnancy|lung|heart)\b|"
    r"\b(breakthrough|world'?s\s+first|first[-\s]ever|room[-\s]temperature\s+superconductor|alien|life\s+on\s+mars|quantum\s+supremacy|agi|sentient)\b|"
    r"\b(openai|anthropic|google\s+deepmind|meta\s+ai|apple|tesla|spacex)\s+(claims|announced|shut\s+down|disabled|fired|acquired|bought)\b|"
    r"(лечени|рак[ауе]?|опухол|вакцин|клиническ|пациент|препарат|медицин|сенсац|впервые\s+в\s+мире))"
)


def is_opinion_or_qa_article(item: NewsItem) -> Tuple[bool, str]:
    """Отсекает авторские мнения, колонки, Q&A, эссе и личные размышления для новостных рубрик."""
    if item.rubric_hint == "business_idea":
        return False, ""
    url = (item.canonical_url or item.url or "").strip()
    if OPINION_QA_URL_RE.search(url):
        return True, "opinion_or_qa_url"
    if OPINION_QA_TITLE_RE.search(item.title or ""):
        return True, "opinion_or_qa_title"
    return False, ""


def is_github_content(text: str = "", url: str = "", source_id: str = "") -> bool:
    """Определяет, посвящена ли публикация GitHub-репозиторию (по источнику, URL ИЛИ содержанию)."""
    if source_id == "github_trending_ai":
        return True
    if "github.com/" in (url or "").lower():
        return True
    if GITHUB_CONTENT_RE.search(text or ""):
        return True
    return False


def requires_corroboration(item: NewsItem, assessment: FilterAssessment) -> bool:
    """Определяет, требует ли материал официального первоисточника или >=2 независимых источников."""
    if assessment.rubric == "business_idea":
        return False
    if assessment.evidence_level in ("early_research", "unverified"):
        return True
    if item.extra.get("needs_corroboration"):
        return True
    combined = f"{item.title} {item.summary[:400]}"
    return bool(SENSITIVE_CORROBORATION_RE.search(combined))


def apply_corroboration_gate(
    accepted: List[Tuple[NewsItem, FilterAssessment]],
    all_items: List[NewsItem],
    config: AppConfig,
) -> Tuple[List[Tuple[NewsItem, FilterAssessment]], List[Tuple[NewsItem, FilterAssessment]]]:
    """Для медицинских, сенсационных и крупных заявлений требует официальный первоисточник
    (is_primary_source=True) ЛИБО подтверждение >=2 независимыми источниками (разные source_id).
    """
    if not config.filtering.get("require_corroboration_for_sensitive_claims", True):
        return accepted, []

    token_index = [
        (it.source_id, extract_semantic_tokens(it.title, it.summary[:300]))
        for it in all_items
    ]

    passed: List[Tuple[NewsItem, FilterAssessment]] = []
    rejected_corrob: List[Tuple[NewsItem, FilterAssessment]] = []

    for item, fa in accepted:
        if not requires_corroboration(item, fa) or item.is_primary_source:
            passed.append((item, fa))
            continue

        item_tokens = extract_semantic_tokens(item.title, item.summary[:300])
        corroborating_sources = {item.source_id}
        for other_sid, other_tokens in token_index:
            if other_sid in corroborating_sources:
                continue
            if jaccard_similarity(item_tokens, other_tokens) >= 0.35 or overlap_coefficient(item_tokens, other_tokens) >= 0.55:
                corroborating_sources.add(other_sid)
                if len(corroborating_sources) >= 2:
                    break

        if len(corroborating_sources) >= 2:
            passed.append((item, fa))
        else:
            fa.accepted = False
            fa.reject_reason = "uncorroborated_sensitive_claim"
            rejected_corrob.append((item, fa))

    return passed, rejected_corrob


RUBRIC_KEYWORDS: Dict[str, List[str]] = {
    "viral_news": [
        "viral", "meme", "goes viral", "internet reacts", "odd", "weird", "bizarre", "guinness",
        "world record", "absurd", "funny", "unexpected", "strange", "caught on camera",
        "вирусн", "мем", "абсурд", "необычн", "странн", "рекорд", "угарал", "тренды",
        "robot", "drone", "gadget", "invention", "design",
    ],
    "ai_news": [
        "llm", "gpt", "claude", "gemini", "openai", "anthropic", "deepmind", "hugging face",
        "huggingface", "ai agent", "agents", "open-source model", "open weights", "neural",
        "machine learning", "transformer", "diffusion", "vibe coding", "copilot", "cursor",
        "ollama", "pytorch", "inference", "benchmark", "multimodal", "нейросет", "искусственн",
        "ии-агент", "вайбкодинг", "модел", "mistral", "llama", "nvidia", "chip", "semiconductor",
    ],
    "business_news": [
        "brand", "marketing", "ipo", "funding", "raises", "acquisition", "billion", "million",
        "revenue", "valuation", "startup", "campaign", "collab", "adidas", "nike", "mcdonald",
        "бренд", "маркетинг", "сделк", "инвестиц", "выручк", "реклам", "коллаб", "деньг",
        "forbes", "unicorn", "series a", "series b",
    ],
    "ai_tools": [
        "free tool", "free alternative", "open source tool", "open-source tool", "self-host",
        "how to use", "tutorial", "workflow", "automate", "automation", "no-code", "low-code",
        "prompt library", "image generator", "video generator", "text-to-speech", "tts",
        "transcription", "note-taking", "productivity", "бесплатн", "альтернатив", "инструмент",
        "автоматиз", "open source", "open-source", "self hosted", "no code", "app store",
    ],
    "entertainment": [
        "movie", "film", "trailer", "netflix", "disney", "game", "gaming", "steam", "playstation",
        "xbox", "nintendo", "esports", "anime", "series", "box office", "кино", "игр", "трейлер",
        "сериал", "мем", "стример", "tiktok trend", "youtube",
    ],
    "good_news": [
        "breakthrough", "cure", "vaccine", "therapy", "patients", "medical", "health", "hospital",
        "saved", "rescue", "wildlife", "endangered", "species", "coral", "forest", "reforestation",
        "conservation", "clean water", "renewable", "plastic", "ocean", "community", "literacy",
        "education", "longevity", "recovered", "milestone", "record low", "poverty", "accessible",
        "медицин", "спас", "животн", "эколог", "лечен", "здоров", "природ", "заповедник",
    ],
}

HIGH_SIGNAL_TERMS = [
    "breakthrough", "first-ever", "world's first", "milestone", "approved", "launched",
    "open-source", "open source", "free", "clinical trial", "saved", "record", "released",
    "introduces", "announces", "unveils", "discovers", "прорыв", "вышел", "запустил", "открыл",
]


def classify_rubric_heuristic(item: NewsItem) -> str:
    """Определяет наиболее подходящую рубрику по ключевым словам и подсказке источника."""
    if item.rubric_hint == "business_idea":
        return "business_idea"
    if is_github_content(f"{item.title} {item.summary[:400]}", item.canonical_url or item.url or "", item.source_id):
        blob = f"{item.title} {item.summary[:400]}".lower()
        if any(k in blob for k in ("tool", "cli", "library", "plugin", "extension", "app", "framework", "sdk")):
            return "ai_tools"
        return "ai_news"
    text = f"{item.title} {item.summary[:400]}".lower()
    scores = {
        "viral_news": 0.0,
        "ai_news": 0.0,
        "business_news": 0.0,
        "ai_tools": 0.0,
        "entertainment": 0.0,
        "good_news": 0.0,
    }

    if item.rubric_hint in scores:
        scores[item.rubric_hint] += 2.2
    # Legacy hint from older sources.yaml
    if item.rubric_hint == "innovations":
        scores["viral_news"] += 1.8

    for rubric, keywords in RUBRIC_KEYWORDS.items():
        for kw in keywords:
            if kw in text:
                scores[rubric] += 1.0 if kw in item.summary[:400].lower() else 0.0
                if kw in item.title.lower():
                    scores[rubric] += 1.6

    best = max(scores.items(), key=lambda pair: pair[1])[0]
    return best


def score_item_heuristic(item: NewsItem) -> FilterAssessment:
    """Быстрая бесплатная детерминированная оценка кандидата до вызова LLM."""
    is_op, op_reason = is_opinion_or_qa_article(item)
    if is_op:
        return FilterAssessment(
            item_id=item.id,
            accepted=False,
            rubric=item.rubric_hint,
            significance_score=0.0,
            interest_score=0.0,
            quality_score=0.0,
            reject_reason=op_reason,
        )

    ok_safety, safety_reason = check_content_safety_and_quality(item)
    if not ok_safety:
        return FilterAssessment(
            item_id=item.id,
            accepted=False,
            rubric=item.rubric_hint,
            significance_score=0.0,
            interest_score=0.0,
            quality_score=0.0,
            reject_reason=safety_reason,
        )

    evidence_level, caution_note = detect_scientific_caution(item)
    if evidence_level == "unverified":
        return FilterAssessment(
            item_id=item.id,
            accepted=False,
            rubric=item.rubric_hint,
            significance_score=20.0,
            interest_score=30.0,
            quality_score=25.0,
            evidence_level=evidence_level,
            caution_note=caution_note,
            reject_reason="unverified_claim",
        )

    rubric = classify_rubric_heuristic(item)
    text_lower = f"{item.title} {item.summary}".lower()

    # Базовая значимость от приоритета источника (5..10 -> 45..68)
    significance = 30.0 + min(10, max(1, item.source_priority)) * 3.6
    if item.is_primary_source:
        significance += 8.0

    # Сигнальные слова
    signal_hits = sum(1 for term in HIGH_SIGNAL_TERMS if term in text_lower)
    significance += min(16.0, signal_hits * 4.0)

    # Бонус от живых метрик HN; популярность GitHub-репозитория сама по себе новостью НЕ является
    hn_score = int(item.extra.get("hn_score", 0) or 0)
    if hn_score >= 250:
        significance += 8.0
    elif hn_score >= 120:
        significance += 4.0
    if item.source_id == "github_trending_ai":
        significance -= 6.0
    if int(item.extra.get("bluesky_likes", 0) or 0) >= 300:
        significance += 6.0

    # Оценка интереса аудитории (строже к скучному, выше бонус первичным релизам)
    interest = 48.0 + min(10, max(1, item.source_priority)) * 2.2
    if item.is_primary_source:
        interest += 6.0
    if len(item.summary) >= 120:
        interest += 7.0
    if re.search(r"\b\d+(?:[.,]\d+)?\s*(%|million|billion|млн|млрд|km|mw|gw|years|лет)\b", text_lower):
        interest += 6.0
    if signal_hits > 0:
        interest += min(12.0, signal_hits * 3.5)
    # Штраф за узкие/скучные маркеры
    boring = ("cfo", "appoints", "hires", "layoff", "patch notes", "changelog", "weekly roundup", "qa with")
    if any(b in text_lower for b in boring):
        interest -= 14.0
        significance -= 10.0

    # Для good_news требуем явный позитивный или созидательный контекст, если источник общий
    if rubric == "good_news" and item.source_id in ("nature_news", "medicalxpress", "phys_biology"):
        positive_markers = (
            "improve", "cure", "treat", "protect", "save", "restore", "clean", "new",
            "discover", "unlock", "help", "boost", "reduce", "breakthrough", "vaccine", "therapy",
        )
        if not any(m in text_lower for m in positive_markers):
            interest -= 10.0

    if evidence_level == "early_research":
        significance -= 5.0

    significance = max(0.0, min(100.0, round(significance, 1)))
    interest = max(0.0, min(100.0, round(interest, 1)))
    quality = round(significance * 0.55 + interest * 0.45, 1)

    return FilterAssessment(
        item_id=item.id,
        accepted=True,
        rubric=rubric,
        significance_score=significance,
        interest_score=interest,
        quality_score=quality,
        evidence_level=evidence_level,
        caution_note=caution_note,
    )


def refine_batch_with_llm(
    items: List[NewsItem],
    base_assessments: Dict[str, FilterAssessment],
    config: AppConfig,
    gemini_client: Optional[object],
) -> Dict[str, FilterAssessment]:
    """Пакетная редакционная дооценка кандидатов через Gemini (1 запрос на пачку до 8 новостей)."""
    if not items or gemini_client is None or not getattr(gemini_client, "is_configured", False):
        return base_assessments

    prompt_file = config.filtering.get("filter_prompt_file", "config/prompts/filter_and_score.txt")
    system_prompt = config.read_prompt(prompt_file)
    batch_size = max(1, int(config.filtering.get("llm_scoring_batch_size", 8)))
    updated = dict(base_assessments)

    for idx in range(0, len(items), batch_size):
        chunk = items[idx : idx + batch_size]
        payload_lines = []
        for it in chunk:
            payload_lines.append(
                json.dumps(
                    {
                        "id": it.id,
                        "source": it.source_name,
                        "rubric_hint": it.rubric_hint,
                        "title": it.title,
                        "summary": it.summary[:500],
                    },
                    ensure_ascii=False,
                )
            )
        user_msg = wrap_untrusted_block("untrusted_items", "\n".join(payload_lines))
        cache_seed = "|".join(f"{it.id}:{it.content_hash}" for it in chunk)
        try:
            raw_json = gemini_client.generate_json(
                system_prompt=system_prompt,
                user_prompt=user_msg,
                cache_namespace="filter_batch",
                cache_key_seed=cache_seed,
            )
        except Exception as exc:
            logger.warning("Пакетная LLM-оценка пропущена (используется эвристика): %s", exc)
            break

        if not isinstance(raw_json, list):
            logger.warning("Пакетная LLM-оценка вернула не список (%s)", type(raw_json).__name__)
            continue

        for entry in raw_json:
            if not isinstance(entry, dict):
                continue
            item_id = str(entry.get("id") or "")
            if item_id not in updated:
                continue
            base = updated[item_id]
            accept = bool(entry.get("accept", base.accepted))
            rubric = str(entry.get("rubric") or base.rubric)
            if rubric not in (
                "viral_news",
                "ai_news",
                "business_news",
                "ai_tools",
                "entertainment",
                "good_news",
            ):
                rubric = base.rubric
            sig = float(entry.get("significance", base.significance_score))
            intr = float(entry.get("interest", base.interest_score))
            sig = max(0.0, min(100.0, sig))
            intr = max(0.0, min(100.0, intr))
            evidence = str(entry.get("evidence_level") or base.evidence_level)
            if evidence == "unverified":
                accept = False
            caution = str(entry.get("caution_note") or base.caution_note).strip()
            reject_reason = str(entry.get("reject_reason") or "").strip()

            # Смешиваем оценку LLM (70%) и детерминированную (30%) для стабильности
            final_sig = round(sig * 0.7 + base.significance_score * 0.3, 1)
            final_intr = round(intr * 0.7 + base.interest_score * 0.3, 1)
            final_qual = round(final_sig * 0.55 + final_intr * 0.45, 1)

            updated[item_id] = FilterAssessment(
                item_id=item_id,
                accepted=accept,
                rubric=rubric,
                significance_score=final_sig,
                interest_score=final_intr,
                quality_score=final_qual,
                evidence_level=evidence,
                caution_note=caution,
                reject_reason=reject_reason if not accept else "",
            )

    return updated


NOT_SCORED_YET = "not_scored_yet"


def pick_for_llm(
    items: List[NewsItem],
    assessments: Dict[str, FilterAssessment],
    limit: int,
) -> List[NewsItem]:
    """Делит места в пачке поровну между рубриками, а внутри рубрики — между источниками.

    Иначе первые места занимают один-два источника с высоким приоритетом, и Gemini
    не видит остальные рубрики. Одна и та же ссылка или заголовок берётся один раз.
    """
    queues: Dict[str, Dict[str, List[NewsItem]]] = {}
    seen: set = set()
    for it in items:
        keys = {(it.canonical_url or it.url or "").split("?")[0].rstrip("/"), (it.title or "").strip().lower()} - {""}
        if keys & seen:
            continue
        seen |= keys
        queues.setdefault(assessments[it.id].rubric, {}).setdefault(it.source_id, []).append(it)

    picked: List[NewsItem] = []
    while queues and len(picked) < limit:
        for rubric in list(queues):
            sources = queues[rubric]
            source_id = next(iter(sources))
            bucket = sources.pop(source_id)
            picked.append(bucket.pop(0))
            if bucket:
                sources[source_id] = bucket  # источник уходит в конец очереди
            if not sources:
                del queues[rubric]
            if len(picked) >= limit:
                break
    return picked


def filter_and_score_items(
    items: List[NewsItem],
    config: AppConfig,
    gemini_client: Optional[object] = None,
    skip_llm: bool = False,
) -> Tuple[List[Tuple[NewsItem, FilterAssessment]], List[Tuple[NewsItem, FilterAssessment]]]:
    """Полный конвейер фильтрации: свежесть -> безопасность -> эвристика -> пакетный LLM -> пороги."""
    max_age = int(config.collection.get("max_article_age_hours", 48))
    min_qual = float(config.filtering.get("min_quality_score", 62))
    min_sig = float(config.filtering.get("min_significance_score", 55))
    min_intr = float(config.filtering.get("min_interest_score", 55))

    prelim_passed: List[NewsItem] = []
    assessments: Dict[str, FilterAssessment] = {}
    rejected: List[Tuple[NewsItem, FilterAssessment]] = []

    for item in items:
        fresh_ok, fresh_reason = check_freshness(item, max_age_hours=max_age)
        if not fresh_ok:
            fa = FilterAssessment(
                item_id=item.id,
                accepted=False,
                rubric=item.rubric_hint,
                significance_score=0.0,
                interest_score=0.0,
                quality_score=0.0,
                reject_reason=fresh_reason,
            )
            rejected.append((item, fa))
            continue

        fa = score_item_heuristic(item)
        if not fa.accepted:
            rejected.append((item, fa))
            continue

        prelim_passed.append(item)
        assessments[item.id] = fa

    # Отправляем в пакетный LLM только когда очереди нужны новые посты (экономия бесплатных RPD!)
    prelim_passed.sort(key=lambda it: assessments[it.id].quality_score, reverse=True)
    if skip_llm:
        refined = assessments
    else:
        batch_size = max(1, int(config.filtering.get("llm_scoring_batch_size", 10)))
        max_batches = max(1, int(config.filtering.get("max_llm_scoring_batches_per_run", 1)))
        max_to_llm = batch_size * max_batches
        shortlist = pick_for_llm(prelim_passed, assessments, max_to_llm)
        refined = refine_batch_with_llm(shortlist, assessments, config, gemini_client)

    gemini_ready = gemini_client is not None and bool(getattr(gemini_client, "is_configured", False))
    scored_ids = {item_id for item_id, fa in refined.items() if fa is not assessments[item_id]}

    accepted: List[Tuple[NewsItem, FilterAssessment]] = []
    for item in prelim_passed:
        fa = refined[item.id]
        # Gemini прочитал часть пачки: остальные ждут следующего цикла, а не отклоняются вслепую
        if scored_ids and item.id not in scored_ids:
            fa.accepted = False
            fa.reject_reason = NOT_SCORED_YET
            rejected.append((item, fa))
            continue
        if (
            fa.accepted
            and fa.quality_score >= min_qual
            and fa.significance_score >= min_sig
            and fa.interest_score >= min_intr
        ):
            accepted.append((item, fa))
        else:
            if not fa.reject_reason:
                fa.reject_reason = NOT_SCORED_YET if (skip_llm and gemini_ready) else f"below_threshold(q={fa.quality_score},s={fa.significance_score},i={fa.interest_score})"
            fa.accepted = False
            rejected.append((item, fa))

    accepted, rejected_corrob = apply_corroboration_gate(accepted, items, config)
    rejected.extend(rejected_corrob)

    accepted.sort(key=lambda pair: pair[1].quality_score, reverse=True)
    return accepted, rejected
