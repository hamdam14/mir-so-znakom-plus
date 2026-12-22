"""Изолированный dry-run M1R NEWS 2.0: 3 поста × 5 рубрик через Gemini.

Ничего не публикует в Threads и не пишет в production state.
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


def _pool_for(rubric: str, buckets: dict) -> list:
    """Расширенный пул кандидатов: при нехватке рубрики подмешиваем смежные."""
    primary = list(buckets.get(rubric, []))
    if rubric == "ai_tools":
        extras = buckets.get("ai_news", []) + buckets.get("innovations", [])
    elif rubric == "ai_news":
        extras = buckets.get("ai_tools", []) + buckets.get("innovations", [])
    elif rubric == "innovations":
        extras = buckets.get("ai_news", []) + buckets.get("good_news", [])
    elif rubric == "good_news":
        extras = buckets.get("innovations", [])
    else:
        extras = []
    seen = {id(p[0]) for p in primary}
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
        + buckets.get("ai_news", [])
        + buckets.get("ai_tools", [])
        + buckets.get("good_news", [])
    )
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
    cfg.raw["llm"]["free_tier_guards"]["max_requests_per_run"] = 140
    cfg.raw["llm"]["free_tier_guards"]["max_requests_per_day"] = 200
    cfg.raw["llm"]["min_seconds_between_calls"] = 1.0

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
        accepted, _ = filter_and_score_items(enriched, cfg, gemini_client=None, skip_llm=True)

        buckets = {k: [] for k in TARGETS}
        for item, fa in accepted:
            if fa.rubric in buckets:
                buckets[fa.rubric].append((item, fa))

        report = []
        for rubric, need in TARGETS.items():
            made = 0
            used_hosts = set()
            used_urls = set()

            if rubric == "business_idea":
                for idx, (item, _fa) in enumerate(_biz_pool(buckets)):
                    if made >= need:
                        break
                    post = generator.generate_business_idea(
                        local_date_str=f"2026-12-{max(1, 22 - idx):02d}",
                        trend_item=item,
                    )
                    if post is None:
                        print(f"[reject] business_idea {item.title[:70]}")
                        continue
                    report.append(_entry(post, item, cfg.media))
                    made += 1
                    print(f"business_idea #{made}: {post.media_kind} | {post.title[:70]}")
                continue

            for item, fa in _pool_for(rubric, buckets):
                if made >= need:
                    break
                host = (item.url or "").split("/")[2] if "://" in (item.url or "") else ""
                canon = (item.canonical_url or item.url or "").split("?")[0].rstrip("/")
                if host in used_hosts or canon in used_urls:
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
                report.append(_entry(post, item, cfg.media))
                used_hosts.add(host)
                used_urls.add(canon)
                made += 1
                print(f"{rubric} #{made}: {post.media_kind} | {post.title[:70]}")

        out = preview / "dry_run_15.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        by_rubric = {k: 0 for k in TARGETS}
        for row in report:
            by_rubric[row["rubric"]] = by_rubric.get(row["rubric"], 0) + 1
        print(
            f"posts={len(report)} by_rubric={by_rubric} "
            f"sources_ok={stats.get('ok_sources')}/{stats.get('total_sources')} "
            f"out={out}"
        )
        if len(report) < 15:
            raise SystemExit(f"Нужно 15 постов для приёмки, получено {len(report)}: {by_rubric}")


def _entry(post, item, media_cfg) -> dict:
    media_audit = []
    if not (post.media_items or []):
        # Повторный аудит для отчёта: почему остался текст
        try:
            _, media_audit = extract_and_verify_media_for_item(item, media_cfg)
        except Exception as exc:
            media_audit = [{"status": "error", "reason": type(exc).__name__}]
    return {
        "id": post.id,
        "rubric": post.rubric,
        "media_kind": post.media_kind,
        "title": post.title,
        "chars": threads_char_count(post.text),
        "text": post.text,
        "source_url": post.source_url,
        "source_name": post.source_name,
        "topic_tag": post.topic_tag,
        "editorial_score": post.editorial_score,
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
