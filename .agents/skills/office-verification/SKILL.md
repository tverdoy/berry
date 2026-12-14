---
name: office-verification
description: >-
  Плейбук трёхуровневой верификации в berry: быстрые DB-free Rust unit-тесты, изолированные Postgres
  integration и `berry fake-provider` contract/eval тесты, Vitest + MSW и Playwright e2e. Используй при
  написании любых тестов, отладке падений CI и проверке задач перед коммитом.
---

# Office Verification

## Inputs to collect
- Какой сценарий `WHEN` / `THEN` из спеки или какой баг проверяется.
- Какой минимальный уровень пирамиды достаточен для детерминированной проверки без лишнего I/O.

## Procedure
1. Прочитай `memory-bank/techContext.md` (матрицу баз данных) и `memory-bank/lessons.md` (`[playwright]`, `[sandbox]`, `[sse]`).
2. Выбирай **минимально достаточный уровень пирамиды**:
   - **Уровень 1 — Unit (`backend/crates/`, `frontend/src/**/*.test.*`):** чистая доменная логика, парсеры, валидаторы (`make test-unit`: `cargo test --workspace --lib` + `backend/crates/berry-sandbox-agent/tests/cli_integration.rs`) и UI-компоненты (Vitest + MSW) **без подключения к PostgreSQL, Docker и реальной сети**.
   - **Уровень 2 — Integration & Contracts (`backend/crates/berry-api/tests/postgres_integration.rs`, `backend/crates/berry-bin/src/eval.rs`):** реальные миграции `berry migrate`, транзакции, RBAC-матрица маршрутов, нативный `berry fake-provider` (`backend/crates/berry-fake-servers/`) и Docker-песочница.
   - **Уровень 3 — E2E (`frontend/e2e/`):** критические пользовательские пути на полном стеке `compose` с `fake-provider`.
3. Соблюдай строгую **изоляцию баз данных**:
   - `make test-integration` (`BERRY_RUN_INTEGRATION=1 cargo test -p berry-api --test postgres_integration -- --test-threads=1`) работает против выделенной `BERRY_DATABASE_URL` / `berry_wt_<slug>`;
   - `make eval` запускает `berry eval --provider fake` строго на отдельной базе `berry_eval` (`berry_eval_wt_<slug>` в worktree);
   - при параллельной работе в другом рабочем дереве используй `make worktree-new TASK=<slug>` (`berry_wt_<slug>`), никогда не запускай `e2e-reset` (`TRUNCATE`) на основной базе `berry`, если рядом работает чужая сессия.
4. При починке бага сначала напиши минимальный тест, который **падает до фикса** и зеленеет после него.
5. В Playwright e2e запрещены фиксированные `page.waitForTimeout(...)`: жди наблюдаемых DOM-состояний, сетевых ответов или серверных переходов; помни, что проект `auth` (bootstrap пустой установки) всегда идёт первым.
6. Для тестов, зависящих от Postgres/Docker или POSIX-примитивов, используй явные env-флаги (`BERRY_RUN_INTEGRATION=1`) или `#[cfg(unix)]`, не ломая быстрый DB-free прогон `make test-unit`.
7. В конце всегда прогоняй быстрый гейт репозитория: `make check-ai` и линтеры изменённого слоя (`make lint`).

## Output contract
- Все новые и затронутые тесты проходят стабильно (повторный запуск не даёт флаков).
- Новые ссылки на тестовые файлы в `docs/SECURITY.md` и `docs/RELEASE.md` валидны (`scripts/ai/check_docs.py` зелёный).
- Быстрый гейт `make check-ai` завершается с кодом `0`.

## Failure handling
- Тест флакает по таймингу воркера/SSE: замени ожидание фиксированного статуса `queued` или `sleep` на детерминированное ожидание целевого события/условия с разумным таймаутом.
