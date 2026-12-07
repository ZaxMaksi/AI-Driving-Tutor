import type { AuthResponse, RawAuthPayload } from '../types/user';

/**
 * Нормалізує відповіді /auth/register/ ({ tokens: { access, refresh }, user })
 * та /auth/login/ ({ access, refresh, user }) до єдиного формату AuthResponse.
 */
export function normalizeAuthResponse(payload: RawAuthPayload): AuthResponse {
  const access = payload.tokens?.access ?? payload.access;
  const refresh = payload.tokens?.refresh ?? payload.refresh;

  if (!access || !refresh || !payload.user) {
    throw new Error('Некоректний формат відповіді авторизації від сервера.');
  }

  return {
    tokens: { access, refresh },
    user: payload.user,
  };
}
