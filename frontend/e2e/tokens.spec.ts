import { expect, test } from '@playwright/test';

import { signInOwner } from './helpers';

test('owner выпускает personal access token и отзывает его', async ({ page }) => {
  await signInOwner(page);
  await page.goto('/tokens');

  const tokenName = `Токен e2e ${Date.now().toString(36)}`;
  await page.getByLabel('Название', { exact: true }).fill(tokenName);
  await page.getByLabel('projects:read').check();
  await page.getByRole('button', { name: 'Выпустить токен' }).click();

  const value = await page.getByTestId('issued-token').inputValue();
  expect(value).toContain('ber_pat_');

  const row = page.getByTestId('token-row').filter({ hasText: tokenName });
  await expect(row).toBeVisible();
  await expect(row).toContainText('projects:read');

  await row.getByRole('button', { name: 'Отозвать' }).click();
  await expect(page.getByTestId('token-row').filter({ hasText: tokenName })).toContainText(
    'отозван',
  );
});
