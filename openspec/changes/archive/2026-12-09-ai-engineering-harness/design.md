# Design

## Context

Мотивация и перечень проблем текущей ИИ-инфраструктуры изложены в `proposal.md` (`## Why`). Проектируемый контур должен работать поверх уже сложившейся среды репозитория `berry`:
- два активно используемых локальных ИИ-харнеса — **Google Antigravity** (`.agents/`) и **MiniMax Code** (`.minimax/`), уже связанных скриптом `scripts/sync_harnesses.py`;
- процесс управления требованиями на базе **OpenSpec** (`openspec/specs/` + `openspec/changes/*`, CLI 2.3.0, схема `spec-driven`);
- два крупных незавершённых потока изменений в кодовой базе (`berry-v2-architecture` в основном рабочем дереве и `premium-dither-frontend` в отдельном `git worktree`);
- существующий скрипт верификации документации `backend/scripts/check_docs.py` и локальный Docker-стек с Postgres на порту `5433`.

Ключевое ограничение дизайна: внедрение ИИ-контура не должно менять продуктовый runtime-код в `backend/app/` и `frontend/src/`, чтобы не создать конфликтов слияния с параллельно идущей реализацией `berry-v2-architecture` и `premium-dither-frontend`.

## Goals / Non-Goals

**Goals:**
- Снизить обязательный стартовый расход контекста на чтение памяти и правил с ~30 000+ токенов до `<= 3 500` токенов при повышении точности навигации агента.
- Полностью устранить Git-конфликты в `memory-bank/` и коллизии баз данных при параллельной работе нескольких агентов в разных `git worktree`.
- Перевести критические инварианты безопасности и архитектуры из «текстовых пожеланий» в детерминированные хуки (`PreToolUse`, `SessionStart`) и быстрые статические проверки (`make check-ai` `< 3` секунд без БД).
- Обеспечить переносимость репозитория между машинами команды и рабочими деревьями (отсутствие локальных путей и мутаций `$HOME` из хуков).

**Non-Goals:**
- Внедрение внешних векторных БД, облачных RAG-сервисов или внешних графовых демонов памяти (Mem0, Zep, Qdrant): вся память остаётся git-версионируемым Markdown в репозитории без внешних зависимостей.
- Изменение runtime-логики самого продукта `berry` (`backend/app/*`, `frontend/src/*`) — продуктовая оркестрация агентов внутри приложения регулируется изменением `berry-v2-architecture`.
- Автоматический мердж PR агентами в `trunk`: финальное слияние в защищённую ветку остаётся исключительно за человеком.

## Decisions

### D1. Четырёхуровневая архитектура контекста и единое владение источником истины (SSoT)

**Решение:** Разделить контекст репозитория на 4 строго разграниченных уровня без дублирования фактов:
1. **Tier 0 — Always-On Steering (`AGENTS.md` иерархия):** только навигация, команды и жёсткие инварианты слоя.
2. **Tier 1 — Hot Operational RAM (`memory-bank/`):** только текущее состояние `trunk`, шардированные заметки активных потоков `streams/<slug>.md`, компактные обзорные карточки (`projectbrief.md`, `systemPatterns.md`, `techContext.md`) и реестр уроков `lessons.md`.
3. **Tier 2 — Behavioral & Architectural SSoT (`openspec/`, `docs/adr/`, `docs/`):** нормативное поведение (`openspec/specs/`), активные планы (`openspec/changes/`), долгоживущие архитектурные обоснования (`docs/adr/NNNN-*.md`) и справочники подсистем (`docs/*.md`).
4. **Tier 3 — Procedural Runbooks (`.agents/skills/*/SKILL.md` + `references/`):** пошаговые плейбуки, загружаемые только при совпадении задачи с доменом скила.

Файл `memory-bank/progress.md` (47.7 КБ) упраздняется, а историческая хроника фаз 1–8 из `progress.md` и `activeContext.md` однократно переносится в холодный архив `docs/history/PHASES_1_8_LOG.md`.

**Альтернативы:**
- *Оставить классический 6-файловый Cline Memory Bank и просто «подсократить текст»:* отвергнуто, так как без смены модели владения `activeContext.md` и `progress.md` снова раздуются через 2–3 фазы и продолжат дублировать `openspec list --json`.
- *Хранить память во внешнем MCP-сервере / SQLite вне Git:* отвергнуто, так как память перестаёт проходить код-ревью вместе с PR и теряет атомарную синхронность с ветками кода.

### D2. Шардирование оперативной памяти по потокам (`memory-bank/streams/<slug>.md`)

**Решение:** Запретить запись промежуточных заметок feature-веток в общий `memory-bank/activeContext.md`. Каждый параллельный поток (ветка или OpenSpec change) пишет свой WIP-чекпоинт, локальные расхождения и статус проверок в отдельный файл `memory-bank/streams/<slug>.md` (по шаблону `memory-bank/streams/_TEMPLATE.md`). В `activeContext.md` хранится только пульс `trunk`, таблица активных потоков и межпотоковые блокеры. При архивации change файл `streams/<slug>.md` удаляется в том же коммите архивации.

**Альтернативы:**
- *Один `activeContext.md` с разделами по веткам:* отвергнуто — параллельные изменения соседних секций одного файла стабильно дают конфликты слияния в Git.

### D3. Жёсткие бюджеты контекста, проверяемые в CI

**Решение:** Зафиксировать максимальные лимиты файлов и проверять их в `scripts/ai/check_harness.py`:
- корневой `AGENTS.md`: `<= 150` строк / `<= 10 240` байт;
- вложенные `backend/AGENTS.md`, `frontend/AGENTS.md`, `openspec/AGENTS.md`: `<= 90` строк / `<= 6 144` байт каждый;
- `memory-bank/activeContext.md`: `<= 120` строк / `<= 8 192` байт;
- `memory-bank/lessons.md`: `<= 220` строк / `<= 15 360` байт;
- `memory-bank/projectbrief.md`, `systemPatterns.md`, `techContext.md`: `<= 90` строк / `<= 5 120` байт каждый;
- каждый `memory-bank/streams/<slug>.md`: `<= 160` строк / `<= 10 240` байт.

Это гарантированно удерживает совокупный объём правил значительно ниже лимитов Antigravity (`24 КБ` на файл, `20 000` токенов на все `always_on` правила).

**Альтернативы:**
- *Мягкие рекомендации по размеру в документации без падения CI:* отвергнуто — агенты склонны добавлять строки в конец файла и никогда не сжимают его без механического гейта.

### D4. Реестр `docs/adr/` и жизненный цикл инженерных уроков (`lessons.md`)

**Решение:** Ввести легковесный формат ADR (`docs/adr/NNNN-<slug>.md`, шаблон `0000-template.md`) и перенести в стартовые ADR фундаментальные сквозные решения `berry` (единый источник истины и транзакционный event log, изоляция песочницы через контейнерный агент и `git bundle`, policy-слой RBAC, двухпанельный surface-протокол и единый SSE). Для операционных граблей ввести `memory-bank/lessons.md` с форматом карточки `### [tag] Краткий заголовок` → `Симптом` / `Причина` / `Правило`. Как только правило покрывается проверкой в `check_arch.py` или постоянным тестом, текстовая запись удаляется при уборке `office-doc-gardener`.

**Альтернативы:**
- *Ссылаться на `openspec/changes/archive/*/design.md` как на ADR:* отвергнуто — архив изменений организован хронологически по фазам, решения более поздних фаз отменяют ранние (как `berry-v2-architecture` отменяет решения фаз 3–8), и поиск действующего инварианта требует чтения десятков тысяч строк архива.

### D5. Каскадные `AGENTS.md` вместо единого монолита или проприетарных форматов

**Решение:** Использовать стандарт `AGENTS.md` на четырёх точках дерева (корень, `backend/`, `frontend/`, `openspec/`). Формат `AGENTS.md` нативно поддерживается и иерархически подгружается Antigravity, MiniMax Code, Codex и большинством современных CLI/IDE-агентов без дублирования в `.cursorrules` или `CLAUDE.md`.

**Альтернативы:**
- *Хранить правила в `.agents/rules/*.md` со специфичным frontmatter одного харнеса:* отвергнуто, так как стандартный каскадный `AGENTS.md` одинаково читается всеми инструментами команды и самими агентами продукта `berry` (см. автоинъекцию `AGENTS.md` в `berry-v2-architecture`).

### D6. Семиролевая топология субагентов с разделением записи и ревью

**Решение:** Сохранить префикс `office-*` для обратной совместимости с существующими привычками и скриптами, расширив штат в `.agents/agents/` с 3 до 7 ролей и жёстко ограничив набор инструментов (`tools`) во frontmatter:
- `office-architect`: исследование + запись только планировочных артефактов (`openspec/`, `docs/adr/`);
- `office-backend`: полный набор разработки для `backend/`;
- `office-frontend`: полный набор разработки для `frontend/`;
- `office-qa`: разработка и запуск тестов (`backend/tests/`, `backend/evals/`, `frontend/e2e/`, `frontend/src/**/*.test.*`);
- `office-security`: **строго read-only** (`read_file`, `run_command`, `manage_task`, `search_web` без `write_file`/`edit_file`) — адверсариальный аудит RBAC, секретов, SSRF, контейнеров и миграций;
- `office-reviewer`: **строго read-only** — независимая приёмка против `spec.md`, `design.md` и `make check-ai` с вердиктом `PASS` / `FAIL` / `PARTIAL`;
- `office-doc-gardener`: актуализация `docs/`, `AGENTS.md` и компактизация `memory-bank/` под контролем `make check-ai`.

Во всех файлах `.agents/agents/*.md` удаляются абсолютные пути `/Users/formula/berry` и исправляется ветка `main` → `trunk`. В `scripts/sync_harnesses.py` список read-only агентов расширяется на `office-reviewer` и `office-security`.

**Альтернативы:**
- *Переименовать все роли в `berry-*`, удалив `office-*`:* отвергнуто во избежание поломки активных сессий и пользовательских промптов; сохранение неймспейса `office-*` обеспечивает бесшовный переход.

### D7. Десять модульных скилов с выносом справочников в `references/`

**Решение:** Держать каждый `.agents/skills/office-*/SKILL.md` в пределах `<= 100` строк (триггер в `description`, входы, пошаговая процедура с обоснованием, контракт выхода, обработка ошибок), вынося таблицы и чеклисты в `references/*.md`. К 5 обновлённым скилам (`office-architecture`, `office-backend`, `office-event-log`, `office-frontend`, `office-identity-access`) добавляются 5 новых:
- `office-sandbox-tools` (контейнерный агент песочницы, `git bundle`, egress-прокси, изоляция stdio MCP, политика доверия тулзов);
- `office-agent-workflow` (единый DAG `WorkflowPlan`/`ExecutionRun`/`NodeExecution`, durable `waiting_human` через `refs/berry/wip/<turn_id>`, инварианты транскрипта LLM и `handoff`);
- `office-db-migrations` (expand/contract, запрет долгих транзакций с внешним I/O, `upgrade`/`downgrade`/`alembic check`, партиции `events`);
- `office-verification` (DB-free unit-тесты, изолированная БД интеграции и `evals`, `fake_provider`, Vitest + MSW, Playwright e2e);
- `office-memory-hygiene` (правила ведения `streams/<slug>.md`, `lessons.md`, `docs/adr/` и архивации).

**Альтернативы:**
- *Вшить все 10 плейбуков внутрь `backend/AGENTS.md` и `frontend/AGENTS.md`:* отвергнуто — это раздует `always_on` контекст на тысячи токенов на каждом ходе, даже когда агент правит одну опечатку.

### D8. Детерминированные хуки (`SessionStart`, `PreToolUse`, `PostToolUse`) на стандартной библиотеке Python

**Решение:** Реализовать хуки на чистом Python 3 (stdlib, время старта `< 40 мс`, без зависимости от `uv` virtualenv, чтобы работать из любого CWD):
1. `scripts/ai/session_brief.py`: читает `stdin` JSON хука, определяет текущую ветку, worktree, список `memory-bank/streams/*.md`, краткий список `openspec/changes/*` и предупреждения бюджетов. Для Antigravity (`--agy`) выводит строго валидный `protojson` `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}` (`<= 350` токенов); для MiniMax (`--minimax`) работает совместимо и безопасно (fail-open `{}` / тихий выход).
2. `scripts/ai/guard_command.py`: анализирует `PreToolUse` вызовы:
   - для `run_command` / `bash`: регулярными выражениями и токенизацией шелла блокирует (`{"decision": "deny", "reason": "..."}`) прямой `git push` в `trunk`/`main`, `git push --force` в защищённые ветки, чтение `.env` (`cat .env`, `grep ... .env` вне `.env.example`), `DROP DATABASE berry` (кроме `berry_wt_*` и `berry_eval*`); переводит в `{"decision": "ask", "reason": "..."}` команды `git reset --hard` и `git clean -fd`;
   - для `read_file` / `write_file` / `edit_file`: блокирует прямое чтение секретного `.env` (разрешая `.env.example`).
3. `scripts/sync_harnesses.py`: флаги `--hook-agy` и `--hook-minimax` автоматически форсируют `project_only=True`, полностью исключая запись в `~/.gemini/config/skills` и `~/.minimax/skills` из проектных хуков. В `PostToolUse` быстрый выход выполняется без перезаписи файлов, если `mtime` и содержимое `.agents/` не менялись.

**Альтернативы:**
- *Shell-скрипты на `bash` + `jq`:* отвергнуто — `jq` не гарантирован на всех машинах (включая Windows/чистые окружения), а экранирование JSON для строгого `protojson` парсера Antigravity в `bash` хрупко.

### D9. Двухконтурный статический контроль: `check_harness.py` и `check_arch.py`

**Решение:** Добавить два быстрых автономных линтера на стандартной библиотеке Python и объединить их с `backend/scripts/check_docs.py` в цель `make check-ai`:
1. `scripts/ai/check_harness.py`:
   - проверяет лимиты строк и байтов всех файлов памяти и `AGENTS.md`;
   - извлекает markdown-ссылки и backtick-пути вида `` `backend/...` ``, `` `frontend/...` ``, `` `docs/...` ``, `` `openspec/specs/...` ``, `` `scripts/...` `` из `AGENTS.md`, `.agents/**` и `memory-bank/*.md` и проверяет их существование;
   - сканирует инструкции на запрещённые паттерны (`/Users/`, `/home/`, ветка `origin/main` или `off main`);
   - валидирует YAML frontmatter скилов и агентов, синтаксис `.agents/hooks.json` и `.minimax/hooks.json` и вызывает `sync_harnesses.py --project-only --check`.
2. `scripts/ai/check_arch.py`:
   - **Backend AST-правила (`backend/app/**/*.py`):**
     - `ARCH-BE-001` (границы слоёв): `app.core` не импортирует другие пакеты `app.*`; `app.events` импортирует только `app.core`; доменные пакеты (`identity`, `agent`, `tools`, `office`, `workflow`, `coo`, `worker`, `observability`) не импортируют `app.api.routes`;
     - `ARCH-BE-002` (обход policy-слоя): запрет прямых сравнений `.role ==` / `.role in` внутри `backend/app/api/routes/*.py`;
     - `ARCH-BE-003` (гигиена рантайма): запрет `datetime.utcnow` и отладочного `print(` в `backend/app/` (кроме `app/cli/`).
   - **Frontend правила (`frontend/src/**/*.{ts,tsx}`):**
     - `ARCH-FE-001` (изоляция поверхностей): файл внутри `frontend/src/surfaces/<surfaceA>/` не может импортировать модули из `frontend/src/surfaces/<surfaceB>/`;
     - `ARCH-FE-002` (безопасность клиентского хранилища): запрет записи/чтения токенов, ключей и сессий через `localStorage` / `sessionStorage` (разрешены только UI-настройки темы и ширины панелей по явному белому списку ключей `berry:ui:*` / существующих ключей темизации).
   - Поддержка явного механизма baseline/allowlist с обязательным комментарием причины на случай легаси-исключений в переходный период `v2`, чтобы линтер можно было включить в блокирующий режим сразу.

**Альтернативы:**
- *Подключать внешние тяжёлые инструменты (`import-linter`, `dependency-cruiser`, `semgrep`):* отвергнуто на данном этапе, так как единый скрипт на Python `ast` + regex исполняется за `< 0.5` секунды без установки дополнительных пакетов в CI и выдаёт сообщения об ошибках на языке архитектуры `berry`.

### D10. Автоматизация изолированных параллельных потоков (`scripts/ai/worktree.py`)

**Решение:** Реализовать CLI `scripts/ai/worktree.py` с подкомандами `new <slug>`, `list`, `rm <slug>`:
- `new <slug>` (санитизация slug в `snake_case` для БД и `kebab-case` для ветки):
  1. Создаёт рабочий каталог `.worktrees/<kebab-slug>` (каталог `.worktrees/` добавляется в `.gitignore`) и ветку `feat/<kebab-slug>` от `trunk` (либо подключает существующую ветку при `--branch`).
  2. Копирует корневой `.env` в `.worktrees/<kebab-slug>/.env`, подменяя `BERRY_DATABASE_URL` на базу `berry_wt_<snake_slug>` и добавляя `EVAL_DATABASE_URL` на `berry_eval_wt_<snake_slug>` (при указании `--port-offset N` также сдвигает порты API/frontend).
  3. Если запущен контейнер `postgres` из `deploy/compose.yaml`, идемпотентно создаёт обе базы данных через `docker compose exec -T postgres psql` и запускает `uv run alembic upgrade head` для них (флаг `--no-db` позволяет пропустить шаг для чисто фронтендных/документационных задач).
  4. Создаёт файл потока `memory-bank/streams/<kebab-slug>.md` из шаблона, если его ещё нет.
- `rm <slug>`: проверяет отсутствие незакоммиченных правок (без `--force`), удаляет `git worktree`, выполняет `git worktree prune` и дропает временные БД `berry_wt_<snake_slug>` и `berry_eval_wt_<snake_slug>`.

**Альтернативы:**
- *Отдельный Docker-контейнер Postgres на каждый worktree:* отвергнуто как режим по умолчанию — 4 параллельных контейнера Postgres + кэши образов лишне расходуют RAM на машине разработчика, тогда как изолированные базы внутри одного локального Postgres дают полную изоляцию схемы, миграций и `TRUNCATE` за 1–2 секунды.

## Risks / Trade-offs

- **[Ложные срабатывания `check_arch.py` на переходном коде `v1 → v2`]** → До внедрения всех задач `berry-v2-architecture` в существующем коде могут встречаться легаси-места (например, ключ темы в `localStorage` или один переходный импорт). Смягчение: `check_arch.py` прогоняется по реальному дереву при реализации; легаси-исключения либо чинятся точечно (если безопасны), либо фиксируются в явном списке `KNOWN_EXCEPTIONS` с привязкой к задаче `berry-v2-architecture`, блокируя любые *новые* нарушения на 100%.
- **[Увеличение задержки тулзов из-за синхронных хуков]** → В Antigravity хуки выполняются синхронно в цикле агента. Смягчение: `guard_command.py` и `session_brief.py` пишутся только на stdlib Python без сетевых вызовов и без `uv run`, с жёстким таймаутом `3–5` секунд и фактическим временем работы `< 50` мс; `PreInvocation` (срабатывающий перед каждым вызовом модели внутри хода) намеренно **не** используется.
- **[Потеря контекста при сжатии 100 КБ старого `memory-bank`]** → Агенту может понадобиться деталь исторического расхождения из фаз 1–8. Смягчение: полный оригинал без потерь сохраняется в `docs/history/PHASES_1_8_LOG.md`, все действующие грабли экстрагируются в `memory-bank/lessons.md`, а два текущих активных потока получают готовые карточки `memory-bank/streams/berry-v2-architecture.md` и `memory-bank/streams/premium-dither-frontend.md`.

## Migration Plan

1. **Безопасная подготовка скриптов и тестов (`scripts/ai/`):** создание скриптов хуков, линтеров и менеджера worktree, обновление `scripts/sync_harnesses.py` (`--project-only` в хуках), покрытие их быстрыми unit-тестами.
2. **Миграция памяти без потери данных:** сохранение полной исторической хроники из текущих `activeContext.md` и `progress.md` в `docs/history/PHASES_1_8_LOG.md`, создание `docs/adr/` с базовыми ADR проекта, извлечение боевых граблей из раздела «Расхождения с артефактами» в `memory-bank/lessons.md`, создание `memory-bank/streams/{berry-v2-architecture,premium-dither-frontend}.md`, перезапись компактного `memory-bank/activeContext.md` (`<= 8` КБ) и удаление `memory-bank/progress.md` (с обновлением списка файлов в `backend/scripts/check_docs.py`).
3. **Развёртывание иерархии `AGENTS.md`, 7 субагентов и 10 скилов:** обновление корневого `AGENTS.md`, добавление `backend/AGENTS.md`, `frontend/AGENTS.md`, `openspec/AGENTS.md`, обновление `.agents/agents/*.md`, `.agents/skills/office-*` и хуков `.agents/hooks.json` / `.minimax/hooks.json`.
4. **Включение гейта `make check-ai` и CI:** добавление целей в `Makefile` и быстрого шага проверки ИИ-контура в `.github/workflows/ci.yml`.
5. **Стратегия отката:** поскольку продуктовый код и схема БД приложения не затрагиваются, откат сводится к `git revert` коммитов change и возврату `activeContext.md` / `progress.md` из истории Git.
