import { expect, request, test } from '@playwright/test';
import type { APIRequestContext, Locator, Page } from '@playwright/test';

import {
  FAKE_GIT_HOST_URL,
  REPOSITORY_TOKEN,
  assignRoleModels,
  createApiContext,
  createProject,
  ensureOwnerSession,
  findProjectTaskByTitle,
  getOwnerWorkspaceId,
  seedLocalRepository,
  seedOfficeModels,
  signInOwner,
  waitForMainSessionIdle,
  waitForPendingQuestion,
  waitForTaskStatus,
} from './helpers';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

/** Заголовок pull request разработчика: его открывает фиктивный провайдер. */
const PR_TITLE = 'e2e: сценарий офиса';

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
}

/** Имя локального репозитория: строчные буквы, цифры и дефис. */
function repositoryName(): string {
  return `office-scenario-${Date.now().toString(36)}`;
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

/** Шаг задачи: порядковый номер, роль, отправитель и статус. */
interface TaskStep {
  seq: number;
  role_key: string;
  from_role: string | null;
  status: string;
}

/** Карточка задачи: задача и её шаги. */
interface TaskCard {
  task: { id: string; status: string };
  steps: TaskStep[];
}

/** Pull request, открытый агентом. */
interface PullRequestRecord {
  repository: string;
  number: number | null;
  url: string | null;
  title: string | null;
  head_branch: string;
  base_branch: string;
  status: string;
}

/** Pull request на фиктивном git-хосте. */
interface FakePullRequest {
  number: number;
  title: string;
  html_url: string;
  head: { ref: string };
  base: { ref: string };
}

/** API-контекст владельца: сессия, workspace и CSRF-токен. */
async function setupWorkspace(): Promise<WorkspaceFixture> {
  const api = await createApiContext();
  const csrf = await ensureOwnerSession(api);
  const workspaceId = await getOwnerWorkspaceId(api);
  return { api, workspaceId, csrf };
}

/** Шаги задачи в порядке порядковых номеров. */
async function fetchSteps(api: APIRequestContext, taskId: string): Promise<TaskStep[]> {
  const response = await api.get(`/api/tasks/${taskId}`);
  if (!response.ok()) {
    throw new Error(`Шаги задачи не прочитаны (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as TaskCard;
  return body.steps;
}

/**
 * Ожидающий запрос подтверждения вызова тулза по имени тулза.
 *
 * Запрос создаёт ход роли офиса, поэтому он ищется по проекту и имени тулза,
 * а не по сессии: сессия роли создаётся на ходу.
 */
async function waitForToolApproval(
  api: APIRequestContext,
  projectId: string,
  toolName: string,
  timeoutMs = 240_000,
): Promise<string> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const response = await api.get(
      `/api/approvals?status=pending&kind=tool_call&project_id=${projectId}&limit=100`,
    );
    if (response.ok()) {
      const page = (await response.json()) as {
        approvals: Array<{ id: string; tool_name: string | null }>;
      };
      const found = page.approvals.find((item) => item.tool_name === toolName);
      if (found) {
        return found.id;
      }
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error(`Запрос подтверждения ${toolName} не появился`);
}

/** Решение по подтверждению принято: статус записи в API. */
async function waitForApprovalDecision(
  api: APIRequestContext,
  projectId: string,
  toolName: string,
  timeoutMs = 60_000,
): Promise<string> {
  const deadline = Date.now() + timeoutMs;
  let last = 'unknown';
  while (Date.now() < deadline) {
    const response = await api.get(
      `/api/approvals?status=approved&kind=tool_call&project_id=${projectId}&limit=100`,
    );
    if (response.ok()) {
      const page = (await response.json()) as {
        approvals: Array<{ id: string; tool_name: string | null; status: string }>;
      };
      const found = page.approvals.find((item) => item.tool_name === toolName);
      if (found) {
        return found.status;
      }
      last = page.approvals.length === 0 ? 'empty' : 'other';
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error(`Решение по подтверждению ${toolName} не принято: ${last}`);
}

test('полный сценарий офиса: от CEO до приёмки человека и pull request', async ({ page }) => {
  test.setTimeout(900_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект сценария офиса'),
    );

    // Репозиторий проекта: локальный bare-репозиторий в каталоге песочниц.
    const repository = seedLocalRepository(repositoryName());
    const configured = await api.put(
      `/api/workspaces/${workspaceId}/projects/${projectId}/repository`,
      {
        headers: { 'X-CSRF-Token': csrf },
        data: { url: repository.url, default_branch: 'main', token: REPOSITORY_TOKEN },
      },
    );
    if (!configured.ok()) {
      throw new Error(
        `Репозиторий не настроен (${configured.status()}): ${await configured.text()}`,
      );
    }

    // Модели офиса: у каждой роли свой сценарий шага в плейбуке feature_delivery.
    const models = await seedOfficeModels(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер сценария офиса'),
      workspaceModel: 'fake-gpt',
      officeModels: [
        'fake-office-handoff-success',
        'fake-office-developer-pr-success',
        'fake-office-ask-then-handoff-success',
      ],
    });
    await assignRoleModels(api, csrf, projectId, 'planner', [
      models.idsByName['fake-office-handoff-success'],
    ]);
    await assignRoleModels(api, csrf, projectId, 'engineer', [
      models.idsByName['fake-office-developer-pr-success'],
    ]);
    await assignRoleModels(api, csrf, projectId, 'reviewer', [
      models.idsByName['fake-office-handoff-success'],
    ]);
    await assignRoleModels(api, csrf, projectId, 'qa_e2e', [
      models.idsByName['fake-office-ask-then-handoff-success'],
    ]);

    await signInOwner(page);
    const boardUrl = `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`;
    await page.goto(boardUrl);

    // CEO: ассистент заводит задачу офиса.
    const title = uniqueName('Задача сценария офиса');
    const input = assistantPanel(page).getByTestId('composer-input');
    await input.fill(
      `Создай задачу [office:task_create {"title": "${title}", "description": "Описание из сценария офиса."}]`,
    );
    await assistantPanel(page).getByTestId('composer-send').click();
    const taskId = await findProjectTaskByTitle(api, projectId, title);
    await waitForMainSessionIdle(api, workspaceId, projectId);

    // CEO: задача запускается по плейбуку feature_delivery (planner -> engineer -> reviewer -> qa_e2e -> human_approval).
    await input.fill(
      `Запусти задачу по плейбуку [office:handoff {"task_id": "${taskId}", "playbook_slug": "feature_delivery"}]`,
    );
    await assistantPanel(page).getByTestId('composer-send').click();
    await waitForMainSessionIdle(api, workspaceId, projectId);

    // Разработчик публикует pull request: человек подтверждает опасный вызов.
    await waitForToolApproval(api, projectId, 'git_open_pr');
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/queues/approvals`);
    const approval = page.locator('[data-testid="queue-approval"]', { hasText: 'git_open_pr' });
    await expect(approval).toBeVisible({ timeout: 120_000 });
    await approval.getByTestId('queue-approval-approve').click();
    await expect(approval).toHaveCount(0);
    expect(await waitForApprovalDecision(api, projectId, 'git_open_pr')).toBe('approved');

    // Тестировщик задаёт вопрос человеку.
    const question = await waitForPendingQuestion(api, projectId);
    expect(question.task_id).toBe(taskId);

    // Человек отвечает на вопрос на поверхности задачи.
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`);
    const questionCard = surface(page).getByTestId('question-card');
    await expect(questionCard).toBeVisible({ timeout: 120_000 });
    await questionCard.getByLabel('Ответ').fill('Срок сдачи — пятница.');
    await questionCard.getByTestId('answer-submit').click();
    await expect(questionCard.getByTestId('question-answer')).toContainText(
      'Срок сдачи — пятница.',
    );

    // Приёмка: тестировщик запрашивает, человек принимает работу.
    const acceptanceCard = surface(page).getByTestId('acceptance-card');
    await expect(acceptanceCard).toBeVisible({ timeout: 120_000 });
    await acceptanceCard.getByTestId('acceptance-approve').click();
    await expect(surface(page).getByTestId('task-status')).toHaveAttribute('data-status', 'done');
    await waitForTaskStatus(api, taskId, ['done']);

    // Цепочка ролей плейбука feature_delivery: каждый узел завершился успешно.
    const steps = await fetchSteps(api, taskId);
    expect(steps.map((step) => step.role_key)).toEqual([
      'planner',
      'engineer',
      'reviewer',
      'qa_e2e',
      'human_approval',
    ]);
    expect(steps.every((step) => step.status === 'succeeded')).toBe(true);

    // Pull request: запись проекта и PR на фиктивном git-хосте.
    const pullsResponse = await api.get(
      `/api/workspaces/${workspaceId}/projects/${projectId}/pull-requests`,
    );
    if (!pullsResponse.ok()) {
      throw new Error(`PR не прочитаны (${pullsResponse.status()}): ${await pullsResponse.text()}`);
    }
    const pulls = (await pullsResponse.json()) as { pull_requests: PullRequestRecord[] };
    expect(pulls.pull_requests).toHaveLength(1);
    const pull = pulls.pull_requests[0];
    expect(pull?.repository).toBe(repository.slug);
    expect(pull?.title).toBe(PR_TITLE);
    expect(pull?.base_branch).toBe('main');

    const host = await request.newContext({ baseURL: FAKE_GIT_HOST_URL });
    try {
      const hostResponse = await host.get(`/repos/${repository.slug}/pulls`, {
        headers: { Authorization: `Bearer ${REPOSITORY_TOKEN}` },
      });
      expect(hostResponse.ok()).toBe(true);
      const hostPulls = (await hostResponse.json()) as FakePullRequest[];
      expect(hostPulls).toHaveLength(1);
      expect(hostPulls[0]?.title).toBe(PR_TITLE);
      expect(hostPulls[0]?.base.ref).toBe('main');
    } finally {
      await host.dispose();
    }
  } finally {
    await api.dispose();
  }
});
