"""Разбор `text/event-stream`: кадры `event:`/`data:` с ограниченным буфером (v2, D8)."""

from __future__ import annotations

import codecs
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass, field

from app.agent.errors import ProviderError, ProviderErrorCode

# Ограничения буфера SSE: защита от OOM при битом или вредоносном потоке без переводов строк.
MAX_SSE_LINE_BYTES = 1_048_576  # 1 MiB
MAX_SSE_FRAME_BYTES = 4_194_304  # 4 MiB


@dataclass(frozen=True, slots=True)
class SSEFrame:
    """Кадр потока: тип события (если задан) и его данные."""

    data: str
    event: str | None = None


@dataclass(slots=True)
class _Buffer:
    """Состояние разбора: накопленные строки `data`, размер кадра и текущий тип события."""

    event: str | None = None
    data: list[str] = field(default_factory=list)
    frame_bytes: int = 0
    max_frame_bytes: int = MAX_SSE_FRAME_BYTES

    def feed(self, line: str) -> SSEFrame | None:
        """Обрабатывает строку и возвращает кадр, если строка завершает блок."""

        if not line:
            return self.flush()
        if line.startswith(":"):
            return None
        name, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if name == "data":
            self.frame_bytes += len(value.encode("utf-8")) + 1
            if self.frame_bytes > self.max_frame_bytes:
                raise ProviderError(
                    ProviderErrorCode.PROTOCOL,
                    message="Размер SSE-кадра превысил допустимый предел",
                )
            self.data.append(value)
        elif name == "event":
            self.event = value
        return None

    def flush(self) -> SSEFrame | None:
        """Возвращает накопленный кадр и очищает состояние."""

        data = "\n".join(self.data)
        event = self.event
        self.event = None
        self.data = []
        self.frame_bytes = 0
        return SSEFrame(data=data, event=event) if data else None


async def iter_sse_frames(
    chunks: AsyncIterable[bytes],
    *,
    max_line_bytes: int = MAX_SSE_LINE_BYTES,
    max_frame_bytes: int = MAX_SSE_FRAME_BYTES,
) -> AsyncIterator[SSEFrame]:
    """Собирает кадры из байтовых кусков ответа с жёстким лимитом буфера (v2, D8)."""

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""
    state = _Buffer(max_frame_bytes=max_frame_bytes)
    async for chunk in chunks:
        buffer += decoder.decode(chunk)
        while True:
            line, rest = _pop_line(buffer)
            if line is None:
                if len(buffer.encode("utf-8")) > max_line_bytes:
                    raise ProviderError(
                        ProviderErrorCode.PROTOCOL,
                        message="Длина SSE-строки превысила допустимый предел",
                    )
                break
            if len(line.encode("utf-8")) > max_line_bytes:
                raise ProviderError(
                    ProviderErrorCode.PROTOCOL,
                    message="Длина SSE-строки превысила допустимый предел",
                )
            buffer = rest
            frame = state.feed(line)
            if frame is not None:
                yield frame
    buffer += decoder.decode(b"", final=True)
    while True:
        line, rest = _pop_line(buffer)
        if line is None:
            break
        if len(line.encode("utf-8")) > max_line_bytes:
            raise ProviderError(
                ProviderErrorCode.PROTOCOL,
                message="Длина SSE-строки превысила допустимый предел",
            )
        buffer = rest
        frame = state.feed(line)
        if frame is not None:
            yield frame
    if buffer:
        if len(buffer.encode("utf-8")) > max_line_bytes:
            raise ProviderError(
                ProviderErrorCode.PROTOCOL,
                message="Длина SSE-строки превысила допустимый предел",
            )
        frame = state.feed(buffer)
        if frame is not None:
            yield frame
    tail = state.flush()
    if tail is not None:
        yield tail


def _pop_line(buffer: str) -> tuple[str | None, str]:
    """Возвращает очередную строку и остаток буфера; `None`, пока строка не завершена."""

    index = buffer.find("\n")
    if index < 0:
        return None, buffer
    line = buffer[:index]
    if line.endswith("\r"):
        line = line[:-1]
    return line, buffer[index + 1 :]
