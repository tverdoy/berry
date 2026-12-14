# AGENTS.md

`berry` — коммерческий self-hosted сервер-оркестратор командной ИИ-разработки: доска задач, настраиваемые профили агентов и DAG-плейбуки, контейнерная песочница, durable human-in-the-loop, split-screen кокпит поверхностей и контур Engineering Ops (COO).

## Карта репозитория

- `backend/` — Rust 2024 / Cargo workspace (`backend/AGENTS.md`, `backend/Cargo.toml`): `backend/crates/` (`berry-core`, `berry-observability`, `berry-events`, `berry-identity`, `berry-worker`, `berry-agent`, `berry-tools`, `berry-office`, `berry-workflow`, `berry-coo`, `berry-api`, `berry-fake-servers`, `berry-bin`, `berry-sandbox-agent`), `backend/sql_migrations/`.
- `frontend/` — React 19 / TypeScript / Vite кокпит (`frontend/AGENTS.md`): `frontend/src/` (`app`, `assistant`, `surfaces`, `design`, `features`, `api`), `frontend/e2e/`.
- `openspec/` — нормативные спецификации (`openspec/specs/`) и активные изменения (`openspec/changes/`, правила — `openspec/AGENTS.md`).
- `memory-bank/` — оперативная память агентов: горячая сводка `memory-bank/activeContext.md`, изолированные заметки параллельных веток `memory-bank/streams/`, реестр граблей `memory-bank/lessons.md`, обзорные карточки проекта.
- `docs/` — справочники подсистем, `docs/AI_HARNESS.md` и реестр архитектурных решений `docs/adr/`.
- `.agents/` — проектные субагенты (`.agents/agents/`), модульные скилы (`.agents/skills/`) и жизненные хуки (`.agents/hooks.json`).
- `scripts/` — синхронизация харнесов `scripts/sync_harnesses.py` и инструменты ИИ-контура `scripts/ai/`.
- `deploy/` — конфигурации Docker Compose, Prometheus и `deploy/.env.example`.

## Маршрутизация источников истины (SSoT)

| Вопрос | Единственный источник истины |
| :--- | :--- |
| Что система обязана делать (контракт) | `openspec/specs/` и дельта-спеки активного change в `openspec/changes/` |
| Почему выбрана архитектура (инварианты) | `docs/adr/` и `docs/ARCHITECTURE.md` |
| Над чем сейчас работают ветки и что блокирует | `memory-bank/activeContext.md` + файл вашего потока в `memory-bank/streams/` |
| Известные нетривиальные баги и ловушки | `memory-bank/lessons.md` |
| Пошаговый плейбук реализации в конкретном слое | Профильный скил `.agents/skills/` (`office-*`) |

## Основные команды (из корня репозитория)

- Справка по целям: `make help`
- Быстрый гейт ИИ-контура, границ слоёв и документации (`< 3` с, без БД): `make check-ai`
- Дашборд бюджетов контекста: `make ai-status`
- Линтеры, форматтеры и типы (backend + frontend): `make lint` / автоформат: `make format`
- Тесты backend: `make test-unit` (без Postgres), `make test-integration`, `make eval` (база `berry_eval`)
- Фронтенд и e2e: `cd frontend && pnpm build`, `make e2e`
- Параллельный изолированный поток (`git worktree` + порты, Compose, зависимости и БД): `make worktree-new TASK=<slug>`, `make worktree-list`, `make worktree-rm TASK=<slug>`, `make worktree-lock` / `make worktree-unlock`
- OpenSpec: `openspec list --json`, `openspec status --change <change> --json`, `openspec validate --specs --strict`

## Порядок работы агента

1. Прочитай `memory-bank/activeContext.md`, карточку своего потока в `memory-bank/streams/` и релевантную спеку в `openspec/specs/` (или дельту активного change).
2. Активируй профильный скил `office-*` под домен задачи; для проектирования спек делегируй `office-architect`, для аудита безопасности — `office-security`, для независимой приёмки — `office-reviewer`.
3. Поведенческие требования меняются только через OpenSpec change; сквозные решения фиксируются в `docs/adr/`.
4. Веди оперативные заметки ветки только в `memory-bank/streams/` (не раздувай `memory-bank/activeContext.md`), а новые нетривиальные грабли заноси в `memory-bank/lessons.md`.
5. Перед коммитом и открытием PR убедись, что проходят профильные тесты, `make lint` и `make check-ai`.

## Язык, Git и безопасность

- **Язык:** документация, OpenSpec, комментарии и docstring — на русском; структурные заголовки OpenSpec и `SHALL`/`MUST` — на английском; код и идентификаторы — на английском.
- **Git и PR:** защищённая ветка интеграции — `trunk`. Работа ведётся только в feature-ветке от `trunk` (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`). Прямой пуш в `trunk` запрещён хуком `PreToolUse`; агент вправе самостоятельно мерджить PR в `trunk` через `gh pr merge` после прохождения обязательных проверок (`make check-ai`, `make lint`, профильные тесты) и независимого ревью (`office-reviewer` = `PASS`, а при затрагивании безопасности — `office-security` = `SECURE`).
- **Секреты и изоляция:** `.env` никогда не читается в контекст модели и не коммитится (ориентир — `deploy/.env.example`); секреты не попадают в логи, промпты, трейсы, ответы API и события; код агентов продукта исполняется только внутри контейнерной песочницы.
