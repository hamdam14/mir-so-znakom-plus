# AGENTS.md — правила для агентов (M1R NEWS 2.0)

Единственное ТЗ: [`docs/M1R_NEWS_2_0_SPEC.md`](docs/M1R_NEWS_2_0_SPEC.md) (7 рубрик, до 20 постов/сутки).  
Ветка разработки: `feat/editorial-overhaul`. **Не merge в `main` / не меняй production без явного «ок» владельца.**

## Бюджет

- **0 €.** Gemini только free-tier (`gemini-3.5-flash-lite` / fallback lite).  
- `cost_control.allow_paid_services: false`, `monthly_budget_eur: 0`.  
- Не запускай Gemini dry-run без запроса владельца.  
- На PR/push **запрещены** автоматические Gemini-прогоны.

## GitHub Actions (актуальный список)

| Workflow | Файл | Триггер | Gemini? | Назначение |
| --- | --- | --- | --- | --- |
| Autonomous Media Pipeline (15 min) | `pipeline.yml` | cron `*/15` + dispatch | да (осторожно) | Сбор/генерация/публикация на **main** |
| Analytics | `analytics.yml` | cron daily/weekly + dispatch | нет | Метрики Threads |
| Token refresh | `token_refresh.yml` | cron 1/21 + dispatch | нет | Refresh Threads token + keepalive |
| Healthcheck | `healthcheck.yml` | cron daily + dispatch | нет | Самодиагностика |
| Automated Tests | `tests.yml` | push/PR → `main` | **нет** | `pytest` + validate-config |
| Verify Threads | `verify_threads.yml` | **только** dispatch | нет | Read-only проверка API |
| **M1R NEWS 2.0 — dry-run 20** | `dry_run_m1r_2_0.yml` | **только** dispatch | да | Единственный актуальный dry-run приёмки |
| LEGACY editorial batch | `test_editorial_batch.yml` | только dispatch | да | Устаревшая 5-рубричная превью; не для приёмки 2.0 |

### Удалено / отключено

- ~~`dry_run_editorial_quality.yml`~~ (15 постов) — **удалён** (сжигал квоту на каждом PR sync).  
- `scripts/dry_run_editorial_quality.py`, `scripts/dry_run_15_posts.py` — `SystemExit` с указателем на `dry_run_20_posts.py`.

## Почему раньше сыпались «15 постов»

1. Устаревший workflow `Editorial quality dry-run (15 posts)` оставался в репо.  
2. У `pull_request` + `paths` GitHub сравнивает **весь PR с base**, не только последний коммит → любой push в PR снова запускал Gemini.  
3. `dry_run_m1r_2_0.yml` тоже имел `pull_request` на `config/**` / prompts → дубль расхода.

## Перед финальным dry-run

1. Локально: `pytest` (без Gemini).  
2. Ручной: `gh workflow run "M1R NEWS 2.0 — dry-run 20 posts (manual)" --ref feat/editorial-overhaul`.  
3. Не заполнять квоты remap’ом рубрик. Shortfall → отчёт, не выдуманные новости.  
4. Ждать подтверждения владельца на merge.

## State / квота Gemini между запусками

- Production: `scripts/sync_state.sh` ↔ ветка `state`, файл `usage.json`; merge берёт **max** дневных `llm_requests`.  
- Isolated dry-run workflow **не** пишет в `state` branch (эфемерный runner) — не путать с production-счётчиком.
