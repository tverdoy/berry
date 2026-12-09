"""Контракт адаптера модели: нейтральные сообщения, события и общий HTTP-слой.

Адаптер переводит нейтральный запрос в формат провайдера и отдаёт поток событий
`text_delta`, `tool_call`, `usage` и `done` (D5). Ошибки нормализованы в коды: текст
ошибки не содержит ни ключа, ни тела запроса, ни тела ответа провайдера.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any, Literal, NoReturn, Protocol

import httpx

from app.agent.errors import ProviderError, ProviderErrorCode, error_code_for_status
from app.agent.sse import iter_sse_frames
from app.agent.urls import PinnedSSRFTransport, validate_provider_base_url

ANTHROPIC_VERSION = "2023-06-01"

# Шлюзы, которые маршрутизируют диалог по идентификатору сессии (OpenCode Go), отклоняют
# запрос без него: заголовок отправляется со стабильным ID сессии агента (D5).
SESSION_HEADER = "x-opencode-session"

# Признаки переполнения контекста в теле ответа: тело нужно только для выбора кода и
# в ошибку не попадает.
_CONTEXT_TOO_LARGE_MARKERS = (
    "context_length_exceeded",
    "maximum context length",
    "prompt is too long",
    "context window",
    "too many tokens",
)


@dataclass(frozen=True, slots=True)
class TextBlock:
    text: str


@dataclass(frozen=True, slots=True)
class ToolCallBlock:
    """Вызов тулза в сообщении ассистента."""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ToolResultBlock:
    """Результат вызова тулза в сообщении пользователя."""

    tool_call_id: str
    content: str
    is_error: bool = False


ContentBlock = TextBlock | ToolCallBlock | ToolResultBlock
Role = Literal["system", "user", "assistant", "tool"]


@dataclass(frozen=True, slots=True)
class Message:
    """Нейтральное сообщение: роль и блоки содержимого."""

    role: Role
    content: tuple[ContentBlock, ...]

    @classmethod
    def text(cls, role: Role, text: str) -> Message:
        return cls(role=role, content=(TextBlock(text),))


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """Описание тулза для модели: имя, назначение и JSON Schema параметров."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """Нейтральный запрос к модели: сообщения, параметры и флаги."""

    model: str
    messages: tuple[Message, ...]
    max_output_tokens: int
    temperature: float | None = None
    stream: bool = True
    tools: tuple[ToolDefinition, ...] = ()
    prompt_caching: bool = False
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str
    type: Literal["text_delta"] = "text_delta"


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    type: Literal["tool_call"] = "tool_call"


@dataclass(frozen=True, slots=True)
class Usage:
    """Токены вызова: `input_tokens` включает кэшированные, `cached_tokens` — их часть."""

    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0
    type: Literal["usage"] = "usage"


@dataclass(frozen=True, slots=True)
class ServedModel:
    """Идентификатор модели, сообщённый провайдером в ответе (D15).

    Настроенный идентификатор — это запрос; шлюз может обслужить другую модель, и
    тогда это значение — единственный источник истины о том, кто ответил.
    """

    model: str
    type: Literal["served_model"] = "served_model"


@dataclass(frozen=True, slots=True)
class Done:
    finish_reason: str | None = None
    type: Literal["done"] = "done"


ModelEvent = TextDelta | ToolCall | Usage | ServedModel | Done


class ModelAdapter(Protocol):
    """Адаптер провайдера: поток событий одного вызова модели."""

    def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]: ...


@dataclass(frozen=True, slots=True)
class AdapterConfig:
    """Параметры вызова: адрес, ключ на время вызова, таймаут и транспорт для тестов."""

    base_url: str
    api_key: str
    timeout_seconds: float
    transport: httpx.AsyncBaseTransport | None = None


class BaseAdapter:
    """Общий HTTP-слой адаптеров: проверка адреса, таймауты и нормализация ошибок."""

    def __init__(self, config: AdapterConfig) -> None:
        self._config = config

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        """Вызывает модель и отдаёт события по мере получения."""

        # Адрес проверяется перед каждым вызовом: пользовательский base URL не должен
        # уводить сервер во внутреннюю сеть (D9).
        url = await validate_provider_base_url(self._config.base_url)
        body = self._build_body(request)
        headers = self._headers()
        if request.session_id:
            headers[SESSION_HEADER] = request.session_id
        transport = (
            self._config.transport if self._config.transport is not None else PinnedSSRFTransport()
        )
        try:
            async with httpx.AsyncClient(
                timeout=self._config.timeout_seconds,
                transport=transport,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                if request.stream:
                    async with client.stream(
                        "POST", self._endpoint(url), headers=headers, json=body
                    ) as response:
                        if response.status_code != 200:
                            await self._raise_for_status(response, await response.aread())
                        async for event in self._parse_stream(response):
                            yield event
                else:
                    response = await client.post(self._endpoint(url), headers=headers, json=body)
                    if response.status_code != 200:
                        await self._raise_for_status(response, response.content)
                    for event in self._parse_response(response):
                        yield event
        except httpx.TimeoutException as exc:
            raise ProviderError(ProviderErrorCode.TIMEOUT) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(ProviderErrorCode.UNAVAILABLE) from exc

    def _endpoint(self, base_url: str) -> str:
        raise NotImplementedError

    def _headers(self) -> dict[str, str]:
        raise NotImplementedError

    def _build_body(self, request: ModelRequest) -> dict[str, Any]:
        raise NotImplementedError

    async def _parse_stream(self, response: httpx.Response) -> AsyncIterator[ModelEvent]:
        async for frame in iter_sse_frames(response.aiter_bytes()):
            yield Done(finish_reason=frame.event)

    def _parse_response(self, response: httpx.Response) -> Iterator[ModelEvent]:
        raise NotImplementedError

    async def _raise_for_status(self, response: httpx.Response, body: bytes) -> NoReturn:
        text = body.decode("utf-8", errors="replace")
        raise ProviderError(
            _code_for_failure(response.status_code, text), status_code=response.status_code
        )


def _code_for_failure(status_code: int, body: str) -> ProviderErrorCode:
    if status_code == 400 and mentions_context_limit(body):
        return ProviderErrorCode.CONTEXT_TOO_LARGE
    return error_code_for_status(status_code)


def mentions_context_limit(body: str) -> bool:
    """Текст ответа упоминает переполнение окна контекста."""

    lowered = body.lower()
    return any(marker in lowered for marker in _CONTEXT_TOO_LARGE_MARKERS)


def decode_frame(data: str) -> dict[str, Any]:
    """Разбирает JSON кадра; не-JSON и не-объект — нарушение протокола."""

    try:
        payload = json.loads(data)
    except ValueError as exc:
        raise ProviderError(
            ProviderErrorCode.PROTOCOL, message="Кадр потока не содержит JSON"
        ) from exc
    if not isinstance(payload, dict):
        raise ProviderError(
            ProviderErrorCode.PROTOCOL, message="Кадр потока не является объектом JSON"
        )
    return payload


def decode_json_object(raw: str) -> dict[str, Any]:
    """Разбирает JSON-объект (аргументы тулза или тело ответа)."""

    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise ProviderError(
            ProviderErrorCode.PROTOCOL, message="Ответ провайдера не содержит JSON"
        ) from exc
    if not isinstance(payload, dict):
        raise ProviderError(
            ProviderErrorCode.PROTOCOL, message="Ответ провайдера не является объектом JSON"
        )
    return payload


def parse_tool_arguments(raw: str) -> dict[str, Any]:
    """Аргументы тулза: пустая строка — пустой объект, иначе JSON-объект."""

    if not raw.strip():
        return {}
    return decode_json_object(raw)


def code_for_error_payload(error: Any) -> ProviderErrorCode:
    """Код по объекту `error` из ответа или кадра потока."""

    if isinstance(error, dict):
        text = str(error.get("message") or error.get("type") or error.get("code") or "")
        if mentions_context_limit(text):
            return ProviderErrorCode.CONTEXT_TOO_LARGE
    return ProviderErrorCode.PROTOCOL
