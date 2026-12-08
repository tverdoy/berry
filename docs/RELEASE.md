# Release checklist

Релизный чеклист Phase 8: каждый критерий готовности из `docs/ROADMAP.md` сопоставлен с
машинной проверкой, которая его доказывает, и с заданием CI, где проверка выполняется.

Как читать таблицу:

- «Машинная проверка» — тест или браузерный сценарий, который падает, если критерий нарушен:
  путь к тесту backend с необязательным именем функции после `::` или путь к браузерному
  сценарию из каталога `frontend/e2e/`.
- «Задание CI» — задание из `.github/workflows/` в виде `ci:имя-задания`.
- «Статус» — состояние критерия на текущий момент: что закрыто и что ещё не доказано.

`backend/tests/unit/test_release_checklist.py` сверяет документ с `docs/ROADMAP.md` и с
`.github/workflows/`: критерий без ссылки на проверку, несуществующий файл проверки и
упомянутое задание CI, которого нет в workflow, ломают проверку.

## Критерии ready to release

| # | Критерий | Машинная проверка | Задание CI | Статус |
|---|---|---|---|---|
| 1 | Миграции и апгрейд с предыдущей версии | `tests/unit/test_migrations_non_destructive.py::test_new_migrations_have_no_destructive_operations`, `tests/integration/test_upgrade_path.py::test_upgrade_path_passes_on_the_test_database`, `tests/unit/test_upgrade_procedure.py::test_ci_steps_are_documented_in_the_same_order`, `tests/unit/test_scenario_ci.py::test_upgrade_path_job_always_requires_the_full_scenario` | `ci:upgrade-path` | закрыт |
| 2 | Бэкап и проверенное восстановление | `tests/integration/test_backup_restore.py::test_restore_matches_source_database`, `tests/integration/test_backup_restore.py::test_restore_reports_divergence`, `tests/integration/test_backup_secrets.py::test_backup_archive_contains_no_master_key_and_only_encrypted_secrets`, `tests/integration/test_backup_secrets.py::test_restore_error_text_contains_no_secrets` | `ci:backup-restore` | закрыт |
| 3 | Тесты: unit, integration, e2e полного сценария | `frontend/e2e/scenario.spec.ts`, `frontend/e2e/office-phase4.spec.ts`, `frontend/e2e/office-scenario.spec.ts` | `ci:backend-tests`, `ci:e2e`, `ci:e2e-scenario` | закрыт |
| 4 | Наблюдаемость: логи, трейсы, метрики, алерты | `tests/unit/test_alert_rules.py::test_every_rule_uses_exported_metric`, `tests/unit/test_alert_rules.py::test_all_signals_are_covered`, `tests/integration/test_worker_observability.py::test_pool_gauges_match_pool_state`, `tests/unit/test_load_test_thresholds.py::test_thresholds_match_release_criteria` | `ci:backend-tests`, `ci:load-test` | закрыт |
| 5 | Документация по установке и эксплуатации | `tests/unit/test_install_doc.py::test_install_doc_has_all_required_sections`, `tests/unit/test_operations_doc.py::test_phase8_sections_are_documented`, `tests/unit/test_operations_doc.py::test_maintenance_operations_have_no_network_interface` | `ci:backend-tests`, `ci:install-clean-server` | закрыт |
| 6 | Auth, RBAC, audit, секреты | `tests/unit/test_policy.py::test_role_matrix_matches_spec`, `tests/unit/test_access_doc.py::test_access_doc_has_no_new_rights`, `tests/integration/test_identity_audit.py::test_all_access_actions_are_audited`, `tests/unit/test_security_doc.py::test_every_checklist_item_is_closed`, `tests/integration/test_backup_secrets.py::test_backup_procedure_output_contains_no_secrets` | `ci:backend-tests` | закрыт |
| 7 | Лимиты стоимости, отмена и восстановление после падения воркера | `tests/unit/test_agent_usage.py::test_cost_uses_input_output_and_cached_prices`, `tests/integration/test_office_tools.py::test_step_limit_blocks_task_and_keeps_error_code`, `tests/integration/test_office_step_cancel.py::test_cancel_task_requests_turn_cancel_and_cancels_step`, `tests/integration/test_worker_recovery.py::test_job_with_expired_lease_is_reclaimed_and_completed` | `ci:backend-tests` | закрыт |

## Критерий готовности Phase 8

| # | Критерий | Машинная проверка | Задание CI | Статус |
|---|---|---|---|---|
| 8 | Продукт ставится по инструкции на чистый сервер, обновляется с предыдущей версии и проходит полный сценарий в CI | `tests/unit/test_install_doc.py::test_install_doc_has_all_required_sections`, `tests/unit/test_upgrade_procedure.py::test_operator_procedure_covers_all_steps`, `tests/integration/test_verify_install.py::test_run_checks_reports_failure_for_broken_database`, `tests/integration/test_upgrade_path.py::test_upgrade_path_passes_on_the_test_database`, `tests/unit/test_scenario_ci.py::test_upgrade_path_job_always_requires_the_full_scenario`, `frontend/e2e/office-scenario.spec.ts` | `ci:install-clean-server`, `ci:upgrade-path`, `ci:e2e`, `ci:e2e-scenario` | закрыт частично |

## Как проверяется

- `ci:backend-tests` гоняет `pytest tests/unit` и `pytest tests/integration` на Postgres из
  services: unit- и integration-тесты — основная машинная проверка критериев 3–7.
- `ci:upgrade-path` собирает состояние предыдущего релиза по тегу и прогоняет текущим кодом
  `alembic upgrade head`, `alembic check` и сверку данных. Без предыдущего тега шаг
  пропускается с сообщением; при подготовке релиза (`workflow_dispatch` с `release=true`)
  проверка обязательна и без тега падает.
- `ci:backup-restore` ставит клиент Postgres, снимает дамп, восстанавливает его в чистую базу
  и сверяет счётчики и контрольную сумму журнала событий.
- `ci:e2e` поднимает API, воркер и фиктивные сервисы и гоняет Playwright-сценарии из
  `frontend/e2e/`.
- `ci:e2e-scenario` поднимает стек compose (Postgres, миграции, API, воркер, фиктивный
  провайдер, фиктивный git-хост и фиктивный MCP-сервер) и прогоняет полный сценарий
  «задача от CEO до приёмки»: падение сценария останавливает сборку.
- `ci:upgrade-path` прогоняет тот же полный сценарий на базе, обновлённой с предыдущего
  релиза: его запускает раннер `backend/scripts/e2e_scenario.py`. Сценарий требуется на каждой
  сборке с предыдущим тегом, а не только при подготовке релиза.
- `ci:install-clean-server` поднимает стек compose на чистом раннере и прогоняет
  `scripts/verify_install.py`.
- `ci:load-test` прогоняет оба профиля нагрузки и сверяет пороги.

## Что пока не доказано

- Полный сценарий «задача от CEO до приёмки» прогоняется в CI (`ci:e2e-scenario`) и на базе,
  обновлённой с предыдущего релиза (`ci:upgrade-path`: сценарий требуется на каждой сборке с
  предыдущим тегом). Без предыдущего тега релиза путь обновления пропускается, поэтому на
  обычной сборке полный сценарий идёт только в задании `ci:e2e-scenario`.
- Зелёный прогон заданий `ci:e2e-scenario` и `ci:upgrade-path` на раннере не наблюдался: сборка
  выполнялась офлайн. Состав заданий и адреса фиктивных сервисов проверены тестом
  `tests/unit/test_scenario_ci.py`, сам сценарий пройден локально на изолированном стеке
  (своя база, фиктивные сервисы и песочница в контейнере).
- `tests/integration/test_backup_secrets.py` входит в общий набор integration-тестов, который
  гоняет `ci:backend-tests`; без утилит Postgres на раннере тест пропускается. Задание
  `ci:backup-restore` утилиты ставит, но гоняет только `tests/integration/test_backup_restore.py`.
- Ревью безопасности песочницы и секретов Phase 8 закрывается подтверждённым ревью человека:
  остаточные риски и решение по каждому записаны в `docs/SECURITY.md`.
- Лимиты стоимости сейчас ограничены учётом расхода и лимитом шагов задачи: бюджеты и
  circuit breaker остаются за пределами фазы (design D8).
