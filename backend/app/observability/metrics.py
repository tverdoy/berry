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


def render_metrics() -> tuple[bytes, str]:
    """Возвращает тело ответа и content-type для эндпоинта /metrics."""

    return generate_latest(), CONTENT_TYPE_LATEST
