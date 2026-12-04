import { expect, test } from '@playwright/test';

import { createApiContext, ensureOwnerSession, getOwnerWorkspaceId, signInOwner } from './helpers';

test('регистрация по приглашению', async ({ page, browser }) => {
  const api = await createApiContext();
  let workspaceId: string;
  try {
    await ensureOwnerSession(api);
    workspaceId = await getOwnerWorkspaceId(api);
  } finally {
    await api.dispose();
  }

  await signInOwner(page);
  await page.goto(`/workspaces/${workspaceId}/invites`);
  await page.getByLabel('Роль по приглашению').selectOption('member');
  await page.getByRole('button', { name: 'Выпустить приглашение' }).click();

  const link = await page.getByTestId('invite-link').inputValue();
  expect(link).toContain('/invite/');

  const context = await browser.newContext();
  const invitePage = await context.newPage();
  try {
    await invitePage.goto(link);
    await expect(invitePage.getByTestId('invite-form')).toBeVisible();
    await invitePage.getByLabel('Имя пользователя').fill('invited-member');
    await invitePage.getByLabel('Пароль').fill('invited-password-123');
    await invitePage.getByRole('button', { name: 'Зарегистрироваться' }).click();

    await expect(invitePage).toHaveURL(/\/workspaces$/);
    await expect(invitePage.getByRole('heading', { name: 'Workspaces' })).toBeVisible();
    await expect(
      invitePage.getByTestId('workspace-item').filter({ hasText: 'Основной workspace' }),
    ).toBeVisible();
  } finally {
    await context.close();
  }
});
