import { useCallback, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import { errorMessage } from '../../api/client';
import type {
  BoardHealthResponse,
  CooFinding,
  CooFindingKind,
  CooFindingStatus,
  CooMetricKey,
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
import {
  formatCost,
  formatDateTime,
  formatDuration,
  formatRelative,
  plural,
} from '../../app/format';
import { canReadCoo, canRunCooAnalysis } from '../../app/permissions';
import { useProject } from '../../app/use-project';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  Glyph,
  SectionHeading,
  SelectField,
  StatusGlyph,
  SurfaceHeader,
  useToast,
} from '../../design/components';
import type { GlyphName } from '../../design/glyphs';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useSurfaceStream } from '../use-surface-stream';
import {
  DEFAULT_WINDOW_DAYS,
  fetchCooFindings,
  fetchCooHealth,
  fetchCooMetrics,
  runCooAnalysis,
} from './api';
import type { CooMetricBlock, CooMetricRow } from './coo-model';
import { buildMetricBlocks } from './coo-model';
import './coo.css';

/**
 * Поверхность COO: метрики проекта за окно и находки правил детекции (D2, D4, D6).
 *
 * Дашборд показывает окно закрытых суток, сводные KPI-карточки, дизер-визуализации
 * рядов (цикл по типам нод, цикл шага, доля переделок, ожидание человека, стоимость
 * задач и причины отказов) и структурированный список находок с фильтрами.
 *
 * Ответ помечает свежесть проекции: при `consistency: eventual` числа помечаются
 * предварительными, потому что проекция отстала от журнала (D4).
 */

/** События потока, меняющие метрики и находки (D16). */
const COO_EVENT_TYPES = new Set([
  'coo.analysis_started',
  'coo.analysis_finished',
  'coo.finding_detected',
  'imp.created',
]);

/** Доступные окна чтения метрик в закрытых сутках. */
const WINDOW_DAYS = [7, 14, 30, 90] as const;

/** Опции выпадающего списка окна чтения метрик. */
const WINDOW_OPTIONS = WINDOW_DAYS.map((days) => ({
  value: String(days),
  label: `${days} суток`,
}));

/** Проверка UUID для ссылок на задачи в разрезе `task_cost`. */
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Число строк в блоке метрики: длинные разрезы показываются головой списка. */
const MAX_ROWS = 10;
/** Размер страницы списка находок для пагинации. */
const FINDINGS_PAGE_SIZE = 20;

/** Сводная KPI-карточка верхней ленты дашборда. */
interface KpiSummary {
  key: string;
  label: string;
  value: string;
  hint: string;
  glyph: GlyphName;
  tone: 'neutral' | 'waiting' | 'danger';
}

export function CooSurface() {
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();
  const role = useWorkspaceRole(workspaceId);
  const canRead = canReadCoo(role);
  const canRun = canRunCooAnalysis(role);
  const project = useProject(workspaceId, projectId);
  const toast = useToast();

  const [days, setDays] = useState(DEFAULT_WINDOW_DAYS);
  const [kind, setKind] = useState<CooFindingKind | ''>('');
  const [severity, setSeverity] = useState<CooSeverity | ''>('');
  const [status, setStatus] = useState<CooFindingStatus | ''>('');
  const [findingsOffset, setFindingsOffset] = useState(0);
  const [runningAnalysis, setRunningAnalysis] = useState(false);
  const [analysisError, setAnalysisError] = useState<string | null>(null);

  const metrics = useResource<CooMetricsResponse>(
    () =>
      canRead ? fetchCooMetrics(projectId, { days }) : Promise.resolve(emptyMetrics(projectId)),
    [projectId, days, canRead],
  );
  const health = useResource<BoardHealthResponse | null>(
    () => (canRead && projectId ? fetchCooHealth(projectId) : Promise.resolve(null)),
    [projectId, canRead],
  );
  const findings = useResource(
    () =>
      canRead
        ? fetchCooFindings(projectId, {
            kind,
            severity,
            status,
            limit: FINDINGS_PAGE_SIZE,
            offset: findingsOffset,
          })
        : Promise.resolve({ project_id: projectId, findings: [] }),
    [projectId, kind, severity, status, findingsOffset, canRead],
  );

  const reloadAll = useCallback(() => {
    void metrics.reload();
    void health.reload();
    void findings.reload();
  }, [metrics, health, findings]);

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

  /** Ручной запуск анализа COO по проекту (право `coo.run`). */
  const handleRunAnalysis = async (): Promise<void> => {
    setRunningAnalysis(true);
    setAnalysisError(null);
    try {
      const outcome = await runCooAnalysis(projectId);
      toast.show({
        title: outcome.created ? 'Анализ COO запущен' : 'Анализ за окно обновлён',
        description: `Обнаружено находок: ${outcome.findings_count}`,
        tone: 'success',
      });
      reloadAll();
    } catch (cause) {
      setAnalysisError(errorMessage(cause));
    } finally {
      setRunningAnalysis(false);
    }
  };

  const blocks = useMemo(
    () => buildMetricBlocks(metrics.data ?? emptyMetrics(projectId)),
    [metrics.data, projectId],
  );
  const items = useMemo(() => findings.data?.findings ?? [], [findings.data]);
  const consistency = metrics.data?.consistency ?? 'current';
  const kpis = useMemo(() => buildKpiCards(blocks, items), [blocks, items]);

  const improvementsPath = `/workspaces/${workspaceId}/projects/${projectId}/improvements`;
  const windowRange = formatWindowRange(metrics.data?.window_start, metrics.data?.window_end);
  const firstMetricsLoad = canRead && metrics.loading && !metrics.data && !metrics.error;
  const firstFindingsLoad = canRead && findings.loading && !findings.data && !findings.error;

  return (
    <div className="page coo-page" data-testid="coo-surface">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="chart" size="sm" />
            <span>COO</span>
            <span className="bd-surface-header__context">{project?.name ?? '…'}</span>
          </>
        }
        title="Метрики и находки"
        badges={
          <>
            <Badge variant="accent">окно: {days} суток</Badge>
            <span data-testid="coo-consistency" data-consistency={consistency}>
              <Badge
                variant={consistency === 'eventual' ? 'warning' : 'neutral'}
                glyph={consistency === 'eventual' ? 'warning' : 'check'}
              >
                {consistency === 'eventual' ? 'предварительно' : 'актуально'}
              </Badge>
            </span>
          </>
        }
        meta={
          <>
            {windowRange ? (
              <span className="bd-mono">{windowRange}</span>
            ) : (
              <span>скользящее окно (включая текущие сутки)</span>
            )}
            {metrics.data?.base_seq ? (
              <span className="bd-mono">seq #{metrics.data.base_seq}</span>
            ) : null}
            <span>{plural(items.length, 'находка', 'находки', 'находок')}</span>
          </>
        }
        actions={
          <>
            <Link
              className="bd-button bd-button--ghost bd-button--sm"
              data-testid="coo-improvements-link"
              title="Предложения улучшения"
              to={improvementsPath}
            >
              <Glyph name="spark" size="sm" />
              Улучшения
            </Link>
            <Button
              variant="secondary"
              size="sm"
              loading={(metrics.loading || findings.loading) && metrics.data !== null}
              data-testid="coo-reload"
              onClick={reloadAll}
            >
              Обновить
            </Button>
            {canRun ? (
              <Button
                variant="primary"
                size="sm"
                loading={runningAnalysis}
                data-testid="coo-run-analysis"
                onClick={() => void handleRunAnalysis()}
              >
                Запустить анализ
              </Button>
            ) : null}
          </>
        }
      />

      {!canRead ? (
        <SurfaceForbidden title="Нет доступа к метрикам COO" permission="coo.read">
          Чтение метрик и находок в этой роли недоступно.
        </SurfaceForbidden>
      ) : null}

      {analysisError ? (
        <Alert variant="error" title="Анализ COO не запущен" role="alert">
          {analysisError}
        </Alert>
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

      {canRead ? (
        <div className="coo-window-bar bd-glass-subtle">
          <div className="coo-window-bar__control">
            <label className="coo-window-bar__label" htmlFor="coo-window">
              Окно
            </label>
            <select
              id="coo-window"
              className="bd-field__control coo-window-bar__select"
              value={String(days)}
              onChange={(event) => setDays(Number(event.target.value) || DEFAULT_WINDOW_DAYS)}
            >
              {WINDOW_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
          <span className="coo-window-bar__hint">
            Скользящее окно ({days} суток, включая текущие события в реальном времени).
          </span>
        </div>
      ) : null}

      {consistency === 'eventual' ? (
        <Alert variant="warning" title="Данные проекции предварительные" role="alert">
          <span data-testid="coo-lag">
            Проекция отстала от журнала на {metrics.data?.lag_events ?? 0} событий, числа построены
            по позиции {metrics.data?.base_seq ?? 0}. Выводы нужно перепроверить.
          </span>
        </Alert>
      ) : null}

      {canRead && health.data ? (
        <section className="bd-section" aria-label="Здоровье доски" data-testid="coo-health">
          <SectionHeading title="Здоровье доски (детерминированный монитор)" />
          <div className="coo-kpi-grid">
            <div className="bd-metric coo-kpi">
              <div className="bd-metric__label">Зависшие задачи</div>
              <div className="bd-metric__value bd-num" data-testid="coo-health-tasks">
                {health.data.stalled_tasks.length}
              </div>
            </div>
            <div className="bd-metric coo-kpi">
              <div className="bd-metric__label">Зависшие прогоны</div>
              <div className="bd-metric__value bd-num" data-testid="coo-health-runs">
                {health.data.stalled_runs.length}
              </div>
            </div>
            <div className="bd-metric coo-kpi">
              <div className="bd-metric__label">Просроченный триаж IMP</div>
              <div className="bd-metric__value bd-num" data-testid="coo-health-imps">
                {health.data.stalled_imp_triage.length}
              </div>
            </div>
          </div>
        </section>
      ) : null}

      {canRead && kpis.length > 0 ? (
        <section className="coo-kpi-grid" aria-label="Ключевые показатели">
          {kpis.map((kpi) => (
            <div key={kpi.key} className={`bd-metric coo-kpi coo-kpi--${kpi.tone}`}>
              <div className="bd-metric__label coo-kpi__label">
                <Glyph name={kpi.glyph} size="sm" className="coo-kpi__glyph" />
                <span>{kpi.label}</span>
              </div>
              <div className="bd-metric__value bd-num coo-kpi__value">{kpi.value}</div>
              <div className="bd-metric__hint bd-num">{kpi.hint}</div>
            </div>
          ))}
        </section>
      ) : null}

      <section className="bd-section coo-metrics-section" data-testid="coo-metrics">
        <SectionHeading
          title="Метрики по разрезам"
          count={firstMetricsLoad ? undefined : blocks.length}
        />

        {firstMetricsLoad ? <SurfaceLoading label="Загрузка метрик…" variant="rows" /> : null}

        {blocks.length === 0 && !metrics.loading ? (
          <SurfaceEmpty glyph="chart" title="Метрик пока нет">
            Числа появятся, как только проекция соберёт первые наблюдения по работе проекта.
          </SurfaceEmpty>
        ) : null}

        {blocks.length > 0 ? (
          <div className="coo-blocks">
            {blocks.map((block) => (
              <MetricBlockCard
                key={block.key}
                block={block}
                workspaceId={workspaceId}
                projectId={projectId}
              />
            ))}
          </div>
        ) : null}
      </section>

      <section className="bd-section coo-findings" data-testid="coo-findings">
        <SectionHeading
          title="Находки"
          count={items.length}
          actions={
            <Link className="bd-button bd-button--ghost bd-button--sm" to={improvementsPath}>
              К предложениям
              <Glyph name="arrow" size="sm" />
            </Link>
          }
        />

        <div className="coo-filters">
          <SelectField
            id="coo-finding-kind"
            label="Вид"
            value={kind}
            onChange={(value) => {
              setKind(value as CooFindingKind | '');
              setFindingsOffset(0);
            }}
            options={FINDING_KIND_OPTIONS}
            placeholder="Все виды"
          />
          <SelectField
            id="coo-finding-severity"
            label="Серьёзность"
            value={severity}
            onChange={(value) => {
              setSeverity(value as CooSeverity | '');
              setFindingsOffset(0);
            }}
            options={SEVERITY_OPTIONS}
            placeholder="Все уровни"
          />
          <SelectField
            id="coo-finding-status"
            label="Статус"
            value={status}
            onChange={(value) => {
              setStatus(value as CooFindingStatus | '');
              setFindingsOffset(0);
            }}
            options={FINDING_STATUS_OPTIONS}
            placeholder="Все статусы"
          />
        </div>

        {firstFindingsLoad ? <SurfaceLoading label="Загрузка находок…" variant="rows" /> : null}

        {items.length === 0 && !findings.loading ? (
          <SurfaceEmpty glyph="search" title="Находок нет">
            Для выбранных фильтров находок не найдено.
          </SurfaceEmpty>
        ) : null}

        {items.length > 0 ? (
          <>
            <ul className="coo-finding-list">
              {items.map((finding) => (
                <FindingRow
                  key={finding.id}
                  finding={finding}
                  workspaceId={workspaceId}
                  projectId={projectId}
                  improvementsPath={improvementsPath}
                />
              ))}
            </ul>
            <div className="bd-row" data-testid="coo-findings-pagination">
              <Button
                variant="secondary"
                size="sm"
                disabled={findingsOffset === 0}
                onClick={() =>
                  setFindingsOffset((current) => Math.max(0, current - FINDINGS_PAGE_SIZE))
                }
              >
                Предыдущая
              </Button>
              <Button
                variant="secondary"
                size="sm"
                disabled={items.length < FINDINGS_PAGE_SIZE}
                onClick={() => setFindingsOffset((current) => current + FINDINGS_PAGE_SIZE)}
              >
                Следующая
              </Button>
            </div>
          </>
        ) : null}
      </section>
    </div>
  );
}

/**
 * Карточка блока метрики с горизонтальными барами из дизер-плотностей.
 * Для длительностей показывает два слоя дизера: основное значение (`--dither-75`)
 * и хвост p90 (`--dither-25`) на общей шкале.
 */
function MetricBlockCard({
  block,
  workspaceId,
  projectId,
}: {
  block: CooMetricBlock;
  workspaceId: string;
  projectId: string;
}) {
  const rows = block.rows.slice(0, MAX_ROWS);
  const isDuration = isDurationMetric(block.key);
  const isRate = block.key === 'rework_rate';
  const maxScale = isRate
    ? 1
    : rows.reduce((best, row) => {
        const candidate = Math.max(row.value ?? 0, isDuration ? (row.p90 ?? 0) : 0);
        return candidate > best ? candidate : best;
      }, 0);

  const summary = formatBlockSummary(block);
  const barTone = metricBarTone(block.key);

  return (
    <article className="coo-block">
      <header className="coo-block__head">
        <div className="coo-block__titles">
          <h3 className="coo-block__title">{COO_METRIC_LABELS[block.key]}</h3>
          <span className="coo-block__dim">{block.dimensionLabel}</span>
        </div>
        {summary ? <span className="coo-block__total bd-mono bd-num">{summary}</span> : null}
      </header>

      <ul className="coo-bars">
        {rows.map((row) => {
          const primaryPct = barPercent(row.value, maxScale);
          const tailEndPct =
            isDuration && row.p90 !== null && row.value !== null && row.p90 > row.value
              ? barPercent(row.p90, maxScale)
              : primaryPct;
          const tailPct = Math.max(0, tailEndPct - primaryPct);

          return (
            <li
              key={`${block.key}:${row.dimension}`}
              className="coo-bar-row"
              data-testid={`coo-metric-row-${block.key}`}
            >
              <div className="coo-bar-row__top">
                <span className="coo-bar-row__name" title={row.dimension || undefined}>
                  {block.key === 'task_cost' && UUID_RE.test(row.dimension) ? (
                    <Link
                      className="coo-bar-row__link bd-mono"
                      to={`/workspaces/${workspaceId}/projects/${projectId}/tasks/${row.dimension}`}
                    >
                      {row.dimension}
                    </Link>
                  ) : (
                    row.dimension || 'Итого по проекту'
                  )}
                </span>
                <span className="coo-bar-row__val bd-mono bd-num" data-testid="coo-metric-value">
                  {formatMetricValue(block, row)}
                </span>
              </div>

              <div className="coo-bar" aria-hidden="true">
                {primaryPct > 0 ? (
                  <span
                    className={`coo-bar__fill coo-bar__fill--${barTone}`}
                    style={{ width: `${primaryPct}%` }}
                  />
                ) : null}
                {tailPct > 0 ? (
                  <span
                    className={`coo-bar__tail coo-bar__tail--${barTone}`}
                    style={{ width: `${tailPct}%` }}
                  />
                ) : null}
              </div>

              <div className="coo-bar-row__meta bd-mono bd-num">
                <span>набл. {row.count}</span>
                {isDuration && row.p50 !== null ? <span>p50 {formatSeconds(row.p50)}</span> : null}
                {isDuration && row.p90 !== null ? <span>p90 {formatSeconds(row.p90)}</span> : null}
              </div>
            </li>
          );
        })}
      </ul>

      {isDuration ? (
        <footer className="coo-block__legend">
          <span className="coo-block__legend-item">
            <span className="coo-block__swatch" aria-hidden="true">
              <span className={`coo-bar__fill coo-bar__fill--${barTone}`} />
            </span>
            <span>{block.key === 'human_wait' ? 'среднее' : 'медиана (p50)'}</span>
          </span>
          <span className="coo-block__legend-item">
            <span className="coo-block__swatch" aria-hidden="true">
              <span className={`coo-bar__tail coo-bar__tail--${barTone}`} />
            </span>
            <span>хвост p90</span>
          </span>
        </footer>
      ) : null}
    </article>
  );
}

/** Строка списка находок: глиф серьёзности, доказательства и переход к задаче/предложениям. */
function FindingRow({
  finding,
  workspaceId,
  projectId,
  improvementsPath,
}: {
  finding: CooFinding;
  workspaceId: string;
  projectId: string;
  improvementsPath: string;
}) {
  const sevGlyph = severityGlyph(finding.severity);
  const taskUrl = finding.task_id
    ? `/workspaces/${workspaceId}/projects/${projectId}/tasks/${finding.task_id}`
    : null;
  const observed = formatFindingMetric(finding.observed_value, finding.metric_key, finding.kind);
  const threshold = formatFindingMetric(finding.threshold, finding.metric_key, finding.kind);
  const baseline = formatFindingMetric(finding.baseline_value, finding.metric_key, finding.kind);

  return (
    <li className={`coo-finding coo-finding--${finding.severity}`} data-testid="coo-finding-row">
      <span className="coo-finding__rail" aria-hidden="true">
        <Glyph name={sevGlyph} size="sm" />
      </span>

      <div className="coo-finding__body">
        <div className="coo-finding__head">
          <span className="coo-finding__kind">
            {COO_FINDING_KIND_LABELS[finding.kind] ?? finding.kind}
          </span>
          <Badge variant={severityBadgeVariant(finding.severity)} glyph={sevGlyph}>
            {COO_SEVERITY_LABELS[finding.severity] ?? finding.severity}
          </Badge>
          {finding.tentative ? (
            <span data-testid="coo-finding-tentative">
              <Badge variant="warning" glyph="warning">
                предварительно
              </Badge>
            </span>
          ) : null}
          <StatusGlyph
            status={finding.status}
            label={COO_FINDING_STATUS_LABELS[finding.status] ?? finding.status}
          />
        </div>

        <div className="coo-finding__evidence bd-mono bd-num">
          <span className="coo-finding__subject">
            <span>{COO_SUBJECT_TYPE_LABELS[finding.subject_type] ?? finding.subject_type}</span>
            {finding.subject_id ? (
              taskUrl ? (
                <Link className="coo-finding__subject-id" to={taskUrl} title={finding.subject_id}>
                  {finding.subject_id}
                </Link>
              ) : (
                <span className="coo-finding__subject-id" title={finding.subject_id}>
                  {finding.subject_id}
                </span>
              )
            ) : null}
          </span>

          {finding.metric_key ? (
            <span className="coo-finding__chip">
              метрика: {COO_METRIC_LABELS[finding.metric_key as CooMetricKey] ?? finding.metric_key}
            </span>
          ) : null}
          {observed ? <span className="coo-finding__chip">факт: {observed}</span> : null}
          {baseline ? <span className="coo-finding__chip">база: {baseline}</span> : null}
          {threshold ? <span className="coo-finding__chip">порог: {threshold}</span> : null}
        </div>
      </div>

      <div className="coo-finding__aside">
        <span className="coo-finding__time bd-mono" title={formatDateTime(finding.detected_at)}>
          {formatRelative(finding.detected_at)}
        </span>
        <div className="coo-finding__actions">
          {taskUrl ? (
            <Link className="bd-button bd-button--ghost bd-button--sm" to={taskUrl}>
              Задача
              <Glyph name="arrow" size="sm" />
            </Link>
          ) : null}
          <Link className="bd-button bd-button--ghost bd-button--sm" to={improvementsPath}>
            Предложения
            <Glyph name="arrow" size="sm" />
          </Link>
        </div>
      </div>
    </li>
  );
}

/** Собирает сводные KPI-карточки по блокам метрик и находкам. */
function buildKpiCards(
  blocks: readonly CooMetricBlock[],
  findings: readonly CooFinding[],
): KpiSummary[] {
  if (blocks.length === 0 && findings.length === 0) {
    return [];
  }
  const byKey = new Map(blocks.map((block) => [block.key, block]));
  const cards: KpiSummary[] = [];

  const cycle = byKey.get('cycle_time');
  if (cycle && cycle.rows.length > 0) {
    const lead = cycle.rows[0];
    const totalCount = cycle.rows.reduce((sum, row) => sum + row.count, 0);
    cards.push({
      key: 'cycle_time',
      label: 'Цикл ноды (p50)',
      value: sanitizePixelValue(formatSeconds(lead?.value ?? null)),
      hint: `${lead?.dimension ?? '—'} · ${totalCount} набл.`,
      glyph: 'clock',
      tone: 'neutral',
    });
  }

  const rework = byKey.get('rework_rate');
  if (rework && rework.rows[0]) {
    const row = rework.rows[0];
    const rate = rework.total ?? 0;
    cards.push({
      key: 'rework_rate',
      label: 'Доля переделок',
      value: sanitizePixelValue(`${(rate * 100).toFixed(1).replace('.', ',')}%`),
      hint: `${row.sum} из ${row.count} попыток`,
      glyph: 'graph',
      tone: rate >= 0.25 ? 'danger' : 'neutral',
    });
  }

  const humanWait = byKey.get('human_wait');
  if (humanWait && humanWait.rows.length > 0) {
    const lead = humanWait.rows[0];
    const totalCount = humanWait.rows.reduce((sum, row) => sum + row.count, 0);
    cards.push({
      key: 'human_wait',
      label: 'Ожидание человека',
      value: sanitizePixelValue(formatSeconds(lead?.value ?? null)),
      hint: `${lead?.dimension ?? '—'} · ${totalCount} ожид.`,
      glyph: 'human',
      tone: 'waiting',
    });
  }

  const cost = byKey.get('task_cost');
  if (cost && cost.total !== null) {
    cards.push({
      key: 'task_cost',
      label: 'Стоимость задач',
      value: sanitizePixelValue(formatCost(cost.total, 'USD') ?? '—'),
      hint: plural(cost.rows.length, 'задача', 'задачи', 'задач'),
      glyph: 'chart',
      tone: 'neutral',
    });
  }

  const failures = byKey.get('failure_reason');
  if (failures && failures.total !== null) {
    cards.push({
      key: 'failure_reason',
      label: 'Отказы',
      value: String(failures.total),
      hint: plural(failures.rows.length, 'код отказа', 'кода отказа', 'кодов отказа'),
      glyph: 'error',
      tone: failures.total > 0 ? 'danger' : 'neutral',
    });
  }

  const openFindings = findings.filter((item) => item.status === 'open');
  const criticalCount = openFindings.filter((item) => item.severity === 'critical').length;
  cards.push({
    key: 'findings',
    label: 'Открытые находки',
    value: String(openFindings.length),
    hint:
      criticalCount > 0
        ? `критичных: ${criticalCount} · всего ${findings.length}`
        : `всего в выборке: ${findings.length}`,
    glyph: criticalCount > 0 ? 'error' : 'warning',
    tone: criticalCount > 0 ? 'danger' : openFindings.length > 0 ? 'waiting' : 'neutral',
  });

  return cards;
}

/** Приводит строку значения к символам пиксельного шрифта Berry Pixel. */
function sanitizePixelValue(value: string): string {
  return value.replace(/\u00a0|\u202f/g, ' ');
}

/** Доля ширины бара в процентах на общей шкале блока. */
function barPercent(value: number | null, maxScale: number): number {
  if (value === null || !Number.isFinite(value) || value <= 0 || maxScale <= 0) {
    return 0;
  }
  return Math.max(2, Math.min(100, Math.round((value / maxScale) * 100)));
}

/** Тон дизер-бара для вида метрики. */
function metricBarTone(key: CooMetricKey): 'ink' | 'waiting' | 'danger' | 'medium' {
  switch (key) {
    case 'human_wait':
      return 'waiting';
    case 'failure_reason':
      return 'danger';
    case 'task_cost':
    case 'rework_rate':
      return 'medium';
    default:
      return 'ink';
  }
}

/** Является ли метрика длительностью в секундах. */
function isDurationMetric(key: CooMetricKey): boolean {
  return key === 'cycle_time' || key === 'step_cycle_time' || key === 'human_wait';
}

/** Краткий итог в шапке блока метрики. */
function formatBlockSummary(block: CooMetricBlock): string | null {
  if (block.key === 'rework_rate' && block.total !== null) {
    return `${(block.total * 100).toFixed(1).replace('.', ',')} %`;
  }
  if (block.key === 'task_cost' && block.total !== null) {
    return formatCost(block.total, 'USD');
  }
  if (block.key === 'failure_reason' && block.total !== null) {
    return `всего: ${block.total}`;
  }
  const totalObs = block.rows.reduce((sum, row) => sum + row.count, 0);
  return totalObs > 0 ? `набл.: ${totalObs}` : null;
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

/** Форматирует числовое доказательство находки с учётом её метрики и вида. */
function formatFindingMetric(
  value: number | null,
  metricKey: string | null,
  kind?: string,
): string | null {
  if (value === null) {
    return null;
  }
  if (metricKey === 'rework_rate' || kind === 'rework_spike') {
    return `${(value * 100).toFixed(1).replace('.', ',')} %`;
  }
  if (metricKey === 'task_cost' || kind === 'cost_spike') {
    return formatCost(value, 'USD') ?? `$${value.toFixed(2)}`;
  }
  if (metricKey === 'cycle_time' || metricKey === 'step_cycle_time' || metricKey === 'human_wait') {
    return formatSeconds(value);
  }
  return String(value);
}

/** Длительность в секундах: метрики считаются в секундах, формат — в интерфейсе. */
function formatSeconds(value: number | null): string {
  if (value === null) {
    return '—';
  }
  return formatDuration(value * 1000) ?? '—';
}

/** Короткий диапазон дат окна анализа. */
function formatWindowRange(start?: string, end?: string): string | null {
  if (!start || !end) {
    return null;
  }
  const from = new Date(start);
  const to = new Date(end);
  if (Number.isNaN(from.getTime()) || Number.isNaN(to.getTime())) {
    return null;
  }
  return `${from.toLocaleDateString('ru-RU')} — ${to.toLocaleDateString('ru-RU')}`;
}

/** Глиф уровня серьёзности находки. */
function severityGlyph(severity: CooSeverity): GlyphName {
  if (severity === 'critical') return 'error';
  if (severity === 'warning') return 'warning';
  return 'info';
}

/** Вариант метки серьёзности находки. */
function severityBadgeVariant(severity: CooSeverity): 'danger' | 'warning' | 'neutral' {
  if (severity === 'critical') return 'danger';
  if (severity === 'warning') return 'warning';
  return 'neutral';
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
