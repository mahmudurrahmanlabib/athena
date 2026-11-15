// The Athena dashboard's plumbing and shared parts: the bridge to Athena's reviewer API (/api/athena/…), loading and
// polling, times, pills, and the draft card that Approvals and a case both show. Athena-specific (this fork).
// Everything Athena sends can hold customer data, so it is always rendered as text, never as HTML.
import { html, useState, useEffect, useRef, store, toast, cx, ago, ApiError } from './lib.js';
import { Icon } from './icons.js';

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

// A page in Athena's console (ATHENA_CONSOLE_URL), or null without one: then there is no link to show.
export function consoleHref(path) {
  const base = store.get().consoleUrl;
  if (!base) return null;
  if (/^https?:\/\//i.test(path || '')) return path;
  return `${base.replace(/\/+$/, '')}/${String(path || '').replace(/^\/+/, '')}`;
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
export const Text = ({ children, class: klass }) => html`<div class=${cx('ath-text', klass)}>${children ?? ''}</div>`;

// --- pills ---
const TONE = {
  sev1: 'bad', sev2: 'warn', new: 'ac', investigating: 'ac', escalated: 'bad', resolved: 'ok', open: 'bad', recovering: 'warn',
  up: 'ok', ok: 'ok', down: 'bad', proposed: 'warn', verified: 'ok', rejected: 'bad', pending: 'warn', approved: 'ok', sent: 'ok',
  failed: 'bad', merged: 'ac', released: 'ac', deployed: 'ac',
};
export const Pill = ({ value, tone, icon, title }) => (value == null || value === '' ? null
  : html`<span class=${cx('pill', tone ?? TONE[value])} title=${title}>${icon && html`<${Icon} name=${icon} />`}${label(value)}</span>`);
export const Attention = () => html`<span class="pill warn" title="Needs attention"><${Icon} name="notification" />Attention</span>`;
export const Level = ({ level }) => html`<span class=${cx('pill', level >= 5 ? 'bad' : level >= 4 ? 'warn' : 'ac')}
  title=${`Needs a reviewer cleared for L${level}`}>L${level}</span>`;
export function Confidence({ value }) {
  if (value == null) return null;
  const pct = Math.round(Number(value) * 100);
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

// --- a draft waiting for approval: approve the exact revision on screen, edit it into a new one, or reject it ---
export function DraftCard({ draft, onChanged, withCase = true }) {
  const [shown, setShown] = useState(draft); // approving binds to the revision and hash on screen
  const [changed, setChanged] = useState(false);
  const [mode, setMode] = useState(null); // 'edit' | 'reject'
  const [body, setBody] = useState(draft.body || '');
  const [subject, setSubject] = useState(draft.subject || '');
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState('');
  const [error, setError] = useState(null);
  const [done, setDone] = useState(null);
  const [evidenceOpen, setEvidenceOpen] = useState(true);
  const root = useRef(null);
  useEffect(() => { if (mode) root.current?.querySelector(mode === 'edit' ? 'textarea' : 'input')?.focus(); }, [mode]);
  useEffect(() => {
    if (draft.revision === shown.revision && draft.content_hash === shown.content_hash) return;
    setShown(draft);
    setChanged(true); // someone else changed it: say so, so an approval never lands on text nobody read
    if (mode !== 'edit') { setBody(draft.body || ''); setSubject(draft.subject || ''); }
  }, [draft.revision, draft.content_hash]);
  const hasSubject = shown.subject != null && shown.subject !== '';
  const title = shown.case_title || shown.case_id || 'this draft';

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
    setDone({ text: 'Rejected. Athena will rework it.', status: r?.status });
    toast(`Rejected the draft for “${title}”.`);
    onChanged?.();
  });
  const save = () => act('edit', hasSubject ? { body, subject } : { body }, (next) => {
    setShown(next);
    setChanged(false);
    setMode(null);
    setBody(next.body || '');
    setSubject(next.subject || '');
    toast(`Saved as r${next.revision}. Approve that revision to send it.`);
    onChanged?.();
  });
  const cancel = () => { setMode(null); setBody(shown.body || ''); setSubject(shown.subject || ''); setNote(''); setError(null); };
  const escape = (e) => { if (e.key === 'Escape') { e.stopPropagation(); cancel(); } };
  const unchanged = body === (shown.body || '') && subject === (shown.subject || '');
  const evidence = Array.isArray(shown.evidence) ? shown.evidence : shown.evidence ? [shown.evidence] : [];
  const id = `drf-${shown.id}`;

  if (done) {
    return html`<div class="nt ok" role="status"><${Icon} name="success" /><div><b>${done.text}</b>
      <p>${title}${done.status ? ` · now ${label(done.status).toLowerCase()}` : ''}</p></div></div>`;
  }
  return html`<article class="card ath-draft" ref=${root} aria-labelledby=${`${id}-h`}>
    <div class="ath-draft-head">
      <div class="ath-line">
        <h3 id=${`${id}-h`} class="ath-draft-kind">${label(shown.kind) || 'Draft'}</h3>
        <${Level} level=${shown.level} />
        <span class="tn" title="Revision">r${shown.revision}</span>
        <${Confidence} value=${shown.confidence} />
        ${changed && html`<span class="pill warn" title="Athena or another reviewer changed this draft since it was first shown">Changed</span>`}
        <span class="ath-grow"></span>
        <span class="meta"><${When} at=${shown.created_at} /></span>
      </div>
      ${withCase && shown.case_id && html`<a class="ath-case-link" href=${`#/athena/cases/${encodeURIComponent(shown.case_id)}`}>
        <span class="ath-ellipsis">${shown.case_title || 'Untitled case'}</span><span class="tn">${shown.case_id}</span></a>`}
      ${(shown.connector || shown.destination) && html`<div class="ath-dest"><${Icon} name="arrow-right" size=${13} />
        <span>${shown.connector ? `Through ${shown.connector}` : 'Goes'}${shown.destination ? ` to ${shown.destination}` : ''}</span></div>`}
    </div>
    ${shown.internal_summary && html`<div class="ath-summary"><div class="cap">For the reviewer</div><${Text}>${shown.internal_summary}<//></div>`}
    ${evidence.length > 0 && html`<div class="ath-evidence">
      <button class="ath-toggle" aria-expanded=${evidenceOpen} aria-controls=${`${id}-ev`} onClick=${() => setEvidenceOpen(!evidenceOpen)}>
        <${Icon} name="chevron-right" size=${14} class="chev" />Evidence<span class="meta">${evidence.length}</span></button>
      ${evidenceOpen && html`<ul id=${`${id}-ev`}>${evidence.map((e, i) => html`<li key=${i}><${Text}>${show(e)}<//></li>`)}</ul>`}
    </div>`}
    ${shown.action && html`<div class="ath-action"><div class="cap">Action it runs</div><pre class="cmd">${JSON.stringify(shown.action, null, 2)}</pre></div>`}
    ${mode === 'edit' ? html`<div class="ath-draft-body ath-form" onKeyDown=${escape}>
        ${hasSubject && html`<div class="f"><label for=${`${id}-subj`}>Subject</label>
          <input id=${`${id}-subj`} class="inp" value=${subject} onInput=${(e) => setSubject(e.target.value)} /></div>`}
        <div class="f"><label for=${`${id}-body`}>Message</label>
          <textarea id=${`${id}-body`} class="inp ath-area" rows="10" value=${body} onInput=${(e) => setBody(e.target.value)}></textarea>
          <small>Saving makes r${shown.revision + 1}. Nothing is sent until that revision is approved.</small></div>
      </div>`
      : html`<div class="ath-draft-body">
        ${hasSubject && html`<div class="ath-subject"><span class="cap">Subject</span><span>${shown.subject}</span></div>`}
        <${Text} class="ath-message">${shown.body}<//>
      </div>`}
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
        <button class="btn btn-p" disabled=${!!busy} onClick=${approve}><${Icon} name="check" />${busy === 'approve' ? 'Approving…' : `Approve r${shown.revision}`}</button>
        <button class="btn" disabled=${!!busy} onClick=${() => { setError(null); setMode('edit'); }}><${Icon} name="pencil" />Edit</button>
        <button class="btn btn-g" disabled=${!!busy} onClick=${() => { setError(null); setMode('reject'); }}><${Icon} name="close" />Reject…</button>`}
    </div>
  </article>`;
}
