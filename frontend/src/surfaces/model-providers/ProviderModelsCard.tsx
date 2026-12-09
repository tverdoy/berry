import { useState } from 'react';
import type { FormEvent } from 'react';

import { apiFieldError, errorMessage } from '../../api/client';
import type { ModelProvider, ProviderModel } from '../../api/types';
import {
  Alert,
  Badge,
  Button,
  Card,
  CheckboxField,
  EmptyState,
  SectionHeading,
  SelectField,
  Table,
  TextField,
  Truncate,
} from '../../design/components';
import { createProviderModel, deleteProviderModel, updateProviderModel } from './api';
import { NumberField } from './fields';

const CURRENCY_OPTIONS = [{ value: 'USD', label: 'USD' }];

interface ModelDraft {
  modelId: string;
  displayName: string;
  contextWindow: string;
  maxOutputTokens: string;
  supportsStreaming: boolean;
  supportsTools: boolean;
  supportsImages: boolean;
  supportsPromptCaching: boolean;
  inputPrice: string;
  outputPrice: string;
  cachedPrice: string;
  enabled: boolean;
}

const EMPTY_DRAFT: ModelDraft = {
  modelId: '',
  displayName: '',
  contextWindow: '128000',
  maxOutputTokens: '4096',
  supportsStreaming: true,
  supportsTools: false,
  supportsImages: false,
  supportsPromptCaching: false,
  inputPrice: '',
  outputPrice: '',
  cachedPrice: '',
  enabled: true,
};

function draftFromModel(model: ProviderModel): ModelDraft {
  return {
    modelId: model.model_id,
    displayName: model.display_name,
    contextWindow: String(model.context_window),
    maxOutputTokens: String(model.max_output_tokens),
    supportsStreaming: model.supports_streaming,
    supportsTools: model.supports_tools,
    supportsImages: model.supports_images,
    supportsPromptCaching: model.supports_prompt_caching,
    inputPrice: model.input_price_per_million === null ? '' : String(model.input_price_per_million),
    outputPrice:
      model.output_price_per_million === null ? '' : String(model.output_price_per_million),
    cachedPrice:
      model.cached_price_per_million === null ? '' : String(model.cached_price_per_million),
    enabled: model.enabled,
  };
}

/** Цена из поля: пустое значение означает «цена не задана». */
function parsePrice(value: string): number | null {
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
}

function formatPrice(value: number | null): string {
  return value === null ? 'не задана' : String(value);
}

export interface ProviderModelsCardProps {
  workspaceId: string;
  provider: ModelProvider;
  models: ProviderModel[];
  canManage: boolean;
  onChanged: () => Promise<void>;
}

/**
 * Модели провайдера: параметры, флаги capability и цены за миллион токенов.
 */
export function ProviderModelsCard({
  workspaceId,
  provider,
  models,
  canManage,
  onChanged,
}: ProviderModelsCardProps) {
  const [editingModel, setEditingModel] = useState<ProviderModel | null>(null);
  const [draft, setDraft] = useState<ModelDraft>(EMPTY_DRAFT);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string | undefined>>({});
  const [busyModelId, setBusyModelId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);

  const startCreate = () => {
    setEditingModel(null);
    setDraft(EMPTY_DRAFT);
    setError(null);
    setFieldErrors({});
  };

  const startEdit = (model: ProviderModel) => {
    setEditingModel(model);
    setDraft(draftFromModel(model));
    setError(null);
    setFieldErrors({});
  };

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitting(true);
    setError(null);
    setFieldErrors({});

    const contextWindow = Number(draft.contextWindow);
    const maxOutputTokens = Number(draft.maxOutputTokens);
    const prices = {
      input: parsePrice(draft.inputPrice),
      output: parsePrice(draft.outputPrice),
      cached: parsePrice(draft.cachedPrice),
    };

    const localErrors: Record<string, string | undefined> = {};
    if (!draft.modelId.trim()) {
      localErrors['model_id'] = 'Укажите идентификатор модели для API';
    }
    if (!draft.displayName.trim()) {
      localErrors['display_name'] = 'Укажите отображаемое название';
    }
    if (!Number.isFinite(contextWindow) || contextWindow <= 0) {
      localErrors['context_window'] = 'Окно контекста должно быть больше нуля';
    }
    if (!Number.isFinite(maxOutputTokens) || maxOutputTokens <= 0) {
      localErrors['max_output_tokens'] = 'Лимит выходных токенов должен быть больше нуля';
    }
    if (prices.input !== null && prices.input < 0) {
      localErrors['input_price_per_million'] = 'Цена не может быть отрицательной';
    }
    if (prices.output !== null && prices.output < 0) {
      localErrors['output_price_per_million'] = 'Цена не может быть отрицательной';
    }
    if (prices.cached !== null && prices.cached < 0) {
      localErrors['cached_price_per_million'] = 'Цена не может быть отрицательной';
    }
    if (Object.values(localErrors).some((item) => item !== undefined)) {
      setFieldErrors(localErrors);
      setSubmitting(false);
      return;
    }

    try {
      if (editingModel) {
        await updateProviderModel(workspaceId, provider.id, editingModel.id, {
          display_name: draft.displayName.trim(),
          context_window: contextWindow,
          max_output_tokens: maxOutputTokens,
          supports_streaming: draft.supportsStreaming,
          supports_tools: draft.supportsTools,
          supports_images: draft.supportsImages,
          supports_prompt_caching: draft.supportsPromptCaching,
          input_price_per_million: prices.input,
          output_price_per_million: prices.output,
          cached_price_per_million: prices.cached,
          enabled: draft.enabled,
        });
      } else {
        await createProviderModel(workspaceId, provider.id, {
          model_id: draft.modelId.trim(),
          display_name: draft.displayName.trim(),
          context_window: contextWindow,
          max_output_tokens: maxOutputTokens,
          supports_streaming: draft.supportsStreaming,
          supports_tools: draft.supportsTools,
          supports_images: draft.supportsImages,
          supports_prompt_caching: draft.supportsPromptCaching,
          input_price_per_million: prices.input,
          output_price_per_million: prices.output,
          cached_price_per_million: prices.cached,
          currency: 'USD',
          enabled: draft.enabled,
        });
      }
      startCreate();
      await onChanged();
    } catch (cause) {
      setError(errorMessage(cause));
      setFieldErrors({
        model_id: apiFieldError(cause, 'model_id'),
        display_name: apiFieldError(cause, 'display_name'),
        context_window: apiFieldError(cause, 'context_window'),
        max_output_tokens: apiFieldError(cause, 'max_output_tokens'),
        currency: apiFieldError(cause, 'currency'),
      });
    } finally {
      setSubmitting(false);
    }
  };

  const handleToggle = async (model: ProviderModel) => {
    setBusyModelId(model.id);
    setError(null);
    try {
      await updateProviderModel(workspaceId, provider.id, model.id, { enabled: !model.enabled });
      await onChanged();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusyModelId(null);
    }
  };

  const handleDelete = async (model: ProviderModel) => {
    setBusyModelId(model.id);
    setError(null);
    try {
      await deleteProviderModel(workspaceId, provider.id, model.id);
      setConfirmDeleteId(null);
      if (editingModel?.id === model.id) {
        startCreate();
      }
      await onChanged();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusyModelId(null);
    }
  };

  return (
    <Card className="mp-form-card">
      <div className="mp-form-header">
        <SectionHeading title={`Модели · ${provider.name}`} count={models.length} />
        <p className="mp-form-desc">
          Параметры модели, флаги capability и цены за миллион токенов.
        </p>
      </div>

      {models.length === 0 ? (
        <EmptyState
          compact
          glyph="provider"
          title="Моделей пока нет"
          description="Добавьте модель ниже, чтобы использовать её в цепочках fallback."
        />
      ) : (
        <div className="mp-models-table">
          <Table headers={['Модель', 'Флаги', 'Лимиты', 'Цены за млн', 'Статус', 'Действия']}>
            {models.map((model) => (
              <tr key={model.id} data-testid="model-row">
                <td>
                  <div className="mp-model-identity">
                    <Truncate>{model.display_name}</Truncate>
                    <Truncate className="bd-mono mp-muted">{model.model_id}</Truncate>
                  </div>
                </td>
                <td>
                  <div className="mp-flags">
                    {model.supports_streaming ? <Badge>поток</Badge> : null}
                    {model.supports_tools ? <Badge variant="accent">тулзы</Badge> : null}
                    {model.supports_images ? <Badge>изображения</Badge> : null}
                    {model.supports_prompt_caching ? <Badge>кэш промпта</Badge> : null}
                  </div>
                </td>
                <td>
                  <div className="mp-model-limits bd-mono bd-num">
                    <span>конт. {model.context_window}</span>
                    <span className="mp-muted">вых. {model.max_output_tokens}</span>
                  </div>
                </td>
                <td>
                  <div className="mp-prices bd-mono bd-num">
                    <span>вход: {formatPrice(model.input_price_per_million)}</span>
                    <span>выход: {formatPrice(model.output_price_per_million)}</span>
                    <span>
                      кэш: {formatPrice(model.cached_price_per_million)} · {model.currency}
                    </span>
                  </div>
                </td>
                <td>
                  <Badge
                    variant={model.enabled ? 'success' : 'neutral'}
                    glyph={model.enabled ? 'done' : 'cancelled'}
                  >
                    {model.enabled ? 'включена' : 'выключена'}
                  </Badge>
                </td>
                <td>
                  <div className="bd-table__actions mp-model-actions">
                    {canManage ? (
                      <>
                        <Button variant="ghost" size="sm" onClick={() => startEdit(model)}>
                          Изменить
                        </Button>
                        <Button
                          variant="ghost"
                          size="sm"
                          loading={busyModelId === model.id}
                          onClick={() => void handleToggle(model)}
                        >
                          {model.enabled ? 'Выключить' : 'Включить'}
                        </Button>
                        {confirmDeleteId === model.id ? (
                          <>
                            <Button
                              variant="danger"
                              size="sm"
                              loading={busyModelId === model.id}
                              onClick={() => void handleDelete(model)}
                            >
                              Точно удалить
                            </Button>
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => setConfirmDeleteId(null)}
                            >
                              Отмена
                            </Button>
                          </>
                        ) : (
                          <Button
                            variant="danger"
                            size="sm"
                            onClick={() => setConfirmDeleteId(model.id)}
                          >
                            Удалить
                          </Button>
                        )}
                      </>
                    ) : (
                      <span className="mp-muted">только чтение</span>
                    )}
                  </div>
                </td>
              </tr>
            ))}
          </Table>
        </div>
      )}

      {canManage ? (
        <form
          className="mp-stack mp-section--bordered"
          data-testid="model-form"
          onSubmit={(event) => void handleSubmit(event)}
          noValidate
        >
          {error ? (
            <Alert variant="error" title="Модель не сохранена" role="alert">
              {error}
            </Alert>
          ) : null}

          <SectionHeading
            title={editingModel ? `Изменение модели · ${editingModel.model_id}` : 'Новая модель'}
          />

          <div className="mp-grid">
            <TextField
              id="model-model-id"
              label="Идентификатор для API"
              value={draft.modelId}
              onChange={(value) => setDraft({ ...draft, modelId: value })}
              required
              disabled={editingModel !== null}
              error={fieldErrors['model_id'] ?? null}
              placeholder="fake-gpt"
              hint={editingModel ? 'Идентификатор не меняется' : undefined}
            />
            <TextField
              id="model-display-name"
              label="Отображаемое название"
              value={draft.displayName}
              onChange={(value) => setDraft({ ...draft, displayName: value })}
              required
              error={fieldErrors['display_name'] ?? null}
              placeholder="Fake GPT"
            />
            <NumberField
              id="model-context-window"
              label="Окно контекста"
              value={draft.contextWindow}
              onChange={(value) => setDraft({ ...draft, contextWindow: value })}
              required
              min={1}
              step="1"
              error={fieldErrors['context_window'] ?? null}
            />
            <NumberField
              id="model-max-output-tokens"
              label="Лимит выходных токенов"
              value={draft.maxOutputTokens}
              onChange={(value) => setDraft({ ...draft, maxOutputTokens: value })}
              required
              min={1}
              step="1"
              error={fieldErrors['max_output_tokens'] ?? null}
            />
            <NumberField
              id="model-input-price"
              label="Цена входа за млн токенов"
              value={draft.inputPrice}
              onChange={(value) => setDraft({ ...draft, inputPrice: value })}
              min={0}
              step="0.01"
              error={fieldErrors['input_price_per_million'] ?? null}
              hint="Пусто — цена не задана"
            />
            <NumberField
              id="model-output-price"
              label="Цена выхода за млн токенов"
              value={draft.outputPrice}
              onChange={(value) => setDraft({ ...draft, outputPrice: value })}
              min={0}
              step="0.01"
              error={fieldErrors['output_price_per_million'] ?? null}
              hint="Пусто — цена не задана"
            />
            <NumberField
              id="model-cached-price"
              label="Цена кэша за млн токенов"
              value={draft.cachedPrice}
              onChange={(value) => setDraft({ ...draft, cachedPrice: value })}
              min={0}
              step="0.01"
              error={fieldErrors['cached_price_per_million'] ?? null}
              hint="Пусто — цена не задана"
            />
            <SelectField
              id="model-currency"
              label="Валюта"
              value="USD"
              onChange={() => undefined}
              options={CURRENCY_OPTIONS}
              disabled
              error={fieldErrors['currency'] ?? null}
              hint="Учёт ведётся в USD"
            />
          </div>

          <div className="mp-cap-grid">
            <div className="mp-cap-item">
              <CheckboxField
                id="model-supports-streaming"
                label="Потоковая выдача"
                checked={draft.supportsStreaming}
                onChange={(checked) => setDraft({ ...draft, supportsStreaming: checked })}
              />
            </div>
            <div className="mp-cap-item">
              <CheckboxField
                id="model-supports-tools"
                label="Вызов тулзов"
                checked={draft.supportsTools}
                onChange={(checked) => setDraft({ ...draft, supportsTools: checked })}
              />
            </div>
            <div className="mp-cap-item">
              <CheckboxField
                id="model-supports-images"
                label="Изображения"
                checked={draft.supportsImages}
                onChange={(checked) => setDraft({ ...draft, supportsImages: checked })}
              />
            </div>
            <div className="mp-cap-item">
              <CheckboxField
                id="model-supports-prompt-caching"
                label="Кэширование промпта"
                checked={draft.supportsPromptCaching}
                onChange={(checked) => setDraft({ ...draft, supportsPromptCaching: checked })}
              />
            </div>
            <div className="mp-cap-item">
              <CheckboxField
                id="model-enabled"
                label="Модель включена"
                checked={draft.enabled}
                onChange={(checked) => setDraft({ ...draft, enabled: checked })}
              />
            </div>
          </div>

          <div className="bd-row">
            <Button type="submit" variant="secondary" loading={submitting}>
              {editingModel ? 'Сохранить модель' : 'Создать модель'}
            </Button>
            {editingModel ? (
              <Button variant="ghost" onClick={startCreate}>
                Отмена
              </Button>
            ) : null}
          </div>
        </form>
      ) : null}
    </Card>
  );
}
