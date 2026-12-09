import { useState } from 'react';

import { errorMessage } from '../../api/client';
import type { Question } from '../../api/types';
import { QUESTION_STATUS_LABELS } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { Alert, Badge, Button, Card } from '../../design/components';

export interface TaskQuestionCardProps {
  questions: Question[];
  /** Право `question.answer`: без него ответить нельзя. */
  canAnswer: boolean;
  onAnswer: (questionId: string, answer: string) => Promise<void>;
}

/**
 * Вопросы ролей человеку и ответы на них (D5).
 *
 * Ожидающий вопрос получает форму ответа, решённый — текст ответа. Текст
 * вопроса и ответа — состояние задачи: в логи и метрики фронтенда не пишется.
 */
export function TaskQuestionCard({ questions, canAnswer, onAnswer }: TaskQuestionCardProps) {
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const submit = async (questionId: string): Promise<void> => {
    const text = (answers[questionId] ?? '').trim();
    if (!text) {
      return;
    }
    setBusyId(questionId);
    try {
      await onAnswer(questionId, text);
      setAnswers((current) => ({ ...current, [questionId]: '' }));
      setError(null);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <Card title="Вопросы" description="Вопросы ролей человеку и ответы на них.">
      {error ? (
        <Alert variant="error" title="Ответ не отправлен" role="alert">
          {error}
        </Alert>
      ) : null}

      {questions.length === 0 ? (
        <p className="task-empty" data-testid="task-questions-empty">
          Вопросов пока нет.
        </p>
      ) : (
        <ul className="task-questions">
          {questions.map((question) => {
            const pending = question.status === 'pending';
            const answer = answers[question.id] ?? '';
            return (
              <li
                key={question.id}
                className={pending ? 'task-question bd-glass-accent' : 'task-question'}
                data-testid="question-card"
                data-status={question.status}
              >
                <div className="task-question__head">
                  <Badge variant={pending ? 'warning' : 'success'}>
                    {QUESTION_STATUS_LABELS[question.status]}
                  </Badge>
                  <span className="task-question__date">{formatDateTime(question.asked_at)}</span>
                </div>

                <p className="task-question__text">{question.question}</p>
                {question.context ? (
                  <p className="task-question__context">{question.context}</p>
                ) : null}

                {question.answer ? (
                  <p className="task-question__answer" data-testid="question-answer">
                    Ответ: {question.answer}
                    {question.answered_at ? ` (${formatDateTime(question.answered_at)})` : ''}
                  </p>
                ) : null}

                {pending ? (
                  <p className="task-question__deadline">
                    Срок ответа до {formatDateTime(question.expires_at)}
                  </p>
                ) : null}

                {pending && canAnswer ? (
                  <div className="task-question__form">
                    <label className="bd-field__label" htmlFor={`task-answer-${question.id}`}>
                      Ответ
                    </label>
                    <textarea
                      id={`task-answer-${question.id}`}
                      className="bd-field__control"
                      value={answer}
                      placeholder="Ответ роли"
                      onChange={(event) =>
                        setAnswers((current) => ({ ...current, [question.id]: event.target.value }))
                      }
                    />
                    <div className="bd-row">
                      <Button
                        variant="primary"
                        loading={busyId === question.id}
                        disabled={answer.trim().length === 0}
                        data-testid="answer-submit"
                        onClick={() => void submit(question.id)}
                      >
                        Ответить
                      </Button>
                    </div>
                  </div>
                ) : null}

                {pending && !canAnswer ? (
                  <p className="task-readonly" data-testid="question-readonly-notice">
                    Ответить на вопрос могут owner, admin и member.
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
