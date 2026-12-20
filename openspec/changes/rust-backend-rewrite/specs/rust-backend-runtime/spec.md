# rust-backend-runtime Specification

## Purpose

Нативный серверный рантайм `berry` на Rust (Cargo workspace, единый бинарник `berry` и статический `berry-sandbox-agent`), обеспечивающий мгновенный холодный старт, низкое потребление памяти, компиляционную изоляцию архитектурных слоёв и полную совместимость с PostgreSQL 16, криптографией секретов и React-кокпитом.

## ADDED Requirements

### Requirement: Единый Cargo workspace и мульти-подкомандный бинарник
System SHALL собирать весь серверный стек `berry` из единого Cargo workspace в `backend/` в нативный бинарник `berry` с подкомандами `api`, `worker`, `egress-proxy`, `migrate`, `crypto`, `eval`, `fake-provider`, `fake-git-host`, `fake-mcp` и отдельный статический бинарник `berry-sandbox-agent` без зависимости от интерпретатора Python или Go в runtime-образах.

#### Scenario: Запуск основных режимов из единого бинарника
- **WHEN** оператор запускает `berry api`, `berry worker`, `berry egress-proxy` или `berry migrate`
- **THEN** каждый режим стартует как нативный процесс Tokio с чтением переменных `BERRY_*`, структурным JSON-логированием и корректной обработкой `SIGTERM`

#### Scenario: Статический агент песочницы на Rust
- **WHEN** воркер монтирует `berry-sandbox-agent` внутрь контейнера песочницы и вызывает операции по JSON-RPC через stdin/stdout
- **THEN** агент исполняет все 13 операций (`read_file`, `edit_file`, `apply_patch`, `write_file`, `delete_file`, `move_file`, `glob_files`, `grep_search`, `git_status`, `git_diff`, `git_log`, `git_commit`, `shell_exec`) с изоляцией `openat`/`O_NOFOLLOW` и без доступа за пределы `/workspace`

### Requirement: Компиляционные границы слоёв и типобезопасный RBAC
System MUST разделять серверную кодовую базу на независимые Cargo-крейты с ацикличным графом зависимостей (`berry-core` без внутренних зависимостей, `berry-events` только поверх `berry-core`, доменные и инфраструктурные крейты без зависимости на `berry-api`), а HTTP-маршруты `berry-api` MUST проверять доступ исключительно через policy-слой `berry-identity`.

#### Scenario: Невозможность нарушения границ слоёв
- **WHEN** разработчик пытается импортировать `berry-api` из `berry-core`, `berry-events`, `berry-identity`, `berry-office`, `berry-workflow` или `berry-coo`
- **THEN** сборка Cargo и архитектурный линтер `make check-ai` отклоняют изменение

#### Scenario: Централизованная проверка доступа на маршруте
- **WHEN** защищённый маршрут `berry-api` обрабатывает запрос пользователя или PAT
- **THEN** доступ проверяется через `berry-identity::policy::authorize` с учётом `workspace_id`, `project_id` (`restricted`), роли, скоупа PAT и аудитом отказа `identity.access_denied`

### Requirement: Совместимость со схемой PostgreSQL, криптографией и фронтендом
System MUST сохранять обратную совместимость со схемой PostgreSQL 16 (включая партиционированный журнал `events`, MVCC-курсор `(txid, seq)`, очередь `jobs` и таблицы `v2`), форматом envelope-шифрования AES-256-GCM (`v2` и чтение `v1`), хэшами паролей Argon2id, куками `berry_session`/`berry_csrf`, форматом PAT `ber_pat_` и REST/SSE-контрактом фронтенда.

#### Scenario: Вход и расшифровка секретов существующей установки
- **WHEN** Rust-сервер `berry api` подключается к базе данных, созданной предыдущей Python-версией
- **THEN** существующие пользователи успешно входят по своим паролям Argon2id, сохранённые API-ключи и прокси расшифровываются через `BERRY_MASTER_KEYS`/`BERRY_MASTER_KEY`, а фронтенд открывает доску, чат и SSE-поток без ошибок

#### Scenario: Единый конверт ошибок и корреляция запросов
- **WHEN** запрос к `berry api` завершается ошибкой валидации, доступа или доменного конфликта
- **THEN** сервер возвращает JSON `{"error": {"code", "message", "details", "correlation_id"}}` и заголовок `X-Correlation-ID`, коммитя транзакции успешных запросов до отправки ответа

### Requirement: Встроенный раннер SQL-миграций
System SHALL выполнять миграции схемы PostgreSQL командой `berry migrate` поверх встроенных в бинарник SQL-файлов с консультативной блокировкой, поддержкой чистой установки и безопасным подхватом баз данных на ревизии `0028_v2_ops_backup_runs`, а `GET /health/ready` MUST проверять актуальность применённой версии схемы.

#### Scenario: Чистая инициализация и повторный идемпотентный запуск
- **WHEN** оператор запускает `berry migrate` на пустой базе PostgreSQL 16 и затем повторно запускает `berry migrate`
- **THEN** первый запуск создаёт полную схему, партиции журнала и триггер `events_append_only`, а повторный запуск завершается за миллисекунды без изменений и без ошибок

#### Scenario: Проверка готовности при немигрированной БД
- **WHEN** `berry api` запущен с неприменёнными SQL-миграциями и вызывается `GET /health/ready`
- **THEN** сервер отвечает HTTP `503` с диагностикой отставания миграций и выставляет `db_migrations_pending > 0`

### Requirement: Эффективность старта, памяти и конкурентной нагрузки
System SHALL обеспечивать холодный старт процессов `berry api`, `berry worker` и `berry egress-proxy` быстрее 100 мс (без учёта сети БД), резидентное потребление памяти в покое не выше 64 МиБ RSS на процесс и неблокирующую конкурентную обработку HTTP, SSE push-fanout (`LISTEN/NOTIFY`) и очередей воркера (`default`, `workflow`, `agent`).

#### Scenario: Измерение холодного старта и RSS
- **WHEN** `berry api` запускается против локального PostgreSQL и обрабатывает `/health/live`
- **THEN** время от старта процесса до первого ответа `200 OK` не превышает 100 мс, а RSS процесса в покое составляет менее 64 МиБ
