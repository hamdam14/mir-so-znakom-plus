"""Изолированный DRY_RUN-превью M1R NEWS 2.0: 12 постов (по 3 на рубрику).

Ничего не публикует и не трогает production state. Берёт реальные материалы из RSS,
прогоняет лицензионную проверку медиа и рендерит фирменные карточки в state/media_preview/.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import requests  # noqa: E402

from mir_media.collectors.rss import fetch_rss_source  # noqa: E402
from mir_media.config import load_config  # noqa: E402
from mir_media.llm.generator import assemble_post_text, get_rubric_header  # noqa: E402
from mir_media.media.composer import MediaComposer  # noqa: E402
from mir_media.models import NewsItem, QueuedPost  # noqa: E402
from mir_media.security import threads_char_count  # noqa: E402

# Источники с подтверждёнными лицензиями на медиа (public domain / CC BY / CC BY-SA)
RUBRIC_SOURCES = {
    "good_news": ["nasa_news", "who_news", "un_news"],
    "innovations": ["esa_top", "nasa_tech", "mit_news"],
    "ai_news": ["openai_news", "deepmind_blog", "google_ai_blog"],
    "business_idea": [],
}

BUSINESS_IDEAS = [
    ("Смена: аренда свободных часов МРТ",
     "Сервис помогает клиникам сдавать незанятые часы томографа соседним кабинетам. Клиника указывает свободные окна, соседний центр бронирует их онлайн. Доход — комиссия с каждого оплаченного часа, клиенты — частные диагностические центры в городах от 300 тысяч жителей."),
    ("Ревизор: разбор счетов ЖКХ для УК",
     "Сервис сверяет счета управляющих компаний с показаниями приборов и тарифами и находит расхождения. УК платит фиксированную подписку за дом, жители получают понятный отчёт. Модель дохода — ежемесячная подписка плюс процент от подтверждённой экономии."),
    ("Полка: предзаказ локальных продуктов",
     "Приложение собирает предзаказы жителей района у небольших ферм и пекарен и привозит всё одной доставкой. Фермер видит спрос заранее и не выбрасывает излишки. Доход — комиссия с заказа и платная подписка для постоянных покупателей."),
]


def main() -> None:
    cfg = load_config(root_dir=ROOT)
    cfg.raw["project"]["dry_run"] = True
    preview_dir = ROOT / "state" / "media_preview"
    preview_dir.mkdir(parents=True, exist_ok=True)
    composer = MediaComposer(cfg, preview_dir=preview_dir)

    sources = {s.id: s for s in cfg.sources if s.enabled}
    session = requests.Session()
    session.headers["User-Agent"] = "MirSoZnakomPlusBot/2.0 (+https://github.com/hamdam14/mir-so-znakom-plus)"
    report = []

    for rubric, source_ids in RUBRIC_SOURCES.items():
        if rubric == "business_idea":
            continue
        collected: list[NewsItem] = []
        for sid in source_ids:
            src = sources.get(sid)
            if not src:
                continue
            try:
                items, _meta = fetch_rss_source(src, session, timeout=15)
            except Exception as exc:
                print(f"[warn] {sid}: {exc}", file=sys.stderr)
                continue
            collected.extend(items)
            if len(collected) >= 3:
                break
        for idx, item in enumerate(collected[:3], start=1):
            header = get_rubric_header(cfg, rubric)
            body = (item.summary or item.title).strip()
            link = f"\n\nИсточник: {item.url}"
            text = assemble_post_text(header, body, link, max_total=498)
            post = QueuedPost(
                id=f"preview-{rubric}-{idx}",
                idempotency_key=f"preview-{rubric}-{idx}",
                rubric=rubric,
                text=text,
                source_url=item.url,
                source_name=item.source_name,
                source_item_id=item.id,
                title=item.title,
                quality_score=85.0,
                significance_score=80.0,
                interest_score=80.0,
                format_name="fact_story",
                created_at=item.fetched_at,
                content_hash=item.content_hash or "preview",
                topic_tag=item.title.split(":")[0][:30],
            )
            post = composer.attach_media(post, item)
            report.append(_entry(post))
            print(f"{rubric} #{idx}: {post.media_kind} | {item.title[:70]}")

    header = get_rubric_header(cfg, "business_idea")
    for idx, (title, body) in enumerate(BUSINESS_IDEAS, start=1):
        text = assemble_post_text(header, body, "", max_total=498)
        post = QueuedPost(
            id=f"preview-business-{idx}",
            idempotency_key=f"preview-business-{idx}",
            rubric="business_idea",
            text=text,
            source_url=None,
            source_name="Редакция «Мир со знаком плюс»",
            source_item_id=None,
            title=title,
            quality_score=85.0,
            significance_score=80.0,
            interest_score=80.0,
            format_name="trend_hypothesis",
            created_at="2026-12-21T12:00:00+00:00",
            content_hash=f"biz{idx}",
            topic_tag="Бизнес",
        )
        post = composer.attach_media(post, None)
        report.append(_entry(post))
        print(f"business_idea #{idx}: {post.media_kind} | {title}")

    out = preview_dir / "preview_report.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nОтчёт: {out}")
    print(f"Карточек: {len(list(preview_dir.glob('*.png')))}")


def _entry(post: QueuedPost) -> dict:
    return {
        "id": post.id,
        "rubric": post.rubric,
        "media_kind": post.media_kind,
        "title": post.title,
        "chars": threads_char_count(post.text),
        "text": post.text,
        "source_url": post.source_url,
        "media": [
            {
                "kind": m.get("kind"),
                "license": m.get("license_name"),
                "credit": m.get("source_credit"),
                "url": m.get("url"),
                "local_path": m.get("local_path"),
            }
            for m in (post.media_items or [])
        ],
    }


if __name__ == "__main__":
    main()
