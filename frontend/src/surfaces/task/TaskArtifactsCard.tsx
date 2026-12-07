import type { Artifact } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { Badge, Card } from '../../design/components';
import { ARTIFACT_KIND_LABELS } from './labels';

export interface TaskArtifactsCardProps {
  artifacts: Artifact[];
}

/**
 * Артефакты задачи: вид, название и содержимое или адрес (D9).
 */
export function TaskArtifactsCard({ artifacts }: TaskArtifactsCardProps) {
  return (
    <Card title="Артефакты" description="Результаты работы ролей по задаче.">
      {artifacts.length === 0 ? (
        <p className="task-empty" data-testid="task-artifacts-empty">
          Артефактов пока нет.
        </p>
      ) : (
        <ul className="task-artifacts">
          {artifacts.map((artifact) => (
            <li key={artifact.id} className="task-artifact" data-testid="task-artifact">
              <div className="task-artifact__head">
                <Badge variant="accent">{ARTIFACT_KIND_LABELS[artifact.kind]}</Badge>
                <span className="task-artifact__title">{artifact.title}</span>
                <span className="task-artifact__date">{formatDateTime(artifact.created_at)}</span>
              </div>
              {artifact.url ? (
                <a
                  className="task-artifact__url"
                  href={artifact.url}
                  target="_blank"
                  rel="noreferrer"
                >
                  {artifact.url}
                </a>
              ) : null}
              {artifact.content ? (
                <pre className="task-artifact__content bd-mono">{artifact.content}</pre>
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
