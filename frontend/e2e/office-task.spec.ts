import { expect, test } from '@playwright/test';
import type { APIRequestContext, Locator, Page } from '@playwright/test';

import {
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedModelChain,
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

/** Поверхность задачи в правой панели оболочки проекта. */
function surface(page: Page): Locator {
  return page.getByTestId('task-surface');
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
    data: { title, description: 'Описание задачи для сценария поверхности.' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/** Шаг задачи, запущенный человеком: источник шага — `human`. */
async function startStep(
  api: APIRequestContext,
  csrf: string,
  taskId: string,
  roleKey: string,
): Promise<void> {
  const response = await api.post(`/api/tasks/${taskId}/steps`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { role_key: roleKey },
  });
  if (!response.ok()) {
    throw new Error(`Шаг не запущен (${response.status()}): ${await response.text()}`);
  }
}

test('поверхность задачи: статус, шаги, комментарий и отмена', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект задачи'));
    const title = uniqueName('Задача поверхности');
    const taskId = await createTask(api, csrf, projectId, title);
    // Шаг запускается только при назначенной модели: медленная модель держит шаг активным,
    // пока поверхность проверяет карточку.
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер поверхности'),
      modelIds: ['fake-slow'],
    });
    await startStep(api, csrf, taskId, 'analyst');

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);

    // Карточка задачи: название, статус и шаг с ролью.
    await expect(surface(page)).toBeVisible();
    await expect(surface(page)).toContainText(title);
    await expect(surface(page).getByTestId('task-status')).toBeVisible();
    await expect(surface(page).getByTestId('task-step')).toHaveCount(1);
    await expect(surface(page).getByTestId('task-step').first()).toContainText('Планировщик');

    // Комментарий участника: текст появляется в карточке.
    await expect(surface(page).getByTestId('task-comments-empty')).toBeVisible();
    await surface(page).getByLabel('Комментарий').fill('Комментарий из сценария');
    await surface(page).getByTestId('comment-submit').click();
    await expect(surface(page).getByTestId('task-comment').first()).toContainText(
      'Комментарий из сценария',
    );

    // Отмена задачи участником с правом записи.
    // Разрушающее действие подтверждается диалогом (спека `design-language`).
    await surface(page).getByTestId('task-cancel').click();
    await page.getByTestId('task-cancel-confirm').click();
    await expect(surface(page).getByTestId('task-status')).toContainText('отменена');
  } finally {
    await api.dispose();
  }
});

test('поверхность задачи: задача не найдена', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект несуществующей задачи'),
    );

    await signInOwner(page);
    await page.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/11111111-1111-1111-1111-111111111111`,
    );

    await expect(surface(page).getByTestId('task-not-found')).toBeVisible();
    await expect(surface(page)).toContainText('Задача не найдена');
  } finally {
    await api.dispose();
  }
});
