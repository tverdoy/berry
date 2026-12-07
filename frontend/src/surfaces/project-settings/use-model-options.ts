import { useEffect, useMemo, useRef, useState } from 'react';

import { errorMessage } from '../../api/client';
import type { ModelProvider, ProviderModel } from '../../api/types';
import { fetchProviderModels, fetchProviders } from '../model-providers/api';

/** Модель цепочки: идентификатор, подпись и признак доступности. */
export interface ModelOption {
  id: string;
  /** Подпись модели: провайдер и идентификатор модели. */
  label: string;
  /** Модель и её провайдер включены — только такие модели используются в ходе. */
  available: boolean;
}

export interface ModelOptionsState {
  options: ModelOption[];
  providers: ModelProvider[];
  models: Map<string, ProviderModel[]>;
  loading: boolean;
  error: string | null;
}

/**
 * Провайдеры workspace и их модели: источник вариантов цепочек моделей.
 *
 * Значения ключей провайдеров не приходят: сервер отдаёт только маску, поэтому
 * секретов в списке моделей нет.
 */
export function useModelOptions(workspaceId: string): ModelOptionsState {
  const [providers, setProviders] = useState<ModelProvider[]>([]);
  const [models, setModels] = useState<Map<string, ProviderModel[]>>(new Map());
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const requestRef = useRef(0);

  useEffect(() => {
    if (!workspaceId) {
      setLoading(false);
      return;
    }
    const requestId = ++requestRef.current;
    setLoading(true);
    void (async () => {
      try {
        const list = await fetchProviders(workspaceId);
        const modelsByProvider = new Map<string, ProviderModel[]>();
        await Promise.all(
          list.map(async (provider) => {
            const providerModels = await fetchProviderModels(workspaceId, provider.id);
            modelsByProvider.set(provider.id, providerModels);
          }),
        );
        if (requestId !== requestRef.current) {
          return;
        }
        setProviders(list);
        setModels(modelsByProvider);
        setError(null);
      } catch (cause) {
        if (requestId !== requestRef.current) {
          return;
        }
        setProviders([]);
        setModels(new Map());
        setError(errorMessage(cause));
      } finally {
        if (requestId === requestRef.current) {
          setLoading(false);
        }
      }
    })();
    return () => {
      requestRef.current += 1;
    };
  }, [workspaceId]);

  const options = useMemo<ModelOption[]>(
    () =>
      providers.flatMap((provider) =>
        (models.get(provider.id) ?? []).map((model) => ({
          id: model.id,
          label: `${provider.name} / ${model.model_id}`,
          available: model.enabled && provider.enabled,
        })),
      ),
    [providers, models],
  );

  return { options, providers, models, loading, error };
}
