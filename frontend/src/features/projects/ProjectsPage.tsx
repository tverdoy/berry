import { useState } from 'react';
import type { FormEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import { apiFieldError, errorMessage } from '../../api/client';
import type { Project, ProjectVisibility } from '../../api/types';
import { canManageProjects } from '../../app/permissions';
import { formatDateTime } from '../../app/format';
import { useResource } from '../../app/use-resource';
import { useWorkspaceId } from '../../app/use-workspace-id';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Alert, Badge, Button, Card, SelectField, Table, TextField } from '../../design/components';
import { createProject, deleteProject, fetchProjects, updateProject } from './api';

const VISIBILITY_OPTIONS = [
  { value: 'workspace', label: 'workspace — виден всем участникам' },
  { value: 'restricted', label: 'restricted — только для явно добавленных' },
];

/** Проекты workspace: список и создание по правам owner и admin. */
export function ProjectsPage() {
  const workspaceId = useWorkspaceId();
  const navigate = useNavigate();
  const role = useWorkspaceRole(workspaceId);
  const canManage = canManageProjects(role);

  const resource = useResource(
    () => (workspaceId ? fetchProjects(workspaceId) : Promise.resolve([])),
    [workspaceId],
  );
  const [name, setName] = useState('');
  const [visibility, setVisibility] = useState<ProjectVisibility>('workspace');
  const [creating, setCreating] = useState(false);
  const [nameError, setNameError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editName, setEditName] = useState('');
  const [editVisibility, setEditVisibility] = useState<ProjectVisibility>('workspace');
  const [busyId, setBusyId] = useState<string | null>(null);

  const handleCreate = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setCreating(true);
    setActionError(null);
    setNameError(null);
    try {
      await createProject(workspaceId, name, visibility);
      setName('');
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
      setNameError(apiFieldError(cause, 'name') ?? null);
    } finally {
      setCreating(false);
    }
  };

  const handleUpdate = async (project: Project) => {
    setBusyId(project.id);
    setActionError(null);
    try {
      await updateProject(workspaceId, project.id, editName, editVisibility);
      setEditingId(null);
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (project: Project) => {
    setBusyId(project.id);
    setActionError(null);
    try {
      await deleteProject(workspaceId, project.id);
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const projects = resource.data ?? [];

  return (
    <div className="page">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Проекты</h1>
          {role ? <Badge variant="accent">{role}</Badge> : null}
        </div>
        <p className="page__subtitle">
          Проекты workspace. Создавать и изменять проекты могут owner и admin.
        </p>
      </header>

      {actionError ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {actionError}
        </Alert>
      ) : null}

      {canManage ? (
        <Card title="Новый проект">
          <form className="inline-form" onSubmit={(event) => void handleCreate(event)} noValidate>
            <TextField
              id="project-name"
              label="Название"
              value={name}
              onChange={setName}
              required
              error={nameError}
              placeholder="Внутренний портал"
            />
            <SelectField
              id="project-visibility"
              label="Видимость"
              value={visibility}
              onChange={(value) => setVisibility(value as ProjectVisibility)}
              options={VISIBILITY_OPTIONS}
            />
            <Button type="submit" variant="primary" loading={creating}>
              Создать проект
            </Button>
          </form>
        </Card>
      ) : null}

      {resource.error ? (
        <Alert variant="error" title="Не удалось загрузить проекты" role="alert">
          {resource.error}
        </Alert>
      ) : null}

      <Table headers={['Проект', 'Видимость', 'Создан', 'Действия']} empty="Проектов пока нет">
        {projects.map((project) => (
          <tr key={project.id} data-testid="project-row">
            <td>
              {editingId === project.id ? (
                <TextField
                  id={`project-rename-${project.id}`}
                  label="Название"
                  value={editName}
                  onChange={setEditName}
                />
              ) : (
                project.name
              )}
            </td>
            <td>
              {editingId === project.id ? (
                <SelectField
                  id={`project-visibility-${project.id}`}
                  label="Видимость"
                  value={editVisibility}
                  onChange={(value) => setEditVisibility(value as ProjectVisibility)}
                  options={VISIBILITY_OPTIONS}
                />
              ) : (
                <Badge>{project.visibility}</Badge>
              )}
            </td>
            <td className="bd-mono">{formatDateTime(project.created_at)}</td>
            <td>
              <div className="bd-table__actions">
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() =>
                    navigate(`/workspaces/${workspaceId}/projects/${project.id}/assistant`)
                  }
                >
                  Чат агента
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() =>
                    navigate(`/workspaces/${workspaceId}/projects/${project.id}/tools`)
                  }
                >
                  Тулзы
                </Button>
                {canManage ? (
                  editingId === project.id ? (
                    <>
                      <Button
                        variant="primary"
                        size="sm"
                        loading={busyId === project.id}
                        onClick={() => void handleUpdate(project)}
                      >
                        Сохранить
                      </Button>
                      <Button variant="ghost" size="sm" onClick={() => setEditingId(null)}>
                        Отмена
                      </Button>
                    </>
                  ) : (
                    <>
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => {
                          setEditingId(project.id);
                          setEditName(project.name);
                          setEditVisibility(project.visibility);
                        }}
                      >
                        Изменить
                      </Button>
                      <Button
                        variant="danger"
                        size="sm"
                        loading={busyId === project.id}
                        onClick={() => void handleDelete(project)}
                      >
                        Удалить
                      </Button>
                    </>
                  )
                ) : (
                  <span className="page__subtitle">только чтение</span>
                )}
              </div>
            </td>
          </tr>
        ))}
      </Table>
    </div>
  );
}
