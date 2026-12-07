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
  waitForPendingAcceptance,
  waitForPendingQuestion,
  waitForTaskStatus,
} from './helpers';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
}

/** Панель ассистента в оболочке проекта: переписка живёт слева (D14). */
function assistantPanel(page: Page): Locator {
  return page.locator('[data-testid="office-assistant"]');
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

/** Задача проекта через API: шаг роли запускается человеком. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: 'Задача для проверки карточек вопроса и приёмки в чате' },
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

test('ассистент: ответ на вопрос роли и решение по приёмке в чате', async ({ page }) => {
  test.setTimeout(240_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект карточек чата'),
    );
    const models = await seedOfficeModels(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер карточек'),
      workspaceModel: 'fake-gpt',
      officeModels: ['fake-office-ask-then-accept'],
    });
    await assignRoleModels(api, csrf, projectId, 'tester', [
      models.idsByName['fake-office-ask-then-accept'],
    ]);

    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача карточек чата'));
    await startStep(api, csrf, taskId, 'tester');

    // Роль задала вопрос человеку: карточка вопроса появляется в чате.
    const question = await waitForPendingQuestion(api, projectId);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    const questionCard = assistantPanel(page).getByTestId('question-card');
    await expect(questionCard).toBeVisible();
    await expect(questionCard.getByTestId('question-text')).toHaveText(question.question);

    // Ответ уходит в API, карточка показывает ответ.
    await questionCard.getByTestId('question-answer-input').fill('Срок сдачи — пятница.');
    await questionCard.getByTestId('question-answer-submit').click();
    await expect(questionCard).toHaveAttribute('data-status', 'answered');
    await expect(questionCard.getByTestId('question-answer')).toContainText(
      'Срок сдачи — пятница.',
    );

    // Роль продолжает ход и запрашивает приёмку: карточка приёмки в чате.
    const acceptance = await waitForPendingAcceptance(api, projectId);
    await page.reload();

    const acceptanceCard = assistantPanel(page).getByTestId('acceptance-card');
    await expect(acceptanceCard).toBeVisible();
    await expect(acceptanceCard.getByTestId('acceptance-summary')).toHaveText(
      acceptance.summary ?? '',
    );

    // Решение по приёмке уходит в API, карточка показывает решение.
    await acceptanceCard.getByTestId('acceptance-approve').click();
    await expect(acceptanceCard).toHaveAttribute('data-status', 'approved');
    await expect(acceptanceCard.getByTestId('acceptance-decided')).toContainText('Принято');

    // Подтверждённая приёмка закрывает задачу.
    await waitForTaskStatus(api, taskId, ['done']);
  } finally {
    await api.dispose();
  }
});
