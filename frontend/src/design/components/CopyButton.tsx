import { useState } from 'react';

import { Button } from './Button';
import { Glyph } from './Glyph';
import { useToast } from './toast-context';

export interface CopyButtonProps {
  value: string;
  label?: string;
}

/** Копирует значение в буфер обмена: ссылки приглашений и выпущенные токены. */
export function CopyButton({ value, label = 'Скопировать' }: CopyButtonProps) {
  const [copied, setCopied] = useState(false);
  const toast = useToast();

  const copy = async () => {
    if (typeof navigator === 'undefined' || !navigator.clipboard) {
      return;
    }
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      toast.show({ title: 'Скопировано в буфер обмена', tone: 'success' });
    } catch {
      setCopied(false);
      toast.show({ title: 'Не удалось скопировать', tone: 'error' });
    }
  };

  return (
    <Button variant="secondary" size="sm" onClick={() => void copy()}>
      <Glyph name={copied ? 'check' : 'copy'} size="sm" />
      {copied ? 'Скопировано' : label}
    </Button>
  );
}
