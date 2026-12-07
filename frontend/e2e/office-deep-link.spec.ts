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

/** Новая задача проекта: её идентификатор нужен для deep-link поверхности задачи. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: 'Задача для проверки deep-link' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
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

test('deep-link из ответа ассистента открывает поверхность без перезагрузки', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект deep-link'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача deep-link'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Ассистент открывает поверхность задачи: в переписке появляется ссылка.
    const assistant = page.getByTestId('office-assistant');
    await assistant.getByTestId('composer-input').fill(
      toolScenario([
        {
          name: 'open_surface',
          arguments: { surface: 'task', params: { task_id: taskId } },
        },
      ]),
    );
    await assistant.getByTestId('composer-send').click();

    const link = assistant.getByTestId('surface-link');
    await expect(link).toBeVisible();

    // Переход выполняется роутером: страница не перезагружается.
    await markWindow(page);
    await link.getByTestId('surface-link-anchor').click();
    await expect(page.getByTestId('task-surface')).toBeVisible();
    await expect(page).toHaveURL(
      new RegExp(`/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}$`),
    );
    expect(await markerKept(page)).toBe(true);
  } finally {
    await api.dispose();
  }
});

test('deep-link из ответа ассистента открывает очередь в правой панели', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект очереди ссылки'),
    );
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Ассистент открывает очередь вопросов: в переписке появляется ссылка.
    const assistant = page.getByTestId('office-assistant');
    await assistant
      .getByTestId('composer-input')
      .fill(toolScenario([{ name: 'open_surface', arguments: { surface: 'questions' } }]));
    await assistant.getByTestId('composer-send').click();

    const link = assistant.getByTestId('surface-link');
    await expect(link).toBeVisible();
    await expect(link).toHaveAttribute('data-surface', 'questions');

    // Переход выполняется роутером: очередь открывается в правой панели,
    // левая панель ассистента не меняется, страница не перезагружается.
    await markWindow(page);
    await link.getByTestId('surface-link-anchor').click();
    await expect(page.getByTestId('queues-surface')).toBeVisible();
    await expect(page.getByTestId('office-assistant')).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`/queues/questions$`));
    expect(await markerKept(page)).toBe(true);
  } finally {
    await api.dispose();
  }
});

test('deep-link поверхности workspace открывает очередь в правой панели', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект очереди'));

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);
    await expect(page.getByTestId('board-surface')).toBeVisible();

    // Очередь уровня workspace открывается в правой панели: левая панель не меняется.
    await markWindow(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/queues/questions`);
    await expect(page.getByTestId('queues-surface')).toBeVisible();
    await expect(page.getByTestId('office-assistant')).toBeVisible();
    await expect(page.getByTestId('office-surface')).toContainText('Очереди человека');
  } finally {
    await api.dispose();
  }
});

test('deep-link неизвестной поверхности открывает доску', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект неизвестной'));

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/unknown-surface`);

    await expect(page.getByTestId('unknown-surface')).toBeVisible();
    await expect(page.getByTestId('unknown-surface')).toContainText('Поверхность не найдена');
    await expect(page.getByTestId('board-surface')).toBeVisible();
    await expect(page.getByTestId('office-assistant')).toBeVisible();
  } finally {
    await api.dispose();
  }
});
