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

function uniqueName(prefix: string): string {
  return `${prefix} ${Date.now().toString(36)}`;
}

test('owner создаёт workspace и проект, затем удаляет workspace', async ({ page }) => {
  await signInOwner(page);
  await page.goto('/workspaces');

  const workspaceName = uniqueName('Workspace e2e');
  await page.getByLabel('Название', { exact: true }).fill(workspaceName);
  await page.getByRole('button', { name: 'Создать workspace' }).click();

  const created = page.getByTestId('workspace-item').filter({ hasText: workspaceName });
  await expect(created).toBeVisible();
  await expect(created).toContainText('owner');

  await created.getByRole('link', { name: 'Открыть' }).click();
  await expect(page).toHaveURL(/\/workspaces\/[0-9a-f-]+\/projects$/);
  await expect(page.getByRole('heading', { name: 'Проекты' })).toBeVisible();

  const projectName = uniqueName('Проект e2e');
  await page.getByLabel('Название', { exact: true }).fill(projectName);
  await page.getByRole('button', { name: 'Создать проект' }).click();
  await expect(page.getByTestId('project-row').filter({ hasText: projectName })).toBeVisible();

  await page.goto('/workspaces');
  const item = page.getByTestId('workspace-item').filter({ hasText: workspaceName });
  await item.getByRole('button', { name: 'Удалить workspace' }).click();
  await item.getByRole('button', { name: 'Точно удалить' }).click();
  await expect(page.getByTestId('workspace-item').filter({ hasText: workspaceName })).toHaveCount(
    0,
  );
});

test('admin управляет проектами и участниками', async ({ browser }) => {
  const workspaceId = await ownerWorkspaceId();
  const admin = await seedUserWithRole(browser, 'admin', 'admin-e2e');
  try {
    await admin.page.goto(`/workspaces/${workspaceId}/projects`);
    await expect(admin.page.getByRole('button', { name: 'Создать проект' })).toBeVisible();

    const projectName = uniqueName('Проект админа');
    await admin.page.getByLabel('Название', { exact: true }).fill(projectName);
    await admin.page.getByRole('button', { name: 'Создать проект' }).click();
    await expect(
      admin.page.getByTestId('project-row').filter({ hasText: projectName }),
    ).toBeVisible();

    await admin.page.goto(`/workspaces/${workspaceId}/members`);
    await expect(admin.page.getByRole('button', { name: 'Изменить роль' }).first()).toBeVisible();

    await admin.page.getByRole('button', { name: 'Изменить роль' }).first().click();
    // назначить owner может только owner: admin такой роли не получает
    await expect(admin.page.getByLabel('Роль').locator('option')).toHaveCount(3);
  } finally {
    await admin.context.close();
  }
});

test('member не создаёт проекты и не управляет участниками', async ({ browser }) => {
  const workspaceId = await ownerWorkspaceId();
  const member = await seedUserWithRole(browser, 'member', 'member-e2e');
  try {
    await member.page.goto(`/workspaces/${workspaceId}/projects`);
    await expect(member.page.getByRole('button', { name: 'Создать проект' })).toHaveCount(0);

    await member.page.goto(`/workspaces/${workspaceId}/members`);
    await expect(member.page.getByRole('button', { name: 'Изменить роль' })).toHaveCount(0);
    await expect(member.page.getByRole('button', { name: 'Исключить' })).toHaveCount(0);

    // закрытый раздел доступен по прямой ссылке, но сервер отвечает 403
    await member.page.goto(`/workspaces/${workspaceId}/invites`);
    await expect(member.page.getByText('Недостаточно прав для действия')).toBeVisible();
  } finally {
    await member.context.close();
  }
});

test('viewer только читает', async ({ browser }) => {
  const workspaceId = await ownerWorkspaceId();
  const viewer = await seedUserWithRole(browser, 'viewer', 'viewer-e2e');
  try {
    await viewer.page.goto(`/workspaces/${workspaceId}/projects`);
    await expect(viewer.page.getByRole('button', { name: 'Создать проект' })).toHaveCount(0);

    await viewer.page.goto(`/workspaces/${workspaceId}/members`);
    await expect(viewer.page.getByRole('button', { name: 'Изменить роль' })).toHaveCount(0);

    await viewer.page.goto(`/workspaces/${workspaceId}/sessions`);
    await expect(viewer.page.getByText('Недостаточно прав для действия')).toBeVisible();
  } finally {
    await viewer.context.close();
  }
});
