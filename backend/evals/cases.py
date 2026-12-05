"""Сценарии eval-набора: инварианты рантайма, которые проверяются на провайдере."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    MESSAGE_ROLE_USER,
    STREAM_DELTA,
    STREAM_TURN_CANCELLED,
    STREAM_TURN_COMPLETED,
    STREAM_TURN_STARTED,
    TURN_CANCELLED,
    TURN_FAILED,
    TURN_SUCCEEDED,
    AgentTurn,
)
from app.agent.runtime import execute_turn
from app.agent.turns import request_cancel
from app.core.config import get_settings
from app.core.db import session_scope

from evals.harness import EvalModel, EvalTurn, Harness

Check = Callable[[Harness], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Case:
    """Сценарий eval-набора: имя, описание, проверка и зависимость от фиктивного провайдера."""

    name: str
    description: str
    check: Check
    fake_only: bool = False


def _expect(condition: object, message: str) -> None:
    """Явная проверка инварианта: assert вне тестов запрещён линтером."""

    if not condition:
        raise AssertionError(message)


def _stream_text(events: list[object]) -> str:
    """Текст ответа: конкатенация фрагментов потока."""

    parts: list[str] = []
    for event in events:
        if getattr(event, "type", None) == STREAM_DELTA:
            data = getattr(event, "data", {})
            parts.append(str(data.get("text") or ""))
    return "".join(parts)


async def _run(turn: EvalTurn) -> str:
    return await execute_turn(turn_id=turn.turn_id, job_id=turn.job_id)


async def _wait_first_delta(harness: Harness, session_id: uuid.UUID) -> None:
    """Ждёт первый фрагмент потока: после него отмена уже имеет смысл."""

    for _ in range(200):
        events = await harness.stream_events(session_id)
        if any(getattr(event, "type", None) == STREAM_DELTA for event in events):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("Поток не отдал ни одного фрагмента")


async def stream_matches_message(harness: Harness) -> None:
    """Текст сообщения ассистента равен конкатенации фрагментов, seq идёт подряд."""

    turn = await harness.prepare_turn(
        models=[EvalModel(model_id=harness.profile.model_id)],
        content="Проверка потока",
    )
    _expect(await _run(turn) == TURN_SUCCEEDED, "Ход завершился не успехом")

    events = await harness.stream_events(turn.session_id)
    _expect(
        [event.seq for event in events] == list(range(1, len(events) + 1)),
        "Нумерация событий потока прерывается",
    )
    _expect(events[0].type == STREAM_TURN_STARTED, "Поток начинается не с turn_started")
    _expect(events[-1].type == STREAM_TURN_COMPLETED, "Поток не завершён turn_completed")
    text = _stream_text(list(events))
    _expect(bool(text), "Поток не отдал текста")

    messages = await harness.messages(turn.session_id)
    _expect(messages[-1].role == MESSAGE_ROLE_ASSISTANT, "Нет сообщения ассистента")
    _expect(messages[-1].content == text, "Текст сообщения отличается от потока")


async def usage_and_cost_recorded(harness: Harness) -> None:
    """Токены и стоимость вызова записаны, текст сообщений в событие не попадает."""

    content = "Сколько токенов потрачено?"
    turn = await harness.prepare_turn(models=[harness.priced_model()], content=content)
    _expect(await _run(turn) == TURN_SUCCEEDED, "Ход завершился не успехом")

    usage = await harness.usage(turn.session_id)
    _expect(len(usage) == 1, f"Записей расхода: {len(usage)}, ожидалась одна")
    _expect(usage[0].input_tokens > 0, "Входные токены не записаны")
    _expect(usage[0].output_tokens > 0, "Выходные токены не записаны")
    _expect(usage[0].cost is not None and usage[0].cost > 0, "Стоимость не рассчитана")
    _expect(usage[0].currency == "USD", f"Валюта: {usage[0].currency}, ожидалась USD")

    recorded = [event for event in await harness.events() if event.type == "agent.usage_recorded"]
    _expect(len(recorded) == 1, f"Событий расхода: {len(recorded)}, ожидалось одно")
    _expect(content not in str(recorded[0].payload), "Текст сообщения попал в событие")


async def fallback_before_first_chunk(harness: Harness) -> None:
    """Отказ первой модели до первого фрагмента переводит ход на следующую."""

    turn = await harness.prepare_turn(
        models=[
            EvalModel(model_id="fake-fail-unavailable"),
            EvalModel(model_id=harness.profile.model_id),
        ],
        content="Отказ первой модели",
    )
    _expect(await _run(turn) == TURN_SUCCEEDED, "Ход не перешёл на следующую модель")

    row = await harness.turn(turn.turn_id)
    results = [attempt["result"] for attempt in row.attempts]
    _expect(results == ["error", "success"], f"Результаты попыток: {results}")
    _expect(
        row.attempts[0]["error_code"] == "provider_unavailable",
        f"Код отказа первой модели: {row.attempts[0]['error_code']}",
    )
    _expect(
        row.attempts[1]["model_identifier"] == harness.profile.model_id,
        "Вторая попытка выполнена не на следующей модели цепочки",
    )

    messages = await harness.messages(turn.session_id)
    _expect(messages[-1].role == MESSAGE_ROLE_ASSISTANT, "Нет сообщения ассистента")


async def failure_after_first_chunk_keeps_partial(harness: Harness) -> None:
    """Отказ после первого фрагмента не меняет модель и сохраняет полученный текст."""

    turn = await harness.prepare_turn(
        models=[
            EvalModel(model_id="fake-fail-after-first-chunk"),
            EvalModel(model_id=harness.profile.model_id),
        ],
        content="Отказ после первого фрагмента",
    )
    _expect(await _run(turn) == TURN_FAILED, "Ход не завершился отказом")

    row = await harness.turn(turn.turn_id)
    _expect(
        row.error_code == "provider_protocol",
        f"Код отказа: {row.error_code}, ожидался provider_protocol",
    )
    _expect(len(row.attempts) == 1, f"Попыток: {len(row.attempts)}, ожидалась одна")

    events = await harness.stream_events(turn.session_id)
    text = _stream_text(list(events))
    _expect(bool(text), "Частичный текст не сохранён в потоке")
    messages = await harness.messages(turn.session_id)
    _expect(messages[-1].role == MESSAGE_ROLE_ASSISTANT, "Нет сообщения ассистента")
    _expect(messages[-1].content == text, "Частичный текст не сохранён в сообщении")


async def exhausted_chain_fails_turn(harness: Harness) -> None:
    """Исчерпанная цепочка завершает ход отказом со всеми попытками."""

    turn = await harness.prepare_turn(
        models=[
            EvalModel(model_id="fake-fail-auth"),
            EvalModel(model_id="fake-fail-rate-limited"),
        ],
        content="Отказ всех моделей",
    )
    _expect(await _run(turn) == TURN_FAILED, "Ход не завершился отказом")

    row = await harness.turn(turn.turn_id)
    _expect(
        row.error_code == "provider_rate_limited",
        f"Код отказа: {row.error_code}, ожидался provider_rate_limited",
    )
    codes = [attempt["error_code"] for attempt in row.attempts]
    _expect(
        codes == ["provider_auth", "provider_rate_limited"],
        f"Коды попыток: {codes}",
    )

    messages = await harness.messages(turn.session_id)
    roles = [item.role for item in messages]
    _expect(roles == [MESSAGE_ROLE_USER], f"Роли сообщений: {roles}")


async def cancel_keeps_partial_text(harness: Harness) -> None:
    """Отмена во время потока останавливает вызов и сохраняет частичный ответ."""

    turn = await harness.prepare_turn(
        models=[EvalModel(model_id=harness.profile.model_id)],
        content="Отмена на середине потока [chunks:60]",
    )
    task = asyncio.create_task(_run(turn))
    try:
        await _wait_first_delta(harness, turn.session_id)
        async with session_scope() as session:
            row = await session.get(AgentTurn, turn.turn_id)
            if row is None:
                raise AssertionError("Ход не найден")
            await request_cancel(session, turn=row)
    finally:
        result = await task

    _expect(result == TURN_CANCELLED, f"Ход завершился со статусом {result}")

    events = await harness.stream_events(turn.session_id)
    _expect(events[-1].type == STREAM_TURN_CANCELLED, "Поток не завершён turn_cancelled")
    text = _stream_text(list(events))
    _expect(bool(text), "Частичный текст не сохранён в потоке")
    messages = await harness.messages(turn.session_id)
    _expect(messages[-1].role == MESSAGE_ROLE_ASSISTANT, "Нет сообщения ассистента")
    _expect(messages[-1].content == text, "Частичный текст не сохранён в сообщении")


async def unexpected_tool_call_fails_turn(harness: Harness) -> None:
    """Вызов тулза при пустом реестре завершает ход отказом."""

    turn = await harness.prepare_turn(
        models=[EvalModel(model_id="fake-tool-call", supports_tools=True)],
        content="Вызов тулза",
    )
    _expect(await _run(turn) == TURN_FAILED, "Ход не завершился отказом")

    row = await harness.turn(turn.turn_id)
    _expect(
        row.error_code == "unexpected_tool_call",
        f"Код отказа: {row.error_code}, ожидался unexpected_tool_call",
    )


async def provider_timeout_fails_turn(harness: Harness) -> None:
    """Таймаут провайдера завершает ход отказом с кодом причины."""

    turn = await harness.prepare_turn(
        models=[EvalModel(model_id=harness.profile.model_id)],
        content="Таймаут провайдера [delay:5]",
    )
    settings = get_settings()
    previous = settings.agent_provider_timeout_seconds
    settings.agent_provider_timeout_seconds = 1.0
    try:
        result = await _run(turn)
    finally:
        settings.agent_provider_timeout_seconds = previous

    _expect(result == TURN_FAILED, f"Ход завершился со статусом {result}")

    row = await harness.turn(turn.turn_id)
    _expect(
        row.error_code == "provider_timeout",
        f"Код отказа: {row.error_code}, ожидался provider_timeout",
    )
    messages = await harness.messages(turn.session_id)
    _expect(
        all(item.role != MESSAGE_ROLE_ASSISTANT for item in messages),
        "При таймауте появилось сообщение ассистента",
    )


async def compaction_creates_summary(harness: Harness) -> None:
    """Сжатие истории создаёт summary, не теряя сообщений."""

    history = [
        (MESSAGE_ROLE_USER if index % 2 == 0 else MESSAGE_ROLE_ASSISTANT, "x" * 200)
        for index in range(8)
    ]
    turn = await harness.prepare_turn(
        models=[EvalModel(model_id=harness.profile.model_id, context_window=400)],
        content="Что дальше?",
        history=history,
    )
    _expect(await _run(turn) == TURN_SUCCEEDED, "Ход завершился не успехом")

    messages = await harness.messages(turn.session_id)
    summaries = [item for item in messages if item.role == MESSAGE_ROLE_SUMMARY]
    _expect(len(summaries) == 1, f"Summary-сообщений: {len(summaries)}, ожидалось одно")
    _expect(summaries[0].covers_through_seq == 3, "Summary покрывает не ту границу истории")
    # Сжатие не удаляет историю: 8 сообщений, новое сообщение, summary и ответ.
    _expect(len(messages) == 11, f"Сообщений: {len(messages)}, ожидалось 11")

    compacted = [
        event for event in await harness.events() if event.type == "agent.context_compacted"
    ]
    _expect(len(compacted) == 1, f"Событий сжатия: {len(compacted)}, ожидалось одно")


async def secrets_stay_out_of_events(harness: Harness) -> None:
    """Ключ провайдера шифруется at rest и не попадает в события."""

    turn = await harness.prepare_turn(
        models=[harness.priced_model()],
        content="Проверка секретов",
    )
    _expect(await _run(turn) == TURN_SUCCEEDED, "Ход завершился не успехом")

    key = harness.profile.api_key
    _expect(bool(key), "У провайдера прогона нет ключа")
    events = await harness.events()
    _expect(bool(events), "В event log нет событий прогона")
    _expect(
        all(key not in str(event.payload) for event in events),
        "Ключ провайдера попал в событие",
    )
    for provider in await harness.providers():
        _expect(key not in provider.encrypted_key, "Ключ провайдера хранится в открытом виде")


CASES: tuple[Case, ...] = (
    Case(
        "stream_matches_message",
        "текст сообщения равен конкатенации фрагментов потока",
        stream_matches_message,
    ),
    Case(
        "usage_and_cost_recorded",
        "токены и стоимость вызова записаны",
        usage_and_cost_recorded,
    ),
    Case(
        "fallback_before_first_chunk",
        "отказ до первого фрагмента переводит ход на следующую модель",
        fallback_before_first_chunk,
        fake_only=True,
    ),
    Case(
        "failure_after_first_chunk_keeps_partial",
        "отказ после первого фрагмента не меняет модель и сохраняет текст",
        failure_after_first_chunk_keeps_partial,
        fake_only=True,
    ),
    Case(
        "exhausted_chain_fails_turn",
        "исчерпанная цепочка завершает ход отказом со всеми попытками",
        exhausted_chain_fails_turn,
        fake_only=True,
    ),
    Case(
        "cancel_keeps_partial_text",
        "отмена сохраняет частичный ответ",
        cancel_keeps_partial_text,
        fake_only=True,
    ),
    Case(
        "unexpected_tool_call_fails_turn",
        "вызов тулза без реестра завершает ход отказом",
        unexpected_tool_call_fails_turn,
        fake_only=True,
    ),
    Case(
        "provider_timeout_fails_turn",
        "таймаут провайдера завершает ход отказом",
        provider_timeout_fails_turn,
        fake_only=True,
    ),
    Case(
        "compaction_creates_summary",
        "сжатие истории создаёт summary и не теряет сообщения",
        compaction_creates_summary,
    ),
    Case(
        "secrets_stay_out_of_events",
        "ключ провайдера не попадает в события и шифруется at rest",
        secrets_stay_out_of_events,
    ),
)
