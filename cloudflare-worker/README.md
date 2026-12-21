# Внешний бесплатный планировщик на Cloudflare Workers (0 €/мес)

Облачный резервный планировщик для «Мир со знаком плюс», работающий 24/7 в сети Cloudflare независимо от MacBook и Cursor.

## Условия бесплатного тарифа Cloudflare Workers Free (проверено в декабре 2026)
- **Стоимость:** строго **0 €/мес**, привязка банковской карты **не требуется**.
- **Лимит запросов:** 100 000 / сутки (система использует ~96 запусков / сутки — менее 0.1%).
- **Cron Triggers:** до 5 на аккаунт (используется ровно **1** триггер `*/15 * * * *`).
- **Время выполнения:** до 10 мс CPU на запуск (ожидание сетевого `fetch` к GitHub API не входит в CPU time; фактический расход ~1–2 мс).

## Как работает защита от гонок и дублей
1. Основное расписание GitHub Actions (`pipeline.yml`) сохраняется без изменений.
2. Перед каждым запуском Worker запрашивает последние запуски workflow в GitHub API:
   - если запуск уже `queued` или `in_progress` — пропускает;
   - если последний запуск (включая штатный `schedule` GitHub) стартовал `< 10` минут назад — пропускает;
   - на стороне GitHub Actions дополнительно действует `concurrency: mir-media-state` и идемпотентность публикаций (`idempotency_key` + интервал `>= 40 мин`).
3. Один триггер каждые 15 минут дополнительно страхует `healthcheck.yml` (06:15 UTC), `analytics.yml` (20:15 UTC и пн 05:15 UTC) и `token_refresh.yml` (1 и 21 числа в 04:15 UTC).

## Деплой за 2 минуты
```bash
cd cloudflare-worker
npx wrangler login
npx wrangler secret put GH_DISPATCH_PAT
npx wrangler deploy
```
где `GH_DISPATCH_PAT` — GitHub Fine-Grained PAT **только** на репозиторий `hamdam14/mir-so-znakom-plus` с единственным правом **`Actions: Read and write`**.
