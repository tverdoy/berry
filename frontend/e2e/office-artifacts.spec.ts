import { expect, test } from '@playwright/test';
import type { APIRequestContext, Page } from '@playwright/test';

import {
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedModelChain,
  signInOwner,
  toolScenario,
  waitForIdleTurn,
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

/** Новая задача проекта. */
async function createTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title, description: 'Задача для артефактов.' },
  });
  if (!response.ok()) {
    throw new Error(`Задача не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/** Шаг задачи с сессией хода: артефакты создаются тулзом из шага. */
async function startStep(
  api: APIRequestContext,
  csrf: string,
  taskId: string,
  roleKey: string,
): Promise<string> {
  const response = await api.post(`/api/tasks/${taskId}/steps`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { role_key: roleKey },
  });
  if (!response.ok()) {
    throw new Error(`Шаг не запущен (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { session_id?: string | null };
  if (!body.session_id) {
    throw new Error('У шага нет сессии хода');
  }
  return body.session_id;
}

/** Сообщение со сценарием вызовов тулзов в сессию хода. */
async function sendScenario(
  api: APIRequestContext,
  csrf: string,
  workspaceId: string,
  projectId: string,
  sessionId: string,
  calls: Array<{ name: string; arguments: Record<string, unknown> }>,
): Promise<void> {
  // Ход шага должен закончиться: активный ход отклоняет сообщение с кодом turn_active.
  await waitForIdleTurn(api, workspaceId, projectId, sessionId);
  const response = await api.post(
    `/api/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}/messages`,
    { headers: { 'X-CSRF-Token': csrf }, data: { content: toolScenario(calls) } },
  );
  if (!response.ok()) {
    throw new Error(`Сообщение не отправлено (${response.status()}): ${await response.text()}`);
  }
}

/** Артефакты задачи: список создаётся тулзом `artifact_create`. */
async function waitForArtifact(
  api: APIRequestContext,
  taskId: string,
  title: string,
): Promise<string> {
  const deadline = Date.now() + 120_000;
  while (Date.now() < deadline) {
    const response = await api.get(`/api/tasks/${taskId}/artifacts`);
    if (response.ok()) {
      const body = (await response.json()) as { artifacts: Array<{ id: string; title: string }> };
      const found = body.artifacts.find((artifact) => artifact.title === title);
      if (found) {
        return found.id;
      }
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error(`Артефакт «${title}» не появился`);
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

test('артефакт: deep-link из ответа ассистента открывает артефакт', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект ссылки'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача ссылки'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });
    const sessionId = await startStep(api, csrf, taskId, 'analyst');

    const title = uniqueName('Спецификация по ссылке');
    await sendScenario(api, csrf, workspaceId, projectId, sessionId, [
      { name: 'artifact_create', arguments: { kind: 'spec', title, content: 'Пункт 1' } },
    ]);
    const artifactId = await waitForArtifact(api, taskId, title);

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Ассистент открывает артефакт: в переписке появляется ссылка на поверхность.
    const assistant = page.getByTestId('office-assistant');
    await assistant.getByTestId('composer-input').fill(
      toolScenario([
        {
          name: 'open_surface',
          arguments: {
            surface: 'artifact',
            params: { task_id: taskId, artifact_id: artifactId },
          },
        },
      ]),
    );
    await assistant.getByTestId('composer-send').click();

    const link = assistant.getByTestId('surface-link');
    await expect(link).toBeVisible();
    await expect(link).toHaveAttribute('data-surface', 'artifact');

    // Переход выполняется роутером: страница не перезагружается.
    await markWindow(page);
    await link.getByTestId('surface-link-anchor').click();
    await expect(page.getByTestId('artifact-surface')).toBeVisible();
    await expect(page).toHaveURL(
      new RegExp(
        `/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}/artifacts/${artifactId}$`,
      ),
    );
    expect(await markerKept(page)).toBe(true);
  } finally {
    await api.dispose();
  }
});

test('артефакт: спецификация открывается по deep-link и показывается текстом', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект артефакта'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача артефакта'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });
    const sessionId = await startStep(api, csrf, taskId, 'analyst');

    const title = uniqueName('Спецификация');
    await sendScenario(api, csrf, workspaceId, projectId, sessionId, [
      {
        name: 'artifact_create',
        arguments: {
          kind: 'spec',
          title,
          content: 'Пункт 1. Требование\nПункт 2. <b>не разметка</b>',
        },
      },
    ]);
    const artifactId = await waitForArtifact(api, taskId, title);

    await signInOwner(page);
    await page.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}/artifacts/${artifactId}`,
    );

    const surface = page.getByTestId('artifact-surface');
    await expect(surface).toBeVisible();
    await expect(surface).toContainText(title);
    const content = surface.getByTestId('artifact-content');
    await expect(content).toContainText('Пункт 1. Требование');
    // Содержимое показывается как текст: разметка не выполняется.
    await expect(content.locator('b')).toHaveCount(0);
    await expect(content).toContainText('<b>не разметка</b>');
  } finally {
    await api.dispose();
  }
});

test('артефакт: diff разбирается построчно', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект diff'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача diff'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });
    const sessionId = await startStep(api, csrf, taskId, 'analyst');

    const title = uniqueName('Diff');
    await sendScenario(api, csrf, workspaceId, projectId, sessionId, [
      {
        name: 'artifact_create',
        arguments: {
          kind: 'diff',
          title,
          // Заголовки файла — служебные строки, а правки помечены знаком.
          content: [
            '--- a/file.txt',
            '+++ b/file.txt',
            '@@ -1,2 +1,2 @@',
            ' было',
            '- удалено',
            '+ стало',
          ].join('\n'),
        },
      },
    ]);
    const artifactId = await waitForArtifact(api, taskId, title);

    await signInOwner(page);
    await page.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}/artifacts/${artifactId}`,
    );

    const surface = page.getByTestId('artifact-surface');
    await expect(surface.getByTestId('artifact-diff')).toBeVisible();
    await expect(surface.getByTestId('artifact-diff-line-added')).toHaveCount(1);
    await expect(surface.getByTestId('artifact-diff-line-removed')).toHaveCount(1);
    await expect(surface.getByTestId('artifact-diff-line-context').first()).toContainText('было');
  } finally {
    await api.dispose();
  }
});

test('артефакт: pull request показывает номер, адрес и ветки', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект PR'));
    const taskId = await createTask(api, csrf, projectId, uniqueName('Задача PR'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });
    const sessionId = await startStep(api, csrf, taskId, 'analyst');

    const title = uniqueName('Pull request');
    await sendScenario(api, csrf, workspaceId, projectId, sessionId, [
      {
        name: 'artifact_create',
        arguments: {
          kind: 'pull_request',
          title,
          content: 'Описание изменения',
          metadata: {
            provider: 'github',
            repository: 'berry/berry',
            number: 42,
            url: 'https://example.test/pull/42',
            head_branch: 'feature/e2e',
            base_branch: 'trunk',
          },
        },
      },
    ]);
    const artifactId = await waitForArtifact(api, taskId, title);

    await signInOwner(page);
    await page.goto(
      `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}/artifacts/${artifactId}`,
    );

    const surface = page.getByTestId('artifact-surface');
    await expect(surface.getByTestId('artifact-pull-request')).toBeVisible();
    await expect(surface.getByTestId('artifact-pr-provider')).toHaveText('github');
    await expect(surface.getByTestId('artifact-pr-repository')).toHaveText('berry/berry');
    await expect(surface.getByTestId('artifact-pr-number')).toHaveText('42');
    await expect(surface.getByTestId('artifact-pr-url')).toContainText(
      'https://example.test/pull/42',
    );
    await expect(surface.getByTestId('artifact-pr-branches')).toContainText('feature/e2e');
    await expect(surface.getByTestId('artifact-pr-branches')).toContainText('trunk');
  } finally {
    await api.dispose();
  }
});
