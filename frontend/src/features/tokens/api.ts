import { apiRequest } from '../../api/client';
import type { AccessToken, IssuedAccessToken } from '../../api/types';

/** Список personal access tokens пользователя. */
export function fetchTokens(): Promise<AccessToken[]> {
  return apiRequest<AccessToken[]>('/tokens');
}

/** Выпуск токена: сырое значение возвращается один раз. */
export function issueToken(payload: {
  name: string;
  scopes: string[];
  expires_in_seconds?: number | null;
}): Promise<IssuedAccessToken> {
  return apiRequest<IssuedAccessToken>('/tokens', { method: 'POST', body: payload });
}

/** Отзыв токена. */
export function revokeToken(tokenId: string): Promise<void> {
  return apiRequest<void>(`/tokens/${tokenId}`, { method: 'DELETE' });
}
