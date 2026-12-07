import type { ReactNode } from 'react';

export type StatusTone = 'neutral' | 'accent' | 'success' | 'running' | 'warning' | 'danger';

export interface StatusLabelProps {
  tone?: StatusTone;
  label: ReactNode;
  title?: string;
  className?: string;
}

/**
 * Узор метки статуса: разные состояния отличаются формой и текстом,
 * а не только цветом (требование доступности дизайн-системы).
 */
const TONE_PATTERN: Record<StatusTone, string> = {
  neutral: '',
  accent: '',
  success: '',
  running: 'bd-pattern--pixels',
  warning: 'bd-pattern--ink-stripes',
  danger: 'bd-pattern--dots',
};

/** Метка статуса: подпись состояния плюс узорной маркер. */
export function StatusLabel({ tone = 'neutral', label, title, className }: StatusLabelProps) {
  const classes = ['bd-status', `bd-status--${tone}`, className ?? ''].filter(Boolean).join(' ');
  const markClasses = ['bd-status__mark', TONE_PATTERN[tone]].filter(Boolean).join(' ');

  return (
    <span className={classes} title={title}>
      <span className={markClasses} aria-hidden="true" />
      <span className="bd-status__label">{label}</span>
    </span>
  );
}
