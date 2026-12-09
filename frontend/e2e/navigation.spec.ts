import { expect, test } from '@playwright/test';

import { createApiContext, ensureOwnerSession, getOwnerWorkspaceId, signInOwner } from './helpers';

test('навигация по каркасу приложения и защита маршрутов', async ({ page }) => {
  const api = await createApiContext();
  let workspaceId: string;
  try {
    await ensureOwnerSession(api);
    workspaceId = await getOwnerWorkspaceId(api);
  } finally {
    await api.dispose();
  }

  await signInOwner(page);

  // переключение workspace открывает его проекты
  await page.getByLabel('Workspace').selectOption(workspaceId);
  await expect(page).toHaveURL(new RegExp(`/workspaces/${workspaceId}/projects$`));

  await page.getByRole('link', { name: 'Участники' }).click();
  await expect(page).toHaveURL(new RegExp(`/workspaces/${workspaceId}/members$`));

  await page.getByRole('link', { name: 'Приглашения' }).click();
  await expect(page).toHaveURL(new RegExp(`/workspaces/${workspaceId}/invites$`));

  await page.getByRole('link', { name: 'Сессии' }).click();
  await expect(page).toHaveURL(new RegExp(`/workspaces/${workspaceId}/sessions$`));

  await page.getByRole('link', { name: 'Токены' }).click();
  await expect(page).toHaveURL(/\/tokens$/);
  await expect(page.getByRole('heading', { name: 'Personal access tokens' })).toBeVisible();

  // неаутентифицированный маршрут закрыт
  await page.getByRole('button', { name: 'Выйти' }).click();
  await expect(page).toHaveURL(/\/login$/);

  await page.goto('/tokens');
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByTestId('login-form')).toBeVisible();
});
