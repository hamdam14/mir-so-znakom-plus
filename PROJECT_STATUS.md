# Статус проекта «Мир со знаком плюс»

Последнее обновление: 2026-12-21

## Итоговый прогресс по этапам

| Этап | Название | Статус | Что реализовано и проверено |
| --- | --- | --- | --- |
| Этап 1 | Проверка актуальности API, бесплатных лимитов и архитектуры | Выполнен | Проверены официальные спецификации Meta Threads API v1.0, Google Gemini API (декабрь 2026: `gemini-3.5-flash-lite`, `gemini-3.8-flash`), GitHub Actions (public = 0 € безлимит; private = ~2000 мин/мес) и живая доступность источников |
| Этап 2 | Создание структуры проекта | Выполнен | Созданы `pyproject.toml`, `requirements.txt`, `.env.example`, `.gitignore`, `config/config.yaml`, `config/sources.yaml` (49 активных проверенных источников), 5 редактируемых промптов |
| Этап 3 | Сборщик новостей и постоянное хранилище | Выполнен | Реализованы `collectors/rss.py` (ETag/304, ретраи), `hackernews.py` (Firebase API), `github_trending.py` (GitHub Search API), `collectors/manager.py` и атомарное хранилище `storage.py` (`fcntl.flock`, бэкапы, очистка, восстановление) |
| Этап 4 | Фильтрация и генерация публикаций | Выполнен | Реализованы `security.py` (защита от prompt injection, очистка секретов, точный UTF-8 счётчик эмодзи Threads), `filtering/dedup.py` (URL/SHA-256/Jaccard/SimHash), `filtering/quality.py` (свежесть, кликбейт, спам, слухи, негатив, научная осторожность, проверка URL), `filtering/classifier.py`, `llm/gemini_client.py` (fallback моделей + кэш + бюджет 0 €), `llm/generator.py` (4 рубрики + «Бизнес-идея дня») |
| Этап 5 | Планировщик и Threads API | Выполнен | Реализованы `scheduler.py` (`Europe/Moscow`, 07:00–23:00, ≤ 20/день, ≥ 40 мин, баланс рубрик, 1 бизнес-идея/день, анти-залп, `EMERGENCY_STOP`) и `threads_api.py` (квоты, 2-шаговая публикация, опрос контейнера, антидубль по `creation_id` + `idempotency_key`, refresh токена 60 дн., Insights, `DRY_RUN`) |
| Этап 6 | Настройка GitHub Actions | Выполнен | Созданы 5 workflow (`pipeline.yml`, `analytics.yml`, `token_refresh.yml`, `healthcheck.yml`, `tests.yml`) и скрипт синхронизации orphan-ветки `state` (`scripts/sync_state.sh`) с `concurrency` и `pull --rebase` |
| Этап 7 | Аналитика, монетизация и самодиагностика | Выполнен | Реализованы `analytics.py` (метрики Threads + мягкая недельная адаптация квот), `monetization.py` (выключена по умолчанию, только одобренные партнёры + маркировка + алерт о первом доходе), `diagnostics.py` и `notifications.py` (критические алерты с cooldown) |
| Этап 8 | Автотесты и исправление ошибок | Выполнен | Написаны и пройдены **44/44** автотестов (`pytest` за ~1.1 с), включая регрессионный аудит по всем 14 пунктам production-готовности |
| Этап 9 | Документация и инструкция подключения аккаунтов | Выполнен | Написаны на русском языке: `README.md`, `INSTALL.md`, `CONFIGURATION.md`, `TROUBLESHOOTING.md`, `ARCHITECTURE.md`, `PROJECT_STATUS.md` |
| Этап 10 | Тестовый запуск (DRY_RUN) и финальный независимый аудит | Выполнен | Проведён живой прогон на 49 источниках (`49/49 HTTP 200`) и независимый аудит по 14 пунктам: устранены все найденные проблемы (изоляция `DRY_RUN`, оптимизация расхода Gemini до ~26–35 RPD, fallback `3.1-flash-lite`, разнесение cron + семантический `merge-state` + `.pulled_ok`, защита `ReadTimeout`/`IN_PROGRESS`/`EXPIRED`, 20 постов/сут на 15-мин cron, обезличивание публичного `state`) |

---

## Что проверено реально vs что ждёт ваших ключей

- **Реально проверено сейчас (без ваших секретов):**
  - Валидация единого конфига и 49 живых RSS/API источников (`49/49 HTTP 200`).
  - Полный набор из **44/44 автотестов** (включая 24-часовую симуляцию 96 тиков cron, моки Gemini API и Meta Threads API v1.0, конкурентный `merge-state` и строгую изоляцию `DRY_RUN`).
  - Отсутствие секретов и чувствительных данных во всех файлах проекта; родительский репозиторий `POS` не затронут.
- **Требует вашего участия перед переходом в production (`DRY_RUN=false`):**
  1. Создать репозиторий на GitHub (рекомендуется **Public** для безлимитных 0 € минут Actions) и загрузить папку `mir-so-znakom-plus`.
  2. Добавить бесплатный `GEMINI_API_KEY` (Google AI Studio, без карты) в GitHub Secrets и выполнить один `DRY_RUN` запуск, чтобы лично оценить качество русскоязычных постов от Gemini.
  3. Добавить `THREADS_USER_ID` и `THREADS_ACCESS_TOKEN` (публичный профиль Threads, права `threads_basic`, `threads_content_publish`, `threads_manage_insights`).
  4. Только после вашей проверки качества сменить `DRY_RUN` с `true` на `false`.
