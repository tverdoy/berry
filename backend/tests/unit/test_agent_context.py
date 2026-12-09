"""Сборка контекста: системный промпт, summary, оценка токенов и компактизация."""

from __future__ import annotations

import uuid

import pytest
from app.agent.adapters import Done, ServedModel, TextDelta, ToolCallBlock, ToolResultBlock, Usage
from app.agent.context import (
    COMPACTION_SYSTEM_PROMPT,
    SUMMARY_PREFIX,
    CompactionError,
    build_request_messages,
    build_system_prompt,
    compaction_plan,
    estimate_tokens,
    merge_context,
    messages_to_compact,
    needs_compaction,
    rebuild_conversation,
    summarize_history,
    to_request_message,
)
from app.agent.errors import ProviderError, ProviderErrorCode
from app.agent.models import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_SUMMARY,
    MESSAGE_ROLE_TOOL,
    MESSAGE_ROLE_USER,
    AgentMessage,
)
from app.tools.contracts import TOOL_CALL_SUCCEEDED, TOOL_KIND_BUILTIN
from app.tools.models import AgentToolCall

from tests.agent_helpers import Fail, ScriptedAdapter, resolved_model


def _message(
    role: str, content: str, seq: int, *, covers_through_seq: int | None = None
) -> AgentMessage:
    return AgentMessage(
        session_id=uuid.uuid4(),
        role=role,
        content=content,
        seq=seq,
        covers_through_seq=covers_through_seq,
    )


def _call(
    *,
    seq: int,
    name: str = "fs_read",
    result: str | None = "содержимое файла",
    is_error: bool = False,
) -> AgentToolCall:
    """Запись вызова тулза: та же нумерация сессии, что и у сообщений (D2)."""

    return AgentToolCall(
        session_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        seq=seq,
        iteration=1,
        position=1,
        name=name,
        kind=TOOL_KIND_BUILTIN,
        arguments={"path": "a.txt"},
        status=TOOL_CALL_SUCCEEDED,
        result=result,
        is_error=is_error,
    )


def test_system_prompt_mentions_project() -> None:
    prompt = build_system_prompt("Product")

    assert "Product" in prompt
    assert "помощник" in prompt


def test_estimate_tokens_counts_chars_and_message_overhead() -> None:
    messages = build_request_messages(
        system_prompt="abcd",
        summary=None,
        history=[_message(MESSAGE_ROLE_USER, "abcdefgh", 1)],
    )

    # 4 токена на сообщение, 1 за системный промпт и 2 за текст пользователя.
    assert estimate_tokens(messages) == 11


def test_request_messages_include_summary_and_history() -> None:
    summary = _message(MESSAGE_ROLE_SUMMARY, "Решили запускать в пятницу", 5, covers_through_seq=5)
    messages = build_request_messages(
        system_prompt="Системный промпт",
        summary=summary,
        history=[
            _message(MESSAGE_ROLE_USER, "Когда запуск?", 6),
            _message(MESSAGE_ROLE_ASSISTANT, "В пятницу", 7),
        ],
    )

    assert [message.role for message in messages] == ["system", "system", "user", "assistant"]
    assert SUMMARY_PREFIX in messages[1].content[0].text  # type: ignore[union-attr]
    assert "Решили запускать в пятницу" in messages[1].content[0].text  # type: ignore[union-attr]


def test_to_request_message_maps_roles() -> None:
    assert to_request_message(_message(MESSAGE_ROLE_USER, "вопрос", 1)).role == "user"
    assert to_request_message(_message(MESSAGE_ROLE_ASSISTANT, "ответ", 2)).role == "assistant"


def test_needs_compaction_respects_threshold_of_context_window() -> None:
    conversation = rebuild_conversation(
        system_prompt="Системный промпт",
        summary=_message(MESSAGE_ROLE_SUMMARY, "сводка", 1, covers_through_seq=1),
        history=[_message(MESSAGE_ROLE_USER, "x" * 400, 2)],
    )

    assert needs_compaction(conversation, context_window=100, threshold=0.5) is True
    assert needs_compaction(conversation, context_window=1000, threshold=0.5) is False


def test_messages_to_compact_keeps_last_messages() -> None:
    history = [_message(MESSAGE_ROLE_USER, f"сообщение {index}", index) for index in range(2, 7)]
    conversation = rebuild_conversation(
        system_prompt="Системный промпт",
        summary=_message(MESSAGE_ROLE_SUMMARY, "сводка", 1, covers_through_seq=1),
        history=history,
    )

    assert [item.seq for item in messages_to_compact(conversation, keep=2)] == [2, 3, 4]
    assert messages_to_compact(conversation, keep=10) == ()


def test_merge_context_orders_messages_calls_and_results() -> None:
    """Сообщения и вызовы сливаются по общему номеру сессии (D2)."""

    history = [
        _message(MESSAGE_ROLE_USER, "прочитай файл", 1),
        _message(MESSAGE_ROLE_ASSISTANT, "читаю", 2),
        _message(MESSAGE_ROLE_TOOL, "[]", 5),
    ]
    calls = (_call(seq=3), _call(seq=4, name="fs_list", result="список файлов"))

    messages = merge_context(history, calls)

    assert [message.role for message in messages] == ["user", "assistant", "tool"]
    assistant = messages[1].content
    assert isinstance(assistant[0], type(assistant[0]))
    assert [block.name for block in assistant if isinstance(block, ToolCallBlock)] == [
        "fs_read",
        "fs_list",
    ]
    result = messages[2].content
    assert len(result) == 2
    assert all(isinstance(block, ToolResultBlock) for block in result)
    assert [block.content for block in result if isinstance(block, ToolResultBlock)] == [
        "содержимое файла",
        "список файлов",
    ]


def test_context_continues_after_tool_call() -> None:
    """После тулза в контексте есть вызов и результат его исполнения (D2)."""

    call = _call(seq=3)
    history = [
        _message(MESSAGE_ROLE_USER, "прочитай файл", 1),
        _message(MESSAGE_ROLE_ASSISTANT, "читаю", 2),
        _message(MESSAGE_ROLE_TOOL, "[]", 4),
    ]

    messages = merge_context(history, (call,))

    assert [message.role for message in messages] == ["user", "assistant", "tool"]
    tool_message = messages[2]
    assert len(tool_message.content) == 1
    block = tool_message.content[0]
    assert isinstance(block, ToolResultBlock)
    assert block.tool_call_id == str(call.id)
    assert block.content == "содержимое файла"


def test_tool_result_survives_without_call_record() -> None:
    """Записи вызова нет: результат берётся из сообщения роли tool."""

    history = [
        _message(MESSAGE_ROLE_USER, "прочитай файл", 1),
        _message(
            MESSAGE_ROLE_TOOL,
            '[{"tool_call_id": "call-1", "name": "fs_read", "content": "из сообщения",'
            ' "is_error": false, "error_code": null}]',
            2,
        ),
    ]

    messages = merge_context(history, ())

    assert [message.role for message in messages] == ["user", "tool"]
    block = messages[1].content[0]
    assert isinstance(block, ToolResultBlock)
    assert block.tool_call_id == "call-1"
    assert block.content == "из сообщения"


def test_estimate_tokens_counts_tool_calls_and_results() -> None:
    """Вызовы и результаты занимают место в окне модели (D2)."""

    messages = merge_context(
        [
            _message(MESSAGE_ROLE_USER, "x", 1),
            _message(MESSAGE_ROLE_TOOL, "[]", 3),
        ],
        (_call(seq=2, result="y" * 40),),
    )

    without_tools = estimate_tokens(merge_context([_message(MESSAGE_ROLE_USER, "x", 1)], ()))
    assert estimate_tokens(messages) > without_tools


def test_compaction_plan_covers_tool_calls_and_results() -> None:
    """Граница сжатия покрывает вызовы: после неё порядок сохраняется (D2)."""

    history = [_message(MESSAGE_ROLE_USER, f"сообщение {index}", index) for index in range(1, 6)]
    calls = (_call(seq=2), _call(seq=4, name="fs_list"))
    conversation = rebuild_conversation(
        system_prompt="Системный промпт",
        summary=_message(MESSAGE_ROLE_SUMMARY, "сводка", 0, covers_through_seq=0),
        history=history,
        tool_calls=calls,
    )

    plan = compaction_plan(conversation, keep=2)

    assert [item.seq for item in plan.messages] == [1, 2, 3]
    assert [item.seq for item in plan.tool_calls] == [2]
    assert plan.covers_through_seq == 3
    assert plan.kept_messages == 2


def test_kept_context_after_compaction_keeps_order() -> None:
    """После границы сжатия вызовы и результаты идут в исходном порядке."""

    history = [
        _message(MESSAGE_ROLE_USER, "прочитай файл", 1),
        _message(MESSAGE_ROLE_ASSISTANT, "читаю", 2),
        _message(MESSAGE_ROLE_TOOL, "[]", 4),
        _message(MESSAGE_ROLE_USER, "ещё вопрос", 5),
    ]
    calls = (_call(seq=3),)
    conversation = rebuild_conversation(
        system_prompt="Системный промпт",
        summary=_message(MESSAGE_ROLE_SUMMARY, "сводка", 0, covers_through_seq=0),
        history=history,
        tool_calls=calls,
    )

    plan = compaction_plan(conversation, keep=2)
    kept_calls = tuple(item for item in calls if item.seq > plan.covers_through_seq)
    rebuilt = rebuild_conversation(
        system_prompt="Системный промпт",
        summary=_message(
            MESSAGE_ROLE_SUMMARY, "сводка", 0, covers_through_seq=plan.covers_through_seq
        ),
        history=history[len(plan.messages) :],
        tool_calls=kept_calls,
    )

    # Атомарная группа (assistant + call seq 3 + tool seq 4) сохраняется целиком,
    # а санитайзер гарантирует, что первое не-системное сообщение имеет роль `user`.
    assert [message.role for message in rebuilt.messages] == [
        "system",
        "system",
        "user",
        "assistant",
        "tool",
        "user",
    ]
    assert rebuilt.messages[5].content[0].text == "ещё вопрос"  # type: ignore[union-attr]


async def test_summarize_history_collects_text_and_usage() -> None:
    adapter = ScriptedAdapter(
        [TextDelta("Сводка: "), TextDelta("запуск в пятницу"), Usage(50, 20, 0), Done("stop")]
    )

    text, usage, served_model = await summarize_history(
        adapter=adapter,
        model=resolved_model().model,
        messages=[to_request_message(_message(MESSAGE_ROLE_USER, "Когда запуск?", 1))],
    )

    assert text == "Сводка: запуск в пятницу"
    assert usage == Usage(input_tokens=50, output_tokens=20, cached_tokens=0)
    assert served_model is None


async def test_summarize_history_reports_model_that_answered() -> None:
    adapter = ScriptedAdapter([TextDelta("Сводка"), ServedModel("served-gpt-1"), Done("stop")])

    _text, _usage, served_model = await summarize_history(
        adapter=adapter, model=resolved_model().model, messages=[]
    )

    assert served_model == "served-gpt-1"
    assert adapter.requests[0].messages[0].content[0].text == COMPACTION_SYSTEM_PROMPT  # type: ignore[union-attr]


async def test_summarize_history_provider_error_is_compaction_error() -> None:
    adapter = ScriptedAdapter([Fail(ProviderError(ProviderErrorCode.UNAVAILABLE))])

    with pytest.raises(CompactionError):
        await summarize_history(adapter=adapter, model=resolved_model().model, messages=[])


async def test_summarize_history_empty_answer_is_compaction_error() -> None:
    adapter = ScriptedAdapter([Done("stop")])

    with pytest.raises(CompactionError):
        await summarize_history(adapter=adapter, model=resolved_model().model, messages=[])
