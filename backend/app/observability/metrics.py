"""Метрики в формате Prometheus."""

from __future__ import annotations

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


def render_metrics() -> tuple[bytes, str]:
    """Возвращает тело ответа и content-type для эндпоинта /metrics."""

    return generate_latest(), CONTENT_TYPE_LATEST
