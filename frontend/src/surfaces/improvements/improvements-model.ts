import type {
  CooConsistency,
  CooSeverity,
  ImpactStatus,
  ImprovementCard,
  ImprovementCategory,
  ImprovementEvidence,
  ImprovementFinding,
  ImprovementStatus,
  ImprovementSummary,
  Notification,
} from '../../api/types';

/**
 * Модель поверхности предложений улучшения: разбор ответа, права на решение и адреса (D7, D9).
 *
 * Модуль чистый: здесь нет ни запросов, ни React. Разбор ответа и правила решения
 * проверяются логическими проверками без браузера.
 *
 * Доказательства предложения содержат только числа, коды и ссылки (D7): текстов в них
 * нет, поэтому их можно показывать как есть.
 */

/** Строка доказательства: подпись и значение. */
export interface ImprovementEvidenceRow {
  label: string;
  value: string;
}

/**
 * Приводит ответ списка предложений к форме поверхности.
 *
 * Предложение без идентификатора не читается: строка без предмета ничего не сообщает
 * участнику.
 */
export function normalizeImprovementList(raw: unknown): ImprovementSummary[] {
  const items = Array.isArray(raw) ? raw : [];
  return items
    .map((item) => normalizeSummary(item))
    .filter((item): item is ImprovementSummary => item !== null);
}

/**
 * Приводит ответ карточки предложения к форме поверхности.
 *
 * Отсутствующие доказательства и находки заменяются пустыми: карточка читается и без
 * них, а решение по предложению остаётся доступным.
 */
export function normalizeImprovementCard(raw: unknown): ImprovementCard {
  const record = asRecord(raw);
  return {
    id: asString(record?.['id']) ?? '',
    workspace_id: asString(record?.['workspace_id']) ?? '',
    project_id: asString(record?.['project_id']) ?? '',
    title: asString(record?.['title']) ?? '',
    summary: asString(record?.['summary']) ?? '',
    problem: asString(record?.['problem']) ?? '',
    status: asStatus(record?.['status']),
    severity: asSeverity(record?.['severity']) ?? 'info',
    category: asString(record?.['category']) as ImprovementCategory | null,
    proposed_change: asString(record?.['proposed_change']),
    impact_status: asString(record?.['impact_status']) as ImpactStatus | null,
    finding_ids: asStringList(record?.['finding_ids']),
    evidence: asEvidence(record?.['evidence']),
    task_id: asString(record?.['task_id']),
    result_task_id: asString(record?.['result_task_id']),
    created_by_user_id: asString(record?.['created_by_user_id']),
    decided_by: asString(record?.['decided_by']),
    decided_at: asString(record?.['decided_at']),
    decision_comment: asString(record?.['decision_comment']),
    created_at: asString(record?.['created_at']) ?? '',
    updated_at: asString(record?.['updated_at']) ?? '',
    findings: asFindings(record?.['findings']),
  };
}

/**
 * Доступно ли решение по предложению.
 *
 * Решение принимается один раз: у решённого предложения кнопок решения нет (D8).
 */
export function canDecideImprovement(status: ImprovementStatus): boolean {
  return status === 'proposed';
}

/**
 * Доступно ли превращение предложения в задачу.
 *
 * В задачу превращается только принятое предложение (D9).
 */
export function canConvertImprovement(status: ImprovementStatus): boolean {
  return status === 'accepted';
}

/** Адрес карточки предложения внутри проекта. */
export function improvementPath(workspaceId: string, projectId: string, impId: string): string {
  return `/workspaces/${workspaceId}/projects/${projectId}/improvements/${impId}`;
}

/** Адрес поверхности задачи внутри проекта. */
export function taskPath(workspaceId: string, projectId: string, taskId: string): string {
  return `/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`;
}

/** Сущность уведомления: идентификаторы проекта и самой сущности. */
export interface NotificationSubject {
  workspace_id: string;
  project_id: string;
  id: string;
}

/** Адрес поверхности, к которой ведёт уведомление. */
export function notificationPath(notification: Notification, subject: NotificationSubject): string {
  if (notification.kind === 'imp_proposed') {
    return improvementPath(subject.workspace_id, subject.project_id, subject.id);
  }
  return taskPath(subject.workspace_id, subject.project_id, subject.id);
}

/**
 * Разворачивает доказательства в строки для показа.
 *
 * Сначала идут признаки актуальности вывода (окно, позиция проекции, согласованность),
 * затем агрегаты метрик и находки: в доказательствах только числа и коды (D7).
 */
export function evidenceRows(evidence: ImprovementEvidence): ImprovementEvidenceRow[] {
  const rows: ImprovementEvidenceRow[] = [];

  const window = evidence.window;
  if (window) {
    rows.push({ label: 'Окно', value: `${window.start ?? '—'} — ${window.end ?? '—'}` });
  }
  if (evidence.base_seq !== undefined && evidence.base_seq !== null) {
    rows.push({ label: 'Позиция проекции', value: String(evidence.base_seq) });
  }
  if (evidence.consistency) {
    rows.push({ label: 'Согласованность', value: evidence.consistency });
  }
  if (evidence.findings_count !== undefined) {
    rows.push({ label: 'Находок', value: String(evidence.findings_count) });
  }

  for (const metric of evidence.metrics ?? []) {
    const dimension = metric.dimension ? ` (${metric.dimension})` : '';
    rows.push({
      label: `Метрика ${metric.metric_key ?? '—'}${dimension}`,
      value: String(metric.count ?? 0),
    });
  }

  for (const finding of evidence.findings ?? []) {
    rows.push({
      label: `Находка ${finding.kind ?? '—'}`,
      value: finding.finding_id ?? '—',
    });
  }

  return rows;
}

/** Строка списка предложений из ответа. */
function normalizeSummary(raw: unknown): ImprovementSummary | null {
  const record = asRecord(raw);
  const id = asString(record?.['id']);
  if (!record || !id) {
    return null;
  }
  return {
    id,
    workspace_id: asString(record['workspace_id']) ?? '',
    project_id: asString(record['project_id']) ?? '',
    title: asString(record['title']) ?? '',
    summary: asString(record['summary']) ?? '',
    status: asStatus(record['status']),
    severity: asSeverity(record['severity']) ?? 'info',
    category: asString(record['category']) as ImprovementCategory | null,
    impact_status: asString(record['impact_status']) as ImpactStatus | null,
    findings_count: asNumber(record['findings_count']) ?? 0,
    task_id: asString(record['task_id']),
    result_task_id: asString(record['result_task_id']),
    created_at: asString(record['created_at']) ?? '',
    decided_at: asString(record['decided_at']),
  };
}

/** Доказательства предложения: неизвестные поля не попадают в карточку. */
function asEvidence(raw: unknown): ImprovementEvidence {
  const record = asRecord(raw);
  if (!record) {
    return {};
  }
  const evidence: ImprovementEvidence = {
    findings: asArray(record['findings']).map((item) => {
      const finding = asRecord(item) ?? {};
      const row: NonNullable<ImprovementEvidence['findings']>[number] = {};
      const findingId = asString(finding['finding_id']);
      const kind = asString(finding['kind']);
      const severity = asString(finding['severity']);
      if (findingId) row.finding_id = findingId;
      if (kind) row.kind = kind;
      if (severity) row.severity = severity;
      row.metric_key = asString(finding['metric_key']);
      row.observed_value = asNumber(finding['observed_value']);
      row.baseline_value = asNumber(finding['baseline_value']);
      row.threshold = asNumber(finding['threshold']);
      return row;
    }),
    metrics: asArray(record['metrics']).map((item) => {
      const metric = asRecord(item) ?? {};
      const row: NonNullable<ImprovementEvidence['metrics']>[number] = {};
      const metricKey = asString(metric['metric_key']);
      const dimension = asString(metric['dimension']);
      if (metricKey) row.metric_key = metricKey;
      if (dimension) row.dimension = dimension;
      row.count = asNumber(metric['count']) ?? 0;
      row.mean = asNumber(metric['mean']);
      row.p50 = asNumber(metric['p50']);
      return row;
    }),
  };

  const analysisId = asString(record['analysis_id']);
  if (analysisId) {
    evidence.analysis_id = analysisId;
  }
  const window = asWindow(record['window']);
  if (window) {
    evidence.window = window;
  }
  const baseSeq = asNumber(record['base_seq']);
  if (baseSeq !== null) {
    evidence.base_seq = baseSeq;
  }
  const consistency = asConsistency(record['consistency']);
  if (consistency) {
    evidence.consistency = consistency;
  }
  const findingsCount = asNumber(record['findings_count']);
  if (findingsCount !== null) {
    evidence.findings_count = findingsCount;
  }
  const severity = asSeverity(record['severity']);
  if (severity) {
    evidence.severity = severity;
  }
  return evidence;
}

/** Окно анализа из доказательств. */
function asWindow(value: unknown): { start?: string; end?: string } | undefined {
  const record = asRecord(value);
  if (!record) {
    return undefined;
  }
  const window: { start?: string; end?: string } = {};
  const start = asString(record['start']);
  const end = asString(record['end']);
  if (start) window.start = start;
  if (end) window.end = end;
  return window;
}

/** Находки карточки: без идентификатора находка не читается. */
function asFindings(raw: unknown): ImprovementFinding[] {
  return asArray(raw)
    .map((item) => {
      const record = asRecord(item);
      const id = asString(record?.['id']);
      if (!record || !id) {
        return null;
      }
      return {
        id,
        analysis_id: asString(record['analysis_id']) ?? '',
        kind: (asString(record['kind']) ?? 'stuck') as ImprovementFinding['kind'],
        severity: asSeverity(record['severity']) ?? 'info',
        status: (asString(record['status']) ?? 'open') as ImprovementFinding['status'],
        subject_type: (asString(record['subject_type']) ??
          'project') as ImprovementFinding['subject_type'],
        subject_id: asString(record['subject_id']) ?? '',
        task_id: asString(record['task_id']),
        run_id: asString(record['run_id']),
        metric_key: asString(record['metric_key']),
        observed_value: asNumber(record['observed_value']),
        baseline_value: asNumber(record['baseline_value']),
        threshold: asNumber(record['threshold']),
        tentative: record['tentative'] === true,
        detected_at: asString(record['detected_at']) ?? '',
      };
    })
    .filter((item): item is ImprovementFinding => item !== null);
}

/** Статус предложения: неизвестное значение читается как «на рассмотрении». */
function asStatus(value: unknown): ImprovementStatus {
  const raw = asString(value);
  if (raw === 'accepted' || raw === 'rejected' || raw === 'converted') {
    return raw;
  }
  return 'proposed';
}

/** Уровень серьёзности: неизвестное значение читается как «инфо». */
function asSeverity(value: unknown): CooSeverity | undefined {
  const raw = asString(value);
  if (raw === 'info' || raw === 'warning' || raw === 'critical') {
    return raw;
  }
  return undefined;
}

/** Согласованность чтения проекции из доказательств. */
function asConsistency(value: unknown): CooConsistency | undefined {
  const raw = asString(value);
  if (raw === 'current' || raw === 'eventual') {
    return raw;
  }
  return undefined;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null ? (value as Record<string, unknown>) : null;
}

function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function asNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function asString(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null;
}

function asStringList(value: unknown): string[] {
  return asArray(value)
    .map((item) => asString(item))
    .filter((item): item is string => item !== null);
}
