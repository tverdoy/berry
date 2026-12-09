# Proposal

## Why

Репозиторий `berry` вырос до коммерческого масштаба (~67 000+ LOC, 11 слоёв backend, 10 поверхностей frontend, агент песочницы, 21+ спецификация OpenSpec и параллельные потоки разработки в разных git worktree), но ИИ-контур репозитория остался на уровне стартового прототипа Phase 1. Монолитный `memory-bank/` раздулся свыше 110 КБ (~32 000+ токенов) и вызывает постоянные git-конфликты между параллельными ветками, корневой `AGENTS.md` устарел и подаёт в промпт ложные сведения о структуре проекта, субагенты содержат жёстко зашитые локальные пути и несуществующую ветку `main`, проектный хук модифицирует `$HOME` разработчика, а отсутствие механических AST-линтеров, `PreToolUse`-гардов и изоляции БД для параллельных worktree приводит к архитектурному дрейфу и блокировкам тестов.

## What Changes

- **BREAKING (структура рабочей памяти)** **Переход на 4-уровневую архитектуру контекста и шардированный `memory-bank/` v2**: монолитные append-only хроники фаз 1–8 выносятся в холодный архив `docs/history/PHASES_1_8_LOG.md`, дублирующий `progress.md` упраздняется в пользу машиночитаемого статуса OpenSpec, `memory-bank/activeContext.md` ограничивается жёстким бюджетом (`<= 120` строк / `<= 8` КБ), вводятся бесконфликтные файлы параллельных потоков `memory-bank/streams/<slug>.md`, курируемый реестр инженерных уроков `memory-bank/lessons.md` и каталог архитектурных решений `docs/adr/NNNN-*.md`.
- **Каскадная иерархия правил `AGENTS.md`**: актуализация корневого `AGENTS.md` как компактного диспетчерского пульта (`<= 150` строк) и добавление доменно-скоупированных `backend/AGENTS.md`, `frontend/AGENTS.md` и `openspec/AGENTS.md`, подгружаемых только при работе в соответствующих поддеревьях.
- **Полный коммерческий штат проектных субагентов (`.agents/agents/`)**: устранение захардкоженных локальных путей (`/Users/...`), битых ссылок на удалённые файлы и упоминаний `main` вместо `trunk` в `office-backend`, `office-frontend` и `office-reviewer`; добавление 4 специализированных ролей — `office-architect` (проектирование OpenSpec и ADR), `office-security` (адверсариальный аудит RBAC, секретов, SSRF и песочницы), `office-qa` (3-уровневая пирамида тестов, `fake_provider`, Vitest и Playwright e2e) и `office-doc-gardener` (устранение дрейфа доков и компактизация памяти).
- **Расширение и актуализация каталога скилов (`.agents/skills/`) с Progressive Disclosure**: обновление 5 существующих скилов (`office-architecture`, `office-backend`, `office-event-log`, `office-frontend`, `office-identity-access`) под архитектуру `v2` и вынос справочных таблиц в `references/`; добавление 5 новых процедурных скилов для зон повышенного риска — `office-sandbox-tools`, `office-agent-workflow`, `office-db-migrations`, `office-verification` и `office-memory-hygiene`.
- **Детерминированные жизненные хуки и безопасная синхронизация харнесов**: перевод проектных хуков `.agents/hooks.json` и `.minimax/hooks.json` на строгий режим `--project-only` (запрет мутации `$HOME`), добавление `SessionStart`-инжектора компактной живой сводки `scripts/ai/session_brief.py` (`<= 350` токенов) и `PreToolUse`-гарда `scripts/ai/guard_command.py`, блокирующего пуш в `trunk`, чтение `.env` в контекст LLM и разрушительные операции над основной БД.
- **Механические сенсоры архитектуры и самого ИИ-харнеса (`make check-ai` + CI)**: добавление валидатора ИИ-контура `scripts/ai/check_harness.py` (контроль бюджетов памяти, ссылок, frontmatter и синхронизации харнесов), быстрого AST-линтера слоёв `scripts/ai/check_arch.py` (границы импортов `backend/app/*`, запрет обхода policy-слоя в роутах, изоляция `frontend/src/surfaces/*`, запрет токенов в `localStorage`), дашборда бюджетов `scripts/ai/memory_status.py` и включение `make check-ai` (вместе с `backend/scripts/check_docs.py`) в обязательный CI-гейт.
- **Автоматизация изолированных параллельных потоков `git worktree` + БД (`scripts/ai/worktree.py`)**: команды `make worktree-new`, `make worktree-list` и `make worktree-rm`, автоматически поднимающие изолированный `.worktrees/<slug>` от `trunk`, собственный `.env`, персональные базы Postgres `berry_wt_<slug>` / `berry_eval_wt_<slug>` с накатанными миграциями и шаблон `memory-bank/streams/<slug>.md`, а при удалении — чисто освобождающие worktree и временные БД.

## Capabilities

### New Capabilities
- `repo-context-memory`: иерархическая система правил `AGENTS.md`, шардированная рабочая память `memory-bank/` v2 (`activeContext.md`, `streams/<slug>.md`, `lessons.md`), реестр `docs/adr/` и контроль контекстных бюджетов.
- `agent-dev-harness`: проектные субагенты, модульные скилы, жизненные хуки (`SessionStart`, `PreToolUse`), безопасная синхронизация харнесов, архитектурный AST-линтер, валидатор ИИ-контура и изоляция параллельных `git worktree` с персональными БД.

### Modified Capabilities
<!-- Существующие продуктовые runtime-спеки berry не меняют своих внешних поведенческих контрактов; изменение создаёт инженерный ИИ-контур репозитория вокруг них. -->

## Impact

- **Правила и память репозитория:** обновление корневого `AGENTS.md`, создание `backend/AGENTS.md`, `frontend/AGENTS.md`, `openspec/AGENTS.md`, реструктуризация `memory-bank/` (`activeContext.md`, `lessons.md`, `streams/`, компактные `projectbrief.md`, `systemPatterns.md`, `techContext.md`), перенос исторической хроники в `docs/history/PHASES_1_8_LOG.md`, создание `docs/adr/` и `docs/AI_HARNESS.md`.
- **Агенты, скилы и хуки:** `.agents/agents/*.md` (7 ролей), `.agents/skills/office-*/SKILL.md` (10 скилов с `references/`), `.agents/hooks.json`, `.minimax/hooks.json`.
- **Инженерные скрипты и CI:** `scripts/sync_harnesses.py`, пакет скриптов `scripts/ai/{guard_command,session_brief,check_harness,check_arch,worktree,memory_status}.py` с unit-тестами, расширение `backend/scripts/check_docs.py`, цели `Makefile` (`check-ai`, `ai-status`, `worktree-new`, `worktree-list`, `worktree-rm`) и быстрый проверочный шаг в `.github/workflows/ci.yml`.
- **Совместимость с активными потоками:** продуктовый код `backend/app/` и `frontend/src/` не модифицируется данным change, что исключает конфликты с параллельными изменениями `berry-v2-architecture` и `premium-dither-frontend`.
