# M1R NEWS 2.0 — безопасный план обновления и отката

Бюджет: **0 €**. Автономность: Cloudflare Cron + GitHub Actions.  
Ветка **`feat/editorial-overhaul`** (M1R NEWS 2.0) **не сливается в `main` без вашего подтверждения**.

## Совместимость с production

| Компонент | Совместимость | Заметки |
| --- | --- | --- |
| Cloudflare Worker `mir-so-znakom-plus-cron` | Да | Диспатчит `pipeline.yml` на `main`; после merge продолжит работать без правок Worker |
| GitHub Actions `pipeline.yml` | Да | Pillow в `requirements.txt`; квоты из config; concurrency `mir-media-state` |
| `token_refresh.yml` | Да | Не зависит от рубрик/медиа; cron 1 и 21 числа + keepalive |
| `analytics.yml` | Да | Новые поля снимков обратно совместимы со старым `published.json` |
| State branch `state` | Да | `usage.json` сохраняется через `sync_state.sh`; merge берёт **max** дневных счётчиков LLM |
| Threads API TEXT | Да | Без изменений |
| Threads IMAGE/VIDEO/CAROUSEL | Да | При ошибке медиа — откат на TEXT (без чужих нелицензированных кадров) |
| `DRY_RUN` / `EMERGENCY_STOP` | Да | Secrets/vars; после merge убедиться `DRY_RUN=false` только когда готовы публиковать |

## План обновления (только после вашего «ок» на merge)

1. Зелёные: полный dry-run-20 + `pytest` на `feat/editorial-overhaul`.
2. Merge PR → `main` (**без force-push**). Cloudflare secrets / Worker URL **не трогать**.
3. Проверить secrets: `GEMINI_API_KEY`, `THREADS_ACCESS_TOKEN`, `GH_SECRETS_PAT`; `DRY_RUN=false` только при готовности к публикации; иначе оставить `true`.
4. Первый час: `gh run list --workflow=pipeline.yml`, Worker `/health`; не жать ручной POST `/trigger`.
5. Если медиа падает — посты уходят текстом. При сбое Threads — `EMERGENCY_STOP=true`.
6. Через 24ч — снимки `h24` в `published.json` / analytics.

## Автоматический откат при критических ошибках

1. **Мгновенно:** `EMERGENCY_STOP=true` (secret/var) — публикации стоп, сбор может идти.
2. **Быстрый откат кода:** `git revert` merge-коммита на `main` (без force-push) или revert PR.
3. **Мягкий откат медиа:** `media.enabled: false` → только текст.
4. **Квоты:** при необходимости вернуть прежние `daily_limit` / `max_posts_per_day`.
5. Cloudflare Cron **не отключать** — он только будит Actions; отключать публикации через `EMERGENCY_STOP`.

## Эксперимент роста (7 дней)

- Базовая линия зафиксирована в `config.yaml` → `analytics.growth_experiment.baseline`.
- Квоты заморожены (`freeze_quota_adaptation: true`).
- Сравнение постов одного возраста (`compare_same_age_hours: 48`).
- Финальный отчёт — после `duration_days: 7`, не раньше.
