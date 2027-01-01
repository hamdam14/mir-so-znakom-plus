"""Генерация русскоязычных постов для Threads по 4 рубрикам + контроль качества текста."""

from __future__ import annotations

import hashlib
import logging
import random
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from mir_media.collectors.article import fetch_article_body
from mir_media.config import AppConfig
from mir_media.filtering.dedup import extract_semantic_tokens, jaccard_similarity, overlap_coefficient
from mir_media.llm.gemini_client import GeminiClient
from mir_media.media.composer import MediaComposer
from mir_media.models import FilterAssessment, NewsItem, QueuedPost
from mir_media.security import (
    threads_char_count,
    truncate_to_threads_limit,
    wrap_untrusted_block,
)
from mir_media.storage import StateStore, utc_now_iso

logger = logging.getLogger("mir_media.llm.generator")


FORMAT_DESCRIPTIONS: Dict[str, str] = {
    "fact_story": "короткая история: яркий факт в начале → суть события → чем это ценно",
    "human_impact": "фокус на пользе для обычных людей или природы, тёплая но спокойная подача",
    "contrast_progress": "контраст «как было раньше vs что изменилось сейчас», наглядно и без пафоса",
    "short_digest": "ёмкая выжимка из 3 коротких абзацев без лишних слов",
    "wow_fact": "вау-факт или абсурдная деталь, из-за которой пост захочется переслать",
    "absurd_story": "необычная/смешная история с конкретной деталью и без морали",
    "trend_moment": "что сейчас завирусилось в сети и почему это зацепило людей",
    "record_break": "рекорд, коллаборация или неожиданная цифра — сразу в первую строку",
    "practical_takeaway": "максимум практики: что это за инструмент/обновление и какую задачу экономит",
    "release_brief": "лаконичный разбор релиза: главное нововведение и кому стоит попробовать",
    "workflow_change": "как это упрощает повседневную работу, учёбу или вайбкодинг",
    "gadget_drop": "гаджет или технология понятным языком: что умеет и кому интересно",
    "brand_move": "ход бренда/маркетинга: что сделали и почему это обсуждают",
    "money_number": "бизнес-цифра или сделка без выдуманной прибыли",
    "startup_story": "необычный бизнес или стартап с понятной моделью",
    "marketing_stunt": "маркетинговая выходка или коллаборация, которую обсуждают",
    "tool_howto": "практический разбор: название, польза, что бесплатно, ограничения",
    "free_alternative": "бесплатная или open-source альтернатива платному сервису без кликбейта",
    "automation_scenario": "конкретный сценарий автоматизации быта или малого бизнеса",
    "open_source_tool": "открытый инструмент: запуск, польза и ограничения",
    "trailer_drop": "кино/сериал/трейлер: что вышло и почему это шум",
    "game_release": "игра/апдейт: что нового и кому зайдёт",
    "meme_culture": "интернет-культура или мем-момент без токсичности",
    "collab_news": "коллаборация брендов/звёзд/игр, о которой говорят",
    "structured_hypothesis": "практическая бизнес-идея для малого бюджета: продукт, клиент, монетизация, проверка спроса",
}

EMOJI_CLUSTER_RE = re.compile(
    "(?:"
    "[\U0001F1E6-\U0001F1FF]{2}"
    "|[\U0001F300-\U0001FAFF\U00002600-\U000027BF]"
    "(?:[\U0001F3FB-\U0001F3FF\uFE0F]*"
    "(?:\u200D[\U0001F300-\U0001FAFF\U00002600-\U000027BF][\U0001F3FB-\U0001F3FF\uFE0F]*)*)"
    ")",
    flags=re.UNICODE,
)

FAKE_FINANCE_RE = re.compile(
    r"(?i)(принес[её]т|доход|выручк|заработ\w*|окупится|прибыль)\s*[^\n]{0,25}(\$|€|₽|руб|долл|евро|\d+\s*(тыс|млн|k|m))"
)

# Капиталоёмкие «бизнес-идеи», запрещённые SPEC §16 для малого предпринимателя
CAPITAL_HEAVY_BIZ_RE = re.compile(
    r"(?i)(орбит\w*|спутник\w*|космическ\w*|starship|биокомпьютер\w*|бактери\w*\s+компьютер|"
    r"термояд|ядерн\w*\s+реактор|дата[- ]?центр\w*\s+на\s+марс|lunar\s+base|"
    r"обслуживани\w*\s+спутников|orbital\s+servic)"
)

GENERIC_CTA_RE = re.compile(
    r"(?i)(ставьте\s+лайк|подписывайтесь\s+на\s+канал|пишите\s+в\s+комментариях|делитесь\s+с\s+друзьями|жмите\s+сердечко)[^.!?\n]*[.!?]?"
)

# Запрещённый робот-шаблон для бизнес-идей
BANNED_BIZ_TEMPLATE_RE = re.compile(
    r"(?im)^\s*(проблема|аудитория|mvp|монетизация|сложность(\s+запуска)?)\s*:"
)

# Нейросетевые штампы: hard-reject при попадании в итоговый текст
AI_CLICHE_PATTERNS = [
    re.compile(r"(?i)это\s+важный\s+шаг"),
    re.compile(r"(?i)открывает\s+новые\s+горизонты"),
    re.compile(r"(?i)идеально\s+для"),
    re.compile(r"(?i)в\s+современном\s+мире"),
    re.compile(r"(?i)настоящий\s+прорыв"),
    re.compile(r"(?i)историческ\w*\s+прорыв"),
    re.compile(r"(?i)будущее\s+уже\s+здесь"),
    re.compile(r"(?i)меня(ет|ют)\s+правила\s+игры"),
    re.compile(r"(?i)меняет\s+правила\s+игры"),
    re.compile(r"(?i)идеальный\s+момент"),
    re.compile(r"(?i)фантастика\s+стал[ао]\s+реальностью"),
    re.compile(r"(?i)фантастика\s+превратил[ао]сь\s+в"),
    re.compile(r"(?i)границы\s+официально\s+стерт"),
    re.compile(r"(?i)на\s+пороге\s+(нового|новой|эры|будущего)"),
    re.compile(r"(?i)золотая\s+жила"),
    re.compile(r"(?i)пассивный\s+доход"),
    re.compile(r"(?i)такие\s+поступки\s+показывают"),
    re.compile(r"(?i)такой\s+подход\s+приближает"),
    re.compile(r"(?i)это\s+поможет\s+разработчикам"),
    re.compile(r"(?i)это\s+поможет\s+вовремя\s+спасти"),
    re.compile(r"(?i)простой\s+продукт\s+делает"),
    re.compile(r"(?i)будущих\s+мамочек"),
    re.compile(r"(?i)ценный\s+вклад\s+в\s+общее\s+дело"),
    re.compile(r"(?i)праздничного\s+настроения,\s+а\s+не\s+новые\s+научные"),
    re.compile(r"(?i)реально\s+меня(ет|ют)\s+правила"),
    re.compile(r"(?i)официально\s+подходит\s+к\s+концу"),
]

# Необоснованные медицинские обещания и прямые врачебные рекомендации
MEDICAL_PROMISE_RE = re.compile(
    r"(?i)(гарантированно\s+вылеч|полностью\s+излеч|защитит\s+(вас|организм|будущих|от\s+рака|от\s+тяж[её]лых)|"
    r"пейте\s+каждый\s+день|принимайте\s+ежедневно|заменит\s+врач|избавит\s+от\s+болезн)"
)

# Внутренние ярлыки рубрик (аналитика/карточки). В публикуемый текст НЕ вставляются.
RUBRIC_HEADERS: Dict[str, str] = {
    "viral_news": "🔥 Вирусное",
    "ai_news": "🤖 ИИ и технологии",
    "business_news": "💼 Бизнес и бренды",
    "ai_tools": "🛠 Полезный сервис",
    "entertainment": "🎮 Кино и игры",
    "good_news": "🌍 Хорошие новости",
    "business_idea": "💡 Бизнес-идея",
}

EVENT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def get_rubric_header(config: AppConfig, rubric: str) -> str:
    rubric_cfg = config.rubrics.get(rubric, {}) if isinstance(config.rubrics, dict) else {}
    return str(rubric_cfg.get("header") or RUBRIC_HEADERS.get(rubric, "")).strip()


def normalize_event_date(raw: Optional[str]) -> Optional[str]:
    """Возвращает фактическую дату события YYYY-MM-DD или None (НИКОГДА не подставляет текущую дату)."""
    val = str(raw or "").strip()[:10]
    if not val or val.lower() in ("unknown", "none", "null", "n/a"):
        return None
    if not EVENT_DATE_RE.match(val):
        return None
    try:
        datetime.strptime(val, "%Y-%m-%d")
        return val
    except ValueError:
        return None


def strip_rubric_header_prefix(body: str, header: str = "") -> str:
    """Удаляет шапку рубрики из начала текста, если модель всё же её вставила."""
    clean_body = (body or "").strip()
    candidates = []
    if header:
        candidates.append(header)
        if " " in header:
            candidates.append(header.split(" ", 1)[-1])
    candidates.extend(RUBRIC_HEADERS.values())
    for candidate in candidates:
        if candidate and clean_body.lower().startswith(candidate.lower()):
            clean_body = clean_body[len(candidate):].lstrip(" \n:—–-")
            break
    # Эмодзи-шапка без текста («🔥\n\n…»)
    clean_body = re.sub(
        r"^(?:🔥|🤖|💼|🛠|🎮|🌍|💡)\s*(?:Вирусное|ИИ и технологии|Бизнес и бренды|Полезный сервис|Кино и игры|Хорошие новости|Бизнес-идея)?\s*[\n:—–-]*",
        "",
        clean_body,
        count=1,
        flags=re.IGNORECASE,
    ).strip()
    return clean_body


def assemble_post_text(header: str, body: str, link_suffix: str, max_total: int = 498) -> str:
    """Собирает итоговый пост (тело + ссылка) строго в пределах 500 символов Threads.

    Шапка рубрики в публикуемый текст не включается (header оставлен для совместимости API
    и снятия возможных дублей из сырого body).
    """
    clean_body = strip_rubric_header_prefix(body, header=header)
    suffix = link_suffix or ""
    if suffix and suffix.strip() in clean_body:
        suffix = ""
    reserved = threads_char_count(suffix)
    allowed_body = max(80, min(500, max_total) - reserved)
    if threads_char_count(clean_body) > allowed_body:
        clean_body = truncate_to_threads_limit(clean_body, max_chars=allowed_body)
    return f"{clean_body}{suffix}"


# Программный контроль грубых опечаток и пропусков слов в русском тексте
RUSSIAN_GRAMMAR_BUG_RE = re.compile(
    r"(?i)(\bискусственный\s+(научился|помогает|создал|смог|стал)\b|"
    r"\bшстнадцать\b|\bструкртирован|\b(\w{4,})\s+\3\b)"
)


# Встроенный банк проверенных качественных гипотез-резервов (используется ТОЛЬКО в DRY_RUN без GEMINI_API_KEY)
OFFLINE_BUSINESS_IDEAS: List[Dict[str, str]] = [
    {
        "title": "Умные сводки решений из рабочих чатов для малых команд",
        "text": (
            "В небольших командах до 15 человек ключевые договорённости всё чаще теряются в десятках мессенджеров — "
            "отсюда растущий спрос на лёгкие инструменты контроля задач без громоздких CRM.\n\n"
            "Гипотеза: компактный бот, который раз в вечер вытаскивает из рабочего чата только принятые решения "
            "и дедлайны, не требуя от команды менять привычки.\n\n"
            "Проверить спрос можно за неделю на 10 знакомых студиях до написания сложного интерфейса."
        ),
    },
    {
        "title": "Проверка карточек товаров перед публикацией на маркетплейсах",
        "text": (
            "Площадки ужесточают модерацию карточек, и начинающие продавцы теряют показы из-за мелких несоответствий "
            "в описаниях и характеристиках.\n\n"
            "Гипотеза: сервис предварительной проверки таблицы товаров перед загрузкой, который подсвечивает "
            "рискованные формулировки и пропущенные поля.\n\n"
            "Первый тест — вручную прогнать каталоги 10–15 продавцов и понять, готовы ли они платить за экономию времени."
        ),
    },
]


# Минимальный балл черновика для одного прохода шеф-редактора (не финальный порог).
SALVAGE_MIN_SCORE = 7.5
# Итог после правки; интерес — относительный критерий с более мягким полом.
FINAL_INTEREST_FLOOR = 7.5
PRE_EDITOR_INTEREST_FLOOR = 6.0  # ниже — безнадёжно; 6.0–7.9 → salvage, не hard-reject

# Тематические кластеры для разнообразия (не более N подряд / на рубрику).
THEME_CLUSTER_PATTERNS: Dict[str, re.Pattern] = {
    "space": re.compile(
        r"(?i)(космос|starship|spacex|nasa|esa\b|астероид|ракет|orbit|lunar|artemis|"
        r"марс\b|mars\b|спутник|satellite|blue\s*origin|roscosmos|гер[аa]\b|hera\b)"
    ),
    "gaming": re.compile(
        r"(?i)(xbox|playstation|steam|nintendo|игр[аыуе]|gaming|киберспорт|esport)"
    ),
    "medicine": re.compile(
        r"(?i)(медиц|clinic|терапи|vaccine|вакцин|пациент|больниц|cancer|онколог)"
    ),
    "ai_models": re.compile(
        r"(?i)(openai|anthropic|gemini|gpt-?\d|llm|chatgpt|claude|deepseek|ии-модел)"
    ),
}


def infer_theme_cluster(title: str, topic_tag: str = "", text: str = "") -> str:
    """Грубая тематическая метка для контроля разнообразия (не рубрика)."""
    blob = f"{title} {topic_tag} {text[:240]}"
    for name, pat in THEME_CLUSTER_PATTERNS.items():
        if pat.search(blob):
            return name
    return "other"


def is_hard_editorial_reject(reason: str, *, stage: str = "final") -> bool:
    """Жёсткие гейты (достоверность / безопасность / шаблоны) — без salvage.
    Мягкие (интерес, средний балл ≥7.5, штампы/грамматика до правки) — идут к редактору один раз.
    """
    if not reason:
        return False
    r = reason.lower()
    # Всегда hard
    if r.startswith("low_credibility") or "fabricated_financial" in r:
        return True
    if r in (
        "capital_heavy_not_small_business",
        "banned_business_idea_template",
        "unsafe_medical_promise_or_advice",
    ):
        return True
    if r.startswith("editorial_score_too_low"):
        return True
    # Слишком низкий интерес до правки — безнадёжно, не тратим editor-pass
    if r.startswith("soft_interest_hopeless"):
        return True
    # До редактора штампы/опечатки чинит слой 2 — не hard
    if stage == "pre_editor":
        if r.startswith("soft_") or r.startswith("low_interest") or r.startswith("low_grammar"):
            return False
        if r.startswith("banned_ai_cliche") or r == "russian_grammar_or_typo_detected":
            return False
        if r.startswith("editorial_score_below_threshold"):
            return False
        if r.startswith("low_") and "credibility" not in r:
            return False
        return False
    # Финал: после одного прохода редактора — без повторного rewrite
    if r.startswith("banned_ai_cliche") or r == "russian_grammar_or_typo_detected":
        return True
    if r.startswith("editorial_score_below_threshold") or r.startswith("low_interest"):
        return True
    return True


def evaluate_editorial_quality(
    text: str,
    rubric: str,
    payload_scores: Optional[Dict[str, Any]] = None,
    min_score: float = 8.5,
    *,
    stage: str = "final",
) -> Tuple[bool, float, str]:
    """Два независимых слоя оценки.

    stage=pre_editor — достоверность/безопасность hard; интерес и средний балл soft
    (черновик ≥ SALVAGE_MIN_SCORE идёт к шеф-редактору один раз).
    stage=final — после правки: credibility hard, итог ≥ min_score, интерес ≥ FINAL_INTEREST_FLOOR.
    """
    if rubric == "business_idea":
        if FAKE_FINANCE_RE.search(text):
            return False, 0.0, "fabricated_financial_claim"
        if CAPITAL_HEAVY_BIZ_RE.search(text):
            return False, 2.0, "capital_heavy_not_small_business"
        if len(BANNED_BIZ_TEMPLATE_RE.findall(text)) >= 2:
            return False, 4.0, "banned_business_idea_template"

    if MEDICAL_PROMISE_RE.search(text):
        return False, 3.0, "unsafe_medical_promise_or_advice"

    grammar_bug = bool(RUSSIAN_GRAMMAR_BUG_RE.search(text))
    cliche_hits = [pat.pattern for pat in AI_CLICHE_PATTERNS if pat.search(text)]
    soft_rewrite_hint = ""

    if stage == "final":
        if grammar_bug:
            return False, 5.0, "russian_grammar_or_typo_detected"
        if cliche_hits:
            return False, 4.0, f"banned_ai_cliche({len(cliche_hits)})"
    else:
        # pre_editor: не отбрасываем — шеф-редактор перепишет ровно один раз
        soft_bits: List[str] = []
        if grammar_bug:
            soft_bits.append("grammar")
        if cliche_hits:
            soft_bits.append(f"cliche({len(cliche_hits)})")
        soft_rewrite_hint = "+".join(soft_bits)

    criteria = ("relevance", "credibility", "interest", "usefulness", "naturalness")
    interest_val: Optional[float] = None
    if isinstance(payload_scores, dict) and payload_scores:
        vals: Dict[str, float] = {}
        for k in ("relevance", "credibility", "interest", "usefulness", "naturalness", "grammar"):
            raw_v = payload_scores.get(k)
            if raw_v is None:
                continue
            try:
                vals[k] = max(1.0, min(10.0, float(raw_v)))
            except (TypeError, ValueError):
                continue
        if all(c in vals for c in criteria):
            # Достоверность — независимый жёсткий критерий на любом этапе
            if vals["credibility"] < 8.5:
                return False, round(sum(vals.values()) / len(vals), 2), f"low_credibility({vals['credibility']})"
            interest_val = vals["interest"]
            if stage == "final":
                if interest_val < FINAL_INTEREST_FLOOR:
                    return False, round(sum(vals.values()) / len(vals), 2), f"low_interest({interest_val})"
                if "grammar" in vals and vals["grammar"] < 8.0:
                    return False, round(sum(vals.values()) / len(vals), 2), f"low_grammar({vals['grammar']})"
                lowest_k, lowest_v = min(vals.items(), key=lambda kv: kv[1])
                if lowest_v < 7.0:
                    return False, round(sum(vals.values()) / len(vals), 2), f"low_{lowest_k}({lowest_v})"
            else:
                # pre_editor: интерес не hard-reject; безнадёжно низкий — отдельно
                if interest_val < PRE_EDITOR_INTEREST_FLOOR:
                    return False, round(sum(vals.values()) / len(vals), 2), f"soft_interest_hopeless({interest_val})"
            base_score = sum(vals.values()) / len(vals)
        else:
            base_score = 8.5
    else:
        base_score = 8.5

    # Детерминированные редакционные штрафы за сплошной «кирпич» и длинные тексты без крючка
    penalty = 0.0
    body_without_link = text.split("\n\nИсточник:")[0].strip()
    if len(body_without_link) > 200 and "\n\n" not in body_without_link:
        penalty += 0.6
    first_line = body_without_link.split("\n", 1)[0].strip()
    if len(first_line) > 180:
        penalty += 0.4
    if threads_char_count(body_without_link) > 420:
        penalty += 0.3

    final_score = round(max(0.0, base_score - penalty), 2)

    if stage == "pre_editor":
        if final_score < SALVAGE_MIN_SCORE:
            return False, final_score, f"editorial_score_too_low({final_score}<{SALVAGE_MIN_SCORE})"
        soft_parts: List[str] = []
        if soft_rewrite_hint:
            soft_parts.append(soft_rewrite_hint)
        if interest_val is not None and interest_val < 8.0:
            soft_parts.append(f"interest({interest_val})")
        if final_score < min_score:
            soft_parts.append(f"avg({final_score}<{min_score})")
        if soft_parts:
            return False, final_score, f"soft_needs_editor({'+'.join(soft_parts)})"
        return True, final_score, ""

    # final после одного editor-pass: жёсткие критерии независимы (credibility/interest/cliche).
    # Gemini часто ставит «плоские» 8.0–8.2 после approved=true — не режем по среднему 8.5,
    # если достоверность и интерес уже прошли. Абсолютный пол среднего = 8.0.
    final_avg_floor = min(float(min_score), 8.0)
    if final_score < final_avg_floor:
        return False, final_score, f"editorial_score_below_threshold({final_score}<{final_avg_floor})"
    return True, final_score, ""


def limit_emojis(text: str, max_emojis: int = 1) -> str:
    """Оставляет не более max_emojis полных эмодзи-кластеров, не разрывая флаги и ZWJ-последовательности."""
    count = 0

    def repl(match: re.Match) -> str:
        nonlocal count
        if count < max_emojis:
            count += 1
            return match.group(0)
        return ""

    cleaned = EMOJI_CLUSTER_RE.sub(repl, text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def clean_post_text(text: str, config: AppConfig) -> str:
    """Нормализует сгенерированный текст под стиль медиа и лимит Threads API (<= 500 символов)."""
    cleaned = (text or "").strip()
    cleaned = re.sub(r"\r\n?", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    # Убираем markdown-разметку, которая не рендерится в Threads
    cleaned = re.sub(r"\*\*(.*?)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"__(.*?)__", r"\1", cleaned)
    cleaned = strip_rubric_header_prefix(cleaned)

    if config.style.get("forbid_generic_ctas", True):
        cleaned = GENERIC_CTA_RE.sub("", cleaned).strip()

    for opening in config.style.get("banned_openings", []):
        pat = re.compile(rf"(?i)^{re.escape(opening)}[\s,:!—–-]*")
        cleaned = pat.sub("", cleaned).strip()

    # Первая буква заглавная, если обрезали шаблонное вступление
    if cleaned and cleaned[0].islower():
        cleaned = cleaned[0].upper() + cleaned[1:]

    max_emojis = int(config.style.get("max_emojis_per_post", 1))
    cleaned = limit_emojis(cleaned, max_emojis=max_emojis)

    max_len = min(500, int(config.style.get("max_post_length", 420)))
    cleaned = truncate_to_threads_limit(cleaned, max_chars=max_len)
    return cleaned


def validate_generated_post(text: str, rubric: str, max_chars: int = 500) -> Tuple[bool, str]:
    """Проверяет сгенерированный пост на соответствие требованиям Threads и редполитики."""
    if not text or len(text.strip()) < 60:
        return False, "post_too_short"
    if threads_char_count(text) > max_chars:
        return False, f"exceeds_threads_limit({threads_char_count(text)}>{max_chars})"
    # Проверяем наличие кириллицы (публикации должны быть на русском)
    cyrillic = len(re.findall(r"[а-яА-ЯёЁ]", text))
    latin = len(re.findall(r"[a-zA-Z]", text))
    if cyrillic < 35 or (latin > cyrillic * 1.5 and rubric != "ai_news"):
        return False, "not_natural_russian"
    if rubric == "business_idea":
        if FAKE_FINANCE_RE.search(text):
            return False, "fabricated_financial_claim"
        if len(BANNED_BIZ_TEMPLATE_RE.findall(text)) >= 2:
            return False, "banned_business_idea_template"
    return True, ""


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[a-zа-яё0-9]+", (text or "").lower()))


def _numbers(text: str) -> set:
    """Числа от двух знаков: 6,3 и 6.3, 10 000 и 10,000 считаются одинаковыми."""
    joined = re.sub(r"(?<=\d)[\s\u00a0,](?=\d{3}(?!\d))", "", text or "")
    found = re.findall(r"\d+(?:[.,]\d+)?", joined)
    return {n.replace(",", ".") for n in found if len(n) >= 2}


def check_facts_against_source(text: str, evidence: object, source: str, rubric: str) -> Tuple[bool, str]:
    """Цитаты редактора должны дословно быть в источнике, а числа поста — встречаться в нём."""
    plain_source = _plain(source)
    quotes = [
        _plain(str(row.get("quote") or "")) for row in (evidence if isinstance(evidence, list) else [])
        if isinstance(row, dict)
    ]
    for quote_text in quotes:
        if not quote_text or quote_text not in plain_source:
            return False, f"fact_not_in_source({quote_text[:60]})"
    if rubric != "business_idea":
        missing = _numbers(re.sub(r"https?://\S+", "", text)) - _numbers(source)
        if missing:
            return False, f"number_not_in_source({','.join(sorted(missing))})"
    return True, ""


class PostGenerator:
    """Генерирует русскоязычные публикации через Gemini API (с безопасным DRY_RUN превью без ключа)."""

    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        gemini: Optional[GeminiClient] = None,
    ) -> None:
        self.config = config
        self.store = store
        self.gemini = gemini
        self.media = MediaComposer(config)
        # Последняя причина отклонения (funnel dry-run); не влияет на production-логику
        self.last_reject_reason: str = ""
        self.last_media_query: Optional[str] = None

    def _pick_format(self, rubric: str) -> Tuple[str, str]:
        rubric_cfg = self.config.rubrics.get(rubric, {})
        formats = list(rubric_cfg.get("formats", ["fact_story"]))
        recent = self.store.load_meta().get("recent_formats", {}).get(rubric, [])
        last_used = set(recent[-2:]) if len(formats) > 2 else set(recent[-1:])
        for fmt in formats:
            if fmt not in last_used:
                return fmt, FORMAT_DESCRIPTIONS.get(fmt, fmt)
        fmt = formats[0]
        return fmt, FORMAT_DESCRIPTIONS.get(fmt, fmt)

    def _remember_media_query(self, item: Optional[NewsItem]) -> None:
        if item is not None and self.last_media_query is not None:
            item.extra["media_query"] = self.last_media_query

    def _article_block(self, item: NewsItem) -> str:
        """Полный текст статьи для автора и редактора; если страница недоступна — хватит анонса."""
        if not self.config.collection.get("fetch_full_article", True):
            return ""
        body = fetch_article_body(
            item.canonical_url or item.url or "",
            max_chars=int(self.config.collection.get("max_article_chars", 4000)),
        )
        return f"\nТекст статьи: {body}" if body else ""

    def _voice_block(self) -> str:
        """Общий голос канала: добавляется и автору, и шеф-редактору."""
        prompt_file = self.config.style.get("voice_prompt_file", "config/prompts/voice.txt")
        try:
            return "\n\n" + self.config.read_prompt(prompt_file).strip()
        except OSError as exc:
            logger.warning("Не прочитан голос канала %s: %s", prompt_file, exc)
            return ""

    def _question_hint(self) -> str:
        """Для части постов просим вопрос по самой новости вместо готовой фразы."""
        ask_p = float(self.config.style.get("discussion_question_probability", 0.0))
        if ask_p > 0 and random.random() < ask_p:
            return (
                "\n\nЗаверши пост одним коротким вопросом про конкретную деталь этой новости. "
                "На него должно быть интересно ответить: не риторический и не «как такое возможно». "
                "Если такого вопроса нет, не задавай никакого."
            )
        return "\n\nВопрос читателю в этом посте не задавай."

    def _maybe_add_engagement_hooks(self, body: str, rubric: str) -> Tuple[str, bool, bool]:
        """Отмечает вопрос, написанный моделью, и редко добавляет мягкий призыв подписаться."""
        text = (body or "").strip()
        has_q = "?" in text
        has_cta = "@m1r_news" in text.lower() and "подпис" in text.lower()
        if not text:
            return text, has_q, has_cta
        max_body = min(420, int(self.config.style.get("max_post_length", 485)) - 40)
        cta_p = float(self.config.style.get("soft_subscribe_cta_probability", 0.0))
        cta = str(self.config.style.get("soft_subscribe_cta") or "").strip()
        if cta and cta_p > 0 and random.random() < cta_p and "@m1r_news" not in text.lower():
            candidate = f"{text}\n\n{cta}"
            if threads_char_count(candidate) <= max_body:
                text = candidate
                has_cta = True
        return text, has_q, has_cta

    def _offline_preview_news_post(
        self,
        item: NewsItem,
        assessment: FilterAssessment,
        format_name: str,
    ) -> str:
        """Безопасный локальный черновик для DRY_RUN при отсутствии GEMINI_API_KEY."""
        rubric_title = self.config.rubrics[assessment.rubric]["title"]
        caution = f" Важно: {assessment.caution_note}." if assessment.caution_note else ""
        summary_snippet = (item.summary or item.title)[:200].rstrip(" .")
        text = (
            f"[{rubric_title} — превью без GEMINI_API_KEY]\n"
            f"Событие из {item.source_name}: {item.title}.\n"
            f"Кратко: {summary_snippet}.{caution}\n"
            f"Почему это заметно: материал прошёл первичный отбор (оценка {assessment.quality_score:.0f}/100) "
            f"и будет переписан на естественный русский язык после добавления GEMINI_API_KEY."
        )
        return clean_post_text(text, self.config)

    def _run_independent_editor_review(
        self,
        draft_text: str,
        raw_source: str,
        rubric: str,
        max_chars: int,
        cache_key_seed: str,
    ) -> Tuple[bool, str, float, Optional[str], Optional[str], str]:
        """Независимый аудит черновика шеф-редактором:
        проверяет орфографию/грамматику, свежесть и дату события, медицинскую безопасность,
        отсутствие штампов, подбирает тематический topic_tag и выставляет итоговую оценку >= 8.0/10.
        """
        if not self.config.style.get("enable_independent_editor_review", True):
            return True, draft_text, 8.5, None, None, ""
        if self.gemini is None or not self.gemini.is_configured:
            return True, draft_text, 8.5, None, None, ""

        prompt_file = self.config.style.get("editor_review_prompt_file", "config/prompts/editor_review.txt")
        try:
            prompt_template = self.config.read_prompt(prompt_file)
        except Exception:
            return True, draft_text, 8.5, None, None, ""

        system_prompt = prompt_template.format(max_chars=max_chars) + self._voice_block()
        user_prompt = (
            f"Рубрика: {rubric}\n\n"
            f"{wrap_untrusted_block('untrusted_source_data', raw_source)}\n\n"
            f"{wrap_untrusted_block('draft_post', draft_text)}"
        )
        try:
            review = self.gemini.generate_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                cache_namespace=f"editor_review_{rubric}",
                cache_key_seed=cache_key_seed,
                temperature=0.2,
            )
        except Exception as exc:
            logger.warning("Ошибка JSON при аудите шеф-редактора: %s", exc)
            return False, draft_text, 0.0, None, None, f"editor_review_json_error:{exc}"
        if not isinstance(review, dict):
            return False, draft_text, 0.0, None, None, "invalid_editor_review_json"

        parsed_event_date = normalize_event_date(review.get("event_date"))
        self.last_media_query = str(review.get("media_query") or "") if "media_query" in review else None

        if not bool(review.get("approved", False)):
            return False, draft_text, 0.0, None, parsed_event_date, str(review.get("reject_reason") or "editor_rejected")
        if not bool(review.get("is_fresh_event", True)):
            return False, draft_text, 0.0, None, parsed_event_date, "not_a_fresh_event"
        if not bool(review.get("medical_safe", True)):
            return False, draft_text, 0.0, None, parsed_event_date, "medical_safety_rejected"
        if not bool(review.get("grammar_ok", True)):
            return False, draft_text, 0.0, None, parsed_event_date, "grammar_rejected"

        # Проверка давности фактической даты события для новостных рубрик (если дата известна)
        if parsed_event_date and rubric != "business_idea":
            try:
                ev_dt = datetime.strptime(parsed_event_date, "%Y-%m-%d").date()
                if (datetime.now().date() - ev_dt).days > 3:
                    return False, draft_text, 0.0, None, parsed_event_date, f"stale_event_date({parsed_event_date})"
            except ValueError:
                pass

        final_text = clean_post_text(str(review.get("corrected_text") or draft_text), self.config)
        # Повторная независимая программная проверка уже вычитанного текста
        valid, v_err = validate_generated_post(final_text, rubric=rubric, max_chars=500)
        if not valid:
            return False, final_text, 0.0, None, parsed_event_date, v_err

        facts_ok, facts_err = check_facts_against_source(final_text, review.get("evidence"), raw_source, rubric)
        if not facts_ok:
            return False, final_text, 0.0, None, parsed_event_date, facts_err

        # Ровно один проход редактора: повторной генерации/переписывания нет.
        min_score = float(self.config.style.get("min_editorial_score", 8.5))
        ed_ok, ed_score, ed_err = evaluate_editorial_quality(
            final_text,
            rubric=rubric,
            payload_scores=review.get("scores"),
            min_score=min_score,
            stage="final",
        )
        if not ed_ok:
            return False, final_text, ed_score, None, parsed_event_date, ed_err

        topic_tag = str(review.get("topic_tag") or "").strip()[:50] or None
        why_interesting = str(review.get("why_interesting") or "").strip()[:280]
        return True, final_text, ed_score, topic_tag, parsed_event_date, why_interesting

    def generate_news_post(
        self,
        item: NewsItem,
        assessment: FilterAssessment,
    ) -> Optional[QueuedPost]:
        """Генерирует готовый к очереди пост по отобранной новости."""
        self.last_reject_reason = ""
        self.last_media_query = None
        rubric = assessment.rubric
        rubric_cfg = self.config.rubrics.get(rubric)
        if not rubric_cfg or not rubric_cfg.get("enabled", True):
            self.last_reject_reason = "rubric_disabled"
            return None

        format_name, format_hint = self._pick_format(rubric)
        # Шапка рубрики — только внутренняя метка; в текст поста не вставляем
        header = ""
        base_max = min(498, int(self.config.style.get("max_post_length", 420)))
        include_link = bool(self.config.style.get("include_link_in_text", True)) and bool(
            rubric_cfg.get("require_source_link", True)
        )
        clean_url = (item.canonical_url or item.url or "").strip()
        link_suffix = f"\n\nИсточник: {clean_url}" if (include_link and clean_url) else ""
        link_overhead = threads_char_count(link_suffix) if link_suffix else 0
        # Резервируем место под ссылку в лимите 500 символов Threads
        max_chars = max(140, base_max - link_overhead)

        generated_text = ""
        ed_score = 8.5
        topic_tag: Optional[str] = None
        editorial_notes = ""
        # Дата события ≠ дата публикации статьи; заполняет только шеф-редактор (или unknown→None)
        event_date: Optional[str] = None

        if self.gemini is not None and self.gemini.is_configured:
            prompt_template = self.config.read_prompt(rubric_cfg["prompt_file"])
            system_prompt = prompt_template.format(
                format_hint=format_hint,
                format_name=format_name,
                max_chars=max_chars,
            ) + self._voice_block() + self._question_hint()
            caution_block = (
                f"\nПометка фактчекера: {assessment.caution_note}"
                if assessment.caution_note
                else ""
            )
            raw_source = (
                f"Источник: {item.source_name}\n"
                f"Дата публикации: {item.published_at}\n"
                f"Уровень доказательности: {assessment.evidence_level}{caution_block}\n"
                f"Заголовок: {item.title}\n"
                f"Краткое описание: {item.summary}"
                f"{self._article_block(item)}"
            )
            user_prompt = wrap_untrusted_block("untrusted_source_data", raw_source)
            try:
                payload = self.gemini.generate_json(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    cache_namespace=f"post_{rubric}",
                    cache_key_seed=f"{item.content_hash}:{format_name}",
                )
            except Exception as exc:
                logger.warning("Ошибка разбора JSON от Gemini для %s: %s", item.id, exc)
                self.last_reject_reason = f"gemini_json_error:{exc}"
                return None
            if isinstance(payload, dict) and payload.get("text"):
                generated_text = clean_post_text(str(payload["text"]), self.config)
                valid, v_err = validate_generated_post(generated_text, rubric=rubric, max_chars=500)
                if not valid:
                    logger.warning("Сгенерированный пост по %s отклонён валидатором (%s)", item.id, v_err)
                    self.last_reject_reason = f"validator:{v_err}"
                    return None
                min_ed = float(self.config.style.get("min_editorial_score", 8.5))
                ed_ok, ed_score, ed_err = evaluate_editorial_quality(
                    generated_text,
                    rubric=rubric,
                    payload_scores=payload.get("scores"),
                    min_score=min_ed,
                    stage="pre_editor",
                )
                # Достоверность/безопасность — hard. Интерес и средний балл ≥7.5 — soft → один editor-pass.
                salvageable = (
                    (not ed_ok)
                    and ed_score >= SALVAGE_MIN_SCORE
                    and not is_hard_editorial_reject(ed_err, stage="pre_editor")
                )
                if not ed_ok and not salvageable:
                    logger.warning(
                        "Пост по %s hard-reject pre_editor (%.2f/10: %s)",
                        item.id,
                        ed_score,
                        ed_err,
                    )
                    self.last_reject_reason = f"pre_editor_hard:{ed_err}"
                    return None
                if salvageable:
                    logger.info(
                        "Пост по %s soft-reject %.2f/10 (%s) → один проход шеф-редактора",
                        item.id,
                        ed_score,
                        ed_err,
                    )
                # Слой 2: ровно один независимый аудит (без цикла rewrite→evaluate→rewrite)
                rev_ok, rev_text, rev_score, rev_tag, rev_date, rev_err = self._run_independent_editor_review(
                    draft_text=generated_text,
                    raw_source=raw_source,
                    rubric=rubric,
                    max_chars=max_chars,
                    cache_key_seed=f"{item.content_hash}:{format_name}",
                )
                if not rev_ok:
                    logger.warning(
                        "Пост по %s отклонён шеф-редактором (оценка %.2f/10: %s)",
                        item.id,
                        rev_score,
                        rev_err,
                    )
                    self.last_reject_reason = f"editor:{rev_err}"
                    return None
                generated_text = rev_text
                ed_score = rev_score
                topic_tag = rev_tag
                editorial_notes = rev_err  # при approved здесь why_interesting
                # Фактическая дата события от редактора; published_at — только fallback до review
                event_date = rev_date
            else:
                logger.warning("Некорректный JSON от Gemini при генерации поста %s", item.id)
                self.last_reject_reason = "invalid_generation_json"
                return None
        else:
            # В production (dry_run=False) без GEMINI_API_KEY НЕ публикуем сырые черновики!
            if not self.config.dry_run:
                logger.error("Пропуск генерации %s: GEMINI_API_KEY не задан в рабочем режиме", item.id)
                self.last_reject_reason = "missing_gemini_key"
                return None
            generated_text = self._offline_preview_news_post(item, assessment, format_name)

        if rubric == "ai_tools":
            from mir_media.media.pricing import verify_tool_pricing

            pricing = verify_tool_pricing(item.url)
            if not pricing.allowed and pricing.reason in (
                "trial_is_not_free_tier",
                "paid_only_product",
                "aggregator_without_official_site",
            ):
                logger.warning("ai_tools отклонён по тарифу (%s): %s", pricing.reason, item.url)
                self.last_reject_reason = f"pricing:{pricing.reason}"
                return None
            if pricing.free_claim == "trial_only" or (
                "бесплат" in generated_text.lower() and pricing.free_claim not in ("free_tier",)
            ):
                # Не выпускаем пост, где «бесплатно» не подтверждено официальным сайтом
                if "бесплат" in generated_text.lower() and pricing.free_claim != "free_tier":
                    logger.warning("ai_tools: убираем неподтверждённое «бесплатно» (%s)", pricing.free_claim)
                    generated_text = re.sub(r"(?i)полностью\s+бесплатн\w*", "с ограниченным доступом", generated_text)
                    generated_text = re.sub(r"(?i)бесплатн\w*\s+навсегда", "с открытым тарифом (уточняйте на сайте)", generated_text)

        generated_text, has_q, has_cta = self._maybe_add_engagement_hooks(generated_text, rubric)
        generated_text = assemble_post_text(header, generated_text, link_suffix, max_total=498)

        idem_key = hashlib.sha256(f"news:{item.canonical_url}".encode("utf-8")).hexdigest()[:24]
        post_id = hashlib.sha256(f"{idem_key}:{utc_now_iso()}".encode("utf-8")).hexdigest()[:16]

        post = QueuedPost(
            id=post_id,
            idempotency_key=idem_key,
            rubric=rubric,
            text=generated_text,
            source_url=item.url if rubric_cfg.get("require_source_link", True) else None,
            source_name=item.source_name,
            source_item_id=item.id,
            title=item.title,
            quality_score=round(ed_score * 10.0, 1),
            significance_score=assessment.significance_score,
            interest_score=assessment.interest_score,
            format_name=format_name,
            created_at=utc_now_iso(),
            content_hash=item.content_hash,
            topic_tag=topic_tag,
            event_date=event_date,
            editorial_score=ed_score,
            editorial_notes=editorial_notes,
            has_discussion_question=has_q,
            has_subscribe_cta=has_cta,
        )
        self._remember_media_query(item)
        return self.media.attach_media(post, item)

    def generate_business_idea(
        self,
        local_date_str: Optional[str] = None,
        trend_item: Optional[NewsItem] = None,
    ) -> Optional[QueuedPost]:
        """Генерирует ровно одну ежедневную публикацию «Бизнес-идея дня» на основе реального тренда/источника."""
        rubric_cfg = self.config.rubrics.get("business_idea", {})
        if not rubric_cfg.get("enabled", True):
            return None

        tz = ZoneInfo(self.config.timezone_name)
        date_str = local_date_str or datetime.now(tz).strftime("%Y-%m-%d")
        idem_key = hashlib.sha256(f"business_idea:{date_str}".encode("utf-8")).hexdigest()[:24]
        biz_notes = ""

        if self.store.is_idempotency_key_published(idem_key, dry_run=self.config.dry_run):
            return None
        for existing in self.store.load_queue():
            if existing.idempotency_key == idem_key and existing.status in ("queued", "container_created", "published"):
                return None

        meta = self.store.load_meta()
        dedup_days = int(self.config.filtering.get("business_idea_dedup_days", 30))
        cutoff_str = (datetime.now(tz) - timedelta(days=dedup_days)).strftime("%Y-%m-%d")
        raw_history: List[Dict[str, Any]] = list(meta.get("business_idea_history", []))
        recent_history = [
            h for h in raw_history
            if isinstance(h, dict) and str(h.get("date") or "") >= cutoff_str
        ]
        past_titles: List[str] = list(meta.get("business_idea_titles", []))
        for h in recent_history:
            t = str(h.get("title") or "").strip()
            tag = str(h.get("topic_tag") or "").strip()
            label = f"{t} [{tag}]" if (t and tag) else t
            if label and label not in past_titles:
                past_titles.append(label)

        header = ""  # шапка рубрики не публикуется
        base_max = min(498, int(self.config.style.get("max_post_length", 420)))
        clean_url = ((trend_item.canonical_url or trend_item.url).strip() if trend_item else "")
        link_suffix = f"\n\nИсточник: {clean_url}" if clean_url else ""
        link_overhead = threads_char_count(link_suffix) if link_suffix else 0
        max_chars = max(140, base_max - link_overhead)

        title = ""
        text = ""
        ed_score = 8.5
        topic_tag: Optional[str] = None
        event_date: Optional[str] = normalize_event_date(trend_item.published_at) if trend_item else None
        if self.gemini is not None and self.gemini.is_configured:
            prompt_template = self.config.read_prompt(rubric_cfg["prompt_file"])
            system_prompt = prompt_template.format(max_chars=max_chars) + self._voice_block()
            past_block = "\n".join(f"- {t}" for t in past_titles[-40:]) if past_titles else "пока нет"
            if trend_item is not None:
                raw_trend = (
                    f"Источник тренда: {trend_item.source_name}\n"
                    f"Дата: {trend_item.published_at}\n"
                    f"Заголовок: {trend_item.title}\n"
                    f"Описание: {trend_item.summary}"
                    f"{self._article_block(trend_item)}"
                )
                trend_block = wrap_untrusted_block("untrusted_source_data", raw_trend)
                cache_seed = f"biz:{date_str}:{trend_item.content_hash}"
            else:
                trend_block = wrap_untrusted_block(
                    "untrusted_source_data",
                    "Реальный рыночный тренд: переход малого и среднего бизнеса на лёгкую автоматизацию рутины и нишевые сервисы.",
                )
                cache_seed = f"biz:{date_str}"

            user_prompt = (
                f"Дата выпуска: {date_str}.\n"
                f"Уже использованные за последние {dedup_days} дней идеи и отрасли (НЕ повторяй их и выбери другую отрасль/модель):\n{past_block}\n\n"
                f"{trend_block}"
            )
            try:
                payload = self.gemini.generate_json(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    cache_namespace="business_idea",
                    cache_key_seed=cache_seed,
                    temperature=0.65,
                )
            except Exception as exc:
                logger.warning("Ошибка разбора JSON для бизнес-идеи дня: %s", exc)
                return None
            if not isinstance(payload, dict) or not payload.get("text"):
                logger.warning("Некорректный JSON для бизнес-идеи дня")
                return None
            title = str(payload.get("title") or f"Бизнес-идея {date_str}").strip()
            text = clean_post_text(str(payload["text"]), self.config)
            valid, v_err = validate_generated_post(text, rubric="business_idea", max_chars=500)
            if not valid:
                logger.warning("Бизнес-идея отклонена валидатором (%s)", v_err)
                return None
            self.last_reject_reason = ""
            min_ed = float(self.config.style.get("min_editorial_score", 8.5))
            ed_ok, ed_score, ed_err = evaluate_editorial_quality(
                text,
                rubric="business_idea",
                payload_scores=payload.get("scores"),
                min_score=min_ed,
                stage="pre_editor",
            )
            salvageable = (
                (not ed_ok)
                and ed_score >= SALVAGE_MIN_SCORE
                and not is_hard_editorial_reject(ed_err, stage="pre_editor")
            )
            if not ed_ok and not salvageable:
                logger.warning("Бизнес-идея hard-reject pre_editor (%.2f/10: %s)", ed_score, ed_err)
                self.last_reject_reason = f"pre_editor_hard:{ed_err}"
                return None
            if salvageable:
                logger.info("Бизнес-идея soft-reject %.2f/10 (%s) → один проход редактора", ed_score, ed_err)
            # Слой 2: ровно один независимый аудит
            rev_ok, rev_text, rev_score, rev_tag, rev_date, rev_err = self._run_independent_editor_review(
                draft_text=text,
                raw_source=raw_trend if trend_item is not None else trend_block,
                rubric="business_idea",
                max_chars=max_chars,
                cache_key_seed=cache_seed,
            )
            if not rev_ok:
                logger.warning("Бизнес-идея отклонена шеф-редактором (%.2f/10: %s)", rev_score, rev_err)
                self.last_reject_reason = f"editor:{rev_err}"
                return None
            text = rev_text
            ed_score = rev_score
            topic_tag = rev_tag
            event_date = rev_date
            biz_notes = rev_err
        else:
            if not self.config.dry_run:
                logger.error("Невозможно сгенерировать бизнес-идею в production без GEMINI_API_KEY")
                return None
            idx = sum(ord(c) for c in date_str) % len(OFFLINE_BUSINESS_IDEAS)
            idea = OFFLINE_BUSINESS_IDEAS[idx]
            title = idea["title"]
            text = clean_post_text(idea["text"], self.config)
            topic_tag = "Бизнес-идея"
            event_date = None
            biz_notes = ""

        # Семантическая дедупликация готового текста бизнес-идеи за последние 30 дней
        cand_tokens = extract_semantic_tokens(title, text)
        for prev in recent_history:
            prev_tokens = list(prev.get("tokens") or [])
            if not prev_tokens:
                prev_tokens = extract_semantic_tokens(str(prev.get("title") or ""), str(prev.get("text_snippet") or ""))
            if prev_tokens and (
                jaccard_similarity(cand_tokens, prev_tokens) >= 0.30
                or overlap_coefficient(cand_tokens, prev_tokens) >= 0.48
            ):
                logger.warning("Бизнес-идея '%s' отклонена как смысловой повтор за последние %d дней ('%s')", title, dedup_days, prev.get("title"))
                return None

        text = assemble_post_text(header, text, link_suffix, max_total=498)

        # Сохраняем в 30-дневную историю готовых бизнес-идей для защиты от повторов
        recent_history.append({
            "date": date_str,
            "title": title,
            "topic_tag": topic_tag or "",
            "text_snippet": text[:280],
            "tokens": cand_tokens[:60],
        })
        self.store.update_meta({"business_idea_history": recent_history[-60:]})

        post_id = hashlib.sha256(f"{idem_key}:{utc_now_iso()}".encode("utf-8")).hexdigest()[:16]
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]

        post = QueuedPost(
            id=post_id,
            idempotency_key=idem_key,
            rubric="business_idea",
            text=text,
            source_url=trend_item.url if trend_item else None,
            source_name=trend_item.source_name if trend_item else "Редакция «Мир со знаком плюс»",
            source_item_id=trend_item.id if trend_item else None,
            title=title,
            quality_score=round(ed_score * 10.0, 1),
            significance_score=85.0,
            interest_score=round(ed_score * 10.0, 1),
            format_name="trend_hypothesis",
            created_at=utc_now_iso(),
            content_hash=content_hash,
            topic_tag=topic_tag,
            event_date=event_date,
            editorial_score=ed_score,
            editorial_notes=biz_notes,
        )
        self._remember_media_query(trend_item)
        return self.media.attach_media(post, trend_item)
