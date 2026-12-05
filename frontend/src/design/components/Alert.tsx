import type { ReactNode } from 'react';

export type AlertVariant = 'info' | 'success' | 'warning' | 'error';

export interface AlertProps {
  variant?: AlertVariant;
  title?: ReactNode;
  children?: ReactNode;
  role?: 'status' | 'alert';
}

/** Уведомление: ошибки API, подтверждения и важные предупреждения. */
export function Alert({ variant = 'info', title, children, role = 'status' }: AlertProps) {
  return (
    <div className={`bd-alert bd-alert--${variant}`} role={role}>
      {title ? <div className="bd-alert__title">{title}</div> : null}
      {children ? <div className="bd-alert__body">{children}</div> : null}
    </div>
  );
}
