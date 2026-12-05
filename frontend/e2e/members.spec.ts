import { expect, test } from '@playwright/test';

import {
  createApiContext,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedUserWithRole,
  signInOwner,
} from './helpers';

async function ownerWorkspaceId(): Promise<string> {
  const api = await createApiContext();
  try {
    await ensureOwnerSession(api);
    return await getOwnerWorkspaceId(api);
  } finally {
    await api.dispose();
  }
}

test('owner выпускает приглашение, показывает ссылку один раз и отзывает его', async ({ page }) => {
  const workspaceId = await ownerWorkspaceId();
  await signInOwner(page);
  await page.goto(`/workspaces/${workspaceId}/invites`);

  await page.getByLabel('Роль по приглашению').selectOption('admin');
  await page.getByRole('button', { name: 'Выпустить приглашение' }).click();

  const link = await page.getByTestId('invite-link').inputValue();
  expect(link).toContain('/invite/');

  const row = page.getByTestId('invite-row').first();
  await expect(row).toContainText('admin');
  await expect(row).toContainText('активно');

  await row.getByRole('button', { name: 'Отозвать' }).click();
  await expect(page.getByTestId('invite-row').first()).toContainText('отозвано');
});

test('owner исключает участника после подтверждения', async ({ page, browser }) => {
  const workspaceId = await ownerWorkspaceId();
  const member = await seedUserWithRole(browser, 'member', 'remove-member-e2e');
  await member.context.close();

  await signInOwner(page);
  await page.goto(`/workspaces/${workspaceId}/members`);

  const row = page.getByTestId('member-row').filter({ hasText: 'remove-member-e2e' });
  await expect(row).toBeVisible();

  await row.getByRole('button', { name: 'Исключить' }).click();
  await expect(row.getByRole('button', { name: 'Точно исключить' })).toBeVisible();
  await row.getByRole('button', { name: 'Точно исключить' }).click();

  await expect(page.getByTestId('member-row').filter({ hasText: 'remove-member-e2e' })).toHaveCount(
    0,
  );
});

test('owner изменяет роль участника', async ({ page, browser }) => {
  const workspaceId = await ownerWorkspaceId();
  const member = await seedUserWithRole(browser, 'member', 'role-member-e2e');
  await member.context.close();

  await signInOwner(page);
  await page.goto(`/workspaces/${workspaceId}/members`);

  const row = page.getByTestId('member-row').filter({ hasText: 'role-member-e2e' });
  await expect(row).toBeVisible();
  await expect(row).toContainText('member');

  await row.getByRole('button', { name: 'Изменить роль' }).click();
  await page.getByLabel('Роль').selectOption('viewer');
  await page.getByRole('button', { name: 'Сохранить' }).click();

  await expect(page.getByTestId('member-row').filter({ hasText: 'role-member-e2e' })).toContainText(
    'viewer',
  );
});
