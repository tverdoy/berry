import { expect, request } from '@playwright/test';
import type { APIRequestContext, Browser, BrowserContext, Page } from '@playwright/test';

export const API_BASE_URL = process.env.BERRY_API_URL ?? 'http://localhost:8000';
export const OWNER_USERNAME = process.env.BERRY_E2E_OWNER_USERNAME ?? 'owner';
export const OWNER_PASSWORD = process.env.BERRY_E2E_OWNER_PASSWORD ?? 'owner-password-123';
export const OWNER_WORKSPACE_NAME = 'Основной workspace';
export const MEMBER_PASSWORD = 'member-password-123';

export type WorkspaceRole = 'owner' | 'admin' | 'member' | 'viewer';

/** Контекст API для подготовки данных. */
export async function createApiContext(): Promise<APIRequestContext> {
  return request.newContext({ baseURL: API_BASE_URL });
}

/**
 * Гарантирует наличие владельца и возвращает его CSRF-токен.
 * На пустой установке владелец создаётся через API, иначе выполняется вход.
 */
export async function ensureOwnerSession(api: APIRequestContext): Promise<string> {
  const statusResponse = await api.get('/api/auth/bootstrap/status');
  if (!statusResponse.ok()) {
    throw new Error(`Статус установки недоступен: ${statusResponse.status()}`);
  }
  const status = (await statusResponse.json()) as { open: boolean };

  const response = status.open
    ? await api.post('/api/auth/bootstrap', {
        data: {
          username: OWNER_USERNAME,
          password: OWNER_PASSWORD,
          workspace_name: OWNER_WORKSPACE_NAME,
        },
      })
    : await api.post('/api/auth/login', {
        data: { username: OWNER_USERNAME, password: OWNER_PASSWORD },
      });

  if (!response.ok()) {
    throw new Error(`Вход владельца не выполнен (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { csrf_token: string };
  return body.csrf_token;
}

/** Идентификатор рабочего workspace владельца. */
export async function getOwnerWorkspaceId(api: APIRequestContext): Promise<string> {
  const response = await api.get('/api/workspaces');
  if (!response.ok()) {
    throw new Error(`Список workspaces недоступен: ${response.status()}`);
  }
  const workspaces = (await response.json()) as Array<{ id: string; name: string }>;
  const workspace = workspaces.find((item) => item.name === OWNER_WORKSPACE_NAME) ?? workspaces[0];
  if (!workspace) {
    throw new Error('У владельца нет ни одного workspace');
  }
  return workspace.id;
}

/** Вход владельца через UI: bootstrap на пустой установке, иначе форма входа. */
export async function signInOwner(page: Page): Promise<void> {
  await page.goto('/login');
  await page
    .locator('[data-testid="bootstrap-form"], [data-testid="login-form"]')
    .first()
    .waitFor();

  const bootstrapForm = page.getByTestId('bootstrap-form');
  if (await bootstrapForm.isVisible()) {
    await bootstrapForm.getByLabel('Имя пользователя').fill(OWNER_USERNAME);
    await bootstrapForm.getByLabel('Пароль').fill(OWNER_PASSWORD);
    await bootstrapForm.getByLabel('Название workspace').fill(OWNER_WORKSPACE_NAME);
    await bootstrapForm.getByRole('button', { name: 'Создать установку' }).click();
  } else {
    const loginForm = page.getByTestId('login-form');
    await loginForm.getByLabel('Имя пользователя').fill(OWNER_USERNAME);
    await loginForm.getByLabel('Пароль').fill(OWNER_PASSWORD);
    await loginForm.getByRole('button', { name: 'Войти' }).click();
  }

  await expect(page).toHaveURL(/\/workspaces$/);
}

export interface SeededUser {
  username: string;
  context: BrowserContext;
  page: Page;
}

/**
 * Создаёт пользователя с заданной ролью в рабочем workspace:
 * владелец выпускает приглашение, пользователь регистрируется по нему.
 * Возвращает готовое окно браузера с активной сессией.
 */
export async function seedUserWithRole(
  browser: Browser,
  role: WorkspaceRole,
  username: string,
): Promise<SeededUser> {
  const ownerApi = await createApiContext();
  let userApi: APIRequestContext | null = null;
  try {
    const csrf = await ensureOwnerSession(ownerApi);
    const workspaceId = await getOwnerWorkspaceId(ownerApi);

    const inviteResponse = await ownerApi.post(`/api/workspaces/${workspaceId}/invites`, {
      headers: { 'X-CSRF-Token': csrf },
      data: { role },
    });
    if (!inviteResponse.ok()) {
      throw new Error(
        `Приглашение (${role}) не выпущено: ${inviteResponse.status()} ${await inviteResponse.text()}`,
      );
    }
    const invite = (await inviteResponse.json()) as { token: string };

    userApi = await createApiContext();
    const registerResponse = await userApi.post('/api/auth/register', {
      data: { invite_token: invite.token, username, password: MEMBER_PASSWORD },
    });
    if (!registerResponse.ok()) {
      throw new Error(
        `Регистрация ${username} не выполнена: ${registerResponse.status()} ${await registerResponse.text()}`,
      );
    }

    const storageState = await userApi.storageState();
    const context = await browser.newContext({ storageState });
    const page = await context.newPage();
    return { username, context, page };
  } finally {
    await ownerApi.dispose();
    if (userApi) {
      await userApi.dispose();
    }
  }
}
