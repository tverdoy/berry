import { useCallback, useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';

import {
  ApiError,
  apiRequest,
  errorMessage,
  setCsrfToken,
  setUnauthorizedHandler,
} from '../../api/client';
import type {
  MeResponse,
  SessionResponse,
  UserSummary,
  WorkspaceMembership,
} from '../../api/types';
import { SessionContext } from './session-context';
import type { SessionStatus } from './session-context';

export interface SessionProviderProps {
  children: ReactNode;
}

/** Держит состояние сессии: cookie авторизует запросы, CSRF-токен — изменяющие. */
export function SessionProvider({ children }: SessionProviderProps) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<SessionStatus>('loading');
  const [user, setUser] = useState<UserSummary | null>(null);
  const [workspaces, setWorkspaces] = useState<WorkspaceMembership[]>([]);
  const [csrfToken, setToken] = useState<string | null>(null);
  const [sessionError, setSessionError] = useState<string | null>(null);

  const applyMe = useCallback((me: MeResponse) => {
    setCsrfToken(me.csrf_token);
    setToken(me.csrf_token);
    setUser(me.user);
    setWorkspaces(me.workspaces);
    setSessionError(null);
    setStatus('authenticated');
  }, []);

  const reset = useCallback(() => {
    setCsrfToken(null);
    setToken(null);
    setUser(null);
    setWorkspaces([]);
    queryClient.clear();
    setStatus('anonymous');
  }, [queryClient]);

  const refresh = useCallback(async () => {
    try {
      const me = await apiRequest<MeResponse>('/auth/me');
      applyMe(me);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        reset();
        return;
      }
      setSessionError(errorMessage(error));
      setStatus('error');
    }
  }, [applyMe, reset]);

  useEffect(() => {
    setUnauthorizedHandler(reset);
    return () => {
      setUnauthorizedHandler(null);
    };
  }, [reset]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const signIn = useCallback(
    async (session: SessionResponse) => {
      setCsrfToken(session.csrf_token);
      setToken(session.csrf_token);
      setUser(session.user);
      setStatus('authenticated');
      try {
        const me = await apiRequest<MeResponse>('/auth/me');
        applyMe(me);
      } catch (error) {
        // Вход принят сервером, но список workspaces не загрузился: сообщаем об ошибке.
        setSessionError(errorMessage(error));
      }
    },
    [applyMe],
  );

  const signOut = useCallback(async () => {
    try {
      await apiRequest<unknown>('/auth/logout', { method: 'POST' });
      setSessionError(null);
    } catch (error) {
      setSessionError(errorMessage(error));
    } finally {
      reset();
    }
  }, [reset]);

  const value = useMemo(
    () => ({
      status,
      user,
      workspaces,
      csrfToken,
      sessionError,
      signIn,
      signOut,
      refresh,
    }),
    [status, user, workspaces, csrfToken, sessionError, signIn, signOut, refresh],
  );

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}
