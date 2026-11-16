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

const { CaseDetail, CaseRow, Incidents, IncidentDetail, IncidentRow, Knowledge } = records;
const InboxView = records.Inbox || records.Cases;

// The Athena tab: [id, icon, name, console page (embedded views), roles that see it (all when absent)].
// Native views read Athena's API; embedded ones show the console's own page without its shell (athena-embed.js).
const VIEWS = [
  ['overview', 'gauge', 'Overview'],
  ['inbox', 'chat', 'Inbox'],
  ['approvals', 'verified', 'Approvals'],
  ['incidents', 'unverified', 'Incidents'],
  ['knowledge', 'knowledge', 'Knowledge'],
  ['projects', 'layers', 'Projects', '/products', ['admin', 'lead', 'operator']],
  ['people', 'users', 'People', '/settings/users', ['admin']],
  ['goals', 'star', 'Goals', '/goals'],
  ['watched', 'eye', 'Watched pages', '/watched-pages', ['admin', 'lead', 'operator']],
  ['usage', 'usage', 'Usage'],
  ['settings', 'settings', 'Settings', '/settings', ['admin', 'lead', 'operator']],
];
const SETUP_VIEW = ['setup', 'list', 'Setup']; // only for those Athena shows setup to (Admins)
const ALIASES = { cases: 'inbox' };

export function AthenaScreen() {
  const { route, enabled, pending, role, frameTitle } = useStore((s) => ({ route: s.route, enabled: !!s.config?.athena?.enabled,
    pending: s.athenaPending, role: s.athenaUser?.role || '', frameTitle: s.athenaFrameTitle }));
  const scroller = useRef(null);
  const setup = useSetup({ off: !enabled });
  const mine = VIEWS.filter((v) => !v[4] || !role || v[4].includes(role));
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

// The count on the Approvals tab: whatever Overview or Approvals loaded last.
function usePending(count) {
  useEffect(() => { if (count != null) store.set({ athenaPending: count }); }, [count]);
}

const Title = ({ title, lead, action }) => html`<div class="ath-title">
  <div class="ath-grow"><h1>${title}</h1>${lead && html`<p class="lead">${lead}</p>`}</div>${action}</div>`;

function Tile({ name, value, sub, href, tone }) {
  const inner = html`<span class="ath-tile-l">${name}</span><span class=${cx('ath-tile-v', tone)}>${value}</span>${sub && html`<span class="ath-tile-s">${sub}</span>`}`;
  return href ? html`<a class="card ath-tile" href=${href}>${inner}</a>` : html`<div class="card ath-tile">${inner}</div>`;
}

const minutes = (m) => (m == null ? '—' : m < 90 ? `${Math.round(m)} min` : `${(m / 60).toFixed(1)} h`);
const hours = (h) => (h == null ? '—' : h < 48 ? `${h} h` : `${(h / 24).toFixed(1)} days`);

// --- Overview: what needs a person now, and the last 7 days ---
function Overview() {
  const inbox = useAthena('inbox', { poll: true });
  const metrics = useAthena('metrics?days=7', { poll: true });
  usePending(inbox.data?.pending_approvals);
  const i = inbox.data, m = metrics.data;
  if (!i && inbox.error) return html`<${Failure} error=${inbox.error} what="the inbox" onRetry=${inbox.reload} />`;
  const openIncidents = m?.open_incidents?.length ?? i?.incidents?.length;
  const byStatus = Object.entries(m?.open_by_status || {}).filter(([, n]) => n > 0);
  return html`
    <${Title} title="Overview" lead="What needs a person now, and how the last 7 days went." />
    ${i?.model_available === false && html`<div class="nt warn" role="status"><${Icon} name="unverified" />
      <div><b>Athena’s model is unavailable</b><p>Nothing new is investigated or drafted until it is back. SLAs, follow-ups and approvals keep running, and people are paged. Usage & status says why.</p></div></div>`}
    <${Stale} error=${i && inbox.error} />
    <${Section} id="ov-now" title="Right now">
      ${!i || !m ? html`<${Skeleton} rows=${2} />` : html`<div class="ath-tiles">
        <${Tile} name="Waiting for approval" value=${num(i.pending_approvals)} href="#/athena/approvals" tone=${i.pending_approvals > 0 && 'ac'} />
        <${Tile} name="Cases need attention" value=${num(i.cases?.length)} href="#/athena/cases?attention=1" tone=${i.cases?.length > 0 && 'warn'} />
        <${Tile} name="Open incidents" value=${num(openIncidents)} href="#/athena/incidents" tone=${openIncidents > 0 && 'bad'} />
        <${Tile} name="Engineering updates overdue" value=${num(m.engineering_updates_overdue)} tone=${m.engineering_updates_overdue > 0 && 'warn'} />
        <${Tile} name="Follow-ups due in 24 h" value=${num(m.followups_due_24h)} />
        <${Tile} name="Reopened open cases" value=${num(m.reopened_open_cases)} />
      </div>`}
      ${byStatus.length > 0 && html`<div class="ath-line ath-wrap"><span class="cap">Open cases</span>
        ${byStatus.map(([status, n]) => html`<a key=${status} class="chip" href=${`#/athena/cases?status=${encodeURIComponent(status)}`}>${label(status)}<span class="meta">${n}</span></a>`)}</div>`}
    <//>
    <${Section} id="ov-cases" title="Needs attention" sub="Cases waiting on a person, most severe first."
      action=${html`<a class="btn btn-g btn-sm" href="#/athena/cases">All cases<${Icon} name="arrow-right" size=${14} /></a>`}>
      ${!i ? html`<${Skeleton} />` : i.cases?.length ? html`<div class="card ath-list">${i.cases.map((c) => html`<${CaseRow} key=${c.id} c=${c} />`)}</div>`
        : html`<${Empty}>No case needs attention.<//>`}
    <//>
    <${Section} id="ov-incidents" title="Incidents needing attention"
      action=${html`<a class="btn btn-g btn-sm" href="#/athena/incidents">All incidents<${Icon} name="arrow-right" size=${14} /></a>`}>
      ${!i ? html`<${Skeleton} rows=${1} />` : i.incidents?.length ? html`<div class="card ath-list">${i.incidents.map((n) => html`<${IncidentRow} key=${n.id} n=${n} />`)}</div>`
        : html`<${Empty}>No incident needs attention.<//>`}
    <//>
    <${Section} id="ov-week" title=${`Last ${m?.window_days || 7} days`}>
      ${metrics.error && !m ? html`<div class="nt err" role="alert"><${Icon} name="error" /><div><b>Couldn’t load the metrics</b><p>${metrics.error.message}</p></div></div>`
        : !m ? html`<${Skeleton} rows=${2} />` : html`<div class="ath-tiles">
        <${Tile} name="New customer cases" value=${num(m.new_customer_cases)} />
        <${Tile} name="Resolved" value=${num(m.resolved)} />
        <${Tile} name="First response, median" value=${minutes(m.median_minutes_to_first_response)} />
        <${Tile} name="Resolution, median" value=${hours(m.median_hours_to_resolution)} />
        <${Tile} name="Agent runs" value=${num(m.agent_runs)} sub=${`${num(m.agent_errors)} error${m.agent_errors === 1 ? '' : 's'}`} href="#/athena/usage" />
        <${Tile} name="Tokens in · out" value=${`${short(m.agent_tokens?.input)} · ${short(m.agent_tokens?.output)}`} href="#/athena/usage" />
      </div>`}
    <//>`;
}

// --- Approvals: every pending draft, approved by its exact revision ---
function Approvals() {
  const drafts = useAthena('drafts', { poll: true });
  usePending(drafts.data?.length);
  const list = drafts.data;
  return html`
    <${Title} title="Approvals" lead="Nothing reaches a customer until a reviewer approves the exact revision shown here." />
    ${!list && drafts.error ? html`<${Failure} error=${drafts.error} what="the drafts" onRetry=${drafts.reload} />` : html`
      <${Stale} error=${list && drafts.error} />
      ${!list ? html`<${Skeleton} />` : list.length === 0 ? html`<${Empty} icon="success">No drafts are waiting.<//>`
        : html`<div class="ath-stack">${list.map((d) => html`<${DraftCard} key=${d.id} draft=${d} onChanged=${drafts.reload} />`)}</div>`}`}`;
}

// --- Usage & status: the models, usage by model, origin and day, connectors and the approval policy ---
function UsageStatus() {
  const route = useStore((s) => s.route);
  const days = route.query?.days === '30' ? 30 : 7;
  const status = useAthena('status');
  const usage = useAthena(`usage?days=${days}`);
  const s = status.data, u = usage.data;
  const pick = (d) => navigate(d === 7 ? '#/athena/usage' : `#/athena/usage?days=${d}`);
  return html`
    <${Title} title="Usage & status" lead=${s?.organization ? `Athena for ${s.organization}.` : 'Which models Athena can use, what it spent, and the rules it works by.'} />
    ${status.error && !s ? html`<${Failure} error=${status.error} what="Athena’s status" onRetry=${status.reload} />` : !s ? html`<${Skeleton} />` : html`
      <${Stale} error=${status.error} />
      <${Section} id="us-models" title="Models" sub="The default model answers unless a run asks for another.">
        ${s.model && html`<div class=${cx('nt', s.model.available ? 'ok' : 'warn')} role="status"><${Icon} name=${s.model.available ? 'success' : 'unverified'} />
          <div><b>${s.model.label || s.model.id} is ${s.model.available ? 'available' : 'unavailable'}</b>
          <p>${[s.model.provider, s.model.name].filter(Boolean).join(' · ')}${s.model.reason ? ` · ${s.model.reason}` : ''}</p></div></div>`}
        ${s.models?.length > 0 && html`<div class="card ath-tablewrap"><table class="tbl ath-models">
          <thead><tr><th scope="col">Model</th><th scope="col">Provider</th><th scope="col">Available</th><th scope="col">Why</th></tr></thead>
          <tbody>${s.models.map((m) => html`<tr key=${m.id}>
            <td><span class="ath-line"><span>${m.label || m.id}</span>${m.default && html`<span class="pill ac">Default</span>`}</span><div class="ath-cell-sub mono">${m.name || m.id}</div></td>
            <td>${m.provider || '—'}</td>
            <td><${Pill} value=${m.available ? 'Available' : 'Unavailable'} tone=${m.available ? 'ok' : 'bad'} /></td>
            <td class="ath-cell-wrap">${m.reason || '—'}</td></tr>`)}</tbody></table></div>`}
      <//>`}
    <${Section} id="us-usage" title="Usage" sub=${`Agent runs and tokens over the last ${days} days.`}
      action=${html`<div class="seg" role="radiogroup" aria-label="Window">${[7, 30].map((d) => html`<button key=${d} role="radio" aria-checked=${d === days}
        class=${d === days ? 'on' : ''} onClick=${() => pick(d)}>${d} days</button>`)}</div>`}>
      ${usage.error && !u ? html`<div class="nt err" role="alert"><${Icon} name="error" /><div><b>Couldn’t load the usage</b><p>${usage.error.message}</p></div>
          <button class="btn btn-sm" onClick=${usage.reload}>Try again</button></div>`
        : !u ? html`<${Skeleton} rows=${2} />` : html`
        <div class="ath-tiles four">
          <${Tile} name="Runs" value=${num(u.total?.runs)} />
          <${Tile} name="Errors" value=${num(u.total?.errors)} tone=${u.total?.errors > 0 && 'warn'} />
          <${Tile} name="Input tokens" value=${short(u.total?.input_tokens)} sub=${num(u.total?.input_tokens)} />
          <${Tile} name="Output tokens" value=${short(u.total?.output_tokens)} sub=${num(u.total?.output_tokens)} />
        </div>
        <${UsageTable} caption="By model" first="Model" rows=${u.by_model} name=${(r) => r.model} errors />
        <${UsageTable} caption="By origin" first="Origin" rows=${u.by_origin} name=${(r) => label(r.origin)} />
        <${UsageTable} caption="Per day" first="Day" rows=${[...(u.daily || [])].reverse()} name=${(r) => day(r.date)} />`}
    <//>
    ${s && html`
      <${Section} id="us-connectors" title="Connectors" sub="Where Athena reads signals and sends what reviewers approve.">
        ${s.connectors?.length ? html`<div class="card ath-list">${s.connectors.map((c) => html`<div class="ath-row" key=${c.name}>
          <div class="ath-row-main"><div class="ath-line"><span class="ath-row-title">${c.name}</span><span class="badge">${c.type}</span></div>
            ${c.capabilities?.length > 0 && html`<div class="ath-line ath-wrap">${c.capabilities.map((cap) => html`<span class="tn" key=${cap}>${cap}</span>`)}</div>`}</div></div>`)}</div>`
          : html`<${Empty} icon="plug">No connectors are set up.<//>`}
      <//>
      <${Section} id="us-policy" title="Policy" sub="Autonomy levels are enforced in Athena’s code, not in its prompts.">
        <div class="card ath-pad"><div class="kv-list">
          <div><span>Needs a reviewer from</span><span>${s.policy?.human_approval_from != null ? `L${s.policy.human_approval_from}` : '—'}</span></div>
          <div><span>Runs on its own up to</span><span>${s.policy?.auto_allowed_up_to != null ? `L${s.policy.auto_allowed_up_to}` : '—'}</span></div>
          <div><span>Acknowledges new cases itself</span><span>${s.policy?.auto_acknowledge == null ? '—' : s.policy.auto_acknowledge ? 'Yes' : 'No'}</span></div>
          <div><span>Proactive cycle</span><span>${every(s.proactive?.interval_seconds)}</span></div>
          <div><span>This dashboard acts as</span><span>${s.reviewer ? `${s.reviewer.name || s.reviewer.id} (${s.reviewer.id})` : '—'}</span></div>
          <div><span>Cleared to approve up to</span><span>${s.reviewer?.max_level != null ? `L${s.reviewer.max_level}` : '—'}</span></div>
        </div></div>
      <//>`}`;
}

function UsageTable({ caption, first, rows, name, errors = false }) {
  if (!rows?.length) return html`<${Empty} icon="usage">${caption}: nothing in this window.<//>`;
  return html`<div class="card ath-tablewrap"><table class="tbl">
    <caption class="ath-caption">${caption}</caption>
    <thead><tr><th scope="col">${first}</th><th scope="col" class="n">Runs</th>${errors && html`<th scope="col" class="n">Errors</th>`}
      <th scope="col" class="n">Input tokens</th><th scope="col" class="n">Output tokens</th></tr></thead>
    <tbody>${rows.map((r, i) => html`<tr key=${i}><td>${show(name(r))}</td><td class="n">${num(r.runs)}</td>${errors && html`<td class="n">${num(r.errors)}</td>`}
      <td class="n">${num(r.input_tokens)}</td><td class="n">${num(r.output_tokens)}</td></tr>`)}</tbody>
  </table></div>`;
}

const day = (date) => {
  const t = Date.parse(`${String(date).slice(0, 10)}T00:00:00Z`);
  return Number.isNaN(t) ? date : new Date(t).toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric', timeZone: 'UTC' });
};
const every = (seconds) => (seconds == null ? '—' : seconds < 120 ? `Every ${seconds} s` : seconds < 7200 ? `Every ${Math.round(seconds / 60)} min` : `Every ${Math.round(seconds / 3600)} h`);
