import { useCallback, useEffect, useState } from 'react';

import { errorMessage } from '../../api/client';
import type { ModelAssignment } from '../../api/types';
import { Badge, Card, Table } from '../../design/components';
import { ChainEditor } from '../model-providers/ChainEditor';
import {
  fetchProjectAssignment,
  fetchWorkspaceAssignment,
  saveProjectAssignment,
} from '../model-providers/api';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useModelOptions } from './use-model-options';

export interface ModelsSectionProps {
  workspaceId: string;
  projectId: string;
  /** Право `provider.read`: без него раздел не показывается. */
  canRead: boolean;
  /** Право `provider.manage`: без него цепочка проекта не сохраняется. */
  canManage: boolean;
}

/**
 * Раздел моделей: назначение проекта, назначение workspace и провайдеры (D9).
 *
 * Значения ключей провайдеров не приходят: в таблице только маска ключа и список
 * моделей. Назначение workspace показывается для сравнения — меняется оно на
 * поверхности провайдеров.
 */
export function ModelsSection({ workspaceId, projectId, canRead, canManage }: ModelsSectionProps) {
  const [projectAssignment, setProjectAssignment] = useState<ModelAssignment | null>(null);
  const [workspaceAssignment, setWorkspaceAssignment] = useState<ModelAssignment | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const models = useModelOptions(workspaceId);

  const reload = useCallback(async () => {
    if (!workspaceId || !projectId || !canRead) {
      setLoading(false);
      return;
    }
    setLoading(true);
    try {
      const [project, workspace] = await Promise.all([
        fetchProjectAssignment(workspaceId, projectId),
        fetchWorkspaceAssignment(workspaceId),
      ]);
      setProjectAssignment(project);
      setWorkspaceAssignment(workspace);
      setError(null);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setLoading(false);
    }
  }, [workspaceId, projectId, canRead]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const save = useCallback(
    async (modelIds: string[]): Promise<void> => {
      setSaving(true);
      setSaveError(null);
      try {
        const assignment = await saveProjectAssignment(workspaceId, projectId, modelIds);
        setProjectAssignment(assignment);
      } catch (cause) {
        setSaveError(errorMessage(cause));
      } finally {
        setSaving(false);
      }
    },
    [workspaceId, projectId],
  );

  if (!canRead) {
    return (
      <SurfaceForbidden title="Нет доступа к разделу моделей" permission="provider.read">
        Провайдеры и назначения моделей в этой роли недоступны.
      </SurfaceForbidden>
    );
  }

  if (loading && !projectAssignment) {
    return <SurfaceLoading label="Загрузка назначений моделей…" />;
  }

  if (!projectAssignment) {
    return (
      <SurfaceError
        title="Назначения моделей недоступны"
        message={error}
        onRetry={() => void reload()}
      />
    );
  }

  const providerRows = models.providers.map((provider) => ({
    provider,
    models: models.models.get(provider.id) ?? [],
  }));

  return (
    <div className="ps-stack" data-testid="settings-models">
      {saveError ? (
        <div data-testid="settings-models-error">
          <SurfaceError
            title="Цепочка не сохранена"
            message={saveError}
            onRetry={() => void reload()}
          />
        </div>
      ) : null}

      <Card title="Назначение проекта">
        <ChainEditor
          heading="Цепочка моделей проекта"
          idPrefix="settings-project-chain"
          description="Цепочка проекта переопределяет назначение workspace."
          options={models.options}
          chain={projectAssignment.model_ids}
          effective={projectAssignment.effective_model_ids}
          canManage={canManage}
          saving={saving}
          error={null}
          onSave={(modelIds) => save(modelIds)}
        />
      </Card>

      <Card title="Назначение workspace">
        <p className="page__subtitle" data-testid="settings-workspace-chain">
          {workspaceAssignment && workspaceAssignment.model_ids.length > 0
            ? workspaceAssignment.model_ids.join(' → ')
            : 'не задано'}
        </p>
        {workspaceAssignment && workspaceAssignment.effective_model_ids.length > 0 ? (
          <p className="page__subtitle">
            Эффективная цепочка: {workspaceAssignment.effective_model_ids.join(' → ')}
          </p>
        ) : null}
      </Card>

      <Card title="Провайдеры" description="Ключи провайдеров не возвращаются: видна маска.">
        {providerRows.length === 0 ? (
          <SurfaceEmpty title="Провайдеров нет">
            Провайдеры моделей настраиваются в разделе провайдеров workspace.
          </SurfaceEmpty>
        ) : (
          <div data-testid="settings-providers-table">
            <Table headers={['Провайдер', 'Тип', 'Адрес', 'Ключ', 'Модели']}>
              {providerRows.map(({ provider, models: providerModels }) => (
                <tr key={provider.id} data-testid={`settings-provider-${provider.id}`}>
                  <td>{provider.name}</td>
                  <td>{provider.type}</td>
                  <td className="bd-mono">{provider.base_url}</td>
                  <td className="bd-mono">{provider.key_mask || '—'}</td>
                  <td>
                    {providerModels.length > 0 ? (
                      <span className="ps-badges">
                        {providerModels.map((model) => (
                          <Badge key={model.id}>{model.model_id}</Badge>
                        ))}
                      </span>
                    ) : (
                      'нет'
                    )}
                  </td>
                </tr>
              ))}
            </Table>
          </div>
        )}
      </Card>
    </div>
  );
}
