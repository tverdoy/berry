# Spec Delta: production-ops-and-verification

## MODIFIED Requirements

### Requirement: Разделённая production-топология с фронтендом, TLS и раздельными образами
System SHALL поставлять раздельные конфигурации для базового, dev и production развёртывания, отдельные минимальные Rust-образы `api` (без инструментов песочницы и тестовых заглушек), `worker` (с `tini`, `git`, `docker-cli` и Rust `berry-sandbox-agent`), `egress-proxy` и `frontend` (с reverse proxy, TLS и security headers `HSTS`, `CSP`, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`) без Python-интерпретатора в runtime-образах.

#### Scenario: Чистая установка по инструкции
- **WHEN** оператор копирует `.env.example` в `.env`, задаёт секреты и запускает стек по инструкции установки
- **THEN** конфигурация валидируется без ошибок относительных путей монтирования, запускаются нативные Rust-сервисы `migrate`, `api`, `worker`, `egress-proxy` и `frontend`, а тестовые сервисы и порт БД не публикуются наружу в production

#### Scenario: Строгие проверки production при старте
- **WHEN** сервис стартует с `BERRY_ENVIRONMENT=production` с дефолтным паролем БД (на любом хосте), без `BERRY_MASTER_KEY`/`BERRY_MASTER_KEYS`, с `local_rootful`/`proxy` или с `remote` без `tcp://`/`https://` и TLS-сертификатов
- **THEN** сервис отказывается запускаться с явным диагностическим сообщением

### Requirement: Надёжная проверка миграций и пути обновления
System SHALL проверять встроенные SQL-миграции (`backend/sql_migrations/`) на разрушающие операции и тяжёлые блокировки (переименование или удаление колонок, выставление `NOT NULL` без expand/contract, блокирующие индексы на существующих таблицах) и подтверждать идемпотентный накат как на чистую БД, так и поверх существующей схемы `0028_v2_ops_backup_runs`.

#### Scenario: Обнаружение переименования или удаления колонки
- **WHEN** в `backend/sql_migrations/` добавляется инкрементальная миграция, переименовывающая или удаляющая колонку либо выставляющая `NOT NULL` без контракта expand/contract
- **THEN** статическая проверка завершается ошибкой и блокирует слияние

#### Scenario: Обратимость миграции retention-класса
- **WHEN** выполняется проверка миграции или отката класса удержания `metrics` на базе с существующими событиями
- **THEN** операция завершается без конфликта с триггером неизменяемости `events_append_only`

#### Scenario: Апгрейд с существующей БД версии 0028
- **WHEN** `berry migrate` запускается на базе данных, мигрированной предыдущей версией до `0028_v2_ops_backup_runs`
- **THEN** раннер распознаёт существующую схему, фиксирует базовую ревизию без потери данных и выводит `/health/ready` в состояние `ready`

### Requirement: Трёхуровневая пирамида верификации и реальные LLM-evals
System SHALL поддерживать: (1) быстрые Rust unit-тесты без БД (`cargo test --workspace --lib`) и frontend unit-тесты, (2) интеграционные тесты против PostgreSQL с матрицей RBAC, нативными mock-серверами (`fake-provider`/`fake-git-host`/`fake-mcp`) и `SIGKILL` crash-тестами воркера, (3) нативный eval-раннер (`berry eval`) и статический контроль `cargo clippy --workspace --all-targets -- -D warnings` и `cargo fmt --check`.

#### Scenario: Unit-тесты без базы данных
- **WHEN** запускается `make test-unit`
- **THEN** все Rust unit-тесты всех крейтов выполняются без подключения к базе данных и без массовой очистки таблиц

#### Scenario: Автоматическое покрытие RBAC всех маршрутов
- **WHEN** в API добавляется новый маршрут без проверки в матрице безопасности (4 роли, чужой workspace, `restricted`-проект, PAT scope, CSRF)
- **THEN** тест матрицы RBAC падает в CI

#### Scenario: Реальный SIGKILL-тест воркера
- **WHEN** в интеграционном тесте воркер принудительно завершается сигналом `SIGKILL` во время хода или ожидания
- **THEN** после перезапуска осиротевшие контейнеры, сети и временные тома убираются, задача корректно восстанавливается или переходит в `dead_letter`, а ожидания человека не теряются

#### Scenario: Проверка качества и безопасности Rust-кода
- **WHEN** запускается `make lint`
- **THEN** выполняются `cargo fmt --check`, `cargo clippy --workspace --all-targets -- -D warnings`, а также фронтенд-линтеры и проверка типов TypeScript
