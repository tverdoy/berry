import { useEffect, useState } from 'react';

import { apiFieldError, errorMessage } from '../../api/client';
import type { ProjectRepository } from '../../api/types';
import { Alert, Badge, Button, Card, TextField } from '../../design/components';
import { deleteRepository, saveRepository } from './api';

export interface RepositoryCardProps {
  workspaceId: string;
  projectId: string;
  /** Настройки репозитория: null, если репозиторий не настроен. */
  repository: ProjectRepository | null;
  /** Настройку репозитория меняют owner и admin (D13). */
  canManage: boolean;
  onChanged: () => Promise<void>;
}

/**
 * Настройки репозитория проекта: адрес, ветка по умолчанию и токен.
 *
 * Токен вводится один раз: сервер возвращает только маску, а пустое поле при
 * изменении означает «не менять» — значение в запрос не попадает.
 */
export function RepositoryCard({
  workspaceId,
  projectId,
  repository,
  canManage,
  onChanged,
}: RepositoryCardProps) {
  const [url, setUrl] = useState(repository?.url ?? '');
  const [defaultBranch, setDefaultBranch] = useState(repository?.default_branch ?? 'main');
  const [token, setToken] = useState('');
  const [saving, setSaving] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string | undefined>>({});

  // Форма следует за сервером: после сохранения или удаления поля обновляются.
  useEffect(() => {
    setUrl(repository?.url ?? '');
    setDefaultBranch(repository?.default_branch ?? 'main');
    setToken('');
  }, [repository]);

  const handleSave = async (): Promise<void> => {
    setSaving(true);
    setError(null);
    setFieldErrors({});
    try {
      await saveRepository(workspaceId, projectId, {
        url,
        default_branch: defaultBranch,
        // Пустое поле токена означает «не менять»: токен не отправляется вовсе.
        ...(token ? { token } : {}),
      });
      setToken('');
      await onChanged();
    } catch (cause) {
      setError(errorMessage(cause));
      setFieldErrors({
        url: apiFieldError(cause, 'url'),
        default_branch: apiFieldError(cause, 'default_branch'),
        token: apiFieldError(cause, 'token'),
      });
    } finally {
      setSaving(false);
    }
  };

  const handleRemove = async (): Promise<void> => {
    setRemoving(true);
    setError(null);
    try {
      await deleteRepository(workspaceId, projectId);
      setConfirmRemove(false);
      await onChanged();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setRemoving(false);
    }
  };

  const configured = repository?.configured ?? false;

  return (
    <Card
      title="Репозиторий проекта"
      description="Адрес репозитория и ветка по умолчанию для песочницы агента."
      actions={
        configured ? (
          <Badge variant="success">настроен</Badge>
        ) : (
          <Badge variant="neutral">не настроен</Badge>
        )
      }
    >
      {error ? (
        <Alert variant="error" title="Настройки не сохранены" role="alert">
          {error}
        </Alert>
      ) : null}

      {configured && repository?.provider ? (
        <p className="pt-facts">
          Провайдер: <span className="bd-mono">{repository.provider}</span>
          {repository.token_mask ? (
            <>
              {' '}
              · Токен: <span className="bd-mono">{repository.token_mask}</span>
            </>
          ) : null}
        </p>
      ) : null}

      {canManage ? (
        <div className="pt-stack">
          <div className="pt-grid">
            <TextField
              id="repository-url"
              label="Адрес репозитория"
              value={url}
              onChange={setUrl}
              required
              error={fieldErrors['url'] ?? null}
              placeholder="https://github.com/example/project.git"
            />
            <TextField
              id="repository-branch"
              label="Ветка по умолчанию"
              value={defaultBranch}
              onChange={setDefaultBranch}
              required
              error={fieldErrors['default_branch'] ?? null}
              placeholder="main"
            />
            <TextField
              id="repository-token"
              label="Токен"
              type="password"
              value={token}
              onChange={setToken}
              error={fieldErrors['token'] ?? null}
              hint={
                configured
                  ? 'Пустое поле — токен не меняется. Значение обратно не читается.'
                  : 'Токен вводится один раз: сервер хранит его в зашифрованном виде.'
              }
              placeholder={configured ? 'Оставьте пустым, чтобы не менять' : 'ghp_...'}
              autoComplete="off"
            />
          </div>

          <div className="bd-row">
            <Button variant="primary" loading={saving} onClick={() => void handleSave()}>
              {configured ? 'Сохранить репозиторий' : 'Настроить репозиторий'}
            </Button>
            {configured ? (
              confirmRemove ? (
                <>
                  <Button variant="danger" loading={removing} onClick={() => void handleRemove()}>
                    Точно удалить
                  </Button>
                  <Button variant="ghost" onClick={() => setConfirmRemove(false)}>
                    Отмена
                  </Button>
                </>
              ) : (
                <Button variant="danger" onClick={() => setConfirmRemove(true)}>
                  Удалить репозиторий
                </Button>
              )
            ) : null}
          </div>
        </div>
      ) : (
        <p className="pt-facts">
          {configured
            ? 'Репозиторий настроен. Изменять настройки могут owner и admin.'
            : 'Репозиторий не настроен. Настроить его могут owner и admin.'}
        </p>
      )}
    </Card>
  );
}
