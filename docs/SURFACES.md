# Surfaces (v2 «Mission Control»)

Слой представления berry v2: кокпит `100dvh`, единый SSE-поток workspace (`WorkspaceStreamProvider`),
поверхности проекта с ленивой загрузкой (`React.lazy` + `<Suspense>`), интерактивный граф
воркфлоу на `@xyflow/react` + `@dagrejs/dagre`, очереди человека, Engineering Ops (COO)
и дизайн-система «Dither / Tactical Editorial».

Требования — в `openspec/specs/` (`surfaces-ui`, `design-system-v2`), права — в `docs/ACCESS.md`,
события — в `docs/EVENT_LOG.md`, метрики — в `docs/OPERATIONS.md`, настройки — в
`docs/DEVELOPMENT.md`, слои — в `docs/ARCHITECTURE.md`, тулзы — в `docs/TOOLS.md`.

## Ключевые обновления v2 (Mission Control)

- **Единый SSE-поток (`WorkspaceStreamProvider`)**: 1 соединение `/api/events/stream` на вкладку
  с курсором `after_cursor=latest`, опциональным `BroadcastChannel`, WHATWG `\r?\n\r?\n` парсером,
  композитной BigInt-дедупликацией `(txid, seq)`, обработкой явного `event: gap`, остановкой на
  `401/403/404` и инвалидацией кэша `@tanstack/react-query` (30с polling уведомлений и очередей удалён).
- **Code splitting (`< 150 kB` gzip)**: все поверхности реестра и тяжёлые страницы загружаются
  через `React.lazy` + `<Suspense>`. Устаревший маршрут `/tools` перенаправляет на
  `/settings?section=tools`.
- **Ассистент (`AssistantPage`)**: компактная шапка с режимами `Coordinator` / `Pair`, защита от
  StrictMode double-create и гонок через `AbortController`, закреплённый баннер проектных ожиданий,
  безопасный AST Markdown (`react-markdown` + `remark-gfm`) с копированием кода и привязка
  `SurfaceLinkCard` к `turn_id`.
- **Доска и Задача**: живая доска с формой создания задачи и выбором плейбука; action-first
  `TaskSurface` с `ConfirmDialog` на отмену, бейджами PR/CI, живым потоком `thinking`/`shell_exec`
  и отправкой `steering`-заметок.
- **Граф воркфлоу (`WorkflowGraphSurface`)**: холст `@xyflow/react` + `@dagrejs/dagre` с
  направленными стрелками, rework-петлями, инспектором попыток и перечитыванием при
  `workflow.run_started`, `workflow.run_restarted` и `workflow.plan_version_activated`.
- **Артефакты (`ArtifactSurface`)**: многофайловый diff-парсер с токенами `--color-diff-add` /
  `--color-diff-remove`, `safeExternalUrl()` (`http:`/`https:` only), AST Markdown и встроенный
  редактор `spec`-артефактов (`PATCH /api/artifacts/{id}`).
- **Очереди, Настройки и COO**: сохранение смонтированности `QueuesSurface` при смене вкладок,
  новые разделы настроек `profiles`, `playbooks`, `environments`, сброс состояния
  `ModelProvidersPage` при смене workspace, детерминированный монитор здоровья доски
  (`GET /projects/{id}/coo/health`), форматирование USD и пагинация находок/улучшений.

## Surface registry

Реестр поверхностей — единственный список поверхностей для backend и frontend.
Backend-реестр живёт в `backend/crates/berry-office/src/surfaces.rs`, клиентский повторяет его
в `frontend/src/surfaces/registry.ts`: ключи, маршруты и права нельзя разводить.

Маршрут `GET /projects/{project_id}/surfaces` отдаёт реестр проекта: ключ, область,
маршрут, право на чтение и параметры каждой поверхности. Право на реестр —
`surface.read` с областью токена `surfaces:read`; право на поток поверхностей
остаётся прежним — `events.read` с областью `events:read` (D14). Чужой проект
недоступен и не раскрывается: 404.

| Ключ | Название | Область | Маршрут | Право на чтение | Параметры |
|---|---|---|---|---|---|
| `board` | Доска задач | проект | `/workspaces/{workspaceId}/projects/{projectId}/board` | `task.read` | — |
| `task` | Задача | проект | `/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}` | `task.read` | `task_id` |
| `workflow` | Граф воркфлоу | проект | `/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}/workflow` | `workflow.read` | `task_id` |
| `artifact` | Артефакт | проект | `/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}/artifacts/{artifactId}` | `artifact.read` | `task_id`, `artifact_id` |
| `questions` | Очередь вопросов | workspace | `/workspaces/{workspaceId}/projects/{projectId}/queues/questions` | `question.read` | — |
| `approvals` | Очередь подтверждений | workspace | `/workspaces/{workspaceId}/projects/{projectId}/queues/approvals` | `approval.read` | — |
| `settings` | Настройки проекта | проект | `/workspaces/{workspaceId}/projects/{projectId}/settings` | `tool.read` | — |

Область поверхности — это область данных, а не адреса. Очереди показывают ожидания
всего workspace, но открываются в правой панели оболочки проекта: левая панель
ассистента не меняется (D11).

Роутер поверхностей (`frontend/src/surfaces/router.tsx`) выбирает поверхность по
реестру: путь внутри оболочки сравнивается с шаблонами реестра, корневой путь и
`/assistant` открывают доску, неизвестная поверхность открывает доску с сообщением.
Поверхность, у которой в реестре нет экрана, показывает честное состояние
«пока недоступна» — это касается графа воркфлоу (см. раздел «Workflow graph»).

Тулз `open_surface` проверяет вид и параметры по тому же реестру: неизвестная
поверхность и задача чужого проекта дают модели ошибку `invalid_surface`, а
событие потока не публикуется. Успешный вызов публикует событие `surface_open` с
deep-link поверхности текущего проекта, и правая панель переходит по нему без
перезагрузки страницы.

## Surface stream

Поток поверхностей — это существующий SSE-маршрут журнала
`GET /api/events/stream`, а не новый канал. Расширение Phase 6: сужение до проекта
и персональная раздача уведомлений (D2, D4).

| Параметр | Значение |
|---|---|
| `workspace_id` | события workspace участника; без него — все workspace участника плюс глобальные по правилам |
| `project_id` | сужение до проекта: событие принадлежит проекту, если в payload есть `project_id`, `task_id` задачи проекта или `entity_type` = `project` |
| `type` | фильтр по типам событий |
| `after_seq` | курсор: с какого номера события читать |

Курсор возобновления передаётся и параметром `after_seq`, и заголовком
`Last-Event-ID`. Значения трактуются так:

- `after_seq=0` — читать с начала журнала;
- курсор за пределами журнала — читать с начала, без ошибки;
- курсор внутри журнала — читать с события после него, без потерь и дублей.

При отсутствии событий поток отдаёт heartbeat-комментарий `: keep-alive`, соединение
при этом не закрывается.

`notification.created` доставляется только своему получателю: чужое уведомление в
поток не попадает. Остальные события фильтра получателя не имеют.

Права на поток — прежние `events.read` и `events:read`: недостаточная роль или
область токена дают 403 с событием отказа в доступе, чужой workspace — 404.

Клиент потока — `frontend/src/surfaces/stream-client.ts`. Он намеренно отдельный от
клиента потока сессии агента (`frontend/src/assistant/stream-client.ts`): кадр здесь —
доменное событие журнала (`seq`, `type`, `payload`), а не кадр хода агента.
Клиент хранит последний полученный `seq`, переподключается с него и сообщает о
разрыве последовательности: пропущенные события означают, что состояние нужно
перечитать. `EventSource` не используется — он не отдаёт HTTP-статус и не позволяет
сузить поток параметром проекта.

Подписка компонента — `frontend/src/surfaces/use-surface-stream.ts`: поток живёт, пока
жив компонент, при смене проекта или workspace переподключается, при размонтировании
закрывается.

Доставка потока измеряется метрикой `surface_stream_events_total{type}` и спаном
`surface.stream`; подробности — в `docs/OPERATIONS.md`.

## Human queues

Очередь человека — одна загрузка двух очередей workspace: ожидающих вопросов и
ожидающих подтверждений. Отдельной сущности нет: сервис
`backend/crates/berry-office/src/queues.rs` читает таблицы `questions` и `approvals` и ничего
не пишет.

Маршрут `GET /workspaces/{workspace_id}/queues` отдаёт `questions[]`, `approvals[]`
и `counts`. Права — `question.read` и `approval.read`; чужой workspace даёт 404,
недостаточная роль или область токена — 403 с событием отказа.

| Параметр | Значение |
|---|---|
| `project_id` | сужает обе очереди до проекта; проект чужого workspace или закрытый для участника — 404 |
| `kind` | вид подтверждения: `tool_call`, `task_acceptance`; недопустимый вид — 400 |
| `limit` | размер обеих очередей; ограничен настройкой `BERRY_SURFACE_QUEUE_LIMIT` |

Порядок — от более ранних к более поздним: первым в очереди тот, кто ждёт дольше.
Счётчики считаются по тем же спискам, что отдаются в ответе: `counts.questions` и
`counts.approvals` совпадают с числом элементов списков, а сумма
`counts.approvals_by_kind` — с числом подтверждений. Счётчик в ответе не требует
отдельного запроса.

Ответ человека на вопрос (`POST /questions/{question_id}/answer`) и решение по
подтверждению (`POST /approvals/{approval_id}/decide`) возвращают не только запись,
но и обновлённые статусы шага, задачи и прогона: поля `step`, `task` и `run` с
идентификатором и статусом. Панель показывает состояние сразу, не дожидаясь следующего
события потока. Сигнал движку `workflow.advance` ставит Phase 5 — Phase 6 движок не
трогает.

Клиент очередей — `frontend/src/surfaces/human-queues/`: списки, счётчики, действие
человека в очереди и переход к задаче. После ответа или решения запись убирается из
очереди локально и счётчик уменьшается — очередь меняется без перезагрузки страницы.

Состав и счётчики меняются и по событиям потока поверхностей: `question.*`,
`approval.*` и `notification.created` в `frontend/src/surfaces/human-queues/queue-events.ts`.
Закрытая запись убирается из списка сразу, новая — после адресного чтения, потому что
в потоке нет текстов записей, только идентификаторы и статусы.

## Workflow graph

Граф воркфлоу — проекция плана и прогона: новой сущности он не заводит. Статусы нод
(`pending`, `running`, `waiting_human`, `succeeded`, `failed` с кодом,
`cancelled`), раскладка и рёбра считаются на клиенте по данным плана и прогона (D5, D6).

Честное состояние на текущий момент:

- реестр поверхностей описывает поверхность `workflow` — ключ, маршрут, право
  `workflow.read` и параметр `task_id`; тулз `open_surface` её проверяет;
- экран графа в интерфейсе **не реализован**: в клиентском реестре у этой поверхности
  `component: null`, поэтому роутер показывает честное состояние «поверхность пока
  недоступна» вместо падения;
- маршруты `GET /tasks/{task_id}/workflow` и `GET /tasks/{task_id}/workflow/run`
  появятся вместе с движком workflow Phase 5, который в эту ветку ещё не слит; право
  `workflow.read` и модель прогона тоже появятся с ним;
- пока движка нет, у задачи нет прогона: ответ на вопрос и решение по подтверждению
  возвращают пустой статус прогона.

Подробности о проекции графа — в `docs/WORKFLOW.md`.

## Design system & App shell

Дизайн-язык berry — **Dither / Bitmap** (change `premium-dither-frontend`, подробное
руководство — в `docs/DESIGN.md`). Замещает прежнюю 1-bit палитру с синим акцентом и
инверсией.

| Токен | Светлая тема (бумага/чернила) | Тёмная тема (уголь/мел) |
|---|---|---|
| `--color-bg` | `#f4f2ec` | `#0c0c0b` |
| `--color-surface` | `#fbfaf7` | `#141413` |
| `--color-surface-raised` | `#ffffff` | `#1b1b19` |
| `--color-text` | `#111110` | `#eceae3` |
| `--color-accent` (заливка) | `#ff4f00` (текст чернилами) | `#ff5a1f` (текст углём) |
| `--color-accent-text` | `#b83500` | `#ff7a45` |
| `--color-danger` / `--color-success` | `#b3261e` / `#1f6e37` | `#ff6b5e` / `#5bd27f` |

Правила языка:

- **Трёхслойные токены** (`frontend/src/design/tokens.css`): примитивы → семантика →
  компоненты. Прямые цвета и размеры вне `tokens.css` запрещены.
- **Один сигнальный акцент**: оранжевый только у главного действия, маркера активной
  навигации и всего, что ждёт человека (очереди, вопросы, подтверждения, приёмка).
  Семантические чернила `danger`/`ok` — только с глифом и подписью.
- **Дизеринг вместо полутонов и размытия** (`dither.css`, `patterns.css`): тайлы
  Bayer 4×4 (`--dither-6/12/25/50/75`), смещённая дизерная тень `.bd-dither-shadow`,
  марширующие дизер-скелетоны `.bd-skeleton`. Размытые тени и `backdrop-filter` запрещены.
- **Битмап-глифы статусов 8×8** (`glyphs.ts`, `status.ts`, `Glyph`, `StatusGlyph`):
  каждый статус отличается формой глифа и текстом, активные шагово анимируются и замирают
  при `prefers-reduced-motion`.
- **Локальные шрифты с кириллицей (OFL)** (`fonts.css`): `Geist` (UI, база 13px),
  `Geist Mono` (код, ID, табличные числа) и собственный `Berry Pixel` (`scripts/build-pixel-font.mjs`)
  для бренда, меток разделов и крупных цифр — без внешних CDN.
- **Темы**: светлая, тёмная (уголь, не `#000000`) и системная; явный переключатель в
  боковой панели и палитре команд (`localStorage['berry.theme']`), ранний скрипт в `index.html`.
- **Каркас и навигация**: постоянная боковая панель (`AppLayout`, сворачивается `⌘B`),
  внутри проекта — навигация в один клик ко всем поверхностям (доска, очереди со счётчиком,
  COO, улучшения, настройки, тулзы), изменяемый и сворачиваемый `SplitPane` (`⌘\`),
  палитра команд `⌘K`, справка по хоткеям `?`, тосты (≤3, 4 с), `PanelErrorBoundary` на
  каждой панели.

Автоматическая проверка — `frontend/e2e/design-system-check.mjs` (`pnpm check:design`) и
браузерные спеки `design-system.spec.ts`, `app-shell.spec.ts`: прямые цвета/размеры,
градиенты, размытие, отсутствие растровых изображений, контраст текста ≥ 4.5:1 и границ
контролов ≥ 3.0:1 в обеих темах, оверлеи, хоткеи и граница ошибок.

## Scenario: от задачи CEO до принятой задачи

Сквозной сценарий фазы (раздел 9 `tasks.md` change `office-surfaces`): задача от
CEO до приёмки, граф с живым обновлением статуса ноды, ответ на вопрос из очереди и
решение по подтверждению из очереди — оба без перезагрузки страницы.

Сценарий — цель Phase 6, а не достигнутое состояние: шаг с графом ждёт движок
workflow из Phase 5, остальные шаги воспроизводятся на текущей ветке.

Подготовка:

```bash
make up                       # Postgres, миграции, API, воркер и фиктивный провайдер
cd frontend && pnpm dev       # интерфейс на http://localhost:5173
```

Нужны настройки `BERRY_MASTER_KEY` и `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS=true`;
полный список — в `docs/DEVELOPMENT.md`.

Шаг 1. Откройте проект: слева панель ассистента, справа доска. Спросите ассистента:
«заведи задачу на подготовку релиза». Ассистент в роли `ceo` вызывает
`task_create`, и задача появляется на доске в колонке «новая».

Шаг 2. Передача ролям. Ассистент передаёт задачу тулзом `handoff`: создаётся шаг с
ролью `team_lead`, задача переходит в `in_progress`. Дальше по цепочке ролей
задача доходит до роли, которая готовит изменения.

Шаг 3. Граф. Роль вызывает `open_surface` с поверхностью `workflow` и
идентификатором задачи: в потоке сессии появляется событие `surface_open` с адресом
графа, и правая панель открывает поверхность без перезагрузки страницы. Шаг ждёт
Phase 5: пока графа нет, роутер показывает состояние «поверхность пока недоступна»,
а статусы нод не приходят — события `workflow.attempt_started`,
`workflow.attempt_finished`, `workflow.run_finished` и `workflow.budget_changed`
появятся вместе с движком.

Шаг 4. Вопрос человеку. Роль вызывает `ask_human`: шаг переходит в
`waiting_human`, задача — в `blocked_on_human`. Вопрос попадает в очередь
workspace:

```bash
curl -s -b cookies.txt "localhost:8000/api/workspaces/$WS/queues?project_id=$PROJECT"
```

Шаг 5. Ответ из очереди. Откройте очередь вопросов в правой панели
(`queues/questions`) и ответьте в карточке вопроса. Ответ уходит в API:

```bash
curl -s -b cookies.txt -X POST localhost:8000/api/questions/$QUESTION/answer \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"answer": "Срок сдачи — пятница."}'
```

Ответ возвращает обновлённые статусы шага, задачи и прогона, карточка вопроса
исчезает из очереди, счётчик уменьшается — без перезагрузки страницы. Повторный
ответ на тот же вопрос даёт 409.

Шаг 6. Приёмка. Роль с правом на приёмку вызывает `request_acceptance`: задача
переходит в `awaiting_acceptance`, подтверждение попадает в очередь
подтверждений (`queues/approvals`). Решите из очереди:

```bash
curl -s -b cookies.txt "localhost:8000/api/workspaces/$WS/queues?kind=task_acceptance"
curl -s -b cookies.txt -X POST localhost:8000/api/approvals/$APPROVAL/decide \
  -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"decision": "approve", "comment": "Принято"}'
```

Решение возвращает обновлённые статусы задачи и прогона и убирает подтверждение из
очереди — без перезагрузки страницы. Повторное решение даёт 409.

Шаг 7. Проверка состояния:

```bash
curl -s -b cookies.txt localhost:8000/api/tasks/$TASK
curl -s -b cookies.txt localhost:8000/api/projects/$PROJECT/surfaces
```

Ожидаемый результат: задача в статусе `done`, шаги — `succeeded`; в карточке
задачи видны шаги с handoff, вопрос с ответом и подтверждённая приёмка; на доске
задача стоит в колонке «готова». В журнале событий — `task.created`,
`handoff.created`, `task.step_started`, `question.asked`, `question.answered`,
`approval.requested`, `approval.approved`, `task.status_changed`; тексты задачи,
вопроса, ответа и payload handoff в журнал не попадают.

Проверки логики сценария — `frontend/e2e/surface-logic-check.mjs`, npm-скрипт
`check:surface`: возобновление потока с последнего курсора без потери событий и
разбор unified diff (`+` — добавленные, `-` — удалённые, остальные — контекст,
содержимое не выполняется как разметка).

## Open items

Честно о том, что в Phase 6 ещё не сделано:

- **Счётчик уведомлений в шапке обновляется опросом API раз в 30 секунд**
  (`frontend/src/app/layout/NotificationsMenu.tsx`). Дельта `notifications` требует
  обновления по потоку поверхностей без опроса по таймеру — это требование пока не
  выполнено, поэтому расхождение с требованием остаётся открытым.
- **Граф воркфлоу не реализован** — см. раздел «Workflow graph»: работа ждёт Phase 5.
- **Событие `surface_open` и deep-link** работают, но полный e2e-сценарий фазы
  (`frontend/e2e/`) для графа ещё не написан.
