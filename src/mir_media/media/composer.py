"""К посту прикрепляется реальное фото/видео события или карусель реальных кадров.

Текст остаётся текстом Threads и на изображение не накладывается.
Текстовые фирменные карточки не подменяют отсутствующее фото.
Если легального кадра нет — публикуется только текст.
"""

from __future__ import annotations

import hashlib
import logging
from typing import List, Optional

from mir_media.config import AppConfig
from mir_media.media.extractor import extract_and_verify_media_for_item
from mir_media.models import MediaAsset, NewsItem, QueuedPost
from mir_media.security import threads_char_count

logger = logging.getLogger("mir_media.media.composer")


class MediaComposer:
    """Подбирает видео, фото или карусель из подтверждённых материалов."""

    def __init__(self, config: AppConfig, preview_dir: Optional[object] = None) -> None:
        self.config = config
        self.media_cfg = config.media

    def attach_media(self, post: QueuedPost, item: Optional[NewsItem] = None) -> QueuedPost:
        if not self.media_cfg.get("enabled", True):
            return post
        try:
            post = self._attach(post, item)
            return self._add_credit(post)
        except Exception as exc:
            logger.warning("Медиа для поста %s пропущено (остаётся текст): %s", post.id, exc)
            post.media_kind = "text"
            post.media_items = []
            return post

    @staticmethod
    def _add_credit(post: QueuedPost) -> QueuedPost:
        """Лицензии CC BY требуют указать автора. Не помещается подпись — публикуем без медиа."""
        if not post.media_items:
            return post
        credits: List[str] = []
        for media in post.media_items:
            lic = str(media.get("license_name") or "")
            credit = " ".join(str(media.get("source_credit") or "").split())[:70].strip()
            if "nasa" in lic.lower():
                line = "NASA"
            elif lic.lower().startswith("cc") and "cc0" not in lic.lower():
                line = f"{credit or 'Wikimedia Commons'}, {lic}"
            else:
                continue
            if line not in credits:
                credits.append(line)
        if not credits:
            return post
        label = "Видео" if post.media_kind == "video" else "Фото"
        text = f"{post.text}\n{label}: {'; '.join(credits)}"
        if threads_char_count(text) > 500:
            post.media_kind = "text"
            post.media_items = []
            return post
        post.text = text
        return post

    def _attach(self, post: QueuedPost, item: Optional[NewsItem]) -> QueuedPost:
        verified: Optional[MediaAsset] = None
        if item is not None:
            verified, audit = extract_and_verify_media_for_item(item, self.media_cfg)
            if audit:
                rejected = sum(1 for entry in audit if entry.get("status") == "rejected")
                logger.info(
                    "Медиа-аудит %s: принято=%s, отклонено=%d",
                    item.id,
                    verified.license_name if verified else "нет",
                    rejected,
                )

        if verified is None:
            post.media_kind = "text"
            post.media_items = []
            return post

        if verified.kind == "video":
            post.media_kind = "video"
            post.media_items = [verified.to_dict()]
            return post

        extras: List[dict] = []
        if item is not None:
            extras = list(item.extra.get("verified_image_assets") or [])
        max_slides = int(self.media_cfg.get("max_carousel_images", 5))
        allow_carousel = bool(self.media_cfg.get("allow_image_carousel", True))
        if allow_carousel and len(extras) >= 2:
            slides = extras[:max_slides]
            post.media_kind = "carousel"
            post.media_items = slides
            return post

        post.media_kind = "image"
        post.media_items = [verified.to_dict()]
        return post


def media_fingerprint(post: QueuedPost) -> str:
    raw = "|".join(f"{item.get('kind')}:{item.get('url')}" for item in (post.media_items or []))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
