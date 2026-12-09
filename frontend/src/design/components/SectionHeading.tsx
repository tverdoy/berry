import type { ReactNode } from 'react';

export interface SectionHeadingProps {
  title: ReactNode;
  actions?: ReactNode;
  /** Счётчик или краткая сводка рядом с заголовком. */
  count?: ReactNode;
  className?: string;
}

/** Заголовок раздела: пиксельная метка, счётчик и дизерная линейка. */
export function SectionHeading({ title, actions, count, className }: SectionHeadingProps) {
  const classes = ['bd-section__header', className ?? ''].filter(Boolean).join(' ');

  return (
    <div className={classes}>
      <span className="bd-section__title">{title}</span>
      {count !== undefined && count !== null ? (
        <span className="bd-section__count bd-num">{count}</span>
      ) : null}
      <span className="bd-section__rule bd-pattern bd-pattern--stripes" aria-hidden="true" />
      {actions ? <div className="bd-section__actions">{actions}</div> : null}
    </div>
  );
}
