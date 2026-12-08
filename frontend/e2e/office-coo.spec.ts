import { expect, test } from '@playwright/test';
import type { APIRequestContext, Page, Route } from '@playwright/test';

import {
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedUserWithRole,
  signInOwner,
} from './helpers';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

/* Фикстуры контракта слоя COO (D4, D6, D7).

   Метрики читаются из закрытых суток журнала: за один прогон такие корзины не
   накопить, поэтому ответ маршрута подменяется, и сценарий проверяет состав
   дашборда, а не работу проекции. Проект и задача при этом создаются через API,
   а находки и предложения улучшения — по контракту маршрутов. */

/**
 * Ответ маршрута метрик: окно, свежесть проекции и ряды по разрезам.
 *
 * Стоимость задачи привязана к задаче сценария: строка показывает связь
 * метрики с доской.
 */
function metricsResponse(taskId: string): Record<string, unknown> {
  return {
    project_id: 'pr-1',
    window_start: '2026-11-23T00:00:00Z',
    window_end: '2026-12-07T00:00:00Z',
    consistency: 'eventual',
    lag_events: 12,
    base_seq: 4200,
    series: [
      {
        metric_key: 'cycle_time',
        dimension: 'agent',
        count: 8,
        sum_value: 160,
        mean: 20,
        p50: 18,
        p90: 30,
        histogram: null,
      },
      {
        metric_key: 'cycle_time',
        dimension: 'gate',
        count: 5,
        sum_value: 100,
        mean: 20,
        p50: 22,
        p90: 26,
        histogram: null,
      },
      {
        metric_key: 'step_cycle_time',
        dimension: 'developer',
        count: 6,
        sum_value: 90,
        mean: 15,
        p50: 14,
        p90: 20,
        histogram: null,
      },
      {
        metric_key: 'rework_rate',
        dimension: '',
        count: 13,
        sum_value: 2,
        mean: 0.15,
        p50: 0,
        p90: 1,
        histogram: null,
      },
      {
        metric_key: 'human_wait',
        dimension: 'question',
        count: 4,
        sum_value: 400,
        mean: 100,
        p50: 90,
        p90: 120,
        histogram: null,
      },
      {
        metric_key: 'task_cost',
        dimension: taskId,
        count: 1,
        sum_value: 1.5,
        mean: 1.5,
        p50: 1.5,
        p90: 1.5,
        histogram: null,
      },
      {
        metric_key: 'failure_reason',
        dimension: 'timeout',
        count: 3,
        sum_value: 3,
        mean: 1,
        p50: 1,
        p90: 1,
        histogram: null,
      },
    ],
  };
}

/** Находка правила детекции: вид, серьёзность, числа и признак предварительности. */
interface FindingFixture {
  id: string;
  kind: string;
  severity: string;
  status: string;
  subject_type: string;
  subject_id: string;
  task_id: string | null;
  run_id: string | null;
  metric_key: string | null;
  observed_value: number | null;
  baseline_value: number | null;
  threshold: number | null;
  evidence: Record<string, unknown>;
  tentative: boolean;
  detected_at: string;
}

const FINDINGS: FindingFixture[] = [
  {
    id: 'f-1',
    kind: 'stuck',
    severity: 'warning',
    status: 'open',
    subject_type: 'task',
    subject_id: 'task-1',
    task_id: 'task-1',
    run_id: null,
    metric_key: null,
    observed_value: 120,
    baseline_value: null,
    threshold: 60,
    evidence: {},
    tentative: true,
    detected_at: '2026-12-06T10:00:00Z',
  },
  {
    id: 'f-2',
    kind: 'rework_spike',
    severity: 'critical',
    status: 'open',
    subject_type: 'project',
    subject_id: 'pr-1',
    task_id: null,
    run_id: null,
    metric_key: 'rework_rate',
    observed_value: 0.4,
    baseline_value: 0.1,
    threshold: 0.3,
    evidence: {},
    tentative: false,
    detected_at: '2026-12-06T11:00:00Z',
  },
  {
    id: 'f-3',
    kind: 'human_wait_overrun',
    severity: 'warning',
    status: 'open',
    subject_type: 'project',
    subject_id: 'pr-1',
    task_id: null,
    run_id: null,
    metric_key: 'human_wait',
    observed_value: 900,
    baseline_value: 300,
    threshold: 600,
    evidence: {},
    tentative: false,
    detected_at: '2026-12-06T12:00:00Z',
  },
];

/** Карточка предложения улучшения с доказательствами и находками. */
const IMPROVEMENT_ID = '11111111-2222-4333-8444-555555555555';
const RESULT_TASK_ID = '99999999-8888-4777-8666-555555555555';

/** Запросы находок: по ним проверяется, что фильтры уходят в маршрут. */
interface FindingsQueries {
  kind: string | null;
  severity: string | null;
  status: string | null;
}

interface FindingsState {
  queries: FindingsQueries[];
}

/** Состояние карточки предложения: решение и превращение в задачу меняют его. */
interface ImprovementState {
  card: Record<string, unknown>;
  decisions: { decision: string; comment: string | null }[];
  converts: number;
}

/** Строка списка предложений: по контракту маршрута списка. */
interface ImprovementListItem {
  id: string;
  workspace_id: string;
  project_id: string;
  title: string;
  summary: string;
  status: string;
  severity: string;
  findings_count: number;
  task_id: string | null;
  result_task_id: string | null;
  created_at: string;
  decided_at: string | null;
}

/** Запросы списка предложений: по ним проверяется, что фильтр уходит в маршрут. */
interface ImprovementsListState {
  queries: (string | null)[];
}

/**
 * Список предложений проекта: два предложения с разными статусами.
 *
 * Workspace и проект настоящие: список открывается по адресу своего проекта.
 */
const IMPROVEMENT_LIST: ImprovementListItem[] = [
  {
    id: '11111111-2222-4333-8444-555555555555',
    workspace_id: 'ws-1',
    project_id: 'pr-1',
    title: 'Разгрузить очередь приёмки',
    summary: 'Задачи ждут приёмки дольше суток.',
    status: 'proposed',
    severity: 'warning',
    findings_count: 1,
    task_id: null,
    result_task_id: null,
    created_at: '2026-12-06T12:00:00Z',
    decided_at: null,
  },
  {
    id: '22222222-3333-4444-8555-666666666666',
    workspace_id: 'ws-1',
    project_id: 'pr-1',
    title: 'Ускорить приёмку задач',
    summary: 'Приёмка занимает больше времени, чем работа.',
    status: 'accepted',
    severity: 'info',
    findings_count: 2,
    task_id: null,
    result_task_id: null,
    created_at: '2026-12-05T12:00:00Z',
    decided_at: '2026-12-06T09:00:00Z',
  },
];

interface WorkspaceFixture {
  api: APIRequestContext;
  workspaceId: string;
  csrf: string;
}

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
}

/** API-контекст владельца: сессия, workspace и CSRF-токен. */
async function setupWorkspace(): Promise<WorkspaceFixture> {
  const api = await createApiContext();
  const csrf = await ensureOwnerSession(api);
  const workspaceId = await getOwnerWorkspaceId(api);
  return { api, workspaceId, csrf };
}

/** Задача проекта создаётся через API: карточка нужна для сценариев поверхностей. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: 'Описание задачи для сценария COO.' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/**
 * Состояние чтения метрик: окна, запрошенные в маршруте.
 *
 * Окно меняется на поверхности, поэтому проверка идёт по запросу: подмена ответа
 * целиком скрыла бы, ушло ли новое окно в маршрут.
 */
interface MetricsState {
  days: (string | null)[];
}

/** Подменяет ответ маршрута метрик COO. */
async function mockCooMetrics(page: Page, response: unknown, state: MetricsState): Promise<void> {
  await page.route(/\/api\/projects\/[^/]+\/coo\/metrics/, async (route: Route) => {
    const url = new URL(route.request().url());
    state.days.push(url.searchParams.get('days'));
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(response),
    });
  });
}

/**
 * Подменяет маршрут находок: ответ зависит от фильтров запроса.
 *
 * Фильтры проверяются по запросу и по тому, что в списке осталось: подмена
 * ответа целиком скрыла бы, ушёл ли фильтр в маршрут.
 */
async function mockCooFindings(page: Page, state: FindingsState): Promise<void> {
  await page.route(/\/api\/projects\/[^/]+\/coo\/findings/, async (route: Route) => {
    const url = new URL(route.request().url());
    const kind = url.searchParams.get('kind');
    const severity = url.searchParams.get('severity');
    const status = url.searchParams.get('status');
    state.queries.push({ kind, severity, status });
    const findings = FINDINGS.filter(
      (item) =>
        (!kind || item.kind === kind) &&
        (!severity || item.severity === severity) &&
        (!status || item.status === status),
    );
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ project_id: 'pr-1', findings }),
    });
  });
}

/**
 * Подменяет маршруты предложения: чтение, решение и превращение в задачу.
 *
 * Решение меняет статус карточки, превращение — добавляет созданную задачу:
 * так интерфейс показывает то, что сохранил сервер.
 */
async function mockImprovement(page: Page, state: ImprovementState): Promise<void> {
  await page.route(/\/api\/improvements\/[^/]+/, async (route: Route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;

    if (request.method() === 'POST' && path.endsWith('/decision')) {
      const body = (request.postDataJSON() ?? {}) as {
        decision?: string;
        comment?: string | null;
      };
      state.decisions.push({
        decision: body.decision ?? '',
        comment: body.comment ?? null,
      });
      state.card = {
        ...state.card,
        status: body.decision ?? 'accepted',
        decided_by: 'user-1',
        decided_at: '2026-12-06T13:00:00Z',
        decision_comment: body.comment ?? null,
      };
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(state.card),
      });
      return;
    }

    if (request.method() === 'POST' && path.endsWith('/convert')) {
      state.converts += 1;
      state.card = {
        ...state.card,
        status: 'converted',
        result_task_id: RESULT_TASK_ID,
      };
      await route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify(state.card),
      });
      return;
    }

    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(state.card),
    });
  });
}

/**
 * Подменяет список предложений: ответ зависит от фильтра по статусу.
 *
 * Список читается по проекту, поэтому ответ ограничен предложениями проекта,
 * а фильтр по статусу проверяется по запросу и по тому, что в списке осталось.
 */
async function mockImprovementList(page: Page, state: ImprovementsListState): Promise<void> {
  await page.route(/\/api\/improvements(\?|$)/, async (route: Route) => {
    const url = new URL(route.request().url());
    const status = url.searchParams.get('status');
    state.queries.push(status);
    const items = IMPROVEMENT_LIST.filter((item) => status === null || item.status === status);
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(items),
    });
  });
}

/**
 * Подменяет карточку задачи: после превращения предложения открывается задача.
 *
 * Workspace и проект в карточке — настоящие: адрес перехода строится по ним.
 */
async function mockTaskCard(
  page: Page,
  taskId: string,
  title: string,
  workspaceId: string,
  projectId: string,
): Promise<void> {
  await page.route(new RegExp(`/api/tasks/${taskId}(\\?|$)`), async (route: Route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        task: {
          id: taskId,
          workspace_id: workspaceId,
          project_id: projectId,
          title,
          description: 'Задача создана из предложения улучшения.',
          status: 'new',
          current_role: null,
          created_by: 'user-1',
          created_at: '2026-12-06T14:00:00Z',
          updated_at: '2026-12-06T14:00:00Z',
        },
        steps: [],
        handoffs: [],
        questions: [],
        approvals: [],
        artifacts: [],
        comments: [],
        timeline: [],
      }),
    });
  });
}

/** Подменяет список уведомлений: вид, идентификатор предложения и время. */
async function mockNotifications(page: Page, impId: string): Promise<void> {
  const items = [
    {
      id: '77777777-1111-4222-8333-444444444444',
      kind: 'imp_proposed',
      task_id: null,
      imp_id: impId,
      created_at: '2026-12-06T12:00:00Z',
      read_at: null,
    },
  ];

  await page.route(/\/api\/notifications(\?|$)/, async (route: Route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ notifications: items }),
    });
  });

  await page.route(/\/api\/notifications\/unread-count/, async (route: Route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ unread_count: items.length }),
    });
  });

  await page.route(/\/api\/notifications\/[^/]+\/read$/, async (route: Route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ ...items[0], read_at: '2026-12-06T12:05:00Z' }),
    });
  });
}

/**
 * Карточка предложения по контракту маршрута: доказательства, находки, задачи.
 *
 * Workspace и проект — настоящие: карточка открывается по адресу своего проекта.
 */
function improvementFixture(
  status: string,
  workspaceId: string,
  projectId: string,
): Record<string, unknown> {
  return {
    id: IMPROVEMENT_ID,
    workspace_id: workspaceId,
    project_id: projectId,
    title: 'Разгрузить очередь приёмки',
    summary: 'Задачи ждут приёмки дольше суток.',
    problem: 'Очередь приёмки растёт быстрее, чем её разбирают.',
    status,
    severity: 'warning',
    finding_ids: ['f-1'],
    evidence: {
      analysis_id: 'an-1',
      window: { start: '2026-11-23T00:00:00Z', end: '2026-12-07T00:00:00Z' },
      base_seq: 4200,
      consistency: 'eventual',
      findings_count: 1,
      severity: 'warning',
      findings: [{ finding_id: 'f-1', kind: 'stuck', severity: 'warning' }],
      metrics: [{ metric_key: 'human_wait', dimension: 'question', count: 4 }],
    },
    task_id: null,
    result_task_id: null,
    created_by_user_id: 'user-1',
    decided_by: null,
    decided_at: null,
    decision_comment: null,
    created_at: '2026-12-06T12:00:00Z',
    updated_at: '2026-12-06T12:00:00Z',
    findings: [
      {
        id: 'f-1',
        analysis_id: 'an-1',
        kind: 'stuck',
        severity: 'warning',
        status: 'open',
        subject_type: 'task',
        subject_id: 'task-1',
        task_id: 'task-1',
        run_id: null,
        metric_key: null,
        observed_value: 120,
        baseline_value: null,
        threshold: 60,
        tentative: true,
        detected_at: '2026-12-06T10:00:00Z',
      },
    ],
  };
}

test('поверхность COO: дашборд метрик показывает окно, цикл, переделки, ожидание, стоимость и причины провалов', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект метрик COO'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача метрик COO'));
    const metricsState: MetricsState = { days: [] };
    await mockCooMetrics(page, metricsResponse(taskId), metricsState);
    await mockCooFindings(page, { queries: [] });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/coo`);

    // Окно закрытых суток и свежесть проекции: отставание журнала видно сразу.
    await expect(page.getByTestId('coo-surface')).toBeVisible();
    await expect(page.getByTestId('coo-surface')).toContainText('окно: 14 суток');
    await expect(page.getByTestId('coo-consistency')).toHaveAttribute(
      'data-consistency',
      'eventual',
    );
    await expect(page.getByTestId('coo-consistency')).toContainText('предварительно');
    await expect(page.getByTestId('coo-lag')).toContainText('12 событий');
    await expect(page.getByTestId('coo-lag')).toContainText('4200');

    // Состав дашборда: по блоку на каждую метрику ответа.
    await expect(page.getByTestId('coo-metrics')).toContainText('Цикл ноды');
    await expect(page.getByTestId('coo-metrics')).toContainText('Цикл шага');
    await expect(page.getByTestId('coo-metrics')).toContainText('Доля переделок');
    await expect(page.getByTestId('coo-metrics')).toContainText('Ожидание человека');
    await expect(page.getByTestId('coo-metrics')).toContainText('Стоимость задачи');
    await expect(page.getByTestId('coo-metrics')).toContainText('Причины отказов');

    // Цикл по типам нод: строки отсортированы по убыванию медианы.
    const cycle = page.getByTestId('coo-metric-row-cycle_time');
    await expect(cycle).toHaveCount(2);
    await expect(cycle.nth(0)).toContainText('gate');
    await expect(cycle.nth(1)).toContainText('agent');
    await expect(cycle.nth(0).getByTestId('coo-metric-value')).toHaveText('22,0 с');
    await expect(cycle.nth(1).getByTestId('coo-metric-value')).toHaveText('18,0 с');

    // Доля переделок: отношение суммы к числу наблюдений.
    const rework = page.getByTestId('coo-metric-row-rework_rate');
    await expect(rework).toHaveCount(1);
    await expect(rework.getByTestId('coo-metric-value')).toHaveText('15,4 %');

    // Ожидание человека и стоимость задачи: значения в своих единицах.
    const wait = page.getByTestId('coo-metric-row-human_wait');
    await expect(wait).toHaveCount(1);
    await expect(wait).toContainText('question');
    await expect(wait.getByTestId('coo-metric-value')).toHaveText('100,0 с');
    const cost = page.getByTestId('coo-metric-row-task_cost');
    await expect(cost).toHaveCount(1);
    await expect(cost).toContainText(taskId);
    await expect(cost.getByTestId('coo-metric-value')).toContainText('1,50');

    // Причины провалов: код отказа и число случаев.
    const failures = page.getByTestId('coo-metric-row-failure_reason');
    await expect(failures).toHaveCount(1);
    await expect(failures).toContainText('timeout');
    await expect(failures.getByTestId('coo-metric-value')).toHaveText('3');

    // Смена окна уходит в маршрут метрик новым значением.
    await page.getByLabel('Окно').selectOption('30');
    await expect(page.getByTestId('coo-surface')).toContainText('окно: 30 суток');
    await expect.poll(() => metricsState.days).toContain('30');
  } finally {
    await api.dispose();
  }
});

test('поверхность COO: фильтры находок по виду и серьёзности и признак tentative', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект находок COO'));
    const state: FindingsState = { queries: [] };
    await mockCooMetrics(page, metricsResponse('task-1'), { days: [] });
    await mockCooFindings(page, state);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/coo`);

    // Список находок: вид, серьёзность, объект и время обнаружения.
    const rows = page.getByTestId('coo-finding-row');
    await expect(rows).toHaveCount(3);
    await expect(rows.nth(0)).toContainText('застревание');
    await expect(rows.nth(1)).toContainText('всплеск переделок');
    await expect(rows.nth(1)).toContainText('критично');
    await expect(rows.nth(0)).toContainText('задача');

    // Признак tentative стоит только у находки, опирающейся на отставшую проекцию.
    await expect(page.getByTestId('coo-finding-tentative')).toHaveCount(1);
    await expect(rows.nth(0).getByTestId('coo-finding-tentative')).toBeVisible();
    await expect(rows.nth(1).getByTestId('coo-finding-tentative')).toHaveCount(0);

    // Фильтр по виду: запрос уходит с видом, в списке остаётся одна находка.
    await page.getByLabel('Вид').selectOption('rework_spike');
    await expect
      .poll(() => state.queries.some((query) => query.kind === 'rework_spike'))
      .toBe(true);
    await expect(page.getByTestId('coo-finding-row')).toHaveCount(1);
    await expect(page.getByTestId('coo-finding-row').nth(0)).toContainText('всплеск переделок');

    // Фильтр по серьёзности: запрос уходит с уровнем, в списке остаётся нужная находка.
    await page.getByLabel('Вид').selectOption('');
    await page.getByLabel('Серьёзность').selectOption('warning');
    await expect
      .poll(() =>
        state.queries.some((query) => query.kind === null && query.severity === 'warning'),
      )
      .toBe(true);
    await expect(page.getByTestId('coo-finding-row')).toHaveCount(2);
    await expect(page.getByTestId('coo-finding-tentative')).toHaveCount(1);
  } finally {
    await api.dispose();
  }
});

test('поверхность IMP: карточка с доказательствами и находками, решение с комментарием', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект решения IMP'));
    const state: ImprovementState = {
      card: improvementFixture('proposed', workspaceId, projectId),
      decisions: [],
      converts: 0,
    };
    await mockImprovement(page, state);

    await signInOwner(page);
    await page.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/improvements/${IMPROVEMENT_ID}`,
    );

    // Карточка предложения: статус, сводка и проблема.
    await expect(page.getByTestId('improvement-surface')).toBeVisible();
    await expect(page.getByTestId('improvement-status')).toHaveAttribute('data-status', 'proposed');
    await expect(page.getByTestId('improvement-surface')).toContainText(
      'Очередь приёмки растёт быстрее, чем её разбирают.',
    );

    // Доказательства: окно, позиция проекции, согласованность и находка.
    const evidence = page.getByTestId('improvement-evidence-row');
    await expect(evidence).toHaveCount(6);
    await expect(evidence.nth(0)).toContainText('Окно');
    await expect(evidence.nth(1)).toContainText('Позиция проекции');
    await expect(evidence.nth(1)).toContainText('4200');
    await expect(evidence.nth(2)).toContainText('Согласованность');
    await expect(evidence.nth(2)).toContainText('eventual');

    // Находки карточки: вид, серьёзность и признак предварительности.
    const findings = page.getByTestId('improvement-finding-row');
    await expect(findings).toHaveCount(1);
    await expect(findings.nth(0)).toContainText('застревание');
    await expect(findings.nth(0).getByTestId('improvement-finding-tentative')).toBeVisible();

    // Решение участника: комментарий уходит в запрос, статус меняется.
    await page.getByLabel('Комментарий решения').fill('Берём в работу: разгружаем очередь.');
    await page.getByTestId('improvement-accept').click();
    await expect.poll(() => state.decisions.length).toBe(1);
    expect(state.decisions[0]).toEqual({
      decision: 'accepted',
      comment: 'Берём в работу: разгружаем очередь.',
    });
    await expect(page.getByTestId('improvement-status')).toHaveAttribute('data-status', 'accepted');
    await expect(page.getByTestId('improvement-decision-comment')).toContainText(
      'Берём в работу: разгружаем очередь.',
    );

    // Решённое предложение больше не предлагает решение.
    await expect(page.getByTestId('improvement-accept')).toHaveCount(0);
    await expect(page.getByTestId('improvement-reject')).toHaveCount(0);
  } finally {
    await api.dispose();
  }
});

test('поверхность IMP: список предложений и фильтр по статусу', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект списка IMP'));
    const state: ImprovementsListState = { queries: [] };
    await mockImprovementList(page, state);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/improvements`);

    // Список предложений: название, сводка, статус и число находок.
    await expect(page.getByTestId('improvements-surface')).toBeVisible();
    const items = page.getByTestId('improvements-list').getByRole('listitem');
    await expect(items).toHaveCount(2);
    await expect(items.nth(0)).toContainText('Разгрузить очередь приёмки');
    await expect(items.nth(0)).toContainText('на рассмотрении');
    await expect(items.nth(0)).toContainText('находок: 1');
    await expect(items.nth(1)).toContainText('Ускорить приёмку задач');
    await expect(items.nth(1)).toContainText('принято');

    // Фильтр по статусу: запрос уходит со статусом, в списке остаётся одно предложение.
    await page.getByLabel('Статус').selectOption('accepted');
    await expect.poll(() => state.queries.some((query) => query === 'accepted')).toBe(true);
    await expect(items).toHaveCount(1);
    await expect(items.nth(0)).toContainText('Ускорить приёмку задач');
  } finally {
    await api.dispose();
  }
});

test('поверхность IMP: отклонение предложения сохраняет комментарий и закрывает решение', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект отказа IMP'));
    const state: ImprovementState = {
      card: improvementFixture('proposed', workspaceId, projectId),
      decisions: [],
      converts: 0,
    };
    await mockImprovement(page, state);

    await signInOwner(page);
    await page.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/improvements/${IMPROVEMENT_ID}`,
    );

    // Отклонение: комментарий уходит в запрос, статус меняется на отклонённый.
    await page
      .getByLabel('Комментарий решения')
      .fill('Процесс не меняем: очередь разбирают вручную.');
    await page.getByTestId('improvement-reject').click();
    await expect.poll(() => state.decisions.length).toBe(1);
    expect(state.decisions[0]).toEqual({
      decision: 'rejected',
      comment: 'Процесс не меняем: очередь разбирают вручную.',
    });
    await expect(page.getByTestId('improvement-status')).toHaveAttribute('data-status', 'rejected');
    await expect(page.getByTestId('improvement-decision-comment')).toContainText(
      'Процесс не меняем: очередь разбирают вручную.',
    );

    // Отклонённое предложение больше не предлагает решение и не превращается в задачу.
    await expect(page.getByTestId('improvement-accept')).toHaveCount(0);
    await expect(page.getByTestId('improvement-reject')).toHaveCount(0);
    await expect(page.getByTestId('improvement-convert')).toHaveCount(0);
  } finally {
    await api.dispose();
  }
});

test('поверхность IMP: отклонение предложения участником без права решения скрывает кнопки', async ({
  browser,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  const viewer = await seedUserWithRole(browser, 'viewer', uniqueName('viewer-coo'));
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект прав IMP'));
    const state: ImprovementState = {
      card: improvementFixture('proposed', workspaceId, projectId),
      decisions: [],
      converts: 0,
    };
    await mockImprovement(viewer.page, state);

    await viewer.page.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/improvements/${IMPROVEMENT_ID}`,
    );

    // Наблюдатель читает предложение, но решение ему не доступно.
    await expect(viewer.page.getByTestId('improvement-surface')).toBeVisible();
    await expect(viewer.page.getByTestId('improvement-evidence-row')).toHaveCount(6);
    await expect(viewer.page.getByTestId('improvement-accept')).toHaveCount(0);
    await expect(viewer.page.getByTestId('improvement-reject')).toHaveCount(0);
    expect(state.decisions).toHaveLength(0);
  } finally {
    await viewer.context.close();
    await api.dispose();
  }
});

test('поверхность IMP: превращение принятого предложения в задачу и переход к ней', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект конвертации IMP'),
    );
    const state: ImprovementState = {
      card: improvementFixture('accepted', workspaceId, projectId),
      decisions: [],
      converts: 0,
    };
    await mockImprovement(page, state);
    await mockTaskCard(
      page,
      RESULT_TASK_ID,
      'Задача из предложения улучшения',
      workspaceId,
      projectId,
    );

    await signInOwner(page);
    await page.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/improvements/${IMPROVEMENT_ID}`,
    );

    // Принятое предложение предлагает превращение в задачу.
    await expect(page.getByTestId('improvement-convert')).toBeVisible();
    await page.getByTestId('improvement-convert').click();

    // Запрос превращения уходит в маршрут, а интерфейс открывает созданную задачу.
    await expect.poll(() => state.converts).toBe(1);
    await expect(page).toHaveURL(
      new RegExp(`/workspaces/${workspaceId}/projects/${projectId}/tasks/${RESULT_TASK_ID}$`),
    );
    await expect(page.getByTestId('task-surface')).toContainText('Задача из предложения улучшения');
  } finally {
    await api.dispose();
  }
});

test('уведомление imp_proposed ведёт на карточку предложения улучшения', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект уведомления COO'),
    );
    const state: ImprovementState = {
      card: improvementFixture('proposed', workspaceId, projectId),
      decisions: [],
      converts: 0,
    };
    await mockImprovement(page, state);
    await mockNotifications(page, IMPROVEMENT_ID);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Уведомление о предложении видно в шапке со своим видом.
    await expect(page.getByTestId('notifications-unread-count')).toHaveText('1');
    await page.getByTestId('notifications-trigger').click();
    await expect(page.getByTestId('notifications-list')).toBeVisible();
    await expect(page.getByTestId('notification-item')).toHaveCount(1);
    await expect(page.getByTestId('notification-item').nth(0)).toContainText(
      'предложено улучшение',
    );

    // Выбор уведомления открывает карточку предложения, а не задачу.
    await page.getByTestId('notification-item').nth(0).click();
    await expect(page).toHaveURL(
      new RegExp(
        `/workspaces/${workspaceId}/projects/${projectId}/improvements/${IMPROVEMENT_ID}$`,
      ),
    );
    await expect(page.getByTestId('improvement-surface')).toBeVisible();
    await expect(page.getByTestId('improvement-status')).toHaveAttribute('data-status', 'proposed');
  } finally {
    await api.dispose();
  }
});
