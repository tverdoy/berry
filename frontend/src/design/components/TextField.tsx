import type { ChangeEvent } from 'react';

export interface TextFieldProps {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  type?: 'text' | 'password' | 'email';
  error?: string | null;
  hint?: string;
  required?: boolean;
  disabled?: boolean;
  placeholder?: string;
  autoComplete?: string;
  name?: string;
}

/** Поле ввода с подписью, подсказкой и связанной ошибкой. */
export function TextField({
  id,
  label,
  value,
  onChange,
  type = 'text',
  error = null,
  hint,
  required = false,
  disabled = false,
  placeholder,
  autoComplete,
  name,
}: TextFieldProps) {
  const hintId = hint ? `${id}-hint` : undefined;
  const errorId = error ? `${id}-error` : undefined;
  const describedBy = [hintId, errorId].filter(Boolean).join(' ') || undefined;

  const handleChange = (event: ChangeEvent<HTMLInputElement>) => {
    onChange(event.target.value);
  };

  return (
    <div className="bd-field">
      <div className="bd-field__label-row">
        <label className="bd-field__label" htmlFor={id}>
          {label}
        </label>
        {required ? (
          <span className="bd-field__required" aria-hidden="true">
            *
          </span>
        ) : null}
      </div>
      <input
        id={id}
        name={name}
        className="bd-field__control"
        type={type}
        value={value}
        onChange={handleChange}
        required={required}
        disabled={disabled}
        placeholder={placeholder}
        autoComplete={autoComplete}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy}
      />
      {hint ? (
        <p className="bd-field__hint" id={hintId}>
          {hint}
        </p>
      ) : null}
      {error ? (
        <p className="bd-field__error" id={errorId}>
          {error}
        </p>
      ) : null}
    </div>
  );
}
