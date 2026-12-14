"""Сценарии eval-набора: инварианты рантайма, которые проверяются на провайдере."""

from __future__ import annotations

import asyncio
import json
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.agent.messages import add_message
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    MESSAGE_ROLE_TOOL,
    MESSAGE_ROLE_USER,
    STREAM_DELTA,
    STREAM_SURFACE_OPEN,
    STREAM_TOOL_CALL_COMPLETED,
    STREAM_TOOL_CALL_STARTED,
    STREAM_TURN_CANCELLED,
    STREAM_TURN_COMPLETED,
    STREAM_TURN_STARTED,
    TURN_CANCELLED,
    TURN_FAILED,
    TURN_SUCCEEDED,
    TURN_WAITING_HUMAN,
    AgentSession,
    AgentTurn,
)
from app.agent.runtime import execute_turn
from app.agent.turns import request_cancel
from app.coo.analysis import run_analysis
from app.coo.contracts import (
    ANALYSIS_RUNNING,
    FINDING_KIND_REWORK_SPIKE,
    IMP_PROPOSED,
    METRIC_REWORK_RATE,
    OBS_KIND_NODE,
    SEVERITY_WARNING,
    TRIGGER_MANUAL,
)
from app.coo.events import IMP_CREATED
from app.coo.models import CooObservation
from app.core.config import Settings, get_settings
from app.core.db import session_scope
from app.office.approvals import DECISION_APPROVE, DECISION_DENY
from app.office.contracts import (
    APPROVAL_KIND_TASK_ACCEPTANCE,
    QUESTION_ANSWERED,
    STEP_SOURCE_AGENT,
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED_ON_HUMAN,
    TASK_DONE,
    TASK_IN_PROGRESS,
)
from app.office.events import (
    APPROVAL_APPROVED as EVENT_APPROVAL_APPROVED,
)
from app.office.events import (
    APPROVAL_DENIED as EVENT_APPROVAL_DENIED,
)
from app.office.events import (
    APPROVAL_REQUESTED as EVENT_APPROVAL_REQUESTED,
)
from app.office.events import (
    QUESTION_ANSWERED as EVENT_QUESTION_ANSWERED,
)
from app.office.events import (
    QUESTION_ASKED as EVENT_QUESTION_ASKED,
)
from app.office.roles import (
    ROLE_ANALYST,
    ROLE_DEVELOPER,
    ROLE_TEAM_LEAD,
    ROLE_TESTER,
)
from app.tools.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    SANDBOX_STOPPED,
    TOOL_CALL_DENIED,
    TOOL_CALL_SUCCEEDED,
    TOOL_KIND_MCP,
    TOOL_MODE_APPROVAL_REQUIRED,
)
from app.tools.events import (
    SANDBOX_RUN_STARTED,
    SANDBOX_RUN_STOPPED,
    TOOL_CALL_COMPLETED,
    TOOL_CALL_STARTED,
)
from app.tools.wiring import REASON_TURN_FINISHED, turn_wiring
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ATTEMPT_SUCCEEDED,
    ATTEMPT_WAITING_HUMAN,
    RUN_COMPLETED,
    RUN_RUNNING,
    RUN_WAITING_HUMAN,
    VERSION_ACTIVE,
)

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


async def _wait_for_turn_resume(
    turn_id: uuid.UUID,
    *,
    previous_job_id: uuid.UUID,
    timeout_seconds: float = 30.0,
) -> uuid.UUID:
    """Ждёт постановки `agent.resume_turn` (смена `turn.job_id`) или смены статуса хода."""

    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        async with session_scope() as session:
            row = await session.get(AgentTurn, turn_id)
            if row is not None and (
                (row.job_id is not None and row.job_id != previous_job_id)
                or row.status != TURN_WAITING_HUMAN
            ):
                return row.job_id or previous_job_id
        await asyncio.sleep(0.05)
    raise AssertionError("Ход не получил задачу возобновления из waiting_human")


async def _run_with_tools(turn: EvalTurn, *, driver: EvalSandboxDriver, sandbox_root: Path) -> str:
    """Ход со сборкой тулзов: фиктивный драйвер песочницы, реестр, сервисы и durable resume."""

    settings = Settings(
        sandbox_root=str(sandbox_root),
        sandbox_image="alpine:3.20",
        agent_approval_poll_seconds=0.05,
    )
    job_id = turn.job_id
    while True:
        async with turn_wiring(turn_id=turn.turn_id, driver=driver, settings=settings) as wiring:
            if wiring is None:
                raise AssertionError("Сборка хода не собрана")
            result = await execute_turn(
                turn_id=turn.turn_id,
                job_id=job_id,
                registry=wiring.registry,
                executor_factory=wiring.executor_factory,
            )
        if result != TURN_WAITING_HUMAN:
            return result
        job_id = await _wait_for_turn_resume(turn.turn_id, previous_job_id=job_id)


async def _run_step_turn(turn: EvalTurn, *, driver: EvalSandboxDriver, sandbox_root: Path) -> str:
    """Ход шага задачи по пути воркера: шаг в `running`, durable resume и закрытие шага."""

    settings = Settings(
        sandbox_root=str(sandbox_root),
        sandbox_image="alpine:3.20",
        agent_approval_poll_seconds=0.05,
    )
    job_id = turn.job_id
    while True:
        async with turn_wiring(turn_id=turn.turn_id, driver=driver, settings=settings) as wiring:
            if wiring is None:
                raise AssertionError("Сборка хода не собрана")
            result = await execute_turn(
                turn_id=turn.turn_id,
                job_id=job_id,
                registry=wiring.registry,
                executor_factory=wiring.executor_factory,
                system_prompt=wiring.system_prompt,
            )
        if result != TURN_WAITING_HUMAN:
            return result
        job_id = await _wait_for_turn_resume(turn.turn_id, previous_job_id=job_id)


def _tool_model(harness: Harness, *, model_id: str | None = None) -> EvalModel:
    """Модель прогона с поддержкой вызовов тулзов."""

    return EvalModel(model_id=model_id or harness.profile.model_id, supports_tools=True)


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

    await harness.set_tool_policy("shell_exec", TOOL_MODE_APPROVAL_REQUIRED)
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

    await harness.set_tool_policy("shell_exec", TOOL_MODE_APPROVAL_REQUIRED)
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


# Тексты офисных сценариев фиктивного провайдера: по ним проверяется, что в журнал
# событий не попадают ни вопрос, ни ответ, ни сводка приёмки (D11).
OFFICE_QUESTION_TEXT = "Какой срок сдачи задачи?"
OFFICE_ANSWER_TEXT = "Срок сдачи — пятница."
OFFICE_ACCEPTANCE_SUMMARY = "Работа по задаче выполнена, прошу принять."


async def assistant_creates_task_and_hands_it_off(harness: Harness) -> None:
    """Ассистент создаёт задачу и передаёт её роли: handoff создаёт и запускает шаг (D3, D7)."""

    driver = EvalSandboxDriver()
    first = await harness.prepare_turn(
        models=[_tool_model(harness)],
        content="Создай задачу [office:task_create]",
    )
    with _sandbox_root() as root:
        result = await _run_with_tools(first, driver=driver, sandbox_root=root)
    _expect(result == TURN_SUCCEEDED, f"Первый ход завершился со статусом {result}")

    tasks = await harness.tasks()
    _expect(len(tasks) == 1, f"Задач проекта: {len(tasks)}, ожидалась одна")
    task_id = tasks[0].id

    second = await harness.send_turn(
        session_id=first.session_id,
        content=f'Передай задачу роли [office:handoff {{"task_id": "{task_id}"}}]',
    )
    with _sandbox_root() as root:
        result = await _run_with_tools(second, driver=driver, sandbox_root=root)
    _expect(result == TURN_SUCCEEDED, f"Второй ход завершился со статусом {result}")

    runs = await harness.workflow_runs(task_id)
    _expect(len(runs) == 1, f"Прогонов задачи: {len(runs)}, ожидался один")
    attempts = await harness.node_attempts(runs[0].id)
    _expect(len(attempts) == 1, f"Узлов прогона: {len(attempts)}, ожидался один")
    node = attempts[0]
    _expect(
        node.role_key in (ROLE_TEAM_LEAD, "planner") and node.source == STEP_SOURCE_AGENT,
        f"Узел передачи: роль={node.role_key}, источник={node.source}",
    )

    tasks = await harness.tasks()
    _expect(
        tasks[0].status == TASK_IN_PROGRESS,
        f"Задача после передачи: статус={tasks[0].status}, роль={tasks[0].current_role}",
    )
    types = {event.type for event in await harness.events()}
    _expect("workflow.run_started" in types, "Событие workflow.run_started не опубликовано")


async def assistant_opens_workflow_graph_by_deep_link(harness: Harness) -> None:
    """Ассистент открывает граф задачи по deep-link после планирования (D11, D14).

    Планирования в этой ветке ещё нет: движок воркфлоу появится позже, поэтому планом
    здесь служит созданная задача, а граф открывается по адресу этой задачи.
    """

    if harness.workspace_id is None or harness.project_id is None:
        raise AssertionError("Прогон без workspace и проекта")

    driver = EvalSandboxDriver()
    first = await harness.prepare_turn(
        models=[_tool_model(harness)],
        content="Спланируй задачу [office:task_create]",
    )
    with _sandbox_root() as root:
        result = await _run_with_tools(first, driver=driver, sandbox_root=root)
    _expect(result == TURN_SUCCEEDED, f"Первый ход завершился со статусом {result}")

    tasks = await harness.tasks()
    _expect(len(tasks) == 1, f"Задач проекта: {len(tasks)}, ожидалась одна")
    task_id = tasks[0].id

    second = await harness.send_turn(
        session_id=first.session_id,
        content=(
            f"Открой граф задачи [office:open_surface_workflow "
            f'{{"params": {{"task_id": "{task_id}"}}}}]'
        ),
    )
    with _sandbox_root() as root:
        result = await _run_with_tools(second, driver=driver, sandbox_root=root)
    _expect(result == TURN_SUCCEEDED, f"Вторый ход завершился со статусом {result}")

    events = await harness.stream_events(second.session_id)
    opened = [event for event in events if getattr(event, "type", None) == STREAM_SURFACE_OPEN]
    _expect(len(opened) == 1, f"Событий открытия поверхности: {len(opened)}, ожидалось одно")
    path = (
        f"/workspaces/{harness.workspace_id}/projects/{harness.project_id}/tasks/{task_id}/workflow"
    )
    _expect(
        opened[0].data
        == {"surface": "workflow", "path": path, "params": {"task_id": str(task_id)}},
        f"Данные события открытия поверхности: {opened[0].data}",
    )


async def assistant_opens_human_queues(harness: Harness) -> None:
    """Ассистент открывает очереди человека: deep-link ведёт на очереди проекта (D14)."""

    if harness.workspace_id is None or harness.project_id is None:
        raise AssertionError("Прогон без workspace и проекта")

    turn = await harness.prepare_turn(
        models=[_tool_model(harness)],
        content="Открой очереди [office:open_surface_questions] [office:open_surface_approvals]",
    )
    driver = EvalSandboxDriver()
    with _sandbox_root() as root:
        result = await _run_with_tools(turn, driver=driver, sandbox_root=root)
    _expect(result == TURN_SUCCEEDED, f"Ход завершился со статусом {result}")

    events = await harness.stream_events(turn.session_id)
    opened = [event for event in events if getattr(event, "type", None) == STREAM_SURFACE_OPEN]
    _expect(len(opened) == 2, f"Событий открытия поверхности: {len(opened)}, ожидалось два")
    base = f"/workspaces/{harness.workspace_id}/projects/{harness.project_id}"
    paths = [event.data["path"] for event in opened]
    _expect(
        paths == [f"{base}/queues/questions", f"{base}/queues/approvals"],
        f"Адреса очередей: {paths}",
    )


async def step_asks_human_and_continues_after_answer(harness: Harness) -> None:
    """Роль задаёт вопрос человеку из шага: ход ждёт ответа и продолжается (D5)."""

    turn = await harness.prepare_step_turn(
        models=[_tool_model(harness)],
        role_key=ROLE_ANALYST,
        content="Уточни срок сдачи задачи [office:ask_human]",
    )
    driver = EvalSandboxDriver()
    with _sandbox_root() as root:
        running = asyncio.create_task(_run_step_turn(turn, driver=driver, sandbox_root=root))
        answered = await harness.answer_pending(turn.turn_id, OFFICE_ANSWER_TEXT)
        result = await running
    _expect(answered == 1, f"Ответов на вопросы: {answered}, ожидался один")
    _expect(result == TURN_SUCCEEDED, f"Ход завершился со статусом {result}")

    questions = await harness.questions(turn.turn_id)
    _expect(len(questions) == 1, f"Вопросов хода: {len(questions)}, ожидался один")
    question = questions[0]
    _expect(question.status == QUESTION_ANSWERED, f"Статус вопроса: {question.status}")
    _expect(question.answer == OFFICE_ANSWER_TEXT, "Ответ человека не сохранён")
    _expect(str(question.answered_by) == str(harness.owner_id), "Автор ответа не записан")

    steps = await harness.steps(question.task_id)
    _expect(len(steps) == 1, f"Шагов задачи: {len(steps)}, ожидался один")

    journal = await harness.events()
    types = [event.type for event in journal]
    _expect(EVENT_QUESTION_ASKED in types, "Событие question.asked не опубликовано")
    _expect(EVENT_QUESTION_ANSWERED in types, "Событие question.answered не опубликовано")
    payloads = [str(event.payload) for event in journal]
    _expect(
        all(OFFICE_QUESTION_TEXT not in item for item in payloads),
        "Текст вопроса попал в событие",
    )
    _expect(
        all(OFFICE_ANSWER_TEXT not in item for item in payloads),
        "Текст ответа попал в событие",
    )


async def step_requests_acceptance_and_closes_on_approval(harness: Harness) -> None:
    """Роль запрашивает приёмку: подтверждение человека закрывает задачу и шаг (D5, D6)."""

    turn = await harness.prepare_step_turn(
        models=[_tool_model(harness)],
        role_key=ROLE_TESTER,
        content="Запроси приёмку задачи [office:request_acceptance]",
    )
    driver = EvalSandboxDriver()
    with _sandbox_root() as root:
        running = asyncio.create_task(_run_step_turn(turn, driver=driver, sandbox_root=root))
        decided = await harness.decide_pending(turn.turn_id, DECISION_APPROVE)
        result = await running
    _expect(decided == 1, f"Решений по запросам: {decided}, ожидалось одно")
    _expect(result == TURN_SUCCEEDED, f"Ход завершился со статусом {result}")

    approvals = await harness.approvals(turn.turn_id)
    _expect(len(approvals) == 1, f"Запросов подтверждения: {len(approvals)}, ожидался один")
    approval = approvals[0]
    _expect(
        (approval.kind, approval.status) == (APPROVAL_KIND_TASK_ACCEPTANCE, APPROVAL_APPROVED),
        f"Запрос приёмки: вид={approval.kind}, статус={approval.status}",
    )

    tasks = await harness.tasks()
    _expect(len(tasks) == 1, f"Задач проекта: {len(tasks)}, ожидалась одна")
    _expect(tasks[0].status == TASK_DONE, f"Статус задачи: {tasks[0].status}")
    steps = await harness.steps(tasks[0].id)
    _expect(len(steps) == 1, f"Шагов задачи: {len(steps)}, ожидался один")

    journal = await harness.events()
    types = [event.type for event in journal]
    _expect(EVENT_APPROVAL_REQUESTED in types, "Событие approval.requested не опубликовано")
    _expect(EVENT_APPROVAL_APPROVED in types, "Событие approval.approved не опубликовано")
    _expect(
        all(OFFICE_ACCEPTANCE_SUMMARY not in str(event.payload) for event in journal),
        "Сводка приёмки попала в событие",
    )


# Окно анализа COO: базовое окно без аномалии и окно анализа со всплеском rework.
COO_NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
COO_BASELINE_DAY = datetime(2026, 11, 10, tzinfo=UTC)
COO_WINDOW_DAY = datetime(2026, 12, 6, tzinfo=UTC)
# Доля rework: в базовом окне 0.1, в окне анализа 0.5 при пороге 0.25.
COO_BASELINE_COUNT = 20
COO_BASELINE_SUM = 2.0
COO_WINDOW_COUNT = 20
COO_WINDOW_SUM = 10.0


def _close(value: object, expected: float) -> bool:
    """Число близко к ожидаемому: доли и агрегаты считаются с округлением."""

    if not isinstance(value, int | float):
        return False
    return abs(float(value) - expected) < 1e-9


async def _seed_rework_buckets(harness: Harness) -> None:
    """Наблюдения метрик: базовое окно без аномалии, окно анализа со всплеском rework."""

    async with session_scope() as session:
        seq = 50_000
        for idx in range(COO_BASELINE_COUNT):
            seq += 1
            session.add(
                CooObservation(
                    workspace_id=harness.workspace_id,
                    project_id=harness.project_id,
                    event_seq=seq,
                    occurred_at=COO_BASELINE_DAY + timedelta(hours=1),
                    kind=OBS_KIND_NODE,
                    node_type="agent",
                    outcome="rework" if idx < int(COO_BASELINE_SUM) else "success",
                    active_duration_ms=10_000,
                    wall_duration_ms=10_000,
                )
            )
        for idx in range(COO_WINDOW_COUNT):
            seq += 1
            session.add(
                CooObservation(
                    workspace_id=harness.workspace_id,
                    project_id=harness.project_id,
                    event_seq=seq,
                    occurred_at=COO_WINDOW_DAY + timedelta(hours=1),
                    kind=OBS_KIND_NODE,
                    node_type="agent",
                    outcome="rework" if idx < int(COO_WINDOW_SUM) else "success",
                    active_duration_ms=10_000,
                    wall_duration_ms=10_000,
                )
            )


async def coo_analysis_finds_anomaly_and_creates_improvement(harness: Harness) -> None:
    """Анализ COO находит аномалию, а роль `coo` заводит IMP с доказательствами (D6, D13).

    Провайдер не знает базу, поэтому идентификатор находки ход получает переопределением
    в метке сценария: слой COO кладёт в контекст сводки находок без идентификаторов.
    """

    if harness.workspace_id is None or harness.project_id is None:
        raise AssertionError("Прогон без workspace и проекта")

    await harness.assign_models([_tool_model(harness)])
    await _seed_rework_buckets(harness)

    async with session_scope() as session:
        outcome = await run_analysis(
            session,
            workspace_id=harness.workspace_id,
            project_id=harness.project_id,
            trigger=TRIGGER_MANUAL,
            now=COO_NOW,
        )
        analysis_status = outcome.analysis.status
        findings = outcome.findings
        finding_kind = findings[0].kind if findings else ""
        observed = findings[0].observed_value if findings else None
        threshold = findings[0].threshold if findings else None
        finding_id = str(findings[0].id) if findings else ""
        session_id = outcome.session_id
        turn_id = outcome.turn_id

    _expect(analysis_status == ANALYSIS_RUNNING, f"Статус анализа: {analysis_status}")
    _expect(len(findings) == 1, f"Находок анализа: {len(findings)}, ожидалась одна")
    _expect(finding_kind == FINDING_KIND_REWORK_SPIKE, f"Вид находки: {finding_kind}")
    _expect(_close(observed, 0.5), f"Наблюдаемое значение находки: {observed}")
    _expect(_close(threshold, 0.25), f"Порог находки: {threshold}")
    if session_id is None or turn_id is None:
        raise AssertionError("Анализ не запустил ход роли COO")

    # Провайдер не знает базу: идентификатор находки ходу передаётся меткой сценария.
    async with session_scope() as session:
        agent_session = await session.get(AgentSession, session_id)
        if agent_session is None:
            raise AssertionError("Сессия роли COO не найдена")
        await add_message(
            session,
            agent_session=agent_session,
            role=MESSAGE_ROLE_USER,
            content=f'[office:coo_imp_create {{"finding_ids": ["{finding_id}"]}}]',
            turn_id=turn_id,
        )

    row = await harness.turn(turn_id)
    if row.job_id is None:
        raise AssertionError("Ход анализа без задачи в очереди")
    coo_turn = EvalTurn(session_id=session_id, turn_id=turn_id, job_id=row.job_id)
    driver = EvalSandboxDriver()
    with _sandbox_root() as root:
        result = await _run_with_tools(coo_turn, driver=driver, sandbox_root=root)
    _expect(result == TURN_SUCCEEDED, f"Ход анализа завершился со статусом {result}")

    improvements = await harness.improvements()
    _expect(
        len(improvements) == 1,
        f"Предложений улучшения: {len(improvements)}, ожидалось одно",
    )
    improvement = improvements[0]
    _expect(improvement.status == IMP_PROPOSED, f"Статус предложения: {improvement.status}")
    _expect(
        improvement.severity == SEVERITY_WARNING,
        f"Серьёзность предложения: {improvement.severity}",
    )
    _expect(
        improvement.finding_ids == [finding_id],
        f"Ссылки предложения на находки: {improvement.finding_ids}",
    )

    evidence = improvement.evidence
    _expect(
        evidence.get("findings_count") == 1,
        f"Находок в доказательствах: {evidence.get('findings_count')}",
    )
    _expect(
        evidence.get("severity") == SEVERITY_WARNING,
        f"Серьёзность в доказательствах: {evidence.get('severity')}",
    )
    finding_evidence = evidence.get("findings") or []
    _expect(
        len(finding_evidence) == 1,
        f"Находок в доказательствах: {len(finding_evidence)}, ожидалась одна",
    )
    if finding_evidence:
        item = finding_evidence[0]
        _expect(
            item.get("finding_id") == finding_id,
            f"Находка в доказательствах: {item.get('finding_id')}",
        )
        _expect(
            _close(item.get("observed_value"), 0.5),
            f"Наблюдаемое значение в доказательствах: {item.get('observed_value')}",
        )
        _expect(
            _close(item.get("baseline_value"), 0.1),
            f"Базовое значение в доказательствах: {item.get('baseline_value')}",
        )
        _expect(
            _close(item.get("threshold"), 0.25),
            f"Порог в доказательствах: {item.get('threshold')}",
        )
    metrics = evidence.get("metrics") or []
    rework_metrics = [item for item in metrics if item.get("metric_key") == METRIC_REWORK_RATE]
    _expect(
        len(rework_metrics) == 1,
        f"Агрегатов rework_rate в доказательствах: {len(rework_metrics)}, ожидался один",
    )
    if rework_metrics:
        _expect(
            rework_metrics[0].get("count") == COO_WINDOW_COUNT,
            f"Наблюдений в доказательствах: {rework_metrics[0].get('count')}",
        )

    types = [event.type for event in await harness.events()]
    _expect(IMP_CREATED in types, "Событие imp.created не опубликовано")


# План eval-прогона: анализ, реализация, проверка, доработка, решение человека и приёмка.
# Ноды без модели (вопрос и приёмка) проверяют переходы по рёбрам, а ребро rework
# возвращает задачу в работу.
EVAL_PLAN: dict[str, Any] = {
    "start": "analysis",
    "nodes": [
        {"key": "analysis", "type": "agent", "title": "Анализ требований", "role": "analyst"},
        {
            "key": "development",
            "type": "agent",
            "title": "Реализация",
            "role": "developer",
            "max_attempts": 2,
        },
        {"key": "testing", "type": "agent", "title": "Проверка результата", "role": "tester"},
        {"key": "fixing", "type": "agent", "title": "Доработка", "role": "developer"},
        {
            "key": "decision",
            "type": "question",
            "title": "Решение человека",
            "question": "Как поступить с задачей?",
        },
        {"key": "acceptance", "type": "human_approval", "title": "Приёмка задачи"},
    ],
    "edges": [
        {"from_key": "analysis", "to_key": "development", "condition": "success"},
        {"from_key": "analysis", "to_key": "decision", "condition": "failure"},
        {"from_key": "development", "to_key": "testing", "condition": "success"},
        {"from_key": "development", "to_key": "decision", "condition": "failure"},
        {"from_key": "testing", "to_key": "acceptance", "condition": "success"},
        {"from_key": "testing", "to_key": "fixing", "condition": "rework"},
        {"from_key": "testing", "to_key": "decision", "condition": "failure"},
        {"from_key": "fixing", "to_key": "acceptance", "condition": "success"},
        {"from_key": "fixing", "to_key": "decision", "condition": "failure"},
        {"from_key": "decision", "to_key": "acceptance", "condition": "success"},
        {"from_key": "decision", "to_key": "acceptance", "condition": "failure"},
    ],
    "limits": {},
}


def _plan_request() -> str:
    """Запрос плана: метка переопределяет план сценария планом eval-прогона."""

    arguments = json.dumps(
        {
            "plan": EVAL_PLAN,
            "summary": "План eval-прогона: анализ, реализация, проверка и приёмка.",
        },
        ensure_ascii=False,
    )
    return f"Составь план задачи [office:workflow_plan {arguments}]"


async def _plan_run(harness: Harness) -> tuple[EvalTurn, uuid.UUID, uuid.UUID]:
    """Планирование в шаге team_lead: версия плана создана, прогон запущен (D7, D10).

    Возвращает ход планирования, задачу и прогон.
    """

    turn = await harness.prepare_step_turn(
        models=[_tool_model(harness, model_id="fake-office-workflow-plan")],
        role_key=ROLE_TEAM_LEAD,
        content=_plan_request(),
    )
    driver = EvalSandboxDriver()
    with _sandbox_root() as root:
        result = await _run_step_turn(turn, driver=driver, sandbox_root=root)
    _expect(result == TURN_SUCCEEDED, f"Ход планирования завершился со статусом {result}")

    tasks = await harness.tasks()
    _expect(len(tasks) == 1, f"Задач проекта: {len(tasks)}, ожидалась одна")
    task_id = tasks[0].id

    versions = await harness.plan_versions(task_id)
    _expect(len(versions) == 1, f"Версий плана: {len(versions)}, ожидалась одна")
    _expect(versions[0].version == 1, f"Номер версии плана: {versions[0].version}")
    _expect(
        versions[0].status == VERSION_ACTIVE,
        f"Статус версии плана: {versions[0].status}",
    )

    runs = await harness.workflow_runs(task_id)
    _expect(len(runs) == 1, f"Прогонов задачи: {len(runs)}, ожидался один")
    _expect(runs[0].status == RUN_RUNNING, f"Статус прогона: {runs[0].status}")
    return turn, task_id, runs[0].id


async def _assign_run_roles(harness: Harness, *, role_models: Mapping[str, str]) -> None:
    """Назначает ролям прогона модели сценариев: у роли свой сценарий хода ноды."""

    for role_key, model_id in role_models.items():
        await harness.assign_role_models(
            role_key=role_key,
            models=[EvalModel(model_id=model_id, supports_tools=True)],
        )


async def workflow_plan_runs_roles_to_acceptance(harness: Harness) -> None:
    """План из шага team_lead запускает прогон: analyst → developer → tester → приёмка (D16)."""

    turn, task_id, run_id = await _plan_run(harness)

    calls = await harness.tool_calls(turn.session_id)
    plan_calls = [call for call in calls if call.name == "workflow_plan"]
    _expect(len(plan_calls) == 1, f"Вызовов workflow_plan: {len(plan_calls)}, ожидался один")
    _expect(
        str(run_id) in (plan_calls[0].result or ""),
        "Результат тулза планирования не содержит идентификатор прогона",
    )

    await _assign_run_roles(
        harness,
        role_models={
            ROLE_ANALYST: "fake-office-handoff-developer-success",
            ROLE_DEVELOPER: "fake-office-handoff-tester-success",
            ROLE_TESTER: "fake-office-handoff-team-lead-success",
        },
    )
    await harness.run_workflow_jobs()

    attempts = await harness.node_attempts(run_id)
    _expect(
        [(item.node_key, item.attempt, item.status) for item in attempts]
        == [
            ("analysis", 1, ATTEMPT_SUCCEEDED),
            ("development", 1, ATTEMPT_SUCCEEDED),
            ("testing", 1, ATTEMPT_SUCCEEDED),
            ("acceptance", 1, ATTEMPT_WAITING_HUMAN),
        ],
        f"Попытки прогона: {[(i.node_key, i.attempt, i.status) for i in attempts]}",
    )

    runs = await harness.workflow_runs(task_id)
    _expect(runs[0].status == RUN_WAITING_HUMAN, f"Статус прогона: {runs[0].status}")
    tasks = await harness.tasks()
    _expect(
        tasks[0].status == TASK_AWAITING_ACCEPTANCE,
        f"Статус задачи: {tasks[0].status}",
    )

    approvals = await harness.run_approvals(run_id)
    _expect(len(approvals) == 1, f"Запросов подтверждения: {len(approvals)}, ожидался один")
    _expect(
        approvals[0].kind == APPROVAL_KIND_TASK_ACCEPTANCE,
        f"Вид подтверждения: {approvals[0].kind}",
    )
    await harness.decide_approval_by_id(approvals[0].id, DECISION_APPROVE)
    await harness.run_workflow_jobs()

    runs = await harness.workflow_runs(task_id)
    _expect(runs[0].status == RUN_COMPLETED, f"Статус прогона: {runs[0].status}")
    tasks = await harness.tasks()
    _expect(tasks[0].status == TASK_DONE, f"Статус задачи: {tasks[0].status}")


async def workflow_rework_returns_task_to_developer(harness: Harness) -> None:
    """Тестировщик возвращает задачу разработчику: прогон идёт по ребру rework (D16)."""

    _turn, task_id, run_id = await _plan_run(harness)
    await _assign_run_roles(
        harness,
        role_models={
            ROLE_ANALYST: "fake-office-handoff-developer-success",
            ROLE_DEVELOPER: "fake-office-handoff-tester-success",
            ROLE_TESTER: "fake-office-handoff-developer-rework",
        },
    )
    await harness.run_workflow_jobs()

    attempts = await harness.node_attempts(run_id)
    _expect(
        [(item.node_key, item.attempt, item.outcome) for item in attempts]
        == [
            ("analysis", 1, "success"),
            ("development", 1, "success"),
            ("testing", 1, "rework"),
            ("fixing", 1, "success"),
            ("acceptance", 1, None),
        ],
        f"Попытки прогона: {[(i.node_key, i.attempt, i.outcome) for i in attempts]}",
    )
    runs = await harness.workflow_runs(task_id)
    _expect(runs[0].rework_count == 1, f"Счётчик rework прогона: {runs[0].rework_count}")
    _expect(runs[0].status == RUN_WAITING_HUMAN, f"Статус прогона: {runs[0].status}")


async def workflow_retry_repeats_failed_node(harness: Harness) -> None:
    """Отказ провайдера повторяет ноду: вторая попытка берёт тот же вход (D13)."""

    _turn, task_id, run_id = await _plan_run(harness)
    await _assign_run_roles(
        harness,
        role_models={
            ROLE_ANALYST: "fake-office-handoff-developer-success",
            ROLE_DEVELOPER: "fake-fail-unavailable",
            ROLE_TESTER: "fake-office-handoff-team-lead-success",
        },
    )
    await harness.run_workflow_jobs()

    attempts = await harness.node_attempts(run_id)
    development = [item for item in attempts if item.node_key == "development"]
    _expect(
        len(development) == 2,
        f"Попыток ноды реализации: {len(development)}, ожидалось две",
    )
    _expect(
        [(item.attempt, item.status, item.error_code) for item in development]
        == [
            (1, ATTEMPT_FAILED, "provider_unavailable"),
            (2, ATTEMPT_FAILED, "provider_unavailable"),
        ],
        f"Попытки реализации: {[(i.attempt, i.status, i.error_code) for i in development]}",
    )
    _expect(
        development[0].input_payload == development[1].input_payload,
        "Повтор ноды взял другой входной payload",
    )

    runs = await harness.workflow_runs(task_id)
    _expect(runs[0].status == RUN_WAITING_HUMAN, f"Статус прогона: {runs[0].status}")
    _expect(runs[0].error_code is None, f"Код отказа прогона: {runs[0].error_code}")
    tasks = await harness.tasks()
    _expect(
        tasks[0].status == TASK_BLOCKED_ON_HUMAN,
        f"Статус задачи: {tasks[0].status}",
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
    Case(
        "assistant_creates_task_and_hands_it_off",
        "ассистент создаёт задачу и передаёт её роли через handoff",
        assistant_creates_task_and_hands_it_off,
        fake_only=True,
    ),
    Case(
        "assistant_opens_workflow_graph_by_deep_link",
        "ассистент открывает граф задачи по deep-link после планирования",
        assistant_opens_workflow_graph_by_deep_link,
        fake_only=True,
    ),
    Case(
        "assistant_opens_human_queues",
        "ассистент открывает очереди вопросов и подтверждений",
        assistant_opens_human_queues,
        fake_only=True,
    ),
    Case(
        "step_asks_human_and_continues_after_answer",
        "роль задаёт вопрос человеку из шага и продолжает ход после ответа",
        step_asks_human_and_continues_after_answer,
        fake_only=True,
    ),
    Case(
        "step_requests_acceptance_and_closes_on_approval",
        "роль запрашивает приёмку, подтверждение закрывает задачу и шаг",
        step_requests_acceptance_and_closes_on_approval,
        fake_only=True,
    ),
    Case(
        "coo_analysis_finds_anomaly_and_creates_improvement",
        "анализ COO находит аномалию и заводит IMP с доказательствами",
        coo_analysis_finds_anomaly_and_creates_improvement,
        fake_only=True,
    ),
    Case(
        "workflow_plan_runs_roles_to_acceptance",
        "план из шага team_lead запускает прогон analyst → developer → tester → приёмка",
        workflow_plan_runs_roles_to_acceptance,
        fake_only=True,
    ),
    Case(
        "workflow_rework_returns_task_to_developer",
        "тестировщик возвращает задачу: прогон идёт по ребру rework",
        workflow_rework_returns_task_to_developer,
        fake_only=True,
    ),
    Case(
        "workflow_retry_repeats_failed_node",
        "отказ провайдера повторяет ноду и уводит прогон по ребру failure",
        workflow_retry_repeats_failed_node,
        fake_only=True,
    ),
)

# Контрактные тесты на фиктивном провайдере (19 fake_only кейсов, 10.5).
CONTRACT_CASES: tuple[Case, ...] = tuple(case for case in CASES if case.fake_only)

# Набор ночных real-LLM evals (только сценарии, валидные на настоящих моделях).
REAL_LLM_CASES: tuple[Case, ...] = tuple(case for case in CASES if not case.fake_only)
