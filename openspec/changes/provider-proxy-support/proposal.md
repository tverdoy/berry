# Proposal

## Why

В self-hosted и корпоративных инсталляциях `berry` прямой исходящий доступ API и воркера к внешним LLM-провайдерам (OpenAI, Anthropic и совместимым шлюзам) часто ограничен сетевым периметром, корпоративным прокси или региональными блокировками. Сейчас реестр провайдеров (`/providers`) выполняет только прямые подключения к `base_url` (`trust_env=False`), из-за чего администраторы workspace не могут направить трафик конкретного провайдера через HTTP-, HTTPS- или SOCKS5-прокси.

## What Changes

- **Опциональный Proxy URL у провайдера моделей (`http`, `https`, `socks5`)**: в модель провайдера и REST API `/api/workspaces/{workspace_id}/providers` добавляется необязательная настройка прокси (`http://...`, `https://...`, `socks5://...`) с поддержкой опциональных учётных данных `user:password@host:port`, возможностью обновлять провайдера без повторного ввода учётных данных прокси и явно очищать настроенный прокси.
- **Шифрование учётных данных прокси at rest и маскирование наружу**: полный Proxy URL шифруется конвертом AES-256-GCM `v2.<kid>` с привязкой AAD к провайдеру и участвует в ротации `berry crypto rewrap`; ответы API и поверхность `/providers` отдают только замаскированный адрес без пароля (`scheme://user:********@host:port` или `scheme://host:port`), а события аудита, логи, трейсы, тексты ошибок и фильтр редакции секретов исключают утечку учётных данных прокси.
- **Сетевая политика прокси с сохранением локального DNS-pinning для `base_url`**: для хоста прокси разрешаются публичные, приватные (RFC1918, CGNAT/Tailscale) и loopback-адреса (локальные туннели и sidecar-контейнеры в Docker-сети), но блокируются link-local, адреса cloud metadata (`169.254.0.0/16`, `fe80::/10`, `100.100.100.200`, `fd00:ec2::254`) и неюникастовые диапазоны как при сохранении, так и при установлении соединения; при этом целевой `base_url` провайдера всегда резолвится и проверяется локальным DNS сервера `berry` с передачей прокси проверенного IP (`PinnedSSRFTransport`) и сохранением `Host` и TLS SNI для всех трёх схем (`http`, `https`, `socks5`).
- **Проксирование вызовов рантайма, проверки подключения и управление в `/providers`**: общий пул `httpx.AsyncClient` адаптеров LLM (ходы агента, компактизация, саб-агенты, fallback-цепочка) и маршрут проверки подключения `POST .../providers/{provider_id}/check` маршрутизируют трафик через прокси провайдера (с подключением зависимости `httpx[socks]` / `socksio`), а форма и карточки провайдеров на экране `/providers` позволяют задавать, менять, сбрасывать и просматривать замаскированный Proxy URL.

## Capabilities

### New Capabilities

### Modified Capabilities
- `model-providers`: добавление опционального прокси провайдера (`http`, `https`, `socks5`) с шифрованием at rest и маскированием учётных данных, проверкой адреса прокси против link-local/cloud metadata, туннелированием к проверенному IP `base_url` через `PinnedSSRFTransport`, использованием прокси в адаптерах и проверке подключения, аудитом изменений и управлением на экране `/providers`.

## Impact

- **Схема БД и миграции:** обратимая expand-миграция Alembic для таблицы `model_providers` (`encrypted_proxy_url`, `proxy_url_mask`), поддержка перешифрования прокси в `backend/app/cli/crypto.py` (`berry crypto rewrap`).
- **Backend (`backend/app/agent/`, `backend/app/api/routes/providers.py`, `backend/app/core/redaction.py`):** валидация, нормализация, шифрование и маскирование Proxy URL; расширение `PinnedSSRFTransport` и пула клиентов в `urls.py`, `adapters/base.py`, `connection.py`, `loop.py` для туннелей `http`, `https` и `socks5` с корректным разделением TLS SNI прокси и целевого провайдера; редакция `socks5://user:pass@` в `redaction.py`.
- **Зависимости:** переход с `httpx>=0.28.0` на `httpx[socks]>=0.28.0` (`socksio`) в `backend/pyproject.toml` и `backend/uv.lock`.
- **Frontend (`frontend/src/surfaces/model-providers/`, `frontend/src/api/types.ts`):** расширение контракта `ModelProvider` / `ProviderInput`, поле `Proxy URL` и управление сохранением/очисткой в `ProviderForm.tsx`, отображение замаскированного прокси в карточке провайдера `ModelProvidersPage.tsx`.
- **Тесты и документация:** unit- и integration-тесты валидации URL, DNS-pinning через HTTP/HTTPS/SOCKS5 прокси, маскирования и ротации ключей, тесты UI `/providers`, обновление `docs/AGENT_RUNTIME.md` и `docs/SECURITY.md`.
