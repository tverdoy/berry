import { useCallback, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';

import { errorMessage } from '../../api/client';
import type { ImprovementCard, ImprovementDecision, SurfaceStreamEvent } from '../../api/types';
import {
  COO_FINDING_KIND_LABELS,
  COO_SEVERITY_LABELS,
  COO_SUBJECT_TYPE_LABELS,
  IMPROVEMENT_STATUS_LABELS,
} from '../../api/types';
import { formatDateTime } from '../../app/format';
import { canReadImprovements, canTriageImprovements } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Alert, Badge, Button, Card, Table, TextField } from '../../design/components';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useSurfaceStream } from '../use-surface-stream';
import type { SurfaceComponentProps } from '../registry';
import { getImprovement, decideImprovement, convertImprovement } from './api';
import {
  canConvertImprovement,
  canDecideImprovement,
  evidenceRows,
  taskPath,
} from './improvements-model';
import './improvements.css';

/**
 * Карточка предложения улучшения: доказательства, находки и решение участника (D7, D8, D9).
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
      <div className="page" data-testid="improvement-surface">
        <Alert variant="warning" title="Предложение не указано" role="alert">
          В адресе поверхности нет идентификатора предложения.
        </Alert>
      </div>
    );
  }

  if (!canRead) {
    return (
      <div className="page" data-testid="improvement-surface">
        <SurfaceForbidden title="Нет доступа к предложению" permission="imp.read">
          Чтение предложения улучшения в этой роли недоступно.
        </SurfaceForbidden>
      </div>
    );
  }

  if (card.error) {
    return (
      <div className="page" data-testid="improvement-surface">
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
      <div className="page" data-testid="improvement-surface">
        <SurfaceLoading label="Загрузка предложения…" />
      </div>
    );
  }

  if (!improvement) {
    return (
      <div className="page" data-testid="improvement-surface">
        <SurfaceEmpty title="Предложение не найдено">
          Предложение удалено или принадлежит другому проекту.
        </SurfaceEmpty>
      </div>
    );
  }

  const canDecide = canTriage && canDecideImprovement(improvement.status);
  const canConvert = canTriage && canConvertImprovement(improvement.status);
  // Workspace и проект берутся из карточки: предложение живёт в своём проекте.
  const cardWorkspace = improvement.workspace_id || workspaceId;
  const cardProject = improvement.project_id || projectId;

  return (
    <div className="page" data-testid="improvement-surface">
      <header className="page__header">
        <div className="page__title-row">
          <h1>{improvement.title}</h1>
          <div className="bd-row bd-row--tight">
            <span data-testid="improvement-status" data-status={improvement.status}>
              <Badge variant={statusVariant(improvement.status)}>
                {IMPROVEMENT_STATUS_LABELS[improvement.status]}
              </Badge>
            </span>
            <Badge>{COO_SEVERITY_LABELS[improvement.severity]}</Badge>
            <Badge>находок: {improvement.finding_ids.length}</Badge>
          </div>
        </div>
        <p className="page__subtitle">{improvement.summary}</p>
      </header>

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

      <div className="imp-stack">
        <Card title="Проблема">
          <p className="imp-evidence">{improvement.problem}</p>
          <div className="imp-card-row">
            <span className="imp-card-note">создано: {formatDateTime(improvement.created_at)}</span>
            {improvement.task_id ? (
              <Link
                className="imp-card-note"
                to={taskPath(cardWorkspace, cardProject, improvement.task_id)}
              >
                задача-источник
              </Link>
            ) : null}
            {improvement.result_task_id ? (
              <Link
                className="imp-card-note"
                data-testid="improvement-task-link"
                to={taskPath(cardWorkspace, cardProject, improvement.result_task_id)}
              >
                созданная задача
              </Link>
            ) : null}
          </div>
        </Card>

        <Card title="Доказательства" description="Числа из системы: окно, метрики и находки.">
          {evidence.length === 0 ? (
            <SurfaceEmpty title="Доказательств нет">
              Предложение сохранено без доказательств: система не собрала числа по его находкам.
            </SurfaceEmpty>
          ) : (
            <Table headers={['Показатель', 'Значение']} caption="Доказательства предложения">
              {evidence.map((row) => (
                <tr key={`${row.label}:${row.value}`} data-testid="improvement-evidence-row">
                  <td>{row.label}</td>
                  <td>{row.value}</td>
                </tr>
              ))}
            </Table>
          )}
        </Card>

        <Card title="Находки" description="Находки, по которым оформлено предложение.">
          {findings.length === 0 ? (
            <SurfaceEmpty title="Находок нет">
              В карточке нет находок: предложение ссылается на них по идентификаторам.
            </SurfaceEmpty>
          ) : (
            <Table headers={['Вид', 'Серьёзность', 'Объект', 'Метрика', 'Обнаружена']}>
              {findings.map((finding) => (
                <tr key={finding.id} data-testid="improvement-finding-row">
                  <td>
                    {COO_FINDING_KIND_LABELS[finding.kind] ?? finding.kind}
                    {finding.tentative ? (
                      <span data-testid="improvement-finding-tentative">
                        <Badge variant="warning">предварительно</Badge>
                      </span>
                    ) : null}
                  </td>
                  <td>{COO_SEVERITY_LABELS[finding.severity]}</td>
                  <td>
                    {COO_SUBJECT_TYPE_LABELS[finding.subject_type] ?? finding.subject_type}
                    {finding.subject_id ? (
                      <span className="imp-card-note"> {finding.subject_id}</span>
                    ) : null}
                  </td>
                  <td>{finding.metric_key ?? '—'}</td>
                  <td>{formatDateTime(finding.detected_at)}</td>
                </tr>
              ))}
            </Table>
          )}
        </Card>

        {improvement.decided_at ? (
          <Card title="Решение" description="Решение участника и его комментарий.">
            <div className="imp-card-row">
              <Badge
                variant={improvement.status === 'rejected' ? 'warning' : 'success'}
                data-testid="improvement-decided"
              >
                {IMPROVEMENT_STATUS_LABELS[improvement.status]}
              </Badge>
              <span className="imp-card-note">{formatDateTime(improvement.decided_at)}</span>
            </div>
            {improvement.decision_comment ? (
              <p className="imp-evidence" data-testid="improvement-decision-comment">
                {improvement.decision_comment}
              </p>
            ) : null}
          </Card>
        ) : null}

        {canDecide ? (
          <Card title="Решение по предложению" description="Принять или отклонить с комментарием.">
            <div className="imp-decision">
              <TextField
                id="improvement-comment"
                label="Комментарий решения"
                value={comment}
                onChange={setComment}
                hint="Комментарий сохраняется в карточке предложения."
              />
              <div className="bd-row">
                <Button
                  variant="primary"
                  loading={busy}
                  data-testid="improvement-accept"
                  onClick={() => void handleDecision('accepted')}
                >
                  Принять
                </Button>
                <Button
                  variant="secondary"
                  loading={busy}
                  data-testid="improvement-reject"
                  onClick={() => void handleDecision('rejected')}
                >
                  Отклонить
                </Button>
              </div>
            </div>
          </Card>
        ) : null}

        {canConvert ? (
          <Card
            title="Превратить в задачу"
            description="Задача появится на доске проекта со ссылкой на предложение."
          >
            <Button
              variant="primary"
              loading={busy}
              data-testid="improvement-convert"
              onClick={() => void handleConvert()}
            >
              Превратить в задачу
            </Button>
          </Card>
        ) : null}
      </div>
    </div>
  );
}

/** Оттенок метки статуса предложения: решение видно по форме и подписи. */
function statusVariant(
  status: ImprovementCard['status'],
): 'neutral' | 'accent' | 'success' | 'warning' {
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
