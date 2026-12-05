# Proposal

## Why

Office — командный сервер-оркестратор, который превращает задачу человека («сделай авторизацию по OTP») в управляемый процесс: CEO ставит задачу на доску, Team Lead строит dynamic workflow, роли (аналитик, разработчик, тестировщик) исполняют ноды с handoff, человек отвечает на вопросы и принимает работу, COO следит за здоровьем офиса.

Сейчас такого продукта нет — есть только описание и опыт аналогичной внутренней системы. Проект сразу делается как release-ready продукт, а не прототип, поэтому первым шагом фиксируется фундамент: идентификация и доступ, append-only event log и наблюдаемость. Без них нельзя безопасно запускать агентов, которые пишут код в репозитории команды, и нельзя построить доску, handoff, workflow и метрики COO — все они читают и пишут одно и то же состояние.

## What Changes

- Создаётся каркас продукта: монорепо, backend на Python 3.12 + FastAPI + asyncio, frontend на React + TypeScript + Vite, Postgres с миграциями, CI и локальное dev-окружение.
- Вводится tenancy-модель `workspace -> project` и RBAC (owner / admin / member / viewer) на уровне workspace и project.
- Реализуется аутентификация username + password: argon2id, httpOnly-сессии, CSRF-защита, rate limit и блокировка, invite-ссылки от админа, PAT для CLI и скриптов.
- Вводится append-only event log как источник истины для аудита, проекций UI и будущих метрик COO; все доменные изменения публикуются событиями.
- Закладывается наблюдаемость: структурные логи, трейсы, метрики, health и readiness.
- Фиксируется архитектура всего продукта и roadmap фаз в `design.md`, `docs/ARCHITECTURE.md` и `docs/ROADMAP.md`.

Не входит в этот change: agent loop и реестр провайдеров моделей (Phase 2), тулзы, песочница, MCP, саб-агенты и git/PR (Phase 3), board, роли, handoff, вопросы и апрувы (Phase 4), workflow engine (Phase 5), поверхности UI (Phase 6), COO (Phase 7), hardening и релиз (Phase 8).

## Capabilities

### New Capabilities
- `identity-access`: аутентификация username + password, пользователи, workspaces, членство, RBAC, сессии, PAT, invite.
- `event-log`: append-only журнал доменных событий, его схема, публикация событий, чтение, проекции и аудит.
- `observability`: структурные логи, трейсы, метрики, health и readiness, корреляция запросов.

### Modified Capabilities

Существующих specs в проекте нет, изменений требований нет.

## Impact

- Новые компоненты: backend (Python 3.12, FastAPI, asyncio, uv), frontend (React, TypeScript, Vite), Postgres + Alembic, CI.
- Зависимости: Postgres как единственное хранилище состояния и очереди; Docker для dev-окружения и песочницы в следующих фазах.
- Все последующие фазы опираются на этот фундамент: сессии агентов, задачи, handoff, workflow и метрики COO пишут через event log и проверяют права через identity-access.
- Вне scope: SSO и внешние IdP, публичный SaaS и биллинг, мобильные клиенты.

## Roadmap

| Phase | Содержание |
|---|---|
| 0 | Spec: план и архитектура в OpenSpec, каркас репо |
| 1 | Foundation: identity-access, event-log, observability, CI (этот change) |
| 2 | Agent runtime: сессии, agent loop, реестр провайдеров, стриминг, контекст, учёт стоимости, чат |
| 3 | Tools & sandbox: tool registry и права, контейнер + git worktree, MCP, саб-агенты, git и PR |
| 4 | Office core: board, роли, handoff, вопросы и апрувы, артефакты, split-screen оболочка |
| 5 | Workflow engine: dynamic workflow, валидация, исполнение, бюджеты, rework |
| 6 | Surfaces: граф воркфлоу, spec/diff/PR viewers, настройки, полировка |
| 7 | COO: метрики, детекция проблем, IMP, триаж |
| 8 | Hardening: безопасность, нагрузка, бэкапы, документация, e2e, релиз |
