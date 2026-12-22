// Athena's records in the ⌘K palette: cases, drafts, knowledge, incidents and engineering issues, as POST
// /api/athena/search finds them for the signed-in person. Athena decides what they may see; this only shows it.
// The words go in the request's body, never in an address. Athena-specific (this fork).
import { useEffect, useRef, useState, api } from './lib.js';
import { pageHref } from './athena-embed.js';

export const SEARCH_ICONS = { case: 'chat', draft: 'pencil', knowledge: 'knowledge', incident: 'unverified', issue: 'branch' };

// Where a result opens in this app: its own views, or the console's page in the Athena tab for one draft or entry.
export function resultHref(result) {
  const url = String(result?.url || '').split('#')[0];
  const m = url.match(/^\/(cases|incidents)\/([^/?]+)$/);
  if (m) return `#/athena/${m[1] === 'cases' ? 'inbox' : 'incidents'}/${m[2]}`;
  return url.startsWith('/') && !url.startsWith('//') ? pageHref(url) : '#/athena';
}

const words = (s) => { const t = String(s || '').replace(/_/g, ' '); return t.charAt(0).toUpperCase() + t.slice(1); };

// "Open · Klasio · Priya Raman": what tells one result from the next.
export const resultMeta = (r) => [r.related && 'Close match', words(r.status), r.product, r.in !== 'Customer' && r.who].filter(Boolean).join(' · ');

export const plain = (pieces) => (pieces || []).map((p) => p.text).join('');

// A further page of one type, without the ones already shown (a record can move down the list between two pages).
export function withMore(groups, type, next) {
  return groups.map((g) => {
    if (g.type !== type) return g;
    const have = new Set(g.results.map((r) => r.id));
    const page = next?.results || [];
    return { ...g, results: [...g.results, ...page.filter((r) => !have.has(r.id))], seen: (g.seen || g.results.length) + page.length, more: !!next?.more };
  });
}

// The row Enter opens when none was picked: the one that was first when these words were first shown. Results that arrive
// later may go above it, but never under someone's finger. `held` is {q, key} from the last time.
export function holdFirst(held, q, rows) {
  if (held.q === q && rows.some((r) => r.key === held.key)) return held;
  return { q, key: rows[0] && !rows[0].stale ? rows[0].key : '' };
}

const NOTHING = { groups: [], state: 'idle', q: '' };

export function useAthenaSearch(q, enabled) {
  const [found, setFound] = useState(NOTHING);
  const [again, setAgain] = useState(0);
  const asked = useRef('');
  const loading = useRef(new Set());  // the types a further page is on its way for
  const needle = q.trim().slice(0, 200);
  asked.current = needle;
  useEffect(() => {
    if (!enabled || needle.length < 2) { setFound(enabled && needle ? { groups: [], state: 'short', q: needle } : NOTHING); return undefined; }
    setFound((f) => ({ ...f, state: 'busy' }));
    let live = true;
    const timer = setTimeout(() => api('/api/athena/search', { method: 'POST', body: { q: needle } })
      .then((d) => { if (live) setFound({ groups: d.groups || [], state: d.short ? 'short' : 'done', q: needle }); })
      .catch(() => { if (live) setFound({ groups: [], state: 'failed', q: needle }); }), 220);
    return () => { live = false; clearTimeout(timer); };
  }, [needle, enabled, again]);
  const stale = found.state === 'busy' || found.q !== needle;  // still the results for the earlier words
  const more = (group) => {
    const page = `${needle}\n${group.type}`;
    if (stale || loading.current.has(page)) return undefined;  // twice the same page would skip the one after it
    loading.current.add(page);
    return api('/api/athena/search', { method: 'POST', body: { q: needle, type: group.type, offset: group.seen || group.results.length } })
      .then((d) => { if (asked.current === needle) setFound((f) => ({ ...f, groups: withMore(f.groups, group.type, d.groups?.[0]) })); })
      .catch(() => { if (asked.current === needle) setFound((f) => ({ ...f, groups: [], state: 'failed' })); })
      .finally(() => loading.current.delete(page));
  };
  return { ...found, stale, more, retry: () => setAgain((n) => n + 1) };
}
