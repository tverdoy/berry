---
name: office-backend
description: >-
  Правила реализации серверного кода berry (Python 3.12, FastAPI, SQLAlchemy 2.0, воркер).
  Используй при добавлении и правке HTTP-маршрутов, доменных сервисов, фоновых задач и конфигураций.
  Для событий дополнительно смотри office-event-log, для прав — office-identity-access,
  для миграций — office-db-migrations, для песочницы — office-sandbox-tools.
---

# Office Backend

## Inputs to collect
- Какое требование `openspec/specs/` (или дельта-спеки активного change) и какой ADR в `docs/adr/` реализуются.
- Какие права `Action`, доменные события и настройки `BERRY_*` затрагиваются.

## Procedure
1. Прочитай `backend/AGENTS.md`, релевантные записи в `memory-bank/lessons.md` (`[sqlalchemy]`) и требование спеки.
2. Держи маршрут в `backend/app/api/routes/` тонким: валидация Pydantic → `authorize(...)` через `backend/app/identity/policy.py` (с `project_id` на проектных ресурсах) → вызов сервисного слоя → публикация события в той же транзакции → ответ.
   Причина: бизнес-логика в роутах недоступна воркеру и обходит аудит; прямые проверки `.role` блокируются `scripts/ai/check_arch.py`.
3. Помни про `TransactionalRoute`: обычные маршруты коммитят транзакцию до отправки ответа, а пробы `/health/*` и `/metrics` выводятся из него и возвращают `503` при отказе БД.
4. В async SQLAlchemy считывай примитивные ID в переменные до `expire_all()` / выхода из транзакции, а ожидаемые конфликты уникальности оборачивай в `async with session.begin_nested():` (SAVEPOINT).
5. В фоновых задачах `backend/app/worker/` соблюдай 3-фазный цикл: короткая транзакция захвата lease → внешний I/O (LLM, Docker, HTTP) **вне транзакции** → короткая транзакция записи результата и события.
6. Получай секреты только через сервисный слой с расшифровкой на лету, никогда не возвращай их в API и прокидывай `correlation_id` и `workspace_id` в контекст `structlog` (никаких `print(` и `datetime.utcnow`).
7. При добавлении настройки `BERRY_*` в `backend/app/core/config.py` добавь пример в `deploy/.env.example` и описание в `docs/DEVELOPMENT.md`.

## Output contract
- Код размещён в профильном пакете `backend/app/`, `python3 scripts/ai/check_arch.py` проходит без ошибок.
- Типы и стиль чистые: `cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy app tests`.
- Поведение покрыто unit/integration тестами (включая негативные кейсы прав и идемпотентности), `check_docs.py` зелёный.

## Failure handling
- Требуется новая внешняя библиотека в `backend/pyproject.toml`: сначала зафиксируй выбор в `design.md` активного OpenSpec change, не редактируй зависимости попутно.
- Ломается обратная совместимость контракта API/события: введи новую версию схемы или переходный период по спеке.
