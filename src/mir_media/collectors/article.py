"""Дочитывание статьи первоисточника: в RSS обычно одна-две фразы, деталей для живого поста мало."""

from __future__ import annotations

import html as html_lib
import logging
import re
from typing import Optional

import requests

from mir_media.security import is_safe_http_url, is_x_url, strip_html

logger = logging.getLogger("mir_media.collectors.article")

USER_AGENT = "MirSoZnakomPlusBot/2.0 (+https://github.com/hamdam14/mir-so-znakom-plus)"
MAX_HTML_BYTES = 3_000_000
MIN_ARTICLE_CHARS = 300

DROP_BLOCK_RE = re.compile(
    r"(?is)<(script|style|noscript|nav|header|footer|aside|form|figure|svg|iframe)\b[^>]*>.*?</\1>"
)
ARTICLE_RE = re.compile(r"(?is)<article\b[^>]*>(.*?)</article>")
MAIN_RE = re.compile(r"(?is)<main\b[^>]*>(.*?)</main>")
PARAGRAPH_RE = re.compile(r"(?is)<p\b[^>]*>(.*?)</p>")
NOISE_RE = re.compile(
    r"(?i)(cookie|subscribe|sign up|newsletter|affiliate|all rights reserved|appeared first on|"
    r"share this|read more:|read next|more on |javascript|privacy policy|terms of (use|service)|"
    r"подпис(ывай|ат|к)|читайте также|все права защищены|на правах рекламы|реклама\b)"
)


def _paragraphs(fragment: str) -> str:
    out = []
    for match in PARAGRAPH_RE.finditer(fragment):
        text = re.sub(r"\s+", " ", html_lib.unescape(strip_html(match.group(1)))).strip()
        if len(text) < 40 or (len(text) < 220 and NOISE_RE.search(text)) or text in out:
            continue
        out.append(text)
    return " ".join(out)


def extract_article_body(page_html: str) -> str:
    """Собирает абзацы статьи без меню, подписок и подвала."""
    page = DROP_BLOCK_RE.sub(" ", page_html or "")
    for pattern in (ARTICLE_RE, MAIN_RE):
        best = max((_paragraphs(m.group(1)) for m in pattern.finditer(page)), key=len, default="")
        if len(best) >= MIN_ARTICLE_CHARS:
            return best
    return _paragraphs(page)


def fetch_article_body(
    url: str,
    max_chars: int = 4000,
    timeout: int = 12,
    session: Optional[requests.Session] = None,
) -> str:
    """Возвращает текст статьи или пустую строку. Платный доступ и блокировки не обходим."""
    if not is_safe_http_url(url) or is_x_url(url):
        return ""
    try:
        with (session or requests).get(
            url, timeout=timeout, headers={"User-Agent": USER_AGENT}, stream=True
        ) as resp:
            if resp.status_code != 200 or not is_safe_http_url(resp.url):
                return ""
            if "html" not in str(resp.headers.get("Content-Type") or "").lower():
                return ""
            raw = b""
            for chunk in resp.iter_content(65536):
                raw += chunk
                if len(raw) >= MAX_HTML_BYTES:
                    break
            header = str(resp.headers.get("Content-Type") or "").lower()
            encoding = resp.encoding if "charset" in header else "utf-8"
        body = extract_article_body(raw.decode(encoding or "utf-8", errors="replace"))
    except (requests.RequestException, LookupError) as exc:
        logger.info("Статья не дочитана (%s): %s", type(exc).__name__, url)
        return ""
    if len(body) < MIN_ARTICLE_CHARS:
        return ""
    if len(body) > max_chars:
        cut = body.rfind(". ", 0, max_chars)
        body = body[: cut + 1] if cut > max_chars // 2 else body[:max_chars]
    return body
