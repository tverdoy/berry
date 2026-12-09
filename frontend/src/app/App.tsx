import { BrowserRouter } from 'react-router-dom';

import { ToastProvider } from '../design/components';
import { AppRoutes } from './routes';
import { SessionProvider } from './session/SessionProvider';
import { ThemeProvider } from './theme/ThemeProvider';

/** Точка входа приложения: тема, тосты, роутер и провайдер состояния сессии. */
export function App() {
  return (
    <ThemeProvider>
      <ToastProvider>
        <BrowserRouter>
          <SessionProvider>
            <AppRoutes />
          </SessionProvider>
        </BrowserRouter>
      </ToastProvider>
    </ThemeProvider>
  );
}
