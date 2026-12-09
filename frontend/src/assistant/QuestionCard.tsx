import { useState } from 'react';

import { QUESTION_STATUS_LABELS } from '../api/types';
import type { QuestionStatus } from '../api/types';
import { formatDateTime } from '../app/format';
import { Alert, Badge, Button, Glyph } from '../design/components';
import type { BadgeVariant } from '../design/components';
import type { QuestionView } from './office-views';

const STATUS_VARIANTS: Record<QuestionStatus, BadgeVariant> = {
  pending: 'warning',
  answered: 'success',
  expired: 'neutral',
  cancelled: 'neutral',
};

export interface QuestionCardProps {
  question: QuestionView;
  /** Право ответа `question.answer`: участник без права видит только вопрос (D12). */
  canAnswer: boolean;
  /** Ответ отправлен: карточка ждёт события потока `question_answered`. */
  submitted: boolean;
  busy: boolean;
  onAnswer: (questionId: string, answer: string) => Promise<void>;
}

/**
 * Карточка вопроса роли человеку: текст, контекст, срок и поле ответа (D5).
 *
 * Поле ответа видно только участнику с правом `question.answer`; статус карточки
 * обновляется по событию потока `question_answered`.
 */
export function QuestionCard({
  question,
  canAnswer,
  submitted,
  busy,
  onAnswer,
}: QuestionCardProps) {
  const [answer, setAnswer] = useState('');
  const isPending = question.status === 'pending';
  const answerId = 'question-answer-' + question.id;

  const handleSubmit = async (): Promise<void> => {
    const content = answer.trim();
    if (!content) {
      return;
    }
    await onAnswer(question.id, content);
    setAnswer('');
  };

  return (
    <section
      className={`assistant-question${isPending ? ' bd-glass-accent' : ''}`}
      data-testid="question-card"
      data-question-id={question.id}
      data-status={question.status}
    >
      <header className="assistant-question__header">
        <span className="assistant-question__title">
          <Glyph name="question" size="sm" />
          Вопрос роли
        </span>
        <Badge variant={STATUS_VARIANTS[question.status]}>
          {QUESTION_STATUS_LABELS[question.status]}
        </Badge>
      </header>

      <p className="assistant-question__text" data-testid="question-text">
        {question.question}
      </p>
      {question.context ? (
        <p className="assistant-question__context" data-testid="question-context">
          {question.context}
        </p>
      ) : null}

      {question.expires_at ? (
        <p className="assistant-question__deadline" data-testid="question-deadline">
          Срок ответа до {formatDateTime(question.expires_at)}
        </p>
      ) : null}

      {question.status === 'answered' ? (
        <p className="assistant-question__answer" data-testid="question-answer">
          Ответ: {question.answer ?? '—'}
        </p>
      ) : null}
      {question.status === 'expired' ? (
        <p className="assistant-question__answer" data-testid="question-expired">
          Срок вопроса истёк: ход роли завершён отказом.
        </p>
      ) : null}
      {question.status === 'cancelled' ? (
        <p className="assistant-question__answer" data-testid="question-cancelled">
          Вопрос отменён вместе с ходом.
        </p>
      ) : null}

      {submitted ? (
        <Alert variant="info" title="Ответ отправлен">
          Карточка обновится, когда сервер пришлёт событие потока.
        </Alert>
      ) : null}

      {canAnswer && isPending && !submitted ? (
        <div className="assistant-question__actions">
          <label className="bd-field__label" htmlFor={answerId}>
            Ответ
          </label>
          <textarea
            id={answerId}
            className="bd-field__control"
            data-testid="question-answer-input"
            value={answer}
            onChange={(event) => setAnswer(event.target.value)}
          />
          <div className="bd-row">
            <Button
              variant="primary"
              loading={busy}
              disabled={answer.trim().length === 0}
              data-testid="question-answer-submit"
              onClick={() => void handleSubmit()}
            >
              Ответить
            </Button>
          </div>
        </div>
      ) : null}

      {!canAnswer && isPending ? (
        <p className="assistant-question__readonly" data-testid="question-readonly-notice">
          Ответить на вопрос может участник с правом ответа.
        </p>
      ) : null}
    </section>
  );
}
