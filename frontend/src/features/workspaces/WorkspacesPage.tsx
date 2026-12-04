import { useState } from 'react';
import type { FormEvent } from 'react';
import { Link } from 'react-router-dom';

import { apiFieldError, errorMessage } from '../../api/client';
import { canDeleteWorkspace, canManageWorkspace } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useSession } from '../../app/session/session-context';
import { Alert, Badge, Button, Card, TextField } from '../../design/components';
import { createWorkspace, deleteWorkspace, fetchWorkspaces, renameWorkspace } from './api';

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

  return (
    <div className="page">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Workspaces</h1>
        </div>
        <p className="page__subtitle">
          Пространства команды: проекты, участники, приглашения и сессии.
        </p>
      </header>

      {actionError ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {actionError}
        </Alert>
      ) : null}

      <Card title="Новый workspace" description="Создатель становится владельцем workspace.">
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
        <Alert variant="error" title="Не удалось загрузить список workspaces" role="alert">
          {resource.error}
        </Alert>
      ) : null}

      <div className="workspace-list">
        {workspaces.map((workspace) => (
          <div key={workspace.id} data-testid="workspace-item">
            <Card
              title={workspace.name}
              description={workspace.slug}
              actions={workspace.role ? <Badge variant="accent">{workspace.role}</Badge> : null}
            >
              <div className="workspace-row">
                <div className="bd-row">
                  <Link
                    className="bd-button bd-button--secondary"
                    to={`/workspaces/${workspace.id}/projects`}
                  >
                    Открыть
                  </Link>
                  {canManageWorkspace(workspace.role) ? (
                    <Button
                      variant="ghost"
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
                  <Button type="submit" variant="primary" loading={busyId === workspace.id}>
                    Сохранить
                  </Button>
                  <Button variant="ghost" onClick={() => setEditingId(null)}>
                    Отмена
                  </Button>
                </form>
              ) : null}

              {confirmDeleteId === workspace.id ? (
                <Alert variant="warning" title="Удалить workspace?">
                  <p>Workspace и его проекты будут удалены безвозвратно.</p>
                  <div className="bd-row bd-row--tight">
                    <Button
                      variant="danger"
                      loading={busyId === workspace.id}
                      onClick={() => void handleDelete(workspace.id)}
                    >
                      Точно удалить
                    </Button>
                    <Button variant="ghost" onClick={() => setConfirmDeleteId(null)}>
                      Отмена
                    </Button>
                  </div>
                </Alert>
              ) : null}
            </Card>
          </div>
        ))}

        {!resource.loading && workspaces.length === 0 && !resource.error ? (
          <Card title="Пока нет workspaces">
            <p className="page__subtitle">
              Создайте первый workspace, чтобы добавить проекты и участников.
            </p>
          </Card>
        ) : null}
      </div>
    </div>
  );
}
