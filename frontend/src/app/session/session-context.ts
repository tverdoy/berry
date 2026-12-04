import { createContext, useContext } from 'react';

import type { SessionResponse, UserSummary, WorkspaceMembership } from '../../api/types';

export type SessionStatus = 'loading' | 'authenticated' | 'anonymous' | 'error';

export interface SessionValue {
  status: SessionStatus;
  user: UserSummary | null;
  workspaces: WorkspaceMembership[];
  csrfToken: string | null;
  sessionError: string | null;
  signIn: (session: SessionResponse) => Promise<void>;
  signOut: () => Promise<void>;
  refresh: () => Promise<void>;
}

export const SessionContext = createContext<SessionValue | null>(null);

/** Доступ к состоянию сессии: пользователь, CSRF-токен и список workspaces. */
export function useSession(): SessionValue {
  const value = useContext(SessionContext);
  if (!value) {
    throw new Error('useSession вызван вне SessionProvider');
  }
  return value;
}
