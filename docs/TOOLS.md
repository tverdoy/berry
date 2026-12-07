# Tools

Phase 3: тулзы агента, политика проекта, подтверждение человека, песочница, git-доставка,
MCP-серверы и саб-агенты. Phase 4 добавляет тулзы офиса — они описаны в разделе
«Тулзы офиса». Требования — в `openspec/changes/archive/2026-12-06-office-tools-sandbox/specs/`,
решения — в `design.md` этого change. Ход агента — в `docs/AGENT_RUNTIME.md`, слои —
в `docs/ARCHITECTURE.md`, права — в `docs/ACCESS.md`, события — в `docs/EVENT_LOG.md`,
метрики — в `docs/OPERATIONS.md`, настройки — в `docs/DEVELOPMENT.md`.

## Слои тулзов

Тулзы — единственный способ, которым агент влияет на проект. Слой состоит из нескольких
частей, и каждая отвечает за одно:

```
   модель                                вызов тулза
      |                                        |
      v                                        v
  catalog.py  ->  policy.py  ->  registry.py  ->  executor.py
  (20 встроенных      (режим        (что модель      (режим, аргументы,
   тулзов и схемы      проекта)      видит и что      запись, подтверждение,
   параметров)                       исполняется)    результат, события)
                                                        |
                        +-------------------------------+----------------+
                        |                               |                |
                   office/approvals.py              sandbox/           git/
                (запрос, решение,              (контейнер,       (рабочая
                 ожидание)                    worktree)          копия, PR)
                                                        |
                                                     mcp/
                                                (HTTP и stdio)
                                                        |
                                                  subagents/
                                              (дочерняя сессия)
```

Путь данных одного вызова тулза:

1. Модель возвращает вызов: имя и аргументы.
2. Реестр хода (`app/tools/registry.py`) даёт привязку: спецификация тулза и способ
   исполнения (встроенная реализация или тулз MCP-сервера).
3. Политика проекта (`app/tools/policy.py`) вычисляет эффективный режим.
4. Исполнитель (`app/tools/executor.py`) проверяет аргументы по схеме, пишет запись
   вызова, при необходимости запрашивает подтверждение, исполняет тулз, редактирует
   результат, пишет итог и публикует события.
5. Результат возвращается модели в контекст хода (см. `docs/AGENT_RUNTIME.md`).

Контракт между слоем тулзов и рантаймом хода — `app/tools/contracts.py`: рантайм видит
только протоколы (`ToolRegistry`, `ToolExecutor`, `ToolOutcome`, `SandboxManager`,
`GitService`, `McpService`, `SubagentService`), а реализации живут в `app/tools/`.
Проверка прав идёт только через policy-слой; обработчики маршрутов права не проверяют.

## Каталог встроенных тулзов

Каталог задан кодом (`app/tools/catalog.py`) и в рантайме не меняется: проект может
переопределить режим, но не состав каталога, не описания и не схемы параметров.
Во всех схемах `additionalProperties: false` — лишний аргумент не проходит схему.
Тулзы офиса Phase 4 описаны в разделе «Тулзы офиса».

| Тулз | Вид | Режим по умолчанию | Approval обязателен | Песочница | Аргументы | Назначение |
|---|---|---|---|---|---|---|
| `fs_read` | builtin | `allowed` | нет | да | `path` (обязательный) | прочитать файл рабочей копии |
| `fs_list` | builtin | `allowed` | нет | да | `path` (по умолчанию `.`) | перечислить каталог рабочей копии |
| `fs_search` | builtin | `allowed` | нет | да | `pattern` (обязательный), `path`, `max_results` (100) | поиск по регулярному выражению |
| `fs_write` | builtin | `allowed` | нет | да | `path`, `content` (оба обязательные) | создать или перезаписать файл |
| `shell_exec` | builtin | `approval_required` | да | да | `command` (обязательный), `timeout_seconds` | команда в контейнере песочницы |
| `git_status` | builtin | `allowed` | нет | да | без аргументов | состояние рабочей копии |
| `git_diff` | builtin | `allowed` | нет | да | `path`, `cached` (false) | изменения рабочей копии |
| `git_log` | builtin | `allowed` | нет | да | `limit` (20) | последние коммиты ветки |
| `git_commit` | builtin | `allowed` | нет | да | `message` (обязательный) | коммит всех изменений ветки |
| `git_push` | builtin | `approval_required` | да | да | без аргументов | публикация ветки в удалённый репозиторий |
| `git_open_pr` | builtin | `approval_required` | да | да | `title` (обязательный), `body`, `base` | публикация ветки и открытие pull request |
| `subagent_spawn` | subagent | `allowed` | нет | нет | `task` (обязательный), `allowed_tools` | порождение саб-агента |
| `mcp__<сервер>__<тулз>` | mcp | `approval_required` | да | только stdio | из описания сервера | тулз MCP-сервера проекта |

Файловые и git-тулзы работают с рабочей копией песочницы, поэтому песочница им нужна
(`requires_sandbox`). Команда исполняется в контейнере, git-операции записи — на хосте.

Изменения остаются в ветке песочницы и не влияют на внешние системы, поэтому `fs_write`
и `git_commit` по умолчанию идут без подтверждения. Человек подтверждает то, что выходит
наружу: команду, публикацию ветки, pull request и любой вызов MCP-сервера.

## Тулзы офиса

Phase 4 добавляет восемь тулзов офиса: задачи, комментарий, handoff, вопрос человеку,
приёмку, артефакты и открытие поверхности (D7). Они описаны в том же каталоге
(`app/tools/catalog.py`), поэтому видны в каталоге тулзов проекта и в реестре хода.

| Тулз | Вид | Режим по умолчанию | Approval обязателен | Песочница | Аргументы | Назначение |
|---|---|---|---|---|---|---|
| `task_create` | builtin | `allowed` | нет | нет | `title` (обязательный), `description` | создать задачу проекта |
| `task_comment` | builtin | `allowed` | нет | нет | `content` (обязательный), `task_id` | комментарий к задаче |
| `handoff` | builtin | `allowed` | нет | нет | `to_role` (обязательный), `payload`, `summary`, `task_id` | передать задачу другой роли |
| `ask_human` | builtin | `allowed` | нет | нет | `question` (обязательный), `context` | задать вопрос человеку и дождаться ответа |
| `request_acceptance` | builtin | `allowed` | нет | нет | `summary` (обязательный) | запросить приёмку результата задачи |
| `artifact_create` | builtin | `allowed` | нет | нет | `kind`, `title` (оба обязательные), `content`, `url`, `metadata`, `task_id` | создать артефакт задачи |
| `artifact_list` | builtin | `allowed` | нет | нет | `task_id` | перечислить артефакты задачи |
| `open_surface` | builtin | `allowed` | нет | нет | `surface` (обязательный), `params` | открыть поверхность в правой панели |

Тулзы офиса не работают с рабочей копией, поэтому песочница им не нужна
(`requires_sandbox` всегда `false`), а режим по умолчанию — `allowed`: человека
подтверждает не вызов тулза, а результат работы — приёмка задачи и решения офиса.
Политика проекта действует и на них: участник с правом `tool.manage` может отключить
тулз офиса (`disabled`), и тогда вызов вернёт модели `tool_disabled`.

Особенности контракта:

- `task_id` — необязательный аргумент: в ходе шага задача берётся из шага, вне шага
  (например, в основной сессии проекта) аргумент обязателен.
- `handoff` — один handoff на шаг; `payload` проверяется по JSON Schema контракта
  роли-получателя, иначе модель получает `invalid_handoff_payload`. Роль-получатель
  должна быть в наборе целей handoff отправляющей роли, иначе `handoff_not_allowed`.
- `ask_human` и `request_acceptance` ждут человека внутри хода: ход не продолжается
  до ответа, по истечении срока вопрос отказывается кодом `question_timeout`, приёмка —
  `approval_timeout`.
- `artifact_create` требует содержимое или адрес: артефакт без них даёт
  `invalid_arguments`. Вид артефакта — один из `spec`, `report`, `diff`,
  `pull_request`, `link`, `file`.
- `open_surface` не ограничивает вид поверхности перечислением в схеме: вид и
  параметры проверяются по реестру поверхностей (`app/office/surfaces.py`), поэтому
  неизвестная поверхность, лишний или недостающий параметр, задача или артефакт
  чужого проекта и недостаток права дают `invalid_surface`.

Реализации тулзов офиса живут в `app/office/tools/` и подключаются к сборке хода
вместе с сервисами офиса: задачами и handoff, вопросами, приёмкой, артефактами и
протоколом поверхностей. Сборка — в `app/tools/wiring.py`: там же поднимается
`open_surface`; тулз без способа исполнения в сборку не попадает.

## Поверхности, поток и очереди

`open_surface` — единственный тулз, который меняет то, что видит человек, не меняя
состояние задачи: он публикует в потоке сессии событие `surface_open` с адресом
поверхности текущего проекта, и правая панель переходит по нему без перезагрузки
страницы. Реестр поверхностей — `backend/app/office/surfaces.py`: ключ, область,
маршрут, право на чтение и параметры. Клиентский реестр
`frontend/src/surfaces/registry.ts` повторяет те же ключи и маршруты, поэтому список
нельзя разводить. Реестр отдаётся маршрутом `GET /projects/{project_id}/surfaces` с
правом `surface.read` и областью токена `surfaces:read` (D14).

Семь поверхностей: `board`, `task`, `workflow`, `artifact`, `questions`, `approvals`,
`settings`. Очереди (`questions`, `approvals`) показывают ожидания workspace, но
открываются в правой панели оболочки проекта — левая панель ассистента не меняется.
Граф (`workflow`) в реестре описан, но его экран появится вместе с движком workflow
Phase 5.

### Поток поверхностей

Поток поверхностей — существующий SSE-маршрут журнала `GET /api/events/stream`, а не
новый канал и не новый тулз. Расширение Phase 6: сужение до проекта параметром
`project_id` и персональная раздача `notification.created` только получателю (D2,
D4). Курсор возобновления — параметр `after_seq` и заголовок `Last-Event-ID`:
`after_seq=0` и курсор за пределами журнала читают с начала. Права на поток —
прежние `events.read` и `events:read`.

Клиент потока (`frontend/src/surfaces/stream-client.ts`) отделён от клиента потока
сессии агента: кадр поверхностей — доменное событие журнала (`seq`, `type`,
`payload`), а не кадр хода агента. Клиент хранит последний `seq`, переподключается с
него и сообщает о разрыве последовательности, чтобы пропущенные события приводили к
перечитыванию состояния.

Доставка потока измеряется метрикой `surface_stream_events_total{type}` и спаном
`surface.stream`; состояние очередей — `surface_queue_items_total{kind,result}`.

### Очереди человека

Очередь человека — одна загрузка двух очередей workspace: маршрут
`GET /workspaces/{workspace_id}/queues` отдаёт ожидающие вопросы, ожидающие
подтверждения и счётчики по видам. Фильтры: `project_id`, `kind` и `limit`, ограниченный
`BERRY_SURFACE_QUEUE_LIMIT`. Права — `question.read` и `approval.read`.

Ответ человека на вопрос (`POST /questions/{question_id}/answer`) и решение по
подтверждению (`POST /approvals/{approval_id}/decide`) возвращают обновлённые
статусы шага, задачи и прогона: ход продолжается без перезагрузки страницы. Повторный
ответ и повторное решение дают 409. Сигнал движку `workflow.advance` ставит Phase 5 —
Phase 6 движок не трогает.

### Граф воркфлоу

Граф — проекция плана и прогона: статусы нод, раскладка и рёбра считаются на клиенте.
В этой ветке экрана графа нет: маршруты `GET /tasks/{task_id}/workflow` и
`GET /tasks/{task_id}/workflow/run` появятся вместе с движком workflow Phase 5.

Подробности — в `docs/SURFACES.md` и `docs/WORKFLOW.md`.

## Режимы тулзов

Режим тулза — одно из трёх значений:

| Режим | Что делает |
|---|---|
| `disabled` | тулз не предлагается модели; вызов даёт `tool_disabled` |
| `allowed` | тулз исполняется без подтверждения |
| `approval_required` | перед исполнением требуется решение человека |

Режим по умолчанию задан каталогом. Проект переопределяет его в таблице
`project_tool_policies`; переопределение имеет приоритет над каталогом, а отсутствие
строки означает режим каталога. Эффективный режим вычисляет только слой политики —
маршруты и исполнитель спрашивают его у сервиса.

Для тулзов с обязательным подтверждением (`shell_exec`, `git_push`, `git_open_pr` и
все тулзы MCP-серверов) режим `allowed` недостижим: политика проекта не может снять
подтверждение человека, и `PUT /tools/{tool_name}` с таким режимом отвечает 400. Выключить
тулз целиком (`disabled`) проект может — обязательное подтверждение этому не мешает.

Каталог с эффективными режимами:

```
GET /api/workspaces/{workspace_id}/projects/{project_id}/tools
```

Ответ — `{tools: [{name, description, kind, default_mode, mode, approval_mandatory,
requires_sandbox}]}`. Смена режима:

```
PUT /api/workspaces/{workspace_id}/projects/{project_id}/tools/{tool_name}
{ "mode": "disabled" | "allowed" | "approval_required" }
```

Изменение режима — операция owner или admin (`tool.manage`) и событие аудита
`tool.policy_updated`. Каждое изменение — отдельная запись журнала: ключ идемпотентности
включает случайный идентификатор изменения, поэтому повторная смена режима того же тулза
не теряется.

Отключённый тулз остаётся известным реестру: вызов отключённого тулза даёт
`tool_disabled`, а не `tool_not_found`. Тулз, которого нет в реестре хода, даёт
`tool_not_found`. Ошибка тулза не роняет ход: модель получает результат с ошибкой и
продолжает работу.

## Подтверждение человека

Перед исполнением тулза в режиме `approval_required` исполнитель:

1. создаёт запись `approvals` со статусом `pending`; срок — минимум из
   `BERRY_AGENT_APPROVAL_TIMEOUT_SECONDS` (600 с) и дедлайна хода, поэтому ожидание
   никогда не длится дольше хода;
2. публикует событие аудита `approval.requested` и событие потока сессии
   `approval_requested`;
3. опрашивает решение раз в `BERRY_AGENT_APPROVAL_POLL_SECONDS` (1 с), проверяя отмену
   хода.

Решение принимают owner и admin (`approval.decide`):

```
GET  /api/approvals?status=pending&kind=tool_call&limit=50
POST /api/approvals/{id}/decide   { "decision": "approve", "comment": "..." }
```

- Подтверждение запускает тулз.
- Отклонение возвращает модели результат с ошибкой `approval_denied` и комментарием
  человека; ход продолжается.
- Повторное решение — 409: переход выполняется условным `UPDATE` из `pending`, поэтому
  параллельное решение не переписывает уже принятое, а в журнале остаётся первое.
- Истечение срока переводит запрос в `expired` и завершает ход отказом
  `approval_timeout`.
- Отмена хода и любое другое завершение хода с ожидающим запросом переводят его в
  `cancelled` с событием `approval.cancelled`.

В журнал событий попадают идентификаторы, имя тулза, статус, срок, кто решил и длина
комментария — без аргументов вызова и без результата. Сами аргументы и комментарий
хранятся в таблицах состояния; API отдаёт их тем, у кого есть право `approval.read`,
а в поток сессии комментарий решения попадает целиком.

Повторное решение после истечения срока отклоняется тем же конфликтом: запрос к этому
моменту уже истёк.

## Песочница

Песочница — один контейнер на ход. Создаётся лениво, при первом обращении к тулзу, которому
нужна рабочая копия или контейнер, и останавливается при завершении хода в любом исходе
(успех, отказ, отмена, таймаут). Саб-агенты используют песочницу родительского хода.

Изоляция контейнера (CLI `docker`, без сети и привилегий):

- `--network none`, `--cap-drop ALL`, `--security-opt no-new-privileges`;
- лимиты `--memory`, `--cpus`, `--pids-limit` (`BERRY_SANDBOX_MEMORY`,
  `BERRY_SANDBOX_CPUS`, `BERRY_SANDBOX_PIDS_LIMIT`);
- `--user` — владелец каталога песочниц, либо `BERRY_SANDBOX_UID`/`BERRY_SANDBOX_GID`
  (задаются вместе; в production значение 0 запрещено);
- `--tmpfs /tmp` и `--tmpfs /run/berry` (режим 700, владелец
  `BERRY_SANDBOX_MCP_UID`) — каталог секретов stdio-серверов MCP;
- `-e GIT_OPTIONAL_LOCKS=0`;
- метки `--label berry.sandbox=true` и `--label berry.run_id=<run_id>` — по ним
  работает уборка.

Команда исполняется как `docker exec -i … timeout -k 5 <секунды> sh -c <команда>`; вывод
(stdout и stderr) обрезается до `BERRY_SANDBOX_OUTPUT_MAX_BYTES` и проходит редакцию
секретов. Ненулевой код выхода возвращается модели как результат с ошибкой
`sandbox_exec_failed`. Предел времени команды — `BERRY_SANDBOX_EXEC_TIMEOUT_SECONDS`.

Рабочая копия и зеркало:

- зеркало — bare-репозиторий `<BERRY_SANDBOX_ROOT>/repos/<project_id>.git`, контейнер
  видит его только на чтение;
- рабочая копия — `<BERRY_SANDBOX_ROOT>/runs/<run_id>/workspace`, монтируется в
  `/workspace` на чтение и запись; ветка — `agent/<session8>/<turn8>` от ветки
  репозитория по умолчанию;
- без настроенного репозитория песочница получает пустой рабочий каталог, а git-тулзы
  отвечают `repository_not_configured`.

Файловые тулзы исполняются на хосте в рабочей копии: путь приводится к реальному и
проверяется на вхождение в корень (символические ссылки наружу и `..` отклоняются),
компоненты пути открываются с `O_NOFOLLOW`, чтение ограничено 200 КБ, запись — 1 МБ,
нерегулярные файлы не читаются, запись в метаданные git запрещена.

Состояние песочницы хранится в `sandbox_runs` (`creating`, `running`, `stopping`,
`stopped`, `failed`); события — `sandbox.run_started`, `sandbox.run_stopped`,
`sandbox.run_failed`. Последняя песочница сессии доступна через
`GET /api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/sandbox`.

Уборка: периодическая задача `sandbox.cleanup` (раз в час) удаляет контейнеры с меткой
`berry.sandbox=true` и рабочие копии записей, чей ход завершён или чей возраст больше
`BERRY_SANDBOX_ORPHAN_HOURS` (6 ч); запись переходит в `stopped` с причиной
`orphaned`. Ветка песочницы остаётся в зеркале: коммиты не теряются и могут быть
опубликованы позже. Вызовы тулзов и запросы подтверждения, оставшиеся открытыми, той же
задачей переводятся в `cancelled`.

## Git-доставка

Настройка репозитория проекта:

```
GET    /api/workspaces/{workspace_id}/projects/{project_id}/repository
PUT    /api/workspaces/{workspace_id}/projects/{project_id}/repository
       { "url": "https://github.com/owner/repo.git", "default_branch": "main", "token": "..." }
DELETE /api/workspaces/{workspace_id}/projects/{project_id}/repository
```

Провайдер по умолчанию — GitHub, базовый адрес API настраивается
`BERRY_GIT_API_BASE_URL` (для GitHub Enterprise). Токен шифруется на хранении и API
возвращает только маску. Адрес со встроенными креденшелами
(`https://user:token@host/...`) отклоняется с 400: токен хранится отдельно и
передаётся только заголовком. Локальные репозитории (путь или `file://`) допускаются
только при `BERRY_GIT_ALLOW_LOCAL_REPOS=true`; в production настройка запрещена.

Все операции записи в git выполняет хост, контейнер видит зеркало только на чтение, поэтому
код агента не может изменить метаданные, конфигурацию и хуки репозитория:

- `git_status`, `git_diff`, `git_log`, `git_commit`, `git_push`, `git_open_pr` —
  операции хоста над рабочей копией;
- перед каждой командой git в рабочей копии проверяется файл `.git`; подмена
  восстанавливается, невосстановимая — отказ с `git_metadata_tampered`;
- `git_commit` выполняет `add -A` и коммит с автором из `BERRY_GIT_AUTHOR_NAME` и
  `BERRY_GIT_AUTHOR_EMAIL`;
- `git_push` публикует только ветку песочницы `agent/<session8>/<turn8>`, и только если
  базовый коммит — предок вершины ветки (иначе `push_rejected`);
- токен передаётся git через переменные окружения процесса
  (`GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_0=http.extraHeader`, `GIT_CONFIG_VALUE_0`), а не
  через аргументы; вывод git проходит редакцию секретов.

Pull request открывает провайдер git: `POST {BERRY_GIT_API_BASE_URL}/repos/{owner}/{repo}/pulls`
с заголовком `Authorization: Bearer` и версией API `2022-11-28`. Ветка-приёмник должна
существовать в зеркале; по умолчанию это ветка из настроек репозитория, её можно задать
аргументом `base` тулза `git_open_pr`. Открытый PR сохраняется в таблице
`pull_requests` и публикует событие аудита `git.pull_request_opened`; список —
`GET /api/workspaces/{workspace_id}/projects/{project_id}/pull-requests?limit=50`.

## MCP-серверы

Сервер проекта описывается в `mcp_servers`: название, транспорт (`http` или `stdio`),
адрес или команда с аргументами, зашифрованные заголовки и переменные окружения, включённость
и таймаут.

```
GET    /api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers
POST   /api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers
PATCH  /api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}
DELETE /api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}
POST   /api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}/check
```

Значения заголовков и переменных API не возвращает ни одной роли — только имена. Объект
`headers` или `env` в `PATCH` заменяет набор секретов целиком, отсутствие объекта
оставляет набор без изменений. Имена переменных окружения проверяются по
`^[A-Za-z_][A-Za-z0-9_]*$`, значения и число аргументов ограничены.

Признак `requires_approval` у MCP-сервера всегда `true`: API отклоняет `false` с 400.
Тулзы всех MCP-серверов требуют человека, и режим `allowed` для них недостижим.

Клиент — собственный JSON-RPC 2.0 поверх `httpx` (HTTP: `initialize`,
`notifications/initialized`, `tools/list`, `tools/call`, заголовок `Mcp-Session-Id`,
ответ `application/json` или `text/event-stream`) и поверх потоков процесса (stdio:
сообщения построчно).

Тулзы сервера предлагаются модели с префиксом `mcp__<сервер>__<тулз>`; имена
приводятся к `[A-Za-z0-9_-]` и ограничиваются 64 символами, коллизии получают суффикс.
Список тулзов запрашивается в начале хода; недоступный сервер пропускается, ход
продолжается. Результат приводится к тексту и обрезается до
`BERRY_MCP_RESULT_MAX_BYTES`, таймаут вызова — `BERRY_MCP_TIMEOUT_SECONDS`.

Адрес HTTP-сервера проверяется теми же правилами SSRF, что и адрес провайдера модели:
приватные, loopback и link-local адреса допускаются только при
`BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS=true` (в production настройка запрещена),
иначе — `mcp_forbidden_address`.

Стандартный ввод-вывод (stdio) исполняется в песочнице: процесс запускается от
`BERRY_SANDBOX_MCP_UID` (по умолчанию 65534), обмен идёт напрямую через потоки процесса
(`SandboxChannel`: `write_line`, `read_line`, `aclose`), без промежуточных файлов в
контейнере. Секреты передаются процессу через файл в `/run/berry` (режим 600), владелец
файла — `BERRY_SANDBOX_MCP_UID`; в аргументах `docker exec` секретов нет. Слой отказывает
в запуске stdio-сервера, если этот uid совпадает с фактическим uid кода агента в контейнере
или неизвестен: тогда `/proc/<pid>/environ` и файл секретов агенту недоступны.

Проверка подключения без контекста хода отвечает `ok=false` с кодом
`mcp_stdio_requires_turn`: stdio-сервер запускается только внутри хода.

## Саб-агенты

`subagent_spawn` порождает дочернюю сессию агента: задание становится сообщением
пользователя, ответ — сообщением ассистента. Дочерняя сессия помечена `kind = 'subagent'`
и связана с родительской (`parent_session_id`, `parent_turn_id`).

- Глубина вложенного порождения — 1: `subagent_spawn` не попадает в реестр саб-агента,
  даже если модель перечислила его в `allowed_tools`.
- Набор тулзов сужается до тулзов родителя без `subagent_spawn`; если модель указала
  `allowed_tools`, остаются только перечисленные.
- Песочница — родительского хода.
- Число итераций — `BERRY_AGENT_SUBAGENT_MAX_ITERATIONS` (10).
- Расход моделей саб-агента пишется в сессию родителя с назначением `subagent` и
  ссылкой на дочернюю сессию, поэтому итоги и стоимость сессии учитывают саб-агентов.
- Отмена родительского хода останавливает саб-агента; отказ саб-агента возвращается
  родителю как результат тулза с ошибкой, ход родителя продолжается.

События журнала — `subagent.started` и `subagent.completed`; в поток родителя —
`subagent_started` и `subagent_completed`. Текст задания и ответа в события не
попадает: там только длина. Связь вызова с дочерней сессией видна в
`GET .../agent-sessions/{session_id}/tool-calls` (поле `subagent_session_id`).

## Коды ошибок

Коды приходят модели в результате вызова тулза. Ошибка тулза не роняет ход: модель
получает результат с ошибкой и продолжает работу. Коды отказа самого хода перечислены
в `docs/AGENT_RUNTIME.md`.

| Код | Когда возникает |
|---|---|
| `tool_not_found` | тулза нет в реестре хода |
| `tool_disabled` | режим тулза в проекте — `disabled` |
| `invalid_arguments` | аргументы не проходят схему параметров тулза |
| `approval_denied` | человек отклонил вызов |
| `approval_timeout` | истёк срок ожидания подтверждения (ход отказывает) |
| `tool_failed` | тулз завершился ошибкой, код тулза не установлен |
| `sandbox_exec_failed` | команда в песочнице вернула ненулевой код выхода |
| `sandbox_unavailable` | песочница недоступна: в образе воркера нет CLI `docker` или демон Docker не отвечает |
| `sandbox_exec_timeout` | команда превысила предел времени |
| `sandbox_channel_closed` | процесс песочницы (stdio-сервер MCP) завершился |
| `path_outside_workspace` | путь ведёт за пределы рабочей копии |
| `file_too_large` | файл больше предела чтения или записи |
| `not_a_regular_file` | путь не является обычным файлом |
| `repository_not_configured` | репозиторий проекта не настроен |
| `git_metadata_tampered` | файл `.git` рабочей копии подменён и не восстановлен |
| `push_rejected` | публикация отклонена: база не предок вершины или удалённый репозиторий отказал |
| `git_failed` | команда git завершилась ошибкой |
| `git_nothing_to_commit` | в рабочей копии нет изменений |
| `provider_error` | провайдер git (GitHub) недоступен или отклонил запрос |
| `mcp_error` | нарушен протокол ответа MCP-сервера |
| `mcp_unavailable` | MCP-сервер недоступен |
| `mcp_forbidden_address` | адрес MCP-сервера отклонён правилами SSRF |
| `mcp_stdio_requires_turn` | stdio-сервер проверяется вне хода |
| `subagent_unavailable` | сервис саб-агентов не собран в этом ходе |
| `subagent_failed` | ход саб-агента завершился отказом |
| `handoff_not_allowed` | роль не может передать задачу этой роли |
| `invalid_handoff_payload` | payload не проходит контракт роли-получателя |
| `handoff_already_done` | шаг уже передал задачу другой роли |
| `task_busy` | у задачи есть активный шаг другой роли |
| `step_limit_reached` | исчерпан лимит шагов задачи |
| `no_handoff` | ход завершился без handoff и без принятой приёмки |
| `question_already_pending` | в шаге уже есть ожидающий вопрос |
| `question_timeout` | истёк срок ожидания ответа на вопрос |
| `acceptance_denied` | человек отклонил приёмку задачи |
| `invalid_surface` | неизвестная поверхность или задача чужого проекта |

Коды офиса заданы в `app/office/contracts.py` (`OFFICE_ERROR_CODES`): модель получает
их в результате тулза офиса, а запись вызова их хранит.

Результат тулза перед записью и попаданием в контекст проходит редакцию секретов
(токен репозитория, значения MCP, ключи провайдеров) и обрезается до
`BERRY_TOOL_RESULT_MAX_BYTES`.

## Наблюдаемость

Метрики: `agent_tool_calls_total{tool,kind,result}`,
`agent_tool_call_duration_seconds{tool,kind}`, `agent_approvals_total{result}`,
`agent_approval_wait_seconds`, `sandbox_runs_total{result}`,
`sandbox_run_duration_seconds`, `sandbox_exec_total{result}`,
`sandbox_exec_duration_seconds`, `mcp_calls_total{transport,result}`,
`mcp_call_duration_seconds{transport}`, `agent_subagents_total{result}`,
`git_pull_requests_total{result}`. Метка `tool` — имя встроенного тулза или
`mcp`/`subagent`: имена серверов и их тулзов в метрики не попадают. Спаны:
`tool.call`, `sandbox.exec`, `mcp.call`, `subagent.run`. Подробнее — в
`docs/OPERATIONS.md`.

## Ограничения и остаточные риски

- Сборка исполнителя хода живёт в `app/tools/wiring.py`: она поднимает реализации
  встроенных тулзов, менеджер песочницы, сервис git, клиент MCP и реестр по политике
  проекта, а воркер подключает её одним вызовом (`turn_wiring`) к `execute_turn`.
  Песочница и транспорты MCP закрываются в любом исходе хода. Сборка не поднимается для
  завершённого или отменённого хода — такой ход исполняется с пустым реестром тулзов, и
  неожиданный вызов тулза завершает ход отказом `unexpected_tool_call`.
- Сквозной ход с файловым тулзом, командой, git-тулзом и саб-агентом на фиктивном драйвере
  песочницы покрыт интеграционным тестом `tests/integration/test_tools_wiring.py`.
- Слот пула ходов занят, пока агент ждёт подтверждения: срок ожидания ограничен и не
  превышает дедлайн хода, но отдельный пул для ожидающих ходов вынесен в Phase 8.
- Доступ воркера к сокету Docker равносилен root на хосте: воркер не исполняет код
  агента, код агента идёт в контейнере без сети и привилегий. Альтернативы (rootless
  Docker, отдельный хост песочниц) — вне scope.
- Команда агента может исчерпать ресурсы контейнера: действуют лимиты памяти, CPU, числа
  процессов, таймауты команды и хода, обрезка вывода и предел итераций.
- Срок хранения `agent_tool_calls` и `tool_approvals` не зафиксирован (Phase 8).
- Синхронизация статуса pull request и провайдеры git кроме GitHub в объём Phase 6
  (поверхности) не входят и остаются отдельной задачей.
- Поддержка `LISTEN/NOTIFY` вместо опроса решения подтверждения — открытый вопрос.

## Сценарий: от чистой установки до pull request

Сценарий рассчитан на пустую установку и проверяет путь целиком: настройка репозитория,
вызов тулзов, подтверждение человека и открытый pull request.

Подготовка:

```bash
make up                       # Postgres, миграции, API, воркер и фиктивный провайдер
cd frontend && pnpm dev       # интерфейс на http://localhost:5173
```

Нужны настройки: `BERRY_MASTER_KEY` (32 байта в hex или base64) — без него API не создаёт
провайдеров; `BERRY_SANDBOX_ROOT` — каталог рабочих копий песочницы; доступ воркера к
сокету Docker и CLI `docker` в его образе. Для локального репозитория —
`BERRY_GIT_ALLOW_LOCAL_REPOS=true` (в production запрещена). Полный список — в
`docs/DEVELOPMENT.md`.

Шаг 1. Провайдер и модель. Создайте провайдера типа `openai_compatible` с адресом
фиктивного провайдера `http://fake-provider:8001/v1`, добавьте модель с ценами и
назначьте цепочку на workspace — как в сценарии `docs/AGENT_RUNTIME.md`.

Шаг 2. Репозиторий проекта. В интерфейсе: проект → «Тулзы» (`/workspaces/:workspaceId/projects/:projectId/tools`)
→ карточка «Репозиторий»: укажите адрес репозитория, ветку по умолчанию и токен. Через API:

```bash
curl -s -b cookies.txt -X PUT \
  localhost:8000/api/workspaces/$WS/projects/$PROJECT/repository \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"url": "https://github.com/owner/repo.git", "default_branch": "main", "token": "ghp_..."}'
```

Ответ содержит `token_mask` — значение токена API не возвращает.

Шаг 3. Политика тулзов. На той же странице виден каталог с эффективными режимами. Если
нужен другой режим:

```bash
curl -s -b cookies.txt -X PUT \
  localhost:8000/api/workspaces/$WS/projects/$PROJECT/tools/fs_write \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"mode": "approval_required"}'
```

Для `shell_exec`, `git_push` и `git_open_pr` режим `allowed` отвергается с 400 —
подтверждение человека для них обязательно.

Шаг 4. Ход агента. Откройте «Чат агента» в проекте, создайте сессию и отправьте задачу
вроде «Внеси в файл README.md строку с описанием проекта, запусти команду `ls -la` и
открой pull request». Агент вызывает `fs_write`, `shell_exec`, `git_commit` и
`git_open_pr`. В чате появляются блоки вызовов тулзов, а в потоке — события
`tool_call_started` и `tool_call_completed`.

Шаг 5. Подтверждение. Вызов `shell_exec` ждёт человека: в чате появляется карточка
подтверждения с именем тулза и аргументами. Owner или admin подтверждает или отклоняет
(кнопки видны только ролям с `approval.decide`; member получает 403). Через API:

```bash
curl -s -b cookies.txt "localhost:8000/api/approvals?status=pending&kind=tool_call"
curl -s -b cookies.txt -X POST \
  localhost:8000/api/approvals/$APPROVAL/decide \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"decision": "approve", "comment": "Ок"}'
```

Повторное решение по тому же запросу даёт 409. Отклонение возвращает модели результат
с `approval_denied` и комментарием, ход продолжается.

Шаг 6. Проверка состояния. Вызовы и их статусы:

```bash
curl -s -b cookies.txt \
  localhost:8000/api/workspaces/$WS/projects/$PROJECT/agent-sessions/$SESSION/tool-calls
curl -s -b cookies.txt \
  localhost:8000/api/workspaces/$WS/projects/$PROJECT/agent-sessions/$SESSION/sandbox
```

Шаг 7. Pull request. Открытый PR виден в списке:

```bash
curl -s -b cookies.txt \
  localhost:8000/api/workspaces/$WS/projects/$PROJECT/pull-requests
```

Ожидаемый результат: пока ждёт решения, `shell_exec` в статусе `pending_approval`; после
подтверждения — `succeeded`, как и `fs_write`, `git_commit` и `git_open_pr`; в списке PR —
ветка `agent/<session8>/<turn8>` и адрес PR; в журнале событий — `tool.call_started`,
`approval.requested`, `approval.approved`, `git.pull_request_opened`.

Сценарий проверяется e2e-прогоном `frontend/e2e/tools.spec.ts` (задачи 8.4 и 8.5): владелец
настраивает репозиторий и MCP-сервер, подтверждает опасные вызовы и открывает pull request,
а участник видит настройки только для чтения. Шаги 4–7 выполняются через интерфейс и API;
прогон подтверждён на чистой установке.
