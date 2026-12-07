import { expect, test } from '@playwright/test';
import type { APIRequestContext, Locator, Page, Request, Route } from '@playwright/test';

import {
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  signInOwner,
} from './helpers';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
}

/** Правая панель оболочки: поверхность по маршруту. */
function surface(page: Page): Locator {
  return page.getByTestId('task-surface');
}

/** Панель ассистента в оболочке проекта: переписка живёт слева (D14). */
function assistantPanel(page: Page): Locator {
  return page.locator('[data-testid="office-assistant"]');
}

interface WorkspaceFixture {
  api: APIRequestContext;
  workspaceId: string;
  csrf: string;
}

/** API-контекст владельца: сессия, workspace и CSRF-токен. */
async function setupWorkspace(): Promise<WorkspaceFixture> {
  const api = await createApiContext();
  const csrf = await ensureOwnerSession(api);
  const workspaceId = await getOwnerWorkspaceId(api);
  return { api, workspaceId, csrf };
}

/** Новая задача проекта: карточка берётся из `GET /tasks/{id}`. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: 'Описание задачи для сценария workflow.' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/* Фикстуры контракта движка workflow (D2, D7, D10, D12).

   Маршруты workflow пишет backend параллельно, поэтому ответы маршрутов
   подменяются: сценарий проверяет интерфейс блоков и карточек, а не работу
   движка. Форма ответов — контракт из design.md и дельта-спек. */

const PLAN_DEFINITION = {
  start: 'analyst',
  nodes: [
    { key: 'analyst', type: 'agent', title: 'Разбор требований', role: 'analyst' },
    { key: 'developer', type: 'agent', title: 'Реализация', role: 'developer' },
    { key: 'check', type: 'gate', title: 'Проверка сборки', checks: [{ kind: 'artifact_exists' }] },
    { key: 'approve', type: 'human_approval', title: 'Приёмка' },
  ],
  edges: [
    { from_key: 'analyst', to_key: 'developer', condition: 'success' },
    { from_key: 'analyst', to_key: 'analyst', condition: 'rework' },
    { from_key: 'developer', to_key: 'check', condition: 'success' },
    { from_key: 'check', to_key: 'approve', condition: 'success' },
  ],
  limits: { cost_usd: 5, tokens: 200000, max_iterations: 20, max_rework: 3 },
};

const ACTIVE_VERSION = {
  id: 'aaaaaaaa-1111-4111-8111-111111111111',
  version: 2,
  status: 'active',
  definition: PLAN_DEFINITION,
  created_at: '2026-02-02T10:00:00Z',
  decided_at: '2026-02-02T10:05:00Z',
  approval_id: null,
  created_by_step_id: null,
  created_by_user_id: null,
};

const SUPERSEDED_VERSION = {
  id: 'aaaaaaaa-2222-4222-8222-222222222222',
  version: 1,
  status: 'superseded',
  definition: PLAN_DEFINITION,
  created_at: '2026-02-01T10:00:00Z',
  decided_at: '2026-02-01T10:05:00Z',
  approval_id: null,
  created_by_step_id: null,
  created_by_user_id: null,
};

const PLAN_RESPONSE = {
  plan: {
    id: 'aaaaaaaa-0000-4000-8000-000000000000',
    task_id: '00000000-0000-4000-8000-000000000000',
    created_at: '2026-02-01T09:00:00Z',
  },
  active_version: ACTIVE_VERSION,
  versions: [ACTIVE_VERSION, SUPERSEDED_VERSION],
};

const FAILED_RUN = {
  id: 'bbbbbbbb-0000-4000-8000-000000000000',
  task_id: '00000000-0000-4000-8000-000000000000',
  plan_id: PLAN_RESPONSE.plan.id,
  version_id: ACTIVE_VERSION.id,
  status: 'failed',
  current_node_key: 'developer',
  iterations: 4,
  rework_count: 1,
  spent_cost_usd: '1.250000',
  spent_tokens: 12000,
  limits: { cost_usd: 5, tokens: 200000, max_iterations: 20, max_rework: 3 },
  error_code: 'budget_exhausted',
  started_at: '2026-02-02T11:00:00Z',
  finished_at: '2026-02-02T11:20:00Z',
};

const ATTEMPTS = [
  {
    id: 'cccccccc-0000-4000-8000-000000000001',
    node_key: 'analyst',
    node_type: 'agent',
    role_key: 'analyst',
    attempt_number: 1,
    status: 'succeeded',
    outcome: 'success',
    error_code: null,
    step_id: 'dddddddd-0000-4000-8000-000000000001',
    session_id: 'eeeeeeee-0000-4000-8000-000000000001',
    turn_id: 'ffffffff-0000-4000-8000-000000000001',
    started_at: '2026-02-02T11:00:00Z',
    finished_at: '2026-02-02T11:05:00Z',
  },
  {
    id: 'cccccccc-0000-4000-8000-000000000002',
    node_key: 'developer',
    node_type: 'agent',
    role_key: 'developer',
    attempt_number: 2,
    status: 'failed',
    outcome: 'failure',
    error_code: 'provider_unavailable',
    step_id: 'dddddddd-0000-4000-8000-000000000002',
    session_id: 'eeeeeeee-0000-4000-8000-000000000002',
    turn_id: 'ffffffff-0000-4000-8000-000000000002',
    started_at: '2026-02-02T11:10:00Z',
    finished_at: '2026-02-02T11:20:00Z',
  },
];

/** Подтверждение новой версии плана: вид `plan_change` без сессии и хода (D7). */
interface PlanChangeApproval {
  id: string;
  kind: 'plan_change';
  status: 'pending' | 'approved' | 'denied';
  tool_name: null;
  summary: string;
  task_id: string;
  step_id: null;
  requested_at: string;
  expires_at: string;
  decided_at: string | null;
  decided_by: string | null;
  comment: string | null;
  plan_version_id: string;
  run_id: string;
}

const PLAN_CHANGE_APPROVAL: PlanChangeApproval = {
  id: '12121212-0000-4000-8000-000000000001',
  kind: 'plan_change',
  status: 'pending',
  tool_name: null,
  summary: 'Добавлена нода проверки сборки перед приёмкой.',
  task_id: '00000000-0000-4000-8000-000000000000',
  step_id: null,
  requested_at: '2026-02-02T12:00:00Z',
  expires_at: '2026-02-02T13:00:00Z',
  decided_at: null,
  decided_by: null,
  comment: null,
  plan_version_id: '12121212-0000-4000-8000-000000000009',
  run_id: FAILED_RUN.id,
};

/** Состояние подтверждений сценария: решение меняет статус записи. */
interface ApprovalState {
  items: PlanChangeApproval[];
  /** Виды, которыми запрашивалась очередь подтверждений. */
  kinds: string[];
}

/** Маршрут задачи: регулярное выражение с точными границами пути. */
function taskRoute(taskId: string, suffix: string): RegExp {
  return new RegExp('\\/api\\/tasks\\/' + escapeRegExp(taskId) + suffix + '(\\?|$)');
}

/** Экранирование идентификатора для регулярного выражения. */
function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/**
 * Подменяет маршруты workflow задачи.
 *
 * План, прогон, перезапуск и изменение бюджета — контрактные ответы:
 * сценарий проверяет интерфейс блоков, а не работу движка.
 */
async function mockWorkflowRoutes(page: Page, taskId: string): Promise<void> {
  await page.route(taskRoute(taskId, '\\/workflow\\/restart'), async (route: Route) => {
    await route.fulfill({
      status: 201,
      contentType: 'application/json',
      body: JSON.stringify({
        run: { ...FAILED_RUN, status: 'running', error_code: null, finished_at: null },
        attempts: [],
      }),
    });
  });

  await page.route(taskRoute(taskId, '\\/workflow\\/budget'), async (route: Route) => {
    const body = (route.request().postDataJSON() ?? {}) as { limits?: Record<string, unknown> };
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ run: { ...FAILED_RUN, limits: body.limits ?? FAILED_RUN.limits } }),
    });
  });

  await page.route(taskRoute(taskId, '\\/workflow\\/run'), async (route: Route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ run: FAILED_RUN, attempts: ATTEMPTS }),
    });
  });

  await page.route(taskRoute(taskId, '\\/workflow'), async (route: Route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(PLAN_RESPONSE),
    });
  });
}

/** Подменяет маршруты workflow задачи, у которой нет ни плана, ни прогона. */
async function mockMissingWorkflowRoutes(page: Page, taskId: string): Promise<void> {
  const notFound = async (route: Route): Promise<void> => {
    await route.fulfill({
      status: 404,
      contentType: 'application/json',
      body: JSON.stringify({ error: { code: 'not_found', message: 'Не найдено' } }),
    });
  };

  await page.route(taskRoute(taskId, '\\/workflow'), notFound);
  await page.route(taskRoute(taskId, '\\/workflow\\/run'), notFound);
}

/**
 * Подменяет очередь подтверждений: ответ зависит от фильтра по виду.
 *
 * Фильтр `plan_change` отдаёт подтверждения версий плана, остальные виды —
 * пустой список: так видно, что карточка версии приходит из своего запроса.
 */
async function mockApprovalQueue(page: Page, state: ApprovalState): Promise<void> {
  await page.route(/\/api\/approvals(\?|$)/, async (route: Route) => {
    const url = new URL(route.request().url());
    const kind = url.searchParams.get('kind') ?? '';
    state.kinds.push(kind);
    const items = kind === 'plan_change' ? state.items : [];
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ approvals: items }),
    });
  });
}

/** Подменяет решение по подтверждению: ответ несёт итоговый статус. */
async function mockApprovalDecision(page: Page, state: ApprovalState): Promise<void> {
  await page.route(/\/api\/approvals\/[^/]+\/decide$/, async (route: Route) => {
    const body = (route.request().postDataJSON() ?? {}) as { decision?: 'approve' | 'deny' };
    const decision = body.decision ?? 'approve';
    const item = state.items[0];
    if (item) {
      item.status = decision === 'approve' ? 'approved' : 'denied';
      item.decided_at = '2026-02-02T12:10:00Z';
      item.comment = decision === 'approve' ? 'Принимаю изменения плана.' : 'Нужна другая схема.';
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(item ?? PLAN_CHANGE_APPROVAL),
    });
  });
}

/**
 * Дополняет карточку задачи подтверждением новой версии плана.
 *
 * Настоящий маршрут отдаёт подтверждения задачи; сценарий добавляет к ним
 * запись вида `plan_change`, которую создаёт движок во время прогона. Запись
 * берётся из состояния сценария: решение человека меняет её статус.
 */
async function mockTaskCardWithPlanApproval(
  page: Page,
  taskId: string,
  state: ApprovalState,
): Promise<void> {
  await page.route(taskRoute(taskId, ''), async (route: Route) => {
    const response = await route.fetch();
    const body = (await response.json()) as Record<string, unknown>;
    const approvals = (body['approvals'] as unknown[] | undefined) ?? [];
    await route.fulfill({
      response,
      contentType: 'application/json',
      body: JSON.stringify({ ...body, approvals: [...approvals, ...state.items] }),
    });
  });
}

/** Тело запроса: у маршрута без тела оно пустое. */
function readPostData(request: Request): unknown {
  try {
    return request.postDataJSON();
  } catch {
    return null;
  }
}

test('поверхность задачи: блок плана показывает версию, ноды, рёбра, лимиты и историю', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект плана'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача плана'));

    await mockWorkflowRoutes(page, taskId);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);

    // Блок плана: активная версия, стартовая нода и её количество.
    const plan = surface(page).getByTestId('task-plan');
    await expect(plan).toBeVisible();
    await expect(surface(page).getByTestId('task-plan-start')).toHaveText('analyst');
    await expect(surface(page).getByTestId('task-plan-nodes-count')).toHaveText('4');
    await expect(surface(page).getByTestId('task-plan-edges-count')).toHaveText('4');

    // Ноды плана: ключ, тип и роль ноды агента.
    const nodes = surface(page).getByTestId('task-plan-node');
    await expect(nodes).toHaveCount(4);
    await expect(nodes.nth(0)).toHaveAttribute('data-node-key', 'analyst');
    await expect(nodes.nth(0)).toHaveAttribute('data-node-type', 'agent');
    await expect(nodes.nth(0).getByTestId('task-plan-node-role')).toContainText('analyst');
    await expect(nodes.nth(2)).toHaveAttribute('data-node-type', 'gate');
    await expect(nodes.nth(3)).toHaveAttribute('data-node-type', 'human_approval');

    // Рёбра плана: переход и его условие.
    const edges = surface(page).getByTestId('task-plan-edge');
    await expect(edges).toHaveCount(4);
    await expect(edges.nth(1)).toHaveAttribute('data-edge-condition', 'rework');

    // Лимиты плана видны отдельным блоком.
    await expect(surface(page).getByTestId('task-plan-limits')).toContainText('200000');

    // История версий: активная и заменённая.
    const versions = surface(page).getByTestId('task-plan-version');
    await expect(versions).toHaveCount(2);
    await expect(versions.nth(0)).toHaveAttribute('data-version', '2');
    await expect(versions.nth(0)).toHaveAttribute('data-status', 'active');
    await expect(versions.nth(1)).toHaveAttribute('data-status', 'superseded');
  } finally {
    await api.dispose();
  }
});

test('поверхность задачи: без плана показывается состояние «плана нет»', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект без плана'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача без плана'));

    await mockMissingWorkflowRoutes(page, taskId);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);

    await expect(surface(page).getByTestId('task-plan-empty')).toBeVisible();
    await expect(surface(page).getByTestId('task-run-empty')).toBeVisible();
  } finally {
    await api.dispose();
  }
});

test('поверхность задачи: блок прогона, перезапуск и изменение бюджета', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект прогона'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача прогона'));

    await mockWorkflowRoutes(page, taskId);

    const requests: { method: string; url: string; body: unknown }[] = [];
    page.on('request', (request) => {
      const url = request.url();
      if (url.includes('/workflow/restart') || url.includes('/workflow/budget')) {
        requests.push({ method: request.method(), url, body: readPostData(request) });
      }
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);

    // Блок прогона: статус, текущая нода, счётчики и расход.
    const run = surface(page).getByTestId('task-run');
    await expect(run).toBeVisible();
    await expect(run).toHaveAttribute('data-run-status', 'failed');
    await expect(surface(page).getByTestId('task-run-current-node')).toHaveText('developer');
    await expect(surface(page).getByTestId('task-run-iterations')).toHaveText('4');
    await expect(surface(page).getByTestId('task-run-rework')).toHaveText('1');
    await expect(surface(page).getByTestId('task-run-cost')).toHaveText('1.25');
    // Разряды тысяч в русской локали разделяются неразрывным пробелом.
    await expect(surface(page).getByTestId('task-run-tokens')).toHaveText(/12\s*000/);
    await expect(surface(page).getByTestId('task-run-error-code')).toHaveText('budget_exhausted');

    // Список попыток: нода, номер попытки и код отказа.
    const attempts = surface(page).getByTestId('task-run-attempt');
    await expect(attempts).toHaveCount(2);
    await expect(attempts.nth(0)).toHaveAttribute('data-node-key', 'analyst');
    await expect(attempts.nth(0)).toHaveAttribute('data-outcome', 'success');
    await expect(attempts.nth(1)).toHaveAttribute('data-node-key', 'developer');
    await expect(attempts.nth(1).getByTestId('task-run-attempt-error')).toHaveText(
      'provider_unavailable',
    );

    // Перезапуск прогона: запрос уходит на маршрут перезапуска.
    await surface(page).getByTestId('task-run-restart').click();
    await expect
      .poll(() => requests.filter((item) => item.url.includes('/workflow/restart')).length)
      .toBe(1);

    // Изменение бюджета: значения лимитов уходят в теле запроса.
    await surface(page).getByLabel('Бюджет, $').fill('9');
    await surface(page).getByTestId('task-run-budget-save').click();
    await expect
      .poll(() => requests.filter((item) => item.url.includes('/workflow/budget')).length)
      .toBe(1);

    const budget = requests.find((item) => item.url.includes('/workflow/budget'));
    expect(budget?.method).toBe('PUT');
    expect(budget?.body).toEqual({
      limits: { cost_usd: 9, tokens: 200000, max_iterations: 20, max_rework: 3 },
    });
  } finally {
    await api.dispose();
  }
});

test('поверхность задачи: решение по версии плана', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект версии'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача версии'));

    const state: ApprovalState = { items: [{ ...PLAN_CHANGE_APPROVAL }], kinds: [] };

    await mockWorkflowRoutes(page, taskId);
    await mockApprovalQueue(page, state);
    await mockApprovalDecision(page, state);
    await mockTaskCardWithPlanApproval(page, taskId, state);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);

    // Карточка версии: описание изменений, срок и кнопки решения.
    const versionCard = surface(page).getByTestId('task-plan-version-card');
    await expect(versionCard).toBeVisible();
    await expect(versionCard.getByTestId('task-plan-version-summary')).toContainText(
      'Добавлена нода проверки сборки',
    );
    await expect(versionCard).toHaveAttribute('data-status', 'pending');

    // Решение уходит в общий маршрут, статус карточки меняется.
    await versionCard.getByTestId('task-plan-version-approve').click();
    await expect(versionCard).toHaveAttribute('data-status', 'approved');
    await expect(versionCard.getByTestId('task-plan-version-decided')).toContainText(
      'Подтверждено',
    );
  } finally {
    await api.dispose();
  }
});

test('ассистент: карточка подтверждения версии плана и решение по ней', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект карточки'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача карточки'));

    const state: ApprovalState = { items: [{ ...PLAN_CHANGE_APPROVAL }], kinds: [] };

    await mockWorkflowRoutes(page, taskId);
    await mockApprovalQueue(page, state);
    await mockApprovalDecision(page, state);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);

    // Карточка версии плана в переписке: описание изменений и кнопки решения.
    const chatCard = assistantPanel(page).getByTestId('plan-version-card');
    await expect(chatCard).toBeVisible();
    await expect(chatCard.getByTestId('plan-version-summary')).toContainText(
      'Добавлена нода проверки сборки',
    );
    await expect(chatCard).toHaveAttribute('data-status', 'pending');

    // Решение по версии: карточка показывает итоговый статус.
    await chatCard.getByTestId('plan-version-approve').click();
    await expect(chatCard).toHaveAttribute('data-status', 'approved');
    await expect(chatCard.getByTestId('plan-version-decided')).toContainText('Подтверждено');
  } finally {
    await api.dispose();
  }
});

test('очередь подтверждений: фильтр по виду plan_change', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект очереди'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача очереди'));

    const state: ApprovalState = { items: [{ ...PLAN_CHANGE_APPROVAL }], kinds: [] };

    await mockWorkflowRoutes(page, taskId);
    await mockApprovalQueue(page, state);
    await mockApprovalDecision(page, state);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);

    // Очередь запрашивается с фильтром по виду: подтверждение версии плана
    // приходит отдельным запросом `kind=plan_change`.
    await expect.poll(() => state.kinds).toContain('plan_change');

    // Карточка версии плана в ассистенте: только подтверждения этого вида.
    await expect(assistantPanel(page).getByTestId('plan-version-card')).toHaveCount(1);
    await expect(assistantPanel(page).getByTestId('approval-card')).toHaveCount(0);
    await expect(assistantPanel(page).getByTestId('acceptance-card')).toHaveCount(0);
  } finally {
    await api.dispose();
  }
});
