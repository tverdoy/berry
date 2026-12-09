# Установка berry

Инструкция установки на чистый сервер: требования, переменные окружения, генерация
мастер-ключа, запуск стека, bootstrap первого пользователя, проверки готовности,
режим песочницы, расписание бэкапа и порядок обновления.

Каждый шаг проверяется машинно: процедура `backend/scripts/verify_install.py`
проверяет базу, ревизию миграций, демон песочницы, мастер-ключ и вход первого
пользователя, а CI-задание `install-clean-server` выполняет установку на чистом
раннере. Эксплуатационные процедуры — в [docs/OPERATIONS.md](OPERATIONS.md).

## Требования

| Что | Версия | Зачем |
|---|---|---|
| Python | 3.12 | backend и скрипты эксплуатации |
| uv | 0.5.9 и новее | зависимости backend (`uv sync`) |
| Docker | с плагином Compose v2 | стек сервисов из `deploy/compose.yaml` |
| Node.js | 22 | frontend (сборка и e2e) |
| pnpm | 12.16.1 и новее | зависимости frontend |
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
| `BERRY_DATABASE_URL` | подключение к Postgres | да |
| `BERRY_MASTER_KEY` | ключ шифрования секретов провайдеров и репозиториев | да |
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

Мастер-ключ шифрует ключи провайдеров и токены репозиториев. Он не попадает в
бэкап и хранится отдельно от него: копия базы без ключа бесполезна.

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Полученное значение записывается в `.env` как `BERRY_MASTER_KEY`. Ключ
хранится в менеджере паролей или в хранилище секретов хоста, файл с ключом
создаётся с правами `0600` и не попадает в репозиторий. При смене ключа
зашифрованные секреты перестают читаться: ключ не ротируется без перешифрования
секретов.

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
curl -s localhost:8000/health/live
curl -s localhost:8000/health/ready
cd backend && uv run python scripts/verify_install.py --username owner --password-stdin < password.txt
```

`/health/ready` отвечает `503`, пока база недоступна или схема отстаёт от
текущего релиза: `make migrate` приводит схему к актуальной ревизии.
Процедура `verify_install.py` проверяет базу, ревизию миграций, демон
песочницы, мастер-ключ и вход первого пользователя; любое нарушение даёт
ненулевой код возврата.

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

Бэкап снимается процедурой `backend/scripts/backup_restore.py`. Файл дампа
создаётся с правами `0600` вне репозитория, мастер-ключа в дампе нет.

```bash
cd backend && uv run python scripts/backup_restore.py backup --output /var/backups/berry/berry.dump
```

Ежедневное снятие дампа и ежемесячная проверка восстановления оформляются
cron-задачей или таймером systemd; расписание и порядок восстановления описаны
в разделе «Резервное копирование» файла `docs/OPERATIONS.md`. Проверка
восстановления разворачивает дамп в чистую базу, сверяет счётчики состояния и
контрольную сумму журнала событий и возвращает ненулевой код при расхождении.

Состояние бэкапа процедура пишет в файл `BERRY_BACKUP_STATE_PATH`, а API и воркер читают
его перед отдачей `/metrics`. Без этой настройки метрики бэкапа остаются нулевыми и алерты
`BackupStale` и `RestoreCheckFailed` не срабатывают. Каталог файла должен быть доступен
процедуре на запись, а API и воркеру — на чтение.

## Порядок обновления

1. Снять бэкап: `scripts/backup_restore.py backup`.
2. Остановить запись: `make` — остановить сервисы `api` и `worker`.
3. Применить миграции: `make migrate`.
4. Запустить сервисы и проверить готовность: `make up`, `/health/ready`.
5. Проверить установку: `scripts/verify_install.py`.

Подробный порядок с командами и правилом отката — в разделе «Обновление
установки и откат» файла `docs/OPERATIONS.md`.
