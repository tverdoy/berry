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

