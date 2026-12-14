import { expect, test } from '@playwright/test';
import type { APIRequestContext, Locator, Page } from '@playwright/test';

import {
  assignRoleModels,
  createApiContext,
  createProject,
  ensureOwnerSession,
  findProjectTaskByTitle,
  getOwnerWorkspaceId,
  seedOfficeModels,
  signInOwner,
  waitForMainSessionIdle,
  waitForPendingQuestion,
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

/** Правая панель оболочки: поверхность по маршруту. */
function surface(page: Page): Locator {
  return page.getByTestId('office-surface');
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

/**
 * Сквозной сценарий Phase 4: ассистент создаёт задачу и передаёт её ролям, шаг задаёт
 * вопрос человеку, человек отвечает, тестировщик запрашивает приёмку, приёмка
 * подтверждается, а доска показывает задачу в статусе `done`.
 *
 * Сценарий шага задаёт модель роли: сообщение шага собирает офис, поэтому меток в нём нет.
 */
test('сценарий Phase 4: задача ассистента, вопрос и ответ, приёмка, доска со статусом done', async ({
  page,
}) => {
  test.setTimeout(300_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект сценария офиса'),
    );
    const models = await seedOfficeModels(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер сценария'),
      workspaceModel: 'fake-gpt',
      officeModels: ['fake-office-handoff-success', 'fake-office-ask-then-handoff-success'],
    });
    await assignRoleModels(api, csrf, projectId, 'engineer', [
      models.idsByName['fake-office-handoff-success'],
    ]);
    await assignRoleModels(api, csrf, projectId, 'reviewer', [
      models.idsByName['fake-office-ask-then-handoff-success'],
    ]);

    const boardUrl = `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`;

    await signInOwner(page);
    await page.goto(boardUrl);

    // Split-screen оболочка: ассистент слева, доска справа.
    await expect(assistantPanel(page)).toBeVisible();
    await expect(surface(page).getByTestId('board-surface')).toBeVisible();

    // Ассистент создаёт задачу.
    const title = uniqueName('Задача сценария офиса');
    const input = assistantPanel(page).getByTestId('composer-input');
    await input.fill(
      `Создай задачу [office:task_create {"title": "${title}", "description": "Описание из сценария."}]`,
    );
    await assistantPanel(page).getByTestId('composer-send').click();
    const taskId = await findProjectTaskByTitle(api, projectId, title);
    await waitForMainSessionIdle(api, workspaceId, projectId);

    // Ассистент запускает задачу по плейбуку quick_fix: engineer -> reviewer -> human_approval.
    await input.fill(
      `Запусти задачу по плейбуку [office:handoff {"task_id": "${taskId}", "playbook_slug": "quick_fix"}]`,
    );
    await assistantPanel(page).getByTestId('composer-send').click();
    await waitForMainSessionIdle(api, workspaceId, projectId);

    // Руководитель команды передаёт задачу тестировщику, тестировщик задаёт вопрос человеку.
    const question = await waitForPendingQuestion(api, projectId);
    expect(question.task_id).toBe(taskId);

    // Доска: задача ждёт человека, карточка отмечает ожидание.
    await page.reload();
    const waitingCard = surface(page)
      .getByTestId('board-column-blocked_on_human')
      .getByTestId(`task-card-${taskId}`);
    await expect(waitingCard).toContainText(title);
    await expect(waitingCard.getByTestId('task-card-waiting')).toBeVisible();

    // Переход по карточке открывает поверхность задачи.
    await waitingCard.click();
    await expect(page).toHaveURL(new RegExp(`/tasks/${taskId}$`));

    // Ответ на вопрос роли.
    const questionCard = surface(page).getByTestId('question-card');
    await expect(questionCard).toBeVisible();
    await questionCard.getByLabel('Ответ').fill('Срок сдачи — пятница.');
    await questionCard.getByTestId('answer-submit').click();
    await expect(questionCard.getByTestId('question-answer')).toContainText(
      'Срок сдачи — пятница.',
    );

    // Приёмка задачи: тестировщик запрашивает, владелец подтверждает.
    const acceptanceCard = surface(page).getByTestId('acceptance-card');
    await expect(acceptanceCard).toBeVisible({ timeout: 90_000 });
    await acceptanceCard.getByTestId('acceptance-approve').click();
    await expect(surface(page).getByTestId('task-status')).toHaveAttribute('data-status', 'done');

    // Доска: задача в колонке «готова».
    await page.goto(boardUrl);
    const doneColumn = surface(page).getByTestId('board-column-done');
    await expect(doneColumn).toContainText('готова');
    await expect(doneColumn.getByTestId(`task-card-${taskId}`)).toContainText(title);
  } finally {
    await api.dispose();
  }
});
