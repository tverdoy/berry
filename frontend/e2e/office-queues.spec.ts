import { expect, test } from '@playwright/test';
import type { APIRequestContext, Page } from '@playwright/test';

import {
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedModelChain,
  signInOwner,
  toolScenario,
  waitForIdleTurn,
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

/** Новая задача проекта: карточка берётся из `GET /tasks/{id}`. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: 'Задача для очередей человека.' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/**
 * Шаг задачи, запущенный человеком: возвращает сессию хода.
 *
 * Вопрос и приёмка задаются тулзами из шага, поэтому нужен шаг с сессией.
 */
async function startStep(
  api: APIRequestContext,
  csrf: string,
  taskId: string,
  roleKey: string,
): Promise<string> {
  const response = await api.post(`/api/tasks/${taskId}/steps`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { role_key: roleKey },
  });
  if (!response.ok()) {
    throw new Error(`Шаг не запущен (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { session_id?: string | null };
  if (!body.session_id) {
    throw new Error('У шага нет сессии хода');
  }
  return body.session_id;
}

/** Сообщение со сценарием вызовов тулзов в сессию хода. */
async function sendScenario(
  api: APIRequestContext,
  csrf: string,
  workspaceId: string,
  projectId: string,
  sessionId: string,
  calls: Array<{ name: string; arguments: Record<string, unknown> }>,
): Promise<void> {
  // Ход шага должен закончиться: активный ход отклоняет сообщение с кодом turn_active.
  await waitForIdleTurn(api, workspaceId, projectId, sessionId);
  const response = await api.post(
    `/api/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}/messages`,
    { headers: { 'X-CSRF-Token': csrf }, data: { content: toolScenario(calls) } },
  );
  if (!response.ok()) {
    throw new Error(`Сообщение не отправлено (${response.status()}): ${await response.text()}`);
  }
}

/** Живая очередь workspace: вопросы, подтверждения и счётчики. */
interface QueuesPage {
  questions: Array<{ id: string; question: string; task_id: string }>;
  approvals: Array<{ id: string; kind: string; summary: string | null }>;
  counts: { questions: number; approvals: number };
}

/** Очереди workspace: маршрут Phase 6 `GET /workspaces/{workspace_id}/queues`. */
async function fetchQueues(
  api: APIRequestContext,
  workspaceId: string,
): Promise<QueuesPage | null> {
  const response = await api.get(`/api/workspaces/${workspaceId}/queues`);
  if (!response.ok()) {
    return null;
  }
  return (await response.json()) as QueuesPage;
}

/** Ожидание записи очереди: вопрос или подтверждение. */
async function waitForQueueItem(
  api: APIRequestContext,
  workspaceId: string,
  kind: 'questions' | 'approvals',
): Promise<QueuesPage> {
  const deadline = Date.now() + 120_000;
  while (Date.now() < deadline) {
    const page = await fetchQueues(api, workspaceId);
    if (page && page[kind].length > 0) {
      return page;
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error(`Запись очереди (${kind}) не появилась`);
}

/**
 * Очередь сужается до проекта теста: записи других проектов workspace не должны
 * искажать счётчики и порядок карточек очереди.
 */
async function narrowToProject(page: Page): Promise<void> {
  await page.locator('#queue-only-project').check();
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

test('очередь вопросов: ответ из очереди без перезагрузки страницы', async ({ page }) => {
  test.setTimeout(120_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект очереди'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача очереди'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });
    const sessionId = await startStep(api, csrf, taskId, 'analyst');

    // Роль задаёт вопрос человеку: вопрос ждёт ответа в очереди.
    await sendScenario(api, csrf, workspaceId, projectId, sessionId, [
      { name: 'ask_human', arguments: { question: 'Какой вариант выбрать?' } },
    ]);
    await waitForQueueItem(api, workspaceId, 'questions');

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/queues/questions`);

    const surface = page.getByTestId('queues-surface');
    await expect(surface).toBeVisible();
    await narrowToProject(page);
    await expect(surface.getByTestId('queue-question-text').first()).toContainText(
      'Какой вариант выбрать?',
    );
    await expect(surface.getByTestId('queue-questions-count')).toContainText('вопросов: 1');

    // Ответ человека уходит в API и очередь обновляется без перезагрузки страницы.
    await markWindow(page);
    await surface.getByLabel('Ответ').first().fill('Выбираю первый вариант');
    await surface.getByTestId('queue-answer-submit').first().click();
    await expect(surface.getByTestId('queue-question')).toHaveCount(0, { timeout: 30_000 });
    expect(await markerKept(page)).toBe(true);
  } finally {
    await api.dispose();
  }
});

test('очередь подтверждений: решение из очереди без перезагрузки страницы', async ({ page }) => {
  test.setTimeout(120_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект приёмки'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача приёмки'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });
    // Приёмку запрашивает тестировщик: только его роль даёт тулз request_acceptance.
    const sessionId = await startStep(api, csrf, taskId, 'tester');

    // Роль просит приёмку: подтверждение ждёт решения в очереди.
    await sendScenario(api, csrf, workspaceId, projectId, sessionId, [
      { name: 'request_acceptance', arguments: { summary: 'Результат готов к проверке' } },
    ]);
    await waitForQueueItem(api, workspaceId, 'approvals');

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/queues/approvals`);

    const surface = page.getByTestId('queues-surface');
    await expect(surface).toBeVisible();
    await narrowToProject(page);
    await expect(surface.getByTestId('queue-approval').first()).toBeVisible();

    // Решение человека уходит в API и очередь обновляется без перезагрузки страницы.
    await markWindow(page);
    await surface.getByTestId('queue-approval-approve').first().click();
    await expect(surface.getByTestId('queue-approval')).toHaveCount(0, { timeout: 30_000 });
    expect(await markerKept(page)).toBe(true);
  } finally {
    await api.dispose();
  }
});

test('очередь: новый вопрос появляется без перезагрузки страницы', async ({ page }) => {
  test.setTimeout(120_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект события'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача события'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });
    const sessionId = await startStep(api, csrf, taskId, 'analyst');

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/queues/questions`);

    const surface = page.getByTestId('queues-surface');
    await expect(surface).toBeVisible();
    await narrowToProject(page);

    // Роль задаёт вопрос человеку: событие потока меняет очередь и счётчик.
    await markWindow(page);
    await sendScenario(api, csrf, workspaceId, projectId, sessionId, [
      { name: 'ask_human', arguments: { question: 'Вопрос из потока событий' } },
    ]);

    await expect(
      surface.locator('[data-testid="queue-question-text"]', {
        hasText: 'Вопрос из потока событий',
      }),
    ).toBeVisible({ timeout: 30_000 });
    expect(await markerKept(page)).toBe(true);

    // Счётчик вопросов совпадает с числом карточек: он обновлён по событию.
    const badge = await surface.getByTestId('queue-questions-count').textContent();
    const counted = Number(/вопросов:\s*(\d+)/.exec(badge ?? '')?.[1] ?? '-1');
    expect(counted).toBe(await surface.getByTestId('queue-question').count());
  } finally {
    await api.dispose();
  }
});

test('очередь: нет прав и ошибка запроса показываются состоянием поверхности', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект доступа'));

    // Ответ очереди подменяется: без права — состояние «нет прав», с ошибкой — повтор.
    let status = 403;
    await page.route(/\/api\/workspaces\/[^/]+\/queues/, async (route) => {
      await route.fulfill({
        status,
        contentType: 'application/json',
        body: JSON.stringify({
          error: {
            code: status === 403 ? 'permission_denied' : 'internal_error',
            message: 'Очередь недоступна',
          },
        }),
      });
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/queues/questions`);

    const surface = page.getByTestId('queues-surface');
    await expect(surface.getByTestId('surface-forbidden')).toBeVisible();
    await expect(surface.getByTestId('surface-forbidden-permission')).toContainText(
      'question.read',
    );

    // Ошибка запроса показывается с возможностью повторить запрос.
    status = 500;
    await surface.getByTestId('queue-reload').click();
    await expect(surface.getByTestId('queues-error')).toBeVisible();
    await expect(surface.getByTestId('queues-error').getByTestId('surface-retry')).toBeVisible();
  } finally {
    await api.dispose();
  }
});

test('очередь: переход к задаче открывает поверхность задачи', async ({ page }) => {
  test.setTimeout(120_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект перехода'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача перехода'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });
    const sessionId = await startStep(api, csrf, taskId, 'analyst');

    await sendScenario(api, csrf, workspaceId, projectId, sessionId, [
      { name: 'ask_human', arguments: { question: 'Нужен ответ для перехода' } },
    ]);
    await waitForQueueItem(api, workspaceId, 'questions');

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/queues/questions`);

    await narrowToProject(page);
    await markWindow(page);
    // Очередь workspace-уровня: переход открывает задачу своего вопроса.
    await page
      .locator('[data-testid="queue-question"]', { hasText: 'Нужен ответ для перехода' })
      .getByTestId('queue-question-task-link')
      .click();
    await expect(page.getByTestId('task-surface')).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`/tasks/${taskId}$`));
    expect(await markerKept(page)).toBe(true);
  } finally {
    await api.dispose();
  }
});
