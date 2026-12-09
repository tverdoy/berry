"""Метрики в формате Prometheus."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

from app.core.config import SANDBOX_DOCKER_MODES, get_settings
from app.observability.backup_state import read_state
from app.observability.process_metrics import ProcessResourceCollector


def _register_process_collector() -> None:
    """Регистрирует метрики ресурсов процесса: они нужны для эксплуатации."""

    try:
        REGISTRY.register(ProcessResourceCollector())
    except ValueError:
        # Коллектор уже зарегистрирован (повторный импорт модуля).
        return


_register_process_collector()

HTTP_REQUESTS = Counter(
    "http_requests_total",
    "Количество HTTP-запросов",
    ("method", "path", "status"),
)
HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "Длительность обработки HTTP-запроса",
    ("method", "path"),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)
HTTP_ERRORS = Counter(
    "http_errors_total",
    "Количество HTTP-ответов с кодом 5xx",
    ("method", "path", "status"),
)
BACKGROUND_JOBS = Counter(
    "background_jobs_total",
    "Завершённые фоновые задачи",
    ("type", "result"),
)
WORKER_DEAD_LETTER_JOBS = Counter(
    "worker_dead_letter_jobs_total",
    "Фоновые задачи, переведённые в dead_letter после исчерпания попыток",
    ("type",),
)
BACKGROUND_JOB_DURATION = Histogram(
    "background_job_duration_seconds",
    "Длительность выполнения фоновой задачи",
    ("type",),
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 300.0),
)


def record_http_request(*, method: str, path: str, status: int, duration: float) -> None:
    HTTP_REQUESTS.labels(method=method, path=path, status=str(status)).inc()
    HTTP_REQUEST_DURATION.labels(method=method, path=path).observe(duration)
    if status >= 500:
        HTTP_ERRORS.labels(method=method, path=path, status=str(status)).inc()


def record_background_job(*, job_type: str, result: str, duration: float) -> None:
    BACKGROUND_JOBS.labels(type=job_type, result=result).inc()
    BACKGROUND_JOB_DURATION.labels(type=job_type).observe(duration)


def record_dead_letter_job(*, job_type: str) -> None:
    WORKER_DEAD_LETTER_JOBS.labels(type=job_type).inc()


# Agent runtime: вызовы моделей, токены, стоимость, ходы и fallback (D12).
# Метки — только тип провайдера и идентификатор модели: кардинальность ограничена,
# а текст сообщений, ключи и идентификаторы пользователей в метрики не попадают.
AGENT_MODEL_CALLS = Counter(
    "agent_model_calls_total",
    "Вызовы моделей agent runtime",
    ("provider_type", "model", "result"),
)
AGENT_MODEL_CALL_DURATION = Histogram(
    "agent_model_call_duration_seconds",
    "Длительность вызова модели",
    ("provider_type", "model"),
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0),
)
AGENT_TOKENS = Counter(
    "agent_tokens_total",
    "Токены вызовов моделей",
    ("provider_type", "model", "direction"),
)
AGENT_COST = Counter(
    "agent_cost_total",
    "Стоимость вызовов моделей",
    ("provider_type", "model", "currency"),
)
AGENT_TURNS = Counter(
    "agent_turns_total",
    "Завершённые ходы агента",
    ("result",),
)
AGENT_TURN_DURATION = Histogram(
    "agent_turn_duration_seconds",
    "Длительность хода агента",
    buckets=(0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0),
)
AGENT_FALLBACKS = Counter(
    "agent_fallbacks_total",
    "Переходы на следующую модель цепочки",
    ("provider_type", "model"),
)


def record_model_call(*, provider_type: str, model: str, result: str, duration: float) -> None:
    AGENT_MODEL_CALLS.labels(provider_type=provider_type, model=model, result=result).inc()
    AGENT_MODEL_CALL_DURATION.labels(provider_type=provider_type, model=model).observe(duration)


def record_model_tokens(
    *,
    provider_type: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
) -> None:
    AGENT_TOKENS.labels(provider_type=provider_type, model=model, direction="input").inc(
        input_tokens
    )
    AGENT_TOKENS.labels(provider_type=provider_type, model=model, direction="output").inc(
        output_tokens
    )
    if cached_tokens:
        AGENT_TOKENS.labels(provider_type=provider_type, model=model, direction="cached").inc(
            cached_tokens
        )


def record_model_cost(*, provider_type: str, model: str, currency: str, cost: Decimal) -> None:
    AGENT_COST.labels(provider_type=provider_type, model=model, currency=currency).inc(float(cost))


def record_turn(*, result: str, duration: float) -> None:
    AGENT_TURNS.labels(result=result).inc()
    AGENT_TURN_DURATION.observe(duration)


def record_fallback(*, provider_type: str, model: str) -> None:
    AGENT_FALLBACKS.labels(provider_type=provider_type, model=model).inc()


# Phase 3: тулзы, подтверждения, песочница, MCP, саб-агенты и PR (D12).
# Метка tool ограничена: имя встроенного тулза либо служебные значения mcp и subagent.
# Имена MCP-серверов и их тулзов в метрики не попадают — кардинальность и секреты в безопасности.
AGENT_TOOL_CALLS = Counter(
    "agent_tool_calls_total",
    "Вызовы тулзов агента",
    ("tool", "kind", "result"),
)
AGENT_TOOL_CALL_DURATION = Histogram(
    "agent_tool_call_duration_seconds",
    "Длительность вызова тулза",
    ("tool", "kind"),
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0),
)
# Phase 4: офис — задачи, шаги, вопросы, подтверждения и артефакты (D11).
# Подтверждения приходят из единой сущности: метка kind различает вызов тулза и приёмку
# задачи. Тексты задач, вопросов, ответов и значения payload handoff в метрики не попадают.
OFFICE_TASKS = Counter(
    "office_tasks_total",
    "Задачи офиса по результату",
    ("result",),
)
OFFICE_TASK_STEPS = Counter(
    "office_task_steps_total",
    "Шаги задач по роли и результату",
    ("role", "result"),
)
OFFICE_STEP_DURATION = Histogram(
    "office_step_duration_seconds",
    "Длительность шага задачи",
    ("role",),
    buckets=(0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0),
)
OFFICE_QUESTIONS = Counter(
    "office_questions_total",
    "Вопросы ролей человеку по результату",
    ("result",),
)
OFFICE_QUESTION_WAIT = Histogram(
    "office_question_wait_seconds",
    "Ожидание ответа человека на вопрос роли",
    buckets=(1.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0, 1800.0),
)
OFFICE_APPROVALS = Counter(
    "office_approvals_total",
    "Решения по подтверждениям офиса",
    ("kind", "result"),
)
OFFICE_APPROVAL_WAIT = Histogram(
    "office_approval_wait_seconds",
    "Ожидание решения человека по подтверждению",
    ("kind",),
    buckets=(1.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0, 1800.0),
)
OFFICE_ARTIFACTS = Counter(
    "office_artifacts_total",
    "Артефакты задач по виду",
    ("kind",),
)
# Phase 5: движок workflow — прогоны, попытки нод, переходы rework и бюджет (D14).
# Содержимое планов, значения payload попыток и сообщения в метрики не попадают.
WORKFLOW_RUNS = Counter(
    "workflow_runs_total",
    "Прогоны планов по результату",
    ("result",),
)
WORKFLOW_NODE_ATTEMPTS = Counter(
    "workflow_node_attempts_total",
    "Попытки нод по типу и результату",
    ("node_type", "result"),
)
WORKFLOW_NODE_DURATION = Histogram(
    "workflow_node_duration_seconds",
    "Длительность попытки ноды",
    ("node_type",),
    buckets=(0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0, 3600.0),
)
WORKFLOW_REWORK = Counter(
    "workflow_rework_total",
    "Переходы по рёбрам rework и human_reject",
    ("node_key",),
)
WORKFLOW_BUDGET_EXHAUSTED = Counter(
    "workflow_budget_exhausted_total",
    "Остановки прогона из-за бюджета или лимита",
    ("reason",),
)
# Phase 7: слой COO — анализы, находки и предложения улучшения (D16).
# Тексты IMP, названия задач и содержимое метрик в метрики не попадают.
COO_ANALYSES = Counter(
    "coo_analyses_total",
    "Анализы проектов по результату",
    ("result",),
)
COO_FINDINGS = Counter(
    "coo_findings_total",
    "Находки правил детекции по виду и серьёзности",
    ("kind", "severity"),
)
COO_IMPROVEMENTS = Counter(
    "coo_improvements_total",
    "Предложения улучшения по статусу",
    ("status",),
)
COO_IMPROVEMENT_DECISION = Histogram(
    "coo_improvement_decision_seconds",
    "Время от создания предложения улучшения до решения человека",
    buckets=(60.0, 300.0, 900.0, 3600.0, 14400.0, 43200.0, 86400.0, 259200.0, 604800.0),
)
COO_ANALYSIS_DURATION = Histogram(
    "coo_analysis_duration_seconds",
    "Длительность анализа проекта",
    buckets=(0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0),
)
SANDBOX_RUNS = Counter(
    "sandbox_runs_total",
    "Запуски песочницы",
    ("result",),
)
SANDBOX_RUN_DURATION = Histogram(
    "sandbox_run_duration_seconds",
    "Длительность запуска песочницы",
    buckets=(0.5, 1.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0, 3600.0),
)
SANDBOX_EXEC = Counter(
    "sandbox_exec_total",
    "Команды, выполненные в песочнице",
    ("result",),
)
SANDBOX_EXEC_DURATION = Histogram(
    "sandbox_exec_duration_seconds",
    "Длительность команды в песочнице",
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0),
)
MCP_CALLS = Counter(
    "mcp_calls_total",
    "Вызовы MCP-серверов",
    ("transport", "result"),
)
MCP_CALL_DURATION = Histogram(
    "mcp_call_duration_seconds",
    "Длительность вызова MCP-сервера",
    ("transport",),
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
)
AGENT_SUBAGENTS = Counter(
    "agent_subagents_total",
    "Саб-агенты, порождённые агентом",
    ("result",),
)
GIT_PULL_REQUESTS = Counter(
    "git_pull_requests_total",
    "Открытые pull request'ы агента",
    ("result",),
)
# Phase 8: режим демона песочницы, пулы ходов воркера, бэкап и восстановление.
# Метрика режима содержит только имя режима: адрес демона с учётными данными
# в метрики не попадает (D3).
SANDBOX_DAEMON_REACHABLE = Gauge(
    "sandbox_daemon_reachable",
    "Достижимость демона песочницы",
)
SANDBOX_DAEMON_INFO = Gauge(
    "sandbox_daemon_info",
    "Режим запуска демона песочницы",
    ("mode",),
)
WORKER_ACTIVE_TURNS = Gauge(
    "worker_active_turns",
    "Активные ходы воркера",
)
WORKER_WAITING_TURNS = Gauge(
    "worker_waiting_turns",
    "Ходы, ожидающие решения человека",
)
WORKER_WAITING_POOL_SATURATED = Counter(
    "worker_waiting_pool_saturated_total",
    "Насыщения пула ожидания ходов",
)
WORKER_TURN_WAIT = Histogram(
    "worker_turn_wait_seconds",
    "Время ожидания решения человека",
    ("kind",),
    buckets=(1.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0, 1800.0, 3600.0),
)
BACKUP_LAST_SUCCESS_TIMESTAMP = Gauge(
    "backup_last_success_timestamp_seconds",
    "Время последнего успешного бэкапа",
)
BACKUP_LAST_DURATION = Gauge(
    "backup_last_duration_seconds",
    "Длительность последнего бэкапа",
)
# Число отказов — gauge, а не счётчик: значение приходит из файла состояния процедуры,
# а не накапливается в процессе экспортера (D13).
RESTORE_CHECK_FAILURES = Gauge(
    "restore_check_failures_total",
    "Неуспешные проверки восстановления",
)
RESTORE_CHECK_LAST_SUCCESS_TIMESTAMP = Gauge(
    "restore_check_last_success_timestamp_seconds",
    "Время последней успешной проверки восстановления",
)
# Задержка взятия задачи: сколько задача ждала в очереди до захвата воркером.
WORKER_JOB_PICKUP_DELAY = Histogram(
    "worker_job_pickup_delay_seconds",
    "Задержка взятия задачи воркером",
    ("queue",),
    buckets=(0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0),
)
# Отставание миграций: сколько ревизий Alembic не применено к схеме базы.
DB_MIGRATIONS_PENDING = Gauge(
    "db_migrations_pending",
    "Неприменённые ревизии миграций",
)

# Phase 6: поток поверхностей и очереди человека (D15).
# Метка type — тип доменного события, метка kind — вид записи очереди. Payload события
# в метрики не попадает: только тип и вид, без идентификаторов и текстов.
SURFACE_STREAM_EVENTS = Counter(
    "surface_stream_events_total",
    "События, доставленные в поток поверхностей",
    ("type",),
)
SURFACE_QUEUE_ITEMS = Counter(
    "surface_queue_items_total",
    "Записи очередей человека по виду и результату",
    ("kind", "result"),
)

# Служебные значения метки tool: имена MCP-серверов и их тулзов не раскрываются.
TOOL_LABEL_MCP = "mcp"
TOOL_LABEL_SUBAGENT = "subagent"
TOOL_KIND_BUILTIN = "builtin"
TOOL_KIND_MCP = "mcp"
TOOL_KIND_SUBAGENT = "subagent"


def tool_metric_label(*, tool: str, kind: str) -> str:
    """Значение метки tool по D12: имя встроенного тулза либо mcp/subagent.

    Имена MCP-серверов и их тулзов ограничены служебными значениями: иначе в метрики
    попали бы имена серверов проекта, а кардинальность серий выросла бы без границ.
    """

    if kind == TOOL_KIND_MCP:
        return TOOL_LABEL_MCP
    if kind == TOOL_KIND_SUBAGENT:
        return TOOL_LABEL_SUBAGENT
    return tool


def record_tool_call(*, tool: str, kind: str, result: str, duration: float) -> None:
    label = tool_metric_label(tool=tool, kind=kind)
    AGENT_TOOL_CALLS.labels(tool=label, kind=kind, result=result).inc()
    AGENT_TOOL_CALL_DURATION.labels(tool=label, kind=kind).observe(duration)


def record_office_task(*, result: str) -> None:
    OFFICE_TASKS.labels(result=result).inc()


def record_office_step(*, role: str, result: str, duration: float) -> None:
    OFFICE_TASK_STEPS.labels(role=role, result=result).inc()
    OFFICE_STEP_DURATION.labels(role=role).observe(duration)


def record_office_question(*, result: str, wait_seconds: float) -> None:
    OFFICE_QUESTIONS.labels(result=result).inc()
    OFFICE_QUESTION_WAIT.observe(wait_seconds)


def record_approval(*, kind: str, result: str, wait_seconds: float) -> None:
    OFFICE_APPROVALS.labels(kind=kind, result=result).inc()
    OFFICE_APPROVAL_WAIT.labels(kind=kind).observe(wait_seconds)


def record_office_artifact(*, kind: str) -> None:
    OFFICE_ARTIFACTS.labels(kind=kind).inc()


def record_coo_analysis(*, result: str, duration: float) -> None:
    COO_ANALYSES.labels(result=result).inc()
    COO_ANALYSIS_DURATION.observe(duration)


def record_coo_finding(*, kind: str, severity: str) -> None:
    COO_FINDINGS.labels(kind=kind, severity=severity).inc()


def record_coo_improvement(*, status: str) -> None:
    COO_IMPROVEMENTS.labels(status=status).inc()


def record_coo_improvement_decision(*, seconds: float) -> None:
    COO_IMPROVEMENT_DECISION.observe(seconds)


def record_workflow_run(*, result: str) -> None:
    WORKFLOW_RUNS.labels(result=result).inc()


def record_workflow_node_attempt(*, node_type: str, result: str, duration: float) -> None:
    WORKFLOW_NODE_ATTEMPTS.labels(node_type=node_type, result=result).inc()
    WORKFLOW_NODE_DURATION.labels(node_type=node_type).observe(duration)


def record_workflow_rework(*, node_key: str) -> None:
    WORKFLOW_REWORK.labels(node_key=node_key).inc()


def record_workflow_budget_exhausted(*, reason: str) -> None:
    WORKFLOW_BUDGET_EXHAUSTED.labels(reason=reason).inc()


def record_sandbox_run(*, result: str, duration: float) -> None:
    SANDBOX_RUNS.labels(result=result).inc()
    SANDBOX_RUN_DURATION.observe(duration)


def record_sandbox_exec(*, result: str, duration: float) -> None:
    SANDBOX_EXEC.labels(result=result).inc()
    SANDBOX_EXEC_DURATION.observe(duration)


def record_mcp_call(*, transport: str, result: str, duration: float) -> None:
    MCP_CALLS.labels(transport=transport, result=result).inc()
    MCP_CALL_DURATION.labels(transport=transport).observe(duration)


def record_subagent(*, result: str) -> None:
    AGENT_SUBAGENTS.labels(result=result).inc()


def record_pull_request(*, result: str) -> None:
    GIT_PULL_REQUESTS.labels(result=result).inc()


def record_sandbox_daemon(*, reachable: bool, mode: str) -> None:
    """Результат проверки демона песочницы: доступность и режим (D7).

    Метка `mode` содержит только имя режима: адрес демона наружу не выдаётся.
    """

    SANDBOX_DAEMON_REACHABLE.set(1 if reachable else 0)
    for known in SANDBOX_DOCKER_MODES:
        SANDBOX_DAEMON_INFO.labels(mode=known).set(1 if known == mode else 0)


def record_worker_waiting_pool_saturated() -> None:
    """Пул ожидания насыщен: ход остался в активном пуле (D8)."""

    WORKER_WAITING_POOL_SATURATED.inc()


def record_turn_wait(*, kind: str, seconds: float) -> None:
    """Время ожидания решения человека: без содержимого переписки (D8)."""

    WORKER_TURN_WAIT.labels(kind=kind).observe(seconds)


def record_backup_success(*, duration: float, timestamp: float) -> None:
    """Свежесть бэкапа и длительность операции (D13)."""

    BACKUP_LAST_SUCCESS_TIMESTAMP.set(timestamp)
    BACKUP_LAST_DURATION.set(duration)


def record_restore_check_failure() -> None:
    """Проверка восстановления не удалась (D13)."""

    RESTORE_CHECK_FAILURES.inc()


def record_restore_check_success(*, timestamp: float) -> None:
    """Проверка восстановления прошла: обновляется её свежесть (D12)."""

    RESTORE_CHECK_LAST_SUCCESS_TIMESTAMP.set(timestamp)


def record_job_pickup_delay(*, queue: str, seconds: float) -> None:
    """Задержка взятия задачи: от постановки в очередь до захвата воркером."""

    WORKER_JOB_PICKUP_DELAY.labels(queue=queue).observe(seconds)


def record_migrations_pending(count: int) -> None:
    """Отставание схемы базы от ожидаемой ревизии миграций."""

    DB_MIGRATIONS_PENDING.set(count)


def sync_backup_state() -> None:
    """Переносит состояние бэкапа из файла процедуры в метрики экспортера (D13).

    Бэкап и проверка восстановления идут отдельным процессом, поэтому без общего
    состояния метрики в API и воркере оставались бы нулевыми и алерты не срабатывали.
    """

    raw = get_settings().backup_state_path
    if not raw:
        return
    state = read_state(Path(raw))
    BACKUP_LAST_SUCCESS_TIMESTAMP.set(state.last_success_timestamp)
    BACKUP_LAST_DURATION.set(state.last_duration_seconds)
    RESTORE_CHECK_FAILURES.set(state.restore_check_failures)
    RESTORE_CHECK_LAST_SUCCESS_TIMESTAMP.set(state.restore_check_last_success_timestamp)


PG_LONG_RUNNING_WRITE_TX_SECONDS = Gauge(
    "pg_long_running_write_tx_seconds",
    "Длительность самой долгой активной пишущей транзакции Postgres в секундах",
)


def record_long_running_write_tx(seconds: float) -> None:
    """Обновляет метрику самой долгой активной пишущей транзакции Postgres."""

    PG_LONG_RUNNING_WRITE_TX_SECONDS.set(max(0.0, seconds))


def record_surface_stream_event(*, event_type: str) -> None:
    """Счётчик доставленных событий потока: метка — тип доменного события (D15)."""

    SURFACE_STREAM_EVENTS.labels(type=event_type).inc()


def record_surface_queue_item(*, kind: str, result: str) -> None:
    """Счётчик показанных записей очереди: вид записи и результат показа (D15)."""

    SURFACE_QUEUE_ITEMS.labels(kind=kind, result=result).inc()


# Разделение семейств метрик между API и Worker (10.2):
# API не экспортирует пустые воркер-метрики, а воркер — HTTP-метрики API.
_WORKER_ONLY_PREFIXES: tuple[str, ...] = (
    "background_job",
    "worker_",
    "sandbox_",
    "agent_model_",
    "agent_tokens",
    "agent_cost",
    "agent_turn",
    "agent_fallback",
    "agent_subagent",
    "mcp_",
    "git_pull_request",
    "workflow_",
)
_API_ONLY_PREFIXES: tuple[str, ...] = (
    "http_",
    "surface_",
)


class _RoleFilteredRegistry:
    """Проекция общего реестра Prometheus с фильтром метрик по роли процесса (`api` / `worker`)."""

    def __init__(self, excluded_prefixes: tuple[str, ...]) -> None:
        self._excluded_prefixes = excluded_prefixes

    def collect(self) -> list[object]:
        return [
            family
            for family in REGISTRY.collect()
            if not family.name.startswith(self._excluded_prefixes)
        ]


_API_REGISTRY = _RoleFilteredRegistry(_WORKER_ONLY_PREFIXES)
_WORKER_REGISTRY = _RoleFilteredRegistry(_API_ONLY_PREFIXES)


def render_metrics() -> tuple[bytes, str]:
    """Возвращает полный набор метрик (обратная совместимость и тесты)."""

    sync_backup_state()
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def render_api_metrics() -> tuple[bytes, str]:
    """Метрики процесса API (без воркер-специфичных метрик и без блокирующего file I/O)."""

    return generate_latest(_API_REGISTRY), CONTENT_TYPE_LATEST  # type: ignore[arg-type]


def render_worker_metrics() -> tuple[bytes, str]:
    """Метрики процесса Worker (без HTTP-метрик API и без блокирующего file I/O)."""

    return generate_latest(_WORKER_REGISTRY), CONTENT_TYPE_LATEST  # type: ignore[arg-type]


async def refresh_ops_metrics_from_db(session: object) -> None:
    """Обновляет метрики бэкапа (`ops_backup_runs`) и долгих пишущих транзакций."""

    import contextlib

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    if not isinstance(session, AsyncSession):
        return
    with contextlib.suppress(Exception):
        rows = (
            await session.execute(
                text(
                    "SELECT kind, EXTRACT(EPOCH FROM finished_at) AS ts, duration_seconds "
                    "FROM ("
                    "  SELECT kind, finished_at, duration_seconds, "
                    "  ROW_NUMBER() OVER (PARTITION BY kind ORDER BY finished_at DESC) AS rn "
                    "  FROM ops_backup_runs WHERE status = 'succeeded'"
                    ") ranked WHERE rn = 1"
                )
            )
        ).all()
        for kind, ts, dur in rows:
            if kind == "backup" and ts is not None:
                BACKUP_LAST_SUCCESS_TIMESTAMP.set(float(ts))
                if dur is not None:
                    BACKUP_LAST_DURATION.set(float(dur))
            elif kind == "restore_check" and ts is not None:
                RESTORE_CHECK_LAST_SUCCESS_TIMESTAMP.set(float(ts))

        failed_restores = await session.scalar(
            text(
                "SELECT count(*) FROM ops_backup_runs "
                "WHERE kind = 'restore_check' AND status = 'failed'"
            )
        )
        if failed_restores is not None:
            RESTORE_CHECK_FAILURES.set(float(failed_restores))

    with contextlib.suppress(Exception):
        longest = await session.scalar(
            text(
                "SELECT COALESCE(MAX(EXTRACT(EPOCH FROM (now() - xact_start))), 0) "
                "FROM pg_stat_activity "
                "WHERE datname = current_database() "
                "  AND pid <> pg_backend_pid() "
                "  AND backend_xid IS NOT NULL "
                "  AND state IN ('active', 'idle in transaction')"
            )
        )
        record_long_running_write_tx(float(longest or 0.0))
