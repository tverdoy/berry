import { useEffect, useRef, useState } from 'react';

import { apiFieldError, errorMessage } from '../../api/client';
import type { ProjectRepository } from '../../api/types';
import {
  Alert,
  Badge,
  Button,
  Card,
  Dialog,
  Glyph,
  Skeleton,
  StatusGlyph,
  TextField,
  Truncate,
} from '../../design/components';
import { deleteRepository, saveRepository } from './api';

export interface RepositoryCardProps {
  workspaceId: string;
  projectId: string;
  /** Настройки репозитория: null, если репозиторий не настроен. */
  repository: ProjectRepository | null;
  /** Настройки загружаются: сервер ещё не ответил. */
  loading: boolean;
  /** Настройку репозитория меняют owner и admin (D13). */
  canManage: boolean;
  onChanged: () => Promise<void>;
}

/**
 * Настройки репозитория проекта: адрес, ветка по умолчанию и токен.
 *
 * Токен вводится один раз: сервер возвращает только маску, а пустое поле при
 * изменении означает «не менять» — значение в запрос не попадает.
 *
 * Пока настройки загружаются, форма и статус не показываются: состояние репозитория
 * ещё неизвестно, и поздний ответ сервера стёр бы уже введённые значения. Поля, которые
 * пользователь изменил сам, не перезаписываются и при перезагрузке настроек — например,
 * после смены режима тулза на той же странице.
 */
export function RepositoryCard({
  workspaceId,
  projectId,
  repository,
  loading,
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
  // Поля, которые пользователь изменил сам: снимок сервера их не перезаписывает.
  const edited = useRef({ url: false, branch: false, token: false });

  // Смена проекта: форма начинается заново, ввод прежнего проекта не переносится.
  useEffect(() => {
    edited.current = { url: false, branch: false, token: false };
    setUrl('');
    setDefaultBranch('main');
    setToken('');
    setError(null);
    setFieldErrors({});
    setConfirmRemove(false);
  }, [projectId]);

  // Форма следует за сервером: после сохранения или удаления поля обновляются.
  useEffect(() => {
    if (!edited.current.url) {
      setUrl(repository?.url ?? '');
    }
    if (!edited.current.branch) {
      setDefaultBranch(repository?.default_branch ?? 'main');
    }
    if (!edited.current.token) {
      setToken('');
    }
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
      // Сохранённые значения приходят с сервера: форма снова следует за ним.
      edited.current = { url: false, branch: false, token: false };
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
      edited.current = { url: false, branch: false, token: false };
      setConfirmRemove(false);
      setUrl('');
      setDefaultBranch('main');
      setToken('');
      await onChanged();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setRemoving(false);
    }
  };

  const configured = repository?.configured ?? false;
  // Пока сервер не ответил, состояние репозитория неизвестно: статус и форму не показываем.
  const pending = loading;

  return (
    <Card
      title="Репозиторий проекта"
      description="Адрес репозитория и ветка по умолчанию для песочницы агента."
      actions={
        pending ? (
          <StatusGlyph status="running" label="загрузка…" />
        ) : configured ? (
          <Badge variant="success">настроен</Badge>
        ) : (
          <Badge variant="neutral" glyph="idle">
            не настроен
          </Badge>
        )
      }
    >
      {error ? (
        <Alert variant="error" title="Настройки не сохранены" role="alert">
          {error}
        </Alert>
      ) : null}

      {pending ? (
        <div className="pt-loading" role="status" aria-busy="true">
          <Skeleton variant="lines" count={2} label="Загрузка настроек репозитория…" />
          <p className="pt-facts">Загрузка настроек репозитория…</p>
        </div>
      ) : (
        <>
          {configured && (repository?.provider || repository?.token_mask || repository?.url) ? (
            <div className="pt-repo-facts">
              {repository?.provider ? (
                <span className="pt-fact-chip">
                  <Glyph name="branch" size="sm" />
                  <span>Провайдер:</span>
                  <code className="bd-mono">{repository.provider}</code>
                </span>
              ) : null}
              {repository?.default_branch ? (
                <span className="pt-fact-chip">
                  <Glyph name="branch" size="sm" />
                  <span>Ветка:</span>
                  <code className="bd-mono">{repository.default_branch}</code>
                </span>
              ) : null}
              {repository?.token_mask ? (
                <span className="pt-fact-chip">
                  <Glyph name="lock" size="sm" />
                  <span>Токен:</span>
                  <code className="bd-mono pt-mask">{repository.token_mask}</code>
                </span>
              ) : null}
              {!canManage && repository?.url ? (
                <span className="pt-fact-chip pt-fact-chip--wide">
                  <span>Адрес:</span>
                  <Truncate className="bd-mono">{repository.url}</Truncate>
                </span>
              ) : null}
            </div>
          ) : null}

          {canManage ? (
            <div className="pt-repo-form">
              <div className="pt-grid">
                <TextField
                  id="repository-url"
                  label="Адрес репозитория"
                  value={url}
                  onChange={(value) => {
                    edited.current.url = true;
                    setUrl(value);
                  }}
                  required
                  error={fieldErrors['url'] ?? null}
                  placeholder="https://github.com/example/project.git"
                />
                <TextField
                  id="repository-branch"
                  label="Ветка по умолчанию"
                  value={defaultBranch}
                  onChange={(value) => {
                    edited.current.branch = true;
                    setDefaultBranch(value);
                  }}
                  required
                  error={fieldErrors['default_branch'] ?? null}
                  placeholder="main"
                />
                <TextField
                  id="repository-token"
                  label="Токен"
                  type="password"
                  value={token}
                  onChange={(value) => {
                    edited.current.token = true;
                    setToken(value);
                  }}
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

              <div className="pt-actions-row pt-actions-row--footer">
                <Button variant="primary" loading={saving} onClick={() => void handleSave()}>
                  {configured ? 'Сохранить репозиторий' : 'Настроить репозиторий'}
                </Button>
                {configured ? (
                  <Button variant="danger" onClick={() => setConfirmRemove(true)}>
                    Удалить репозиторий
                  </Button>
                ) : null}
              </div>
            </div>
          ) : (
            <p className="pt-readonly">
              <Glyph name="lock" size="sm" />
              <span>
                {configured
                  ? 'Репозиторий настроен. Изменять настройки могут owner и admin.'
                  : 'Репозиторий не настроен. Настроить его могут owner и admin.'}
              </span>
            </p>
          )}
        </>
      )}

      <Dialog
        open={confirmRemove}
        onClose={() => setConfirmRemove(false)}
        title="Удалить настройки репозитория?"
        description="Адрес репозитория и сохранённый токен будут удалены из проекта. Песочница агента не сможет клонировать код до повторной настройки."
        testId="repository-remove-dialog"
        footer={
          <>
            <Button variant="ghost" size="sm" onClick={() => setConfirmRemove(false)}>
              Отмена
            </Button>
            <Button
              variant="danger"
              size="sm"
              loading={removing}
              onClick={() => void handleRemove()}
            >
              Удалить репозиторий
            </Button>
          </>
        }
      />
    </Card>
  );
}
