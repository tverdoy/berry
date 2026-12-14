import { useState } from 'react';

import { APPROVAL_STATUS_LABELS } from '../api/types';
import type { ApprovalStatus } from '../api/types';
import { formatDateTime } from '../app/format';
import { Alert, Badge, Button, Glyph } from '../design/components';
import type { BadgeVariant } from '../design/components';
import type { PlanVersionView } from './office-views';

const STATUS_VARIANTS: Record<ApprovalStatus, BadgeVariant> = {
  pending: 'warning',
  approved: 'success',
  denied: 'danger',
  expired: 'neutral',
  cancelled: 'neutral',
};

export interface PlanVersionCardProps {
  approval: PlanVersionView;
  /** Право решения `approval.decide`: без права карточка показывает только запрос (D7). */
  canDecide: boolean;
  /** Решение отправлено: итоговый статус придёт событием потока `approval_resolved`. */
  submitted: boolean;
  busy: boolean;
  onDecide: (approvalId: string, decision: 'approve' | 'deny', comment: string) => Promise<void>;
}

/**
 * Карточка подтверждения версии плана: описание изменений, срок и решение (D7).
 *
 * Кнопки видны только участнику с правом `approval.decide`; статус карточки
 * обновляется по событию потока `approval_resolved`.
 */
export function PlanVersionCard({
  approval,
  canDecide,
  submitted,
  busy,
  onDecide,
}: PlanVersionCardProps) {
  const [comment, setComment] = useState('');
  const isPending = approval.status === 'pending';
  const commentId = 'plan-version-comment-' + approval.id;

  const handleDecision = async (decision: 'approve' | 'deny'): Promise<void> => {
    await onDecide(approval.id, decision, comment);
    setComment('');
  };

  return (
    <section
      className={`assistant-plan-version${isPending ? ' bd-glass-accent' : ''}`}
      data-testid="plan-version-card"
      data-approval-id={approval.id}
      data-status={approval.status}
    >
      <header className="assistant-plan-version__header">
        <span className="assistant-plan-version__title">
          <Glyph name="graph" size="sm" />
          Новая версия плана
        </span>
        <Badge variant={STATUS_VARIANTS[approval.status]}>
          {APPROVAL_STATUS_LABELS[approval.status]}
        </Badge>
      </header>

      <p className="assistant-plan-version__summary" data-testid="plan-version-summary">
        {approval.summary ?? 'Описание изменений не передано'}
      </p>

      {approval.expires_at ? (
        <p className="assistant-plan-version__deadline" data-testid="plan-version-deadline">
          Срок решения до {formatDateTime(approval.expires_at)}
        </p>
      ) : null}

      {approval.status !== 'pending' ? (
        <p className="assistant-plan-version__decided" data-testid="plan-version-decided">
          {approval.status === 'approved' ? 'Подтверждено' : 'Отклонено'}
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
        <div className="assistant-plan-version__actions">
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
              data-testid="plan-version-approve"
              onClick={() => void handleDecision('approve')}
            >
              Подтвердить версию
            </Button>
            <Button
              variant="danger"
              loading={busy}
              data-testid="plan-version-deny"
              onClick={() => void handleDecision('deny')}
            >
              Отклонить версию
            </Button>
          </div>
        </div>
      ) : null}

      {!canDecide && isPending ? (
        <p className="assistant-plan-version__readonly" data-testid="plan-version-readonly-notice">
          Подтвердить или отклонить версию плана может owner или admin.
        </p>
      ) : null}
    </section>
  );
}
