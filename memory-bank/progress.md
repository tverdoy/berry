# Progress

## Сделано

- План по фазам и архитектура: `docs/ROADMAP.md`, `docs/ARCHITECTURE.md`, `design.md` (17 решений).
- OpenSpec change `office-foundation`: proposal, три capability spec, design, 38 задач; `openspec validate --strict` проходит.
- Phase 1 реализована: `app/core`, `app/api`, `app/events`, `app/identity`, `app/observability`, `app/worker`, четыре миграции, 170 unit и integration тестов, 14 e2e на Playwright.
- Frontend: вход, приглашения, workspaces, projects, участники, сессии, personal access tokens; дизайн-токены и каркас под Phase 2 и Phase 4.
- Документация: `docs/DEVELOPMENT.md`, `docs/OPERATIONS.md`, `docs/EVENT_LOG.md`, `docs/ACCESS.md`, `docs/SECURITY.md`.
- CI: `.github/workflows/ci.yml` — линт, типы, миграции и `alembic check`, тесты на Postgres-сервисе, e2e.
- Независимое ревью Phase 1 и устранение находок:
  - `X-Forwarded-For` больше не доверяем без `BERRY_TRUST_PROXY_HEADERS` (обход блокировки входа);
  - production не стартует без `Secure` cookie и с паролем БД по умолчанию;
  - токен приглашения маскируется в логах и диагностике, неизвестные маршруты не расширяют регистр метрик;
  - приглашение забирается атомарным UPDATE: параллельная регистрация создаёт одного участника;
  - вход для несуществующего пользователя проходит фиктивную проверку хеша (нет тайминг-канала);
  - отзыв сессии участника публикуется глобальным событием: viewer больше не читает чужие сессии через event log;
  - SSE не удерживает соединение пула БД;
  - периодические задачи воркера ставятся и при занятой очереди;
  - индекс `ix_events_entity` объявлен в модели, `alembic check` чистый и добавлен в CI;
  - `useResource` игнорирует устаревшие ответы и не показывает старые данные вместе с ошибкой; `signIn` больше не глотает ошибку `/auth/me`;
  - удалена мёртвая настройка `BERRY_CSRF_TTL_SECONDS`; чеклист `docs/SECURITY.md` пополнен пунктами 19-25;
  - конфликты уникальности откатываются savepoint'ом, а не всей транзакцией запроса;
  - исключение участника в UI требует подтверждения.

## В работе

- PR с Phase 1 и исправлениями, зелёный CI, архивирование change.

## Дальше

1. Закрыть `office-foundation`: PR, зелёный CI, ревью человека, архив.
2. Создать change для Phase 2 (agent runtime).
3. Держать `AGENTS.md` и `memory-bank/` в синхроте с реальным состоянием репо.

## Известные ограничения

- Agent loop и реестр провайдеров появляются в Phase 2; продукт пока без агентов.
- Песочница, MCP и git-интеграция появляются в Phase 3.
- Локально нет `psql`: Postgres поднимается в Docker (порт 5433).
- Гонка в `useResource` исправлена без автоматического теста: на фронтенде только e2e-инфраструктура, добавление тест-раннера означало бы новую зависимость.
- Открытые вопросы ревью (сессии при исключении участника, маркер eventual, субъект `login_failed`, «сессии» у роли member) вынесены в `activeContext.md`.
