# Security

Ревью безопасности Phase 1 (change `office-foundation`), Phase 2 (change
`office-agent-runtime`), Phase 3 (change `office-tools-sandbox`), Phase 4 (change `office-core`),
Phase 5 (change `office-workflow-engine`), Phase 6 (change `office-surfaces`), Phase 7
(change `office-coo`) и Phase 8 (change `office-hardening`).
Каждый пункт чеклиста закрыт и подкреплён автоматической проверкой в Rust-крейтах
(`cargo test --workspace --lib`, `berry-api --test postgres_integration`, `berry eval --provider fake`)
и статических проверках (`make check-ai`: `scripts/ai/check_arch.py`, `scripts/ai/check_migrations.py`,
`scripts/ai/check_docs.py`).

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
| 1 | Секреты не попадают в логи: редакция до записи | закрыт | `backend/crates/berry-core/src/redaction.rs`, `backend/crates/berry-core/src/logging.rs` |
| 2 | Секреты не попадают в события event log | закрыт | `backend/crates/berry-events/src/publisher.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| 3 | Пароль хранится только как argon2id-хеш с солью | закрыт | `backend/crates/berry-identity/src/passwords.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| 4 | Сессии серверные, cookie httpOnly, отзыв работает | закрыт | `backend/crates/berry-identity/src/auth.rs`, `backend/crates/berry-api/src/routes/auth.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| 5 | Изменяющие запросы требуют CSRF-токен | закрыт | `backend/crates/berry-api/src/middleware.rs`, `backend/crates/berry-api/src/extractors.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| 6 | Rate limit и временная блокировка входа | закрыт | `backend/crates/berry-identity/src/rate_limit.rs`, `backend/crates/berry-api/src/routes/auth.rs` |
| 7 | RBAC покрыт табличным тестом для всех действий и ролей | закрыт | `backend/crates/berry-identity/src/policy.rs`, `scripts/ai/check_docs.py` (`access`), `scripts/ai/check_arch.py` (`ARCH-BE-002`) |
| 8 | Отказ в доступе публикуется событием | закрыт | `backend/crates/berry-identity/src/events.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| 9 | Чужой workspace не раскрывается (404) | закрыт | `backend/crates/berry-identity/src/workspaces.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| 10 | Роль owner может назначить и снять только owner | закрыт | `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-api/src/routes/members.rs` |
| 11 | Все маршруты API требуют аутентификации, кроме публичных | закрыт | `backend/crates/berry-api/src/router.rs`, `backend/crates/berry-api/src/extractors.rs` |
| 12 | Personal access tokens: хеш, область прав, отзыв | закрыт | `backend/crates/berry-identity/src/secrets.rs`, `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-api/src/routes/tokens.rs` |
| 13 | Приглашения: срок жизни и одно использование | закрыт | `backend/crates/berry-identity/src/auth.rs`, `backend/crates/berry-identity/src/secrets.rs` |
| 14 | Аудит всех действий доступа | закрыт | `backend/crates/berry-identity/src/events.rs`, `scripts/ai/check_docs.py` (`access`) |
| 15 | Журнал событий append-only на уровне БД | закрыт | `backend/sql_migrations/0001_initial_schema.sql`, `scripts/ai/check_migrations.py` (`MIG-004`), `backend/crates/berry-api/tests/postgres_integration.rs` |
| 16 | Глобальные события доступа видны только субъекту и владельцам | закрыт | `backend/crates/berry-events/src/reader.rs`, `backend/crates/berry-api/src/routes/events.rs` |
| 17 | Диагностика по correlation_id доступна только суперадминам (`is_superadmin`) | закрыт | `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-api/src/routes/diagnostics.rs` |
| 18 | Политика удержания не удаляет события аудита раньше срока | закрыт | `backend/crates/berry-events/src/retention.rs` (`cargo test -p berry-events --lib`) |
| 19 | Источник запроса не подменяется клиентом: `X-Forwarded-For` игнорируется без доверия прокси | закрыт | `backend/crates/berry-api/src/middleware.rs`, `backend/crates/berry-identity/src/rate_limit.rs` |
| 20 | Небезопасная конфигурация production останавливает старт | закрыт | `backend/crates/berry-core/src/config.rs` (`cargo test -p berry-core --lib`) |
| 21 | Токен приглашения не попадает в логи и диагностику | закрыт | `backend/crates/berry-core/src/redaction.rs`, `backend/crates/berry-api/src/middleware.rs` |
| 22 | Приглашение используется один раз при параллельных запросах | закрыт | `backend/crates/berry-identity/src/auth.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| 23 | Время ответа на вход не выдаёт существование пользователя | закрыт | `backend/crates/berry-identity/src/auth.rs`, `backend/crates/berry-identity/src/passwords.rs` |
| 24 | Отзыв чужой сессии не читается через event log участником workspace | закрыт | `backend/crates/berry-events/src/reader.rs`, `backend/crates/berry-identity/src/events.rs` |
| 25 | Поток SSE не удерживает соединение пула БД | закрыт | `backend/crates/berry-events/src/fanout.rs`, `backend/crates/berry-api/src/routes/events.rs` |
| 26 | Ключ провайдера хранится только в зашифрованном виде (v2 + kid), ответ содержит маску | закрыт | `backend/crates/berry-core/src/crypto.rs`, `backend/crates/berry-agent/src/providers.rs`, `backend/crates/berry-api/src/routes/providers.rs` |
| 27 | Ключ провайдера не попадает в события, логи и текст ошибок адаптера | закрыт | `backend/crates/berry-events/src/registry.rs`, `backend/crates/berry-agent/src/adapters.rs`, `backend/crates/berry-core/src/redaction.rs` |
| 28 | Неверный мастер-ключ не раскрывает зашифрованное значение | закрыт | `backend/crates/berry-core/src/crypto.rs` (`cargo test -p berry-core --lib`) |
| 29 | Production не стартует без мастер-ключа, неверный формат отклоняется в любом окружении | закрыт | `backend/crates/berry-core/src/config.rs`, `backend/crates/berry-core/src/crypto.rs` |
| 30 | SSRF: base URL проверяется при сохранении и перед каждым вызовом, приватные адреса запрещены без настройки | закрыт | `backend/crates/berry-agent/src/urls.rs`, `backend/crates/berry-agent/src/providers.rs` |
| 31 | HTTP допускается только для внутренних адресов и только при включённой настройке | закрыт | `backend/crates/berry-agent/src/urls.rs` (`cargo test -p berry-agent --lib`) |
| 32 | Проверка подключения возвращает тип ошибки без значения ключа | закрыт | `backend/crates/berry-agent/src/providers.rs`, `backend/crates/berry-api/src/routes/providers.rs` |
| 33 | Права на провайдеров и сессии агентов: member не управляет провайдерами, viewer только читает | закрыт | `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-api/src/routes/providers.rs` |
| 34 | Изменяющие маршруты провайдеров и сессий агентов требуют CSRF-токен | закрыт | `backend/crates/berry-api/src/middleware.rs`, `backend/crates/berry-api/src/routes/providers.rs`, `backend/crates/berry-api/src/routes/agent_sessions.rs` |
| 35 | Текст сообщений и summary не попадают в события event log | закрыт | `backend/crates/berry-events/src/registry.rs`, `backend/crates/berry-agent/src/sessions.rs` |
| 36 | Метрики и span вызова модели не содержат текста сообщений, ключей и идентификаторов пользователей | закрыт | `backend/crates/berry-observability/src/metrics.rs`, `backend/crates/berry-observability/src/spans.rs`, `backend/crates/berry-agent/src/runtime.rs` |
| 37 | Поток SSE сессии агента не удерживает соединение пула БД, истёкший курсор отвечает 409 | закрыт | `backend/crates/berry-agent/src/stream.rs`, `backend/crates/berry-api/src/routes/agent_sessions.rs` |
| 38 | Песочница: контейнер без сети, без capability и без новых привилегий, с лимитами памяти, CPU и процессов | закрыт | `backend/crates/berry-tools/src/sandbox/manager.rs`, `backend/crates/berry-tools/src/egress_proxy.rs` |
| 39 | Ни один вызов docker не использует `--privileged`; служебные команды от root выполняются без расширенных прав | закрыт | `backend/crates/berry-tools/src/sandbox/manager.rs`, `backend/crates/berry-tools/src/sandbox/daemon.rs` |
| 40 | Файловые тулзы не выходят за рабочую копию, в том числе через симлинк, подменённый после проверки; уже открытый файл вне копии отклоняется вторым рубежом | закрыт | `backend/crates/berry-sandbox-agent/src/fs_safe.rs`, `backend/crates/berry-sandbox-agent/src/fs_ops.rs`, `backend/crates/berry-sandbox-agent/tests/cli_integration.rs` |
| 41 | Метаданные git не подменяются кодом агента: запись в `.git` запрещена, подмена восстанавливается или отклоняется | закрыт | `backend/crates/berry-sandbox-agent/src/fs_safe.rs`, `backend/crates/berry-tools/src/sandbox/git_mirror.rs` |
| 42 | Публикуется только ветка песочницы; ветка, не основанная на базовом коммите, отклоняется | закрыт | `backend/crates/berry-tools/src/sandbox/git_mirror.rs`, `backend/crates/berry-tools/src/git.rs` |
| 43 | Уборка: контейнеры помечены метками, сирота без записи удаляется, живая песочница не трогается — в том числе при заблокированной строке и ходе, начатом после снимка | закрыт | `backend/crates/berry-tools/src/sandbox/manager.rs`, `backend/crates/berry-bin/src/wiring.rs` |
| 44 | Песочница останавливается при любом исходе хода; осиротевшая песочница, открытые вызовы и approval закрываются фоновой задачей | закрыт | `backend/crates/berry-tools/src/sandbox/manager.rs`, `backend/crates/berry-agent/src/runtime.rs` |
| 45 | Обязательный approval для `shell_exec`, `git_push` и `git_open_pr`: режим `allowed` отклоняется каталогом, политикой и API | закрыт | `backend/crates/berry-tools/src/policy.rs`, `backend/crates/berry-tools/src/catalog.rs`, `backend/crates/berry-api/src/routes/tools.rs` |
| 46 | Approval у тулзов MCP-серверов не отключается | закрыт | `backend/crates/berry-tools/src/policy.rs`, `backend/crates/berry-tools/src/mcp.rs`, `backend/crates/berry-api/src/routes/mcp_servers.rs` |
| 47 | Решение по approval атомарно: параллельные подтверждение и отклонение дают одно решение, повторное — 409 | закрыт | `backend/crates/berry-office/src/approvals.rs`, `backend/crates/berry-api/src/routes/approvals.rs` |
| 48 | Срок approval не выходит за дедлайн хода; истёкший approval не исполняет тулз | закрыт | `backend/crates/berry-tools/src/executor.rs`, `backend/crates/berry-office/src/approvals.rs` |
| 49 | Аргументы, результаты и секреты вызовов не попадают в журнал событий; комментарий approval хранится только как длина | закрыт | `backend/crates/berry-events/src/registry.rs`, `backend/crates/berry-tools/src/executor.rs`, `backend/crates/berry-office/src/approvals.rs` |
| 50 | Секреты в выводе команд, результатах тулзов и тексте ошибок git маскируются | закрыт | `backend/crates/berry-core/src/redaction.rs`, `backend/crates/berry-tools/src/executor.rs`, `backend/crates/berry-tools/src/git.rs` |
| 51 | Токен репозитория хранится зашифрованным, ответ содержит маску, в событиях и логах токена нет; учётные данные в адресе запрещены | закрыт | `backend/crates/berry-tools/src/git.rs`, `backend/crates/berry-api/src/routes/repositories.rs` |
| 52 | Локальный репозиторий и приватные адреса MCP-серверов допускаются только явной настройкой | закрыт | `backend/crates/berry-tools/src/git.rs`, `backend/crates/berry-tools/src/mcp.rs`, `backend/crates/berry-core/src/config.rs` |
| 53 | Секреты MCP-сервера шифруются, в ответе видны только имена, в логи не попадают; имена переменных и длина значений ограничены | закрыт | `backend/crates/berry-tools/src/mcp.rs`, `backend/crates/berry-api/src/routes/mcp_servers.rs` |
| 54 | stdio-сервер MCP получает секреты через файл, а не аргументы; файл принадлежит uid сервера; запуск от uid кода агента запрещён | закрыт | `backend/crates/berry-tools/src/mcp.rs`, `backend/crates/berry-tools/src/sandbox/manager.rs` |
| 55 | Метрики, спаны и логи вызовов не раскрывают имена MCP-серверов и их тулзов | закрыт | `backend/crates/berry-observability/src/metrics.rs`, `backend/crates/berry-tools/src/executor.rs`, `backend/crates/berry-tools/src/mcp.rs` |
| 56 | Права Phase 3: чтение тулзов, approval, репозитория и MCP открыто всем ролям, управление — owner и admin, области токенов разделены | закрыт | `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-api/src/routes/tools.rs`, `backend/crates/berry-api/src/routes/repositories.rs`, `backend/crates/berry-api/src/routes/mcp_servers.rs` |
| 57 | Изменяющие маршруты тулзов, approval, репозитория и MCP требуют CSRF-токен | закрыт | `backend/crates/berry-api/src/middleware.rs`, `backend/crates/berry-api/src/extractors.rs` |
| 58 | Чужой workspace не раскрывается через approval, репозиторий и MCP-серверы | закрыт | `backend/crates/berry-api/src/routes/approvals.rs`, `backend/crates/berry-api/src/routes/repositories.rs`, `backend/crates/berry-api/src/routes/mcp_servers.rs` |
| 59 | Саб-агент не порождает саб-агента, его реестр уже родительского, отмена родителя останавливает дочерний ход | закрыт | `backend/crates/berry-agent/src/subagents.rs`, `backend/crates/berry-agent/src/runtime.rs` |
| 60 | Вызов MCP: таймаут, неизвестный тулз и ошибка протокола дают ошибку тулза без падения хода | закрыт | `backend/crates/berry-tools/src/mcp.rs`, `backend/crates/berry-tools/src/executor.rs` |
| 61 | Тексты офиса не попадают в журнал: реестр событий отклоняет название и описание задачи, текст комментария, вопроса, ответа, описание результата приёмки, значения payload handoff и содержимое артефакта | закрыт | `backend/crates/berry-events/src/registry.rs`, `backend/crates/berry-office/src/tasks.rs` |
| 62 | Тексты задачи и комментария не попадают в журнал через маршруты API | закрыт | `backend/crates/berry-api/src/routes/tasks.rs`, `backend/crates/berry-office/src/tasks.rs` |
| 63 | Значения payload handoff в событие не попадают: публикуется только размер payload | закрыт | `backend/crates/berry-events/src/registry.rs`, `backend/crates/berry-office/src/tools.rs`, `backend/crates/berry-workflow/src/tools.rs` |
| 64 | Тексты вопроса и ответа не попадают в события и метрики | закрыт | `backend/crates/berry-office/src/questions.rs`, `backend/crates/berry-observability/src/metrics.rs` |
| 65 | Содержимое артефакта не попадает в события и метрики | закрыт | `backend/crates/berry-office/src/artifacts.rs`, `backend/crates/berry-observability/src/metrics.rs` |
| 66 | Шаг в ожидании человека: тексты не попадают в события, метрики, логи и спаны, а спан `office.step` несёт только идентификаторы | закрыт | `backend/crates/berry-office/src/tasks.rs`, `backend/crates/berry-observability/src/spans.rs` |
| 67 | Событие уведомления содержит только идентификаторы | закрыт | `backend/crates/berry-office/src/notifications.rs`, `backend/crates/berry-events/src/registry.rs` |
| 68 | Секреты не попадают в системный промпт роли | закрыт | `backend/crates/berry-office/src/profiles.rs`, `backend/crates/berry-core/src/redaction.rs` |
| 69 | История сессии роли изолирована от общей переписки проекта и собирает контекст узла через `berry-agent/src/context.rs` и `berry-office/src/profiles.rs` | закрыт | `backend/crates/berry-agent/src/sessions.rs`, `backend/crates/berry-agent/src/context.rs`, `backend/crates/berry-office/src/profiles.rs` |
| 70 | Права офиса: чтение открыто всем ролям, запись — owner, admin и member; области токенов разделены | закрыт | `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-api/src/routes/tasks.rs` |
| 71 | Чужой workspace и чужой проект не раскрываются в маршрутах задач, вопросов, подтверждений, артефактов, уведомлений и каталога ролей | закрыт | `backend/crates/berry-api/src/routes/tasks.rs`, `backend/crates/berry-api/src/routes/questions.rs`, `backend/crates/berry-api/src/routes/approvals.rs`, `backend/crates/berry-api/src/routes/artifacts.rs`, `backend/crates/berry-api/src/routes/notifications.rs`, `backend/crates/berry-api/src/routes/roles.rs` |
| 72 | Изменяющие маршруты офиса требуют CSRF-токен; токен с областью записи работает без CSRF | закрыт | `backend/crates/berry-api/src/middleware.rs`, `backend/crates/berry-api/src/extractors.rs` |
| 73 | Решение по подтверждению атомарно: повторное решение и решение после истечения срока — 409, member не решает | закрыт | `backend/crates/berry-office/src/approvals.rs`, `backend/crates/berry-api/src/routes/approvals.rs` |
| 74 | Ответ на вопрос атомарен: повторный ответ — 409, пустой ответ — 400, viewer не отвечает | закрыт | `backend/crates/berry-office/src/questions.rs`, `backend/crates/berry-api/src/routes/questions.rs` |
| 75 | Ожидание человека ограничено сроком и отменой хода; второй ожидающий вопрос в шаге — 409 | закрыт | `backend/crates/berry-office/src/questions.rs`, `backend/crates/berry-workflow/src/recover.rs` |
| 76 | Handoff: получатель и payload проверяются по контракту до записи; запрещённая пара, лишние и недостающие поля отклоняются | закрыт | `backend/crates/berry-office/src/contracts.rs`, `backend/crates/berry-workflow/src/contracts.rs`, `backend/crates/berry-workflow/src/tools.rs` |
| 77 | Набор тулзов роли, право на приёмку и цели handoff соответствуют таблице дизайна; каталог ролей отдаёт те же наборы | закрыт | `backend/crates/berry-office/src/roles.rs`, `backend/crates/berry-office/src/profiles.rs`, `backend/crates/berry-api/src/routes/roles.rs` |
| 78 | Уведомления получают только участники с правом: ответ на вопрос, решение по приёмке, запись в задачу; закрытый проект уведомляет только своих участников | закрыт | `backend/crates/berry-office/src/notifications.rs`, `backend/crates/berry-identity/src/workspaces.rs` |
| 79 | Приёмка: подтверждение закрывает задачу, отклонение возвращает её в работу; вопрос не снимает ожидание приёмки | закрыт | `backend/crates/berry-office/src/approvals.rs`, `backend/crates/berry-office/src/tasks.rs` |
| 80 | Лимит шагов задачи: превышение блокирует задачу, новый шаг не создаётся | закрыт | `backend/crates/berry-office/src/tasks.rs`, `backend/crates/berry-office/src/tools.rs` |
| 81 | Восстановление шагов: ход с потерянным исполнителем закрывается, шаг с живым исполнителем и шаг в итоге не трогаются | закрыт | `backend/crates/berry-workflow/src/recover.rs`, `backend/crates/berry-worker/src/queue.rs` |
| 82 | Артефакт pull request создаётся в той же транзакции, что и запись PR, и только для шага задачи | закрыт | `backend/crates/berry-tools/src/git.rs`, `backend/crates/berry-office/src/artifacts.rs` |
| 83 | Чтение артефактов и уведомлений не публикует событий и не раскрывает чужой workspace | закрыт | `backend/crates/berry-office/src/artifacts.rs`, `backend/crates/berry-office/src/notifications.rs` |
| 84 | Тулзы вопроса, приёмки и артефакта вне шага задачи отклоняются: у хода основной сессии шага нет | закрыт | `backend/crates/berry-office/src/tools.rs` |
| 85 | Отмена задачи запрашивает отмену хода шага и закрывает его ожидающие вопросы и подтверждения; песочницу отменённого хода останавливает воркер | закрыт | `backend/crates/berry-office/src/tasks.rs`, `backend/crates/berry-workflow/src/engine.rs`, `backend/crates/berry-tools/src/sandbox/manager.rs` |
| 86 | Режим песочницы (`BERRY_SANDBOX_DOCKER_MODE`): в production запрещены корневой сокет и прокси, в режиме `rootless` код агента не работает от root | закрыт | `backend/crates/berry-core/src/config.rs` (`cargo test -p berry-core --lib`) |
| 87 | Адрес демона с учётными данными не попадает в логи, метрики, спаны и события | закрыт | `backend/crates/berry-tools/src/sandbox/daemon.rs`, `backend/crates/berry-core/src/redaction.rs`, `backend/crates/berry-observability/src/metrics.rs` |
| 88 | Недоступность демона песочницы видна в наблюдаемости (метрика `sandbox_daemon_reachable`), а тулзы песочницы отвечают кодом `sandbox_unavailable` | закрыт | `backend/crates/berry-tools/src/sandbox/daemon.rs`, `backend/crates/berry-bin/src/main.rs` |
| 89 | В режиме `remote` рабочая копия проверяется на хосте демона: расхождение путей не считается рабочей песочницей | закрыт | `backend/crates/berry-tools/src/sandbox/manager.rs`, `backend/crates/berry-tools/src/sandbox/daemon.rs` |
| 90 | Матрица ролей, прав и PAT-скоупов v2 согласована с policy-слоем и документацией (`is_superadmin`, разделённые `approval.decide_*`, `imp.triage` для `owner`/`admin`) | закрыт | `backend/crates/berry-identity/src/policy.rs`, `scripts/ai/check_docs.py` (`access`) |
| 91 | Операции обслуживания (бэкап, восстановление, обновление) выполняет оператор через CLI и контейнеры: сетевого маршрута для них нет | закрыт | `backend/crates/berry-api/src/router.rs`, `docs/OPERATIONS.md` |
| 92 | Запуск песочниц без корневого доступа к демону Docker: профили `rootless` и `remote` не дают воркеру корневой сокет | закрыт | `deploy/compose.prod.yaml`, `backend/crates/berry-core/src/config.rs`, `backend/crates/berry-tools/src/sandbox/daemon.rs` |
| 93 | Durable suspend/resume и изолированные очереди воркера: ожидание человека не удерживает слот воркера, split-brain lease и poison pill отсекаются | закрыт | `backend/crates/berry-worker/src/queue.rs`, `backend/crates/berry-agent/src/runtime.rs`, `berry eval --provider fake` |
| 94 | Время ожидания человека измеряется без содержимого переписки: метрика содержит только вид ожидания | закрыт | `backend/crates/berry-observability/src/metrics.rs`, `backend/crates/berry-worker/src/metrics_server.rs` |
| 95 | Бэкап: мастер-ключ и расшифрованные секреты не попадают в дамп, в вывод процедуры и в текст ошибок восстановления | закрыт | `backend/crates/berry-core/src/crypto.rs`, `backend/crates/berry-core/src/redaction.rs`, `docs/OPERATIONS.md` |
| 96 | Восстановление проверяется: счётчики состояния и схема миграций сверяются после `pg_restore` и `berry migrate` | закрыт | `backend/crates/berry-core/src/db.rs`, `docs/OPERATIONS.md` |
| 97 | Файл бэкапа доступен только владельцу (`0600`) в каталоге `0700` вне репозитория | закрыт | `docs/OPERATIONS.md`, `docs/INSTALL.md` |
| 98 | Закрытый проект не раскрывается в очередях workspace: вопросы, подтверждения и счётчики пусты для участника без доступа к нему | закрыт | `backend/crates/berry-office/src/queues.rs`, `backend/crates/berry-api/src/routes/queues.rs` |
| 99 | Закрытый проект не раскрывается в общей очереди подтверждений: участник без доступа к нему не видит его подтверждений | закрыт | `backend/crates/berry-office/src/approvals.rs`, `backend/crates/berry-api/src/routes/approvals.rs` |
| 100 | Явный фильтр по закрытому проекту не раскрывает проект: очередь workspace и общая очередь подтверждений отвечают 404 | закрыт | `backend/crates/berry-api/src/routes/queues.rs`, `backend/crates/berry-api/src/routes/approvals.rs` |
| 101 | Уведомление видно только получателю: список событий и история сущности не отдают чужое уведомление | закрыт | `backend/crates/berry-events/src/reader.rs`, `backend/crates/berry-api/src/routes/events.rs` |
| 102 | Получатель отбирается до ограничения выборки: чужое уведомление не занимает место в странице событий | закрыт | `backend/crates/berry-events/src/reader.rs` |
| 103 | Поток поверхностей доставляет уведомление только получателю, сужается до проекта и требует области `events:read` | закрыт | `backend/crates/berry-events/src/fanout.rs`, `backend/crates/berry-api/src/routes/events.rs` |
| 104 | Тексты офиса и payload поверхностей не попадают в события, поток, метрики и спаны | закрыт | `backend/crates/berry-office/src/surfaces.rs`, `backend/crates/berry-observability/src/metrics.rs`, `backend/crates/berry-observability/src/spans.rs` |
| 105 | Права Phase 6: области токенов разделены — `surfaces:read` для реестра поверхностей, `events:read` для потока, очереди требуют областей чтения вопросов и подтверждений | закрыт | `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-api/src/routes/surfaces.rs`, `backend/crates/berry-api/src/routes/queues.rs` |
| 106 | Чужой workspace и чужой проект не раскрываются в маршрутах Phase 6: реестр поверхностей, очереди и поток | закрыт | `backend/crates/berry-api/src/routes/surfaces.rs`, `backend/crates/berry-api/src/routes/queues.rs`, `backend/crates/berry-api/src/routes/events.rs` |
| 107 | Секреты настроек не отдаются в ответы API: ключ провайдера, токен репозитория и секреты MCP-сервера возвращаются только масками и именами | закрыт | `backend/crates/berry-agent/src/providers.rs`, `backend/crates/berry-tools/src/git.rs`, `backend/crates/berry-tools/src/mcp.rs` |
| 108 | Доказательства IMP и находок состоят из чисел, кодов и идентификаторов: текстовые и неизвестные поля отклоняются | закрыт | `backend/crates/berry-coo/src/improvements.rs`, `backend/crates/berry-coo/src/findings.rs`, `backend/crates/berry-coo/src/contracts.rs` |
| 109 | Тексты задач, вопросов, ответов и значения payload handoff не попадают в контекст и промпт хода COO, в находки и в доказательства IMP | закрыт | `backend/crates/berry-coo/src/analysis.rs`, `backend/crates/berry-coo/src/improvements.rs` |
| 110 | События COO и уведомления о предложении не содержат текстов: только идентификаторы, числа, коды и длины; классы удержания заданы реестром | закрыт | `backend/crates/berry-events/src/registry.rs`, `backend/crates/berry-coo/src/improvements.rs`, `scripts/ai/check_docs.py` (`event_log`) |
| 111 | Метрики, находки, анализ и предложения улучшения не раскрывают чужой workspace: ответ 404 | закрыт | `backend/crates/berry-api/src/routes/coo.rs`, `backend/crates/berry-api/src/routes/improvements.rs` |
| 112 | Закрытый проект не раскрывается в маршрутах метрик, находок и списка предложений: участник без явного доступа получает 404, список ограничен видимыми проектами | закрыт | `backend/crates/berry-api/src/routes/coo.rs`, `backend/crates/berry-api/src/routes/improvements.rs` |
| 113 | Права Phase 7: чтение метрик и находок открыто всем ролям, запуск анализа и триаж IMP — owner и admin; области personal access token разделены | закрыт | `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-api/src/routes/coo.rs`, `backend/crates/berry-api/src/routes/improvements.rs` |
| 114 | Изменяющие маршруты COO и IMP требуют CSRF-токен, отказ в триаже фиксируется событием отказа | закрыт | `backend/crates/berry-api/src/middleware.rs`, `backend/crates/berry-api/src/routes/coo.rs`, `backend/crates/berry-api/src/routes/improvements.rs` |
| 115 | Тулз создания IMP не доверяет числам модели и принимает только находки своего проекта и своего анализа | закрыт | `backend/crates/berry-coo/src/tools.rs`, `backend/crates/berry-coo/src/improvements.rs` |
| 116 | Поверхность предложения улучшения открывается только для предложения своего проекта | закрыт | `backend/crates/berry-office/src/tools.rs`, `backend/crates/berry-office/src/surfaces.rs` |
| 117 | Содержимое плана, payload попыток и описание изменений плана не попадают в события: в журнал идут размеры и счётчики | закрыт | `backend/crates/berry-events/src/registry.rs`, `backend/crates/berry-workflow/src/plans.rs`, `backend/crates/berry-workflow/src/engine.rs` |
| 118 | Права на планы, прогоны и бюджет: чтение открыто всем ролям, запись — owner, admin и member; отказ публикуется событием аудита | закрыт | `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-api/src/routes/workflow.rs` |
| 119 | Области personal access token `workflows:read` и `workflows:write` разделяют чтение и запись плана и прогона | закрыт | `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-api/src/routes/workflow.rs` |
| 120 | План, прогон и попытки чужого workspace не раскрываются: 404, в том числе подтверждение смены версии плана без сессии | закрыт | `backend/crates/berry-api/src/routes/workflow.rs`, `backend/crates/berry-api/src/routes/approvals.rs` |
| 121 | Отмена прогона отменяет попытку и ход, а отменённый ход останавливает песочницу | закрыт | `backend/crates/berry-workflow/src/engine.rs`, `backend/crates/berry-tools/src/sandbox/manager.rs` |
| 122 | Идемпотентность задач движка: повтор `workflow.node`, `workflow.advance` и `workflow.cancel_run` не меняет прогон | закрыт | `backend/crates/berry-workflow/src/engine.rs`, `berry eval --provider fake` |
| 123 | Спан `workflow.node` содержит только тип ноды, её ключ и номер попытки: содержимое плана и payload в спаны не попадают | закрыт | `backend/crates/berry-observability/src/spans.rs`, `backend/crates/berry-workflow/src/engine.rs` |
| 124 | Лимит и накопленный расход токенов остаются в событиях бюджета после редакции секретов | закрыт | `backend/crates/berry-core/src/redaction.rs`, `backend/crates/berry-workflow/src/budgets.rs` |
| 125 | URL прокси провайдера хранится зашифрованным (отдельный AAD `model_provider_proxy`), участвует в `berry crypto rewrap`, возвращается только маской и не попадает в логи, события, ошибки и бэкап | закрыт | `backend/crates/berry-core/src/crypto.rs`, `backend/crates/berry-bin/src/crypto_cli.rs`, `backend/crates/berry-agent/src/providers.rs`, `backend/crates/berry-core/src/redaction.rs` |
| 126 | Сетевая политика прокси провайдера блокирует link-local, cloud metadata и DNS rebinding хоста прокси, сохраняя локальный DNS-pinning целевого `base_url` и разделение TLS SNI для `http`/`https`/`socks5` | закрыт | `backend/crates/berry-agent/src/urls.rs`, `backend/crates/berry-agent/src/adapters.rs` |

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

Чеклист фиксирует, какими модулями, тестами и статическими проверками закрыт каждый пункт;
после ревью безопасности чеклист пополняется новыми пунктами, а не переписывается.

## Как перепроверить

```bash
make check-ai
make test-unit
make test-integration
make eval
cd frontend && pnpm test:e2e
```
