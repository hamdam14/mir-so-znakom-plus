# M1R NEWS 2.0 — безопасный план обновления и отката

Бюджет: **0 €**. Автономность: Cloudflare Cron + GitHub Actions. Ветка `feat/m1r-news-2.0` не сливается в `main` без вашего подтверждения.

## Совместимость с production

| Компонент | Совместимость | Заметки |
| --- | --- | --- |
| Cloudflare Worker `mir-so-znakom-plus-cron` | Да | Диспатчит `pipeline.yml` на `main`; после merge продолжит работать без правок Worker |
| GitHub Actions `pipeline.yml` | Да | Нужен Pillow из `requirements.txt`; квоты читаются из config |
| `token_refresh.yml` | Да | Не зависит от рубрик/медиа |
| `analytics.yml` | Да | Новые поля снимков обратно совместимы со старым `published.json` |
| State branch `state` | Да | `from_dict` игнорирует неизвестные ключи; новые поля имеют defaults |
| Threads API TEXT | Да | Без изменений |
| Threads IMAGE/VIDEO/CAROUSEL | Новое | При ошибке медиа — откат на TEXT |

## План обновления (после вашего «ок»)

1. Убедиться, что dry-run 15 постов и `pytest` зелёные на ветке.
2. Merge `feat/m1r-news-2.0` → `main` (без force-push).
3. Не менять Cloudflare secrets / Worker URL.
4. Первый час: смотреть `gh run list` и `/health` Worker; не запускать ручной POST `/trigger`.
5. Если медиа падает — посты уходят текстом (встроенный fallback).
6. Через 24ч проверить снимки `h24` в `published.json`.

## Автоматический откат при критических ошибках

1. **Мгновенно:** GitHub variable / secret `EMERGENCY_STOP=true` — публикации останавливаются, сбор может продолжаться.
2. **Код:** `git revert` merge-коммита на `main` или fast-forward на предыдущий тег/SHA.
3. **Квоты:** вернуть `schedule.max_posts_per_day: 20` и прежние `daily_limit`, если эксперимент нужно свернуть.
4. **Медиа:** `media.enabled: false` — только текст, без IMAGE/VIDEO.
5. Cloudflare Cron не трогать: он только будит Actions.

## Эксперимент роста (7 дней)

- Базовая линия зафиксирована в `config.yaml` → `analytics.growth_experiment.baseline`.
- Квоты заморожены (`freeze_quota_adaptation: true`).
- Сравнение постов одного возраста (`compare_same_age_hours: 48`).
- Финальный отчёт — после `duration_days: 7`, не раньше.
