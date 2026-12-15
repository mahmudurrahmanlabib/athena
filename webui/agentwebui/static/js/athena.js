// The Athena dashboard (#/athena/…): Overview, Approvals, Cases, Incidents, Knowledge, Usage & status and, for
// Admins, Setup, read from Athena's reviewer API through the server's /api/athena bridge. Shown when ATHENA_URL is
// set in .env. Athena-specific (this fork); cases, incidents and knowledge are in athena-records.js, Setup in
// athena-setup.js, shared parts in athena-kit.js.
import { html, useEffect, useRef, store, useStore, cx, navigate } from './lib.js';
import { Icon } from './icons.js';
import { useAthena, refresh, label, num, short, show, Section, Empty, Skeleton, Failure, Stale, DraftCard, Pill, OwlMark } from './athena-kit.js';
import * as records from './athena-records.js';
import { AthenaFrame } from './athena-embed.js';
import { AthenaBell } from './athena-bell.js';
import { SetupTab, useSetup, counts } from './athena-setup.js';
import { seesView } from './athena-can.js';

const { CaseDetail, CaseRow, Incidents, IncidentDetail, IncidentRow, Knowledge } = records;
const InboxView = records.Inbox || records.Cases;

// The Athena tab: [id, icon, name, console page (embedded views)]. Who sees which: athena-can.js (VIEW_NEEDS), from the
// permissions Athena sends with the session (Settings → Roles & permissions), never from the role's name.
// Native views read Athena's API; embedded ones show the console's own page without its shell (athena-embed.js).
const VIEWS = [
  ['overview', 'gauge', 'Overview'],
  ['inbox', 'chat', 'Inbox'],
  ['approvals', 'verified', 'Approvals'],
  ['incidents', 'unverified', 'Incidents'],
  ['knowledge', 'knowledge', 'Knowledge'],
  ['projects', 'layers', 'Products', '/products'],
  ['people', 'users', 'People', '/settings/users'],
  ['goals', 'star', 'Goals', '/goals'],
  ['watched', 'eye', 'Watched pages', '/watched-pages'],
  ['usage', 'usage', 'Usage'],
  ['settings', 'settings', 'Settings', '/settings'],
  ['guide', 'info', 'How it works'], // How Athena works, for everyone (athena-guide.js)
];
const SETUP_VIEW = ['setup', 'list', 'Setup']; // only for those Athena shows setup to (Admins)
const ALIASES = { cases: 'inbox' };

export function AthenaScreen() {
  const { route, enabled, pending, user, frameTitle } = useStore((s) => ({ route: s.route, enabled: !!s.config?.athena?.enabled,
    pending: s.athenaPending, user: s.athenaUser, frameTitle: s.athenaFrameTitle }));
  const scroller = useRef(null);
  const setup = useSetup({ off: !enabled });
  const mine = VIEWS.filter((v) => seesView(user, v[0]));
  const views = setup.data || route.view === 'setup' ? [...mine, SETUP_VIEW] : mine;
  const asked = ALIASES[route.view] || route.view;
  const view = views.find(([id]) => id === asked) || VIEWS.find(([id]) => id === asked) || VIEWS[0];
  const framed = route.query?.p || view[3];
  const detail = (view[0] === 'inbox' || view[0] === 'incidents') && route.id;
  useEffect(() => { scroller.current?.scrollTo(0, 0); }, [view[0], route.id]);
  if (!enabled) {
    return html`<div class="ath"><${Header} />
      <div class="state-center"><span class="ico" style="width: 44px; height: 44px; border-radius: 12px"><${Icon} name="shield" size=${20} /></span>
        <div class="big">The Athena dashboard is off</div>
        <div class="sub">Set ATHENA_URL and ATHENA_REVIEWER_TOKEN in the server’s .env, then restart it.</div></div></div>`;
  }
  const page = framed ? html`<${AthenaFrame} path=${framed} />`
    : view[0] === 'approvals' ? html`<${Approvals} />`
    : view[0] === 'inbox' ? (detail ? html`<${CaseDetail} id=${route.id} key=${route.id} />` : html`<${InboxView} />`)
    : view[0] === 'incidents' ? (detail ? html`<${IncidentDetail} id=${route.id} key=${route.id} />` : html`<${Incidents} />`)
    : view[0] === 'knowledge' ? html`<${Knowledge} />`
    : view[0] === 'usage' ? html`<${UsageStatus} />`
    : view[0] === 'setup' ? html`<${SetupTab} />`
    : view[0] === 'guide' ? html`<${Guide} />`
    : html`<${Overview} />`;
  return html`<div class=${cx('ath', framed && 'ath-framed')}>
    <${Header} view=${view} id=${detail ? route.id : ''} sub=${framed && route.query?.p ? frameTitle : ''} />
    <nav class="ath-nav" aria-label="Athena">
      ${views.map(([id, icon, name]) => html`<a key=${id} href=${`#/athena/${id}`} class=${cx(id === view[0] && 'on')} aria-current=${id === view[0] ? 'page' : undefined}>
        <${Icon} name=${icon} size=${15} />${name}${id === 'approvals' && pending > 0 && html`<span class="count" aria-label=${`${pending} waiting`}>${pending}</span>`}
        ${id === 'setup' && setup.data && html`<${SetupCount} steps=${setup.data.steps} />`}</a>`)}
    </nav>
    ${framed ? page : html`<div class="ath-scroll" ref=${scroller}><div class="ath-page">${page}</div></div>`}
  </div>`;
}

function SetupCount({ steps }) {
  const c = counts(steps);
  const handled = c.done + c.skipped;
  return html`<span class=${cx('setup-count', handled < c.total && 'warn')} aria-label=${`${c.done} of ${c.total} done`}>${c.done}/${c.total}</span>`;
}

function Header({ view, id, sub }) {
  return html`<header class="chat-header">
    <button class="ib phone-only" aria-label="Open menu" onClick=${() => store.set({ drawer: true })}><${Icon} name="menu" /></button>
    <nav class="crumbs" aria-label="Breadcrumb">
      <a class="crumb-root" href="#/athena"><${OwlMark} size=${16} />Athena</a>
      ${view && html`<span class="crumb-sep">/</span>${id
        ? html`<a class="crumb-root" href=${`#/athena/${view[0]}`}>${view[2]}</a><span class="crumb-sep">/</span><span class="crumb-title" style="cursor: default"><span class="mono">${id}</span></span>`
        : sub && sub !== view[2]
          ? html`<a class="crumb-root" href=${`#/athena/${view[0]}`}>${view[2]}</a><span class="crumb-sep">/</span><span class="crumb-title" style="cursor: default" aria-current="page"><span>${sub}</span></span>`
          : html`<span class="crumb-title" style="cursor: default" aria-current="page"><span>${view[2]}</span></span>`}`}
    </nav>
    <div class="phone-title phone-only"><span class="pt">Athena</span>${view && html`<span class="ps">${id || view[2]}</span>`}</div>
    ${view && html`<div class="header-actions"><${AthenaBell} /><button class="ib" aria-label="Refresh" title="Refresh" onClick=${refresh}><${Icon} name="refresh" /></button></div>`}
  </header>`;
}

// Overview, Approvals and Usage & status are in athena-views.js (an import declaration is hoisted, so it can sit here).
import { Overview, Approvals, UsageStatus } from './athena-views.js';
import { Guide } from './athena-guide.js';
