# Active Context

## Где мы сейчас

Идёт реализация Phase 1 по change `office-foundation`. Каркас уже есть: `backend/` (FastAPI, `app/core`, `app/api`, `app/observability`, `app/worker`, миграции Alembic, `tests/`), `frontend/` (Vite, React, `src/app`, `src/design`), `deploy/` (Docker Compose). Код пишется в параллельной сессии — эти каталоги не трогать без координации.

## Текущий фокус

Phase 1: event log, identity & access, observability, базовый UI. Модулей `app/events`, `app/identity`, `app/domain` и документов `docs/DEVELOPMENT.md`, `docs/OPERATIONS.md`, `docs/EVENT_LOG.md`, `docs/ACCESS.md` пока нет.

## Что уже сделано

- План по восьми фазам и архитектура из 17 решений: `docs/ROADMAP.md`, `docs/ARCHITECTURE.md`, `design.md`.
- Три capability ядра в спеках: `identity-access`, `event-log`, `observability`.
- 38 задач Phase 1 в `tasks.md`.
- Инициализация репозитория для агентов: `AGENTS.md`, `memory-bank/`, скилы `office-*`, агенты `office-backend`, `office-frontend`, `office-reviewer`.

## Следующий шаг

Продолжить Phase 1 по `tasks.md`: event log, затем identity & access, observability, базовый UI. После закрытия Phase 1 — change для Phase 2 (agent runtime).

## Открытые вопросы

- Первый git-провайдер: GitHub как стартовое допущение, абстракция провайдера заложена.
- Образ для браузерного e2e тестировщика: фиксируется в Phase 3.
- Срок хранения событий: 90 дней обычные, 365 дней аудит; значения настраиваемые.
- Хостинг: VPS с Docker Compose как допущение.

## Чего не делать

- Не начинать Phase 2-8 до закрытия Phase 1.
- Не менять требования в обход OpenSpec change.
- Не добавлять зависимости и паттерны, которых нет в `design.md`.
- Не переписывать код и каталоги, которые ведёт параллельная сессия.
