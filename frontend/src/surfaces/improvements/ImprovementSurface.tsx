import { useCallback, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';

import { errorMessage } from '../../api/client';
import type {
  CooMetricKey,
  CooSeverity,
  ImprovementCard,
  ImprovementDecision,
  ImprovementStatus,
  SurfaceStreamEvent,
} from '../../api/types';
import {
  COO_FINDING_KIND_LABELS,
  COO_METRIC_LABELS,
  COO_SEVERITY_LABELS,
  COO_SUBJECT_TYPE_LABELS,
  IMPROVEMENT_STATUS_LABELS,
} from '../../api/types';
import { formatCost, formatDateTime, formatDuration, formatRelative } from '../../app/format';
import { canReadImprovements, canTriageImprovements } from '../../app/permissions';
import { useProject } from '../../app/use-project';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  Card,
  Glyph,
  StatusGlyph,
  SurfaceHeader,
  TextField,
} from '../../design/components';
import type { GlyphName } from '../../design/glyphs';
import { statusGlyph } from '../../design/status';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useSurfaceStream } from '../use-surface-stream';
import type { SurfaceComponentProps } from '../registry';
import { convertImprovement, decideImprovement, getImprovement } from './api';
import {
  canConvertImprovement,
  canDecideImprovement,
  evidenceRows,
  taskPath,
} from './improvements-model';
import './improvements.css';

/**
 * Карточка предложения улучшения: доказательства, находки и панель триажа (D7, D8, D9).
 *
 * Участник с правом `imp.triage` принимает или отклоняет предложение с комментарием,
 * а принятое предложение превращает в задачу доски: после создания задачи открывается
 * её поверхность.
 *
 * Решение принимается один раз, поэтому у решённого предложения кнопок решения нет,
 * а у принятого — кнопка превращения в задачу.
 */

/** События потока, меняющие карточку предложения (D16). */
const IMP_EVENT_TYPES = new Set(['imp.decided', 'imp.converted', 'imp.created']);

export function ImprovementSurface({ params }: SurfaceComponentProps) {
  const impId = params.impId ?? '';
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();
  const navigate = useNavigate();
  const role = useWorkspaceRole(workspaceId);
  const canRead = canReadImprovements(role);
  const canTriage = canTriageImprovements(role);
  const project = useProject(workspaceId, projectId);

  const [comment, setComment] = useState('');
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const card = useResource<ImprovementCard>(
    () => (canRead && impId ? getImprovement(impId) : Promise.resolve(emptyCard())),
    [impId, canRead],
  );

  const handleEvent = useCallback(
    (event: SurfaceStreamEvent) => {
      if (IMP_EVENT_TYPES.has(event.type)) {
        void card.reload();
      }
    },
    [card],
  );

  const stream = useSurfaceStream({
    workspaceId,
    projectId,
    onEvent: handleEvent,
    onGap: () => void card.reload(),
  });

  const improvement = card.data;
  const evidence = improvement ? evidenceRows(improvement.evidence) : [];
  const findings = improvement?.findings ?? [];
  const listPath = `/workspaces/${workspaceId}/projects/${projectId}/improvements`;

  /** Решение участника: принять или отклонить с комментарием (D8). */
  const handleDecision = async (decision: ImprovementDecision): Promise<void> => {
    setBusy(true);
    try {
      await decideImprovement(impId, decision, comment.trim() ? comment.trim() : null);
      setComment('');
      setActionError(null);
      await card.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  };

  /** Превращение принятого предложения в задачу и переход к ней (D9). */
  const handleConvert = async (): Promise<void> => {
    setBusy(true);
    try {
      const updated = await convertImprovement(impId);
      setActionError(null);
      const taskId = updated.result_task_id;
      if (taskId) {
        navigate(
          taskPath(updated.workspace_id || workspaceId, updated.project_id || projectId, taskId),
        );
        return;
      }
      await card.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  };

  if (!impId) {
    return (
      <div className="page imp-detail-page" data-testid="improvement-surface">
        <Alert variant="warning" title="Предложение не указано" role="alert">
          В адресе поверхности нет идентификатора предложения.
        </Alert>
      </div>
    );
  }

  if (!canRead) {
    return (
      <div className="page imp-detail-page" data-testid="improvement-surface">
        <SurfaceForbidden title="Нет доступа к предложению" permission="imp.read">
          Чтение предложения улучшения в этой роли недоступно.
        </SurfaceForbidden>
      </div>
    );
  }

  if (card.error) {
    return (
      <div className="page imp-detail-page" data-testid="improvement-surface">
        <SurfaceError
          title="Не удалось загрузить предложение"
          message={card.error}
          onRetry={() => void card.reload()}
        />
      </div>
    );
  }

  if (card.loading && !improvement) {
    return (
      <div className="page imp-detail-page" data-testid="improvement-surface">
        <SurfaceLoading label="Загрузка предложения…" variant="lines" />
      </div>
    );
  }

  if (!improvement) {
    return (
      <div className="page imp-detail-page" data-testid="improvement-surface">
        <SurfaceEmpty
          glyph="search"
          title="Предложение не найдено"
          action={
            <Link className="bd-button bd-button--secondary bd-button--sm" to={listPath}>
              К списку улучшений
            </Link>
          }
        >
          Предложение удалено или принадлежит другому проекту.
        </SurfaceEmpty>
      </div>
    );
  }

  const canDecide = canTriage && canDecideImprovement(improvement.status);
  const canConvert = canTriage && canConvertImprovement(improvement.status);
  const waitingTriage = improvement.status === 'proposed';
  // Workspace и проект берутся из карточки: предложение живёт в своём проекте.
  const cardWorkspace = improvement.workspace_id || workspaceId;
  const cardProject = improvement.project_id || projectId;

  return (
    <div className="page imp-detail-page" data-testid="improvement-surface">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="spark" size="sm" />
            <span>Улучшение</span>
            <span className="bd-surface-header__context">
              <Link to={listPath}>Улучшения</Link> /{' '}
              <span className="bd-mono">#{improvement.id.slice(0, 8)}</span>
            </span>
          </>
        }
        title={improvement.title}
        badges={
          <>
            <span data-testid="improvement-status" data-status={improvement.status}>
              {waitingTriage ? (
                <Badge variant="warning" glyph="waiting">
                  {IMPROVEMENT_STATUS_LABELS[improvement.status]}
                </Badge>
              ) : (
                <Badge
                  variant={statusBadgeVariant(improvement.status)}
                  glyph={statusGlyph(improvement.status)}
                >
                  {IMPROVEMENT_STATUS_LABELS[improvement.status]}
                </Badge>
              )}
            </span>
            <Badge
              variant={severityVariant(improvement.severity)}
              glyph={severityGlyph(improvement.severity)}
            >
              {COO_SEVERITY_LABELS[improvement.severity]}
            </Badge>
            <Badge variant="accent">находок: {improvement.finding_ids.length}</Badge>
            {improvement.category ? <Badge variant="neutral">{improvement.category}</Badge> : null}
            {improvement.impact_status ? (
              <Badge
                variant={
                  improvement.impact_status === 'improved'
                    ? 'success'
                    : improvement.impact_status === 'regressed'
                      ? 'danger'
                      : 'neutral'
                }
              >
                эффект: {improvement.impact_status}
              </Badge>
            ) : null}
          </>
        }
        meta={
          <>
            {project?.name ? <span>{project.name}</span> : null}
            <span title={formatDateTime(improvement.created_at)}>
              создано {formatRelative(improvement.created_at)}
            </span>
            {improvement.decided_at ? (
              <span title={formatDateTime(improvement.decided_at)}>
                решено {formatRelative(improvement.decided_at)}
              </span>
            ) : null}
          </>
        }
      />

      {improvement.summary ? <p className="imp-brief">{improvement.summary}</p> : null}

      {stream.error ? (
        <SurfaceError
          title="Поток событий недоступен"
          message={stream.error}
          onRetry={() => void card.reload()}
        />
      ) : null}

      {actionError ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          <span data-testid="improvement-action-error">{actionError}</span>
        </Alert>
      ) : null}

      <div className="imp-layout">
        <div className="imp-stack">
          <Card title="Проблема">
            <p className="imp-problem">{improvement.problem}</p>
            {improvement.proposed_change ? (
              <div data-testid="improvement-proposed-change">
                <strong>Предлагаемое изменение:</strong>
                <p className="imp-problem">{improvement.proposed_change}</p>
              </div>
            ) : null}
            {improvement.task_id ? (
              <div className="imp-source-row">
                <Glyph name="board" size="sm" />
                <Link
                  className="imp-source-link"
                  to={taskPath(cardWorkspace, cardProject, improvement.task_id)}
                >
                  Задача-источник{' '}
                  <span className="bd-mono">#{improvement.task_id.slice(0, 8)}</span>
                </Link>
              </div>
            ) : null}
          </Card>

          <Card
            title="Доказательства"
            description="Числа из системы: окно анализа, позиция проекции, метрики и находки."
          >
            {evidence.length === 0 ? (
              <SurfaceEmpty glyph="chart" title="Доказательств нет">
                Предложение сохранено без доказательств: система не собрала числа по его находкам.
              </SurfaceEmpty>
            ) : (
              <dl className="imp-evidence-list">
                {evidence.map((row) => (
                  <div
                    key={`${row.label}:${row.value}`}
                    className="imp-evidence-row"
                    data-testid="improvement-evidence-row"
                  >
                    <dt className="imp-evidence-row__label">{row.label}</dt>
                    <dd className="imp-evidence-row__value bd-mono bd-num">{row.value}</dd>
                  </div>
                ))}
              </dl>
            )}
          </Card>

          <Card
            title="Находки"
            description="Находки правил детекции, по которым оформлено предложение."
          >
            {findings.length === 0 ? (
              <SurfaceEmpty glyph="search" title="Находок нет">
                В карточке нет находок: предложение ссылается на них по идентификаторам.
              </SurfaceEmpty>
            ) : (
              <ul className="imp-findings-list">
                {findings.map((finding) => {
                  const sevGlyph = severityGlyph(finding.severity);
                  const findingTaskUrl = finding.task_id
                    ? taskPath(cardWorkspace, cardProject, finding.task_id)
                    : null;
                  const observed = formatFindingMetric(
                    finding.observed_value,
                    finding.metric_key,
                    finding.kind,
                  );
                  const threshold = formatFindingMetric(
                    finding.threshold,
                    finding.metric_key,
                    finding.kind,
                  );
                  const baseline = formatFindingMetric(
                    finding.baseline_value,
                    finding.metric_key,
                    finding.kind,
                  );

                  return (
                    <li
                      key={finding.id}
                      className={`imp-finding imp-finding--${finding.severity}`}
                      data-testid="improvement-finding-row"
                    >
                      <span className="imp-finding__rail" aria-hidden="true">
                        <Glyph name={sevGlyph} size="sm" />
                      </span>
                      <div className="imp-finding__body">
                        <div className="imp-finding__head">
                          <span className="imp-finding__kind">
                            {COO_FINDING_KIND_LABELS[finding.kind] ?? finding.kind}
                          </span>
                          <Badge variant={severityVariant(finding.severity)} glyph={sevGlyph}>
                            {COO_SEVERITY_LABELS[finding.severity]}
                          </Badge>
                          {finding.tentative ? (
                            <span data-testid="improvement-finding-tentative">
                              <Badge variant="warning" glyph="warning">
                                предварительно
                              </Badge>
                            </span>
                          ) : null}
                        </div>
                        <div className="imp-finding__meta bd-mono bd-num">
                          <span>
                            {COO_SUBJECT_TYPE_LABELS[finding.subject_type] ?? finding.subject_type}
                            {finding.subject_id ? (
                              findingTaskUrl ? (
                                <>
                                  {' '}
                                  <Link to={findingTaskUrl} title={finding.subject_id}>
                                    {finding.subject_id}
                                  </Link>
                                </>
                              ) : (
                                <> {finding.subject_id}</>
                              )
                            ) : null}
                          </span>
                          {finding.metric_key ? (
                            <span className="imp-finding__chip">
                              {COO_METRIC_LABELS[finding.metric_key as CooMetricKey] ??
                                finding.metric_key}
                            </span>
                          ) : null}
                          {observed ? (
                            <span className="imp-finding__chip">факт: {observed}</span>
                          ) : null}
                          {baseline ? (
                            <span className="imp-finding__chip">база: {baseline}</span>
                          ) : null}
                          {threshold ? (
                            <span className="imp-finding__chip">порог: {threshold}</span>
                          ) : null}
                          <span
                            className="imp-finding__date"
                            title={formatDateTime(finding.detected_at)}
                          >
                            {formatRelative(finding.detected_at)}
                          </span>
                        </div>
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
          </Card>

          {improvement.decided_at ? (
            <Card title="Решение" description="Итог триажа участника и сохранённый комментарий.">
              <div className="imp-decision-record">
                <span data-testid="improvement-decided">
                  <Badge
                    variant={improvement.status === 'rejected' ? 'danger' : 'success'}
                    glyph={improvement.status === 'rejected' ? 'error' : 'done'}
                  >
                    {IMPROVEMENT_STATUS_LABELS[improvement.status]}
                  </Badge>
                </span>
                <span className="imp-card-note bd-mono">
                  {formatDateTime(improvement.decided_at)}
                </span>
              </div>
              {improvement.decision_comment ? (
                <p className="imp-problem" data-testid="improvement-decision-comment">
                  {improvement.decision_comment}
                </p>
              ) : null}
            </Card>
          ) : null}
        </div>

        <aside className="imp-aside" aria-label="Триаж и сводка предложения">
          {canDecide ? (
            <section className="imp-triage imp-triage--waiting bd-dither-shadow">
              <div className="imp-triage__banner">
                <Glyph name="waiting" size="sm" />
                <span>Ждёт триажа</span>
              </div>
              <div className="imp-triage__body">
                <h2 className="imp-triage__title">Решение по предложению</h2>
                <p className="imp-triage__desc">
                  Примите или отклоните предложение с комментарием. Решение принимается один раз.
                </p>
                <div className="imp-decision">
                  <TextField
                    id="improvement-comment"
                    label="Комментарий решения"
                    value={comment}
                    onChange={setComment}
                    hint="Комментарий сохраняется в карточке предложения."
                  />
                  <div className="imp-decision__actions">
                    <Button
                      variant="primary"
                      size="sm"
                      loading={busy}
                      data-testid="improvement-accept"
                      onClick={() => void handleDecision('accepted')}
                    >
                      Принять
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      loading={busy}
                      data-testid="improvement-reject"
                      onClick={() => void handleDecision('rejected')}
                    >
                      Отклонить
                    </Button>
                  </div>
                </div>
              </div>
            </section>
          ) : null}

          {canConvert ? (
            <section className="imp-triage imp-triage--ready bd-dither-shadow">
              <div className="imp-triage__body">
                <h2 className="imp-triage__title">Превратить в задачу</h2>
                <p className="imp-triage__desc">
                  Задача появится на доске проекта со ссылкой на это предложение.
                </p>
                <Button
                  variant="primary"
                  size="sm"
                  fullWidth
                  loading={busy}
                  data-testid="improvement-convert"
                  onClick={() => void handleConvert()}
                >
                  Превратить в задачу
                </Button>
              </div>
            </section>
          ) : null}

          {improvement.result_task_id ? (
            <section className="imp-result-card">
              <div className="imp-inspector__label">Созданная задача</div>
              <p className="imp-triage__desc">
                Предложение переведено в задачу{' '}
                <span className="bd-mono">#{improvement.result_task_id.slice(0, 8)}</span> на доске
                проекта.
              </p>
              <Link
                className="imp-result-card__link"
                data-testid="improvement-task-link"
                to={taskPath(cardWorkspace, cardProject, improvement.result_task_id)}
              >
                <Glyph name="board" size="sm" />
                <span>Открыть созданную задачу</span>
                <Glyph name="arrow" size="sm" />
              </Link>
            </section>
          ) : null}

          <section className="imp-inspector">
            <div className="imp-inspector__block">
              <h2 className="imp-inspector__label">Статус</h2>
              <StatusGlyph
                status={waitingTriage ? 'waiting' : improvement.status}
                label={IMPROVEMENT_STATUS_LABELS[improvement.status]}
                size="md"
              />
            </div>

            <dl className="imp-facts">
              <div>
                <dt>Приоритет</dt>
                <dd>{COO_SEVERITY_LABELS[improvement.severity]}</dd>
              </div>
              <div>
                <dt>Находок</dt>
                <dd className="bd-num">{improvement.finding_ids.length}</dd>
              </div>
              <div>
                <dt>Создано</dt>
                <dd className="bd-mono">{formatDateTime(improvement.created_at)}</dd>
              </div>
              {improvement.decided_at ? (
                <div>
                  <dt>Решено</dt>
                  <dd className="bd-mono">{formatDateTime(improvement.decided_at)}</dd>
                </div>
              ) : null}
            </dl>

            <Link className="imp-inspector__back" to={listPath}>
              <Glyph name="spark" size="sm" />
              <span>Все предложения проекта</span>
              <Glyph name="arrow" size="sm" />
            </Link>
          </section>
        </aside>
      </div>
    </div>
  );
}

/** Вариант метки статуса предложения (кроме proposed, у которого сигнальный warning). */
function statusBadgeVariant(
  status: ImprovementStatus,
): 'neutral' | 'accent' | 'success' | 'danger' {
  switch (status) {
    case 'accepted':
      return 'success';
    case 'rejected':
      return 'danger';
    case 'converted':
      return 'accent';
    default:
      return 'neutral';
  }
}

/** Глиф уровня серьёзности предложения и находки. */
function severityGlyph(severity: CooSeverity): GlyphName {
  if (severity === 'critical') return 'error';
  if (severity === 'warning') return 'warning';
  return 'info';
}

/** Вариант метки серьёзности предложения и находки. */
function severityVariant(severity: CooSeverity): 'danger' | 'warning' | 'neutral' {
  if (severity === 'critical') return 'danger';
  if (severity === 'warning') return 'warning';
  return 'neutral';
}

/** Форматирует числовое доказательство находки по её метрике и виду (USD для стоимости). */
function formatFindingMetric(
  value: number | null,
  metricKey: string | null,
  kind?: string,
): string | null {
  if (value === null) {
    return null;
  }
  if (metricKey === 'rework_rate' || kind === 'rework_spike' || kind === 'failure_cluster') {
    const pct = value <= 1 ? value * 100 : value;
    return `${pct.toFixed(1).replace('.', ',')} %`;
  }
  if (metricKey === 'task_cost' || kind === 'cost_spike' || kind === 'cost_overrun') {
    return formatCost(value, 'USD') ?? `$${value.toFixed(2)}`;
  }
  if (
    metricKey === 'cycle_time' ||
    metricKey === 'step_cycle_time' ||
    metricKey === 'human_wait' ||
    kind === 'stuck'
  ) {
    return formatDuration(value * 1000) ?? String(value);
  }
  return String(value);
}

/** Пустая карточка: показывается, пока права не подтверждены. */
function emptyCard(): ImprovementCard {
  return {
    id: '',
    workspace_id: '',
    project_id: '',
    title: '',
    summary: '',
    problem: '',
    status: 'proposed',
    severity: 'info',
    finding_ids: [],
    evidence: {},
    task_id: null,
    result_task_id: null,
    created_by_user_id: null,
    decided_by: null,
    decided_at: null,
    decision_comment: null,
    created_at: '',
    updated_at: '',
    findings: [],
  };
}
