import { useEffect, useRef, useState } from 'react';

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
  const dirtyRef = useRef(false);
  const editVersionRef = useRef(0);
  const chainKey = chain.join(',');
  const prevChainKeyRef = useRef(chainKey);

  // При догрузке цепочки с сервера синхронизируем черновик без сброса выбранной опции и фокуса.
  useEffect(() => {
    if (chainKey === prevChainKeyRef.current) return;
    prevChainKeyRef.current = chainKey;
    if (!dirtyRef.current) {
      setDraft(chain);
    }
  }, [chain, chainKey]);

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
    editVersionRef.current += 1;
    dirtyRef.current = true;
    setDraft(next);
  };

  const remove = (index: number) => {
    editVersionRef.current += 1;
    dirtyRef.current = true;
    setDraft(draft.filter((_, position) => position !== index));
  };

  const add = () => {
    if (!selected) {
      return;
    }
    editVersionRef.current += 1;
    dirtyRef.current = true;
    setDraft([...draft, selected]);
    setSelected('');
  };

  const handleSave = async () => {
    const version = editVersionRef.current;
    await onSave(draft);
    if (editVersionRef.current === version) {
      dirtyRef.current = false;
    }
  };

  const chainChanged = draft.join(',') !== chain.join(',');

  return (
    <div className="mp-section" data-testid={`${idPrefix}-editor`}>
      <div className="mp-section__head">
        <h3 className="mp-section__title">{heading}</h3>
        {description ? <p className="mp-muted">{description}</p> : null}
      </div>

      {error ? (
        <Alert variant="error" title="Цепочка не сохранена" role="alert">
          {error}
        </Alert>
      ) : null}

      {draft.length === 0 ? (
        <p className="mp-muted">Цепочка не задана: добавьте от одной до пяти моделей.</p>
      ) : (
        <ol className="mp-chain" data-testid="chain-list">
          {draft.map((modelId, index) => (
            <li key={modelId} className="mp-chain__item" data-testid="chain-item">
              <span className="mp-chain__label">
                <span className="mp-chain__position" aria-hidden="true">
                  {index + 1}
                </span>
                <span>{labels.get(modelId) ?? modelId}</span>
                {index === 0 ? <Badge variant="accent">основная</Badge> : null}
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
        <div className="mp-effective" data-testid="effective-chain">
          <span>Эффективная цепочка:</span>
          <span className="mp-effective__value">
            {effective.map((modelId) => labels.get(modelId) ?? modelId).join(' → ')}
          </span>
        </div>
      ) : (
        <p className="mp-muted">Эффективная цепочка не задана.</p>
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
            />
            <Button
              variant="secondary"
              disabled={!selected || draft.length >= MAX_CHAIN_LENGTH}
              onClick={add}
            >
              Добавить в цепочку
            </Button>
            <Button
              variant="secondary"
              loading={saving}
              disabled={draft.length === 0 || draft.length > MAX_CHAIN_LENGTH || !chainChanged}
              onClick={() => void handleSave()}
            >
              Сохранить цепочку
            </Button>
          </div>
          <p className="mp-muted">
            {draft.length >= MAX_CHAIN_LENGTH
              ? `Цепочка не длиннее ${MAX_CHAIN_LENGTH} моделей.`
              : draft.length === 0
                ? 'Цепочка должна содержать хотя бы одну модель.'
                : 'Порядок моделей определяет fallback.'}
          </p>
        </>
      ) : (
        <Badge>только чтение</Badge>
      )}
    </div>
  );
}
