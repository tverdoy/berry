import type { ReactNode } from 'react';

export interface CardProps {
  title?: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  children?: ReactNode;
  className?: string;
}

/** Карточка — базовая поверхность дизайн-системы. */
export function Card({ title, description, actions, children, className }: CardProps) {
  const classes = ['bd-card', className ?? ''].filter(Boolean).join(' ');

  return (
    <section className={classes}>
      {title || actions ? (
        <header className="bd-card__header">
          <div>
            {title ? <h2 className="bd-card__title">{title}</h2> : null}
            {description ? <p className="bd-card__description">{description}</p> : null}
          </div>
          {actions ? <div className="bd-card__actions">{actions}</div> : null}
        </header>
      ) : null}
      {children}
    </section>
  );
}
