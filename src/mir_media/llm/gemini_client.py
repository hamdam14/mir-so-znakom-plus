"""Клиент официального Google Gemini API (бесплатный тариф, 0 евро)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, List, Optional

import requests

from mir_media.budget import BudgetGuard, QuotaExhaustedError
from mir_media.config import AppConfig
from mir_media.security import scrub_secrets

logger = logging.getLogger("mir_media.llm.gemini")

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def extract_json_payload(raw_text: str) -> Any:
    """Надёжно извлекает JSON-объект или JSON-массив из ответа модели."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Пустой ответ от Gemini API")

    m = JSON_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()

    try:
        # strict=False: модель иногда ставит в строке настоящий перенос вместо \n
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        pass

    # Ищем первый '{' или '[' и парсим с него
    starts = [idx for idx in (text.find("{"), text.find("[")) if idx != -1]
    if starts:
        start = min(starts)
        end_obj = text.rfind("}")
        end_arr = text.rfind("]")
        end = max(end_obj, end_arr)
        if end > start:
            return json.loads(text[start : end + 1], strict=False)

    raise ValueError(f"Не удалось распарсить JSON из ответа модели: {text[:160]}")


class GeminiClient:
    """REST-клиент Google Gemini API с перебором бесплатных моделей, кэшем и контролем квот.

    Использует официальный endpoint:
    POST https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent
    Ключ передаётся в заголовке `x-goog-api-key` (никогда не попадает в URL и логи).
    """

    def __init__(
        self,
        config: AppConfig,
        budget: BudgetGuard,
        api_key: Optional[str] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.config = config
        self.budget = budget
        self.api_key = (api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
        self.session = session or requests.Session()
        self._last_call_monotonic: float = 0.0

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _models_order(self) -> List[str]:
        primary = str(self.config.llm.get("primary_model", "gemini-3.5-flash-lite"))
        fallbacks = [str(m) for m in self.config.llm.get("fallback_models", [])]
        models = [primary] + [m for m in fallbacks if m != primary]
        return models

    def _respect_rate_pace(self) -> None:
        min_gap = float(self.config.llm.get("min_seconds_between_calls", 2.0))
        elapsed = time.monotonic() - self._last_call_monotonic
        if self._last_call_monotonic > 0 and elapsed < min_gap:
            time.sleep(min_gap - elapsed)

    def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        cache_namespace: str = "gen",
        cache_key_seed: Optional[str] = None,
        expect_json: bool = False,
        temperature: Optional[float] = None,
    ) -> str:
        """Выполняет запрос к Gemini API с кэшированием, контролем квот и отказоустойчивостью."""
        if not self.is_configured:
            raise RuntimeError("GEMINI_API_KEY не задан")

        seed = cache_key_seed or f"{system_prompt}\n---\n{user_prompt}"
        # Хэш промпта в ключе: после правки промпта старые ответы из кэша не возвращаются
        prompt_hash = hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()[:12]
        cache_key = self.budget.make_cache_key(cache_namespace, f"{prompt_hash}:{seed}")
        cached = self.budget.get_cached_llm(cache_key)
        if cached is not None:
            return cached

        # Без этого модель считает текущие даты будущим и отклоняет свежие новости.
        # Дата добавляется после ключа кэша, чтобы не сбрасывать его каждый день.
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        system_prompt = f"Сегодня {today} (UTC). Даты не позже этой — не будущее.\n\n{system_prompt}"

        est_tokens = max(100, (len(system_prompt) + len(user_prompt)) // 3)
        allowed, reason = self.budget.can_call_llm(estimated_input_tokens=est_tokens)
        if not allowed:
            self.budget.record_quota_pause()
            raise QuotaExhaustedError(reason)

        base_url = str(self.config.llm.get("api_base_url", "https://generativelanguage.googleapis.com/v1beta")).rstrip("/")
        timeout = int(self.config.llm.get("request_timeout_seconds", 30))
        max_retries = int(self.config.llm.get("max_retries", 3))
        temp = float(temperature if temperature is not None else self.config.llm.get("temperature", 0.55))
        max_out = int(self.config.llm.get("max_output_tokens", 900))

        body = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": temp,
                "maxOutputTokens": max_out,
            },
        }
        if expect_json:
            body["generationConfig"]["responseMimeType"] = "application/json"

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }

        last_err = ""
        for model in self._models_order():
            url = f"{base_url}/models/{model}:generateContent"
            for attempt in range(max_retries):
                self._respect_rate_pace()
                self._last_call_monotonic = time.monotonic()
                try:
                    resp = self.session.post(url, headers=headers, json=body, timeout=timeout)
                except requests.RequestException as exc:
                    last_err = scrub_secrets(f"{type(exc).__name__}: {exc}")
                    if attempt < max_retries - 1:
                        time.sleep(2.0 * (2 ** attempt))
                        continue
                    break

                if resp.status_code == 200:
                    data = resp.json()
                    usage = data.get("usageMetadata", {})
                    in_tok = int(usage.get("promptTokenCount") or est_tokens)
                    out_tok = int(usage.get("candidatesTokenCount") or 0)
                    self.budget.record_llm_call(in_tok, out_tok)

                    candidates = data.get("candidates", [])
                    if not candidates:
                        last_err = f"Пустой список candidates от модели {model}"
                        break
                    parts = candidates[0].get("content", {}).get("parts", [])
                    text = "".join(str(p.get("text") or "") for p in parts).strip()
                    if not text:
                        last_err = f"Пустой текст ответа от модели {model}"
                        break
                    self.budget.set_cached_llm(cache_key, text)
                    return text

                if resp.status_code == 429:
                    last_err = f"HTTP 429 (исчерпан бесплатный лимит RPM/RPD модели {model})"
                    if attempt < max_retries - 1:
                        time.sleep(3.0 * (2 ** attempt))
                        continue
                    # Пробуем следующую бесплатную модель из fallback_models
                    break

                if resp.status_code in (500, 502, 503, 504):
                    last_err = f"HTTP {resp.status_code} от модели {model}"
                    if attempt < max_retries - 1:
                        time.sleep(2.0 * (2 ** attempt))
                        continue
                    break

                if resp.status_code in (400, 404):
                    last_err = scrub_secrets(f"HTTP {resp.status_code} ({model}): {resp.text[:200]}")
                    break

                if resp.status_code in (401, 403):
                    raise RuntimeError(f"Ошибка авторизации Gemini API (HTTP {resp.status_code}) — проверьте GEMINI_API_KEY")

                last_err = scrub_secrets(f"HTTP {resp.status_code} ({model}): {resp.text[:200]}")
                break

        if "429" in last_err:
            self.budget.record_quota_pause()
            raise QuotaExhaustedError(f"Бесплатные лимиты Gemini API временно исчерпаны: {last_err}")
        raise RuntimeError(f"Не удалось получить ответ Gemini API: {last_err}")

    def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        cache_namespace: str = "json",
        cache_key_seed: Optional[str] = None,
        temperature: Optional[float] = None,
    ) -> Any:
        raw = self.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            cache_namespace=cache_namespace,
            cache_key_seed=cache_key_seed,
            expect_json=True,
            temperature=temperature,
        )
        return extract_json_payload(raw)

    def check_health(self) -> tuple[bool, str]:
        """Лёгкая проверка валидности GEMINI_API_KEY (бесплатный GET списка моделей, 0 токенов)."""
        if not self.is_configured:
            return False, "GEMINI_API_KEY не задан"
        base_url = str(self.config.llm.get("api_base_url", "https://generativelanguage.googleapis.com/v1beta")).rstrip("/")
        model = str(self.config.llm.get("primary_model", "gemini-3.5-flash-lite"))
        try:
            r = self.session.get(
                f"{base_url}/models/{model}",
                headers={"x-goog-api-key": self.api_key},
                timeout=12,
            )
            if r.status_code == 200:
                return True, f"Модель {model} доступна"
            return False, scrub_secrets(f"HTTP {r.status_code}: {r.text[:120]}")
        except requests.RequestException as exc:
            return False, scrub_secrets(f"{type(exc).__name__}: {exc}")
