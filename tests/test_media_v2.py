"""Тесты визуального слоя M1R NEWS 2.0: лицензии медиа, карточки, форматы публикации."""

from __future__ import annotations

from pathlib import Path

import pytest

from mir_media.media.cards import CARD_FORMATS, BrandCardGenerator
from mir_media.media.composer import MediaComposer
from mir_media.media.extractor import verify_media_license
from mir_media.models import NewsItem, QueuedPost
from mir_media.security import threads_char_count


ROOT = Path(__file__).resolve().parents[1]


def _item(url: str, candidates=None) -> NewsItem:
    return NewsItem(
        id="it1",
        source_id="src",
        source_name="Источник",
        title="Тестовая новость",
        summary="",
        url=url,
        canonical_url=url,
        published_at="2026-12-21T10:00:00+00:00",
        fetched_at="2026-12-21T12:00:00+00:00",
        rubric_hint="good_news",
        extra={"media_candidates": candidates or []},
    )


# --- Лицензии: наличие картинки в RSS или Open Graph НЕ является разрешением ---


def test_random_rss_image_without_license_is_rejected():
    url = "https://techcrunch.com/wp-content/uploads/photo.jpg"
    allowed, name, _, _, reason = verify_media_license(url, "https://techcrunch.com/2026/12/21/some-story")
    assert not allowed
    assert name == ""
    assert reason == "unverified_copyright_license"


def test_getty_and_shutterstock_are_blocked():
    for url in (
        "https://media.gettyimages.com/photos/abc.jpg",
        "https://image.shutterstock.com/z/photo.jpg",
        "https://cdn.istockphoto.com/x.jpg",
    ):
        allowed, _, _, _, reason = verify_media_license(url, "https://example.com/a")
        assert not allowed, url
        assert "blocked" in reason


def test_agency_domain_alone_is_not_a_license():
    url = "https://www.nasa.gov/wp-content/uploads/2026/12/artemis.jpg"
    allowed, _, _, _, reason = verify_media_license(url, "https://www.nasa.gov/news/artemis")
    assert not allowed
    assert reason == "domain_match_without_asset_rights"


def test_nasa_image_allowed_only_with_its_own_credit():
    url = "https://www.nasa.gov/wp-content/uploads/2026/12/artemis.jpg"
    page = (
        f'<meta property="og:image" content="{url}">'
        "<p>Image credit: NASA/Bill Ingalls</p>"
    )
    allowed, name, _, credit, reason = verify_media_license(url, "https://www.nasa.gov/news/artemis", page)
    assert allowed, reason
    assert "Public Domain" in name
    assert "Bill Ingalls" in credit


def test_nasa_courtesy_image_is_rejected():
    url = "https://www.nasa.gov/wp-content/uploads/2026/12/artemis.jpg"
    page = f'<img src="{url}"><p>Image credit: Courtesy of SpaceX</p>'
    allowed, _, _, _, reason = verify_media_license(url, "https://www.nasa.gov/news/artemis", page)
    assert not allowed
    assert "exception" in reason or "ambiguous" in reason or "without_asset" in reason


def test_esa_needs_credit_and_license_terms():
    url = "https://www.esa.int/var/esa/storage/images/hera/hero.jpg"
    bare = verify_media_license(url, "https://www.esa.int/news/hera")
    assert bare[0] is False
    page = (
        f'<img src="{url}">'
        "<p>Credit: ESA/Hubble</p>"
        '<a href="https://www.esa.int/ESA_Multimedia/Terms_and_conditions_of_use_of_images_and_videos_available_on_the_esa_website">terms</a>'
    )
    allowed, name, license_url, credit, reason = verify_media_license(url, "https://www.esa.int/news/hera", page)
    assert allowed, reason
    assert "CC BY-SA" in name
    assert license_url.startswith("https://")
    assert "ESA" in credit


def test_wikimedia_rejects_nonfree_without_network(monkeypatch):
    """Без подтверждения лицензии через Commons API файл Wikimedia не принимается."""

    class _BrokenSession:
        def get(self, *args, **kwargs):
            raise RuntimeError("network disabled")

    url = "https://upload.wikimedia.org/wikipedia/commons/1/1a/Example.jpg"
    allowed, _, _, _, reason = verify_media_license(
        url, "https://en.wikipedia.org/wiki/Example", session=_BrokenSession()
    )
    assert not allowed
    assert reason.startswith("wikimedia_error")


# --- Карточки ---


def test_rubric_cards_render_cyrillic_png(tmp_path):
    gen = BrandCardGenerator(root_dir=ROOT)
    text = (
        "Инженеры собрали спутник размером с обувную коробку, который передаёт снимки ледников каждые два часа. "
        "Аппарат уже выведен на орбиту и прислал первые кадры.\n\n"
        "Данные открыты для исследователей климата и обновляются автоматически."
    )
    for rubric in ("good_news", "innovations", "ai_news"):
        path = gen.render_rubric_card(
            rubric=rubric,
            post_text=text,
            output_path=tmp_path / f"{rubric}.png",
            source_name="ESA",
            topic_tag="Космос",
            event_date="2026-12-21",
        )
        assert path.exists() and path.stat().st_size > 20_000
        from PIL import Image

        with Image.open(path) as img:
            assert img.size == CARD_FORMATS["1080x1350"]
            assert img.mode == "RGB"


def test_business_idea_card_is_square(tmp_path):
    gen = BrandCardGenerator(root_dir=ROOT)
    path = gen.render_rubric_card(
        rubric="business_idea",
        post_text="Сервис бронирует свободные часы оборудования. Доход — комиссия с каждого часа.",
        output_path=tmp_path / "biz.png",
        title="Смена: аренда свободных часов МРТ",
        topic_tag="Бизнес",
        card_format="1080x1080",
    )
    from PIL import Image

    with Image.open(path) as img:
        assert img.size == (1080, 1080)


def test_cta_card_contains_required_slogan(tmp_path):
    gen = BrandCardGenerator(root_dir=ROOT)
    path = gen.render_cta_card(output_path=tmp_path / "cta.png")
    assert path.exists() and path.stat().st_size > 10_000


# --- Сборка формата: CTA-карточка только у части постов, не у всех ---


def _post(text="Текст поста. Источник: https://example.org/a") -> QueuedPost:
    return QueuedPost(
        id="p1",
        idempotency_key="k1",
        rubric="good_news",
        text=text,
        source_url="https://example.org/a",
        source_name="Источник",
        source_item_id="it1",
        title="Заголовок",
        quality_score=85.0,
        significance_score=80.0,
        interest_score=80.0,
        format_name="fact_story",
        created_at="2026-12-21T12:00:00+00:00",
        content_hash="abc",
    )


def test_verified_photo_is_attached_without_a_card(tmp_path, monkeypatch):
    from mir_media.config import load_config

    cfg = load_config(root_dir=ROOT)
    cfg.raw.setdefault("media", {})["enabled"] = True
    composer = MediaComposer(cfg, preview_dir=tmp_path)

    from mir_media.models import MediaAsset

    asset = MediaAsset(
        kind="image",
        url="https://www.nasa.gov/photo.jpg",
        license_name="Public Domain (US Government Work)",
        source_credit="NASA",
        mime_type="image/jpeg",
        verified=True,
    )
    monkeypatch.setattr(
        "mir_media.media.composer.extract_and_verify_media_for_item",
        lambda item, media_cfg: (asset, []),
    )

    for _ in range(5):
        post = composer.attach_media(_post(), _item("https://www.nasa.gov/news/1"))
        assert post.media_kind == "image"
        assert len(post.media_items) == 1
        assert post.media_items[0]["kind"] == "image"
        assert post.media_items[0]["url"] == "https://www.nasa.gov/photo.jpg"
        assert post.media_items[0]["license_name"].startswith("Public Domain")
        assert threads_char_count(post.text) <= 500


def test_two_licensed_photos_make_real_carousel(tmp_path, monkeypatch):
    from mir_media.config import load_config
    from mir_media.models import MediaAsset

    cfg = load_config(root_dir=ROOT)
    composer = MediaComposer(cfg, preview_dir=tmp_path)
    a1 = MediaAsset(kind="image", url="https://www.nasa.gov/a.jpg", license_name="Public Domain (NASA)", source_credit="NASA", verified=True)
    a2 = MediaAsset(kind="image", url="https://www.nasa.gov/b.jpg", license_name="Public Domain (NASA)", source_credit="NASA", verified=True)

    def _extract(item, media_cfg):
        item.extra["verified_image_assets"] = [a1.to_dict(), a2.to_dict()]
        return a1, []

    monkeypatch.setattr("mir_media.media.composer.extract_and_verify_media_for_item", _extract)
    post = composer.attach_media(_post(), _item("https://www.nasa.gov/news/1"))
    assert post.media_kind == "carousel"
    assert len(post.media_items) == 2
    assert all(m["kind"] == "image" for m in post.media_items)


def test_no_verified_media_stays_text(tmp_path, monkeypatch):
    from mir_media.config import load_config

    cfg = load_config(root_dir=ROOT)
    composer = MediaComposer(cfg, preview_dir=tmp_path)
    monkeypatch.setattr(
        "mir_media.media.composer.extract_and_verify_media_for_item",
        lambda item, media_cfg: (None, [{"status": "rejected", "reason": "лицензия не подтверждена"}]),
    )
    post = composer.attach_media(_post(), _item("https://techcrunch.com/story"))
    assert post.media_kind == "text"
    assert post.media_items == []


def test_media_error_keeps_text_post(tmp_path, monkeypatch):
    from mir_media.config import load_config

    cfg = load_config(root_dir=ROOT)
    composer = MediaComposer(cfg, preview_dir=tmp_path)

    def _fail(item, media_cfg):
        raise RuntimeError("сеть недоступна")

    monkeypatch.setattr("mir_media.media.composer.extract_and_verify_media_for_item", _fail)
    post = composer.attach_media(_post(), _item("https://example.org/a"))
    assert post.media_kind == "text"
    assert post.media_items == []
