"""Общие фикстуры для тестов системы «Мир со знаком плюс»."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict

import pytest

from mir_media.config import AppConfig, load_config
from mir_media.storage import StateStore


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def tmp_state_dir(tmp_path: Path) -> Path:
    d = tmp_path / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture
def app_config(tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> AppConfig:
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.delenv("EMERGENCY_STOP", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("THREADS_USER_ID", raising=False)
    monkeypatch.delenv("THREADS_ACCESS_TOKEN", raising=False)
    # Тесты не ходят на сайты за полным текстом статьи
    monkeypatch.setattr("mir_media.llm.generator.fetch_article_body", lambda *a, **k: "")
    monkeypatch.setattr("mir_media.media.extractor.time.sleep", lambda s: None)
    cfg = load_config(root_dir=PROJECT_ROOT)
    raw_copy: Dict[str, Any] = copy.deepcopy(cfg.raw)
    raw_copy["storage"]["state_dir"] = str(tmp_state_dir)
    raw_copy["project"]["dry_run"] = True
    raw_copy["project"]["emergency_stop"] = False
    return AppConfig(root_dir=PROJECT_ROOT, raw=raw_copy, sources=list(cfg.sources))


@pytest.fixture
def store(tmp_state_dir: Path) -> StateStore:
    st = StateStore(tmp_state_dir)
    st.ensure_initialized()
    return st
