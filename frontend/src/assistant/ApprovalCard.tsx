import { useState } from 'react';

import { APPROVAL_STATUS_LABELS } from '../api/types';
import { formatDateTime } from '../app/format';
import { Alert, Badge, Button, Glyph } from '../design/components';
import type { BadgeVariant } from '../design/components';
import type { ApprovalView } from './views';

const STATUS_VARIANTS: Record<ApprovalView['status'], BadgeVariant> = {
  pending: 'warning',
  approved: 'success',
  denied: 'danger',
  expired: 'neutral',
  cancelled: 'neutral',
};

export interface ApprovalCardProps {
  approval: ApprovalView;
  /** Право решения есть только у owner и admin (D13). */
  canDecide: boolean;
  /** Решение отправлено: итоговый статус придёт событием потока. */
  submitted: boolean;
  busy: boolean;
  onDecide: (decision: 'approve' | 'deny', comment: string) => Promise<void>;
}

/**
 * Карточка запроса подтверждения опасного вызова.
 *
 * Кнопки решения видны только пользователям с правом решения: остальные видят
 * карточку и статус ожидания, но не могут подтвердить или отклонить вызов.
 */
export function ApprovalCard({
  approval,
  canDecide,
  submitted,
  busy,
  onDecide,
}: ApprovalCardProps) {
  const [comment, setComment] = useState('');
  const isPending = approval.status === 'pending';
  const commentId = 'approval-comment-' + approval.id;

  const handleDecision = async (decision: 'approve' | 'deny'): Promise<void> => {
    await onDecide(decision, comment);
    setComment('');
  };

  return (
    <section
      className={`assistant-approval${isPending ? ' bd-glass-accent' : ''}`}
      data-testid="approval-card"
      data-approval-id={approval.id}
      data-status={approval.status}
      data-tool-name={approval.tool_name}
    >
      <header className="assistant-approval__header">
        <span className="assistant-approval__title">
          <Glyph name="approval" size="sm" />
          Требуется подтверждение
        </span>
        <span className="assistant-approval__badges">
          <span className="assistant-approval__tool bd-mono">{approval.tool_name}</span>
          <Badge variant={STATUS_VARIANTS[approval.status]}>
            {APPROVAL_STATUS_LABELS[approval.status]}
          </Badge>
        </span>
      </header>

      <pre className="assistant-approval__code bd-mono" data-testid="approval-arguments">
        {formatArguments(approval.arguments)}
      </pre>

      {approval.expires_at ? (
        <p className="assistant-approval__deadline" data-testid="approval-deadline">
          Срок решения до {formatDateTime(approval.expires_at)}
        </p>
      ) : null}

      {approval.status !== 'pending' ? (
        <p className="assistant-approval__decided" data-testid="approval-decided">
          {approval.status === 'approved' ? 'Подтверждено' : 'Отклонено'}
          {approval.decided_by ? ' участником ' + approval.decided_by : ''}
          {approval.decided_at ? ' (' + formatDateTime(approval.decided_at) + ')' : ''}
          {approval.comment ? ' — «' + approval.comment + '»' : ''}
        </p>
      ) : null}

      {submitted ? (
        <Alert variant="info" title="Решение отправлено">
          Статус обновится, когда сервер пришлёт событие потока.
        </Alert>
      ) : null}

      {canDecide && isPending && !submitted ? (
        <div className="assistant-approval__actions">
          <label className="bd-field__label" htmlFor={commentId}>
            Комментарий
          </label>
          <textarea
            id={commentId}
            className="bd-field__control"
            value={comment}
            placeholder="Необязательно: пояснение для журнала аудита"
            onChange={(event) => setComment(event.target.value)}
          />
          <div className="bd-row">
            <Button
              variant="primary"
              loading={busy}
              data-testid="approval-approve"
              onClick={() => void handleDecision('approve')}
            >
              Подтвердить
            </Button>
            <Button
              variant="danger"
              loading={busy}
              data-testid="approval-deny"
              onClick={() => void handleDecision('deny')}
            >
              Отклонить
            </Button>
          </div>
        </div>
      ) : null}

      {!canDecide && isPending ? (
        <p className="assistant-approval__readonly" data-testid="approval-readonly-notice">
          Подтвердить или отклонить вызов может owner или admin.
        </p>
      ) : null}
    </section>
  );
}

/** Аргументы вызова: JSON для объектов, строка как есть. */
function formatArguments(value: Record<string, unknown> | string | null): string {
  if (value === null) {
    return '—';
  }
  if (typeof value === 'string') {
    return value;
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}
