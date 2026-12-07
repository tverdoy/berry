import type { ReactNode } from 'react';

export interface EmptyStateProps {
  title: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
  className?: string;
}

/** Пустое состояние: точечный узор, понятное объяснение и действие. */
export function EmptyState({ title, description, action, className }: EmptyStateProps) {
  const classes = ['bd-empty', 'bd-pattern', 'bd-pattern--dots', className ?? '']
    .filter(Boolean)
    .join(' ');

  return (
    <div className={classes}>
      <p className="bd-empty__title">{title}</p>
      {description ? <p className="bd-empty__description">{description}</p> : null}
      {action ? <div className="bd-empty__action">{action}</div> : null}
    </div>
  );
}
