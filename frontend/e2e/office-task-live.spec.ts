import { expect, test } from '@playwright/test';
import type { APIRequestContext, Locator, Page } from '@playwright/test';

import {
  assignRoleModels,
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedOfficeModels,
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

/** Поверхность задачи в правой панели оболочки проекта. */
function surface(page: Page): Locator {
  return page.getByTestId('task-surface');
}

/** Новая задача проекта: карточка берётся из `GET /tasks/{id}`. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: 'Описание задачи для сценария живого обновления.' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/** Шаг задачи, запущенный человеком: источник шага — `human`. */
async function startStep(
  api: APIRequestContext,
  csrf: string,
  taskId: string,
  roleKey: string,
): Promise<void> {
  const response = await api.post(`/api/tasks/${taskId}/steps`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { role_key: roleKey },
  });
  if (!response.ok()) {
    throw new Error(`Шаг не запущен (${response.status()}): ${await response.text()}`);
  }
}

test('поверхность задачи: ответ на вопрос, приёмка и обновление шага без перезагрузки', async ({
  page,
}) => {
  test.setTimeout(240_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект живого обновления'),
    );
    const models = await seedOfficeModels(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер живого обновления'),
      workspaceModel: 'fake-gpt',
      officeModels: ['fake-office-ask-then-accept'],
    });
    await assignRoleModels(api, csrf, projectId, 'tester', [
      models.idsByName['fake-office-ask-then-accept'],
    ]);

    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача живого обновления'));
    await startStep(api, csrf, taskId, 'tester');

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);

    // Вопрос роли приходит по потоку сессии шага: карточка появляется без перезагрузки.
    const questionCard = surface(page).getByTestId('question-card');
    await expect(questionCard).toBeVisible({ timeout: 90_000 });
    await expect(questionCard).toContainText('Какой срок сдачи задачи?');
    await expect(surface(page).getByTestId('task-status')).toHaveAttribute(
      'data-status',
      'blocked_on_human',
    );
    await expect(surface(page).getByTestId('task-step').first()).toContainText('ждёт человека');

    // Ответ уходит в API: карточка показывает ответ.
    await questionCard.getByLabel('Ответ').fill('Срок сдачи — пятница.');
    await questionCard.getByTestId('answer-submit').click();
    await expect(questionCard.getByTestId('question-answer')).toContainText(
      'Срок сдачи — пятница.',
    );

    // Роль запрашивает приёмку: карточка приёмки появляется по потоку шага.
    const acceptanceCard = surface(page).getByTestId('acceptance-card');
    await expect(acceptanceCard).toBeVisible({ timeout: 90_000 });
    await expect(surface(page).getByTestId('task-status')).toHaveAttribute(
      'data-status',
      'awaiting_acceptance',
    );

    // Решение по приёмке: статус задачи и шага обновляется без перезагрузки страницы.
    await acceptanceCard.getByTestId('acceptance-approve').click();
    await expect(acceptanceCard).toHaveAttribute('data-status', 'approved');
    await expect(surface(page).getByTestId('task-status')).toHaveAttribute('data-status', 'done');
    await expect(surface(page).getByTestId('task-step').first()).toContainText('успешно');
    await expect(surface(page).getByTestId('task-final-notice')).toBeVisible();
  } finally {
    await api.dispose();
  }
});
