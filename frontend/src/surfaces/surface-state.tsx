import type { ReactNode } from 'react';

import { Alert, Button, EmptyState } from '../design/components';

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
}

/** Состояние загрузки: вместо пустого экрана. */
export function SurfaceLoading({ label }: SurfaceLoadingProps) {
  return (
    <p className="page__subtitle" data-testid="surface-loading" role="status">
      {label}
    </p>
  );
}

export interface SurfaceEmptyProps {
  title: string;
  children?: ReactNode;
}

/** Состояние пустоты: данных нет, но это не ошибка. */
export function SurfaceEmpty({ title, children }: SurfaceEmptyProps) {
  return (
    <div data-testid="surface-empty">
      <EmptyState title={title} description={children} />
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
      <Alert variant="error" title={title} role="alert">
        {message ?? 'Не удалось загрузить данные.'}
      </Alert>
      <div className="bd-row bd-row--tight">
        <Button variant="secondary" data-testid="surface-retry" onClick={onRetry}>
          Повторить
        </Button>
      </div>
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
    <div data-testid="surface-forbidden">
      <Alert variant="warning" title={title} role="alert">
        {children}
        {permission ? <span data-testid="surface-forbidden-permission">{permission}</span> : null}
      </Alert>
    </div>
  );
}
