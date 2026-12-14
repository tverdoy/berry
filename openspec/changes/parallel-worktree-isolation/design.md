# Design

## Context

См. мотивацию и список пробелов в `proposal.md`.

На ветке `trunk` уже существует базовый контур параллельных worktree и жизненных хуков (ADR-0005):
- `scripts/ai/worktree.py` создаёт `.worktrees/<slug>`, ветку `feat/<slug>`, `.env` с `berry_wt_<slug>` / `berry_eval_wt_<slug>` и мигрирует БД в корневом Postgres (`localhost:5433`), но оставляет `--port-offset=0`, не изолирует Compose/Vite/Playwright, не бутстрапит зависимости и дублирует `memory-bank/streams/<slug>.md` в корневом дереве.
- `deploy/compose.yaml` и `deploy/compose.base.yaml` фиксируют `name: berry`, `deploy/compose.yaml` и `deploy/compose.dev.yaml` хардкодят host-порты `5433`, `8000`, `8001`, `8002`, `8003`, а в `x-dev-env` `BERRY_DATABASE_URL` подставляет значение хостового `.env` (`localhost:5433`), ломая контейнеры при запуске с `--env-file`.
- `backend/tests/unit/test_scenario_ci.py` парсит опубликованный порт `fake-git-host` из `deploy/compose.dev.yaml` через `str(entry).partition(":")`, что нужно учесть при параметризации `${VAR:-default}:port`.
- `frontend/vite.config.ts` читает только `process.env.BERRY_API_URL` и `process.env.BERRY_E2E_FRONTEND_PORT`, не подгружая `../.env`; `frontend/e2e/global-setup.ts` и `Makefile` хардкодят `-d berry` и `berry_eval`.
- `scripts/ai/guard_command.py` и `scripts/ai/session_brief.py` подключены через `.agents/hooks.json` и `.minimax/hooks.json` и не контролируют параллельную правку корневого дерева.

## Goals / Non-Goals

**Goals:**
- Обеспечить работу 2+ параллельных агентских сессий в отдельных `.worktrees/<slug>` без пересечения по файлам, портам, контейнерам Docker Compose, БД, Vite/Playwright и кэшам сборки.
- Сделать создание worktree одной командой (`make worktree-new TASK=<slug>`) самодостаточным: автоподбор свободных портов, полный `.env`, быстрый бутстрап `.venv`/`node_modules`, чистый `git status` корня.
- Сохранить полную обратную совместимость одиночного запуска в корневом дереве (порты по умолчанию `5433`, `8000`–`8003`, `5173`, `4173`, `9000`, `name: berry`, `make up`, `make eval`, `make e2e`, `e2e_scenario.py` и CI).
- Защитить корневое рабочее дерево от случайного параллельного редактирования на уровне `PreToolUse` + `SessionStart` без замедления хуков (`< 50 мс`).

**Non-Goals:**
- Изменение продуктового runtime `berry` (API, воркер, агентский рантайм, параллельные сессии веб-UI) и production-конфигурации `deploy/compose.prod.yaml`.
- Изменение архитектуры хранения Docker volumes или системных сервисов хоста.
- Симлинк корневых `backend/.venv` или `frontend/node_modules` в worktree (отвергнуто из-за утечки editable-путей и гонок кэша).

## Decisions

### D1. Блочная схема портов и автоподбор свободного `--port-offset`

- **Решение:** при отсутствии явного `--port-offset` (или значении `auto`) `scripts/ai/worktree.py` перебирает сдвиги с шагом `10` (`10, 20, 30, ..., 490`). Шаг `10` гарантирует отсутствие перекрытия смежных портов `8000..8003`, а верхняя граница `490` не залезает в диапазон `8500..8503` раннера `backend/scripts/e2e_scenario.py`.
- **Набор портов для смещения `N`:**
  - `BERRY_POSTGRES_PORT = 5433 + N`
  - `BERRY_API_PORT = 8000 + N`
  - `BERRY_FAKE_PROVIDER_PORT = 8001 + N`
  - `BERRY_FAKE_GIT_HOST_PORT = 8002 + N`
  - `BERRY_FAKE_MCP_PORT = 8003 + N`
  - `BERRY_FRONTEND_PORT = 5173 + N`
  - `BERRY_FRONTEND_PREVIEW_PORT = 4173 + N`
  - `BERRY_WORKER_METRICS_PORT = 9000 + N`
- **Двойная проверка занятости:** смещение `N` считается свободным, только если ни один из 8 портов не зарезервирован в `.env` других зарегистрированных worktree (`git worktree list --porcelain` + whitelist портовых ключей без чтения секретов) **и** каждый из 8 портов успешно проходит пробный `socket.bind(("127.0.0.1", port))` на хосте. Явный `--port-offset 0` отключает сдвиг портов; явный `--port-offset K` (`K > 0`) фиксирует сдвиг `K`.
- **Согласованные производные переменные в `.env` worktree:** `COMPOSE_PROJECT_NAME=berry-wt-<kebab_slug>`, `POSTGRES_DB=berry_wt_<snake_slug>`, `BERRY_API_URL=http://localhost:<api_port>`, `BERRY_E2E_BASE_URL=http://localhost:<frontend_port>`, `BERRY_E2E_FRONTEND_PORT=<frontend_port>`, `BERRY_CORS_ORIGINS=["http://localhost:<frontend_port>"]`, `BERRY_SANDBOX_ROOT=<abs_wt>/.berry-sandbox`, `BERRY_SANDBOX_HOST_ROOT=<abs_wt>/.berry-sandbox`, `BERRY_SANDBOX_EGRESS_NETWORK=berry-wt-<kebab_slug>_berry-egress-net`.
- **Альтернатива:** случайные эфемерные порты (`bind(0)`). Отвергнута: предсказуемый шаг `10` упрощает диагностику, исключает коллизии между выключенными worktree и сохраняет совместимость с ручным `--port-offset`.

### D2. Режимы БД (`--db-mode shared|isolated`), Docker Compose и `Makefile`

- **Решение:**
  - Поддержать флаг `--db-mode shared|isolated` (по умолчанию `shared`):
    - `shared`: сохраняет текущий лёгкий сценарий из `agent-dev-harness` — персональные БД `berry_wt_<slug>` и `berry_eval_wt_<slug>` создаются и мигрируются в уже работающем корневом Postgres (`localhost:5433`), а в `.env` дополнительно фиксируются `COMPOSE_PROJECT_NAME`, `POSTGRES_DB` и смещённые порты, чтобы `make up` никогда не конфликтовал с корнем.
    - `isolated`: дополнительно переписывает порт в `BERRY_DATABASE_URL`, `EVAL_DATABASE_URL`, `BERRY_TEST_DATABASE_URL` на `BERRY_POSTGRES_PORT` (`5433 + N`), при доступном Docker (без `--no-db`) поднимает `postgres` этого worktree (`docker compose ... up -d --wait postgres`) и накатывает миграции, полностью разводя даже СУБД.
  - В `deploy/compose.base.yaml` и `deploy/compose.yaml` заменить `name: berry` на `name: ${COMPOSE_PROJECT_NAME:-berry}`; в `deploy/compose.yaml` и `deploy/compose.dev.yaml`:
    - в `x-dev-env` задать `BERRY_DATABASE_URL: postgresql+asyncpg://${POSTGRES_USER:-berry}:${POSTGRES_PASSWORD:-berry}@postgres:5432/${POSTGRES_DB:-berry}` (контейнеры всегда ходят на внутренний `postgres:5432`, а не на хостовый `localhost:5433` из `.env`) и `BERRY_SANDBOX_EGRESS_NETWORK: ${BERRY_SANDBOX_EGRESS_NETWORK:-berry-egress-net}`;
    - параметризовать host-порты с прежними дефолтами (`${BERRY_POSTGRES_PORT:-5433}:5432`, `${BERRY_API_PORT:-8000}:8000`, `${BERRY_FAKE_PROVIDER_PORT:-8001}:8001`, `${BERRY_FAKE_GIT_HOST_PORT:-8002}:8002`, `${BERRY_FAKE_MCP_PORT:-8003}:8003`).
  - В `backend/tests/unit/test_scenario_ci.py` научить `_published_port()` извлекать дефолтный host-порт из `${VAR:-default}:container_port`.
  - В `Makefile`: извлекать только несекретные ключи (`COMPOSE_PROJECT_NAME`, `POSTGRES_DB`, `BERRY_POSTGRES_PORT`, `BERRY_API_PORT`, `BERRY_FRONTEND_PORT`) из `$(CURDIR)/.env` (с приоритетом переменных shell), передавать `-p $(COMPOSE_PROJECT_NAME)` в `COMPOSE`, использовать `POSTGRES_DB` в `e2e-reset`, а в `eval`/`eval-db` читать `EVAL_DATABASE_URL` через компактный helper-вызов Python (без вывода секретов и URL с паролем в stdout).
  - В `worktree.py rm`: при наличии в `.env` проекта с префиксом `berry-wt-` и доступного Docker выполнять `docker compose -p <project> -f deploy/compose.yaml down -v`, после чего удалять worktree и (в режиме `shared`) удалять временные БД `berry_wt_*` / `berry_eval_wt_*`.
- **Альтернатива:** всегда поднимать отдельный Postgres в каждом worktree. Отвергнута как единственный режим, потому что для быстрых UI/unit/eval-потоков и существующих тестов `shared`-режим экономит память и стартует мгновенно, а `isolated` даёт полную автономность по запросу.

### D3. Чтение worktree `.env` в Vite, Playwright и `global-setup.ts` без утечки секретов

- **Решение:**
  - `frontend/vite.config.ts` переводится на фабрику `defineConfig(() => ...)` и читает строго белый список несекретных ключей через `loadDotenvSafeKeys(repoRoot)` (без `loadEnv(..., 'BERRY_')`, чтобы секреты `.env` не попадали ни в клиентский бандл `import.meta.env`, ни в debug-логи `vite:env`). При этом `envPrefix` Vite остаётся стандартным (`VITE_`).
  - Приоритет разрешения в Vite и Playwright: любой явно заданный параметр shell (`process.env`) целиком перекрывает значения из `.env` (`BERRY_E2E_FRONTEND_PORT`/`BERRY_FRONTEND_PORT`, `BERRY_API_URL`/`BERRY_API_PORT`, `BERRY_E2E_BASE_URL`, `BERRY_E2E_FAKE_GIT_HOST_URL`/`BERRY_FAKE_GIT_HOST_PORT`).
  - Для Playwright (`frontend/playwright.config.ts`, `frontend/e2e/global-setup.ts`, `frontend/e2e/helpers.ts`, `frontend/e2e/office-workflow-run.spec.ts`) добавляются модули `frontend/e2e/worktree-env-pure.ts` и `frontend/e2e/worktree-env.ts`, читающие из `../.env` строго белый список несекретных ключей с валидацией идентификаторов; `playwright.config.ts` прокидывает вычисленные безопасные URL/проектные параметры в `process.env` воркеров Playwright, а `global-setup.ts`, `helpers.ts` и `office-workflow-run.spec.ts` передают `-p <COMPOSE_PROJECT_NAME>`, `--env-file` и `-d <POSTGRES_DB>`.
- **Альтернатива:** задать `envDir: '..'` и `envPrefix: ['VITE_', 'BERRY_']` в Vite. Отвергнута по соображениям безопасности: это привело бы к попаданию `BERRY_MASTER_KEY` и `BERRY_DATABASE_URL` в клиентский бандл.

### D4. Чистота `memory-bank/streams/` в корневом дереве

- **Решение:** `worktree.py new` создаёт `memory-bank/streams/<slug>.md` исключительно внутри `spec.worktree_dir`, не записывая файл в `repo_root`. `worktree.py rm` не удаляет файлы в `repo_root` (флаг `--keep-stream` сохраняется в CLI для обратной совместимости).
- **Обоснование:** исключает загрязнение `git status` параллельной сессии в корневом дереве и соответствует `repo-context-memory` (каждая ветка владеет собственным файлом потока).

### D5. Быстрый бутстрап `backend/.venv` и `frontend/node_modules`

- **Решение:** вместо хрупких симлинков (которые ломают editable-установку Python `.pth` и создают гонки в `node_modules/.vite` / `.vitest-cache`) `worktree.py new` по умолчанию (отключается `--no-bootstrap`) запускает локальный кэш-бутстрап:
  - `backend/`: `uv sync --frozen --offline` (с fallback на `uv sync --frozen`, если локальный кэш неполный);
  - `frontend/`: `pnpm install --frozen-lockfile --offline` (с fallback на `pnpm install --frozen-lockfile --prefer-offline`).
- Оба менеджера используют жёсткие ссылки из локального store (`~/.cache/uv`, `~/.local/share/pnpm/store`), разворачивая изолированные деревья за секунды без дублирования места на диске. При отсутствии `uv`/`pnpm` или ошибке сети выводится предупреждение (если не задан `--strict-bootstrap`), а сам worktree остаётся готовым.

### D6. Защита корневого рабочего дерева (`.git/berry-primary-tree.lock`, `guard_command.py`, `session_brief.py`)

- **Решение:**
  - Файл блокировки корня хранится в `<git-common-dir>/berry-primary-tree.lock` (внутри `.git/`, никогда не попадает в `git status`, виден изо всех worktree). Управляется командами `worktree.py lock [--owner ...] [--reason ...]` / `worktree.py unlock [--force]` и обёртками `make worktree-lock` / `make worktree-unlock`.
  - В `scripts/ai/guard_command.py` добавляется быстрая проверка (`< 5 мс`, без запуска `git`-подпроцессов — через чтение `<git-common-dir>/worktrees/*/gitdir` и файла lock):
    - Активируется на мутирующих файловых тулзах (`write_file`, `edit_file`, `write`, `edit`) и мутирующих shell-командах (`git checkout/switch/add/commit/merge/rebase/cherry-pick/stash/apply/reset/clean/restore`, `make up/down/e2e-reset`), если целевой путь или `cwd` попадает в корневое дерево (вне всех дочерних worktree).
    - Разрешено всегда: чтение (`read_file`/`view_file`), операции внутри `.worktrees/<slug>` и любых linked worktree, команды `scripts/ai/worktree.py` / `make worktree-*`, переменная `BERRY_ALLOW_PRIMARY_TREE_EDIT=1`, а также совпадение `BERRY_PRIMARY_LOCK_OWNER` с `lock.owner`.
    - При активном lock чужого владельца → `deny`.
    - Без lock, но при наличии >= 1 живого дочернего worktree → `ask` (в Antigravity) / предупреждение в `stderr` (в MiniMax), либо `deny` при `BERRY_PRIMARY_TREE_GUARD=strict`, либо `allow` при `BERRY_PRIMARY_TREE_GUARD=off`.
    - При отсутствии lock и дочерних worktree → `allow`.
  - В `scripts/ai/session_brief.py` добавляется компактная строка: в worktree — `Ports: api=... ui=... pg=... compose=...` (только несекретные поля из `.env`), в корне при lock или наличии worktree — предупреждение, укладываясь в лимит `<= 350` токенов (`MAX_BRIEF_CHARS = 950`).

## Risks / Trade-offs

- **[Риск] Совместимость с текущей веткой в корне (`frontend`-сервис в `deploy/compose.yaml`)** → `deploy/compose.yaml` на `trunk` не содержит сервиса `frontend`; параметризуем существующие сервисы, не конфликтуя по именам переменных (`BERRY_FRONTEND_PORT` остаётся за Vite dev на хосте, а `BERRY_FRONTEND_PREVIEW_PORT` — за Vite preview). При будущем слиянии с веткой, добавляющей контейнер `frontend`, достаточно разделить порт nginx-контейнера или использовать дефолт.
- **[Риск] Ложные срабатывания `guard_command.py` при наличии забытых worktree (например, внешних linked worktree)** → при отсутствии явного lock используется мягкий режим `ask` (не `deny`), плюс доступны `BERRY_ALLOW_PRIMARY_TREE_EDIT=1`, `BERRY_PRIMARY_TREE_GUARD=off` и `make worktree-rm` для уборки старых worktree.
- **[Риск] Длительность бутстрапа при холодном кэше `uv`/`pnpm`** → в интерактивном сценарии `worktree.py new` печатает прогресс и поддерживает `--no-bootstrap` для мгновенного создания дерева и unit-тестов.
- **[Риск] `check_docs.py` требует документирования новых `BERRY_*` из `Settings`** → новые переменные портов/Compose относятся к локальной инфраструктуре (Compose/Vite/worktree) и не добавляются в `backend/app/core/config.py`, при этом все они документируются в `deploy/.env.example`, `docs/DEVELOPMENT.md`, `docs/AI_HARNESS.md` и `frontend/e2e/README.md`.

## Migration Plan

Изменения обратно совместимы и не требуют миграций БД или перезапуска production:
1. Реализация и проверка ведутся в изолированном worktree `.worktrees/parallel-worktree-isolation` на ветке `feat/parallel-worktree-isolation` от `trunk`.
2. После слияния в `trunk` существующие одиночные установки продолжают работать на портах по умолчанию (`5433`, `8000`–`8003`, `5173`, `4173`, `9000`, `name: berry`), а все новые worktree автоматически получают полную изоляцию.
3. Откат сводится к стандартному revert PR без затрагивания схем БД или данных.
