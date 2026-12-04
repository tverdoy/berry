import { useState } from 'react';
import type { FormEvent } from 'react';

import { errorMessage } from '../../api/client';
import type { SessionResponse } from '../../api/types';
import { Button, TextField } from '../../design/components';
import { login } from './api';
import { mapErrorToFields } from './field-errors';
import type { FieldErrorMap } from './field-errors';

export interface LoginFormProps {
  onAuthenticated: (session: SessionResponse) => Promise<void>;
}

/** Форма входа по username и паролю. */
export function LoginForm({ onAuthenticated }: LoginFormProps) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [fieldErrors, setFieldErrors] = useState<FieldErrorMap>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitting(true);
    setFormError(null);
    setFieldErrors({});
    try {
      const session = await login({ username, password });
      await onAuthenticated(session);
    } catch (cause) {
      const message = errorMessage(cause);
      const mapped = mapErrorToFields(message, [
        { key: 'username', marker: 'имя пользователя' },
        { key: 'password', marker: 'пароль' },
      ]);
      setFieldErrors(mapped);
      if (Object.keys(mapped).length === 0) {
        setFormError(message);
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <form
      className="bd-stack"
      data-testid="login-form"
      noValidate
      onSubmit={(event) => void handleSubmit(event)}
    >
      <TextField
        id="login-username"
        label="Имя пользователя"
        value={username}
        onChange={setUsername}
        required
        autoComplete="username"
        error={fieldErrors['username']}
      />
      <TextField
        id="login-password"
        label="Пароль"
        type="password"
        value={password}
        onChange={setPassword}
        required
        autoComplete="current-password"
        error={fieldErrors['password']}
      />
      {formError ? (
        <p className="bd-field__error" role="alert">
          {formError}
        </p>
      ) : null}
      <Button type="submit" variant="primary" fullWidth loading={submitting}>
        Войти
      </Button>
    </form>
  );
}
