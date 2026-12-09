# Tasks

## 1. Контракты, схема, события, права и конфигурация

- [x] 1.1 Создать `backend/app/workflow/contracts.py` со статусами прогона и попытки, исходами, кодами ошибок workflow и набором повторяемых кодов отказа (D1, D13); проверить `uv run mypy app` и unit-тестом состав наборов и отсутствие импортов `app.agent`, `app.tools` и `app.identity`
- [x] 1.2 Создать `backend/app/workflow/models.py` и миграцию `0012_workflow` (таблицы `workflow_plans`, `workflow_versions`, `workflow_runs`, `node_attempts`, столбец `task_steps.attempt_id`, частичные уникальные индексы по разделу «Модель данных» `design.md`); проверить `uv run alembic upgrade head`, `uv run alembic downgrade -1` дважды, `uv run alembic check` и integration-тестом наличие таблиц, запрет второго активного прогона и второй активной попытки
- [x] 1.3 Создать миграцию `0013_approvals_plan_change` (столбец `approvals.plan_version_id`, вид `plan_change`); проверить `uv run alembic upgrade head`, `uv run alembic downgrade -1`, `uv run alembic check` и integration-тестом сохранение существующих подтверждений с их статусами
- [x] 1.4 Создать `backend/app/workflow/events.py` с типами событий workflow (D14), зарегистрировать их и описать в `docs/EVENT_LOG.md`; проверить `tests/unit/test_events_registry.py`, `tests/unit/test_event_log_doc.py` и тестами отклонение payload с содержимым нод, payload попытки и описанием изменений плана
- [x] 1.5 Добавить действия `workflow.read`, `workflow.write` и области `workflows:read`, `workflows:write` в `backend/app/identity/policy.py`, обновить таблицу прав и список событий аудита в `docs/ACCESS.md`; проверить `tests/unit/test_policy.py` и `tests/unit/test_access_doc.py`
- [x] 1.6 Добавить настройки `BERRY_WORKFLOW_BUDGET_COST_USD`, `BERRY_WORKFLOW_BUDGET_TOKENS`, `BERRY_WORKFLOW_MAX_ITERATIONS`, `BERRY_WORKFLOW_MAX_REWORK`, `BERRY_WORKFLOW_MAX_NODES`, `BERRY_WORKFLOW_NODE_TIMEOUT_SECONDS`, `BERRY_WORKFLOW_LEASE_SECONDS`, `BERRY_WORKFLOW_HEARTBEAT_SECONDS`, `BERRY_WORKFLOW_MAX_ATTEMPTS`, `BERRY_WORKFLOW_BREAKER_THRESHOLD` и `BERRY_WORKFLOW_PLAN_APPROVAL_TIMEOUT_SECONDS` в `backend/app/core/config.py`, описать их в `docs/DEVELOPMENT.md` и `deploy/.env.example`; проверить `tests/unit/test_config_validation.py` и `tests/unit/test_development_doc.py`
- [x] 1.7 Добавить метрики workflow и span `workflow.node` в `backend/app/observability/metrics.py` и `backend/app/observability/tracing.py`, описать их в `docs/OPERATIONS.md`; проверить `tests/unit/test_metrics_tools.py`, `tests/unit/test_operations_doc.py` и что `/metrics` отдаёт новые серии
- [x] 1.8 Описать слой `app/workflow`, направление зависимостей и границы с `app.office`, `app.agent` и `app.tools` в `docs/ARCHITECTURE.md` (D1); проверить `uv run ruff check`, `uv run mypy app` и наличие раздела о слое движка в `docs/ARCHITECTURE.md`
- [x] 1.9 Расширить списки таблиц в `backend/tests/conftest.py` и `Makefile` (`e2e-reset`); проверить `uv run pytest tests/unit -q` и `uv run alembic check`

## 2. Планы, каталог нод и валидация

- [x] 2.1 Создать `backend/app/workflow/catalog.py` с четырьмя типами нод, их параметрами и pydantic-схемами плана (D3); проверить unit-тестами состав каталога, уникальность ключей и получение JSON Schema плана
- [x] 2.2 Реализовать `backend/app/workflow/validation.py`: проверки уникальности ключей, рёбер, стартовой ноды, достижимости `human_approval`, циклов без `rework` и `human_reject`, размера плана и лимитов (D4); проверить unit-тестами каждую проблему валидации и валидный план
- [x] 2.3 Реализовать `backend/app/workflow/plans.py`: план задачи, версии, статусы версий, сохранение только валидной версии и чтение плана с историей версий; описать раздел в `docs/WORKFLOW.md`; проверить integration-тестами первую версию, отказ для невалидного плана, неизменяемость версии и 404 для задачи чужого workspace
- [x] 2.4 Реализовать тулз `workflow_plan` в `backend/app/workflow/tools/`, добавить его в `backend/app/tools/catalog.py` и набор роли `team_lead`, подключить в `backend/app/tools/wiring.py`; описать в `docs/TOOLS.md`; проверить `tests/unit/test_tools_catalog.py`, integration-тестами сохранение плана, ошибку `invalid_plan` со списком проблем, `tool_not_found` у роли без тулза и `tool_disabled` при отключении политикой проекта
- [x] 2.5 Реализовать переход версии в `pending_approval` при активном прогоне и создание подтверждения вида `plan_change` с уведомлением участникам (D7); проверить integration-тестами статус версии, состав подтверждения и уведомление
- [x] 2.6 Реализовать решение по подтверждению версии: `active` и `superseded` при подтверждении, `rejected` при отклонении и истечении срока, 409 для повторного решения (D7); проверить integration-тестами оба решения, истечение срока и повторное решение
- [x] 2.7 Реализовать маршруты плана (`GET /tasks/{task_id}/workflow`, `POST /tasks/{task_id}/workflow/versions`) с `authorize` до операции, CSRF и `TransactionalRoute`; проверить integration-тестами права всех ролей, 403 с событием отказа, 404 для чужого workspace и области токенов

## 3. Прогоны и выбор следующей ноды

- [x] 3.1 Реализовать `backend/app/workflow/runs.py`: создание прогона на активной версии, статусы, запрет второго активного прогона, ошибку `plan_not_found` и чтение прогона; описать раздел в `docs/WORKFLOW.md`; проверить integration-тестами запуск прогона, второй прогон, отсутствие плана и 404 для чужого workspace
- [x] 3.2 Реализовать выбор следующей ноды по исходу попытки с идемпотентностью и отказом `no_route` (D4, D10); проверить integration-тестами переход по каждому условию, `no_route` с блокировкой задачи и уведомлением и повторный сигнал
- [x] 3.3 Реализовать ожидание человека в прогоне: `waiting_human` у прогона и попытки, `awaiting_acceptance` и `blocked_on_human` у задачи, возврат в `running` по ответу или решению (D9); проверить integration-тестами переходы статусов для нод `question` и `human_approval`
- [x] 3.4 Реализовать завершение прогона: `completed` и `done` при принятой приёмке, `human_reject` при отклонении и уведомление участникам; проверить integration-тестами принятие, отклонение с ребром `human_reject` и отклонение без ребра
- [x] 3.5 Реализовать отмену прогона вместе с задачей: отмена попытки, запрос отмены хода, остановка песочницы и отмена ожидающих вопросов и подтверждений (D10); проверить integration-тестами отмену с активной попыткой, отмену в ожидании человека и 409 для завершённого прогона
- [x] 3.6 Реализовать перезапуск прогона с ноды остановки, с тем же входным payload и сохранённым расходом (D12); проверить integration-тестами перезапуск с ноды, сохранение расхода и 409 для активного прогона
- [x] 3.7 Реализовать маршруты прогона (`GET /tasks/{task_id}/workflow/run`, `POST /tasks/{task_id}/workflow/restart`, `PUT /tasks/{task_id}/workflow/budget`) с правами `workflow.read` и `workflow.write`; проверить integration-тестами права, 403 с событием отказа, 404 для чужого workspace и области токенов

## 4. Попытки нод: lease, heartbeat, timeout и ретраи

- [x] 4.1 Реализовать `backend/app/workflow/attempts.py`: создание попытки с номером и входным payload, запрет второй активной попытки, события начала и завершения; проверить integration-тестами создание, вторую активную попытку и состав событий без payload
- [x] 4.2 Реализовать шаг как попытку ноды: создание шага задачи с ролью ноды и ссылкой на попытку, сессия вида `role`, ход без постановки в очередь и контекст попытки в системном промпте (D8); проверить integration-тестами состав шага, чистый контекст сессии и повторную попытку с новым шагом
- [x] 4.3 Реализовать lease и heartbeat попытки: выдача под `SELECT ... FOR UPDATE SKIP LOCKED`, продление, освобождение и `executor_lost` при истёкшем lease (D8); проверить integration-тестами выдачу, продление и потерю lease
- [x] 4.4 Реализовать timeout попытки: срок ноды, код `node_timeout`, запрос отмены хода и остановка песочницы; проверить integration-тестами истечение срока и завершение раньше срока
- [x] 4.5 Реализовать ретраи попытки по набору повторяемых кодов и `max_attempts` ноды (D13); проверить unit-тестом набор кодов и integration-тестами повторяемый отказ, лимит попыток и неповторяемый отказ
- [x] 4.6 Реализовать идемпотентность создания и завершения попытки; проверить integration-тестами повторное создание и повторное завершение без второго события

## 5. Движок в воркере

- [x] 5.1 Добавить в `backend/app/agent/turns.py` создание хода шага без постановки в очередь по образцу `start_child_turn` (D8); проверить integration-тестом, что ход создаётся в `queued` без задачи очереди и исполняется переданным исполнителем
- [x] 5.2 Реализовать задачу `workflow.node` в `backend/app/workflow/engine.py`: взятие попытки под lease, сборка `turn_wiring`, исполнение хода через `execute_turn`, heartbeat попытки и завершение попытки по итогу хода (D8); проверить integration-тестом сквозной ход попытки с тулзами роли
- [x] 5.3 Реализовать задачу `workflow.advance`: завершение попыток с завершённым ходом, ретраи, выбор ребра, создание следующей попытки и постановка `workflow.node` под блокировкой прогона (D10); проверить integration-тестами продвижение по ребру, повторный сигнал и гонку двух сигналов
- [x] 5.4 Реализовать ноды без модели: `gate` с проверками `artifact_exists` и `artifact_count_min`, `question` и `human_approval` с записью и ожиданием без lease (D9); проверить integration-тестами исходы gate, вопрос и приёмку без слота воркера
- [x] 5.5 Подключить сигналы к движку: завершение шага задачи с активным прогоном, ответ на вопрос, решение по подтверждению и подтверждение версии плана ставят `workflow.advance` (D10); проверить integration-тестами каждый сигнал и отсутствие задачи для задачи без прогона
- [x] 5.6 Реализовать периодическую задачу `workflow.recover` и зарегистрировать её в `PERIODIC_JOBS` (D11); описать в `docs/OPERATIONS.md`; проверить `tests/integration/test_worker_recovery.py` и тестами потерю исполнителя, завершённый ход, завершённую попытку и потерянный сигнал
- [x] 5.7 Научить `office.recover` пропускать шаги активного прогона (D1); проверить integration-тестом, что состояние шага и задачи не меняется

## 6. Handoff по плану, роли и реестр

- [x] 6.1 Реализовать handoff по плану в `backend/app/workflow/tools/`: проверку ребра по исходу и роли, запись исхода и payload в попытку, коды `handoff_not_in_plan` и `outcome_required` и сохранение кода в записи вызова (D5); описать в `docs/OFFICE.md` и `docs/TOOLS.md`; проверить integration-тестами каждый код ошибки и отсутствие значений payload в событии
- [x] 6.2 Определить исход попытки ноды `agent`: по handoff, `no_handoff` без handoff и код хода при отказе (D4); проверить integration-тестами все три случая
- [x] 6.3 Скрыть `request_acceptance` в прогоне и добавить `workflow_plan` в набор `team_lead` в `backend/app/office/roles.py` и `backend/app/tools/wiring.py` (D6); проверить `tests/unit/test_tools_registry.py`, `tests/integration/test_tools_wiring.py` и тестом ошибку `tool_not_found` для `request_acceptance` в прогоне
- [x] 6.4 Реализовать ноду `human_approval`: подтверждение вида `task_acceptance` с описанием результата из входного payload и артефактов задачи (D6); проверить integration-тестами состав подтверждения, уведомление и переход статусов задачи

## 7. Бюджеты, лимиты и circuit breaker

- [x] 7.1 Реализовать `backend/app/workflow/budgets.py`: расход прогона по записям `agent_usage` ходов попыток, лимиты из настроек и плана и проверку перед созданием попытки (D12); описать раздел в `docs/WORKFLOW.md`; проверить integration-тестами расчёт расхода, ход без расхода и бюджет по настройкам и плану
- [x] 7.2 Реализовать остановку прогона при исчерпании бюджета: код `budget_exhausted`, `blocked` у задачи, уведомление, событие и метрику (D12); проверить integration-тестами исчерпание по стоимости и по токенам и отсутствие новой попытки
- [x] 7.3 Реализовать изменение бюджета человеком с событием `workflow.budget_changed` и сохранением накопленного расхода (D12); проверить integration-тестами повышение, лимит ниже расхода и 403 без права
- [x] 7.4 Реализовать лимиты итераций и rework с кодами `iteration_limit_reached` и `rework_limit_reached` (D12); проверить integration-тестами оба лимита и переход при недостигнутых лимитах
- [x] 7.5 Реализовать circuit breaker по одинаковому коду отказа подряд с кодом `circuit_breaker_open` (D12); проверить integration-тестами порог, смену кода и сброс после успеха

## 8. Frontend

- [x] 8.1 Расширить типы API и клиентские права (`frontend/src/api/types.ts`, `frontend/src/app/permissions.ts`) объектами плана, версии, прогона, попытки и бюджета; проверить `pnpm typecheck`, `pnpm lint` и `pnpm format`
- [x] 8.2 Реализовать блок плана на поверхности задачи `frontend/src/surfaces/task/`: активную версию, ноды, рёбра, лимиты, историю версий и состояние «плана нет»; проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом состав блока
- [x] 8.3 Реализовать блок прогона: статус, текущую ноду, счётчики, расход, список попыток и кнопки перезапуска и изменения бюджета по правам участника; проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом перезапуск и изменение бюджета
- [x] 8.4 Реализовать карточку подтверждения версии плана в ассистенте и на поверхности задачи по событию потока `approval_resolved`; проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом решение по версии
- [x] 8.5 Показывать карточку подтверждения версии в очереди подтверждений по фильтру вида `plan_change`; проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом фильтр очереди

## 9. Фиктивный провайдер, eval и e2e

- [x] 9.1 Научить `backend/scripts/fake_provider.py` сценариям планирования Team Lead и handoff с исходом; проверить `tests/unit/test_fake_provider_scenario.py` и `tests/integration/test_fake_provider.py`
- [x] 9.2 Дополнить eval-набор сценариями: план analyst → developer → tester → human approve, rework и отказ с ретраем; проверить `make eval`
- [x] 9.3 Добавить e2e-сценарий Phase 5 в `frontend/e2e/` (задача от CEO до приёмки, rework, потеря исполнителя, исчерпание бюджета) и проверить `pnpm test:e2e` на dev-стеке

## 10. Сквозные проверки

- [x] 10.1 Прогнать весь набор проверок (`make lint`, `make test`, `make eval`, `uv run alembic check`, `openspec validate office-workflow-engine --strict`, `openspec validate --specs --strict`) и устранить расхождения
- [x] 10.2 Провести ревью безопасности Phase 5 (содержимое планов, payload попыток и описания изменений вне событий, логов, метрик и спанов; права и области токенов; границы workspace в маршрутах планов и прогонов), пополнить чеклист `docs/SECURITY.md` со ссылками на тесты и проверить `tests/unit/test_security_doc.py`
- [x] 10.3 Синхронизировать `memory-bank/activeContext.md` и `memory-bank/progress.md` с результатом Phase 5 и проверить, что сценарий из `docs/WORKFLOW.md` воспроизводится на чистой установке

## Уточнения реализации

- Ревью безопасности Phase 5 (задача 10.2) дало вердикт FAIL без утечек; находки устранены: счётчики бюджета в событиях (Н-1), span попытки ноды (Н-2), чеклист `docs/SECURITY.md` (Н-3, пункты 117–124), 404 для подтверждения смены версии чужого workspace (З-1), тест отсутствия содержимого плана и payload в событиях, метриках, логах и спанах (З-2).
- Редакция секретов: `tokens` и `spent_tokens` добавлены в `TOKEN_COUNTER_KEYS` — лимит и накопленный расход прогона остаются в событиях `workflow.budget_changed`, `workflow.budget_exhausted` и `workflow.run_finished`; имена `token`, `access_token` и `refresh_token` по-прежнему маскируются.
- Спан `workflow.node` создаёт задача `workflow.node` вокруг исполнения хода; в атрибутах только тип ноды, её ключ и номер попытки.
- Сквозные проверки (задача 10.1) на Windows: `ruff check`, `ruff format --check`, `mypy app tests --platform linux`, `alembic check`, `openspec validate office-workflow-engine --strict`, `openspec validate --specs --strict`, `pnpm typecheck`, `pnpm lint` и prettier — чисто; полный прогон `pytest tests/unit tests/integration` — 1531 passed, 40 failed, 5 skipped; eval — 19 из 20. Все 40 падений — POSIX-only проверки Phase 3 (песочница, файловые тулзы, MCP stdio) и дефолты песочницы, перекрытые локальным `.env` (`BERRY_SANDBOX_ROOT`, `BERRY_SANDBOX_HOST_ROOT`); падений Phase 5 нет. `make lint` на Windows требует `--platform linux` (предложена правка `Makefile`).

- Миграция `0014_approvals_plan_run`: столбец `approvals.run_id`, необязательные `session_id` и `turn_id` у вида `plan_change`, ограничения `approvals_session_required` и `approvals_plan_change_links`.
- Поля событий: `run_id` в `workflow.run_started`, `workflow.run_finished` и `workflow.run_cancelled`; `attempt_number` вместо `attempt` в `workflow.attempt_started` и `workflow.attempt_finished`; `project_id`, `run_id` и `plan_version_id` в событиях `approval.*`.
- Общий маршрут подтверждений (`GET /approvals`, `POST /approvals/{approval_id}/decide`) должен отдавать и принимать решения по подтверждениям вида `plan_change` без сессии — задачи 2.6 и 2.7.
- `office.recover` определяет шаги попыток активного прогона по таблицам `node_attempts` и `workflow_runs` (условие `finished_at IS NULL`), не импортируя `app.workflow` (D1).
- Тулз `workflow_plan` работает только в шаге задачи; уведомление о подтверждении версии плана — существующего вида `acceptance_requested` (получатели — участники с правом `approval.decide`), новый вид уведомления не вводился.
- Расход прогона включает прежние прогоны той же задачи; перезапуск наследует лимиты прежнего прогона и накопленный расход. Формат `run.limits` — всегда четыре ключа (`cost_usd`, `tokens`, `max_iterations`, `max_rework`), `null` означает отсутствие лимита.
- Порядок проверок в `advance_run`: лимиты итераций и rework, затем circuit breaker, затем бюджет, затем ребро (`no_route`). `iterations` растёт при создании попытки, `rework_count` — при переходах по рёбрам `rework` и `human_reject`.
- `change_budget` работает и на остановленном прогоне: сценарий «Продолжение после исчерпания» — участник повышает бюджет и перезапускает прогон.
- Отмена прогона не меняет статус задачи: задачу отменяет `office.cancel_task`, а `runs.cancel_run` он вызывает через задачу очереди (связка — задача 3.5, волна 2).
- В теле `PUT /tasks/{task_id}/workflow/budget` ключ означает «применить», отсутствующий ключ — «не менять», а явный `null` — «снять лимит»: снятый лимит хранится в `run.limits` как `None` и настройкой не подставляется.
- Сигналы офиса: модуль `app/office/workflow_signals.py` ставит `workflow.advance` при завершении шага, ответе на вопрос, решении по подтверждению и решении по версии плана; активный прогон определяется по таблицам без импорта `app.workflow` (D1). Отмена задачи ставит `workflow.cancel_run` с тем же payload, обработчик регистрируется в `app/workflow/engine.py`.
- `workflow.recover` — периодическая задача раз в 30 секунд: истёкший lease и срок попытки, попытки с завершённым ходом, прогоны без активной попытки и без задачи продвижения, истёкшие вопросы и подтверждения.
- Первую попытку прогона создаёт движок: `create_run` и `restart_run` ставят `workflow.advance`. Задачи очереди: `workflow.node` с payload `{"attempt_id"}` в очереди `agent` (`max_attempts=1`) и `workflow.advance` с payload `{"run_id", "task_id"}` в очереди `default` (`max_attempts=3`); `workflow.advance` идемпотентна и работает под блокировкой строки прогона.
- Handoff в прогоне пишет в попытку нормализованный payload по контракту получателя; `HANDOFF_SPEC` получил необязательный аргумент `outcome` (`success`, `rework`, `failure`), вне прогона офисный handoff его игнорирует.
- Принятая приёмка без исходящих рёбер завершает прогон (`completed`, задача `done`); отказ без ребра `human_reject` даёт прогону `failed` с кодом `no_route`.
- Handoff в прогоне разрешён в ноду без модели (`human_approval`, `gate`, `question`): роль получателя у такой ноды не проверяется, переход определяет ребро плана, а payload сохраняется как переданный объект. У ноды `agent` правила прежние: роль и контракт получателя обязательны. Без этого нода агента не могла передать задачу на приёмку и критерий фазы «задача доходит до приёмки» был недостижим (правка требования «Handoff по плану» дельты `handoff` и D5).
- Первая версия плана запускает прогон: `runs.start_run_for_version` вызывают тулз `workflow_plan` и маршрут `POST /tasks/{task_id}/workflow/versions`; поздние версии прогона не запускают, остановленный прогон перезапускает участник. Первую попытку движок создаёт, когда шаг планирования завершён: пока у задачи есть активный шаг, попытка не создаётся (office-runner).
- e2e-сценарии задач 8.2–8.5 подменяют маршруты workflow и проверяют интерфейс блоков и карточек; работу движка проверяет сценарий задачи 9.3 на реальном стеке.
- Фиктивный провайдер (9.1): сценарий `fake-office-workflow-plan` отдаёт тулзу `workflow_plan` план e2e (ноды `dev` → `review` → `fix` → `approve`, ребро `rework` из `review` в `fix`); сценарии handoff с исходом — `fake-office-handoff-tester-success` (developer → tester, `success`) и `fake-office-handoff-developer-rework` (tester → developer, `rework`). Eval-набор использует свой план через метку `[office:workflow_plan {json}]`, поэтому план e2e не меняется.
- e2e-сценарий 9.3 (`frontend/e2e/office-workflow-run.spec.ts`) прогнан на чистой установке: три сценария зелёные (задача от CEO до приёмки с доработкой по ребру `rework`, потеря исполнителя с восстановлением через `workflow.recover`, исчерпание бюджета с продолжением). Остальные офисные спеки на чистой установке тоже зелёные (22 теста). Полный `pnpm test:e2e` на Windows не проходит: `tools.spec.ts` требует фиктивные git-хост и MCP-сервер, а тулзы песочницы POSIX-only — набор выполняется в CI на ubuntu-latest.
- Спека 9.3 управляет воркером сама: в режиме `process` на той же БД не должно быть другого воркера, иначе чужой воркер продлевает lease и потеря исполнителя не наступает; остальным офисным спекам нужен уже работающий воркер стека.
- `make eval` на Windows: 19 из 20 сценариев, включая три новых workflow-сценария. Не проходит `tool_call_runs_in_sandbox_and_is_recorded`: тулзы песочницы опираются на POSIX-only `os.O_NOFOLLOW`/`dir_fd` — в CI на ubuntu-latest сценарий выполняется. Playwright переиспользует уже запущенный dev-сервер (`reuseExistingServer`), поэтому прогон на чужом порту 5173 молча берёт фронтенд другого дерева — для worktree нужен свой сервер и `BERRY_E2E_BASE_URL`.

## Workflow follow-up

- Реализация начинается после архивации change `office-core`: сверить MODIFIED-блоки дельт `handoff`, `office-runner`, `office-roles` и `approvals` с финальным текстом главных спек.
- После ревью человека и зелёного CI заархивировать `office-workflow-engine` и проверить результат архивации.
- Создать change для Phase 6 (surfaces) на основе `docs/ROADMAP.md`.
