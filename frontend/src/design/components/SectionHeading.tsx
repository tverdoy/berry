import type { ReactNode } from 'react';

export interface SectionHeadingProps {
  title: ReactNode;
  actions?: ReactNode;
  className?: string;
}

/** Заголовок раздела: подпись и штриховка вместо цветной плашки. */
export function SectionHeading({ title, actions, className }: SectionHeadingProps) {
  const classes = ['bd-section__header', className ?? ''].filter(Boolean).join(' ');

  return (
    <div className={classes}>
      <span className="bd-section__title">{title}</span>
      <span className="bd-section__rule bd-pattern bd-pattern--stripes" aria-hidden="true" />
      {actions ? <div className="bd-section__actions">{actions}</div> : null}
    </div>
  );
}
