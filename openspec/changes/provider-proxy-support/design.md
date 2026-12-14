# Design

## Context

Мотивация и продуктовый объём изменения описаны в `proposal.md`, нормативные требования — в `specs/model-providers/spec.md`.

Текущее устройство контура провайдеров моделей:
- `ModelProvider` (`backend/app/agent/models.py`) хранит `base_url`, `encrypted_key` (конверт AES-256-GCM `v2.<kid>`), `key_mask` и `extra_headers`.
- Все обращения к LLM-провайдерам (`BaseAdapter` в `backend/app/agent/adapters/base.py` и `check_connection` в `backend/app/agent/connection.py`) создают `httpx.AsyncClient(trust_env=False, follow_redirects=False)` поверх `PinnedSSRFTransport` (`backend/app/agent/urls.py`).
- `PinnedSSRFTransport` резолвит хост `base_url` локально, проверяет все IP через `is_blocked_address` (`ip.is_global`, если не включён dev-флаг `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS`), переписывает хост URL на проверенный IP и передаёт оригинальный `Host` и `extensions["sni_hostname"]`.
- Адаптеры переиспользуют пул `_SHARED_CLIENTS` по ключу `(loop_id, allow_private, connect_timeout, read_timeout, write_timeout)`.
- В `backend/pyproject.toml` установлен `httpx>=0.28.0` (`httpcore 1.0.9`) без пакета `socksio`, необходимого `httpcore.AsyncSOCKSProxy` для схемы `socks5://`.

## Goals / Non-Goals

**Goals:**
- Хранить опциональный `proxy_url` (`http`, `https`, `socks5` с опциональным `user:password@`) в зашифрованном виде (`v2.<kid>`) с криптографической изоляцией AAD от `encrypted_key`, ротацией через `berry crypto rewrap`, маскированием учётных данных в API/UI и редакцией во всех логах/ошибках.
- Разрешить `owner`/`admin` указывать как публичные, так и приватные/loopback-адреса прокси (локальные туннели и sidecar-контейнеры в Docker/LAN), строго блокируя link-local, cloud metadata и неюникастовые адреса при сохранении и перед каждым TCP-подключением к прокси.
- Сохранить локальное разрешение DNS и SSRF-проверку `base_url` на сервере `berry`, передавая прокси проверенный IP целевого провайдера и обеспечивая корректную проверку TLS SNI и сертификата как для самого `https://`-прокси, так и для целевого провайдера поверх туннелей `http`, `https` и `socks5`.
- Изолировать соединения разных прокси в пуле `_SHARED_CLIENTS` без хранения открытых кредов в ключах кэша и без утечки дескрипторов при смене прокси.

**Non-Goals:**
- Изменение `Berry Egress Proxy` для контейнерной песочницы и `stdio` MCP (`BERRY_SANDBOX_EGRESS_PROXY_URL`) либо HTTP-клиентов Git-хостингов (`backend/app/tools/git/`).
- Поддержка переменных окружения `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` (`trust_env` остаётся `False` ради детерминированной изоляции провайдеров внутри workspace).
- Поддержка устаревших протоколов `socks4`/`socks4a`, `socks5h` с удалённым DNS и PAC-скриптов.

## Decisions

### D1. Модель хранения, криптографический AAD и маскирование `proxy_url`

- **Решение:** В таблицу `model_providers` добавляются две nullable-колонки: `encrypted_proxy_url` (`Text`) и `proxy_url_mask` (`String(512)`). Полный нормализованный `proxy_url` шифруется конвертом `v2.<kid>` (`encrypt_secret`) с отдельным `entity_type="model_provider_proxy"` в `build_secret_aad(workspace_id=..., project_id=None, entity_type="model_provider_proxy", entity_id=provider_id)`.
- **Формат маски (`mask_proxy_url`):**
  - Без учётных данных: `socks5://127.0.0.1:1080` (возвращается нормализованный `scheme://host[:port]`).
  - С `username` и непустым `password` (если `username` не распознаётся `is_sensitive_value`): `socks5://user:********@proxy.example.com:1080`.
  - Если указан только `username` без пароля (паттерн передачи токена в поле логина `http://token@proxy:8080` или `http://token:@proxy:8080`) либо `is_sensitive_value(username)`: `http://********@proxy.example.com:8080`.
- **Семантика API (`POST` / `PATCH` / `GET`):**
  - `ProviderRequest` (`POST`): `proxy_url: str | None = None` (пустая строка нормализуется в `None`).
  - `ProviderUpdateRequest` (`PATCH`): различает три состояния через `payload.model_fields_set`: поле `proxy_url` не передано — не менять текущий прокси; передано `null` или `""` — очистить `encrypted_proxy_url` и `proxy_url_mask`; передана непустая строка — провалидировать, зашифровать и обновить маску.
  - `ProviderResponse`: возвращает `proxy_url_mask: str | None` (по аналогии с `key_mask`), чтобы клиент никогда не отправил замаскированную строку со звёздочками обратно в `proxy_url` как настоящий пароль.
  - В событиях аудита `provider.created` и `provider.updated` публикуется булево поле `has_proxy: bool` (и `"proxy_url"` в `changed_fields`), без самого URL.
  - Команда `berry crypto rewrap` (`backend/app/cli/crypto.py`) перешифровывает `ModelProvider.encrypted_proxy_url` наряду с `encrypted_key`.
- **Отвергнутые альтернативы:**
  - *Хранить хост/порт прокси открыто, а пароль в отдельной колонке:* усложняет сборку/экранирование RFC 3986 userinfo и не защищает токен, переданный в поле `username`.
  - *Использовать тот же AAD, что у `encrypted_key`:* позволило бы переставить шифротексты между колонками одной записи без ошибки аутентификации GCM.

### D2. Валидация URL прокси и сетевая политика адресов

- **Решение:** В `backend/app/agent/urls.py` добавляются `validate_provider_proxy_url(url: str) -> str` и `resolve_and_validate_proxy_host(hostname: str) -> list[str]`.
  - Схема проверяется по белому списку `("http", "https", "socks5")`; наличие `hostname` обязательно; непустые `path` (кроме `"/"`), `query` и `fragment` отклоняются с `ValidationError` (`400`); порт обязан лежать в `1..65535` (при отсутствии порта используется стандартный порт схемы: `http -> 80`, `https -> 443`, `socks5 -> 1080`).
  - Функция `is_blocked_proxy_address(address: str) -> bool` разворачивает IPv4-mapped IPv6 (`::ffff:...`) и **отклоняет**:
    - link-local (`169.254.0.0/16`, включая `169.254.169.254`, и `fe80::/10`);
    - облачные metadata-адреса (`100.100.100.200`, AWS IPv6 IMDS `fd00:ec2::254`);
    - устаревший site-local (`fec0::/10`), multicast, unspecified (`0.0.0.0`, `::`), broadcast и зарезервированные диапазоны (`240.0.0.0/4`);
  - При этом **разрешаются** публичные глобальные IP, приватные RFC1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), IPv6 ULA (`fc00::/7`, кроме `fd00:ec2::254`), loopback (`127.0.0.0/8`, `::1`) и CGNAT/Tailscale (`100.64.0.0/10`, кроме `100.100.100.200`).
- **Отвергнутые альтернативы:**
  - *Проверять адрес прокси только при сохранении в БД:* оставляет окно DNS rebinding, при котором публичное доменное имя прокси позже переключается на `169.254.169.254`.

### D3. Совместная работа `PinnedSSRFTransport` и `httpcore` для `http`, `https` и `socks5` прокси

- **Решение:**
  1. В `backend/pyproject.toml` зависимость `httpx>=0.28.0` заменяется на `httpx[socks]>=0.28.0` (добавляет pure-Python пакет `socksio`).
  2. Целевой `base_url` всегда проходит стандартный `resolve_and_validate_host` и DNS-pinning в `PinnedSSRFTransport`: запрос получает проверенный `pinned_ip` (в квадратных скобках для IPv6 в `httpx.URL`) и оригинальный заголовок `Host`.
  3. Для обхода двух особенностей `httpcore 1.0.9` при работе с pinned IP через прокси (`AsyncTunnelHTTPConnection` пробрасывает `request.extensions` в `CONNECT`-запрос к самому прокси и использует `self._remote_origin.host`, т.е. `pinned_ip`, вместо `sni_hostname` в `stream.start_tls` после `CONNECT`) создаётся сетевой бэкенд `_PinnedProxyNetworkBackend(httpcore.AsyncNetworkBackend)`, передаваемый в пул `httpcore.AsyncHTTPProxy` / `httpcore.AsyncSOCKSProxy`:
     - `connect_tcp` резолвит и валидирует хост прокси через `resolve_and_validate_proxy_host`, открывает TCP-соединение напрямую к проверенному `proxy_ip` и возвращает обёртку `_PinnedTLSStream`.
     - Для `https://`-прокси первый вызов `start_tls` на потоке относится к TLS-соединению с самим прокси и использует `server_hostname = proxy_hostname`, а `extensions["sni_hostname"]` целевого провайдера не передаётся во внешний `CONNECT`, чтобы не сломать проверку сертификата HTTPS-прокси.
     - Вызов `start_tls` туннеля к целевому `https://` провайдеру (первый `start_tls` для `http://`/`socks5://` прокси и второй TLS-in-TLS `start_tls` для `https://` прокси) заменяет `server_hostname == target_pinned_ip` на оригинальный `target_hostname` из контекста запроса (`ContextVar`), обеспечивая штатную проверку TLS SNI и сертификата LLM-провайдера на всех трёх типах прокси.
- **Отвергнутые альтернативы:**
  - *Передать `httpx.AsyncHTTPTransport(proxy=proxy_url)` как `inner` в текущий `PinnedSSRFTransport` без кастомного `AsyncNetworkBackend`:* в `httpcore 1.0.9` падает с `SSLCertVerificationError` (IP mismatch) на HTTP/HTTPS `CONNECT`-прокси при подключении к pinned IP и ломает SNI самого `https://`-прокси.
  - *Отключать локальный DNS-pinning `base_url` при включённом прокси:* противоречит принятой политике безопасности — прокси мог бы разрешить домен провайдера во внутренний адрес своей сети.

### D4. Пул клиентов, обработка ошибок прокси и редакция секретов

- **Решение:**
  - `AdapterConfig`, `create_adapter`, `build_adapter` и `check_connection` принимают `proxy_url: str | None = None`.
  - Ключ `_SHARED_CLIENTS` расширяется до `(loop_id, allow_private, connect_timeout, read_timeout, write_timeout, proxy_fingerprint)`, где `proxy_fingerprint` — `SHA-256` от `proxy_url` (или `None`). Размер `_SHARED_CLIENTS` ограничивается сверху (`MAX_SHARED_CLIENTS = 32` с LRU-вытеснением), чтобы ротация прокси не накапливала неиспользуемые пулы.
  - Сбои прокси (`httpcore.ProxyError`, `httpx.ProxyError`, ошибки TLS/таймауты) отображаются в `ProviderErrorCode.TIMEOUT` / `ProviderErrorCode.UNAVAILABLE` без включения сырого URL прокси в текст ошибки, благодаря чему `call_model` штатно переключается на следующую модель fallback-цепочки.
  - В `backend/app/core/redaction.py` регулярное выражение `_URL_CREDENTIALS_PATTERN` дополняется схемами `socks5` и `socks5h`.

### D5. UX управления прокси на поверхности `/providers`

- **Решение:**
  - В `ProviderForm.tsx` добавляется необязательное текстовое поле `Proxy URL` (`http://`, `https://`, `socks5://`).
  - При редактировании провайдера с уже заданным `provider.proxy_url_mask` поле ввода по умолчанию пустое (write-only защита секрета), под полем отображается текущий замаскированный адрес и действие «Сбросить прокси» (с возможностью отменить сброс до сохранения). Пустое поле без флага сброса не включает `proxy_url` в `PATCH`-запрос; ввод нового URL отправляет новое значение; выбранный сброс отправляет `proxy_url: null`.
  - В карточке провайдера `ModelProvidersPage.tsx` в списке параметров добавляется строка `Прокси` с `provider.proxy_url_mask` либо подписью `прямое подключение`.

## Risks / Trade-offs

- **[TLS-in-TLS при `https://` прокси к `https://` провайдеру]** → Разделение первого (к прокси) и второго (к целевому провайдеру) `start_tls` в `_PinnedTLSStream` покрывается отдельным тестом с двумя разными TLS-сертификатами (`proxy.example` и `api.example`).
- **[Форматирование IPv6-литералов между `httpx.URL` и `socksio`]** → `httpx.URL` хранит IPv6 в скобках в `netloc`, но `url.host` и `socksio` ожидают чистый IP без скобок; покрывается unit-тестом DNS-pinning с IPv6-адресом (`2606:2800:...` и `::1`) для `http` и `socks5`.
- **[Случайная перезапись пароля прокси маской `********` при редактировании формы]** → Ответ API отдаёт поле `proxy_url_mask`, а поле ввода `proxy_url` в форме редактирования остаётся write-only по тому же паттерну, что и `api_key` / `key_mask`.
- **[Утечка сокетов при частой смене `proxy_url`]** → Ключ пула хранит только SHA-256 отпечаток, при LRU-вытеснении и на остановке воркера/API (`close_shared_clients`) пулы корректно закрываются.

## Migration Plan

1. **Expand-миграция БД:** выпустить линейную миграцию Alembic `0027_provider_proxy` (`down_revision = "0026_v2_engineering_ops"`), добавляющую два nullable-столбца `encrypted_proxy_url` и `proxy_url_mask` в `model_providers`. В PostgreSQL добавление nullable-колонок без `DEFAULT` выполняется мгновенно (metadata-only) без перезаписи таблицы и блокировки чтения.
2. **Обратная совместимость:** существующие записи провайдеров имеют `NULL` в обеих колонках и продолжают работать через прямое соединение без миграции данных.
3. **Откат (`downgrade`):** `downgrade -1` удаляет колонки `proxy_url_mask` и `encrypted_proxy_url`; проверить цикл `upgrade head -> downgrade -1 -> upgrade head` и единственность головы (`alembic heads`, `alembic check`).
