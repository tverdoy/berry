import { Navigate, Outlet, useLocation } from 'react-router-dom';

import { Alert, Button } from '../design/components';
import { useSession } from './session/session-context';

/** Защищает маршруты, доступные только аутентифицированному пользователю. */
export function RequireAuth() {
  const { status, sessionError, refresh } = useSession();
  const location = useLocation();

  if (status === 'loading') {
    return (
      <div className="page">
        <p className="page__subtitle">Загрузка сессии…</p>
      </div>
    );
  }

  if (status === 'error') {
    return (
      <div className="page">
        <Alert variant="error" title="Сессия недоступна">
          {sessionError ?? 'Не удалось получить данные сессии.'}
        </Alert>
        <div className="bd-row">
          <Button variant="primary" onClick={() => void refresh()}>
            Повторить
          </Button>
        </div>
      </div>
    );
  }

  if (status === 'anonymous') {
    const target = `${location.pathname}${location.search}`;
    return <Navigate to="/login" replace state={{ from: target }} />;
  }

  return <Outlet />;
}
