# Design

## Context

Phase 2 в `trunk`: change `office-agent-runtime` заархивирован, его требования сведены в главные спеки `openspec/specs/{agent-runtime,agent-chat,model-providers,identity-access}`, ветка Phase 3 создана от `trunk`. Слой `app/agent` (сессии, сообщения, ходы, loop с fallback-цепочкой, адаптеры `openai_compatible` и `anthropic`, поток SSE с курсором, компактизация, учёт расхода), `app/core/crypto.py` (envelope-шифрование, D8), policy-слой, event log, очередь воркера с пулом ходов. Шов тулзов пуст: `app/agent/tools.py` содержит `EmptyToolRegistry`, неожиданный вызов тулза завершает ход отказом (D11 Phase 2). Мотивация и scope — см. `proposal.md`; требования — в `specs/`.

Ограничения, которые формируют подход:

- D2 Phase 1: Postgres — единственный источник истины; агенты stateless.
- D3 Phase 1: доменное изменение публикуется событием в той же транзакции.
- D4 Phase 1: фоновые задачи — очередь на Postgres с lease и heartbeat.
- D8 Phase 1: секреты (ключи провайдеров, токены git, креденшелы MCP) шифруются at rest и не попадают в промпты, логи, трейсы и события.
- D10 Phase 1: tool registry с JSON-схемами и политикой прав; исполнение файловых и shell-операций только в песочнице (контейнер на task-run с git worktree, изолированная сеть, лимиты); опасные операции требуют approval; MCP — stdio и HTTP; саб-агенты — дочерние сессии с урезанным набором тулзов; git — через абстракцию провайдера, первая реализация GitHub, доставка через PR.
- D5 и D11 Phase 2: адаптеры уже переводят блоки вызова тулзов и результатов в формат провайдера; в сообщениях есть `ToolCallBlock` и `ToolResultBlock`.
- В `trunk` нет задач и node attempts (Phase 4-5): единица исполнения в Phase 3 — ход агента; песочница привязана к ходу, а в Phase 5 тот же контракт обслуживает node attempt.
- Новых зависимостей не добавляем: драйвер песочницы — CLI `docker`, git — CLI `git`, MCP-клиент собственный (в проекте уже есть собственный разбор SSE и HTTP-слой на `httpx`).

## Goals / Non-Goals

**Goals:**

- Ход, который сам вызывает тулзы, получает результаты и доводит задачу до ответа, не теряя контекст вызовов.
- Граница песочницы, которую нельзя обойти из кода агента: ни сети, ни привилегий, ни секретов, ни записи в git-метаданные.
- Approval как durable wait внутри хода: ход переживает ожидание человека, решение приходит из API, отказ и таймаут предсказуемы.
- Швы, которые не переделываются в Phase 4-5: реестр тулзов, исполнитель, песочница, approval и саб-агенты подключаются к ходу и к node attempt одинаково.

**Non-Goals:**

- Собственный токенизатор, бюджеты и лимиты расхода (Phase 5).
- Сущности `task`, `approval`, `artifact` офиса и очереди вопросов (Phase 4): approval тулза — узкая запись в `tool_approvals`.
- Синхронизация статуса PR, git-провайдеры кроме GitHub, транспорт MCP SSE, образы под стек проекта.
- Параллельное исполнение вызовов тулзов и саб-агентов: вызовы исполняются по порядку.
- Установка зависимостей в песочнице и сеть в песочнице.

## Decisions

### D1. Многошаговый ход: вызов модели, тулзы, снова модель

Ход — цикл: вызов модели с текущим контекстом и описаниями доступных тулзов; фрагменты текста пишутся в поток; вызовы тулзов собираются и исполняются по порядку; результаты добавляются в контекст; цикл повторяется, пока модель не ответит без вызовов тулзов. Число итераций ограничено `BERRY_AGENT_MAX_TOOL_ITERATIONS` (20): превышение завершает ход отказом `tool_iteration_limit` с сохранением текста. Каждый вызов модели сохраняет свой usage (назначение `turn`), попытки цепочки накапливаются в ходе, итог хода содержит суммарные токены. Fallback-цепочка работает внутри каждого вызова модели по правилам D6 Phase 2. Отмена проверяется перед каждым фрагментом, перед каждым вызовом тулза и во время ожидания approval.

Почему: цикл в воркере уже даёт восстановление и отмену; многошаговость — расширение того же цикла, а не новый исполнитель.

Альтернативы: отдельный «tool run» на каждый вызов тулза в очереди (теряется контекст хода и усложняется отмена); параллельные вызовы тулзов (гонки в песочнице и непредсказуемый порядок в контексте).

### D2. Вызовы тулзов — таблица состояния с общим порядковым номером сессии

Таблица `agent_tool_calls` хранит вызов: имя, вид (`builtin`, `mcp`, `subagent`), аргументы, статус (`pending_approval`, `running`, `succeeded`, `failed`, `denied`, `cancelled`), результат, признак ошибки, код ошибки, длительность и ссылки на approval, песочницу, саб-агента и MCP-сервер. `seq` вызова берётся из той же нумерации сессии, что и `agent_messages.seq` (следующий номер — максимум по обеим таблицам под блокировкой строки сессии), поэтому порядок сообщений и вызовов один.

Контекст следующего вызова модели собирается слиянием по `seq`: сообщение ассистента с текстом, затем его вызовы тулзов (`ToolCallBlock`), затем сообщение роли `tool` с `ToolResultBlock` по всем вызовам группы. Граница сжатия истории (`covers_through_seq`) и оценка размера контекста учитывают вызовы и результаты; в summary они попадают как текст.

Результат тулза перед записью и попаданием в контекст проходит редакцию секретов и обрезается до `BERRY_TOOL_RESULT_MAX_BYTES`. Вызов, оставшийся в статусе `pending_approval` или `running` при завершении хода (отказ, отмена, таймаут, потеря исполнителя), переводится в `cancelled` с событием `tool.call_completed`.

Почему не JSONB-блоки в `agent_messages`: вызов тулза — самостоятельная сущность со статусом, approval и песочницей; по нему нужны выборки, события и отмена.

### D3. Каталог тулзов и политика проекта

Встроенный тулз описывается в коде: имя, описание, JSON Schema параметров, режим по умолчанию, признак обязательного approval (`approval_mandatory`) и признак потребности в песочнице. Режимы: `disabled` (модели не предлагается), `allowed`, `approval_required`. `project_tool_policies` хранит переопределения проекта; отсутствие строки — режим по умолчанию из каталога. Для тулзов с `approval_mandatory` режим `allowed` отклоняется: исполнение команд (`shell_exec`), публикация ветки (`git_push`), открытие PR (`git_open_pr`) и тулзы всех MCP-серверов всегда требуют человека. Режим `disabled` для обязательных тулзов остаётся доступен: проект может выключить тулз целиком, но не может снять подтверждение. Изменение политики — owner и admin, событие `tool.policy_updated` (аудит).

| Тулз | Режим по умолчанию | Где исполняется | Назначение |
|---|---|---|---|
| `fs_read`, `fs_list`, `fs_search` | `allowed` | хост, рабочая копия | чтение файла, каталога, поиск по регулярному выражению |
| `fs_write` | `allowed` | хост, рабочая копия | создание и перезапись файла |
| `shell_exec` | `approval_required`, обязательный | контейнер | команда в рабочем каталоге песочницы |
| `git_status`, `git_diff`, `git_log` | `allowed` | хост, рабочая копия | состояние, diff, журнал коммитов |
| `git_commit` | `allowed` | хост, рабочая копия | коммит всех изменений ветки песочницы |
| `git_push` | `approval_required`, обязательный | хост, зеркало | публикация ветки в удалённый репозиторий |
| `git_open_pr` | `approval_required`, обязательный | хост и API провайдера | публикация ветки и открытие PR |
| `subagent_spawn` | `allowed` | рантайм | порождение саб-агента |
| `mcp__<сервер>__<тулз>` | `approval_required`, обязательный | HTTP или контейнер | тулз MCP-сервера проекта |

Аргументы встроенных тулзов — контракт между каталогом и реализацией: каталог объявляет JSON Schema параметров, реализация принимает ровно эти имена, а аргументы, не проходящие схему, дают `invalid_arguments`. Во всех схемах `additionalProperties: false`.

| Тулз | Аргументы |
|---|---|
| `fs_read` | `path` (string, обязательный) |
| `fs_list` | `path` (string, необязательный, по умолчанию `.`) |
| `fs_search` | `pattern` (string, обязательный, регулярное выражение), `path` (string, необязательный, по умолчанию `.`), `max_results` (integer, необязательный, по умолчанию 100) |
| `fs_write` | `path` (string, обязательный), `content` (string, обязательный) |
| `shell_exec` | `command` (string, обязательный), `timeout_seconds` (integer, необязательный, по умолчанию `BERRY_SANDBOX_EXEC_TIMEOUT_SECONDS`) |
| `git_status` | без аргументов |
| `git_diff` | `path` (string, необязательный), `cached` (boolean, необязательный, по умолчанию false) |
| `git_log` | `limit` (integer, необязательный, по умолчанию 20) |
| `git_commit` | `message` (string, обязательный) |
| `git_push` | без аргументов |
| `git_open_pr` | `title` (string, обязательный), `body` (string, необязательный), `base` (string, необязательный, по умолчанию ветка из настроек репозитория) |
| `subagent_spawn` | `task` (string, обязательный), `allowed_tools` (array of string, необязательный) |
Тулз, которого нет в реестре хода, и тулз в режиме `disabled` не исполняются: модель получает результат с ошибкой (`tool_not_found`, `tool_disabled`), ход продолжается. Аргументы, не проходящие схему параметров тулза, дают ошибку `invalid_arguments`. Модели без флага `supports_tools` тулзы не предлагаются: её реестр хода пуст. Требование главной спеки `agent-runtime` «Протокол вызова тулзов без тулзов» этим change переименовывается в «Протокол вызова тулзов» и меняется: при непустом реестре модель получает описания доступных тулзов, а вызов неизвестного тулза возвращает модели ошибку; при пустом реестре поведение Phase 2 сохраняется. Флаг вызова тулзов дополняет требование «Capability-флаги модели» главной спеки `model-providers`.

Почему `fs_write` и `git_commit` по умолчанию без approval: изменения остаются в ветке песочницы и не влияют на внешние системы; человек подтверждает то, что выходит наружу (команда, публикация, PR, MCP).

### D4. Approval внутри хода

Перед исполнением тулза в режиме `approval_required` исполнитель создаёт `tool_approvals` (`pending`, срок `BERRY_AGENT_APPROVAL_TIMEOUT_SECONDS`, по умолчанию 600 с), публикует событие аудита `tool.approval_requested` и событие потока `approval_requested`, затем опрашивает решение раз в `BERRY_AGENT_APPROVAL_POLL_SECONDS` (1 с), проверяя отмену хода. Решение принимают owner и admin через API: подтверждение запускает тулз, отклонение возвращает модели результат с ошибкой `approval_denied` и комментарием человека, ход продолжается. Повторное решение — 409; решение выполняется атомарно (условный UPDATE по статусу `pending`), поэтому параллельное второе решение тоже получает 409, а в журнале остаётся первое. Срок запроса равен минимуму из `created_at + BERRY_AGENT_APPROVAL_TIMEOUT_SECONDS` и дедлайна хода, поэтому код `approval_timeout` достижим всегда: истечение срока переводит запрос в `expired` и завершает ход отказом `approval_timeout`. Отмена хода и любое другое завершение хода с ожидающим запросом (отказ, потеря исполнителя) переводят запрос в `cancelled` с событием `tool.approval_cancelled`. Решение, истечение срока и отмена конкурируют за одну строку через один и тот же условный переход из `pending`: выигрывает ровно один, поэтому уже принятое решение не переписывается ни отменой хода, ни истечением срока, а решение после истечения срока получает 409.

Аргументы и комментарий хранятся в таблицах состояния; в события event log попадают идентификаторы, имя тулза, статус, срок и кто решил — без аргументов и результатов (D10 Phase 2).

Почему опрос, а не сигнал: очередь и ход уже работают на опросе; `LISTEN/NOTIFY` остаётся возможным улучшением.

### D5. Песочница: один контейнер на ход, создаётся по первому обращению

Песочница создаётся лениво при первом вызове тулза, которому нужна рабочая копия или контейнер, и останавливается при завершении хода в любом исходе (успех, отказ, отмена, таймаут). Саб-агенты используют песочницу родительского хода. Запись `sandbox_runs` хранит статус (`creating`, `running`, `stopping`, `stopped`, `failed`), образ, имя контейнера, рабочую копию, ветку и базовый коммит; события: `sandbox.run_started`, `sandbox.run_stopped`, `sandbox.run_failed`.

Контейнер запускается через CLI `docker`: `--network none`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--memory`, `--cpus`, `--pids-limit`, `--user` владельца каталога песочниц, `--tmpfs` для `/tmp` и `/run/berry` (последний — с владельцем `BERRY_SANDBOX_MCP_UID` и режимом 700, D8), `-e GIT_OPTIONAL_LOCKS=0`, метками `--label berry.sandbox=true` и `--label berry.run_id=<run_id>` (по ним работает уборка, D17), рабочая копия монтируется в `/workspace` (rw), зеркало репозитория — по тому же абсолютному пути (ro). Команда агента исполняется как `docker exec -i … timeout -k 5 <секунды> sh -c <команда>`; вывод (stdout и stderr) обрезается до `BERRY_SANDBOX_OUTPUT_MAX_BYTES` и проходит редакцию секретов, ненулевой код возвращается модели как результат с ошибкой. uid и gid процесса кода агента задаются `BERRY_SANDBOX_UID` и `BERRY_SANDBOX_GID`; без них берётся владелец каталога песочниц, а в production uid 0 запрещён. Фактический uid контейнера возвращается в `SandboxRunInfo.sandbox_uid`.

Файловые тулзы исполняются на хосте в рабочей копии: путь приводится к реальному и проверяется на вхождение в корень (символические ссылки за пределы и `..` отклоняются), чтение ограничено 200 КБ, запись — 1 МБ, нерегулярные файлы не читаются.

Почему файловые операции на хосте, а не в контейнере: это данные, а не код; конфайнмент путей проще и проверяется без Docker, а код агента по-прежнему исполняется только в контейнере.

### D6. Git: зеркало на хосте, рабочая копия на ветку, git-метаданные только на чтение

Для проекта с настроенным репозиторием воркер держит bare-зеркало `<BERRY_SANDBOX_ROOT>/repos/<project_id>.git` и создаёт рабочую копию `git worktree add -b agent/<session8>/<turn8> <runs>/<run_id>/workspace <default_branch>`. Без репозитория песочница получает пустой рабочий каталог, а git-тулзы отвечают `repository_not_configured`.

Контейнер видит зеркало только на чтение, поэтому код агента не может менять git-метаданные, конфигурацию и хуки. Все операции записи в git выполняет хост: `git_commit` (проверка, что `<workdir>/.git` — обычный файл с ожидаемым содержимым, восстановление при подмене, затем `add -A` и `commit` с автором из настроек), `git_push` и `git_open_pr` — из зеркала. Публикация разрешена, только если базовый коммит — предок вершины ветки. Проверка `<workdir>/.git` выполняется перед каждой командой git в рабочей копии, включая чтение (`git_status`, `git_diff`, `git_log`): иначе агент, переписав файл `.git`, направил бы хостовый git на чужой репозиторий. Публикуется только ветка песочницы `agent/<session8>/<turn8>`, а ветка `base` для PR должна существовать в зеркале.

Токен репозитория передаётся git через переменные окружения процесса (`GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_0=http.extraHeader`, `GIT_CONFIG_VALUE_0=Authorization: Basic …`), а не через аргументы; вывод git проходит редакцию секретов. Адрес репозитория со встроенными креденшелами (`https://user:token@host/...`) отклоняется при настройке с 400: токен хранится отдельно и передаётся только через заголовок. Локальные репозитории (путь или `file://`) допускаются только при `BERRY_GIT_ALLOW_LOCAL_REPOS=true`; в production настройка запрещена.

Почему не git в контейнере: токен не должен попадать в песочницу, а конфигурация и хуки репозитория, которыми управляет агент, не должны исполняться на хосте (обход песочницы через `core.hooksPath`, `core.fsmonitor`, `http.sslVerify`).

Альтернативы: `git bundle` из контейнера и забор объектов на хост (чисто, но сложнее и не нужно, пока метаданные не пишутся агентом); запуск `git push` в контейнере с токеном (секрет в песочнице — недопустимо).

### D7. Git-провайдер: абстракция и GitHub

`GitProvider` — протокол `create_pull_request`: репозиторий, ветки, заголовок, описание. Первая реализация — GitHub REST (`POST {BERRY_GIT_API_BASE_URL}/repos/{owner}/{repo}/pulls`, `Authorization: Bearer <токен>`, `X-GitHub-Api-Version: 2022-11-28`); базовый адрес настраивается (GitHub Enterprise). Открытый PR сохраняется в `pull_requests` и публикуется событием `git.pull_request_opened` (аудит). Токен, как и ключ провайдера моделей, шифруется конвертом D8, API отдаёт только маску.

### D8. MCP: HTTP и stdio, собственный клиент

`mcp_servers` хранит сервер проекта: название, транспорт (`http` или `stdio`), адрес или команда с аргументами, зашифрованные заголовки или переменные окружения (имена — открыто), включённость и таймаут; тулзы всех MCP-серверов требуют approval, признак `requires_approval` всегда `true`, а API отклоняет `false` с 400. Клиент — собственный JSON-RPC 2.0 поверх `httpx` (HTTP: `initialize`, `notifications/initialized`, `tools/list`, `tools/call`, заголовок `Mcp-Session-Id`, ответ `application/json` или `text/event-stream`) и поверх потоков процесса (stdio: сообщения построчно).

Тулзы сервера предлагаются модели с префиксом `mcp__<сервер>__<тулз>` (имена приводятся к `[A-Za-z0-9_-]`, длина до 64 символов, коллизии получают суффикс). Список тулзов запрашивается в начале хода; недоступный сервер пропускается, ход продолжается. Адрес HTTP-сервера проверяется теми же правилами SSRF, что и адрес провайдера (D9 Phase 2): приватные, loopback и link-local адреса допускаются только при `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS=true` (настройка покрывает и провайдеров, и MCP-серверы; в production выключена). Результат приводится к тексту и обрезается до `BERRY_MCP_RESULT_MAX_BYTES`.

Команда stdio-сервера исполняется в песочнице: процесс запускается от `BERRY_SANDBOX_MCP_UID` (по умолчанию 65534), а обмен идёт через потоки процесса — `SandboxManager.open_channel` (`SandboxChannel`: `write_line`, `read_line`, `aclose`), без промежуточных файлов. Секреты передаются процессу через файл в `/run/berry` (режим 600), владелец файла — `BERRY_SANDBOX_MCP_UID`; файл пишет воркер от того же uid, привилегированные exec не используются. Слой MCP MUST отказать в запуске stdio-сервера, если `BERRY_SANDBOX_MCP_UID` совпадает с фактическим uid кода агента в контейнере (`SandboxRunInfo.sandbox_uid`) или этот uid неизвестен, поэтому `/proc/<pid>/environ` и файл секретов агенту недоступны. В аргументах `docker exec` секретов нет. Имена переменных окружения проверяются по `^[A-Za-z_][A-Za-z0-9_]*$`, размеры значений и число аргументов ограничены. Проверка подключения к stdio-серверу без контекста хода отвечает `ok=false` с кодом `mcp_stdio_requires_turn`.

### D9. Саб-агенты: дочерние сессии

Саб-агент — дочерняя `agent_sessions` (`kind = 'subagent'`, `parent_session_id`, `parent_turn_id`) со своим ходом и сообщениями: задание — сообщение пользователя, ответы — сообщения ассистента. Цикл тот же, что у хода (D1), но с урезанным реестром: тулзы родителя без `subagent_spawn` (глубина 1) и, если модель указала `allowed_tools`, только перечисленные. Песочница — родительского хода. Число итераций — `BERRY_AGENT_SUBAGENT_MAX_ITERATIONS` (10); отказ саб-агента возвращается родителю как результат тулза с ошибкой. Расход моделей саб-агента пишется в родительскую сессию (`purpose = 'subagent'`, `subagent_session_id`), чтобы итоги и стоимость сессии учитывали саб-агентов.

В поток родителя публикуются `subagent_started` и `subagent_completed`; текст задания и ответа в события не попадает. Отмена родительского хода останавливает саб-агента.

### D10. События event log

Новые типы (класс хранения в скобках): `tool.call_started`, `tool.call_completed` (default); `tool.approval_requested`, `tool.approval_approved`, `tool.approval_denied`, `tool.approval_expired`, `tool.approval_cancelled`, `tool.policy_updated` (audit); `sandbox.run_started`, `sandbox.run_stopped`, `sandbox.run_failed` (default); `repository.configured`, `repository.updated`, `repository.removed`, `git.pull_request_opened` (audit); `mcp.server_created`, `mcp.server_updated`, `mcp.server_deleted` (audit); `subagent.started`, `subagent.completed` (default).

Payload — идентификаторы, имена, статусы, длительности, длины и коды причин. Аргументы и результаты вызовов, текст задания саб-агента, секреты и значения токенов в события не попадают. Публикация — в той же транзакции, что и изменение состояния, с ключом идемпотентности на операцию.

### D11. События потока сессии

Новые типы `agent_stream_events`: `tool_call_started`, `tool_call_completed`, `approval_requested`, `approval_resolved`, `subagent_started`, `subagent_completed`. Данные — идентификаторы, имя тулза, статус, длительность, длина результата; без аргументов, результатов и текста. Имена полей фиксированы: `tool_call_started` / `tool_call_completed` — `tool_call_id`, `turn_id`, `name`, `kind`, `status`, `iteration`, `duration_ms`, `result_length`, `error_code`; `approval_requested` / `approval_resolved` — `approval_id`, `tool_call_id`, `turn_id`, `tool_name`, `status`, `expires_at`, `decided_at`, `decided_by`, `comment` (комментарий решения — только в событии потока, не в event log); `subagent_started` / `subagent_completed` — `subagent_session_id`, `tool_call_id`, `turn_id`, `name`, `status`, `iterations`, `result_length`, `duration_ms`. Событие `turn_completed` дополняется числом вызовов тулзов и итераций. Курсор, срок хранения и очистка не меняются.

### D12. Наблюдаемость

Метрики: `agent_tool_calls_total{tool,kind,result}`, `agent_tool_call_duration_seconds{tool,kind}`, `agent_approvals_total{result}`, `agent_approval_wait_seconds`, `sandbox_runs_total{result}`, `sandbox_run_duration_seconds`, `sandbox_exec_total{result}`, `sandbox_exec_duration_seconds`, `mcp_calls_total{transport,result}`, `mcp_call_duration_seconds{transport}`, `agent_subagents_total{result}`, `git_pull_requests_total{result}`. Метка `tool` — имя встроенного тулза или `mcp`/`subagent`: имена серверов и тулзов MCP в метрики не попадают. Спаны: `tool.call`, `sandbox.exec`, `mcp.call`, `subagent.run` внутри span хода. Содержимое файлов, вывод команд, аргументы и секреты в метрики, логи и спаны не попадают.

### D13. Права и области personal access token

Новые действия policy-слоя: `tool.read`, `approval.read`, `repository.read` и `mcp.read` — все роли; `tool.manage`, `approval.decide`, `repository.manage`, `mcp.manage` — owner и admin. Области: `tools:read`, `tools:write`, `approvals:read`, `approvals:write`, `repositories:read`, `repositories:write`, `mcp:read`, `mcp:write`. Чтение вызовов тулзов, саб-агентов и песочницы сессии покрывается существующим `agent_session.read`.

### D14. API

Все маршруты — под `/api/workspaces/{workspace_id}/projects/{project_id}`, обработчики тонкие, право проверяется до доменной операции, изменяющие запросы требуют CSRF.

- `GET /tools` — каталог с эффективным режимом: `{tools: [{name, description, kind, default_mode, mode, approval_mandatory, requires_sandbox}]}`; `PUT /tools/{tool_name}` — `{mode}` (400 для неизвестного тулза и для `allowed` при `approval_mandatory`).
- `GET /approvals?status=pending&limit=50` — `{approvals: [{id, session_id, turn_id, tool_call_id, tool_name, arguments, status, requested_at, expires_at, decided_at, decided_by, comment}]}`; `POST /approvals/{id}/approve` и `POST /approvals/{id}/deny` — `{comment}` (409 при повторном решении).
- `GET /repository` — `{configured, provider, url, default_branch, token_mask, updated_at}`; `PUT /repository` — `{url, default_branch, token}`; `DELETE /repository` — 204.
- `GET /mcp-servers` — `{servers: [{id, name, transport, url, command, args, header_names, env_names, enabled, requires_approval, timeout_seconds, created_at, updated_at}]}`; `POST /mcp-servers`; `PATCH /mcp-servers/{id}` (объект `headers` или `env` заменяет набор секретов целиком, отсутствие объекта оставляет набор без изменений); `DELETE /mcp-servers/{id}` — 204; `POST /mcp-servers/{id}/check` — `{ok, tools: [{name, description}], error_code, message}`.
- `GET /agent-sessions/{session_id}/tool-calls?limit=200` — `{tool_calls: [{id, turn_id, seq, iteration, name, kind, arguments, status, result, result_length, is_error, error_code, approval: {id, status, decided_by, decided_at, comment} | null, sandbox_run_id, subagent_session_id, mcp_server_id, started_at, finished_at, created_at}]}`; `GET /agent-sessions/{session_id}/sandbox` — последняя песочница сессии или `null`; `GET /pull-requests?limit=50` — `{pull_requests: [{id, session_id, turn_id, provider, repository, number, url, title, head_branch, base_branch, status, created_at}]}`.

Список сессий проекта возвращает только сессии `kind = 'main'`. Значения секретов (токен репозитория, заголовки и переменные MCP) API не возвращает ни одной роли — только маску или имена.

### D15. Frontend

- `frontend/src/assistant/` (дельта `agent-chat`): блоки вызовов тулзов между сообщениями (имя, статус, длительность, раскрываемые аргументы и результат из `GET …/tool-calls`), карточка approval с кнопками подтверждения и отклонения и комментарием (кнопки видны только ролям с `approval.decide`; решение отправляется в API, статус обновляется по событию `approval_resolved`), блок саб-агента, новые типы событий потока в клиенте.
- `frontend/src/surfaces/project-tools/` с маршрутом `/workspaces/:workspaceId/projects/:projectId/tools`: настройки репозитория, таблица политики тулзов, список и форма MCP-серверов с проверкой подключения. Секреты вводятся один раз и не читаются обратно; в клиентском хранилище их нет.
- Клиентская копия прав в `frontend/src/app/permissions.ts` и типы API дополняются новыми действиями и объектами.

### D16. Фиктивные сервисы, eval и e2e

- `backend/scripts/fake_provider.py` получает сценарий вызовов тулзов: блоки `<tool>имя {json}</tool>` в последнем сообщении пользователя исполняются по порядку (следующий вызов — по числу уже полученных результатов), после последнего возвращается текст.
- `backend/scripts/fake_git_host.py` — минимальный API в формате GitHub (`GET /repos/{owner}/{repo}`, `POST /repos/{owner}/{repo}/pulls`, проверка `Authorization`).
- `backend/scripts/fake_mcp_server.py` — фиктивный MCP-сервер по HTTP (JSON-RPC 2.0: `initialize`, `notifications/initialized`, `tools/list`, `tools/call`, заголовок `Mcp-Session-Id`) с простыми тулзами для integration, eval и e2e.
- Eval-набор дополняется сценариями вызова тулза, approval и вызова тулза фиктивного MCP-сервера на фиктивном провайдере с фиктивным драйвером песочницы.
- e2e: администратор настраивает локальный репозиторий и фиктивный git-хост, агент пишет файл, выполняет команду, вызывает тулз фиктивного MCP-сервера, коммитит и открывает PR; человек подтверждает approval; member не может подтвердить. В CI песочница работает на образе `alpine:3.20`.

### D17. Уборка и восстановление

Ход по-прежнему исполняется с `max_attempts = 1`: после потери lease он переходит в `failed` с `worker_interrupted`. Песочница, оставшаяся после падения воркера, убирается периодической задачей `sandbox.cleanup` (раз в час): контейнеры с меткой `berry.sandbox=true` и рабочие копии записей, чей ход завершён или старше `BERRY_SANDBOX_ORPHAN_HOURS` (6 ч), удаляются, запись переходит в `stopped` с кодом `orphaned`. Ветка песочницы остаётся в зеркале: коммиты не теряются и могут быть опубликованы позже. Вызовы тулзов и запросы approval, оставшиеся открытыми после потери воркера, переводятся в `cancelled` той же периодической задачей.

### D18. Образ песочницы

Образ по умолчанию — `mcr.microsoft.com/playwright:v1.50.1-noble` (версия совпадает с `@playwright/test` фронтенда; закрывает открытый вопрос Phase 1 про образ тестировщика). Он содержит git, Node.js и Python; оператор может задать другой образ `BERRY_SANDBOX_IMAGE` (в CI и интеграционных тестах Docker используется `alpine:3.20`).

## Модель данных

Миграции `0008_tool_sandbox` и `0009_mcp` — только добавление таблиц и расширение ограничений.

- `agent_tool_calls` (D2), `tool_approvals` (D4, `tool_call_id` уникален и ссылается на вызов), `project_tool_policies` (D3), `sandbox_runs` (D5, уникальный `turn_id`), `project_repositories` (D7), `pull_requests` (D7), `mcp_servers` (D8).
- `agent_sessions`: `kind` (`main` | `subagent`), `parent_session_id`, `parent_turn_id` (D9).
- `agent_usage`: назначение `subagent`, `subagent_session_id` (D9).
- `agent_stream_events`: новые типы событий (D11).

## Модули

```
backend/app/tools/
  contracts.py      протоколы и dataclass'ы: ToolBinding, ToolRegistry, ToolExecutor,
                    ToolOutcome, BuiltinTool, ToolRunContext, ToolResult, SandboxManager,
                    SandboxDriver, ExecResult, SandboxProcess, GitService, McpService,
                    SubagentService
  models.py         таблицы Phase 3
  events.py         типы событий event log
  catalog.py        встроенные тулзы: спецификации и реализации
  policy.py         режимы тулзов проекта
  registry.py       сборка реестра хода из каталога, политики и MCP
  approvals.py      запрос, решение, ожидание
  executor.py       исполнение вызова: политика, approval, запись, события
  wiring.py         сборка исполнителя хода из сервисов
  sandbox/          driver.py (docker CLI), manager.py (жизненный цикл), paths.py, git.py, cleanup.py
  git/              service.py (тулзы git), providers.py (GitHub), repositories.py, pull_requests.py
  mcp/              client.py (JSON-RPC), service.py (серверы и обнаружение)
backend/app/agent/subagents/  runner.py (дочерняя сессия и цикл)
backend/app/api/routes/       tools.py, approvals.py, repositories.py, mcp_servers.py
```

Зависимости слоёв: `app/agent` использует `app/tools/contracts`; `app/tools` использует `app/agent` (модели, события, поток) и `app/identity` (policy); `app/api` вызывает сервисы.

## Risks / Trade-offs

- Доступ воркера к сокету Docker равносилен root на хосте -> воркер не исполняет код агента; код агента идёт в контейнере без сети и привилегий; риск зафиксирован в `docs/SECURITY.md`, альтернатива (rootless Docker, отдельный хост песочниц) — вне scope.
- Уязвимость контейнерного рантайма -> `--cap-drop ALL`, `no-new-privileges`, лимиты ресурсов, отсутствие сети, секреты и git-метаданные вне записи.
- Исчерпание ресурсов агентом -> лимиты памяти, CPU, процессов, таймауты команд и хода, обрезка вывода и результатов тулзов, лимит итераций.
- Ожидание approval блокирует слот пула ходов -> срок ожидания ограничен и не превышает дедлайн хода, размер пула настраивается; выделенный пул для ожидающих ходов вынесен в Phase 8 (ROADMAP).
- Шум approval при частых вызовах `shell_exec` и MCP -> режим обязателен и не отключается; шум снижается узкими тулзами (`fs_*`, `git_status`), лимитом итераций и сроком ожидания.
- Недоступный MCP-сервер или Docker -> его тулзы не предлагаются, ход продолжается; ошибка песочницы возвращается модели как результат с ошибкой.
- Большие результаты тулзов раздувают контекст -> обрезка результата и оценка контекста с вызовами тулзов, сжатие истории сохраняет порядок.
- Таблицы вызовов и approval растут без удержания -> срок хранения пересматривается в Phase 8.

## Migration Plan

1. Бэкап БД, затем миграции `0008_tool_sandbox` и `0009_mcp` отдельным шагом деплоя (только новые таблицы и расширенные ограничения; откат — `downgrade` без потери данных Phase 1-2).
2. Задать `BERRY_SANDBOX_ROOT` (и `BERRY_SANDBOX_HOST_ROOT`, если воркер в контейнере), смонтировать воркеру сокет Docker и каталог песочниц; при `BERRY_GIT_ALLOW_LOCAL_REPOS=true` локальные репозитории доступны только вне production.
3. После деплоя администратор настраивает репозиторий проекта, политику тулзов и MCP-серверы. До настройки репозитория песочница работает с пустым каталогом, git-тулзы отвечают `repository_not_configured`.
4. Откат: предыдущий образ и `alembic downgrade` до ревизии Phase 2; новый образ на старой схеме не проходит readiness.

## Open Questions

- Нужен ли `LISTEN/NOTIFY` для мгновенного возобновления хода после решения approval (сейчас опрос раз в секунду).
- Срок хранения `agent_tool_calls` и `tool_approvals` (Phase 8).
- Синхронизация статуса PR и поддержка git-провайдеров кроме GitHub (Phase 6).
- Образы песочницы под стек проекта и образ тестировщика для ролей (Phase 4-5).

## Изменения после ревью

Независимое ревью артефактов change выявило расхождения; решения зафиксированы в D2–D5, D8, D11, D14, D16, D17:

- Обязательный approval: `shell_exec` и тулзы всех MCP-серверов всегда требуют человека (решение владельца продукта); `allowed` для них отклоняется.
- Срок approval ограничен дедлайном хода, поэтому `approval_timeout` достижим; ожидающий запрос при любом другом завершении хода переводится в `cancelled`.
- Контейнер песочницы получает метки `berry.sandbox=true` и `berry.run_id`, по которым работает уборка.
- Результаты тулзов проходят редакцию секретов; адрес репозитория со встроенными креденшелами отклоняется.
- Файл секретов stdio-сервера принадлежит `BERRY_SANDBOX_MCP_UID`; совпадение этого uid с uid кода агента запрещает запуск.
- Открытые вызовы и запросы approval при завершении хода переводятся в `cancelled`.
- Области personal access token: добавлена `repositories:read`, соответствие «действие → область» зафиксировано в `docs/ACCESS.md`.
- Дельта `agent-runtime` дополнена MODIFIED-блоками для сообщений сессии, отмены хода, fallback-цепочки, модели и попыток хода, событий потока и ограничений времени.
