import { apiRequest } from '../../api/client';
import type { BootstrapStatusResponse, InviteInfoResponse, SessionResponse } from '../../api/types';

/** Статус установки: открыт ли bootstrap первого пользователя. */
export function fetchBootstrapStatus(): Promise<BootstrapStatusResponse> {
  return apiRequest<BootstrapStatusResponse>('/auth/bootstrap/status');
}

/** Создание первого пользователя-владельца и его workspace. */
export function bootstrapInstallation(payload: {
  username: string;
  password: string;
  workspace_name: string;
}): Promise<SessionResponse> {
  return apiRequest<SessionResponse>('/auth/bootstrap', {
    method: 'POST',
    body: payload,
    requiresCsrf: false,
  });
}

/** Вход по username и паролю. */
export function login(payload: { username: string; password: string }): Promise<SessionResponse> {
  return apiRequest<SessionResponse>('/auth/login', {
    method: 'POST',
    body: payload,
    requiresCsrf: false,
  });
}

/** Регистрация по приглашению: самостоятельная регистрация закрыта. */
export function register(payload: {
  invite_token: string;
  username: string;
  password: string;
}): Promise<SessionResponse> {
  return apiRequest<SessionResponse>('/auth/register', {
    method: 'POST',
    body: payload,
    requiresCsrf: false,
  });
}

/** Информация о приглашении для экрана регистрации. */
export function fetchInviteInfo(token: string): Promise<InviteInfoResponse> {
  return apiRequest<InviteInfoResponse>(`/auth/invites/${encodeURIComponent(token)}`);
}
