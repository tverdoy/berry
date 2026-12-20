# Tools (v2)

Слой тулзов — единственный способ, которым агент читает и изменяет код, запускает команды,
работает с git/PR, обращается к MCP-серверам и оркестрирует задачи проекта.
Требования зафиксированы в `openspec/changes/berry-v2-architecture/specs/` (`tool-registry`,
`sandbox-runtime`, `git-delivery`, `mcp-integration`), архитектурные решения — в
`openspec/changes/berry-v2-architecture/design.md` (D4–D7).

## Архитектура и инверсия зависимостей (`ToolProvider`)

Крейт `backend/crates/berry-tools/` не зависит от `berry-office`, `berry-workflow`, `berry-coo` и
`berry-bin` (границы Cargo-крейтов проверяются `scripts/ai/check_arch.py` в составе `make check-ai`).

```
               backend/crates/berry-bin/src/wiring.rs (composition root)
          +------------------+-------------------+------------------+
          |                  |                   |                  |
   CoreToolProvider   OfficeToolProvider  WorkflowToolProvider  CooToolProvider
    (berry-tools)       (berry-office)      (berry-workflow)      (berry-coo)
          |                  |                   |                  |
          +------------------+-------------------+------------------+
                                     |
                                     v
       berry-tools/src/contracts.rs -> policy.rs -> executor.rs
       (ToolProvider,                  (1 SQL batch  (jsonschema Draft 2020-12,
        ApprovalBackend,                effective_    cached policies &
        TaskGitHook)                    policies)     project secrets,
                                                      redaction, truncation)
```

Порядок исполнения вызова тулза:

1. Реестр и политики хода (`backend/crates/berry-tools/src/policy.rs`, `catalog.rs`) отдают привязку
   (`ToolBinding`) и кэшированную политику (`ToolPolicyDecision`) из одного пакетного SQL-запроса на
   старт хода.
2. Исполнитель (`backend/crates/berry-tools/src/executor.rs`) проверяет эффективный режим (включая
   regex-правила `command_rules` для `shell_exec`) и валидирует аргументы полным валидатором JSON
   Schema (`jsonschema::draft202012`), возвращая ВСЕ ошибочные поля за один раз.
3. При необходимости запрашивается подтверждение человека через `ApprovalBackend`.
4. Тулз исполняется в контейнере через `berry-sandbox-agent` (или через сервис git/MCP/домена).
5. Результат и потоковые чанки (`STREAM_TOOL_OUTPUT_CHUNK`) проходят точное маскирование
   секретов текущего проекта и многострочную редакцию `backend/crates/berry-core/src/redaction.rs`,
   а при превышении `BERRY_TOOL_RESULT_MAX_BYTES` выгружаются в ограниченный spill-файл с явным
   маркером усечения (и сохранением head+tail для команд).

## Каталог инструментов кодирования и базовых тулзов (`CoreToolProvider`)

Во всех JSON Schema параметров включён `additionalProperties: false`. Read-only тулзы
помечены `read_only=True` для безопасного параллельного исполнения смежных вызовов.

| Тулз | Read-only | По умолчанию | Песочница | Аргументы | Назначение |
|---|---|---|---|---|---|
| `read_file` | да | `allowed` | да | `path`, `offset_line`, `limit_lines` | чтение файла с номерами строк и диапазонами (включая файлы >100 КБ) |
| `edit_file` | нет | `allowed` | да | `path`, `old_string`, `new_string`, `replace_all` | точечная замена без перезаписи файла целиком |
| `apply_patch` | нет | `allowed` | да | `diff` | применение unified diff к одному или нескольким файлам |
| `write_file` | нет | `allowed` | да | `path`, `content` | создание или полная перезапись файла |
| `delete_file` | нет | `allowed` | да | `path` | удаление регулярного файла |
| `move_file` | нет | `allowed` | да | `src`, `dst` | перемещение/переименование файла |
| `glob_files` | да | `allowed` | да | `pattern`, `path`, `max_results` | поиск файлов по glob с учётом `.gitignore` |
| `grep_search` | да | `allowed` | да | `pattern`, `path`, `glob`, `case_insensitive`, `max_results` | поиск по коду с учётом `.gitignore` и защитой от ReDoS |
| `fs_read`, `fs_list`, `fs_search`, `fs_write` | да/нет | `allowed` | да | совместимые аргументы v1 | псевдонимы файловых тулзов для обратной совместимости |
| `shell_exec` | нет | `allowed` | да | `command`, `cwd`, `timeout_seconds` (1..600) | команда в изолированном контейнере с `stdout`/`stderr`, стримингом и head+tail |
| `git_status`, `git_diff`, `git_log` | да | `allowed` | да | `path`, `cached`, `limit` | инспекция состояния, diff и истории ветки |
| `git_commit` | нет | `allowed` | да | `message`, `paths` (опционально) | выборочный или полный коммит в ветке задачи |
| `git_push` | нет | `approval_required` | да | без аргументов | публикация ветки `berry/*` (защищённые ветки заблокированы системно) |
| `git_open_pr` | нет | `approval_required` | да | `title`, `body`, `base`, `draft` | публикация ветки и идемпотентный upsert PR |
| `subagent_spawn` | нет | `allowed` | нет | `task`, `allowed_tools` | порождение саб-агента (глубина 1) |

Доменные провайдеры подключают:
- `OfficeToolProvider`: `task_create`, `task_comment`, `handoff`, `ask_human`,
  `request_acceptance`, `artifact_create`, `artifact_list` (`read_only=True`), `open_surface`;
- `WorkflowToolProvider`: `workflow_plan` и граф-осознанный `handoff` в активном прогоне;
- `CooToolProvider`: `imp_create` (и диагностические тулзы Engineering Ops).

## Настраиваемые политики доверия и `command_rules`

Эффективный режим тулза вычисляется пакетно без N+1 (`effective_policies`) по таблице
`project_tool_policies` и кэшу `mcp_servers.discovered_tools`:

- `shell_exec` внутри air-gapped песочницы по умолчанию имеет режим `allowed`; администратор
  (`tool.manage`) может переключить его в `approval_required`/`disabled` или задать
  `command_rules`: `{"allow_patterns": [...], "approval_patterns": [...], "deny_patterns": [...]}`.
  Приоритет оценки: `disabled` → `deny_patterns` (`tool_disabled`) → `approval_patterns`
  (`approval_required`) → `allow_patterns` (`allowed`) → базовый режим.
- `git_push` (только ветки `berry/*`) и `git_open_pr` по умолчанию `approval_required`,
  но администратор может перевести их в `allowed`; мутация защищённых веток (`default_branch`,
  `main`, `trunk`, `master`) остаётся системно заблокированной.
- Обнаруженные MCP-тулзы (`mcp__<server>__<tool>`) по умолчанию требуют `approval_required`
  (недоверенный `readOnlyHint` игнорируется), отображаются в `GET /tools` без внешнего I/O
  и могут быть явно переведены администратором в `allowed` через `PUT /tools/{tool_name}`.
- Операции с `approval_mandatory=True` (системная защита) нельзя перевести в `allowed` (400).

```
GET /api/workspaces/{workspace_id}/projects/{project_id}/tools
PUT /api/workspaces/{workspace_id}/projects/{project_id}/tools/{tool_name}
    { "mode": "disabled" | "allowed" | "approval_required", "command_rules": { ... } }
```

## Усечение, выгрузка больших выводов и редакция секретов

- Тулзы и исполнитель никогда не обрезают результат молча: при превышении лимита
  добавляется маркер `[... truncated: omitted N bytes; full=spill://<turn_id>/<call_id>.log ...]`,
  а для команд сохраняются первые 40% и последние 60% вывода (чтобы не терять трейсбеки и
  итог тестов). В `tool.call_completed` и `STREAM_TOOL_CALL_COMPLETED` записываются
  `result_length`, `full_result_length` и `truncated`.
- Сбор секретов (`collect_project_secrets`) ограничен текущим проектом (токен и webhook-секрет
  репозитория, секреты MCP-серверов проекта) без массовой расшифровки ключей `ModelProvider`
  всего workspace; поверх точного маскирования всегда применяется многострочная шаблонная
  редакция `backend/crates/berry-core/src/redaction.rs` (`redact_str` / `redact_str_with_secrets`).

## Песочница, `berry-sandbox-agent`, Git и изолированные MCP-серверы

- Файловые и командные операции внутри реального Docker-контейнера выполняются статическим
  Rust-бинарником `berry-sandbox-agent` (`backend/crates/berry-sandbox-agent/`, `linux/amd64` +
  `linux/arm64`, статическая сборка musl),
  смонтированным через read-only daemon-local том `berry-agent-<sha>-<arch>:/opt/berry:ro`.
- Контейнеры запускаются с `--read-only`, `--cap-drop ALL`, `--security-opt no-new-privileges`,
  `--ipc=private`, `--ulimit nofile`, `--tmpfs /tmp:rw,noexec,nosuid,size=256m`, метками
  `berry.managed=true`/`berry.resource_kind` и поддержкой проектных сред (`project_environments`)
  со сборкой через Berry Egress Proxy и `--internal` sidecar-сетями.
- Персистентная ветка задачи — `berry/task-<short_id>` (`berry/session-<short_id>` для
  интерактивных сессий); поддерживаются GitHub, GitLab и Gitea, идемпотентный upsert PR,
  `POST .../repository/check`, HMAC webhook `POST /api/webhooks/git/{provider}` и `git.sync_pr_status`.
- Stdio MCP-серверы исполняются в отдельных эфемерных `--read-only` контейнерах вне `/workspace`
  (`--network none` или `--internal` `berry-egress-net`), а HTTP MCP использует потоковый
  транспорт `2025-03-26` с `Mcp-Session-Id`, пагинацией `nextCursor` и DNS-pinned SSRF-защитой.

## Коды ошибок вызова тулза

| Код | Когда возникает |
|---|---|
| `tool_not_found` | тулза нет в реестре хода |
| `tool_disabled` | режим тулза в проекте — `disabled` (или команда попала в `deny_patterns`) |
| `invalid_arguments` | аргументы не проходят JSON Schema (`jsonschema::draft202012`, перечисляются все ошибки) |
| `invalid_json_arguments` | модель передала невалидный JSON аргументов |
| `approval_denied` | человек отклонил вызов |
| `approval_timeout` | истёк срок ожидания подтверждения (ход отказывает) |
| `subagent_approval_not_supported` | саб-агент попытался вызвать `approval_required` тулз |
| `tool_failed` | тулз завершился ошибкой |
| `sandbox_exec_failed` | команда в песочнице вернула ненулевой код выхода |
| `sandbox_unavailable` | демон Docker недоступен |
| `sandbox_exec_timeout` | команда превысила предел времени |
| `path_outside_workspace` | путь ведёт за пределы рабочей копии или в `.git` |
| `text_not_found` / `ambiguous_match` | фрагмент `edit_file` не найден или неоднозначен |
| `repository_not_configured` / `push_rejected` | репозиторий не настроен или ветка защищена |
| `mcp_error` / `mcp_unavailable` / `mcp_forbidden_address` | ошибка или недоступность MCP-сервера |

## Наблюдаемость

Метрики и спаны слоя описаны в `docs/OPERATIONS.md` (`agent_tool_calls_total`,
`agent_tool_call_duration_seconds`, `sandbox_runs_total`, `sandbox_exec_total`,
`mcp_calls_total`, `git_pull_requests_total`). Имена MCP-серверов, аргументы и тексты
результатов в метрики, спаны и event log не попадают.
