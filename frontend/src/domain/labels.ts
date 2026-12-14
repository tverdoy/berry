/**
 * Единый русскоязычный словарь доменных подписей интерфейса berry (D13).
 *
 * Централизует переводы ролей, статусов задач, подтверждений, вопросов,
 * предложений улучшения и метрик Engineering Ops без смешения языков.
 */

export const ROLE_DISPLAY_LABELS: Record<string, string> = {
  owner: 'Владелец',
  admin: 'Администратор',
  member: 'Участник',
  viewer: 'Наблюдатель',
};

export const AGENT_ROLE_LABELS: Record<string, string> = {
  coordinator: 'Координатор',
  ceo: 'Координатор',
  team_lead: 'Архитектор',
  architect: 'Архитектор',
  analyst: 'Аналитик',
  developer: 'Инженер',
  engineer: 'Инженер',
  tester: 'QA / Тестировщик',
  qa_e2e: 'QA / E2E',
  reviewer: 'Ревьюер',
  coo: 'Engineering Ops',
  ops: 'Engineering Ops',
};

export const APPROVAL_STATUS_LABELS: Record<string, string> = {
  pending: 'Ожидает решения',
  approved: 'Одобрено',
  denied: 'Отклонено',
  expired: 'Истёк срок',
  cancelled: 'Отменено',
};

export const QUESTION_STATUS_LABELS: Record<string, string> = {
  pending: 'Ожидает ответа',
  answered: 'Отвечено',
  expired: 'Истёк срок',
  cancelled: 'Отменено',
};

export const TASK_STATUS_DISPLAY_LABELS: Record<string, string> = {
  draft: 'Черновик',
  queued: 'В очереди',
  in_progress: 'В работе',
  blocked_on_human: 'Ждёт человека',
  awaiting_acceptance: 'На приёмке',
  done: 'Готово',
  blocked: 'Заблокирована',
  cancelled: 'Отменена',
};

export const IMP_CATEGORY_LABELS: Record<string, string> = {
  prompt: 'Промпт',
  playbook: 'Плейбук',
  model: 'Модель',
  environment: 'Среда выполнения',
  policy: 'Политика',
  process: 'Процесс',
};

export const IMPACT_STATUS_LABELS: Record<string, string> = {
  pending: 'Ожидает проверки',
  improved: 'Подтверждено улучшение',
  no_change: 'Без изменений',
  regressed: 'Обнаружена регрессия',
  insufficient_data: 'Недостаточно данных',
};

export const ASSISTANT_MODE_LABELS: Record<'coordinator' | 'pair', string> = {
  coordinator: 'Координатор',
  pair: 'Парный режим',
};

export function labelOf(
  dictionary: Record<string, string>,
  key: string | null | undefined,
): string {
  if (!key) {
    return '—';
  }
  return dictionary[key] ?? key;
}
