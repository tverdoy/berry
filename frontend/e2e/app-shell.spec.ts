import { expect, test } from '@playwright/test';

import { createApiContext, ensureOwnerSession, getOwnerWorkspaceId, signInOwner } from './helpers';

function uniqueName(prefix: string): string {
  return `${prefix} ${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
}

/**
 * Сценарии каркаса приложения berry (спеки `app-shell`, `design-language`, `office-shell`):
 * палитра команд ⌘K, переключатель темы с сохранением, свёртка боковой панели,
 * изменяемый разделитель сплита, навигация по поверхностям проекта, справка по
 * хоткеям `?` и тосты.
 */

test('каркас: палитра команд, тема, боковая панель, сплит, хоткеи и тосты', async ({
  page,
  context,
}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);

  const api = await createApiContext();
  let workspaceId: string;
  let projectId: string;
  try {
    const csrf = await ensureOwnerSession(api);
    workspaceId = await getOwnerWorkspaceId(api);
    const created = await api.post(`/api/workspaces/${workspaceId}/projects`, {
      headers: { 'X-CSRF-Token': csrf },
      data: { name: uniqueName('Проект каркаса') },
    });
    if (!created.ok()) {
      throw new Error(`Проект не создан: ${created.status()} ${await created.text()}`);
    }
    const project = (await created.json()) as { id: string };
    projectId = project.id;
  } finally {
    await api.dispose();
  }

  await signInOwner(page);
  const projectBase = `/workspaces/${workspaceId}/projects/${projectId}`;
  await page.goto(`${projectBase}/board`);
  await expect(page.getByTestId('board-surface')).toBeVisible();
  await expect(page.getByTestId('office-assistant')).toBeVisible();

  // 1. Навигация по поверхностям проекта без перезагрузки.
  const nav = page.getByTestId('project-nav');
  await expect(nav.getByTestId('project-nav-board')).toBeVisible();
  await expect(nav.getByTestId('project-nav-queues')).toBeVisible();
  await expect(nav.getByTestId('project-nav-coo')).toBeVisible();
  await expect(nav.getByTestId('project-nav-improvements')).toBeVisible();
  await expect(nav.getByTestId('project-nav-settings')).toBeVisible();
  await expect(nav.getByTestId('project-nav-tools')).toBeVisible();

  // Ввод текста в композер сохраняется при переходе между поверхностями.
  const composer = page.getByTestId('composer-input');
  await composer.fill('черновик вопроса');
  await nav.getByTestId('project-nav-settings').click();
  await expect(page).toHaveURL(new RegExp(`${projectBase}/settings$`));
  await expect(composer).toHaveValue('черновик вопроса');

  // 2. Палитра команд ⌘K: нечёткий поиск «очер» → переход в очереди, пустой поиск, Escape.
  await page.getByTestId('command-palette-trigger').click();
  const palette = page.getByTestId('command-palette');
  await expect(palette).toBeVisible();

  const search = palette.getByRole('combobox');
  await search.fill('несуществующаякомандаxyz');
  await expect(palette.getByTestId('command-palette-empty')).toBeVisible();

  await page.keyboard.press('Escape');
  await expect(palette).toHaveCount(0);
  await expect(page.getByTestId('command-palette-trigger')).toBeFocused();

  await page.keyboard.press('ControlOrMeta+k');
  await expect(palette).toBeVisible();
  await search.fill('очер');
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(new RegExp(`${projectBase}/queues/questions$`));
  await expect(palette).toHaveCount(0);

  // 3. Переключение темы и сохранение после перезагрузки.
  const themeTrigger = page.getByTestId('theme-switcher').getByRole('button');
  await themeTrigger.click();
  await page.getByTestId('theme-menu').locator('[data-theme-option="dark"]').click();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');

  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');

  await page.getByTestId('theme-switcher').getByRole('button').click();
  await page.getByTestId('theme-menu').locator('[data-theme-option="light"]').click();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');

  // 4. Свёртка боковой панели с сохранением.
  await page.getByTestId('sidebar-toggle').click();
  await expect(page.locator('.shell')).toHaveAttribute('data-sidebar', 'collapsed');
  await page.reload();
  await expect(page.locator('.shell')).toHaveAttribute('data-sidebar', 'collapsed');
  await page.getByTestId('sidebar-toggle').click();
  await expect(page.locator('.shell')).toHaveAttribute('data-sidebar', 'expanded');

  // 5. Изменение ширины сплита с клавиатуры и сохранение, свёртка ассистента ⌘\.
  const handle = page.getByTestId('split-handle');
  const before = Number(await handle.getAttribute('aria-valuenow'));
  await handle.focus();
  await page.keyboard.press('ArrowRight');
  await page.keyboard.press('ArrowRight');
  const after = Number(await handle.getAttribute('aria-valuenow'));
  expect(after).toBe(before + 32);

  await page.reload();
  expect(Number(await page.getByTestId('split-handle').getAttribute('aria-valuenow'))).toBe(after);

  await page.keyboard.press('ControlOrMeta+\\');
  await expect(page.getByTestId('office-assistant')).toBeHidden();
  await expect(page.getByTestId('assistant-expand')).toBeVisible();
  await page.getByTestId('assistant-expand').click();
  await expect(page.getByTestId('office-assistant')).toBeVisible();

  // 6. Хоткеи: ? открывает справку вне поля ввода и НЕ срабатывает в композере.
  await page.getByTestId('composer-input').focus();
  await page.keyboard.type('?');
  await expect(page.getByTestId('shortcuts-dialog')).toHaveCount(0);

  await page.getByTestId('office-surface').click({ position: { x: 10, y: 10 } });
  await page.keyboard.press('?');
  await expect(page.getByTestId('shortcuts-dialog')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('shortcuts-dialog')).toHaveCount(0);

  // 7. Тост при копировании токена.
  await page.getByRole('link', { name: 'Токены' }).click();
  await expect(page).toHaveURL(/\/tokens$/);
  await page.getByLabel('Название', { exact: true }).fill(uniqueName('Тост-токен'));
  await page.getByLabel('projects:read').check();
  await page.getByRole('button', { name: 'Выпустить токен' }).click();
  await page.getByRole('button', { name: 'Скопировать' }).click();
  await expect(page.getByTestId('toast')).toContainText('Скопировано');
});
