# Security

Ревью безопасности Phase 1 (change `office-foundation`). Каждый пункт чеклиста закрыт и
подкреплён автоматической проверкой: расхождение чеклиста с тестами ловит
`tests/unit/test_security_doc.py`.

## Область ревью

- Секреты: пароли, токены, ключи провайдеров, приватные ключи в логах, трейсах, метриках и событиях.
- Аутентификация: хеширование паролей, серверные сессии, CSRF, rate limit и блокировка.
- Авторизация: RBAC, изоляция workspace, защита роли owner.
- Аудит действий доступа и целостность журнала событий.
- Доступ к диагностике и метрикам.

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

## Требования к эксплуатации

- HTTPS в production: `BERRY_SESSION_COOKIE_SECURE=true`; при `false` процесс не стартует (пункт 20).
- `BERRY_TRUST_PROXY_HEADERS=true` включайте только за обратным прокси, который переписывает
  `X-Forwarded-For` и не пускает клиентов напрямую: иначе источник подменяется клиентом (пункт 19).
- `/metrics` публикуется только во внутренней сети; `/api/diagnostics` доступен владельцам установки.
- Секреты окружения не коммитятся: `.env` в `.gitignore`, шаблон — `deploy/.env.example`.
- Резервное копирование БД по расписанию и регулярная проверка восстановления (`docs/OPERATIONS.md`).
- Значения rate limit и сроков хранения задаются переменными окружения, а не кодом.

## Что не входит в Phase 1

- SSO и внешние IdP: вне scope, auth-слой остаётся расширяемым.
- Шифрование секретов провайдеров at rest (design D8, Phase 2).
- Песочница для кода агентов и approval опасных операций (design D10, Phase 3).
- Почтовая отправка приглашений: администратор копирует ссылку.

Чеклист фиксирует, какими тестами закрыт пункт; `tests/unit/test_security_doc.py` сверяет, что
все пункты закрыты и что названные тесты существуют. Семантику проверяют сами тесты, поэтому
после ревью безопасности чеклист пополняется новыми пунктами, а не переписывается.

## Как перепроверить

```bash
cd backend && uv run pytest tests/unit tests/integration
```
