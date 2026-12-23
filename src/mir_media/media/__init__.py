"""Модуль визуального медиа M1R NEWS 2.0: лицензионная проверка фото/видео, карточки Pillow и хостинг."""

from mir_media.media.cards import BrandCardGenerator, CARD_FORMATS
from mir_media.media.extractor import (
    extract_and_verify_media_for_item,
    validate_image_candidate,
    validate_video_candidate,
    verify_media_license,
)
from mir_media.media.composer import MediaComposer
from mir_media.media.hosting import MediaHostingManager

__all__ = [
    "BrandCardGenerator",
    "CARD_FORMATS",
    "MediaComposer",
    "MediaHostingManager",
    "extract_and_verify_media_for_item",
    "validate_image_candidate",
    "validate_video_candidate",
    "verify_media_license",
]
