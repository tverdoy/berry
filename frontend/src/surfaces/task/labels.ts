import type { ArtifactKind, StepSource, StepStatus, TaskStatus } from '../../api/types';
import type { BadgeVariant } from '../../design/components';

/**
 * Локальные человекочитаемые названия офиса.
 *
 * В общих типах API нет названий ролей каталога, видов артефактов и источников
 * шага: каталог ролей живёт в backend (`app/office/roles.py`), поэтому подписи
 * определены здесь и не дублируют контракт API.
 */

/** Роли каталога офиса: канонические ключи v2 и legacy-алиасы (`app/office/roles.py`). */
export const ROLE_LABELS: Record<string, string> = {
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

/** Название роли по ключу: неизвестный ключ показывается как есть. */
export function roleLabel(roleKey: string | null): string {
  if (roleKey === null) {
    return '—';
  }
  return ROLE_LABELS[roleKey] ?? roleKey;
}

/** Источник шага: передача от роли или запуск человеком (D3). */
export const STEP_SOURCE_LABELS: Record<StepSource, string> = {
  agent: 'роль',
  human: 'человек',
};

/** Вид артефакта задачи (D9). */
export const ARTIFACT_KIND_LABELS: Record<ArtifactKind, string> = {
  spec: 'спецификация',
  report: 'отчёт',
  diff: 'изменения',
  pull_request: 'pull request',
  link: 'ссылка',
  file: 'файл',
};

/** Цвет метки по статусу задачи. */
export const TASK_STATUS_VARIANTS: Record<TaskStatus, BadgeVariant> = {
  new: 'neutral',
  in_progress: 'accent',
  blocked_on_human: 'warning',
  awaiting_acceptance: 'warning',
  blocked: 'danger',
  done: 'success',
  cancelled: 'neutral',
};

/** Цвет метки по статусу шага. */
export const STEP_STATUS_VARIANTS: Record<StepStatus, BadgeVariant> = {
  queued: 'neutral',
  running: 'accent',
  waiting_human: 'warning',
  succeeded: 'success',
  failed: 'danger',
  cancelled: 'neutral',
};
