"""Read-only диагностические тулзы Engineering Ops с редакцией секретов (v2, D12).

Предоставляют ретроспективному агенту доступ к телеметрии, примерам инцидентов, истории
предложений улучшения (включая отклонённые с комментариями человека), профилям агентов и
плейбукам/планам без доступа на запись и с обязательной редакцией секретов.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.coo.contracts import (
    IMP_STATUSES,
    METRIC_KEYS,
    OBS_KIND_NODE,
    OBS_KIND_RUN,
)
from app.coo.metrics import read_series, rolling_window
from app.coo.models import CooObservation, Improvement
from app.coo.tools.base import coo_session, tool_success
from app.core.redaction import redact, redact_text
from app.office.models import AgentProfile
from app.tools.contracts import (
    TOOL_KIND_BUILTIN,
    TOOL_MODE_ALLOWED,
    ToolResult,
    ToolRunContext,
    ToolSpec,
)
from app.workflow.models import PlaybookTemplate, WorkflowPlan, WorkflowVersion

COO_QUERY_METRICS_SPEC = ToolSpec(
    name="coo_query_metrics",
    description="Прочитать точные метрики проекта (p50/p90, rework, отказы, стоимость) за окно.",
    parameters={
        "type": "object",
        "properties": {
            "days": {"type": "integer", "minimum": 1, "maximum": 90},
            "metric_key": {"type": "string", "enum": list(METRIC_KEYS)},
            "role_key": {"type": "string", "maxLength": 64},
            "node_key": {"type": "string", "maxLength": 128},
            "model_id": {"type": "string", "maxLength": 128},
            "error_code": {"type": "string", "maxLength": 64},
        },
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    read_only=True,
)

COO_LIST_INCIDENT_SAMPLES_SPEC = ToolSpec(
    name="coo_list_incident_samples",
    description="Получить выборку инцидентов (отказов, rework или дорогих прогонов) без секретов.",
    parameters={
        "type": "object",
        "properties": {
            "days": {"type": "integer", "minimum": 1, "maximum": 90},
            "error_code": {"type": "string", "maxLength": 64},
            "role_key": {"type": "string", "maxLength": 64},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    read_only=True,
)

COO_LIST_IMPROVEMENTS_SPEC = ToolSpec(
    name="coo_list_improvements",
    description="Просмотреть открытые, отклонённые (с комментариями) и проверенные IMP проекта.",
    parameters={
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": list(IMP_STATUSES)},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    read_only=True,
)

COO_READ_PROFILE_CONFIG_SPEC = ToolSpec(
    name="coo_read_profile_config",
    description="Прочитать конфигурации профилей агентов проекта/workspace (с редакцией секретов).",
    parameters={
        "type": "object",
        "properties": {
            "profile_key": {"type": "string", "maxLength": 64},
        },
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    read_only=True,
)

COO_READ_WORKFLOW_PLAN_SPEC = ToolSpec(
    name="coo_read_workflow_plan",
    description="Прочитать шаблоны плейбуков и недавние версии DAG-планов проекта (с редакцией).",
    parameters={
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        },
        "additionalProperties": False,
    },
    kind=TOOL_KIND_BUILTIN,
    default_mode=TOOL_MODE_ALLOWED,
    read_only=True,
)


class CooQueryMetricsTool:
    name = "coo_query_metrics"
    spec = COO_QUERY_METRICS_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        days = int(arguments.get("days") or 7)
        window_start, window_end = rolling_window(days=days, now=datetime.now(UTC))
        async with coo_session() as session:
            series = await read_series(
                session,
                workspace_id=ctx.workspace_id,
                project_id=ctx.project_id,
                window_start=window_start,
                window_end=window_end,
                metric_key=arguments.get("metric_key"),
                role_key=arguments.get("role_key"),
                node_key=arguments.get("node_key"),
                model_id=arguments.get("model_id"),
                error_code=arguments.get("error_code"),
            )
            return tool_success(
                {
                    "window_start": window_start.isoformat(),
                    "window_end": window_end.isoformat(),
                    "series": [
                        {
                            "metric_key": item.metric_key,
                            "dimension": item.dimension,
                            "count": item.count,
                            "sum_value": item.sum_value,
                            "mean": item.mean,
                            "p50": item.p50,
                            "p90": item.p90,
                        }
                        for item in series
                    ],
                }
            )


class CooListIncidentSamplesTool:
    name = "coo_list_incident_samples"
    spec = COO_LIST_INCIDENT_SAMPLES_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        days = int(arguments.get("days") or 7)
        limit = min(int(arguments.get("limit") or 20), 50)
        error_code = arguments.get("error_code")
        role_key = arguments.get("role_key")
        window_start, _ = rolling_window(days=days, now=datetime.now(UTC))
        async with coo_session() as session:
            stmt = (
                select(CooObservation)
                .where(
                    CooObservation.workspace_id == ctx.workspace_id,
                    CooObservation.project_id == ctx.project_id,
                    CooObservation.kind.in_((OBS_KIND_NODE, OBS_KIND_RUN)),
                    CooObservation.occurred_at >= window_start,
                )
                .order_by(CooObservation.occurred_at.desc())
                .limit(limit)
            )
            if error_code:
                stmt = stmt.where(CooObservation.error_code == str(error_code))
            else:
                stmt = stmt.where(
                    CooObservation.error_code.is_not(None)
                    | CooObservation.outcome.in_(("rework", "human_reject", "failed"))
                )
            if role_key:
                stmt = stmt.where(CooObservation.role_key == str(role_key))
            rows = list((await session.execute(stmt)).scalars().all())
            return tool_success(
                {
                    "samples": [
                        {
                            "occurred_at": row.occurred_at.isoformat(),
                            "kind": row.kind,
                            "task_id": str(row.task_id) if row.task_id else None,
                            "run_id": str(row.run_id) if row.run_id else None,
                            "role_key": row.role_key,
                            "node_key": row.node_key,
                            "node_type": row.node_type,
                            "model_id": row.model_id,
                            "outcome": row.outcome,
                            "error_code": row.error_code,
                            "active_duration_ms": row.active_duration_ms,
                            "cost_usd": row.cost_usd,
                        }
                        for row in rows
                    ]
                }
            )


class CooListImprovementsTool:
    name = "coo_list_improvements"
    spec = COO_LIST_IMPROVEMENTS_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        status = arguments.get("status")
        limit = min(int(arguments.get("limit") or 20), 50)
        async with coo_session() as session:
            stmt = (
                select(Improvement)
                .where(
                    Improvement.workspace_id == ctx.workspace_id,
                    Improvement.project_id == ctx.project_id,
                )
                .order_by(Improvement.created_at.desc())
                .limit(limit)
            )
            if status:
                stmt = stmt.where(Improvement.status == str(status))
            rows = list((await session.execute(stmt)).scalars().all())
            return tool_success(
                {
                    "improvements": [
                        {
                            "id": str(item.id),
                            "status": item.status,
                            "severity": item.severity,
                            "category": item.category,
                            "dedup_key": item.dedup_key,
                            "title": redact_text(item.title),
                            "summary": redact_text(item.summary),
                            "decision_comment": redact_text(item.decision_comment)
                            if item.decision_comment
                            else None,
                            "cooldown_until": item.cooldown_until.isoformat()
                            if item.cooldown_until
                            else None,
                            "impact_status": item.impact_status,
                            "created_at": item.created_at.isoformat(),
                        }
                        for item in rows
                    ]
                }
            )


class CooReadProfileConfigTool:
    name = "coo_read_profile_config"
    spec = COO_READ_PROFILE_CONFIG_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        profile_key = arguments.get("profile_key")
        async with coo_session() as session:
            stmt = select(AgentProfile).where(
                AgentProfile.workspace_id == ctx.workspace_id,
                (AgentProfile.project_id == ctx.project_id) | AgentProfile.project_id.is_(None),
            )
            if profile_key:
                stmt = stmt.where(AgentProfile.role_key == str(profile_key))
            rows = list(
                (await session.execute(stmt.order_by(AgentProfile.role_key))).scalars().all()
            )
            return tool_success(
                {
                    "profiles": [
                        {
                            "role_key": row.role_key,
                            "name": redact_text(row.name),
                            "purpose": redact_text(row.purpose or "")[:300],
                            "project_scoped": row.project_id is not None,
                            "tool_groups": list(row.tool_groups or ()),
                            "allow_mcp": row.allow_mcp,
                            "instructions_preview": redact_text(row.instructions or "")[:500],
                        }
                        for row in rows
                    ]
                }
            )


class CooReadWorkflowPlanTool:
    name = "coo_read_workflow_plan"
    spec = COO_READ_WORKFLOW_PLAN_SPEC

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        limit = min(int(arguments.get("limit") or 10), 20)
        async with coo_session() as session:
            playbooks = list(
                (
                    await session.execute(
                        select(PlaybookTemplate)
                        .where(
                            PlaybookTemplate.workspace_id == ctx.workspace_id,
                            (PlaybookTemplate.project_id == ctx.project_id)
                            | PlaybookTemplate.project_id.is_(None),
                        )
                        .order_by(PlaybookTemplate.slug)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            versions = list(
                (
                    await session.execute(
                        select(WorkflowVersion)
                        .join(WorkflowPlan, WorkflowPlan.id == WorkflowVersion.plan_id)
                        .where(
                            WorkflowPlan.workspace_id == ctx.workspace_id,
                            WorkflowPlan.project_id == ctx.project_id,
                        )
                        .order_by(WorkflowVersion.created_at.desc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            return tool_success(
                {
                    "playbooks": [
                        {
                            "slug": pb.slug,
                            "name": redact_text(pb.name),
                            "definition": redact(dict(pb.definition or {})),
                        }
                        for pb in playbooks
                    ],
                    "recent_versions": [
                        {
                            "version_id": str(v.id),
                            "version": v.version,
                            "status": v.status,
                            "definition": redact(dict(v.definition or {})),
                        }
                        for v in versions
                    ],
                }
            )


DIAGNOSTIC_TOOL_SPECS: tuple[ToolSpec, ...] = (
    COO_QUERY_METRICS_SPEC,
    COO_LIST_INCIDENT_SAMPLES_SPEC,
    COO_LIST_IMPROVEMENTS_SPEC,
    COO_READ_PROFILE_CONFIG_SPEC,
    COO_READ_WORKFLOW_PLAN_SPEC,
)

DIAGNOSTIC_TOOL_NAMES: frozenset[str] = frozenset(spec.name for spec in DIAGNOSTIC_TOOL_SPECS)
