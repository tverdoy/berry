import { useState } from 'react';

import { Button } from './Button';

export interface CopyButtonProps {
  value: string;
  label?: string;
}

/** Копирует значение в буфер обмена: ссылки приглашений и выпущенные токены. */
export function CopyButton({ value, label = 'Скопировать' }: CopyButtonProps) {
  const [copied, setCopied] = useState(false);

  const copy = async () => {
    if (typeof navigator === 'undefined' || !navigator.clipboard) {
      return;
    }
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };

  return (
    <Button variant="secondary" size="sm" onClick={() => void copy()}>
      {copied ? 'Скопировано' : label}
    </Button>
  );
}
