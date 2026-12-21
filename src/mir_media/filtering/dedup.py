"""Канонизация URL, точная и смысловая дедупликация новостей."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from mir_media.models import NewsItem


TRACKING_QUERY_PREFIXES = (
    "utm_",
    "fbclid",
    "gclid",
    "mc_",
    "ref",
    "source",
    "campaign",
    "yclid",
    "spm",
)

STOPWORDS: Set[str] = {
    # EN
    "the", "and", "for", "that", "with", "from", "this", "have", "are", "was", "were",
    "will", "into", "about", "after", "over", "more", "than", "their", "they", "them",
    "your", "our", "out", "new", "how", "why", "what", "when", "where", "who", "could",
    "would", "should", "can", "may", "might", "has", "had", "not", "but", "all", "its",
    "you", "says", "said", "study", "news", "report", "using", "now", "just", "first",
    # RU
    "что", "как", "для", "при", "или", "это", "все", "его", "она", "они", "так", "уже",
    "без", "над", "под", "про", "из", "от", "до", "на", "по", "за", "не", "но", "да",
    "быть", "может", "могут", "новый", "новая", "новое", "новые", "стало", "стали",
}

WORD_RE = re.compile(r"[a-zа-яё0-9]{3,}", re.IGNORECASE)


def canonicalize_url(url: str) -> str:
    """Нормализует URL, удаляя UTM-метки, фрагменты, лишние слэши и www."""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "https").lower()
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = re.sub(r"/+", "/", parsed.path or "/").rstrip("/") or "/"
    filtered_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not any(k.lower().startswith(pref) for pref in TRACKING_QUERY_PREFIXES)
    ]
    filtered_params.sort()
    query = urlencode(filtered_params)
    return urlunparse((scheme, host, path, "", query, ""))


def extract_semantic_tokens(title: str, summary: str = "") -> List[str]:
    """Извлекает значимые токены (слова, термины, числа) для смыслового сравнения."""
    # Заголовок весит больше: берём все его значимые слова + ключевые слова из начала описания
    combined = f"{title} {summary[:260]}".lower()
    tokens = []
    seen = set()
    for word in WORD_RE.findall(combined):
        if word in STOPWORDS:
            continue
        # Лёгкая нормализация окончаний (RU/EN) без тяжёлых библиотек
        stem = word[:7] if len(word) > 7 else word
        if stem not in seen:
            seen.add(stem)
            tokens.append(stem)
    return tokens


def compute_content_hash(title: str, canonical_url: str) -> str:
    """Стабильный SHA-256 хеш новости по нормализованному заголовку и каноническому URL."""
    norm_title = re.sub(r"\s+", " ", (title or "").lower()).strip()
    raw = f"{canonical_url}|{norm_title}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def compute_simhash(tokens: List[str]) -> int:
    """64-битный SimHash по семантическим токенам для быстрого поиска почти-дубликатов."""
    if not tokens:
        return 0
    weights = [0] * 64
    for tok in tokens:
        digest = int(hashlib.md5(tok.encode("utf-8")).hexdigest()[:16], 16)
        for bit in range(64):
            if (digest >> bit) & 1:
                weights[bit] += 1
            else:
                weights[bit] -= 1
    result = 0
    for bit in range(64):
        if weights[bit] > 0:
            result |= 1 << bit
    return result


def hamming_distance(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")


def jaccard_similarity(tokens_a: List[str], tokens_b: List[str]) -> float:
    if not tokens_a or not tokens_b:
        return 0.0
    set_a = set(tokens_a)
    set_b = set(tokens_b)
    inter = len(set_a & set_b)
    if inter == 0:
        return 0.0
    union = len(set_a | set_b)
    return inter / union if union else 0.0


def overlap_coefficient(tokens_a: List[str], tokens_b: List[str]) -> float:
    """Коэффициент Шимкевича–Симпсона: ловит случай, когда один заголовок короче другого."""
    if not tokens_a or not tokens_b:
        return 0.0
    set_a = set(tokens_a)
    set_b = set(tokens_b)
    denom = min(len(set_a), len(set_b))
    return len(set_a & set_b) / denom if denom >= 3 else 0.0


def enrich_dedup_fields(item: NewsItem) -> NewsItem:
    """Заполняет canonical_url, tokens, content_hash и simhash на объекте NewsItem."""
    item.canonical_url = canonicalize_url(item.url)
    item.tokens = extract_semantic_tokens(item.title, item.summary)
    item.content_hash = compute_content_hash(item.title, item.canonical_url)
    item.simhash = compute_simhash(item.tokens)
    return item


class DuplicateDetector:
    """Проверяет точные (URL/хеш) и смысловые дубликаты относительно истории и текущей пачки."""

    def __init__(self, seen_state: Dict[str, Any], threshold: float = 0.58) -> None:
        self.threshold = threshold
        self.known_urls: Set[str] = set(seen_state.get("url_index", {}).keys())
        self.known_hashes: Set[str] = set(seen_state.get("hash_index", {}).keys())
        self.known_fingerprints: List[Tuple[str, int, List[str]]] = []

        for item_id, rec in seen_state.get("items", {}).items():
            toks = rec.get("tokens") or extract_semantic_tokens(rec.get("title", ""))
            sh = int(rec.get("simhash", 0) or compute_simhash(toks))
            if toks:
                self.known_fingerprints.append((item_id, sh, toks))

    def check_duplicate(self, item: NewsItem) -> Tuple[bool, str]:
        """Возвращает (is_duplicate, reason)."""
        if not item.canonical_url or not item.content_hash:
            enrich_dedup_fields(item)

        if item.canonical_url in self.known_urls:
            return True, "exact_url_duplicate"

        if item.content_hash in self.known_hashes:
            return True, "exact_hash_duplicate"

        title_tokens = extract_semantic_tokens(item.title)
        for existing_id, existing_sh, existing_toks in self.known_fingerprints:
            jac = jaccard_similarity(item.tokens, existing_toks)
            if jac >= self.threshold:
                return True, f"semantic_duplicate_jaccard({jac:.2f}:{existing_id})"
            ov = overlap_coefficient(title_tokens, existing_toks)
            if ov >= max(0.75, self.threshold + 0.12):
                return True, f"semantic_duplicate_title_overlap({ov:.2f}:{existing_id})"
            if item.simhash and existing_sh and len(item.tokens) >= 6:
                dist = hamming_distance(item.simhash, existing_sh)
                if dist <= 6 and jac >= 0.42:
                    return True, f"semantic_duplicate_simhash(d={dist}:{existing_id})"

        return False, ""

    def remember(self, item: NewsItem) -> None:
        """Добавляет новость во внутренний индекс, чтобы отсечь повторы внутри одного запуска."""
        self.known_urls.add(item.canonical_url)
        self.known_hashes.add(item.content_hash)
        if item.tokens:
            self.known_fingerprints.append((item.id, item.simhash, item.tokens))
