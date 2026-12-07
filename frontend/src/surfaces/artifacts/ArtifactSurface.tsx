import { Link, useParams } from 'react-router-dom';

import { getArtifact } from '../../api/office';
import type { Artifact } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { canReadArtifacts } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Badge, Card } from '../../design/components';
import { useSurfaceParams } from '../surface-params';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { toArtifactView, toDiffMetadata } from './artifact-view';
import './artifacts.css';

/**
 * Поверхность артефакта (D6).
 *
 * Spec и отчёты показываются как текст, diff — построчным списком, pull request —
 * карточкой с номером, адресом и ветками. Содержимое артефакта отображается как
 * текст: разметка не выполняется.
 */

/** Названия видов артефакта. */
const ARTIFACT_KIND_LABELS: Record<string, string> = {
  spec: 'спецификация',
  report: 'отчёт',
  diff: 'diff',
  pull_request: 'pull request',
  link: 'ссылка',
  file: 'файл',
};

export function ArtifactSurface() {
  const params = useParams<{
    workspaceId: string;
    projectId: string;
    taskId: string;
    artifactId: string;
  }>();
  // Маршрут оболочки — сплат: вложенные идентификаторы приходят из реестра.
  const surfaceParams = useSurfaceParams();
  const workspaceId = params.workspaceId ?? '';
  const projectId = params.projectId ?? '';
  const taskId = params.taskId || surfaceParams.taskId || '';
  const artifactId = params.artifactId || surfaceParams.artifactId || '';
  const role = useWorkspaceRole(workspaceId);
  const canRead = canReadArtifacts(role);

  const resource = useResource<Artifact | null>(
    () => (canRead && artifactId ? getArtifact(artifactId) : Promise.resolve(null)),
    [artifactId, canRead],
  );

  const artifact = resource.data;
  const view = artifact ? toArtifactView(artifact) : null;
  const taskPath = `/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`;

  if (!artifactId) {
    return (
      <div className="page" data-testid="artifact-surface">
        <SurfaceEmpty title="Артефакт не указан">
          В адресе поверхности нет идентификатора артефакта.
        </SurfaceEmpty>
      </div>
    );
  }

  if (!canRead) {
    return (
      <div className="page" data-testid="artifact-surface">
        <SurfaceForbidden title="Нет доступа к артефакту" permission="artifact.read">
          Чтение артефактов в этой роли недоступно.
        </SurfaceForbidden>
      </div>
    );
  }

  if (resource.loading && !artifact) {
    return (
      <div className="page" data-testid="artifact-surface">
        <SurfaceLoading label="Загрузка артефакта…" />
      </div>
    );
  }

  if (!artifact || !view) {
    return (
      <div className="page" data-testid="artifact-surface">
        <SurfaceError
          title="Артефакт недоступен"
          message={resource.error}
          onRetry={() => void resource.reload()}
        />
      </div>
    );
  }

  const diffMeta = toDiffMetadata(artifact.metadata ?? {});

  return (
    <div className="page" data-testid="artifact-surface" data-kind={artifact.kind}>
      <header className="page__header">
        <div className="page__title-row">
          <h1>{artifact.title}</h1>
          <div className="bd-row bd-row--tight">
            <Badge variant="accent">{ARTIFACT_KIND_LABELS[artifact.kind] ?? artifact.kind}</Badge>
            <span className="page__subtitle">{formatDateTime(artifact.created_at)}</span>
          </div>
        </div>
        {taskId ? (
          <Link className="page__subtitle" to={taskPath} data-testid="artifact-task-link">
            Артефакты задачи
          </Link>
        ) : null}
      </header>

      {view.truncated ? (
        <div data-testid="artifact-truncated">
          <Card title="Содержимое обрезано">
            <p className="page__subtitle">
              Показана часть содержимого
              {view.fullSize ? ` (полный размер: ${view.fullSize} байт)` : ''}.
            </p>
          </Card>
        </div>
      ) : null}

      {artifact.kind === 'diff' && view.diff ? (
        <Card
          title="Diff"
          description={`Добавлено строк: ${diffMeta.added_lines ?? view.diff.added}, удалено строк: ${diffMeta.removed_lines ?? view.diff.removed}`}
        >
          <div className="af-diff" data-testid="artifact-diff">
            {view.diff.lines.map((line, index) => (
              <div
                key={index}
                className={'af-diff__line af-diff__line--' + line.kind}
                data-kind={line.kind}
                data-testid={'artifact-diff-line-' + line.kind}
              >
                <span className="af-diff__prefix" aria-hidden="true">
                  {line.prefix}
                </span>
                <span className="af-diff__text">{line.text}</span>
              </div>
            ))}
          </div>
        </Card>
      ) : null}

      {artifact.kind === 'pull_request' && view.pullRequest ? (
        <div data-testid="artifact-pull-request">
          <Card title="Pull request">
            <dl className="af-meta">
              <div className="af-meta__row">
                <dt>Провайдер</dt>
                <dd data-testid="artifact-pr-provider">{view.pullRequest.provider ?? '—'}</dd>
              </div>
              <div className="af-meta__row">
                <dt>Репозиторий</dt>
                <dd data-testid="artifact-pr-repository">{view.pullRequest.repository ?? '—'}</dd>
              </div>
              <div className="af-meta__row">
                <dt>Номер</dt>
                <dd data-testid="artifact-pr-number">{view.pullRequest.number ?? '—'}</dd>
              </div>
              <div className="af-meta__row">
                <dt>Адрес</dt>
                <dd data-testid="artifact-pr-url">
                  {view.pullRequest.url ? (
                    <a href={view.pullRequest.url} target="_blank" rel="noreferrer">
                      {view.pullRequest.url}
                    </a>
                  ) : (
                    '—'
                  )}
                </dd>
              </div>
              <div className="af-meta__row">
                <dt>Ветки</dt>
                <dd data-testid="artifact-pr-branches">
                  {view.pullRequest.head_branch ?? '—'} → {view.pullRequest.base_branch ?? '—'}
                </dd>
              </div>
            </dl>
          </Card>
        </div>
      ) : null}

      {artifact.kind !== 'diff' && artifact.kind !== 'pull_request' ? (
        <Card title="Содержимое">
          {artifact.content ? (
            <pre className="af-content bd-mono" data-testid="artifact-content">
              {artifact.content}
            </pre>
          ) : (
            <SurfaceEmpty title="Содержимого нет">
              Артефакт не содержит текста: доступен только адрес.
            </SurfaceEmpty>
          )}
        </Card>
      ) : null}

      {artifact.url ? (
        <a
          className="page__subtitle"
          href={artifact.url}
          target="_blank"
          rel="noreferrer"
          data-testid="artifact-url"
        >
          {artifact.url}
        </a>
      ) : null}
    </div>
  );
}
