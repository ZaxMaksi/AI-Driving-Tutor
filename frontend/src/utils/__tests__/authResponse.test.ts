import test from 'node:test';
import assert from 'node:assert/strict';
import { normalizeAuthResponse } from '../authResponse.ts';

const sampleUser = {
  id: 1,
  email: 'driver@example.com',
  first_name: 'Іван',
  last_name: 'Франко',
  is_active: true,
  is_staff: false,
  date_joined: '2026-12-07T00:00:00Z',
};

test('normalizeAuthResponse handles flat SimpleJWT login payload and nested register payload', () => {
  const loginNormalized = normalizeAuthResponse({
    access: 'access-jwt',
    refresh: 'refresh-jwt',
    user: sampleUser,
  });
  assert.deepEqual(loginNormalized, {
    tokens: { access: 'access-jwt', refresh: 'refresh-jwt' },
    user: sampleUser,
  });

  const registerNormalized = normalizeAuthResponse({
    tokens: { access: 'reg-access', refresh: 'reg-refresh' },
    user: sampleUser,
  });
  assert.deepEqual(registerNormalized, {
    tokens: { access: 'reg-access', refresh: 'reg-refresh' },
    user: sampleUser,
  });

  assert.throws(() => normalizeAuthResponse({ access: 'only-access' }), /Некоректний формат/);
});
