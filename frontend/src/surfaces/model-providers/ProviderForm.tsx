import { useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';

import { apiFieldError, errorMessage } from '../../api/client';
import type { ModelProvider, ProviderType } from '../../api/types';
import {
  Alert,
  Button,
  Card,
  CheckboxField,
  SelectField,
  TextField,
} from '../../design/components';
import { createProvider, updateProvider } from './api';

const PROVIDER_TYPE_OPTIONS = [
  { value: 'openai_compatible', label: 'openai_compatible — OpenAI-совместимый API' },
  { value: 'anthropic', label: 'anthropic — Anthropic Messages API' },
];

export interface ProviderFormProps {
  workspaceId: string;
  /** Провайдер для изменения; null — создание нового провайдера. */
  provider: ModelProvider | null;
  onSaved: () => Promise<void>;
  onCancel: () => void;
}

/**
 * Форма провайдера: название, тип, адрес и ключ.
 *
 * Ключ вводится один раз: сервер возвращает только маску, а пустое поле при изменении
 * означает «не менять» — в запрос ключ не попадает.
 */
export function ProviderForm({ workspaceId, provider, onSaved, onCancel }: ProviderFormProps) {
  const isEdit = provider !== null;
  const [name, setName] = useState(provider?.name ?? '');
  const [type, setType] = useState<ProviderType>(provider?.type ?? 'openai_compatible');
  const [baseUrl, setBaseUrl] = useState(provider?.base_url ?? '');
  const [apiKey, setApiKey] = useState('');
  const [enabled, setEnabled] = useState(provider?.enabled ?? true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string | undefined>>({});
  const formRef = useRef<HTMLFormElement | null>(null);

  // Фокус переходит на форму: управление с клавиатуры продолжается с места, где начали.
  useEffect(() => {
    formRef.current?.focus();
  }, [provider?.id]);

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitting(true);
    setError(null);
    setFieldErrors({});
    try {
      if (provider) {
        await updateProvider(workspaceId, provider.id, {
          name,
          type,
          base_url: baseUrl,
          enabled,
          // Пустое поле ключа означает «не менять»: ключ не отправляется вовсе.
          ...(apiKey ? { api_key: apiKey } : {}),
        });
      } else {
        await createProvider(workspaceId, {
          name,
          type,
          base_url: baseUrl,
          api_key: apiKey,
          enabled,
        });
      }
      setApiKey('');
      await onSaved();
    } catch (cause) {
      setError(errorMessage(cause));
      setFieldErrors({
        name: apiFieldError(cause, 'name'),
        type: apiFieldError(cause, 'type'),
        base_url: apiFieldError(cause, 'base_url'),
        api_key: apiFieldError(cause, 'api_key'),
      });
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Card className="mp-form-card">
      <div className="mp-form-header">
        <h2 className="mp-form-title">
          {isEdit ? `Изменение провайдера · ${provider.name}` : 'Новый провайдер'}
        </h2>
        <p className="mp-form-desc">
          {isEdit
            ? 'Ключ показан только маской. Оставьте поле ключа пустым, чтобы не менять его.'
            : 'Ключ сохраняется в зашифрованном виде и обратно не читается.'}
        </p>
      </div>

      <form
        ref={formRef}
        className="mp-stack"
        data-testid="provider-form"
        tabIndex={-1}
        onSubmit={(event) => void handleSubmit(event)}
        noValidate
      >
        {error ? (
          <Alert variant="error" title="Провайдер не сохранён" role="alert">
            {error}
          </Alert>
        ) : null}

        <div className="mp-grid mp-grid--wide">
          <TextField
            id="provider-name"
            label="Название"
            value={name}
            onChange={setName}
            required
            error={fieldErrors['name'] ?? null}
            placeholder="Провайдер OpenAI"
          />
          <SelectField
            id="provider-type"
            label="Тип"
            value={type}
            onChange={(value) => setType(value as ProviderType)}
            options={PROVIDER_TYPE_OPTIONS}
            error={fieldErrors['type'] ?? null}
          />
          <TextField
            id="provider-base-url"
            label="Base URL"
            value={baseUrl}
            onChange={setBaseUrl}
            required
            error={fieldErrors['base_url'] ?? null}
            placeholder="https://api.example.com/v1"
          />
          <TextField
            id="provider-api-key"
            label="API-ключ"
            type="password"
            value={apiKey}
            onChange={setApiKey}
            required={!isEdit}
            error={fieldErrors['api_key'] ?? null}
            hint={isEdit ? 'Пустое поле — ключ не меняется' : 'Ключ вводится один раз'}
            placeholder={isEdit ? 'Оставьте пустым, чтобы не менять' : 'sk-...'}
            autoComplete="off"
            name={isEdit ? undefined : 'provider-api-key-new'}
          />
        </div>

        <div className="mp-cap-grid">
          <div className="mp-cap-item">
            <CheckboxField
              id="provider-enabled"
              label="Провайдер включён"
              checked={enabled}
              onChange={setEnabled}
            />
          </div>
        </div>

        <div className="bd-row">
          <Button type="submit" variant="primary" loading={submitting}>
            {isEdit ? 'Сохранить провайдера' : 'Создать провайдера'}
          </Button>
          <Button variant="ghost" onClick={onCancel}>
            Отмена
          </Button>
        </div>
      </form>
    </Card>
  );
}
