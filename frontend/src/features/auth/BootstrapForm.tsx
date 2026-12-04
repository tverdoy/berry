import { useState } from 'react';
import type { FormEvent } from 'react';

import { errorMessage } from '../../api/client';
import type { SessionResponse } from '../../api/types';
import { Button, TextField } from '../../design/components';
import { bootstrapInstallation } from './api';
import { mapErrorToFields } from './field-errors';
import type { FieldErrorMap } from './field-errors';

export interface BootstrapFormProps {
  onAuthenticated: (session: SessionResponse) => Promise<void>;
}

/** Форма первого пользователя: доступна только на пустой установке. */
export function BootstrapForm({ onAuthenticated }: BootstrapFormProps) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [workspaceName, setWorkspaceName] = useState('Основной workspace');
  const [fieldErrors, setFieldErrors] = useState<FieldErrorMap>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitting(true);
    setFormError(null);
    setFieldErrors({});
    try {
      const session = await bootstrapInstallation({
        username,
        password,
        workspace_name: workspaceName,
      });
      await onAuthenticated(session);
    } catch (cause) {
      const message = errorMessage(cause);
      const mapped = mapErrorToFields(message, [
        { key: 'username', marker: 'имя пользователя' },
        { key: 'password', marker: 'пароль' },
        { key: 'workspaceName', marker: 'workspace' },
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
      data-testid="bootstrap-form"
      noValidate
      onSubmit={(event) => void handleSubmit(event)}
    >
      <TextField
        id="bootstrap-username"
        label="Имя пользователя"
        value={username}
        onChange={setUsername}
        required
        autoComplete="username"
        error={fieldErrors['username']}
        hint="Латиница, цифры, точка, дефис и подчёркивание"
      />
      <TextField
        id="bootstrap-password"
        label="Пароль"
        type="password"
        value={password}
        onChange={setPassword}
        required
        autoComplete="new-password"
        error={fieldErrors['password']}
        hint="Не менее 12 символов"
      />
      <TextField
        id="bootstrap-workspace"
        label="Название workspace"
        value={workspaceName}
        onChange={setWorkspaceName}
        required
        error={fieldErrors['workspaceName']}
      />
      {formError ? (
        <p className="bd-field__error" role="alert">
          {formError}
        </p>
      ) : null}
      <Button type="submit" variant="primary" fullWidth loading={submitting}>
        Создать установку
      </Button>
    </form>
  );
}
