// Athena's records in the ⌘K palette (static/js/athena-search.js): where a result opens, and adding a further page.
// Run with `node --test webui/tests/js/*.test.mjs`.
import { test } from 'node:test';
import assert from 'node:assert/strict';

// The module sits beside code that listens to the page as it loads; none of it runs here.
globalThis.window ??= globalThis;
globalThis.window.addEventListener ??= () => {};
globalThis.window.matchMedia ??= () => ({ matches: false, addEventListener() {} });
globalThis.MutationObserver ??= class { observe() {} };
globalThis.document ??= { documentElement: { hasAttribute: () => false }, addEventListener() {}, querySelector: () => null };
const { resultHref, resultMeta, withMore, plain, holdFirst } = await import('../../agentwebui/static/js/athena-search.js');

test('each kind of result opens its own page', () => {
  assert.equal(resultHref({ url: '/cases/case_1' }), '#/athena/inbox/case_1');
  assert.equal(resultHref({ url: '/incidents/inc_1' }), '#/athena/incidents/inc_1');
  assert.equal(resultHref({ url: '/drafts/drf_1' }), '#/athena/approvals?p=%2Fdrafts%2Fdrf_1');
  assert.equal(resultHref({ url: '/knowledge?entry=kn_1#e-kn_1' }), '#/athena/knowledge?p=%2Fknowledge%3Fentry%3Dkn_1');
});

test('an address outside Athena opens nothing of its own', () => {
  for (const url of ['https://evil.test/x', '//evil.test/x', 'javascript:alert(1)', '', undefined]) {
    assert.equal(resultHref({ url }), '#/athena');
  }
});

test('a further page adds only what is not shown yet and asks on from where it was', () => {
  const groups = [{ type: 'case', results: [{ id: 'a' }, { id: 'b' }], more: true }, { type: 'draft', results: [{ id: 'd' }], more: true }];
  const [cases, drafts] = withMore(groups, 'case', { results: [{ id: 'b' }, { id: 'c' }], more: false });
  assert.deepEqual(cases.results.map((r) => r.id), ['a', 'b', 'c']);
  assert.equal(cases.seen, 4);
  assert.equal(cases.more, false);
  assert.equal(drafts, groups[1]);
  assert.equal(withMore(groups, 'case', undefined)[0].more, false);
});

test('the line under a result says what tells it apart', () => {
  assert.equal(resultMeta({ status: 'needs_review', product: 'Klasio', who: '' }), 'Needs review · Klasio');
  assert.equal(resultMeta({ related: true, status: 'verified' }), 'Close match · Verified');
  assert.equal(plain([{ text: 'Refund ', match: false }, { text: 'late', match: true }]), 'Refund late');
});

test('results that arrive later never move under Enter', () => {
  const rows = (...keys) => keys.map((key) => ({ key }));
  let held = holdFirst({ q: '', key: '' }, 'ref', rows('chat-1', 'chat-2'));
  assert.equal(held.key, 'chat-1');
  held = holdFirst(held, 'ref', rows('case-9', 'chat-1', 'chat-2'));
  assert.equal(held.key, 'chat-1');
  assert.equal(holdFirst(held, 'refu', rows('case-9', 'chat-1')).key, 'case-9');  // other words start over
  assert.equal(holdFirst(held, 'ref', rows('case-9')).key, 'case-9');  // it is gone
});

test('a result for the earlier words is never the one held', () => {
  const held = holdFirst({ q: 'ref', key: 'case-1' }, 'refu', [{ key: 'case-1', stale: true }, { key: 'chat-1' }]);
  assert.equal(held.key, 'chat-1');  // Enter opens it, though dimmed rows stand above
  assert.equal(holdFirst(held, 'refu', [{ key: 'case-2' }, { key: 'chat-1' }]).key, 'chat-1');
  const none = holdFirst({ q: 'ref', key: 'case-1' }, 'refu', [{ key: 'case-1', stale: true }]);
  assert.equal(none.key, '');
  assert.equal(holdFirst(none, 'refu', [{ key: 'case-2' }]).key, 'case-2');
});
