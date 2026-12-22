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
from mir_media.security import threads_char_count  # noqa: E402
from mir_media.storage import StateStore  # noqa: E402

TARGETS = {
    "ai_news": 3,
    "ai_tools": 3,
    "innovations": 3,
    "good_news": 3,
    "business_idea": 3,
}


def main() -> None:
    preview = ROOT / "state" / "media_preview"
    preview.mkdir(parents=True, exist_ok=True)
    cfg = load_config(root_dir=ROOT)
    cfg.raw["project"]["dry_run"] = True
    cfg.raw["llm"]["free_tier_guards"]["max_requests_per_run"] = 120
    cfg.raw["llm"]["free_tier_guards"]["max_requests_per_day"] = 180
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
            if rubric == "business_idea":
                for idx, (item, _fa) in enumerate(buckets.get("ai_news", [])[:6] + buckets.get("innovations", [])[:6]):
                    if made >= need:
                        break
                    post = generator.generate_business_idea(
                        local_date_str=f"2026-12-{22 - idx:02d}",
                        trend_item=item,
                    )
                    if post is None:
                        continue
                    report.append(_entry(post))
                    made += 1
                    print(f"business_idea #{made}: {post.media_kind} | {post.title[:70]}")
                continue

            for item, fa in buckets.get(rubric, []):
                if made >= need:
                    break
                host = (item.url or "").split("/")[2] if "://" in (item.url or "") else ""
                if host in used_hosts:
                    continue
                fa.rubric = rubric
                post = generator.generate_news_post(item, fa)
                if post is None:
                    print(f"[reject] {rubric} {item.title[:70]}")
                    continue
                report.append(_entry(post))
                used_hosts.add(host)
                made += 1
                print(f"{rubric} #{made}: {post.media_kind} | {post.title[:70]}")

        out = preview / "dry_run_15.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"posts={len(report)} usage={store.load_usage()} out={out}")
        if len(report) < 10:
            raise SystemExit(f"Слишком мало постов для приёмки: {len(report)}")


def _entry(post) -> dict:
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
    }


if __name__ == "__main__":
    main()
