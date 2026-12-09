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

export interface TaskAcceptanceCardProps {
  approvals: Approval[];
  /** Право `approval.decide`: без него решение по приёмке недоступно. */
  canDecide: boolean;
  onDecide: (approvalId: string, decision: 'approve' | 'deny', comment: string) => Promise<void>;
}

/**
 * Приёмка задачи: описание результата, срок и решение участника (D6).
 *
 * Кнопки решения видны только участникам с правом решения: остальные видят
 * карточку и статус, но решить приёмку не могут.
 */
export function TaskAcceptanceCard({ approvals, canDecide, onDecide }: TaskAcceptanceCardProps) {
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

  return (
    <Card title="Приёмка" description="Запросы приёмки задачи и решения по ним.">
      {error ? (
        <Alert variant="error" title="Решение не отправлено" role="alert">
          {error}
        </Alert>
      ) : null}

      {approvals.length === 0 ? (
        <p className="task-empty" data-testid="task-acceptance-empty">
          Приёмка не запрашивалась.
        </p>
      ) : (
        <ul className="task-acceptances">
          {approvals.map((approval) => {
            const pending = approval.status === 'pending';
            const comment = comments[approval.id] ?? '';
            return (
              <li
                key={approval.id}
                className={pending ? 'task-acceptance bd-glass-accent' : 'task-acceptance'}
                data-testid="acceptance-card"
                data-status={approval.status}
              >
                <div className="task-acceptance__head">
                  <Badge variant={STATUS_VARIANTS[approval.status]}>
                    {APPROVAL_STATUS_LABELS[approval.status]}
                  </Badge>
                  <span className="task-acceptance__date">
                    {formatDateTime(approval.requested_at)}
                  </span>
                </div>

                <p className="task-acceptance__summary">
                  {approval.summary ?? 'Описание результата не указано.'}
                </p>

                <p className="task-acceptance__deadline">
                  Срок решения до {formatDateTime(approval.expires_at)}
                </p>

                {approval.status !== 'pending' ? (
                  <p className="task-acceptance__decided" data-testid="acceptance-decided">
                    {approval.status === 'approved' ? 'Подтверждено' : 'Отклонено'}
                    {approval.decided_at ? ` (${formatDateTime(approval.decided_at)})` : ''}
                    {approval.comment ? ` — «${approval.comment}»` : ''}
                  </p>
                ) : null}

                {pending && canDecide ? (
                  <div className="task-acceptance__actions">
                    <label className="bd-field__label" htmlFor={`task-acceptance-${approval.id}`}>
                      Комментарий
                    </label>
                    <textarea
                      id={`task-acceptance-${approval.id}`}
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
                        data-testid="acceptance-approve"
                        onClick={() => void decide(approval.id, 'approve')}
                      >
                        Подтвердить
                      </Button>
                      <Button
                        variant="danger"
                        loading={busyId === approval.id}
                        data-testid="acceptance-deny"
                        onClick={() => void decide(approval.id, 'deny')}
                      >
                        Отклонить
                      </Button>
                    </div>
                  </div>
                ) : null}

                {pending && !canDecide ? (
                  <p className="task-readonly" data-testid="acceptance-readonly-notice">
                    Решить приёмку могут owner и admin.
                  </p>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </Card>
  );
}
