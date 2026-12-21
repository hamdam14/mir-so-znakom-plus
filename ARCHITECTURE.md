# Архитектура системы «Мир со знаком плюс»

## 1. Общая схема работы

```text
  [GitHub Actions Cron: каждые 15 мин]
                   │
                   ▼
   1. sync_state.sh pull (ветка `state` -> ./state)
                   │
                   ▼
   2. CollectorManager (49 источников: RSS/Atom + HN API + GitHub API)
      • ETag / Last-Modified (304 Not Modified экономит трафик и время)
      • Учёт здоровья каждого источника
                   │
                   ▼
   3. Filtering & Security Pipeline
      • Санитизация HTML и защита от Prompt Injection (<untrusted_source_data>)
      • Проверка свежести (<= 48 ч) ДО отсечения кандидатов
      • Exact + Semantic DuplicateDetector (URL canonicalization, SHA-256, Jaccard, SimHash)
      • Кликбейт / спам / слухи / негатив / научная осторожность (early_research)
      • Эвристика + пакетная LLM-оценка (до 10 новостей за 1 запрос; полностью пропускается, если очереди заполнены)
                   │
                   ▼
   4. PostGenerator + BudgetGuard (0 €)
      • Официальный Gemini API (gemini-3.5-flash-lite -> gemini-3.1-flash-lite -> gemini-3.8-flash)
      • Средний расход: ~26–35 запросов/день (~800–1050/мес, <7% от бесплатного лимита 500 RPD)
      • Кэш ответов по хешу, дневной (90 RPD) и разовый (6/запуск) потолок запросов
      • Отдельные промпты по 4 рубрикам + ротация форматов
      • Точный подсчёт длины Threads API (эмодзи = UTF-8 байты, целевой лимит 485 <= 500)
      • Ежедневная «Бизнес-идея дня» (ровно 1/день, 6 блоков, без выдуманных цифр)
                   │
                   ▼
   5. PublicationScheduler (Europe/Moscow)
      • Окно 07:00–23:00, <= 20 постов/сутки, интервал >= 40 мин (до 20 постов/сут на 15-мин cron)
      • Максимум 1 пост за запуск (анти-залп после сбоя)
      • Приоритет важных новостей и баланс 4 рубрик
      • Экстренная остановка EMERGENCY_STOP
                   │
                   ▼
   6. ThreadsClient (Официальный Meta Threads API v1.0)
      • Проверка 24ч лимита (threads_publishing_limit)
      • Двухшаговая публикация: create container -> poll status -> threads_publish -> verify
      • Защита от двойной публикации: запрет слепого ретрая на ReadTimeout, сохранение creation_id + idempotency_key, корректная обработка IN_PROGRESS / EXPIRED
      • Строго изолированный режим DRY_RUN (пишет только в dry_run_published.json)
                   │
                   ▼
   7. sync_state.sh push (маркер .pulled_ok + семантический merge-state + атомарный push в ветку `state`)
```

---

## 2. Постоянное хранилище без внешних серверов (0 евро)

Файловая система раннера GitHub Actions уничтожается после каждого запуска. Чтобы система работала бесплатно и без регистрации сторонних баз данных, используется **выделенная orphan-ветка `state`** в том же GitHub-репозитории:

- `seen_items.json` — история найденных новостей, канонические URL, SHA-256, SimHash и семантические токены (хранятся 180 дней).
- `queue.json` — очередь публикаций и промежуточные `creation_id` контейнеров Threads.
- `published.json` — реестр **только реальных** опубликованных постов, `idempotency_key`, `media_id`, `permalink` и метрики вовлечённости.
- `dry_run_published.json` — полностью изолированный журнал симуляций `DRY_RUN` (никогда не попадает в `published.json` и аналитику).
- `usage.json` — счётчики бесплатных квот Gemini API, Threads API, кэш LLM и оценка минут GitHub Actions.
- `sources_health.json` — ETag/Last-Modified, даты успешных опросов и счётчики последовательных сбоев по каждому источнику.
- `errors.json` — журнал ошибок (очищенный от секретов, хранится 30 дней).
- `analytics.json` — еженедельные снимки эффективности рубрик/часов, история подписчиков и адаптированные квоты.
- `meta.json` — время последней публикации, срок действия токена Threads, кулдауны уведомлений, прошлые бизнес-идеи, обезличенный (SHA-256) учёт фактов дохода без сумм и ID инвойсов.
- `backups/YYYY-MM-DD/` — автоматические ежедневные резервные копии за последние 7 дней.

### Защита от параллельной записи и потери данных
1. Внутри каждого workflow задан `concurrency: { group: mir-media-state, cancel-in-progress: false }`, а расписания разных workflow разнесены по минутам (`pipeline`: `*/15`, `token_refresh`: `:07`, `analytics`: `:08`, `healthcheck`: `:09`).
2. Локально запись защищена `fcntl.flock` и атомарной заменой `tempfile -> fsync -> os.replace`.
3. Скрипт `scripts/sync_state.sh push` проверяет маркер `.pulled_ok` (запрещает пушить пустой каталог при сбое раннего шага), выполняет семантический `merge-state` с актуальной `origin/state` (сохраняя записи обоих параллельно завершившихся workflow) и делает до 3 попыток push.
4. Шаг `Persist state` выполняется с `if: always()`, поэтому состояние (включая `creation_id` и `seen_items`) сохраняется даже при частичной ошибке.

---

## 3. Безопасность и защита от Prompt Injection

- **Секреты** передаются только через GitHub Secrets / переменные окружения. Ключ Gemini передаётся в заголовке `x-goog-api-key`, токен Threads — в `Authorization: Bearer ...`.
- `SecretScrubbingFilter` и `scrub_secrets()` вырезают токены и ключи из логов, ошибок, CLI-вывода и уведомлений.
- `is_safe_http_url()` блокирует небезопасные схемы и локальные адреса (SSRF-защита).
- Все внешние RSS-заголовки и описания проходят `sanitize_untrusted_text()` (удаление HTML/скриптов, управляющих символов и известных шаблонов prompt injection) и изолируются в теге `<untrusted_source_data>` с жёсткой системной инструкцией воспринимать их только как данные.

---

## 4. Проверенные официальные API-контракты (декабрь 2026)

| Сервис | Базовый URL / Модель | Бесплатный лимит | Особенности |
| --- | --- | --- | --- |
| **Meta Threads API v1.0** | `https://graph.threads.net/v1.0` | 250 постов / 24 ч (бесплатно) | Текст ≤ 500 симв. (эмодзи = UTF-8 байты), ≤ 5 ссылок; токен 60 дн.; для продления 90-дн. прав нужен публичный профиль |
| **Google Gemini API** | `https://generativelanguage.googleapis.com/v1beta` (`gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite` -> `gemini-3.8-flash`) | Бесплатный тариф без привязки карты (500 / 500 / 20 RPD) | `gemini-2.5-flash` устарела 01.12.2026; дневные квоты сбрасываются в полночь PT |
| **GitHub Actions** | `ubuntu-latest` | **Public:** безлимит 0 €; **Private:** $12/мес (~2000 мин) | Для 24/7 каждые 15 мин нужен public-репозиторий (или суженный cron на private) |
| **Hacker News / GitHub API** | Firebase API / REST v3 | Бесплатно | Официальные публичные API |
