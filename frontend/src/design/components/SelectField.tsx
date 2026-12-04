import type { ChangeEvent, ReactNode } from 'react';

export interface SelectOption {
  value: string;
  label: string;
  disabled?: boolean;
}

export interface SelectFieldProps {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  options: SelectOption[];
  error?: string | null;
  hint?: string;
  required?: boolean;
  disabled?: boolean;
  placeholder?: string;
}

/** Выпадающий список с подписью и связанной ошибкой. */
export function SelectField({
  id,
  label,
  value,
  onChange,
  options,
  error = null,
  hint,
  required = false,
  disabled = false,
  placeholder,
}: SelectFieldProps) {
  const hintId = hint ? `${id}-hint` : undefined;
  const errorId = error ? `${id}-error` : undefined;
  const describedBy = [hintId, errorId].filter(Boolean).join(' ') || undefined;

  const handleChange = (event: ChangeEvent<HTMLSelectElement>) => {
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
      <select
        id={id}
        className="bd-field__control"
        value={value}
        onChange={handleChange}
        required={required}
        disabled={disabled}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy}
      >
        {placeholder ? <option value="">{placeholder}</option> : null}
        {options.map((option) => (
          <option key={option.value} value={option.value} disabled={option.disabled}>
            {option.label}
          </option>
        ))}
      </select>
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

export interface CheckboxFieldProps {
  id: string;
  label: ReactNode;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
}

/** Флажок в форме дизайн-системы. */
export function CheckboxField({
  id,
  label,
  checked,
  onChange,
  disabled = false,
}: CheckboxFieldProps) {
  return (
    <div className="bd-checkbox">
      <input
        id={id}
        type="checkbox"
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
      />
      <label htmlFor={id}>{label}</label>
    </div>
  );
}
