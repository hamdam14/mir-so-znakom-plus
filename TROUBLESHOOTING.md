# Решение проблем (Troubleshooting)

Здесь собраны самые частые ситуации и быстрые шаги по их исправлению.

---

## 1. Посты не публикуются (в логе `outside_active_window` или `interval_cooldown`)

Это **штатное поведение планировщика**, а не ошибка:
- `outside_active_window` — сейчас ночь в часовом поясе `Europe/Moscow` (публикации идут только с 07:00 до 23:00 МСК).
- `interval_cooldown` — с момента прошлого поста прошло меньше 40 минут (или равномерного интервала).
- `daily_limit_reached` — на сегодня лимит публикаций (до 20) уже выполнен.
- `emergency_stop_active` — включён секрет `EMERGENCY_STOP=true` или `emergency_stop: true` в `config/config.yaml`.

---

## 2. Посты помечаются `dry_run` и не появляются в Threads

Проверьте две настройки:
1. В GitHub: **Settings → Secrets and variables → Actions → `DRY_RUN`** должно быть `false`.
2. Убедитесь, что добавлены секреты `GEMINI_API_KEY`, `THREADS_USER_ID` и `THREADS_ACCESS_TOKEN`.

---

## 3. Ошибка авторизации Threads API (`HTTP 401` / `OAuth code 190`)

Токен истёк (прошло > 60 дней без обновления) или истекли 90-дневные разрешения (например, если профиль был приватным):
1. Откройте Meta for Developers → ваше приложение → **Use cases → Access the Threads API → Customize → Settings → User Token Generator**.
2. Сгенерируйте новый долгоживущий токен (при необходимости заново примите приглашение в Threads).
3. Обновите секрет `THREADS_ACCESS_TOKEN` в GitHub Secrets.
4. Убедитесь, что ваш аккаунт Threads **публичный**, а workflow `Refresh Threads Long-Lived Token` включён.

---

## 4. В логах `QuotaExhaustedError` или `HTTP 429` от Gemini API

Исчерпан бесплатный дневной или минутный лимит Google AI Studio:
- Система **сама** ставит генерацию на паузу и ничего не списывает (при условии, что вы не привязывали карту).
- Квоты Gemini сбрасываются ежедневно в полночь по Тихоокеанскому времени (11:00 МСК зимой / 10:00 МСК летом).
- Если это случается часто, в `config/config.yaml` уменьшите `llm.free_tier_guards.max_requests_per_day` (например, до 80) или увеличьте `filtering.min_quality_score` (например, до 68).

---

## 5. Часть RSS-источников выдаёт HTTP 403 / 404

Внешние сайты иногда меняют адрес RSS или включают антибот-защиту:
- Один–два недоступных источника не мешают работе системы (остальные 45+ продолжают собирать новости).
- Проверьте отчёт **Actions → Daily Self-Diagnostics** — в поле `failing_consecutive_3plus` будут перечислены проблемные ID.
- Откройте `config/sources.yaml` и смените `enabled: true` на `enabled: false` для сломанного источника (или укажите новый URL).

---

## 6. GitHub Actions перестал запускаться по расписанию через 60 дней

В публичных репозиториях GitHub может автоматически приостанавливать cron-задачи, если 60 дней не было коммитов в ветку по умолчанию (`main`):
1. Откройте вкладку **Actions** → выберите нужный workflow → нажмите кнопку **Enable workflow**.
2. Для профилактики достаточно раз в 1–2 месяца сделать любое небольшое изменение в `main` (или обновить комментарий в `config/config.yaml`).

---

## 7. Ошибка `git push` в ветку `state` (`Permission denied / 403`)

Workflow не получил прав на запись в репозиторий:
1. Откройте **Settings → Actions → General**.
2. В разделе **Workflow permissions** выберите **Read and write permissions**.
3. Нажмите **Save** и перезапустите workflow вручную.

---

## 8. Как проверить систему целиком вручную

Запустите в GitHub: **Actions → Daily Self-Diagnostics → Run workflow**.
Если `overall_status` равен `"healthy"` — все узлы работают штатно.
