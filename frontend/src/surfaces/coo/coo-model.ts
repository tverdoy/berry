import type {
  CooConsistency,
  CooFinding,
  CooFindingKind,
  CooFindingStatus,
  CooFindingsResponse,
  CooMetricKey,
  CooMetricSeries,
  CooMetricsResponse,
  CooSeverity,
} from '../../api/types';

/**
 * Модель поверхности COO: разбор ответов метрик и находок, сборка блоков дашборда (D2, D4, D6).
 *
 * Модуль чистый: здесь нет ни запросов, ни React. Поэтому разбор ответа и расчёт
 * блоков дашборда проверяются логическими проверками без браузера.
 *
 * Метрика приходит рядом по разрезу: тип ноды, роль, задача, код отказа или вид
 * ожидания. Блок дашборда собирает ряды одной метрики и выбирает значение строки:
 * для длительностей это медиана, для доли переделок — отношение суммы к числу
 * наблюдений, для стоимости — сумма, для отказов — число случаев.
 */

/** Свежесть проекции по умолчанию: ответ без пометки считается актуальным. */
const DEFAULT_CONSISTENCY: CooConsistency = 'current';

/** Единицы измерения значения строки блока. */
export const COO_METRIC_UNITS: Record<CooMetricKey, string> = {
  cycle_time: 'с',
  step_cycle_time: 'с',
  rework_rate: '%',
  human_wait: 'с',
  task_cost: 'USD',
  failure_reason: 'шт.',
};

/** Что показывает разрез строки блока. */
export const COO_METRIC_DIMENSIONS: Record<CooMetricKey, string> = {
  cycle_time: 'Тип ноды',
  step_cycle_time: 'Роль',
  rework_rate: 'Окно',
  human_wait: 'Вид ожидания',
  task_cost: 'Задача',
  failure_reason: 'Код отказа',
};

/** Строка блока дашборда: разрез, числа наблюдения и основное значение. */
export interface CooMetricRow {
  /** Разрез строки: тип ноды, роль, задача, код отказа или вид ожидания. */
  dimension: string;
  /** Число наблюдений в разрезе. */
  count: number;
  /** Сумма наблюдений в разрезе. */
  sum: number;
  mean: number | null;
  p50: number | null;
  p90: number | null;
  /** Основное значение строки в единицах блока. */
  value: number | null;
}

/** Блок дашборда: одна метрика со строками по разрезам. */
export interface CooMetricBlock {
  key: CooMetricKey;
  unit: string;
  dimensionLabel: string;
  rows: CooMetricRow[];
  /** Значение блока целиком: доля переделок или сумма по строкам. */
  total: number | null;
}

/**
 * Приводит ответ маршрута метрик к форме поверхности.
 *
 * Ответ читается по контракту backend, но числа приводятся к типу: пустое или
 * нечисловое значение не должно превращать дашборд в «NaN».
 */
export function normalizeCooMetrics(raw: unknown): CooMetricsResponse {
  const record = asRecord(raw);
  const series = asArray(record?.['series'])
    .map((item) => normalizeSeries(item))
    .filter((item): item is CooMetricSeries => item !== null);

  return {
    project_id: asString(record?.['project_id']) ?? '',
    window_start: asString(record?.['window_start']) ?? '',
    window_end: asString(record?.['window_end']) ?? '',
    consistency: asConsistency(record?.['consistency']),
    lag_events: asNumber(record?.['lag_events']) ?? 0,
    base_seq: asNumber(record?.['base_seq']) ?? 0,
    series,
  };
}

/**
 * Приводит ответ маршрута находок к форме поверхности.
 *
 * Находка без вида или идентификатора в дашборд не попадает: строка без предмета
 * ничего не сообщает участнику.
 */
export function normalizeCooFindings(raw: unknown): CooFindingsResponse {
  const record = asRecord(raw);
  const findings = asArray(record?.['findings'])
    .map((item) => normalizeFinding(item))
    .filter((item): item is CooFinding => item !== null);

  return {
    project_id: asString(record?.['project_id']) ?? '',
    findings,
  };
}

/**
 * Собирает блоки дашборда по метрикам ответа.
 *
 * Метрика без рядов в дашборд не попадает: пустой блок только занимает место.
 */
export function buildMetricBlocks(metrics: CooMetricsResponse): CooMetricBlock[] {
  const blocks: CooMetricBlock[] = [];
  const keys: CooMetricKey[] = [
    'cycle_time',
    'step_cycle_time',
    'rework_rate',
    'human_wait',
    'task_cost',
    'failure_reason',
  ];

  for (const key of keys) {
    const rows = metrics.series.filter((item) => item.metric_key === key);
    if (rows.length === 0) {
      continue;
    }
    const block = buildBlock(key, rows);
    if (block) {
      blocks.push(block);
    }
  }
  return blocks;
}

/**
 * Доля переделок в разрезе: сумма исходов rework и human_reject к числу попыток.
 *
 * Нулевое число наблюдений — доля неизвестна, поэтому возвращается null.
 */
export function reworkRate(row: CooMetricRow): number | null {
  if (row.count <= 0) {
    return null;
  }
  return row.sum / row.count;
}

/** Основное значение строки: единица измерения своя у каждой метрики. */
function metricValue(key: CooMetricKey, row: CooMetricSeries): number | null {
  switch (key) {
    case 'cycle_time':
    case 'step_cycle_time':
      return row.p50 ?? row.mean;
    case 'rework_rate':
      return row.count > 0 ? row.sum_value / row.count : null;
    case 'human_wait':
      return row.mean ?? row.p50;
    case 'task_cost':
      return row.sum_value;
    case 'failure_reason':
      return row.count;
    default:
      return null;
  }
}

/** Блок одной метрики: строки по разрезам и значение блока. */
function buildBlock(key: CooMetricKey, rows: CooMetricSeries[]): CooMetricBlock | null {
  const mapped: CooMetricRow[] = rows.map((row) => ({
    dimension: row.dimension,
    count: row.count,
    sum: row.sum_value,
    mean: row.mean,
    p50: row.p50,
    p90: row.p90,
    value: metricValue(key, row),
  }));

  const base = {
    key,
    unit: COO_METRIC_UNITS[key],
    dimensionLabel: COO_METRIC_DIMENSIONS[key],
  };

  switch (key) {
    case 'cycle_time':
    case 'step_cycle_time':
      return { ...base, rows: sortRows(mapped, 'desc'), total: null };
    case 'rework_rate': {
      // Доля переделок считается по окну целиком: разрез пустой.
      const row = mapped.find((item) => item.dimension === '') ?? mapped[0] ?? null;
      if (!row) {
        return null;
      }
      const rate = reworkRate(row);
      return { ...base, rows: [{ ...row, value: rate }], total: rate };
    }
    case 'human_wait':
      return { ...base, rows: sortRows(mapped, 'desc'), total: null };
    case 'task_cost':
      return { ...base, rows: sortRows(mapped, 'desc'), total: sumOf(mapped, 'sum') };
    case 'failure_reason':
      return { ...base, rows: sortRows(mapped, 'desc'), total: sumOf(mapped, 'count') };
    default:
      return null;
  }
}

/** Сортировка строк по значению: большие значения идут первыми. */
function sortRows(rows: CooMetricRow[], order: 'desc' | 'asc'): CooMetricRow[] {
  const factor = order === 'desc' ? -1 : 1;
  return [...rows].sort((left, right) => {
    const leftValue = left.value ?? Number.NEGATIVE_INFINITY;
    const rightValue = right.value ?? Number.NEGATIVE_INFINITY;
    if (leftValue === rightValue) {
      return left.dimension.localeCompare(right.dimension);
    }
    return (leftValue - rightValue) * factor;
  });
}

/** Сумма поля строк блока. */
function sumOf(rows: CooMetricRow[], field: 'sum' | 'count'): number {
  return rows.reduce((total, row) => total + row[field], 0);
}

/** Ряд метрики из ответа: без ключа метрики ряд не читается. */
function normalizeSeries(raw: unknown): CooMetricSeries | null {
  const record = asRecord(raw);
  const metricKey = asString(record?.['metric_key']);
  if (!record || !metricKey) {
    return null;
  }
  return {
    metric_key: metricKey as CooMetricKey,
    dimension: asString(record['dimension']) ?? '',
    count: asNumber(record['count']) ?? 0,
    sum_value: asNumber(record['sum_value']) ?? 0,
    mean: asNumber(record['mean']),
    p50: asNumber(record['p50']),
    p90: asNumber(record['p90']),
    histogram: asRecord(record['histogram']),
  };
}

/** Находка из ответа: без вида или идентификатора она не читается. */
function normalizeFinding(raw: unknown): CooFinding | null {
  const record = asRecord(raw);
  const id = asString(record?.['id']);
  const kind = asString(record?.['kind']);
  if (!record || !id || !kind) {
    return null;
  }
  return {
    id,
    kind: kind as CooFindingKind,
    severity: (asString(record['severity']) ?? 'info') as CooSeverity,
    status: (asString(record['status']) ?? 'open') as CooFindingStatus,
    subject_type: (asString(record['subject_type']) ?? 'project') as CooFinding['subject_type'],
    subject_id: asString(record['subject_id']) ?? '',
    task_id: asString(record['task_id']),
    run_id: asString(record['run_id']),
    metric_key: asString(record['metric_key']),
    observed_value: asNumber(record['observed_value']),
    baseline_value: asNumber(record['baseline_value']),
    threshold: asNumber(record['threshold']),
    evidence: asRecord(record['evidence']) ?? {},
    tentative: record['tentative'] === true,
    detected_at: asString(record['detected_at']) ?? '',
  };
}

/** Согласованность чтения проекции: неизвестное значение считается актуальным. */
function asConsistency(value: unknown): CooConsistency {
  return value === 'eventual' ? 'eventual' : DEFAULT_CONSISTENCY;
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
