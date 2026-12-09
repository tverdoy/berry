"""Точка входа API."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

from app import __version__
from app.agent.adapters import close_shared_clients
from app.api import health
from app.api.middleware import RequestContextMiddleware
from app.api.routes import (
    activity,
    admin,
    agent_sessions,
    approvals,
    artifacts,
    auth,
    coo,
    diagnostics,
    environments,
    events,
    improvements,
    mcp_servers,
    members,
    notifications,
    playbooks,
    projects,
    providers,
    questions,
    queues,
    repositories,
    roles,
    surfaces,
    tasks,
    tokens,
    tools,
    webhooks,
    workflow,
    workspaces,
)
from app.api.transactions import TransactionalRoute
from app.bootstrap import ensure_bootstrapped
from app.core.config import Settings, get_settings, validate_settings
from app.core.context import get_correlation_id
from app.core.db import dispose_engine
from app.core.errors import AppError
from app.core.logging import configure_logging, get_logger
from app.core.redaction import redact_path
from app.events.fanout import EventFanout
from app.identity.recipients import ProjectRecipientResolver
from app.observability.metrics import render_api_metrics
from app.observability.tracing import configure_tracing, shutdown_tracing
from app.office.notifications import set_recipient_resolver

log = get_logger(__name__)


def _error_response(
    status_code: int, code: str, message: str, details: dict[str, Any]
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details,
                "correlation_id": get_correlation_id(),
            }
        },
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    validate_settings(settings)
    configure_logging(settings)
    configure_tracing(settings)
    # Резолвер получателей уведомлений: офисный слой выбирает участников с правом
    # на действие через контракт, а слой идентичности решает, кому это право есть (D10).
    set_recipient_resolver(ProjectRecipientResolver())
    ensure_bootstrapped()

    event_fanout = EventFanout(database_url=settings.database_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        log.info("api.start", version=__version__, environment=settings.environment)
        await event_fanout.ensure_started()
        try:
            yield
        finally:
            log.info("api.stop")
            await event_fanout.stop()
            await close_shared_clients()
            shutdown_tracing()
            await dispose_engine()

    app = FastAPI(
        title="berry",
        version=__version__,
        description="Командный сервер-оркестратор office",
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
        # Встроенная телеметрия FastAPI отключена: она дублировала бы явную инструментацию
        # (FastAPIInstrumentor ниже) и несовместима с opentelemetry-api 1.46 — вызов
        # _logs.get_logger идёт с позиционными аргументами, которые в этой версии keyword-only.
        # Трассировка и метрики включаются явно, поведение не зависит от версии OTel.
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )
    # Маршруты коммитят транзакцию запроса до отправки ответа: teardown зависимости выполняется
    # уже после ответа, и клиент, читающий результат сразу после записи, успевал получить 401
    # или 404 (решение D18 в design.md). Роутеры задают тот же класс у себя: include_router
    # сохраняет класс маршрута исходного роутера.
    app.state.event_fanout = event_fanout
    app.router.route_class = TransactionalRoute
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(AppError)
    async def handle_app_error(_: Request, exc: AppError) -> JSONResponse:
        return _error_response(exc.status_code, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Ошибки валидации тела запроса — в общем конверте с correlation_id."""

        errors = [
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
            for error in exc.errors()
        ]
        log.info("http.validation_error", path=redact_path(request.url.path), errors=len(errors))
        return _error_response(
            400, "validation_error", "Некорректные данные запроса", {"errors": errors}
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        log.exception("http.unhandled_error", path=redact_path(request.url.path))
        return _error_response(500, "internal_error", "Внутренняя ошибка", {})

    app.include_router(health.router)
    app.include_router(auth.router, prefix="/api")
    app.include_router(workspaces.router, prefix="/api")
    app.include_router(activity.router, prefix="/api")
    app.include_router(members.router, prefix="/api")
    app.include_router(projects.router, prefix="/api")
    app.include_router(projects.project_members_router, prefix="/api")
    app.include_router(coo.router, prefix="/api")
    app.include_router(improvements.router, prefix="/api")
    app.include_router(providers.router, prefix="/api")
    app.include_router(providers.assignments_router, prefix="/api")
    app.include_router(providers.project_assignments_router, prefix="/api")
    app.include_router(agent_sessions.router, prefix="/api")
    app.include_router(tools.router, prefix="/api")
    app.include_router(approvals.router, prefix="/api")
    # Маршруты офиса (Phase 4): заглушки заменяются задачами 3.5, 4.2, 6.2, 7.3 и группой 2.
    app.include_router(tasks.router, prefix="/api")
    app.include_router(questions.router, prefix="/api")
    # Маршруты плана задачи (Phase 5): чтение плана и сохранение новой версии.
    app.include_router(workflow.router, prefix="/api")
    app.include_router(artifacts.router, prefix="/api")
    app.include_router(roles.router, prefix="/api")
    app.include_router(roles.skills_router, prefix="/api")
    app.include_router(playbooks.router, prefix="/api")
    app.include_router(notifications.router, prefix="/api")
    # Реестр поверхностей проекта (Phase 6): ключи, маршруты, права и параметры.
    app.include_router(surfaces.router, prefix="/api")
    # Очереди человека workspace (Phase 6): вопросы и подтверждения одним ответом.
    app.include_router(queues.router, prefix="/api")
    app.include_router(repositories.router, prefix="/api")
    app.include_router(environments.router, prefix="/api")
    app.include_router(webhooks.router, prefix="/api")
    app.include_router(mcp_servers.router, prefix="/api")
    app.include_router(tokens.router, prefix="/api")
    app.include_router(events.router, prefix="/api")
    app.include_router(diagnostics.router, prefix="/api")
    app.include_router(admin.router, prefix="/api")

    @app.get("/metrics", tags=["observability"], include_in_schema=False)
    async def metrics() -> Response:
        body, content_type = render_api_metrics()
        return Response(content=body, media_type=content_type)

    if settings.otel_enabled:
        FastAPIInstrumentor.instrument_app(app, excluded_urls="/health/live,/health/ready,/metrics")
    return app


app = create_app()
