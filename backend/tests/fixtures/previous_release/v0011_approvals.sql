-- Состояние базы предыдущего релиза (ревизия схемы 0011_approvals).
--
-- Фикстура применяется к базе, уже поднятой до ревизии 0011_approvals: миграции
-- предыдущего релиза выполняются отдельно, фикстура добавляет данные. В SQL
-- перечислены только столбцы этой ревизии, поэтому применение не требует
-- правки при следующих релизах (фикстура версионируется вместе с релизом).
--
-- Идентификаторы фиксированы: сверка данных после апгрейда сравнивает счётчики
-- и контрольные суммы строк до и после обновления.

INSERT INTO users (id, username, password_hash, is_active, created_at, updated_at)
VALUES (
    '11111111-1111-4111-8111-111111111111',
    'previous-release-owner',
    'fixture-not-a-real-hash',
    true,
    '2026-12-01 10:00:00+00',
    '2026-12-01 10:00:00+00'
);

INSERT INTO workspaces (id, name, slug, created_by, created_at, updated_at)
VALUES (
    '22222222-2222-4222-8222-222222222222',
    'Previous Release',
    'previous-release',
    '11111111-1111-4111-8111-111111111111',
    '2026-12-01 10:00:00+00',
    '2026-12-01 10:00:00+00'
);

INSERT INTO memberships (id, workspace_id, user_id, role, created_at, updated_at)
VALUES (
    '33333333-3333-4333-8333-333333333333',
    '22222222-2222-4222-8222-222222222222',
    '11111111-1111-4111-8111-111111111111',
    'owner',
    '2026-12-01 10:00:00+00',
    '2026-12-01 10:00:00+00'
);

INSERT INTO projects (id, workspace_id, name, visibility, created_by, created_at, updated_at)
VALUES (
    '44444444-4444-4444-8444-444444444444',
    '22222222-2222-4222-8222-222222222222',
    'Previous Release Project',
    'workspace',
    '11111111-1111-4111-8111-111111111111',
    '2026-12-01 10:00:00+00',
    '2026-12-01 10:00:00+00'
);

INSERT INTO tasks (
    id, workspace_id, project_id, title, description, status, "current_role", created_by,
    created_at, updated_at
)
VALUES (
    '55555555-5555-4555-8555-555555555555',
    '22222222-2222-4222-8222-222222222222',
    '44444444-4444-4444-8444-444444444444',
    'Задача предыдущего релиза',
    'Задача, созданная на прошлой ревизии схемы.',
    'in_progress',
    'ceo',
    '11111111-1111-4111-8111-111111111111',
    '2026-12-01 10:05:00+00',
    '2026-12-01 10:05:00+00'
);

INSERT INTO task_steps (
    id, task_id, seq, role_key, status, source, input_payload, started_at, finished_at, created_at
)
VALUES (
    '66666666-6666-4666-8666-666666666666',
    '55555555-5555-4555-8555-555555555555',
    1,
    'ceo',
    'succeeded',
    'agent',
    '{}'::jsonb,
    '2026-12-01 10:05:00+00',
    '2026-12-01 10:06:00+00',
    '2026-12-01 10:05:00+00'
);

INSERT INTO events (
    id, occurred_at, workspace_id, actor_type, actor_id, type, schema_version,
    correlation_id, idempotency_key, retention_class, payload, created_at
)
VALUES (
    '77777777-7777-4777-8777-777777777777',
    '2026-12-01 10:05:00+00',
    '22222222-2222-4222-8222-222222222222',
    'user',
    '11111111-1111-4111-8111-111111111111',
    'task.created',
    1,
    'previous-release-correlation',
    'previous-release:task:created',
    'default',
    '{"entity_type": "task", "entity_id": "55555555-5555-4555-8555-555555555555"}'::jsonb,
    '2026-12-01 10:05:00+00'
);

INSERT INTO events (
    id, occurred_at, workspace_id, actor_type, actor_id, type, schema_version,
    correlation_id, idempotency_key, retention_class, payload, created_at
)
VALUES (
    '88888888-8888-4888-8888-888888888888',
    '2026-12-01 10:06:00+00',
    '22222222-2222-4222-8222-222222222222',
    'agent',
    'ceo',
    'task.step_finished',
    1,
    'previous-release-correlation',
    'previous-release:task_step:finished',
    'default',
    '{"entity_type": "task_step", "entity_id": "66666666-6666-4666-8666-666666666666"}'::jsonb,
    '2026-12-01 10:06:00+00'
);
