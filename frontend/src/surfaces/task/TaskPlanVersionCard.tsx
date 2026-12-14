import { useState } from 'react';

import { errorMessage } from '../../api/client';
import type { Approval, ApprovalStatus } from '../../api/types';
import { APPROVAL_STATUS_LABELS } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { Alert, Badge, Button, Card } from '../../design/components';
import type { BadgeVariant } from '../../design/components';

const STATUS_VARIANTS: Record<ApprovalStatus, BadgeVariant> = {
  pending: 'warning',
  approved: 'success',
  denied: 'danger',
  expired: 'neutral',
  cancelled: 'neutral',
};

export interface TaskPlanVersionCardProps {
  approvals: Approval[];
  /** Право `approval.decide`: без него решение по версии недоступно. */
  canDecide: boolean;
  onDecide: (approvalId: string, decision: 'approve' | 'deny', comment: string) => Promise<void>;
}

/**
 * Подтверждение версии плана на поверхности задачи: описание изменений и решение (D7).
 *
 * Кнопки решения видны только участникам с правом решения; статус обновляется
 * при перечитывании карточки после события потока `approval_resolved`.
 */
export function TaskPlanVersionCard({ approvals, canDecide, onDecide }: TaskPlanVersionCardProps) {
  const [comments, setComments] = useState<Record<string, string>>({});
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const decide = async (approvalId: string, decision: 'approve' | 'deny'): Promise<void> => {
    setBusyId(approvalId);
    try {
      await onDecide(approvalId, decision, (comments[approvalId] ?? '').trim());
      setComments((current) => ({ ...current, [approvalId]: '' }));
      setError(null);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  if (approvals.length === 0) {
    return (
      <Card title="Версия плана" description="Подтверждения новых версий плана и решения по ним.">
        <p className="task-empty" data-testid="task-plan-version-empty">
          Новых версий плана не запрашивали.
        </p>
      </Card>
    );
  }

  return (
    <Card title="Версия плана" description="Подтверждения новых версий плана и решения по ним.">
      {error ? (
        <Alert variant="error" title="Решение не отправлено" role="alert">
          {error}
        </Alert>
      ) : null}

      <ul className="task-plan-versions">
        {approvals.map((approval) => {
          const pending = approval.status === 'pending';
          const comment = comments[approval.id] ?? '';
          return (
            <li
              key={approval.id}
              className={pending ? 'task-plan-version bd-glass-accent' : 'task-plan-version'}
              data-testid="task-plan-version-card"
              data-status={approval.status}
            >
              <div className="task-plan-version__head">
                <Badge variant={STATUS_VARIANTS[approval.status]}>
                  {APPROVAL_STATUS_LABELS[approval.status]}
                </Badge>
                <span className="task-plan-version__date">
                  {formatDateTime(approval.requested_at)}
                </span>
              </div>

              <p className="task-plan-version__summary" data-testid="task-plan-version-summary">
                {approval.summary ?? 'Описание изменений не указано.'}
              </p>

              <p className="task-plan-version__deadline">
                Срок решения до {formatDateTime(approval.expires_at)}
              </p>

              {approval.status !== 'pending' ? (
                <p className="task-plan-version__decided" data-testid="task-plan-version-decided">
                  {approval.status === 'approved' ? 'Подтверждено' : 'Отклонено'}
                  {approval.decided_at ? ` (${formatDateTime(approval.decided_at)})` : ''}
                  {approval.comment ? ` — «${approval.comment}»` : ''}
                </p>
              ) : null}

              {pending && canDecide ? (
                <div className="task-plan-version__actions">
                  <label className="bd-field__label" htmlFor={`task-plan-version-${approval.id}`}>
                    Комментарий
                  </label>
                  <textarea
                    id={`task-plan-version-${approval.id}`}
                    className="bd-field__control"
                    value={comment}
                    placeholder="Необязательно: пояснение для журнала аудита"
                    onChange={(event) =>
                      setComments((current) => ({
                        ...current,
                        [approval.id]: event.target.value,
                      }))
                    }
                  />
                  <div className="bd-row">
                    <Button
                      variant="primary"
                      loading={busyId === approval.id}
                      data-testid="task-plan-version-approve"
                      onClick={() => void decide(approval.id, 'approve')}
                    >
                      Подтвердить версию
                    </Button>
                    <Button
                      variant="danger"
                      loading={busyId === approval.id}
                      data-testid="task-plan-version-deny"
                      onClick={() => void decide(approval.id, 'deny')}
                    >
                      Отклонить версию
                    </Button>
                  </div>
                </div>
              ) : null}

              {pending && !canDecide ? (
                <p className="task-readonly" data-testid="task-plan-version-readonly-notice">
                  Подтвердить версию плана могут owner и admin.
                </p>
              ) : null}
            </li>
          );
        })}
      </ul>
    </Card>
  );
}
