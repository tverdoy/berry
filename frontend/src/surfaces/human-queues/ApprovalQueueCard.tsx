import { useState } from 'react';
import { Link } from 'react-router-dom';

import type { ApprovalQueueItem } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { Badge, Button, StatusLabel, TextField } from '../../design/components';
import { APPROVAL_STATUS_LABELS, APPROVAL_STATUS_TONES, approvalKindLabel } from './labels';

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
      className="hq-item"
      data-testid="queue-approval"
      data-approval-id={approval.id}
      data-kind={approval.kind}
    >
      <div className="hq-item__head">
        <Badge variant="accent">{approvalKindLabel(approval.kind)}</Badge>
        <span className="hq-item__deadline">срок {formatDateTime(approval.expires_at)}</span>
      </div>
      <p className="hq-item__text" data-testid="queue-approval-summary">
        {approval.summary ?? approval.tool_name ?? 'Запрос без описания'}
      </p>
      {approval.tool_name ? <p className="hq-item__context">тулз: {approval.tool_name}</p> : null}
      <p className="hq-item__status">
        <StatusLabel
          tone={APPROVAL_STATUS_TONES[approval.status] ?? 'neutral'}
          label={APPROVAL_STATUS_LABELS[approval.status] ?? approval.status}
        />
      </p>
      {taskPath ? (
        <Link className="hq-item__link" to={taskPath} data-testid="queue-approval-task-link">
          Открыть задачу
        </Link>
      ) : null}

      {canDecide ? (
        <div className="hq-item__answer">
          <TextField
            id={`queue-comment-${approval.id}`}
            label="Комментарий"
            value={comment}
            onChange={setComment}
            placeholder="Необязательно: причина решения"
          />
          {error ? (
            <p className="bd-field__error" data-testid="queue-decide-error">
              {error}
            </p>
          ) : null}
          <div className="bd-row bd-row--tight">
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
      ) : null}
    </li>
  );
}
