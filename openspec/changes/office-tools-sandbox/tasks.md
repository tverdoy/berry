# Tasks

## 1. Контракты, схема, события, права и конфигурация

- [x] 1.1 Создать `backend/app/tools/contracts.py` с протоколами и структурами из `design.md` (реестр, исполнитель, встроенный тулз, контекст и результат вызова, песочница, драйвер, git, MCP, саб-агент, ошибки слоя) и заменить шов `backend/app/agent/tools.py`; проверить `uv run mypy app` и unit-тестом, что пустой реестр даёт пустые описания и `call_model` не передаёт тулзы модели
- [x] 1.2 Создать модели `backend/app/tools/models.py` и миграции `0008_tool_sandbox` и `0009_mcp` (таблицы, ограничения, индексы и изменения `agent_sessions`, `agent_usage`, `agent_stream_events` по разделу «Модель данных» `design.md`); проверить `alembic upgrade head`, `alembic downgrade -1` дважды, `alembic check` и тестом наличие таблиц и новых столбцов
- [x] 1.3 Зарегистрировать типы событий Phase 3 в `backend/app/tools/events.py` (классы хранения, payload без аргументов, результатов и секретов) и регистрацию в `backend/app/tools/__init__.py`; проверить тестами валидную публикацию, отклонение невалидного payload, отсутствие дубля и прохождение `tests/unit/test_events_registry.py`
- [x] 1.4 Добавить действия `tool.read`, `tool.manage`, `approval.read`, `approval.decide`, `repository.manage`, `mcp.read`, `mcp.manage` и их области в `backend/app/identity/policy.py`, обновить таблицу прав и список событий аудита в `docs/ACCESS.md`; проверить `tests/unit/test_policy.py` и `tests/unit/test_access_doc.py`
- [x] 1.5 Добавить настройки `BERRY_AGENT_MAX_TOOL_ITERATIONS`, `BERRY_AGENT_APPROVAL_TIMEOUT_SECONDS`, `BERRY_AGENT_APPROVAL_POLL_SECONDS`, `BERRY_AGENT_SUBAGENT_MAX_ITERATIONS`, `BERRY_TOOL_RESULT_MAX_BYTES`, `BERRY_SANDBOX_*`, `BERRY_GIT_*`, `BERRY_MCP_*` в `backend/app/core/config.py` с запретом локальных репозиториев в production, описать их в `docs/DEVELOPMENT.md` и `deploy/.env.example`; проверить `tests/unit/test_config_validation.py` и `tests/unit/test_development_doc.py`
- [x] 1.6 Добавить метрики тулзов, approval, песочницы, MCP, саб-агентов и PR в `backend/app/observability/metrics.py`, описать их в `docs/OPERATIONS.md`; проверить тестом, что `/metrics` отдаёт новые серии
- [x] 1.7 Создать временные заглушки маршрутов (заменяются задачами 2.7, 3.7 и 4.4 до завершения change) `tools.py`, `approvals.py`, `repositories.py`, `mcp_servers.py` в `backend/app/api/routes/` и подключить их в `backend/app/main.py`, расширить списки таблиц в `backend/tests/conftest.py` и `Makefile` (`e2e-reset`), добавить новые типы событий потока в `backend/app/agent/stream.py` и константы в `backend/app/agent/models.py`; проверить `uv run pytest tests/unit -q` и `uv run alembic check`

## 2. Каталог тулзов, политика, approval и исполнение

- [x] 2.1 Написать дельта-спеку `specs/tool-registry/spec.md` (каталог, политика проекта, исполнение вызова, запись вызовов, события потока, наблюдаемость, экран настроек проекта) по `design.md` D2, D3, D10–D12, D15; проверить `openspec validate office-tools-sandbox --strict`
- [x] 2.2 Написать дельта-спеку `specs/tool-approvals/spec.md` (запрос, решение, срок ожидания, список, содержимое запроса) по `design.md` D4; проверить `openspec validate office-tools-sandbox --strict`
- [x] 2.3 Реализовать каталог встроенных тулзов `backend/app/tools/catalog.py` (спецификации и JSON-схемы всех встроенных тулзов) и сервис политики `backend/app/tools/policy.py` (эффективный режим, запрет `allowed` для обязательных — `shell_exec`, `git_push`, `git_open_pr` и тулзов MCP, событие `tool.policy_updated`); проверить unit-тестами режимы по умолчанию, переопределение проекта и отказ для каждого обязательного тулза, включая MCP
- [x] 2.4 Реализовать сборку реестра хода `backend/app/tools/registry.py` и файловые тулзы `fs_read`, `fs_list`, `fs_search`, `fs_write` в `backend/app/tools/builtin/fs.py` с конфайнментом путей; проверить unit-тестами границы рабочей копии, символические ссылки, лимиты размера и ошибки
- [x] 2.5 Реализовать сервис approval `backend/app/tools/approvals.py` (создание запроса, решение, идемпотентность, истечение срока, отмена) и ожидание решения в исполнителе; проверить integration-тестами подтверждение, отклонение, таймаут, отмену хода, отсутствие исполнения тулза без решения (pending, deny, timeout) и отсутствие аргументов в событиях
- [x] 2.6 Реализовать исполнитель вызовов `backend/app/tools/executor.py` (запись `agent_tool_calls`, статусы, события event log и потока, редакция секретов и обрезка результата, ошибки `tool_not_found`, `tool_disabled`, `invalid_arguments`, `approval_denied`, перевод открытых вызовов в `cancelled` при завершении хода, вызов встроенных тулзов и привязок MCP); проверить integration-тестами успешный вызов, ошибку тулза, неизвестный тулз, отключённый тулз, порядок `seq`, редакцию секретов и терминальный статус при прерывании хода
- [x] 2.7 Реализовать маршруты `backend/app/api/routes/tools.py` и `backend/app/api/routes/approvals.py` (тонкие обработчики, `authorize` до операции, CSRF); проверить integration-тестами права ролей, 404 для чужого workspace, 400 и 409, идемпотентность решения

## 3. Песочница и интеграция с git

- [x] 3.1 Написать дельта-спеку `specs/sandbox/spec.md` (песочница на ход, изоляция, рабочая копия, файловые операции, команды, секреты, git-метаданные, очистка, наблюдаемость) по `design.md` D5, D6, D17, D18; проверить `openspec validate office-tools-sandbox --strict`
- [x] 3.2 Написать дельта-спеку `specs/git-delivery/spec.md` (настройки репозитория, коммит, публикация ветки, PR, чтение состояния git) по `design.md` D6, D7; проверить `openspec validate office-tools-sandbox --strict`
- [x] 3.3 Реализовать драйвер песочницы `backend/app/tools/sandbox/driver.py` (CLI `docker`: запуск с флагами изоляции, `exec` с таймаутом и обрезкой вывода, долгоживущий процесс, остановка) и конфайнмент путей `backend/app/tools/sandbox/paths.py`; проверить unit-тестами состав аргументов (включая метки `berry.sandbox` и `berry.run_id`), обрезку вывода, редакцию секретов, таймаут и ошибки демона
- [x] 3.4 Реализовать git-операции хоста `backend/app/tools/sandbox/git.py` (зеркало, рабочая копия на ветку, проверка `.git`, коммит, публикация с токеном через окружение, запрет перезаписи базовой ветки) и менеджер песочницы `backend/app/tools/sandbox/manager.py` (ленивое создание, остановка, события); проверить integration-тестами на локальном bare-репозитории: рабочая копия, коммит, публикация, отказ при подмене `.git`, отказ при перезаписи базы
- [x] 3.5 Реализовать тулзы `shell_exec`, `git_status`, `git_diff`, `git_log`, `git_commit`, `git_push`, `git_open_pr` в `backend/app/tools/builtin/shell.py` и `backend/app/tools/builtin/git.py` и сервис `backend/app/tools/git/service.py`; проверить integration-тестами с фиктивным драйвером: команда, ненулевой код, таймаут, коммит, публикация и PR через фиктивного провайдера
- [x] 3.6 Реализовать провайдера git `backend/app/tools/git/providers.py` (GitHub REST, настраиваемый базовый адрес), настройки репозитория `backend/app/tools/git/repositories.py` (шифрование токена, маска, события аудита) и запись PR `backend/app/tools/git/pull_requests.py`; проверить тестами шифрование, маску, отсутствие токена в ответах, логах и событиях, отказ для адреса со встроенными креденшелами, ошибку провайдера
- [x] 3.7 Реализовать маршруты `backend/app/api/routes/repositories.py` (настройки репозитория и список PR); проверить integration-тестами права ролей, 404, отсутствие токена в ответе и прохождение скан-теста CSRF
- [x] 3.8 Реализовать уборку песочниц `backend/app/tools/sandbox/cleanup.py` (осиротевшие контейнеры и рабочие копии, перевод записи в `stopped` с кодом `orphaned`), зарегистрировать периодическую задачу `sandbox.cleanup` в `backend/app/worker/handlers.py` и `backend/app/worker/queue.py`; проверить тестом на осиротевшую запись и контейнер
- [x] 3.9 Добавить тест на реальном Docker (образ `alpine:3.20`, пропуск при недоступном демоне): запуск, команда, отсутствие сети, git-метаданные только на чтение, остановка; проверить `BERRY_TEST_DOCKER=1 uv run pytest tests/integration/test_sandbox_docker.py`

## 4. MCP

- [x] 4.1 Написать дельта-спеку `specs/mcp/spec.md` (реестр серверов, обнаружение тулзов, вызов, stdio в песочнице, защита адреса, approval, проверка подключения, события) по `design.md` D8; проверить `openspec validate office-tools-sandbox --strict`
- [x] 4.2 Реализовать JSON-RPC-клиент `backend/app/tools/mcp/client.py` (HTTP: `initialize`, `notifications/initialized`, `tools/list`, `tools/call`, `Mcp-Session-Id`, ответы JSON и SSE; stdio: построчный обмен через процесс песочницы) и приведение результата к тексту с обрезкой; проверить unit-тестами на подменённом транспорте и фиктивном процессе: initialize, список тулзов, вызов, ошибка, таймаут
- [x] 4.3 Реализовать сервис серверов `backend/app/tools/mcp/service.py` (CRUD, шифрование заголовков и переменных, проверка адреса, обнаружение тулзов с префиксом, вызов, пропуск недоступного сервера, обязательный approval для тулзов MCP с отказом на `requires_approval=false`, файл секретов stdio-сервера во владении `BERRY_SANDBOX_MCP_UID` и запрет запуска при совпадении uid с uid кода агента) и привязки тулзов для реестра; проверить integration-тестами обнаружение, вызов, ошибку сервера, недоступный сервер, приватный адрес, обязательный approval, владение файлом секретов и отсутствие секретов в ответах, логах и событиях
- [x] 4.4 Реализовать маршруты `backend/app/api/routes/mcp_servers.py` (список, создание, изменение, удаление, проверка подключения); проверить integration-тестами права ролей, 404, 409 для дубликата названия и отсутствие значений секретов

## 5. Многошаговый ход, контекст и саб-агенты

- [x] 5.1 Написать дельта-спеку `specs/subagents/spec.md` (порождение, урезанный набор тулзов, общая песочница, учёт и лимиты, события и поток, отмена) по `design.md` D9; проверить `openspec validate office-tools-sandbox --strict`
- [x] 5.2 Реализовать многошаговый цикл хода в `backend/app/agent/runtime.py` (вызов модели, сбор вызовов тулзов, исполнение через исполнитель, продолжение, лимит итераций, агрегация расхода, отмена, остановка песочницы, срок approval как минимум из настройки и дедлайна хода) с внедряемой фабрикой исполнителя; проверить integration-тестами ход с тулзом, ход без тулзов, лимит итераций, отмену во время тулза и ожидания approval, таймаут хода и достижимость `approval_timeout`
- [x] 5.3 Реализовать контекст с вызовами тулзов в `backend/app/agent/context.py` (слияние по `seq`, блоки вызовов и результатов, оценка размера, сжатие с сохранением порядка, общий `seq` сессии для сообщений и вызовов); проверить unit-тестами порядок блоков, продолжение после тулза, сжатие и границу `covers_through_seq`
- [x] 5.4 Реализовать саб-агентов `backend/app/agent/subagents/runner.py` и тулз `subagent_spawn` в `backend/app/tools/builtin/subagent.py` (дочерняя сессия и ход, урезанный реестр, общая песочница, расход в родительской сессии, лимит итераций, события и поток, отмена); проверить integration-тестами успешный саб-агент, отказ саб-агента, запрет вложенности, сужение набора тулзов, отмену родителя и итоги расхода родителя
- [x] 5.5 Расширить API сессий в `backend/app/api/routes/agent_sessions.py`: `GET …/tool-calls`, `GET …/sandbox`, фильтр `kind = 'main'` в списке сессий; проверить integration-тестами состав ответа, права ролей, 404 для чужой сессии и отсутствие саб-агентов в списке

## 6. Фиктивные сервисы, eval и инфраструктура

- [x] 6.1 Научить `backend/scripts/fake_provider.py` сценарию вызовов тулзов (блоки `<tool>имя {json}</tool>` исполняются по порядку) и проверить unit-тестом разбор сценария и порядок вызовов
- [x] 6.2 Реализовать `backend/scripts/fake_git_host.py` (GitHub-совместимые `GET /repos/{owner}/{repo}` и `POST /repos/{owner}/{repo}/pulls` с проверкой `Authorization`) и проверить тестом успешный ответ и отказ без токена
- [x] 6.3 Обновить `deploy/compose.yaml` (сокет Docker и каталог песочниц воркеру, `BERRY_SANDBOX_HOST_ROOT`, сервис фиктивного git-хоста), `.github/workflows/ci.yml` (тест песочницы на Docker, переменные e2e) и проверить `docker compose -f deploy/compose.yaml config`
- [x] 6.5 Реализовать `backend/scripts/fake_mcp_server.py` (JSON-RPC 2.0 по HTTP: `initialize`, `notifications/initialized`, `tools/list`, `tools/call`, заголовок `Mcp-Session-Id`) с тулзами для тестов, покрыть unit-тестом и добавить сервис в `deploy/compose.yaml`; проверить `docker compose -f deploy/compose.yaml config`
- [x] 6.4 Дополнить eval-набор сценариями вызова тулза, approval и вызова тулза фиктивного MCP-сервера на фиктивном провайдере и проверить `make eval`

## 7. Frontend

- [ ] 7.1 Расширить типы API и клиентские права (`frontend/src/api/types.ts`, `frontend/src/app/permissions.ts`) объектами тулзов, approval, песочницы, репозитория, MCP и PR; проверить `pnpm typecheck` и `pnpm lint`
- [ ] 7.2 Реализовать в `frontend/src/assistant/` блоки вызовов тулзов, карточку approval с подтверждением и отклонением, блок саб-агента и обработку новых событий потока в клиенте; проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом сценарий approval
- [ ] 7.3 Реализовать поверхность `frontend/src/surfaces/project-tools/` с маршрутом `/workspaces/:workspaceId/projects/:projectId/tools` (репозиторий, политика тулзов, MCP-серверы с проверкой подключения, ввод секретов без обратного чтения); проверить `pnpm typecheck`, `pnpm lint`, `pnpm format` и e2e-тестом сценарии admin и member
- [ ] 7.4 Добавить e2e-сценарий Phase 3 (настройка репозитория и git-хоста, вызов тулзов, вызов тулза фиктивного MCP-сервера, approval, PR) в `frontend/e2e/` и проверить `pnpm test:e2e` на dev-стеке

## 8. Сквозные проверки

- [x] 8.1 Собрать исполнитель хода в `backend/app/tools/wiring.py` (реализации встроенных тулзов, сервисы песочницы, git, MCP и саб-агентов, реестр по политике проекта) и подключить его к `execute_turn`; проверить integration-тестом сквозной ход с файловым тулзом, командой, git-тулзом и саб-агентом на фиктивном драйвере
- [ ] 8.2 Прогнать весь набор проверок (`make lint`, `make test`, `make eval`, `alembic check`, `openspec validate office-tools-sandbox --strict`, `openspec validate --specs --strict`) и устранить расхождения
- [ ] 8.3 Провести ревью безопасности Phase 3 (граница песочницы, метки уборки, секреты и редакция результатов, git-метаданные, обязательный approval для `shell_exec` и MCP, файл секретов stdio-сервера, права), пополнить чеклист `docs/SECURITY.md` со ссылками на тесты и проверить `tests/unit/test_security_doc.py`
- [ ] 8.4 Описать Phase 3 в `docs/TOOLS.md`, `docs/AGENT_RUNTIME.md` и `docs/ARCHITECTURE.md`, синхронизировать `memory-bank/activeContext.md` и `memory-bank/progress.md`; проверить, что сценарий из `docs/TOOLS.md` воспроизводится на чистой установке
- [ ] 8.5 Прогнать e2e-сценарий Phase 3 (фиктивный провайдер, локальный репозиторий, фиктивный git-хост, образ `alpine:3.20`) и проверить, что он проходит

## Workflow follow-up

- После ревью человека и зелёного CI заархивировать `office-tools-sandbox` и проверить результат архивации.
- Создать change для Phase 4 (office core) на основе `docs/ROADMAP.md`.
