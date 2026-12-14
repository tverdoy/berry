import { useEffect, useId, useRef, useState } from 'react';
import type { ReactNode } from 'react';

import { LiquidGlass } from '../liquid-gl/LiquidGlass';

export interface PopoverProps {
  /** Содержимое кнопки-триггера. */
  trigger: ReactNode;
  /** Доступное имя триггера. */
  label: string;
  children: ReactNode | ((close: () => void) => ReactNode);
  align?: 'start' | 'end';
  side?: 'bottom' | 'top' | 'right';
  triggerClassName?: string;
  panelClassName?: string;
  testId?: string;
  panelTestId?: string;
  /** Внешнее управление открытием. */
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
}

/**
 * Поповер у кнопки: закрытие по `Escape`, по клику снаружи и возврат фокуса на триггер.
 */
export function Popover({
  trigger,
  label,
  children,
  align = 'start',
  side = 'bottom',
  triggerClassName,
  panelClassName,
  testId,
  panelTestId,
  open: controlledOpen,
  onOpenChange,
}: PopoverProps) {
  const [innerOpen, setInnerOpen] = useState(false);
  const open = controlledOpen ?? innerOpen;
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelId = useId();

  const setOpen = (value: boolean) => {
    if (controlledOpen === undefined) {
      setInnerOpen(value);
    }
    onOpenChange?.(value);
  };
  const setOpenRef = useRef(setOpen);
  setOpenRef.current = setOpen;

  useEffect(() => {
    if (!open) {
      return undefined;
    }
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        setOpenRef.current(false);
        triggerRef.current?.focus();
      }
    };
    const handlePointer = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpenRef.current(false);
      }
    };
    document.addEventListener('keydown', handleKey, true);
    document.addEventListener('mousedown', handlePointer);
    return () => {
      document.removeEventListener('keydown', handleKey, true);
      document.removeEventListener('mousedown', handlePointer);
    };
  }, [open]);

  const close = () => {
    setOpen(false);
    triggerRef.current?.focus();
  };

  return (
    <div className="bd-popover" ref={rootRef} data-testid={testId}>
      <button
        ref={triggerRef}
        type="button"
        className={triggerClassName ?? 'bd-button bd-button--ghost bd-button--sm'}
        aria-label={label}
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        onClick={() => setOpen(!open)}
      >
        {trigger}
      </button>
      {open ? (
        <LiquidGlass
          id={panelId}
          preset="popover"
          zIndex={40}
          className={[
            'bd-popover__panel',
            `bd-popover__panel--${align}`,
            `bd-popover__panel--${side}`,
            panelClassName ?? '',
          ]
            .filter(Boolean)
            .join(' ')}
          data-testid={panelTestId}
        >
          {typeof children === 'function' ? children(close) : children}
        </LiquidGlass>
      ) : null}
    </div>
  );
}
