import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';

import { errorMessage } from '../../api/client';
import type { ModelAssignment } from '../../api/types';
import {
  Badge,
  Card,
  Glyph,
  Skeleton,
  StatusGlyph,
  Table,
  Truncate,
} from '../../design/components';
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
  const modelLabels = useMemo(
    () => new Map(models.options.map((option) => [option.id, option.label])),
    [models.options],
  );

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
    return <SurfaceLoading label="Загрузка назначений моделей…" variant="cards" />;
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
  const enabledProviders = models.providers.filter((provider) => provider.enabled).length;
  const totalModels = models.options.length;
  const availableModels = models.options.filter((option) => option.available).length;
  const providersPath = `/workspaces/${workspaceId}/providers`;
  const workspaceChain = workspaceAssignment?.model_ids ?? [];
  const workspaceEffective = workspaceAssignment?.effective_model_ids ?? [];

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

      <div className="ps-metrics">
        <div className="bd-metric">
          <span className="bd-metric__label">Провайдеров</span>
          <span className="bd-metric__value bd-num">
            {models.loading ? '…' : models.providers.length}
          </span>
          <span className="bd-metric__hint">
            {models.loading ? 'загрузка…' : `включено: ${enabledProviders}`}
          </span>
        </div>
        <div className="bd-metric">
          <span className="bd-metric__label">Моделей</span>
          <span className="bd-metric__value bd-num">{models.loading ? '…' : totalModels}</span>
          <span className="bd-metric__hint">
            {models.loading ? 'загрузка…' : `доступно: ${availableModels}`}
          </span>
        </div>
        <div className="bd-metric">
          <span className="bd-metric__label">В цепочке проекта</span>
          <span className="bd-metric__value bd-num">
            {projectAssignment.effective_model_ids.length}
          </span>
          <span className="bd-metric__hint">
            {projectAssignment.model_ids.length > 0
              ? 'своя цепочка проекта'
              : 'наследуется от workspace'}
          </span>
        </div>
      </div>

      <Card
        title="Назначение проекта"
        actions={
          <Badge variant={projectAssignment.model_ids.length > 0 ? 'accent' : 'neutral'}>
            {projectAssignment.model_ids.length > 0 ? 'переопределено' : 'от workspace'}
          </Badge>
        }
      >
        <div className="ps-chain-wrap">
          <ChainEditor
            heading="Цепочка моделей проекта"
            idPrefix="settings-project-chain"
            description="Переопределяет назначение workspace для ходов и ролей без собственной цепочки."
            options={models.options}
            chain={projectAssignment.model_ids}
            effective={projectAssignment.effective_model_ids}
            canManage={canManage}
            saving={saving}
            error={null}
            onSave={(modelIds) => save(modelIds)}
          />
        </div>
      </Card>

      <Card
        title="Назначение workspace"
        description="Общая цепочка моделей workspace по умолчанию. Изменяется на странице провайдеров."
        actions={
          <Link className="ps-inline-link" to={providersPath}>
            <span>Изменить в провайдерах</span>
            <Glyph name="arrow" size="sm" />
          </Link>
        }
      >
        <div className="ps-workspace-chain" data-testid="settings-workspace-chain">
          {workspaceChain.length > 0 ? (
            <ol className="ps-chain-steps">
              {workspaceChain.map((modelId, index) => (
                <li key={modelId} className="ps-chain-step">
                  <span className="ps-chain-step__index bd-num">{index + 1}</span>
                  <span className="bd-mono">{modelLabels.get(modelId) ?? modelId}</span>
                </li>
              ))}
            </ol>
          ) : (
            <p className="bd-muted">не задано</p>
          )}
        </div>
        {workspaceEffective.length > 0 ? (
          <p className="ps-effective-line">
            <span>Эффективная цепочка:</span>{' '}
            <span className="bd-mono">
              {workspaceEffective.map((modelId) => modelLabels.get(modelId) ?? modelId).join(' → ')}
            </span>
          </p>
        ) : null}
      </Card>

      <Card
        title="Провайдеры"
        description="Ключи не возвращаются: видна только маска."
        actions={
          <div className="ps-badges">
            {!models.loading ? (
              <Badge>
                всего: <span className="bd-num">{providerRows.length}</span>
              </Badge>
            ) : null}
            <Link className="bd-button bd-button--secondary bd-button--sm" to={providersPath}>
              <Glyph name="provider" size="sm" />
              Провайдеры
              <Glyph name="arrow" size="sm" />
            </Link>
          </div>
        }
      >
        {models.loading ? (
          <Skeleton variant="rows" count={3} label="Загрузка провайдеров…" />
        ) : providerRows.length === 0 ? (
          <SurfaceEmpty
            glyph="provider"
            title="Провайдеров нет"
            action={
              <Link className="bd-button bd-button--secondary bd-button--sm" to={providersPath}>
                Открыть провайдеры
              </Link>
            }
          >
            Провайдеры моделей настраиваются в разделе провайдеров workspace.
          </SurfaceEmpty>
        ) : (
          <div data-testid="settings-providers-table">
            <Table headers={['Провайдер', 'Ключ', 'Статус', 'Модели']}>
              {providerRows.map(({ provider, models: providerModels }) => (
                <tr key={provider.id} data-testid={`settings-provider-${provider.id}`}>
                  <td className="ps-provider-col">
                    <div className="ps-provider-cell">
                      <Truncate className="ps-provider-name">{provider.name}</Truncate>
                      <div className="ps-provider-sub">
                        <Badge variant="accent" className="bd-mono">
                          {provider.type}
                        </Badge>
                        <Truncate className="bd-mono ps-url">{provider.base_url}</Truncate>
                      </div>
                    </div>
                  </td>
                  <td className="ps-key-col">
                    <span className="bd-mono ps-mask">{provider.key_mask || '—'}</span>
                  </td>
                  <td className="ps-status-col">
                    <StatusGlyph
                      status={provider.enabled ? 'active' : 'stopped'}
                      label={provider.enabled ? 'включён' : 'выключен'}
                    />
                  </td>
                  <td className="ps-models-col">
                    {providerModels.length > 0 ? (
                      <span className="ps-badges">
                        {providerModels.map((model) => (
                          <Badge
                            key={model.id}
                            variant="neutral"
                            glyph={model.enabled ? 'done' : 'cancelled'}
                            title={model.model_id}
                            className="bd-mono"
                          >
                            {model.model_id}
                          </Badge>
                        ))}
                      </span>
                    ) : (
                      <span className="bd-muted">нет</span>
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
