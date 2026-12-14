import { execFileSync, spawn } from 'node:child_process';
import type { ChildProcess } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { expect, test } from '@playwright/test';
import type { APIRequestContext, Locator, Page } from '@playwright/test';

import {
  assignRoleModels,
  createApiContext,
  createProject,
  delay,
  ensureOwnerSession,
  findProjectTaskByTitle,
  getOwnerWorkspaceId,
  seedOfficeModels,
  signInOwner,
  waitForMainSessionIdle,
  waitForPendingAcceptance,
  waitForTaskStatus,
} from './helpers';

import { getComposeBaseArgs } from './worktree-env.ts';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';
const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

/**
 * Режим управления воркером сценария «потеря исполнителя»:
 *  - `external` — воркер уже поднят извне (например, CI job `e2e`): спека не спавнит
 *    конкурирующий воркер и пропускает деструктивный тест остановки воркера;
 *  - `process` — воркер запускается изолированным процессом теста на хосте;
 *  - `compose` — воркер останавливается и запускается как сервис `deploy/compose.yaml`.
 */
const WORKER_MODE =
  process.env.BERRY_E2E_WORKER_MODE ?? (process.env.CI === 'true' ? 'external' : 'process');

/** Ожидание истечения lease попытки после остановки воркера: lease плюс запас. */
const LEASE_WAIT_MS = Number(process.env.BERRY_E2E_LEASE_WAIT_MS ?? 75_000);

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
}

/** Правая панель оболочки: поверхность задачи. */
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

/** Новая задача проекта через API: идентификатор известен сразу. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: 'Описание задачи сценария прогона.' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/** Версия плана задачи через маршрут: первая версия запускает прогон. */
async function createPlanVersion(
  api: APIRequestContext,
  csrf: string,
  taskId: string,
  definition: Record<string, unknown>,
): Promise<void> {
  const response = await api.post(`/api/tasks/${taskId}/workflow/versions`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { definition, summary: 'План сценария Phase 5.' },
  });
  if (!response.ok()) {
    throw new Error(`Версия плана не создана (${response.status()}): ${await response.text()}`);
  }
}

interface RunView {
  id: string;
  status: string;
  current_node_key: string | null;
  iterations: number;
  rework_count: number;
  spent_tokens: number;
  error_code: string | null;
  limits: Record<string, number | null>;
}

interface AttemptView {
  node_key: string;
  node_type: string;
  role_key: string | null;
  attempt_number: number;
  status: string;
  outcome: string | null;
  error_code: string | null;
}

interface RunState {
  run: RunView;
  attempts: AttemptView[];
}

/** Прогон задачи с попытками; `null`, пока прогона нет. */
async function readRun(api: APIRequestContext, taskId: string): Promise<RunState | null> {
  const response = await api.get(`/api/tasks/${taskId}/workflow/run`);
  if (response.status() === 404) {
    return null;
  }
  if (!response.ok()) {
    throw new Error(`Прогон недоступен (${response.status()}): ${await response.text()}`);
  }
  return (await response.json()) as RunState;
}

/** Прогон дошёл до состояния, которое описывает предикат. */
async function waitForRun(
  api: APIRequestContext,
  taskId: string,
  predicate: (state: RunState) => boolean,
  description: string,
  timeoutMs = 180_000,
): Promise<RunState> {
  const deadline = Date.now() + timeoutMs;
  let last = 'прогона нет';
  while (Date.now() < deadline) {
    const state = await readRun(api, taskId);
    if (state) {
      last = `${state.run.status}/${state.run.current_node_key ?? '-'}/
${state.run.error_code ?? '-'}`;
      if (predicate(state)) {
        return state;
      }
    }
    await delay(500);
  }
  throw new Error(`Прогон не дошёл до состояния «${description}»: ${last}`);
}

/** Приёмка ноды `human_approval` ждёт человека: прогон стоит на ноде приёмки. */
function waitsForAcceptance(state: RunState): boolean {
  return (
    state.run.current_node_key === 'approve' &&
    state.attempts.some((attempt) => attempt.node_key === 'approve' && attempt.outcome === null)
  );
}

/** Управление воркером: сценарий потери исполнителя гасит и поднимает его. */
interface WorkerController {
  start(): void;
  stop(): void;
}

function processWorker(): WorkerController {
  let child: ChildProcess | null = null;
  return {
    start(): void {
      if (child !== null && child.exitCode === null) {
        return;
      }
      child = spawn('uv', ['run', 'python', '-m', 'app.worker'], {
        cwd: path.join(REPO_ROOT, 'backend'),
        env: {
          ...process.env,
          BERRY_WORKER_ID: `e2e-workflow-run-${process.pid}-${Date.now().toString(36)}`,
        },
        stdio: 'ignore',
        shell: process.platform === 'win32',
        detached: process.platform !== 'win32',
      });
    },
    stop(): void {
      const pid = child?.pid;
      child = null;
      if (pid === undefined) {
        return;
      }
      try {
        if (process.platform === 'win32') {
          execFileSync('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'pipe' });
        } else {
          process.kill(-pid, 'SIGKILL');
        }
      } catch (err) {
        if ((err as NodeJS.ErrnoException).code !== 'ESRCH') {
          throw err;
        }
      }
    },
  };
}

function noopWorker(): WorkerController {
  return {
    start(): void {},
    stop(): void {},
  };
}

function composeWorker(): WorkerController {
  const run = (action: 'start' | 'stop'): void => {
    execFileSync('docker', [...getComposeBaseArgs(REPO_ROOT), action, 'worker'], {
      cwd: REPO_ROOT,
      stdio: 'pipe',
    });
  };
  return { start: () => run('start'), stop: () => run('stop') };
}

function createWorkerController(): WorkerController {
  if (WORKER_MODE === 'external') {
    return noopWorker();
  }
  return WORKER_MODE === 'compose' ? composeWorker() : processWorker();
}

/**
 * Воркер сценариев: в режиме процесса его поднимает сама спека, поэтому чужой воркер
 * на той же БД не нужен — иначе он продлевал бы lease и потеря исполнителя не наступила бы.
 */
const worker = createWorkerController();

test.beforeAll(() => {
  if (WORKER_MODE === 'process') {
    worker.start();
  }
});

test.afterAll(() => {
  if (WORKER_MODE === 'process') {
    worker.stop();
  }
});

/**
 * План сценария «задача от CEO до приёмки»: доработка по ребру `rework`.
 *
 * Этот же план зашит в сценарий `fake-office-workflow-plan` фиктивного провайдера:
 * его сохраняет тулз `workflow_plan` в шаге руководителя команды.
 */
const PLANNED_DEFINITION = {
  start: 'dev',
  nodes: [
    { key: 'dev', type: 'agent', title: 'Реализация', role: 'developer' },
    { key: 'review', type: 'agent', title: 'Проверка', role: 'tester' },
    { key: 'fix', type: 'agent', title: 'Доработка', role: 'developer' },
    { key: 'approve', type: 'human_approval', title: 'Приёмка' },
  ],
  edges: [
    { from_key: 'dev', to_key: 'review', condition: 'success' },
    { from_key: 'review', to_key: 'fix', condition: 'rework' },
    { from_key: 'review', to_key: 'approve', condition: 'success' },
    { from_key: 'fix', to_key: 'approve', condition: 'success' },
  ],
  limits: { cost_usd: 1, tokens: 200000, max_iterations: 10, max_rework: 3 },
};

/** План с одной нодой агента и приёмкой: сценарии потери исполнителя и бюджета. */
const SINGLE_NODE_DEFINITION = {
  start: 'dev',
  nodes: [
    { key: 'dev', type: 'agent', title: 'Реализация', role: 'developer' },
    { key: 'approve', type: 'human_approval', title: 'Приёмка' },
  ],
  edges: [{ from_key: 'dev', to_key: 'approve', condition: 'success' }],
  limits: { cost_usd: 1, tokens: 200000, max_iterations: 10, max_rework: 3 },
};

/** Тот же план с лимитом в один токен: прогон останавливается после первой попытки. */
const TIGHT_BUDGET_DEFINITION = { ...SINGLE_NODE_DEFINITION, limits: { tokens: 1 } };

test('сценарий Phase 5: задача от CEO до приёмки с доработкой по плану', async ({ page }) => {
  test.setTimeout(300_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект прогона'));
    const models = await seedOfficeModels(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер прогона'),
      workspaceModel: 'fake-gpt',
      officeModels: [
        'fake-office-workflow-plan',
        'fake-office-handoff-tester-success',
        'fake-office-handoff-developer-rework',
      ],
    });
    await assignRoleModels(api, csrf, projectId, 'team_lead', [
      models.idsByName['fake-office-workflow-plan'],
    ]);
    await assignRoleModels(api, csrf, projectId, 'developer', [
      models.idsByName['fake-office-handoff-tester-success'],
    ]);
    await assignRoleModels(api, csrf, projectId, 'tester', [
      models.idsByName['fake-office-handoff-developer-rework'],
    ]);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Ассистент создаёт задачу и передаёт её руководителю команды.
    const title = uniqueName('Задача прогона');
    const input = assistantPanel(page).getByTestId('composer-input');
    await input.fill(
      `Создай задачу [office:task_create {"title": "${title}", "description": "Описание из сценария прогона."}]`,
    );
    await assistantPanel(page).getByTestId('composer-send').click();
    const taskId = await findProjectTaskByTitle(api, projectId, title);
    await waitForMainSessionIdle(api, workspaceId, projectId);

    await input.fill(`Передай задачу роли [office:handoff {"task_id": "${taskId}"}]`);
    await assistantPanel(page).getByTestId('composer-send').click();
    await waitForMainSessionIdle(api, workspaceId, projectId);

    // Руководитель команды сохраняет план тулзом, прогон доходит до ноды приёмки.
    const state = await waitForRun(api, taskId, waitsForAcceptance, 'нода приёмки ждёт человека');
    // Нода приёмки ждёт человека: прогон и попытка в статусе waiting_human (D9).
    expect(state.run.status).toBe('waiting_human');
    expect(state.run.rework_count).toBe(1);
    expect(
      state.attempts
        .filter((attempt) => attempt.node_type === 'agent')
        .map((attempt) => `${attempt.node_key}:${attempt.outcome}`),
    ).toEqual(['dev:success', 'review:rework', 'fix:success']);

    const acceptance = await waitForPendingAcceptance(api, projectId, 120_000);
    expect(acceptance.task_id).toBe(taskId);

    // Поверхность задачи: план, прогон и попытки нод.
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);
    await expect(surface(page).getByTestId('task-plan')).toBeVisible();
    await expect(surface(page).getByTestId('task-plan-start')).toHaveText(PLANNED_DEFINITION.start);
    await expect(surface(page).getByTestId('task-plan-nodes-count')).toHaveText('4');
    await expect(surface(page).getByTestId('task-run-current-node')).toHaveText('approve');
    await expect(surface(page).getByTestId('task-run-rework')).toHaveText('1');

    const attempts = surface(page).getByTestId('task-run-attempt');
    await expect(attempts).toHaveCount(4);
    await expect(attempts.nth(1)).toHaveAttribute('data-node-key', 'review');
    await expect(attempts.nth(1)).toHaveAttribute('data-outcome', 'rework');

    // Приёмка человеком завершает прогон и задачу.
    const acceptanceCard = surface(page).getByTestId('acceptance-card');
    await expect(acceptanceCard).toBeVisible();
    await acceptanceCard.getByTestId('acceptance-approve').click();

    const finished = await waitForRun(
      api,
      taskId,
      (current) => current.run.status === 'completed',
      'прогон завершён',
      120_000,
    );
    expect(finished.run.error_code).toBeNull();
    await waitForTaskStatus(api, taskId, ['done'], 60_000);

    await page.reload();
    await expect(surface(page).getByTestId('task-status')).toHaveAttribute('data-status', 'done');
    await expect(surface(page).getByTestId('task-run')).toHaveAttribute(
      'data-run-status',
      'completed',
    );
  } finally {
    await api.dispose();
  }
});

test('сценарий Phase 5: потеря исполнителя — прогон восстанавливается и доходит до приёмки', async ({
  page,
}) => {
  test.skip(
    process.env.BERRY_E2E_SKIP_WORKER_CONTROL === '1' || WORKER_MODE === 'external',
    'Управление воркером отключено или используется внешний воркер (BERRY_E2E_WORKER_MODE=external)',
  );
  test.setTimeout(600_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект потери'));
    const models = await seedOfficeModels(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер потери'),
      workspaceModel: 'fake-gpt',
      officeModels: ['fake-slow', 'fake-office-handoff-tester-success'],
    });
    // Первая попытка идёт по медленной модели: ход длится дольше, чем сценарий гасит воркер.
    await assignRoleModels(api, csrf, projectId, 'developer', [models.idsByName['fake-slow']]);

    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача потери исполнителя'));
    await createPlanVersion(api, csrf, taskId, SINGLE_NODE_DEFINITION);

    await waitForRun(
      api,
      taskId,
      (state) =>
        state.attempts.some(
          (attempt) => attempt.node_key === 'dev' && attempt.status === 'running',
        ),
      'попытка ноды dev исполняется',
      120_000,
    );

    // Исполнитель потерян: воркер остановлен, lease попытки истекает.
    worker.stop();
    // Пока воркер лежит, модель роли меняется: повторная попытка завершится handoff.
    await assignRoleModels(api, csrf, projectId, 'developer', [
      models.idsByName['fake-office-handoff-tester-success'],
    ]);
    await delay(LEASE_WAIT_MS);
    worker.start();

    const lost = await waitForRun(
      api,
      taskId,
      (state) =>
        state.attempts.some(
          (attempt) => attempt.node_key === 'dev' && attempt.error_code === 'executor_lost',
        ),
      'попытка помечена executor_lost',
      240_000,
    );
    expect(lost.run.status).toBe('running');

    const recovered = await waitForRun(
      api,
      taskId,
      waitsForAcceptance,
      'нода приёмки ждёт человека после восстановления',
      240_000,
    );
    expect(
      recovered.attempts
        .filter((attempt) => attempt.node_key === 'dev')
        .map((attempt) => `${attempt.attempt_number}:${attempt.status}`),
    ).toEqual(['1:failed', '2:succeeded']);

    await waitForPendingAcceptance(api, projectId, 180_000);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);

    // Попытка потери видна в блоке прогона с кодом отказа.
    const attempts = surface(page).getByTestId('task-run-attempt');
    await expect(attempts.nth(0)).toHaveAttribute('data-node-key', 'dev');
    await expect(attempts.nth(0).getByTestId('task-run-attempt-error')).toHaveText('executor_lost');

    const acceptanceCard = surface(page).getByTestId('acceptance-card');
    await expect(acceptanceCard).toBeVisible();
    await acceptanceCard.getByTestId('acceptance-approve').click();

    await waitForRun(
      api,
      taskId,
      (current) => current.run.status === 'completed',
      'прогон завершён после восстановления',
      120_000,
    );
    await waitForTaskStatus(api, taskId, ['done'], 60_000);
  } finally {
    // Стек остаётся рабочим: следующий сценарий спеки снова ждёт воркер.
    worker.start();
    await api.dispose();
  }
});

test('сценарий Phase 5: исчерпание бюджета и продолжение после повышения лимита', async ({
  page,
}) => {
  test.setTimeout(300_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект бюджета'));
    const models = await seedOfficeModels(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер бюджета'),
      workspaceModel: 'fake-gpt',
      officeModels: ['fake-office-handoff-tester-success'],
    });
    await assignRoleModels(api, csrf, projectId, 'developer', [
      models.idsByName['fake-office-handoff-tester-success'],
    ]);

    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача бюджета'));
    await createPlanVersion(api, csrf, taskId, TIGHT_BUDGET_DEFINITION);

    // Лимит в один токен исчерпан после первой попытки: прогон остановлен.
    const failed = await waitForRun(
      api,
      taskId,
      (state) => state.run.status === 'failed',
      'прогон остановлен по бюджету',
      180_000,
    );
    expect(failed.run.error_code).toBe('budget_exhausted');
    expect(failed.run.limits.tokens).toBe(1);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);
    await expect(surface(page).getByTestId('task-run-error-code')).toHaveText('budget_exhausted');

    // Участник повышает лимит токенов и перезапускает прогон.
    await surface(page).getByLabel('Токены').fill('200000');
    await surface(page).getByTestId('task-run-budget-save').click();
    await expect
      .poll(async () => (await readRun(api, taskId))?.run.limits.tokens ?? null, {
        timeout: 30_000,
      })
      .toBe(200000);

    await surface(page).getByTestId('task-run-restart').click();

    await waitForRun(
      api,
      taskId,
      waitsForAcceptance,
      'нода приёмки ждёт человека после перезапуска',
      240_000,
    );
    await waitForPendingAcceptance(api, projectId, 180_000);

    await page.reload();
    const acceptanceCard = surface(page).getByTestId('acceptance-card');
    await expect(acceptanceCard).toBeVisible();
    await acceptanceCard.getByTestId('acceptance-approve').click();

    await waitForRun(
      api,
      taskId,
      (current) => current.run.status === 'completed',
      'прогон завершён после перезапуска',
      120_000,
    );
    await waitForTaskStatus(api, taskId, ['done'], 60_000);
  } finally {
    await api.dispose();
  }
});
