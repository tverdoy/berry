import type { TaskStatus, TaskSummary } from '../../api/types';
import { TASK_STATUSES } from '../../api/types';

/**
 * Модель доски: группировка задач по статусам и признак ожидания человека.
 *
 * Порядок колонок задан списком статусов из контракта API, поэтому колонки
 * идут в одинаковом порядке независимо от порядка задач в ответе.
 */

/** Статусы задачи, при которых её ждёт человек. */
export const HUMAN_WAIT_STATUSES: readonly TaskStatus[] = [
  'blocked_on_human',
  'awaiting_acceptance',
];

/** Названия встроенных ролей офиса: канонические ключи v2 и legacy-алиасы. */
const OFFICE_ROLE_LABELS: Record<string, string> = {
  coordinator: 'Координатор',
  planner: 'Планировщик',
  engineer: 'Инженер',
  reviewer: 'Ревьюер',
  qa_e2e: 'QA / E2E',
  ops: 'Engineering Ops',
  ceo: 'CEO',
  team_lead: 'Руководитель команды',
  analyst: 'Аналитик',
  developer: 'Разработчик',
  tester: 'Тестировщик',
  coo: 'COO',
};

/**
 * Название роли офиса по ключу каталога.
 *
 * Неизвестный ключ показывается как есть: роль приходит из данных задачи,
 * и молча скрывать её нельзя.
 */
export function officeRoleLabel(roleKey: string | null | undefined): string | null {
  if (!roleKey) {
    return null;
  }
  return OFFICE_ROLE_LABELS[roleKey] ?? roleKey;
}

/**
 * Признак ожидания человека: задача заблокирована на человеке, ждёт приёмки
 * или активный шаг висит в состоянии ожидания человека.
 */
export function isWaitingForHuman(task: TaskSummary): boolean {
  return HUMAN_WAIT_STATUSES.includes(task.status) || task.active_step?.status === 'waiting_human';
}

/** Колонка доски: статус и его задачи. */
export interface BoardColumn {
  status: TaskStatus;
  items: TaskSummary[];
}

/**
 * Группирует задачи по статусам в порядке статусов контракта.
 *
 * Пустые колонки не возвращаются: доска показывает только те статусы,
 * в которых есть задачи, а совсем пустая доска отображается пустым состоянием.
 */
export function groupByStatus(tasks: readonly TaskSummary[]): BoardColumn[] {
  const buckets = new Map<TaskStatus, TaskSummary[]>();
  for (const status of TASK_STATUSES) {
    buckets.set(status, []);
  }
  for (const task of tasks) {
    buckets.get(task.status)?.push(task);
  }
  return TASK_STATUSES.filter((status) => (buckets.get(status)?.length ?? 0) > 0).map((status) => ({
    status,
    items: buckets.get(status) ?? [],
  }));
}
