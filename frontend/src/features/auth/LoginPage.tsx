import { useEffect, useState } from 'react';
import { Navigate, useLocation, useNavigate } from 'react-router-dom';

import { errorMessage } from '../../api/client';
import type { SessionResponse } from '../../api/types';
import { Alert, Button, Card } from '../../design/components';
import { useSession } from '../../app/session/session-context';
import { fetchBootstrapStatus } from './api';
import { BootstrapForm } from './BootstrapForm';
import { LoginForm } from './LoginForm';

interface RedirectState {
  from?: string;
}

/** Экран входа: на пустой установке показывает форму первого пользователя. */
export function LoginPage() {
  const { status, signIn } = useSession();
  const navigate = useNavigate();
  const location = useLocation();

  const [bootstrapOpen, setBootstrapOpen] = useState<boolean | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let active = true;
    setLoadError(null);
    fetchBootstrapStatus()
      .then((result) => {
        if (active) {
          setBootstrapOpen(result.open);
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
  }, [retry]);

  const redirectTo = (location.state as RedirectState | null)?.from ?? '/workspaces';

  const handleAuthenticated = async (session: SessionResponse) => {
    await signIn(session);
    navigate(redirectTo, { replace: true });
  };

  if (status === 'authenticated') {
    return <Navigate to={redirectTo} replace />;
  }

  return (
    <div className="auth-page">
      <Card className="auth-card">
        <div className="auth-card__header">
          <h1 className="auth-card__title">
            {bootstrapOpen ? 'Создание установки' : 'Вход в berry'}
          </h1>
          <p className="auth-card__subtitle">
            {bootstrapOpen
              ? 'Установка пуста: создайте первого пользователя-владельца и его workspace.'
              : 'Войдите, чтобы открыть рабочее пространство команды.'}
          </p>
        </div>

        {loadError ? (
          <Alert variant="error" title="Не удалось проверить состояние установки">
            {loadError}
          </Alert>
        ) : null}

        {bootstrapOpen === null && !loadError ? (
          <p className="auth-card__subtitle">Проверка установки…</p>
        ) : null}

        {bootstrapOpen === true && !loadError ? (
          <BootstrapForm onAuthenticated={handleAuthenticated} />
        ) : null}

        {bootstrapOpen === false && !loadError ? (
          <LoginForm onAuthenticated={handleAuthenticated} />
        ) : null}

        {loadError ? (
          <Button variant="secondary" fullWidth onClick={() => setRetry((value) => value + 1)}>
            Повторить
          </Button>
        ) : null}

        <p className="auth-card__footer">Регистрация закрыта: аккаунт создаётся по приглашению.</p>
      </Card>
    </div>
  );
}
