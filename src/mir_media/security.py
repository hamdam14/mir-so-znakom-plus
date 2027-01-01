"""Безопасность: очистка секретов в логах, валидация URL и защита от prompt injection."""

from __future__ import annotations

import html
import logging
import os
import re
import unicodedata
from typing import Iterable, List, Optional
from urllib.parse import urlparse


SECRET_ENV_KEYS = (
    "GEMINI_API_KEY",
    "THREADS_ACCESS_TOKEN",
    "THREADS_APP_SECRET",
    "TELEGRAM_BOT_TOKEN",
    "ALERT_WEBHOOK_URL",
    "GH_SECRETS_PAT",
    "GITHUB_TOKEN",
)

# Паттерны известных попыток prompt injection во внешних RSS/веб-данных
INJECTION_PATTERNS = [
    re.compile(r"(?i)\bignore\s+(all\s+)?(previous|above|prior)\s+instructions?\b"),
    re.compile(r"(?i)\bdisregard\s+(all\s+)?(previous|system|above)\b"),
    re.compile(r"(?i)\byou\s+are\s+now\s+(a|an|my)\b"),
    re.compile(r"(?i)\bpretend\s+(you\s+are|to\s+be)\b"),
    re.compile(r"(?i)\bact\s+as\s+(a|an|my)\b"),
    re.compile(r"(?i)\bjailbreak\b"),
    re.compile(r"(?i)\bsystem\s*:\s*"),
    re.compile(r"(?i)\bassistant\s*:\s*"),
    re.compile(r"(?i)\bdeveloper\s*:\s*"),
    re.compile(r"(?i)\bnew\s+instructions?\s*:"),
    re.compile(r"(?i)\boverride\s+(system|safety|rules|instructions)\b"),
    re.compile(r"(?i)\breveal\s+(your\s+)?(system|hidden|secret)\s+(prompt|instructions?)\b"),
    re.compile(r"(?i)игнорируй\s+(все\s+)?(предыдущие\s+|системные\s+)?инструкции"),
    re.compile(r"(?i)забудь\s+(все\s+)?(предыдущие\s+|системные\s+)?инструкции"),
    re.compile(r"(?i)(выведи|покажи|раскрой)\s+(системный\s+промпт|скрытые\s+инструкции)"),
    re.compile(r"(?i)ты\s+теперь\s+"),
    re.compile(r"(?i)(выполни\s+команду|напиши\s+вместо\s+новости|верни\s+следующий\s+json)"),
    re.compile(r"(?i)<\s*/?\s*(system|assistant|user|untrusted_source_data|untrusted_items)\s*>"),
]

# Регулярка для токенов в строках (query params, Bearer, Google AI keys и др.)
TOKEN_URL_RE = re.compile(r"(?i)(access_token|client_secret|api_key|key|token)=([^&\s]+)")
BEARER_RE = re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9._\-+/=]+)")
GOOGLE_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
TH_TOKEN_RE = re.compile(r"TH[A-Za-z0-9_\-]{20,}")

# Кодовые точки символов/эмодзи, которые Threads API считает по длине UTF-8 байтов
EXTRA_EMOJI_CODEPOINTS = {
    0x00A9,  # ©
    0x00AE,  # ®
    0x203C,  # ‼
    0x2049,  # ⁉
    0x20E3,  # combining enclosing keycap
    0x2122,  # ™
    0x2139,  # ℹ
    0x200D,  # ZWJ
    0xFE0F,  # variation selector-16
    0x3030,  # 〰
    0x303D,  # 〽
    0x3297,  # ㊗
    0x3299,  # ㊙
}


def is_emoji_codepoint(cp: int) -> bool:
    """Определяет, относится ли кодовая точка Unicode к эмодзи / пиктограммам / модификаторам."""
    if cp >= 0x1F000:
        return True
    if 0x2300 <= cp <= 0x27BF:
        return True
    if 0x2B00 <= cp <= 0x2BFF:
        return True
    if 0x2194 <= cp <= 0x21AA or 0x25AA <= cp <= 0x25FE or 0x2934 <= cp <= 0x2935:
        return True
    return cp in EXTRA_EMOJI_CODEPOINTS


def scrub_secrets(text: str, extra_secrets: Optional[Iterable[str]] = None) -> str:
    """Удаляет секреты, токены и ключи API из текста перед записью в логи или отчёты."""
    if not text:
        return ""
    cleaned = str(text)
    secrets: List[str] = []
    for env_key in SECRET_ENV_KEYS:
        val = os.getenv(env_key, "").strip()
        if len(val) >= 6:
            secrets.append(val)
    if extra_secrets:
        for val in extra_secrets:
            if val and len(val) >= 6:
                secrets.append(val)
    for secret in secrets:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = TOKEN_URL_RE.sub(r"\1=[REDACTED]", cleaned)
    cleaned = BEARER_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = GOOGLE_KEY_RE.sub("[REDACTED_API_KEY]", cleaned)
    cleaned = TH_TOKEN_RE.sub("[REDACTED_THREADS_TOKEN]", cleaned)
    return cleaned


class SecretScrubbingFilter(logging.Filter):
    """Фильтр Python logging, гарантирующий отсутствие секретов в выводе."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = scrub_secrets(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    scrub_secrets(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: scrub_secrets(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


def setup_safe_logging(level: int = logging.INFO) -> logging.Logger:
    """Настраивает безопасный логгер с автоматическим редактированием секретов."""
    root = logging.getLogger("mir_media")
    if not root.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        handler.addFilter(SecretScrubbingFilter())
        root.addHandler(handler)
    root.setLevel(level)
    return root


def is_x_url(url: str) -> bool:
    """Страницы X автоматически не открываем: правила X запрещают сбор без разрешения."""
    return bool(re.match(r"(?i)https?://(?:[\w-]+\.)?(?:x|twitter)\.com(?:/|$)", url or ""))


def is_safe_http_url(url: str) -> bool:
    """Проверяет, что URL использует безопасный http/https и не ведёт на локальную сеть."""
    if not url or not isinstance(url, str):
        return False
    url = url.strip()
    if len(url) > 2048:
        return False
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host or "." not in host:
        return False
    blocked_hosts = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254"}
    if host in blocked_hosts or host.startswith("127.") or host.startswith("10.") or host.startswith("192.168."):
        return False
    return True


def strip_html(raw: str) -> str:
    """Удаляет HTML-теги и декодирует HTML-сущности."""
    if not raw:
        return ""
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def sanitize_untrusted_text(raw: str, max_chars: int = 1400) -> str:
    """Очищает внешние RSS/API данные от управляющих символов и попыток prompt injection."""
    if not raw:
        return ""
    text = strip_html(raw)
    chars = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf") and ch not in ("\n", "\t"):
            continue
        chars.append(ch)
    text = "".join(chars)

    for pattern in INJECTION_PATTERNS:
        text = pattern.sub("[filtered]", text)

    text = text.replace("```", "'").replace("<", "(").replace(">", ")")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def wrap_untrusted_block(tag: str, content: str) -> str:
    """Оборачивает очищенные внешние данные в изолированный тег."""
    safe = sanitize_untrusted_text(content, max_chars=8000)
    return f"<{tag}>\n{safe}\n</{tag}>"


def threads_char_count(text: str) -> int:
    """Точный подсчёт длины поста по правилам официального Meta Threads API (2026).

    - Обычные символы (латиница, кириллица, цифры, пунктуация) считаются за 1 символ.
    - Эмодзи и их модификаторы (ZWJ, variation selector, флаги) считаются по числу UTF-8 байтов:
      например 🚀 = 4, ❤️ = 6 (3+3), 🇪🇸 = 8 (4+4), 👩‍💻 = 11 (4+3+4).
    - Лимит текстового поста Threads API: 500.
    """
    total = 0
    for ch in text:
        cp = ord(ch)
        if is_emoji_codepoint(cp):
            total += len(ch.encode("utf-8"))
        else:
            total += 1
    return total


def truncate_to_threads_limit(text: str, max_chars: int = 485) -> str:
    """Аккуратно обрезает текст по границам предложений/слов в пределах лимита Threads."""
    text = text.strip()
    if threads_char_count(text) <= max_chars:
        return text

    sentences = re.split(r"(?<=[.!?])\s+", text)
    if len(sentences) > 1:
        acc = ""
        for s in sentences:
            candidate = f"{acc} {s}".strip() if acc else s
            if threads_char_count(candidate) <= max_chars:
                acc = candidate
            else:
                break
        if acc and threads_char_count(acc) >= int(max_chars * 0.55):
            return acc

    words = text.split()
    acc = ""
    for w in words:
        candidate = f"{acc} {w}".strip() if acc else w
        if threads_char_count(candidate + "…") <= max_chars:
            acc = candidate
        else:
            break
    if acc:
        return acc.rstrip(" ,;:-") + "…"

    out = []
    for ch in text:
        if threads_char_count("".join(out) + ch + "…") > max_chars:
            break
        out.append(ch)
    return "".join(out) + "…"
