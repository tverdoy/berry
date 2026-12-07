import { useCallback, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import type {
  CooFindingKind,
  CooFindingStatus,
  CooMetricsResponse,
  CooSeverity,
  SurfaceStreamEvent,
} from '../../api/types';
import {
  COO_FINDING_KIND_LABELS,
  COO_FINDING_STATUS_LABELS,
  COO_METRIC_LABELS,
  COO_SEVERITY_LABELS,
  COO_SUBJECT_TYPE_LABELS,
} from '../../api/types';
import { formatCost, formatDateTime, formatDuration } from '../../app/format';
import { canReadCoo } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Alert, Badge, Button, Card, SelectField, Table } from '../../design/components';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useSurfaceStream } from '../use-surface-stream';
import { DEFAULT_WINDOW_DAYS, fetchCooFindings, fetchCooMetrics } from './api';
import type { CooMetricBlock, CooMetricRow } from './coo-model';
import { buildMetricBlocks } from './coo-model';
import './coo.css';

/**
 * Поверхность COO: метрики проекта за окно и находки правил детекции (D2, D4, D6).
 *
 * Дашборд показывает окно закрытых суток, цикл по типам нод, долю переделок,
 * время ожидания человека, стоимость задач и причины отказов. Ответ помечает
 * свежесть проекции: при `consistency: eventual` числа помечаются предварительными,
 * потому что проекция отстала от журнала (D4).
 *
 * Находки читаются с фильтрами по виду, серьёзности и статусу. Находка с признаком
 * `tentative` помечается отдельно: её вывод опирается на отставшую проекцию.
 *
 * Чтение доступно участникам workspace (право `coo.read`); решение о доступе
 * принимает backend, поэтому UI только скрывает недоступное.
 */

/** События потока, меняющие метрики и находки (D16). */
const COO_EVENT_TYPES = new Set([
  'coo.analysis_started',
  'coo.analysis_finished',
  'coo.finding_detected',
  'imp.created',
]);

/** Окна чтения метрик: закрытые сутки. */
const WINDOW_OPTIONS = [7, 14, 30, 90].map((days) => ({
  value: String(days),
  label: `${days} суток`,
}));

/** Число строк в блоке метрики: длинные разрезы показываются головой списка. */
const MAX_ROWS = 10;

export function CooSurface() {
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();
  const role = useWorkspaceRole(workspaceId);
  const canRead = canReadCoo(role);

  const [days, setDays] = useState(DEFAULT_WINDOW_DAYS);
  const [kind, setKind] = useState<CooFindingKind | ''>('');
  const [severity, setSeverity] = useState<CooSeverity | ''>('');
  const [status, setStatus] = useState<CooFindingStatus | ''>('');

  const metrics = useResource<CooMetricsResponse>(
    () =>
      canRead ? fetchCooMetrics(projectId, { days }) : Promise.resolve(emptyMetrics(projectId)),
    [projectId, days, canRead],
  );
  const findings = useResource(
    () =>
      canRead
        ? fetchCooFindings(projectId, { kind, severity, status })
        : Promise.resolve({ project_id: projectId, findings: [] }),
    [projectId, kind, severity, status, canRead],
  );

  const reloadAll = useCallback(() => {
    void metrics.reload();
    void findings.reload();
  }, [metrics, findings]);

  const handleEvent = useCallback(
    (event: SurfaceStreamEvent) => {
      if (COO_EVENT_TYPES.has(event.type)) {
        reloadAll();
      }
    },
    [reloadAll],
  );

  const stream = useSurfaceStream({
    workspaceId,
    projectId,
    onEvent: handleEvent,
    onGap: reloadAll,
  });

  const blocks = useMemo(
    () => buildMetricBlocks(metrics.data ?? emptyMetrics(projectId)),
    [metrics.data, projectId],
  );
  const items = findings.data?.findings ?? [];
  const consistency = metrics.data?.consistency ?? 'current';

  return (
    <div className="page" data-testid="coo-surface">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Метрики и находки</h1>
          <div className="bd-row bd-row--tight">
            <Badge variant="accent">окно: {days} суток</Badge>
            <span data-testid="coo-consistency" data-consistency={consistency}>
              <Badge variant={consistency === 'eventual' ? 'warning' : 'neutral'}>
                {consistency === 'eventual' ? 'предварительно' : 'актуально'}
              </Badge>
            </span>
            <Link
              className="bd-button bd-button--ghost bd-button--sm"
              data-testid="coo-improvements-link"
              to={`/workspaces/${workspaceId}/projects/${projectId}/improvements`}
            >
              Предложения улучшения
            </Link>
            <Button
              variant="ghost"
              size="sm"
              loading={metrics.loading || findings.loading}
              data-testid="coo-reload"
              onClick={reloadAll}
            >
              Обновить
            </Button>
          </div>
        </div>
        <p className="page__subtitle">
          Метрики проекта за закрытые сутки и находки правил детекции: цикл, переделки, ожидание
          человека, стоимость и причины отказов.
        </p>
      </header>

      {!canRead ? (
        <SurfaceForbidden title="Нет доступа к метрикам COO" permission="coo.read">
          Чтение метрик и находок в этой роли недоступно.
        </SurfaceForbidden>
      ) : null}

      {stream.error ? (
        <SurfaceError title="Поток событий недоступен" message={stream.error} onRetry={reloadAll} />
      ) : null}

      {metrics.error ? (
        <SurfaceError
          title="Не удалось загрузить метрики"
          message={metrics.error}
          onRetry={() => void metrics.reload()}
        />
      ) : null}

      {findings.error ? (
        <SurfaceError
          title="Не удалось загрузить находки"
          message={findings.error}
          onRetry={() => void findings.reload()}
        />
      ) : null}

      {metrics.loading && !metrics.data ? <SurfaceLoading label="Загрузка метрик…" /> : null}

      <div className="coo-filters">
        <SelectField
          id="coo-window"
          label="Окно"
          value={String(days)}
          onChange={(value) => setDays(Number(value) || DEFAULT_WINDOW_DAYS)}
          options={WINDOW_OPTIONS}
          hint="Закрытые сутки: текущие в ответ не входят."
        />
      </div>

      {consistency === 'eventual' ? (
        <Alert variant="warning" title="Данные проекции предварительные" role="alert">
          <span data-testid="coo-lag">
            Проекция отстала от журнала на {metrics.data?.lag_events ?? 0} событий, числа построены
            по позиции {metrics.data?.base_seq ?? 0}. Выводы нужно перепроверить.
          </span>
        </Alert>
      ) : null}

      <section className="coo-metrics" data-testid="coo-metrics">
        {blocks.length === 0 && !metrics.loading ? (
          <SurfaceEmpty title="Метрик пока нет">
            Числа появятся, как только проекция соберёт закрытые сутки работы проекта.
          </SurfaceEmpty>
        ) : null}

        {blocks.map((block) => (
          <Card
            key={block.key}
            title={COO_METRIC_LABELS[block.key]}
            description={block.dimensionLabel}
            className="coo-metric"
          >
            <MetricBlockTable block={block} workspaceId={workspaceId} projectId={projectId} />
          </Card>
        ))}
      </section>

      <section className="coo-findings" data-testid="coo-findings">
        <Card
          title="Находки"
          description="Правила детекции: застревания, аномалии и задержка триажа."
          actions={<Badge variant="accent">находок: {items.length}</Badge>}
        >
          <div className="coo-filters">
            <SelectField
              id="coo-finding-kind"
              label="Вид"
              value={kind}
              onChange={(value) => setKind(value as CooFindingKind | '')}
              options={FINDING_KIND_OPTIONS}
              placeholder="Все виды"
            />
            <SelectField
              id="coo-finding-severity"
              label="Серьёзность"
              value={severity}
              onChange={(value) => setSeverity(value as CooSeverity | '')}
              options={SEVERITY_OPTIONS}
              placeholder="Все уровни"
            />
            <SelectField
              id="coo-finding-status"
              label="Статус"
              value={status}
              onChange={(value) => setStatus(value as CooFindingStatus | '')}
              options={FINDING_STATUS_OPTIONS}
              placeholder="Все статусы"
            />
          </div>

          {items.length === 0 && !findings.loading ? (
            <SurfaceEmpty title="Находок нет">
              Для выбранных фильтров находок не найдено.
            </SurfaceEmpty>
          ) : (
            <Table
              headers={['Вид', 'Серьёзность', 'Объект', 'Метрика', 'Обнаружена', 'Статус']}
              caption="Находки правил детекции проекта"
            >
              {items.map((finding) => (
                <tr key={finding.id} data-testid="coo-finding-row">
                  <td>
                    <span className="coo-finding-kind">
                      {COO_FINDING_KIND_LABELS[finding.kind] ?? finding.kind}
                    </span>
                    {finding.tentative ? (
                      <span data-testid="coo-finding-tentative">
                        <Badge variant="warning">предварительно</Badge>
                      </span>
                    ) : null}
                  </td>
                  <td>
                    <Badge
                      variant={
                        finding.severity === 'critical'
                          ? 'danger'
                          : finding.severity === 'warning'
                            ? 'warning'
                            : 'neutral'
                      }
                    >
                      {COO_SEVERITY_LABELS[finding.severity] ?? finding.severity}
                    </Badge>
                  </td>
                  <td>
                    {COO_SUBJECT_TYPE_LABELS[finding.subject_type] ?? finding.subject_type}
                    {finding.subject_id ? (
                      <span className="coo-finding-subject"> {finding.subject_id}</span>
                    ) : null}
                  </td>
                  <td>{finding.metric_key ?? '—'}</td>
                  <td>{formatDateTime(finding.detected_at)}</td>
                  <td>{COO_FINDING_STATUS_LABELS[finding.status] ?? finding.status}</td>
                </tr>
              ))}
            </Table>
          )}
        </Card>
      </section>
    </div>
  );
}

/** Таблица одного блока метрики: разрез, наблюдения и значение. */
function MetricBlockTable({
  block,
  workspaceId,
  projectId,
}: {
  block: CooMetricBlock;
  workspaceId: string;
  projectId: string;
}) {
  const rows = block.rows.slice(0, MAX_ROWS);
  return (
    <Table
      headers={['Разрез', 'Наблюдений', 'Значение', 'p50', 'p90']}
      caption={block.dimensionLabel}
    >
      {rows.map((row) => (
        <tr key={`${block.key}:${row.dimension}`} data-testid={`coo-metric-row-${block.key}`}>
          <td>
            {block.key === 'task_cost' ? (
              <Link to={`/workspaces/${workspaceId}/projects/${projectId}/tasks/${row.dimension}`}>
                {row.dimension}
              </Link>
            ) : (
              row.dimension || '—'
            )}
          </td>
          <td>{row.count}</td>
          <td data-testid="coo-metric-value">{formatMetricValue(block, row)}</td>
          <td>{formatSeconds(row.p50)}</td>
          <td>{formatSeconds(row.p90)}</td>
        </tr>
      ))}
    </Table>
  );
}

/** Значение строки блока в его единицах измерения. */
function formatMetricValue(block: CooMetricBlock, row: CooMetricRow): string {
  const value = row.value;
  if (value === null) {
    return '—';
  }
  switch (block.key) {
    case 'cycle_time':
    case 'step_cycle_time':
    case 'human_wait':
      return formatSeconds(value);
    case 'rework_rate':
      return `${(value * 100).toFixed(1).replace('.', ',')} %`;
    case 'task_cost':
      return formatCost(value, 'USD') ?? '—';
    case 'failure_reason':
      return String(value);
    default:
      return '—';
  }
}

/** Длительность в секундах: метрики считаются в секундах, формат — в интерфейсе. */
function formatSeconds(value: number | null): string {
  if (value === null) {
    return '—';
  }
  return formatDuration(value * 1000) ?? '—';
}

/** Пустой ответ метрик: показывается, пока права не подтверждены. */
function emptyMetrics(projectId: string): CooMetricsResponse {
  return {
    project_id: projectId,
    window_start: '',
    window_end: '',
    consistency: 'current',
    lag_events: 0,
    base_seq: 0,
    series: [],
  };
}

/** Варианты фильтра по виду находки. */
const FINDING_KIND_OPTIONS = Object.entries(COO_FINDING_KIND_LABELS).map(([value, label]) => ({
  value,
  label,
}));

/** Варианты фильтра по серьёзности находки. */
const SEVERITY_OPTIONS = Object.entries(COO_SEVERITY_LABELS).map(([value, label]) => ({
  value,
  label,
}));

/** Варианты фильтра по статусу находки. */
const FINDING_STATUS_OPTIONS = Object.entries(COO_FINDING_STATUS_LABELS).map(([value, label]) => ({
  value,
  label,
}));
