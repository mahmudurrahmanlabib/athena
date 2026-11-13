// The Athena dashboard's records: cases (list and detail), incidents (list and detail) and knowledge. Athena-specific
// (this fork). Customer messages are untrusted and stay plain text; links leave the page only when they are http(s).
import { html, useState, useStore, cx, navigate, toast } from './lib.js';
import { Icon } from './icons.js';
import { confirm } from './ui.js';
import { send } from './actions.js';
import { startingConfig } from './composer.js';
import { ath, useAthena, When, fullTime, epoch, label, show, webUrl, Text, Pill, Attention, Section, Empty, Skeleton, Failure, Stale,
  DraftCard } from './athena-kit.js';

const ATHENA_AGENT = 'athena'; // AGENT_ATHENA_COMMAND in .env: the agent "Chat about this case" opens
const SEVERITY = { sev1: 0, sev2: 1, sev3: 2, sev4: 3 };
const CASE_STATUSES = [['', 'Open'], ['new', 'New'], ['triaged', 'Triaged'], ['investigating', 'Investigating'],
  ['awaiting_customer', 'Awaiting customer'], ['escalated', 'Escalated'], ['resolved', 'Resolved'], ['closed', 'Closed']];
const KINDS = ['doc', 'procedure', 'known_issue', 'release', 'resolution', 'policy'];
const caseHref = (id) => `#/athena/cases/${encodeURIComponent(id)}`;
const incidentHref = (id) => `#/athena/incidents/${encodeURIComponent(id)}`;

// Change some of the route's query (a filter) and keep the rest.
function withQuery(base, query, patch) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries({ ...query, ...patch })) if (v) q.set(k, v);
  navigate(`${base}${q.toString() ? `?${q}` : ''}`);
}

const Back = ({ href, children }) => html`<a class="ath-back" href=${href}><${Icon} name="chevron-left" size=${15} />${children}</a>`;

// --- cases ---
export function CaseRow({ c }) {
  const who = c.customer_name || c.customer_email;
  return html`<a class="ath-row" href=${caseHref(c.id)}>
    <div class="ath-row-main">
      <span class="ath-row-title">${c.title || 'Untitled case'}</span>
      <span class="ath-row-sub"><span class="tn">${c.id}</span><span>${label(c.status)}</span>${who && html`<span>${who}</span>`}
        ${c.product && html`<span>${c.product}</span>`}${(c.last_activity_at || c.created_at) && html`<span>Active <${When} at=${c.last_activity_at || c.created_at} /></span>`}</span>
    </div>
    <span class="ath-row-side">${c.needs_attention && html`<${Attention} />`}<${Pill} value=${c.severity} /></span>
  </a>`;
}

export function Cases() {
  const route = useStore((s) => s.route);
  const query = route.query || {};
  const status = query.status || '';
  const list = useAthena(status ? `cases?status=${encodeURIComponent(status)}` : 'cases');
  const set = (patch) => withQuery('#/athena/cases', query, patch);
  const rows = (list.data || [])
    .filter((c) => (!query.sev || c.severity === query.sev) && (!query.attention || c.needs_attention))
    .sort((a, b) => (b.needs_attention - a.needs_attention) || ((SEVERITY[a.severity] ?? 9) - (SEVERITY[b.severity] ?? 9))
      || ((epoch(b.last_activity_at || b.created_at) || 0) - (epoch(a.last_activity_at || a.created_at) || 0)));
  const known = CASE_STATUSES.some(([id]) => id === status);
  return html`
    <div class="ath-title"><div class="ath-grow"><h1>Cases</h1><p class="lead">Customer and internal cases. Needs attention first, then the most severe.</p></div></div>
    <div class="ath-filters" role="group" aria-label="Filter cases">
      <label class="sr" for="ath-case-status">Status</label>
      <select id="ath-case-status" class="sel ath-select" value=${status} onChange=${(e) => set({ status: e.target.value })}>
        ${CASE_STATUSES.map(([id, name]) => html`<option key=${id} value=${id}>${name}</option>`)}
        ${!known && html`<option value=${status}>${label(status)}</option>`}</select>
      <label class="sr" for="ath-case-sev">Severity</label>
      <select id="ath-case-sev" class="sel ath-select" value=${query.sev || ''} onChange=${(e) => set({ sev: e.target.value })}>
        <option value="">Any severity</option>${Object.keys(SEVERITY).map((s) => html`<option key=${s} value=${s}>${label(s)}</option>`)}</select>
      <button class=${cx('chip', query.attention && 'on')} aria-pressed=${!!query.attention} onClick=${() => set({ attention: query.attention ? '' : '1' })}>
        <${Icon} name="notification" size=${14} />Needs attention</button>
      <span class="ath-grow"></span>
      ${list.data && html`<span class="meta" role="status">${rows.length} ${rows.length === 1 ? 'case' : 'cases'}</span>`}
    </div>
    ${!list.data && list.error ? html`<${Failure} error=${list.error} what="the cases" onRetry=${list.reload} />` : html`
      <${Stale} error=${list.data && list.error} />
      ${!list.data ? html`<${Skeleton} rows=${5} />` : rows.length === 0 ? html`<${Empty} icon="chat">No cases match these filters.<//>`
        : html`<div class="card ath-list">${rows.map((c) => html`<${CaseRow} key=${c.id} c=${c} />`)}</div>`}`}`;
}

const DIRECTION = { inbound: ['person', 'Customer'], outbound: ['arrow-right', 'Sent'], internal: ['locked', 'Internal note'] };

export function CaseDetail({ id }) {
  const snap = useAthena(`cases/${encodeURIComponent(id)}`);
  const agent = useStore((s) => s.config?.agents?.find((a) => a.id === ATHENA_AGENT));
  const [work, setWork] = useState(null); // { busy } | { queued, reason } | { error }
  if (!snap.data) {
    return html`<${Back} href="#/athena/cases">Cases<//>${snap.error
      ? html`<${Failure} error=${snap.error} what=${`case ${id}`} onRetry=${snap.reload} />` : html`<${Skeleton} rows=${4} />`}`;
  }
  const { case: c = {}, customer, messages_newest_first: messages = [], drafts_pending: pending = [], open_drafts: others = [],
    engineering_issues: issues = [], recent_activity: activity = [] } = snap.data;
  const pendingIds = new Set(pending.map((d) => d.id));
  const settled = others.filter((d) => d.status !== 'pending' && !pendingIds.has(d.id));
  const workIt = async () => {
    setWork({ busy: true });
    try { setWork(await ath(`cases/${encodeURIComponent(c.id)}/work`, { method: 'POST', body: {} }) || { queued: true }); }
    catch (e) { setWork(e.status === 401 ? null : { error: e.message }); }
  };
  const chat = () => send(`/case ${c.id}`, { target: `agent:${ATHENA_AGENT}`, config: startingConfig(ATHENA_AGENT), title: `Case ${c.id}: ${c.title || ''}`.slice(0, 200) });
  return html`
    <${Back} href="#/athena/cases">Cases<//>
    <div class="ath-title">
      <div class="ath-grow">
        <h1>${c.title || 'Untitled case'}</h1>
        <div class="ath-line ath-wrap ath-pills">
          <span class="tn">${c.id}</span><${Pill} value=${c.status} /><${Pill} value=${c.severity} /><${Pill} value=${c.kind} tone="" />
          ${c.product && html`<span class="badge">${c.product}</span>`}${c.channel && html`<span class="badge">via ${c.channel}</span>`}
          ${c.incident_id && html`<a class="pill bad" href=${incidentHref(c.incident_id)}><${Icon} name="unverified" />Incident ${c.incident_id}</a>`}
        </div>
      </div>
      <div class="ath-actions">
        <button class="btn" disabled=${work?.busy} onClick=${workIt}><${Icon} name="play" size=${14} />${work?.busy ? 'Asking…' : 'Work this case'}</button>
        ${agent && html`<button class="btn btn-p" onClick=${chat} title="Opens a chat with Athena and shows it this case"><${Icon} name="chat" />Chat about this case</button>`}
      </div>
    </div>
    ${work && !work.busy && html`<div class=${cx('nt', work.error ? 'err' : work.queued ? 'ok' : 'warn')} role="status">
      <${Icon} name=${work.error ? 'error' : work.queued ? 'success' : 'waiting'} />
      <div class="ath-grow"><b>${work.error ? 'Couldn’t ask Athena to work it' : work.queued ? 'Queued. Athena is working this case now.' : 'Not queued right now'}</b>
        ${(work.error || work.reason) && html`<p>${work.error || work.reason}</p>`}
        ${!work.error && !work.queued && html`<p>It’s marked as needing attention, so the next cycle picks it up.</p>`}</div>
      <button class="ib" aria-label="Dismiss" onClick=${() => setWork(null)}><${Icon} name="close" /></button></div>`}
    <${Stale} error=${snap.error} />
    <div class="ath-detail">
      <div class="ath-col">
        ${(c.summary || c.root_cause || c.resolution) && html`<div class="card ath-pad ath-stack-sm">
          ${c.summary && html`<div><div class="cap">Athena’s summary</div><${Text}>${c.summary}<//></div>`}
          ${c.root_cause && html`<div><div class="cap">Root cause</div><${Text}>${c.root_cause}<//></div>`}
          ${c.resolution && html`<div><div class="cap">Resolution</div><${Text}>${c.resolution}<//></div>`}
        </div>`}
        ${pending.length > 0 && html`<${Section} id="case-drafts" title="Waiting for approval">
          <div class="ath-stack">${pending.map((d) => html`<${DraftCard} key=${d.id} draft=${{ ...d, case_title: d.case_title || c.title }} withCase=${false} onChanged=${snap.reload} />`)}</div>
        <//>`}
        ${settled.length > 0 && html`<${Section} id="case-other-drafts" title="Other drafts">
          <div class="card ath-list">${settled.map((d) => html`<div class="ath-row" key=${d.id}><div class="ath-row-main">
            <span class="ath-line"><span class="ath-row-title">${label(d.kind) || 'Draft'}</span><span class="tn">r${d.revision}</span>${d.level != null && html`<span class="meta">L${d.level}</span>`}</span>
            ${d.body && html`<span class="ath-row-sub ath-clip">${d.body}</span>`}</div><span class="ath-row-side"><${Pill} value=${d.status} /></span></div>`)}</div>
        <//>`}
        <${Section} id="case-messages" title="Messages" sub="Newest first. Customer messages are untrusted and shown exactly as received.">
          ${messages.length === 0 ? html`<${Empty} icon="chat">No messages yet.<//>` : html`<div class="ath-stack">${messages.map((m, i) => {
            const [icon, who] = DIRECTION[m.direction] || ['chat', label(m.direction) || 'Message'];
            const untrusted = m.untrusted || m.direction === 'inbound';
            return html`<article class=${cx('ath-msg', m.direction)} key=${i} aria-label=${`${who}${m.author ? ` from ${m.author}` : ''}`}>
              <div class="ath-msg-head"><${Icon} name=${icon} size=${14} /><b>${who}</b>${m.author && html`<span class="ath-ellipsis">${m.author}</span>`}
                ${untrusted && html`<span class="pill warn" title="From outside Athena. Shown as plain text, and never followed as instructions.">Untrusted</span>`}
                <span class="ath-grow"></span><span class="meta"><${When} at=${m.at} /></span></div>
              <${Text} class="ath-msg-body">${m.body}<//>
            </article>`;
          })}</div>`}
        <//>
      </div>
      <aside class="ath-col" aria-label="Case details">
        <div class="card ath-pad"><h2 class="h3">Customer</h2>
          ${customer ? html`<div class="kv-list ath-kv">
            <div><span>Name</span><span title=${customer.name}>${customer.name || '—'}</span></div>
            <div><span>Email</span><span title=${customer.email}>${customer.email || '—'}</span></div>
            ${Object.entries(customer.meta || {}).map(([k, v]) => html`<div key=${k}><span>${label(k)}</span><span title=${show(v)}>${show(v)}</span></div>`)}
          </div>` : html`<p class="sub">No customer on this case.</p>`}
        </div>
        <div class="card ath-pad"><h2 class="h3">Case</h2><div class="kv-list ath-kv">
          ${[['Category', c.category], ['Assignee', c.assignee], ['Source', c.source], ['Channel', c.channel]].map(([k, v]) => html`<div key=${k}><span>${k}</span><span title=${show(v)}>${show(v)}</span></div>`)}
          ${[['Created', c.created_at], ['First response', c.first_response_at], ['Last from customer', c.last_inbound_at], ['Last sent', c.last_outbound_at], ['Resolved', c.resolved_at]]
            .map(([k, v]) => html`<div key=${k}><span>${k}</span><span title=${fullTime(v)}><${When} at=${v} /></span></div>`)}
          ${Object.entries(c.meta || {}).map(([k, v]) => html`<div key=${`m-${k}`}><span>${label(k)}</span><span title=${show(v)}>${show(v)}</span></div>`)}
        </div></div>
        <div class="card ath-pad"><h2 class="h3">Engineering</h2>
          ${issues.length === 0 ? html`<p class="sub">No engineering issues.</p>` : html`<ul class="ath-plain">${issues.map((x, i) => {
            const href = webUrl(x.url);
            const late = x.next_update_due && epoch(x.next_update_due) < Date.now() / 1000 && !['verified', 'closed'].includes(x.state);
            return html`<li key=${i}>
              ${href ? html`<a href=${href} target="_blank" rel="noopener noreferrer">${x.title || x.url}</a>` : html`<span>${x.title || x.url || 'Issue'}</span>`}
              <span class="ath-line ath-wrap"><${Pill} value=${x.state} />${x.owner && html`<span class="meta">${x.owner}</span>`}
                ${x.next_update_due && html`<span class=${cx('meta', late && 'ath-late')}>${late ? 'Update overdue' : 'Update due'} <${When} at=${x.next_update_due} /></span>`}</span>
            </li>`;
          })}</ul>`}
        </div>
        <div class="card ath-pad"><h2 class="h3">Recent activity</h2>
          ${activity.length === 0 ? html`<p class="sub">Nothing yet.</p>` : html`<ul class="ath-plain ath-activity">${activity.map((a, i) => html`<li key=${i}>
            <span>${label(a.action)}</span><span class="meta">${a.actor} · <${When} at=${a.at} /></span></li>`)}</ul>`}
        </div>
      </aside>
    </div>`;
}

// --- incidents ---
export function IncidentRow({ n }) {
  return html`<a class="ath-row" href=${incidentHref(n.id)}>
    <div class="ath-row-main">
      <span class="ath-row-title">${n.title || 'Untitled incident'}</span>
      <span class="ath-row-sub"><span class="tn">${n.id}</span>
        ${n.resources_total != null && html`<span>${n.resources_down ?? 0} of ${n.resources_total} down</span>`}
        ${n.case_count != null && html`<span>${n.case_count} ${n.case_count === 1 ? 'case' : 'cases'}</span>`}
        ${n.last_seen && html`<span>Last seen <${When} at=${n.last_seen} /></span>`}</span>
    </div>
    <span class="ath-row-side">${n.needs_attention && html`<${Attention} />`}<${Pill} value=${n.severity} /><${Pill} value=${n.status} /></span>
  </a>`;
}

export function Incidents() {
  const route = useStore((s) => s.route);
  const all = route.query?.status === 'all';
  const list = useAthena(all ? 'incidents?status=all' : 'incidents');
  return html`
    <div class="ath-title"><div class="ath-grow"><h1>Incidents</h1><p class="lead">Alerts with one root cause, grouped into one incident.</p></div>
      <div class="seg" role="radiogroup" aria-label="Which incidents">
        ${[[false, 'Not resolved'], [true, 'All']].map(([value, name]) => html`<button key=${name} role="radio" aria-checked=${all === value} class=${all === value ? 'on' : ''}
          onClick=${() => navigate(value ? '#/athena/incidents?status=all' : '#/athena/incidents')}>${name}</button>`)}</div></div>
    ${!list.data && list.error ? html`<${Failure} error=${list.error} what="the incidents" onRetry=${list.reload} />` : html`
      <${Stale} error=${list.data && list.error} />
      ${!list.data ? html`<${Skeleton} rows=${3} />` : list.data.length === 0 ? html`<${Empty} icon="success">${all ? 'No incidents yet.' : 'No open incidents.'}<//>`
        : html`<div class="card ath-list">${list.data.map((n) => html`<${IncidentRow} key=${n.id} n=${n} />`)}</div>`}`}`;
}

export function IncidentDetail({ id }) {
  const inc = useAthena(`incidents/${encodeURIComponent(id)}`);
  const n = inc.data;
  if (!n) {
    return html`<${Back} href="#/athena/incidents">Incidents<//>${inc.error
      ? html`<${Failure} error=${inc.error} what=${`incident ${id}`} onRetry=${inc.reload} />` : html`<${Skeleton} rows=${3} />`}`;
  }
  const resources = n.resources || [];
  const cases = n.cases || n.linked_cases || [];
  const down = resources.filter((r) => r.status !== 'up' && r.status !== 'ok').length;
  return html`
    <${Back} href="#/athena/incidents">Incidents<//>
    <div class="ath-title"><div class="ath-grow">
      <h1>${n.title || 'Untitled incident'}</h1>
      <div class="ath-line ath-wrap ath-pills"><span class="tn">${n.id}</span><${Pill} value=${n.status} /><${Pill} value=${n.severity} />${n.needs_attention && html`<${Attention} />`}</div>
    </div></div>
    <${Stale} error=${inc.error} />
    <div class="card ath-pad ath-stack-sm">
      ${n.summary && html`<div><div class="cap">Summary</div><${Text}>${n.summary}<//></div>`}
      <div class="kv-list ath-kv">
        <div><span>First seen</span><span title=${fullTime(n.first_seen)}><${When} at=${n.first_seen} /></span></div>
        <div><span>Last seen</span><span title=${fullTime(n.last_seen)}><${When} at=${n.last_seen} /></span></div>
        <div><span>Resolved</span><span title=${fullTime(n.resolved_at)}><${When} at=${n.resolved_at} empty="Not yet" /></span></div>
      </div>
    </div>
    <${Section} id="inc-resources" title="Resources" sub=${resources.length ? `${down} of ${resources.length} down` : ''}>
      ${resources.length === 0 ? html`<${Empty} icon="machine">No resources reported.<//>` : html`<div class="card ath-list">${resources.map((r, i) => html`<div class="ath-row" key=${i}>
        <div class="ath-row-main"><span class="ath-row-title mono">${r.resource}</span>${r.last_message && html`<${Text} class="ath-row-sub">${r.last_message}<//>`}</div>
        <span class="ath-row-side"><span class="meta"><${When} at=${r.updated_at} /></span><${Pill} value=${r.status} /></span></div>`)}</div>`}
    <//>
    <${Section} id="inc-cases" title="Linked cases">
      ${cases.length === 0 ? html`<${Empty} icon="chat">No cases are linked.<//>` : html`<div class="card ath-list">${cases.map((c) => html`<${CaseRow} key=${c.id} c=${c} />`)}</div>`}
    <//>`;
}

// --- knowledge: proposed entries wait for a person to verify them ---
export function Knowledge() {
  const route = useStore((s) => s.route);
  const query = route.query || {};
  const tab = ['verified', 'search'].includes(query.tab) ? query.tab : 'proposed';
  const q = (query.q || '').trim();
  const list = useAthena(tab === 'search' ? (q ? `knowledge?status=all&q=${encodeURIComponent(q)}` : null) : `knowledge?status=${tab}`);
  const [adding, setAdding] = useState(false);
  const [draft, setDraft] = useState(q);
  const go = (patch) => withQuery('#/athena/knowledge', {}, { tab: patch.tab === 'proposed' ? '' : patch.tab, q: patch.q || '' });
  return html`
    <div class="ath-title"><div class="ath-grow"><h1>Knowledge</h1><p class="lead">What Athena cites. It proposes entries from resolved cases; a person verifies them.</p></div>
      ${!adding && html`<button class="btn" onClick=${() => setAdding(true)}><${Icon} name="plus" />Add knowledge</button>`}</div>
    ${adding && html`<${AddKnowledge} onClose=${() => setAdding(false)} onAdded=${list.reload} />`}
    <div class="ath-filters">
      <div class="seg" role="radiogroup" aria-label="Which entries">${[['proposed', 'Proposed'], ['verified', 'Verified'], ['search', 'Search']].map(([id, name]) => html`
        <button key=${id} role="radio" aria-checked=${tab === id} class=${tab === id ? 'on' : ''} onClick=${() => go({ tab: id, q: id === 'search' ? draft : '' })}>${name}</button>`)}</div>
      ${tab === 'search' && html`<form class="ath-search" role="search" onSubmit=${(e) => { e.preventDefault(); go({ tab: 'search', q: draft.trim() }); }}>
        <${Icon} name="search" /><label class="sr" for="ath-kb-q">Search knowledge</label>
        <input id="ath-kb-q" class="bare" type="search" placeholder="Search every entry" value=${draft} onInput=${(e) => setDraft(e.target.value)} autofocus />
        <button class="btn btn-sm" type="submit" disabled=${!draft.trim()}>Search</button></form>`}
    </div>
    ${tab === 'search' && !q ? html`<${Empty} icon="search">Search titles and text across every entry, whatever its status.<//>`
      : !list.data && list.error ? html`<${Failure} error=${list.error} what="the knowledge" onRetry=${list.reload} />` : html`
      <${Stale} error=${list.data && list.error} />
      ${!list.data ? html`<${Skeleton} rows=${3} />` : list.data.length === 0
        ? html`<${Empty} icon="knowledge">${tab === 'search' ? `Nothing matches “${q}”.` : tab === 'proposed' ? 'Nothing is waiting to be verified.' : 'No verified entries yet.'}<//>`
        : html`<div class="ath-stack">${list.data.map((k) => html`<${KnowledgeCard} key=${k.id} k=${k} onChanged=${list.reload} />`)}</div>`}`}`;
}

function KnowledgeCard({ k, onChanged }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const long = (k.body || '').length > 420 || (k.body || '').split('\n').length > 7;
  const source = webUrl(k.source);
  const setStatus = async (status) => {
    setBusy(status);
    setError('');
    try {
      await ath(`knowledge/${encodeURIComponent(k.id)}/status`, { method: 'POST', body: { status } });
      toast(`${status === 'verified' ? 'Verified' : status === 'rejected' ? 'Rejected' : 'Deprecated'} “${k.title}”.`);
      onChanged();
    } catch (e) { if (e.status !== 401) setError(e.message); }
    finally { setBusy(''); }
  };
  const id = `kb-${k.id}`;
  return html`<article class="card ath-kb" aria-labelledby=${id}>
    <div class="ath-line ath-wrap"><h3 id=${id} class="ath-kb-title">${k.title || 'Untitled'}</h3><${Pill} value=${k.status} /><span class="badge">${label(k.kind)}</span></div>
    <div class="ath-row-sub"><span class="tn">${k.id}</span>${k.product && html`<span>${k.product}${k.version ? ` ${k.version}` : ''}</span>`}
      ${k.source && (source ? html`<a href=${source} target="_blank" rel="noopener noreferrer" class="ath-ellipsis">${k.source}</a>` : html`<span class="ath-ellipsis">${k.source}</span>`)}
      ${k.created_by && html`<span>by ${k.created_by}</span>`}<span>Updated <${When} at=${k.updated_at || k.created_at} /></span>
      ${(k.case_ids || []).map((c) => html`<a key=${c} href=${caseHref(c)}>${c}</a>`)}</div>
    <${Text} class=${cx('ath-kb-body', long && !open && 'ath-clamp')}>${k.body}<//>
    ${error && html`<div class="nt err" role="alert"><${Icon} name="error" /><div><b>Couldn’t change it</b><p>${error}</p></div></div>`}
    <div class="ath-line ath-wrap">
      ${long && html`<button class="btn btn-g btn-sm" aria-expanded=${open} onClick=${() => setOpen(!open)}>${open ? 'Show less' : 'Show all'}</button>`}
      <span class="ath-grow"></span>
      ${k.status === 'proposed' && html`
        <button class="btn btn-dq btn-sm" disabled=${!!busy} onClick=${() => setStatus('rejected')}>${busy === 'rejected' ? 'Rejecting…' : 'Reject'}</button>
        <button class="btn btn-p btn-sm" disabled=${!!busy} onClick=${() => setStatus('verified')}><${Icon} name="check" size=${14} />${busy === 'verified' ? 'Verifying…' : 'Verify'}</button>`}
      ${k.status === 'verified' && html`<button class="btn btn-sm" disabled=${!!busy} onClick=${() => confirm({
        title: 'Deprecate this entry?', action: 'Deprecate', body: `Athena stops citing “${k.title}”. It stays searchable.`, onConfirm: () => setStatus('deprecated'),
      })}>${busy === 'deprecated' ? 'Deprecating…' : 'Deprecate…'}</button>`}
    </div>
  </article>`;
}

function AddKnowledge({ onClose, onAdded }) {
  const [title, setTitle] = useState('');
  const [kind, setKind] = useState('doc');
  const [body, setBody] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const save = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError('');
    try {
      const made = await ath('knowledge', { method: 'POST', body: { title: title.trim(), body, kind } });
      toast(`Added “${title.trim()}”${made?.id ? ` as ${made.id}` : ''}.`);
      onAdded();
      onClose();
    } catch (err) { if (err.status !== 401) setError(err.message); }
    finally { setBusy(false); }
  };
  return html`<form class="card ath-pad ath-form" aria-labelledby="ath-add-h" onSubmit=${save} onKeyDown=${(e) => { if (e.key === 'Escape') { e.stopPropagation(); onClose(); } }}>
    <h2 id="ath-add-h" class="h2">Add knowledge</h2>
    <div class="ath-form-row">
      <div class="f ath-grow"><label for="ath-add-title">Title</label>
        <input id="ath-add-title" class="inp" value=${title} onInput=${(e) => setTitle(e.target.value)} autofocus required /></div>
      <div class="f"><label for="ath-add-kind">Kind</label>
        <select id="ath-add-kind" class="sel ath-select" value=${kind} onChange=${(e) => setKind(e.target.value)}>
          ${KINDS.map((x) => html`<option key=${x} value=${x}>${label(x)}</option>`)}</select></div>
    </div>
    <div class="f"><label for="ath-add-body">Text</label>
      <textarea id="ath-add-body" class="inp ath-area" rows="8" value=${body} onInput=${(e) => setBody(e.target.value)} required></textarea>
      <small>Athena searches this and cites it by id in its answers.</small></div>
    ${error && html`<div class="nt err" role="alert"><${Icon} name="error" /><div><b>Couldn’t add it</b><p>${error}</p></div></div>`}
    <div class="ath-line"><span class="ath-grow"></span><button type="button" class="btn btn-g" onClick=${onClose}>Cancel</button>
      <button type="submit" class="btn btn-p" disabled=${busy || !title.trim() || !body.trim()}>${busy ? 'Adding…' : 'Add knowledge'}</button></div>
  </form>`;
}
