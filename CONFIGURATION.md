# Руководство по настройке системы («Мир со знаком плюс»)

Все ключевые параметры проекта управляются через три места — **править Python-код не нужно**:

1. `config/config.yaml` — единый файл настроек системы.
2. `config/sources.yaml` — список RSS-лент и API-источников.
3. `config/prompts/*.txt` — отдельные текстовые промпты для каждой рубрики и фактчекера.

---

## 1. Основные параметры (`config/config.yaml`)

### Раздел `project`
- `name` — название медиа («Мир со знаком плюс»).
- `language` — язык публикаций (`ru`).
- `timezone` — часовой пояс расписания (`Europe/Moscow`).
- `emergency_stop` — экстренная остановка всех публикаций (`true`/`false`). Также можно перекрыть через секрет `EMERGENCY_STOP=true`.
- `dry_run` — режим тестирования без отправки в Threads (`true`/`false`). Перекрывается секретом `DRY_RUN`.

### Раздел `schedule`
- `max_posts_per_day: 20` — общий потолок публикаций в сутки (строго ≤ 250 по API Threads).
- `active_window_start: "07:00"` и `active_window_end: "23:00"` — время публикаций по часовому поясу `project.timezone`.
- `min_interval_minutes: 40` — минимальная пауза между двумя соседними постами.
- `max_posts_per_run: 1` — запрет массового выброса очереди после сбоя.
- `max_queue_item_age_hours: 36` — устаревшие новости в очереди автоматически снимаются со статусом `expired`.
- `business_idea_window_start: "11:00"` и `business_idea_window_end: "15:00"` — окно выхода «Бизнес-идеи дня».

### Раздел `rubrics`
Для каждой из 4 рубрик (`good_news`, `innovations`, `ai_news`, `business_idea`) настраиваются:
- `enabled` — включена ли рубрика.
- `daily_limit` — стартовая дневная квота (7 / 5 / 7 / 1).
- `min_daily_limit` и `max_daily_limit` — безопасные границы для недельной автоадаптации.
- `fixed_daily_quota: true` (для `business_idea`) — гарантирует ровно 1 бизнес-идею в день.
- `prompt_file` — путь к файлу промпта рубрики.
- `formats` — список чередуемых форматов подачи, чтобы посты не были однотипными.

### Раздел `filtering` и `style`
- `min_quality_score: 62`, `min_significance_score: 55`, `min_interest_score: 55` — пороги отбора (0..100). Чем выше значение, тем строже редакционный фильтр (если достойных новостей мало, система просто опубликует меньше лимита).
- `semantic_duplicate_threshold: 0.58` — чувствительность поиска смысловых дубликатов.
- `max_post_length: 490` — длина поста с запасом до жёсткого лимита Threads API (500 символов с учётом UTF-8 байтов эмодзи).
- `use_link_attachment: true` — прикреплять ссылку первоисточника официальным полем `link_attachment` (карточкой предпросмотра).
- `max_emojis_per_post: 1` — ограничение количества эмодзи.
- `banned_openings` — запрещённые штампы в начале текста.

### Раздел `llm` (контроль бесплатных лимитов Gemini)
- `primary_model: "gemini-3.5-flash-lite"` — основная бесплатная модель (актуальна на декабрь 2026).
- `fallback_models` — резервные бесплатные модели (`gemini-3.8-flash`, `gemini-2.5-flash-lite`) при временном 429.
- `free_tier_guards`:
  - `max_requests_per_day: 120` — жёсткий дневной потолок запросов.
  - `max_requests_per_run: 8` — потолок за один 15-минутный запуск.
  - `max_input_tokens_per_day: 250000` — потолок входных токенов в сутки.
  - `enable_response_cache: true` — кэш по хешу новости, чтобы не тратить повторные вызовы.
  - `pause_on_quota_exhausted: true` — приостановка генерации вместо ошибок.

### Раздел `analytics`
- `min_posts_per_rubric_for_adaptation: 10` — минимум публикаций на рубрику за неделю перед любой корректировкой квот.
- `max_weekly_quota_delta: 1` — максимальное изменение квоты за одну неделю (±1 пост/сутки).
- `weights` — веса метрик (`views`, `likes`, `replies`, `reposts`, `quotes`, `shares`).

---

## 2. Управление источниками (`config/sources.yaml`)

Каждый источник описывается блоком:

```yaml
- id: my_new_source
  name: "Название источника"
  type: rss              # rss | hn_api | github_api
  url: "https://example.com/feed.xml"
  rubric_hint: innovations  # good_news | innovations | ai_news
  language: en           # ru | en
  priority: 8            # 1..10 (выше = приоритетнее)
  is_primary_source: true
  enabled: true          # false чтобы временно отключить
```

- Чтобы **отключить** источник — смените `enabled: true` на `enabled: false`.
- Чтобы **добавить** новый RSS — добавьте аналогичный блок в конец `config/sources.yaml` и запустите `validate-config`.

---

## 3. Редактирование стиля и промптов (`config/prompts/`)

- `good_news.txt` — стиль и структура для «Хороших новостей мира».
- `innovations.txt` — стиль и структура для «Инноваций».
- `ai_news.txt` — стиль и структура для «Новостей ИИ».
- `business_idea.txt` — правила и 6 обязательных пунктов «Бизнес-идеи дня».
- `filter_and_score.txt` — критерии пакетного шеф-редактора и фактчекера.

> Не удаляйте фигурные скобки `{max_chars}`, `{format_hint}` и `{format_name}` в промптах — система подставляет туда параметры автоматически.

---

## 4. Подключение монетизации (когда аудитория вырастет)

По умолчанию `monetization.enabled: false`. Система **никогда** не вставляет случайные или выдуманные партнёрские ссылки.

Когда вы решите подключить одобренную партнёрскую программу:
1. В `config/config.yaml` установите `monetization.enabled: true`.
2. Добавьте программу в список `approved_partners` с обязательным флагом `approved_by_owner: true`:
   ```yaml
   approved_partners:
     - id: "my_partner"
       name: "Одобренный сервис"
       url: "https://partner.example.com/?ref=your_id"
       approved_by_owner: true
   ```
3. Система автоматически добавит маркировку (`Реклама` или `Партнёрская ссылка`) и соблюдёт ограничение `max_sponsored_posts_per_day: 1`.
4. При фиксации первого подтверждённого дохода через `MonetizationManager.record_confirmed_revenue(...)` владелец получит разовое уведомление.
