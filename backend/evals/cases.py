"""Сценарии eval-набора: инварианты рантайма, которые проверяются на провайдере."""

from __future__ import annotations

import asyncio
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    MESSAGE_ROLE_TOOL,
    MESSAGE_ROLE_USER,
    STREAM_DELTA,
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_TOOL_CALL_STARTED,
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
from app.core.config import Settings, get_settings
from app.core.db import session_scope
from app.office.approvals import DECISION_APPROVE, DECISION_DENY
from app.office.events import (
    APPROVAL_APPROVED as EVENT_APPROVAL_APPROVED,
)
from app.office.events import (
    APPROVAL_DENIED as EVENT_APPROVAL_DENIED,
)
from app.office.events import (
    APPROVAL_REQUESTED as EVENT_APPROVAL_REQUESTED,
)
from app.office.roles import ROLE_DEVELOPER
from app.tools.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    SANDBOX_STOPPED,
    TOOL_CALL_DENIED,
    TOOL_CALL_SUCCEEDED,
    TOOL_KIND_MCP,
)
from app.tools.events import (
    SANDBOX_RUN_STARTED,
    SANDBOX_RUN_STOPPED,
    TOOL_CALL_COMPLETED,
    TOOL_CALL_STARTED,
)
from app.tools.wiring import REASON_TURN_FINISHED, turn_wiring

from evals.harness import (
    EVAL_MCP_TOKEN,
    EvalModel,
    EvalSandboxDriver,
    EvalTurn,
    Harness,
)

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


@contextmanager
def _sandbox_root() -> Iterator[Path]:
    """Каталог песочниц сценария: свой на каждый прогон, удаляется вместе с ним."""

    with tempfile.TemporaryDirectory(prefix="berry-eval-") as root:
        yield Path(root) / "sandbox"


async def _run_with_tools(turn: EvalTurn, *, driver: EvalSandboxDriver, sandbox_root: Path) -> str:
    """Ход со сборкой тулзов: фиктивный драйвер песочницы, реестр и сервисы (D1, D3, D5)."""

    settings = Settings(
        sandbox_root=str(sandbox_root),
        sandbox_image="alpine:3.20",
        agent_approval_poll_seconds=0.05,
    )
    async with turn_wiring(turn_id=turn.turn_id, driver=driver, settings=settings) as wiring:
        if wiring is None:
            raise AssertionError("Сборка хода не собрана")
        return await execute_turn(
            turn_id=turn.turn_id,
            job_id=turn.job_id,
            registry=wiring.registry,
            executor_factory=wiring.executor_factory,
        )


def _tool_model(harness: Harness) -> EvalModel:
    """Модель прогона с поддержкой вызовов тулзов."""

    return EvalModel(model_id=harness.profile.model_id, supports_tools=True)


async def tool_call_runs_in_sandbox_and_is_recorded(harness: Harness) -> None:
    """Вызов тулза исполняется в песочнице хода, пишется в состояние и события (D2, D3, D5).

    Файловые тулзы доступны ходу роли `developer`: у основной сессии ассистента их нет (D4).
    """

    turn = await harness.prepare_turn(
        models=[_tool_model(harness)],
        role_key=ROLE_DEVELOPER,
        content=(
            'Запиши и прочитай файл <tool>fs_write {"path": "note.txt", "content": "привет"}'
            '</tool><tool>fs_read {"path": "note.txt"}</tool>'
        ),
    )
    driver = EvalSandboxDriver()
    with _sandbox_root() as root:
        result = await _run_with_tools(turn, driver=driver, sandbox_root=root)
    _expect(result == TURN_SUCCEEDED, f"Ход завершился со статусом {result}")

    calls = await harness.tool_calls(turn.session_id)
    _expect(
        [(call.name, call.status) for call in calls]
        == [("fs_write", TOOL_CALL_SUCCEEDED), ("fs_read", TOOL_CALL_SUCCEEDED)],
        f"Вызовы тулзов: {[(call.name, call.status) for call in calls]}",
    )
    _expect(calls[1].result == "привет", f"Результат чтения: {calls[1].result}")

    events = await harness.stream_events(turn.session_id)
    types = [event.type for event in events]
    _expect(
        types.count(STREAM_TOOL_CALL_STARTED) == 2,
        f"Событий начала вызова: {types.count(STREAM_TOOL_CALL_STARTED)}",
    )
    _expect(
        types.count(STREAM_TOOL_CALL_COMPLETED) == 2,
        f"Событий завершения вызова: {types.count(STREAM_TOOL_CALL_COMPLETED)}",
    )
    messages = await harness.messages(turn.session_id)
    _expect(
        any(item.role == MESSAGE_ROLE_TOOL for item in messages),
        "В истории нет сообщения с результатами тулзов",
    )

    runs = await harness.sandbox_runs()
    _expect(len(runs) == 1, f"Песочниц хода: {len(runs)}, ожидалась одна")
    _expect(runs[0].status == SANDBOX_STOPPED, f"Статус песочницы: {runs[0].status}")
    _expect(
        runs[0].reason == REASON_TURN_FINISHED,
        f"Причина остановки: {runs[0].reason}",
    )
    _expect(runs[0].turn_id == turn.turn_id, "Песочница принадлежит чужому ходу")
    _expect(
        driver.stopped == [runs[0].container_name],
        f"Остановленные контейнеры: {driver.stopped}",
    )

    journal = await harness.events()
    journal_types = [event.type for event in journal]
    _expect(journal_types.count(SANDBOX_RUN_STARTED) == 1, "Нет события запуска песочницы")
    _expect(journal_types.count(SANDBOX_RUN_STOPPED) == 1, "Нет события остановки песочницы")
    _expect(journal_types.count(TOOL_CALL_STARTED) == 2, "Нет событий начала вызова")
    _expect(journal_types.count(TOOL_CALL_COMPLETED) == 2, "Нет событий завершения вызова")
    _expect(
        all("привет" not in str(event.payload) for event in journal),
        "Содержимое файла попало в событие",
    )


async def approval_approved_runs_command(harness: Harness) -> None:
    """Команда исполняется только после подтверждения человеком (D3, D4).

    Команды доступны ходу роли `developer`: у основной сессии ассистента их нет (D4).
    """

    turn = await harness.prepare_turn(
        models=[_tool_model(harness)],
        role_key=ROLE_DEVELOPER,
        content='Выполни команду <tool>shell_exec {"command": "echo eval"}</tool>',
    )
    driver = EvalSandboxDriver()
    with _sandbox_root() as root:
        running = asyncio.create_task(_run_with_tools(turn, driver=driver, sandbox_root=root))
        decided = await harness.decide_pending(turn.turn_id, DECISION_APPROVE)
        result = await running
    _expect(decided == 1, f"Решений по запросам: {decided}, ожидалось одно")
    _expect(result == TURN_SUCCEEDED, f"Ход завершился со статусом {result}")

    calls = await harness.tool_calls(turn.session_id)
    _expect(
        [(call.name, call.status) for call in calls] == [("shell_exec", TOOL_CALL_SUCCEEDED)],
        f"Вызовы тулзов: {[(call.name, call.status) for call in calls]}",
    )
    _expect(driver.commands == ["echo eval"], f"Команды песочницы: {driver.commands}")
    approvals = await harness.approvals(turn.turn_id)
    _expect([item.status for item in approvals] == [APPROVAL_APPROVED], "Запрос не подтверждён")
    journal_types = [event.type for event in await harness.events()]
    _expect(journal_types.count(EVENT_APPROVAL_REQUESTED) == 1, "Нет события запроса подтверждения")
    _expect(journal_types.count(EVENT_APPROVAL_APPROVED) == 1, "Нет события подтверждения")


async def approval_denied_blocks_command(harness: Harness) -> None:
    """Отклонённая команда не исполняется, а ход продолжается с ошибкой тулза (D3, D4).

    Команды доступны ходу роли `developer`: у основной сессии ассистента их нет (D4).
    """

    turn = await harness.prepare_turn(
        models=[_tool_model(harness)],
        role_key=ROLE_DEVELOPER,
        content='Выполни команду <tool>shell_exec {"command": "echo eval"}</tool>',
    )
    driver = EvalSandboxDriver()
    with _sandbox_root() as root:
        running = asyncio.create_task(_run_with_tools(turn, driver=driver, sandbox_root=root))
        decided = await harness.decide_pending(turn.turn_id, DECISION_DENY)
        result = await running
    _expect(decided == 1, f"Решений по запросам: {decided}, ожидалось одно")
    _expect(result == TURN_SUCCEEDED, f"Ход завершился со статусом {result}")

    calls = await harness.tool_calls(turn.session_id)
    _expect(
        [(call.name, call.status, call.error_code) for call in calls]
        == [("shell_exec", TOOL_CALL_DENIED, "approval_denied")],
        f"Вызовы тулзов: {[(call.name, call.status) for call in calls]}",
    )
    _expect(driver.commands == [], f"Команды песочницы: {driver.commands}")
    approvals = await harness.approvals(turn.turn_id)
    _expect([item.status for item in approvals] == [APPROVAL_DENIED], "Запрос не отклонён")
    journal_types = [event.type for event in await harness.events()]
    _expect(journal_types.count(EVENT_APPROVAL_DENIED) == 1, "Нет события отклонения")


async def mcp_tool_call_requires_approval(harness: Harness) -> None:
    """Тулз MCP-сервера вызывается после подтверждения, секрет в события не попадает (D8).

    Тулзы MCP-сервера доступны ходу роли с доступом к MCP (D2, D4).
    """

    url = harness.profile.mcp_url
    if url is None:
        raise AssertionError("Фиктивный MCP-сервер прогона не запущен")
    await harness.add_mcp_server(
        url=url,
        name="eval-mcp",
        headers={"Authorization": f"Bearer {EVAL_MCP_TOKEN}"},
    )
    turn = await harness.prepare_turn(
        models=[_tool_model(harness)],
        role_key=ROLE_DEVELOPER,
        content=('Вызови тулз сервера <tool>mcp__eval-mcp__echo {"text": "из eval"}</tool>'),
    )
    driver = EvalSandboxDriver()
    with _sandbox_root() as root:
        running = asyncio.create_task(_run_with_tools(turn, driver=driver, sandbox_root=root))
        decided = await harness.decide_pending(turn.turn_id, DECISION_APPROVE)
        result = await running
    _expect(decided == 1, f"Решений по запросам: {decided}, ожидалось одно")
    _expect(result == TURN_SUCCEEDED, f"Ход завершился со статусом {result}")

    calls = await harness.tool_calls(turn.session_id)
    _expect(
        [(call.name, call.kind, call.status) for call in calls]
        == [("mcp__eval-mcp__echo", TOOL_KIND_MCP, TOOL_CALL_SUCCEEDED)],
        f"Вызовы тулзов: {[(call.name, call.kind, call.status) for call in calls]}",
    )
    _expect("из eval" in (calls[0].result or ""), f"Результат вызова: {calls[0].result}")
    _expect(calls[0].mcp_server_id is not None, "Вызов не связан с MCP-сервером")
    journal = await harness.events()
    _expect(
        all(EVAL_MCP_TOKEN not in str(event.payload) for event in journal),
        "Секрет MCP-сервера попал в событие",
    )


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
    Case(
        "tool_call_runs_in_sandbox_and_is_recorded",
        "вызов тулза исполняется в песочнице хода и пишется в состояние и события",
        tool_call_runs_in_sandbox_and_is_recorded,
        fake_only=True,
    ),
    Case(
        "approval_approved_runs_command",
        "команда исполняется после подтверждения человеком",
        approval_approved_runs_command,
        fake_only=True,
    ),
    Case(
        "approval_denied_blocks_command",
        "отклонённая команда не исполняется, ход продолжается",
        approval_denied_blocks_command,
        fake_only=True,
    ),
    Case(
        "mcp_tool_call_requires_approval",
        "тулз фиктивного MCP-сервера вызывается после подтверждения",
        mcp_tool_call_requires_approval,
        fake_only=True,
    ),
)
