"""Изолированный dry-run M1R NEWS 2.0 через Gemini.

Ничего не публикует и не пишет в production state. Для каждой рубрики берёт разные источники,
прогоняет перевод, фактчек и редактуру, затем проверяет права конкретного изображения.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

os.environ["DRY_RUN"] = "true"

import requests  # noqa: E402
from PIL import Image  # noqa: E402

from mir_media.budget import BudgetGuard  # noqa: E402
from mir_media.collectors.rss import fetch_rss_source  # noqa: E402
from mir_media.config import load_config  # noqa: E402
from mir_media.llm.gemini_client import GeminiClient  # noqa: E402
from mir_media.llm.generator import PostGenerator  # noqa: E402
from mir_media.models import FilterAssessment  # noqa: E402
from mir_media.security import threads_char_count  # noqa: E402
from mir_media.storage import StateStore  # noqa: E402

RUBRIC_SOURCES = {
    "good_news": [
        "goodnewsnetwork",
        "reasons_to_be_cheerful",
        "who_news",
        "nature_news",
        "un_news",
        "bbc_science_env",
    ],
    "innovations": [
        "mit_news",
        "phys_tech",
        "ieee_spectrum",
        "esa_top",
        "techxplore",
        "cleantechnica",
    ],
    "ai_news": [
        "deepmind_blog",
        "google_ai_blog",
        "huggingface_blog",
        "microsoft_research",
        "nvidia_ai",
        "openai_news",
    ],
}
BUSINESS_SOURCES = ["yc_blog", "fast_company", "entrepreneur", "sifted_eu"]
PER_RUBRIC = 3


def _host(url: str) -> str:
    from urllib.parse import urlparse

    return (urlparse(url).hostname or "").lower()


def _save_display_image(url: str, dest: Path, session: requests.Session) -> bool:
    try:
        response = session.get(url, timeout=25)
    except Exception:
        return False
    if response.status_code != 200 or len(response.content) < 4000:
        return False
    try:
        from io import BytesIO

        image = Image.open(BytesIO(response.content))
        image.thumbnail((1400, 1400))
        dest.parent.mkdir(parents=True, exist_ok=True)
        image.convert("RGB").save(dest, format="JPEG", quality=86)
        return True
    except Exception:
        return False


def main() -> None:
    preview = ROOT / "state" / "media_preview"
    preview.mkdir(parents=True, exist_ok=True)
    cfg = load_config(root_dir=ROOT)
    cfg.raw["project"]["dry_run"] = True
    cfg.raw.setdefault("storage", {})["state_dir"] = str(preview / "isolated_state")
    store = StateStore(cfg.state_dir)
    store.ensure_initialized()
    budget = BudgetGuard(cfg, store)
    gemini = GeminiClient(cfg, budget)
    if not gemini.is_configured:
        print("GEMINI_API_KEY недоступен в этом окружении. Редакционный dry-run не запускался.")
        sys.exit(2)
    generator = PostGenerator(cfg, store, gemini)
    sources = {s.id: s for s in cfg.sources if s.enabled}
    session = requests.Session()
    session.headers["User-Agent"] = "MirSoZnakomPlusBot/2.0 (+https://github.com/hamdam14/mir-so-znakom-plus)"
    report = []

    for rubric, source_ids in RUBRIC_SOURCES.items():
        made = 0
        used_hosts = set()
        for sid in source_ids:
            if made >= PER_RUBRIC:
                break
            src = sources.get(sid)
            if src is None:
                print(f"[skip] нет источника {sid}")
                continue
            try:
                items, _meta = fetch_rss_source(src, session, timeout=15, max_items=4)
            except Exception as exc:
                print(f"[warn] {sid}: {exc}")
                continue
            for item in items:
                if made >= PER_RUBRIC:
                    break
                host = _host(item.url)
                if host in used_hosts:
                    continue
                assessment = FilterAssessment(
                    item_id=item.id,
                    accepted=True,
                    rubric=rubric,
                    significance_score=82,
                    interest_score=80,
                    quality_score=84,
                    evidence_level="early_research" if rubric != "good_news" else "confirmed",
                )
                post = generator.generate_news_post(item, assessment)
                if post is None:
                    print(f"[reject] {rubric} {item.title[:70]}")
                    continue
                entry = _entry(post)
                photo = next((m for m in post.media_items if m.get("kind") == "image"), None)
                if photo and str(photo.get("url") or "").startswith("http"):
                    dest = preview / f"{post.id}.jpg"
                    if _save_display_image(str(photo["url"]), dest, session):
                        entry["display_image"] = str(dest)
                entry["source_host"] = host
                report.append(entry)
                used_hosts.add(host)
                made += 1
                print(f"{rubric} #{made}: {post.media_kind} | {post.title[:70]}")

    trends = []
    for sid in BUSINESS_SOURCES:
        src = sources.get(sid)
        if src is None:
            continue
        try:
            items, _meta = fetch_rss_source(src, session, timeout=15, max_items=2)
        except Exception:
            continue
        trends.extend(items)
    for index, trend in enumerate(trends[:6]):
        if sum(1 for row in report if row["rubric"] == "business_idea") >= PER_RUBRIC:
            break
        post = generator.generate_business_idea(local_date_str=f"2026-12-{21-index:02d}", trend_item=trend)
        if post is None:
            print(f"[reject] business {trend.title[:70]}")
            continue
        entry = _entry(post)
        photo = next((m for m in post.media_items if m.get("kind") == "image"), None)
        if photo and str(photo.get("url") or "").startswith("http"):
            dest = preview / f"{post.id}.jpg"
            if _save_display_image(str(photo["url"]), dest, session):
                entry["display_image"] = str(dest)
        elif post.media_items and post.media_items[0].get("local_path"):
            entry["display_image"] = post.media_items[0]["local_path"]
        report.append(entry)
        print(f"business_idea: {post.media_kind} | {post.title[:70]}")

    out = preview / "editorial_preview.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"posts={len(report)} report={out}")
    print(f"usage={store.load_usage()}")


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
        "editorial_score": post.editorial_score,
        "media": [
            {
                "kind": m.get("kind"),
                "license": m.get("license_name"),
                "credit": m.get("source_credit"),
                "license_url": m.get("license_url"),
                "url": m.get("url"),
                "local_path": m.get("local_path"),
            }
            for m in (post.media_items or [])
        ],
    }


if __name__ == "__main__":
    main()
