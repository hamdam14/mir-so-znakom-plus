"""Интерфейс командной строки (CLI) для автономного медиа «Мир со знаком плюс»."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, List, Optional

from mir_media.analytics import AnalyticsEngine
from mir_media.budget import BudgetGuard
from mir_media.config import load_config
from mir_media.diagnostics import SelfDiagnostics
from mir_media.llm.gemini_client import GeminiClient
from mir_media.notifications import AlertNotifier
from mir_media.pipeline import MediaPipeline
from mir_media.security import scrub_secrets, setup_safe_logging
from mir_media.storage import StateStore, merge_state_directories, utc_now_iso
from mir_media.threads_api import ThreadsClient, update_github_repo_secret


def _print_json(data: Any) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2)
    print(scrub_secrets(text))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mir-media",
        description="«Мир со знаком плюс» — автономное русскоязычное медиа в Threads",
    )
    parser.add_argument("--config", type=Path, default=None, help="Путь к config.yaml")
    parser.add_argument("--root", type=Path, default=None, help="Корневая папка проекта")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="Полный 15-минутный цикл: сбор -> фильтрация -> генерация -> публикация")
    sub.add_parser("collect", help="Только сбор, фильтрация и постановка в очередь")
    sub.add_parser("publish", help="Только публикация следующего поста по расписанию")
    p_an = sub.add_parser("analytics", help="Сбор официальных метрик Threads и еженедельная адаптация квот")
    p_an.add_argument("--daily-only", action="store_true", help="Только ежедневный сбор метрик без недельной адаптации квот")
    sub.add_parser("healthcheck", help="Самодиагностика источников, токенов, лимитов и API")
    sub.add_parser("refresh-token", help="Продление долгоживущего токена Threads на 60 дней")
    sub.add_parser("validate-config", help="Проверка конфигурации и списка источников")
    sub.add_parser("status", help="Краткая сводка состояния очереди, публикаций и бюджета 0 €")
    p_merge = sub.add_parser("merge-state", help="Семантическое объединение remote и local каталогов state")
    p_merge.add_argument("remote_dir", type=Path, help="Каталог со свежим состоянием origin/state")
    p_merge.add_argument("local_dir", type=Path, help="Локальный каталог state")

    args = parser.parse_args(argv)
    setup_safe_logging()

    if args.command == "merge-state":
        _print_json(merge_state_directories(args.remote_dir, args.local_dir))
        return 0

    try:
        config = load_config(config_path=args.config, root_dir=args.root)
    except Exception as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    if args.command == "validate-config":
        _print_json(
            {
                "valid": True,
                "project": config.project_name,
                "dry_run": config.dry_run,
                "emergency_stop": config.emergency_stop,
                "enabled_sources": len(config.enabled_sources()),
                "total_sources": len(config.sources),
            }
        )
        return 0

    store = StateStore(config.state_dir)
    store.ensure_initialized()
    budget = BudgetGuard(config, store)

    if args.command == "run":
        pipeline = MediaPipeline(config, store=store)
        _print_json(pipeline.run_full_cycle())
        return 0

    if args.command == "collect":
        pipeline = MediaPipeline(config, store=store)
        _print_json(pipeline.collect_and_enqueue())
        return 0

    if args.command == "publish":
        pipeline = MediaPipeline(config, store=store)
        _print_json(pipeline.publish_due())
        return 0

    if args.command == "analytics":
        threads = ThreadsClient(config, store, budget)
        engine = AnalyticsEngine(config, store, threads)
        metrics_res = engine.refresh_metrics_from_threads(
            lookback_days=int(config.analytics.get("lookback_days", 7))
        )
        if getattr(args, "daily_only", False):
            _print_json({"mode": "daily_metrics", "metrics_refresh": metrics_res})
            return 0
        adapt_res = engine.run_weekly_adaptation()
        _print_json({"mode": "weekly_full", "metrics_refresh": metrics_res, "weekly_adaptation": adapt_res})
        return 0

    if args.command == "healthcheck":
        gemini = GeminiClient(config, budget)
        threads = ThreadsClient(config, store, budget)
        notifier = AlertNotifier(config, store)
        diag = SelfDiagnostics(config, store, budget, gemini=gemini, threads=threads, notifier=notifier)
        report = diag.run_checks(live_api_probe=True)
        _print_json(report)
        return 1 if report["overall_status"] == "critical" else 0

    if args.command == "refresh-token":
        threads = ThreadsClient(config, store, budget)
        notifier = AlertNotifier(config, store)
        if config.dry_run and not threads.is_configured:
            _print_json({"refreshed": False, "reason": "DRY_RUN без заданного THREADS_ACCESS_TOKEN"})
            return 0

        in_gh_actions = os.getenv("GITHUB_ACTIONS", "").lower() == "true"
        gh_pat = os.getenv("GH_SECRETS_PAT", "").strip()
        gh_repo = os.getenv("GITHUB_REPOSITORY", "").strip()

        # В GitHub Actions без GH_SECRETS_PAT новый токен нельзя записать обратно в GitHub Secrets —
        # поэтому не обновляем meta.token_expires_at ложно и предупреждаем владельца заранее.
        if in_gh_actions and not (gh_pat and gh_repo):
            notifier.send_critical(
                alert_key="token_refresh_needs_pat",
                title=f"[{config.project_name}] Для автопродления токена Threads нужен GH_SECRETS_PAT",
                body=(
                    "Запустился плановый refresh-token, но секрет GH_SECRETS_PAT не задан. "
                    "Без него GitHub Actions не может сохранить новый токен в THREADS_ACCESS_TOKEN. "
                    "Добавьте Fine-Grained PAT (Secrets: Write) в GH_SECRETS_PAT или обновите токен вручную раз в 50 дней."
                ),
            )
            _print_json(
                {
                    "refreshed": False,
                    "reason": "GH_SECRETS_PAT не задан в GitHub Actions — автосинхронизация секрета невозможна",
                }
            )
            return 0

        try:
            refreshed = threads.refresh_long_lived_token(persist_meta=not in_gh_actions)
        except Exception as exc:
            store.record_error("token_refresh", str(exc), severity="critical")
            notifier.send_critical(
                alert_key="token_refresh_failed",
                title=f"[{config.project_name}] Не удалось продлить токен Threads",
                body=f"Автоматическое продление токена завершилось ошибкой:\n{exc}",
            )
            _print_json({"refreshed": False, "error": str(exc)})
            return 1

        secret_sync = {"updated": False, "message": "Локальный запуск — обновите .env вручную"}
        if gh_pat and gh_repo:
            ok, msg = update_github_repo_secret(
                repo_full_name=gh_repo,
                secret_name="THREADS_ACCESS_TOKEN",
                secret_value=refreshed["access_token"],
                gh_pat=gh_pat,
            )
            secret_sync = {"updated": ok, "message": msg}
            if ok:
                store.update_meta(
                    {
                        "token_updated_at": utc_now_iso(),
                        "token_expires_at": refreshed["expires_at"],
                    }
                )
            else:
                notifier.send_critical(
                    alert_key="token_secret_sync_failed",
                    title=f"[{config.project_name}] Токен продлён, но не записан в GitHub Secrets",
                    body=msg,
                )
                _print_json({"refreshed": False, "secret_sync": secret_sync})
                return 1

        # Никогда не печатаем сам access_token в stdout/логи!
        _print_json(
            {
                "refreshed": True,
                "expires_at": refreshed["expires_at"],
                "secret_sync": secret_sync,
            }
        )
        return 0

    if args.command == "status":
        queue = store.load_queue()
        published_real = store.load_published(dry_run=False)
        published_dry = store.load_published(dry_run=True)
        _print_json(
            {
                "project": config.project_name,
                "dry_run": config.dry_run,
                "emergency_stop": config.emergency_stop,
                "queued_posts": sum(1 for p in queue if p.status == "queued"),
                "published_real": len(published_real),
                "dry_run_simulations": len(published_dry),
                "budget_today": budget.daily_summary(),
                "recent_errors": store.load_errors()[-5:],
            }
        )
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
