import { useState } from 'react';
import type { FormEvent } from 'react';
import { Link, useNavigate } from 'react-router-dom';

import { apiFieldError, errorMessage } from '../../api/client';
import type { Project, ProjectVisibility } from '../../api/types';
import { formatDateTime, formatRelative, plural } from '../../app/format';
import { canManageProjects } from '../../app/permissions';
import { useSession } from '../../app/session/session-context';
import { useResource } from '../../app/use-resource';
import { useWorkspaceId } from '../../app/use-workspace-id';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  Card,
  Dialog,
  EmptyState,
  ErrorState,
  Glyph,
  SectionHeading,
  SelectField,
  Skeleton,
  SurfaceHeader,
  TextField,
} from '../../design/components';
import { framePath } from '../../design/glyphs';
import { createProject, deleteProject, fetchProjects, updateProject } from './api';
import { projectCoverFrame } from './project-cover';

const VISIBILITY_OPTIONS = [
  { value: 'workspace', label: 'workspace — виден всем участникам' },
  { value: 'restricted', label: 'restricted — только для явно добавленных' },
];

/** Проекты workspace: сетка карточек с битмап-обложкой и управление по правам owner и admin. */
export function ProjectsPage() {
  const workspaceId = useWorkspaceId();
  const navigate = useNavigate();
  const { workspaces } = useSession();
  const role = useWorkspaceRole(workspaceId);
  const canManage = canManageProjects(role);
  const workspaceName = workspaces.find((item) => item.workspace_id === workspaceId)?.name ?? null;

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
  const [pendingDelete, setPendingDelete] = useState<Project | null>(null);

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
      setPendingDelete(null);
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const projects = resource.data ?? [];
  const restrictedCount = projects.filter((item) => item.visibility === 'restricted').length;
  const firstLoad = resource.loading && resource.data === null && !resource.error;

  return (
    <div className="page">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="project" size="sm" />
            <span>Workspace</span>
            {workspaceName ? (
              <span className="bd-surface-header__context">{workspaceName}</span>
            ) : null}
          </>
        }
        title="Проекты"
        badges={role ? <Badge variant="accent">{role}</Badge> : null}
        meta={
          resource.data ? (
            <>
              <span className="bd-num">
                {plural(projects.length, 'проект', 'проекта', 'проектов')}
              </span>
              {restrictedCount > 0 ? (
                <span className="bd-num">{restrictedCount} ограниченных</span>
              ) : null}
              <span>Создавать и изменять проекты могут owner и admin.</span>
            </>
          ) : (
            'Проекты workspace. Создавать и изменять проекты могут owner и admin.'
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

      {canManage ? (
        <Card className="ws-form-card">
          <div className="ws-form-card__head">
            <h2 className="ws-form-card__title">Новый проект</h2>
            <span className="ws-form-card__hint">
              После создания откроются доска задач, ассистент и тулзы.
            </span>
          </div>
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
        <ErrorState title="Не удалось загрузить проекты" onRetry={() => void resource.reload()}>
          {resource.error}
        </ErrorState>
      ) : null}

      {firstLoad ? <Skeleton variant="cards" count={6} label="Загрузка проектов…" /> : null}

      {!resource.loading && !resource.error && projects.length === 0 ? (
        <EmptyState
          glyph="project"
          title="Проектов пока нет"
          description={
            canManage
              ? 'Создайте первый проект выше, чтобы открыть доску задач и ассистента.'
              : 'Проекты появятся здесь, когда их создаст владелец или администратор workspace.'
          }
        />
      ) : null}

      {projects.length > 0 ? (
        <section className="bd-section">
          <SectionHeading title="Все проекты" count={projects.length} />
          <div className="proj-grid">
            {projects.map((project) => {
              const boardPath = `/workspaces/${workspaceId}/projects/${project.id}/board`;
              const coverPath = framePath(projectCoverFrame(project.name));
              const isEditing = editingId === project.id;

              return (
                <article key={project.id} className="proj-card" data-testid="project-row">
                  <Link
                    to={boardPath}
                    className="proj-card__cover bd-dither bd-dither--6"
                    aria-label={`Открыть доску проекта ${project.name}`}
                  >
                    <span className="proj-card__emblem" aria-hidden="true">
                      <svg
                        className="proj-card__bitmap"
                        viewBox="0 0 8 8"
                        shapeRendering="crispEdges"
                      >
                        <path d={coverPath} />
                      </svg>
                    </span>
                    <span className="proj-card__cover-meta">
                      <Badge
                        variant={project.visibility === 'restricted' ? 'accent' : 'neutral'}
                        glyph={project.visibility === 'restricted' ? 'lock' : null}
                      >
                        {project.visibility}
                      </Badge>
                      <span className="proj-card__id" title={project.id}>
                        #{project.id.slice(0, 8)}
                      </span>
                    </span>
                  </Link>

                  {isEditing ? (
                    <div className="proj-card__edit">
                      <TextField
                        id={`project-rename-${project.id}`}
                        label="Название"
                        value={editName}
                        onChange={setEditName}
                      />
                      <SelectField
                        id={`project-visibility-${project.id}`}
                        label="Видимость"
                        value={editVisibility}
                        onChange={(value) => setEditVisibility(value as ProjectVisibility)}
                        options={VISIBILITY_OPTIONS}
                      />
                      <div className="bd-row bd-row--tight">
                        <Button
                          variant="secondary"
                          size="sm"
                          loading={busyId === project.id}
                          onClick={() => void handleUpdate(project)}
                        >
                          Сохранить
                        </Button>
                        <Button variant="ghost" size="sm" onClick={() => setEditingId(null)}>
                          Отмена
                        </Button>
                      </div>
                    </div>
                  ) : (
                    <>
                      <div className="proj-card__body">
                        <Link to={boardPath} className="proj-card__title" title={project.name}>
                          {project.name}
                        </Link>
                        <div className="proj-card__meta">
                          <span title={formatDateTime(project.created_at)}>
                            создан {formatRelative(project.created_at)}
                          </span>
                        </div>
                      </div>

                      <footer className="proj-card__footer">
                        <div className="proj-card__quick">
                          <Link
                            to={boardPath}
                            className="bd-button bd-button--secondary bd-button--sm"
                          >
                            <Glyph name="board" size="sm" />
                            Доска
                          </Link>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() =>
                              navigate(
                                `/workspaces/${workspaceId}/projects/${project.id}/assistant`,
                              )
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
                        </div>

                        <div className="proj-card__manage">
                          {canManage ? (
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
                                onClick={() => setPendingDelete(project)}
                              >
                                Удалить
                              </Button>
                            </>
                          ) : (
                            <span className="ws-readonly-note">только чтение</span>
                          )}
                        </div>
                      </footer>
                    </>
                  )}
                </article>
              );
            })}
          </div>
        </section>
      ) : null}

      <Dialog
        open={pendingDelete !== null}
        onClose={() => setPendingDelete(null)}
        title="Удалить проект?"
        description={
          pendingDelete
            ? `Проект «${pendingDelete.name}», его задачи и артефакты будут удалены безвозвратно.`
            : undefined
        }
        testId="project-delete-dialog"
        footer={
          <>
            <Button variant="ghost" size="sm" onClick={() => setPendingDelete(null)}>
              Отмена
            </Button>
            <Button
              variant="danger"
              size="sm"
              loading={pendingDelete !== null && busyId === pendingDelete.id}
              onClick={() => {
                if (pendingDelete) {
                  void handleDelete(pendingDelete);
                }
              }}
            >
              Удалить
            </Button>
          </>
        }
      />
    </div>
  );
}
