// The Athena dashboard (#/athena/…): Overview, Approvals, Cases, Incidents, Knowledge, Usage & status and, for
// Admins, Setup, read from Athena's reviewer API through the server's /api/athena bridge. Shown when ATHENA_URL is
// set in .env. Athena-specific (this fork); cases, incidents and knowledge are in athena-records.js, Setup in
// athena-setup.js, shared parts in athena-kit.js.
import { html, useEffect, useRef, store, useStore, cx, navigate } from './lib.js';
import { Icon } from './icons.js';
import { useAthena, refresh, label, num, short, show, Section, Empty, Skeleton, Failure, Stale, DraftCard, Pill, OwlMark } from './athena-kit.js';
import { Cases, CaseDetail, CaseRow, Incidents, IncidentDetail, IncidentRow, Knowledge } from './athena-records.js';
import { SetupTab, useSetup, counts } from './athena-setup.js';

const VIEWS = [
  ['overview', 'gauge', 'Overview'],
  ['approvals', 'verified', 'Approvals'],
  ['cases', 'chat', 'Cases'],
  ['incidents', 'unverified', 'Incidents'],
  ['knowledge', 'knowledge', 'Knowledge'],
  ['usage', 'usage', 'Usage & status'],
];
const SETUP_VIEW = ['setup', 'list', 'Setup']; // only for those Athena shows setup to (Admins)

export function AthenaScreen() {
  const { route, enabled, pending } = useStore((s) => ({ route: s.route, enabled: !!s.config?.athena?.enabled, pending: s.athenaPending }));
  const scroller = useRef(null);
  const setup = useSetup({ off: !enabled });
  const views = setup.data || route.view === 'setup' ? [...VIEWS, SETUP_VIEW] : VIEWS;
  const view = views.find(([id]) => id === route.view) || VIEWS[0];
  const detail = (view[0] === 'cases' || view[0] === 'incidents') && route.id;
  useEffect(() => { scroller.current?.scrollTo(0, 0); }, [view[0], route.id]);
  if (!enabled) {
    return html`<div class="ath"><${Header} />
      <div class="state-center"><span class="ico" style="width: 44px; height: 44px; border-radius: 12px"><${Icon} name="shield" size=${20} /></span>
        <div class="big">The Athena dashboard is off</div>
        <div class="sub">Set ATHENA_URL and ATHENA_REVIEWER_TOKEN in the server’s .env, then restart it.</div></div></div>`;
  }
  const page = view[0] === 'approvals' ? html`<${Approvals} />`
    : view[0] === 'cases' ? (detail ? html`<${CaseDetail} id=${route.id} key=${route.id} />` : html`<${Cases} />`)
    : view[0] === 'incidents' ? (detail ? html`<${IncidentDetail} id=${route.id} key=${route.id} />` : html`<${Incidents} />`)
    : view[0] === 'knowledge' ? html`<${Knowledge} />`
    : view[0] === 'usage' ? html`<${UsageStatus} />`
    : view[0] === 'setup' ? html`<${SetupTab} />`
    : html`<${Overview} />`;
  return html`<div class="ath">
    <${Header} view=${view} id=${detail ? route.id : ''} />
    <nav class="ath-nav" aria-label="Athena">
      ${views.map(([id, icon, name]) => html`<a key=${id} href=${`#/athena/${id}`} class=${cx(id === view[0] && 'on')} aria-current=${id === view[0] ? 'page' : undefined}>
        <${Icon} name=${icon} size=${15} />${name}${id === 'approvals' && pending > 0 && html`<span class="count" aria-label=${`${pending} waiting`}>${pending}</span>`}
        ${id === 'setup' && setup.data && html`<${SetupCount} steps=${setup.data.steps} />`}</a>`)}
    </nav>
    <div class="ath-scroll" ref=${scroller}><div class="ath-page">${page}</div></div>
  </div>`;
}

function SetupCount({ steps }) {
  const c = counts(steps);
  const handled = c.done + c.skipped;
  return html`<span class=${cx('setup-count', handled < c.total && 'warn')} aria-label=${`${c.done} of ${c.total} done`}>${c.done}/${c.total}</span>`;
}

function Header({ view, id }) {
  return html`<header class="chat-header">
    <button class="ib phone-only" aria-label="Open menu" onClick=${() => store.set({ drawer: true })}><${Icon} name="menu" /></button>
    <nav class="crumbs" aria-label="Breadcrumb">
      <a class="crumb-root" href="#/athena"><${OwlMark} size=${16} />Athena</a>
      ${view && html`<span class="crumb-sep">/</span>${id
        ? html`<a class="crumb-root" href=${`#/athena/${view[0]}`}>${view[2]}</a><span class="crumb-sep">/</span><span class="crumb-title" style="cursor: default"><span class="mono">${id}</span></span>`
        : html`<span class="crumb-title" style="cursor: default" aria-current="page"><span>${view[2]}</span></span>`}`}
    </nav>
    <div class="phone-title phone-only"><span class="pt">Athena</span>${view && html`<span class="ps">${id || view[2]}</span>`}</div>
    ${view && html`<div class="header-actions"><button class="ib" aria-label="Refresh" title="Refresh" onClick=${refresh}><${Icon} name="refresh" /></button></div>`}
  </header>`;
}

// Overview, Approvals and Usage & status are in athena-views.js (an import declaration is hoisted, so it can sit here).
import { Overview, Approvals, UsageStatus } from './athena-views.js';
