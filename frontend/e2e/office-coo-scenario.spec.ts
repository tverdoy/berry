import { expect, test } from '@playwright/test';
import type { APIRequestContext } from '@playwright/test';

import {
  assignRoleModels,
  createApiContext,
  createProject,
  delay,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedOfficeModels,
  signInOwner,
} from './helpers';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

/**
 * Сценарий слоя COO на настоящем API (D11, D12, D15).
 *
 * Цепочка сценария: задача без движения → правило детекции находит застревание →
 * анализ COO запускает ход роли `coo` → тулз `imp_create` заводит предложение
 * улучшения с доказательствами → участник принимает предложение → предложение
 * превращается в задачу доски со ссылкой на предложение.
 *
 * Анализ запускается дважды: первый запуск закрывает пару «проект и окно» до застревания
 * задачи (так же поступает периодическая задача COO), второй — после. Второй запуск не
 * создаёт второй анализ, но подхватывает находку: состояние проекта изменилось.
 *
 * Сценарию нужен стенд с укороченными порогами правил детекции: с порогами по
 * умолчанию (сутки без движения) находка не появляется. Переменные окружения:
 *
 *  - `BERRY_E2E_COO_SCENARIO=1` — сценарий включён (без неё тест пропускается);
 *  - `BERRY_COO_STUCK_TASK_SECONDS` — порог застревания задачи, секунды;
 *  - `BERRY_COO_MAX_LAG_EVENTS` — порог отставания проекции для признака
 *    `tentative` (значение 1 помечает находку при отставании журнала).
 *
 * Находка появляется на поверхности COO настоящая: сценарий не подменяет ответы
 * маршрутов и не пишет в базу напрямую.
 */
const SCENARIO_ENABLED = process.env.BERRY_E2E_COO_SCENARIO !== '0';

/** Модель фиктивного провайдера для роли COO: предложение улучшения по находкам. */
const COO_MODEL = 'fake-office-coo-imp';
/** Модель фиктивного провайдера для роли аналитика: вопрос человеку. */
const ANALYST_MODEL = 'fake-office-ask-human';

/** Находка правила детекции в ответе маршрута находок. */
interface FindingBrief {
  id: string;
  kind: string;
  severity: string;
  status: string;
  subject_type: string;
  subject_id: string;
  task_id: string | null;
  run_id: string | null;
  metric_key: string | null;
  observed_value: number | null;
  baseline_value: number | null;
  threshold: number | null;
  tentative: boolean;
  detected_at: string;
}

/** Строка списка предложений улучшения. */
interface ImprovementBrief {
  id: string;
  title: string;
  status: string;
  severity: string;
  findings_count: number;
  result_task_id: string | null;
}

/** Ответ маршрута запуска анализа COO. */
interface AnalysisBrief {
  analysis_id: string;
  status: string;
  findings_count: number;
  created: boolean;
  turn_id: string | null;
}

/** Уведомление о предложении улучшения. */
interface NotificationBrief {
  id: string;
  kind: string;
  task_id: string | null;
  imp_id: string | null;
  read_at: string | null;
}

/** Идентификатор модели по имени: отсутствие модели — ошибка подготовки. */
function modelId(models: { idsByName: Record<string, string> }, name: string): string {
  const id = models.idsByName[name];
  if (!id) {
    throw new Error(`Модель ${name} не зарегистрирована у провайдера`);
  }
  return id;
}

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
}

/**
 * Готовит проект сценария: провайдер, модели и назначения ролей.
 *
 * Роль `coo` получает модель со сценарием `imp_create`, а роль `analyst` — модель
 * с вопросом человеку: без неё задача не остановится в ожидании человека.
 */
async function seedCooProject(
  api: APIRequestContext,
  csrf: string,
  workspaceId: string,
  projectId: string,
): Promise<void> {
  const models = await seedOfficeModels(api, csrf, workspaceId, {
    providerName: uniqueName('fake-coo'),
    workspaceModel: COO_MODEL,
    officeModels: [ANALYST_MODEL],
  });
  await assignRoleModels(api, csrf, projectId, 'coo', [modelId(models, COO_MODEL)]);
  await assignRoleModels(api, csrf, projectId, 'analyst', [modelId(models, ANALYST_MODEL)]);
}

/**
 * Задача, которая остановилась в ожидании человека.
 *
 * Шаг запускает роль аналитика: модель спрашивает человека, задача ждёт ответа и
 * без движения дольше порога попадает под правило застревания.
 */
async function startWaitingTask(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
): Promise<string> {
  const created = await api.post(`/api/projects/${projectId}/tasks`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { title: 'Задача без движения', description: 'Задача для сценария слоя COO.' },
  });
  if (!created.ok()) {
    throw new Error(`Задача не создана (${created.status()}): ${await created.text()}`);
  }
  const task = (await created.json()) as { id: string };
  const step = await api.post(`/api/tasks/${task.id}/steps`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { role_key: 'analyst' },
  });
  if (!step.ok()) {
    throw new Error(`Шаг задачи не запущен (${step.status()}): ${await step.text()}`);
  }
  return task.id;
}

/** Статус задачи: задача ждёт человека, когда роль спросила его. */
async function waitForTaskStatus(
  api: APIRequestContext,
  taskId: string,
  statuses: string[],
  timeoutMs = 60_000,
): Promise<string> {
  const deadline = Date.now() + timeoutMs;
  let last = 'unknown';
  while (Date.now() < deadline) {
    const response = await api.get(`/api/tasks/${taskId}`);
    if (response.ok()) {
      const card = (await response.json()) as { task: { status: string } };
      last = card.task.status;
      if (statuses.includes(last)) {
        return last;
      }
    }
    await delay(250);
  }
  throw new Error(`Статус задачи не дошёл до ${statuses.join(' или ')}: ${last}`);
}

/** Находки проекта: правило детекции записывает их в ходе анализа. */
async function waitForFindings(
  api: APIRequestContext,
  projectId: string,
  timeoutMs = 60_000,
): Promise<FindingBrief[]> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const response = await api.get(`/api/projects/${projectId}/coo/findings`);
    if (response.ok()) {
      const body = (await response.json()) as { findings: FindingBrief[] };
      if (body.findings.length > 0) {
        return body.findings;
      }
    }
    await delay(250);
  }
  throw new Error(
    'Находки COO не появились: проверьте пороги правил детекции стенда ' +
      '(BERRY_COO_STUCK_TASK_SECONDS) и фиктивный провайдер.',
  );
}

/** Предложения улучшения проекта: их заводит ход роли COO через тулз imp_create. */
async function waitForImprovement(
  api: APIRequestContext,
  projectId: string,
  timeoutMs = 90_000,
): Promise<ImprovementBrief> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const response = await api.get(`/api/improvements?project_id=${projectId}`);
    if (response.ok()) {
      const body = (await response.json()) as ImprovementBrief[];
      const first = body[0];
      if (first) {
        return first;
      }
    }
    await delay(500);
  }
  throw new Error(
    'Предложение улучшения не появилось: проверьте назначение модели роли coo ' +
      'и работу фиктивного провайдера.',
  );
}

/** Уведомление о предложении улучшения: его получают участники с правом решения. */
async function waitForImpNotification(
  api: APIRequestContext,
  impId: string,
  timeoutMs = 30_000,
): Promise<NotificationBrief> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const response = await api.get('/api/notifications?limit=50');
    if (response.ok()) {
      const body = (await response.json()) as { notifications: NotificationBrief[] };
      const found = body.notifications.find(
        (item) => item.kind === 'imp_proposed' && item.imp_id === impId,
      );
      if (found) {
        return found;
      }
    }
    await delay(250);
  }
  throw new Error('Уведомление о предложении улучшения не появилось');
}

test.describe('сценарий слоя COO', () => {
  test.skip(
    !SCENARIO_ENABLED,
    'сценарию нужен стенд с укороченными порогами правил детекции: ' +
      'BERRY_E2E_COO_SCENARIO=1 и BERRY_COO_STUCK_TASK_SECONDS=1',
  );

  test('прогон с аномалией → находка COO → предложение улучшения → решение → задача на доске', async ({
    page,
  }) => {
    test.setTimeout(180_000);
    const api = await createApiContext();
    try {
      const csrf = await ensureOwnerSession(api);
      const workspaceId = await getOwnerWorkspaceId(api);
      const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект COO'));

      await seedCooProject(api, csrf, workspaceId, projectId);
      const taskId = await startWaitingTask(api, csrf, projectId);

      // Первый запуск анализа закрывает пару «проект и окно» раньше человека: так же
      // поступает периодическая задача COO. Находки на этом шаге ещё нет — задача не
      // застряла, её простой только начинается.
      const firstAnalysis = await api.post(`/api/projects/${projectId}/coo/analysis`, {
        headers: { 'X-CSRF-Token': csrf },
      });
      if (!firstAnalysis.ok()) {
        throw new Error(
          `Первый анализ COO не запущен (${firstAnalysis.status()}): ${await firstAnalysis.text()}`,
        );
      }
      const first = (await firstAnalysis.json()) as AnalysisBrief;

      // Задача остановилась в ожидании человека: с этого момента идёт её простой.
      await waitForTaskStatus(api, taskId, ['blocked_on_human', 'in_progress']);
      await delay(3000);

      // Ручной запуск анализа COO (v2 скользящее окно): право coo.run у владельца есть,
      // новый запуск находит застрявшую задачу и запускает диагностический ход роли COO.
      const analysis = await api.post(`/api/projects/${projectId}/coo/analysis`, {
        headers: { 'X-CSRF-Token': csrf },
      });
      if (!analysis.ok()) {
        throw new Error(`Анализ COO не запущен (${analysis.status()}): ${await analysis.text()}`);
      }
      const second = (await analysis.json()) as AnalysisBrief;
      expect(second.analysis_id).toBeTruthy();
      expect(second.findings_count).toBeGreaterThan(0);
      expect(first.analysis_id).toBeTruthy();

      // Находка правила детекции видна на поверхности COO.
      const findings = await waitForFindings(api, projectId);
      const finding = findings[0];
      if (!finding) {
        throw new Error('Находка COO не найдена');
      }
      expect(finding.kind).toBe('stuck');

      await signInOwner(page);
      await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/coo`);
      await expect(page.getByTestId('coo-health')).toBeVisible();
      await expect(page.getByTestId('coo-run-analysis')).toBeVisible();
      const rows = page.getByTestId('coo-finding-row');
      await expect(rows.first()).toBeVisible();
      await expect(rows.first()).toContainText('застревание');

      // Ход роли COO заводит предложение улучшения с доказательствами.
      const improvement = await waitForImprovement(api, projectId);
      expect(improvement.status).toBe('proposed');
      expect(improvement.findings_count).toBeGreaterThan(0);

      // Список предложений показывает предложение COO.
      await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/improvements`);
      await expect(page.getByTestId('improvements-surface')).toBeVisible();
      await expect(page.getByTestId(`improvement-item-${improvement.id}`)).toBeVisible();

      // Карточка предложения: доказательства из системы и связанные находки.
      await page.getByTestId(`improvement-item-${improvement.id}`).click();
      await expect(page.getByTestId('improvement-surface')).toBeVisible();
      await expect(page.getByTestId('improvement-status')).toHaveAttribute(
        'data-status',
        'proposed',
      );
      const evidence = page.getByTestId('improvement-evidence-row');
      await expect(evidence.first()).toBeVisible();
      await expect(evidence.first()).toContainText('Окно');
      await expect(page.getByTestId('improvement-finding-row').first()).toBeVisible();

      // Решение человека: комментарий уходит в маршрут, статус меняется.
      await page.getByLabel('Комментарий решения').fill('Принимаю: разбираем очередь приёмки.');
      await page.getByTestId('improvement-accept').click();
      await expect(page.getByTestId('improvement-status')).toHaveAttribute(
        'data-status',
        'accepted',
      );
      await expect(page.getByTestId('improvement-decision-comment')).toContainText(
        'Принимаю: разбираем очередь приёмки.',
      );

      // Превращение в задачу: задача появляется на доске, интерфейс открывает её.
      await page.getByTestId('improvement-convert').click();
      await expect(page).toHaveURL(
        new RegExp(`/workspaces/${workspaceId}/projects/${projectId}/tasks/[^/]+$`),
      );
      await expect(page.getByTestId('task-surface')).toBeVisible();

      // Доска: задача из предложения визуально на месте.
      await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);
      await expect(page.getByTestId('board-surface')).toContainText(improvement.title);

      // Ссылка в обе стороны: задача знает о предложении, предложение — о задаче.
      const card = (await (
        await api.get(`/api/improvements/${improvement.id}`)
      ).json()) as ImprovementBrief & { result_task_id: string | null };
      expect(card.result_task_id).not.toBeNull();
      const taskImprovements = (await (
        await api.get(`/api/tasks/${card.result_task_id}/improvements`)
      ).json()) as ImprovementBrief[];
      expect(taskImprovements.map((item) => item.id)).toContain(improvement.id);

      // Карточка предложения ведёт к созданной задаче.
      await page.goto(
        `${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/improvements/${improvement.id}`,
      );
      await expect(page.getByTestId('improvement-status')).toHaveAttribute(
        'data-status',
        'converted',
      );
      await expect(page.getByTestId('improvement-task-link')).toHaveAttribute(
        'href',
        new RegExp(`/tasks/${card.result_task_id}$`),
      );

      // Уведомление о предложении ведёт на карточку предложения.
      const notification = await waitForImpNotification(api, improvement.id);
      expect(notification.imp_id).toBe(improvement.id);
    } finally {
      await api.dispose();
    }
  });

  test('уведомление о предложении улучшения открывает карточку предложения', async ({ page }) => {
    test.setTimeout(180_000);
    const api = await createApiContext();
    try {
      const csrf = await ensureOwnerSession(api);
      const workspaceId = await getOwnerWorkspaceId(api);
      const projectId = await createProject(
        api,
        csrf,
        workspaceId,
        uniqueName('Проект уведомления'),
      );

      await seedCooProject(api, csrf, workspaceId, projectId);
      const taskId = await startWaitingTask(api, csrf, projectId);
      await waitForTaskStatus(api, taskId, ['blocked_on_human', 'in_progress']);
      await delay(3000);

      const analysis = await api.post(`/api/projects/${projectId}/coo/analysis`, {
        headers: { 'X-CSRF-Token': csrf },
      });
      if (!analysis.ok()) {
        throw new Error(`Анализ COO не запущен (${analysis.status()}): ${await analysis.text()}`);
      }
      await waitForFindings(api, projectId);
      const improvement = await waitForImprovement(api, projectId);
      await waitForImpNotification(api, improvement.id);

      await signInOwner(page);
      await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

      // Уведомление о предложении видно в шапке и ведёт на карточку предложения.
      await expect(page.getByTestId('notifications-trigger')).toBeVisible();
      await page.getByTestId('notifications-trigger').click();
      await expect(page.getByTestId('notifications-list')).toBeVisible();
      const item = page.getByTestId('notification-item').filter({
        hasText: 'предложено улучшение',
      });
      await expect(item.first()).toBeVisible();
      await item.first().click();
      await expect(page).toHaveURL(
        new RegExp(
          `/workspaces/${workspaceId}/projects/${projectId}/improvements/${improvement.id}$`,
        ),
      );
      await expect(page.getByTestId('improvement-surface')).toBeVisible();
    } finally {
      await api.dispose();
    }
  });
});
