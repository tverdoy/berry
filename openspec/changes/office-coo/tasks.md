# Tasks

## 1. Контракты, схема, события, права и конфигурация

- [ ] 1.1 Создать `backend/app/coo/contracts.py` со статусами IMP и находок, видами метрик и правил, уровнями серьёзности и кодами ошибок COO без импортов слоёв (D1, D7); проверить `uv run mypy app` и unit-тестом, что модуль не импортирует `app.agent`, `app.tools`, `app.identity`, `app.office` и `app.workflow`
- [ ] 1.2 Создать `backend/app/coo/models.py` и миграцию `0014_coo` (таблицы `coo_metric_buckets`, `coo_analyses`, `coo_findings`, `improvements`, столбец `tasks.imp_id`, частичные уникальные индексы по разделу «Модель данных» `design.md`) (D7, D9, D11); проверить `uv run alembic upgrade head`, `uv run alembic downgrade -1`, `uv run alembic check` и integration-тестом наличие таблиц, уникальность корзины метрик и запрет дубля находки
- [ ] 1.3 Добавить класс удержания `metrics` в `backend/app/events/registry.py` и `backend/app/events/retention.py`, миграцию `0015_event_retention_metrics` (расширение `CheckConstraint events_retention_class`) и настройку `BERRY_COO_EVENT_RETENTION_DAYS` (365) (D10); проверить `uv run alembic upgrade head`, `uv run alembic downgrade -1`, `uv run alembic check` и integration-тестом удаление событий класса `metrics` по своему сроку при сохранении событий классов `default` и `audit`
- [ ] 1.4 Создать `backend/app/coo/events.py` с типами событий COO (`coo.analysis_started`, `coo.analysis_finished`, `coo.finding_detected`, `imp.created`, `imp.decided`, `imp.converted`) с классами удержания по D16, зарегистрировать их и описать в `docs/EVENT_LOG.md`; проверить `tests/unit/test_events_registry.py`, `tests/unit/test_event_log_doc.py` и тестами отклонение payload с текстом IMP, названием задачи и значениями payload handoff
- [ ] 1.5 Добавить действия `coo.read`, `coo.run`, `imp.read`, `imp.triage` и области `coo:read`, `coo:write`, `imp:read`, `imp:write` в `backend/app/identity/policy.py`, обновить таблицу прав и области токенов в `docs/ACCESS.md` (D14); проверить `tests/unit/test_policy.py` и `tests/unit/test_access_doc.py`
- [ ] 1.6 Добавить настройки `BERRY_COO_ANALYSIS_INTERVAL_SECONDS`, `BERRY_COO_BASELINE_DAYS`, `BERRY_COO_MAX_LAG_EVENTS`, `BERRY_COO_MIN_SAMPLES`, `BERRY_COO_STUCK_TASK_SECONDS`, `BERRY_COO_STUCK_RUN_SECONDS`, `BERRY_COO_HUMAN_WAIT_FACTOR`, `BERRY_COO_REWORK_DELTA`, `BERRY_COO_COST_FACTOR`, `BERRY_COO_FAILURE_SHARE`, `BERRY_COO_MAX_FINDINGS_PER_IMP` и `BERRY_COO_IMP_TRIAGE_TIMEOUT_SECONDS` в `backend/app/core/config.py`, описать их в `docs/DEVELOPMENT.md` и `deploy/.env.example` (D5, D6, D8, D10, D11); проверить `tests/unit/test_config_validation.py` и `tests/unit/test_development_doc.py`
- [ ] 1.7 Добавить метрики `coo_analyses_total{result}`, `coo_findings_total{kind,severity}`, `coo_improvements_total{status}`, `coo_improvement_decision_seconds` и `coo_analysis_duration_seconds` и span `coo.analysis` в `backend/app/observability/metrics.py` и `backend/app/observability/tracing.py`, описать их в `docs/OPERATIONS.md` (D16); проверить `tests/unit/test_metrics_tools.py`, `tests/unit/test_operations_doc.py` и что `/metrics` отдаёт новые серии
- [ ] 1.8 Описать слой `app/coo`, направление зависимостей и границы с `app.events`, `app.office`, `app.workflow` и `app.agent` в `docs/ARCHITECTURE.md` (D1); проверить `uv run ruff check`, `uv run mypy app` и наличие раздела о слое COO в `docs/ARCHITECTURE.md`
- [ ] 1.9 Расширить списки таблиц в `backend/tests/conftest.py` и `Makefile` (`e2e-reset`); проверить `uv run pytest tests/unit -q` и `uv run alembic check`

## 2. Проекция метрик и чтение метрик

- [ ] 2.1 Реализовать `backend/app/coo/projection.py`: построение суточных корзин метрик из журнала по типам событий `workflow.attempt_finished`, `workflow.run_finished`, `task.step_finished`, `question.asked`, `question.answered`, `approval.requested`, `approval.approved`, `approval.denied` с гистограммами длительностей и счётчиками, с записью позиции в `projection_checkpoints` (D2, D3); проверить integration-тестами корзину прогона с rework и отказом, корзину ожидания человека и пересборку проекции с начала журнала с тем же результатом
- [ ] 2.2 Реализовать чтение метрик в `backend/app/coo/metrics.py`: агрегаты по окну и разрезу, перцентили p50 и p90 по гистограмме, публикация только закрытых окон, ответ с `consistency`, `lag_events` и `base_seq` (D3, D4); проверить integration-тестами p50 и p90, исключение текущего окна и пометку `eventual` при отставании проекции
- [ ] 2.3 Реализовать стоимость задачи в `backend/app/coo/metrics.py`: для задач с прогоном — `workflow.run_finished.spent_cost_usd`, для задач без прогона — сумма `agent_usage.cost` по сессиям ролей задачи (D2); проверить integration-тестами обе ветви и нулевую стоимость задачи без расхода
- [ ] 2.4 Реализовать маршрут `GET /projects/{project_id}/coo/metrics` с параметрами окна и разреза, правом `coo.read`, `authorize` до операции и 404 для чужого workspace (D15); проверить integration-тестами права всех ролей, 403 с событием отказа и область токена `coo:read`
- [ ] 2.5 Описать метрики, окна, перцентили и правило закрытых окон в новом `docs/COO.md`; проверить `tests/unit/test_coo_doc.py` и совпадение примера расчёта из документа с результатом проекции

## 3. Детекция застреваний и аномалий

- [ ] 3.1 Реализовать `backend/app/coo/detection.py`: правила застреваний — задача без прогресса дольше порога, прогон без событий, истёкший вопрос или подтверждение, попытка с истёкшим lease (D5); проверить integration-тестами каждое правило, отсутствие находки у активной задачи и срабатывание по порогу из настройки
- [ ] 3.2 Реализовать правила аномалий по базовому окну проекта: `cycle_time_outlier`, `rework_spike`, `human_wait_overrun`, `cost_overrun`, `failure_cluster` (D6); проверить unit-тестами расчёт базовых значений, перцентилей и порогов, integration-тестами срабатывание на данных выше порога и отсутствие срабатывания при недостатке выборки
- [ ] 3.3 Реализовать `backend/app/coo/findings.py`: запись находки с видом, серьёзностью, объектом, метрикой, наблюдаемым и базовым значением, порогом, доказательствами и признаком `tentative` при отставании проекции (D4, D6); проверить integration-тестами создание находки, запрет дубля по правилу и объекту и отсутствие текстов задачи и вопроса в находке
- [ ] 3.4 Реализовать маршрут `GET /projects/{project_id}/coo/findings` с фильтрами по виду, серьёзности и статусу и правом `coo.read` (D15); проверить integration-тестами фильтры, 404 для чужого проекта и область токена `coo:read`
- [ ] 3.5 Публиковать `coo.finding_detected` в той же транзакции, что и запись находки, с идентификаторами, видом, серьёзностью и числами (D16); проверить integration-тестами состав payload, отсутствие приватных текстов и отсутствие события при откате транзакции

## 4. IMP: сущность, доказательства, тулз и роль COO

- [ ] 4.1 Реализовать `backend/app/coo/improvements.py`: создание IMP со статусами `proposed`, `accepted`, `rejected`, `converted`, привязкой к находкам и доказательствам, состоящими только из идентификаторов, чисел, порогов, окна, `base_seq` и `consistency` (D7); проверить integration-тестами создание, отклонение доказательств с текстовыми полями, ошибки `invalid_findings` и `too_many_findings` и отсутствие в доказательствах текстов задач, вопросов и значений payload handoff
- [ ] 4.2 Реализовать сборку доказательств из находок и агрегатов: числа и ссылки формирует система, модель приносит только формулировку (D7, D13); проверить unit-тестами состав доказательств и integration-тестами, что подмена чисел моделью не попадает в доказательства
- [ ] 4.3 Реализовать тулз `imp_create` в `backend/app/coo/tools/`, добавить его в `backend/app/tools/catalog.py` с режимом по умолчанию `allowed` и без потребности в песочнице и подключить в `backend/app/tools/wiring.py` (D13); проверить `tests/unit/test_tools_catalog.py`, integration-тестами создание IMP из хода, ошибку `tool_not_found` у роли без тулза и `tool_disabled` при отключении политикой проекта
- [ ] 4.4 Добавить `imp_create` в набор роли `coo` в `backend/app/office/roles.py` и научить `backend/app/tools/registry.py` фильтровать реестр хода по набору роли для нового тулза (D12); проверить `tests/unit/test_tools_registry.py` и тестами, что у роли `coo` тулз есть в наборе, а у ролей без права — нет
- [ ] 4.5 Реализовать `backend/app/coo/analysis.py`: сбор агрегатов и находок, создание сессии роли `coo` и хода с контекстом из агрегатов без приватных текстов, без запуска хода при отсутствии находок (D12); проверить integration-тестами состав контекста, отсутствие текстов задач, вопросов, ответов и payload handoff и отсутствие хода без находок
- [ ] 4.6 Реализовать периодическую задачу `coo.analyze` и регистрацию её в `PERIODIC_JOBS` с интервалом из настройки и идемпотентностью по паре «проект и окно», а также ручной запуск через `POST /projects/{project_id}/coo/analysis` с правом `coo.run` (D11, D15); проверить `tests/integration/test_worker_recovery.py`, тестами повторный запуск без дубля анализа и находок и 403 без права `coo.run`

## 5. Триаж, превращение IMP в задачу и уведомление

- [ ] 5.1 Реализовать решение по IMP: `POST /improvements/{imp_id}/decision` с правом `imp.triage`, решением `accepted` или `rejected`, комментарием, 409 на повторном решении и событием `imp.decided` класса `audit` (D8, D16); проверить integration-тестами оба решения, 409, 403 без права, 404 для чужого workspace и истечение срока триажа без автоотклонения
- [ ] 5.2 Реализовать создание задачи из принятого IMP: `POST /improvements/{imp_id}/convert` с правами `imp.triage` и `task.create`, запись `tasks.imp_id`, связь `result_task_id`, статус `converted` и события `imp.converted` и `task.created` в одной транзакции (D9); проверить integration-тестами появление задачи на доске, ссылку на IMP в обе стороны, 409 для непринятого IMP и для повторной конвертации
- [ ] 5.3 Реализовать маршруты чтения IMP (`GET /improvements`, `GET /improvements/{imp_id}`, `GET /tasks/{task_id}/improvements`) с правом `imp.read` и составом карточки с доказательствами и находками (D15); проверить integration-тестами фильтры, порядок, 404 для чужого workspace и области токенов `imp:read`
- [ ] 5.4 Добавить вид уведомления `imp_proposed` в `backend/app/office/contracts.py` и `backend/app/office/notifications.py` с получателями — участниками проекта с правом `imp.triage` (D17); проверить integration-тестами состав получателей, отсутствие уведомления у участника без права и переход к карточке IMP

## 6. Frontend

- [ ] 6.1 Расширить типы API и клиентские права (`frontend/src/api/types.ts`, `frontend/src/app/permissions.ts`) объектами метрик, корзин, находок, анализов и IMP с доказательствами; проверить `pnpm typecheck`, `pnpm lint` и `pnpm format`
- [ ] 6.2 Реализовать поверхность метрик `frontend/src/surfaces/coo/`: окно, cycle time по типам нод, rework rate, время ожидания человека, стоимость задачи, причины провалов, пометка `consistency: eventual` и `lag_events` (D4); проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом состав дашборда
- [ ] 6.3 Реализовать список находок на поверхности COO с фильтрами по виду и серьёзности и признаком `tentative` при отставании проекции; проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом фильтры и признак `tentative`
- [ ] 6.4 Реализовать поверхность IMP `frontend/src/surfaces/improvements/`: список, карточка с доказательствами и находками, кнопки «принять» и «отклонить» по правам участника и комментарий решения; проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом решение по IMP
- [ ] 6.5 Реализовать действие «превратить в задачу» у принятого IMP и переход к созданной задаче на доске; проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом создание задачи и переход к ней
- [ ] 6.6 Добавить маршруты поверхностей COO и IMP и переход к карточке IMP из уведомления `imp_proposed`; проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом переход по уведомлению

## 7. Фиктивный провайдер, eval и e2e

- [ ] 7.1 Научить `backend/scripts/fake_provider.py` сценарию COO: агрегаты и находки в контексте хода и вызов `imp_create` с идентификаторами находок; проверить `tests/unit/test_fake_provider_scenario.py` и `tests/integration/test_fake_provider.py`
- [ ] 7.2 Дополнить eval-набор сценарием «анализ находит аномалию и заводит IMP с доказательствами»; проверить `make eval`
- [ ] 7.3 Добавить e2e-сценарий Phase 7 в `frontend/e2e/`: прогон с аномалией → находка на поверхности COO → IMP с доказательствами → решение человека → задача на доске со ссылкой на IMP; проверить `pnpm test:e2e` на dev-стеке

## 8. Сквозные проверки, ревью безопасности и документация

- [ ] 8.1 Прогнать весь набор проверок (`make lint`, `make test`, `make eval`, `uv run alembic check`, `openspec validate office-coo --strict`, `openspec validate --specs --strict`) и устранить расхождения
- [ ] 8.2 Провести ревью безопасности Phase 7 (доказательства IMP и находки без приватных текстов и секретов; тексты задач, вопросов, ответов, payload handoff и содержимое планов вне событий, метрик, логов и спанов; границы workspace в маршрутах метрик, находок, анализа и IMP; права и области personal access token), пополнить чеклист `docs/SECURITY.md` со ссылками на тесты и проверить `tests/unit/test_security_doc.py`
- [ ] 8.3 Синхронизировать `memory-bank/activeContext.md` и `memory-bank/progress.md` с результатом Phase 7, обновить `docs/EVENT_LOG.md`, `docs/ACCESS.md`, `docs/OPERATIONS.md`, `docs/DEVELOPMENT.md`, `docs/ARCHITECTURE.md` и `docs/OFFICE.md` и проверить, что сценарий из `docs/COO.md` воспроизводится на чистой установке

## Workflow follow-up

- Реализация начинается после архивации change `office-workflow-engine`: сверить допущения A1–A12 с финальным текстом спек и событий Phase 4 и Phase 5.
- После ревью человека и зелёного CI заархивировать `office-coo` и проверить результат архивации.
- Создать change для Phase 8 (hardening) по `docs/ROADMAP.md`.
