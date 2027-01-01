"""Изолированный dry-run M1R NEWS 2.0: 20 постов × 7 рубрик (NO Threads publish).

SPEC §24. Не ослабляет достоверность. Падает, если не набрано 20 принятых постов
или не заполнены квоты рубрик (допускается недобор только с явным отчётом).
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ["DRY_RUN"] = "true"

from mir_media.budget import BudgetGuard  # noqa: E402
from mir_media.collectors.manager import CollectorManager  # noqa: E402
from mir_media.config import load_config  # noqa: E402
from mir_media.filtering.classifier import filter_and_score_items  # noqa: E402
from mir_media.filtering.dedup import enrich_dedup_fields  # noqa: E402
from mir_media.llm.gemini_client import GeminiClient  # noqa: E402
from mir_media.llm.generator import PostGenerator, infer_theme_cluster  # noqa: E402
from mir_media.media.extractor import extract_and_verify_media_for_item  # noqa: E402
from mir_media.security import threads_char_count  # noqa: E402
from mir_media.storage import StateStore  # noqa: E402
from collections import Counter  # noqa: E402

# SPEC §2
TARGETS = {
    "viral_news": 6,
    "ai_news": 4,
    "business_news": 3,
    "ai_tools": 2,
    "entertainment": 2,
    "good_news": 2,
    "business_idea": 1,
}


def _score(fa: FilterAssessment) -> float:
    # Interest-first (SPEC §12)
    return float(fa.interest_score) * 1.4 + float(fa.significance_score) * 0.6 + float(fa.quality_score) * 0.4


def _event_fingerprint(title: str) -> str:
    """Грубый ключ события: ловит дубли вроде двух SpaceX Starship catch."""
    t = (title or "").lower()
    # Явные кластеры одного события
    if "spacex" in t or "starship" in t:
        if any(k in t for k in ("catch", "caught", "recover", "booster", "ловил", "поим", "ступен")):
            return "event:spacex_starship_catch"
        if "starship" in t:
            return "event:spacex_starship"
    entities = []
    for ent in (
        "openai", "chatgpt", "claude", "gemini", "nvidia", "apple", "google",
        "netflix", "disney", "roblox", "avengers", "gta", "figure",
    ):
        if ent in t:
            entities.append(ent)
    tokens = [w for w in re.findall(r"[a-zа-яё0-9]+", t, flags=re.I) if len(w) > 3]
    if entities:
        return "event:" + "_".join(sorted(set(entities))) + ":" + "_".join(tokens[:4])
    return " ".join(tokens[:10])[:100]


def _pool(rubric: str, buckets: dict) -> list:
    primary = sorted(buckets.get(rubric, []), key=lambda p: _score(p[1]), reverse=True)
    extras: list = []
    if rubric == "ai_tools":
        # Инструменты: ai_news + viral (гаджеты) — но только ещё не занятые URL (см. used_urls)
        extras = sorted(
            buckets.get("ai_news", []) + buckets.get("viral_news", []),
            key=lambda p: _score(p[1]),
            reverse=True,
        )
    elif rubric == "good_news":
        extras = sorted(
            buckets.get("viral_news", []) + buckets.get("entertainment", []),
            key=lambda p: _score(p[1]),
            reverse=True,
        )
    elif rubric == "viral_news":
        extras = sorted(buckets.get("entertainment", []), key=lambda p: _score(p[1]), reverse=True)
    elif rubric == "business_news":
        extras = sorted(buckets.get("viral_news", []), key=lambda p: _score(p[1]), reverse=True)
    seen = {id(x[0]) for x in primary}
    out = list(primary)
    for pair in extras:
        if id(pair[0]) in seen:
            continue
        seen.add(id(pair[0]))
        out.append(pair)
    return out


def _biz_pool(buckets: dict) -> list:
    ordered = (
        buckets.get("business_news", [])
        + buckets.get("ai_tools", [])
        + buckets.get("viral_news", [])
        + buckets.get("ai_news", [])
        + buckets.get("entertainment", [])
        + buckets.get("good_news", [])
    )
    ordered = sorted(ordered, key=lambda p: _score(p[1]), reverse=True)
    seen = set()
    out = []
    for pair in ordered:
        key = pair[0].canonical_url or pair[0].url
        if key in seen:
            continue
        # Skip capital-heavy trend seeds for small-biz ideas
        blob = f"{pair[0].title} {pair[0].summary[:200]}".lower()
        if any(
            k in blob
            for k in (
                "satellite", "orbit", "starship", "bacteria-powered", "fusion reactor",
                "artemis", "nasa", "esa ", "spacex", "астероид", "ракет",
            )
        ):
            continue
        seen.add(key)
        out.append(pair)
    return out


def _entry(post, item, media_cfg) -> dict:
    media_audit = []
    if not (post.media_items or []):
        try:
            _, media_audit = extract_and_verify_media_for_item(item, media_cfg)
        except Exception as exc:
            media_audit = [{"status": "error", "reason": type(exc).__name__}]
    return {
        "id": post.id,
        "rubric": post.rubric,
        "media_kind": post.media_kind,
        "format": post.format_name if hasattr(post, "format_name") else "",
        "title": post.title,
        "event_date": post.event_date,
        "chars": threads_char_count(post.text),
        "text": post.text,
        "source_url": post.source_url,
        "source_name": post.source_name,
        "topic_tag": post.topic_tag,
        "editorial_score": post.editorial_score,
        "why_interesting": post.editorial_notes,
        "interest_score": post.interest_score,
        "significance_score": post.significance_score,
        "fact_check_note": "Сгенерировано из первоисточника; факты не выдуманы генератором сверх текста источника.",
        "has_discussion_question": post.has_discussion_question,
        "has_subscribe_cta": post.has_subscribe_cta,
        "media": [
            {
                "kind": m.get("kind"),
                "license": m.get("license_name"),
                "credit": m.get("source_credit"),
                "license_url": m.get("license_url"),
                "url": m.get("url"),
            }
            for m in (post.media_items or [])
        ],
        "media_audit_sample": media_audit[:8],
        "media_rights_status": "licensed" if (post.media_items or []) else "text_only_no_verified_license",
    }


def _today_key() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _seed_usage_from_persistent(store: StateStore, persistent_state: Path) -> int:
    """Копирует usage.json из ветки state (если есть) в изолированный store dry-run.

    Редакционные queue/seen/published не трогаем — только общий счётчик Gemini.
    """
    src = persistent_state / "usage.json"
    if not src.is_file():
        return 0
    try:
        payload = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    store.save_usage(payload if isinstance(payload, dict) else {})
    day = (payload.get("daily") or {}).get(_today_key(), {})
    return int(day.get("llm_requests") or 0)


def _persist_usage_to_shared(store: StateStore, persistent_state: Path) -> dict:
    """Пишет обратно только usage.json (max-merge с уже лежащим файлом)."""
    persistent_state.mkdir(parents=True, exist_ok=True)
    local_usage = store.load_usage()
    dest = persistent_state / "usage.json"
    remote_usage: dict = {}
    if dest.is_file():
        try:
            remote_usage = json.loads(dest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            remote_usage = {}
    merged_daily: dict = {}
    for day in set((remote_usage.get("daily") or {})) | set((local_usage.get("daily") or {})):
        rd = (remote_usage.get("daily") or {}).get(day, {})
        ld = (local_usage.get("daily") or {}).get(day, {})
        merged_day: dict = {}
        for k in set(rd) | set(ld):
            rv, lv = rd.get(k), ld.get(k)
            if isinstance(rv, (int, float)) and isinstance(lv, (int, float)):
                merged_day[k] = max(rv, lv)
            else:
                merged_day[k] = lv if lv is not None else rv
        merged_daily[day] = merged_day
    merged = {
        "daily": merged_daily,
        "llm_cache": {**(remote_usage.get("llm_cache") or {}), **(local_usage.get("llm_cache") or {})},
        "gh_runs": {**(remote_usage.get("gh_runs") or {}), **(local_usage.get("gh_runs") or {})},
    }
    # Не раздуваем кэш в артефакте state сверх разумного
    cache = merged.get("llm_cache") or {}
    if len(cache) > 80:
        keys = sorted(cache.keys())[-80:]
        merged["llm_cache"] = {k: cache[k] for k in keys}
    dest.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return merged.get("daily", {}).get(_today_key(), {})


def main() -> None:
    preview = ROOT / "state" / "media_preview"
    preview.mkdir(parents=True, exist_ok=True)
    persistent_state = ROOT / "state"
    cfg = load_config(root_dir=ROOT)
    cfg.raw["project"]["dry_run"] = True
    # Общий дневной потолок с production usage.json: ниже hard-limit Google ~500 RPD
    shared_day_cap = 400
    cfg.raw["llm"]["free_tier_guards"]["max_requests_per_run"] = 120
    cfg.raw["llm"]["free_tier_guards"]["max_requests_per_day"] = shared_day_cap
    cfg.raw["llm"]["min_seconds_between_calls"] = 1.1
    cfg.raw["filtering"]["max_llm_scoring_batches_per_run"] = 8
    cfg.raw["collection"]["max_candidates_per_run"] = 140
    cfg.raw["collection"]["max_article_age_hours"] = 48

    sources_report = {
        "active": [
            {"id": s.id, "name": s.name, "url": s.url, "rubric_hint": s.rubric_hint, "method": s.fetch_method}
            for s in cfg.sources
            if s.enabled and s.availability == "active"
        ],
        "unavailable": [
            {"id": s.id, "name": s.name, "url": s.url, "reason": s.terms_notes[:240]}
            for s in cfg.sources
            if s.availability == "unavailable"
        ],
    }
    (preview / "sources_catalog.json").write_text(
        json.dumps(sources_report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    with tempfile.TemporaryDirectory() as td:
        cfg.raw["storage"]["state_dir"] = td
        store = StateStore(Path(td))
        store.ensure_initialized()
        used_before = _seed_usage_from_persistent(store, persistent_state)
        remaining = shared_day_cap - used_before
        print(
            f"gemini_quota_shared used_today={used_before} day_cap={shared_day_cap} "
            f"remaining_soft={remaining} (Google free Flash-Lite ≈500 RPD; billing off)"
        )
        # Консервативно: один dry-run ≈ 70–110 запросов
        if remaining < 80:
            raise SystemExit(
                f"QUOTA_LOW: осталось {remaining} soft-запросов (<80). "
                "Дождитесь сброса суточного лимита Gemini (полночь PT) или снизьте prod-нагрузку."
            )

        budget = BudgetGuard(cfg, store)
        gemini = GeminiClient(cfg, budget)
        if not gemini.is_configured:
            raise SystemExit("GEMINI_API_KEY не задан — dry-run остановлен")

        generator = PostGenerator(cfg, store, gemini=gemini)
        collector = CollectorManager(cfg, store)
        items, stats = collector.collect_all()
        enriched = [enrich_dedup_fields(it) for it in items]
        accepted, rejected = filter_and_score_items(
            enriched, cfg, gemini_client=gemini, skip_llm=False
        )
        print(
            f"collect items={len(items)} accepted={len(accepted)} rejected={len(rejected)} "
            f"sources={stats.get('ok_sources')}/{stats.get('total_sources')}"
        )

        filter_reasons = Counter(re.sub(r"[\d.]+", "N", fa.reject_reason or "?") for _, fa in rejected)
        print(f"filter_reasons={dict(filter_reasons.most_common(25))}")

        buckets = {k: [] for k in TARGETS}
        for item, fa in accepted:
            if fa.rubric in buckets:
                buckets[fa.rubric].append((item, fa))
        print("bucket_sizes=" + json.dumps({k: len(v) for k, v in buckets.items()}))

        report = []
        used_event_keys: set[str] = set()
        used_urls_global: set[str] = set()
        theme_counts: Counter = Counter()
        recent_themes: list[str] = []
        reject_funnel: Counter = Counter()
        attempts_by_rubric: Counter = Counter()

        # Сначала дефицитные рубрики — чтобы не съесть общие пулы viral/ai_news
        rubric_order = (
            "ai_tools",
            "good_news",
            "entertainment",
            "business_news",
            "ai_news",
            "viral_news",
            "business_idea",
        )

        for rubric in rubric_order:
            need = TARGETS[rubric]
            made = 0

            if rubric == "business_idea":
                for item, _fa in _biz_pool(buckets):
                    if made >= need:
                        break
                    attempts_by_rubric[rubric] += 1
                    post = generator.generate_business_idea(
                        local_date_str=_today_key(),
                        trend_item=item,
                    )
                    if post is None:
                        reason = generator.last_reject_reason or "business_idea_rejected"
                        reject_funnel[f"business_idea:{reason}"] += 1
                        print(f"[reject] business_idea ({reason}) {item.title[:70]}")
                        continue
                    report.append(_entry(post, item, cfg.media))
                    made += 1
                    print(f"business_idea #{made}: {post.media_kind} | {post.title[:70]}")
                continue

            for item, fa in _pool(rubric, buckets):
                if made >= need:
                    break
                canon = (item.canonical_url or item.url or "").split("?")[0].rstrip("/")
                if canon in used_urls_global:
                    reject_funnel["dedup_url"] += 1
                    continue
                event_key = _event_fingerprint(item.title)
                if event_key and event_key in used_event_keys:
                    reject_funnel["dedup_event"] += 1
                    print(f"[dedup-event] {rubric} {item.title[:70]}")
                    continue
                # Рубрику не подменяем ради квоты: только совпадение fa.rubric
                if fa.rubric != rubric:
                    continue
                # Тематическое разнообразие до генерации (экономия квоты Gemini)
                pre_theme = infer_theme_cluster(item.title, "", item.summary or "")
                theme_cap = 2 if rubric == "viral_news" else 3
                if pre_theme != "other" and theme_counts[f"{rubric}:{pre_theme}"] >= theme_cap:
                    reject_funnel[f"theme_cap:{pre_theme}"] += 1
                    print(f"[theme-cap] {rubric}/{pre_theme} {item.title[:70]}")
                    continue
                # Не три одинаковых темы подряд в ленте отчёта
                if (
                    pre_theme != "other"
                    and len(recent_themes) >= 2
                    and recent_themes[-1] == pre_theme
                    and recent_themes[-2] == pre_theme
                ):
                    reject_funnel[f"theme_streak:{pre_theme}"] += 1
                    print(f"[theme-streak] {pre_theme} {item.title[:70]}")
                    continue

                attempts_by_rubric[rubric] += 1
                post = generator.generate_news_post(item, fa)
                if post is None:
                    reason = generator.last_reject_reason or "unknown"
                    reject_funnel[f"{rubric}:{reason}"] += 1
                    print(f"[reject] {rubric} ({reason}) {item.title[:70]}")
                    continue
                post_theme = infer_theme_cluster(
                    post.title or item.title, post.topic_tag or "", post.text or ""
                )
                report.append(_entry(post, item, cfg.media))
                used_urls_global.add(canon)
                if event_key:
                    used_event_keys.add(event_key)
                if post_theme != "other":
                    theme_counts[f"{rubric}:{post_theme}"] += 1
                recent_themes.append(post_theme)
                made += 1
                print(f"{rubric} #{made}: {post.media_kind} | theme={post_theme} | {post.title[:70]}")

        out = preview / "dry_run_20.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        by_rubric = {k: 0 for k in TARGETS}
        with_media = 0
        for row in report:
            by_rubric[row["rubric"]] = by_rubric.get(row["rubric"], 0) + 1
            if row.get("media"):
                with_media += 1
        day_usage = _persist_usage_to_shared(store, persistent_state)
        used_after = int(day_usage.get("llm_requests") or 0)
        print(
            f"gemini_quota_shared_after used_today={used_after} "
            f"delta≈{max(0, used_after - used_before)} remaining_soft={shared_day_cap - used_after}"
        )
        missing = [k for k, n in TARGETS.items() if by_rubric.get(k, 0) < n]
        shortfall = {
            k: TARGETS[k] - by_rubric.get(k, 0) for k in missing
        }
        acceptance = {
            "status": "complete" if not missing else "content_shortfall",
            "posts_ready": len(report),
            "posts_target": 20,
            "by_rubric": by_rubric,
            "targets": TARGETS,
            "missing_rubrics": missing,
            "shortfall": shortfall,
            "with_licensed_media": with_media,
            "llm_requests": day_usage.get("llm_requests"),
            "collect": {
                "items": len(items),
                "accepted": len(accepted),
                "rejected": len(rejected),
                "ok_sources": stats.get("ok_sources"),
                "total_sources": stats.get("total_sources"),
            },
            "bucket_sizes": {k: len(v) for k, v in buckets.items()},
            "attempts_by_rubric": dict(attempts_by_rubric),
            "filter_reasons": dict(filter_reasons.most_common(40)),
            "reject_funnel": dict(reject_funnel.most_common()),
            "theme_counts": dict(theme_counts),
            "sources_active": len(sources_report["active"]),
            "sources_unavailable": len(sources_report["unavailable"]),
            "note": (
                "Нехватка качественных новостей по рубрикам — редакционный результат, "
                "не технический сбой. Достоверность не ослаблялась. SAMPLE_10 ≠ proof пайплайна."
                if missing
                else "Квоты 7 рубрик заполнены."
            ),
        }
        (preview / "acceptance_report.json").write_text(
            json.dumps(acceptance, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            f"posts={len(report)} by_rubric={by_rubric} with_media={with_media} "
            f"llm_requests={day_usage.get('llm_requests')} out={out}"
        )
        print(
            f"sources_active={len(sources_report['active'])} "
            f"sources_unavailable={len(sources_report['unavailable'])}"
        )
        print(f"acceptance_status={acceptance['status']} missing={missing}")
        print(f"reject_funnel={dict(reject_funnel.most_common(25))}")
        print(f"theme_counts={dict(theme_counts)}")
        # SPEC §24: меньше 20 качественных ≠ техническое падение системы
        if not report:
            raise SystemExit(
                "TECHNICAL: ни одного поста не принято — см. reject_funnel в acceptance_report.json"
            )
        if missing:
            print(
                f"CONTENT_SHORTFALL: готово {len(report)}/20, не хватает {shortfall}. "
                "Workflow успешен; см. acceptance_report.json"
            )


if __name__ == "__main__":
    main()
