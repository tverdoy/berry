import { useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';

import { Button, Glyph, Kbd } from '../design/components';

export interface ComposerProps {
  /** Активный ход: поле ввода и отправка заблокированы. */
  disabled: boolean;
  canCancel: boolean;
  onSend: (content: string) => Promise<void>;
  onCancel: () => Promise<void>;
}

/** Поле ввода сообщения агенту: Enter отправляет, Shift+Enter переносит строку. */
export function Composer({ disabled, canCancel, onSend, onCancel }: ComposerProps) {
  const [value, setValue] = useState('');
  const [sending, setSending] = useState(false);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);

  const submit = async () => {
    const content = value.trim();
    if (!content || disabled || sending) {
      return;
    }
    setSending(true);
    setValue('');
    try {
      await onSend(content);
    } catch {
      // Текст возвращается в поле: сообщение не принято сервером.
      setValue(content);
    } finally {
      setSending(false);
      // Фокус остаётся в поле ввода после отправки.
      inputRef.current?.focus();
    }
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing) {
      return;
    }
    event.preventDefault();
    void submit();
  };

  const blocked = disabled || sending;

  return (
    <form
      className="assistant-composer bd-glass"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <label className="bd-visually-hidden" htmlFor="assistant-composer-input">
        Сообщение агенту
      </label>
      <textarea
        id="assistant-composer-input"
        ref={inputRef}
        className="assistant-composer__input bd-field__control"
        data-testid="composer-input"
        rows={3}
        value={value}
        readOnly={disabled || sending}
        placeholder="Напишите сообщение агенту"
        onChange={(event) => setValue(event.target.value)}
        onKeyDown={handleKeyDown}
      />
      <div className="assistant-composer__actions">
        <span className="assistant-composer__hint">
          {disabled ? (
            <>
              <Glyph name="running" size="sm" />
              Дождитесь окончания хода: поле заблокировано
            </>
          ) : (
            <>
              <Kbd keys={['↵']} /> отправить <Kbd keys={['⇧', '↵']} /> перенос строки
            </>
          )}
        </span>
        {canCancel ? (
          <Button
            variant="secondary"
            size="sm"
            data-testid="composer-cancel"
            onClick={() => void onCancel()}
          >
            Отменить ход
          </Button>
        ) : null}
        <Button
          type="submit"
          variant="primary"
          size="sm"
          data-testid="composer-send"
          loading={sending}
          disabled={blocked || value.trim().length === 0}
        >
          Отправить
          <Glyph name="arrow" size="sm" />
        </Button>
      </div>
    </form>
  );
}
