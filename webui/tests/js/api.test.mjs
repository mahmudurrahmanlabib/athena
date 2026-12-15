// The API helper (static/js/lib.js): a conditional request sends the tag it was given, and the server's 304 means "no
// change" instead of an error. Run with `node --test webui/tests/js/*.test.mjs`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { api } from '../../agentwebui/static/js/lib.js';

function answering(status, body = null, headers = {}) {
  const seen = [];
  globalThis.fetch = async (path, init) => {
    seen.push({ path, headers: init.headers });
    return new Response(status === 304 ? null : JSON.stringify(body), { status, headers });
  };
  return seen;
}

test('a request with a tag sends If-None-Match and reads a 304 as no change', async () => {
  const seen = answering(304, null, { ETag: '"abc"' });
  assert.equal(await api('/api/chats', { etag: 'W/"abc"' }), null);
  assert.equal(seen[0].headers['If-None-Match'], 'W/"abc"');
  const response = await api('/api/chats', { etag: '"abc"', raw: true });
  assert.equal(response.status, 304);
});

test('a request without a tag sends none and gets the body', async () => {
  const seen = answering(200, [{ id: 'c1' }], { ETag: '"def"' });
  assert.deepEqual(await api('/api/chats'), [{ id: 'c1' }]);
  assert.equal(seen[0].headers['If-None-Match'], undefined);
});

test('an error is still an error', async () => {
  answering(500, { error: 'broken' });
  await assert.rejects(api('/api/chats', { etag: '"abc"' }), { status: 500, message: 'broken' });
});
