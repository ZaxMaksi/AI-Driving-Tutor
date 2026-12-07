import test from 'node:test';
import assert from 'node:assert/strict';
import { formatApiError } from '../apiError.ts';

test('formatApiError distinguishes rate limit, timeout, provider failure and exam restriction', () => {
  assert.match(
    formatApiError({ response: { status: 429, data: {} } }),
    /ліміт|квоту/i
  );
  assert.match(
    formatApiError({ response: { status: 504, data: {} } }),
    /очікування/i
  );
  assert.match(
    formatApiError({ response: { status: 503, data: {} } }),
    /тимчасово недоступний/i
  );
  assert.match(
    formatApiError({ response: { status: 502, data: {} } }),
    /некоректну або порожню/i
  );
  assert.equal(
    formatApiError({
      response: {
        status: 403,
        data: { detail: 'Під час активного іспиту отримання пояснень заборонено.' },
      },
    }),
    'Під час активного іспиту отримання пояснень заборонено.'
  );
});
