# Установка berry

Инструкция установки на чистый сервер: требования, переменные окружения, генерация
мастер-ключа, запуск стека, bootstrap первого пользователя, проверки готовности,
режим песочницы, расписание бэкапа и порядок обновления.

Каждый шаг проверяется машинно: `GET /health/live` и `GET /health/ready` проверяют
доступность API, базы и актуальность миграций, `berry migrate` идемпотентно применяет
встроенную SQL-схему, а `berry eval --provider fake` и CI-задания (`rust-integration-and-eval`,
`docker-compose-validate`) подтверждают готовность стека. Эксплуатационные процедуры — в
[docs/OPERATIONS.md](OPERATIONS.md).

## Требования

| Что | Версия | Зачем |
|---|---|---|
| Docker | с плагином Compose v2 | сборка и запуск стека из `deploy/compose.base.yaml` + `deploy/compose.prod.yaml` |
| Rust (`cargo`) | 1.85+ (edition 2024) | опционально на хосте для локальной сборки бинарников `berry` и `berry-sandbox-agent` |
| Node.js | 22 | опционально на хосте для локальной сборки frontend и e2e |
| pnpm | 12.16.1 и новее | опционально на хосте для зависимостей frontend |
| Postgres | 16 | состояние, журнал событий, очередь |
| Диск | от 20 ГБ | образы, тома Postgres, каталог песочниц |

Рекомендуемый ресурс сервера: 4 ядра CPU, 8 ГБ памяти, 40 ГБ диска. Демон
песочницы в профиле `remote` работает на отдельном хосте — для него нужно ещё
одно место с теми же требованиями.

Порты на хосте: `5433` — Postgres, `8000` — API, `5173` — frontend в режиме
разработки.

## Переменные окружения

Шаблон значений — `deploy/.env.example`. Файл `.env` в корне репозитория не
коммитится: в нём лежит мастер-ключ и пароль базы.

| Переменная | Назначение | Обязательна |
|---|---|---|
| `BERRY_ENVIRONMENT` | режим работы: `development`, `test`, `production` | да |
| `BERRY_DATABASE_URL` | подключение к Postgres (роль `berry_app`) | да |
| `BERRY_RETENTION_DATABASE_URL` | отдельное подключение к Postgres с ролью `berry_retention` для `DETACH PARTITION CONCURRENTLY` | в production (рекомендуется) |
| `BERRY_MASTER_KEY` | ключ шифрования секретов провайдеров и репозиториев (или `BERRY_MASTER_KEYS`) | да |
| `BERRY_SESSION_COOKIE_SECURE` | `true` в production: cookie только по HTTPS | в production |
| `BERRY_TRUST_PROXY_HEADERS` | доверять `X-Forwarded-For` за обратным прокси | нет |
| `BERRY_API_HOST`, `BERRY_API_PORT` | адрес API на хосте | нет |
| `BERRY_CORS_ORIGINS` | список источников CORS | нет |
| `BERRY_LOG_FORMAT`, `BERRY_LOG_LEVEL` | формат и уровень логов | нет |
| `BERRY_OTEL_ENABLED` | трассировки OpenTelemetry | нет |
| `BERRY_SANDBOX_DOCKER_MODE` | режим доступа к демону песочницы | в production |
| `BERRY_SANDBOX_DOCKER_HOST` | адрес демона: путь сокета или `tcp://` | для `rootless` и `remote` |
| `BERRY_SANDBOX_DOCKER_CERT_PATH` | каталог сертификатов TLS демона | для `remote` |
| `BERRY_SANDBOX_UID`, `BERRY_SANDBOX_GID` | владелец кода агента в песочнице | в production и для `rootless` |
| `BERRY_SANDBOX_ROOT`, `BERRY_SANDBOX_HOST_ROOT` | каталог рабочих копий песочницы | нет |
| `BERRY_DOCKER_GID` | группа сокета Docker для воркера | для `local_rootful` |
| `BERRY_GIT_API_BASE_URL` | адрес git-хоста | нет |
| `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS` | доступ к приватным адресам провайдеров | нет |

Полный перечень настроек с значениями по умолчанию — в `deploy/.env.example`;
описание каждой настройки — в `docs/ARCHITECTURE.md` и `docs/OPERATIONS.md`.

## Генерация мастер-ключа

Мастер-ключ шифрует ключи провайдеров, URL прокси провайдеров, MCP-секреты и токены
репозиториев. Он не попадает в бэкап и хранится отдельно от него: копия базы без ключа
бесполезна.

```bash
# Через бинарник berry (локально или внутри контейнера api):
berry crypto keygen
# либо через docker compose:
docker compose -f deploy/compose.yaml run --rm --no-deps api berry crypto keygen
```

Полученное значение записывается в `.env` как `BERRY_MASTER_KEY` (или в `BERRY_MASTER_KEYS=k1:<ключ>`).
Ключ хранится в менеджере паролей или в хранилище секретов хоста, файл с ключом создаётся с
правами `0600` и не попадает в репозиторий. Бесшовная ротация выполняется через `BERRY_MASTER_KEYS`
и команду `berry crypto rewrap` (см. `docs/OPERATIONS.md`).

## Запуск стека

```bash
cp deploy/.env.example .env      # затем впишите BERRY_MASTER_KEY
make up                         # сборка и запуск, ожидание healthy
make ps                         # состояние сервисов
```

Сервисы стека разбиты на `deploy/compose.base.yaml` (общая база), `deploy/compose.dev.yaml`
(локальная разработка с `fake-*` сервисами, подключается через `deploy/compose.yaml`) и
`deploy/compose.prod.yaml` (production с `frontend` Nginx/TLS, `egress-proxy` на `--internal`
сети `berry-egress-net`, без dev-учёток и фиктивных сервисов):

| Сервис | Роль |
|---|---|
| `postgres` | состояние, журнал событий, очередь задач (роли `berry_app` и `berry_retention`) |
| `migrate` | применение миграций отдельным шагом до запуска API и воркера |
| `api` | REST и SSE, аутентификация, разграничение прав (target `api` в `backend/Dockerfile`) |
| `worker` | фоновые задачи, проекции, исполнение ходов агента (target `worker` + `tini`) |
| `frontend` | production-сборка Vite за Nginx (`frontend/Dockerfile`, security headers, 403 на внешний `/metrics`) |
| `egress-proxy` | контролируемый выход песочниц из `--internal` сети `berry-egress-net` |
| `sandbox-init` | права на каталог песочниц до старта воркера |
| `fake-provider` | только dev: фиктивный OpenAI-совместимый провайдер для проверок без внешних ключей |
| `fake-git-host` | только dev: фиктивный git-хост: pull request без внешнего GitHub |
| `fake-mcp` | только dev: фиктивный MCP-сервер для проверок без внешнего сервера |

Взаимоисключающие профили production-воркера `worker-rootless` (`--profile rootless`) и
`worker-remote` (`--profile remote`) исключают доступ воркера к корневому сокету Docker.
Для ротации ключей шифрования поддерживается `BERRY_MASTER_KEYS=kid1:key1,kid2:key2`
(ключ первого `kid` используется для новых записей, старые ключи расшифровываются прозрачно).

## Bootstrap первого пользователя

Первый пользователь установки создаётся один раз, пока в базе нет ни одного
пользователя:

```bash
curl -sS -X POST http://localhost:8000/api/auth/bootstrap \
  -H 'Content-Type: application/json' \
  -d '{"username":"owner","password":"<пароль>","workspace_name":"Основной workspace"}'
```

Пароль выбирается оператором: длина от 12 символов, он не должен совпадать с
паролем из примеров. После bootstrap регистрация по приглашению — единственный
способ завести второго пользователя.

## Проверки готовности

```bash
curl -fsS http://localhost:8000/health/live
curl -fsS http://localhost:8000/health/ready
docker compose -f deploy/compose.yaml ps
```

`/health/ready` отвечает `503`, пока база недоступна или схема отстаёт от
текущего релиза: `docker compose -f deploy/compose.yaml run --rm migrate` (или `make migrate`,
вызывающий `berry migrate`) приводит схему к актуальной версии. После bootstrap проверьте вход
первого пользователя (`POST /api/auth/login`), статус демона песочницы в логах `worker`
(`worker.sandbox_daemon_ready`) и метрики `sandbox_daemon_reachable == 1` на `/metrics` воркера.

## Режим песочницы

Демон песочницы запускает контейнеры с кодом агента. Способ доступа к нему —
настройка `BERRY_SANDBOX_DOCKER_MODE`:

| Режим | Где допустим | Что требуется |
|---|---|---|
| `local_rootful` | только разработка | сокет Docker хоста, группа `BERRY_DOCKER_GID` |
| `rootless` | разработка и production | демон пользователя, `BERRY_SANDBOX_UID` и `BERRY_SANDBOX_GID` |
| `remote` | production | отдельный хост по TLS, `BERRY_SANDBOX_DOCKER_HOST` и `BERRY_SANDBOX_DOCKER_CERT_PATH` |
| `proxy` | только разработка | ограниченный прокси сокета |

В production `local_rootful` и `proxy` запрещены: корневой сокет Docker
равносилен root на хосте. В профиле `remote` каталог песочниц должен быть
доступен обоим хостам по одинаковому абсолютному пути — иначе рабочая копия
окажется пустой. Каталог песочниц на хосте задаёт `BERRY_SANDBOX_HOST_ROOT`,
внутри контейнера — `BERRY_SANDBOX_ROOT`; значения должны совпадать.

## Расписание бэкапа

Бэкап снимается стандартной утилитой `pg_dump -Fc` с правами файла `0600` (`umask 077`) в
каталог `0700` вне репозитория; мастер-ключа в дампе нет.

```bash
install -d -m 0700 /var/backups/berry
umask 077
docker compose -f deploy/compose.yaml exec -T postgres \
  pg_dump -U berry -d berry -Fc > /var/backups/berry/berry-$(date -u +%Y%m%dT%H%M%SZ).dump
```

Ежедневное снятие дампа и ежемесячная проверка восстановления оформляются
cron-задачей или таймером systemd; расписание и порядок восстановления через `pg_restore` и
`berry migrate` описаны в разделе «Резервное копирование и ротация ключей» файла
`docs/OPERATIONS.md`.

Состояние проверок бэкапа фиксируется в таблице `ops_backup_runs` (и при необходимости в
файле `BERRY_BACKUP_STATE_PATH`), откуда API и воркер экспортируют метрики для алертов
`BackupStale` и `RestoreCheckFailed`.

## Порядок обновления

1. Снять бэкап: `pg_dump -Fc` (см. раздел «Расписание бэкапа»).
2. Остановить запись: `docker compose -f deploy/compose.yaml stop api worker`.
3. Применить встроенные SQL-миграции: `docker compose -f deploy/compose.yaml run --rm migrate` (выполняет `berry migrate`).
4. Запустить сервисы: `docker compose -f deploy/compose.yaml up -d`.
5. Проверить готовность: `curl -fsS http://localhost:8000/health/ready` и `docker compose -f deploy/compose.yaml ps`.

Подробный порядок с командами и правилом отката — в разделе «Обновление
установки и откат» файла `docs/OPERATIONS.md`.
