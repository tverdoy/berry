# Active Context

## Где мы сейчас

Phase 1 (foundation) закрыта: PR #1 и PR #2 смержены в `trunk` (merge `5e9df36`), CI зелёный. На момент первого мерджа CI был красным; разбор показал два дефекта:

- фикстура `apply_migrations` брала локальный дефолт БД (порт 5433), потому что в CI не задан `BERRY_TEST_DATABASE_URL` — все unit-тесты падали на setup;
- ответ уходил клиенту до коммита транзакции (teardown зависимости выполняется после отправки ответа), поэтому сразу после входа или выпуска приглашения следующий запрос мог получить 401 или 404 — это ловили два e2e-теста.

Оба исправлены в PR #2 (ветка `fix/office-foundation-ci-transaction`): коммит до отправки ответа через `TransactionalRoute` (решение D18 в `design.md`, задачи 7.1–7.3 в `tasks.md`), переменная в workflow, регрессионные тесты. Локально зелёные ruff, mypy, 62 unit и 117 integration тестов, 14 e2e.

Проведено независимое ревью Phase 1 (verifier): 4 high, 8 medium, 9 low находок. Исправлены все high и существенная часть medium (см. `memory-bank/progress.md`).

Change `office-foundation` архивирован: `openspec/changes/archive/2026-12-05-office-foundation/`. Его дельта-спеки сведены в главные спеки `openspec/specs/{event-log,identity-access,observability}/spec.md` (9, 10 и 7 требований), `openspec validate --specs --strict` проходит. Архив и главные спеки — в ветке `chore/archive-office-foundation`, мердж в `trunk` за человеком.

## Текущий фокус

PR с архивом `office-foundation` и главными спеками (ветка `chore/archive-office-foundation`), затем Phase 2 (agent runtime) по change `office-agent-runtime`.

## Что уже сделано

- План по восьми фазам и архитектура из 17 решений: `docs/ROADMAP.md`, `docs/ARCHITECTURE.md`, `design.md`.
- Три capability ядра в главных спеках `openspec/specs/`: `identity-access`, `event-log`, `observability`; 41 задача Phase 1 выполнена.
- Backend: `app/core`, `app/api`, `app/events`, `app/identity`, `app/observability`, `app/worker`, четыре миграции Alembic.
- Frontend: вход, приглашения, workspaces, projects, участники, сессии, токены; дизайн-токены и каркас приложения.
- HTTP-чтение журнала: `GET /api/events/entities/{entity_type}/{entity_id}` (история сущности) и
  `GET /api/workspaces/{id}/activity` (проекция с пометкой `consistency: eventual` при отставании).
- Документация: `docs/DEVELOPMENT.md`, `docs/OPERATIONS.md`, `docs/EVENT_LOG.md`, `docs/ACCESS.md`, `docs/SECURITY.md`.
- CI: `.github/workflows/ci.yml` (линт, типы, миграции + `alembic check`, тесты на Postgres-сервисе, e2e).

## Следующий шаг

Смержить PR с архивом `office-foundation` и главными спеками (мердж в `trunk` — человеком). Затем Phase 2: реализация по change `office-agent-runtime`.

## Открытые вопросы

- Исключение участника из workspace не отзывает его сессии: спека молчит, нужно решение — обрывать ли доступ сразу.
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
