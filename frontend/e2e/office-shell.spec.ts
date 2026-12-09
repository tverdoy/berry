import { expect, test } from '@playwright/test';
import type { APIRequestContext, Locator, Page } from '@playwright/test';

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

test('оболочка проекта: две панели, редирект ассистента и неизвестная поверхность', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект оболочки'));
    const projectUrl = `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}`;

    await signInOwner(page);

    // Оболочка: слева ассистент, справа поверхность по маршруту.
    await page.goto(`${projectUrl}/board`);
    await expect(page.getByTestId('office-assistant')).toBeVisible();
    await expect(page.getByTestId('office-surface')).toBeVisible();
    await expect(page.getByTestId('board-surface')).toBeVisible();
    // Основная сессия проекта создаётся оболочкой: видна пустая переписка.
    await expect(assistantPanel(page).getByTestId('empty-thread')).toBeVisible();

    // Маршрут ассистента открывает оболочку с поверхностью доски.
    await page.goto(`${projectUrl}/assistant`);
    await expect(page).toHaveURL(
      new RegExp(`/workspaces/${workspaceId}/projects/${projectId}/board$`),
    );
    await expect(page.getByTestId('office-assistant')).toBeVisible();
    await expect(page.getByTestId('board-surface')).toBeVisible();

    // Неизвестная поверхность: понятное состояние вместо падения.
    await page.goto(`${projectUrl}/unknown-surface`);
    await expect(page.getByTestId('unknown-surface')).toBeVisible();
    await expect(page.getByTestId('unknown-surface')).toContainText('Поверхность не найдена');
    await expect(page.getByTestId('board-surface')).toBeVisible();
    await expect(page.getByTestId('office-assistant')).toBeVisible();

    // Устаревший маршрут тулзов перенаправляет в объединённые настройки, ассистент остаётся слева.
    await page.goto(`${projectUrl}/tools`);
    await expect(page).toHaveURL(
      new RegExp(`/workspaces/${workspaceId}/projects/${projectId}/settings\\?section=tools$`),
    );
    await expect(page.getByTestId('settings-tools')).toBeVisible();
    await expect(page.getByTestId('office-assistant')).toBeVisible();
  } finally {
    await api.dispose();
  }
});
