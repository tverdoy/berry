# Команды разработки berry (Rust backend + React frontend). Подробности — в docs/DEVELOPMENT.md.

BACKEND := backend
FRONTEND := frontend
CARGO := PATH="$(HOME)/.cargo/bin:$(PATH)" cargo
RUSTUP := PATH="$(HOME)/.cargo/bin:$(PATH)" rustup
WORKTREE_CLI := python3 scripts/ai/worktree.py --repo-root '$(CURDIR)'
COMPOSE_PROJECT := $(shell $(WORKTREE_CLI) env-get COMPOSE_PROJECT_NAME --default "")
PG_USER := $(or $(shell $(WORKTREE_CLI) env-get POSTGRES_USER --default berry),berry)
PG_DB := $(or $(shell $(WORKTREE_CLI) env-get POSTGRES_DB --default berry),berry)
COMPOSE_ENV := $(if $(wildcard $(CURDIR)/.env),--env-file '$(CURDIR)/.env')
COMPOSE_PROJECT_FLAG := $(if $(COMPOSE_PROJECT),-p '$(COMPOSE_PROJECT)')
COMPOSE := docker compose -f deploy/compose.yaml $(COMPOSE_PROJECT_FLAG) $(COMPOSE_ENV)

sq = '$(subst ','\'',$(1))'
WORKTREE_NEW_FLAGS := \
	$(if $(BASE),--base $(call sq,$(BASE))) \
	$(if $(BRANCH),--branch $(call sq,$(BRANCH))) \
	$(if $(PORT_OFFSET),--port-offset $(call sq,$(PORT_OFFSET))) \
	$(if $(DB_MODE),--db-mode $(call sq,$(DB_MODE))) \
	$(if $(NO_DB),--no-db) \
	$(if $(NO_BOOTSTRAP),--no-bootstrap)
WORKTREE_LOCK_FLAGS := $(if $(OWNER),--owner $(call sq,$(OWNER))) $(if $(REASON),--reason $(call sq,$(REASON))) $(if $(FORCE),--force)
WORKTREE_UNLOCK_FLAGS := $(if $(OWNER),--owner $(call sq,$(OWNER))) $(if $(FORCE),--force)

.DEFAULT_GOAL := help
.PHONY: help install lint format typecheck test test-unit test-integration eval eval-db build up down logs ps migrate e2e e2e-reset check-ai ai-status worktree-new worktree-list worktree-rm worktree-lock worktree-unlock sync-harnesses sync-harnesses-global

help: ## Показать список команд
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

install: ## Установить зависимости backend (Rust) и frontend (pnpm)
	cd $(BACKEND) && $(CARGO) fetch
	cd $(FRONTEND) && pnpm install

lint: ## Линтеры, форматтеры и проверка типов (Rust + Frontend)
	cd $(BACKEND) && $(CARGO) fmt --all -- --check
	cd $(BACKEND) && $(CARGO) clippy --workspace --all-targets -- -D warnings
	cd $(FRONTEND) && pnpm lint
	cd $(FRONTEND) && pnpm format
	cd $(FRONTEND) && pnpm typecheck

format: ## Отформатировать код (Rust + Frontend)
	cd $(BACKEND) && $(CARGO) fmt --all
	cd $(FRONTEND) && pnpm format:write

test: test-unit test-integration ## Запустить все тесты backend

test-unit: ## Быстрые Rust unit-тесты без БД
	cd $(BACKEND) && $(CARGO) test --workspace --lib
	cd $(BACKEND) && $(CARGO) test -p berry-sandbox-agent --test cli_integration

test-integration: ## Integration-тесты против PostgreSQL (требует BERRY_DATABASE_URL / make up)
	cd $(BACKEND) && BERRY_RUN_INTEGRATION=1 $(CARGO) test -p berry-api --test postgres_integration -- --test-threads=1

eval: eval-db ## Нативный Rust eval-набор рантайма агента на встроенном fake-provider
	$(WORKTREE_CLI) run-eval --provider fake

eval-db: ## Создать (если её нет) и мигрировать базу eval-набора текущего дерева/worktree
	$(WORKTREE_CLI) ensure-eval-db

build: ## Собрать релизные Rust-бинарники (production berry и статический musl berry-sandbox-agent) и production-сборку frontend
	cd $(BACKEND) && $(CARGO) build --release -p berry-bin --no-default-features --bin berry
	cd $(BACKEND) && if $(RUSTUP) target list --installed | grep -qx x86_64-unknown-linux-musl; then \
		RUSTFLAGS="-C target-feature=+crt-static" $(CARGO) build --release --target x86_64-unknown-linux-musl --bin berry-sandbox-agent; \
	else \
		$(CARGO) build --release --bin berry-sandbox-agent; \
	fi
	cd $(FRONTEND) && pnpm build

up: ## Поднять локальное окружение (Postgres, миграции, API, воркер)
	$(COMPOSE) up -d --build --wait --wait-timeout 300

down: ## Остановить локальное окружение
	$(COMPOSE) down

logs: ## Логи локального окружения
	$(COMPOSE) logs -f

ps: ## Состояние сервисов
	$(COMPOSE) ps

migrate: ## Применить встроенные SQL-миграции через `berry migrate`
	cd $(BACKEND) && $(CARGO) run --bin berry -- migrate

e2e: e2e-reset ## Браузерные e2e-тесты (сначала очищают данные dev-БД текущего дерева/worktree)
	cd $(FRONTEND) && pnpm test:e2e

e2e-reset: ## Очистить данные dev-БД текущего дерева/worktree: e2e-сценарии начинаются с пустой установки
	$(COMPOSE) exec -T postgres psql -U '$(PG_USER)' -d '$(PG_DB)' -c "TRUNCATE events, event_idempotency, projection_checkpoints, projection_snapshots, workspace_activity, periodic_schedules, jobs, ops_backup_runs, users, workspaces, memberships, projects, project_members, sessions, invites, personal_access_tokens, login_attempts, model_assignment_targets, model_assignments, provider_models, model_providers, agent_usage, agent_stream_events, agent_messages, agent_turns, agent_sessions, agent_tool_calls, approvals, project_tool_policies, sandbox_runs, project_repositories, project_environments, pull_requests, mcp_servers, agent_profiles, project_skills, playbook_templates, tasks, task_steps, task_comments, questions, artifacts, artifact_revisions, notifications, workflow_plans, workflow_versions, workflow_runs, node_attempts, execution_runs, node_executions, node_steering_notes, coo_metric_buckets, coo_observations, coo_analyses, coo_findings, improvements RESTART IDENTITY CASCADE"

check-ai: ## Проверить ИИ-харнес, бюджеты памяти, границы Cargo-крейтов, SQL-миграции и актуальность документации
	python3 scripts/ai/check_harness.py
	python3 scripts/ai/check_arch.py
	python3 scripts/ai/check_migrations.py
	python3 scripts/ai/check_docs.py

ai-status: ## Показать таблицу заполнения контекстных бюджетов AGENTS.md и memory-bank/
	python3 scripts/ai/memory_status.py

worktree-new: ## Создать изолированный git worktree (порты, Compose, зависимости и БД): make worktree-new TASK=<slug>
	@test -n $(call sq,$(TASK)) || (echo "Укажите задачу: make worktree-new TASK=<slug>"; exit 1)
	python3 scripts/ai/worktree.py new $(call sq,$(TASK)) $(WORKTREE_NEW_FLAGS)

worktree-list: ## Показать активные git worktree, их порты, Compose-проекты и базы Postgres
	python3 scripts/ai/worktree.py list

worktree-rm: ## Удалить изолированный git worktree, его Compose-стек и временные БД: make worktree-rm TASK=<slug>
	@test -n $(call sq,$(TASK)) || (echo "Укажите задачу: make worktree-rm TASK=<slug>"; exit 1)
	python3 scripts/ai/worktree.py rm $(call sq,$(TASK))

worktree-lock: ## Заблокировать корневое рабочее дерево от параллельных правок
	python3 scripts/ai/worktree.py lock $(WORKTREE_LOCK_FLAGS)

worktree-unlock: ## Снять блокировку корневого рабочего дерева
	python3 scripts/ai/worktree.py unlock $(WORKTREE_UNLOCK_FLAGS)

sync-harnesses: ## Синхронизировать проектные скилы и агентов (--project-only, без мутации $HOME)
	python3 scripts/sync_harnesses.py --project-only

sync-harnesses-global: ## Синхронизировать проектные и глобальные каталоги скилов в $HOME
	python3 scripts/sync_harnesses.py
