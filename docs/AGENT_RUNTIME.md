# Agent Runtime v2

Рантайм агентов v2: структурированный транскрипт `blocks` JSONB, многоуровневая mid-turn
компактизация, адаптеры OpenAI-совместимых и Anthropic провайдеров, батчинг потока,
параллельные read-only тулзы, двухфазный атомарный durable suspend/resume, мгновенная отмена
через `LISTEN turn_cancel`, точная пошаговая `Decimal`-тарификация и изолированные саб-агенты.
Нормативные требования — в `openspec/changes/berry-v2-architecture/specs/agent-runtime/spec.md`,
слой тулзов, песочницы и git-доставки описан в `docs/TOOLS.md`.

## Путь сообщения и жизненный цикл хода

1. `POST .../agent-sessions/{id}/messages` в одной транзакции сохраняет сообщение `user`,
   создаёт ход в состоянии `queued` и ставит задачу `agent.run_turn` в очередь `agent`.
2. Воркер атомарно захватывает ход условным `UPDATE`
   (`status = 'queued' OR status = 'waiting_human' OR (status = 'running' AND lease_expires_at < now())`)
   с записью `lease_owner` и `lease_expires_at`.
3. Перед **каждой** итерацией цикла модель/тулзы проверяется бюджет контекста (Слой 1 `$0`
   сворачивание старых `tool_result` + Слой 2 rolling LLM-сводка).
4. Потоковые фрагменты текста (`delta`) и рассуждений (`thinking_delta`) объединяются в батчи
   по `BERRY_AGENT_STREAM_BATCH_MS` (50–100 мс), а при появлении вызовов тулзов ассистентское
   сообщение со структурированными `blocks` сохраняется до исполнения батча.
5. Смежные `read_only = true` вызовы в режиме `allowed` исполняются параллельно через
   `futures::future::join_all` (`backend/crates/berry-tools/src/executor.rs`); мутирующие вызовы —
   последовательно; `approval_required` переводит ход в `waiting_human` через двухфазный атомарный
   suspend.
6. При завершении ход в одной транзакции сохраняет хвост ответа, агрегированный пошаговый
   `Decimal`-расход (`agent_usage`, включая саб-агентов), публикует доменное событие и событие
   потока и удаляет WIP-снимок.

У сессии один активный ход: частичный уникальный индекс `uq_agent_turns_active` охватывает
`queued`, `running` и `waiting_human`. При потере воркера (`SIGKILL`) и истечении lease
периодическое восстановление (`recover_expired_turns`) переводит зависшие `running`-ходы
(включая обычные не-воркфлоу сессии) в `failed` с кодом `worker_interrupted`, разблокируя
сессию.

## Структурированный транскрипт и `sanitize_transcript()`

Сообщения в `agent_messages` хранят структурированный список блоков `blocks` JSONB:
`text`, `thinking` (+ `signature`), `tool_use` (с оригинальным `provider_call_id` и `args`),
`tool_result` (с `tool_call_id`, `execution_id`, `is_error`, `error_code`, `truncated`).

Перед каждым запросом к провайдеру `backend/crates/berry-agent/src/transcript.rs:sanitize_transcript()` гарантирует:

- удаление пустых текстовых блоков;
- строгую парность `tool_use` ↔ `tool_result` по оригинальному `provider_call_id`: для
  прерванных вызовов синтезируется `tool_result` с `is_error=true, error_code="tool_interrupted"`,
  а сиротские `tool_result` отбрасываются;
- ведущее не-системное сообщение всегда имеет роль `user`;
- для Anthropic смежные сообщения одной эффективной роли (`user` и `tool`) склеиваются,
  а `thinking`-блоки с `signature` сохраняются.

## Провайдеры, модели и адаптеры v2

Провайдер принадлежит workspace (`openai_compatible` или `anthropic`), ключ и опциональный
URL прокси (`http`, `https`, `socks5`) хранятся в криптоформате `v2.<kid>` с раздельными
AAD (`model_provider` и `model_provider_proxy`, см. `docs/SECURITY.md`), а пользовательские
HTTP-заголовки настраиваются per-provider в `model_providers.extra_headers` (глобальный
заголовок `x-opencode-session` удалён).

Возможности и диалект модели (`provider_models`):

- `supports_streaming`, `supports_tools`, `supports_images`, `supports_prompt_caching`,
  `supports_extended_thinking`, `supports_stream_options`, `supports_temperature`,
  `max_tokens_param` (`max_tokens` | `max_completion_tokens`);
- цены за миллион токенов в `USD`: `input_price_per_million`, `output_price_per_million`,
  `cached_price_per_million`, `cache_creation_price_per_million`,
  `reasoning_price_per_million`.

Гарантии адаптеров (`backend/crates/berry-agent/src/adapters.rs`, `urls.rs`, `sse.rs`):

- DNS-pinned HTTP-клиенты `reqwest::Client` (`backend/crates/berry-agent/src/urls.rs:build_pinned_http_client`)
  с `resolve_to_addrs`, отключёнными редиректами (`Policy::none()`), проверкой хоста прокси против
  link-local/cloud metadata с разделением TLS SNI прокси и целевого провайдера и раздельными
  таймаутами `connect`/`read`/`write` (`BERRY_AGENT_PROVIDER_CONNECT_TIMEOUT_SECONDS`,
  `BERRY_AGENT_PROVIDER_TIMEOUT_SECONDS`, `BERRY_AGENT_PROVIDER_WRITE_TIMEOUT_SECONDS`);
  отказы и ошибки авторизации прокси транслируются в `provider_unavailable` /
  `provider_timeout` без утечки учётных данных и штатно запускают fallback-цепочку;
- нормализация базового URL Anthropic: суффикс `/v1` никогда не дублируется (`/v1/v1`);
- трансляция `reasoning_content`/`reasoning` и Anthropic `thinking_delta`/`signature_delta`
  в события `ThinkingDelta` → `STREAM_THINKING_DELTA`;
- строгий контроль маркеров конца потока (`[DONE]` / `message_stop`): преждевременный EOF
  возвращает `ProviderError(INCOMPLETE_STREAM)`, а `content_filter`/`refusal` — `PROTOCOL`;
- ограниченный SSE-буфер (`1 MiB` строка, `4 MiB` кадр);
- сборка потоковых вызовов тулзов по `index` с fallback по `id` и сортировкой по индексу;
- ретраи транзиентных ошибок (`429`, `500/502/503/529`, сетевые) с экспоненциальным backoff
  и учётом `Retry-After` до первого фрагмента (`BERRY_AGENT_PROVIDER_MAX_RETRIES`);
- запрет слепого fallback на `400 BAD_REQUEST`; перепроверка компактизации при переключении
  на fallback-модель с меньшим окном контекста;
- самовосстановление при синтаксически битом JSON аргументов тулза: рантайм возвращает
  структурированный `tool_result` с кодом `invalid_json_arguments` вместо падения хода.

## Многоуровневая mid-turn компактизация

Оценка размера контекста учитывает алфавит (латиница ~4 симв/токен, кириллица/CJK ~1.5
симв/токен), JSON-схемы доступных тулзов, резерв `max_output_tokens` и фактический
`input_tokens` предыдущего шага. Из БД загружаются только последний `summary` и записи
`WHERE seq > summary.covers_through_seq`.

При превышении `BERRY_AGENT_COMPACTION_THRESHOLD` (0.8) перед любой итерацией хода
(`backend/crates/berry-agent/src/context.rs`):

1. **Слой 1 ($0):** `collapse_old_tool_results()` сворачивает старые крупные `tool_result`
   за пределами последних атомарных групп без вызова LLM и без мутации БД.
2. **Слой 2 (LLM):** если окно всё ещё превышено, `compaction_plan()` режет историю строго по
   атомарным группам (никогда не разрывая пару `assistant(tool_use)` + `tool(tool_result)`),
   передаёт `[previous_summary] + old_atomic_groups` с чанкингом и полным fallback по цепочке
   моделей. Новая сводка сохраняется как сообщение `summary`, исходная история не удаляется.

## Двухфазный атомарный durable suspend и resume

При встрече вызова тулза с политикой `approval_required` ход не блокирует слот воркера и не
держит контейнер песочницы:

1. **Фаза 1 (вне транзакции БД):** сохраняется WIP-снимок незакоммиченных правок в detached
   git-ссылку `refs/berry/wip/<turn_id>` в bare-зеркале проекта (или в ограниченный архив
   `wip/<turn_id>.tar.gz` при отсутствии репозитория), затем останавливается контейнер
   (`reason="waiting_human"`) и закрываются MCP-клиенты.
2. **Фаза 2 (одна атомарная транзакция БД):** создаётся запись `Approval` (видимая в API
   строго после остановки контейнера), вызов переводится в `pending_approval`, а ход — в
   `waiting_human` с сохранением `current_iteration`, `active_elapsed_ms` и `wip_ref`.
3. **Возобновление (`agent.resume_turn`):** решение человека в `decide_approval()` в той же
   транзакции ставит задачу `agent.resume_turn`. Новый воркер читает батч итерации
   `(turn_id, current_iteration)` по `position`, не повторяет завершённые `0..k-1`,
   восстанавливает WIP-снимок как незакоммиченные правки в новом контейнере, обрабатывает
   решение по вызову `k` (`approved` / `denied` / `expired` / `cancelled`) и продолжает `k+1..N-1`
   (включая повторные приостановки в том же батче).
4. **Очистка:** при переходе хода в итоговое состояние или прямой отмене из `waiting_human`
   WIP-снимок удаляется.

Время ожидания в `waiting_human` не расходует активный лимит `BERRY_AGENT_TURN_TIMEOUT_SECONDS`
(учитывается только `active_elapsed_ms`); срок подтверждения регулируется отдельно через
`BERRY_AGENT_APPROVAL_TIMEOUT_SECONDS`.

## Учёт токенов и стоимости

По каждому вызову модели сохраняются `input_tokens`, `output_tokens`, `cached_tokens`,
`cache_creation_tokens` и `reasoning_tokens`. Стоимость вычисляется в точном `Decimal`
(квантование `0.000001`) строго по тарифам модели данного вызова без двойного счёта кэша и
рассуждений.

Событие `turn_completed` и `GET .../agent-sessions/{id}/totals` агрегируют фактические
десятичные суммы всех записей `agent_usage` хода/сессии (включая fallback-переключения,
компактизацию и саб-агентов) в виде точных строк `Decimal`.

## Мгновенная отмена и поток SSE

- `GET .../agent-sessions/{id}/stream` отдаёт события (`turn_started`, `delta`,
  `thinking_delta`, `turn_waiting_human`, `tool_call_started`, `tool_output_chunk`,
  `tool_call_completed`, `approval_requested`, `approval_resolved`, `subagent_started`,
  `subagent_completed`, `turn_completed`, `turn_failed`, `turn_cancelled`). Курсор
  `Last-Event-ID` принимает строго ASCII-цифры; истечение проверяется условием
  `cursor < oldest - 1`.
- `POST .../turns/{turn_id}/cancel`:
  - для `queued` — мгновенная отмена;
  - для `waiting_human` — прямая атомарная отмена хода, ожидающих `approvals`, `questions`,
    вызовов `queued`/`pending_approval` и удаление WIP-снимка;
  - для `running` — ставит `cancel_requested = true` и шлёт `NOTIFY turn_cancel`. Воркер
    получает сигнал через `LISTEN turn_cancel`, немедленно отменяет HTTP-поток провайдера,
    убивает дочерние процессы песочницы/git и дочерние ходы саб-агентов.

## Саб-агенты v2

Тулз `subagent_spawn` создаёт дочернюю сессию (`kind = 'subagent'`, глубина 1):

- исполнитель саб-агента привязан к `child_turn_id` (`is_subagent=True`), поэтому его уборка
  никогда не затрагивает открытые вызовы и подтверждения родителя;
- саб-агент наследует `role_key` и цепочку моделей родительской сессии;
- время работы ограничено отдельным таймаутом `BERRY_AGENT_SUBAGENT_TIMEOUT_SECONDS` и лимитом
  итераций `BERRY_AGENT_SUBAGENT_MAX_ITERATIONS`;
- тулзы с режимом `approval_required` скрываются из описаний саб-агента, а их прямой вызов
  отклоняется кодом `subagent_approval_not_supported`;
- расход моделей саб-агента записывается на `turn_id` и `session_id` родителя с назначением
  `subagent` и автоматически попадает в `turn_completed` и `GET .../usage`.

## Коды отказов

| Код | Когда возникает |
|---|---|
| `provider_auth` | провайдер отклонил ключ (401, 403) |
| `provider_rate_limited` | превышен лимит запросов (429) после ретраев |
| `provider_timeout` | провайдер не ответил за таймаут |
| `provider_unavailable` | провайдер недоступен (5xx) после ретраев |
| `provider_bad_request` | провайдер отклонил запрос (400; без слепого fallback) |
| `context_too_large` | провайдер отклонил запрос по размеру контекста |
| `provider_protocol` | нарушен протокол ответа (`content_filter`, `refusal`, битый SSE) |
| `incomplete_stream` | преждевременный обрыв потока до `[DONE]` / `message_stop` |
| `invalid_json_arguments` | битый JSON аргументов тулза (возвращается модели для самоисправления) |
| `subagent_approval_not_supported` | попытка саб-агента вызвать `approval_required` тулз |
| `subagent_timeout` | превышен `BERRY_AGENT_SUBAGENT_TIMEOUT_SECONDS` |
| `unexpected_tool_call` | модель вернула вызов тулза при пустом реестре |
| `tool_iteration_limit` | превышен лимит итераций или сработал детектор зацикливания |
| `approval_timeout` | истёк срок ожидания подтверждения человека |
| `question_timeout` | истёк срок ожидания ответа на вопрос роли |
| `compaction_failed` | сбой сжатия истории на всех моделях цепочки |
| `model_not_configured` | не назначена ни одна включённая модель |
| `turn_timeout` | превышен активный бюджет `BERRY_AGENT_TURN_TIMEOUT_SECONDS` |
| `worker_interrupted` | исполнитель хода потерял lease |
