---
name: office-db-migrations
description: >-
  Правила проектирования схемы PostgreSQL и встроенных SQL-миграций `berry migrate` в berry:
  zero-downtime expand/contract, линейная нумерация ревизий, партиции журнала событий и защита от блокировок.
  Используй перед созданием или правкой любого файла в backend/sql_migrations/ и SQL-запросов SQLx.
---

# Office DB & Migrations

## Inputs to collect
- Какие таблицы, столбцы, индексы, внешние ключи или партиции добавляются либо изменяются.
- Есть ли в таблицах данные предыдущего релиза (прозрачный апгрейд с `0028_v2_ops_backup_runs` и предыдущих ревизий `berry_schema_migrations`).

## Procedure
1. Прочитай `memory-bank/lessons.md` (`[migrations]`), `backend/crates/berry-core/src/db.rs` и памятку [references/expand-contract.md](references/expand-contract.md).
2. Проверь порядок SQL-файлов в `backend/sql_migrations/` (`0001_initial_schema.sql`, `0002_*.sql`, ...): нумерация обязана быть строго линейной, а новая миграция — зарегистрирована в встроенном списке раннера `berry migrate` (`backend/crates/berry-core/src/db.rs`).
3. Соблюдай паттерн **expand/contract**:
   - новые столбцы на существующих таблицах добавляй nullable либо с безопасным серверным `DEFAULT` (в Postgres 11+ константный default не переписывает таблицу);
   - не делай `DROP COLUMN`, `DROP TABLE` или сужение типа в одном релизе с кодом, который мог читать старое поле;
   - пиши DDL идемпотентно (`IF NOT EXISTS` / проверка каталога), а при использовании `CREATE INDEX CONCURRENTLY` добавляй директиву `-- no-transaction`.
4. Для крупных таблиц (`events`, `jobs`, `agent_stream_events`) обязательно проектируй композитные индексы под реальные `WHERE` + `ORDER BY` горячих запросов воркера и API, избегая полных последовательных сканов.
5. Проверяй совместимость обоих сценариев `berry migrate`: накат на пустую БД (с созданием помесячных партиций `events_<class>_YYYY_MM`) и апгрейд поверх существующей БД с исторической `alembic_version = 0028_v2_ops_backup_runs`.
6. Если добавляется новая доменная таблица, проверь, должна ли она входить в список очистки `e2e-reset` в `Makefile` и SQL-запросы моделей соответствующих крейтов.

## Output contract
- Линейная нумерация в `backend/sql_migrations/` без конфликтов версий и актуальный `LATEST_MIGRATION_VERSION` в `berry-core` (проверяется `/health/ready`).
- На изолированной БД проходит повторный прогон `berry migrate` (идемпотентность), а также `make test-integration` (`backend/crates/berry-api/tests/postgres_integration.rs`).
- Для `xid8` и новых столбцов нет несовместимых кастов в SQLx-запросах (`cargo test --workspace --lib`).

## Failure handling
- После rebase на `trunk` две ветки заняли один и тот же номер ревизии `NNNN`: перенумеруй свою миграцию линейно поверх свежей головы `trunk` и обнови список в `backend/crates/berry-core/src/db.rs` до открытия PR.
