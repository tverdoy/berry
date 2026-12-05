"""Разбор `text/event-stream`: кадры из строк `event:` и `data:`.

Разбор собственный, а не через `httpx-sse`: он нужен в тестах на разрез кадров и не
тянет зависимость ради тридцати строк (D5). Строки собираются из байтовых кусков,
поэтому кадр может быть разрезан по сети в любом месте, в том числе внутри многобайтового
символа.
"""

from __future__ import annotations

import codecs
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class SSEFrame:
    """Кадр потока: тип события (если задан) и его данные."""

    data: str
    event: str | None = None


@dataclass(slots=True)
class _Buffer:
    """Состояние разбора: накопленные строки `data` и текущий тип события."""

    event: str | None = None
    data: list[str] = field(default_factory=list)

    def feed(self, line: str) -> SSEFrame | None:
        """Обрабатывает строку и возвращает кадр, если строка завершает блок."""

        if not line:
            return self.flush()
        if line.startswith(":"):
            # Комментарий (в том числе keep-alive) кадр не формирует.
            return None
        name, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if name == "data":
            self.data.append(value)
        elif name == "event":
            self.event = value
        # Поля `id` и `retry` в потоке моделей не используются.
        return None

    def flush(self) -> SSEFrame | None:
        """Возвращает накопленный кадр и очищает состояние."""

        data = "\n".join(self.data)
        event = self.event
        self.event = None
        self.data = []
        # Пустой буфер данных событие не формирует.
        return SSEFrame(data=data, event=event) if data else None


async def iter_sse_frames(chunks: AsyncIterable[bytes]) -> AsyncIterator[SSEFrame]:
    """Собирает кадры из байтовых кусков ответа."""

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""
    state = _Buffer()
    async for chunk in chunks:
        buffer += decoder.decode(chunk)
        while True:
            line, rest = _pop_line(buffer)
            if line is None:
                break
            buffer = rest
            frame = state.feed(line)
            if frame is not None:
                yield frame
    buffer += decoder.decode(b"", final=True)
    while True:
        line, rest = _pop_line(buffer)
        if line is None:
            break
        buffer = rest
        frame = state.feed(line)
        if frame is not None:
            yield frame
    # Поток без завершающей пустой строки: последняя строка и накопленный кадр ещё в буфере.
    if buffer:
        frame = state.feed(buffer)
        if frame is not None:
            yield frame
    tail = state.flush()
    if tail is not None:
        yield tail


def _pop_line(buffer: str) -> tuple[str | None, str]:
    """Возвращает очередную строку и остаток буфера; `None`, пока строки не завершена."""

    index = buffer.find("\n")
    if index < 0:
        return None, buffer
    line = buffer[:index]
    if line.endswith("\r"):
        line = line[:-1]
    return line, buffer[index + 1 :]
