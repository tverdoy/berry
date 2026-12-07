import { useRef, useState } from 'react';
import type { KeyboardEvent, ReactNode } from 'react';

export interface TabItem {
  id: string;
  label: ReactNode;
  panel?: ReactNode;
  disabled?: boolean;
}

export interface TabsProps {
  items: TabItem[];
  activeId?: string;
  onChange?: (id: string) => void;
  label?: string;
}

/**
 * Вкладки дизайн-системы: ролевой tablist с управлением стрелками,
 * Home и End. Смысл вкладки несёт её подпись, а не только цвет.
 */
export function Tabs({ items, activeId, onChange, label }: TabsProps) {
  const [internalId, setInternalId] = useState(items[0]?.id ?? '');
  const currentId = activeId ?? internalId;
  const buttons = useRef(new Map<string, HTMLButtonElement>());

  const select = (id: string) => {
    if (activeId === undefined) {
      setInternalId(id);
    }
    onChange?.(id);
  };

  const enabledIndexes = items
    .map((item, index) => (item.disabled ? -1 : index))
    .filter((index) => index >= 0);

  const move = (from: number, step: number) => {
    if (enabledIndexes.length === 0) {
      return;
    }
    const position = enabledIndexes.indexOf(from);
    const next = enabledIndexes[(position + step + enabledIndexes.length) % enabledIndexes.length];
    const target = next === undefined ? undefined : items[next];
    if (!target) {
      return;
    }
    select(target.id);
    buttons.current.get(target.id)?.focus();
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    switch (event.key) {
      case 'ArrowRight':
        event.preventDefault();
        move(index, 1);
        break;
      case 'ArrowLeft':
        event.preventDefault();
        move(index, -1);
        break;
      case 'Home': {
        event.preventDefault();
        const first = enabledIndexes[0];
        const target = first === undefined ? undefined : items[first];
        if (target) {
          select(target.id);
          buttons.current.get(target.id)?.focus();
        }
        break;
      }
      case 'End': {
        event.preventDefault();
        const last = enabledIndexes[enabledIndexes.length - 1];
        const target = last === undefined ? undefined : items[last];
        if (target) {
          select(target.id);
          buttons.current.get(target.id)?.focus();
        }
        break;
      }
      default:
        break;
    }
  };

  const active = items.find((item) => item.id === currentId);

  return (
    <div className="bd-tabs-wrapper">
      <div className="bd-tabs" role="tablist" aria-label={label}>
        {items.map((item, index) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            id={`bd-tab-${item.id}`}
            className="bd-tabs__tab"
            aria-selected={item.id === currentId}
            aria-controls={`bd-tabpanel-${item.id}`}
            tabIndex={item.id === currentId ? 0 : -1}
            disabled={item.disabled}
            onClick={() => select(item.id)}
            onKeyDown={(event) => handleKeyDown(event, index)}
            ref={(node) => {
              if (node) {
                buttons.current.set(item.id, node);
              } else {
                buttons.current.delete(item.id);
              }
            }}
          >
            {item.label}
          </button>
        ))}
      </div>
      {active ? (
        <div
          className="bd-tabs__panel"
          role="tabpanel"
          id={`bd-tabpanel-${active.id}`}
          aria-labelledby={`bd-tab-${active.id}`}
          tabIndex={0}
        >
          {active.panel}
        </div>
      ) : null}
    </div>
  );
}
