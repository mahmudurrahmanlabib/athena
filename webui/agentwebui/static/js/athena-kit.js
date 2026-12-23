// The Athena dashboard's plumbing and shared parts: the bridge to Athena's reviewer API (/api/athena/…), loading and
// polling, times, pills, and the draft card that Approvals and a case both show. Athena-specific (this fork).
// Everything Athena sends can hold customer data, so it is always rendered as text, never as HTML.
import { html, useState, useEffect, useRef, store, useStore, toast, cx, ago, navigate, ApiError } from './lib.js';
import { Icon } from './icons.js';
import { pageHref } from './athena-embed.js';
import { ProductPicker, showAllProducts } from './athena-product.js';

const POLL_MS = 30000;
const REFRESH = 'awl:athena-refresh';
export const ATHENA_AGENT = 'athena'; // AGENT_ATHENA_COMMAND in .env: Athena as the chat's agent

// Athena's mini owl (static/brand/athena-owl.svg, the console's owl.svg) on its tile: Athena's mark on the sign-in
// pages, in the sidebar, on the home and beside the Athena tab. The tile is drawn from the theme's tokens.
const OWL = new URL('../brand/athena-owl.svg', import.meta.url).href;
export function OwlMark({ size = 28, label }) {
  const owl = Math.round(size * 0.64);
  return html`<span class="owl-tile" style=${`width: ${size}px; height: ${size}px; border-radius: ${Math.round(size * 0.28)}px`}
    role=${label ? 'img' : undefined} aria-label=${label || undefined} aria-hidden=${label ? undefined : 'true'}>
    <img src=${OWL} alt="" width=${owl} height=${owl} /></span>`;
}

// A page in Athena's console (ATHENA_CONSOLE_URL), or null without one: then there is no link to show. A path from
// Athena that starts with "/" (a product's logo, a photo) is on Athena's host, so it goes on the console's origin, not
// under ATHENA_CONSOLE_URL's own path (that is often https://<host>/account, and /account/products/… is no page).
export function consoleHref(path) {
  const base = store.get().consoleUrl;
  if (!base) return null;
  const p = String(path || '');
  if (/^https?:\/\//i.test(p)) return p;
  if (p.startsWith('/') && !p.startsWith('//')) {
    try { return `${new URL(base).origin}${p}`; } catch { return null; }
  }
  return `${base.replace(/\/+$/, '')}/${p.replace(/^\/+/, '')}`;
}

// The signed-in person's first name: Athena's account, else USER_NAME in .env.
export function firstName() {
  const { athenaUser, config } = store.get();
  const name = athenaUser?.name || config?.user_name || '';
  return name.trim().split(/\s+/)[0] || '';
}

// Like api() in lib.js, but it keeps the body of a 202 and reads Athena's {"detail": …} errors.
export async function ath(path, { method = 'GET', body } = {}) {
  const init = { method, headers: {} };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(`/api/athena/${path}`, init);
  } catch {
    throw new ApiError(0, 'Couldn’t reach the server. Check that it is running.');
  }
  if (response.status === 401) {
    store.set({ signedIn: false });
    throw new ApiError(401, 'Sign in first.');
  }
  const data = await response.json().catch(() => null);
  if (data?.code === 'password_change_required') store.set({ mustChange: true });
  if (!response.ok) throw new ApiError(response.status, reason(data) || `Athena answered ${response.status}.`);
  return data;
}

function reason(data) {
  const detail = data?.detail ?? data?.error;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map((d) => d?.msg || JSON.stringify(d)).join('; '); // FastAPI's 422
  return detail ? JSON.stringify(detail) : '';
}

// Ask every view on screen to load again (the header's refresh button, and after an action elsewhere).
export const refresh = () => window.dispatchEvent(new Event(REFRESH));

// Load one Athena path. With `poll`, again every 30 s while the page is visible, and as soon as it is shown again.
// A failed reload keeps what is on screen and reports the error beside it.
export function useAthena(path, { poll = false } = {}) {
  const [state, setState] = useState({ data: null, error: null, loading: !!path });
  const run = useRef(null);
  useEffect(() => {
    if (!path) { setState({ data: null, error: null, loading: false }); return undefined; }
    let alive = true, latest = 0;
    setState({ data: null, error: null, loading: true });
    const load = async () => {
      const mine = ++latest;
      try {
        const data = await ath(path);
        if (alive && mine === latest) setState({ data, error: null, loading: false });
      } catch (e) {
        if (alive && mine === latest && e.status !== 401) setState((s) => ({ ...s, error: e, loading: false }));
      }
    };
    run.current = load;
    load();
    const shown = () => { if (!document.hidden) load(); };
    window.addEventListener(REFRESH, load);
    if (poll) document.addEventListener('visibilitychange', shown);
    const timer = poll ? setInterval(() => { if (!document.hidden) load(); }, POLL_MS) : 0;
    return () => {
      alive = false;
      clearInterval(timer);
      window.removeEventListener(REFRESH, load);
      document.removeEventListener('visibilitychange', shown);
    };
  }, [path, poll]);
  return { ...state, reload: () => run.current?.() };
}

// --- text and numbers ---
// Athena's times are ISO-8601 and may be naive UTC ("2026-11-12T09:30"): those are read as UTC.
export function epoch(iso) {
  if (!iso) return null;
  const s = String(iso);
  const t = Date.parse(s.includes('T') && !/(Z|[+-]\d\d:?\d\d)$/i.test(s) ? `${s}Z` : s);
  return Number.isNaN(t) ? null : t / 1000;
}

function relative(t) {
  const ahead = t - Date.now() / 1000;
  if (ahead <= 60) return ago(t);
  if (ahead < 3600) return `in ${Math.round(ahead / 60)} min`;
  if (ahead < 86400) { const h = Math.round(ahead / 3600); return `in ${h} hour${h > 1 ? 's' : ''}`; }
  return new Date(t * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

export function When({ at, empty = '—' }) {
  const t = epoch(at);
  if (t == null) return html`<span>${empty}</span>`;
  return html`<time datetime=${at} title=${new Date(t * 1000).toLocaleString()}>${relative(t)}</time>`;
}

export const fullTime = (at) => { const t = epoch(at); return t == null ? '—' : new Date(t * 1000).toLocaleString(); };

// "awaiting_customer" → "Awaiting customer", "sev1" → "Sev 1", "acp" → "ACP"
const WORDS = { acp: 'ACP', cli: 'CLI', api: 'API', mcp: 'MCP' };
export function label(value) {
  const s = String(value ?? '').replace(/_/g, ' ').trim();
  if (WORDS[s.toLowerCase()]) return WORDS[s.toLowerCase()];
  if (/^sev\d$/i.test(s)) return `Sev ${s.slice(3)}`;
  return s ? s[0].toUpperCase() + s.slice(1) : '';
}

// Any value Athena sends, as one line of text.
export function show(value) {
  if (value == null || value === '') return '—';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

export const num = (n) => (n == null ? '—' : Number(n).toLocaleString());
const compact = new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 });
export const short = (n) => (n == null ? '—' : compact.format(n));

// Only web links leave the page; anything else (javascript:, data:) stays text.
export const webUrl = (url) => (/^https?:\/\/[^\s]+$/i.test(String(url || '')) ? String(url) : null);

// Customer and agent text, exactly as written: whitespace kept, never parsed as HTML or Markdown.
// Round 10: a case's conversation opened where it lives (FreeScout #12345, a Crisp chat). `link` is {url, label, title}
// from Athena (ConnectorSet.case_link); nothing without one. Always beside a row's link, never inside it.
export const CaseLink = ({ link, class: klass }) => (link && webUrl(link.url)
  ? html`<a class=${cx('ath-ext', klass)} href=${link.url} target="_blank" rel="noopener" title=${link.title || 'Open where it lives'}
      onClick=${(e) => e.stopPropagation()}>${link.label}<span aria-hidden="true"> ↗</span></a>` : null);

export const Text = ({ children, class: klass }) => html`<div class=${cx('ath-text', klass)}>${children ?? ''}</div>`;

// --- pills ---
const TONE = {
  sev1: 'bad', sev2: 'warn', new: 'ac', investigating: 'ac', escalated: 'bad', resolved: 'ok', open: 'bad', recovering: 'warn',
  up: 'ok', ok: 'ok', down: 'bad', proposed: 'warn', needs_review: 'warn', verified: 'ok', rejected: 'bad', pending: 'warn', approved: 'ok', sent: 'ok',
  failed: 'bad', merged: 'ac', released: 'ac', deployed: 'ac',
};
export const Pill = ({ value, tone, icon, title }) => (value == null || value === '' ? null
  : html`<span class=${cx('pill', tone ?? TONE[value])} title=${title}>${icon && html`<${Icon} name=${icon} />`}${label(value)}</span>`);
export const Attention = () => html`<span class="pill warn" title="Needs attention"><${Icon} name="notification" />Attention</span>`;
export const Level = ({ level }) => html`<span class=${cx('pill', level >= 5 ? 'bad' : level >= 4 ? 'warn' : 'ac')}
  title=${`Needs a reviewer cleared for L${level}`}>L${level}</span>`;
export function Confidence({ value }) {
  if (typeof value !== 'number' || !(value >= 0 && value <= 1)) return null; // no usable number: a model may send 82 or "high"
  const pct = Math.round(value * 100);
  return html`<span class=${cx('pill', pct >= 80 ? 'ok' : pct >= 50 ? 'warn' : 'bad')} title="Athena’s confidence in this draft">${pct}% confident</span>`;
}

// --- layout and states ---
export function Section({ id, title, sub, action, children }) {
  return html`<section class="ath-sec" aria-labelledby=${id}>
    <div class="ath-sec-head"><div class="ath-grow"><h2 id=${id} class="h2">${title}</h2>${sub && html`<p class="sub">${sub}</p>`}</div>${action}</div>
    ${children}
  </section>`;
}

export const Empty = ({ icon = 'check', children }) => html`<div class="card ath-empty"><${Icon} name=${icon} size=${18} /><span>${children}</span></div>`;

export const Skeleton = ({ rows = 3 }) => html`<div class="card ath-skel" aria-busy="true" aria-label="Loading">
  ${Array.from({ length: rows }, (_, i) => html`<div class="skeleton" key=${i}><span style="width: 55%"></span><span style="width: 35%; height: 10px"></span></div>`)}</div>`;

// Why a view has nothing to show: Athena unreachable, a missing record, or another error, with a way to try again.
export function Failure({ error, what = 'this', onRetry }) {
  const away = error.status === 502 || error.status === 0;
  const missing = error.status === 404;
  return html`<div class="state-center ath-state" role="alert">
    <span class="ico" style=${`width: 44px; height: 44px; border-radius: 12px; ${missing ? '' : 'background: var(--bad-soft); color: var(--bad)'}`}>
      <${Icon} name=${away ? 'offline' : missing ? 'search' : 'error'} size=${20} /></span>
    <div class="big">${away ? 'Athena isn’t answering' : missing ? `Couldn’t find ${what}` : `Couldn’t load ${what}`}</div>
    <div class="sub">${error.message === 'Athena is unreachable' ? 'This server couldn’t reach Athena at ATHENA_URL. It may be restarting.' : error.message}</div>
    ${onRetry && html`<button class="btn" onClick=${onRetry}><${Icon} name="refresh" />Try again</button>`}
  </div>`;
}

// A reload that failed while older data stays on screen.
export const Stale = ({ error }) => (error ? html`<div class="nt warn" role="status"><${Icon} name="offline" />
  <div><b>Showing what loaded last</b><p>${error.message}</p></div></div>` : null);

// --- words before codes ---
// A case's severity and status in words, the code second (inbox_stats.SEVERITY_WORDS and STATUS_WORDS).
export const SEVERITY = { sev1: ['Urgent', 'bad'], sev2: ['High', 'warn'], sev3: ['Normal', ''], sev4: ['Low', ''] };
export const STATUS = { new: ['New', 'ac'], triaged: ['Triaged', ''], investigating: ['Investigating', ''],
  awaiting_customer: ['Waiting on customer', ''], escalated: ['With engineering', 'warn'], resolved: ['Resolved', 'ok'], closed: ['Closed', ''] };
export const sevCode = (sev) => String(sev || '').toUpperCase().replace('SEV', 'Sev ');
export function Severity({ value, words, tone }) {
  if (!value) return null;
  const [w, t] = SEVERITY[value] || [label(value), ''];
  return html`<span class=${cx('pill', tone ?? t)} title=${sevCode(value)}>${words || w}</span>`;
}
export function Status({ value, words }) {
  if (!value) return null;
  const [w, t] = STATUS[value] || [label(value), ''];
  return html`<span class=${cx('pill', t)}>${words || w}</span>`;
}

// Where a case came from: a ticket, a live chat or a query (inbox_stats.channel_kind), as a glyph in the Icons
// board's stroke family.
const GLYPHS = {
  ticket: ['M4 4h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Z', 'm22 7-10 6L2 7'],
  live_chat: ['M7.9 20A9 9 0 1 0 4 16.1L2 22Z'],
  query: ['M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20Z', 'M9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 3', 'M12 17h.01'],
};
export const KindGlyph = ({ kind, size = 16 }) => html`<svg class="i" viewBox="0 0 24 24" aria-hidden="true" style=${`width: ${size}px; height: ${size}px`}>
  ${(GLYPHS[kind] || GLYPHS.query).map((d) => html`<path d=${d} />`)}</svg>`;

// A console path (/drafts/…, /cases/…, /knowledge) as a place in this app: Athena's own views where there is one,
// else the console page inside the Athena tab.
export function chatHref(path) {
  const p = String(path || '');
  if (p.startsWith('#/')) return p;
  const m = p.match(/^\/(drafts|cases|incidents)\/([A-Za-z0-9_-]+)/);
  if (m?.[1] === 'drafts') return `#/athena/approvals?open=${encodeURIComponent(m[2])}`;
  if (m?.[1] === 'cases') return `#/athena/inbox/${encodeURIComponent(m[2])}`;
  if (m?.[1] === 'incidents') return `#/athena/incidents/${encodeURIComponent(m[2])}`;
  if (p.startsWith('/approvals')) return '#/athena/approvals';
  if (p.startsWith('/inbox')) return `#/athena/inbox${p.slice(6).split('#')[0]}`;
  if (p.startsWith('/knowledge')) return '#/athena/knowledge';
  return p.startsWith('/') ? pageHref(p) : null;
}

// --- the person's product: the one product selection (athena-product.js) narrows every view that lists cases or
// knowledge. "All products" widens them (and "What needs you" on the home); a link with `?project=all` turns it on.
// `ready` is false until the products are loaded, so a view never shows every product's numbers for a moment before
// narrowing.
export function useProjectScope() {
  const { projects, current, allOn, query } = useStore((s) => ({ projects: s.athenaProjects, current: s.athenaProject,
    allOn: !!s.athenaAll, query: s.route?.query }));
  const list = Array.isArray(projects) ? projects : [];
  const asked = query?.project === 'all' && list.length > 1;
  useEffect(() => { if (asked && !allOn) showAllProducts(true); }, [asked]);
  const all = (allOn || asked) && list.length > 1;
  const project = all ? null : list.find((p) => p.id === current) || list[0] || null;
  return { ready: projects !== undefined, projects: list, project, all, param: project ? `project=${encodeURIComponent(project.id)}` : '' };
}

// The product a view shows, with the same picker as the sidebar's and the composer's: picking a product (or "All
// products") changes it everywhere. The view's address keeps its other filters.
export function ProjectScope({ scope, base }) {
  if (!scope.projects.length) return null;
  const picked = () => {
    const query = { ...(store.get().route?.query || {}) };
    if (!query.project) return;
    delete query.project;
    const q = new URLSearchParams(Object.entries(query).filter(([, v]) => v)).toString();
    navigate(`${base}${q ? `?${q}` : ''}`);
  };
  return html`<${ProductPicker} all onPicked=${picked} />`;
}

// A heading with its lead and, on the right, what the page acts on.
export const Title = ({ title, lead, action }) => html`<div class="ath-title">
  <div class="ath-grow"><h1>${title}</h1>${lead && html`<p class="lead">${lead}</p>`}</div>${action && html`<div class="ath-title-side">${action}</div>`}</div>`;

// --- a draft waiting for approval: approve the exact revision on screen, edit it into a new one, or reject it ---
// It shows its text and its sources (the knowledge it cites, its evidence) above Approve; there is no bulk approve.
// `head` false leaves out the heading when the draft opens inside a row that already says what it is (Approvals).
// A draft's kind in words (overview.KIND_WORDS).
export const DRAFT_KINDS = { reply: 'Reply', followup: 'Follow-up', ack: 'Acknowledgment', community_reply: 'Community reply',
  dev_issue: 'File an issue', dev_issue_comment: 'Issue comment', action: 'Action', notice: 'Customer notice', resolution: 'Resolution',
  info_request: 'Request for details' };
export const draftKind = (kind) => DRAFT_KINDS[kind] || label(kind) || 'Draft';
const LEVEL_WORDS = { 0: 'Runs on its own', 1: 'Runs on its own', 2: 'Runs by policy', 3: 'Needs one approval', 4: 'Needs an L4 reviewer', 5: 'Needs two people' };
export const levelWords = (level) => LEVEL_WORDS[level] || `Level ${level}`;
export const LevelWords = ({ level, words }) => html`<span class="ath-level"><span class=${cx('pill', level >= 5 ? 'bad' : level >= 4 ? 'warn' : 'ac')}>${words || levelWords(level)}</span>
  <span class="tn" title=${`Needs a reviewer cleared for L${level}`}>L${level}</span></span>`;

// One evidence item: a plain line (a web address is its own link), or an external agent's {claim, source, link, checked}.
const evidenceItem = (e) => (e && typeof e === 'object' && !Array.isArray(e) && 'claim' in e
  ? { text: show(e.claim), url: webUrl(e.link), source: e.source ? show(e.source) : null, checked: typeof e.checked === 'boolean' ? e.checked : null }
  : { text: show(e), url: webUrl(e), source: null, checked: null });

// A link's words are its own host and path: the claim beside it is a model's and could name another site. An address
// that hides where it leads (https://bank.example@evil.example) is not a link.
const site = (url) => {
  try {
    const at = new URL(webUrl(url));
    const words = `${at.host}${at.pathname}`.replace(/\/$/, '');
    return at.username || at.password ? null : words.length > 60 ? `${words.slice(0, 59)}…` : words;
  } catch { return null; }
};

function Sources({ draft, id }) {
  const cited = draft.sources?.knowledge || [];
  const evidence = draft.sources ? draft.sources.evidence || [] : (Array.isArray(draft.evidence) ? draft.evidence : draft.evidence ? [draft.evidence] : [])
    .map(evidenceItem);
  const citedIds = new Set(cited.map((k) => k.id));
  const rest = evidence.filter((e) => !cited.length || !citedIds.has(String(e.text).split(':')[0].trim()));
  if (!cited.length && !rest.length) {
    return html`<div class="ath-sources none"><span class="cap">Sources</span><span>No sources. Check the text against the case before you approve.</span></div>`;
  }
  return html`<section class="ath-sources" aria-labelledby=${`${id}-src`}>
    <h4 id=${`${id}-src`} class="cap">Sources<span class="meta">${cited.length + rest.length}</span></h4>
    <ul>
      ${cited.map((k) => html`<li key=${k.id} class="ath-source">
        <${Icon} name="knowledge" size=${14} />
        <a href=${`#/athena/knowledge?q=${encodeURIComponent(k.id)}`} class="ath-grow ath-ellipsis">${k.title || k.id}</a>
        ${k.internal && html`<span class="pill warn" title="Internal knowledge is never quoted to customers">Internal</span>`}
        <${Pill} value=${k.status} title=${k.status_words} /><span class="tn">${k.id}</span></li>`)}
      ${rest.map((e, i) => html`<li key=${`e${i}`} class="ath-source">
        <${Icon} name=${site(e.url) ? 'link' : 'file-text'} size=${14} />
        <span class="ath-grow ath-wrapline">${e.text !== e.url && e.text}${e.text !== e.url && site(e.url) && ' '}
          ${site(e.url) ? html`<a href=${e.url} target="_blank" rel="noopener noreferrer">${site(e.url)}</a>` : e.text === e.url && e.text}</span>
        ${e.source && html`<span class="meta ath-wrapline">${e.source}</span>`}
        ${e.checked === true ? html`<span class="pill ok" title="The agent says it verified this itself">Checked</span>`
          : e.checked === false ? html`<span class="pill warn" title="The agent could not verify this">Not checked</span>` : null}</li>`)}
    </ul>
  </section>`;
}

// The claim check (Athena's draft_verification): a second model listed each claim in the reply and whether the draft's
// evidence supports it. Its words are shown as text; a failed or slow check says "Not verified" and holds nothing back.
const CLAIM_PILL = { supported: 'ok', unsupported: 'bad', unverifiable: 'warn' };
function ClaimCheck({ check, id }) {
  if (!check || typeof check !== 'object') return null;
  if (check.status === 'running') return html`<div class="ath-sources none"><span class="cap">Claim check</span><span>Still checking.</span></div>`;
  if (check.status !== 'verified') {
    return html`<div class="ath-sources none"><span class="cap">Claim check</span><span class="pill warn">Not verified</span>
      <span>${check.reason ? `${show(check.reason)}. ` : ''}Check the claims against the evidence yourself.</span></div>`;
  }
  const n = check.counts || {};
  const claims = Array.isArray(check.claims) ? check.claims : [];
  return html`<section class="ath-sources" aria-labelledby=${`${id}-chk`}>
    <h4 id=${`${id}-chk`} class="cap">Claim check<span class="meta">${n.supported || 0} supported · ${n.unsupported || 0} unsupported · ${n.unverifiable || 0} unverifiable</span></h4>
    ${claims.length > 0 && html`<ul>${claims.map((c, i) => html`<li key=${`c${i}`} class="ath-source">
      <span class=${cx('pill', CLAIM_PILL[c.status] || 'warn')}>${show(c.status)}</span>
      <span class="ath-grow ath-wrapline">${show(c.claim)}${c.note ? html` <span class="meta">${show(c.note)}</span>` : null}</span>
      ${Array.isArray(c.evidence) && c.evidence.length > 0 && html`<span class="tn">evidence ${c.evidence.join(', ')}</span>`}</li>`)}</ul>`}
    ${check.by ? html`<p class="meta">Checked by ${show(check.by)}${check.fallback ? ` (the team's checker: ${show(check.fallback)})` : ''}.</p>` : null}
    ${check.same_as_writer ? html`<p class="meta"><span class="pill warn">Same model</span> The model that wrote this draft also checked it.</p>` : null}
  </section>`;
}

// A draft an external agent handed over (a teammate's own agent, through the remote MCP): who sent it, what it could
// not confirm and what it suggests. All of it is that agent's text, shown as text; nothing here is applied or run.
function HandedOver({ from }) {
  if (!from || typeof from !== 'object') return null;
  const lines = (list) => (Array.isArray(list) ? list.filter((x) => typeof x === 'string' && x) : []);
  const unconfirmed = lines(from.unconfirmed);
  const tags = lines(from.suggested_tags);
  const actions = lines(from.suggested_actions);
  const who = from.submitted_by_name || from.submitted_by;
  return html`<div class="nt warn ath-inline" role="note"><${Icon} name="unverified" /><div><b>From an external agent</b>
      <p>${who ? `${who}’s agent` : 'A teammate’s agent'}${from.client ? ` (${from.client})` : ''} wrote this outside Athena. Athena did not check it. Read it before you approve.</p></div></div>
    ${unconfirmed.length > 0 && html`<div class="ath-summary"><div class="cap">Could not confirm</div><${Text}>${unconfirmed.map((x) => `• ${x}`).join('\n')}<//></div>`}
    ${tags.length > 0 && html`<div class="ath-summary"><div class="cap">Suggested tags</div>
      <div class="ath-line ath-wrap">${tags.map((x, i) => html`<span class="pill" key=${i}>${x}</span>`)}</div></div>`}
    ${actions.length > 0 && html`<div class="ath-summary"><div class="cap">Suggested next steps (nothing runs them)</div><${Text}>${actions.map((x) => `• ${x}`).join('\n')}<//></div>`}`;
}

// A draft's ticket change (issue 178) as the edit form holds it: tags as one comma-separated line each.
const ticketFields = (d) => ({ close: !!d?.ticket?.close, add: (d?.ticket?.tags_add || []).join(', '), remove: (d?.ticket?.tags_remove || []).join(', ') });
const tagList = (text) => text.split(',').map((t) => t.trim()).filter(Boolean);
// A newer answer about the draft replaces its ticket keys whole: a draft whose connection turned the setting off has none.
const freshTicket = (old, next) => ({ ...Object.fromEntries(Object.entries(old).filter(([k]) => !k.startsWith('ticket'))), ...next });

export function DraftCard({ draft, onChanged, withCase = true, head = true }) {
  const [shown, setShown] = useState(draft); // approving binds to the revision and hash on screen
  const [changed, setChanged] = useState(false);
  const [mode, setMode] = useState(null); // 'edit' | 'reject'
  const [body, setBody] = useState(draft.body || '');
  const [subject, setSubject] = useState(draft.subject || '');
  const [note, setNote] = useState('');
  const [ticket, setTicket] = useState(ticketFields(draft)); // issue 178: close the ticket and its tags, part of the revision
  const [busy, setBusy] = useState('');
  const [error, setError] = useState(null);
  const [done, setDone] = useState(null);
  const root = useRef(null);
  useEffect(() => { if (mode) root.current?.querySelector(mode === 'edit' ? 'textarea' : 'input')?.focus(); }, [mode]);
  useEffect(() => {
    if (draft.revision === shown.revision && draft.content_hash === shown.content_hash) { setShown((x) => freshTicket(x, draft)); return; }
    setShown(draft);
    setChanged(true); // someone else changed it: say so, so an approval never lands on text nobody read
    if (mode !== 'edit') { setBody(draft.body || ''); setSubject(draft.subject || ''); setTicket(ticketFields(draft)); }
    // The ticket_*editable fields change without a new revision (a connection's setting): they rerun this too.
  }, [draft.revision, draft.content_hash, draft.ticket_editable, draft.ticket_close_editable, draft.ticket_tags_editable]);
  const hasSubject = shown.subject != null && shown.subject !== '';
  const title = shown.case_title || shown.case_id || 'this draft';
  const canApprove = shown.can_approve !== false;

  const act = async (verb, payload, after) => {
    setBusy(verb);
    setError(null);
    try { after(await ath(`drafts/${encodeURIComponent(shown.id)}/${verb}`, { method: 'POST', body: payload })); }
    catch (e) { if (e.status !== 401) setError({ verb, status: e.status, message: e.message }); }
    finally { setBusy(''); }
  };
  const approve = () => act('approve', { revision: shown.revision, content_hash: shown.content_hash }, (r) => {
    setDone({ text: `Approved r${shown.revision}`, status: r?.status });
    toast(`Approved r${shown.revision} of “${title}”.`);
    onChanged?.();
  });
  const reject = () => act('reject', note.trim() ? { note: note.trim() } : {}, (r) => {
    setDone({ text: 'Sent back. Athena will rework it.', status: r?.status });
    toast(`Rejected the draft for “${title}”.`);
    onChanged?.();
  });
  // Only the controls the card showed: the server says which (closing needs the setting and a record of what was read)
  const ticketPayload = {
    ...(shown.ticket_close_editable ? { close_ticket: ticket.close } : {}),
    ...(shown.ticket_tags_editable ? { tags_add: tagList(ticket.add), tags_remove: tagList(ticket.remove) } : {}),
  };
  const save = () => act('edit', { ...(hasSubject ? { body, subject } : { body }), ...ticketPayload }, (next) => {
    setShown(freshTicket(shown, next));
    setChanged(false);
    setMode(null);
    setBody(next.body || '');
    setSubject(next.subject || '');
    setTicket(ticketFields(next));
    toast(`Saved as r${next.revision}. Approve that revision to send it.`);
    onChanged?.();
  });
  const cancel = () => { setMode(null); setBody(shown.body || ''); setSubject(shown.subject || ''); setTicket(ticketFields(shown)); setNote(''); setError(null); };
  const escape = (e) => { if (e.key === 'Escape') { e.stopPropagation(); cancel(); } };
  const was = ticketFields(shown);
  const unchanged = body === (shown.body || '') && subject === (shown.subject || '')
    && ticket.close === was.close && ticket.add === was.add && ticket.remove === was.remove;
  const id = `drf-${shown.id}`;

  if (done) {
    return html`<div class="nt ok" role="status"><${Icon} name="success" /><div><b>${done.text}</b>
      <p>${title}${done.status ? ` · now ${label(done.status).toLowerCase()}` : ''}</p></div></div>`;
  }
  return html`<article class=${cx('card ath-draft', !head && 'bare')} ref=${root} aria-labelledby=${head ? `${id}-h` : undefined} aria-label=${head ? undefined : shown.title || draftKind(shown.kind)}>
    ${head && html`<div class="ath-draft-head">
      <div class="ath-line ath-wrap">
        <h3 id=${`${id}-h`} class="ath-draft-kind">${shown.title || draftKind(shown.kind)}</h3>
        <${LevelWords} level=${shown.level} words=${shown.level_words} />
        <${Confidence} value=${shown.confidence} />
        ${changed && html`<span class="pill warn" title="Athena or another reviewer changed this draft since it was first shown">Changed</span>`}
        <span class="ath-grow"></span>
        <span class="meta">r${shown.revision} · <${When} at=${shown.created_at} /></span>
      </div>
      ${withCase && shown.case_id && html`<div class="ath-line ath-case-line"><a class="ath-case-link" href=${`#/athena/inbox/${encodeURIComponent(shown.case_id)}`}>
        <span class="ath-ellipsis">${shown.case_title || 'Untitled case'}</span><span class="tn">${shown.case_id}</span></a><${CaseLink} link=${shown.case_link} /></div>`}
    </div>`}
    ${!head && changed && html`<div class="nt warn ath-inline" role="status"><${Icon} name="unverified" /><div><b>Changed since you opened it</b>
      <p>Athena or another reviewer saved r${shown.revision}. Read it again before you approve.</p></div></div>`}
    ${(shown.connector || shown.destination) && html`<div class="ath-dest"><${Icon} name="arrow-right" size=${13} />
      <span>${shown.connector ? `Through ${shown.connector}` : 'Goes'}${shown.destination ? ` to ${shown.destination}` : ''}</span></div>`}
    <${HandedOver} from=${shown.investigation} />
    ${shown.internal_summary && html`<div class="ath-summary"><div class="cap">For the reviewer</div><${Text}>${shown.internal_summary}<//></div>`}
    ${mode === 'edit' ? html`<div class="ath-draft-body ath-form" onKeyDown=${escape}>
        ${hasSubject && html`<div class="f"><label for=${`${id}-subj`}>Subject</label>
          <input id=${`${id}-subj`} class="inp" value=${subject} onInput=${(e) => setSubject(e.target.value)} /></div>`}
        <div class="f"><label for=${`${id}-body`}>Message</label>
          <textarea id=${`${id}-body`} class="inp ath-area" rows="10" value=${body} onInput=${(e) => setBody(e.target.value)}></textarea>
          <small>Saving makes r${shown.revision + 1}. Nothing is sent until that revision is approved.</small></div>
        ${shown.ticket_editable && html`<div class="f">
          ${shown.ticket_close_editable && html`<label class="ath-line"><input type="checkbox" checked=${ticket.close}
            onChange=${(e) => setTicket({ ...ticket, close: e.target.checked })} /> Close the ticket after sending</label>`}
          ${shown.ticket_tags_editable && html`<label for=${`${id}-tags-add`}>Tags to add</label>
          <input id=${`${id}-tags-add`} class="inp" placeholder="Existing helpdesk tags, comma separated" value=${ticket.add}
            onInput=${(e) => setTicket({ ...ticket, add: e.target.value })} />
          <label for=${`${id}-tags-remove`}>Tags to remove</label>
          <input id=${`${id}-tags-remove`} class="inp" value=${ticket.remove} onInput=${(e) => setTicket({ ...ticket, remove: e.target.value })} />`}
        </div>`}
      </div>`
      : html`<div class="ath-draft-body">
        ${hasSubject && html`<div class="ath-subject"><span class="cap">Subject</span><span>${shown.subject}</span></div>`}
        <${Text} class="ath-message">${shown.body}<//>
      </div>`}
    ${mode !== 'edit' && shown.ticket_line && html`<div class="ath-summary"><div class="cap">Ticket</div><${Text}>${shown.ticket_line}<//></div>`}
    ${shown.action && html`<div class="ath-action"><div class="cap">Action it runs</div><pre class="cmd">${JSON.stringify(shown.action, null, 2)}</pre></div>`}
    <${Sources} draft=${shown} id=${id} />
    <${ClaimCheck} check=${shown.verification} id=${id} />
    ${(shown.warnings || []).map((w) => html`<div class="nt warn ath-inline" role="note" key=${w}><${Icon} name="unverified" /><div><p>${w}</p></div></div>`)}
    ${shown.scheduled && html`<div class="nt info ath-inline" role="note"><${Icon} name="waiting" /><div><p>Athena is about to send this for you (auto-send). Approve, edit or reject it to decide yourself.</p></div></div>`}
    ${error && html`<div class="nt err ath-inline" role="alert"><${Icon} name="error" />
      <div class="ath-grow"><b>${error.status === 409 ? `Couldn’t ${error.verb} this revision` : `Couldn’t ${error.verb} the draft`}</b><p>${error.message}</p></div>
      ${error.status === 409 && html`<button class="btn btn-sm" onClick=${() => { setError(null); onChanged?.(); }}>Reload</button>`}</div>`}
    <div class="ath-draft-foot">
      ${mode === 'edit' ? html`
        <button class="btn btn-p" disabled=${!!busy || unchanged || !body.trim()} onClick=${save}>${busy === 'edit' ? 'Saving…' : `Save as r${shown.revision + 1}`}</button>
        <button class="btn btn-g" onClick=${cancel}>Cancel</button>`
      : mode === 'reject' ? html`
        <label class="sr" for=${`${id}-note`}>Why reject it</label>
        <input id=${`${id}-note`} class="inp ath-grow" placeholder="Why? Athena reworks it with this note" value=${note}
          onInput=${(e) => setNote(e.target.value)} onKeyDown=${(e) => { escape(e); if (e.key === 'Enter') reject(); }} />
        <button class="btn btn-dq" disabled=${!!busy} onClick=${reject}>${busy === 'reject' ? 'Rejecting…' : 'Reject draft'}</button>
        <button class="btn btn-g" onClick=${cancel}>Cancel</button>`
      : html`
        ${canApprove ? html`<button class="btn btn-p" disabled=${!!busy} onClick=${approve}><${Icon} name="check" />${busy === 'approve' ? 'Approving…' : `Approve r${shown.revision}`}</button>`
          : html`<span class="ath-cannot"><${Icon} name="locked" size=${14} />Needs a reviewer cleared for L${shown.level}</span>`}
        <button class="btn" disabled=${!!busy} onClick=${() => { setError(null); setMode('edit'); }}><${Icon} name="pencil" />Edit</button>
        <button class="btn btn-g" disabled=${!!busy} onClick=${() => { setError(null); setMode('reject'); }}><${Icon} name="close" />Reject…</button>`}
    </div>
  </article>`;
}
