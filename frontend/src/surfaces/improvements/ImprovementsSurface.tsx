import { useCallback, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import type {
  CooSeverity,
  ImprovementStatus,
  ImprovementSummary,
  SurfaceStreamEvent,
} from '../../api/types';
import { COO_SEVERITY_LABELS, IMPROVEMENT_STATUS_LABELS } from '../../api/types';
import { formatDateTime, formatRelative } from '../../app/format';
import { canReadImprovements } from '../../app/permissions';
import { useProject } from '../../app/use-project';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Badge, Button, Glyph, StatusGlyph, SurfaceHeader } from '../../design/components';
import type { GlyphName } from '../../design/glyphs';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useSurfaceStream } from '../use-surface-stream';
import { listImprovements } from './api';
import { improvementPath } from './improvements-model';
import './improvements.css';

/**
 * Список предложений улучшения проекта (D7, D15).
 *
 * Плотный структурированный список показывает название, краткую сводку, статус
 * (с сигнальным акцентом для предложений, ожидающих триажа), приоритет, число
 * находок и дату создания. Переход по строке открывает карточку предложения.
 */

/** События потока, меняющие список предложений (D16). */
const IMP_EVENT_TYPES = new Set(['imp.created', 'imp.decided', 'imp.converted']);

/** Варианты фильтра по статусу предложения. */
const STATUS_OPTIONS = Object.entries(IMPROVEMENT_STATUS_LABELS).map(([value, label]) => ({
  value,
  label,
}));

export function ImprovementsSurface() {
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();
  const role = useWorkspaceRole(workspaceId);
  const canRead = canReadImprovements(role);
  const project = useProject(workspaceId, projectId);

  const [status, setStatus] = useState<ImprovementStatus | ''>('');
  const [offset, setOffset] = useState(0);
  const PAGE_SIZE = 20;

  const items = useResource<ImprovementSummary[]>(
    () =>
      canRead
        ? listImprovements(projectId, { status, limit: PAGE_SIZE, offset })
        : Promise.resolve<ImprovementSummary[]>([]),
    [projectId, status, offset, canRead],
  );

  const handleEvent = useCallback(
    (event: SurfaceStreamEvent) => {
      if (IMP_EVENT_TYPES.has(event.type)) {
        void items.reload();
      }
    },
    [items],
  );

  const stream = useSurfaceStream({
    workspaceId,
    projectId,
    onEvent: handleEvent,
    onGap: () => void items.reload(),
  });

  const proposals = useMemo(() => items.data ?? [], [items.data]);
  const pendingCount = useMemo(
    () => proposals.filter((item) => item.status === 'proposed').length,
    [proposals],
  );
  const acceptedCount = useMemo(
    () => proposals.filter((item) => item.status === 'accepted').length,
    [proposals],
  );
  const firstLoad = canRead && items.loading && !items.data && !items.error;
  const cooPath = `/workspaces/${workspaceId}/projects/${projectId}/coo`;

  return (
    <div className="page imp-page" data-testid="improvements-surface">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="spark" size="sm" />
            <span>Улучшения</span>
            <span className="bd-surface-header__context">{project?.name ?? '…'}</span>
          </>
        }
        title="Предложения улучшения"
        badges={
          <>
            <Badge variant="accent">предложений: {proposals.length}</Badge>
            {pendingCount > 0 ? (
              <Badge variant="warning" glyph="waiting">
                ждут решения: {pendingCount}
              </Badge>
            ) : null}
          </>
        }
        meta={
          <>
            <span>
              Предложения COO по находкам проекта: доказательства, триаж и перевод в задачу.
            </span>
            {acceptedCount > 0 ? (
              <span className="bd-mono">готовы к задаче: {acceptedCount}</span>
            ) : null}
          </>
        }
        actions={
          <>
            <Link
              className="bd-button bd-button--ghost bd-button--sm"
              data-testid="improvements-coo-link"
              title="Метрики и находки COO"
              to={cooPath}
            >
              <Glyph name="chart" size="sm" />
              Метрики COO
            </Link>
            <Button
              variant="secondary"
              size="sm"
              loading={items.loading && items.data !== null}
              data-testid="improvements-reload"
              onClick={() => void items.reload()}
            >
              Обновить
            </Button>
          </>
        }
      />

      {!canRead ? (
        <SurfaceForbidden title="Нет доступа к предложениям" permission="imp.read">
          Чтение предложений улучшения в этой роли недоступно.
        </SurfaceForbidden>
      ) : null}

      {stream.error ? (
        <SurfaceError
          title="Поток событий недоступен"
          message={stream.error}
          onRetry={() => void items.reload()}
        />
      ) : null}

      {items.error ? (
        <SurfaceError
          title="Не удалось загрузить предложения"
          message={items.error}
          onRetry={() => void items.reload()}
        />
      ) : null}

      {firstLoad ? <SurfaceLoading label="Загрузка предложений…" variant="rows" /> : null}

      {canRead ? (
        <>
          <div className="imp-toolbar bd-glass-subtle">
            <div className="imp-toolbar__control">
              <label className="imp-toolbar__label" htmlFor="improvement-status">
                Статус
              </label>
              <select
                id="improvement-status"
                className="bd-field__control imp-toolbar__select"
                value={status}
                onChange={(event) => {
                  setStatus(event.target.value as ImprovementStatus | '');
                  setOffset(0);
                }}
              >
                <option value="">Все статусы</option>
                {STATUS_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </div>
            <span className="imp-toolbar__summary bd-mono bd-num">
              {status
                ? `фильтр: ${IMPROVEMENT_STATUS_LABELS[status]}`
                : `показано: ${proposals.length}`}
            </span>
          </div>

          {proposals.length === 0 && !items.loading ? (
            <SurfaceEmpty
              glyph="spark"
              title="Предложений улучшения нет"
              action={
                <Link className="bd-button bd-button--secondary bd-button--sm" to={cooPath}>
                  <Glyph name="chart" size="sm" />
                  Открыть метрики COO
                </Link>
              }
            >
              Предложения появятся здесь, как только COO оформит их по находкам анализа.
            </SurfaceEmpty>
          ) : null}

          {proposals.length > 0 ? (
            <>
              <div className="imp-table">
                <div className="imp-table__head" aria-hidden="true">
                  <span>Предложение</span>
                  <span>Статус</span>
                  <span>Приоритет</span>
                  <span>Находки</span>
                  <span>Создано</span>
                </div>
                <ul className="imp-list" data-testid="improvements-list">
                  {proposals.map((item) => {
                    const waitingTriage = item.status === 'proposed';
                    return (
                      <li
                        key={item.id}
                        className={`imp-row${waitingTriage ? ' imp-row--waiting' : ''}`}
                      >
                        <Link
                          className="imp-row__link"
                          to={improvementPath(workspaceId, projectId, item.id)}
                          data-testid={`improvement-item-${item.id}`}
                        >
                          <div className="imp-row__main">
                            <div className="imp-row__title-line">
                              <span className="imp-row__title">{item.title}</span>
                              {item.result_task_id ? (
                                <Badge variant="accent" glyph="board">
                                  задача
                                </Badge>
                              ) : null}
                            </div>
                            {item.summary ? (
                              <span className="imp-row__summary">{item.summary}</span>
                            ) : null}
                          </div>

                          <div className="imp-row__status">
                            {waitingTriage ? (
                              <Badge variant="warning" glyph="waiting">
                                {IMPROVEMENT_STATUS_LABELS[item.status]}
                              </Badge>
                            ) : (
                              <StatusGlyph
                                status={item.status}
                                label={IMPROVEMENT_STATUS_LABELS[item.status]}
                              />
                            )}
                          </div>

                          <div className="imp-row__severity">
                            <Badge
                              variant={severityVariant(item.severity)}
                              glyph={severityGlyph(item.severity)}
                            >
                              {COO_SEVERITY_LABELS[item.severity]}
                            </Badge>
                          </div>

                          <div className="imp-row__findings bd-mono bd-num">
                            находок: {item.findings_count}
                          </div>

                          <div className="imp-row__date">
                            <span className="bd-mono" title={formatDateTime(item.created_at)}>
                              {formatRelative(item.created_at)}
                            </span>
                            <Glyph name="arrow" size="sm" className="imp-row__arrow" />
                          </div>
                        </Link>
                      </li>
                    );
                  })}
                </ul>
              </div>
              <div className="bd-row" data-testid="improvements-pagination">
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={offset === 0}
                  onClick={() => setOffset((current) => Math.max(0, current - PAGE_SIZE))}
                >
                  Предыдущая
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={proposals.length < PAGE_SIZE}
                  onClick={() => setOffset((current) => current + PAGE_SIZE)}
                >
                  Следующая
                </Button>
              </div>
            </>
          ) : null}
        </>
      ) : null}
    </div>
  );
}

/** Глиф уровня серьёзности предложения. */
function severityGlyph(severity: CooSeverity): GlyphName {
  if (severity === 'critical') return 'error';
  if (severity === 'warning') return 'warning';
  return 'info';
}

/** Вариант метки серьёзности предложения. */
function severityVariant(severity: CooSeverity): 'danger' | 'warning' | 'neutral' {
  if (severity === 'critical') return 'danger';
  if (severity === 'warning') return 'warning';
  return 'neutral';
}
