"""Назначение моделей: порядок цепочки, пропуск отключённых, переопределение проекта и роли."""

from __future__ import annotations

import uuid

import pytest
from app.agent import assignments, providers
from app.agent.models import ModelProvider, ProviderModel
from app.core.errors import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

API_KEY = "sk-live-0123456789abcdefghij"
PUBLIC_URL = "https://api.example.com/v1"


async def _provider(
    db_session: AsyncSession, workspace_id: uuid.UUID, name: str = "OpenAI"
) -> ModelProvider:
    return await providers.create_provider(
        db_session,
        workspace_id=workspace_id,
        name=name,
        provider_type="openai_compatible",
        base_url=PUBLIC_URL,
        api_key=API_KEY,
    )


async def _model(
    db_session: AsyncSession, provider: ModelProvider, model_id: str, *, enabled: bool = True
) -> ProviderModel:
    return await providers.create_model(
        db_session,
        provider=provider,
        model_id=model_id,
        display_name=model_id,
        context_window=128000,
        max_output_tokens=4096,
        enabled=enabled,
    )


async def test_chain_keeps_the_given_order(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    first = await _model(db_session, provider, "model-a")
    second = await _model(db_session, provider, "model-b")
    third = await _model(db_session, provider, "model-c")

    change = await assignments.replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=None,
        model_ids=[third.id, first.id, second.id],
    )

    chain = await assignments.list_chain(db_session, assignment=change.assignment)
    assert [model.id for model in chain] == [third.id, first.id, second.id]
    assert change.previous_model_ids == []
    assert change.new_model_ids == [third.id, first.id, second.id]


async def test_replace_chain_reports_previous_chain(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    first = await _model(db_session, provider, "model-a")
    second = await _model(db_session, provider, "model-b")
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=None, model_ids=[first.id]
    )

    change = await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=None, model_ids=[second.id]
    )

    assert change.previous_model_ids == [first.id]
    assert change.new_model_ids == [second.id]
    chain = await assignments.list_chain(db_session, assignment=change.assignment)
    assert [model.id for model in chain] == [second.id]


async def test_disabled_model_is_skipped(db_session: AsyncSession, workspace_id: uuid.UUID) -> None:
    provider = await _provider(db_session, workspace_id)
    disabled = await _model(db_session, provider, "model-a", enabled=False)
    enabled = await _model(db_session, provider, "model-b")
    await assignments.replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=None,
        model_ids=[disabled.id, enabled.id],
    )

    resolved = await assignments.resolve_chain(
        db_session, workspace_id=workspace_id, project_id=None
    )

    assert [item.model.id for item in resolved] == [enabled.id]


async def test_disabled_provider_is_skipped(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    active = await _provider(db_session, workspace_id, name="Active")
    disabled = await _provider(db_session, workspace_id, name="Disabled")
    await providers.update_provider(db_session, provider=disabled, enabled=False)
    active_model = await _model(db_session, active, "model-a")
    disabled_model = await _model(db_session, disabled, "model-b")
    await assignments.replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=None,
        model_ids=[disabled_model.id, active_model.id],
    )

    resolved = await assignments.resolve_chain(
        db_session, workspace_id=workspace_id, project_id=None
    )

    assert [item.model.id for item in resolved] == [active_model.id]
    assert resolved[0].provider.id == active.id


async def test_project_assignment_overrides_workspace(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    workspace_model = await _model(db_session, provider, "model-a")
    project_model = await _model(db_session, provider, "model-b")
    await assignments.replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=None,
        model_ids=[workspace_model.id],
    )
    await assignments.replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        model_ids=[project_model.id],
    )

    in_project = await assignments.resolve_chain(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    in_workspace = await assignments.resolve_chain(
        db_session, workspace_id=workspace_id, project_id=None
    )

    assert [item.model.id for item in in_project] == [project_model.id]
    assert [item.model.id for item in in_workspace] == [workspace_model.id]


async def test_project_without_assignment_falls_back_to_workspace(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    model = await _model(db_session, provider, "model-a")
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=None, model_ids=[model.id]
    )

    resolved = await assignments.resolve_chain(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    assert [item.model.id for item in resolved] == [model.id]


async def test_chain_longer_than_five_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    models = [await _model(db_session, provider, f"model-{index}") for index in range(6)]

    with pytest.raises(ValidationError, match="длиннее"):
        await assignments.replace_chain(
            db_session,
            workspace_id=workspace_id,
            project_id=None,
            model_ids=[model.id for model in models],
        )


async def test_empty_chain_is_rejected(db_session: AsyncSession, workspace_id: uuid.UUID) -> None:
    with pytest.raises(ValidationError, match="хотя бы одну"):
        await assignments.replace_chain(
            db_session, workspace_id=workspace_id, project_id=None, model_ids=[]
        )


async def test_duplicate_model_in_chain_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    model = await _model(db_session, provider, "model-a")

    with pytest.raises(ValidationError, match="повторяться"):
        await assignments.replace_chain(
            db_session,
            workspace_id=workspace_id,
            project_id=None,
            model_ids=[model.id, model.id],
        )


async def test_model_of_another_workspace_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    model = await _model(db_session, provider, "model-a")

    with pytest.raises(ValidationError, match="принадлежат workspace"):
        await assignments.replace_chain(
            db_session,
            workspace_id=uuid.uuid4(),
            project_id=None,
            model_ids=[model.id],
        )


async def test_resolution_without_assignment_is_empty(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    assert (
        await assignments.resolve_chain(db_session, workspace_id=workspace_id, project_id=None)
        == []
    )


async def test_role_assignment_overrides_project(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    workspace_model = await _model(db_session, provider, "model-a")
    project_model = await _model(db_session, provider, "model-b")
    role_model = await _model(db_session, provider, "model-c")
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=None, model_ids=[workspace_model.id]
    )
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=project_id, model_ids=[project_model.id]
    )

    change = await assignments.replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        model_ids=[role_model.id],
        role_key="developer",
    )

    assert change.assignment.scope == "role"
    assert change.assignment.role_key == "developer"
    assert change.previous_model_ids == []

    resolved = await assignments.resolve_chain(
        db_session, workspace_id=workspace_id, project_id=project_id, role_key="developer"
    )
    assert [item.model.id for item in resolved] == [role_model.id]


async def test_role_without_assignment_falls_back_to_project(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    workspace_model = await _model(db_session, provider, "model-a")
    project_model = await _model(db_session, provider, "model-b")
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=None, model_ids=[workspace_model.id]
    )
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=project_id, model_ids=[project_model.id]
    )

    resolved = await assignments.resolve_chain(
        db_session, workspace_id=workspace_id, project_id=project_id, role_key="analyst"
    )

    assert [item.model.id for item in resolved] == [project_model.id]


async def test_role_without_assignment_falls_back_to_workspace(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    workspace_model = await _model(db_session, provider, "model-a")
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=None, model_ids=[workspace_model.id]
    )

    resolved = await assignments.resolve_chain(
        db_session, workspace_id=workspace_id, project_id=project_id, role_key="tester"
    )

    assert [item.model.id for item in resolved] == [workspace_model.id]


async def test_role_assignment_keeps_project_and_workspace_chains(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    workspace_model = await _model(db_session, provider, "model-a")
    project_model = await _model(db_session, provider, "model-b")
    role_model = await _model(db_session, provider, "model-c")
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=None, model_ids=[workspace_model.id]
    )
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=project_id, model_ids=[project_model.id]
    )
    await assignments.replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        model_ids=[role_model.id],
        role_key="ceo",
    )

    project_assignment = await assignments.find_assignment(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    workspace_assignment = await assignments.find_assignment(
        db_session, workspace_id=workspace_id, project_id=None
    )
    role_assignment = await assignments.find_assignment(
        db_session, workspace_id=workspace_id, project_id=project_id, role_key="ceo"
    )

    assert project_assignment is not None
    assert project_assignment.scope == "project"
    assert workspace_assignment is not None
    assert workspace_assignment.scope == "workspace"
    assert role_assignment is not None
    assert role_assignment.scope == "role"
    project_chain = await assignments.list_chain(db_session, assignment=project_assignment)
    workspace_chain = await assignments.list_chain(db_session, assignment=workspace_assignment)
    assert [model.id for model in project_chain] == [project_model.id]
    assert [model.id for model in workspace_chain] == [workspace_model.id]


async def test_project_chain_does_not_see_role_assignment(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    workspace_model = await _model(db_session, provider, "model-a")
    role_model = await _model(db_session, provider, "model-b")
    await assignments.replace_chain(
        db_session, workspace_id=workspace_id, project_id=None, model_ids=[workspace_model.id]
    )
    await assignments.replace_chain(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        model_ids=[role_model.id],
        role_key="developer",
    )

    resolved = await assignments.resolve_chain(
        db_session, workspace_id=workspace_id, project_id=project_id
    )

    assert [item.model.id for item in resolved] == [workspace_model.id]


async def test_role_assignment_requires_project(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    model = await _model(db_session, provider, "model-a")

    with pytest.raises(ValidationError, match="требует проекта"):
        await assignments.replace_chain(
            db_session,
            workspace_id=workspace_id,
            project_id=None,
            model_ids=[model.id],
            role_key="developer",
        )


async def test_role_chain_rejects_model_of_another_workspace(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    provider = await _provider(db_session, workspace_id)
    model = await _model(db_session, provider, "model-a")

    with pytest.raises(ValidationError, match="принадлежат workspace"):
        await assignments.replace_chain(
            db_session,
            workspace_id=uuid.uuid4(),
            project_id=project_id,
            model_ids=[model.id],
            role_key="developer",
        )
