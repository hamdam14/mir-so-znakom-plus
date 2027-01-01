"""Загрузка, валидация и доступ к единой конфигурации системы."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from mir_media.models import SourceConfig, VALID_RUBRICS
from mir_media.security import is_safe_http_url


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class AppConfig:
    root_dir: Path
    raw: Dict[str, Any]
    sources: List[SourceConfig]

    @property
    def project_name(self) -> str:
        return str(self.raw["project"]["name"])

    @property
    def language(self) -> str:
        return str(self.raw["project"].get("language", "ru"))

    @property
    def timezone_name(self) -> str:
        return str(self.raw["project"].get("timezone", "Europe/Moscow"))

    @property
    def emergency_stop(self) -> bool:
        cfg_flag = bool(self.raw["project"].get("emergency_stop", False))
        return cfg_flag or _parse_bool_env("EMERGENCY_STOP", False)

    @property
    def dry_run(self) -> bool:
        cfg_flag = bool(self.raw["project"].get("dry_run", True))
        return _parse_bool_env("DRY_RUN", cfg_flag)

    @property
    def state_dir(self) -> Path:
        rel = self.raw.get("storage", {}).get("state_dir", "state")
        path = Path(rel)
        return path if path.is_absolute() else (self.root_dir / path)

    @property
    def schedule(self) -> Dict[str, Any]:
        return self.raw["schedule"]

    @property
    def rubrics(self) -> Dict[str, Dict[str, Any]]:
        return self.raw["rubrics"]

    @property
    def collection(self) -> Dict[str, Any]:
        return self.raw["collection"]

    @property
    def filtering(self) -> Dict[str, Any]:
        return self.raw["filtering"]

    @property
    def style(self) -> Dict[str, Any]:
        return self.raw["style"]

    @property
    def media(self) -> Dict[str, Any]:
        return self.raw.get("media", {})

    @property
    def llm(self) -> Dict[str, Any]:
        return self.raw["llm"]

    @property
    def threads(self) -> Dict[str, Any]:
        return self.raw["threads"]

    @property
    def storage(self) -> Dict[str, Any]:
        return self.raw["storage"]

    @property
    def analytics(self) -> Dict[str, Any]:
        return self.raw["analytics"]

    @property
    def monetization(self) -> Dict[str, Any]:
        return self.raw["monetization"]

    @property
    def notifications(self) -> Dict[str, Any]:
        return self.raw["notifications"]

    @property
    def cost_control(self) -> Dict[str, Any]:
        return self.raw["cost_control"]

    def resolve_path(self, rel_or_abs: str) -> Path:
        p = Path(rel_or_abs)
        return p if p.is_absolute() else (self.root_dir / p)

    def read_prompt(self, prompt_path: str) -> str:
        full_path = self.resolve_path(prompt_path)
        return full_path.read_text(encoding="utf-8")

    def enabled_sources(self) -> List[SourceConfig]:
        return [
            s
            for s in self.sources
            if s.enabled and s.availability in ("active", "degraded", "")
        ]


def load_dotenv_file(dotenv_path: Path) -> None:
    """Простая загрузка .env без внешних зависимостей (не перезаписывает существующие env)."""
    if not dotenv_path.exists():
        return
    for line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def validate_config(raw: Dict[str, Any], sources: List[SourceConfig]) -> List[str]:
    """Проверяет корректность конфигурации и возвращает список ошибок (пустой = всё валидно)."""
    errors: List[str] = []

    for section in ("project", "schedule", "rubrics", "collection", "filtering", "style", "llm", "threads", "cost_control"):
        if section not in raw:
            errors.append(f"Отсутствует обязательный раздел конфигурации: {section}")
    if errors:
        return errors

    if float(raw["cost_control"].get("monthly_budget_eur", 0)) > 0 and not raw["cost_control"].get("allow_paid_services", False):
        errors.append("monthly_budget_eur > 0 при allow_paid_services=false")

    max_posts = int(raw["schedule"].get("max_posts_per_day", 20))
    if not (1 <= max_posts <= 250):
        errors.append("schedule.max_posts_per_day должно быть в диапазоне 1..250")

    min_interval = int(raw["schedule"].get("min_interval_minutes", 40))
    if min_interval < 15:
        errors.append("schedule.min_interval_minutes должно быть не менее 15 минут")

    max_len = int(raw["style"].get("max_post_length", 490))
    if max_len > 500 or max_len < 100:
        errors.append("style.max_post_length должно быть в диапазоне 100..500 (ограничение Threads API)")

    for rubric_key in VALID_RUBRICS:
        if rubric_key not in raw["rubrics"]:
            errors.append(f"Отсутствует обязательная рубрика: {rubric_key}")

    total_quota = sum(int(r.get("daily_limit", 0)) for r in raw["rubrics"].values() if r.get("enabled", True))
    if total_quota > max_posts:
        errors.append(f"Сумма квот рубрик ({total_quota}) превышает schedule.max_posts_per_day ({max_posts})")

    seen_ids = set()
    for src in sources:
        if src.id in seen_ids:
            errors.append(f"Дублирующийся id источника: {src.id}")
        seen_ids.add(src.id)
        if src.type not in ("rss", "hn_api", "github_api", "bluesky", "x_links", "telegram_candidate"):
            errors.append(f"Неизвестный тип источника {src.id}: {src.type}")
        # Каталожные unavailable-кандидаты могут иметь placeholder URL
        if src.availability != "unavailable" and not is_safe_http_url(src.url):
            errors.append(f"Некорректный или небезопасный URL источника {src.id}: {src.url}")
        if src.rubric_hint not in VALID_RUBRICS:
            errors.append(f"Неизвестная рубрика {src.rubric_hint} у источника {src.id}")

    return errors


def load_config(config_path: Optional[Path] = None, root_dir: Optional[Path] = None) -> AppConfig:
    """Загружает config.yaml, sources.yaml и локальный .env (если есть)."""
    if root_dir is None:
        root_dir = Path(__file__).resolve().parents[2]
    load_dotenv_file(root_dir / ".env")

    cfg_file = config_path or (root_dir / "config" / "config.yaml")
    raw = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}

    sources_rel = raw.get("collection", {}).get("sources_file", "config/sources.yaml")
    sources_path = Path(sources_rel)
    if not sources_path.is_absolute():
        sources_path = root_dir / sources_path

    sources: List[SourceConfig] = []
    if sources_path.exists():
        src_raw = yaml.safe_load(sources_path.read_text(encoding="utf-8")) or {}
        for item in src_raw.get("sources", []):
            sources.append(
                SourceConfig(
                    id=str(item["id"]),
                    name=str(item["name"]),
                    type=str(item.get("type", "rss")),
                    url=str(item["url"]),
                    rubric_hint=str(item.get("rubric_hint", "viral_news")),
                    language=str(item.get("language", "en")),
                    priority=int(item.get("priority", 5)),
                    is_primary_source=bool(item.get("is_primary_source", False)),
                    enabled=bool(item.get("enabled", True)),
                    params=dict(item.get("params", {}) or {}),
                    topics=list(item.get("topics", []) or []),
                    fetch_method=str(item.get("fetch_method") or item.get("type") or "rss"),
                    availability=str(item.get("availability") or ("active" if item.get("enabled", True) else "disabled")),
                    terms_notes=str(item.get("terms_notes") or ""),
                    reliability=float(item.get("reliability", 0.7)),
                )
            )

    errors = validate_config(raw, sources)
    if errors:
        raise ValueError("Ошибки конфигурации:\n- " + "\n- ".join(errors))

    return AppConfig(root_dir=root_dir, raw=raw, sources=sources)
