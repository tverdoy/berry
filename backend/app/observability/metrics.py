"""Метрики в формате Prometheus."""

from __future__ import annotations

from decimal import Decimal

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Histogram, generate_latest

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
AGENT_APPROVALS = Counter(
    "agent_approvals_total",
    "Решения по запросам подтверждения опасного вызова",
    ("result",),
)
AGENT_APPROVAL_WAIT = Histogram(
    "agent_approval_wait_seconds",
    "Ожидание решения человека по запросу подтверждения",
    buckets=(1.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0, 1800.0),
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


def record_approval(*, result: str, wait_seconds: float) -> None:
    AGENT_APPROVALS.labels(result=result).inc()
    AGENT_APPROVAL_WAIT.observe(wait_seconds)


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


def render_metrics() -> tuple[bytes, str]:
    """Возвращает тело ответа и content-type для эндпоинта /metrics."""

    return generate_latest(), CONTENT_TYPE_LATEST
