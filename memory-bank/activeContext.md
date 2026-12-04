# Active Context

## Где мы сейчас

Phase 1 (foundation) реализована в ветке `feat/office-foundation`. Локально зелёные: `ruff check`, `ruff format --check`, `mypy app tests`, `alembic check`, 168 unit и integration тестов, eslint, prettier, `tsc -b`, `vite build`, 13 e2e-тестов Playwright на пересобранном Docker-образе. Change `office-foundation`: 38/38 задач, `openspec validate --strict` проходит.

Проведено независимое ревью Phase 1 (verifier): 4 high, 8 medium, 9 low находок. Исправлены все four high и существенная часть medium (см. `memory-bank/progress.md`).

Phase 1 считается закрытой после ревью человека и зелёного CI в PR; затем change архивируется.

## Текущий фокус

PR с Phase 1 и исправлениями ревью, зелёный CI, затем архивирование `office-foundation` и change для Phase 2 (agent runtime).

## Что уже сделано

- План по восьми фазам и архитектура из 17 решений: `docs/ROADMAP.md`, `docs/ARCHITECTURE.md`, `design.md`.
- Три capability ядра в спеках: `identity-access`, `event-log`, `observability`; 38 задач Phase 1 выполнены.
- Backend: `app/core`, `app/api`, `app/events`, `app/identity`, `app/observability`, `app/worker`, четыре миграции Alembic.
- Frontend: вход, приглашения, workspaces, projects, участники, сессии, токены; дизайн-токены и каркас приложения.
- Документация: `docs/DEVELOPMENT.md`, `docs/OPERATIONS.md`, `docs/EVENT_LOG.md`, `docs/ACCESS.md`, `docs/SECURITY.md`.
- CI: `.github/workflows/ci.yml` (линт, типы, миграции + `alembic check`, тесты на Postgres-сервисе, e2e).

## Следующий шаг

Запушить ветку, открыть PR, дождаться зелёного CI. После подтверждения человека — архивировать `office-foundation` и создать change для Phase 2.

## Открытые вопросы

- Исключение участника из workspace не отзывает его сессии: спека молчит, нужно решение — обрывать ли доступ сразу.
- Спека `event-log` требует помечать чтение как eventual при отставании проекции; маркера нет, потому что проекцию никто не читает через API. Решить при появлении первого read-эндпоинта проекции (Phase 6-7).
- `member` в спеке описан как «работа с задачами и сессиями», а `session.read`/`session.revoke` есть только у owner/admin: уточнить, о каких сессиях речь (аутентификации или агентских).
- `identity.login_failed` публикуется от имени системы: пользователь не видит собственную неудачную попытку. Решить, считать ли его субъектом.
- Первый git-провайдер: GitHub как стартовое допущение, абстракция провайдера заложена.
- Образ для браузерного e2e тестировщика: фиксируется в Phase 3.
- Срок хранения событий: 90 дней обычные, 365 дней аудит; значения настраиваемые.
- Хостинг: VPS с Docker Compose как допущение.

## Чего не делать

- Не начинать Phase 2-8 до закрытия Phase 1 (ревью, зелёный CI, архив change).
- Не менять требования в обход OpenSpec change.
- Не добавлять зависимости и паттерны, которых нет в `design.md`.
- Не пушить в `trunk`; мердж в `trunk` — только человеком.
