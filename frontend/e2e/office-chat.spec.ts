import { expect, test } from '@playwright/test';
import type { APIRequestContext, Locator, Page } from '@playwright/test';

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

/** Задача проекта через API: её идентификатор нужен для deep-link поверхности задачи. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: 'Задача для проверки ссылки на поверхность' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

test('ассистент открывает поверхность задачи: ссылка в чате ведёт в правую панель', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект ссылки'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача ссылки'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Основная сессия проекта создаётся оболочкой: отправляем сценарий вызова open_surface.
    const input = assistantPanel(page).getByTestId('composer-input');
    await input.fill(
      toolScenario([
        {
          name: 'open_surface',
          arguments: { surface: 'task', params: { task_id: taskId } },
        },
      ]),
    );
    await assistantPanel(page).getByTestId('composer-send').click();

    // Событие потока surface_open превращается в ссылку на поверхность (D14).
    const link = assistantPanel(page).getByTestId('surface-link');
    await expect(link).toBeVisible();
    await expect(link).toHaveAttribute('data-surface', 'task');

    // Переход выполняется роутером: правая панель открывает задачу без перезагрузки.
    await link.getByTestId('surface-link-anchor').click();
    await expect(page).toHaveURL(
      new RegExp(`/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}$`),
    );
    await expect(page.getByTestId('office-surface')).toBeVisible();
    await expect(page.getByTestId('task-surface')).toBeVisible();
  } finally {
    await api.dispose();
  }
});
