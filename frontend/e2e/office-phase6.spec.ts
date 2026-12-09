import { expect, test } from '@playwright/test';
import type { APIRequestContext, Page } from '@playwright/test';

import {
  createApiContext,
  createProject,
  delay,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  signInOwner,
} from './helpers';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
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

/** Новая задача проекта: её создаёт владелец — роль CEO офиса. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: 'Задача сценария Phase 6: от CEO до приёмки.' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/**
 * План задачи без модели: вопрос человеку и приёмка человеком.
 *
 * Ноды `question` и `human_approval` не зовут модель: движок создаёт вопрос и
 * подтверждение и ждёт человека. В плане есть цикл — доработка ноды и отклонение
 * человеком, поэтому граф показывает обходные рёбра (D6).
 */
const PLAN_DEFINITION = {
  start: 'ask',
  nodes: [
    {
      key: 'ask',
      type: 'question',
      title: 'Уточнение требований',
      question: 'Какой вариант взять?',
    },
    { key: 'accept', type: 'human_approval', title: 'Приёмка результата' },
  ],
  edges: [
    { from_key: 'ask', to_key: 'accept', condition: 'success' },
    { from_key: 'ask', to_key: 'ask', condition: 'rework' },
    { from_key: 'accept', to_key: 'ask', condition: 'human_reject' },
  ],
  limits: { cost_usd: 5, tokens: 200000, max_iterations: 20, max_rework: 3 },
};

/** Новая версия плана: первая версия запускает прогон задачи. */
async function createPlanVersion(
  api: APIRequestContext,
  csrf: string,
  taskId: string,
): Promise<void> {
  const response = await api.post(`/api/tasks/${taskId}/workflow/versions`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { definition: PLAN_DEFINITION, summary: 'План сценария Phase 6.' },
  });
  if (!response.ok()) {
    throw new Error(`План не сохранён (${response.status()}): ${await response.text()}`);
  }
}

/** Очередь workspace: маршрут Phase 6 `GET /workspaces/{workspace_id}/queues`. */
async function fetchQueues(
  api: APIRequestContext,
  workspaceId: string,
): Promise<{ questions: unknown[]; approvals: unknown[] } | null> {
  const response = await api.get(`/api/workspaces/${workspaceId}/queues`);
  if (!response.ok()) {
    return null;
  }
  return (await response.json()) as { questions: unknown[]; approvals: unknown[] };
}

/** Ожидание записи очереди: вопрос или подтверждение. */
async function waitForQueueItem(
  api: APIRequestContext,
  workspaceId: string,
  kind: 'questions' | 'approvals',
): Promise<void> {
  const deadline = Date.now() + 120_000;
  while (Date.now() < deadline) {
    const page = await fetchQueues(api, workspaceId);
    if (page && page[kind].length > 0) {
      return;
    }
    await delay(250);
  }
  throw new Error(`Запись очереди (${kind}) не появилась`);
}

/** Маркер на окне: переживает переходы внутри приложения и исчезает при перезагрузке. */
async function markWindow(page: Page): Promise<void> {
  await page.evaluate(() => {
    (globalThis as unknown as { __berryE2eMarker?: string }).__berryE2eMarker = 'kept';
  });
}

/** Живой ли маркер: страница не перезагружалась. */
async function markerKept(page: Page): Promise<boolean> {
  return page.evaluate(() => {
    return (globalThis as unknown as { __berryE2eMarker?: string }).__berryE2eMarker === 'kept';
  });
}

/**
 * Сквозной сценарий Phase 6: задача от CEO до приёмки.
 *
 * Задача получает план, прогон создаёт вопрос человеку, граф показывает ноды и
 * рёбра плана. Ответ на вопрос из очереди и решение по подтверждению из очереди
 * меняют прогон: граф обновляется по событиям потока, без перезагрузки страницы.
 */
test('сценарий Phase 6: задача от CEO, живой граф, ответ и решение из очереди', async ({
  page,
  context,
}) => {
  test.setTimeout(300_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект сценария Phase 6'),
    );
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача от CEO'));

    // План запускает прогон: движок создаёт вопрос и ждёт ответа человека.
    await createPlanVersion(api, csrf, taskId);

    await signInOwner(page);
    await page.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}/workflow`,
    );

    const graph = page.getByTestId('workflow-graph-surface');
    await expect(graph).toBeVisible();

    // Ноды плана: ключ и тип.
    const nodes = graph.getByTestId('workflow-graph-node');
    await expect(nodes).toHaveCount(2);
    await expect(nodes.nth(0)).toHaveAttribute('data-node-key', 'ask');
    await expect(nodes.nth(0)).toHaveAttribute('data-node-type', 'question');
    await expect(nodes.nth(1)).toHaveAttribute('data-node-key', 'accept');
    await expect(nodes.nth(1)).toHaveAttribute('data-node-type', 'human_approval');

    // Рёбра плана на холсте @xyflow/react: условия перехода и петли доработки/возврата.
    const canvas = graph.getByTestId('workflow-graph-canvas');
    await expect(canvas).toBeVisible();
    const edges = canvas.locator('.react-flow__edge');
    await expect(edges).toHaveCount(3);
    await expect(canvas.locator('.wf-flow-edge--rework')).toHaveCount(2);
    await expect(canvas).toContainText('успех');
    await expect(canvas).toContainText('доработка');
    await expect(canvas).toContainText('отклонение человеком');

    // Переход к попытке: выбор ноды открывает её попытку.
    await nodes.nth(0).click();
    await expect(graph.getByTestId('workflow-graph-attempt')).toBeVisible();
    await expect(graph.getByTestId('workflow-graph-attempt-node')).toHaveText('ask');

    // Вопрос ждёт человека: нода плана в ожидании.
    await waitForQueueItem(api, workspaceId, 'questions');
    await expect(nodes.nth(0)).toHaveAttribute('data-status', /pending|running|waiting_human/, {
      timeout: 30_000,
    });

    // Очередь вопросов: ответ человека без перезагрузки страницы.
    const queues = await context.newPage();
    await queues.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/queues/questions`,
    );
    const queueSurface = queues.getByTestId('queues-surface');
    await expect(queueSurface).toBeVisible();
    const question = queueSurface
      .locator('[data-testid="queue-question"]')
      .filter({ hasText: 'Какой вариант взять?' });
    await expect(question).toHaveCount(1, { timeout: 30_000 });

    await markWindow(queues);
    await question.getByLabel('Ответ').fill('Берём первый вариант');
    await question.getByTestId('queue-answer-submit').click();
    // Очередь workspace общая: уходит answered вопрос задачи, остальные ждут своего ответа.
    await expect(question).toHaveCount(0, { timeout: 30_000 });
    expect(await markerKept(queues)).toBe(true);

    // Граф обновился по событию: нода вопроса успешна, текущая нода — приёмка.
    await expect(nodes.nth(0)).toHaveAttribute('data-status', 'succeeded', { timeout: 30_000 });
    await expect(graph.getByTestId('workflow-graph-current-node')).toHaveText('accept', {
      timeout: 30_000,
    });

    // Очередь подтверждений: решение человека без перезагрузки страницы.
    await waitForQueueItem(api, workspaceId, 'approvals');
    await queues.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/queues/approvals`,
    );
    const approval = queueSurface.locator('[data-testid="queue-approval"]').filter({
      has: queues.locator(`[data-testid="queue-approval-task-link"][href$="/tasks/${taskId}"]`),
    });
    await expect(approval).toHaveCount(1, { timeout: 30_000 });

    await markWindow(queues);
    await approval.getByTestId('queue-approval-approve').click();
    await expect(approval).toHaveCount(0, { timeout: 30_000 });
    expect(await markerKept(queues)).toBe(true);

    // Граф обновился по событию завершения прогона: приёмка успешна, прогон завершён.
    await expect(nodes.nth(1)).toHaveAttribute('data-status', 'succeeded', { timeout: 30_000 });
    await expect(graph.getByTestId('workflow-graph-run-status')).toHaveAttribute(
      'data-status',
      'completed',
      { timeout: 30_000 },
    );
  } finally {
    await api.dispose();
  }
});
