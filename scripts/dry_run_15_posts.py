"""Изолированный dry-run: 3×5 рубрик через полный Gemini-редактор (без Threads / без prod state).

Не ослабляет пороги качества. Падает, если не набрано 15 принятых постов.
"""

from __future__ import annotations

import json
import os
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
from mir_media.llm.generator import PostGenerator  # noqa: E402
from mir_media.media.extractor import extract_and_verify_media_for_item  # noqa: E402
from mir_media.models import FilterAssessment  # noqa: E402
from mir_media.security import threads_char_count  # noqa: E402
from mir_media.storage import StateStore  # noqa: E402

TARGETS = {
    "ai_news": 3,
    "ai_tools": 3,
    "innovations": 3,
    "good_news": 3,
    "business_idea": 3,
}


def _score(fa: FilterAssessment) -> float:
    return float(fa.interest_score) + float(fa.significance_score) + float(fa.quality_score)


def _pool(rubric: str, buckets: dict) -> list:
    """Пул кандидатов: сначала своя рубрика, затем смежные (без подмены смысла)."""
    primary = sorted(buckets.get(rubric, []), key=lambda p: _score(p[1]), reverse=True)
    extras: list = []
    if rubric == "ai_tools":
        # Только AI-новости как запасной пул для инструментов, не космос/медицина
        extras = sorted(buckets.get("ai_news", []), key=lambda p: _score(p[1]), reverse=True)
    elif rubric == "ai_news":
        extras = sorted(buckets.get("ai_tools", []), key=lambda p: _score(p[1]), reverse=True)
    elif rubric == "good_news":
        extras = []  # не подмешиваем innovations — иначе ломаем рубрику
    elif rubric == "innovations":
        extras = []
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
        buckets.get("business_idea", [])
        + buckets.get("innovations", [])
        + buckets.get("ai_tools", [])
        + buckets.get("ai_news", [])
        + buckets.get("good_news", [])
    )
    ordered = sorted(ordered, key=lambda p: _score(p[1]), reverse=True)
    seen = set()
    out = []
    for pair in ordered:
        key = pair[0].canonical_url or pair[0].url
        if key in seen:
            continue
        seen.add(key)
        out.append(pair)
    return out


def main() -> None:
    preview = ROOT / "state" / "media_preview"
    preview.mkdir(parents=True, exist_ok=True)
    cfg = load_config(root_dir=ROOT)
    cfg.raw["project"]["dry_run"] = True
    # Free-tier Gemini: больше попыток на строгий отбор, без платных моделей
    cfg.raw["llm"]["free_tier_guards"]["max_requests_per_run"] = 200
    cfg.raw["llm"]["free_tier_guards"]["max_requests_per_day"] = 250
    cfg.raw["llm"]["min_seconds_between_calls"] = 1.2
    # Больше LLM-скоринга кандидатов в изолированном прогоне (не трогает production config)
    cfg.raw["filtering"]["max_llm_scoring_batches_per_run"] = 4
    cfg.raw["collection"]["max_candidates_per_run"] = 120
    # Для dry-run приёмки чуть шире окно свежести кандидатов (редактор всё равно режет stale)
    cfg.raw["collection"]["max_article_age_hours"] = max(
        48, int(cfg.raw.get("collection", {}).get("max_article_age_hours", 36))
    )

    with tempfile.TemporaryDirectory() as td:
        cfg.raw["storage"]["state_dir"] = td
        store = StateStore(Path(td))
        store.ensure_initialized()
        budget = BudgetGuard(cfg, store)
        gemini = GeminiClient(cfg, budget)
        if not gemini.is_configured:
            raise SystemExit("GEMINI_API_KEY не задан — dry-run остановлен")

        generator = PostGenerator(cfg, store, gemini=gemini)
        collector = CollectorManager(cfg, store)
        items, stats = collector.collect_all()
        enriched = [enrich_dedup_fields(it) for it in items]
        # Полноценный LLM-скоринг — не сырой RSS и не skip_llm
        accepted, rejected = filter_and_score_items(
            enriched, cfg, gemini_client=gemini, skip_llm=False
        )
        print(
            f"collect items={len(items)} accepted={len(accepted)} rejected={len(rejected)} "
            f"sources={stats.get('ok_sources')}/{stats.get('total_sources')}"
        )

        buckets = {k: [] for k in TARGETS}
        for item, fa in accepted:
            if fa.rubric in buckets:
                buckets[fa.rubric].append((item, fa))
        print("bucket_sizes=" + json.dumps({k: len(v) for k, v in buckets.items()}))

        report = []
        for rubric, need in TARGETS.items():
            made = 0
            used_urls: set[str] = set()

            if rubric == "business_idea":
                # Уникальные даты → разные idempotency_key для 3 идей в одном прогоне
                for idx, (item, _fa) in enumerate(_biz_pool(buckets)):
                    if made >= need:
                        break
                    day = max(1, 20 - idx)
                    post = generator.generate_business_idea(
                        local_date_str=f"2026-12-{day:02d}",
                        trend_item=item,
                    )
                    if post is None:
                        print(f"[reject] business_idea {item.title[:70]}")
                        continue
                    report.append(_entry(post, item, cfg.media))
                    made += 1
                    print(f"business_idea #{made}: {post.media_kind} | {post.title[:70]}")
                continue

            for item, fa in _pool(rubric, buckets):
                if made >= need:
                    break
                canon = (item.canonical_url or item.url or "").split("?")[0].rstrip("/")
                if canon in used_urls:
                    continue
                # Не подменяем рубрику у чужих кандидатов, кроме ai_tools←ai_news
                target_rubric = rubric
                if fa.rubric != rubric and not (rubric == "ai_tools" and fa.rubric == "ai_news"):
                    continue
                forced = FilterAssessment(
                    item_id=fa.item_id,
                    accepted=True,
                    rubric=target_rubric,
                    significance_score=fa.significance_score,
                    interest_score=fa.interest_score,
                    quality_score=fa.quality_score,
                    evidence_level=fa.evidence_level,
                    caution_note=fa.caution_note,
                    reject_reason="",
                )
                post = generator.generate_news_post(item, forced)
                if post is None:
                    print(f"[reject] {rubric} {item.title[:70]}")
                    continue
                report.append(_entry(post, item, cfg.media))
                used_urls.add(canon)
                made += 1
                print(f"{rubric} #{made}: {post.media_kind} | {post.title[:70]}")

        out = preview / "dry_run_15.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        by_rubric = {k: 0 for k in TARGETS}
        with_media = 0
        for row in report:
            by_rubric[row["rubric"]] = by_rubric.get(row["rubric"], 0) + 1
            if row.get("media"):
                with_media += 1
        usage = store.load_usage()
        daily = usage.get("daily") or {}
        day_key = sorted(daily.keys())[-1] if daily else ""
        day_usage = daily.get(day_key, {})
        print(
            f"posts={len(report)} by_rubric={by_rubric} with_media={with_media} "
            f"llm_requests={day_usage.get('llm_requests')} out={out}"
        )
        if len(report) < 15:
            raise SystemExit(f"Нужно 15 постов для приёмки, получено {len(report)}: {by_rubric}")
        missing = [k for k, n in TARGETS.items() if by_rubric.get(k, 0) < n]
        if missing:
            raise SystemExit(f"Не заполнены рубрики {missing}: {by_rubric}")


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
        "media_audit_sample": media_audit[:6],
    }


if __name__ == "__main__":
    main()
