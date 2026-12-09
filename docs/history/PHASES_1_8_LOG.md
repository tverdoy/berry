# Историческая хроника разработки фаз 1–8 (холодный архив)

> Этот документ хранит полную неизменённую хронику прототипирования фаз 1–8, вынесенную из `memory-bank/activeContext.md` и `memory-bank/progress.md` при переходе на 4-уровневую архитектуру контекста (`ai-engineering-harness`). Не загружайте этот файл целиком в стартовый контекст агента: актуальное состояние живёт в `memory-bank/activeContext.md`, действующие уроки — в `memory-bank/lessons.md`, а архитектурные решения — в `docs/adr/`.

---

## Часть 1. Снимок `activeContext.md` (фазы 1–8)

# Active Context

## Где мы сейчас

Phase 1 (foundation) закрыта: PR #1 и PR #2 смержены в `trunk` (merge `5e9df36`), CI зелёный.
Change `office-foundation` архивирован: `openspec/changes/archive/2026-12-05-office-foundation/`, его
дельта-спеки сведены в главные спеки `openspec/specs/{event-log,identity-access,observability}/spec.md`
(9, 10 и 7 требований); архив и главные спеки смержены в `trunk` (PR #3, merge `ce9341b`),
`openspec validate --specs --strict` проходит.

Phase 2 (agent runtime) закрыта: PR #4 и PR #6 смержены в `trunk` (merges `0a0cf3a` и `6a782a5`),
CI зелёный. Change `office-agent-runtime` архивирован:
`openspec/changes/archive/2026-12-05-office-agent-runtime/`; дельта-спеки сведены в главные спеки
`openspec/specs/{agent-runtime,agent-chat,model-providers}/spec.md`, `identity-access` дополнен
требованиями Phase 2, `openspec validate --specs --strict` проходит (6 спек).

Phase 3 (tools & sandbox) реализована: change `office-tools-sandbox` создан
(18 решений, дельта-спеки по десяти capability, 76 задач), слои тулзов, песочницы, git-доставки,
MCP и саб-агентов написаны; сборка исполнителя хода (`app/tools/wiring.py`) подключена к ходу
в воркере и покрыта сквозным интеграционным тестом. Сквозные проверки (8.2), ревью
безопасности (8.3), документация (8.4) и e2e-сценарий Phase 3 (8.5) закрыты: полный набор
e2e проходит на чистой установке. Change `office-tools-sandbox` архивирован: `openspec/changes/archive/2026-12-06-office-tools-sandbox/`; его дельта-спеки сведены в главные спеки — созданы `openspec/specs/{tool-registry,tool-approvals,sandbox,git-delivery,mcp,subagents}/spec.md`, дополнены `agent-runtime`, `agent-chat`, `model-providers` и `identity-access`; `openspec validate --specs --strict` проходит (12 спек). Ветка архива `chore/archive-office-tools-sandbox` ждёт мерджа в `trunk`.
Документация Phase 3: `docs/TOOLS.md`, разделы в `docs/AGENT_RUNTIME.md` и
`docs/ARCHITECTURE.md`.

Phase 4 (office core) реализована: change `office-core` закрыт по задачам 1.1–11.3, ветка
`feat/office-core`. Слой офиса `app/office/*` (задачи, шаги, handoff, вопросы, подтверждения,
артефакты, уведомления, роли, промпты, исполнитель шага, восстановление и отмена), тулзы
офиса, маршруты задач, вопросов, подтверждений, артефактов, ролей и уведомлений, ход шага в
воркере, split-screen оболочка и поверхности доски и задачи. Офисные e2e-сценарии проходят
на чистой установке, включая сквозной сценарий Phase 4. Документация: `docs/OFFICE.md` со
сценарием от чистой установки, `docs/EVENT_LOG.md`, `docs/OPERATIONS.md`, `docs/TOOLS.md`,
`docs/AGENT_RUNTIME.md`, `docs/SECURITY.md` (пункты 61–85).

Phase 6 (office surfaces) реализована: change `office-surfaces`, ветка
`feat/office-surfaces`. Слой представления: реестр поверхностей
(`backend/app/office/surfaces.py`), сужение потока журнала до проекта и персональная раздача
`notification.created`, очередь человека (`GET /workspaces/{workspace_id}/queues`),
поверхности очередей, артефактов и настроек проекта, тулз `open_surface` с deep-link,
дизайн-система 1-bit. Поверхность графа воркфлоу реализована и слита в интеграционную ветку:
у поверхности `workflow` компонент `WorkflowGraphSurface` с живым обновлением статусов нод
по событиям `workflow.*`.
Документация: `docs/SURFACES.md`, разделы о поверхностях, потоке, очередях и графе в
`docs/OFFICE.md`, `docs/TOOLS.md`, `docs/ARCHITECTURE.md` и `docs/WORKFLOW.md`.

Phase 7 (COO) реализована: change `office-coo` (дельта-спеки по capability
`coo-metrics`, `coo-insights`, `improvements` и `identity-access`), ветка
`feat/office-coo`. Backend слоя закрыт: контракты и схема (миграции `0015_coo` и
`0016_event_retention_metrics`), проекция метрик из журнала, чтение агрегатов, детекция
застреваний и аномалий, находки, предложения улучшения с доказательствами и тулзом
`imp_create`, триаж и превращение в задачу, периодическая задача `coo.analyze`, права
`coo.read`/`coo.run`/`imp.read`/`imp.triage`, маршруты метрик, находок, анализа и IMP,
поверхности `coo`/`improvements`. Разделы 8.2 (ревью безопасности) и 8.3 (документация и
рабочая память) закрыты.
Phase 8 (office hardening) реализована: change `office-hardening`, ветка
`feat/office-hardening`. Закрыты разделы 1–3 (режимы песочницы, выделенный пул ожидания),
5–9 (наблюдаемость с алертами, бэкап с проверенным восстановлением, апгрейд с предыдущего
релиза, установка на чистый сервер, нагрузочный тест) и задачи 11.1–11.4. Не закрыты ревью
безопасности (задача 4.5), полный сценарий в CI (задачи 10.1–10.3) и финальная сверка
критериев фазы (задача 11.5); незакрытые задачи в
`openspec/changes/office-hardening/tasks.md` оставлены без отметки. Полный сценарий офиса и
CI-задание `e2e-scenario` реализованы в интеграционной ветке `feat/office-integration`:
спека `frontend/e2e/office-scenario.spec.ts`, раннер `backend/scripts/e2e_scenario.py` и
задание `e2e-scenario` в `.github/workflows/ci.yml` (merge `2d65d0f`). Остаются прогон в CI
и отметка задач.

## Текущий фокус

Интеграционная ветка `feat/office-integration` сводит фазы 5–8: движок workflow Phase 5,
слой представления Phase 6, слой COO Phase 7 и hardening Phase 8 слиты в одно дерево.
Открытые задачи у каждой фазы перечислены ниже; незакрытые задачи в
`openspec/changes/*/tasks.md` оставлены без отметки.

Phase 8 — office hardening: разделы 1–3 (режимы песочницы, пул ожидания), 5–9 (наблюдаемость
и алерты, бэкап и восстановление, апгрейд, установка, нагрузочный тест) и задачи 11.1–11.4
(релизный чеклист, документация и синхронизация рабочей памяти) закрыты. В работе — задача 4.5
(ревью безопасности с подтверждением человека) и задача 11.5 (финальная сверка критериев фазы).
Задачи 10.1–10.3 (полный сценарий в CI) заблокированы в ветке фазы: `feat/office-workflow-engine`
не является предком `feat/office-hardening`, поэтому движка workflow Phase 5 в ней нет. В
интеграционной ветке движок слит (merge `17bac0e` и финальное слияние ветки Phase 5), и туда же
слиты две свежие ветки: `feat/office-integration-coo` (merge `bddd466`) и
`feat/office-integration-scenario` (merge `2d65d0f`) — сценарий COO, e2e-спеки поверхностей
COO, полный сценарий офиса, раннер и CI-задание. Полный сценарий в CI не прогонялся, поэтому
эти задачи остаются незакрытыми.

Phase 7 — COO: backend слоя закрыт (задачи 1.1–1.8 и 2.1–5.4), разделы 8.2 (ревью
безопасности) и 8.3 (документация и рабочая память) закрыты. Открытые задачи: 1.9 (списки
таблиц в фикстурах), 6.1–6.6 (поверхности COO и IMP и переход из уведомления), 7.1–7.3
(сценарии фиктивного провайдера, eval-кейс анализа, e2e-сценарий Phase 7) и 8.1 (полный
прогон проверок).

Phase 6 — office surfaces: слой представления слит в интеграционную ветку, код покрыт
unit и integration проверками, документация и рабочая память синхронизированы. Закрыты
разделы 5.1–5.4 (граф — экран и живое обновление по событиям прогона) и 9.3 (сквозной
e2e-сценарий фазы): экран графа и спека `frontend/e2e/office-phase6.spec.ts` слиты в
интеграционную ветку. Открытые задачи: 1.7, 3.4, 4.5, 4.6, 6.4, 7.1–7.4, 8.5, 8.6
(код написан, проверка требует dev-стека и браузерных e2e), 9.4 (deep-link), 10.1
(полный прогон `make lint`/`make test`/`make eval`) и 10.4 (сведение дельта-спек с главными).
Сценарий из `docs/SURFACES.md` на чистой установке не проверялся: dev-стек и браузерные e2e
в этой сессии не поднимались.

Phase 5 — workflow engine: change `office-workflow-engine` закрыт полностью, ветка
`feat/office-workflow-engine` запушена и слита в интеграционную ветку (merge `17bac0e` и
финальное слияние ветки фазы). Работа велась в worktree `.worktrees/office-workflow-engine`;
у каждого параллельного исполнителя была своя тестовая БД. Закрыты и запушены: поля событий
и миграция `0014_approvals_plan_run` (`ec95b6b`), ход шага без задачи очереди (5.1,
`d72c18e`), пропуск шагов активного прогона в `office.recover` (5.7, `aa488fa`), планы,
подтверждение версии и маршруты плана (2.4–2.7, 6.3, `0d0ee51`), прогоны, попытки и бюджеты
(3.1–3.4, 3.6, 4.1, 4.3–4.6, 7.1–7.5, `dc548b9`), фронтенд планов и прогона (8.1–8.5,
`5f952b7`), маршруты прогона и разделы `docs/WORKFLOW.md` (3.7, `15a79c2`), движок в
воркере (`workflow.node`, `workflow.advance`, `workflow.cancel_run`, `workflow.recover`),
handoff по плану, бюджеты, лимиты и circuit breaker, фиктивный провайдер, eval и e2e-сценарий
на реальном стеке (`frontend/e2e/office-workflow-run.spec.ts`). Ревью безопасности устранило
все находки; чеклист `docs/SECURITY.md` пополнен пунктами 117–124. Сквозные проверки
прогнаны: линт, типы, миграции, OpenSpec и фронтенд чистые; полный прогон тестов — 1531
passed, 40 failed, 5 skipped, eval — 19 из 20; все падения — POSIX-only проверки Phase 3 и
локальный `.env` worktree, падений Phase 5 нет. Мердж в `trunk` и архивация change ждут
ревью человека и зелёного CI.

Раздел 9 закрыт: сквозной сценарий покрыт e2e по шагам (включая fallback-цепочку), сценарий
из `docs/AGENT_RUNTIME.md` воспроизведён на чистой установке, чеклист безопасности пополнен
пунктами 26–37, документация и рабочая память синхронизированы. Раздел 10 закрыт: рантайм
показывает модель, которая ответила, а не только настроенную (решение D15).

Phase 3 — tools & sandbox: все задачи change закрыты. Набор e2e проходит на чистой установке
(29 сценариев), сценарий из `docs/TOOLS.md` воспроизведён, чеклист безопасности пополнен
пунктами 38–60. PR #8 смержен в `trunk`, change архивирован.

Phase 4 — office core: все задачи change закрыты, офисные сценарии e2e проходят на чистой
установке, сценарий из `docs/OFFICE.md` воспроизведён, чеклист безопасности пополнен
пунктами 61–85, рабочая память синхронизирована. Change заархивирован как
`2026-12-07-office-core`, спеки синхронизированы (21 спека). Дальше — Phase 5
(workflow engine).

## Что уже сделано в Phase 1

- План по восьми фазам и архитектура из 17 решений: `docs/ROADMAP.md`, `docs/ARCHITECTURE.md`, `design.md`.
- Три capability ядра в главных спеках `openspec/specs/`: `identity-access`, `event-log`, `observability`; 41 задача Phase 1 выполнена.
- Backend: `app/core`, `app/api`, `app/events`, `app/identity`, `app/observability`, `app/worker`, четыре миграции Alembic.
- Frontend: вход, приглашения, workspaces, projects, участники, сессии, токены; дизайн-токены и каркас приложения.
- HTTP-чтение журнала: `GET /api/events/entities/{entity_type}/{entity_id}` (история сущности) и
  `GET /api/workspaces/{id}/activity` (проекция с пометкой `consistency: eventual` при отставании).
- Документация: `docs/DEVELOPMENT.md`, `docs/OPERATIONS.md`, `docs/EVENT_LOG.md`, `docs/ACCESS.md`, `docs/SECURITY.md`.
- CI: `.github/workflows/ci.yml` (линт, типы, миграции + `alembic check`, тесты на Postgres-сервисе, e2e).

## Что уже сделано в Phase 2

- Секреты и конфигурация: envelope-шифрование ключей провайдеров (`app/core/crypto.py`),
  `BERRY_MASTER_KEY`, настройки `BERRY_AGENT_*`.
- Реестр провайдеров и моделей: миграция `0005_model_providers`, сервисы, проверка base URL
  (SSRF), назначения цепочек, маршруты API, права `provider.*`.
- Рантайм: миграция `0006_agent_runtime`, сессии, сообщения, ходы, события потока, расход.
- Адаптеры `openai_compatible` и `anthropic`, нормализация ошибок, собственный разбор SSE.
- Agent loop: контекст и компактизация, fallback-цепочка, исполнение хода, отмена, таймауты,
  учёт токенов и стоимости, наблюдаемость вызовов моделей.
- Поток SSE сессии с курсором, хранение и очистка событий потока, очередь `agent` и пул ходов
  воркера.
- Фиктивный провайдер (`backend/scripts/fake_provider.py`) и eval-набор (`backend/evals/`,
  `make eval`, шаг CI).
- Основа UI: типы API, клиентские права, маршруты чата и поверхности провайдеров, форматирование
  токенов и стоимости; инфраструктура e2e (сервис `fake-provider` в compose, хелперы посева).
- UI Phase 2: `frontend/src/assistant/` (список сессий, переписка с догрузкой истории, клиент
  потока на `fetch` с курсором и backoff, модель, токены, стоимость, отмена, режим чтения) и
  `frontend/src/surfaces/model-providers/` (провайдеры, модели, цепочка, проверка подключения).
- Раздел 9: сквозной сценарий по шагам в e2e, сценарий fallback-цепочки, ревью безопасности,
  проверка сценария из `docs/AGENT_RUNTIME.md` на чистой установке.
- Раздел 10: модель, которая ответила, читается из ответа провайдера и хранится рядом с
  настроенной (ход, расход, API); чат показывает обслужившую модель и настроенную рядом.
- Документация: `docs/AGENT_RUNTIME.md`, чеклист `docs/SECURITY.md` (пункты 26–37),
  `docs/DEVELOPMENT.md` (фиктивный провайдер, eval-набор, требования e2e).

## Что уже сделано в Phase 3

- Change `office-tools-sandbox`: proposal, дизайн с 18 решениями (D1–D18), дельта-спеки по
  десяти capability, 76 задач; `openspec validate office-tools-sandbox --strict` проходит.
- Слой тулзов: `app/tools/contracts.py`, `catalog.py` (12 встроенных тулзов), `policy.py`,
  `registry.py`, `executor.py`, `approvals.py`, `wiring.py` (сборка исполнителя хода);
  режимы `disabled`/`allowed`/`approval_required`, обязательное подтверждение у
  `shell_exec`, `git_push`, `git_open_pr` и всех тулзов MCP.
- Песочница: `app/tools/sandbox/` (драйвер через CLI `docker`, менеджер, конфайнмент путей,
  зеркало и worktree, уборка); периодическая задача `sandbox.cleanup`.
- Git-доставка: `app/tools/git/` (сервис тулзов, провайдер GitHub, настройки репозитория,
  учёт PR) и маршруты `app/api/routes/repositories.py`.
- MCP: `app/tools/mcp/` (JSON-RPC 2.0, HTTP и stdio в песочнице, секреты через файл
  `/run/berry`) и маршруты `app/api/routes/mcp_servers.py`; проверка подключения stdio вне
  хода отвечает `mcp_stdio_requires_turn`.
- Саб-агенты: `app/agent/subagents/` — дочерняя сессия, урезанный реестр (глубина 1),
  песочница родительского хода, расход в сессии родителя.
- Многошаговый ход: `app/agent/runtime.py`, `app/agent/context.py`, `app/agent/messages.py`;
  лимит итераций `BERRY_AGENT_MAX_TOOL_ITERATIONS`, слияние сообщений и вызовов по `seq`,
  сообщение роли `tool`.
- Маршруты слоя: `app/api/routes/{tools,approvals}.py`; в сессиях агентов — `GET …/tool-calls`
  и `GET …/sandbox`.
- Права и области: `docs/ACCESS.md`; события: `app/tools/events.py` и `docs/EVENT_LOG.md`;
  настройки: `docs/DEVELOPMENT.md` и `deploy/.env.example`; метрики: `docs/OPERATIONS.md`.
- Frontend: `frontend/src/assistant/` (блоки вызовов тулзов, карточка approval, блок
  саб-агента) и `frontend/src/surfaces/project-tools/` с маршрутом
  `/workspaces/:workspaceId/projects/:projectId/tools`.
- Документация: `docs/TOOLS.md`; разделы о многошаговом ходе, вызовах тулзов в контексте и
  саб-агентах в `docs/AGENT_RUNTIME.md`; разделы о слоях тулзов, границе песочницы и потоке
  данных хода в `docs/ARCHITECTURE.md`.

## Что уже сделано в Phase 4

- Change `office-core`: proposal, дизайн с 15 решениями (D1–D15), дельта-спеки по 15
  capability, 60 задач; `openspec validate office-core --strict` проходит.
- Слой офиса: `app/office/{contracts,models,events,roles,prompts,tasks,steps,handoff,
  questions,approvals,artifacts,notifications,runner,recover,cancel}.py` и тулзы
  `app/office/tools/*`; миграции `0010_office_core` и `0011_approvals` (единая сущность
  подтверждений).
- Роли и промпт: каталог шести встроенных ролей с контрактами handoff, сборка системного
  промпта роли без секретов, назначение модели на роль проекта (D2, D4, D8).
- Исполнитель шага: сессия вида `role`, ход шага в воркере, ожидание человека (вопрос и
  приёмка), восстановление `office.recover`, отмена задачи и шага вместе с ходом (D3, D5, D15).
- Маршруты: задачи и шаги, вопросы, единая очередь подтверждений, артефакты, каталог ролей,
  уведомления; права и области — `docs/ACCESS.md`, события — `docs/EVENT_LOG.md`, метрики —
  `docs/OPERATIONS.md`, настройки — `docs/DEVELOPMENT.md` и `deploy/.env.example`.
- Frontend: split-screen оболочка проекта, поверхности доски и задачи, панель ассистента с
  карточками вопроса и приёмки и ссылками на поверхности, уведомления в шапке.
- Фиктивный провайдер: сценарии офисных тулзов по меткам сообщения и по имени модели
  (`fake-office-*`) для шага задачи, медленная модель `fake-slow` для проверки состояния
  активного шага.
- Eval-набор: три офисных сценария по пути воркера; e2e: карточки вопроса и приёмки в чате,
  живое обновление поверхности задачи, сквозной сценарий Phase 4.

## Что уже сделано в Phase 6

- Change `office-surfaces`: proposal, дизайн с 17 решениями (D1–D17), дельта-спеки по
  11 capability, 49 задач; `openspec validate office-surfaces --strict` проходит.
- Реестр поверхностей: `backend/app/office/surfaces.py` — семь поверхностей (`board`,
  `task`, `workflow`, `artifact`, `questions`, `approvals`, `settings`), клиентский
  повторяет его в `frontend/src/surfaces/registry.ts`; маршрут
  `GET /projects/{project_id}/surfaces` отдаёт реестр с правом `surface.read` и областью
  токена `surfaces:read`. В интеграционной ветке реестр расширен поверхностями Phase 7:
  `coo`, `improvements` и `improvement`.
- Поток поверхностей: существующий SSE-маршрут `GET /api/events/stream` сужен до проекта
  параметром `project_id`, `notification.created` раздаётся только получателю; курсор
  `after_seq` и заголовок `Last-Event-ID`, heartbeat `: keep-alive`.
- Очередь человека: `GET /workspaces/{workspace_id}/queues` отдаёт вопросы, подтверждения и
  счётчики (фильтры `project_id`, `kind`, `limit`, настройка `BERRY_SURFACE_QUEUE_LIMIT`);
  ответ на вопрос и решение по подтверждению возвращают статусы шага, задачи и прогона;
  клиент `frontend/src/surfaces/human-queues/` обновляет состав очередей по событиям потока.
- Тулз `open_surface`: проверка вида и параметров по реестру, ошибка `invalid_surface`,
  событие `surface_open` с deep-link в потоке сессии; сценарии фиктивного провайдера и
  eval-кейсы на открытие поверхностей.
- Поверхности: артефакт (spec, diff, pull request), настройки проекта (разделы ролей и
  моделей), доска и задача в оболочке проекта; роутер поверхностей работает по реестру.
  Параметры вложенных поверхностей берутся из реестра: `frontend/src/surfaces/surface-params.ts`
  отдаёт их и свойством компонента, и контекстом, поэтому сплат-маршрут не обедняет адрес.
- Дизайн-система 1-bit: токены `frontend/src/design/tokens.css`, растровые примитивы
  `patterns.css`, набор компонентов `components/`, автоматическая проверка
  `frontend/e2e/design-system-check.mjs`.
- Наблюдаемость: метрики `surface_stream_events_total{type}` и
  `surface_queue_items_total{kind,result}`, спан `surface.stream`.
- Документация: `docs/SURFACES.md` (реестр, поток, очереди, граф, дизайн-система,
  сценарий фазы), разделы о поверхностях в `docs/OFFICE.md`, `docs/TOOLS.md`,
  `docs/ARCHITECTURE.md` и `docs/WORKFLOW.md` (контракт проекции графа рядом с описанием
  движка Phase 5).

## Что уже сделано в Phase 7

- Change `office-coo`: proposal, дизайн с решениями D1–D17, дельта-спеки по capability
  `coo-metrics`, `coo-insights`, `improvements` и `identity-access`.
- Слой COO: `app/coo/{contracts,models,events,projection,metrics,detection,findings,`
  `improvements,triage,analysis}.py` и тулз `imp_create` в `app/coo/tools/`; миграции
  `0015_coo` и `0016_event_retention_metrics` (класс удержания `metrics`).
- Метрики считаются из журнала событий, а не из таблиц состояния: суточные корзины
  `coo_metric_buckets` по проекту, метрике и разрезу, агрегаты только по закрытым окнам,
  перцентили p50 и p90 по гистограмме, пометка `consistency: eventual` с `lag_events` и `base_seq`.
- Детекция: правила застреваний (задача, прогон, истёкший вопрос или подтверждение, истёкший
  lease попытки) и правила аномалий по базовому окну проекта.
- IMP: доказательства только из чисел и идентификаторов (текстовые поля отклоняются), тулз
  `imp_create` у роли `coo`, триаж человеком, превращение принятого предложения в задачу
  доски через `tasks.imp_id`.
- Права `coo.read`, `coo.run`, `imp.read`, `imp.triage` и области `coo:read`, `coo:write`,
  `imp:read`, `imp:write`; 13 настроек `BERRY_COO_*`; метрики `coo_*` и span `coo.analysis`.
- Поверхности `coo`, `improvements` и `improvement` в реестре `app/office/surfaces.py` и в
  тулзе `open_surface`; уведомление вида `imp_proposed` участникам с правом `imp.triage`.
- Ревью безопасности Phase 7 (раздел 8.2): чеклист `docs/SECURITY.md` пополнен пунктами
  108–116 (в интеграционной ветке номера сдвинуты: Phase 8 занимает 86–97, Phase 6 — 98–107);
  две утечки границ проекта исправлены (см. «Расхождения с артефактами»).
- Документация Phase 7: `docs/COO.md`, разделы в `docs/EVENT_LOG.md`, `docs/ACCESS.md`,
  `docs/OPERATIONS.md`, `docs/DEVELOPMENT.md`, `docs/ARCHITECTURE.md` и `docs/OFFICE.md`.

## Что уже сделано в Phase 8

- Change `office-hardening`: proposal, дизайн с 20 решениями (D1–D20), дельта-спеки по восьми
  capability в `openspec/changes/office-hardening/specs/` (sandbox, sandbox-isolation,
  worker-capacity, backup-restore, upgrade-path, observability, release-readiness, agent-runtime),
  54 задачи.
- Режимы песочницы: настройки `BERRY_SANDBOX_DOCKER_MODE`, `BERRY_SANDBOX_DOCKER_HOST`,
  `BERRY_SANDBOX_DOCKER_CERT_PATH`, `BERRY_SANDBOX_UID` и `BERRY_SANDBOX_GID` в
  `backend/app/core/config.py`; выбор демона в `backend/app/tools/sandbox/driver.py`, режимы
  `local_rootful`, `rootless`, `remote` и `proxy` в `backend/app/tools/sandbox/daemon.py`,
  проверка владельца рабочей копии в `backend/app/tools/sandbox/manager.py`, профили
  развёртывания `worker-rootless`, `worker-remote` и `worker-proxy` в `deploy/compose.yaml`.
- Проверка демона песочницы: при старте воркера и периодически задачей `sandbox.daemon_check` из
  `backend/app/worker/queue.py`; метрики `sandbox_daemon_reachable` и `sandbox_daemon_info`.
- Миграция `backend/migrations/versions/0017_hardening.py`: столбец `sandbox_runs.docker_mode`
  со значением `unknown` для существующих строк.
- Событие `sandbox.run_started` версии 2 с полем `docker_mode`: `SandboxRunStartedPayloadV2` в
  `backend/app/tools/events.py`; события версии 1 не переписываются.
- Пул ожидания: `backend/app/worker/pool.py` — активный пул ходов и отдельный пул ожидания с
  лимитом `BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS`; переход в ожидание из точек подтверждения
  (`backend/app/office/approvals.py`) и вопроса (`backend/app/office/questions.py`); насыщение
  пула считает `worker_waiting_pool_saturated_total`, время ожидания измеряется метрикой
  `worker_turn_wait_seconds` по видам `approval`, `question` и `acceptance`.
- Наблюдаемость: `backend/app/observability/metrics.py` (метрики воркера, песочницы, бэкапа и
  миграций), отдельный адрес метрик воркера `backend/app/worker/metrics_server.py`
  (`BERRY_WORKER_METRICS_PORT`, по умолчанию 9000), проверка миграций
  `backend/app/worker/migrations_check.py`, правила алертов в `deploy/prometheus/alerts.yml` и
  scraping в `deploy/prometheus/prometheus.yml`.
- Бэкап и восстановление: `backend/scripts/backup_restore.py` (права 0600, отказ от цели внутри
  репозитория, проверка отсутствия мастер-ключа в дампе, сверка счётчиков и контрольной
  суммы журнала), состояние между процессами в `backend/app/observability/backup_state.py`
  (`BERRY_BACKUP_STATE_PATH`).
- Апгрейд: `backend/scripts/upgrade_check.py` (статическая проверка разрушающих операций,
  сбор состояния предыдущего релиза), версионированная фикстура
  `backend/tests/fixtures/previous_release/`.
- Установка на чистый сервер: `backend/scripts/verify_install.py` (база, ревизия миграций, демон
  песочниц, мастер-ключ, вход первого пользователя), `docs/INSTALL.md`.
- Нагрузочный тест: `backend/scripts/load_test.py` с профилями `journal` и `office` и порогами
  (200 событий в секунду при p95 не более 50 мс, задержка очереди не более 2 с, доля ошибок не
  более 1 процента, разгон 2 минуты и прогон 10 минут).
- CI: задания `upgrade-path`, `load-test`, `backup-restore` и `install-clean-server` в
  `.github/workflows/ci.yml`.
- Документация: `docs/RELEASE.md` с критериями готовности к релизу, разделы в
  `docs/OPERATIONS.md`, `docs/INSTALL.md`, `docs/SECURITY.md` и `docs/TOOLS.md`.

## Расхождения с артефактами

- Истёкший курсор потока: 409 `stream_cursor_expired` только при `cursor > 0`; курсор 0 — чтение
  с начала.
- `AGENT_QUEUE` перенесён в `app/worker/queue.py`, `CLEANUP_STREAM_JOB` — в `app/agent/stream.py`;
  `PERIODIC_JOBS` содержит литерал `"agent.cleanup_stream"`.
- `prepare_turn` и `prepare_turns` в тестах получили параметр `api_key`.
- Фиктивный провайдер отключает встроенную телеметрию FastAPI: она несовместима с
  opentelemetry-api 1.46.
- Добавлен маршрут `GET .../agent-sessions/{id}/usage`: спек `agent-chat` требует показывать
  модель, токены и стоимость каждого ответа, а API отдавал только итоги по сессии.
- В dev-compose включён `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS=true`: без него фиктивный
  провайдер во внутренней сети compose недоступен (D9).
- Экран провайдеров доступен только owner и admin (требование спека `model-providers`), хотя
  чтение провайдеров через API открыто всем ролям.
- Порядок e2e задан зависимостью проектов Playwright (`auth` → `chromium`): сценарий bootstrap
  требует пустой установки, а остальные спеки создают владельца через API.
- `make` передаёт корневой `.env` в Compose через `--env-file`: сам Compose читает `.env` из
  каталога compose-файла, и без этого `make up` оставлял API без мастер-ключа.
- Адаптеры отправляют заголовок `x-opencode-session` со стабильным идентификатором сессии
  агента: шлюзы, которые маршрутизируют диалог по сессии (OpenCode Go), отклоняют запрос без
  него (400 `MissingSessionID`). Заголовок уходит и при сжатии истории (решение D5).
- Настроенный идентификатор модели — это запрос, а не факт: шлюз может обслужить другую модель.
  Фактическая модель читается из ответа провайдера и хранится отдельно (решение D15): в чате
  видно, кто ответил, и рядом — что было настроено.
- Модуль `app/tools/wiring.py` появился в ходе сессии (задача 8.1, другая сессия в общем
  worktree) и подключён к ходу в `app/worker/handlers.py` через `turn_wiring`: воркер передаёт
  в `execute_turn` реестр и исполнитель. Сборка не поднимается для завершённого или отменённого
  хода — такой ход исполняется с пустым реестром, и вызов тулза завершает ход отказом
  `unexpected_tool_call`. Сборка покрыта интеграционным тестом
  `tests/integration/test_tools_wiring.py`.
- `GET /approvals` принимает `status=all` (все запросы проекта) сверх design D14, где указан
  только `status=pending`; режим по умолчанию — `pending`.
- Воркер управляет контейнерами песочницы через CLI `docker`: кроме сокета демона образ
  воркера должен содержать `docker-cli`, иначе тулзы отвечают `sandbox_unavailable`. Проверено
  на dev-стеке: без CLI уборка песочниц падала с «No such file or directory: 'docker'».
- Без зарегистрированного резолвера получателей `change_task_status` не откатывает переход в
  `blocked` или `done`: уведомления не создаются, публикуется предупреждение
  `office.notification_resolver_missing`. В рантайме резолвер зарегистрирован всегда.
- `answer_question` при повторном ответе отдаёт 409 без `office_code`.
- Ход основной сессии проекта идёт по назначению проекта и workspace, а не по роли `ceo`
  (отклонение от D8): назначение роли действует только на шаги задач.
- Подписи ролей офиса дублируются в `board-model.ts` и `surfaces/task/labels.ts` — оставлено
  на сведение.
- Сценарий шага задачи задаёт модель роли (`fake-office-*`): сообщение шага собирает офис,
  поэтому метки `[office:...]` в него не попадают.
- Ожидание «в очереди» в e2e доски заменено на «в очереди или выполняется»: воркер переводит
  шаг в `running` (задача 8.4).
- Задача 11.1 закрыта с отступлением: набор проверок прогнан полностью, расхождений Phase 4
  в нём нет; на Windows `make test` и `make eval` не зелёные из-за POSIX-only проверок Phase 3
  (песочница на `dir_fd`, POSIX-команды в подменённой песочнице MCP, запись в файл `.git`),
  а `mypy` без `--platform linux` падает на `os.mkfifo`. CI на `ubuntu-latest` выполняет их.
- Ветки фаз `feat/office-surfaces` (Phase 6), `feat/office-coo` (Phase 7) и
  `feat/office-hardening` (Phase 8) слиты в интеграционную ветку `feat/office-integration`:
  в ней есть и движок workflow Phase 5 (`app/workflow/`), и COO- и IMP-поверхности Phase 7,
  и слой представности Phase 6. Документация Phase 6, написанная по состоянию своей ветки,
  приведена к состоянию интеграционной ветки. Позже слиты две ветки: `feat/office-integration-coo`
  (merge `bddd466`: фикс гонки повторного анализа COO, уведомление `imp_proposed`, e2e-спеки
  COO) и `feat/office-integration-scenario` (merge `2d65d0f`: полный сценарий офиса, раннер
  `backend/scripts/e2e_scenario.py`, задание `e2e-scenario` в CI).
- `docs/WORKFLOW.md` создан в Phase 6 (контракт проекции графа), а Phase 5 уже имел свою
  версию того же файла (движок, планы, прогоны): обе части живут в одном файле — сначала
  движок, потом контракт проекции.
- `docs/SURFACES.md` утверждал, что очереди не подписаны на поток поверхностей; код уже
  подписан (`human-queues/queue-events.ts`, `use-queues.ts`, `QueuesSurface.tsx`). Пункт
  «Open items» исправлен, расхождение закрыто.
- Маршрут прогона в документах Phase 6 был сокращён до `GET /workflow/run`; design D5 и
  движок Phase 5 дают `GET /tasks/{task_id}/workflow/run`. В `docs/SURFACES.md`,
  `docs/OFFICE.md`, `docs/TOOLS.md` и `docs/ARCHITECTURE.md` маршрут исправлен.
- Счётчик непрочитанных уведомлений в шапке обновляется опросом API раз в 30 секунд
  (`frontend/src/app/layout/NotificationsMenu.tsx`), а не по потоку: требование дельты
  `notifications` об обновлении без опроса по таймеру не выполнено.
- Статус ноды для попытки в очереди (`queued`) в решении D5 не определён: перечислены
  попытки в работе, в ожидании человека и завершённые.

- Миграция Phase 8 получила номер `0017_hardening` с `down_revision = "0011_approvals"`: Phase 5
  занимает `0012`–`0014`, Phase 7 — `0015`–`0016`, поэтому при слиянии с этими ветками
  `down_revision` переставляется на голову (комментарий в
  `backend/migrations/versions/0017_hardening.py`).
- `backend/scripts/load_event_log.py` переименован в `backend/scripts/load_test.py` (задача 9.1):
  профиль проверки журнала сохранён под именем `journal`, добавлен профиль `office`.
- Ветка `feat/office-workflow-engine` не является предком `feat/office-hardening`: движка
  workflow Phase 5 в этой ветке нет, поэтому задачи 10.1–10.3 (полный сценарий в CI) не
  выполнимы и остаются незакрытыми.
- Настройка `BERRY_BACKUP_STATE_PATH` добавлена в `backend/app/core/config.py` и
  `deploy/.env.example`, но ещё не описана в `docs/DEVELOPMENT.md`.

- Ревью безопасности Phase 7 (раздел 8.2) нашло две утечки границ проекта: маршруты метрик и
  находок проверяли право `coo.read` без `project_id`, поэтому закрытый проект оставался виден
  участнику без явного доступа (200 вместо 404), а список `GET /improvements` без фильтра по
  проекту отдавал предложения закрытых проектов. Исправлено: `project_id` в `authorize` обоих
  маршрутов и фильтр списка по видимым проектам — набор тот же, что у policy-слоя
  (`list_projects`). Закрыто интеграционными тестами Phase 7.

## Открытые вопросы

- Нужен ли `LISTEN/NOTIFY` для мгновенного старта хода, если задержка до 0.5 с окажется
  заметной (не меняет контракт).
- Срок хранения `agent.usage_recorded` для метрик COO: события COO получили свой класс
  удержания `metrics` (`BERRY_COO_EVENT_RETENTION_DAYS`, 365 дней), но расход агента остаётся в
  классе `default` (90 дней) — стоимость задачи без прогона считается по нему.
- Критерии приёмки качества ответов в eval-наборе уточняются, когда появятся тулзы и роли
  (Phase 3–4); в Phase 2 набор проверяет инварианты рантайма.
- Исключение участника из workspace не отзывает его сессии: спека молчит, нужно решение.
- `identity.login_failed` публикуется от имени системы: пользователь не видит собственную
  неудачную попытку.
- Первый git-провайдер: GitHub как стартовое допущение.
- Хостинг: VPS с Docker Compose как допущение.
- Оставить ли `GET` назначения роли на праве `provider.manage` (чтение цепочки роли доступно
  только управляющему провайдерами).
- Толкования каталога тулзов офиса: необязательный `task_id` у `handoff`, `task_comment`,
  `artifact_create`, `artifact_list`; строковый `open_surface.surface`.
- Права на запуск шага человеком и на отмену задачи у ролей участников.
- Статус ноды для попытки в очереди (`queued`): `pending` или отдельный статус. Сейчас
  контракт трактуется как `pending` (зафиксировано в `docs/WORKFLOW.md`).
- Счётчик уведомлений в шапке: переводить на поток поверхностей (дельта `notifications`)
  или оставлять опрос.
- Phase 5: правки требований внутри открытого change `office-workflow-engine` (handoff в ноду без
  модели и автозапуск прогона при активации первой версии плана) слиты в интеграционную ветку,
  но сами требования требуют подтверждения человека до архивации change.
- `make lint` на Windows: `mypy app tests` без `--platform linux` падает на POSIX-only вызовах;
  правка `Makefile` ждёт решения человека.
- Форматирование миграций `0010_office_core.py` и `0011_approvals.py` на ветке
  `feat/office-core`: файлы закоммичены неотформатированными, в основном дереве они правятся
  другой сессией.

## Направления на будущее

- Дизайн-система (Phase 6) реализована: 1-bit дизеринг (точки и пиксели, ограниченная
  палитра), токены `frontend/src/design/tokens.css`, растровые примитивы `patterns.css`,
  набор компонентов `components/` и автоматическая проверка
  `frontend/e2e/design-system-check.mjs`. Направление закрыто; открыта проверка
  доступности (задача 8.6) и доведение оставшихся экранов до общих состояний.
- Граф воркфлоу: экран и живое обновление по событиям прогона реализованы и слиты в
  интеграционную ветку (задачи 5.1–5.4 Phase 6); контракт проекции (статусы нод, раскладка,
  переходы, пустые состояния) зафиксирован в `docs/WORKFLOW.md`, остаётся браузерная
  проверка e2e на стенде.

## Чего не делать

- Не менять требования в обход OpenSpec change.
- Не добавлять зависимости и паттерны, которых нет в `design.md`.
- Не пушить в `trunk`; мердж в `trunk` — только человеком.
- Не править `backend/pyproject.toml` ради линтера: правка метаданных заставляет `uv run`
  пересобирать пакет.

## Сведение фаз 5–8 в trunk

Фазы 5–8 сведены в интеграционную ветку `feat/office-integration` и запушены в `trunk`
(коммит `cc74bc7`); интеграционная ветка тоже есть в origin. Проверено локально: `ruff`,
`mypy --platform linux`, одна голова миграций `0017_hardening`, `alembic check`, полные
`tests/unit` и `tests/integration` (кроме POSIX-only наборов Windows), фронтенд
`typecheck`/`lint`/`format`, логические проверки поверхностей и дизайн-системы,
`openspec validate --specs --strict`.

Не проверено: задания CI `e2e-scenario`, `upgrade-path`, `backup-restore`,
`install-clean-server`, `load-test`; полный `pnpm test:e2e` на интеграции; цели `make lint`
и `make test` на Windows.

Что осталось:

- Phase 6: задачи 1.7 и 10.3 ждут воспроизведения сценария из `docs/SURFACES.md` на чистой
  установке; задача 10.1 ждёт зелёного прогона набора проверок в CI.
- Phase 7: задача 8.1 ждёт зелёного прогона набора проверок в CI; задача 8.3 ждёт
  воспроизведения сценария из `docs/COO.md` на чистой установке; задача 7.2 ждёт прогона
  eval-набора на интеграции.
- Phase 8: задача 4.5 ждёт ревью безопасности с подтверждением человека; задачи 10.2 и 10.3
  заблокированы до зелёного прогона CI; задача 11.5 ждёт финальной сверки критериев фазы.
- Решения человека: сужение `GET /api/events` до видимых проектов; событие движка для
  статуса `waiting_human`; `make lint` на Windows; тесты дефолтов конфигурации и локальный
  `.env`; правки требований внутри change `office-workflow-engine`; архивация change
  `office-surfaces`, `office-coo`, `office-hardening` и `office-workflow-engine` после
  ревью и зелёного CI.
- Ветка планирования фаз 6–8 в origin не слита: её содержимое уже в дереве, отличаются
  только три старых `tasks.md`.

## Прогон проверок 09.12.2026 (macOS, ветка `fix/integration-check-run`)

Зелёное: `ruff`, `ruff format`, `mypy app tests`, `alembic check`,
`openspec validate --specs --strict` и все четыре change; unit — 1060 passed, 1 skipped;
integration — 1002 passed, 11 skipped; eval — 23 из 23 в отдельной базе `berry_eval`;
фронтенд `lint`/`format`/`typecheck`.

Не зелёное:

- `tests/integration/test_backup_secrets.py` — на машине нет `pg_dump` и `pg_restore` в PATH.
- `make eval` на общей dev-базе падает (11–12 сценариев из 23): блокировки с API и воркером.
- e2e: 85 passed, 2 skipped, 7 failed.
  - `frontend/e2e/tools.spec.ts` (2 теста) — сценарий Phase 3 ждёт опасные тулзы от основной
    сессии проекта, а по контракту Phase 4 (D2, D4) основная сессия исполняется в роли `ceo`
    без них: вызовы получают `tool_not_found`.
  - `frontend/e2e/office-notifications.spec.ts` — тест ждёт «Задача недоступна», интерфейс
    отдаёт «Объект уведомления недоступен» после обобщения сообщения в Phase 7.
  - `frontend/e2e/office-workflow-run.spec.ts` (2 теста) — нода `fix` остаётся в `running`,
    попытка `dev` падает с `no_handoff` и `no_route`.
  - `frontend/e2e/office-workflow.spec.ts` — кнопка подтверждения версии плана отключается
    от DOM при клике.
  - `frontend/e2e/model-providers.spec.ts` — таймаут не воспроизвёлся при повторном прогоне.

Исправлен тест `backend/tests/integration/test_tools_wiring.py`: идентификаторы читаются до
`expire_all()`, ожидание хода вызовов саб-агента приведено к родительскому ходу (коммит
`d927da6`).

---

## Часть 2. Снимок `progress.md` (фазы 1–8)

# Progress

## Сделано

- План по фазам и архитектура: `docs/ROADMAP.md`, `docs/ARCHITECTURE.md`, `design.md` (17 решений).
- OpenSpec change `office-foundation`: proposal, три capability spec, design, 41 задача; `openspec validate --strict` проходит.
- Phase 1 реализована: `app/core`, `app/api`, `app/events`, `app/identity`, `app/observability`, `app/worker`, четыре миграции, 176 unit и integration тестов, 14 e2e на Playwright.
- Frontend: вход, приглашения, workspaces, projects, участники, сессии, personal access tokens; дизайн-токены и каркас под Phase 2 и Phase 4.
- Документация: `docs/DEVELOPMENT.md`, `docs/OPERATIONS.md`, `docs/EVENT_LOG.md`, `docs/ACCESS.md`, `docs/SECURITY.md`.
- CI: `.github/workflows/ci.yml` — линт, типы, миграции и `alembic check`, тесты на Postgres-сервисе, e2e.
- Независимое ревью Phase 1 и устранение находок:
  - `X-Forwarded-For` больше не доверяем без `BERRY_TRUST_PROXY_HEADERS` (обход блокировки входа);
  - production не стартует без `Secure` cookie и с паролем БД по умолчанию;
  - токен приглашения маскируется в логах и диагностике, неизвестные маршруты не расширяют регистр метрик;
  - приглашение забирается атомарным UPDATE: параллельная регистрация создаёт одного участника;
  - вход для несуществующего пользователя проходит фиктивную проверку хеша (нет тайминг-канала);
  - отзыв сессии участника публикуется глобальным событием: viewer больше не читает чужие сессии через event log;
  - SSE не удерживает соединение пула БД;
  - периодические задачи воркера ставятся и при занятой очереди;
  - индекс `ix_events_entity` объявлен в модели, `alembic check` чистый и добавлен в CI;
  - `useResource` игнорирует устаревшие ответы и не показывает старые данные вместе с ошибкой; `signIn` больше не глотает ошибку `/auth/me`;
  - удалена мёртвая настройка `BERRY_CSRF_TTL_SECONDS`; чеклист `docs/SECURITY.md` пополнен пунктами 19-25;
  - конфликты уникальности откатываются savepoint'ом, а не всей транзакцией запроса;
  - исключение участника в UI требует подтверждения;
  - история сущности и активность workspace доступны через API; отставшая проекция помечается
    `consistency: eventual` с `lag_events` — закрыты сценарии спеки `event-log`
    «Воспроизводимость состояния» и «Отставание проекции»;
  - ожидание блокировки журнала при публикации аудита ограничено `lock_timeout = 2s`;
  - автоматический скан-тест проверяет, что все изменяющие маршруты требуют CSRF-токен.
- Phase 1 смержена в `trunk` (PR #1); на первом же прогоне CI оказался красным, исправление — в PR #2 (ветка `fix/office-foundation-ci-transaction`):
  - в workflow задан `BERRY_TEST_DATABASE_URL`: фикстура миграций брала локальный дефолт (порт 5433) и в CI не находила Postgres;
  - транзакция запроса коммитится до отправки ответа (`TransactionalRoute`, решение D18): teardown зависимости выполнялся уже после ответа, и клиент, читающий результат сразу после записи, получал 401 или 404;
  - регрессионные тесты проверяют, что сессия входа и выпущенное приглашение видны другим соединениям в момент отправки ответа, а скан-тест — что все маршруты используют `TransactionalRoute`.
- Change `office-foundation` архивирован в `openspec/changes/archive/2026-12-05-office-foundation/`; дельта-спеки синхронизированы в главные спеки `openspec/specs/{event-log,identity-access,observability}/spec.md` (9, 10 и 7 требований), `openspec validate --specs --strict` проходит. Архив и главные спеки смержены в `trunk` (PR #3, merge `ce9341b`).

## Phase 2 — agent runtime (change `office-agent-runtime`, ветка `feat/office-agent-runtime`)

- Разделы 1–7 закрыты (задачи 1.1–7.2): секреты и конфигурация, реестр провайдеров и моделей,
  сессии и ходы, адаптеры моделей, agent loop, поток SSE и пул ходов воркера, фиктивный
  провайдер и eval-набор.
- Eval-набор: 10 сценариев на настоящем адаптере против фиктивного провайдера; каждый сценарий
  работает в своём workspace и убирает данные за собой. `make eval` и шаг CI в
  `backend-tests`.
- Раздел 8 (UI чата и настроек) закрыт: `frontend/src/assistant/`,
  `frontend/src/surfaces/model-providers/` и маршрут `GET .../agent-sessions/{id}/usage`.
- Раздел 9 закрыт: сквозной сценарий покрыт e2e по шагам (включая отказ первой модели цепочки с
  переходом на вторую), чеклист безопасности Phase 2 (пункты 26–37) со ссылками на тесты,
  `docs/AGENT_RUNTIME.md` с проверенным на чистой установке сценарием, шаги CI для e2e с
  агентом (воркер, фиктивный провайдер, мастер-ключ).
- Инфраструктура e2e: сервис `fake-provider` в `deploy/compose.yaml`, `scripts/` в образе
  backend, сброс новых таблиц в `frontend/e2e/global-setup.ts`, хелперы посева провайдера,
  модели и назначения, порядок проектов Playwright через `dependencies`.
- `make` передаёт корневой `.env` в Compose через `--env-file`: Compose читает `.env` из
  каталога compose-файла, и без этого `make up` оставлял API без мастер-ключа.
- Адаптеры отправляют заголовок `x-opencode-session` со стабильным идентификатором сессии
  агента (решение D5): шлюзы вроде OpenCode Go отклоняют запрос без него. Проверено реальным
  ходом через провайдера `OpenCode Go`.
- Change `office-agent-runtime` архивирован в `openspec/changes/archive/2026-12-05-office-agent-runtime/`;
  дельта-спеки синхронизированы в главные спеки
  `openspec/specs/{agent-runtime,agent-chat,model-providers}/spec.md`, `identity-access` дополнен
  требованиями Phase 2, `openspec validate --specs --strict` проходит (6 спек).
- Раздел 10 закрыт: модель, которая ответила, читается из ответа провайдера (решение D15) и
  хранится рядом с настроенной — в ходе (`agent_turns.served_model`), в расходе
  (`agent_usage.served_model_identifier`) и в API; чат показывает обслужившую модель, а при
  расхождении с настроенной — обе. Миграция `0007_served_model`.

## Phase 3 — tools & sandbox (change `office-tools-sandbox`, ветка `feat/office-tools-sandbox`)

- Change создан: proposal, дизайн с 18 решениями (D1–D18), дельта-спеки по десяти capability
  (`tool-registry`, `tool-approvals`, `sandbox`, `git-delivery`, `mcp`, `subagents`,
  `agent-runtime`, `agent-chat`, `identity-access`, `model-providers`); 76 задач.
- Слой тулзов: `app/tools/contracts.py` (контракт слоя), `catalog.py` (12 встроенных тулзов),
  `policy.py` (эффективный режим и переопределение проекта), `registry.py` (реестр хода,
  сборка и урезание для саб-агента), `executor.py` (исполнитель вызовов: режим, аргументы,
  подтверждение, запись, события), `approvals.py` (запрос, решение, ожидание, отмена).
- Песочница: `app/tools/sandbox/` — драйвер через CLI `docker`, менеджер жизненного цикла,
  конфайнмент путей рабочей копии, зеркало и worktree, уборка; периодическая задача
  `sandbox.cleanup` в воркере.
- Git-доставка: `app/tools/git/` — сервис git-тулзов, провайдер GitHub, настройки репозитория
  проекта, учёт PR; маршруты `app/api/routes/repositories.py`.
- MCP: `app/tools/mcp/` — собственный JSON-RPC-клиент (HTTP и stdio в песочнице), сервис
  серверов и обнаружение тулзов; маршруты `app/api/routes/mcp_servers.py`.
- Саб-агенты: `app/agent/subagents/` — дочерняя сессия, урезанный реестр (глубина 1),
  песочница родительского хода, расход в сессии родителя.
- Многошаговый ход: `app/agent/runtime.py` (цикл хода и лимит итераций), `app/agent/context.py`
  (слияние сообщений и вызовов по `seq`, оценка контекста с вызовами), `app/agent/messages.py`
  (сообщение роли `tool`).
- Маршруты: `tools.py`, `approvals.py`, `repositories.py`, `mcp_servers.py`; в сессиях
  агентов — `GET …/tool-calls` и `GET …/sandbox`.
- Права и области тулзов, подтверждений, репозиториев и MCP — `docs/ACCESS.md`; события
  (20 типов в `app/tools/events.py`) — `docs/EVENT_LOG.md`; настройки — `docs/DEVELOPMENT.md`
  и `deploy/.env.example`; метрики — `docs/OPERATIONS.md`.
- Frontend: `frontend/src/assistant/` (блоки вызовов тулзов, карточка approval, блок
  саб-агента, новые типы событий потока) и `frontend/src/surfaces/project-tools/`
  (репозиторий, политика тулзов, MCP-серверы) с маршрутом
  `/workspaces/:workspaceId/projects/:projectId/tools`.
- Сборка исполнителя хода: `app/tools/wiring.py` — реализации встроенных тулзов, менеджер
  песочницы, сервис git, клиент MCP и реестр по политике проекта; воркер подключает её
  одним вызовом `turn_wiring` к `execute_turn` (задача 8.1).
- Задача 8.4 закрыта: `docs/TOOLS.md` (каталог, режимы, approval, песочница, git-доставка,
  MCP, саб-агенты, коды ошибок, сценарий от чистой установки до PR), разделы о многошаговом
  ходе, вызовах тулзов в контексте и саб-агентах в `docs/AGENT_RUNTIME.md`, разделы о слоях
  тулзов, границе песочницы и потоке данных хода в `docs/ARCHITECTURE.md`, синхронизация
  `memory-bank/`.
- Задачи 8.2, 8.3 и 8.5 закрыты: полный набор проверок зелёный, чеклист `docs/SECURITY.md`
  пополнен пунктами 38–60, e2e-сценарий Phase 3 прогнан на пересобранном dev-стеке.
- Dev-стек пересобран под Phase 3: `sandbox-init`, `fake-git-host`, `fake-mcp`, сокет Docker и
  `docker-cli` в образе воркера. Полный набор e2e проходит на чистой установке (29 сценариев),
  сценарий из `docs/TOOLS.md` воспроизведён.
- Форма репозитория на поверхности тулзов не показывается до ответа сервера и не теряет ввод
  при перезагрузке настроек; покрыто двумя e2e-тестами в `frontend/e2e/tools.spec.ts`.
- PR #8 смержен в `trunk`. Change `office-tools-sandbox` архивирован в
  `openspec/changes/archive/2026-12-06-office-tools-sandbox/`; дельта-спеки синхронизированы в
  главные: созданы `openspec/specs/{tool-registry,tool-approvals,sandbox,git-delivery,mcp,subagents}/spec.md`,
  дополнены `agent-runtime`, `agent-chat`, `model-providers` и `identity-access`;
  `openspec validate --specs --strict` проходит (12 спек). Ветка `chore/archive-office-tools-sandbox`.

## Phase 4 — office core (change `office-core`, ветка `feat/office-core`)

- Change создан: proposal, дизайн с 15 решениями, дельта-спеки по 15 capability, 60 задач;
  `openspec validate office-core --strict` проходит.
- Слой офиса: задачи, шаги, handoff с контрактами, вопросы человеку, единые подтверждения,
  артефакты, уведомления, роли и промпты, исполнитель шага, восстановление и отмена;
  миграции `0010_office_core` и `0011_approvals`.
- Тулзы офиса в каталоге и сборке хода, фильтр реестра по набору роли, сессия вида `role`,
  назначение модели на роль проекта.
- Маршруты задач, шагов, вопросов, единой очереди подтверждений, артефактов, ролей и
  уведомлений с правами policy-слоя; события, метрики, настройки и документация.
- Frontend: split-screen оболочка, поверхности доски и задачи, карточки вопроса и приёмки в
  чате, ссылки на поверхности, уведомления в шапке.
- Eval-набор пополнен тремя офисными сценариями; e2e — карточки в чате, живое обновление
  поверхности задачи и сквозной сценарий Phase 4; сценарий из `docs/OFFICE.md` воспроизведён
  на чистой установке.
- Чеклист `docs/SECURITY.md` пополнен пунктами 61–85; ревью безопасности Phase 4 закрыто.
- Проверки: ruff, mypy (`app tests` с `--platform linux`), eslint, prettier и tsc чистые;
  `alembic check` без новых операций; `openspec validate office-core --strict` и
  `openspec validate --specs --strict` проходят; офисные e2e проходят на чистой
  установке. Полный прогон: unit — 655 passed и 33 skipped, integration — 608 passed,
  5 failed и 4 skipped, eval — 16 из 17. Все падения — POSIX-only проверки Phase 3 на
  Windows, расхождений Phase 4 в проверках нет (см. «Известные ограничения»).
- Change заархивирован как `2026-12-07-office-core`: 15 дельта-спек слиты в основные
  (63 добавленных и 10 изменённых требований, 9 новых capability);
  `openspec validate --specs --strict` проходит (21 спека).

## Phase 5 — workflow engine (change `office-workflow-engine`, ветка `feat/office-workflow-engine`)

- Работа ведётся в отдельном worktree `.worktrees/office-workflow-engine`: в основном дереве
  ветка `feat/office-core` с чужими незакоммиченными правками.
- Слияние с `feat/office-core` (merge `897720e`): единственный конфликт `backend/app/tools/models.py`
  разрешён переносом `plan_version_id` в `app.office.models.Approval` (внешний ключ по имени
  таблицы: офис не импортирует движок, D1).
- Проверки после слияния: `ruff`, `mypy app tests --platform linux`, `alembic check`,
  `openspec validate office-workflow-engine --strict` — чисто; unit — 730 passed и 34 failed,
  integration — 627 passed, 5 failed и 4 skipped. Все падения — POSIX-only проверки песочницы
  и MCP на Windows, новых падений слияние не дало.
- Поля событий и подтверждение версии плана (коммит `ec95b6b`): `run_id` в событиях прогона,
  `attempt_number` вместо `attempt` в событиях попытки, `project_id`, `run_id` и `plan_version_id`
  в событиях `approval.*`; миграция `0014_approvals_plan_run` — `approvals.run_id`, необязательные
  `session_id` и `turn_id` у вида `plan_change`, ограничения `approvals_session_required` и
  `approvals_plan_change_links`; интеграционный тест видов — `tests/integration/test_approvals_kinds.py`.
- Ход шага без задачи в очереди (5.1, `d72c18e`) и пропуск шагов попыток активного прогона в
  `office.recover` (5.7, `aa488fa`): активность прогона определяется по
  `workflow_runs.finished_at` без импорта `app.workflow` (D1).
- Волна 1 закрыта и запушена: планы, подтверждение версии и маршруты плана (2.4–2.7, 6.3,
  `0d0ee51`); прогоны, попытки, бюджет, лимиты и circuit breaker (3.1–3.4, 3.6, 4.1, 4.3–4.6,
  7.1–7.5, `dc548b9`); фронтенд планов и прогона (8.1–8.5, `5f952b7`); маршруты прогона и
  разделы `docs/WORKFLOW.md` (3.7, `15a79c2`).
- Бюджет прогона: ключ в теле `PUT /tasks/{task_id}/workflow/budget` означает «применить»,
  отсутствующий ключ — «не менять», явный `null` — «снять лимит»; снятый лимит хранится в
  `run.limits` как `None` и настройкой не подставляется.
- Волна 2 и 3 закрыты и запушены: движок в воркере и handoff по плану (4.2, 5.2–5.4, 6.1, 6.2,
  6.4), сигналы офиса и отмена прогона (3.5, 5.5), `workflow.recover` и снятие лимита (5.6),
  e2e блоков плана и прогона (8.1–8.5), автозапуск прогона при активации первой версии плана,
  handoff в ноду без модели.
- Раздел 9 закрыт: фиктивный провайдер получил сценарий плана и handoff с исходом, eval-набор —
  три сценария workflow, e2e-спека `frontend/e2e/office-workflow-run.spec.ts` прогнана на чистой
  установке (задача от CEO до приёмки с доработкой, потеря исполнителя, исчерпание бюджета).
- Ревью безопасности (10.2) дало FAIL без утечек; все находки устранены: `tokens` и
  `spent_tokens` в `TOKEN_COUNTER_KEYS` (счётчики бюджета в событиях), вызов
  `start_workflow_node_span` в задаче `workflow.node`, чеклист `docs/SECURITY.md` (пункты 117–124),
  404 для подтверждения смены версии чужого workspace, тест отсутствия содержимого плана и
  payload в событиях, метриках, логах и спанах
  (`tests/integration/test_workflow_observability.py`).
- Сквозные проверки (10.1): `ruff check`, `ruff format --check`, `mypy app tests --platform linux`,
  `alembic check`, `openspec validate office-workflow-engine --strict`,
  `openspec validate --specs --strict`, `pnpm typecheck`, `pnpm lint` и prettier — чисто. Полный прогон
  `pytest tests/unit tests/integration`: 1531 passed, 40 failed, 5 skipped; eval — 19 из 20. Все падения —
  POSIX-only проверки Phase 3 (песочница, файловые тулзы, MCP stdio) и дефолты песочницы, перекрытые
  локальным `.env`; падений Phase 5 нет. Сценарий из `docs/WORKFLOW.md` воспроизведён на чистой
  установке (10.3).

## Phase 6 — office surfaces (change `office-surfaces`, ветка `feat/office-surfaces`)

- Change создан: proposal, дизайн с 17 решениями (D1–D17), дельта-спеки по 11 capability,
  49 задач; `openspec validate office-surfaces --strict` проходит.
- Слой представления: реестр семи поверхностей в `backend/app/office/surfaces.py` и
  `frontend/src/surfaces/registry.ts`, маршрут `GET /projects/{project_id}/surfaces` с правом
  `surface.read` и областью токена `surfaces:read`.
- Поток поверхностей: `GET /api/events/stream` сужен до проекта параметром `project_id`,
  `notification.created` раздаётся только получателю, курсор `after_seq` и заголовок
  `Last-Event-ID`, heartbeat `: keep-alive`; отдельный клиент `stream-client.ts`.
- Очередь человека: маршрут `GET /workspaces/{workspace_id}/queues` с фильтрами и
  счётчиками; ответ на вопрос и решение по подтверждению возвращают статусы шага, задачи и
  прогона; клиент обновляет состав очередей по событиям потока.
- Поверхности: артефакт (spec, diff, pull request), настройки проекта, доска и задача;
  роутер поверхностей работает по реестру; тулз `open_surface` публикует `surface_open`
  с deep-link.
- Дизайн-система 1-bit: токены, растровые примитивы, компоненты и проверка
  `frontend/e2e/design-system-check.mjs`.
- Фиктивный провайдер: сценарии открытия поверхностей (`open_surface`,
  `open_surface_workflow`, `open_surface_artifact`, `open_surface_questions`,
  `open_surface_approvals`); eval-набор пополнен сценарием открытия графа и очереди.
- Наблюдаемость: `surface_stream_events_total{type}`, `surface_queue_items_total{kind,result}`,
  спан `surface.stream`.
- Документация: `docs/SURFACES.md` (реестр, поток, очереди, граф, дизайн-система, сценарий
  фазы), разделы о поверхностях в `docs/OFFICE.md`, `docs/TOOLS.md`, `docs/ARCHITECTURE.md`,
  `docs/WORKFLOW.md` (контракт проекции графа рядом с описанием движка Phase 5).
- Граф воркфлоу реализован и слит в интеграционную ветку: `WorkflowGraphSurface`, модель
  графа с раскладкой по слоям, статусом ноды по попыткам, обходными маршрутами рёбер и
  различающимися пустыми состояниями без плана и без прогона; живое обновление статусов нод,
  текущей ноды и счётчиков идёт по событиям `workflow.*` из потока поверхностей.
- Сквозной e2e-сценарий фазы (9.3) добавлен: `frontend/e2e/office-phase6.spec.ts` ведёт задачу
  от CEO до приёмки с графом, ответом на вопрос и решением по подтверждению из очереди, оба
  без перезагрузки страницы.
- Проверки в интеграционной ветке: `pnpm typecheck`, `pnpm lint`, `pnpm format`,
  `frontend/e2e/surface-logic-check.mjs` и `frontend/e2e/design-system-check.mjs` — чисто.
  Браузерные e2e (`pnpm test:e2e`) и полный прогон `make lint`/`make test`/`make eval`
  (10.1) не выполнялись: dev-стек в этой сессии не поднимался.
- Слияние с движком workflow Phase 5, слоем COO Phase 7 и слоем hardening Phase 8 выполнено
  в интеграционной ветке `feat/office-integration`: `docs/WORKFLOW.md` содержит и движок, и
  контракт проекции графа; рабочая память приведена к состоянию интеграционной ветки.
  Задачи 10.3 и 10.5 change `office-surfaces` остаются без отметки.

## Phase 7 — COO (change `office-coo`, ветка `feat/office-coo`)

- Слой COO слит в интеграционную ветку `feat/office-integration`; работа велась в worktree
  `.worktrees/phase7`.
- Слой COO: `app/coo/{contracts,models,events,projection,metrics,detection,findings,`
  `improvements,triage,analysis}.py` и тулз `imp_create` в `app/coo/tools/`; миграции
  `0015_coo` и `0016_event_retention_metrics` (класс удержания `metrics` для событий COO).
- Метрики считаются из журнала событий, а не из таблиц состояния: суточные корзины
  `coo_metric_buckets` по проекту, метрике и разрезу, агрегаты только по закрытым окнам,
  перцентили p50 и p90 по гистограмме, пометка `consistency: eventual` с `lag_events` и `base_seq`.
- Детекция: правила застреваний (задача, прогон, истёкший вопрос или подтверждение, истёкший
  lease попытки) и правила аномалий по базовому окну проекта.
- IMP: доказательства только из чисел и идентификаторов (текстовые поля отклоняются), тулз
  `imp_create` у роли `coo`, триаж человеком, превращение принятого предложения в задачу
  доски через `tasks.imp_id`.
- Права `coo.read`, `coo.run`, `imp.read`, `imp.triage` и области `coo:read`, `coo:write`,
  `imp:read`, `imp:write`; 13 настроек `BERRY_COO_*`; метрики `coo_*` и span `coo.analysis`.
- Поверхности `coo`, `improvements` и `improvement` в реестре `app/office/surfaces.py` и в
  тулзе `open_surface`; уведомление вида `imp_proposed` участникам с правом `imp.triage`.
- Раздел 8.2 закрыт: ревью безопасности нашло две утечки границ проекта — маршруты метрик и
  находок проверяли `coo.read` без `project_id`, а список `GET /improvements` без фильтра по
  проекту отдавал предложения закрытых проектов. Исправлено и закрыто тестами
  `tests/integration/test_coo_metrics_routes.py::test_restricted_project_is_not_disclosed`,
  `tests/integration/test_coo_findings_routes.py::test_restricted_project_is_not_disclosed`,
  `tests/integration/test_coo_imp_routes.py::test_list_hides_improvements_of_restricted_project` и
  `tests/integration/test_coo_imp_routes.py::test_explicit_grant_opens_restricted_project_improvements`.
- Чеклист `docs/SECURITY.md` пополнен пунктами 108–116 (в интеграционной ветке Phase 8
  занимает 86–97, Phase 6 — 98–107, Phase 5 — 117–124); `docs/EVENT_LOG.md`, `docs/ACCESS.md`,
  `docs/OPERATIONS.md`, `docs/DEVELOPMENT.md`, `docs/ARCHITECTURE.md` и `docs/OFFICE.md` синхронизированы с кодом;
  `docs/COO.md` — документ слоя.
- Миграции на чистой базе: `alembic upgrade head` до `0016_event_retention_metrics`,
  `alembic check` без новых операций, `alembic downgrade -1` и повторный `upgrade` — без ошибок.
- Проверки после правок: `ruff format`, `ruff check` и `mypy --platform linux` по шести
  изменённым файлам — чисто, exit 0; unit (16 файлов) — 172 passed, exit 0;
  integration COO (12 файлов) на базе, созданной с нуля с применением миграций, — 96 passed,
  exit 0. Прогон на изолированной базе pytest дал те же 96 зелёных тестов, но завис на финальном
  `DROP DATABASE` (известное ограничение окружения), поэтому итоговый прогон сделан на
  заранее мигрированной базе `berry_test_phase7_i`.
- Сценарий из `docs/COO.md` воспроизводится на чистой установке по коду и тестам: пример
  расчёта из документа проверяется проекцией (`test_coo_metrics.py::test_projection_matches_doc_example`),
  закрытые окна — `test_only_closed_windows_are_published`, свежесть — `test_freshness_marks_eventual_until_projection_catches_up`,
  стоимость задачи — `test_task_cost_sums_finished_runs` и `test_task_cost_sums_role_session_usage`, пересборка
  проекции с начала журнала — `test_rebuild_from_scratch_gives_same_buckets`. Браузерный e2e на стенде
  не выполнялся: dev-стек общий с соседней сессией.

## Phase 8 — hardening (change `office-hardening`, ветка `feat/office-hardening`)

- Разделы 1–3 закрыты (задачи 1.1–3.6): режимы песочницы `local_rootful`, `rootless`,
  `remote` и `proxy`, выбор демона и проверка его доступности при старте воркера и по расписанию,
  миграция `0017_hardening` со столбцом `sandbox_runs.docker_mode`, событие `sandbox.run_started`
  версии 2, выделенный пул ожидания ходов с лимитом
  `BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS` и измерение времени ожидания человека.
- Раздел 5 закрыт (задачи 5.1–5.4): метрики воркера, песочницы, бэкапа и миграций в
  `backend/app/observability/metrics.py`, отдельный адрес метрик воркера
  `backend/app/worker/metrics_server.py`, семь правил алертов в `deploy/prometheus/alerts.yml`,
  описания метрик, порогов, инцидентов и нагрузочных критериев в `docs/OPERATIONS.md`.
- Раздел 6 закрыт (задачи 6.1–6.5): `backend/scripts/backup_restore.py` (дамп без мастер-ключа,
  права 0600, отказ от цели внутри репозитория), восстановление в чистую БД со сверкой
  счётчиков и контрольной суммы журнала, метрики свежести бэкапа, регламент проверки
  восстановления в `docs/OPERATIONS.md`, CI-задание `backup-restore`.
- Раздел 7 закрыт (задачи 7.1–7.5): `backend/scripts/upgrade_check.py`, фикстура предыдущего
  релиза `backend/tests/fixtures/previous_release/`, процедура обновления и отката в
  `docs/OPERATIONS.md`, CI-задание `upgrade-path` с предыдущим тегом релиза.
- Раздел 8 закрыт (задачи 8.1–8.4): `docs/INSTALL.md`, `backend/scripts/verify_install.py`,
  CI-задание `install-clean-server`.
- Раздел 9 закрыт (задачи 9.1–9.4): `backend/scripts/load_test.py` с профилями `journal` и
  `office` и зафиксированными порогами, CI-задание `load-test`.
- Задачи 11.1–11.3 закрыты: `docs/RELEASE.md` с критериями готовности к релизу и ссылками на
  машинные проверки, обновление `docs/OPERATIONS.md`, `docs/DEVELOPMENT.md`, `docs/TOOLS.md`,
  `docs/AGENT_RUNTIME.md` и `docs/ARCHITECTURE.md`.
- Раздел 4 закрыт частично: права, роли и маршруты не расширены, обслуживание осталось за
  оператором через CLI и контейнеры, чеклист `docs/SECURITY.md` пополнен пунктами Phase 8 со
  ссылками на проверки режима песочницы, пула ожидания и бэкапа.
- Задача 11.4 закрыта: `memory-bank/activeContext.md`, `memory-bank/progress.md` и
  `memory-bank/techContext.md` приведены в состояние Phase 8, проверка —
  `backend/tests/unit/test_memory_bank.py`.

## В работе

- Phase 8 (office hardening): change `office-hardening`, ветка `feat/office-hardening` —
  задача 4.5 (ревью безопасности песочницы и секретов с подтверждением человека) и задача 11.5
  (финальная сверка критериев фазы).
- Задачи 10.1–10.3 (полный сценарий «задача от CEO до приёмки» и CI-задание `e2e-scenario`)
  в ветке `feat/office-hardening` заблокированы: движок workflow Phase 5
  (`feat/office-workflow-engine`) не является её предком и в этой ветке отсутствует. В
  интеграционной ветке `feat/office-integration` движок слит, поэтому блокировка снята и
  задачи ждут только dev-стека и браузерных e2e. Реализация слита туда же (merge `2d65d0f`):
  спека `frontend/e2e/office-scenario.spec.ts`, раннер `backend/scripts/e2e_scenario.py`,
  задание `e2e-scenario` в `.github/workflows/ci.yml` и требование сценария в задании
  `upgrade-path`. Остаются прогон в CI и отметка задач в
  `openspec/changes/office-hardening/tasks.md`.
- Phase 7 (COO): change `office-coo`, ветка `feat/office-coo` — открытые задачи 1.9 (списки
  таблиц в фикстурах), 6.1–6.6 (поверхности COO и IMP и переход из уведомления), 7.1–7.3
  (сценарии фиктивного провайдера, eval-кейс анализа, e2e-сценарий Phase 7) и 8.1 (полный
  прогон проверок). Разделы 8.2 и 8.3 закрыты. Задачи 7.1–7.3 реализованы в ветке
  `feat/office-integration-coo` и слиты в интеграционную ветку (merge `bddd466`): сценарий
  `coo_imp_create` в фиктивном провайдере, eval-кейс анализа с IMP, e2e-спеки
  `frontend/e2e/office-coo.spec.ts` и `frontend/e2e/office-coo-scenario.spec.ts`, фикс гонки
  повторного анализа и уведомление `imp_proposed` при создании IMP.
- Слияние и архивация change `office-workflow-engine` и `office-surfaces` — отдельная работа:
  в интеграционной ветке их код уже есть, но change не архивированы.
- Phase 5 (workflow engine): все задачи change `office-workflow-engine` закрыты (1.1–10.3),
  ветка `feat/office-workflow-engine` запушена; PR и мердж в `trunk` — за человеком,
  архивация change — после ревью и зелёного CI.
- Мердж ветки `chore/archive-office-tools-sandbox` в `trunk`.
- Phase 6 (office surfaces): change `office-surfaces`, ветка `feat/office-surfaces` — раздел 5
  (граф) и сценарий 9.3 слиты в интеграционную ветку; проверки 1.7, 3.4, 4.5, 4.6, 6.4,
  7.1–7.4, 8.5, 8.6, 9.4 и 10.1 требуют dev-стека и браузерных e2e, в этой сессии они
  не выполнялись.

## Дальше

1. Смержить ветку `chore/archive-office-tools-sandbox` в `trunk`.
2. Открыть PR по ветке `feat/office-core` и смержить его после ревью человека.
3. Закрыть Phase 5 (workflow engine).
4. Довести Phase 8: ревью безопасности (задача 4.5), полный сценарий в CI (задачи 10.1–10.3)
   в интеграционной ветке, где движок workflow уже слит, финальная сверка критериев фазы
   (задача 11.5).
5. Прогнать браузерные e2e Phase 6 (`pnpm test:e2e`) и `make lint`, `make test`,
   `make eval` на dev-стеке (задача 10.1).
6. Закрыть Phase 7 (COO): фронтенд, фиктивный провайдер, eval и e2e, сквозные проверки.
7. Слить и заархивировать change `office-workflow-engine` и `office-surfaces`.
8. Держать `AGENTS.md` и `memory-bank/` в синхроте с реальным состоянием репо.

## Известные ограничения

- Полный набор e2e требует пустой БД (`make e2e`): без сброса сценарии с фиксированными
  именами пользователей падают на 409. Проверка на чистой установке выполняется отдельной
  базой: API и воркер поднимаются на неё, фронтенд — на отдельном порту.
- Ротация мастер-ключа и внешний secrets-менеджер не поддерживаются (design D8).
- Бюджеты, лимиты расхода и circuit breaker — Phase 5.
- CI не был проверен до первого мерджа: задачи 1.4 и 6.1 отмечены по локальному прогону, фактическое закрытие — задачи 7.1–7.3.
- Локально нет `psql`: Postgres поднимается в Docker (порт 5433).
- Гонка в `useResource` исправлена без автоматического теста: на фронтенде только e2e-инфраструктура, добавление тест-раннера означало бы новую зависимость.
- Открытые вопросы ревью (сессии при исключении участника, маркер eventual, субъект `login_failed`, «сессии» у роли member) вынесены в `activeContext.md`.
- Шаг задачи запускается только при назначенной модели: сценарии, которые запускают шаг,
  подсевают цепочку моделей. Для проверки состояния активного шага используется модель
  фиктивного провайдера `fake-slow` (пауза 30 секунд): быстрая модель завершает ход раньше
  проверки.
- На Windows файловые тулзы песочницы не работают (`os.open` не поддерживает `dir_fd`): сценарий
  eval `tool_call_runs_in_sandbox_and_is_recorded`, интеграционный тест сборки хода и часть
  `frontend/e2e/tools.spec.ts` падают независимо от Phase 4.
- На Windows полный `make test` даёт 5 падений в интеграционных тестах Phase 3, не связанных
  с Phase 4; CI идёт на `ubuntu-latest` и выполняет их там:
  - `test_mcp_service.py` — три stdio-сценария: подменённая песочница выполняет команды
    (`umask 077; cat > …`, `chmod 600`, `stat -c %u`) через `asyncio.create_subprocess_shell`,
    то есть на Windows через `cmd.exe`; команда падает, `discover()` глушит `mcp_unavailable`
    и возвращает пустой кортеж привязок;
  - `test_sandbox_git.py::test_tampered_git_metadata_is_restored` — запись подменённого
    содержимого в файл `.git` рабочей копии отклоняется `PermissionError`;
  - `test_tools_wiring.py::test_turn_runs_tools_and_subagent_and_stops_sandbox` — `fs_read`
    падает из-за `dir_fd`.
- Локальный `.env` в worktree задаёт `BERRY_SANDBOX_ROOT` и `BERRY_SANDBOX_HOST_ROOT`, поэтому
  `tests/unit/test_config_validation.py::test_phase_three_defaults_match_design` падает на дефолтах
  песочницы: `Settings()` читает `.env` и `../.env`. В CI файла нет, и тест проходит.
- `make lint` на Windows: `mypy app tests` без `--platform linux` падает на `os.mkfifo` в
  `tests/unit/test_sandbox_paths.py`; с `--platform linux` — без ошибок.
- `gh` на машине разработки не установлен: PR открывается вручную.
- В ветке `feat/office-hardening` нет движка workflow Phase 5: ветка
  `feat/office-workflow-engine` не является её предком, поэтому полный сценарий «задача от CEO
  до приёмки» (задачи 10.1–10.3) написать и прогнать в этой ветке нельзя. В интеграционной
  ветке `feat/office-integration` движок слит, и сценарий собирается там.

## Сведение фаз 5–8 в trunk (09.12.2026)

- Фазы 5–8 сведены в `feat/office-integration` и запушены в `trunk` (коммит `cc74bc7`);
  интеграционная ветка тоже в origin.
- Отметки задач проставлены по локальным прогонам: Phase 6 — 3.4, 4.5, 4.6, 5.1–5.4, 6.4,
  7.1–7.4, 8.5, 8.6, 9.3, 9.4, 10.5; Phase 7 — 1.9, 6.1–6.6, 7.1, 7.3, 8.2;
  Phase 8 — 10.1. Ссылка на пункты чеклиста в change `office-workflow-engine` приведена к
  нумерации 117–124.
- Не закрыты: Phase 6 — 1.7, 10.1, 10.3; Phase 7 — 7.2, 8.1, 8.3; Phase 8 — 4.5, 10.2,
  10.3, 11.5.
- Ветка планирования фаз 6–8 в origin не слита: её содержимое уже в дереве, отличаются
  только три старых `tasks.md`.
- Eval-набор на интеграции не прогнан: на машине сведения Docker и Postgres были недоступны;
  прогнать `uv run python -m evals.runner --provider fake` нужно на машине с поднятой базой.

## Прогон проверок 09.12.2026 (macOS, ветка `fix/integration-check-run`)

Зелёное: `ruff`, `ruff format`, `mypy app tests`, `alembic check`,
`openspec validate --specs --strict` и все четыре change; unit — 1060 passed, 1 skipped;
integration — 1002 passed, 11 skipped; eval — 23 из 23 в отдельной базе `berry_eval`;
фронтенд `lint`/`format`/`typecheck`.

Не зелёное:

- `tests/integration/test_backup_secrets.py` — на машине нет `pg_dump` и `pg_restore` в PATH.
- `make eval` на общей dev-базе падает (11–12 сценариев из 23): блокировки с API и воркером.
- e2e: 85 passed, 2 skipped, 7 failed.
  - `frontend/e2e/tools.spec.ts` (2 теста) — сценарий Phase 3 ждёт опасные тулзы от основной
    сессии проекта, а по контракту Phase 4 (D2, D4) основная сессия исполняется в роли `ceo`
    без них: вызовы получают `tool_not_found`.
  - `frontend/e2e/office-notifications.spec.ts` — тест ждёт «Задача недоступна», интерфейс
    отдаёт «Объект уведомления недоступен» после обобщения сообщения в Phase 7.
  - `frontend/e2e/office-workflow-run.spec.ts` (2 теста) — нода `fix` остаётся в `running`,
    попытка `dev` падает с `no_handoff` и `no_route`.
  - `frontend/e2e/office-workflow.spec.ts` — кнопка подтверждения версии плана отключается
    от DOM при клике.
  - `frontend/e2e/model-providers.spec.ts` — таймаут не воспроизвёлся при повторном прогоне.

Исправлен тест `backend/tests/integration/test_tools_wiring.py`: идентификаторы читаются до
`expire_all()`, ожидание хода вызовов саб-агента приведено к родительскому ходу (коммит
`d927da6`).
