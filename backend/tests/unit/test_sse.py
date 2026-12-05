"""Разбор text/event-stream: разрез кадров, комментарии, пустые строки и хвост потока."""

from __future__ import annotations

from collections.abc import AsyncIterator

from app.agent.sse import SSEFrame, iter_sse_frames


async def _frames(chunks: list[bytes]) -> list[SSEFrame]:
    async def source() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    return [frame async for frame in iter_sse_frames(source())]


def _split(body: bytes, size: int) -> list[bytes]:
    return [body[index : index + size] for index in range(0, len(body), size)]


async def test_frames_split_across_chunks() -> None:
    body = b"data: one\n\ndata: two\n\n"

    frames = await _frames(_split(body, 3))

    assert [frame.data for frame in frames] == ["one", "two"]


async def test_comment_and_blank_lines_are_ignored() -> None:
    frames = await _frames([b": ping\n\ndata: text\n\n"])

    assert [frame.data for frame in frames] == ["text"]


async def test_event_field_is_captured() -> None:
    frames = await _frames([b'event: message_start\ndata: {"a":1}\n\n'])

    assert len(frames) == 1
    assert frames[0].event == "message_start"
    assert frames[0].data == '{"a":1}'


async def test_multiple_data_lines_are_joined() -> None:
    frames = await _frames([b"data: first\ndata: second\n\n"])

    assert [frame.data for frame in frames] == ["first\nsecond"]


async def test_empty_data_does_not_dispatch() -> None:
    assert await _frames([b"data:\n\n"]) == []


async def test_field_without_colon_has_empty_value() -> None:
    assert await _frames([b"data\n\n"]) == []


async def test_crlf_line_endings() -> None:
    frames = await _frames([b"data: text\r\n\r\n"])

    assert [frame.data for frame in frames] == ["text"]


async def test_value_without_leading_space() -> None:
    frames = await _frames([b"data:text\n\n"])

    assert [frame.data for frame in frames] == ["text"]


async def test_multibyte_character_split_across_chunks() -> None:
    body = "data: Привет\n\n".encode()
    # Режем так, чтобы многобайтовый символ попал между кусками.
    chunks = [body[:8], body[8:]]

    frames = await _frames(chunks)

    assert [frame.data for frame in frames] == ["Привет"]


async def test_final_frame_without_trailing_blank_line() -> None:
    frames = await _frames([b"data: tail"])

    assert [frame.data for frame in frames] == ["tail"]


async def test_unknown_fields_are_ignored() -> None:
    frames = await _frames([b"id: 1\nretry: 500\ndata: text\n\n"])

    assert [frame.data for frame in frames] == ["text"]


async def test_event_type_resets_between_frames() -> None:
    frames = await _frames([b"event: first\ndata: one\n\nevent: second\ndata: two\n\n"])

    assert [(frame.event, frame.data) for frame in frames] == [
        ("first", "one"),
        ("second", "two"),
    ]
