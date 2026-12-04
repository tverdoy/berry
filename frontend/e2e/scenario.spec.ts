import { expect, test } from '@playwright/test';

import {
  MEMBER_PASSWORD,
  createApiContext,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedUserWithRole,
  signInOwner,
} from './helpers';

function uniqueName(prefix: string): string {
  return `${prefix} ${Date.now().toString(36)}`;
}

test('сквозной сценарий: владелец, проект, приглашение, регистрация, вход участника, права viewer', async ({
  page,
  browser,
}) => {
  const api = await createApiContext();
  let workspaceId: string;
  try {
    await ensureOwnerSession(api);
    workspaceId = await getOwnerWorkspaceId(api);
  } finally {
    await api.dispose();
  }

  // 1. Владелец входит (на пустой установке — создаёт первого пользователя).
  await signInOwner(page);

  // 2. Владелец создаёт проект.
  await page.goto(`/workspaces/${workspaceId}/projects`);
  const projectName = uniqueName('Сквозной проект');
  await page.getByLabel('Название', { exact: true }).fill(projectName);
  await page.getByRole('button', { name: 'Создать проект' }).click();
  await expect(page.getByTestId('project-row').filter({ hasText: projectName })).toBeVisible();

  // 3. Владелец выпускает приглашение участнику и показывает ссылку один раз.
  await page.goto(`/workspaces/${workspaceId}/invites`);
  await page.getByLabel('Роль по приглашению').selectOption('member');
  await page.getByRole('button', { name: 'Выпустить приглашение' }).click();
  const inviteLink = await page.getByTestId('invite-link').inputValue();
  expect(inviteLink).toContain('/invite/');

  // 4. Участник регистрируется по ссылке и сразу оказывается в workspace.
  const memberContext = await browser.newContext();
  const memberPage = await memberContext.newPage();
  try {
    await memberPage.goto(inviteLink);
    await expect(memberPage.getByTestId('invite-form')).toBeVisible();
    await memberPage.getByLabel('Имя пользователя').fill('scenario-member');
    await memberPage.getByLabel('Пароль').fill(MEMBER_PASSWORD);
    await memberPage.getByRole('button', { name: 'Зарегистрироваться' }).click();
    await expect(memberPage).toHaveURL(/\/workspaces$/);

    // 5. Участник видит проект, но не может создавать проекты и управлять участниками.
    await memberPage.goto(`/workspaces/${workspaceId}/projects`);
    await expect(
      memberPage.getByTestId('project-row').filter({ hasText: projectName }),
    ).toBeVisible();
    await expect(memberPage.getByRole('button', { name: 'Создать проект' })).toHaveCount(0);
    await memberPage.goto(`/workspaces/${workspaceId}/members`);
    await expect(memberPage.getByRole('button', { name: 'Изменить роль' })).toHaveCount(0);
  } finally {
    await memberContext.close();
  }

  // 6. Viewer только читает: создание проекта и управление участниками недоступны.
  const viewer = await seedUserWithRole(browser, 'viewer', 'scenario-viewer');
  try {
    await viewer.page.goto(`/workspaces/${workspaceId}/projects`);
    await expect(
      viewer.page.getByTestId('project-row').filter({ hasText: projectName }),
    ).toBeVisible();
    await expect(viewer.page.getByRole('button', { name: 'Создать проект' })).toHaveCount(0);
    await viewer.page.goto(`/workspaces/${workspaceId}/invites`);
    await expect(viewer.page.getByText('Недостаточно прав для действия')).toBeVisible();
  } finally {
    await viewer.context.close();
  }
});
