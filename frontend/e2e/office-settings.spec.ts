import { expect, test } from '@playwright/test';
import type { APIRequestContext } from '@playwright/test';

import {
  FAKE_PROVIDER_API_KEY,
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedModelChain,
  seedUserWithRole,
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

/** Адрес поверхности настроек проекта с разделом. */
function settingsUrl(workspaceId: string, projectId: string, section?: string): string {
  const base = `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/settings`;
  return section ? `${base}?section=${section}` : base;
}

test('настройки: разделы открываются, неизвестный раздел открывает тулзы', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект настроек'));

    await signInOwner(page);
    await page.goto(settingsUrl(workspaceId, projectId));

    const surface = page.getByTestId('settings-surface');
    await expect(surface).toBeVisible();
    await expect(surface).toHaveAttribute('data-section', 'tools');
    await expect(surface.getByRole('tab', { name: 'Тулзы' })).toBeVisible();
    await expect(surface.getByRole('tab', { name: 'Репозиторий' })).toBeVisible();
    await expect(surface.getByRole('tab', { name: 'MCP-серверы' })).toBeVisible();
    await expect(surface.getByRole('tab', { name: 'Роли' })).toBeVisible();
    await expect(surface.getByRole('tab', { name: 'Модели' })).toBeVisible();

    // Deep-link на раздел ролей.
    await surface.getByRole('tab', { name: 'Роли' }).click();
    await expect(surface).toHaveAttribute('data-section', 'roles');
    await expect(surface.getByTestId('settings-roles')).toBeVisible();
    await expect(page).toHaveURL(/section=roles$/);

    // Неизвестный раздел открывает тулзы.
    await page.goto(settingsUrl(workspaceId, projectId, 'unknown-section'));
    await expect(surface).toHaveAttribute('data-section', 'tools');
    await expect(surface.getByTestId('settings-tools')).toBeVisible();
  } finally {
    await api.dispose();
  }
});

test('настройки: режим тулза меняется, токен репозитория показывается маской', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект тулзов'));

    // Настройки репозитория: сервер отдаёт только маску токена.
    const repository = await api.put(
      `/api/workspaces/${workspaceId}/projects/${projectId}/repository`,
      {
        headers: { 'X-CSRF-Token': csrf },
        data: {
          url: 'https://git.example.test/berry/berry.git',
          default_branch: 'main',
          token: 'e2e-secret-token',
        },
      },
    );
    if (!repository.ok()) {
      throw new Error(
        `Репозиторий не настроен (${repository.status()}): ${await repository.text()}`,
      );
    }

    await signInOwner(page);

    // Раздел тулзов: режим тулза меняется владельцем.
    await page.goto(settingsUrl(workspaceId, projectId, 'tools'));
    const tools = page.getByTestId('settings-tools');
    await expect(tools).toBeVisible();
    const row = page.locator('[data-testid="tool-policy-row"][data-tool-name="fs_read"]');
    await expect(row).toBeVisible();
    await row.locator('select').selectOption('approval_required');
    await expect(row).toContainText('требует подтверждения');

    // Раздел репозитория: видна маска токена, сам токен не возвращается.
    await page.getByRole('tab', { name: 'Репозиторий' }).click();
    const repositorySection = page.getByTestId('settings-repository');
    await expect(repositorySection).toBeVisible();
    await expect(repositorySection).toContainText('Токен:');
    await expect(repositorySection).not.toContainText('e2e-secret-token');
    await expect(repositorySection.getByLabel('Токен', { exact: true })).toHaveValue('');
  } finally {
    await api.dispose();
  }
});

test('настройки: ключ провайдера не показывается', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект ключей'));
    const seeded = await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
    });

    await signInOwner(page);
    await page.goto(settingsUrl(workspaceId, projectId, 'models'));

    const models = page.getByTestId('settings-models');
    await expect(models.getByTestId('settings-providers-table')).toBeVisible();
    const row = models.getByTestId(`settings-provider-${seeded.providerId}`);
    await expect(row).toBeVisible();

    // Значение ключа не приходит: в таблице только маска последних символов.
    await expect(row).not.toContainText(FAKE_PROVIDER_API_KEY);
    await expect(models).not.toContainText(FAKE_PROVIDER_API_KEY);
  } finally {
    await api.dispose();
  }
});

test('настройки: назначение роли сохраняется владельцем и недоступно участнику', async ({
  page,
  browser,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект ролей'));
    const seeded = await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
    });

    await signInOwner(page);
    await page.goto(settingsUrl(workspaceId, projectId, 'roles'));

    const roles = page.getByTestId('settings-roles');
    await expect(roles).toBeVisible();
    // Каталог ролей: набор тулзов, доступ к MCP, handoff и эффективная цепочка.
    await expect(roles.getByTestId('role-tools-coordinator')).toBeVisible();
    await expect(roles.getByTestId('role-mcp-coordinator')).toBeVisible();
    await expect(roles.getByTestId('role-handoff-coordinator')).toBeVisible();
    await expect(roles.getByTestId('role-chain-coordinator')).toBeVisible();

    // Назначение цепочки модели роли сохраняется по праву provider.manage.
    const editor = roles.getByTestId('role-coordinator-editor');
    await expect(editor).toBeVisible();
    await editor.getByLabel('Модель в цепочку').selectOption(seeded.modelIds[0] ?? '');
    await editor.getByRole('button', { name: 'Добавить в цепочку' }).click();
    await editor.getByRole('button', { name: 'Сохранить цепочку' }).click();
    await expect(editor.getByTestId('chain-item').first()).toContainText('fake-gpt');

    // Участник без права provider.manage не меняет назначение.
    // Имя пользователя: латиница, цифры, точка, дефис и подчёркивание.
    const member = await seedUserWithRole(browser, 'member', uniqueName('uchastnik'));
    try {
      await member.page.goto(settingsUrl(workspaceId, projectId, 'roles'));
      const memberRoles = member.page.getByTestId('settings-roles');
      await expect(memberRoles).toBeVisible();
      await expect(memberRoles).toContainText('только чтение');
      await expect(memberRoles.getByRole('button', { name: 'Сохранить цепочку' })).toHaveCount(0);
    } finally {
      await member.context.close();
    }
  } finally {
    await api.dispose();
  }
});
