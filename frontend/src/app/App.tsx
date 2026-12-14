import { useEffect } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BrowserRouter, useLocation } from 'react-router-dom';

import { LiquidGlassProvider, ToastProvider, useLiquidGlass } from '../design/components';
import { AppRoutes } from './routes';
import { SessionProvider } from './session/SessionProvider';
import { ThemeProvider } from './theme/ThemeProvider';

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 10_000,
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

/** Дебаунсенный переснимок активных оптических линз при смене маршрута. */
function LiquidGlassRouteSync() {
  const location = useLocation();
  const { requestRecapture } = useLiquidGlass();

  useEffect(() => {
    requestRecapture();
  }, [location.pathname, location.search, requestRecapture]);

  return null;
}

/** Точка входа приложения: React Query, тема, оптическое стекло, тосты, роутер и сессия. */
export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <ThemeProvider>
        <LiquidGlassProvider>
          <ToastProvider>
            <BrowserRouter>
              <LiquidGlassRouteSync />
              <SessionProvider>
                <AppRoutes />
              </SessionProvider>
            </BrowserRouter>
          </ToastProvider>
        </LiquidGlassProvider>
      </ThemeProvider>
    </QueryClientProvider>
  );
}
