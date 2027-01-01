# GitHub Actions — реестр workflows

Актуально для M1R NEWS 2.0 (`docs/M1R_NEWS_2_0_SPEC.md`). Production (`main`) не менять без подтверждения.

## Рабочие (не трогать без нужды)

| Имя | Файл | Когда | Gemini | Примечание |
| --- | --- | --- | --- | --- |
| Autonomous Media Pipeline (15 min) | `pipeline.yml` | cron каждые 15 мин + manual | да | Только на `main`; state sync |
| Analytics | `analytics.yml` | cron + manual | нет | |
| Token refresh | `token_refresh.yml` | 1 и 21 числа + manual | нет | + keepalive |
| Healthcheck | `healthcheck.yml` | daily cron + manual | нет | |
| Automated Tests | `tests.yml` | push/PR в `main` | **нет** | pytest |
| Verify Threads | `verify_threads.yml` | manual | нет | read-only |

## Приёмка контента

| Имя | Файл | Когда | Gemini |
| --- | --- | --- | --- |
| M1R NEWS 2.0 — dry-run 20 posts (manual) | `dry_run_m1r_2_0.yml` | **только** `workflow_dispatch` | да |

Скрипт: `scripts/dry_run_20_posts.py` (7 рубрик, до 20 постов, без искусственного заполнения).

## Legacy (не для приёмки 2.0)

| Имя | Файл | Когда | Статус |
| --- | --- | --- | --- |
| LEGACY — Editorial batch preview | `test_editorial_batch.yml` | manual | Старые 5 рубрик; жжёт Gemini |
| ~~Editorial quality dry-run (15)~~ | ~~`dry_run_editorial_quality.yml`~~ | — | **Удалён** 2026-12-23 |

## Инцидент 2026-12-23

- Падение `editorial-quality-15` за 2м39с: скрипт 15 постов / старые рубрики (`innovations`) + порог 8.5 → **0 постов**, `SystemExit`.  
- Параллельно PR sync запускал ещё и dry-run-20 из‑за `pull_request.paths` на весь diff PR.  
- Исправление: удалить 15-workflow; dry-run-20 только manual; legacy-скрипты `SystemExit`.
