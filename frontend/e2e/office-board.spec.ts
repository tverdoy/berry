import { expect, test } from '@playwright/test';
import type { APIRequestContext, Page } from '@playwright/test';

import {
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedModelChain,
  signInOwner,
} from './helpers';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
}

/** Создаёт задачу проекта через API: задача получает статус `new`. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: '' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/**
 * Запускает шаг задачи человеком: задача переходит в `in_progress`,
 * у неё появляется текущая роль и активный шаг.
 */
async function startHumanStep(
  api: APIRequestContext,
  csrf: string,
  taskId: string,
  roleKey: string,
): Promise<void> {
  const response = await api.post(`/api/tasks/${taskId}/steps`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { role_key: roleKey, input_payload: null },
  });
  if (!response.ok()) {
    throw new Error(`Шаг не запущен (${response.status()}): ${await response.text()}`);
  }
}

/** Отменяет задачу: статус становится `cancelled`. */
async function cancelTask(api: APIRequestContext, csrf: string, taskId: string): Promise<void> {
  const response = await api.post(`/api/tasks/${taskId}/cancel`, {
    headers: { 'X-CSRF-Token': csrf },
  });
  if (!response.ok()) {
    throw new Error(`Задача не отменена (${response.status()}): ${await response.text()}`);
  }
}

/** Панель поверхности проекта: доска открывается справа от ассистента (D14). */
function surface(page: Page) {
  return page.getByTestId('office-surface');
}

test('доска проекта: задачи по статусам, карточка и переход к задаче', async ({ page }) => {
  const api = await createApiContext();
  const csrf = await ensureOwnerSession(api);
  const workspaceId = await getOwnerWorkspaceId(api);
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект доски'));

    // Три задачи с разными статусами: новая, в работе и отменённая.
    const newTaskId = await createTask(api, csrf, projectId, 'Задача без шага');
    const activeTaskId = await createTask(api, csrf, projectId, 'Задача в работе');
    const cancelledTaskId = await createTask(api, csrf, projectId, 'Отменённая задача');
    // Шаг запускается только при назначенной модели. Медленная модель держит ход шага
    // активным, пока доска проверяет карточку: быстрая модель завершила бы шаг за секунды.
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер доски'),
      modelIds: ['fake-slow'],
    });
    await startHumanStep(api, csrf, activeTaskId, 'developer');
    await cancelTask(api, csrf, cancelledTaskId);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Доска открылась в правой панели оболочки.
    await expect(page.getByTestId('board-surface')).toBeVisible();

    // Колонка новых задач: карточка без роли и без активного шага.
    const newColumn = surface(page).getByTestId('board-column-new');
    await expect(newColumn).toBeVisible();
    await expect(newColumn.getByTestId('task-card')).toHaveCount(1);
    await expect(newColumn.getByTestId(`task-card-${newTaskId}`)).toContainText('Задача без шага');
    await expect(newColumn.getByTestId(`task-card-${newTaskId}`)).toContainText(
      'Роль не назначена',
    );
    await expect(newColumn.getByTestId(`task-card-${newTaskId}`)).toContainText(
      'Активного шага нет',
    );

    // Колонка задач в работе: у карточки есть текущая роль и состояние активного шага.
    const activeColumn = surface(page).getByTestId('board-column-in_progress');
    await expect(activeColumn).toBeVisible();
    const activeCard = activeColumn.getByTestId(`task-card-${activeTaskId}`);
    await expect(activeCard).toContainText('Задача в работе');
    await expect(activeCard).toContainText('Роль: Разработчик');
    // Состояние активного шага: воркер мог уже взять шаг в работу (задача 8.4).
    await expect(activeCard).toContainText(/в очереди|выполняется/);

    // Колонка отменённых задач.
    const cancelledColumn = surface(page).getByTestId('board-column-cancelled');
    await expect(cancelledColumn).toBeVisible();
    await expect(cancelledColumn.getByTestId('task-card')).toHaveCount(1);
    await expect(cancelledColumn.getByTestId(`task-card-${cancelledTaskId}`)).toContainText(
      'Отменённая задача',
    );

    // Названия колонок читаются по-человечески.
    await expect(newColumn).toContainText('новая');
    await expect(activeColumn).toContainText('в работе');
    await expect(cancelledColumn).toContainText('отменена');

    // Переход к задаче открывает поверхность задачи.
    await activeCard.click();
    await expect(page).toHaveURL(
      new RegExp(`/workspaces/${workspaceId}/projects/${projectId}/tasks/${activeTaskId}$`),
    );
    await expect(page.getByTestId('task-surface')).toBeVisible();
  } finally {
    await api.dispose();
  }
});

test('доска проекта: карточка отмечает ожидание человека', async ({ page }) => {
  const api = await createApiContext();
  const csrf = await ensureOwnerSession(api);
  const workspaceId = await getOwnerWorkspaceId(api);
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект ожидания'));

    // Ожидание человека задаёт статус задачи или состояние активного шага.
    // Сценарий ждёт человека роли, а рантайм офиса появится позже, поэтому
    // ответ списка задач подменяется: проверяется разметка карточки.
    const taskId = '11111111-1111-4111-8111-111111111111';
    const stepId = '22222222-2222-4222-8222-222222222222';
    await page.route('**/api/projects/*/tasks', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.continue();
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify([
          {
            id: taskId,
            title: 'Задача ждёт человека',
            status: 'blocked_on_human',
            current_role: 'analyst',
            active_step: { id: stepId, seq: 1, role_key: 'analyst', status: 'waiting_human' },
            updated_at: '2026-01-01T10:00:00Z',
          },
        ]),
      });
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Задача попала в колонку «ждёт человека», карточка отмечает ожидание.
    const column = surface(page).getByTestId('board-column-blocked_on_human');
    await expect(column).toBeVisible();
    await expect(column).toContainText('ждёт человека');

    const card = column.getByTestId(`task-card-${taskId}`);
    await expect(card).toContainText('Задача ждёт человека');
    await expect(card).toContainText('Роль: Аналитик');
    await expect(card).toContainText('ждёт человека');
    await expect(card.getByTestId('task-card-waiting')).toBeVisible();
  } finally {
    await api.dispose();
  }
});

test('доска проекта: пустое состояние и ошибка загрузки', async ({ page }) => {
  const api = await createApiContext();
  const csrf = await ensureOwnerSession(api);
  const workspaceId = await getOwnerWorkspaceId(api);
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект пустой доски'),
    );

    await signInOwner(page);

    // Проект без задач: понятное пустое состояние вместо пустых колонок.
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);
    await expect(surface(page).getByTestId('board-empty')).toBeVisible();
    await expect(surface(page).getByTestId('board-empty')).toContainText('Задач пока нет');
    await expect(surface(page).getByTestId('board-columns')).toHaveCount(0);

    // Чужой проект: сервер отвечает 404, доска показывает сообщение об ошибке.
    const unknownProjectId = '00000000-0000-4000-8000-000000000000';
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${unknownProjectId}/board`);
    await expect(surface(page).getByTestId('board-error')).toBeVisible();
    await expect(surface(page).getByTestId('board-empty')).toHaveCount(0);
  } finally {
    await api.dispose();
  }
});
