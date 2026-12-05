# Agent Runtime

Рантайм агентов Phase 2: провайдеры и модели, назначения и fallback-цепочка, компактизация
контекста, учёт токенов и стоимости, поток и отмена хода. Требования — в
`openspec/changes/office-agent-runtime/specs/`, решения — в `design.md` этого change.

## Путь сообщения

1. `POST .../agent-sessions/{id}/messages` в одной транзакции сохраняет сообщение, создаёт ход
   в состоянии `queued` и ставит задачу `agent.run_turn` в очередь `agent`. Ответ возвращается
   сразу и не ждёт вызова модели.
2. Воркер берёт задачу очереди `agent` и исполняет ходы в ограниченном пуле
   (`BERRY_AGENT_MAX_CONCURRENT_TURNS`, по умолчанию 4). Очередь `default` остаётся
   последовательной, чтобы проекции и удержание не ждали длинного вызова модели.
3. Ход разрешает цепочку моделей, собирает контекст, при необходимости сжимает историю и
   вызывает модель. Фрагменты ответа пишутся в `agent_stream_events` с монотонным `seq`.
4. По завершении ход сохраняет сообщение ассистента, расход и событие потока
   (`turn_completed`, `turn_failed` или `turn_cancelled`) в одной транзакции.

У сессии один активный ход: частичный уникальный индекс не даёт создать второй. Задача хода
создаётся с одной попыткой: повторный вызов модели дублировал бы расход. Если исполнитель
потерял lease, ход завершается кодом `worker_interrupted` с сохранением полученного текста.

## Провайдеры и модели

Провайдер принадлежит workspace: название, тип (`openai_compatible` или `anthropic`), base URL,
зашифрованный ключ и признак включения. Ключ шифруется отдельным ключом данных, который
зашифрован мастер-ключом `BERRY_MASTER_KEY`; в ответах API возвращается только маска.
Расшифрованный ключ живёт только внутри вызова адаптера.

Правила base URL (защита от SSRF):

- публичный адрес — только HTTPS;
- адреса, которые разрешаются в приватную, loopback или link-local сеть, отклоняются, пока
  `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS=false`;
- HTTP допускается только для внутренних адресов и только при включённой настройке — так
  работают локальные Ollama, vLLM и фиктивный провайдер e2e;
- адрес проверяется при сохранении, перед проверкой подключения и перед каждым вызовом модели.

Модель провайдера: идентификатор для API (`model_id`), отображаемое название, capability-флаги
(поток, вызов тулзов, изображения, кэширование промпта), окно контекста, лимит выходных
токенов, цены за миллион токенов (вход, выход, кэш) и валюта USD. Цены необязательны: без них
ход сохраняет токены, но не стоимость.

Проверка подключения (`POST .../providers/{id}/check`) обращается к провайдеру без вызова модели
и возвращает только успех или тип ошибки.

## Заголовок сессии

Шлюзы, которые маршрутизируют диалог по идентификатору сессии, отклоняют запрос без него:
OpenCode Go (base URL `https://opencode.ai/inference/go/openai/v1`) отвечает 400 с типом
`MissingSessionID`. Поэтому каждый вызов модели отправляет заголовок `x-opencode-session` со
стабильным идентификатором сессии агента. Значение одинаково для всех попыток fallback-цепочки
и для вызова сжатия истории, поэтому шлюз видит один диалог. Провайдеры, которым заголовок не
нужен, его игнорируют.

Заголовок отправляется обоим типам провайдеров (`openai_compatible` и `anthropic`): тип
провайдера не определяет, нужен ли шлюзу идентификатор диалога. В заголовке только
идентификатор сессии агента — текста сообщений, ключей и идентификаторов пользователей в нём
нет.

## Назначения и fallback-цепочка

Цепочка моделей назначается на workspace и может быть переопределена на проект. При отсутствии
назначения проекта ходы используют цепочку workspace. Длина цепочки — от одной до пяти моделей,
порядок значим. Используются только включённые модели включённых провайдеров.

Fallback срабатывает только до первого фрагмента ответа:

- отказ модели до первого фрагмента переводит ход на следующую модель цепочки;
- отказ после первого фрагмента завершает ход без смены модели — иначе клиент получил бы
  смешанный вывод двух моделей; полученный текст сохраняется;
- если цепочка исчерпана, ход завершается отказом с кодом последней попытки;
- попытки и причины отказа пишутся в `agent_turns.attempts`.

API проверяет разрешимость модели при отправке сообщения и отвечает 409 `model_not_configured`,
если назначенной модели нет; воркер разрешает цепочку заново перед вызовом.

## Компактизация контекста

Размер контекста оценивается эвристикой (символы, делённые на четыре, плюс накладные расходы
сообщения); числа usage от провайдера остаются источником истины для стоимости.

Если оценка превышает `BERRY_AGENT_COMPACTION_THRESHOLD` (0.8) от окна первой модели цепочки,
система сохраняет системный промпт и последние `BERRY_AGENT_COMPACTION_KEEP_MESSAGES` (6)
сообщений, а более старые сжимает в summary одним вызовом модели с тем же заголовком
сессии, что и ответ хода. Summary — сообщение с ролью
`summary` и границей `covers_through_seq`; исходные сообщения остаются в истории. Расход на
сжатие пишется отдельной записью с назначением `compaction`. Сбой сжатия — отказ хода с кодом
`compaction_failed`, а не молчаливое усечение.

## Учёт токенов и стоимости

По каждому вызову модели сохраняются входные, выходные и кэшированные токены. Стоимость
рассчитывается по ценам модели за миллион токенов и округляется до шести знаков; кэшированные
токены входят в `input_tokens` и тарифицируются по цене кэша, а если она не задана — по цене
входа. Без цен входа и выхода стоимость не сохраняется.

Итоги по сессии (`GET .../agent-sessions/{id}/totals`) возвращают сумму токенов и сумму
стоимости по каждой валюте; расход по вызовам (`GET .../agent-sessions/{id}/usage`) — модель,
токены и стоимость каждого ответа. Событие `agent.usage_recorded` публикуется в той же
транзакции, что и запись расхода, и содержит метаданные без текста сообщений.

## Поток, отмена и переподключение

События потока сессии отдаёт `GET .../agent-sessions/{id}/stream?after_seq=N` (SSE). Курсор —
параметр `after_seq` или заголовок `Last-Event-ID`. Типы событий: `turn_started`, `delta`,
`turn_completed`, `turn_failed`, `turn_cancelled`. Событие `turn_completed` содержит модель,
токены и стоимость ответа.

События потока хранятся `BERRY_AGENT_STREAM_RETENTION_HOURS` (24 ч) и удаляются периодической
задачей `agent.cleanup_stream`. Если события до курсора клиента уже удалены, сервер отвечает
409 `stream_cursor_expired`, и клиент перечитывает историю сессии.

Отмена хода (`POST .../agent-sessions/{id}/turns/{turn_id}/cancel`) останавливает поток на
следующей записи фрагмента: полученный текст сохраняется как сообщение ассистента, ход
переходит в `cancelled`.

## Коды отказов

| Код | Когда возникает |
|---|---|
| `provider_auth` | провайдер отклонил ключ (401, 403) |
| `provider_rate_limited` | превышен лимит запросов (429) |
| `provider_timeout` | провайдер не ответил за `BERRY_AGENT_PROVIDER_TIMEOUT_SECONDS` |
| `provider_unavailable` | провайдер недоступен (5xx) |
| `provider_bad_request` | провайдер отклонил запрос (4xx) |
| `context_too_large` | провайдер отклонил запрос по размеру контекста |
| `provider_protocol` | нарушен протокол ответа или потока |
| `unexpected_tool_call` | модель вернула вызов тулза при пустом реестре (Phase 2) |
| `compaction_failed` | сбой сжатия истории |
| `model_not_configured` | для проекта и workspace не назначена включённая модель |
| `turn_timeout` | ход длится дольше `BERRY_AGENT_TURN_TIMEOUT_SECONDS` |
| `worker_interrupted` | исполнитель хода потерял lease |

Коды конфликтов API: `turn_active` (в сессии уже выполняется ход), `session_archived`,
`model_not_configured`, `stream_cursor_expired`.

## Сценарий на чистой установке

Сценарий воспроизводится на пустой установке: владелец создаёт провайдера и модель, назначает
цепочку, открывает сессию в проекте и отправляет сообщение.

Подготовка:

```bash
make up                       # Postgres, миграции, API, воркер и фиктивный провайдер
cd frontend && pnpm dev       # интерфейс на http://localhost:5173
```

В корневом `.env` нужен `BERRY_MASTER_KEY` (32 байта в hex или base64): без него API не создаёт
провайдеров. `make` передаёт корневой `.env` в Compose; при прямом вызове
`docker compose -f deploy/compose.yaml ...` переменные читаются из `deploy/.env`.

Через интерфейс:

1. Войти владельцем и открыть workspace.
2. Открыть «Providers», создать провайдера: тип `openai_compatible`, base URL
   `http://fake-provider:8001/v1`, ключ `fake-key`; нажать «Проверить подключение».
3. Добавить модель `fake-gpt` с ценами за миллион токенов.
4. Назначить цепочку на workspace.
5. Открыть проект, нажать «Чат агента», создать сессию и отправить сообщение: ответ приходит
   потоком, под ответом видны модель, токены и стоимость.

Через API (тот же сценарий; сессия — cookie, изменяющие запросы — `X-CSRF-Token`):

```bash
# Вход владельца: на пустой установке — bootstrap, на непустой — login.
curl -s -c cookies.txt -X POST localhost:8000/api/auth/bootstrap \
  -H 'Content-Type: application/json' \
  -d '{"username": "owner", "password": "owner-password-123", "workspace_name": "Основной"}' \
  > session.json
CSRF=$(python3 -c 'import json; print(json.load(open("session.json"))["csrf_token"])')
WS=$(curl -s -b cookies.txt localhost:8000/api/workspaces \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)[0]["id"])')

# Проект, провайдер, модель и цепочка назначений.
PROJECT=$(curl -s -b cookies.txt -X POST localhost:8000/api/workspaces/$WS/projects \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"name": "Проверка", "visibility": "workspace"}' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')

PROVIDER=$(curl -s -b cookies.txt -X POST localhost:8000/api/workspaces/$WS/providers \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"name": "Локальный", "type": "openai_compatible",
       "base_url": "http://fake-provider:8001/v1", "api_key": "fake-key"}' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')

MODEL=$(curl -s -b cookies.txt -X POST localhost:8000/api/workspaces/$WS/providers/$PROVIDER/models \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"model_id": "fake-gpt", "display_name": "fake-gpt",
       "context_window": 128000, "max_output_tokens": 4096,
       "input_price_per_million": 3, "output_price_per_million": 15}' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')

curl -s -b cookies.txt -X PUT localhost:8000/api/workspaces/$WS/model-assignments \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d "{\"model_ids\": [\"$MODEL\"]}"

# Сессия агента, поток и сообщение.
SESSION=$(curl -s -b cookies.txt -X POST \
  localhost:8000/api/workspaces/$WS/projects/$PROJECT/agent-sessions \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' -d '{"title": "Проверка"}' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')

curl -N -b cookies.txt \
  localhost:8000/api/workspaces/$WS/projects/$PROJECT/agent-sessions/$SESSION/stream &

curl -s -b cookies.txt -X POST \
  localhost:8000/api/workspaces/$WS/projects/$PROJECT/agent-sessions/$SESSION/messages \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' -d '{"content": "Привет"}'
```

Ожидаемый результат: в потоке приходят `turn_started`, несколько `delta` и `turn_completed` с
моделью, токенами и стоимостью; `GET .../agent-sessions/$SESSION/messages` содержит сообщение
ассистента, `GET .../totals` и `GET .../usage` — токены и стоимость.

Тот же сценарий автоматизирован: `make e2e` (браузерные сценарии чата и провайдеров) и
`make eval` (инварианты рантайма на фиктивном провайдере).
