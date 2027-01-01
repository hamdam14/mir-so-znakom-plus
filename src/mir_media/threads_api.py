"""Клиент официального Meta Threads API v1.0.

Документация (проверено в декабре 2026):
- Базовый URL: https://graph.threads.net/v1.0 (или graph.threads.com/v1.0)
- Разрешения: threads_basic, threads_content_publish, threads_manage_insights
- Лимит постов API: 250 / 24 часа (проверка через GET /{user_id}/threads_publishing_limit)
- Лимит текста: 500 символов (эмодзи считаются по UTF-8 байтам), <= 5 ссылок
- Обновление долгоживущего 60-дневного токена:
  GET https://graph.threads.net/refresh_access_token?grant_type=th_refresh_token&access_token=...

Запрещено: массовые подписки, лайки, автокомментарии и любые спам-действия.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

from mir_media.budget import BudgetGuard
from mir_media.config import AppConfig
from mir_media.models import PublishedPostRecord, QueuedPost
from mir_media.security import is_safe_http_url, scrub_secrets, threads_char_count
from mir_media.storage import StateStore, utc_now_iso

logger = logging.getLogger("mir_media.threads_api")

URL_IN_TEXT_RE = re.compile(r"https?://\S+", re.IGNORECASE)


class ThreadsAPIError(RuntimeError):
    """Общая ошибка официального Threads API."""

    def __init__(self, message: str, status_code: Optional[int] = None, error_code: Optional[int] = None) -> None:
        super().__init__(scrub_secrets(message))
        self.status_code = status_code
        self.error_code = error_code


class ThreadsAuthError(ThreadsAPIError):
    """Истёкший токен, отозванные разрешения или неверные учётные данные."""


class ThreadsRateLimitError(ThreadsAPIError):
    """Достигнут лимит Threads API (250 постов / 24 ч или rate limit приложения)."""


class ThreadsClient:
    """Официальный клиент Meta Threads API с защитой от дублей и режимом DRY_RUN."""

    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        budget: BudgetGuard,
        user_id: Optional[str] = None,
        access_token: Optional[str] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.config = config
        self.store = store
        self.budget = budget
        self.user_id = (user_id if user_id is not None else os.getenv("THREADS_USER_ID", "")).strip()
        self.access_token = (
            access_token if access_token is not None else os.getenv("THREADS_ACCESS_TOKEN", "")
        ).strip()
        self.session = session or requests.Session()
        self.base_url = str(config.threads.get("api_base_url", "https://graph.threads.net/v1.0")).rstrip("/")
        self.refresh_base_url = str(config.threads.get("refresh_base_url", "https://graph.threads.net")).rstrip("/")
        self.timeout = int(config.threads.get("request_timeout_seconds", 25))
        self.max_retries = int(config.threads.get("max_retries", 3))

    @property
    def is_configured(self) -> bool:
        return bool(self.user_id and self.access_token)

    def _require_auth(self) -> None:
        if not self.is_configured:
            raise ThreadsAuthError("THREADS_USER_ID или THREADS_ACCESS_TOKEN не заданы")

    def _handle_api_error(self, resp: requests.Response) -> None:
        code = resp.status_code
        err_code = None
        err_msg = resp.text[:300]
        try:
            body = resp.json()
            err_obj = body.get("error", {}) if isinstance(body, dict) else {}
            if isinstance(err_obj, dict) and err_obj:
                err_code = err_obj.get("code")
                err_msg = str(err_obj.get("message") or err_msg)
        except ValueError:
            pass

        safe_msg = scrub_secrets(f"Threads API HTTP {code} (code={err_code}): {err_msg}")
        # Код 190 = Invalid OAuth 2.0 Access Token / expired permissions; 10/200 = permission error
        if code in (401, 403) or err_code in (190, 10, 200):
            raise ThreadsAuthError(safe_msg, status_code=code, error_code=err_code)
        if code == 429 or err_code in (4, 17, 32, 613):
            raise ThreadsRateLimitError(safe_msg, status_code=code, error_code=err_code)
        raise ThreadsAPIError(safe_msg, status_code=code, error_code=err_code)

    def _request(
        self,
        method: str,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        is_publish: bool = False,
        retry_on_read_timeout: bool = True,
    ) -> Dict[str, Any]:
        """Безопасный HTTP-запрос с экспоненциальными повторами на временных ошибках."""
        headers = {"Authorization": f"Bearer {self.access_token}"} if self.access_token else {}
        last_exc: Optional[Exception] = None

        for attempt in range(self.max_retries):
            try:
                resp = self.session.request(
                    method=method,
                    url=url,
                    params=params,
                    data=data,
                    headers=headers,
                    timeout=self.timeout,
                )
                self.budget.record_threads_call(is_publish=is_publish)
                if 200 <= resp.status_code < 300:
                    return resp.json() if resp.content else {}

                if resp.status_code in (500, 502, 503, 504) and attempt < self.max_retries - 1:
                    time.sleep(2.0 * (2 ** attempt))
                    continue
                self._handle_api_error(resp)
            except (ThreadsAuthError, ThreadsRateLimitError):
                raise
            except ThreadsAPIError:
                raise
            except requests.ReadTimeout as exc:
                last_exc = exc
                if retry_on_read_timeout and attempt < self.max_retries - 1:
                    time.sleep(2.0 * (2 ** attempt))
                    continue
                raise ThreadsAPIError(f"Таймаут ответа Threads API: {type(exc).__name__}: {exc}") from exc
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self.max_retries - 1:
                    time.sleep(2.0 * (2 ** attempt))
                    continue
                raise ThreadsAPIError(f"Сетевая ошибка Threads API: {type(exc).__name__}: {exc}") from exc

        raise ThreadsAPIError(f"Превышено число попыток Threads API: {last_exc}")

    # ---- Проверка профиля, разрешений и квот ----

    def verify_token_and_profile(self) -> Dict[str, Any]:
        """Проверяет валидность токена через GET /{user_id}?fields=id,username."""
        self._require_auth()
        return self._request(
            "GET",
            f"{self.base_url}/{self.user_id}",
            params={"fields": "id,username"},
        )

    def get_publishing_limit(self) -> Dict[str, Any]:
        """Запрашивает текущий лимит публикаций (quota_usage / quota_total за 24ч)."""
        self._require_auth()
        res = self._request(
            "GET",
            f"{self.base_url}/{self.user_id}/threads_publishing_limit",
            params={"fields": "quota_usage,config"},
        )
        entries = res.get("data", [])
        if entries and isinstance(entries[0], dict):
            entry = entries[0]
            cfg = entry.get("config", {}) or {}
            return {
                "quota_usage": int(entry.get("quota_usage", 0)),
                "quota_total": int(cfg.get("quota_total", 250)),
                "quota_duration": int(cfg.get("quota_duration", 86400)),
            }
        return {"quota_usage": 0, "quota_total": 250, "quota_duration": 86400}

    # ---- Проверка формата поста перед отправкой ----

    @staticmethod
    def validate_post_payload(text: str, link_attachment: Optional[str] = None) -> None:
        if not text or not text.strip():
            raise ValueError("Текст поста не может быть пустым")
        char_len = threads_char_count(text)
        if char_len > 500:
            raise ValueError(f"Длина поста ({char_len}) превышает жёсткий лимит Threads API (500)")
        urls = set(URL_IN_TEXT_RE.findall(text))
        if link_attachment:
            if not is_safe_http_url(link_attachment):
                raise ValueError(f"Небезопасный или некорректный link_attachment: {link_attachment}")
            urls.add(link_attachment)
        if len(urls) > 5:
            raise ValueError(f"Превышен лимит Threads API на число ссылок ({len(urls)} > 5)")

    # ---- Двухшаговая публикация с защитой от двойного постинга ----

    def create_text_container(
        self,
        text: str,
        link_attachment: Optional[str] = None,
        topic_tag: Optional[str] = None,
    ) -> str:
        """Шаг 1: POST /{user_id}/threads (media_type=TEXT)."""
        self._require_auth()
        self.validate_post_payload(text, link_attachment)
        payload: Dict[str, Any] = {
            "media_type": "TEXT",
            "text": text,
        }
        if link_attachment:
            payload["link_attachment"] = link_attachment
        if topic_tag and self.config.style.get("enable_threads_topic_tag", True):
            clean_tag = topic_tag.strip().lstrip("#").replace(".", "").replace("&", "").strip()[:50]
            if clean_tag:
                payload["topic_tag"] = clean_tag
        try:
            res = self._request(
                "POST",
                f"{self.base_url}/{self.user_id}/threads",
                data=payload,
                is_publish=True,
                retry_on_read_timeout=False,
            )
        except ThreadsAPIError as exc:
            # Безопасный fallback: если Threads API отклонил topic_tag (HTTP 400), повторяем создание контейнера без него
            if "topic_tag" in payload and not isinstance(exc, (ThreadsAuthError, ThreadsRateLimitError)) and exc.status_code == 400:
                logger.warning("Threads API отклонил topic_tag='%s' (%s) — повторяю без topic_tag", payload["topic_tag"], exc)
                payload.pop("topic_tag", None)
                res = self._request(
                    "POST",
                    f"{self.base_url}/{self.user_id}/threads",
                    data=payload,
                    is_publish=True,
                    retry_on_read_timeout=False,
                )
            else:
                raise
        creation_id = str(res.get("id") or "").strip()
        if not creation_id:
            raise ThreadsAPIError(f"Threads API не вернул creation_id: {res}")
        return creation_id

    def _clean_topic_tag(self, topic_tag: Optional[str]) -> Optional[str]:
        if not topic_tag or not self.config.style.get("enable_threads_topic_tag", True):
            return None
        clean = topic_tag.strip().lstrip("#").replace(".", "").replace("&", "").strip()[:50]
        return clean or None

    def create_media_container(
        self,
        media_type: str,
        media_url: str,
        text: Optional[str] = None,
        topic_tag: Optional[str] = None,
        is_carousel_item: bool = False,
    ) -> str:
        """Создаёт контейнер IMAGE или VIDEO. media_url обязан быть публичным HTTPS.

        Для карусели элемент создаётся с is_carousel_item=true и без текста/topic_tag
        (текст задаётся только на родительском контейнере CAROUSEL).
        """
        self._require_auth()
        if media_type not in ("IMAGE", "VIDEO"):
            raise ValueError(f"Неподдерживаемый media_type: {media_type}")
        if not is_safe_http_url(media_url):
            raise ValueError(f"Медиа URL должен быть публичным http(s): {media_url}")

        url_field = "image_url" if media_type == "IMAGE" else "video_url"
        payload: Dict[str, Any] = {"media_type": media_type, url_field: media_url}
        if is_carousel_item:
            payload["is_carousel_item"] = "true"
        else:
            if text:
                self.validate_post_payload(text)
                payload["text"] = text
            clean_tag = self._clean_topic_tag(topic_tag)
            if clean_tag:
                payload["topic_tag"] = clean_tag

        def _post(data: Dict[str, Any]) -> Dict[str, Any]:
            return self._request(
                "POST",
                f"{self.base_url}/{self.user_id}/threads",
                data=data,
                is_publish=True,
                retry_on_read_timeout=False,
            )

        try:
            res = _post(payload)
        except ThreadsAPIError as exc:
            if "topic_tag" in payload and not isinstance(exc, (ThreadsAuthError, ThreadsRateLimitError)) and exc.status_code == 400:
                logger.warning("Threads API отклонил topic_tag для %s — повтор без тега", media_type)
                payload.pop("topic_tag", None)
                res = _post(payload)
            else:
                raise
        creation_id = str(res.get("id") or "").strip()
        if not creation_id:
            raise ThreadsAPIError(f"Threads API не вернул creation_id для {media_type}: {res}")
        return creation_id

    def create_carousel_container(
        self,
        children_ids: List[str],
        text: str,
        topic_tag: Optional[str] = None,
    ) -> str:
        """Создаёт родительский контейнер CAROUSEL из 2–20 готовых элементов."""
        self._require_auth()
        if not (2 <= len(children_ids) <= 20):
            raise ValueError(f"Карусель требует от 2 до 20 элементов, получено {len(children_ids)}")
        self.validate_post_payload(text)
        payload: Dict[str, Any] = {
            "media_type": "CAROUSEL",
            "children": ",".join(children_ids),
            "text": text,
        }
        clean_tag = self._clean_topic_tag(topic_tag)
        if clean_tag:
            payload["topic_tag"] = clean_tag
        try:
            res = self._request(
                "POST",
                f"{self.base_url}/{self.user_id}/threads",
                data=payload,
                is_publish=True,
                retry_on_read_timeout=False,
            )
        except ThreadsAPIError as exc:
            if "topic_tag" in payload and not isinstance(exc, (ThreadsAuthError, ThreadsRateLimitError)) and exc.status_code == 400:
                payload.pop("topic_tag", None)
                res = self._request(
                    "POST",
                    f"{self.base_url}/{self.user_id}/threads",
                    data=payload,
                    is_publish=True,
                    retry_on_read_timeout=False,
                )
            else:
                raise
        creation_id = str(res.get("id") or "").strip()
        if not creation_id:
            raise ThreadsAPIError(f"Threads API не вернул creation_id карусели: {res}")
        return creation_id

    def wait_for_media_container(self, creation_id: str, media_type: str) -> str:
        """Ожидает готовности контейнера. Видео обрабатывается дольше изображений."""
        if media_type == "VIDEO":
            interval = float(self.config.media.get("video_poll_interval_seconds", 5))
            max_attempts = int(self.config.media.get("video_poll_max_attempts", 18))
        else:
            interval = float(self.config.threads.get("container_poll_interval_seconds", 3))
            max_attempts = int(self.config.threads.get("container_poll_max_attempts", 10))
        status = "IN_PROGRESS"
        for attempt in range(max_attempts):
            info = self.get_container_status(creation_id)
            status = str(info.get("status") or "FINISHED").upper()
            if status in ("FINISHED", "PUBLISHED"):
                return status
            if status in ("ERROR", "EXPIRED"):
                err = info.get("error_message") or status
                raise ThreadsAPIError(f"Медиа-контейнер {creation_id} завершился со статусом {status}: {err}")
            if attempt < max_attempts - 1:
                time.sleep(interval)
        return status

    def get_container_status(self, creation_id: str) -> Dict[str, Any]:
        """Проверка готовности контейнера: IN_PROGRESS | FINISHED | PUBLISHED | ERROR | EXPIRED."""
        self._require_auth()
        return self._request(
            "GET",
            f"{self.base_url}/{creation_id}",
            params={"fields": "id,status,error_message"},
        )

    def wait_for_container(self, creation_id: str) -> str:
        interval = float(self.config.threads.get("container_poll_interval_seconds", 3))
        max_attempts = int(self.config.threads.get("container_poll_max_attempts", 10))
        status = "IN_PROGRESS"
        for attempt in range(max_attempts):
            info = self.get_container_status(creation_id)
            status = str(info.get("status") or "FINISHED").upper()
            if status in ("FINISHED", "PUBLISHED"):
                return status
            if status in ("ERROR", "EXPIRED"):
                err = info.get("error_message") or status
                raise ThreadsAPIError(f"Контейнер {creation_id} завершился со статусом {status}: {err}")
            if attempt < max_attempts - 1:
                time.sleep(interval)
        return status

    def publish_container(self, creation_id: str) -> str:
        """Шаг 2: POST /{user_id}/threads_publish."""
        self._require_auth()
        res = self._request(
            "POST",
            f"{self.base_url}/{self.user_id}/threads_publish",
            data={"creation_id": creation_id},
            is_publish=True,
        )
        media_id = str(res.get("id") or "").strip()
        if not media_id:
            raise ThreadsAPIError(f"Threads API не вернул media_id после публикации: {res}")
        return media_id

    def verify_published_post(self, media_id: str) -> Dict[str, Any]:
        """Проверяет опубликованный пост и получает его permalink."""
        self._require_auth()
        return self._request(
            "GET",
            f"{self.base_url}/{media_id}",
            params={"fields": "id,permalink,timestamp,media_type"},
        )

    def publish_queued_post(self, post: QueuedPost, dry_run: Optional[bool] = None) -> PublishedPostRecord:
        """Публикует пост из очереди с полной защитой от повторной публикации и поддержкой DRY_RUN."""
        is_dry = self.config.dry_run if dry_run is None else dry_run

        if self.config.emergency_stop:
            raise RuntimeError("Публикация заблокирована: включён режим EMERGENCY_STOP")

        if self.store.is_idempotency_key_published(post.idempotency_key, dry_run=is_dry):
            raise RuntimeError(f"Пост {post.id} уже был опубликован (idempotency_key={post.idempotency_key})")

        use_link_att = bool(self.config.style.get("use_link_attachment", True))
        link_attachment = post.source_url if (use_link_att and post.source_url) else None
        self.validate_post_payload(post.text, link_attachment)

        tz = ZoneInfo(self.config.timezone_name)
        now_utc = datetime.now(timezone.utc)
        local_hour = now_utc.astimezone(tz).hour

        if is_dry:
            sim_id = f"dry_{post.id}"
            post.status = "dry_run"
            post.published_media_id = sim_id
            post.permalink = f"https://www.threads.net/t/{sim_id}"
            post.published_at = utc_now_iso()
            self.store.update_queued_post(post)

            rec = PublishedPostRecord(
                id=post.id,
                idempotency_key=post.idempotency_key,
                media_id=sim_id,
                permalink=post.permalink,
                rubric=post.rubric,
                title=post.title,
                text=post.text,
                source_url=post.source_url,
                source_name=post.source_name,
                published_at=post.published_at,
                published_local_hour=local_hour,
                format_name=post.format_name,
                content_hash=post.content_hash,
                dry_run=True,
                is_sponsored=post.is_sponsored,
                partner_id=post.partner_id,
                media_kind=post.media_kind,
                media_items=list(post.media_items or []),
                topic_tag=post.topic_tag,
                has_discussion_question=post.has_discussion_question,
                has_subscribe_cta=post.has_subscribe_cta,
                unique_viewers=None,
                follows_from_post=None,
                non_follower_views=None,
            )
            self.store.record_published_post(rec)
            logger.info("[DRY_RUN] Симулирована публикация [%s] %s (%d симв.)", post.rubric, post.id, threads_char_count(post.text))
            return rec

        # Реальная публикация через официальный API
        self._require_auth()

        # Визуальные форматы M1R NEWS 2.0: при любой ошибке медиа публикуем текст
        if post.media_kind in ("image", "video", "carousel") and post.media_items:
            try:
                return self._publish_media_post(post, link_attachment, local_hour)
            except (ThreadsAuthError, ThreadsRateLimitError):
                raise
            except Exception as exc:
                logger.warning(
                    "Медиа-публикация поста %s не удалась (%s) — публикую текстом", post.id, exc
                )
                post.media_kind = "text"
                post.media_items = []
                post.creation_id = None
                post.last_error = f"media_fallback_to_text: {exc}"
                self.store.update_queued_post(post)

        limit_info = self.get_publishing_limit()
        hard_cap = min(
            int(limit_info.get("quota_total", 250)),
            int(self.config.threads.get("hard_daily_api_cap", 20)),
        )
        if int(limit_info.get("quota_usage", 0)) >= hard_cap:
            raise ThreadsRateLimitError(
                f"Достигнут лимит публикаций Threads за 24 часа ({limit_info['quota_usage']}/{hard_cap})"
            )

        post.attempts += 1
        creation_id = post.creation_id

        # Защита от двойной публикации: если creation_id уже создан в прошлой попытке, не создаём новый контейнер
        if not creation_id:
            creation_id = self.create_text_container(
                post.text,
                link_attachment=link_attachment,
                topic_tag=post.topic_tag,
            )
            post.creation_id = creation_id
            post.status = "container_created"
            self.store.update_queued_post(post)

        try:
            status = self.wait_for_container(creation_id)
        except ThreadsAPIError as exc:
            if "EXPIRED" in str(exc):
                post.status = "expired"
                post.creation_id = None
                post.last_error = str(exc)
                self.store.update_queued_post(post)
            raise

        if status == "IN_PROGRESS":
            raise ThreadsAPIError(
                f"Контейнер {creation_id} всё ещё обрабатывается (IN_PROGRESS) — публикация будет продолжена на следующем запуске"
            )

        # По документации Threads: для статуса FINISHED публикует контейнер, а для PUBLISHED возвращает существующий media_id без дубликата
        media_id = self.publish_container(creation_id)

        permalink = ""
        try:
            verified = self.verify_published_post(media_id)
            permalink = str(verified.get("permalink") or "")
        except Exception as exc:
            logger.warning("Пост %s опубликован, но не удалось прочитать permalink: %s", media_id, exc)

        pub_iso = utc_now_iso()
        post.status = "published"
        post.published_media_id = media_id
        post.permalink = permalink
        post.published_at = pub_iso
        post.last_error = ""
        self.store.update_queued_post(post)

        rec = PublishedPostRecord(
            id=post.id,
            idempotency_key=post.idempotency_key,
            media_id=media_id,
            permalink=permalink,
            rubric=post.rubric,
            title=post.title,
            text=post.text,
            source_url=post.source_url,
            source_name=post.source_name,
            published_at=pub_iso,
            published_local_hour=local_hour,
            format_name=post.format_name,
            content_hash=post.content_hash,
            dry_run=False,
            is_sponsored=post.is_sponsored,
            partner_id=post.partner_id,
            media_kind=post.media_kind,
            media_items=list(post.media_items or []),
            topic_tag=post.topic_tag,
            has_discussion_question=post.has_discussion_question,
            has_subscribe_cta=post.has_subscribe_cta,
            unique_viewers=None,
            follows_from_post=None,
            non_follower_views=None,
        )
        self.store.record_published_post(rec)
        logger.info("Опубликован пост в Threads: media_id=%s rubric=%s kind=%s", media_id, post.rubric, post.media_kind)
        return rec

    def _publish_media_post(
        self,
        post: QueuedPost,
        link_attachment: Optional[str],
        local_hour: int,
    ) -> PublishedPostRecord:
        """Публикует IMAGE, VIDEO или CAROUSEL. Бросает исключение при ошибке медиа —
        вызывающий код откатывается на текстовую публикацию."""
        limit_info = self.get_publishing_limit()
        hard_cap = min(
            int(limit_info.get("quota_total", 250)),
            int(self.config.threads.get("hard_daily_api_cap", 20)),
        )
        if int(limit_info.get("quota_usage", 0)) >= hard_cap:
            raise ThreadsRateLimitError(
                f"Достигнут лимит публикаций Threads за 24 часа ({limit_info['quota_usage']}/{hard_cap})"
            )

        post.attempts += 1
        items = [m for m in (post.media_items or []) if is_safe_http_url(str(m.get("url") or ""))]
        if not items:
            raise ThreadsAPIError("Нет публичных HTTPS URL медиа для публикации")

        if post.media_kind == "carousel" and len(items) >= 2:
            child_ids: List[str] = []
            for item in items[:20]:
                child_ids.append(
                    self.create_media_container("IMAGE", str(item["url"]), is_carousel_item=True)
                )
            for cid in child_ids:
                self.wait_for_media_container(cid, "IMAGE")
            creation_id = self.create_carousel_container(child_ids, post.text, topic_tag=post.topic_tag)
            ready_type = "IMAGE"
        else:
            first = items[0]
            mtype = "VIDEO" if post.media_kind == "video" else "IMAGE"
            creation_id = self.create_media_container(
                mtype,
                str(first["url"]),
                text=post.text,
                topic_tag=post.topic_tag,
            )
            ready_type = mtype

        post.creation_id = creation_id
        post.status = "container_created"
        self.store.update_queued_post(post)

        status = self.wait_for_media_container(creation_id, ready_type)
        if status == "IN_PROGRESS":
            raise ThreadsAPIError(
                f"Медиа-контейнер {creation_id} ещё обрабатывается — публикация продолжится на следующем запуске"
            )

        media_id = self.publish_container(creation_id)
        permalink = ""
        try:
            verified = self.verify_published_post(media_id)
            permalink = str(verified.get("permalink") or "")
        except Exception as exc:
            logger.warning("Пост %s опубликован, но permalink недоступен: %s", media_id, exc)

        pub_iso = utc_now_iso()
        post.status = "published"
        post.published_media_id = media_id
        post.permalink = permalink
        post.published_at = pub_iso
        post.last_error = ""
        self.store.update_queued_post(post)

        rec = PublishedPostRecord(
            id=post.id,
            idempotency_key=post.idempotency_key,
            media_id=media_id,
            permalink=permalink,
            rubric=post.rubric,
            title=post.title,
            text=post.text,
            source_url=post.source_url,
            source_name=post.source_name,
            published_at=pub_iso,
            published_local_hour=local_hour,
            format_name=post.format_name,
            content_hash=post.content_hash,
            dry_run=False,
            is_sponsored=post.is_sponsored,
            partner_id=post.partner_id,
            media_kind=post.media_kind,
            media_items=list(post.media_items or []),
            topic_tag=post.topic_tag,
            has_discussion_question=post.has_discussion_question,
            has_subscribe_cta=post.has_subscribe_cta,
            unique_viewers=None,
            follows_from_post=None,
            non_follower_views=None,
        )
        self.store.record_published_post(rec)
        logger.info("Опубликован %s-пост в Threads: media_id=%s", post.media_kind, media_id)
        return rec

    # ---- Обновление долгоживущего 60-дневного токена ----

    def refresh_long_lived_token(self, persist_meta: bool = True) -> Dict[str, Any]:
        """Продлевает действующий долгоживущий токен Threads ещё на 60 дней.

        Официальный endpoint:
        GET https://graph.threads.net/refresh_access_token?grant_type=th_refresh_token&access_token=<TOKEN>
        """
        if not self.access_token:
            raise ThreadsAuthError("THREADS_ACCESS_TOKEN не задан")
        # Для /refresh_access_token Meta принимает access_token как query-параметр
        resp = self.session.get(
            f"{self.refresh_base_url}/refresh_access_token",
            params={
                "grant_type": "th_refresh_token",
                "access_token": self.access_token,
            },
            timeout=self.timeout,
        )
        self.budget.record_threads_call(is_publish=False)
        if not (200 <= resp.status_code < 300):
            self._handle_api_error(resp)
        data = resp.json()
        new_token = str(data.get("access_token") or "").strip()
        expires_in = int(data.get("expires_in") or (60 * 86400))
        if not new_token:
            raise ThreadsAPIError("Ответ refresh_access_token не содержит access_token")

        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(seconds=expires_in)).replace(microsecond=0).isoformat()
        self.access_token = new_token
        if persist_meta:
            self.store.update_meta(
                {
                    "token_updated_at": now.replace(microsecond=0).isoformat(),
                    "token_expires_at": expires_at,
                }
            )
        return {
            "access_token": new_token,
            "expires_in": expires_in,
            "expires_at": expires_at,
        }

    # ---- Официальные метрики Threads Insights API ----

    def get_media_insights(self, media_id: str) -> Dict[str, int]:
        """Собирает метрики конкретного поста: views, likes, replies, reposts, quotes, shares."""
        self._require_auth()
        metrics_list = "views,likes,replies,reposts,quotes,shares"
        res = self._request(
            "GET",
            f"{self.base_url}/{media_id}/insights",
            params={"metric": metrics_list},
        )
        out: Dict[str, int] = {}
        for item in res.get("data", []):
            name = str(item.get("name") or "")
            values = item.get("values") or []
            if values and isinstance(values[0], dict):
                out[name] = int(values[0].get("value") or 0)
            elif "total_value" in item and isinstance(item["total_value"], dict):
                out[name] = int(item["total_value"].get("value") or 0)
        return out

    def get_user_followers_count(self) -> Optional[int]:
        """Возвращает текущее число подписчиков (без since/until согласно документации Threads)."""
        self._require_auth()
        res = self._request(
            "GET",
            f"{self.base_url}/{self.user_id}/threads_insights",
            params={"metric": "followers_count"},
        )
        for item in res.get("data", []):
            if item.get("name") == "followers_count":
                tv = item.get("total_value")
                if isinstance(tv, dict) and "value" in tv:
                    return int(tv["value"])
                vals = item.get("values") or []
                if vals and isinstance(vals[0], dict):
                    return int(vals[0].get("value") or 0)
        return None


def update_github_repo_secret(
    repo_full_name: str,
    secret_name: str,
    secret_value: str,
    gh_pat: str,
    session: Optional[requests.Session] = None,
) -> Tuple[bool, str]:
    """Опциональное автообновление секрета GitHub Actions после refresh_access_token (0 евро).

    Требует опциональный пакет PyNaCl и Fine-Grained PAT с правом Secrets: Write.
    """
    try:
        from nacl import encoding, public  # type: ignore
    except ImportError:
        return False, "PyNaCl не установлен — автообновление секрета недоступно"

    sess = session or requests.Session()
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {gh_pat}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    key_resp = sess.get(
        f"https://api.github.com/repos/{repo_full_name}/actions/secrets/public-key",
        headers=headers,
        timeout=15,
    )
    if key_resp.status_code != 200:
        return False, f"Не удалось получить public-key репозитория (HTTP {key_resp.status_code})"
    key_data = key_resp.json()
    pub_key = public.PublicKey(key_data["key"].encode("utf-8"), encoding.Base64Encoder())
    sealed_box = public.SealedBox(pub_key)
    encrypted = base64.b64encode(sealed_box.encrypt(secret_value.encode("utf-8"))).decode("utf-8")

    put_resp = sess.put(
        f"https://api.github.com/repos/{repo_full_name}/actions/secrets/{secret_name}",
        headers=headers,
        json={"encrypted_value": encrypted, "key_id": key_data["key_id"]},
        timeout=15,
    )
    if put_resp.status_code in (201, 204):
        return True, f"Секрет {secret_name} успешно обновлён в {repo_full_name}"
    return False, f"Ошибка обновления секрета {secret_name}: HTTP {put_resp.status_code}"
