# Памятка Expand / Contract и безопасного DDL в PostgreSQL

1. **Безопасные операции (Expand):**
   - `ADD COLUMN ... NULL` или `ADD COLUMN ... NOT NULL DEFAULT <const>` (метаданные без full table rewrite).
   - Создание новой таблицы, внешнего ключа `NOT VALID` с последующей валидацией на больших объёмах, добавление нового значения enum, `CREATE INDEX CONCURRENTLY` с директивой `-- no-transaction` в `backend/sql_migrations/`.
2. **Опасные операции (требуют двухфазного релиза и запрещены в одном шаге с читающим кодом):**
   - `DROP TABLE` / `DROP COLUMN` на таблицах предыдущего релиза без переходной фазы;
   - `ALTER COLUMN ... TYPE` с перезаписью таблицы под `ACCESS EXCLUSIVE` блокировкой;
   - Добавление `NOT NULL` без `DEFAULT` на непустую таблицу без предварительного backfill батчами.
3. **Партиционированный журнал `events`:**
   - Учитывай двухуровневое партиционирование (`LIST (retention_class)` → помесячный `RANGE (occurred_at)`): первичные и уникальные ограничения партиционированной таблицы в PostgreSQL обязаны включать ключи партиционирования, поэтому глобальная таблица идемпотентности ведётся отдельно (`event_idempotency`).
4. **Совместимость `berry migrate`:**
   - Раннер `backend/crates/berry-core/src/db.rs` работает под `pg_advisory_lock`, фиксирует применённые ревизии в `berry_schema_migrations`, идемпотентно подхватывает БД с `alembic_version = 0028_v2_ops_backup_runs` и поддерживает план отката через отдельный forward-fix SQL.
