# ИИ-контур разработки репозитория `berry` (AI Engineering Harness)

Документ описывает архитектуру управления контекстом, рабочей памятью, субагентами, скилами, жизненными хуками, архитектурными линтерами и параллельными `git worktree` при разработке коммерческого продукта `berry`.

---

## 1. Четырёхуровневая архитектура контекста и рабочей памяти

Для предотвращения раздувания контекста («Context Rot»), дублирования спецификаций и git-конфликтов при параллельной работе агентов контекст репозитория разделён на четыре уровня с единым владением фактами (Single Source of Truth):

| Уровень | Где живёт | Когда загружается | За что отвечает |
| :--- | :--- | :--- | :--- |
| **Tier 0: Always-On Steering** | `AGENTS.md`, `backend/AGENTS.md`, `frontend/AGENTS.md`, `openspec/AGENTS.md` | Автоматически по рабочей директории | Карта репозитория, команды `make`, маршрутизация SSoT и жёсткие инварианты слоя |
| **Tier 1: Hot Operational RAM** | `memory-bank/activeContext.md`, `memory-bank/streams/<slug>.md`, `memory-bank/lessons.md`, обзорные карточки | На старте задачи (`activeContext.md` + свой файл потока) | Пульс `trunk`, шардированный WIP параллельных потоков без git-конфликтов, реестр граблей |
| **Tier 2: Behavioral & Arch SSoT** | `openspec/specs/`, `openspec/changes/`, `docs/adr/`, `docs/*.md` | По требованию конкретной задачи | Нормативное поведение (`SHALL`/`MUST`), записи архитектурных решений (ADR) и справочники |
| **Tier 3: Procedural Runbooks** | `.agents/skills/office-*/SKILL.md` + `references/` | Progressive Disclosure при совпадении домена | Пошаговые плейбуки реализации, миграций, безопасности и верификации |

### Контекстные бюджеты (контролируются `make check-ai` и `make ai-status`)

- Корневой `AGENTS.md`: `<= 150` строк / `<= 10 240` байт.
- Вложенные `backend/AGENTS.md`, `frontend/AGENTS.md`, `openspec/AGENTS.md`: `<= 90` строк / `<= 6 144` байт каждый.
- `memory-bank/activeContext.md`: `<= 120` строк / `<= 8 192` байт (только состояние `trunk`, таблица активных потоков и межпотоковые блокеры).
- `memory-bank/streams/<slug>.md`: `<= 160` строк / `<= 10 240` байт на активный поток (шаблон — `memory-bank/streams/_TEMPLATE.md`). Удаляется при архивации change (`openspec archive`).
- `memory-bank/lessons.md`: `<= 220` строк / `<= 15 360` байт (карточки `[tag]` → `Симптом` / `Причина` / `Правило`).
- Обзорные карточки `projectbrief.md`, `productContext.md`, `systemPatterns.md`, `techContext.md`: `<= 90` строк / `<= 5 120` байт каждая.
- Архив завершённых исторических фаз хранится в `docs/history/PHASES_1_8_LOG.md` вне `memory-bank/`.

Проверить текущее заполнение бюджетов:

```bash
make ai-status
```

---

## 2. Штат проектных субагентов (`.agents/agents/`)

Субагенты синхронизируются между **Google Antigravity** (`.agents/agents/<name>.md`) и **MiniMax Code** (`~/.minimax/agents/<name>/agent.md`) скриптом `scripts/sync_harnesses.py --project-only`. Все определения используют относительные пути репозитория и ветку интеграции `trunk`.

| Субагент | Права на файлы | Назначение и триггер вызова |
| :--- | :--- | :--- |
| `office-architect` | Запись только в `openspec/` и `docs/adr/` | Декомпозиция фич, проектирование OpenSpec change, выпуск ADR, разрешение конфликтов между слоями и параллельными изменениями |
| `office-backend` | Запись в `backend/` и профильных `docs/` | Серверная реализация на Rust: Axum-роуты (`berry-api`), policy-слой (`berry-identity`), доменные крейты, журнал событий, воркер, Agent Runtime, DAG-движок, песочница, SQL-миграции (`backend/sql_migrations/`) и тесты |
| `office-frontend` | Запись в `frontend/` и профильных `docs/` | Клиентская реализация: `app-shell`, split-screen кокпит, изолированные поверхности `src/surfaces/*`, единый SSE, дизайн-токены `src/design/`, тесты |
| `office-qa` | Запись в `backend/crates/*/tests/`, `backend/crates/berry-bin/src/eval.rs`, `frontend/e2e/`, `frontend/src/**/*.test.*` | Трёхуровневая верификация: DB-free Rust unit-тесты, Postgres integration и `berry eval --provider fake`, Vitest + MSW, Playwright e2e |
| `office-security` | **Строго Read-Only** (`read_file`, `run_command`, `manage_task`, `search_web`) | Адверсариальный аудит безопасности: RBAC и PAT scopes на маршрутах, `restricted`-проекты, редакция секретов, SSRF, контейнеры песочницы/MCP, миграции |
| `office-reviewer` | **Строго Read-Only** (`read_file`, `run_command`, `manage_task`, `search_web`) | Независимая приёмка реального diff против `spec.md`, `design.md`, `make check-ai` и тестов с явным вердиктом `PASS` / `FAIL` / `PARTIAL` |
| `office-doc-gardener` | Запись в `docs/`, `memory-bank/`, `AGENTS.md` | Устранение дрейфа документации по `check_docs.py`, компактизация `memory-bank/`, перенос граблей в `lessons.md` и очистка закрытых `streams/*.md` |

---

## 3. Каталог модульных скилов (`.agents/skills/`)

Основной файл `SKILL.md` каждого скила удерживается в пределах `<= 100` строк; детальные матрицы и чеклисты вынесены в `references/` для загрузки по требованию:

1. `office-architecture` — границы Cargo-крейтов `backend/crates/berry-*` и 6 клиентских пакетов, выбор capability, работа с `docs/adr/`.
2. `office-backend` — тонкие Axum-роуты (`berry-api`), короткие транзакции, 3-фазный воркер (`berry-worker`), `ToolProvider`-плагины (`berry-tools`).
3. `office-event-log` — публикация событий в одной транзакции, композитный курсор `(txid, seq)`, классы retention, идемпотентные проекции.
4. `office-frontend` — двухпанельная модель, изоляция `frontend/src/surfaces/<name>/`, единый SSE + React Query, дизайн-токены и доступность.
5. `office-identity-access` — `backend/crates/berry-identity/src/policy.rs`, разделение `is_superadmin` и `Role::Owner`, `restricted`-проекты, PAT scopes, матричные тесты RBAC.
6. `office-sandbox-tools` — статический Rust-агент `berry-sandbox-agent` внутри контейнера песочницы, обмен через `git bundle`, `Berry Egress Proxy`, отдельные контейнеры `stdio` MCP, политики доверия.
7. `office-agent-workflow` — единый DAG (`WorkflowPlan → ExecutionRun → NodeExecution`), истинный durable `waiting_human` (`refs/berry/wip/<turn_id>`), инварианты транскрипта LLM и `handoff`.
8. `office-db-migrations` — zero-downtime SQL-миграции в `backend/sql_migrations/` (expand/contract), применение через `berry migrate`, статический линтер `scripts/ai/check_migrations.py` и партиции `events`.
9. `office-verification` — пирамида проверок: DB-free Rust unit-тесты (`cargo test --workspace --lib`), изолированная БД интеграции (`berry-api --test postgres_integration`) и `berry eval --provider fake`, Vitest и Playwright e2e без флаков.
10. `office-memory-hygiene` — протокол ведения `memory-bank/streams/<slug>.md`, карточек `lessons.md`, выпуска `docs/adr/` и архивации изменений.

---

## 4. Жизненные хуки и механические проверки (`make check-ai`)

### Автоматические хуки (`.agents/hooks.json` и `.minimax/hooks.json`)

- **`SessionStart`:**
  - `scripts/sync_harnesses.py --project-only` — синхронизирует проектные скилы и субагентов без модификации глобальных каталогов в `$HOME`;
  - `scripts/ai/session_brief.py` — инжектирует компактную сводку (`<= 350` токенов): текущая ветка и worktree, назначенные порты и `COMPOSE_PROJECT_NAME` в worktree (строго без секретов), статус блокировки корня или наличия параллельных worktree, активные потоки `streams/*.md`, прогресс `openspec/changes/*` и алерты превышения бюджетов памяти.
- **`PreToolUse`:**
  - `scripts/ai/guard_command.py` — блокирует (`deny`) прямой `git push` в `trunk`/`main`, `--force` в защищённые ветки, чтение/запись секретного `.env`, `DROP DATABASE berry` и правки/мутирующие git/make-команды в заблокированном корневом дереве (`.git/berry-primary-tree.lock`); запрашивает подтверждение человека (`ask`) на `git reset --hard`, `git clean -f` и правки корня при наличии параллельных worktree без блокировки (override: `BERRY_ALLOW_PRIMARY_TREE_EDIT=1`, `BERRY_PRIMARY_LOCK_OWNER`, `BERRY_PRIMARY_TREE_GUARD=strict|ask|off`).
- **`PostToolUse`:**
  - `scripts/sync_harnesses.py --project-only` — идемпотентный no-op, если `.agents/` не менялся.

### Быстрый гейт `make check-ai` (локально и в CI, без запуска БД)

Команда `make check-ai` последовательно выполняет четыре проверки:
1. `python3 scripts/ai/check_harness.py` — лимиты размера `AGENTS.md` и `memory-bank/**`, существование локальных путей и ссылок в инструкциях, отсутствие абсолютных домашних путей (`/Users/...`) и ветки `main`, валидность frontmatter скилов/агентов, JSON хуков и `sync_harnesses.py --project-only --check`.
2. `python3 scripts/ai/check_arch.py` — статический архитектурный линтер:
   - `ARCH-BE-001`: границы зависимостей Cargo-крейтов в `backend/crates/*/Cargo.toml`;
   - `ARCH-BE-002`: запрет прямых проверок `.role ==` / `.role !=` в `backend/crates/berry-api/src/routes/*.rs` в обход `berry_identity::policy`;
   - `ARCH-BE-003`: запрет отладочного `println!(` / `eprintln!(` / `dbg!(` в библиотечных крейтах `backend/crates/*/src/*.rs` (кроме `berry-bin`, `berry-sandbox-agent` и блоков `#[cfg(test)]`);
   - `ARCH-FE-001`: запрет прямых кросс-импортов между разными поверхностями `frontend/src/surfaces/<name>/`;
   - `ARCH-FE-002`: запрет хранения токенов, ключей и сессий в `localStorage` / `sessionStorage`.
3. `python3 scripts/ai/check_migrations.py` — статическая проверка безопасности SQL-миграций в `backend/sql_migrations/*.sql` (наличие `0001_initial_schema.sql`, уникальные монотонные префиксы `NNNN_*.sql`, отсутствие psql метакоманд `^\`, сохранность триггера `events_append_only`, запрет неаннотированных `DROP COLUMN`, `RENAME COLUMN`, `SET NOT NULL` без expand/contract `CHECK ... NOT VALID` + `VALIDATE CONSTRAINT` и `CREATE [UNIQUE] INDEX` без `CONCURRENTLY` на существующих непартиционированных таблицах).
4. `python3 scripts/ai/check_docs.py` — согласованность `docs/*.md` с Rust-источниками истины (`berry-core`, `berry-identity`, `berry-events`: настройки `BERRY_*`, права `Action`, типы событий, ссылки на e2e-спеки и файлы памяти).

---

## 5. Параллельная работа нескольких агентов (`git worktree` + изоляция портов, Compose и БД)

Чтобы параллельные ИИ-агенты не перезаписывали файлы друг друга, не сталкивались на портах (`5433`, `8000`–`8003`, `5173`, `4173`, `9000`) и контейнерах Docker Compose и не блокировали общую базу `berry`, каждый независимый поток поднимается в собственном рабочем дереве через `scripts/ai/worktree.py`:

```bash
# 1. Поднять изолированный worktree .worktrees/<slug> на ветке feat/<slug> от trunk:
#    автоматически подбирает свободный --port-offset (шаг 10, 10..490), записывает
#    уникальный COMPOSE_PROJECT_NAME=berry-wt-<slug>, смещённые порты и персональные БД
#    berry_wt_<snake_slug> / berry_eval_wt_<snake_slug> в .env, разворачивает изолированный
#    frontend/node_modules из локального кэша и создаёт memory-bank/streams/<slug>.md
#    только внутри worktree (не загрязняя корневое дерево):
make worktree-new TASK=auth-hardening

# Полная изоляция включая отдельный контейнер Postgres (или быстрый режим без БД и бутстрапа):
python3 scripts/ai/worktree.py new auth-hardening --db-mode isolated
python3 scripts/ai/worktree.py new dither-polish --no-db --no-bootstrap --port-offset 20

# 2. Посмотреть активные рабочие деревья, их Compose-проекты, порты и БД:
make worktree-list

# 3. Заблокировать/разблокировать корневое дерево от чужих параллельных правок
#    (хранится в .git/berry-primary-tree.lock вне git status):
make worktree-lock OWNER=session-main REASON="финальное ревью ветки"
make worktree-unlock

# 4. После слияния PR чисто удалить worktree, его Compose-стек и временные БД Postgres:
make worktree-rm TASK=auth-hardening
```
