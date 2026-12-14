"""Контракт адаптера модели v2: структурированные блоки, пул HTTP, ретраи и `Retry-After` (D8).

Ключевые изменения v2:
- добавлены `ThinkingBlock`, `ThinkingDelta`, `cache_creation_tokens`, `reasoning_tokens`;
- удалён глобальный сторонний заголовок `x-opencode-session`: передаются только
  настроенные на провайдере `extra_headers`;
- общий пул `httpx.AsyncClient` с раздельными таймаутами `connect`/`read`/`write` и
  `PinnedSSRFTransport` (`follow_redirects=False`, `trust_env=False`);
- `ValidationError` при проверке адреса преобразуется в `ProviderError`;
- транзиентные сбои (`429`, `500/502/503/529`, сеть) до первого чанка повторяются с
  backoff и учётом заголовка `Retry-After`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import OrderedDict
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal, NoReturn, Protocol

import httpcore
import httpx

from app.agent.errors import ProviderError, ProviderErrorCode, error_code_for_status
from app.agent.sse import iter_sse_frames
from app.agent.urls import PinnedSSRFTransport, validate_provider_base_url
from app.core.config import get_settings
from app.core.errors import ValidationError

ANTHROPIC_VERSION = "2023-06-01"

# Заголовки, которые запрещено переопределять через `ModelProvider.extra_headers`.
FORBIDDEN_PROVIDER_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "upgrade",
        "authorization",
        "x-api-key",
    }
)

# Максимальная задержка ретрая по `Retry-After` (сек).
MAX_RETRY_AFTER_SECONDS = 30.0
BASE_RETRY_BACKOFF_SECONDS = 0.5

# Статусы HTTP, подлежащие повтору до получения первого чанка.
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 529})

# Признаки переполнения контекста в теле ответа: тело нужно только для выбора кода и
# в ошибку не попадает.
_CONTEXT_TOO_LARGE_MARKERS = (
    "context_length_exceeded",
    "maximum context length",
    "prompt is too long",
    "context window",
    "too many tokens",
)

# Максимальное число кэшируемых HTTP-пулов с LRU-вытеснением (D4).
MAX_SHARED_CLIENTS = 32

_SharedClientKey = tuple[int, bool, float, float, float, str | None]

# Общий LRU-пул `httpx.AsyncClient` по ключу
# `(loop_id, allow_private, connect, read, write, sha256(proxy_url))`.
_SHARED_CLIENTS: OrderedDict[_SharedClientKey, httpx.AsyncClient] = OrderedDict()


def _proxy_fingerprint(proxy_url: str | None) -> str | None:
    """SHA-256 отпечаток URL прокси: ключ кэша никогда не содержит открытых кредов."""

    if not proxy_url:
        return None
    return hashlib.sha256(proxy_url.encode("utf-8")).hexdigest()


async def _get_shared_client(
    *,
    allow_private: bool,
    connect_timeout: float,
    read_timeout: float,
    write_timeout: float,
    proxy_url: str | None = None,
) -> httpx.AsyncClient:
    """Возвращает переиспользуемый `httpx.AsyncClient` с `PinnedSSRFTransport` и LRU-лимитом."""

    loop = asyncio.get_running_loop()
    key: _SharedClientKey = (
        id(loop),
        allow_private,
        connect_timeout,
        read_timeout,
        write_timeout,
        _proxy_fingerprint(proxy_url),
    )
    client = _SHARED_CLIENTS.get(key)
    if client is not None:
        if not client.is_closed:
            _SHARED_CLIENTS.move_to_end(key)
            return client
        del _SHARED_CLIENTS[key]

    while len(_SHARED_CLIENTS) >= MAX_SHARED_CLIENTS:
        _evicted_key, evicted_client = _SHARED_CLIENTS.popitem(last=False)
        if not evicted_client.is_closed:
            await evicted_client.aclose()

    limits = httpx.Limits(max_connections=100, max_keepalive_connections=20)
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(
            connect=connect_timeout,
            read=read_timeout,
            write=write_timeout,
            pool=connect_timeout,
        ),
        transport=PinnedSSRFTransport(
            allow_private=allow_private,
            proxy_url=proxy_url,
            limits=limits,
        ),
        follow_redirects=False,
        trust_env=False,
        limits=limits,
    )
    _SHARED_CLIENTS[key] = client
    return client


async def close_shared_clients() -> None:
    """Закрывает все общие HTTP-клиенты пула (вызывается на остановке приложения/воркера)."""

    clients = list(_SHARED_CLIENTS.values())
    _SHARED_CLIENTS.clear()
    for client in clients:
        if not client.is_closed:
            await client.aclose()


@dataclass(frozen=True, slots=True)
class TextBlock:
    text: str


@dataclass(frozen=True, slots=True)
class ThinkingBlock:
    """Блок рассуждений модели (`thinking` + `signature` для Anthropic / reasoning для OpenAI)."""

    thinking: str
    signature: str | None = None


@dataclass(frozen=True, slots=True)
class ToolCallBlock:
    """Вызов тулза в сообщении ассистента с оригинальным `id` провайдера."""

    id: str
    name: str
    arguments: dict[str, Any]
    execution_id: str | None = None


@dataclass(frozen=True, slots=True)
class ToolResultBlock:
    """Результат вызова тулза с кодом ошибки и флагом усечения."""

    tool_call_id: str
    content: str
    is_error: bool = False
    error_code: str | None = None
    execution_id: str | None = None
    name: str | None = None
    truncated: bool = False
    artifact_id: str | None = None


ContentBlock = TextBlock | ThinkingBlock | ToolCallBlock | ToolResultBlock
Role = Literal["system", "user", "assistant", "tool"]


@dataclass(frozen=True, slots=True)
class Message:
    """Нейтральное сообщение: роль и кортеж типизированных блоков содержимого."""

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
    """Нейтральный запрос к модели: сообщения, диалектные параметры и capability-флаги."""

    model: str
    messages: tuple[Message, ...]
    max_output_tokens: int
    temperature: float | None = None
    stream: bool = True
    tools: tuple[ToolDefinition, ...] = ()
    prompt_caching: bool = False
    session_id: str | None = None
    max_tokens_param: str = "max_tokens"
    supports_temperature: bool = True
    supports_stream_options: bool = True
    extended_thinking: bool = False


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str
    type: Literal["text_delta"] = "text_delta"


@dataclass(frozen=True, slots=True)
class ThinkingDelta:
    """Потоковая дельта рассуждений (`thinking`/`reasoning_content`) и подпись."""

    thinking: str
    signature: str | None = None
    type: Literal["thinking_delta"] = "thinking_delta"


@dataclass(frozen=True, slots=True)
class ToolCall:
    """Собранный вызов тулза; при битом JSON заполняется `arguments_error`."""

    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str | None = None
    arguments_error: str | None = None
    type: Literal["tool_call"] = "tool_call"


@dataclass(frozen=True, slots=True)
class Usage:
    """Токены вызова: `input_tokens` включает кэш; отдельно `cache_creation` и `reasoning`."""

    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0
    cache_creation_tokens: int = 0
    reasoning_tokens: int = 0
    type: Literal["usage"] = "usage"


@dataclass(frozen=True, slots=True)
class ServedModel:
    """Идентификатор модели, сообщённый провайдером в ответе (D15)."""

    model: str
    type: Literal["served_model"] = "served_model"


@dataclass(frozen=True, slots=True)
class Done:
    finish_reason: str | None = None
    type: Literal["done"] = "done"


ModelEvent = TextDelta | ThinkingDelta | ToolCall | Usage | ServedModel | Done


class ModelAdapter(Protocol):
    """Адаптер провайдера: поток событий одного вызова модели."""

    def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]: ...


@dataclass(frozen=True, slots=True)
class AdapterConfig:
    """Параметры вызова: адрес, ключ, опциональный прокси, таймауты, `extra_headers` и транспорт."""

    base_url: str
    api_key: str
    timeout_seconds: float
    proxy_url: str | None = None
    transport: httpx.AsyncBaseTransport | None = None
    extra_headers: Mapping[str, str] = field(default_factory=dict)
    connect_timeout_seconds: float | None = None
    write_timeout_seconds: float | None = None
    max_retries: int | None = None


class BaseAdapter:
    """Общий HTTP-слой адаптеров: пул, SSRF-проверка, ретраи с `Retry-After` и нормализация."""

    def __init__(self, config: AdapterConfig) -> None:
        self._config = config

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        """Вызывает модель с ретраями транзиентных сбоев до первого чанка."""

        try:
            url = await validate_provider_base_url(self._config.base_url)
        except ValidationError as exc:
            raise ProviderError(ProviderErrorCode.UNAVAILABLE, message=exc.message) from exc

        body = self._build_body(request)
        headers = self._merged_headers()
        settings = get_settings()
        max_retries = (
            self._config.max_retries
            if self._config.max_retries is not None
            else (0 if self._config.transport is not None else settings.agent_provider_max_retries)
        )
        connect_timeout = (
            self._config.connect_timeout_seconds
            if self._config.connect_timeout_seconds is not None
            else settings.agent_provider_connect_timeout_seconds
        )
        write_timeout = (
            self._config.write_timeout_seconds
            if self._config.write_timeout_seconds is not None
            else settings.agent_provider_write_timeout_seconds
        )

        attempt = 0
        while True:
            emitted = False
            try:
                async for event in self._execute_once(
                    url=url,
                    headers=headers,
                    body=body,
                    stream=request.stream,
                    connect_timeout=connect_timeout,
                    write_timeout=write_timeout,
                    allow_private=settings.agent_allow_private_provider_urls,
                ):
                    if isinstance(event, TextDelta | ThinkingDelta | ToolCall):
                        emitted = True
                    yield event
                return
            except ProviderError as exc:
                if not emitted and attempt < max_retries and _is_retryable_error(exc):
                    delay = _retry_delay(attempt, exc.retry_after)
                    attempt += 1
                    await asyncio.sleep(delay)
                    continue
                raise

    async def _execute_once(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        stream: bool,
        connect_timeout: float,
        write_timeout: float,
        allow_private: bool,
    ) -> AsyncGenerator[ModelEvent, None]:
        endpoint = self._endpoint(url)
        try:
            if self._config.transport is not None:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(
                        connect=connect_timeout,
                        read=self._config.timeout_seconds,
                        write=write_timeout,
                        pool=connect_timeout,
                    ),
                    transport=self._config.transport,
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    async for event in self._send(
                        client, endpoint=endpoint, headers=headers, body=body, stream=stream
                    ):
                        yield event
                return

            client = await _get_shared_client(
                allow_private=allow_private,
                connect_timeout=connect_timeout,
                read_timeout=self._config.timeout_seconds,
                write_timeout=write_timeout,
                proxy_url=self._config.proxy_url,
            )
            async for event in self._send(
                client, endpoint=endpoint, headers=headers, body=body, stream=stream
            ):
                yield event
        except httpx.TimeoutException as exc:
            raise ProviderError(ProviderErrorCode.TIMEOUT) from exc
        except (httpx.HTTPError, httpcore.ProxyError, ValidationError) as exc:
            raise ProviderError(ProviderErrorCode.UNAVAILABLE) from exc

    async def _send(
        self,
        client: httpx.AsyncClient,
        *,
        endpoint: str,
        headers: dict[str, str],
        body: dict[str, Any],
        stream: bool,
    ) -> AsyncGenerator[ModelEvent, None]:
        if stream:
            async with client.stream("POST", endpoint, headers=headers, json=body) as response:
                if response.status_code != 200:
                    await self._raise_for_status(response, await response.aread())
                async for event in self._parse_stream(response):
                    yield event
        else:
            response = await client.post(endpoint, headers=headers, json=body)
            if response.status_code != 200:
                await self._raise_for_status(response, response.content)
            for event in self._parse_response(response):
                yield event

    def _merged_headers(self) -> dict[str, str]:
        headers = self._headers()
        for raw_key, raw_val in (self._config.extra_headers or {}).items():
            key = str(raw_key).strip()
            val = str(raw_val)
            if not key or key.lower() in FORBIDDEN_PROVIDER_HEADERS:
                continue
            if "\r" in key or "\n" in key or "\r" in val or "\n" in val:
                continue
            headers[key] = val
        return headers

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
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        raise ProviderError(
            _code_for_failure(response.status_code, text),
            status_code=response.status_code,
            retry_after=retry_after,
        )


def parse_retry_after(value: str | None) -> float | None:
    """Разбирает заголовок `Retry-After` (секунды или HTTP-date) с ограничением сверху."""

    if not value:
        return None
    stripped = value.strip()
    try:
        seconds = float(stripped)
        if seconds >= 0:
            return min(seconds, MAX_RETRY_AFTER_SECONDS)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(stripped)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        delta = (target - datetime.now(UTC)).total_seconds()
        return max(0.0, min(delta, MAX_RETRY_AFTER_SECONDS))
    except (TypeError, ValueError):
        return None


def _is_retryable_error(exc: ProviderError) -> bool:
    if exc.status_code in _RETRYABLE_STATUS_CODES:
        return True
    return exc.code in (
        ProviderErrorCode.RATE_LIMITED,
        ProviderErrorCode.UNAVAILABLE,
        ProviderErrorCode.TIMEOUT,
    )


def _retry_delay(attempt: int, retry_after: float | None) -> float:
    if retry_after is not None:
        return min(retry_after, MAX_RETRY_AFTER_SECONDS)
    return float(min(BASE_RETRY_BACKOFF_SECONDS * (2**attempt), MAX_RETRY_AFTER_SECONDS))


def _code_for_failure(status_code: int, body: str) -> ProviderErrorCode:
    if status_code == 400 and mentions_context_limit(body):
        return ProviderErrorCode.CONTEXT_TOO_LARGE
    if status_code == 529:
        return ProviderErrorCode.UNAVAILABLE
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


def parse_tool_arguments_safe(raw: str) -> tuple[dict[str, Any], str | None]:
    """Безопасный разбор JSON аргументов тулза: при ошибке возвращает `( {}, error_msg )`."""

    if not raw.strip():
        return {}, None
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return {}, f"Невалидный JSON аргументов тулза: {exc}"
    if not isinstance(payload, dict):
        return {}, "Аргументы тулза должны быть JSON-объектом"
    return payload, None


def code_for_error_payload(error: Any) -> ProviderErrorCode:
    """Код по объекту `error` из ответа или кадра потока."""

    if isinstance(error, dict):
        text = str(error.get("message") or error.get("type") or error.get("code") or "")
        if mentions_context_limit(text):
            return ProviderErrorCode.CONTEXT_TOO_LARGE
    return ProviderErrorCode.PROTOCOL
