# Команды разработки berry. Подробности — в docs/DEVELOPMENT.md.

BACKEND := backend
FRONTEND := frontend
# Compose читает .env из каталога compose-файла, а переменные проекта лежат в корне:
# подключаем корневой .env явно, если он есть.
COMPOSE_ENV := $(if $(wildcard $(CURDIR)/.env),--env-file $(CURDIR)/.env)
COMPOSE := docker compose -f deploy/compose.yaml $(COMPOSE_ENV)

.DEFAULT_GOAL := help
.PHONY: help install lint format typecheck test test-unit test-integration eval build up down logs ps migrate migrate-down e2e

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

eval: ## Eval-набор рантайма агента на фиктивном провайдере (нужен Postgres и BERRY_MASTER_KEY)
	cd $(BACKEND) && uv run python -m evals.runner --provider fake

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
	$(COMPOSE) exec -T postgres psql -U berry -d berry -c "TRUNCATE events, projection_checkpoints, projection_snapshots, workspace_activity, jobs, users, workspaces, memberships, projects, project_members, sessions, invites, personal_access_tokens, login_attempts, model_assignment_targets, model_assignments, provider_models, model_providers, agent_usage, agent_stream_events, agent_messages, agent_turns, agent_sessions, agent_tool_calls, approvals, project_tool_policies, sandbox_runs, project_repositories, pull_requests, mcp_servers, tasks, task_steps, task_comments, questions, artifacts, notifications, workflow_plans, workflow_versions, workflow_runs, node_attempts, coo_metric_buckets, coo_analyses, coo_findings, improvements RESTART IDENTITY CASCADE"
