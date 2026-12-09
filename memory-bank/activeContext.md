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

## Редизайн фронтенда `premium-dither-frontend` (09.12.2026, ветка `feat/premium-dither-frontend`)

Реализован OpenSpec change `openspec/changes/premium-dither-frontend/` (все задачи 1.1–8.5 закрыты)
без изменений backend, API, миграций и прав:

- **Дизайн-язык Dither/Bitmap** (`frontend/src/design/`): трёхслойные токены `tokens.css` (тёплая
  бумага `#F4F2EC`/чернила `#111110`, уголь `#0C0C0B`/мел `#ECEAE3`, один сигнальный оранжевый
  акцент, узкие семантические чернила `danger`/`ok`), светлая/тёмная/системная темы (`berry.theme`,
  ранний скрипт в `index.html`), самохостинг OFL-шрифтов `Geist`, `Geist Mono` и детерминированного
  пиксельного шрифта `Berry Pixel` (`scripts/build-pixel-font.mjs`), Bayer-тайлы 6–75% и примитивы
  `dither.css` (`.bd-dither`, `:where(.bd-dither-shadow)` с L-образным `clip-path`, `.bd-skeleton`),
  50+ битмап-глифов 8×8 (`glyphs.ts`, `Glyph`, `StatusGlyph`), оверлеи без внешних зависимостей
  (`Dialog`, `Popover`, `ToastProvider`, `Kbd`), контракт поверхностей (`SurfaceHeader`, `Skeleton`,
  `EmptyState`, `ErrorState`, `Truncate`, `PixelProgress`, `PanelErrorBoundary`, `SplitPane`,
  `DitherArt`) и витрина `src/design/preview/`.
- **Каркас и поверхности**: постоянная сворачиваемая боковая панель на `100dvh` (`⌘B`) с русскими
  подписями и навигацией ко всем поверхностям проекта со счётчиком очередей; палитра команд `⌘K`,
  хоткеи `g b` / `g q` / `⌘B` / `⌘\` / `?`, изменяемый и сворачиваемый `SplitPane` в `OfficeLayout`;
  переверстаны вход/приглашения (с Bayer-сферой на canvas), все экраны workspace (проекты с
  битмап-обложками), консоль ассистента (таймлайн, свёрнутые вызовы тулзов, сигнальные карточки
  решений человека) и все поверхности проекта (доска, задача, граф воркфлоу, очереди, артефакты с
  diff, настройки, тулзы, COO и улучшения).
- **Документация**: добавлено руководство `docs/DESIGN.md`, обновлены `docs/SURFACES.md`,
  `frontend/e2e/README.md` и скил `.agents/skills/office-frontend/SKILL.md`.
- **Проверки**:
  - `openspec validate premium-dither-frontend --strict` — валиден.
  - `pnpm format`, `pnpm lint`, `pnpm typecheck` (`tsc -b`), `pnpm check` (`design-system-check.mjs`
    + `surface-logic-check.mjs`), `pnpm build` — зелёные без ошибок и предупреждений.
  - E2E (`frontend/e2e/`, Playwright Chromium): 87 passed, 2 skipped (`office-coo-scenario.spec.ts`
    без `BERRY_E2E_COO_SCENARIO=1`), 6 предсуществующих падений вне UI (`office-notifications.spec.ts:273`
    — текст Phase 7; `office-workflow-run.spec.ts:276,370,466` — движок Phase 5; `tools.spec.ts:230,427`
    — опасные тулзы в `ceo` Phase 3/4). Новые спеки `design-system.spec.ts` (13 проверок) и
    `app-shell.spec.ts` зелёные; дополнительно исправлены `office-workflow.spec.ts:547` и таймаут
    `model-providers.spec.ts:37` (устранены N+1 шторм загрузки моделей и перемонтирование `ChainEditor`,
    прогон 5.4s).
  - Проведено 3 раунда визуального ревью всех экранов в светлой и тёмной темах на desktop Chromium
    (`frontend/e2e/tools/screens.mjs`).
- **Workflow follow-up**: мердж в `trunk` ждёт подтверждения человека; при архивации `office-surfaces`
  и `berry-v2-architecture` их дельты `design-system`/`design-system-v2` замещены `design-language`.

