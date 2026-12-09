import { useState } from 'react';
import { Link } from 'react-router-dom';

import type { ApprovalQueueItem } from '../../api/types';
import { formatDateTime, formatRelative } from '../../app/format';
import { Badge, Button, Glyph, TextField } from '../../design/components';
import { APPROVAL_STATUS_LABELS, approvalKindLabel } from './labels';

export interface ApprovalQueueCardProps {
  approval: ApprovalQueueItem;
  workspaceId: string;
  /** Проект текущей оболочки: запасной адрес, если у подтверждения нет проекта. */
  fallbackProjectId: string;
  /** Право `approval.decide`: без него кнопки решения не показываются. */
  canDecide: boolean;
  onDecide: (approvalId: string, decision: 'approve' | 'deny', comment: string) => Promise<void>;
}

/**
 * Запись очереди подтверждений: вид, запрос, срок и решение участника (D7).
 *
 * Решение уходит в API и ждёт подтверждения сервером: оптимистичной отметки
 * «approved» здесь нет, очередь обновляется по потоку событий.
 */
export function ApprovalQueueCard({
  approval,
  workspaceId,
  fallbackProjectId,
  canDecide,
  onDecide,
}: ApprovalQueueCardProps) {
  const [comment, setComment] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const projectId = approval.project_id || fallbackProjectId;
  const taskPath =
    projectId && approval.task_id
      ? `/workspaces/${workspaceId}/projects/${projectId}/tasks/${approval.task_id}`
      : '';

  const formattedArgs = formatArguments(approval.arguments);

  const decide = async (decision: 'approve' | 'deny'): Promise<void> => {
    setBusy(true);
    setError(null);
    try {
      await onDecide(approval.id, decision, comment.trim());
      setComment('');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Решение не отправлено.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <li
      className="hq-item bd-dither-shadow"
      data-testid="queue-approval"
      data-approval-id={approval.id}
      data-kind={approval.kind}
    >
      <header className="hq-item__head">
        <div className="hq-item__identity">
          <Badge
            variant={
              approval.status === 'expired'
                ? 'warning'
                : approval.status === 'cancelled'
                  ? 'neutral'
                  : approval.status === 'denied'
                    ? 'danger'
                    : approval.status === 'approved'
                      ? 'success'
                      : 'warning'
            }
            glyph={
              approval.status === 'expired'
                ? 'clock'
                : approval.status === 'cancelled'
                  ? 'cancelled'
                  : 'approval'
            }
          >
            {approvalKindLabel(approval.kind)} ·{' '}
            {APPROVAL_STATUS_LABELS[approval.status] ?? approval.status}
          </Badge>
          {approval.task_id ? (
            <span className="hq-item__id bd-mono" title={approval.task_id}>
              #{approval.task_id.slice(0, 8)}
            </span>
          ) : null}
          {approval.requested_at ? (
            <span className="hq-item__asked" title={formatDateTime(approval.requested_at)}>
              {formatRelative(approval.requested_at)}
            </span>
          ) : null}
        </div>
        <div className="hq-item__meta">
          <span className="hq-item__deadline" title={formatDateTime(approval.expires_at)}>
            <Glyph name="clock" size="sm" />
            <span>
              срок <span className="bd-mono bd-num">{formatDateTime(approval.expires_at)}</span>
            </span>
          </span>
          {taskPath ? (
            <Link className="hq-item__link" to={taskPath} data-testid="queue-approval-task-link">
              <Glyph name="board" size="sm" />
              <span>Открыть задачу</span>
              <Glyph name="arrow" size="sm" />
            </Link>
          ) : null}
        </div>
      </header>

      <p className="hq-item__text" data-testid="queue-approval-summary">
        {approval.summary ?? approval.tool_name ?? 'Запрос без описания'}
      </p>

      {approval.tool_name || approval.plan_version_id ? (
        <div className="hq-item__facts">
          {approval.tool_name ? (
            <span className="hq-item__fact">
              <Glyph name="terminal" size="sm" />
              <span>тулз:</span>
              <code className="bd-mono">{approval.tool_name}</code>
            </span>
          ) : null}
          {approval.plan_version_id ? (
            <span className="hq-item__fact">
              <Glyph name="graph" size="sm" />
              <span>версия плана:</span>
              <code className="bd-mono" title={approval.plan_version_id}>
                {approval.plan_version_id.slice(0, 8)}
              </code>
            </span>
          ) : null}
        </div>
      ) : null}

      {formattedArgs ? (
        <div className="hq-item__context">
          <span className="hq-item__context-label">Аргументы вызова</span>
          <pre className="hq-item__context-body bd-mono">{formattedArgs}</pre>
        </div>
      ) : null}

      {canDecide ? (
        <div className="hq-item__answer">
          <div className="hq-item__decision-row">
            <TextField
              id={`queue-comment-${approval.id}`}
              label="Комментарий"
              value={comment}
              onChange={setComment}
              placeholder="Необязательно: причина решения"
            />
            <div className="hq-item__decision-actions">
              <Button
                variant="primary"
                loading={busy}
                data-testid="queue-approval-approve"
                onClick={() => void decide('approve')}
              >
                Подтвердить
              </Button>
              <Button
                variant="danger"
                loading={busy}
                data-testid="queue-approval-deny"
                onClick={() => void decide('deny')}
              >
                Отклонить
              </Button>
            </div>
          </div>
          {error ? (
            <p className="bd-field__error" data-testid="queue-decide-error">
              {error}
            </p>
          ) : null}
        </div>
      ) : (
        <p className="hq-item__readonly">
          <Glyph name="lock" size="sm" />
          <span>Решить запрос подтверждения могут owner и admin.</span>
        </p>
      )}
    </li>
  );
}

/** Форматирует аргументы вызова тулза для моноширинного блока контекста. */
function formatArguments(args: Record<string, unknown> | string | null): string | null {
  if (args === null) {
    return null;
  }
  if (typeof args === 'string') {
    const trimmed = args.trim();
    return trimmed.length > 0 ? trimmed : null;
  }
  if (Object.keys(args).length === 0) {
    return null;
  }
  try {
    return JSON.stringify(args, null, 2);
  } catch {
    return null;
  }
}
