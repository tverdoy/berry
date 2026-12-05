import { useState } from 'react';

import { Alert, Badge, Button, SelectField } from '../../design/components';

/** Максимальная длина цепочки: ограничение API (D6). */
export const MAX_CHAIN_LENGTH = 5;

export interface ChainOption {
  id: string;
  /** Подпись модели в цепочке: провайдер и идентификатор для API. */
  label: string;
  /** Модель и её провайдер включены — только такие модели используются в ходе. */
  available: boolean;
}

export interface ChainEditorProps {
  heading: string;
  /** Префикс идентификаторов полей: заголовок может содержать пробелы. */
  idPrefix: string;
  description?: string;
  options: ChainOption[];
  /** Цепочка с сервера: идентификаторы моделей в порядке значимости. */
  chain: string[];
  /** Эффективная цепочка: своя, а при её отсутствии — workspace. */
  effective: string[];
  canManage: boolean;
  saving: boolean;
  error: string | null;
  onSave: (modelIds: string[]) => Promise<void>;
}

function optionLabel(option: ChainOption): string {
  return option.available ? option.label : `${option.label} — выключена`;
}

/**
 * Редактор fallback-цепочки: порядок моделей значим, длина — от одной до пяти.
 */
export function ChainEditor({
  heading,
  idPrefix,
  description,
  options,
  chain,
  effective,
  canManage,
  saving,
  error,
  onSave,
}: ChainEditorProps) {
  const [draft, setDraft] = useState<string[]>(chain);
  const [selected, setSelected] = useState('');

  const labels = new Map(options.map((option) => [option.id, option.label]));
  const available = options.filter((option) => !draft.includes(option.id));

  const move = (index: number, offset: number) => {
    const target = index + offset;
    if (target < 0 || target >= draft.length) {
      return;
    }
    const next = [...draft];
    const current = next[index];
    const other = next[target];
    if (current === undefined || other === undefined) {
      return;
    }
    next[index] = other;
    next[target] = current;
    setDraft(next);
  };

  const remove = (index: number) => {
    setDraft(draft.filter((_, position) => position !== index));
  };

  const add = () => {
    if (!selected) {
      return;
    }
    setDraft([...draft, selected]);
    setSelected('');
  };

  const chainChanged = draft.join(',') !== chain.join(',');

  return (
    <div className="mp-section" data-testid={`${idPrefix}-editor`}>
      <div>
        <h3 className="mp-section__title">{heading}</h3>
        {description ? <p className="page__subtitle">{description}</p> : null}
      </div>

      {error ? (
        <Alert variant="error" title="Цепочка не сохранена" role="alert">
          {error}
        </Alert>
      ) : null}

      {draft.length === 0 ? (
        <p className="page__subtitle">Цепочка не задана: добавьте от одной до пяти моделей.</p>
      ) : (
        <ol className="mp-chain" data-testid="chain-list">
          {draft.map((modelId, index) => (
            <li key={modelId} className="mp-chain__item" data-testid="chain-item">
              <span className="mp-chain__label">
                <span className="mp-chain__position" aria-hidden="true">
                  {index + 1}
                </span>
                <span>{labels.get(modelId) ?? modelId}</span>
              </span>
              {canManage ? (
                <span className="mp-chain__actions">
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={index === 0}
                    aria-label={`Поднять модель ${labels.get(modelId) ?? modelId}`}
                    onClick={() => move(index, -1)}
                  >
                    Выше
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={index === draft.length - 1}
                    aria-label={`Опустить модель ${labels.get(modelId) ?? modelId}`}
                    onClick={() => move(index, 1)}
                  >
                    Ниже
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-label={`Убрать модель ${labels.get(modelId) ?? modelId}`}
                    onClick={() => remove(index)}
                  >
                    Убрать
                  </Button>
                </span>
              ) : null}
            </li>
          ))}
        </ol>
      )}

      {effective.length > 0 ? (
        <p className="page__subtitle" data-testid="effective-chain">
          Эффективная цепочка:{' '}
          {effective.map((modelId) => labels.get(modelId) ?? modelId).join(' → ')}
        </p>
      ) : (
        <p className="page__subtitle">Эффективная цепочка не задана.</p>
      )}

      {canManage ? (
        <>
          <div className="inline-form">
            <SelectField
              id={`${idPrefix}-model`}
              label="Модель в цепочку"
              value={selected}
              onChange={setSelected}
              options={available.map((option) => ({
                value: option.id,
                label: optionLabel(option),
                disabled: !option.available,
              }))}
              placeholder="Выберите модель"
              disabled={draft.length >= MAX_CHAIN_LENGTH}
              hint={
                draft.length >= MAX_CHAIN_LENGTH
                  ? `Цепочка не длиннее ${MAX_CHAIN_LENGTH} моделей`
                  : 'Порядок моделей определяет fallback'
              }
            />
            <Button
              variant="secondary"
              disabled={!selected || draft.length >= MAX_CHAIN_LENGTH}
              onClick={add}
            >
              Добавить в цепочку
            </Button>
            <Button
              variant="primary"
              loading={saving}
              disabled={draft.length === 0 || draft.length > MAX_CHAIN_LENGTH || !chainChanged}
              onClick={() => void onSave(draft)}
            >
              Сохранить цепочку
            </Button>
          </div>
          {draft.length === 0 ? (
            <p className="page__subtitle">Цепочка должна содержать хотя бы одну модель.</p>
          ) : null}
        </>
      ) : (
        <Badge>только чтение</Badge>
      )}
    </div>
  );
}
