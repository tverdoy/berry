import { useState } from 'react';
import { Link } from 'react-router-dom';

import type { QueueQuestion } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { Badge, Button, TextField } from '../../design/components';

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
    <li className="hq-item" data-testid="queue-question" data-question-id={question.id}>
      <div className="hq-item__head">
        <Badge variant="accent">вопрос</Badge>
        <span className="hq-item__deadline">срок {formatDateTime(question.expires_at)}</span>
      </div>
      <p className="hq-item__text" data-testid="queue-question-text">
        {question.question}
      </p>
      {question.context ? <p className="hq-item__context">{question.context}</p> : null}
      {taskPath ? (
        <Link className="hq-item__link" to={taskPath} data-testid="queue-question-task-link">
          Открыть задачу
        </Link>
      ) : null}

      {canAnswer ? (
        <div className="hq-item__answer">
          <TextField
            id={`queue-answer-${question.id}`}
            label="Ответ"
            value={answer}
            onChange={setAnswer}
            placeholder="Ответ роли, ожидающей человека"
          />
          {error ? (
            <p className="bd-field__error" data-testid="queue-answer-error">
              {error}
            </p>
          ) : null}
          <div className="bd-row bd-row--tight">
            <Button
              variant="primary"
              loading={busy}
              data-testid="queue-answer-submit"
              onClick={() => void submit()}
            >
              Ответить
            </Button>
          </div>
        </div>
      ) : null}
    </li>
  );
}
