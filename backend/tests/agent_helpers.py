"""Помощники тестов agent loop: сценарные адаптеры, фабрика и сборка хода в БД."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.agent.adapters import AdapterConfig, BaseAdapter, ModelEvent, ModelRequest
from app.agent.assignments import ResolvedModel, replace_chain
from app.agent.messages import add_message
from app.agent.models import (
    AgentMessage,
    AgentStreamEvent,
    AgentTurn,
    ModelProvider,
    ProviderModel,
)
from app.agent.providers import create_model, create_provider, provider_v2_aad
from app.agent.sessions import create_session
from app.agent.turns import send_message
from app.core.crypto import encrypt_secret
from app.events.models import Event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

TEST_API_KEY = "sk-test-key"


@dataclass(frozen=True, slots=True)
class Pause:
    """Пауза перед следующим шагом сценария."""

    seconds: float


@dataclass(frozen=True, slots=True)
class Fail:
    """Отказ адаптера: исключение поднимается из потока."""

    error: BaseException


Step = ModelEvent | Pause | Fail
EventHook = Callable[[int], Awaitable[None]]


class ScriptedAdapter(BaseAdapter):
    """Адаптер с заданным сценарием: события, паузы и отказы по вызовам.

    Каждый вызов `stream` берёт свой сценарий: последний повторяется, если вызовов больше.
    """

    def __init__(self, *scripts: Sequence[Step], on_event: EventHook | None = None) -> None:
        super().__init__(
            AdapterConfig(
                base_url="https://api.example.com/v1",
                api_key=TEST_API_KEY,
                timeout_seconds=5,
            )
        )
        self.scripts = [list(script) for script in scripts]
        self.on_event = on_event
        self.requests: list[ModelRequest] = []

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        self.requests.append(request)
        index = len(self.requests) - 1
        script = self.scripts[min(index, len(self.scripts) - 1)]
        for step_index, step in enumerate(script):
            if self.on_event is not None:
                await self.on_event(step_index)
            if isinstance(step, Pause):
                await asyncio.sleep(step.seconds)
                continue
            if isinstance(step, Fail):
                raise step.error
            yield step


@dataclass(slots=True)
class RecordingFactory:
    """Фабрика адаптеров: запоминает параметры вызова и отдаёт сценарий по base URL."""

    adapters: dict[str, ScriptedAdapter]
    calls: list[dict[str, object]] = field(default_factory=list)

    def __call__(
        self,
        provider_type: str,
        *,
        base_url: str,
        api_key: str,
        timeout_seconds: float,
        **_extra: Any,
    ) -> BaseAdapter:
        self.calls.append(
            {
                "provider_type": provider_type,
                "base_url": base_url,
                "api_key": api_key,
                "timeout_seconds": timeout_seconds,
            }
        )
        adapter = self.adapters.get(base_url)
        if adapter is None:
            raise AssertionError(f"Нет сценария для {base_url}")
        return adapter


def resolved_model(
    *,
    base_url: str = "https://api.example.com/v1",
    model_id: str = "gpt-4o-mini",
    provider_type: str = "openai_compatible",
    context_window: int = 100_000,
    max_output_tokens: int = 4096,
    supports_streaming: bool = True,
    supports_tools: bool = False,
    supports_prompt_caching: bool = False,
    input_price: Decimal | None = None,
    output_price: Decimal | None = None,
    cached_price: Decimal | None = None,
) -> ResolvedModel:
    """Модель с провайдером без БД: для unit-тестов вызова модели и стоимости."""

    provider_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    provider = ModelProvider(
        id=provider_id,
        workspace_id=workspace_id,
        name="Test",
        type=provider_type,
        base_url=base_url,
        encrypted_key=encrypt_secret(
            TEST_API_KEY, aad=provider_v2_aad(workspace_id=workspace_id, provider_id=provider_id)
        ),
        key_mask="…-key",
        enabled=True,
    )
    model = ProviderModel(
        id=uuid.uuid4(),
        provider_id=provider_id,
        model_id=model_id,
        display_name=model_id,
        supports_streaming=supports_streaming,
        supports_tools=supports_tools,
        supports_images=False,
        supports_prompt_caching=supports_prompt_caching,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        input_price_per_million=input_price,
        output_price_per_million=output_price,
        cached_price_per_million=cached_price,
        currency="USD",
        enabled=True,
    )
    return ResolvedModel(model=model, provider=provider)


@dataclass(frozen=True, slots=True)
class ModelSpec:
    """Параметры модели для сборки хода в БД."""

    base_url: str
    model_id: str = "gpt-4o-mini"
    context_window: int = 100_000
    max_output_tokens: int = 4096
    supports_streaming: bool = True
    supports_tools: bool = False
    supports_prompt_caching: bool = False
    input_price: Decimal | None = None
    output_price: Decimal | None = None
    cached_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class TurnSetup:
    """Ход, подготовленный к исполнению: сессия, ход, задача и модели цепочки."""

    session_id: uuid.UUID
    turn_id: uuid.UUID
    job_id: uuid.UUID
    model_ids: list[uuid.UUID]


async def _create_chain(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    models: Sequence[ModelSpec],
    api_key: str = TEST_API_KEY,
) -> list[uuid.UUID]:
    """Создаёт провайдеров, модели и назначение цепочки на workspace."""

    model_ids: list[uuid.UUID] = []
    for index, spec in enumerate(models):
        provider = await create_provider(
            db_session,
            workspace_id=workspace_id,
            name=f"Provider {index}",
            provider_type="openai_compatible",
            base_url=spec.base_url,
            api_key=api_key,
        )
        model = await create_model(
            db_session,
            provider=provider,
            model_id=spec.model_id,
            display_name=spec.model_id,
            context_window=spec.context_window,
            max_output_tokens=spec.max_output_tokens,
            supports_streaming=spec.supports_streaming,
            supports_tools=spec.supports_tools,
            supports_prompt_caching=spec.supports_prompt_caching,
            input_price_per_million=spec.input_price,
            output_price_per_million=spec.output_price,
            cached_price_per_million=spec.cached_price,
        )
        model_ids.append(model.id)
    await replace_chain(db_session, workspace_id=workspace_id, project_id=None, model_ids=model_ids)
    return model_ids


async def seed_model_chain(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    models: Sequence[ModelSpec],
    api_key: str = TEST_API_KEY,
) -> list[uuid.UUID]:
    """Провайдеры, модели и назначение цепочки на workspace: без них ход не создаётся."""

    return await _create_chain(
        db_session, workspace_id=workspace_id, models=models, api_key=api_key
    )


async def _add_turn(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    model_ids: list[uuid.UUID],
    content: str,
    history: Sequence[tuple[str, str]],
) -> TurnSetup:
    """Создаёт сессию с историей и ход в очереди `agent`."""

    agent_session = await create_session(
        db_session, workspace_id=workspace_id, project_id=project_id, created_by=None
    )
    for role, text in history:
        await add_message(db_session, agent_session=agent_session, role=role, content=text)
    result = await send_message(db_session, agent_session=agent_session, content=content)
    turn = result.turn
    if turn.job_id is None:
        raise AssertionError("Ход создан без задачи в очереди")
    return TurnSetup(
        session_id=agent_session.id,
        turn_id=turn.id,
        job_id=turn.job_id,
        model_ids=model_ids,
    )


async def prepare_turn(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    models: Sequence[ModelSpec],
    content: str = "Привет",
    history: Sequence[tuple[str, str]] = (),
    api_key: str = TEST_API_KEY,
) -> TurnSetup:
    """Создаёт провайдеров, модели, назначение, сессию, историю и ход в очереди."""

    model_ids = await _create_chain(
        db_session, workspace_id=workspace_id, models=models, api_key=api_key
    )
    setup = await _add_turn(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        model_ids=model_ids,
        content=content,
        history=history,
    )
    await db_session.commit()
    return setup


async def prepare_turns(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    models: Sequence[ModelSpec],
    count: int,
    content: str = "Привет",
    history: Sequence[tuple[str, str]] = (),
    api_key: str = TEST_API_KEY,
) -> list[TurnSetup]:
    """Готовит несколько ходов: у каждого своя сессия на общей цепочке моделей."""

    model_ids = await _create_chain(
        db_session, workspace_id=workspace_id, models=models, api_key=api_key
    )
    setups = [
        await _add_turn(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            model_ids=model_ids,
            content=f"{content} {index}",
            history=history,
        )
        for index in range(count)
    ]
    await db_session.commit()
    return setups


async def read_turn(db_session: AsyncSession, turn_id: uuid.UUID) -> AgentTurn:
    db_session.expire_all()
    turn = await db_session.get(AgentTurn, turn_id)
    if turn is None:
        raise AssertionError("Ход не найден")
    return turn


async def read_messages(db_session: AsyncSession, session_id: uuid.UUID) -> list[AgentMessage]:
    db_session.expire_all()
    result = await db_session.execute(
        select(AgentMessage).where(AgentMessage.session_id == session_id).order_by(AgentMessage.seq)
    )
    return list(result.scalars().all())


async def read_stream_events(
    db_session: AsyncSession, session_id: uuid.UUID
) -> list[AgentStreamEvent]:
    db_session.expire_all()
    result = await db_session.execute(
        select(AgentStreamEvent)
        .where(AgentStreamEvent.session_id == session_id)
        .order_by(AgentStreamEvent.seq)
    )
    return list(result.scalars().all())


async def read_journal(db_session: AsyncSession, *, event_type: str | None = None) -> list[Event]:
    db_session.expire_all()
    stmt = select(Event).order_by(Event.seq)
    if event_type is not None:
        stmt = stmt.where(Event.type == event_type)
    return list((await db_session.execute(stmt)).scalars().all())


def stream_text(events: Sequence[AgentStreamEvent]) -> str:
    """Текст ответа: конкатенация фрагментов потока."""

    return "".join(str(event.data.get("text") or "") for event in events)
