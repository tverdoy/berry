"""Сборка контекста: системный промпт, summary, оценка токенов и компактизация."""

from __future__ import annotations

import uuid

import pytest
from app.agent.adapters import Done, ServedModel, TextDelta, Usage
from app.agent.context import (
    COMPACTION_SYSTEM_PROMPT,
    SUMMARY_PREFIX,
    CompactionError,
    build_request_messages,
    build_system_prompt,
    estimate_tokens,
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
    MESSAGE_ROLE_USER,
    AgentMessage,
)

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
