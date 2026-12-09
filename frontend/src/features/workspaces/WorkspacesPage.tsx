import { useState } from 'react';
import type { FormEvent } from 'react';
import { Link } from 'react-router-dom';

import { apiFieldError, errorMessage } from '../../api/client';
import { formatDateTime, formatRelative, plural } from '../../app/format';
import { canDeleteWorkspace, canManageWorkspace } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useSession } from '../../app/session/session-context';
import {
  Alert,
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorState,
  Glyph,
  SectionHeading,
  Skeleton,
  SurfaceHeader,
  TextField,
  Truncate,
} from '../../design/components';
import { createWorkspace, deleteWorkspace, fetchWorkspaces, renameWorkspace } from './api';

/** Монограмма workspace: первый видимый символ названия в верхнем регистре. */
function workspaceInitial(name: string): string {
  const trimmed = name.trim();
  return trimmed ? trimmed.charAt(0).toUpperCase() : 'W';
}

/** Список workspaces: создание, переименование и удаление по правам. */
export function WorkspacesPage() {
  const { refresh } = useSession();
  const resource = useResource(fetchWorkspaces, []);
  const [name, setName] = useState('');
  const [creating, setCreating] = useState(false);
  const [nameError, setNameError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editName, setEditName] = useState('');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);

  const handleCreate = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setCreating(true);
    setActionError(null);
    setNameError(null);
    try {
      await createWorkspace(name);
      setName('');
      // список workspaces в сессии должен узнать о новом workspace сразу
      await refresh();
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
      setNameError(apiFieldError(cause, 'name') ?? null);
    } finally {
      setCreating(false);
    }
  };

  const handleRename = async (workspaceId: string) => {
    setBusyId(workspaceId);
    setActionError(null);
    try {
      await renameWorkspace(workspaceId, editName);
      setEditingId(null);
      await refresh();
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (workspaceId: string) => {
    setBusyId(workspaceId);
    setActionError(null);
    try {
      await deleteWorkspace(workspaceId);
      setConfirmDeleteId(null);
      await refresh();
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const workspaces = resource.data ?? [];
  const firstLoad = resource.loading && resource.data === null && !resource.error;

  return (
    <div className="page">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="workspace" size="sm" />
            <span>Аккаунт</span>
          </>
        }
        title="Workspaces"
        meta={
          resource.data ? (
            <>
              <span className="bd-num">
                {plural(workspaces.length, 'пространство', 'пространства', 'пространств')}
              </span>
              <span>Проекты, участники, приглашения и сессии.</span>
            </>
          ) : (
            'Пространства команды: проекты, участники, приглашения и сессии.'
          )
        }
        actions={
          <Button
            variant="secondary"
            size="sm"
            loading={resource.loading && resource.data !== null}
            onClick={() => void resource.reload()}
          >
            Обновить
          </Button>
        }
      />

      {actionError ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {actionError}
        </Alert>
      ) : null}

      <Card className="ws-form-card">
        <div className="ws-form-card__head">
          <h2 className="ws-form-card__title">Новый workspace</h2>
          <span className="ws-form-card__hint">Создатель становится владельцем workspace.</span>
        </div>
        <form className="inline-form" onSubmit={(event) => void handleCreate(event)} noValidate>
          <TextField
            id="workspace-name"
            label="Название"
            value={name}
            onChange={setName}
            required
            error={nameError}
            placeholder="Команда продуктов"
          />
          <Button type="submit" variant="primary" loading={creating}>
            Создать workspace
          </Button>
        </form>
      </Card>

      {resource.error ? (
        <ErrorState
          title="Не удалось загрузить список workspaces"
          onRetry={() => void resource.reload()}
        >
          {resource.error}
        </ErrorState>
      ) : null}

      {firstLoad ? <Skeleton variant="cards" count={3} label="Загрузка пространств…" /> : null}

      {!resource.loading && !resource.error && workspaces.length === 0 ? (
        <EmptyState
          glyph="workspace"
          title="Пока нет workspaces"
          description="Создайте первый workspace, чтобы добавить проекты и участников."
        />
      ) : null}

      {workspaces.length > 0 ? (
        <section className="bd-section">
          <SectionHeading title="Доступные пространства" count={workspaces.length} />
          <div className="ws-grid">
            {workspaces.map((workspace) => (
              <article key={workspace.id} className="ws-card" data-testid="workspace-item">
                <header className="ws-card__head">
                  <div className="ws-card__identity">
                    <span className="ws-card__mark" aria-hidden="true">
                      {workspaceInitial(workspace.name)}
                    </span>
                    <div className="ws-card__titles">
                      <h3 className="ws-card__name">
                        <Truncate>{workspace.name}</Truncate>
                      </h3>
                      <span className="ws-card__slug" title={workspace.slug}>
                        {workspace.slug}
                      </span>
                    </div>
                  </div>
                  {workspace.role ? <Badge variant="accent">{workspace.role}</Badge> : null}
                </header>

                <div className="ws-card__meta">
                  <span title={formatDateTime(workspace.created_at)}>
                    создан {formatRelative(workspace.created_at)}
                  </span>
                  <span title={workspace.id}>#{workspace.id.slice(0, 8)}</span>
                </div>

                <div className="ws-card__footer">
                  <Link
                    className="bd-button bd-button--secondary bd-button--sm"
                    to={`/workspaces/${workspace.id}/projects`}
                  >
                    <Glyph name="project" size="sm" />
                    Открыть
                  </Link>
                  <div className="ws-card__manage">
                    {canManageWorkspace(workspace.role) ? (
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => {
                          setEditingId(workspace.id);
                          setEditName(workspace.name);
                          setConfirmDeleteId(null);
                        }}
                      >
                        Переименовать
                      </Button>
                    ) : null}
                    {canDeleteWorkspace(workspace.role) ? (
                      <Button
                        variant="danger"
                        size="sm"
                        onClick={() => {
                          setConfirmDeleteId(workspace.id);
                          setEditingId(null);
                        }}
                      >
                        Удалить workspace
                      </Button>
                    ) : null}
                  </div>
                </div>

                {editingId === workspace.id ? (
                  <div className="ws-card__edit">
                    <form
                      className="inline-form"
                      onSubmit={(event) => {
                        event.preventDefault();
                        void handleRename(workspace.id);
                      }}
                      noValidate
                    >
                      <TextField
                        id={`workspace-rename-${workspace.id}`}
                        label="Новое название"
                        value={editName}
                        onChange={setEditName}
                        required
                      />
                      <Button
                        type="submit"
                        variant="secondary"
                        size="sm"
                        loading={busyId === workspace.id}
                      >
                        Сохранить
                      </Button>
                      <Button variant="ghost" size="sm" onClick={() => setEditingId(null)}>
                        Отмена
                      </Button>
                    </form>
                  </div>
                ) : null}

                {confirmDeleteId === workspace.id ? (
                  <Alert variant="warning" title="Удалить workspace?">
                    <p>Workspace и его проекты будут удалены безвозвратно.</p>
                    <div className="bd-row bd-row--tight">
                      <Button
                        variant="danger"
                        size="sm"
                        loading={busyId === workspace.id}
                        onClick={() => void handleDelete(workspace.id)}
                      >
                        Точно удалить
                      </Button>
                      <Button variant="ghost" size="sm" onClick={() => setConfirmDeleteId(null)}>
                        Отмена
                      </Button>
                    </div>
                  </Alert>
                ) : null}
              </article>
            ))}
          </div>
        </section>
      ) : null}
    </div>
  );
}
