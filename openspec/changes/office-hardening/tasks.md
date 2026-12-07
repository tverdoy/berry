# Tasks

## 1. Контракты, конфигурация, миграция и события

- [x] 1.1 Добавить настройки `BERRY_SANDBOX_DOCKER_MODE`, `BERRY_SANDBOX_DOCKER_HOST`, `BERRY_SANDBOX_DOCKER_CERT_PATH` и `BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS` в `backend/app/core/config.py`, описать их в `docs/DEVELOPMENT.md` и `deploy/.env.example`; проверить `tests/unit/test_config_validation.py` и `tests/unit/test_development_doc.py`
- [x] 1.2 Создать миграцию `0017_hardening` со столбцом `sandbox_runs.docker_mode` и значением `unknown` для существующих строк; проверить `uv run alembic upgrade head`, `uv run alembic downgrade -1`, `uv run alembic check` и integration-тестом значение существующих строк; номер миграции определяется порядком мерджа (Phase 5 занимает `0012`–`0014`, Phase 7 — `0015`–`0016`) и перепроверяется перед реализацией
- [x] 1.3 Реализовать проверку конфигурации: production запрещает режимы `local_rootful` и `proxy`, режим `rootless` запрещает `BERRY_SANDBOX_UID` и `BERRY_SANDBOX_GID` равные 0; проверить `tests/unit/test_config_validation.py`
- [x] 1.4 Добавить поле `docker_mode` в payload события `sandbox.run_started` как новую `schema_version` 2 (реестр `backend/app/events/registry.py` регистрирует версию 2 рядом с версией 1), в запись `sandbox_runs` и в `docs/EVENT_LOG.md`; чтение журнала и проекции понимают обе версии, история не переписывается; проверить `tests/unit/test_tools_events.py` и `tests/unit/test_events_registry.py`, а также тестом, что обе версии payload принимаются и события версии 1 не переписываются
- [x] 1.5 Добавить метрики `sandbox_daemon_reachable`, `sandbox_daemon_info{mode}`, `worker_active_turns`, `worker_waiting_turns`, `worker_waiting_pool_saturated_total`, `worker_turn_wait_seconds{kind}`, `backup_last_success_timestamp_seconds`, `backup_last_duration_seconds` и `restore_check_failures_total` в `backend/app/observability/metrics.py`; проверить `tests/unit/test_metrics_tools.py` и наличие серий в ответе `/metrics`
- [x] 1.6 Добавить режим песочницы в span песочницы и описать новую `schema_version` 2 события `sandbox.run_started` с полем `docker_mode` в `docs/EVENT_LOG.md`; проверить `tests/unit/test_event_log_doc.py` и unit-тестом содержимого span

## 2. Режимы запуска песочницы

- [x] 2.1 Реализовать выбор демона в `backend/app/tools/sandbox/driver.py`: переменные `DOCKER_HOST`, `DOCKER_TLS_VERIFY` и `DOCKER_CERT_PATH` из настроек, адрес без учётных данных в логах; проверить `tests/unit/test_sandbox_driver.py` составом окружения процесса
- [x] 2.2 Реализовать отказ конфигурации при неизвестном режиме и при режимах `local_rootful` и `proxy` в production с понятным текстом ошибки; проверить `tests/unit/test_config_validation.py` и `tests/unit/test_sandbox_driver.py`
- [x] 2.3 Реализовать проверку демона при старте воркера и периодическую проверку с обновлением `sandbox_daemon_reachable` и признака rootless в логе; проверить `tests/integration/test_worker_sandbox_daemon.py`
- [x] 2.4 Реализовать профиль `rootless`: проверка владельца рабочей копии и отказ при коде агента `root`, запуск контейнера от пользователя воркера; проверить `tests/unit/test_config_validation.py` и `tests/integration/test_sandbox_docker.py`
- [x] 2.5 Реализовать профиль `remote`: подключение к отдельному хосту по TLS и проверка после старта, что рабочая копия доступна по ожидаемому пути, с ответом `sandbox_unavailable` при расхождении; проверить `tests/integration/test_sandbox_remote_host.py`
- [x] 2.6 Реализовать профиль `proxy`: обращение к ограниченному прокси и корректный отказ при недоступности прокси; проверить `tests/unit/test_sandbox_driver.py` и `tests/integration/test_sandbox_proxy.py`
- [x] 2.7 Описать профили развёртывания без корневого сокета в `deploy/compose.yaml` и в `docs/TOOLS.md`, добавить пункт чеклиста безопасности о режиме песочницы; проверить `tests/unit/test_compose_sandbox.py` и `tests/unit/test_security_doc.py`

## 3. Выделенный пул ожидания в воркере

- [x] 3.1 Реализовать реестр пулов в `backend/app/worker/pool.py`: активный пул с лимитом `BERRY_AGENT_MAX_CONCURRENT_TURNS` и пул ожидания с лимитом `BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS`; проверить `tests/unit/test_worker_pool.py`
- [x] 3.2 Переводить ход в пул ожидания из точек подтверждения тулза, вопроса и приёмки и возвращать его в активный пул после решения; проверить `tests/integration/test_worker_waiting_pool.py`
- [x] 3.3 Реализовать насыщение пула ожидания: ход остаётся в активном пуле, растёт `worker_waiting_pool_saturated_total`, в лог пишется предупреждение; проверить `tests/integration/test_worker_waiting_pool.py`
- [x] 3.4 Освобождать слот при выходе из ожидания, отмене хода, истечении срока ожидания и отказе тулза; проверить `tests/integration/test_worker_waiting_pool.py`
- [x] 3.5 Измерять время ожидания подтверждения, вопроса и приёмки в `worker_turn_wait_seconds{kind}` без содержимого переписки; проверить `tests/unit/test_metrics_tools.py` и `tests/integration/test_worker_observability.py`
- [x] 3.6 Проверить восстановление после потери исполнителя во время ожидания: отмена ожидающего подтверждения, освобождение слота и отказ хода с кодом потери исполнителя; проверить `tests/integration/test_worker_recovery.py`

## 4. Права, секреты, аудит и ревью безопасности

- [x] 4.1 Проверить, что Phase 8 не добавляет прав, ролей и маршрутов: таблица прав и `docs/ACCESS.md` не изменились, а набор маршрутов не расширен; проверить `tests/unit/test_policy.py`, `tests/unit/test_access_doc.py` и `tests/integration/test_api_security.py`
- [x] 4.2 Зафиксировать, что операции обслуживания выполняются оператором через CLI и контейнеры и недоступны по сети; проверить отсутствие маршрутов бэкапа и восстановления в `tests/integration/test_api_security.py` и раздел в `docs/OPERATIONS.md`
- [x] 4.3 Проверить, что мастер-ключ и расшифрованные секреты не попадают в бэкап, лог процедуры бэкапа и текст ошибок восстановления; проверить `tests/integration/test_backup_secrets.py`
- [x] 4.4 Дополнить чеклист `docs/SECURITY.md` пунктами Phase 8 со ссылками на проверки режима песочницы, пула ожидания и бэкапа; проверить `tests/unit/test_security_doc.py`
- [ ] 4.5 Провести ревью безопасности песочницы и секретов и записать в `docs/SECURITY.md` остаточные риски с решением по каждому; проверить `tests/unit/test_security_doc.py` и подтверждённое ревью человека

## 5. Наблюдаемость и алерты

- [x] 5.1 Описать правила алертов Prometheus в `deploy/prometheus/alerts.yml` и scraping в `deploy/prometheus/prometheus.yml`: недоступность демона песочницы, насыщение пула ожидания, задержка взятия задачи, доля ошибок API, отставание миграций, устаревший бэкап и неуспешная проверка восстановления; проверить `tests/unit/test_alert_rules.py`
- [x] 5.2 Проверить, что каждое правило ссылается на экспортируемую метрику и для каждого признака найдено правило с порогом и описанием; проверить `tests/unit/test_alert_rules.py`
- [x] 5.3 Описать метрики, пороги и нагрузочные критерии в `docs/OPERATIONS.md`; проверить `tests/unit/test_operations_doc.py`
- [x] 5.4 Дополнить `docs/OPERATIONS.md` типовыми инцидентами Phase 8: недоступный демон песочницы, насыщение пула ожидания, отставший бэкап и неуспешный апгрейд; проверить `tests/unit/test_operations_doc.py`

## 6. Бэкап и проверенное восстановление

- [x] 6.1 Реализовать `backend/scripts/backup_restore.py` для дампа в собственном формате: права файла 0600, отказ от целевого пути внутри репозитория и проверка отсутствия мастер-ключа в дампе; проверить unit-тестом и запуском на тестовой БД
- [x] 6.2 Реализовать восстановление в чистую БД с применением `alembic upgrade head`, сверкой счётчиков состояния и контрольной суммы журнала событий и ненулевым кодом при расхождении; проверить `tests/integration/test_backup_restore.py`
- [x] 6.3 Фиксировать свежесть бэкапа, длительность операции и число отказов проверки восстановления в метриках; проверить `tests/unit/test_metrics_tools.py`
- [x] 6.4 Добавить CI-задание `backup-restore`: дамп, восстановление в чистую БД, сверка и ненулевой код при расхождении; проверить зелёный прогон задания в CI
- [x] 6.5 Описать регламент регулярной проверки восстановления, отдельное хранение мастер-ключа и порядок восстановления с ним в `docs/OPERATIONS.md`; проверить `tests/unit/test_operations_doc.py`

## 7. Миграции и апгрейд с предыдущей версии

- [x] 7.1 Реализовать статическую проверку новых миграций на разрушающие операции с требованием явной отметки о депрекации в описании миграции; проверить `tests/unit/test_migrations_non_destructive.py`
- [x] 7.2 Добавить версионированную SQL-фикстуру состояния предыдущего релиза с указанием совместимой ревизии схемы; проверить `tests/integration/test_upgrade_fixture.py`
- [x] 7.3 Реализовать `backend/scripts/upgrade_check.py`: сбор состояния предыдущего релиза, `alembic upgrade head` текущим кодом, `alembic check`, сверка данных и запуск полного e2e-сценария с ненулевым кодом при расхождении; проверить `tests/integration/test_upgrade_path.py`
- [x] 7.4 Добавить CI-задание `upgrade-path` с предыдущим тегом релиза, явным пропуском с сообщением при отсутствии тега и обязательным запуском при подготовке релиза; проверить зелёный прогон задания в CI
- [x] 7.5 Описать в `docs/OPERATIONS.md` процедуру обновления и отката, совпадающую с шагами CI-задания проверки апгрейда; проверить `tests/unit/test_operations_doc.py`

## 8. Установка на чистый сервер

- [x] 8.1 Написать `docs/INSTALL.md`: требования, переменные окружения, генерация мастер-ключа, запуск стека, bootstrap первого пользователя, проверки готовности, режим песочницы, расписание бэкапа и порядок обновления; проверить `tests/unit/test_install_doc.py`
- [x] 8.2 Реализовать `backend/scripts/verify_install.py`: доступность базы, ревизия миграций, доступность демона песочниц в разрешённом режиме, наличие мастер-ключа и успешный вход первого пользователя с ненулевым кодом при нарушении; проверить `tests/integration/test_verify_install.py`
- [x] 8.3 Добавить CI-задание `install-clean-server` на чистом раннере: стек compose, фиктивные сервисы и запуск `verify_install.py`; проверить зелёный прогон задания в CI
- [x] 8.4 Проверить, что шаги инструкции соответствуют сервисам compose и перечню настроек, а инструкция исполняется как написано; проверить `tests/unit/test_install_doc.py`

## 9. Нагрузочный тест

- [x] 9.1 Переименовать `backend/scripts/load_event_log.py` в `backend/scripts/load_test.py` и сохранить профиль проверки журнала с прежними порогами; проверить unit-тестом и прогоном профиля журнала
- [x] 9.2 Реализовать профиль `office`: параллельные задачи, прогоны workflow с фиктивным провайдером, ожидание подтверждения, измерение задержки взятия задачи и доли ошибок; проверить `tests/integration/test_load_test.py`
- [x] 9.3 Зафиксировать пороги (200 событий в секунду при p95 не более 50 мс, задержка очереди не более 2 с, доля ошибок не более 1 процента, разгон 2 минуты и прогон 10 минут) и ненулевой код при недостижении с печатью расхождения; проверить `tests/unit/test_load_test_thresholds.py`
- [x] 9.4 Добавить CI-задание `load-test` с обоими профилями и сохранением вывода как артефакта сборки; проверить зелёный прогон задания в CI

## 10. Полный сценарий в CI

- [ ] 10.1 Описать e2e-сценарий «задача от CEO до приёмки» в `frontend/e2e/`: CEO, Team Lead, Analyst, Developer, Tester, вопрос человеку, подтверждение, приёмка и публикация pull request; проверить `pnpm test:e2e` на стеке с фиктивными сервисами
- [ ] 10.2 Добавить CI-задание `e2e-scenario` со стеком compose, фиктивным провайдером и фиктивным git-хостом, останавливающим сборку при падении сценария; проверить зелёный прогон задания в CI
- [ ] 10.3 Прогнать полный сценарий на базе, обновлённой с предыдущего релиза; проверить `tests/integration/test_upgrade_path.py` и зелёный прогон задания в CI

## 11. Релизный чеклист, документация и рабочая память

- [x] 11.1 Описать в `docs/RELEASE.md` каждый критерий готовности к релизу из `docs/ROADMAP.md` и машинную проверку, которая его доказывает; проверить `tests/unit/test_release_checklist.py`
- [x] 11.2 Проверить, что у каждого критерия чеклиста есть ссылка на проверку, а каждое упомянутое задание CI существует в `.github/workflows/`; проверить `tests/unit/test_release_checklist.py`
- [x] 11.3 Обновить `docs/OPERATIONS.md`, `docs/DEVELOPMENT.md`, `docs/TOOLS.md`, `docs/AGENT_RUNTIME.md` и `docs/ARCHITECTURE.md` под режимы песочницы, пул ожидания, бэкап, апгрейд и алерты; проверить `tests/unit/test_operations_doc.py`, `tests/unit/test_development_doc.py` и ревью изменений
- [ ] 11.4 Синхронизировать `memory-bank/` с фазой: `activeContext.md`, `progress.md` и `techContext.md`; проверить `tests/unit/test_memory_bank.py`
- [ ] 11.5 Провести финальную сверку критериев фазы: установка на чистый сервер, апгрейд с предыдущей версии и полный сценарий в CI проходят; проверить `openspec validate office-hardening --strict` и зелёный прогон всех заданий CI

## Workflow follow-up

- Архивировать change после проверки человеком и слияния дельта-спек в главные спеки.
- Перед выпуском релиза убедиться, что все задачи закрыты и пункт 11.5 выполнен на теге релиза.
