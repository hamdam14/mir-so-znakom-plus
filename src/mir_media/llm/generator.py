"""Генерация русскоязычных постов для Threads по 4 рубрикам + контроль качества текста."""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from mir_media.config import AppConfig
from mir_media.llm.gemini_client import GeminiClient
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
    "how_it_works": "простое объяснение принципа работы технологии на бытовом примере",
    "future_shift": "наблюдение о том, как эта разработка способна изменить отрасль в ближайшие годы",
    "problem_solution": "сначала конкретная проблема, затем как новое решение помогает с ней справиться",
    "micro_breakdown": "2–3 чётких тезиса: что сделали, чем отличается от аналогов, на какой стадии",
    "practical_takeaway": "максимум практики: что это за инструмент/обновление и какую задачу экономит",
    "release_brief": "лаконичный разбор релиза: главное нововведение и кому стоит попробовать",
    "workflow_change": "как это упрощает повседневную работу, учёбу или вайбкодинг",
    "open_source_spotlight": "обзор открытого проекта/модели: что умеет и почему к нему приковано внимание",
    "structured_hypothesis": "структурированная карточка бизнес-гипотезы с 6 обязательными блоками",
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

GENERIC_CTA_RE = re.compile(
    r"(?i)(ставьте\s+лайк|подписывайтесь\s+на\s+канал|пишите\s+в\s+комментариях|делитесь\s+с\s+друзьями|жмите\s+сердечко)[^.!?\n]*[.!?]?"
)


# Встроенный банк проверенных качественных гипотез-резервов (используется ТОЛЬКО в DRY_RUN без GEMINI_API_KEY)
OFFLINE_BUSINESS_IDEAS: List[Dict[str, str]] = [
    {
        "title": "Микросервис автосводки рабочих переписок для малых команд",
        "text": (
            "Бизнес-идея дня (гипотеза): «Короткий итог дня» для команд в Telegram.\n"
            "Проблема: важные договорённости тонут в сотнях сообщений.\n"
            "Аудитория: малый бизнес, студии и фриланс-команды до 15 человек.\n"
            "MVP: бот на Python + бесплатный LLM API, который раз в сутки присылает список решений и задач.\n"
            "Монетизация: подписка за рабочий чат после бесплатного теста.\n"
            "Сложность: низкая — прототип собирается за выходные."
        ),
    },
    {
        "title": "Автопроверка карточек товаров на ошибки перед публикацией",
        "text": (
            "Бизнес-идея дня (гипотеза): валидатор карточек для продавцов на маркетплейсах.\n"
            "Проблема: опечатки, пустые поля и несоответствие требованиям режут показы.\n"
            "Аудитория: начинающие селлеры и небольшие магазины.\n"
            "MVP: веб-форма загрузки CSV/таблицы + чек-лист правил и ИИ-подсказки по тексту.\n"
            "Монетизация: разовая оплата за пакет проверок или помесячный доступ.\n"
            "Сложность: низкая — не нужен сложный бэкенд, важно проверить спрос у 10–15 продавцов."
        ),
    },
    {
        "title": "Конструктор коротких голосовых инструкций для онбординга сотрудников",
        "text": (
            "Бизнес-идея дня (гипотеза): превращение голосовых заметок руководителя в базу знаний.\n"
            "Проблема: в малом бизнесе нет времени писать регламенты, и новичков каждый раз учат заново.\n"
            "Аудитория: владельцы кофеен, клиник, сервисов и онлайн-школ.\n"
            "MVP: бот принимает голосовое, расшифровывает и оформляет пошаговую памятку с чек-листом.\n"
            "Монетизация: подписка для команды с лимитом на число инструкций.\n"
            "Сложность: средняя — легко собрать прототип, сложнее донести ценность до бизнеса."
        ),
    },
]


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

    max_len = min(500, int(config.style.get("max_post_length", 490)))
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
        required_hints = [
            ("проблем", "боль", "задач"),
            ("аудитор", "кому", "клиент", "для "),
            ("mvp", "минимальн", "прототип"),
            ("монетиз", "подписк", "оплат"),
            ("сложност", "запуск"),
        ]
        lower = text.lower()
        missing = sum(1 for group in required_hints if not any(w in lower for w in group))
        if missing >= 2:
            return False, f"business_idea_missing_sections({missing})"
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

    def generate_news_post(
        self,
        item: NewsItem,
        assessment: FilterAssessment,
    ) -> Optional[QueuedPost]:
        """Генерирует готовый к очереди пост по отобранной новости."""
        rubric = assessment.rubric
        rubric_cfg = self.config.rubrics.get(rubric)
        if not rubric_cfg or not rubric_cfg.get("enabled", True):
            return None

        format_name, format_hint = self._pick_format(rubric)
        base_max = min(495, int(self.config.style.get("max_post_length", 485)))
        include_link = bool(self.config.style.get("include_link_in_text", True)) and bool(
            rubric_cfg.get("require_source_link", True)
        )
        clean_url = (item.canonical_url or item.url or "").strip()
        link_suffix = f"\n\nИсточник: {clean_url}" if (include_link and clean_url) else ""
        # Резервируем точное место под ссылку, чтобы она гарантированно поместилась в лимит 500 символов
        max_chars = max(180, base_max - len(link_suffix)) if link_suffix else base_max

        generated_text = ""
        if self.gemini is not None and self.gemini.is_configured:
            prompt_template = self.config.read_prompt(rubric_cfg["prompt_file"])
            system_prompt = prompt_template.format(
                format_hint=format_hint,
                format_name=format_name,
                max_chars=max_chars,
            )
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
            )
            user_prompt = wrap_untrusted_block("untrusted_source_data", raw_source)
            payload = self.gemini.generate_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                cache_namespace=f"post_{rubric}",
                cache_key_seed=f"{item.content_hash}:{format_name}",
            )
            if isinstance(payload, dict) and payload.get("text"):
                generated_text = clean_post_text(str(payload["text"]), self.config)
                valid, v_err = validate_generated_post(generated_text, rubric=rubric, max_chars=500)
                if not valid:
                    logger.warning("Сгенерированный пост по %s отклонён валидатором (%s)", item.id, v_err)
                    return None
            else:
                logger.warning("Некорректный JSON от Gemini при генерации поста %s", item.id)
                return None
        else:
            # В production (dry_run=False) без GEMINI_API_KEY НЕ публикуем сырые черновики!
            if not self.config.dry_run:
                logger.error("Пропуск генерации %s: GEMINI_API_KEY не задан в рабочем режиме", item.id)
                return None
            generated_text = self._offline_preview_news_post(item, assessment, format_name)

        if link_suffix:
            # Если в тексте уже нет самой ссылки — гарантированно добавляем её, при необходимости аккуратно сократив основной текст
            if clean_url not in generated_text:
                allowed_body = 495 - threads_char_count(link_suffix)
                if allowed_body >= 80:
                    if threads_char_count(generated_text) > allowed_body:
                        generated_text = truncate_to_threads_limit(generated_text, max_chars=allowed_body)
                    generated_text = f"{generated_text}{link_suffix}"

        idem_key = hashlib.sha256(f"news:{item.canonical_url}".encode("utf-8")).hexdigest()[:24]
        post_id = hashlib.sha256(f"{idem_key}:{utc_now_iso()}".encode("utf-8")).hexdigest()[:16]

        return QueuedPost(
            id=post_id,
            idempotency_key=idem_key,
            rubric=rubric,
            text=generated_text,
            source_url=item.url if rubric_cfg.get("require_source_link", True) else None,
            source_name=item.source_name,
            source_item_id=item.id,
            title=item.title,
            quality_score=assessment.quality_score,
            significance_score=assessment.significance_score,
            interest_score=assessment.interest_score,
            format_name=format_name,
            created_at=utc_now_iso(),
            content_hash=item.content_hash,
        )

    def generate_business_idea(self, local_date_str: Optional[str] = None) -> Optional[QueuedPost]:
        """Генерирует ровно одну ежедневную публикацию «Бизнес-идея дня»."""
        rubric_cfg = self.config.rubrics.get("business_idea", {})
        if not rubric_cfg.get("enabled", True):
            return None

        tz = ZoneInfo(self.config.timezone_name)
        date_str = local_date_str or datetime.now(tz).strftime("%Y-%m-%d")
        idem_key = hashlib.sha256(f"business_idea:{date_str}".encode("utf-8")).hexdigest()[:24]

        if self.store.is_idempotency_key_published(idem_key, dry_run=self.config.dry_run):
            return None
        for existing in self.store.load_queue():
            if existing.idempotency_key == idem_key and existing.status in ("queued", "container_created", "published"):
                return None

        meta = self.store.load_meta()
        past_titles: List[str] = list(meta.get("business_idea_titles", []))
        max_chars = min(490, int(self.config.style.get("max_post_length", 490)))

        title = ""
        text = ""
        if self.gemini is not None and self.gemini.is_configured:
            prompt_template = self.config.read_prompt(rubric_cfg["prompt_file"])
            system_prompt = prompt_template.format(max_chars=max_chars)
            past_block = "\n".join(f"- {t}" for t in past_titles[-40:]) if past_titles else "пока нет"
            user_prompt = (
                f"Дата выпуска: {date_str}.\n"
                f"Уже использованные ранее идеи (НЕ повторяй их):\n{past_block}\n"
                f"Придумай новую свежую гипотезу цифрового продукта, микросервиса, автоматизации или ИИ-инструмента."
            )
            payload = self.gemini.generate_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                cache_namespace="business_idea",
                cache_key_seed=f"biz:{date_str}",
                temperature=0.75,
            )
            if not isinstance(payload, dict) or not payload.get("text"):
                logger.warning("Некорректный JSON для бизнес-идеи дня")
                return None
            title = str(payload.get("title") or f"Бизнес-идея {date_str}").strip()
            text = clean_post_text(str(payload["text"]), self.config)
            valid, v_err = validate_generated_post(text, rubric="business_idea", max_chars=500)
            if not valid:
                logger.warning("Бизнес-идея отклонена валидатором (%s)", v_err)
                return None
        else:
            if not self.config.dry_run:
                logger.error("Невозможно сгенерировать бизнес-идею в production без GEMINI_API_KEY")
                return None
            # Выбираем неиспользованную идею из встроенного качественного резерва для DRY_RUN
            idx = sum(ord(c) for c in date_str) % len(OFFLINE_BUSINESS_IDEAS)
            idea = OFFLINE_BUSINESS_IDEAS[idx]
            title = idea["title"]
            text = clean_post_text(idea["text"], self.config)

        post_id = hashlib.sha256(f"{idem_key}:{utc_now_iso()}".encode("utf-8")).hexdigest()[:16]
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]

        return QueuedPost(
            id=post_id,
            idempotency_key=idem_key,
            rubric="business_idea",
            text=text,
            source_url=None,
            source_name="Редакция «Мир со знаком плюс»",
            source_item_id=None,
            title=title,
            quality_score=92.0,
            significance_score=85.0,
            interest_score=92.0,
            format_name="structured_hypothesis",
            created_at=utc_now_iso(),
            content_hash=content_hash,
        )
