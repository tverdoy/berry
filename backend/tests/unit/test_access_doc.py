"""Документ docs/ACCESS.md не должен расходиться с policy-слоем."""

from __future__ import annotations

from pathlib import Path

from app.identity.policy import ACTION_SCOPES, Action, role_allows
from app.identity.roles import Role

from tests.unit.test_policy import PHASE_EIGHT_ACTIONS

ACCESS_DOC = Path(__file__).resolve().parents[3] / "docs" / "ACCESS.md"
ROLE_COLUMNS = ("owner", "admin", "member", "viewer")


def _parse_permission_table(text: str) -> dict[str, tuple[dict[str, bool], str]]:
    """Читает таблицу прав: действие -> (роли, scope токена)."""

    table: dict[str, tuple[dict[str, bool], str]] = {}
    for line in text.splitlines():
        if not line.startswith("| `"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 6:
            continue
        action = cells[0].strip("`")
        roles = {role: cells[index + 1] == "✓" for index, role in enumerate(ROLE_COLUMNS)}
        table[action] = (roles, cells[5].strip("`"))
    return table


def test_access_doc_matches_policy_matrix() -> None:
    table = _parse_permission_table(ACCESS_DOC.read_text(encoding="utf-8"))

    assert set(table) == {action.value for action in Action}
    for action in Action:
        roles, scope = table[action.value]
        assert scope == ACTION_SCOPES[action], action
        for role in Role:
            assert roles[role.value] is role_allows(role, action), (action, role)


def test_access_doc_has_no_new_rights() -> None:
    """Таблица прав docs/ACCESS.md не изменилась: новых действий нет (4.1)."""

    table = _parse_permission_table(ACCESS_DOC.read_text(encoding="utf-8"))

    assert set(table) == PHASE_EIGHT_ACTIONS
    assert set(table) == {action.value for action in Action}


def _audit_event_types() -> tuple[str, ...]:
    """Все типы событий класса аудита: identity, agent runtime, тулзы и офис."""

    from app.agent.events import DEFINITIONS as AGENT_DEFINITIONS
    from app.coo.events import DEFINITIONS as COO_DEFINITIONS
    from app.identity.events import DEFINITIONS
    from app.office.events import DEFINITIONS as OFFICE_DEFINITIONS
    from app.tools.events import DEFINITIONS as TOOLS_DEFINITIONS
    from app.workflow.events import DEFINITIONS as WORKFLOW_DEFINITIONS

    definitions = [
        *DEFINITIONS,
        *AGENT_DEFINITIONS,
        *TOOLS_DEFINITIONS,
        *OFFICE_DEFINITIONS,
        *WORKFLOW_DEFINITIONS,
        *COO_DEFINITIONS,
    ]
    return tuple(
        definition.type for definition in definitions if definition.retention_class == "audit"
    )


def test_access_doc_lists_every_audit_event() -> None:
    text = ACCESS_DOC.read_text(encoding="utf-8")
    for event_type in _audit_event_types():
        assert f"`{event_type}`" in text, event_type
