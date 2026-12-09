import { useState } from 'react';

import { APPROVAL_STATUS_LABELS } from '../api/types';
import type { ApprovalStatus } from '../api/types';
import { formatDateTime } from '../app/format';
import { Alert, Badge, Button, Glyph } from '../design/components';
import type { BadgeVariant } from '../design/components';
import type { AcceptanceView } from './office-views';

const STATUS_VARIANTS: Record<ApprovalStatus, BadgeVariant> = {
  pending: 'warning',
  approved: 'success',
  denied: 'danger',
  expired: 'neutral',
  cancelled: 'neutral',
};

export interface AcceptanceCardProps {
  acceptance: AcceptanceView;
  /** Право решения `approval.decide`: без права карточка показывает только запрос (D12). */
  canDecide: boolean;
  /** Решение отправлено: итоговый статус придёт событием потока `approval_resolved`. */
  submitted: boolean;
  busy: boolean;
  onDecide: (approvalId: string, decision: 'approve' | 'deny', comment: string) => Promise<void>;
}

/**
 * Карточка приёмки задачи: описание результата, срок и кнопки решения (D6).
 *
 * Кнопки видны только участнику с правом `approval.decide`; статус карточки
 * обновляется по событию потока `approval_resolved`.
 */
export function AcceptanceCard({
  acceptance,
  canDecide,
  submitted,
  busy,
  onDecide,
}: AcceptanceCardProps) {
  const [comment, setComment] = useState('');
  const isPending = acceptance.status === 'pending';
  const commentId = 'acceptance-comment-' + acceptance.id;

  const handleDecision = async (decision: 'approve' | 'deny'): Promise<void> => {
    await onDecide(acceptance.id, decision, comment);
    setComment('');
  };

  return (
    <section
      className={`assistant-acceptance${isPending ? ' bd-glass-accent' : ''}`}
      data-testid="acceptance-card"
      data-approval-id={acceptance.id}
      data-status={acceptance.status}
    >
      <header className="assistant-acceptance__header">
        <span className="assistant-acceptance__title">
          <Glyph name="check" size="sm" />
          Приёмка задачи
        </span>
        <Badge variant={STATUS_VARIANTS[acceptance.status]}>
          {APPROVAL_STATUS_LABELS[acceptance.status]}
        </Badge>
      </header>

      <p className="assistant-acceptance__summary" data-testid="acceptance-summary">
        {acceptance.summary ?? 'Описание результата не передано'}
      </p>

      {acceptance.expires_at ? (
        <p className="assistant-acceptance__deadline" data-testid="acceptance-deadline">
          Срок решения до {formatDateTime(acceptance.expires_at)}
        </p>
      ) : null}

      {acceptance.status !== 'pending' ? (
        <p className="assistant-acceptance__decided" data-testid="acceptance-decided">
          {acceptance.status === 'approved' ? 'Принято' : 'Отклонено'}
          {acceptance.decided_at ? ' (' + formatDateTime(acceptance.decided_at) + ')' : ''}
          {acceptance.comment ? ' — «' + acceptance.comment + '»' : ''}
        </p>
      ) : null}

      {submitted ? (
        <Alert variant="info" title="Решение отправлено">
          Статус обновится, когда сервер пришлёт событие потока.
        </Alert>
      ) : null}

      {canDecide && isPending && !submitted ? (
        <div className="assistant-acceptance__actions">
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
              data-testid="acceptance-approve"
              onClick={() => void handleDecision('approve')}
            >
              Принять
            </Button>
            <Button
              variant="danger"
              loading={busy}
              data-testid="acceptance-deny"
              onClick={() => void handleDecision('deny')}
            >
              Отклонить
            </Button>
          </div>
        </div>
      ) : null}

      {!canDecide && isPending ? (
        <p className="assistant-acceptance__readonly" data-testid="acceptance-readonly-notice">
          Принять или отклонить работу может owner или admin.
        </p>
      ) : null}
    </section>
  );
}
