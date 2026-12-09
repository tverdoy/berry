import { Component } from 'react';
import type { ErrorInfo, ReactNode } from 'react';

import { Button } from './Button';
import { Glyph } from './Glyph';

export interface SurfaceHeaderProps {
  /** Контекст над заголовком: проект, задача, раздел. */
  eyebrow?: ReactNode;
  title: ReactNode;
  /** Метки рядом с заголовком: статус, роль. */
  badges?: ReactNode;
  /** Строка сводки под заголовком. */
  meta?: ReactNode;
  /** Действия: не больше одного главного. */
  actions?: ReactNode;
  className?: string;
}

/** Заголовок поверхности: контекст, название, сводка и действия (спека `surface-presentation`). */
export function SurfaceHeader({
  eyebrow,
  title,
  badges,
  meta,
  actions,
  className,
}: SurfaceHeaderProps) {
  return (
    <header className={['bd-surface-header', className ?? ''].filter(Boolean).join(' ')}>
      <div className="bd-surface-header__text">
        {eyebrow ? <div className="bd-surface-header__eyebrow">{eyebrow}</div> : null}
        <div className="bd-surface-header__title-row">
          <h1 className="bd-surface-header__title">{title}</h1>
          {badges}
        </div>
        {meta ? <div className="bd-surface-header__meta">{meta}</div> : null}
      </div>
      {actions ? <div className="bd-surface-header__actions">{actions}</div> : null}
    </header>
  );
}

export interface SkeletonProps {
  /** Форма: строки текста, ряды таблицы, карточки или колонки доски. */
  variant?: 'lines' | 'rows' | 'cards' | 'columns';
  count?: number;
  label?: string;
  testId?: string;
}

/** Дизер-скелетон по форме будущего контента. */
export function Skeleton({
  variant = 'lines',
  count = 3,
  label = 'Загрузка',
  testId,
}: SkeletonProps) {
  const items = Array.from({ length: count }, (_, index) => index);
  return (
    <div
      className="bd-skeleton-wrap"
      role="status"
      aria-live="polite"
      aria-busy="true"
      data-testid={testId}
    >
      <span className="bd-visually-hidden">{label}</span>
      {variant === 'columns' ? (
        <div className="bd-skeleton-columns" aria-hidden="true">
          {items.map((index) => (
            <div key={index} className="bd-skeleton-column">
              <span className="bd-skeleton bd-skeleton--line" />
              <span className="bd-skeleton bd-skeleton--card" />
              <span className="bd-skeleton bd-skeleton--card" />
            </div>
          ))}
        </div>
      ) : (
        <div className="bd-skeleton-stack" aria-hidden="true">
          {variant === 'lines' ? <span className="bd-skeleton bd-skeleton--title" /> : null}
          {items.map((index) => (
            <span
              key={index}
              className={`bd-skeleton ${
                variant === 'rows'
                  ? 'bd-skeleton--row'
                  : variant === 'cards'
                    ? 'bd-skeleton--card'
                    : 'bd-skeleton--line'
              }`}
            />
          ))}
        </div>
      )}
    </div>
  );
}

export interface ErrorStateProps {
  title: ReactNode;
  children?: ReactNode;
  onRetry?: () => void;
  code?: string;
  details?: string;
  testId?: string;
}

/** Ошибка загрузки: что, почему и «Повторить» (спека `surface-presentation`). */
export function ErrorState({ title, children, onRetry, code, details, testId }: ErrorStateProps) {
  return (
    <div className="bd-error-state" role="alert" data-testid={testId}>
      <div className="bd-error-state__head">
        <Glyph name="error" size="lg" className="bd-error-state__glyph" />
        <div>
          {code ? <div className="bd-error-state__code">{code}</div> : null}
          <p className="bd-error-state__title">{title}</p>
        </div>
      </div>
      {children ? <div className="bd-error-state__body">{children}</div> : null}
      {details ? <pre className="bd-error-state__details">{details}</pre> : null}
      {onRetry ? (
        <Button variant="secondary" size="sm" onClick={onRetry}>
          Повторить
        </Button>
      ) : null}
    </div>
  );
}

export interface KbdProps {
  keys: string[];
  className?: string;
}

/** Сочетание клавиш. */
export function Kbd({ keys, className }: KbdProps) {
  return (
    <span className={['bd-kbd-group', className ?? ''].filter(Boolean).join(' ')}>
      {keys.map((key) => (
        <kbd key={key} className="bd-kbd">
          {key}
        </kbd>
      ))}
    </span>
  );
}

export interface TruncateProps {
  children: string;
  className?: string;
}

/** Строка с обрезкой многоточием и полным значением в подсказке. */
export function Truncate({ children, className }: TruncateProps) {
  return (
    <span className={['bd-truncate', className ?? ''].filter(Boolean).join(' ')} title={children}>
      {children}
    </span>
  );
}

export type ProgressCell = 'done' | 'active' | 'waiting' | 'failed' | 'pending';

export interface PixelProgressProps {
  cells: ProgressCell[];
  label: string;
}

/** Пиксельный прогресс: ячейка на шаг, дискретно, без плавного градиента. */
export function PixelProgress({ cells, label }: PixelProgressProps) {
  const done = cells.filter((cell) => cell === 'done').length;
  return (
    <div
      className="bd-progress"
      role="img"
      aria-label={`${label}: ${done} из ${cells.length}`}
      data-testid="pixel-progress"
    >
      {cells.map((cell, index) => (
        <span key={index} className={`bd-progress__cell bd-progress__cell--${cell}`} />
      ))}
    </div>
  );
}

interface PanelErrorBoundaryProps {
  /** Название панели для сообщения об ошибке. */
  label: string;
  children: ReactNode;
  /** Ключ сброса: при его смене граница снова пробует отрисовать детей. */
  resetKey?: string;
  /** Обработчик перед повторной отрисовкой. */
  onRetry?: () => void;
}

interface PanelErrorBoundaryState {
  error: Error | null;
  resetKey?: string;
}

/**
 * Изоляция ошибки отрисовки в пределах панели (спека `app-shell`):
 * панель показывает ошибку с кнопкой «Повторить», остальное приложение работает.
 */
export class PanelErrorBoundary extends Component<
  PanelErrorBoundaryProps,
  PanelErrorBoundaryState
> {
  state: PanelErrorBoundaryState = { error: null, resetKey: this.props.resetKey };

  static getDerivedStateFromError(error: Error): Partial<PanelErrorBoundaryState> {
    return { error };
  }

  static getDerivedStateFromProps(
    props: PanelErrorBoundaryProps,
    state: PanelErrorBoundaryState,
  ): Partial<PanelErrorBoundaryState> | null {
    if (props.resetKey !== state.resetKey) {
      return { error: null, resetKey: props.resetKey };
    }
    return null;
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    // Ошибка остаётся в консоли разработчика: стек нужен для отладки, секретов в нём нет.
    console.error('Ошибка панели', this.props.label, error, info.componentStack);
  }

  render() {
    if (this.state.error) {
      return (
        <div className="bd-panel-error" data-testid="panel-error">
          <ErrorState
            title={`Панель «${this.props.label}» не отрисовалась`}
            code="ERR · RENDER"
            onRetry={() => {
              this.props.onRetry?.();
              this.setState({ error: null });
            }}
          >
            Остальные панели работают. Повторите отрисовку или обновите страницу, если ошибка
            повторяется.
          </ErrorState>
        </div>
      );
    }
    return this.props.children;
  }
}
