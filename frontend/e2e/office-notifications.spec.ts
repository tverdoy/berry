import { expect, test } from '@playwright/test';
import type { APIRequestContext, Page } from '@playwright/test';

import {
  createApiContext,
  createProject,
  delay,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  signInOwner,
} from './helpers';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
}

/** Вид уведомления в ответе API: те же значения, что в notifications-спецификации. */
type NotificationKind = 'question_asked' | 'acceptance_requested' | 'task_blocked' | 'task_done';

interface MockNotification {
  id: string;
  kind: NotificationKind;
  task_id: string | null;
  created_at: string;
  read_at: string | null;
}

interface NotificationsMock {
  /** Сколько раз счётчик непрочитанных запрашивался: счётчик опрашивается по таймеру. */
  polls: number;
  /** Уведомления в состоянии фикстуры: отметка прочитанным меняет их на сервере. */
  items: MockNotification[];
}

/** Задача проекта: карточка нужна для перехода из уведомления. */
interface TaskFixture {
  id: string;
  workspace_id: string;
  project_id: string;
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

/** Задача проекта создаётся через API: карточка задачи нужна для перехода из уведомления. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<TaskFixture> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: '' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as TaskFixture;
  return body;
}

/**
 * Подменяет ответы API уведомлений.
 *
 * Служба уведомлений офиса наполняется доменными событиями задач и вопросов, а
 * HTTP-маршрута создания уведомления нет: сценарий проверяет интерфейс шапки —
 * счётчик, список, отметку прочитанным и переход к задаче. Карточка задачи
 * берётся из настоящего API, поэтому адрес перехода собирается как в бою.
 */
async function mockNotifications(
  page: Page,
  items: MockNotification[],
): Promise<NotificationsMock> {
  const state: NotificationsMock = { polls: 0, items };

  await page.route(/\/api\/notifications(\?|$)/, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ notifications: state.items }),
    });
  });

  await page.route(/\/api\/notifications\/unread-count/, async (route) => {
    state.polls += 1;
    const unread = state.items.filter((item) => item.read_at === null).length;
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ unread_count: unread }),
    });
  });

  await page.route(/\/api\/notifications\/read-all/, async (route) => {
    const moment = new Date().toISOString();
    const marked = state.items.filter((item) => item.read_at === null).length;
    for (const item of state.items) {
      if (item.read_at === null) item.read_at = moment;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ marked }),
    });
  });

  await page.route(/\/api\/notifications\/[^/]+\/read/, async (route) => {
    const id = new URL(route.request().url()).pathname.split('/').slice(-2, -1)[0] ?? '';
    const item = state.items.find((entry) => entry.id === id);
    if (!item) {
      await route.fulfill({
        status: 404,
        contentType: 'application/json',
        body: JSON.stringify({ error: { code: 'not_found', message: 'Уведомление не найдено' } }),
      });
      return;
    }
    if (item.read_at === null) item.read_at = new Date().toISOString();
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(item),
    });
  });

  return state;
}

/** Маркер на окне: переживает переходы внутри приложения и исчезает при перезагрузке. */
async function markWindow(page: Page): Promise<void> {
  await page.evaluate(() => {
    (globalThis as unknown as { __berryE2eMarker?: string }).__berryE2eMarker = 'kept';
  });
}

/** Живой ли маркер: страница не перезагружалась. */
async function markerKept(page: Page): Promise<boolean> {
  return page.evaluate(() => {
    return (globalThis as unknown as { __berryE2eMarker?: string }).__berryE2eMarker === 'kept';
  });
}

/**
 * Ждёт, пока число опросов перестанет меняться: первый запрос счётчика уже прошёл.
 * Возвращает стабильное число опросов.
 */
async function waitStablePollCount(mock: NotificationsMock): Promise<number> {
  let previous = mock.polls;
  let stable = 0;
  while (stable < 3) {
    await delay(150);
    const current = mock.polls;
    if (current === previous) {
      stable += 1;
    } else {
      stable = 0;
      previous = current;
    }
  }
  return mock.polls;
}

test('шапка: счётчик непрочитанных, список уведомлений и переход к задаче', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект уведомлений'));
    const task = await createTask(api, csrf, projectId, 'Задача из уведомления');

    const mock = await mockNotifications(page, [
      {
        id: '11111111-1111-4111-8111-111111111111',
        kind: 'question_asked',
        task_id: task.id,
        created_at: '2026-01-02T10:00:00Z',
        read_at: null,
      },
      {
        id: '22222222-2222-4222-8222-222222222222',
        kind: 'task_done',
        task_id: task.id,
        created_at: '2026-01-01T10:00:00Z',
        read_at: '2026-01-01T12:00:00Z',
      },
    ]);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Счётчик непрочитанных виден в шапке сразу после загрузки страницы.
    await expect(page.getByTestId('notifications-trigger')).toBeVisible();
    await expect(page.getByTestId('notifications-unread-count')).toHaveText('1');

    // Список открывается из шапки: вид уведомления, время и признак прочитанного.
    await page.getByTestId('notifications-trigger').click();
    await expect(page.getByTestId('notifications-list')).toBeVisible();
    await expect(page.getByTestId('notification-item')).toHaveCount(2);
    const items = page.getByTestId('notification-item');
    await expect(items.nth(0)).toContainText('вопрос роли');
    await expect(items.nth(0)).toContainText('Новое');
    await expect(items.nth(1)).toContainText('задача готова');
    await expect(items.nth(1)).toContainText('Прочитано');

    // Выбор уведомления открывает поверхность задачи и отмечает его прочитанным.
    // Переход выполняется роутером: страница не перезагружается.
    await markWindow(page);
    await items.nth(0).click();
    await expect(page).toHaveURL(
      new RegExp(`/workspaces/${workspaceId}/projects/${projectId}/tasks/${task.id}$`),
    );
    expect(mock.items[0]?.read_at).not.toBeNull();
    expect(await markerKept(page)).toBe(true);
  } finally {
    await api.dispose();
  }
});

test('отметка всех уведомлений прочитанными обнуляет счётчик', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект отметки'));
    const task = await createTask(api, csrf, projectId, 'Задача для отметки');

    await mockNotifications(page, [
      {
        id: '33333333-3333-4333-8333-333333333333',
        kind: 'task_blocked',
        task_id: task.id,
        created_at: '2026-01-03T10:00:00Z',
        read_at: null,
      },
      {
        id: '44444444-4444-4444-8444-444444444444',
        kind: 'acceptance_requested',
        task_id: task.id,
        created_at: '2026-01-02T10:00:00Z',
        read_at: null,
      },
    ]);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    await expect(page.getByTestId('notifications-unread-count')).toHaveText('2');
    await page.getByTestId('notifications-trigger').click();
    await page.getByTestId('notifications-read-all').click();

    // Счётчик исчезает, а уведомления в списке становятся прочитанными.
    await expect(page.getByTestId('notifications-unread-count')).toHaveCount(0);
    const items = page.getByTestId('notification-item');
    await expect(items).toHaveCount(2);
    await expect(items.nth(0)).toContainText('Прочитано');
    await expect(items.nth(1)).toContainText('Прочитано');
  } finally {
    await api.dispose();
  }
});

test('недоступная задача в уведомлении: понятное сообщение вместо падения', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект ошибки'));

    await mockNotifications(page, [
      {
        id: '55555555-5555-4555-8555-555555555555',
        kind: 'task_blocked',
        task_id: '99999999-9999-4999-8999-999999999999',
        created_at: '2026-01-04T10:00:00Z',
        read_at: null,
      },
    ]);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    await page.getByTestId('notifications-trigger').click();
    await page.getByTestId('notification-item').first().click();

    // Сообщение об ошибке показано, страница остаётся на месте.
    await expect(page.getByTestId('notifications-error')).toBeVisible();
    await expect(page.getByTestId('notifications-error')).toContainText('Задача недоступна');
    await expect(page).toHaveURL(new RegExp(`/projects/${projectId}/board$`));
  } finally {
    await api.dispose();
  }
});

/**
 * Счётчик непрочитанных обновляется опросом API раз в 30 секунд (D10).
 *
 * Ожидание 30 реальных секунд делает сценарий медленным, а простое ожидание
 * второго запроса ничего не доказывает: в dev-режиме StrictMode вызывает
 * эффект дважды, поэтому первый же запрос удовлетворяет условию. Поэтому время
 * в странице подменяется фейковыми часами Playwright: часы замораживаются, а
 * таймер двигается только через fastForward — так проверяется сам интервал.
 */
test('счётчик непрочитанных обновляется опросом API раз в 30 секунд', async ({ page }) => {
  test.setTimeout(90_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект опроса'));
    const task = await createTask(api, csrf, projectId, 'Задача для опроса');

    const mock = await mockNotifications(page, [
      {
        id: '66666666-6666-4666-8666-666666666666',
        kind: 'task_done',
        task_id: task.id,
        created_at: '2026-01-05T10:00:00Z',
        read_at: null,
      },
    ]);

    await signInOwner(page);

    // Фейковые часы: в странице время стоит, таймер опроса двигается вручную.
    await page.clock.install({ time: new Date() });
    await page.clock.pauseAt(new Date());

    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Первый запрос счётчика — сразу после монтирования шапки.
    await expect(page.getByTestId('notifications-unread-count')).toHaveText('1');
    const before = await waitStablePollCount(mock);

    // До 30 секунд следующего опроса нет: запрос мог бы прийти уже после
    // fastForward, поэтому ждём реальное время и только потом сверяем счётчик.
    await page.clock.fastForward(20_000);
    await delay(500);
    expect(mock.polls).toBe(before);

    // На 30-й секунде таймер срабатывает ровно один раз.
    await page.clock.fastForward(20_000);
    await expect.poll(() => mock.polls).toBe(before + 1);
  } finally {
    await api.dispose();
  }
});
