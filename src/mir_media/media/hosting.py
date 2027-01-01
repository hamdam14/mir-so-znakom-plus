"""Бесплатный публичный HTTPS-хостинг сгенерированных карточек M1R NEWS 2.0 (0 €).

Сгенерированные PNG публикуются в отдельную orphan-ветку `media` того же public-репозитория
и раздаются через jsDelivr CDN:

    https://cdn.jsdelivr.net/gh/{owner}/{repo}@{branch}/{filename}

- Секреты в URL и файлах отсутствуют (только публичные PNG).
- Ветка `media` не затрагивает `main` и `state`.
- Адрес указывает на коммит, не на имя ветки: у jsDelivr ветка кэшируется до 12 часов.
- Перед возвратом URL проверяется ответ 200 и Content-Type image/* для facebookexternalhit.
- Файлы старше keep_media_days удаляются с кончика ветки. Уже выданный адрес коммита
  остаётся доступным: так опубликованный пост не теряет картинку. Удаление не стирает
  историю коммита.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger("mir_media.media.hosting")

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _run_git(args: List[str], cwd: Path, timeout: int = 40) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class MediaHostingManager:
    """Публикует PNG-карточки в ветку `media` и возвращает публичный HTTPS URL."""

    def __init__(
        self,
        repo_dir: Path,
        repo_slug: str,
        branch: str = "media",
        keep_days: int = 7,
        enabled: bool = True,
    ) -> None:
        self.repo_dir = Path(repo_dir)
        self.repo_slug = repo_slug.strip().strip("/")
        self.branch = branch.strip() or "media"
        self.keep_days = max(1, int(keep_days))
        self.enabled = enabled and bool(self.repo_slug)
        self.worktree_dir = self.repo_dir / ".media-worktree"

    def public_url_for(self, filename: str, commit: str) -> str:
        """URL конкретного коммита, а не ветки.

        У jsDelivr адрес вида @media кэшируется до 12 часов на edge (s-maxage=43200)
        и до 7 суток в браузере (max-age=604800). Удалённый или обновлённый файл
        ещё долго отдаётся старым. Адрес коммита неизменяем: Threads забирает
        ровно тот PNG, который мы проверили.
        """
        safe = _SAFE_NAME_RE.sub("-", Path(filename).name)
        return f"https://raw.githubusercontent.com/{self.repo_slug}/{commit}/{safe}"

    def _url_is_public_image(self, url: str) -> bool:
        """Проверяет, что файл открывается без авторизации и с типом изображения.

        Так же ходит User-Agent, которым Threads/Facebook забирает image_url.
        """
        request = urllib.request.Request(
            url,
            method="HEAD",
            headers={"User-Agent": "facebookexternalhit/1.1"},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                content_type = (response.headers.get("Content-Type") or "").lower()
                return response.status == 200 and content_type.startswith("image/")
        except (urllib.error.URLError, TimeoutError, ValueError):
            return False

    def _git_available(self) -> bool:
        probe = _run_git(["rev-parse", "--is-inside-work-tree"], self.repo_dir, timeout=10)
        return probe.returncode == 0 and probe.stdout.strip() == "true"

    def _cleanup_worktree(self) -> None:
        if self.worktree_dir.exists():
            _run_git(["worktree", "remove", "--force", str(self.worktree_dir)], self.repo_dir, timeout=20)
            if self.worktree_dir.exists():
                shutil.rmtree(self.worktree_dir, ignore_errors=True)
        _run_git(["worktree", "prune"], self.repo_dir, timeout=15)

    def _prune_old_files(self, worktree: Path) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.keep_days)
        for entry in worktree.iterdir():
            if not entry.is_file() or entry.name.startswith("."):
                continue
            mtime = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
            if mtime < cutoff:
                entry.unlink(missing_ok=True)

    def publish_file(self, local_path: Path, filename: Optional[str] = None) -> Optional[str]:
        """Копирует PNG в ветку `media`, пушит и возвращает публичный CDN URL.

        Возвращает None, если публикация невозможна (нет git, нет сети, ошибка push) —
        вызывающий код обязан перейти на текстовую публикацию.
        """
        src = Path(local_path)
        if not src.exists() or src.stat().st_size == 0:
            return None
        safe_name = _SAFE_NAME_RE.sub("-", filename or src.name)
        if not self.enabled or not self._git_available():
            logger.info("Медиа-хостинг недоступен — карточка %s останется локальной", safe_name)
            return None

        self._cleanup_worktree()
        try:
            remote = _run_git(["ls-remote", "--exit-code", "--heads", "origin", self.branch], self.repo_dir)
            if remote.returncode == 0:
                _run_git(["fetch", "origin", self.branch], self.repo_dir, timeout=60)
                _run_git(["branch", "-f", self.branch, f"origin/{self.branch}"], self.repo_dir)
                added = _run_git(["worktree", "add", str(self.worktree_dir), self.branch], self.repo_dir)
            else:
                added = _run_git(
                    ["worktree", "add", "--orphan", "-b", self.branch, str(self.worktree_dir)],
                    self.repo_dir,
                )
            if added.returncode != 0 or not self.worktree_dir.exists():
                logger.warning("Не удалось подготовить ветку %s: %s", self.branch, added.stderr.strip())
                return None

            self._prune_old_files(self.worktree_dir)
            dest = self.worktree_dir / safe_name
            shutil.copy2(src, dest)

            _run_git(["config", "user.name", "mir-so-znakom-plus-bot"], self.worktree_dir)
            _run_git(["config", "user.email", "bot@mir-so-znakom-plus.local"], self.worktree_dir)
            _run_git(["add", safe_name], self.worktree_dir)
            diff = _run_git(["diff", "--cached", "--quiet"], self.worktree_dir)
            if diff.returncode != 0:
                stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                committed = _run_git(["commit", "-m", f"media: {safe_name} ({stamp})"], self.worktree_dir)
                if committed.returncode != 0:
                    logger.warning("Коммит медиа не удался: %s", committed.stderr.strip())
                    return None
                pushed = _run_git(["push", "origin", self.branch], self.worktree_dir, timeout=90)
                if pushed.returncode != 0:
                    logger.warning("Push ветки %s не удался: %s", self.branch, pushed.stderr.strip())
                    return None
            sha = _run_git(["rev-parse", "HEAD"], self.worktree_dir).stdout.strip()
            if len(sha) < 7:
                return None
            url = self.public_url_for(safe_name, sha)
            for _ in range(4):
                if self._url_is_public_image(url):
                    return url
                time.sleep(2)
            logger.warning("Публичный URL карточки не отдал image/*: %s", url)
            return None
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("Ошибка медиа-хостинга %s: %s", safe_name, exc)
            return None
        finally:
            self._cleanup_worktree()
