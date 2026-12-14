# Команды разработки berry. Подробности — в docs/DEVELOPMENT.md.

BACKEND := backend
FRONTEND := frontend
# Compose читает .env из каталога compose-файла, а переменные проекта лежат в корне:
# подключаем корневой .env явно, если он есть.
COMPOSE_ENV := $(if $(wildcard $(CURDIR)/.env),--env-file $(CURDIR)/.env)
COMPOSE := docker compose -f deploy/compose.yaml $(COMPOSE_ENV)
# Eval-набор работает в отдельной базе: общая dev-БД занята API и воркером, и прогоны
# конфликтуют с ними по блокировкам. База создаётся и мигрируется целью eval-db.
EVAL_DB := berry_eval
EVAL_DATABASE_URL := postgresql+asyncpg://berry:berry@localhost:5433/$(EVAL_DB)

.DEFAULT_GOAL := help
.PHONY: help install lint format typecheck test test-unit test-integration eval eval-db build up down logs ps migrate migrate-down e2e e2e-reset check-ai ai-status worktree-new worktree-list worktree-rm sync-harnesses sync-harnesses-global

help: ## Показать список команд
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

install: ## Установить зависимости backend и frontend
	cd $(BACKEND) && uv sync
	cd $(FRONTEND) && pnpm install

lint: ## Линтеры, форматтеры и проверка типов
	cd $(BACKEND) && uv run ruff check .
	cd $(BACKEND) && uv run ruff format --check .
	cd $(BACKEND) && uv run mypy app tests
	cd $(FRONTEND) && pnpm lint
	cd $(FRONTEND) && pnpm format
	cd $(FRONTEND) && pnpm typecheck

format: ## Отформатировать код
	cd $(BACKEND) && uv run ruff check --fix .
	cd $(BACKEND) && uv run ruff format .
	cd $(FRONTEND) && pnpm format:write

test: test-unit test-integration ## Запустить все тесты backend

test-unit: ## Unit-тесты
	cd $(BACKEND) && uv run pytest tests/unit

test-integration: ## Integration-тесты (нужен Postgres из make up)
	cd $(BACKEND) && uv run pytest tests/integration

eval: eval-db ## Eval-набор рантайма агента на фиктивном провайдере в отдельной базе berry_eval (нужен Postgres и BERRY_MASTER_KEY)
	cd $(BACKEND) && BERRY_DATABASE_URL=$(EVAL_DATABASE_URL) uv run python -m evals.runner --provider fake

eval-db: ## Создать (если её нет) и мигрировать базу eval-набора
	@if [ -z "$$($(COMPOSE) ps --status running --services postgres 2>/dev/null)" ]; then \
		echo "eval: сервис postgres не запущен, поднимаю его"; \
		$(COMPOSE) up -d --wait postgres; \
	fi
	@if ! $(COMPOSE) exec -T postgres psql -U berry -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$(EVAL_DB)'" | grep -q 1; then \
		$(COMPOSE) exec -T postgres psql -U berry -d postgres -c "CREATE DATABASE $(EVAL_DB)"; \
	fi
	cd $(BACKEND) && BERRY_DATABASE_URL=$(EVAL_DATABASE_URL) uv run alembic upgrade head

build: ## Собрать оба пакета
	cd $(BACKEND) && uv build
	cd $(FRONTEND) && pnpm build

up: ## Поднять локальное окружение (Postgres, миграции, API, воркер)
	$(COMPOSE) up -d --build --wait --wait-timeout 180

down: ## Остановить локальное окружение
	$(COMPOSE) down

logs: ## Логи локального окружения
	$(COMPOSE) logs -f

ps: ## Состояние сервисов
	$(COMPOSE) ps

migrate: ## Применить миграции
	cd $(BACKEND) && uv run alembic upgrade head

migrate-down: ## Откатить последнюю миграцию
	cd $(BACKEND) && uv run alembic downgrade -1

e2e: e2e-reset ## Браузерные e2e-тесты (сначала очищают данные dev-БД)
	cd $(FRONTEND) && pnpm test:e2e

e2e-reset: ## Очистить данные dev-БД: e2e-сценарии начинаются с пустой установки
	$(COMPOSE) exec -T postgres psql -U berry -d berry -c "TRUNCATE events, event_idempotency, projection_checkpoints, projection_snapshots, workspace_activity, periodic_schedules, jobs, ops_backup_runs, users, workspaces, memberships, projects, project_members, sessions, invites, personal_access_tokens, login_attempts, model_assignment_targets, model_assignments, provider_models, model_providers, agent_usage, agent_stream_events, agent_messages, agent_turns, agent_sessions, agent_tool_calls, approvals, project_tool_policies, sandbox_runs, project_repositories, project_environments, pull_requests, mcp_servers, agent_profiles, project_skills, playbook_templates, tasks, task_steps, task_comments, questions, artifacts, artifact_revisions, notifications, workflow_plans, workflow_versions, workflow_runs, node_attempts, execution_runs, node_executions, node_steering_notes, coo_metric_buckets, coo_observations, coo_analyses, coo_findings, improvements RESTART IDENTITY CASCADE"

check-ai: ## Проверить ИИ-харнес, бюджеты памяти, границы слоёв и актуальность документации
	python3 scripts/ai/check_harness.py
	python3 scripts/ai/check_arch.py
	cd $(BACKEND) && uv run python scripts/check_docs.py

ai-status: ## Показать таблицу заполнения контекстных бюджетов AGENTS.md и memory-bank/
	python3 scripts/ai/memory_status.py

worktree-new: ## Создать изолированный git worktree и персональные БД: make worktree-new TASK=<slug>
	@test -n "$(TASK)" || (echo "Укажите задачу: make worktree-new TASK=<slug>"; exit 1)
	python3 scripts/ai/worktree.py new "$(TASK)"

worktree-list: ## Показать активные git worktree и привязанные к ним базы Postgres
	python3 scripts/ai/worktree.py list

worktree-rm: ## Удалить изолированный git worktree и его временные БД: make worktree-rm TASK=<slug>
	@test -n "$(TASK)" || (echo "Укажите задачу: make worktree-rm TASK=<slug>"; exit 1)
	python3 scripts/ai/worktree.py rm "$(TASK)"

sync-harnesses: ## Синхронизировать проектные скилы и агентов (--project-only, без мутации $HOME)
	python3 scripts/sync_harnesses.py --project-only

sync-harnesses-global: ## Синхронизировать проектные и глобальные каталоги скилов в $HOME
	python3 scripts/sync_harnesses.py
