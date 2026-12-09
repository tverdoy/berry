import type { ReactNode } from 'react';

import { Alert, Button, EmptyState, Glyph, Skeleton } from '../design/components';
import type { GlyphName } from '../design/glyphs';

/**
 * Единые состояния поверхностей: загрузка, пустота, ошибка и «нет прав» (D14).
 *
 * Поверхности показывают одинаковые состояния в одинаковых местах, поэтому
 * участник всегда понимает, что происходит: данных ещё нет, запрос не прошёл или
 * права не хватает. Ошибка всегда даёт повтор запроса.
 */

export interface SurfaceLoadingProps {
  /** Что загружается: имя данных в родительном падеже. */
  label: string;
  /** Форма скелетона: строки, ряды таблицы или карточки. */
  variant?: 'lines' | 'rows' | 'cards';
}

/** Состояние загрузки: дизер-скелетон по форме контента вместо пустого экрана. */
export function SurfaceLoading({ label, variant = 'rows' }: SurfaceLoadingProps) {
  return (
    <div className="surface-loading" data-testid="surface-loading">
      <Skeleton variant={variant} count={4} label={label} />
    </div>
  );
}

export interface SurfaceEmptyProps {
  title: string;
  children?: ReactNode;
  glyph?: GlyphName;
  action?: ReactNode;
}

/** Состояние пустоты: данных нет, но это не ошибка. */
export function SurfaceEmpty({ title, children, glyph, action }: SurfaceEmptyProps) {
  return (
    <div data-testid="surface-empty">
      <EmptyState title={title} description={children} glyph={glyph} action={action} />
    </div>
  );
}

export interface SurfaceErrorProps {
  title: string;
  message: string | null;
  /** Повтор запроса: без него ошибка остаётся тупиком. */
  onRetry: () => void;
}

/** Состояние ошибки запроса с возможностью повторить его. */
export function SurfaceError({ title, message, onRetry }: SurfaceErrorProps) {
  return (
    <div data-testid="surface-error">
      <Alert
        variant="error"
        title={title}
        role="alert"
        action={
          <Button variant="secondary" size="sm" data-testid="surface-retry" onClick={onRetry}>
            Повторить
          </Button>
        }
      >
        {message ?? 'Не удалось загрузить данные.'}
      </Alert>
    </div>
  );
}

export interface SurfaceForbiddenProps {
  title: string;
  /** Недостающая право: участник видит, чего ему не хватает. */
  permission?: string;
  children?: ReactNode;
}

/** Состояние «нет прав»: объяснение с недостающим правом, а не пустой экран. */
export function SurfaceForbidden({ title, permission, children }: SurfaceForbiddenProps) {
  return (
    <div data-testid="surface-forbidden" className="surface-forbidden">
      <Alert variant="warning" title={title} role="alert">
        {children}
        {permission ? (
          <span className="surface-forbidden__permission">
            <Glyph name="lock" size="sm" />
            <code data-testid="surface-forbidden-permission">{permission}</code>
          </span>
        ) : null}
      </Alert>
    </div>
  );
}
