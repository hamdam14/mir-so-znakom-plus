# Пошаговая инструкция по установке и подключению аккаунтов

Эта инструкция написана так, чтобы вы могли запустить проект **без опыта программирования** и при бюджете **0 евро**. После настройки система будет работать круглосуточно на серверах GitHub, даже когда ваш компьютер выключен.

---

## Что вам понадобится (всё бесплатно)

1. Аккаунт **GitHub** (для автоматического запуска каждые 15 минут).
2. Ключ **Google Gemini API** (бесплатный тариф в Google AI Studio, **банковскую карту не привязывайте**).
3. **Публичный аккаунт Threads** и приложение в **Meta for Developers** (официальный Threads API).
4. *(По желанию, но очень удобно)* Бесплатный **Telegram-бот** для уведомлений о критических ошибках и первом доходе.

---

## Шаг 1. Загрузите проект в свой репозиторий на GitHub

1. Откройте [github.com/new](https://github.com/new).
2. В поле **Repository name** введите, например: `mir-so-znakom-plus`.
3. **Важный выбор видимости репозитория (для бюджета 0 евро):**
   - Выберите **Public** *(рекомендуется)* — в публичных репозиториях GitHub Actions **бесплатен и безлимитен** (запуск каждые 15 минут 24/7 стоит 0 евро). Ваши ключи и токены хранятся в закрытом разделе **Secrets** и никогда не видны посторонним.
   - Если вы всё же выберете **Private**, на бесплатном тарифе GitHub даёт $12/мес (~2000 минут Linux). В этом случае откройте файл `.github/workflows/pipeline.yml`, замените строку `- cron: '*/15 * * * *'` на `- cron: '*/15 3-20 * * *'` (работа в активные часы 06:00–23:45 МСК ≈ 1980 минут/мес) и в `config/config.yaml` укажите `github_actions_repo_visibility: "private"`.
4. Нажмите кнопку **Create repository**.
5. Загрузите содержимое папки `mir-so-znakom-plus` в созданный репозиторий (ветка `main`):
   ```bash
   cd mir-so-znakom-plus
   git init -b main
   git add .
   git commit -m "Initial setup: Mir so znakom plus"
   git remote add origin https://github.com/<ВАШ_ЛОГИН>/mir-so-znakom-plus.git
   git push -u origin main
   ```

---

## Шаг 2. Получите бесплатный ключ Google Gemini API (0 евро)

1. Перейдите в **Google AI Studio**: [aistudio.google.com/apikey](https://aistudio.google.com/apikey).
2. Войдите через свой Google-аккаунт.
3. Нажмите кнопку **Create API key** → выберите создание ключа в новом или существующем проекте Google Cloud (бесплатном).
4. **НЕ нажимайте** кнопки вроде «Set up billing» / «Upgrade to paid tier» — без привязанной карты Google никогда не сможет списать деньги.
5. Скопируйте полученный ключ (начинается на `AIza...`) и временно сохраните в надёжной заметке — это ваш `GEMINI_API_KEY`.

---

## Шаг 3. Подключите официальный Meta Threads API

> **Важно:** Профиль Threads должен быть **публичным (открытым)**. Согласно официальной документации Meta, только для публичного профиля автоматическое обновление 60-дневного токена одновременно продлевает и 90-дневные разрешения приложения без вашего участия.

### 3.1. Создайте приложение в Meta for Developers

1. Откройте [developers.facebook.com/apps/](https://developers.facebook.com/apps/) и войдите в аккаунт Meta (при необходимости зарегистрируйтесь как разработчик — это бесплатно).
2. Нажмите зелёную кнопку **Create App** («Создать приложение»).
3. В поле **App name** напишите `MirSoZnakomPlus`, укажите ваш email → нажмите **Next**.
4. На экране **Use cases** («Сценарии использования») выберите **Access the Threads API** → нажмите **Next**.
5. На экране **Business portfolio** можно оставить без бизнес-портфолио (или выбрать своё) → нажмите **Next** → **Go to dashboard**.

### 3.2. Включите нужные разрешения

1. В левом меню панели приложения нажмите **Use cases** → рядом с **Access the Threads API** нажмите **Customize**.
2. На вкладке **Permissions** добавьте ровно три разрешения (кнопка **Add** напротив каждого):
   - `threads_basic` — базовый доступ к профилю и обновлению токена.
   - `threads_content_publish` — публикация постов и проверка дневного лимита.
   - `threads_manage_insights` — чтение статистики постов и числа подписчиков.
3. На вкладке **Settings** скопируйте и сохраните:
   - **Threads App ID**
   - **Threads App Secret** (нажмите **Show** рядом с полем секрета)
4. В поле **Redirect Callback URLs** укажите `https://localhost/` и нажмите **Save**.

### 3.3. Добавьте свой аккаунт Threads как тестировщика

Пока вы публикуете только в свой собственный аккаунт, проходить платную или сложную верификацию App Review **не требуется** — достаточно добавить себя в Threads Testers:

1. В левом меню нажмите **App roles** → **Roles**.
2. Нажмите **Add People**, выберите **Threads Tester**, введите ваш логин Threads (без `@`) и нажмите **Add**.
3. Откройте приложение или сайт **Threads** под этим аккаунтом → **Настройки (Settings)** → **Аккаунт (Account)** → **Разрешения сайтов (Website permissions)** → вкладка **Приглашения (Invitations)** → нажмите **Принять (Accept)**.

### 3.4. Получите `THREADS_USER_ID` и долгоживущий токен (60 дней)

1. В левом меню панели Meta for Developers откройте **Use cases** → **Access the Threads API** → **Customize** → **Settings** → прокрутите вниз до блока **User Token Generator** (если блок не виден, используйте стандартный OAuth-обмен через URL авторизации).
2. Напротив вашего аккаунта нажмите **Generate Token**, подтвердите все 3 разрешения в окне Threads и скопируйте:
   - числовой **User ID** (`THREADS_USER_ID`),
   - сгенерированный токен.
3. Если вы получили короткий (1-часовой) токен через OAuth, обменяйте его на долгоживущий (60 дней) одной командой в терминале:
   ```bash
   curl -s "https://graph.threads.net/access_token?grant_type=th_exchange_token&client_secret=<THREADS_APP_SECRET>&access_token=<КОРОТКИЙ_ТОКЕН>"
   ```
   Скопируйте значение `access_token` из ответа — это ваш `THREADS_ACCESS_TOKEN`.

---

## Шаг 4. (Рекомендуется) Бесплатные уведомления в Telegram

Система НЕ шлёт спам о каждом посте — только критические ошибки, предупреждение об истечении токена и радостное уведомление о первом подтверждённом доходе.

1. В Telegram откройте [@BotFather](https://t.me/BotFather), отправьте `/newbot`, задайте имя и username бота.
2. Скопируйте выданный токен (`TELEGRAM_BOT_TOKEN`).
3. Откройте своего нового бота и нажмите **Start** (иначе бот не сможет вам написать).
4. Узнайте свой числовой `chat_id` у [@userinfobot](https://t.me/userinfobot) — это `TELEGRAM_CHAT_ID`.

---

## Шаг 5. (По желанию) Полностью автоматическая запись обновлённого токена в GitHub Secrets

Раз в 20 дней workflow `Refresh Threads Long-Lived Token` продлевает 60-дневный токен Threads. Чтобы новый токен автоматически перезаписывал секрет `THREADS_ACCESS_TOKEN` без вашего участия:

1. Откройте [github.com/settings/personal-access-tokens/new](https://github.com/settings/personal-access-tokens/new).
2. **Token name**: `mir-media-secret-sync`.
3. **Repository access**: выберите **Only select repositories** → ваш репозиторий `mir-so-znakom-plus`.
4. **Permissions → Repository permissions → Secrets**: выберите **Read and write**.
5. Нажмите **Generate token** и скопируйте его — это `GH_SECRETS_PAT`.

*(Если пропустить этот шаг, система всё равно работает бесплатно и просто пришлёт вам уведомление за 14 дней до истечения токена.)*

---

## Шаг 6. Внесите секреты в GitHub

1. Откройте ваш репозиторий на GitHub.
2. Перейдите на вкладку **Settings** (верхнее меню репозитория).
3. В левом меню выберите **Secrets and variables** → **Actions**.
4. Нажмите кнопку **New repository secret** и по очереди добавьте:

| Name | Value | Обязательно? |
| --- | --- | --- |
| `DRY_RUN` | `true` | Да (сначала тестируем!) |
| `EMERGENCY_STOP` | `false` | Да |
| `GEMINI_API_KEY` | ваш ключ из Google AI Studio | Да |
| `THREADS_USER_ID` | числовой ID аккаунта Threads | Для production |
| `THREADS_ACCESS_TOKEN` | долгоживущий токен Threads (60 дн.) | Для production |
| `TELEGRAM_BOT_TOKEN` | токен Telegram-бота | Рекомендуется |
| `TELEGRAM_CHAT_ID` | ваш числовой Telegram chat ID | Рекомендуется |
| `GH_SECRETS_PAT` | Fine-Grained PAT с правом Secrets: Write | По желанию |

5. Также проверьте права Actions: **Settings** → **Actions** → **General** → блок **Workflow permissions** → выберите **Read and write permissions** → нажмите **Save**.

---

## Шаг 7. Первый тестовый запуск (DRY_RUN) и проверка качества текстов

1. Перейдите на вкладку **Actions** в вашем репозитории.
2. В левом списке выберите **Autonomous Media Pipeline (15 min)**.
3. Нажмите кнопку **Run workflow** → зелёную кнопку **Run workflow**.
4. Дождитесь зелёной галочки (~30–60 секунд), откройте выполненный запуск → шаг **Run autonomous cycle** и посмотрите JSON-отчёт.
5. Чтобы увидеть все сгенерированные тексты постов, откройте ветку **`state`** (переключатель веток `main` → `state` в левом верхнем углу репозитория) → файл `queue.json` и `published.json`.
6. Понаблюдайте 1–2 дня в режиме `DRY_RUN=true`: проверьте, нравятся ли вам стиль, темы и длина постов. При желании подправьте промпты в папке `config/prompts/` прямо через веб-интерфейс GitHub.

---

## Шаг 8. Включение реальных публикаций (Production)

Переключайте только после того, как вы довольны качеством текстов в `DRY_RUN`:

1. Перейдите в **Settings** → **Secrets and variables** → **Actions**.
2. Нажмите значок карандаша (Edit) напротив секрета `DRY_RUN`.
3. Измените значение с `true` на `false` и нажмите **Update secret**.
4. *(Рекомендуется)* Запустите вручную **Actions → Daily Self-Diagnostics → Run workflow** и убедитесь, что `overall_status` равен `"healthy"`.

Готово! С этого момента «Мир со знаком плюс» работает автономно 24/7.

### Как мгновенно остановить публикации (экстренная кнопка)

- **Способ 1 (быстрее):** **Settings** → **Secrets and variables** → **Actions** → измените `EMERGENCY_STOP` на `true`.
- **Способ 2:** В файле `config/config.yaml` поменяйте `emergency_stop: false` на `emergency_stop: true` и сохраните коммит.
