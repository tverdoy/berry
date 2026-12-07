import type { ReactNode } from 'react';

export interface ListItem {
  id: string;
  title: ReactNode;
  description?: ReactNode;
  meta?: ReactNode;
  actions?: ReactNode;
}

export interface ListProps {
  items: ListItem[];
  empty?: ReactNode;
  label?: string;
  className?: string;
}

/** Список дизайн-системы: строки с заголовком, описанием и действиями. */
export function List({ items, empty, label, className }: ListProps) {
  const classes = ['bd-list', className ?? ''].filter(Boolean).join(' ');

  if (items.length === 0) {
    return (
      <ul className={classes} aria-label={label}>
        <li className="bd-list__empty bd-pattern bd-pattern--dots">{empty ?? 'Ничего нет'}</li>
      </ul>
    );
  }

  return (
    <ul className={classes} aria-label={label}>
      {items.map((item) => (
        <li key={item.id} className="bd-list__item">
          <div className="bd-list__main">
            <span className="bd-list__title">{item.title}</span>
            {item.description ? (
              <span className="bd-list__description">{item.description}</span>
            ) : null}
          </div>
          {item.meta ? <span className="bd-list__meta">{item.meta}</span> : null}
          {item.actions ? <div className="bd-list__actions">{item.actions}</div> : null}
        </li>
      ))}
    </ul>
  );
}
