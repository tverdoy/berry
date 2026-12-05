import { expect, test } from '@playwright/test';

import { OWNER_PASSWORD, OWNER_USERNAME, OWNER_WORKSPACE_NAME, signInOwner } from './helpers';

test.describe('вход и первый пользователь', () => {
  test('пустая установка: первый пользователь создаётся формой bootstrap', async ({ page }) => {
    test.skip(
      process.env.BERRY_E2E_INSTALLATION_EMPTY !== '1',
      'Требуется пустая установка: выполните «make e2e-reset»',
    );

    await page.goto('/login');
    const form = page.getByTestId('bootstrap-form');
    await expect(form).toBeVisible();

    await form.getByLabel('Имя пользователя').fill(OWNER_USERNAME);
    await form.getByLabel('Пароль').fill(OWNER_PASSWORD);
    await form.getByLabel('Название workspace').fill(OWNER_WORKSPACE_NAME);
    await form.getByRole('button', { name: 'Создать установку' }).click();

    await expect(page).toHaveURL(/\/workspaces$/);
    await expect(page.getByRole('heading', { name: 'Workspaces' })).toBeVisible();
    await expect(page.getByTestId('workspace-item')).toHaveCount(1);
  });

  test('вход по паролю и выход из приложения', async ({ page }) => {
    await signInOwner(page);
    await expect(page.getByRole('heading', { name: 'Workspaces' })).toBeVisible();

    await page.getByRole('button', { name: 'Выйти' }).click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.getByTestId('login-form')).toBeVisible();
  });

  test('неверные учётные данные показывают ошибку, связанную с полем', async ({ page }) => {
    await page.goto('/login');
    const form = page.getByTestId('login-form');
    await expect(form).toBeVisible();

    await form.getByLabel('Имя пользователя').fill(OWNER_USERNAME);
    await form.getByLabel('Пароль').fill('wrong-password-000');
    await form.getByRole('button', { name: 'Войти' }).click();

    await expect(form.getByLabel('Пароль')).toHaveAttribute('aria-invalid', 'true');
    await expect(form.getByLabel('Пароль')).toHaveAccessibleDescription(
      /Неверное имя пользователя или пароль/,
    );
  });
});
