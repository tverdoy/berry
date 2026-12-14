# Security

Ревью безопасности Phase 1 (change `office-foundation`), Phase 2 (change
`office-agent-runtime`), Phase 3 (change `office-tools-sandbox`), Phase 4 (change `office-core`),
Phase 5 (change `office-workflow-engine`), Phase 6 (change `office-surfaces`), Phase 7
(change `office-coo`) и Phase 8 (change `office-hardening`).
Каждый пункт чеклиста закрыт и подкреплён автоматической проверкой: расхождение чеклиста с
тестами ловит `scripts/check_docs.py --only security`.

## Область ревью

- Секреты: пароли, токены, ключи провайдеров, приватные ключи в логах, трейсах, метриках и событиях.
- Аутентификация: хеширование паролей, серверные сессии, CSRF, rate limit и блокировка.
- Авторизация: RBAC, изоляция workspace, защита роли owner.
- Аудит действий доступа и целостность журнала событий.
- Доступ к диагностике и метрикам.
- Ключи и прокси провайдеров моделей: шифрование at rest (раздельные AAD `model_provider` и `model_provider_proxy`), маска в ответах, отсутствие пароля прокси в событиях, логах, метриках, ошибках и промптах.
- SSRF: base URL провайдера проверяется локальным DNS при сохранении и перед каждым вызовом (в том числе при работе через прокси); адрес прокси дополнительно защищён от link-local, cloud metadata и DNS rebinding.
- Agent runtime: текст сообщений не попадает в журнал событий, поток SSE не удерживает соединение пула БД.
- Песочница кода агента: граница контейнера, метки уборки, рабочая копия и метаданные git.
- Тулзы и approval: обязательное подтверждение опасных операций, срок ожидания, атомарность решения.
- MCP-серверы: секреты и заголовки, транспорт stdio в песочнице, приватные адреса.
- Git-доставка: токен репозитория, публикация только ветки песочницы, PR через API git-хоста.
- Офис: тексты задач, комментариев, вопросов, ответов, сводок приёмки, значения payload handoff и содержимое артефактов вне событий, логов, метрик и спанов.
- Офис: наборы тулзов ролей, право на приёмку, контракты handoff и границы workspace в маршрутах задач, вопросов, подтверждений, артефактов и уведомлений.
Phase 6 (change `office-surfaces`) и Phase 8 (change `office-hardening`).
- COO: доказательства предложений улучшения и находок состоят из чисел, кодов и идентификаторов; тексты задач, вопросов, ответов, значения payload handoff и содержимое планов не попадают в события, метрики, логи и спаны; границы workspace и закрытых проектов в маршрутах метрик, находок, анализа и IMP; права и области personal access token.
- Движок workflow: содержимое плана, payload попыток (вход и выход handoff), описания изменений плана — вне событий, логов, метрик и спанов; лимиты и накопленный расход; границы workspace для планов, прогонов и попыток; отмена прогона и идемпотентность задач движка.

## Чеклист

| # | Пункт | Статус | Проверка |
|---|---|---|---|
| 1 | Секреты не попадают в логи: редакция до записи | закрыт | `tests/unit/test_logging_context.py::test_secrets_are_masked_in_logs`, `tests/integration/test_observability_request_logs.py::test_password_never_appears_in_logs` |
| 2 | Секреты не попадают в события event log | закрыт | `tests/integration/test_event_log_publish.py::test_secrets_are_redacted_in_payload` |
| 3 | Пароль хранится только как argon2id-хеш с солью | закрыт | `tests/unit/test_passwords.py`, `tests/integration/test_identity_bootstrap.py::test_password_is_never_stored_in_plaintext` |
| 4 | Сессии серверные, cookie httpOnly, отзыв работает | закрыт | `tests/integration/test_identity_sessions.py::test_login_sets_httponly_session_cookie`, `tests/integration/test_identity_sessions.py::test_admin_can_revoke_member_session` |
| 5 | Изменяющие запросы требуют CSRF-токен | закрыт | `tests/integration/test_identity_sessions.py::test_mutating_request_without_csrf_token_is_rejected`, `tests/integration/test_api_security.py::test_every_mutating_route_requires_csrf_token` |
| 6 | Rate limit и временная блокировка входа | закрыт | `tests/integration/test_identity_rate_limit.py::test_login_is_blocked_after_limit_and_publishes_event` |
| 7 | RBAC покрыт табличным тестом для всех действий и ролей | закрыт | `tests/unit/test_policy.py::test_role_matrix_matches_spec` |
| 8 | Отказ в доступе публикуется событием | закрыт | `tests/integration/test_identity_rbac_api.py::test_viewer_cannot_create_project_and_denial_is_audited` |
| 9 | Чужой workspace не раскрывается (404) | закрыт | `tests/integration/test_identity_rbac_api.py::test_foreign_workspace_is_not_revealed` |
| 10 | Роль owner может назначить и снять только owner | закрыт | `tests/integration/test_identity_rbac_api.py::test_admin_cannot_demote_or_remove_owner` |
| 11 | Все маршруты API требуют аутентификации, кроме публичных | закрыт | `tests/integration/test_api_security.py::test_every_api_route_requires_authentication` |
| 12 | Personal access tokens: хеш, область прав, отзыв | закрыт | `tests/integration/test_identity_tokens.py::test_token_is_stored_as_hash_only`, `tests/integration/test_identity_tokens.py::test_token_scope_limits_actions` |
| 13 | Приглашения: срок жизни и одно использование | закрыт | `tests/integration/test_identity_bootstrap.py::test_invite_cannot_be_used_twice`, `tests/integration/test_identity_bootstrap.py::test_expired_invite_is_rejected` |
| 14 | Аудит всех действий доступа | закрыт | `tests/integration/test_identity_audit.py::test_all_access_actions_are_audited` |
| 15 | Журнал событий append-only на уровне БД | закрыт | `tests/integration/test_event_log_append_only.py::test_update_is_rejected`, `tests/integration/test_event_log_append_only.py::test_delete_is_rejected` |
| 16 | Глобальные события доступа видны только субъекту и владельцам | закрыт | `tests/integration/test_event_log_read.py::test_global_events_are_visible_to_subject_and_owners` |
| 17 | Диагностика по correlation_id доступна только владельцам | закрыт | `tests/integration/test_observability_diagnostics.py::test_diagnostics_is_owner_only` |
| 18 | Политика удержания не удаляет события аудита раньше срока | закрыт | `tests/integration/test_event_log_retention.py::test_retention_deletes_expired_and_keeps_audit` |
| 19 | Источник запроса не подменяется клиентом: `X-Forwarded-For` игнорируется без доверия прокси | закрыт | `tests/unit/test_client_ip.py::test_forwarded_header_is_ignored_by_default`, `tests/integration/test_identity_rate_limit.py::test_spoofed_forwarded_header_does_not_bypass_lockout` |
| 20 | Небезопасная конфигурация production останавливает старт | закрыт | `tests/unit/test_config_validation.py::test_production_requires_secure_session_cookie`, `tests/unit/test_config_validation.py::test_production_rejects_default_database_credentials` |
| 21 | Токен приглашения не попадает в логи и диагностику | закрыт | `tests/integration/test_observability_request_logs.py::test_invite_token_never_appears_in_logs`, `tests/unit/test_path_redaction.py::test_invite_token_segment_is_masked` |
| 22 | Приглашение используется один раз при параллельных запросах | закрыт | `tests/integration/test_identity_invite_concurrency.py::test_parallel_registration_with_one_invite_creates_single_member` |
| 23 | Время ответа на вход не выдаёт существование пользователя | закрыт | `tests/integration/test_identity_rate_limit.py::test_login_verifies_password_for_unknown_username` |
| 24 | Отзыв чужой сессии не читается через event log участником workspace | закрыт | `tests/integration/test_identity_session_events.py::test_viewer_cannot_read_session_revocation_events` |
| 25 | Поток SSE не удерживает соединение пула БД | закрыт | `tests/integration/test_events_stream_sse.py::test_stream_does_not_hold_pooled_connection` |
| 26 | Ключ провайдера хранится только в зашифрованном виде (v2 + kid), ответ содержит маску | закрыт | `tests/integration/test_providers.py::test_created_provider_stores_only_the_encrypted_key`, `tests/integration/test_providers_api.py::test_owner_creates_provider_and_gets_only_the_mask`, `tests/unit/test_crypto.py::test_keyring_rotation_decrypts_old_kid_and_encrypts_with_active` |
| 27 | Ключ провайдера не попадает в события, логи и текст ошибок адаптера | закрыт | `tests/unit/test_events_registry.py::test_provider_event_drops_the_key_from_payload`, `tests/unit/test_provider_connection.py::test_logs_do_not_contain_the_key`, `tests/unit/test_adapter_errors.py::test_error_text_contains_neither_key_nor_request_body` |
| 28 | Неверный мастер-ключ не раскрывает зашифрованное значение | закрыт | `tests/unit/test_crypto.py::test_wrong_master_key_fails_without_revealing_the_value` |
| 29 | Production не стартует без мастер-ключа, неверный формат отклоняется в любом окружении | закрыт | `tests/unit/test_config_validation.py::test_production_requires_master_key`, `tests/unit/test_config_validation.py::test_malformed_master_key_is_rejected_in_any_environment` |
| 30 | SSRF: base URL проверяется при сохранении и перед каждым вызовом, приватные адреса запрещены без настройки | закрыт | `tests/unit/test_provider_urls.py::test_private_addresses_are_rejected`, `tests/integration/test_providers_api.py::test_private_base_url_is_rejected` |
| 31 | HTTP допускается только для внутренних адресов и только при включённой настройке | закрыт | `tests/unit/test_provider_urls.py::test_http_url_is_allowed_for_private_address_when_enabled`, `tests/unit/test_provider_urls.py::test_http_url_is_rejected_for_public_address_even_when_enabled` |
| 32 | Проверка подключения возвращает тип ошибки без значения ключа | закрыт | `tests/integration/test_providers_api.py::test_connection_check_returns_error_type_without_the_key` |
| 33 | Права на провайдеров и сессии агентов: member не управляет провайдерами, viewer только читает | закрыт | `tests/unit/test_policy.py::test_member_does_not_manage_model_providers`, `tests/unit/test_policy.py::test_viewer_reads_agent_sessions_and_providers` |
| 34 | Изменяющие маршруты провайдеров и сессий агентов требуют CSRF-токен | закрыт | `tests/integration/test_api_security.py::test_every_mutating_route_requires_csrf_token` |
| 35 | Текст сообщений и summary не попадают в события event log | закрыт | `tests/unit/test_agent_events.py::test_message_event_keeps_metadata_and_drops_text`, `tests/unit/test_agent_events.py::test_compaction_event_keeps_boundary_and_drops_summary_text` |
| 36 | Метрики и span вызова модели не содержат текста сообщений, ключей и идентификаторов пользователей | закрыт | `tests/integration/test_agent_observability.py::test_model_call_metrics_and_span_do_not_leak_content` |
| 37 | Поток SSE сессии агента не удерживает соединение пула БД, истёкший курсор отвечает 409 | закрыт | `tests/integration/test_agent_stream_sse.py::test_stream_does_not_hold_pooled_connection`, `tests/integration/test_agent_stream_sse.py::test_expired_cursor_returns_409` |
| 38 | Песочница: контейнер без сети, без capability и без новых привилегий, с лимитами памяти, CPU и процессов | закрыт | `tests/unit/test_sandbox_driver.py::test_start_contains_isolation_flags_and_labels`, `tests/integration/test_sandbox_docker.py::test_container_runs_command_without_network` |
| 39 | Ни один вызов docker не использует `--privileged`; служебные команды от root выполняются без расширенных прав | закрыт | `tests/unit/test_sandbox_driver.py::test_no_docker_call_uses_privileged`, `tests/unit/test_sandbox_driver.py::test_exec_as_root_keeps_user_without_privileged` |
| 40 | Файловые тулзы не выходят за рабочую копию, в том числе через симлинк, подменённый после проверки; уже открытый файл вне копии отклоняется вторым рубежом | закрыт | `tests/unit/test_sandbox_paths.py::test_symlink_swapped_after_check_does_not_escape`, `tests/unit/test_sandbox_paths.py::test_symlinked_directory_swapped_after_check_does_not_escape`, `tests/unit/test_sandbox_paths.py::test_write_does_not_follow_symlink_swapped_after_check`, `tests/unit/test_sandbox_paths.py::test_opened_path_outside_workspace_is_rejected`, `tests/unit/test_sandbox_paths.py::test_real_descriptor_outside_workspace_is_rejected`, `tests/unit/test_tools_fs.py::test_fs_read_rejects_path_outside_workspace`, `tests/unit/test_tools_fs.py::test_fs_search_does_not_follow_symlink_swapped_after_check`, `tests/unit/test_tools_fs.py::test_fs_list_does_not_follow_symlinks` |
| 41 | Метаданные git не подменяются кодом агента: запись в `.git` запрещена, подмена восстанавливается или отклоняется | закрыт | `tests/integration/test_sandbox_git.py::test_tampered_git_metadata_is_restored`, `tests/integration/test_sandbox_git.py::test_unrecoverable_git_metadata_is_rejected`, `tests/unit/test_tools_fs.py::test_fs_write_rejects_git_directory`, `tests/unit/test_tools_fs.py::test_fs_write_rejects_git_path_through_symlink` |
| 42 | Публикуется только ветка песочницы; ветка, не основанная на базовом коммите, отклоняется | закрыт | `tests/integration/test_sandbox_git.py::test_commit_and_publish_branch`, `tests/integration/test_sandbox_git.py::test_publish_is_rejected_when_base_is_not_ancestor` |
| 43 | Уборка: контейнеры помечены метками, сирота без записи удаляется, живая песочница не трогается — в том числе при заблокированной строке и ходе, начатом после снимка | закрыт | `tests/unit/test_sandbox_driver.py::test_list_sandbox_containers_filters_by_label`, `tests/integration/test_sandbox_cleanup.py::test_orphan_container_without_record_is_removed`, `tests/integration/test_sandbox_cleanup.py::test_live_sandbox_is_kept`, `tests/integration/test_sandbox_cleanup.py::test_cleanup_keeps_container_of_locked_live_run`, `tests/integration/test_sandbox_cleanup.py::test_cleanup_keeps_container_of_run_started_after_snapshot` |
| 44 | Песочница останавливается при любом исходе хода; осиротевшая песочница, открытые вызовы и approval закрываются фоновой задачей | закрыт | `tests/integration/test_tools_wiring.py::test_turn_runs_tools_and_subagent_and_stops_sandbox`, `tests/integration/test_tools_wiring.py::test_sandbox_is_stopped_when_turn_ends_without_executor`, `tests/integration/test_worker_sandbox_cleanup.py::test_sandbox_cleanup_job_stops_orphaned_run`, `tests/integration/test_worker_sandbox_cleanup.py::test_sandbox_cleanup_cancels_open_calls_and_approvals`, `tests/integration/test_worker_sandbox_cleanup.py::test_cleanup_cancels_open_calls_and_approvals_without_sandbox` |
| 45 | Обязательный approval для `shell_exec`, `git_push` и `git_open_pr`: режим `allowed` отклоняется каталогом, политикой и API | закрыт | `tests/unit/test_tools_policy.py::test_mandatory_approval_tool_never_becomes_allowed`, `tests/unit/test_tools_policy.py::test_allowed_is_rejected_for_mandatory_tools`, `tests/integration/test_tools_policy.py::test_allowed_is_rejected_for_mandatory_tool`, `tests/integration/test_tools_routes.py::test_mandatory_tool_cannot_be_allowed` |
| 46 | Approval у тулзов MCP-серверов не отключается | закрыт | `tests/unit/test_tools_policy.py::test_allowed_is_rejected_for_mcp_tools`, `tests/integration/test_mcp_service.py::test_approval_cannot_be_disabled`, `tests/integration/test_mcp_servers_api.py::test_disabled_approval_returns_bad_request` |
| 47 | Решение по approval атомарно: параллельные подтверждение и отклонение дают одно решение, повторное — 409 | закрыт | `tests/integration/test_approvals_concurrency.py::test_parallel_approve_and_deny_resolve_approval_once`, `tests/integration/test_tools_approvals.py::test_second_decision_conflicts`, `tests/integration/test_tools_routes.py::test_second_decision_conflicts` |
| 48 | Срок approval не выходит за дедлайн хода; истёкший approval не исполняет тулз | закрыт | `tests/unit/test_tools_approvals.py::test_expiry_is_limited_by_turn_deadline`, `tests/integration/test_tools_executor.py::test_expired_approval_fails_the_call`, `tests/integration/test_tools_approvals.py::test_wait_expires_after_timeout`, `tests/integration/test_tools_approvals.py::test_wait_reports_cancellation_when_expiry_loses_the_race` |
| 49 | Аргументы, результаты и секреты вызовов не попадают в журнал событий; комментарий approval хранится только как длина | закрыт | `tests/unit/test_tools_events.py::test_arguments_results_and_secrets_do_not_reach_the_journal`, `tests/unit/test_office_events.py::test_approval_payload_keeps_only_length_of_comment`, `tests/integration/test_tools_events.py::test_arguments_do_not_reach_the_journal` |
| 50 | Секреты в выводе команд, результатах тулзов и тексте ошибок git маскируются | закрыт | `tests/unit/test_sandbox_driver.py::test_secret_like_output_is_masked`, `tests/integration/test_tools_executor.py::test_secret_in_result_is_masked`, `tests/integration/test_git_tools.py::test_git_output_is_redacted`, `tests/integration/test_git_tools.py::test_git_error_text_is_redacted` |
| 51 | Токен репозитория хранится зашифрованным, ответ содержит маску, в событиях и логах токена нет; учётные данные в адресе запрещены | закрыт | `tests/integration/test_git_repositories.py::test_token_is_encrypted_and_masked`, `tests/integration/test_git_repositories.py::test_token_is_absent_from_events_and_logs`, `tests/integration/test_git_repositories.py::test_embedded_credentials_are_rejected`, `tests/integration/test_git_repositories.py::test_provider_error_does_not_leak_token` |
| 52 | Локальный репозиторий и приватные адреса MCP-серверов допускаются только явной настройкой | закрыт | `tests/integration/test_git_repositories.py::test_local_repository_requires_setting`, `tests/integration/test_mcp_service.py::test_private_address_is_rejected`, `tests/integration/test_mcp_servers_api.py::test_private_address_returns_bad_request` |
| 53 | Секреты MCP-сервера шифруются, в ответе видны только имена, в логи не попадают; имена переменных и длина значений ограничены | закрыт | `tests/integration/test_mcp_service.py::test_secrets_are_encrypted_and_names_stay_open`, `tests/integration/test_mcp_service.py::test_secrets_do_not_reach_logs`, `tests/integration/test_mcp_servers_api.py::test_env_name_with_shell_metacharacters_is_rejected`, `tests/integration/test_mcp_servers_api.py::test_secret_value_longer_than_limit_is_rejected` |
| 54 | stdio-сервер MCP получает секреты через файл, а не аргументы; файл принадлежит uid сервера; запуск от uid кода агента запрещён | закрыт | `tests/integration/test_mcp_service.py::test_stdio_secrets_are_passed_through_file_not_arguments`, `tests/unit/test_mcp_client.py::test_stdio_channel_prepares_secrets_as_server_uid`, `tests/integration/test_mcp_service.py::test_stdio_start_is_refused_when_uid_matches_agent_code`, `tests/unit/test_mcp_client.py::test_stdio_channel_refuses_when_uid_matches_agent_code` |
| 55 | Метрики, спаны и логи вызовов не раскрывают имена MCP-серверов и их тулзов | закрыт | `tests/unit/test_metrics_tools.py::test_tool_label_hides_mcp_server_and_tool_names`, `tests/integration/test_mcp_service.py::test_call_metrics_contain_no_server_or_tool_names`, `tests/integration/test_tools_executor_guards.py::test_span_and_log_use_service_tool_label` |
| 56 | Права Phase 3: чтение тулзов, approval, репозитория и MCP открыто всем ролям, управление — owner и admin, области токенов разделены | закрыт | `tests/unit/test_policy.py::test_phase_three_read_actions_are_open_to_every_role`, `tests/unit/test_policy.py::test_phase_three_manage_actions_belong_to_owner_and_admin`, `tests/unit/test_policy.py::test_phase_three_token_scopes`, `tests/integration/test_tools_routes.py::test_member_cannot_decide`, `tests/integration/test_tools_routes.py::test_member_cannot_change_tool_policy`, `tests/integration/test_repositories_api.py::test_member_cannot_change_repository`, `tests/integration/test_mcp_servers_api.py::test_member_can_read_servers_but_not_change_them` |
| 57 | Изменяющие маршруты тулзов, approval, репозитория и MCP требуют CSRF-токен | закрыт | `tests/integration/test_tools_routes.py::test_decision_requires_csrf`, `tests/integration/test_repositories_api.py::test_mutation_requires_csrf`, `tests/integration/test_mcp_servers_api.py::test_mutation_without_csrf_is_denied`, `tests/integration/test_api_security.py::test_every_mutating_route_requires_csrf_token` |
| 58 | Чужой workspace не раскрывается через approval, репозиторий и MCP-серверы | закрыт | `tests/integration/test_tools_routes.py::test_foreign_approval_is_not_found`, `tests/integration/test_repositories_api.py::test_foreign_workspace_returns_not_found`, `tests/integration/test_mcp_servers_api.py::test_foreign_workspace_server_is_not_found` |
| 59 | Саб-агент не порождает саб-агента, его реестр уже родительского, отмена родителя останавливает дочерний ход | закрыт | `tests/integration/test_agent_subagents.py::test_nested_subagent_spawn_is_forbidden`, `tests/integration/test_agent_subagents.py::test_allowed_tools_narrow_subagent_registry`, `tests/integration/test_agent_subagents.py::test_parent_cancellation_stops_subagent`, `tests/unit/test_agent_subagents.py::test_subagent_registry_excludes_spawn_tool` |
| 60 | Вызов MCP: таймаут, неизвестный тулз и ошибка протокола дают ошибку тулза без падения хода | закрыт | `tests/unit/test_mcp_client.py::test_client_timeout_breaks_the_call`, `tests/unit/test_mcp_client.py::test_call_tool_with_protocol_error_is_error_result`, `tests/integration/test_mcp_service.py::test_call_with_unknown_tool_returns_error` |
| 61 | Тексты офиса не попадают в журнал: реестр событий отклоняет название и описание задачи, текст комментария, вопроса, ответа, описание результата приёмки, значения payload handoff и содержимое артефакта | закрыт | `tests/unit/test_office_events.py::test_task_title_and_description_are_rejected`, `tests/unit/test_office_events.py::test_comment_text_is_rejected`, `tests/unit/test_office_events.py::test_question_text_is_rejected`, `tests/unit/test_office_events.py::test_answer_text_is_rejected`, `tests/unit/test_office_events.py::test_acceptance_result_description_is_rejected`, `tests/unit/test_office_events.py::test_handoff_payload_values_are_rejected`, `tests/unit/test_office_events.py::test_artifact_content_is_rejected` |
| 62 | Тексты задачи и комментария не попадают в журнал через маршруты API | закрыт | `tests/integration/test_office_task_routes.py::test_comment_text_is_not_in_journal`, `tests/integration/test_office_task_routes.py::test_task_text_is_not_in_journal` |
| 63 | Значения payload handoff в событие не попадают: публикуется только размер payload | закрыт | `tests/unit/test_office_events.py::test_handoff_payload_values_are_rejected`, `tests/integration/test_workflow_handoff.py::test_handoff_in_run_records_outcome_and_envelope` |
| 64 | Тексты вопроса и ответа не попадают в события и метрики | закрыт | `tests/integration/test_office_questions.py::test_question_and_answer_text_absent_from_events_and_metrics` |
| 65 | Содержимое артефакта не попадает в события и метрики | закрыт | `tests/integration/test_office_artifacts.py::test_artifact_content_absent_from_events_and_metrics` |
| 66 | Шаг в ожидании человека: тексты не попадают в события, метрики, логи и спаны, а спан `office.step` несёт только идентификаторы | закрыт | `tests/integration/test_office_step_waiting.py::test_step_span_carries_identifiers_without_content`, `tests/integration/test_office_step_waiting.py::test_step_waiting_keeps_texts_out_of_events_metrics_logs_and_spans` |
| 67 | Событие уведомления содержит только идентификаторы | закрыт | `tests/integration/test_office_notifications.py::test_notification_created_event_contains_identifiers_only` |
| 68 | Секреты не попадают в системный промпт роли | закрыт | `tests/unit/test_office_prompts.py::test_prompt_does_not_contain_secret_values` |
| 69 | История сессии роли изолирована от общей переписки проекта и собирает контекст узла через `office/context.py` | закрыт | `tests/integration/test_office_role_sessions.py::test_role_sessions_are_not_in_project_session_list`, `tests/integration/test_office_role_sessions.py::test_role_prompt_reaches_model_request` |
| 70 | Права офиса: чтение открыто всем ролям, запись — owner, admin и member; области токенов разделены | закрыт | `tests/unit/test_policy.py::test_office_read_actions_are_open_to_every_role`, `tests/unit/test_policy.py::test_office_write_actions_belong_to_owner_admin_and_member`, `tests/unit/test_policy.py::test_office_token_scopes`, `tests/integration/test_office_task_routes.py::test_viewer_cannot_create_task`, `tests/integration/test_office_task_routes.py::test_viewer_can_read_tasks`, `tests/integration/test_office_task_routes.py::test_token_scope_limits_task_read` |
| 71 | Чужой workspace и чужой проект не раскрываются в маршрутах задач, вопросов, подтверждений, артефактов, уведомлений и каталога ролей | закрыт | `tests/integration/test_office_task_routes.py::test_task_of_foreign_workspace_is_not_found`, `tests/integration/test_office_task_routes.py::test_project_of_foreign_workspace_is_not_found`, `tests/integration/test_office_question_routes.py::test_list_of_foreign_project_is_not_found`, `tests/integration/test_office_question_routes.py::test_answer_of_foreign_question_is_not_found`, `tests/integration/test_office_approval_routes.py::test_queue_of_foreign_project_is_not_found`, `tests/integration/test_office_approval_routes.py::test_foreign_approval_is_not_found`, `tests/integration/test_office_artifact_routes.py::test_artifact_of_foreign_workspace_is_not_found`, `tests/integration/test_office_artifact_routes.py::test_artifact_of_restricted_project_is_not_found`, `tests/integration/test_office_notification_routes.py::test_notification_of_other_workspace_is_not_found`, `tests/integration/test_office_roles_catalog.py::test_catalog_of_foreign_project_is_not_found` |
| 72 | Изменяющие маршруты офиса требуют CSRF-токен; токен с областью записи работает без CSRF | закрыт | `tests/integration/test_office_task_routes.py::test_session_write_requires_csrf`, `tests/integration/test_office_task_routes.py::test_token_writes_task_without_csrf`, `tests/integration/test_office_question_routes.py::test_answer_requires_csrf`, `tests/integration/test_office_approval_routes.py::test_decide_requires_csrf`, `tests/integration/test_office_notification_routes.py::test_mutation_requires_csrf` |
| 73 | Решение по подтверждению атомарно: повторное решение и решение после истечения срока — 409, member не решает | закрыт | `tests/integration/test_office_approval_routes.py::test_second_decision_conflicts`, `tests/integration/test_office_approval_routes.py::test_decision_after_expiry_conflicts`, `tests/integration/test_office_approval_routes.py::test_member_cannot_decide` |
| 74 | Ответ на вопрос атомарен: повторный ответ — 409, пустой ответ — 400, viewer не отвечает | закрыт | `tests/integration/test_office_question_routes.py::test_second_answer_conflicts`, `tests/integration/test_office_question_routes.py::test_empty_answer_is_validation_error`, `tests/integration/test_office_question_routes.py::test_viewer_cannot_answer` |
| 75 | Ожидание человека ограничено сроком и отменой хода; второй ожидающий вопрос в шаге — 409 | закрыт | `tests/integration/test_office_questions.py::test_wait_expires_after_timeout`, `tests/integration/test_office_questions.py::test_wait_cancels_when_turn_is_cancelled`, `tests/integration/test_office_questions.py::test_second_pending_question_in_step_conflicts`, `tests/integration/test_office_questions.py::test_cancel_pending_questions_cancels_waiting_questions` |
| 76 | Handoff: получатель и payload проверяются по контракту до записи; запрещённая пара, лишние и недостающие поля отклоняются | закрыт | `tests/unit/test_office_handoff.py::test_validate_handoff_payload_rejects_not_allowed_recipient`, `tests/unit/test_office_handoff.py::test_validate_handoff_payload_rejects_extra_field`, `tests/unit/test_office_handoff.py::test_validate_handoff_payload_rejects_missing_field`, `tests/integration/test_workflow_handoff.py::test_handoff_without_edge_returns_handoff_not_allowed`, `tests/integration/test_workflow_handoff.py::test_handoff_with_invalid_output_schema_returns_loc` |
| 77 | Набор тулзов роли, право на приёмку и цели handoff соответствуют таблице дизайна; каталог ролей отдаёт те же наборы | закрыт | `tests/unit/test_office_roles.py::test_role_tool_sets_match_design_table`, `tests/unit/test_office_roles.py::test_role_tools_reference_existing_tool_names`, `tests/unit/test_office_roles.py::test_can_request_acceptance_matches_tool_set`, `tests/unit/test_office_roles.py::test_handoff_targets_match_design_table`, `tests/integration/test_office_roles_catalog.py::test_catalog_matches_design_tool_sets` |
| 78 | Уведомления получают только участники с правом: ответ на вопрос, решение по приёмке, запись в задачу; закрытый проект уведомляет только своих участников | закрыт | `tests/integration/test_office_notifications.py::test_question_notification_reaches_participants_with_answer_right`, `tests/integration/test_office_notifications.py::test_acceptance_notification_reaches_only_approvers`, `tests/integration/test_office_notifications.py::test_task_notifications_reach_participants_with_task_write`, `tests/integration/test_office_notifications.py::test_restricted_project_notifies_only_its_participants` |
| 79 | Приёмка: подтверждение закрывает задачу, отклонение возвращает её в работу; вопрос не снимает ожидание приёмки | закрыт | `tests/integration/test_office_acceptance.py::test_approved_acceptance_moves_task_to_done`, `tests/integration/test_office_approval_routes.py::test_decide_denies_acceptance`, `tests/integration/test_office_question_routes.py::test_answer_keeps_task_awaiting_acceptance` |
| 80 | Лимит шагов задачи: превышение блокирует задачу, новый шаг не создаётся | закрыт | `tests/integration/test_office_tools.py::test_step_limit_blocks_task_and_keeps_error_code`, `tests/integration/test_workflow_handoff.py::test_handoff_second_call_returns_handoff_already_done` |
| 81 | Восстановление шагов: ход с потерянным исполнителем закрывается, шаг с живым исполнителем и шаг в итоге не трогаются | закрыт | `tests/integration/test_worker_recovery.py::test_recover_finishes_step_with_lost_executor`, `tests/integration/test_worker_recovery.py::test_recover_keeps_step_with_live_executor`, `tests/integration/test_worker_recovery.py::test_recover_keeps_step_in_final_state`, `tests/integration/test_worker_recovery.py::test_worker_run_turn_marks_step_running_and_closes_it` |
| 82 | Артефакт pull request создаётся в той же транзакции, что и запись PR, и только для шага задачи | закрыт | `tests/integration/test_git_tools.py::test_open_pr_in_step_creates_pull_request_artifact`, `tests/integration/test_git_tools.py::test_open_pr_outside_step_creates_no_artifact` |
| 83 | Чтение артефактов и уведомлений не публикует событий и не раскрывает чужой workspace | закрыт | `tests/integration/test_office_artifact_routes.py::test_reading_artifacts_publishes_no_events`, `tests/integration/test_office_artifacts.py::test_list_task_artifacts_hides_other_workspace`, `tests/integration/test_office_artifacts.py::test_get_artifact_hides_other_workspace`, `tests/integration/test_office_notification_routes.py::test_mark_read_of_foreign_notification_is_not_found` |
| 84 | Тулзы вопроса, приёмки и артефакта вне шага задачи отклоняются: у хода основной сессии шага нет | закрыт | `tests/integration/test_office_questions.py::test_ask_human_tool_outside_step_is_invalid_arguments`, `tests/integration/test_office_artifacts.py::test_artifact_create_tool_outside_step_requires_task_id` |
| 85 | Отмена задачи запрашивает отмену хода шага и закрывает его ожидающие вопросы и подтверждения; песочницу отменённого хода останавливает воркер | закрыт | `tests/integration/test_office_step_cancel.py::test_cancel_task_requests_turn_cancel_and_cancels_step`, `tests/integration/test_office_step_cancel.py::test_cancel_task_cancels_queued_turn_before_it_starts`, `tests/integration/test_office_step_cancel.py::test_cancelled_turn_stops_sandbox` |
| 86 | Режим песочницы (`BERRY_SANDBOX_DOCKER_MODE`): в production запрещены корневой сокет и прокси, в режиме `rootless` код агента не работает от root | закрыт | `tests/unit/test_config_validation.py::test_production_rejects_local_rootful_mode`, `tests/unit/test_config_validation.py::test_production_rejects_proxy_mode`, `tests/unit/test_config_validation.py::test_rootless_mode_rejects_root_agent_identity` |
| 87 | Адрес демона с учётными данными не попадает в логи, метрики, спаны и события | закрыт | `tests/unit/test_sandbox_driver.py::test_daemon_error_without_credentials`, `tests/unit/test_sandbox_driver.py::test_container_gets_mode_and_not_the_address`, `tests/unit/test_metrics_tools.py::test_daemon_metric_hides_the_daemon_address` |
| 88 | Недоступность демона песочницы видна в наблюдаемости (метрика `sandbox_daemon_reachable`), а тулзы песочницы отвечают кодом `sandbox_unavailable` | закрыт | `tests/integration/test_worker_sandbox_daemon.py::test_worker_startup_checks_daemon`, `tests/integration/test_worker_sandbox_daemon.py::test_periodic_check_reports_unreachable_daemon`, `tests/integration/test_sandbox_proxy.py::test_proxy_unavailable_is_reported` |
| 89 | В режиме `remote` рабочая копия проверяется на хосте демона: расхождение путей не считается рабочей песочницей | закрыт | `tests/integration/test_sandbox_remote_host.py::test_remote_mode_requires_workspace_path` |
| 90 | Матрица ролей, прав и PAT-скоупов v2 согласована с policy-слоем и документацией (`is_superadmin`, разделённые `approval.decide_*`, `imp.triage` для `owner`/`admin`) | закрыт | `tests/unit/test_policy.py::test_v2_roles_and_actions_are_consistent`, `tests/integration/test_v2_iam_security.py::test_viewer_creating_workspace_does_not_become_superadmin` |
| 91 | Операции обслуживания (бэкап, восстановление, обновление) выполняет оператор через CLI и контейнеры: сетевого маршрута для них нет | закрыт | `tests/integration/test_api_security.py::test_no_backup_or_restore_routes_are_exposed` |
| 92 | Запуск песочниц без корневого доступа к демону Docker: профили `rootless` и `remote` не дают воркеру корневой сокет | закрыт | `tests/unit/test_compose_sandbox.py::test_rootless_profile_has_no_root_socket`, `tests/unit/test_compose_sandbox.py::test_remote_profile_has_no_docker_socket_at_all`, `tests/unit/test_sandbox_driver.py::test_rootless_mode_uses_user_socket`, `tests/unit/test_config_validation.py::test_rootless_mode_requires_explicit_agent_identity` |
| 93 | Durable suspend/resume и изолированные очереди воркера: ожидание человека не удерживает слот воркера, split-brain lease и poison pill отсекаются | закрыт | `tests/integration/test_v2_worker_runtime.py::test_workflow_loop_isolated_from_default_queue_and_drains_on_stop`, `tests/integration/test_v2_worker_runtime.py::test_split_brain_lease_takeover_cancels_stale_worker_and_fences_finalization`, `tests/integration/test_v2_worker_runtime.py::test_poison_pill_job_dead_lettered_and_turn_hook_finalizes_orphan`, `tests/integration/test_worker_observability.py::test_pool_gauges_match_pool_state` |
| 94 | Время ожидания человека измеряется без содержимого переписки: метрика содержит только вид ожидания | закрыт | `tests/integration/test_worker_observability.py::test_wait_metric_contains_only_kind_label`, `tests/unit/test_production_ops_v2.py::test_split_api_and_worker_metrics_registries` |
| 95 | Бэкап: мастер-ключ и расшифрованные секреты не попадают в дамп, в вывод процедуры и в текст ошибок восстановления | закрыт | `tests/integration/test_backup_secrets.py::test_backup_archive_contains_no_master_key_and_only_encrypted_secrets`, `tests/integration/test_backup_secrets.py::test_backup_procedure_output_contains_no_secrets`, `tests/integration/test_backup_secrets.py::test_restore_error_text_contains_no_secrets`, `tests/integration/test_backup_secrets.py::test_restore_divergence_report_contains_no_secrets` |
| 96 | Восстановление проверяется: счётчики состояния и контрольная сумма журнала событий сверяются с исходной базой, расхождение даёт ненулевой код | закрыт | `tests/integration/test_backup_restore.py::test_restore_matches_source_database`, `tests/integration/test_backup_restore.py::test_restore_reports_divergence` |
| 97 | Файл бэкапа доступен только владельцу и хранится вне репозитория | закрыт | `tests/integration/test_backup_restore.py::test_backup_creates_dump_with_owner_only_rights`, `tests/integration/test_backup_restore.py::test_backup_refuses_path_inside_repository`, `tests/unit/test_backup_restore.py::test_backup_path_inside_repository_is_rejected` |
| 98 | Закрытый проект не раскрывается в очередях workspace: вопросы, подтверждения и счётчики пусты для участника без доступа к нему | закрыт | `tests/integration/test_surface_stream_security.py::test_workspace_queues_hide_restricted_project` |
| 99 | Закрытый проект не раскрывается в общей очереди подтверждений: участник без доступа к нему не видит его подтверждений | закрыт | `tests/integration/test_surface_stream_security.py::test_approval_queue_hides_restricted_project` |
| 100 | Явный фильтр по закрытому проекту не раскрывает проект: очередь workspace и общая очередь подтверждений отвечают 404 | закрыт | `tests/integration/test_surface_stream_security.py::test_restricted_project_filter_is_not_found` |
| 101 | Уведомление видно только получателю: список событий и история сущности не отдают чужое уведомление | закрыт | `tests/integration/test_surface_stream_security.py::test_event_list_hides_notification_of_another_user`, `tests/integration/test_surface_stream_security.py::test_entity_history_hides_notification_of_another_user` |
| 102 | Получатель отбирается до ограничения выборки: чужое уведомление не занимает место в странице событий | закрыт | `tests/integration/test_surface_stream_security.py::test_event_list_filters_recipient_before_limit` |
| 103 | Поток поверхностей доставляет уведомление только получателю, сужается до проекта и требует области `events:read` | закрыт | `tests/integration/test_surface_stream.py::test_notification_is_delivered_only_to_recipient`, `tests/integration/test_surface_stream.py::test_stream_narrows_to_project`, `tests/integration/test_surface_stream.py::test_stream_without_events_read_scope_is_denied` |
| 104 | Тексты офиса и payload поверхностей не попадают в события, поток, метрики и спаны | закрыт | `tests/unit/test_office_surfaces.py::test_event_payloads_carry_no_texts`, `tests/unit/test_office_surfaces.py::test_surface_metrics_carry_no_payload`, `tests/unit/test_office_surfaces.py::test_surface_span_carries_only_event_type`, `tests/integration/test_surface_stream.py::test_stream_payload_has_no_texts_and_observability_has_no_payload` |
| 105 | Права Phase 6: области токенов разделены — `surfaces:read` для реестра поверхностей, `events:read` для потока, очереди требуют областей чтения вопросов и подтверждений | закрыт | `tests/unit/test_policy.py::test_surface_read_scope_is_separate_from_stream_scope`, `tests/integration/test_office_queues_routes.py::test_queues_without_scope_is_denied`, `tests/integration/test_office_queues_routes.py::test_queues_without_approval_scope_is_denied`, `tests/integration/test_surfaces_routes.py::test_surfaces_route_without_scope_is_denied` |
| 106 | Чужой workspace и чужой проект не раскрываются в маршрутах Phase 6: реестр поверхностей, очереди и поток | закрыт | `tests/integration/test_surfaces_routes.py::test_surfaces_route_of_foreign_project_is_not_found`, `tests/integration/test_office_queues_routes.py::test_queues_of_foreign_workspace_is_not_found`, `tests/integration/test_surface_stream.py::test_stream_of_foreign_workspace_is_not_found` |
| 107 | Секреты настроек не отдаются в ответы API: ключ провайдера, токен репозитория и секреты MCP-сервера возвращаются только масками и именами | закрыт | `tests/integration/test_providers_api.py::test_owner_creates_provider_and_gets_only_the_mask`, `tests/integration/test_git_repositories.py::test_token_is_encrypted_and_masked`, `tests/integration/test_mcp_service.py::test_secrets_are_encrypted_and_names_stay_open` |
| 108 | Доказательства IMP и находок состоят из чисел, кодов и идентификаторов: текстовые и неизвестные поля отклоняются | закрыт | `tests/unit/test_coo_improvements.py::test_evidence_has_no_text_fields`, `tests/unit/test_coo_improvements.py::test_validate_evidence_rejects_text_field`, `tests/unit/test_coo_improvements.py::test_validate_evidence_rejects_nested_text_field`, `tests/unit/test_coo_findings.py::test_text_value_is_rejected`, `tests/integration/test_coo_improvements.py::test_evidence_with_text_fields_is_rejected` |
| 109 | Тексты задач, вопросов, ответов и значения payload handoff не попадают в контекст и промпт хода COO, в находки и в доказательства IMP | закрыт | `tests/integration/test_coo_analysis.py::test_turn_context_has_no_private_texts`, `tests/integration/test_coo_improvements.py::test_evidence_has_no_task_question_and_handoff_texts` |
| 110 | События COO и уведомления о предложении не содержат текстов: только идентификаторы, числа, коды и длины; классы удержания заданы реестром | закрыт | `tests/unit/test_coo_events.py::test_payload_with_private_text_is_rejected`, `tests/unit/test_coo_events.py::test_definitions_cover_designed_types_and_retention_classes`, `tests/integration/test_coo_imp_notifications.py::test_imp_notification_event_contains_identifiers_only`, `tests/integration/test_coo_imp_routes.py::test_owner_accepts_improvement_and_audit_event_is_published` |
| 111 | Метрики, находки, анализ и предложения улучшения не раскрывают чужой workspace: ответ 404 | закрыт | `tests/integration/test_coo_metrics_routes.py::test_foreign_project_is_not_disclosed`, `tests/integration/test_coo_findings_routes.py::test_foreign_project_is_not_disclosed`, `tests/integration/test_coo_imp_routes.py::test_foreign_workspace_is_not_disclosed`, `tests/integration/test_coo_analysis.py::test_manual_run_returns_analysis_and_requires_coo_run` |
| 112 | Закрытый проект не раскрывается в маршрутах метрик, находок и списка предложений: участник без явного доступа получает 404, список ограничен видимыми проектами | закрыт | `tests/integration/test_coo_metrics_routes.py::test_restricted_project_is_not_disclosed`, `tests/integration/test_coo_findings_routes.py::test_restricted_project_is_not_disclosed`, `tests/integration/test_coo_imp_routes.py::test_list_hides_improvements_of_restricted_project`, `tests/integration/test_coo_imp_routes.py::test_explicit_grant_opens_restricted_project_improvements` |
| 113 | Права Phase 7: чтение метрик и находок открыто всем ролям, запуск анализа — owner и admin, триаж IMP — owner, admin и member; области personal access token разделены | закрыт | `tests/unit/test_policy.py::test_coo_and_imp_permissions`, `tests/unit/test_policy.py::test_coo_and_imp_token_scopes`, `tests/integration/test_coo_metrics_routes.py::test_token_scope_is_required`, `tests/integration/test_coo_findings_routes.py::test_token_scope_is_required`, `tests/integration/test_coo_imp_routes.py::test_token_scope_is_required_for_read`, `tests/integration/test_coo_imp_routes.py::test_convert_requires_task_create_scope` |
| 114 | Изменяющие маршруты COO и IMP требуют CSRF-токен, отказ в триаже фиксируется событием отказа | закрыт | `tests/integration/test_coo_analysis.py::test_manual_run_without_csrf_is_refused`, `tests/integration/test_coo_imp_routes.py::test_decision_requires_triage_right`, `tests/integration/test_api_security.py::test_every_mutating_route_requires_csrf_token` |
| 115 | Тулз создания IMP не доверяет числам модели и принимает только находки своего проекта и своего анализа | закрыт | `tests/integration/test_coo_imp_tool.py::test_model_cannot_substitute_numbers`, `tests/integration/test_coo_imp_tool.py::test_tool_reports_invalid_findings`, `tests/integration/test_coo_improvements.py::test_finding_of_another_project_is_rejected`, `tests/integration/test_coo_improvements.py::test_finding_of_another_analysis_is_rejected` |
| 116 | Поверхность предложения улучшения открывается только для предложения своего проекта | закрыт | `tests/integration/test_office_open_surface.py::test_improvement_of_other_project_is_rejected_without_event` |

| 117 | Содержимое плана, payload попыток и описание изменений плана не попадают в события: в журнал идут размеры и счётчики | закрыт | `tests/unit/test_workflow_events.py::test_plan_contents_are_rejected`, `tests/unit/test_workflow_events.py::test_attempt_payload_values_are_rejected`, `tests/unit/test_workflow_events.py::test_plan_change_description_is_rejected`, `tests/unit/test_workflow_events.py::test_version_created_keeps_plan_size_only`, `tests/unit/test_workflow_events.py::test_attempt_started_keeps_payload_size_only`, `tests/integration/test_workflow_observability.py::test_plan_contents_and_attempt_payload_stay_out_of_observability` |
| 118 | Права на планы, прогоны и бюджет: чтение открыто всем ролям, запись — owner, admin и member; отказ публикуется событием аудита | закрыт | `tests/unit/test_policy.py::test_workflow_read_is_open_to_every_role`, `tests/unit/test_policy.py::test_workflow_write_belongs_to_owner_admin_and_member`, `tests/integration/test_workflow_plan_routes.py::test_read_is_allowed_for_every_role`, `tests/integration/test_workflow_plan_routes.py::test_write_is_denied_for_viewer`, `tests/integration/test_workflow_plan_routes.py::test_write_is_allowed_for_member`, `tests/integration/test_workflow_run_routes.py::test_read_is_allowed_for_every_role`, `tests/integration/test_workflow_run_routes.py::test_write_is_denied_for_viewer`, `tests/integration/test_workflow_run_routes.py::test_write_is_allowed_for_member` |
| 119 | Области personal access token `workflows:read` и `workflows:write` разделяют чтение и запись плана и прогона | закрыт | `tests/unit/test_policy.py::test_workflow_token_scopes`, `tests/integration/test_workflow_plan_routes.py::test_token_without_workflow_scope_is_denied`, `tests/integration/test_workflow_run_routes.py::test_token_without_workflow_scope_is_denied`, `tests/integration/test_workflow_run_routes.py::test_token_with_workflow_scope_is_allowed` |
| 120 | План, прогон и попытки чужого workspace не раскрываются: 404, в том числе подтверждение смены версии плана без сессии | закрыт | `tests/integration/test_workflow_plan_routes.py::test_foreign_task_is_not_found`, `tests/integration/test_workflow_run_routes.py::test_get_run_of_foreign_task_is_not_found`, `tests/integration/test_workflow_run_routes.py::test_restart_of_foreign_task_is_not_found`, `tests/integration/test_workflow_run_routes.py::test_change_budget_of_foreign_task_is_not_found`, `tests/integration/test_office_approval_routes.py::test_plan_change_approval_of_foreign_task_is_not_found` |
| 121 | Отмена прогона отменяет попытку и ход, а отменённый ход останавливает песочницу | закрыт | `tests/integration/test_workflow_runs.py::test_cancel_run_cancels_attempt_and_turn`, `tests/integration/test_workflow_cancel.py::test_cancel_task_with_active_attempt_cancels_run`, `tests/integration/test_office_step_cancel.py::test_cancelled_turn_stops_sandbox` |
| 122 | Идемпотентность задач движка: повтор `workflow.node`, `workflow.advance` и `workflow.cancel_run` не меняет прогон | закрыт | `tests/integration/test_workflow_engine.py::test_node_job_is_idempotent`, `tests/integration/test_workflow_engine.py::test_repeated_advance_signal_changes_nothing`, `tests/integration/test_workflow_engine.py::test_two_advance_signals_create_one_attempt`, `tests/integration/test_workflow_cancel.py::test_cancel_handler_repeat_does_not_change_run` |
| 123 | Спан `workflow.node` содержит только тип ноды, её ключ и номер попытки: содержимое плана и payload в спаны не попадают | закрыт | `tests/integration/test_workflow_observability.py::test_node_span_carries_node_identifiers_without_content` |
| 124 | Лимит и накопленный расход токенов остаются в событиях бюджета после редакции секретов | закрыт | `tests/unit/test_redaction.py::test_workflow_budget_counters_are_not_treated_as_secrets`, `tests/integration/test_workflow_observability.py::test_budget_events_keep_token_counters_after_redaction` |
| 125 | URL прокси провайдера хранится зашифрованным (отдельный AAD `model_provider_proxy`), участвует в `berry crypto rewrap`, возвращается только маской и не попадает в логи, события, ошибки и бэкап | закрыт | `tests/unit/test_crypto.py::test_provider_proxy_aad_is_isolated_from_api_key_aad`, `tests/unit/test_crypto.py::test_rewrap_all_secrets_rotates_provider_proxy_url`, `tests/unit/test_logging_context.py::test_proxy_url_credentials_are_masked_in_logs`, `tests/unit/test_events_registry.py::test_provider_event_carries_has_proxy_and_drops_proxy_url`, `tests/unit/test_provider_connection.py::test_proxy_error_is_reported_as_unavailable_without_leaking_credentials`, `tests/unit/test_adapter_errors.py::test_proxy_auth_failure_maps_to_unavailable_without_leaking_credentials`, `tests/integration/test_providers.py::test_provider_proxy_is_encrypted_masked_preserved_and_cleared` |
| 126 | Сетевая политика прокси провайдера блокирует link-local, cloud metadata и DNS rebinding хоста прокси, сохраняя локальный DNS-pinning целевого `base_url` и разделение TLS SNI для `http`/`https`/`socks5` | закрыт | `tests/unit/test_provider_urls.py::test_validate_provider_proxy_url_rejects_blocked_addresses`, `tests/unit/test_provider_urls.py::test_pinned_ssrf_transport_blocks_proxy_dns_rebinding_to_metadata`, `tests/unit/test_provider_urls.py::test_pinned_ssrf_transport_blocks_private_target_even_with_proxy`, `tests/unit/test_provider_urls.py::test_pinned_ssrf_transport_https_proxy_separates_proxy_and_target_sni`, `tests/unit/test_provider_urls.py::test_pinned_ssrf_transport_socks5_proxy_pins_ip_and_verifies_target_sni` |

## Требования к эксплуатации

- HTTPS в production: `BERRY_SESSION_COOKIE_SECURE=true`; при `false` процесс не стартует (пункт 20).
- `BERRY_TRUST_PROXY_HEADERS=true` включайте только за обратным прокси, который переписывает
  `X-Forwarded-For` и не пускает клиентов напрямую: иначе источник подменяется клиентом (пункт 19).
- `/metrics` публикуется только во внутренней сети; `/api/diagnostics` доступен владельцам установки.
- Секреты окружения не коммитятся: `.env` в `.gitignore`, шаблон — `deploy/.env.example`.
- Резервное копирование БД по расписанию и регулярная проверка восстановления (`docs/OPERATIONS.md`).
- Значения rate limit и сроков хранения задаются переменными окружения, а не кодом.
- `BERRY_MASTER_KEY` обязателен в production (пункт 29); в development без него провайдеры не создаются.
- `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS=true` включайте только там, где провайдеры работают во
  внутренней сети (локальные Ollama, vLLM, фиктивный провайдер e2e). Остаточный риск DNS rebinding
  закрывается сетевой политикой деплоя: API не должен иметь доступа к внутренним сервисам, которые
  не являются провайдерами моделей.
- Фиктивный провайдер предназначен для разработки и e2e: не публикуйте его наружу.
- Воркеру нужен доступ к Docker и каталог песочниц на запись (`BERRY_SANDBOX_ROOT`,
  `BERRY_SANDBOX_HOST_ROOT`). Образ `BERRY_SANDBOX_IMAGE` не должен содержать секретов установки:
  код агента исполняется в нём без сети (пункт 38). В compose группу сокета Docker задаёт
  `BERRY_DOCKER_GID`, а владельца каталога песочниц — сервис `sandbox-init`. В образе
  воркера должен быть CLI `docker`: сокет без клиента песочницу не запускает, и тулзы
  отвечают `sandbox_unavailable`.
- `BERRY_SANDBOX_UID` и `BERRY_SANDBOX_GID` задают uid кода агента; он не должен совпадать с
  `BERRY_SANDBOX_MCP_UID`, иначе stdio-сервер MCP получает доступ к файлам агента и его запуск
  отклоняется (пункт 54).
- `BERRY_GIT_ALLOW_LOCAL_REPOS` и `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS` включайте только в
  разработке и e2e: в production их запрещает конфигурация (пункты 30, 52).
- Фиктивные git-хост и MCP-сервер предназначены для разработки и e2e: не публикуйте их наружу.

## Остаточные риски Phase 3

- Второй рубеж проверки пути (реальный путь открытого дескриптора) работает только на платформах
  с `/proc/self/fd` или `/dev/fd`; на остальных защиту даёт обход пути по компонентам с
  `O_NOFOLLOW` (пункт 40).
- Имена HTTP-заголовков MCP-серверов не валидируются: значения шифруются, имена передаются
  клиенту как есть, неверные отклоняет HTTP-клиент при вызове.
- Воркер управляет контейнерами через Docker: компрометация воркера даёт доступ к Docker-хосту.
  В production корневой сокет и прокси запрещены (пункт 86), но в режимах `rootless` и
  `remote` побег из песочницы даёт права пользователя воркера, а не root хоста.

## Остаточные риски Phase 4

- Тексты задач, комментариев, вопросов, ответов и содержимое артефактов хранятся в БД открытым
  текстом: их читают участники с правом чтения задачи, а чужой workspace не раскрывается (пункт 71).
- Системный промпт роли получает название и описание задачи, входной handoff, артефакты и ответы
  на вопросы: это содержимое уходит провайдеру модели. Секреты установки в промпт не попадают
  (пункт 68), но сам провайдер должен быть доверенным.
- Ход, ждущий ответа человека, держит исполнителя воркера: выделенный пул ходов ожидания — Phase 6.
- Ожидание человека ограничено сроком вопроса и подтверждения: истёкший срок закрывает ход отказом,
  а не оставляет задачу в подвешенном состоянии (пункт 75).

## Остаточные риски Phase 5

- Содержимое плана и payload попыток хранятся в БД открытым текстом: их читают участники с правом
  чтения плана, а чужой workspace не раскрывается (пункт 120).
- Воркер управляет песочницами прогонов через Docker: компрометация воркера даёт доступ к
  Docker-хосту. Запуск песочниц без такого доступа — Phase 8.
- Счётчики расхода и токенов прогона попадают в журнал событий (`workflow.run_finished`,
  `workflow.budget_changed`, `workflow.budget_exhausted`): их видит участник workspace с правом
  чтения событий. Содержимое плана, payload попыток и описания изменений в журнал не попадают
  (пункт 117).

## Остаточные риски Phase 8

Ревью безопасности песочницы и секретов Phase 8 проведено по коду и тестам фазы: ниже
остаточные риски и решение по каждому. Закрытие пункта подтверждает человек — автоматические
проверки покрывают известные каналы утечки, но не заменяют подтверждённое ревью.

- Риск: в режиме `local_rootful` воркер управляет контейнерами через корневой сокет Docker,
  поэтому компрометация воркера даёт права root на хосте. Решение: в production режим
  запрещён (пункт 86), а для локальной установки оператор выбирает профиль `rootless` или
  `remote` без корневого сокета (пункт 92).
- Риск: в режиме `remote` песочница и её рабочая копия живут на другом хосте, и изоляция
  зависит от его конфигурации и сетевой политики. Решение: режим требует явного пути рабочей
  копии и проверяет её после старта (пункт 89), а профиль установки не даёт воркеру корневой
  сокет (пункт 92).
- Риск: мастер-ключ шифрования секретов не ротируется и хранится в окружении процесса, поэтому
  его утечка раскрывает все секреты at rest, включая копии в бэкапах. Решение: мастер-ключ не
  попадает в бэкап, логи, метрики и тексты ошибок (пункт 95), а ротация ключа и внешний
  secrets-менеджер остаются вне scope (design D8).
- Риск: бэкап содержит зашифрованные секреты, поэтому файл копии конфиденциален не меньше самой
  базы. Решение: файл получает права 0600, каталог — 0700, путь внутри репозитория запрещён, а
  мастер-ключ хранится отдельно от копий (пункт 97, `docs/OPERATIONS.md`).
- Риск: расшифрованный ключ провайдера или токен репозитория существует в памяти процесса на
  время вызова, поэтому дамп памяти процесса воркера содержит значение. Решение: значение не
  попадает в логи, события, метрики и промпты (пункты 26, 27), а код агента исполняется в
  отдельном контейнере без сети и без доступа к окружению API; снятие дампов памяти — зона
  оператора.
- Риск: пул ожидания ограничивает число ходов, ждущих человека, но уже начатые ходы при этом
  не отменяются, и при массовом ожидании задачи копятся. Решение: насыщение пула видно в
  метрике и алерте, ход остаётся в активном пуле и не теряется (пункт 93), а срок ожидания
  ограничен (пункт 75).

## Остаточные риски Phase 6

- Чтение журнала workspace не сужено до проектов, видимых участнику: события закрытого проекта видны
  участнику workspace в `GET /api/events`. Payload событий не содержит текстов (пункт 104), поэтому утечка
  ограничена идентификаторами проекта, задачи и сущности. Реестр поверхностей и поток, суженный
  параметром `project_id`, закрытый проект участнику без доступа не отдают (пункты 100, 106).
- Отдельного маршрута `GET /api/events/{event_id}` нет: событие читается диапазоном журнала или историей
  сущности, и обе точки отбирают уведомление по получателю (пункты 101, 102).
- Секреты настроек живут только в backend: ключ провайдера, токен репозитория и секреты MCP-сервера
  API отдаёт масками и именами (пункт 107). Во фронтенде `localStorage` и `sessionStorage` не используются:
  браузер хранит только cookie сессии (httpOnly) и CSRF-cookie, доступную коду страницы по назначению.

## Остаточные риски Phase 7

- Тексты задач, вопросов, ответов, названия и описания предложения улучшения и комментарий
  решения хранятся в БД открытым текстом: их читают участники с правом чтения, а чужой
  workspace и закрытый проект не раскрываются (пункты 111, 112).
- Метрики COO считаются по журналу событий: журнал хранит длительности и коды отказов, но не
  текст причины, поэтому разбор причины требует чтения задачи вручную.
- Анализ COO запускает ход агента: модель получает числа и идентификаторы находок, а не приватные
  тексты; провайдер модели должен оставаться доверенным (пункт 109).
- Список предложений без фильтра по проекту ограничен видимыми проектами: при большом числе
  workspace участника запрос перебирает проекты каждого из них.

## Что не входит в Phase 3

- SSO и внешние IdP: вне scope, auth-слой остаётся расширяемым.
- Ротация мастер-ключа и внешний secrets-менеджер (design D8).
- Почтовая отправка приглашений: администратор копирует ссылку.
- Выделенный пул ходов для ожидания approval (Phase 6).

Чеклист фиксирует, какими тестами закрыт пункт; `scripts/check_docs.py --only security` сверяет, что
все названные тесты существуют. Семантику проверяют сами тесты, поэтому
после ревью безопасности чеклист пополняется новыми пунктами, а не переписывается.

## Как перепроверить

```bash
cd backend && uv run pytest tests/unit tests/integration
cd frontend && pnpm test:e2e
```
