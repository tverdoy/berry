# Progress

## Сделано

- План по фазам и архитектура: `docs/ROADMAP.md`, `docs/ARCHITECTURE.md`, `design.md` (17 решений).
- OpenSpec change `office-foundation`: proposal, три capability spec, design, 38 задач; `openspec validate --strict` проходит.
- Инициализация репозитория: `AGENTS.md`, `memory-bank/`, проектные скилы `office-*`, агенты `office-backend`, `office-frontend`, `office-reviewer`.
- Каркас Phase 1: `backend/`, `frontend/`, `deploy/` (пишется в параллельной сессии).

## В работе

- Phase 1: каркас есть, но `app/events`, `app/identity`, `app/domain`, тесты и эксплуатационная документация ещё впереди.

## Дальше

1. Продолжить `office-foundation`: event log, identity & access, observability, базовый UI.
2. Создать change для Phase 2 (agent runtime).
3. Держать `AGENTS.md` и `memory-bank/` в синхроне с реальным состоянием репо.

## Известные ограничения

- Песочница, MCP и git-интеграция появляются в Phase 3.
- `docs/DEVELOPMENT.md` и `docs/OPERATIONS.md` упомянуты в `backend/README.md`, но ещё не написаны.
