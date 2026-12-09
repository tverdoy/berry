"""Реестр поверхностей: состав, права, маршруты и безопасность payload потока (D11).

Проверяется, что реестр описывает семь поверхностей проекта, ключи уникальны, а
маршруты совпадают с клиентским реестром поверхностей: deep-link из ответа
ассистента открывает именно ту поверхность, которую backend считает допустимой.

Отдельно проверяется безопасность payload потока: в payload событий журнала только
идентификаторы, статусы, коды, счётчики и суммы — тексты задач, комментариев,
вопросов, ответов, payload handoff и содержимое артефактов туда не попадают (D3).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from app.core.config import Settings
from app.observability.diagnostics import clear_span_buffer, span_records
from app.observability.metrics import (
    record_surface_queue_item,
    record_surface_stream_event,
    render_metrics,
)
from app.observability.tracing import configure_tracing, surface_stream_span
from app.office import surfaces
from app.office.events import DEFINITIONS as OFFICE_DEFINITIONS
from app.office.surfaces import (
    SURFACE_DEFINITIONS,
    SURFACE_KEYS,
    SURFACE_SCOPE_PROJECT,
    SURFACE_SCOPE_WORKSPACE,
    is_surface_key,
    surface_definition,
    surface_path,
)

FRONTEND_REGISTRY = (
    Path(__file__).resolve().parents[3] / "frontend" / "src" / "surfaces" / "registry.ts"
)

# Ключи поверхностей реестра (D11).
EXPECTED_KEYS = (
    "board",
    "task",
    "workflow",
    "artifact",
    "questions",
    "approvals",
    "settings",
    "coo",
    "improvements",
    "improvement",
)

# Поля payload потока: идентификаторы, статусы, коды, счётчики, суммы и длины (D3).
ALLOWED_PAYLOAD_FIELDS = frozenset(
    {
        "entity_type",
        "entity_id",
        "workspace_id",
        "project_id",
        "task_id",
        "step_id",
        "from_step_id",
        "to_step_id",
        "node_execution_id",
        "from_node_execution_id",
        "from_node_key",
        "to_node_key",
        "outcome",
        "version",
        "edited_by",
        "session_id",
        "turn_id",
        "tool_call_id",
        "tool_name",
        "question_id",
        "approval_id",
        # Подтверждение смены версии плана движка workflow: идентификаторы прогона и версии.
        "run_id",
        "plan_version_id",
        # Уведомление о предложении улучшения: идентификатор IMP.
        "imp_id",
        "kind",
        "status",
        "previous_status",
        "current_role",
        "role_key",
        "from_role",
        "to_role",
        "source",
        "reason",
        "seq",
        "error_code",
        "duration_ms",
        "content_length",
        "answer_length",
        "comment_length",
        "title_length",
        "payload_size",
        "expires_at",
        "created_by",
        "cancelled_by",
        "answered_by",
        "decided_by",
        "author_id",
        "user_id",
    }
)

# Поля с текстом: в payload потока им не место (D3).
FORBIDDEN_PAYLOAD_FIELDS = frozenset(
    {
        "title",
        "description",
        "content",
        "question",
        "answer",
        "comment",
        "text",
        "prompt",
        "body",
        "diff",
        "payload",
        "handoff",
        "summary",
    }
)


def _frontend_definitions() -> dict[str, dict[str, object]]:
    """Клиентский реестр поверхностей: ключ -> поля описания."""

    text = FRONTEND_REGISTRY.read_text(encoding="utf-8")
    start = text.index("SURFACE_DEFINITIONS")
    start = text.index("[", start)
    end = text.index("\n];", start)
    body = text[start:end]

    definitions: dict[str, dict[str, object]] = {}
    for block in body.split("key: '")[1:]:
        key = block[: block.index("'")]
        definitions[key] = {
            "scope": _quoted(block, "scope"),
            "route": _quoted(block, "route"),
            "shell_path": _quoted(block, "shellPath"),
            "read_permission": _quoted(block, "readPermission"),
            "params": _quoted_list(block, "params"),
        }
    return definitions


def _quoted(text: str, name: str) -> str:
    match = re.search(rf"{name}:\s*'([^']*)'", text)
    assert match is not None, f"поле {name} не найдено"
    return match.group(1)


def _quoted_list(text: str, name: str) -> list[str]:
    match = re.search(rf"{name}:\s*\[([^\]]*)\]", text)
    assert match is not None, f"поле {name} не найдено"
    return re.findall(r"'([^']+)'", match.group(1))


def test_registry_lists_expected_surfaces() -> None:
    assert SURFACE_KEYS == EXPECTED_KEYS
    assert len(set(SURFACE_KEYS)) == len(SURFACE_KEYS)


def test_every_surface_has_scope_route_permission_and_params() -> None:
    for definition in SURFACE_DEFINITIONS:
        assert definition.scope in (SURFACE_SCOPE_PROJECT, SURFACE_SCOPE_WORKSPACE)
        assert definition.route.startswith("/workspaces/{workspaceId}/projects/{projectId}")
        assert definition.read_permission.endswith(".read")
        assert all(name.islower() for name in definition.params)


def test_surface_definitions_are_unique_and_addressable() -> None:
    for definition in SURFACE_DEFINITIONS:
        assert is_surface_key(definition.key)
        assert surface_definition(definition.key) is definition
    assert surface_definition("unknown") is None
    assert not is_surface_key("unknown")


def test_surface_path_fills_placeholders() -> None:
    path = surface_path(
        "artifact",
        workspace_id="ws",
        project_id="pr",
        task_id="tk",
        artifact_id="ar",
    )

    assert path == "/workspaces/ws/projects/pr/tasks/tk/artifacts/ar"
    assert surface_path("board", workspace_id="ws", project_id="pr") == (
        "/workspaces/ws/projects/pr/board"
    )
    assert surface_path("unknown", workspace_id="ws", project_id="pr") is None


def test_registry_matches_frontend_routes() -> None:
    """Маршруты реестра совпадают с клиентским: иначе deep-link откроет другую поверхность."""

    if not FRONTEND_REGISTRY.exists():
        pytest.skip("клиентский реестр поверхностей ещё не создан")

    frontend = _frontend_definitions()

    assert set(frontend) == set(SURFACE_KEYS)
    for definition in SURFACE_DEFINITIONS:
        other = frontend[definition.key]
        assert other["scope"] == definition.scope, definition.key
        assert other["route"] == definition.route, definition.key
        assert other["shell_path"] == definition.shell_path, definition.key
        assert other["read_permission"] == definition.read_permission, definition.key
        assert other["params"] == list(definition.params), definition.key


def test_registry_does_not_import_identity() -> None:
    """Реестр поверхностей не зависит от слоя идентичности: право хранится именем (D1)."""

    tree = ast.parse(Path(surfaces.__file__).read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            modules.add(node.module)

    for module in modules:
        assert not module.startswith("app.identity"), module


def test_event_payloads_carry_no_texts() -> None:
    """В payload событий журнала только идентификаторы, статусы, коды и счётчики (D3)."""

    for definition in OFFICE_DEFINITIONS:
        fields = set(definition.payload_model.model_fields)
        assert not fields & FORBIDDEN_PAYLOAD_FIELDS, definition.type
        assert fields <= ALLOWED_PAYLOAD_FIELDS, definition.type


def test_surface_metrics_carry_no_payload() -> None:
    record_surface_stream_event(event_type="task.status_changed")
    record_surface_queue_item(kind="question", result="shown")

    text = render_metrics()[0].decode("utf-8")

    assert 'surface_stream_events_total{type="task.status_changed"}' in text
    assert 'surface_queue_items_total{kind="question",result="shown"}' in text


def test_surface_span_carries_only_event_type() -> None:
    """Спан доставки содержит тип события и ничего больше: payload в спаны не попадает."""

    configure_tracing(
        Settings(environment="test", otel_enabled=True, otel_service_name="berry-test")
    )
    clear_span_buffer()

    with surface_stream_span(event_type="task.status_changed") as span:
        trace_id = f"{span.get_span_context().trace_id:032x}"
        assert set(getattr(span, "attributes", None) or {}) == {"surface.event_type"}

    records = span_records([trace_id])

    assert records
    assert records[0]["name"] == "surface.stream"
    assert records[0]["attributes"] == {"surface.event_type": "task.status_changed"}
