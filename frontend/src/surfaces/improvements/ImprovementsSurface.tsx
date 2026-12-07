import { useCallback, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import type { ImprovementStatus, ImprovementSummary, SurfaceStreamEvent } from '../../api/types';
import { COO_SEVERITY_LABELS, IMPROVEMENT_STATUS_LABELS } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { canReadImprovements } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Badge, Button, SelectField } from '../../design/components';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useSurfaceStream } from '../use-surface-stream';
import { listImprovements } from './api';
import { improvementPath } from './improvements-model';
import './improvements.css';

/**
 * Список предложений улучшения проекта (D7, D15).
 *
 * Список показывает название, сводку, статус, серьёзность и число находок.
 * Карточка предложения открывается по адресу: решение по предложению принимает
 * участник с правом `imp.triage`.
 *
 * Чтение доступно участникам workspace (право `imp.read`); решение о доступе
 * принимает backend, поэтому UI только скрывает недоступное.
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

  const [status, setStatus] = useState<ImprovementStatus | ''>('');

  const items = useResource<ImprovementSummary[]>(
    () =>
      canRead ? listImprovements(projectId, { status }) : Promise.resolve<ImprovementSummary[]>([]),
    [projectId, status, canRead],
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

  const proposals = items.data ?? [];

  return (
    <div className="page" data-testid="improvements-surface">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Предложения улучшения</h1>
          <div className="bd-row bd-row--tight">
            <Badge variant="accent">предложений: {proposals.length}</Badge>
            <Link
              className="bd-button bd-button--ghost bd-button--sm"
              data-testid="improvements-coo-link"
              to={`/workspaces/${workspaceId}/projects/${projectId}/coo`}
            >
              Метрики и находки
            </Link>
            <Button
              variant="ghost"
              size="sm"
              loading={items.loading}
              data-testid="improvements-reload"
              onClick={() => void items.reload()}
            >
              Обновить
            </Button>
          </div>
        </div>
        <p className="page__subtitle">
          Предложения COO по находкам проекта: доказательства, решение участника и превращение
          принятого предложения в задачу доски.
        </p>
      </header>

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

      {items.loading && !items.data ? <SurfaceLoading label="Загрузка предложений…" /> : null}

      {canRead ? (
        <>
          <div className="imp-filters">
            <SelectField
              id="improvement-status"
              label="Статус"
              value={status}
              onChange={(value) => setStatus(value as ImprovementStatus | '')}
              options={STATUS_OPTIONS}
              placeholder="Все статусы"
            />
          </div>

          {proposals.length === 0 && !items.loading ? (
            <SurfaceEmpty title="Предложений улучшения нет">
              Предложения появятся здесь, как только COO оформит их по находкам анализа.
            </SurfaceEmpty>
          ) : (
            <ul className="imp-list" data-testid="improvements-list">
              {proposals.map((item) => (
                <li key={item.id}>
                  <Link
                    className="imp-card"
                    to={improvementPath(workspaceId, projectId, item.id)}
                    data-testid={`improvement-item-${item.id}`}
                  >
                    <span className="imp-card-title">{item.title}</span>
                    <span className="imp-card-summary">{item.summary}</span>
                    <span className="imp-card-row">
                      <Badge variant={statusVariant(item.status)}>
                        {IMPROVEMENT_STATUS_LABELS[item.status]}
                      </Badge>
                      <Badge>{COO_SEVERITY_LABELS[item.severity]}</Badge>
                      <Badge>находок: {item.findings_count}</Badge>
                    </span>
                    <span className="imp-card-note">
                      создано: {formatDateTime(item.created_at)}
                    </span>
                  </Link>
                </li>
              ))}
            </ul>
          )}
        </>
      ) : null}
    </div>
  );
}

/** Оттенок метки статуса предложения: решение видно по форме и подписи. */
function statusVariant(status: ImprovementStatus): 'neutral' | 'accent' | 'success' | 'warning' {
  switch (status) {
    case 'accepted':
      return 'success';
    case 'rejected':
      return 'warning';
    case 'converted':
      return 'accent';
    default:
      return 'neutral';
  }
}
