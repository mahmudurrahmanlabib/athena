// Athena's console pages inside the Athena tab (Projects, People, Goals, Watched pages, Settings, Setup steps).
// The console renders a page without its own shell when it's in a frame (Athena's web/embed.py), so the Athena tab
// is the only navigation. The page and this app talk through postMessage, checked against the console's origin:
//   from the page: {type: 'athena:page', path, title}  (where it is now: the address follows it)
//                  {type: 'athena:open', hash}         (a link to Chat, Inbox, Approvals or Knowledge: open it here)
//   to the page:   {type: 'athena:theme', theme}       ('light' or 'dark': this app's theme, whenever it changes and
//                                                       whenever a page loads; the first page also gets athena_theme=)
// Athena-specific (this fork).
import { html, useEffect, useRef, store, useStore, navigate } from './lib.js';
import { newChat } from './actions.js';
import { frameTheme, pagePath } from './athena-frame.js';

// Which Athena tab section a console page belongs to (the same rules as Athena's web/embed.py section()).
export function sectionOf(path) {
  const p = String(path || '').split('?')[0];
  if (p.startsWith('/products') || p.startsWith('/projects')) return 'projects';
  if (p.startsWith('/settings/users')) return 'people';
  if (p === '/goals' || (p.startsWith('/routines/') && p.endsWith('/goals'))) return 'goals';
  if (p.startsWith('/watched-pages')) return 'watched';
  if (p.startsWith('/setup')) return 'setup';
  return 'settings';
}

// A console page as a link inside this app: #/athena/<section>?p=<path>.
export function pageHref(path) {
  const p = String(path || '/');
  return `#/athena/${sectionOf(p)}?p=${encodeURIComponent(p)}`;
}

export function consoleOrigin() {
  const base = store.get().consoleUrl;
  try { return base ? new URL(base).origin : ''; } catch { return ''; }
}

// This app's theme as the console knows them: light themes (Light, Paper, a light Custom) are 'light', the rest 'dark'.
export function chatTheme() {
  try { return frameTheme(getComputedStyle(document.documentElement).colorScheme); } catch { return 'dark'; }
}

function postTheme(target) {
  const origin = consoleOrigin();
  if (!origin || !target) return;
  try { target.postMessage({ type: 'athena:theme', theme: chatTheme() }, origin); } catch { /* the frame is elsewhere */ }
}

// The frame. `path` is the console page to show; the frame only reloads when the page asked for isn't the one it
// already shows (its own navigation reports back through athena:page and moves the address along without a reload).
export function AthenaFrame({ path }) {
  const ref = useRef(null);
  const { consoleUrl, project } = useStore((s) => ({ consoleUrl: s.consoleUrl, project: s.athenaProject }));
  const origin = consoleOrigin();
  useEffect(() => {
    const frame = ref.current;
    if (!frame || !origin) return;
    const want = `${project || ''}|${path}`;  // the chat app's project goes along, so the page shows the same project
    if (frame.dataset.want !== want && (frame.dataset.path !== path || frame.dataset.project !== String(project || ''))) {
      frame.dataset.want = want; frame.dataset.path = path; frame.dataset.project = String(project || '');
      frame.src = `${origin}${path}${path.includes('?') ? '&' : '?'}athena_project=${encodeURIComponent(project || '')}`
        + `&athena_theme=${chatTheme()}`;
    }
  }, [path, origin, consoleUrl, project]);
  if (!origin) {
    return html`<div class="state-center"><div class="big">The console isn’t connected</div>
      <div class="sub">Set ATHENA_CONSOLE_URL in this server’s .env to Athena’s address, then restart it.</div></div>`;
  }
  return html`<iframe ref=${ref} class="ath-frame" title="Athena" allow="clipboard-read; clipboard-write"></iframe>`;
}

window.addEventListener('message', (e) => {
  const origin = consoleOrigin();
  if (!origin || e.origin !== origin || !e.data || typeof e.data !== 'object') return;
  const m = e.data;
  if (m.type === 'athena:open' && typeof m.hash === 'string' && m.hash.startsWith('#/')) {
    const ask = m.hash.startsWith('#/?ask=') ? decodeURIComponent(m.hash.slice(7)) : '';
    if (ask) { store.set({ pendingAsk: ask.slice(0, 4000) }); newChat(); } else navigate(m.hash);
    return;
  }
  if (m.type === 'athena:page' && typeof m.path === 'string' && m.path.startsWith('/')) {
    postTheme(e.source);  // a new page in the frame: in this app's theme, whatever it was drawn in
    const path = pagePath(m.path);  // without ours, which aren't the page's
    const frame = document.querySelector('iframe.ath-frame');
    if (frame) { frame.dataset.path = path; frame.dataset.want = `${frame.dataset.project || ''}|${path}`; }
    const view = sectionOf(path);
    history.replaceState(null, '', `#/athena/${view}?p=${encodeURIComponent(path)}`);
    store.set((s) => (s.route?.name === 'athena'
      ? { route: { ...s.route, view, id: '', query: { ...(s.route.query || {}), p: path } }, athenaFrameTitle: String(m.title || '') }
      : {}));
  }
});

// The theme changes (Settings · Appearance, or the device for System): every open frame follows at once.
let lastTheme = chatTheme();
new MutationObserver(() => {
  const now = chatTheme();
  if (now === lastTheme) return;
  lastTheme = now;
  for (const frame of document.querySelectorAll('iframe.ath-frame')) postTheme(frame.contentWindow);
}).observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style'] });
