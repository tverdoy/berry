import type { ChangeEvent } from 'react';

export interface NumberFieldProps {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  error?: string | null;
  hint?: string;
  required?: boolean;
  disabled?: boolean;
  placeholder?: string;
  min?: number;
  step?: string;
}

/**
 * Числовое поле поверхности провайдеров.
 *
 * В дизайн-системе нет поля числа, поэтому разметка повторяет TextField
 * (`bd-field`), а отличие — только type="number", табличный моноширинный набор
 * и границы значения.
 */
export function NumberField({
  id,
  label,
  value,
  onChange,
  error = null,
  hint,
  required = false,
  disabled = false,
  placeholder,
  min,
  step,
}: NumberFieldProps) {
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
        className="bd-field__control bd-mono bd-num"
        type="number"
        value={value}
        onChange={handleChange}
        required={required}
        disabled={disabled}
        placeholder={placeholder}
        min={min}
        step={step}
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
