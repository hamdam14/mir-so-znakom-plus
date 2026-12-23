"""Изолированный dry-run новой редакции: 15 сильных постов через Gemini (без Threads).

Выход: state/media_preview/editorial_quality_15.json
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


def _pool(rubric: str, buckets: dict) -> list:
    primary = list(buckets.get(rubric, []))
    extras = []
    if rubric == "ai_tools":
        extras = buckets.get("ai_news", []) + buckets.get("innovations", [])
    elif rubric == "ai_news":
        extras = buckets.get("ai_tools", []) + buckets.get("innovations", [])
    elif rubric == "innovations":
        extras = buckets.get("ai_news", [])
    elif rubric == "good_news":
        extras = buckets.get("innovations", [])
    seen = {id(x[0]) for x in primary}
    out = list(primary)
    for pair in extras:
        if id(pair[0]) in seen:
            continue
        seen.add(id(pair[0]))
        out.append(pair)
    # приоритет более интересным
    out.sort(key=lambda p: (p[1].interest_score + p[1].significance_score), reverse=True)
    return out


def main() -> None:
    preview = ROOT / "state" / "media_preview"
    preview.mkdir(parents=True, exist_ok=True)
    cfg = load_config(root_dir=ROOT)
    cfg.raw["project"]["dry_run"] = True
    cfg.raw["llm"]["free_tier_guards"]["max_requests_per_run"] = 160
    cfg.raw["llm"]["free_tier_guards"]["max_requests_per_day"] = 220
    cfg.raw["llm"]["min_seconds_between_calls"] = 1.0

    with tempfile.TemporaryDirectory() as td:
        cfg.raw["storage"]["state_dir"] = td
        store = StateStore(Path(td))
        store.ensure_initialized()
        budget = BudgetGuard(cfg, store)
        gemini = GeminiClient(cfg, budget)
        if not gemini.is_configured:
            raise SystemExit("GEMINI_API_KEY не задан")

        generator = PostGenerator(cfg, store, gemini=gemini)
        collector = CollectorManager(cfg, store)
        items, stats = collector.collect_all()
        enriched = [enrich_dedup_fields(it) for it in items]
        # Полноценный LLM-скоринг (не skip) — это и есть «редактор», не сырой RSS
        accepted, rejected = filter_and_score_items(enriched, cfg, gemini_client=gemini, skip_llm=False)

        buckets = {k: [] for k in TARGETS}
        for item, fa in accepted:
            if fa.rubric in buckets:
                buckets[fa.rubric].append((item, fa))

        report = []
        for rubric, need in TARGETS.items():
            made = 0
            used = set()
            if rubric == "business_idea":
                pool = (
                    buckets.get("business_idea", [])
                    + buckets.get("innovations", [])
                    + buckets.get("ai_news", [])
                    + buckets.get("good_news", [])
                )
                for idx, (item, _fa) in enumerate(pool):
                    if made >= need:
                        break
                    post = generator.generate_business_idea(
                        local_date_str=f"2026-12-{max(1, 23 - idx):02d}",
                        trend_item=item,
                    )
                    if post is None:
                        continue
                    report.append(_entry(post))
                    made += 1
                    print(f"business_idea #{made}: {(post.title or '')[:70]}")
                continue

            for item, fa in _pool(rubric, buckets):
                if made >= need:
                    break
                key = (item.canonical_url or item.url or "").split("?")[0]
                if key in used:
                    continue
                forced = FilterAssessment(
                    item_id=fa.item_id,
                    accepted=True,
                    rubric=rubric,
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
                report.append(_entry(post))
                used.add(key)
                made += 1
                print(f"{rubric} #{made}: {post.media_kind} | {item.title[:60]}")

        out = preview / "editorial_quality_15.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        by = {}
        for row in report:
            by[row["rubric"]] = by.get(row["rubric"], 0) + 1
        print(
            f"posts={len(report)} by={by} accepted={len(accepted)} rejected={len(rejected)} "
            f"sources={stats.get('ok_sources')}/{stats.get('total_sources')} out={out}"
        )
        if len(report) < 12:
            raise SystemExit(f"Мало сильных постов для приёмки: {len(report)}")


def _entry(post) -> dict:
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
    }


if __name__ == "__main__":
    main()
