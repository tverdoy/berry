import { useState } from 'react';

import { errorMessage } from '../../api/client';
import type { TaskComment } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { Alert, Button, Card } from '../../design/components';

export interface TaskCommentsCardProps {
  comments: TaskComment[];
  /** Право `task.write`: без него комментарий добавить нельзя. */
  canComment: boolean;
  onSubmit: (content: string) => Promise<void>;
}

/**
 * Комментарии задачи и форма нового комментария.
 *
 * Текст комментария — состояние задачи: он показывается в карточке и никуда
 * не пишется в логи и метрики фронтенда.
 */
export function TaskCommentsCard({ comments, canComment, onSubmit }: TaskCommentsCardProps) {
  const [content, setContent] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (): Promise<void> => {
    const text = content.trim();
    if (!text) {
      return;
    }
    setBusy(true);
    try {
      await onSubmit(text);
      setContent('');
      setError(null);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card title="Комментарии" description="Комментарии участников задачи.">
      {error ? (
        <Alert variant="error" title="Комментарий не добавлен" role="alert">
          {error}
        </Alert>
      ) : null}

      {comments.length === 0 ? (
        <p className="task-empty" data-testid="task-comments-empty">
          Комментариев пока нет.
        </p>
      ) : (
        <ul className="task-comments">
          {comments.map((comment) => (
            <li key={comment.id} className="task-comment" data-testid="task-comment">
              <div className="task-comment__head">
                <span className="task-comment__author">{comment.author_id ?? 'участник'}</span>
                <span className="task-comment__date">{formatDateTime(comment.created_at)}</span>
              </div>
              <p className="task-comment__text">{comment.content}</p>
            </li>
          ))}
        </ul>
      )}

      {canComment ? (
        <div className="task-comment-form">
          <label className="bd-field__label" htmlFor="task-comment-input">
            Комментарий
          </label>
          <textarea
            id="task-comment-input"
            className="bd-field__control"
            value={content}
            placeholder="Комментарий по задаче"
            onChange={(event) => setContent(event.target.value)}
          />
          <div className="bd-row">
            <Button
              variant="primary"
              loading={busy}
              disabled={content.trim().length === 0}
              data-testid="comment-submit"
              onClick={() => void submit()}
            >
              Отправить
            </Button>
          </div>
        </div>
      ) : (
        <p className="task-readonly" data-testid="comments-readonly-notice">
          Комментировать задачу могут owner, admin и member.
        </p>
      )}
    </Card>
  );
}
