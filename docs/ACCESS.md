# Access

Роли, права и правила аутентификации berry. Требования — в `openspec/specs/identity-access/spec.md`
(после архивации change), решения — D6 и D7 в `design.md`. Единственное место проверки прав —
policy-слой (`backend/crates/berry-identity/src/policy.rs`); обработчики роли не проверяют.

## Роли

| Роль | Что может |
|---|---|
| `owner` | управление workspace и его удаление, назначение и снятие владельцев |
| `admin` | управление участниками, приглашениями, проектами, провайдерами моделей и секретами |
| `member` | работа с задачами и сессиями агентов в проектах, к которым есть доступ |
| `viewer` | только чтение |

Роль назначается на уровне workspace. Доступ к проекту — через членство в workspace; у проекта с
`visibility: restricted` доступ только у владельцев, админов и явно добавленных участников
(таблица `project_members`).

## Таблица прав

Столбец «Scope токена» — область прав personal access token, требуемая для действия.

| Действие | owner | admin | member | viewer | Scope токена |
|---|---|---|---|---|---|
| `workspace.read` | ✓ | ✓ | ✓ | ✓ | `workspaces:read` |
| `workspace.create` | ✓ | ✓ | ✓ | ✓ | `workspaces:write` |
| `workspace.update` | ✓ | ✓ | — | — | `workspaces:write` |
| `workspace.delete` | ✓ | — | — | — | `workspaces:write` |
| `member.read` | ✓ | ✓ | ✓ | ✓ | `members:read` |
| `member.invite` | ✓ | ✓ | — | — | `members:write` |
| `member.update_role` | ✓ | ✓ | — | — | `members:write` |
| `member.remove` | ✓ | ✓ | — | — | `members:write` |
| `session.read` | ✓ | ✓ | — | — | `sessions:read` |
| `session.revoke` | ✓ | ✓ | — | — | `sessions:write` |
| `project.read` | ✓ | ✓ | ✓ | ✓ | `projects:read` |
| `project.create` | ✓ | ✓ | — | — | `projects:write` |
| `project.update` | ✓ | ✓ | — | — | `projects:write` |
| `project.delete` | ✓ | ✓ | — | — | `projects:write` |
| `project_member.manage` | ✓ | ✓ | — | — | `projects:write` |
| `task.create` | ✓ | ✓ | ✓ | — | `tasks:write` |
| `events.read` | ✓ | ✓ | ✓ | ✓ | `events:read` |
| `provider.read` | ✓ | ✓ | ✓ | ✓ | `providers:read` |
| `provider.manage` | ✓ | ✓ | — | — | `providers:write` |
| `agent_session.read` | ✓ | ✓ | ✓ | ✓ | `agent_sessions:read` |
| `agent_session.write` | ✓ | ✓ | ✓ | — | `agent_sessions:write` |
| `tool.read` | ✓ | ✓ | ✓ | ✓ | `tools:read` |
| `tool.manage` | ✓ | ✓ | — | — | `tools:write` |
| `approval.read` | ✓ | ✓ | ✓ | ✓ | `approvals:read` |
| `approval.decide` | ✓ | ✓ | — | — | `approvals:write` |
| `approval.decide_tool` | ✓ | ✓ | — | — | `approvals:write` |
| `approval.decide_plan` | ✓ | ✓ | — | — | `approvals:write` |
| `approval.decide_acceptance` | ✓ | ✓ | опционально (`allow_member_acceptance`) | — | `approvals:write` |
| `repository.read` | ✓ | ✓ | ✓ | ✓ | `repositories:read` |
| `repository.manage` | ✓ | ✓ | — | — | `repositories:write` |
| `mcp.read` | ✓ | ✓ | ✓ | ✓ | `mcp:read` |
| `mcp.manage` | ✓ | ✓ | — | — | `mcp:write` |
| `environment.read` | ✓ | ✓ | ✓ | ✓ | `environments:read` |
| `environment.manage` | ✓ | ✓ | — | — | `environments:write` |
| `task.read` | ✓ | ✓ | ✓ | ✓ | `tasks:read` |
| `task.write` | ✓ | ✓ | ✓ | — | `tasks:write` |
| `question.read` | ✓ | ✓ | ✓ | ✓ | `questions:read` |
| `question.answer` | ✓ | ✓ | ✓ | — | `questions:write` |
| `role.read` | ✓ | ✓ | ✓ | ✓ | `roles:read` |
| `role.manage` | ✓ | ✓ | — | — | `roles:write` |
| `artifact.read` | ✓ | ✓ | ✓ | ✓ | `artifacts:read` |
| `artifact.write` | ✓ | ✓ | ✓ | — | `artifacts:write` |
| `notification.read` | ✓ | ✓ | ✓ | ✓ | `notifications:read` |
| `notification.write` | ✓ | ✓ | ✓ | ✓ | `notifications:write` |
| `workflow.read` | ✓ | ✓ | ✓ | ✓ | `workflows:read` |
| `workflow.write` | ✓ | ✓ | ✓ | — | `workflows:write` |
| `workflow.budget_uncap` | ✓ | ✓ | — | — | `workflows:write` |
| `coo.read` | ✓ | ✓ | ✓ | ✓ | `coo:read` |
| `coo.run` | ✓ | ✓ | — | — | `coo:write` |
| `imp.read` | ✓ | ✓ | ✓ | ✓ | `imp:read` |
| `imp.triage` | ✓ | ✓ | — | — | `imp:write` |
| `surface.read` | ✓ | ✓ | ✓ | ✓ | `surfaces:read` |
| `diagnostics.read` | суперадмин (`is_superadmin`) | — | — | — | `diagnostics:read` |
| `admin.user_manage` | суперадмин (`is_superadmin`) | — | — | — | `admin:write` |

Правила, которые не выражаются таблицей:

- назначить роль `owner` может только `owner`;
- последнего `owner` нельзя понизить или удалить из workspace;
- запрос к workspace, в котором пользователь не состоит, отвечает 404 и не раскрывает существование
  workspace; любой отказ публикуется событием `identity.access_denied`.

Сессии агентов и сессии аутентификации разграничены: `session.read` и `session.revoke` — права на
сессии аутентификации и остаются у `owner` и `admin`; `member` работает с сессиями агентов
(`agent_session.read`, `agent_session.write`). Чтение списка провайдеров, их моделей и назначений
доступно всем ролям, управление провайдерами и проверка подключения — только `owner` и `admin`.

Тулзы, подтверждения, репозиторий и MCP-серверы проекта (Phase 3): чтение каталога тулзов с
эффективным режимом (`tool.read`), чтение ожидающих и решённых подтверждений (`approval.read`),
чтение настроек репозитория (`repository.read`) и чтение списка MCP-серверов (`mcp.read`)
доступны всем ролям. Изменение политики тулзов (`tool.manage`), решение по подтверждению
опасного вызова (`approval.decide`), изменение настроек репозитория (`repository.manage`) и
управление MCP-серверами (`mcp.manage`) остаются у `owner` и `admin`. Чтение вызовов тулзов,
саб-агентов и песочницы сессии покрывается существующим `agent_session.read`.

Задачи, роли, вопросы, артефакты и уведомления офиса (Phase 4): чтение задач и комментариев
(`task.read`), вопросов (`question.read`), каталога ролей (`role.read`), артефактов
(`artifact.read`) и своих уведомлений (`notification.read`) доступно всем ролям. Комментарий
к задаче, запуск шага и отмена задачи (`task.write`), ответ на вопрос роли
(`question.answer`) и отметка своих уведомлений прочитанными (`notification.write`) доступны
owner, admin и member. Участник видит только свои уведомления. Приёмка задачи решается
существующим правом `approval.decide`.

Планы, прогоны и бюджет движка (Phase 5): чтение плана, версий, прогона и попыток
(`workflow.read`) доступно всем ролям. Создание версии плана, перезапуск прогона и изменение
бюджета (`workflow.write`) доступны owner, admin и member. Подтверждение новой версии плана
требует существующего права `approval.decide`.
Поверхности интерфейса (Phase 6): чтение реестра поверхностей проекта и списка
поверхностей (`surface.read`) доступно всем ролям. Область `surfaces:read` относится
только к реестру: право на поток поверхностей остаётся прежним — `events.read` с
областью `events:read`. Отказ в доступе к реестру публикует событие
`identity.access_denied` с действием `surface.read`.

### Области прав personal access token (Phase 3)

Каждое действие требует ровно одну область; область чтения отделена от области записи, поэтому
токен на чтение не выполняет изменение.

| Действие | Область токена |
|---|---|
| `tool.read` | `tools:read` |
| `tool.manage` | `tools:write` |
| `approval.read` | `approvals:read` |
| `approval.decide` | `approvals:write` |
| `repository.read` | `repositories:read` |
| `repository.manage` | `repositories:write` |
| `mcp.read` | `mcp:read` |
| `mcp.manage` | `mcp:write` |

Область `repositories:read` покрывает чтение настроек репозитория проекта
(`GET /repository`), область `repositories:write` — их изменение и удаление (`PUT /repository`,
`DELETE /repository`). Токен с областью `repositories:read` читает настройки, но не меняет их:
для изменения нужна область `repositories:write`.

### Области прав personal access token (Phase 4)

| Действие | Область токена |
|---|---|
| `task.read` | `tasks:read` |
| `task.write`, `task.create` | `tasks:write` |
| `question.read` | `questions:read` |
| `question.answer` | `questions:write` |
| `role.read` | `roles:read` |
| `artifact.read` | `artifacts:read` |
| `notification.read` | `notifications:read` |
| `notification.write` | `notifications:write` |

Токен с областью `tasks:read` читает задачи проекта, но не создаёт их и не комментирует: для
изменения нужна область `tasks:write`. Токен с областью `questions:read` видит вопросы ролей,
но не отвечает на них: для ответа нужна область `questions:write`.

### Области прав personal access token (Phase 5)

| Действие | Область токена |
|---|---|
| `workflow.read` | `workflows:read` |
| `workflow.write` | `workflows:write` |

Токен с областью `workflows:read` читает план, версии, прогон и попытки задачи, но не создаёт
версию плана, не перезапускает прогон и не меняет бюджет: для этого нужна область
`workflows:write`.

### Области прав personal access token (Phase 7)

| Действие | Область токена |
|---|---|
| `coo.read` | `coo:read` |
| `coo.run` | `coo:write` |
| `imp.read` | `imp:read` |
| `imp.triage` | `imp:write` |

Токен с областью `coo:read` читает метрики и находки проекта, но не запускает анализ; токен с
областью `imp:read` читает карточку предложения улучшения, но не решает его судьбу. Метрики и
находки не содержат приватных текстов, поэтому чтение доступно всем ролям, включая viewer.

### Области прав personal access token (Phase 6)

| Действие | Область токена |
|---|---|
| `surface.read` | `surfaces:read` |

Область `surfaces:read` открывает только реестр поверхностей проекта
(`GET /projects/{project_id}/surfaces`). Поток поверхностей читается прежним правом
`events.read` и областью `events:read`: токен с областью `surfaces:read` поток не
открывает.

## Аутентификация

- Локальные аккаунты: username (3–64 символа, латиница, цифры, `.`, `-`, `_`, регистр не важен) и пароль.
- Пароль: argon2id с солью (`backend/crates/berry-identity/src/passwords.rs`), длина 12–256 символов. Открытый пароль
  не хранится, не логируется и не попадает в события.
- Ответ на неверный username и на неверный пароль одинаковый: «Неверное имя пользователя или пароль».
- Rate limit: не более 5 неудачных попыток за 5 минут по паре (username, источник); после этого
  попытки блокируются на 15 минут и публикуется `identity.login_blocked`.
  Значения: `BERRY_LOGIN_RATE_LIMIT_ATTEMPTS`, `BERRY_LOGIN_RATE_LIMIT_WINDOW_SECONDS`,
  `BERRY_LOGIN_LOCKOUT_SECONDS`.

## Сессии и CSRF

- Сессия серверная: в БД хранится SHA-256 хеш токена (`sessions`), клиент получает cookie
  `berry_session` с флагами `HttpOnly`, `SameSite=Lax`, `Secure` в production.
- CSRF-токен сессии передаётся в читаемой cookie `berry_csrf` и в ответах входа и `/api/auth/me`.
  Каждый изменяющий запрос (POST, PUT, PATCH, DELETE), аутентифицированный cookie-сессией, обязан
  передать заголовок `X-CSRF-Token`; иначе запрос отклоняется и состояние не меняется.
- Выход отзывает сессию; администратор может отозвать сессию участника своего workspace
  (`DELETE /api/workspaces/{id}/sessions/{session_id}`), пользователь — свою
  (`DELETE /api/auth/sessions/{session_id}`).
- Запросы с personal access token CSRF не требуют: токен не передаётся браузером автоматически.

## Bootstrap и приглашения

- `POST /api/auth/bootstrap` доступен только на пустой установке: создаёт первого пользователя,
  его workspace и членство с ролью `owner` в одной транзакции. Повторный вызов — 409.
- Регистрация закрыта: `POST /api/auth/register` требует валидное приглашение. Без приглашения
  или с неизвестным токеном — 403; повторное использование — 409; просроченное — 400.
- Приглашение: срок жизни 72 часа (`BERRY_INVITE_TTL_SECONDS`), одно использование, отзыв админом.
  В БД хранится хеш токена; ссылка показывается один раз при выпуске.
- Почтовая отправка приглашений в Phase 1 не входит: администратор копирует ссылку.

## Personal access tokens

- Формат: `ber_pat_<случайные байты>`; в БД хранится только SHA-256 хеш.
- Область прав — подмножество `TOKEN_SCOPES` (столбец «Scope токена» в таблице прав).
  Токен выполняет запрос от имени владельца в пределах своей области и его ролей в workspace.
- Срок жизни по умолчанию 90 дней (`BERRY_PAT_DEFAULT_TTL_SECONDS`); отзыв мгновенный.
- Управлять токенами можно только из браузерной сессии: токен не может выпускать и отзывать токены.

## Аудит доступа

Все события доступа относятся к классу `audit` (хранение не менее 365 дней):

`identity.login_succeeded`, `identity.login_failed`, `identity.login_blocked`, `identity.logout`,
`identity.session_revoked`, `identity.access_denied`, `identity.role_changed`,
`identity.membership_removed`, `identity.invite_issued`, `identity.invite_revoked`,
`identity.invite_accepted`, `identity.token_issued`, `identity.token_revoked`,
`identity.bootstrap_completed`, `project.member_added`, `project.member_removed`,
`access.user_deactivated`, `access.password_changed`.

## Суперадминистратор установки и криптография v2

- Статус суперадминистратора (`users.is_superadmin`) отделён от роли `owner` отдельного workspace:
  выставляется только при первичном bootstrap. Создание собственного workspace не даёт доступа к
  `/api/diagnostics/{correlation_id}`, глобальным событиям чужих пользователей и
  `POST /api/admin/users/{id}/deactivate`.
- Последнего активного суперадминистратора нельзя деактивировать (409).
- Управление участниками закрытых (`restricted`) проектов идёт через `GET/POST/DELETE /api/projects/{id}/members`
  (`project_member.manage`); удаление участника из workspace очищает его записи `project_members`.
- Смена собственного пароля (`POST /api/auth/password`) отзывает остальные сессии и все PAT пользователя.
- Шифрование секретов at rest использует формат `v2.<kid>...` с ротацией через `BERRY_MASTER_KEYS` и
  командой `berry crypto rewrap` (с обратной совместимостью legacy `v1.`).

К классу `audit` также относятся события конфигурации провайдеров моделей: `provider.created`,
`provider.updated`, `provider.deleted`, `provider.model_created`, `provider.model_updated`,
`provider.model_deleted`, `model.assignment_updated`. Значение ключа провайдера в них не публикуется.

События тулзов, репозитория, PR и MCP-серверов (Phase 3) тоже относятся к классу `audit`:
`tool.policy_updated`, `repository.configured`, `repository.updated`, `repository.removed`,
`git.pull_request_opened`, `mcp.server_created`, `mcp.server_updated`, `mcp.server_deleted`.
Аргументы и результаты вызовов тулзов, текст задания саб-агента и значения секретов
в события не попадают.

Подтверждения вызовов тулзов и приёмка задач (Phase 4) — одна семья событий `approval.*`
класса `audit`: `approval.requested`, `approval.approved`, `approval.denied`,
`approval.expired`, `approval.cancelled`. Вид подтверждения (`tool_call` или
`task_acceptance`) в событии есть, а аргументы вызова, описание результата приёмки
и комментарий человека — нет: вместо комментария публикуется его длина.

Решения человека по плану и бюджету (Phase 5) тоже относятся к классу `audit`:
`workflow.version_approved`, `workflow.version_rejected`, `workflow.budget_changed`.
Содержимое нод плана, значения payload попыток и описание изменений плана в события не попадают.

Решения человека по предложениям улучшения (Phase 7) тоже относятся к классу `audit`:
`imp.decided`, `imp.converted`. Тексты названия, сводки, описания проблемы и комментарий решения
в события не попадают: вместо них публикуются длины (`title_length`, `comment_length`).

Глобальные события доступа (вход, выход, отзыв сессии, выпуск и отзыв токена, неудачная попытка)
не привязаны к workspace: они видны субъекту действия и пользователям с ролью `owner` хотя бы
в одном workspace. Остальные события изолированы по workspace.

Чтение журнала (`GET /api/events`, `/api/events/stream`,
`/api/events/entities/{entity_type}/{entity_id}`) и проекции активности
(`GET /api/workspaces/{id}/activity`) требует права `events.read`, которое есть у всех ролей;
события чужого workspace не раскрываются (404).

## Соответствие тестам

| Что проверяется | Тест / проверка |
|---|---|
| Таблица прав и событий аудита совпадает с policy-слоем | `python3 scripts/ai/check_docs.py --only access` |
| Запрет проверок `.role` в обход policy-слоя | `python3 scripts/ai/check_arch.py` (`ARCH-BE-002`) |
| Матрица прав и области прав токенов (`Action`, `TOKEN_SCOPES`) | `backend/crates/berry-identity/src/policy.rs` (`cargo test -p berry-identity --lib`) |
| Хеширование пароля argon2id и отсутствие открытого пароля | `backend/crates/berry-identity/src/passwords.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| Bootstrap, закрытая регистрация, приглашения | `backend/crates/berry-identity/src/auth.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| Вход, выход, сессии, httpOnly-cookie, CSRF | `backend/crates/berry-api/src/routes/auth.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| Rate limit и блокировка | `backend/crates/berry-identity/src/rate_limit.rs` |
| Токены: хеш, область прав, отзыв, срок | `backend/crates/berry-identity/src/secrets.rs`, `backend/crates/berry-api/src/routes/tokens.rs` |
| Отказы в доступе, изоляция workspace и restricted-проектов, аудит | `backend/crates/berry-identity/src/events.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |
| История сущности, активность workspace и пометка eventual | `backend/crates/berry-events/src/reader.rs`, `backend/crates/berry-api/tests/postgres_integration.rs` |

Запуск: `make test-unit && make test-integration` (или `cd backend && cargo test -p berry-identity --lib`).
