// Signing out (static/js/lib.js): the store goes back to how the page started, keys added since included, and a reply
// stream stops being read when its reading is aborted. Run with `node --test webui/tests/js/*.test.mjs`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { store, initialState, readEvents } from '../../agentwebui/static/js/lib.js';

test('a reset store holds only what it is given, not what the last person left', () => {
  store.set({ signedIn: true, draftText: 'half a sentence', athenaMe: { name: 'Someone' }, chats: [{ id: 'c1' }] });
  store.reset({ ...structuredClone(initialState), prefs: { theme: 'dark' } });
  const s = store.get();
  assert.equal(s.signedIn, null);
  assert.equal(s.draftText, undefined);
  assert.equal(s.athenaMe, undefined);
  assert.deepEqual(s.chats, []);
  assert.deepEqual(s.prefs, { theme: 'dark' });
});

test('a reset tells every subscriber', () => {
  let seen = null;
  const stop = store.subscribe((s) => { seen = s; });
  store.reset({ ...structuredClone(initialState) });
  stop();
  assert.equal(seen, store.get());
});

test('the initial state cannot be changed by accident', () => {
  assert.ok(Object.isFrozen(initialState));
});

test('aborting stops reading a reply stream and closes it', async () => {
  let cancelled = false;
  const encoder = new TextEncoder();
  const body = new ReadableStream({
    start(controller) { controller.enqueue(encoder.encode('data: {"type":"delta","text":"a"}\n\n')); },
    cancel() { cancelled = true; },
  });
  const reading = new AbortController();
  const events = [];
  const done = readEvents(new Response(body), (event) => { events.push(event); reading.abort(); }, reading.signal);
  await done;
  assert.deepEqual(events, [{ type: 'delta', text: 'a' }]);
  assert.ok(cancelled);
});

test('a stream already aborted is not read at all', async () => {
  const reading = new AbortController();
  reading.abort();
  const events = [];
  await readEvents(new Response('data: {"type":"delta","text":"a"}\n\n'), (event) => events.push(event), reading.signal);
  assert.deepEqual(events, []);
});
