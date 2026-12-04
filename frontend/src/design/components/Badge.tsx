import type { ReactNode } from 'react';

export type BadgeVariant = 'neutral' | 'accent' | 'success' | 'warning' | 'danger';

export interface BadgeProps {
  variant?: BadgeVariant;
  children: ReactNode;
}

/** Метка: роль участника, статус приглашения и прочие короткие состояния. */
export function Badge({ variant = 'neutral', children }: BadgeProps) {
  return <span className={`bd-badge bd-badge--${variant}`}>{children}</span>;
}
