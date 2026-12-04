# berry-backend

Backend командного сервера office: FastAPI + asyncio, Postgres как единственный источник истины
(состояние, append-only event log, очередь фоновых задач).

## Быстрый старт

```bash
uv sync                      # зависимости
uv run alembic upgrade head  # миграции
uv run uvicorn app.main:app --reload
uv run python -m app.worker  # воркер фоновых задач
```

Полное описание окружения — в `docs/DEVELOPMENT.md`, эксплуатации — в `docs/OPERATIONS.md`.

## Структура

| Каталог | Назначение |
|---|---|
| `app/core` | конфиг, контекст выполнения, логирование, редакция секретов, доступ к БД |
| `app/api` | HTTP-обработчики и зависимости |
| `app/events` | публикация и чтение event log, проекции, политика удержания |
| `app/identity` | пользователи, сессии, приглашения, RBAC, personal access tokens |
| `app/observability` | логи, трассировка, метрики, health и readiness, диагностика |
| `app/worker` | очередь и фоновые задачи |
| `migrations` | миграции Alembic |
| `tests` | unit и integration тесты |
