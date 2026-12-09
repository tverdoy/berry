import { useCallback, useEffect, useRef, useState } from 'react';
import type {
  KeyboardEvent as ReactKeyboardEvent,
  PointerEvent as ReactPointerEvent,
  ReactNode,
} from 'react';

export interface SplitPaneProps {
  /** Ключ хранения ширины и свёрнутости в localStorage. */
  storageKey: string;
  start: ReactNode;
  end: ReactNode;
  startLabel: string;
  /** Пределы и значение по умолчанию ширины первой панели, px. */
  min?: number;
  max?: number;
  defaultSize?: number;
  collapsed: boolean;
  className?: string;
  startProps?: Record<string, string>;
  endProps?: Record<string, string>;
}

const KEY_STEP = 16;

function readSize(key: string, fallback: number, min: number, max: number): number {
  try {
    const raw = Number(window.localStorage.getItem(key));
    return Number.isFinite(raw) && raw > 0 ? Math.min(max, Math.max(min, raw)) : fallback;
  } catch {
    return fallback;
  }
}

/**
 * Две панели с перетаскиваемым разделителем (спека `office-shell`).
 *
 * Разделитель — `role="separator"` с `aria-valuenow`: двигается мышью, стрелками
 * (±16px), Home/End; двойной клик сбрасывает ширину. Ширина хранится в localStorage.
 */
export function SplitPane({
  storageKey,
  start,
  end,
  startLabel,
  min = 320,
  max = 720,
  defaultSize = 420,
  collapsed,
  className,
  startProps,
  endProps,
}: SplitPaneProps) {
  const [size, setSize] = useState(() => readSize(storageKey, defaultSize, min, max));
  const [dragging, setDragging] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);

  const commit = useCallback(
    (value: number) => {
      const next = Math.round(Math.min(max, Math.max(min, value)));
      setSize(next);
      try {
        window.localStorage.setItem(storageKey, String(next));
      } catch {
        // Хранилище недоступно: ширина действует до перезагрузки.
      }
    },
    [max, min, storageKey],
  );

  useEffect(() => {
    if (!dragging) {
      return undefined;
    }
    const handleMove = (event: PointerEvent) => {
      const left = rootRef.current?.getBoundingClientRect().left ?? 0;
      commit(event.clientX - left);
    };
    const handleUp = () => setDragging(false);
    window.addEventListener('pointermove', handleMove);
    window.addEventListener('pointerup', handleUp);
    document.body.dataset['resizing'] = 'true';
    return () => {
      window.removeEventListener('pointermove', handleMove);
      window.removeEventListener('pointerup', handleUp);
      delete document.body.dataset['resizing'];
    };
  }, [dragging, commit]);

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragging(true);
  };

  const handleKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      commit(size - KEY_STEP);
    } else if (event.key === 'ArrowRight') {
      event.preventDefault();
      commit(size + KEY_STEP);
    } else if (event.key === 'Home') {
      event.preventDefault();
      commit(min);
    } else if (event.key === 'End') {
      event.preventDefault();
      commit(max);
    }
  };

  const classes = ['bd-split', collapsed ? 'bd-split--collapsed' : '', className ?? '']
    .filter(Boolean)
    .join(' ');

  return (
    <div
      ref={rootRef}
      className={classes}
      style={{ '--split-size': `${size}px` } as React.CSSProperties}
      data-dragging={dragging || undefined}
    >
      <section
        className="bd-split__start"
        hidden={collapsed}
        aria-label={startLabel}
        {...startProps}
      >
        {start}
      </section>
      {collapsed ? null : (
        <div
          className="bd-split__handle"
          role="separator"
          aria-orientation="vertical"
          aria-label={`Ширина панели «${startLabel}»`}
          aria-valuenow={size}
          aria-valuemin={min}
          aria-valuemax={max}
          tabIndex={0}
          data-testid="split-handle"
          onPointerDown={handlePointerDown}
          onKeyDown={handleKeyDown}
          onDoubleClick={() => commit(defaultSize)}
        />
      )}
      <section className="bd-split__end" {...endProps}>
        {end}
      </section>
    </div>
  );
}
