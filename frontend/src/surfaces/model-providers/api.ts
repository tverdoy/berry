/**
 * Клиент поверхности провайдеров моделей.
 *
 * Значение ключа провайдера не читается обратно: сервер отдаёт только маску,
 * поэтому ключ передаётся один раз — при создании или явной замене.
 * Пустое поле ключа при изменении означает «не менять»: поле не уходит в запрос вовсе.
 */

import { apiRequest } from '../../api/client';
import type {
  ConnectionCheck,
  ModelAssignment,
  ModelProvider,
  Project,
  ProviderModel,
  ProviderType,
} from '../../api/types';

/** Данные формы провайдера: ключ необязателен только при изменении; прокси опционален. */
export interface ProviderInput {
  name: string;
  type: ProviderType;
  base_url: string;
  api_key?: string;
  proxy_url?: string | null;
  enabled?: boolean;
}

/** Данные формы модели провайдера. */
export interface ProviderModelInput {
  model_id: string;
  display_name: string;
  context_window: number;
  max_output_tokens: number;
  supports_streaming: boolean;
  supports_tools: boolean;
  supports_images: boolean;
  supports_prompt_caching: boolean;
  input_price_per_million: number | null;
  output_price_per_million: number | null;
  cached_price_per_million: number | null;
  currency: string;
  enabled: boolean;
}

/** Изменение модели: идентификатор для API не меняется. */
export type ProviderModelUpdate = Partial<Omit<ProviderModelInput, 'model_id'>>;

/** Провайдеры workspace. */
export function fetchProviders(workspaceId: string): Promise<ModelProvider[]> {
  return apiRequest<ModelProvider[]>(`/workspaces/${workspaceId}/providers`);
}

/** Создание провайдера: ключ уходит один раз и больше не читается. */
export function createProvider(
  workspaceId: string,
  payload: ProviderInput,
): Promise<ModelProvider> {
  return apiRequest<ModelProvider>(`/workspaces/${workspaceId}/providers`, {
    method: 'POST',
    body: payload,
  });
}

/** Изменение провайдера. */
export function updateProvider(
  workspaceId: string,
  providerId: string,
  payload: Partial<ProviderInput>,
): Promise<ModelProvider> {
  return apiRequest<ModelProvider>(`/workspaces/${workspaceId}/providers/${providerId}`, {
    method: 'PATCH',
    body: payload,
  });
}

/** Удаление провайдера: используемая в назначении модель даёт отказ. */
export function deleteProvider(workspaceId: string, providerId: string): Promise<void> {
  return apiRequest<void>(`/workspaces/${workspaceId}/providers/${providerId}`, {
    method: 'DELETE',
  });
}

/** Модели провайдера. */
export function fetchProviderModels(
  workspaceId: string,
  providerId: string,
): Promise<ProviderModel[]> {
  return apiRequest<ProviderModel[]>(`/workspaces/${workspaceId}/providers/${providerId}/models`);
}

/** Создание модели провайдера. */
export function createProviderModel(
  workspaceId: string,
  providerId: string,
  payload: ProviderModelInput,
): Promise<ProviderModel> {
  return apiRequest<ProviderModel>(`/workspaces/${workspaceId}/providers/${providerId}/models`, {
    method: 'POST',
    body: payload,
  });
}

/** Изменение модели провайдера. */
export function updateProviderModel(
  workspaceId: string,
  providerId: string,
  modelId: string,
  payload: ProviderModelUpdate,
): Promise<ProviderModel> {
  return apiRequest<ProviderModel>(
    `/workspaces/${workspaceId}/providers/${providerId}/models/${modelId}`,
    { method: 'PATCH', body: payload },
  );
}

/** Удаление модели провайдера. */
export function deleteProviderModel(
  workspaceId: string,
  providerId: string,
  modelId: string,
): Promise<void> {
  return apiRequest<void>(`/workspaces/${workspaceId}/providers/${providerId}/models/${modelId}`, {
    method: 'DELETE',
  });
}

/** Проверка подключения: успех или тип ошибки, без значения ключа. */
export function checkProviderConnection(
  workspaceId: string,
  providerId: string,
): Promise<ConnectionCheck> {
  return apiRequest<ConnectionCheck>(`/workspaces/${workspaceId}/providers/${providerId}/check`, {
    method: 'POST',
  });
}

/** Назначение цепочки на workspace. */
export function fetchWorkspaceAssignment(workspaceId: string): Promise<ModelAssignment> {
  return apiRequest<ModelAssignment>(`/workspaces/${workspaceId}/model-assignments`);
}

/** Сохранение цепочки на workspace: от одной до пяти моделей, порядок значим. */
export function saveWorkspaceAssignment(
  workspaceId: string,
  modelIds: string[],
): Promise<ModelAssignment> {
  return apiRequest<ModelAssignment>(`/workspaces/${workspaceId}/model-assignments`, {
    method: 'PUT',
    body: { model_ids: modelIds },
  });
}

/** Назначение цепочки на проект. */
export function fetchProjectAssignment(
  workspaceId: string,
  projectId: string,
): Promise<ModelAssignment> {
  return apiRequest<ModelAssignment>(
    `/workspaces/${workspaceId}/projects/${projectId}/model-assignments`,
  );
}

/** Сохранение цепочки на проект: переопределяет назначение workspace. */
export function saveProjectAssignment(
  workspaceId: string,
  projectId: string,
  modelIds: string[],
): Promise<ModelAssignment> {
  return apiRequest<ModelAssignment>(
    `/workspaces/${workspaceId}/projects/${projectId}/model-assignments`,
    { method: 'PUT', body: { model_ids: modelIds } },
  );
}

/** Проекты workspace: список для выбора переопределения цепочки. */
export function fetchProjects(workspaceId: string): Promise<Project[]> {
  return apiRequest<Project[]>(`/workspaces/${workspaceId}/projects`);
}
