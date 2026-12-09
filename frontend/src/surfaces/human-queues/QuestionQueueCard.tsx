import { useState } from 'react';
import { Link } from 'react-router-dom';

import type { QueueQuestion } from '../../api/types';
import { formatDateTime, formatRelative } from '../../app/format';
import { Badge, Button, Glyph, TextField } from '../../design/components';
import { QUESTION_STATUS_LABELS } from '../../domain/labels';

export interface QuestionQueueCardProps {
  question: QueueQuestion;
  workspaceId: string;
  /** Проект текущей оболочки: запасной адрес, если у вопроса нет проекта. */
  fallbackProjectId: string;
  /** Право `question.answer`: без него поле ответа не показывается. */
  canAnswer: boolean;
  onAnswer: (questionId: string, answer: string) => Promise<void>;
}

/**
 * Запись очереди вопросов: текст, контекст, срок и ответ участника (D7).
 *
 * Ответ уходит в API и ждёт подтверждения сервером: очередь обновляется по потоку
 * событий, поэтому оптимистичной отметки «answered» здесь нет.
 */
export function QuestionQueueCard({
  question,
  workspaceId,
  fallbackProjectId,
  canAnswer,
  onAnswer,
}: QuestionQueueCardProps) {
  const [answer, setAnswer] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const projectId = question.project_id || fallbackProjectId;
  const taskPath = projectId
    ? `/workspaces/${workspaceId}/projects/${projectId}/tasks/${question.task_id}`
    : '';

  const submit = async (): Promise<void> => {
    const text = answer.trim();
    if (!text) {
      setError('Ответ не может быть пустым.');
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await onAnswer(question.id, text);
      setAnswer('');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Ответ не отправлен.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <li
      className="hq-item bd-dither-shadow"
      data-testid="queue-question"
      data-question-id={question.id}
    >
      <header className="hq-item__head">
        <div className="hq-item__identity">
          <Badge
            variant={
              question.status === 'expired'
                ? 'warning'
                : question.status === 'cancelled'
                  ? 'neutral'
                  : question.status === 'answered'
                    ? 'success'
                    : 'warning'
            }
            glyph={
              question.status === 'expired'
                ? 'clock'
                : question.status === 'cancelled'
                  ? 'cancelled'
                  : 'question'
            }
          >
            {question.status === 'pending'
              ? 'вопрос'
              : (QUESTION_STATUS_LABELS[question.status] ?? question.status)}
          </Badge>
          {question.task_id ? (
            <span className="hq-item__id bd-mono" title={question.task_id}>
              #{question.task_id.slice(0, 8)}
            </span>
          ) : null}
          {question.asked_at ? (
            <span className="hq-item__asked" title={formatDateTime(question.asked_at)}>
              {formatRelative(question.asked_at)}
            </span>
          ) : null}
        </div>
        <div className="hq-item__meta">
          <span className="hq-item__deadline" title={formatDateTime(question.expires_at)}>
            <Glyph name="clock" size="sm" />
            <span>
              срок <span className="bd-mono bd-num">{formatDateTime(question.expires_at)}</span>
            </span>
          </span>
          {taskPath ? (
            <Link className="hq-item__link" to={taskPath} data-testid="queue-question-task-link">
              <Glyph name="board" size="sm" />
              <span>Открыть задачу</span>
              <Glyph name="arrow" size="sm" />
            </Link>
          ) : null}
        </div>
      </header>

      <p className="hq-item__text" data-testid="queue-question-text">
        {question.question}
      </p>

      {question.context ? (
        <div className="hq-item__context">
          <span className="hq-item__context-label">Контекст</span>
          <pre className="hq-item__context-body bd-mono">{question.context}</pre>
        </div>
      ) : null}

      {canAnswer ? (
        <form
          className="hq-item__answer"
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
          noValidate
        >
          <div className="hq-item__answer-row">
            <TextField
              id={`queue-answer-${question.id}`}
              label="Ответ"
              value={answer}
              onChange={setAnswer}
              placeholder="Ответ роли, ожидающей человека"
            />
            <Button
              type="submit"
              variant="primary"
              loading={busy}
              data-testid="queue-answer-submit"
            >
              Ответить
            </Button>
          </div>
          {error ? (
            <p className="bd-field__error" data-testid="queue-answer-error">
              {error}
            </p>
          ) : null}
        </form>
      ) : (
        <p className="hq-item__readonly">
          <Glyph name="lock" size="sm" />
          <span>Ответить на вопрос могут owner, admin и member.</span>
        </p>
      )}
    </li>
  );
}
