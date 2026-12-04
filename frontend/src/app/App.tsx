import { BrowserRouter } from 'react-router-dom';

import { AppRoutes } from './routes';
import { SessionProvider } from './session/SessionProvider';

/** Точка входа приложения: роутер и провайдер состояния сессии. */
export function App() {
  return (
    <BrowserRouter>
      <SessionProvider>
        <AppRoutes />
      </SessionProvider>
    </BrowserRouter>
  );
}
