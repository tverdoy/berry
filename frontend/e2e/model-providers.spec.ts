import { expect, request, test } from '@playwright/test';
import type { BrowserContext } from '@playwright/test';

import {
  API_BASE_URL,
  FAKE_PROVIDER_API_KEY,
  FAKE_PROVIDER_BASE_URL,
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedUserWithRole,
} from './helpers';

/** Уникальный суффикс имён: сценарии работают с общей dev-БД. */
function uniqueSuffix(): string {
  return `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
}

/** Идентификатор рабочего workspace владельца. */
async function ownerWorkspaceId(): Promise<string> {
  const api = await createApiContext();
  try {
    await ensureOwnerSession(api);
    return await getOwnerWorkspaceId(api);
  } finally {
    await api.dispose();
  }
}

/** CSRF-токен сессии: изменяющие запросы требуют заголовка. */
async function csrfToken(context: BrowserContext): Promise<string> {
  const cookies = await context.cookies();
  return cookies.find((cookie) => cookie.name === 'berry_csrf')?.value ?? '';
}

test('admin настраивает провайдера, модель, цепочку и удаление', async ({ browser }) => {
  // Сценарий проходит весь экран провайдеров: 30 секунд по умолчанию в CI не хватает.
  test.setTimeout(120_000);
  const suffix = uniqueSuffix();
  const workspaceId = await ownerWorkspaceId();
  const admin = await seedUserWithRole(browser, 'admin', `provider-admin-${suffix}`);
  const page = admin.page;

  // Проект создаётся заранее: список проектов читается при загрузке экрана.
  const projectName = `Проект e2e ${suffix}`;
  const adminApi = await request.newContext({
    baseURL: API_BASE_URL,
    storageState: await admin.context.storageState(),
  });
  let projectId: string;
  try {
    projectId = await createProject(
      adminApi,
      await csrfToken(admin.context),
      workspaceId,
      projectName,
    );
  } finally {
    await adminApi.dispose();
  }

  try {
    await page.goto(`/workspaces/${workspaceId}/providers`);
    await expect(page.getByRole('heading', { name: 'Провайдеры моделей' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Провайдеры' })).toBeVisible();

    // Создание провайдера: ключ вводится один раз и обратно не читается.
    const providerName = `Провайдер e2e ${suffix}`;
    await page.getByRole('button', { name: 'Добавить провайдера' }).click();
    await page.getByLabel('Название', { exact: true }).fill(providerName);
    await page.getByLabel('Тип', { exact: true }).selectOption('openai_compatible');
    await page.getByLabel('Base URL', { exact: true }).fill(FAKE_PROVIDER_BASE_URL);
    await page.getByLabel('API-ключ', { exact: true }).fill(FAKE_PROVIDER_API_KEY);
    await page.getByRole('button', { name: 'Создать провайдера' }).click();

    const providerRow = page.getByTestId('provider-row').filter({ hasText: providerName });
    await expect(providerRow).toBeVisible();
    await expect(providerRow.getByTestId('provider-key-mask')).toContainText('*');
    // Значение ключа не показывается: только маска.
    await expect(providerRow).not.toContainText(FAKE_PROVIDER_API_KEY);

    // При изменении поле ключа пустое и означает «не менять».
    await providerRow.getByRole('button', { name: 'Изменить', exact: true }).click();
    await expect(
      page.getByTestId('provider-form').getByLabel('API-ключ', { exact: true }),
    ).toHaveValue('');
    await page
      .getByTestId('provider-form')
      .getByRole('button', { name: 'Отмена', exact: true })
      .click();

    // Модель провайдера: идентификатор, отображаемое название, флаги и цены.
    await providerRow.getByRole('button', { name: 'Модели' }).click();
    const modelForm = page.getByTestId('model-form');
    await modelForm.getByLabel('Идентификатор для API', { exact: true }).fill('fake-gpt');
    await modelForm.getByLabel('Отображаемое название', { exact: true }).fill('Fake GPT');
    await modelForm.getByLabel('Окно контекста', { exact: true }).fill('128000');
    await modelForm.getByLabel('Лимит выходных токенов', { exact: true }).fill('4096');
    await modelForm.getByLabel('Цена входа за млн токенов', { exact: true }).fill('3');
    await modelForm.getByLabel('Цена выхода за млн токенов', { exact: true }).fill('15');
    await modelForm.getByLabel('Вызов тулзов', { exact: true }).check();
    await page.getByRole('button', { name: 'Создать модель' }).click();

    const modelRow = page.getByTestId('model-row').filter({ hasText: 'fake-gpt' });
    await expect(modelRow).toBeVisible();
    await expect(modelRow).toContainText('тулзы');
    await expect(modelRow).toContainText('вход: 3');
    await expect(modelRow).toContainText('выход: 15');
    await expect(modelRow).toContainText('USD');

    // Вторая модель удаляется: она не используется в назначении.
    await modelForm.getByLabel('Идентификатор для API', { exact: true }).fill('fake-mini');
    await modelForm.getByLabel('Отображаемое название', { exact: true }).fill('Fake Mini');
    await page.getByRole('button', { name: 'Создать модель' }).click();
    const miniRow = page.getByTestId('model-row').filter({ hasText: 'fake-mini' });
    await expect(miniRow).toBeVisible();
    await miniRow.getByRole('button', { name: 'Удалить', exact: true }).click();
    await miniRow.getByRole('button', { name: 'Точно удалить', exact: true }).click();
    await expect(page.getByTestId('model-row').filter({ hasText: 'fake-mini' })).toHaveCount(0);

    // Третья модель нужна для проверки порядка цепочки.
    await modelForm.getByLabel('Идентификатор для API', { exact: true }).fill('fake-alt');
    await modelForm.getByLabel('Отображаемое название', { exact: true }).fill('Fake Alt');
    await page.getByRole('button', { name: 'Создать модель' }).click();
    await expect(page.getByTestId('model-row').filter({ hasText: 'fake-alt' })).toBeVisible();

    // Проверка подключения: успех или тип ошибки, без значения ключа.
    await providerRow.getByRole('button', { name: 'Проверить подключение' }).click();
    await expect(providerRow.getByTestId('provider-check')).toContainText('подключение работает');
    await expect(providerRow.getByTestId('provider-check')).not.toContainText(
      FAKE_PROVIDER_API_KEY,
    );

    // Цепочка workspace: от одной до пяти моделей, порядок значим.
    const workspaceChain = page.getByTestId('chain-workspace-editor');
    const removeButtons = workspaceChain.getByRole('button', { name: /^Убрать модель/ });
    const removeCount = await removeButtons.count();
    for (let index = 0; index < removeCount; index += 1) {
      await workspaceChain
        .getByRole('button', { name: /^Убрать модель/ })
        .first()
        .click();
    }
    await workspaceChain
      .getByLabel('Модель в цепочку', { exact: true })
      .selectOption({ label: `${providerName} / fake-gpt` });
    await workspaceChain.getByRole('button', { name: 'Добавить в цепочку' }).click();
    await expect(workspaceChain.getByTestId('chain-item')).toHaveCount(1);
    // Порядок значим: первая модель не поднимается выше себя.
    await expect(
      workspaceChain
        .getByTestId('chain-item')
        .first()
        .getByRole('button', { name: /^Поднять модель/ }),
    ).toBeDisabled();
    await workspaceChain.getByRole('button', { name: 'Сохранить цепочку' }).click();
    await expect(workspaceChain.getByTestId('chain-item')).toHaveCount(1);
    await expect(workspaceChain.getByTestId('effective-chain')).toContainText('fake-gpt');

    // Вторая модель меняет позицию: порядок цепочки задаёт fallback.
    await workspaceChain
      .getByLabel('Модель в цепочку', { exact: true })
      .selectOption({ label: `${providerName} / fake-alt` });
    await workspaceChain.getByRole('button', { name: 'Добавить в цепочку' }).click();
    await expect(workspaceChain.getByTestId('chain-item')).toHaveCount(2);
    await workspaceChain
      .getByTestId('chain-item')
      .first()
      .getByRole('button', { name: /^Опустить модель/ })
      .click();
    await expect(workspaceChain.getByTestId('chain-item').nth(0)).toContainText('fake-alt');
    await expect(workspaceChain.getByTestId('chain-item').nth(1)).toContainText('fake-gpt');
    await workspaceChain.getByRole('button', { name: 'Сохранить цепочку' }).click();
    await expect(workspaceChain.getByTestId('effective-chain')).toContainText('fake-alt → ');

    // Переопределение на проекте: своя цепочка и эффективная цепочка проекта.
    await page.getByLabel('Проект', { exact: true }).selectOption(projectId);
    const projectChain = page.getByTestId('chain-project-editor');
    await expect(projectChain).toBeVisible();
    await projectChain
      .getByLabel('Модель в цепочку', { exact: true })
      .selectOption({ label: `${providerName} / fake-gpt` });
    await projectChain.getByRole('button', { name: 'Добавить в цепочку' }).click();
    await projectChain.getByRole('button', { name: 'Сохранить цепочку' }).click();
    await expect(projectChain.getByTestId('chain-item')).toHaveCount(1);
    await expect(projectChain.getByTestId('effective-chain')).toContainText('fake-gpt');

    // Провайдер, чья модель в назначении, удалить нельзя: сервер отвечает 409.
    await providerRow.getByRole('button', { name: 'Удалить', exact: true }).click();
    await providerRow.getByRole('button', { name: 'Точно удалить', exact: true }).click();
    await expect(page.getByTestId('providers-action-error')).toContainText(
      'Провайдер используется в назначении моделей',
    );
    await expect(providerRow).toBeVisible();

    // Провайдер без назначений удаляется.
    const spareName = `Провайдер e2e удаление ${suffix}`;
    await page.getByRole('button', { name: 'Добавить провайдера' }).click();
    await page.getByLabel('Название', { exact: true }).fill(spareName);
    await page.getByLabel('Тип', { exact: true }).selectOption('openai_compatible');
    await page.getByLabel('Base URL', { exact: true }).fill(FAKE_PROVIDER_BASE_URL);
    await page.getByLabel('API-ключ', { exact: true }).fill(FAKE_PROVIDER_API_KEY);
    await page.getByRole('button', { name: 'Создать провайдера' }).click();

    const spareRow = page.getByTestId('provider-row').filter({ hasText: spareName });
    await expect(spareRow).toBeVisible();
    await spareRow.getByRole('button', { name: 'Удалить', exact: true }).click();
    await spareRow.getByRole('button', { name: 'Точно удалить', exact: true }).click();
    await expect(page.getByTestId('provider-row').filter({ hasText: spareName })).toHaveCount(0);
  } finally {
    await admin.context.close();
  }
});

test('member не управляет провайдерами, а изменяющий запрос отклонён', async ({ browser }) => {
  const suffix = uniqueSuffix();
  const workspaceId = await ownerWorkspaceId();
  const member = await seedUserWithRole(browser, 'member', `provider-member-${suffix}`);
  const page = member.page;

  try {
    await page.goto(`/workspaces/${workspaceId}/providers`);
    await expect(page.getByRole('heading', { name: 'Провайдеры моделей' })).toBeVisible();

    // Пункт меню скрыт: право управления провайдерами есть только у owner и admin.
    await expect(page.getByRole('link', { name: 'Провайдеры' })).toHaveCount(0);

    // Экран сообщает о недостатке прав и не показывает управляющих элементов.
    await expect(page.getByTestId('providers-permission-warning')).toContainText(
      'Недостаточно прав',
    );
    await expect(page.getByRole('button', { name: 'Добавить провайдера' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Создать провайдера' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Проверить подключение' })).toHaveCount(0);
    await expect(page.getByTestId('model-form')).toHaveCount(0);

    // Изменяющий запрос отклоняется сервером.
    const response = await page.request.post(`/api/workspaces/${workspaceId}/providers`, {
      headers: { 'X-CSRF-Token': await csrfToken(member.context) },
      data: {
        name: `Провайдер участника ${suffix}`,
        type: 'openai_compatible',
        base_url: FAKE_PROVIDER_BASE_URL,
        api_key: FAKE_PROVIDER_API_KEY,
      },
    });
    expect(response.status()).toBe(403);
  } finally {
    await member.context.close();
  }
});
