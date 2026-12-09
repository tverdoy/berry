---
name: office-db-migrations
description: >-
  Правила проектирования схемы PostgreSQL и миграций Alembic в berry: zero-downtime expand/contract,
  проверка единственной головы, обратимый downgrade, партиции журнала событий и защита от блокировок.
  Используй перед созданием или правкой любого файла в backend/migrations/ и ORM-моделей SQLAlchemy.
---

# Office DB & Migrations

## Inputs to collect
- Какие таблицы, столбцы, индексы, внешние ключи или партиции добавляются либо изменяются.
- Есть ли в таблицах данные предыдущего релиза (фикстура `backend/tests/fixtures/previous_release/`).

## Procedure
1. Прочитай `memory-bank/lessons.md` (`[migrations]`, `[sqlalchemy]`) и памятку [references/expand-contract.md](references/expand-contract.md).
2. Проверь текущую голову миграций (`cd backend && uv run alembic heads`), чтобы `down_revision` новой ревизии указывал строго на единственную актуальную голову ветки (без ветвления графа миграций).
3. Соблюдай паттерн **expand/contract**:
   - новые столбцы на существующих таблицах добавляй nullable либо с безопасным серверным `server_default` (в Postgres 11+ константный default не переписывает таблицу);
   - не делай `DROP COLUMN`, `DROP TABLE` или сужение типа в одном релизе с кодом, который мог читать старое поле (проверяется `backend/scripts/upgrade_check.py`);
   - синхронно обновляй SQLAlchemy-модели и проверяй отсутствие расхождений через `uv run alembic check`.
4. Реализуй честный обратимый `downgrade()`, восстанавливающий предыдущую схему без синтаксических ошибок и висящих типов/индексов.
5. Для крупных таблиц (`events`, `jobs`, `agent_stream_events`) обязательно проектируй композитные индексы под реальные `WHERE` + `ORDER BY` горячих запросов воркера и API, избегая полных последовательных сканов.
6. Если добавляется новая доменная таблица, проверь, должна ли она входить в список очистки `e2e-reset` в `Makefile` и манифест проверки `backend/scripts/backup_restore.py`.

## Output contract
- Единственная голова в `uv run alembic heads` и чистый `uv run alembic check`.
- На изолированной БД проходит полный цикл: `uv run alembic upgrade head` → `uv run alembic downgrade -1` → `uv run alembic upgrade head`.
- Статическая проверка `cd backend && uv run python scripts/upgrade_check.py` (если применима) не находит запрещённых разрушающих операций.

## Failure handling
- После rebase на `trunk` обнаружились две головы миграций: переставь `down_revision` своей новой миграции линейно на свежую голову `trunk` до открытия PR.
