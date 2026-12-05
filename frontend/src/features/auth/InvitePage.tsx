import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router-dom';

import { errorMessage } from '../../api/client';
import type { SessionResponse } from '../../api/types';
import { Alert, Badge, Button, Card, TextField } from '../../design/components';
import { useSession } from '../../app/session/session-context';
import { fetchInviteInfo, register } from './api';
import { mapErrorToFields } from './field-errors';
import type { FieldErrorMap } from './field-errors';

interface InviteState {
  workspace_name: string;
  role: string;
  expires_at: string;
  status: string;
}

const STATUS_LABELS: Record<string, string> = {
  pending: 'активно',
  used: 'уже использовано',
  revoked: 'отозвано',
  expired: 'просрочено',
};

/** Экран приёма приглашения: сведения о приглашении и регистрация. */
export function InvitePage() {
  const { token } = useParams<{ token: string }>();
  const { status: sessionStatus, signIn } = useSession();
  const navigate = useNavigate();

  const [invite, setInvite] = useState<InviteState | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [fieldErrors, setFieldErrors] = useState<FieldErrorMap>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    let active = true;
    if (!token) {
      setLoadError('Приглашение не найдено');
      return;
    }
    fetchInviteInfo(token)
      .then((info) => {
        if (active) {
          setInvite(info);
        }
      })
      .catch((cause) => {
        if (active) {
          setLoadError(errorMessage(cause));
        }
      });
    return () => {
      active = false;
    };
  }, [token]);

  const handleAuthenticated = async (session: SessionResponse) => {
    await signIn(session);
    navigate('/workspaces', { replace: true });
  };

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!token) {
      return;
    }
    setSubmitting(true);
    setFormError(null);
    setFieldErrors({});
    try {
      const session = await register({ invite_token: token, username, password });
      await handleAuthenticated(session);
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

  if (sessionStatus === 'authenticated') {
    return <Navigate to="/workspaces" replace />;
  }

  const usable = invite?.status === 'pending';

  return (
    <div className="auth-page">
      <Card className="auth-card">
        <div className="auth-card__header">
          <h1 className="auth-card__title">Приглашение в workspace</h1>
          <p className="auth-card__subtitle">
            Регистрация доступна только по действующему приглашению.
          </p>
        </div>

        {loadError ? (
          <Alert variant="error" title="Приглашение недоступно">
            {loadError}
          </Alert>
        ) : null}

        {invite ? (
          <div className="auth-meta">
            <div className="bd-row bd-row--tight">
              <span>Workspace:</span>
              <strong>{invite.workspace_name}</strong>
            </div>
            <div className="bd-row bd-row--tight">
              <span>Роль:</span>
              <Badge variant="accent">{invite.role}</Badge>
            </div>
            <div className="bd-row bd-row--tight">
              <span>Статус:</span>
              <Badge variant={usable ? 'success' : 'warning'}>
                {STATUS_LABELS[invite.status] ?? invite.status}
              </Badge>
            </div>
            <div className="bd-row bd-row--tight">
              <span>Действует до:</span>
              <span className="bd-mono">{new Date(invite.expires_at).toLocaleString('ru-RU')}</span>
            </div>
          </div>
        ) : null}

        {usable ? (
          <form
            className="bd-stack"
            data-testid="invite-form"
            noValidate
            onSubmit={(event) => void handleSubmit(event)}
          >
            <TextField
              id="invite-username"
              label="Имя пользователя"
              value={username}
              onChange={setUsername}
              required
              autoComplete="username"
              error={fieldErrors['username']}
            />
            <TextField
              id="invite-password"
              label="Пароль"
              type="password"
              value={password}
              onChange={setPassword}
              required
              autoComplete="new-password"
              error={fieldErrors['password']}
              hint="Не менее 12 символов"
            />
            {formError ? (
              <p className="bd-field__error" role="alert">
                {formError}
              </p>
            ) : null}
            <Button type="submit" variant="primary" fullWidth loading={submitting}>
              Зарегистрироваться
            </Button>
          </form>
        ) : null}

        {invite && !usable ? (
          <Alert variant="warning" title="Приглашение недоступно">
            {'Приглашение ' +
              (STATUS_LABELS[invite.status] ?? invite.status) +
              '. Попросите администратора выпустить новое.'}
          </Alert>
        ) : null}

        <p className="auth-card__footer">
          <a href="/login">Вернуться ко входу</a>
        </p>
      </Card>
    </div>
  );
}
