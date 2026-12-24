// The Athena tab's records: the Inbox (tickets, live chats and queries, with the week's numbers and the open cases),
// a case, incidents and knowledge. Athena-specific (this fork). Customer messages are untrusted and stay plain text;
// links leave the page only when they are http(s). The Inbox follows the sidebar's project; Knowledge, the picked product.
import { html, useState, useEffect, useStore, cx, navigate, toast } from './lib.js';
import { Icon } from './icons.js';
import { confirm } from './ui.js';
import { send } from './actions.js';
import { startingConfig } from './composer.js';
import { ath, useAthena, When, fullTime, epoch, label, show, webUrl, Text, Pill, Attention, Section, Empty, Skeleton, Failure, Stale,
  DraftCard, Title, Severity, Status, KindGlyph, ProjectScope, useProjectScope, num, draftKind, CaseLink } from './athena-kit.js';
import { Columns, Trend, Segments, durationWords } from './athena-charts.js';
import { pageHref } from './athena-embed.js';

const ATHENA_AGENT = 'athena'; // AGENT_ATHENA_COMMAND in .env: the agent "Chat about this case" opens
export const caseHref = (id) => `#/athena/inbox/${encodeURIComponent(id)}`;
const incidentHref = (id) => `#/athena/incidents/${encodeURIComponent(id)}`;
const KIND_SLUGS = { tickets: 'ticket', 'live-chats': 'live_chat', queries: 'query' };
const TONES = { bad: 'bad', warn: 'warn', ok: 'ok', info: 'ac' }; // the console's tones as this app's pills

// Change some of the route's query (a filter) and keep the rest.
function withQuery(base, query, patch) {
  navigate(hrefWith(base, query, patch));
}
function hrefWith(base, query, patch) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries({ ...query, ...patch })) if (v) q.set(k, v);
  return `${base}${q.toString() ? `?${q}` : ''}`;
}

const Back = ({ href, children }) => html`<a class="ath-back" href=${href}><${Icon} name="chevron-left" size=${15} />${children}</a>`;

// --- the inbox ---

// "+3 vs the 7 days before", with an arrow that only says which way (more isn't better or worse by itself).
export const Delta = ({ d }) => (d ? html`<span class="ib-delta">${d.dir === 'up' || d.dir === 'down'
  ? html`<${Icon} name=${d.dir === 'up' ? 'arrow-up' : 'arrow-down'} size=${13} />` : html`<span class="ib-flat" aria-hidden="true"></span>`}${d.words}</span>` : null);

const StatHead = ({ icon, kind, title, href, more, side }) => html`<div class="ib-head">
  <span class="ib-tile">${kind ? html`<${KindGlyph} kind=${kind} size=${17} />` : html`<${Icon} name=${icon} size=${17} />`}</span>
  <h2 class="ib-label">${title}</h2>${side}
  ${href && html`<a class="ib-more" href=${href} aria-label=${more}><${Icon} name="chevron-right" size=${17} /></a>`}</div>`;

// A case in a list, words first: what it is and where it came from, who, which project, then severity, status and
// how long it has waited. Takes the Inbox's rows (inbox_stats) and the older case rows (incidents, cases/{id}).
// `compact` (Overview's half-width card): what it is, who, and the wait on one line; severity only when it's high.
export function CaseRow({ c, compact = false }) {
  const row = CaseRowLink({ c, compact });
  return c.link ? html`<div class=${cx('ath-ext-row', compact && 'compact')}>${row}<${CaseLink} link=${c.link} /></div>` : row;
}

function CaseRowLink({ c, compact = false }) {
  const who = c.customer || c.customer_name || c.customer_email;
  const project = c.project || c.product;
  const activity = c.last_activity_at || c.created_at;
  if (compact) {
    return html`<a class="ath-row ib-case compact" href=${caseHref(c.id)}>
      ${c.kind_label && html`<span class="ib-kind" title=${c.kind_label}><${KindGlyph} kind=${c.kind} size=${16} /></span>`}
      <div class="ath-row-main">
        <span class="ath-row-title">${c.title || 'Untitled case'}</span>
        <span class="ath-row-sub">${c.kind_label && html`<span>${c.kind_label} via ${c.via}${c.mailbox ? ` · ${c.mailbox}` : ''}</span>`}${who && html`<span class="ath-ellipsis">${who}</span>`}
          ${c.wait && html`<span class=${cx('ib-wait', c.wait_tone)}><${Icon} name="waiting" size=${13} />${c.wait}</span>`}</span>
      </div>
      ${(c.severity === 'sev1' || c.severity === 'sev2') && html`<span class="ath-row-side"><${Severity} value=${c.severity} words=${c.severity_words} plain=${c.severity_plain} /></span>`}
    </a>`;
  }
  return html`<a class="ath-row ib-case" href=${caseHref(c.id)}>
    ${c.kind_label && html`<span class="ib-kind" title=${c.kind_label}><${KindGlyph} kind=${c.kind} size=${16} /></span>`}
    <div class="ath-row-main">
      <span class="ath-row-title">${c.needs_attention && html`<span class="ib-dot" title="Needs attention"></span><span class="sr">Needs attention. </span>`}${c.title || 'Untitled case'}${c.draft_waiting && html`<span class="pill ac ib-tag">Draft waiting</span>`}</span>
      <span class="ath-row-sub">${c.kind_label && html`<span>${c.kind_label} via ${c.via}</span>`}${c.mailbox && html`<span title="FreeScout mailbox">${c.mailbox} mailbox</span>`}${who && html`<span>${who}</span>`}
        ${project && html`<span>${project}</span>`}${c.assignee_name && html`<span>Assigned to ${c.assignee_name}</span>`}
        ${!c.wait && activity && html`<span>Active <${When} at=${activity} /></span>`}${!c.link && html`<span class="tn">${c.id}</span>`}</span>
    </div>
    <span class="ath-row-side ib-side">
      <${Severity} value=${c.severity} words=${c.severity_words} tone=${c.severity_tone ? TONES[c.severity_tone] || '' : undefined} plain=${c.severity_plain} />
      <${Status} value=${c.status} words=${c.status_words} />
      ${c.wait && html`<span class=${cx('ib-wait', c.wait_tone)}><${Icon} name="waiting" size=${13} />${c.wait}</span>`}
    </span>
  </a>`;
}

export function Inbox() {
  const route = useStore((s) => s.route);
  const query = route.query || {};
  const scope = useProjectScope();
  const kind = KIND_SLUGS[query.kind] ? query.kind : '';
  const params = [scope.param, kind && `kind=${kind}`].filter(Boolean).join('&');
  const stats = useAthena(scope.ready ? `inbox/stats${params ? `?${params}` : ''}` : null, { poll: true });
  const st = stats.data;
  const chips = [['', 'All', 'all'], ['tickets', 'Tickets', 'ticket'], ['live-chats', 'Live chats', 'live_chat'], ['queries', 'Queries', 'query']];
  const lead = `${scope.project ? `${scope.project.name} only. ` : scope.all ? 'All your products. ' : ''}The last 7 days against the 7 days before, which the charts show muted.`;
  return html`
    <${Title} title="Inbox" lead=${lead} action=${html`<${ProjectScope} scope=${scope} base="#/athena/inbox" />`} />
    ${st?.model_available === false && html`<div class="nt warn" role="status"><${Icon} name="unverified" />
      <div><b>${st.model_callout?.title || 'Supervisor only'}</b><p>${st.model_callout?.text || 'Athena has no model access right now. The supervisor keeps working (follow-ups, reply clocks, alerts), but cases wait for people.'}</p></div></div>`}
    ${!st && stats.error ? html`<${Failure} error=${stats.error} what="the inbox" onRetry=${stats.reload} />`
      : !st ? html`<div class="ib-grid three">${[0, 1, 2].map((i) => html`<${Skeleton} key=${i} rows=${2} />`)}</div><${Skeleton} rows=${5} />`
      : html`<${Stale} error=${stats.error} /><${InboxNumbers} st=${st} query=${query} />
        <${Section} id="ib-cases" title="Open cases" sub=${st.cases && st.counts && (kind ? st.counts[KIND_SLUGS[kind]] : st.counts.all) > st.cases.length
          ? `The ${st.cases.length} with the newest activity, of ${num(kind ? st.counts[KIND_SLUGS[kind]] : st.counts.all)} open.` : 'Newest activity first.'}>
          <nav class="ib-chips" aria-label="Show cases">${chips.map(([slug, name, key]) => html`<a key=${key} class=${cx('chip', slug === kind && 'on')}
            href=${hrefWith('#/athena/inbox', query, { kind: slug })} aria-current=${slug === kind ? 'page' : undefined}>${name}<span class="meta">${num(st.counts?.[key] ?? 0)}</span></a>`)}</nav>
          ${!st.can_see_cases ? html`<${Empty} icon="shield">Your role doesn’t see cases. Cases go to Engineers on their products, and to Admins, Leads and Viewers.<//>`
            : !st.cases?.length ? html`<${Empty} icon="chat">${kind ? html`No open ${chips.find((c) => c[0] === kind)[1].toLowerCase()}. <a href=${hrefWith('#/athena/inbox', query, { kind: '' })}>Show all</a>`
              : 'No open cases. New tickets, live chats and queries show here as they come in.'}<//>`
            : html`<div class="card ath-list">${st.cases.map((c) => html`<${CaseRow} key=${c.id} c=${c} />`)}</div>`}
        <//>`}`;
}

// The week in numbers: new by channel, the two medians, then the person's queue. Every card in a row shares its height.
function InboxNumbers({ st, query }) {
  const fr = st.first_response, tr = st.resolution, w = st.waiting, fu = st.followups, res = st.resolved;
  const days = st.chart_days;
  const reviewer = st.can_approve;
  return html`
    <section class="ib-grid three" aria-label="New this week">${st.kinds.map((k) => html`<div class="card ib-card" key=${k.key}>
      <${StatHead} kind=${k.key} title=${k.label} href=${hrefWith('#/athena/inbox', query, { kind: k.slug })} more=${`Show ${k.plural.toLowerCase()}`} />
      <div class="ib-value"><b>${num(k.count)}</b><${Delta} d=${k.delta} /></div>
      <${Columns} series=${k.series} title=${`${k.label}, last ${days} days`} noun=${k.noun} empty=${`No ${k.plural.toLowerCase()} in ${days} days`} />
    </div>`)}</section>
    <section class="ib-grid two" aria-label="Response times">
      <div class="card ib-card">
        <${StatHead} icon="waiting" title="Median first response" side=${html`<span class="pill">Target ${fr.target_words}</span>`} />
        <div class="ib-value"><b>${fr.words}</b><${Delta} d=${fr.delta} /></div>
        <${Trend} series=${fr.series} title="Median first response by day" target=${fr.target} empty=${`No first responses in ${days} days`} />
        <p class="ib-foot">${fr.days_with_data ? `${fr.count} first response${fr.count === 1 ? '' : 's'} this week. ${fr.days_over
          ? `The median was over the target on ${fr.days_over} of ${fr.days_with_data} day${fr.days_with_data === 1 ? '' : 's'}.` : 'Every day’s median was inside the target.'}`
          : 'No customer case got a first response this week.'}</p>
      </div>
      <div class="card ib-card">
        <${StatHead} icon="success" title="Median time to resolution" />
        <div class="ib-value"><b>${tr.words}</b><${Delta} d=${tr.delta} /></div>
        <${Trend} series=${tr.series} title="Median time to resolution by day" empty=${`Nothing resolved in ${days} days`} />
        <p class="ib-foot">${tr.count ? `From when a case came in to when it was resolved, for the ${tr.count} case${tr.count === 1 ? '' : 's'} resolved this week.` : 'Nothing was resolved this week.'}</p>
      </div>
    </section>
    <section class="ib-grid three compact" aria-label="Your queue">
      <div class="card ib-card">
        <${StatHead} icon="verified" title="Waiting for you" href="#/athena/approvals" more="Open approvals" />
        <div class="ib-value"><b>${num(w.count)}</b><span class="ib-delta">${w.count ? `oldest waits ${w.oldest_words}`
          : reviewer ? 'Nothing waits for your approval' : 'Your role reads drafts but doesn’t approve them'}</span></div>
        <${Segments} parts=${w.buckets.map((b, i) => [b.label, b.count, ['soft', 'accent', 'warn'][i]])} title="Drafts waiting for you, by how long" />
        <ul class="ib-legend">${w.buckets.map((b, i) => html`<li key=${b.label}><i class=${`k${i + 1}`} aria-hidden="true"></i>${b.count} <span>${b.label.toLowerCase()}</span></li>`)}</ul>
      </div>
      <div class="card ib-card">
        <${StatHead} icon="check" title="Resolved" />
        <div class="ib-value"><b>${num(res.count)}</b><${Delta} d=${res.delta} /></div>
        <${Columns} series=${res.series} title=${`Resolved, last ${days} days`} height=${32} empty=${`Nothing resolved in ${days} days`} />
      </div>
      <div class="card ib-card">
        <${StatHead} icon="history" title="Follow-ups due" />
        <div class="ib-value"><b>${num(fu.count)}</b><span class="ib-delta">${fu.count ? 'in the next 24 hours' : 'Nothing due in the next 24 hours'}</span></div>
        <${Segments} parts=${[['Overdue', fu.overdue, 'bad'], ['Next 24 hours', fu.upcoming, 'accent']]} title="Follow-ups due in the next 24 hours" />
        <ul class="ib-legend"><li><i class="bad" aria-hidden="true"></i>${fu.overdue} <span>overdue</span></li><li><i class="k2" aria-hidden="true"></i>${fu.upcoming} <span>coming up</span></li></ul>
      </div>
    </section>
    <details class="card ib-numbers">
      <summary><${Icon} name="list" size=${15} /><span>Show the numbers</span><${Icon} name="chevron-down" size=${15} class="chev" /></summary>
      <div class="ath-tablewrap"><table class="tbl">
        <caption class="sr">Daily numbers for the last ${days} days (${String(st.timezone).replace(/_/g, ' ')})</caption>
        <thead><tr><th scope="col">Day</th>${st.kinds.map((k) => html`<th scope="col" class="n" key=${k.key}>${k.label.replace(/^New /, '')}</th>`)}
          <th scope="col" class="n">Resolved</th><th scope="col" class="n">First response</th><th scope="col" class="n">To resolution</th></tr></thead>
        <tbody>${[...res.series].reverse().map((d, j) => {
          const i = days - 1 - j;
          return html`<tr key=${d.date} class=${d.current ? '' : 'ib-earlier'}><th scope="row">${d.today ? 'Today' : d.label}</th>
            ${st.kinds.map((k) => html`<td class="n" key=${k.key}>${k.series[i].value}</td>`)}<td class="n">${d.value}</td>
            <td class="n">${durationWords(fr.series[i].value)}</td><td class="n">${durationWords(tr.series[i].value)}</td></tr>`;
        })}</tbody>
      </table></div>
      <p class="ib-note">Days run midnight to midnight in ${String(st.timezone).replace(/_/g, ' ')}. Earlier days are the 7 before this week. New queries include community posts, internal cases, web changes and releases.</p>
    </details>`;
}

export const Cases = Inbox; // #/athena/cases is the Inbox's old name

// What happened on a case (the audit log's actions), in words.
const ACTIVITY = { 'case.created': 'Case opened', 'case.message': 'The customer wrote', 'case.reopened': 'The customer reopened it',
  'draft.created': 'Draft written', 'draft.approved': 'Draft approved', 'draft.rejected': 'Draft sent back', 'draft.edit_learned': 'Edit learned',
  'dispatch.sent': 'Sent', 'dispatch.failed': 'Sending failed', 'case.resolved': 'Resolved', 'case.closed': 'Closed', 'case.updated': 'Updated',
  'case.work_requested': 'Asked for a draft', 'case.drafted': 'Draft run finished', 'case.draft_failed': 'Draft didn’t run',
  'autosend.scheduled': 'Auto-send scheduled', 'autosend.sent': 'Sent on its own',
  'autosend.cancelled': 'Auto-send cancelled', 'flag.raised': 'Risk flag raised', 'flag.cleared': 'Risk flag cleared', 'approval.denied': 'Approval refused' };
const actor = (who) => (!who || who === 'athena' || who === 'supervisor' ? 'Athena' : who);
const DIRECTION = { inbound: ['person', 'Customer'], outbound: ['arrow-right', 'Sent'], internal: ['locked', 'Internal note'] };
// "Draft a reply" runs for a minute or two: the case is read again every few seconds until its draft is there.
const DRAFT_POLL_MS = 5000;
const DRAFT_WAIT_MS = 3 * 60 * 1000;

export function CaseDetail({ id }) {
  const snap = useAthena(`cases/${encodeURIComponent(id)}`);
  const agent = useStore((s) => s.config?.agents?.find((a) => a.id === ATHENA_AGENT));
  // { busy } | { queued: true, with, known: pending draft ids then, until } (+ ready | late) | { queued: false, reason, connect } | { error }
  const [work, setWork] = useState(null);
  const [assigning, setAssigning] = useState(false);
  const ready = !!work?.known && (snap.data?.drafts_pending || []).some((d) => !work.known.includes(d.id));
  const watching = !!work?.known && !ready && !work.late;
  useEffect(() => {
    if (!watching) return undefined;
    const timer = setInterval(() => {
      if (Date.now() < work.until) snap.reload();
      else setWork((w) => (w?.known ? { ...w, late: true } : w));
    }, DRAFT_POLL_MS);
    return () => clearInterval(timer);
  }, [watching, work]);
  if (!snap.data) {
    return html`<${Back} href="#/athena/inbox">Inbox<//>${snap.error
      ? html`<${Failure} error=${snap.error} what=${`case ${id}`} onRetry=${snap.reload} />` : html`<${Skeleton} rows=${4} />`}`;
  }
  const { case: c = {}, customer, messages_newest_first: messages = [], drafts_pending: pending = [], open_drafts: others = [],
    engineering_issues: issues = [], recent_activity: activity = [] } = snap.data;
  const pendingIds = new Set(pending.map((d) => d.id));
  const settled = others.filter((d) => d.status !== 'pending' && !pendingIds.has(d.id));
  const draftIt = async () => {
    setWork({ busy: true });
    try {
      const out = await ath(`cases/${encodeURIComponent(c.id)}/work`, { method: 'POST', body: {} }) || {};
      setWork(out.queued ? { ...out, known: pending.map((d) => d.id), until: Date.now() + DRAFT_WAIT_MS } : out);
    } catch (e) { setWork(e.status === 401 ? null : { error: e.message }); }
  };
  const connect = typeof work?.connect === 'string' && work.connect.startsWith('/') ? pageHref(work.connect) : null;
  const tone = work?.error ? 'err' : work?.queued ? 'ok' : 'warn';
  const headline = work?.error ? 'Couldn’t start a draft' : !work?.queued ? 'No draft started'
    : ready ? 'Your draft is ready. It waits below and in Approvals.' : `Drafting on ${work.with || 'Athena’s AI'}.`;
  const detail = work?.error || work?.reason || (work?.queued && !ready && (work.late
    ? 'It’s taking longer than usual. The draft appears below when it’s done; if it can’t, a note on this case says why.'
    : 'The draft appears below and in Approvals in a minute or two.'));
  // Athena's pick for an unowned ticket (on its inbox, on shift, fewest waiting): their own Take it, or a Lead assigns them.
  const suggested = !c.assignee ? snap.data.suggested_owner : null;
  const assign = async () => {
    setAssigning(true);
    try {
      const path = `cases/${encodeURIComponent(c.id)}/${suggested.you ? 'sla/take' : 'assign'}`;
      const out = await ath(path, { method: 'POST', body: suggested.you ? {} : { user: suggested.id } }) || {};
      toast(out.said || `Assigned to ${suggested.name}.`);
      snap.reload();
    } catch (e) { if (e.status !== 401) toast(e.message); } finally { setAssigning(false); }
  };
  const chat = () => send(`/case ${c.id}`, { target: `agent:${ATHENA_AGENT}`, config: startingConfig(ATHENA_AGENT), title: `Case ${c.id}: ${c.title || ''}`.slice(0, 200) });
  return html`
    <${Back} href="#/athena/inbox">Inbox<//>
    <div class="ath-title">
      <div class="ath-grow">
        <h1>${c.title || 'Untitled case'}</h1>
        <div class="ath-line ath-wrap ath-pills">
          <${Status} value=${c.status} /><${Severity} value=${c.severity} plain=${c.severity_plain} /><${Pill} value=${c.kind} tone="" />
          ${c.product && html`<span class="badge">${c.product}</span>`}${c.channel && html`<span class="badge">via ${c.channel}</span>`}${c.mailbox && html`<span class="badge" title="FreeScout mailbox">${c.mailbox} mailbox</span>`}
          ${c.incident_id && html`<a class="pill bad" href=${incidentHref(c.incident_id)}><${Icon} name="unverified" />Part of an incident</a>`}
          <${CaseLink} link=${c.link} /><span class="tn" title="Athena's case id">${c.id}</span>
        </div>
      </div>
      <div class="ath-actions">
        <button class="btn" disabled=${work?.busy || watching} onClick=${draftIt} title="Athena drafts a reply for your approval, on the team’s AI or your own"><${Icon} name="sparkle" size=${14} />${work?.busy || watching ? 'Drafting…' : 'Draft a reply'}</button>
        ${agent && html`<button class="btn btn-p" onClick=${chat} title="Opens a chat with Athena and shows it this case"><${Icon} name="chat" />Chat about this case</button>`}
      </div>
    </div>
    ${work && !work.busy && html`<div class=${cx('nt', tone)} role="status">
      <${Icon} name=${work.error ? 'error' : work.queued ? (ready ? 'success' : 'waiting') : 'info'} />
      <div class="ath-grow"><b>${headline}</b>${detail && html`<p>${detail}</p>`}</div>
      ${connect && html`<a class="btn" href=${connect}><${Icon} name="plug" size=${14} />Connect your AI</a>`}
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
            <span class="ath-line"><span class="ath-row-title">${draftKind(d.kind)}</span><span class="tn">r${d.revision}</span>${d.level != null && html`<span class="meta">L${d.level}</span>`}</span>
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
        ${suggested && html`<div class="card ath-pad ath-stack-sm" aria-label="Suggested owner">
          <div class="ath-line ath-wrap"><${Icon} name="info" size=${14} /><span>Suggested owner: <b>${suggested.you ? 'you' : suggested.name}</b></span></div>
          <p class="sub">Nobody owns this ticket yet. ${suggested.you ? 'You are' : `${suggested.name} is`} on its inbox, on shift, with the fewest waiting tickets.</p>
          ${suggested.may_assign && html`<div><button class="btn btn-p" disabled=${assigning} onClick=${assign}
            title=${suggested.you ? 'You own it, here and in FreeScout when Athena knows your FreeScout user' : `${suggested.name} owns it, here and in FreeScout when Athena knows their FreeScout user`}>${assigning ? 'Assigning…' : suggested.you ? 'Take it' : 'Assign'}</button></div>`}
        </div>`}
        <div class="card ath-pad"><h2 class="h3">Case</h2><div class="kv-list ath-kv">
          ${[['Category', c.category], ['Assignee', c.assignee], ['Source', c.source], ['Channel', c.channel], ...(c.mailbox ? [['Mailbox', c.mailbox]] : [])].map(([k, v]) => html`<div key=${k}><span>${k}</span><span title=${show(v)}>${show(v)}</span></div>`)}
          ${[['Created', c.created_at], ['First response', c.first_response_at], ['Last from customer', c.last_inbound_at], ['Last sent', c.last_outbound_at], ['Resolved', c.resolved_at]]
            .map(([k, v]) => html`<div key=${k}><span>${k}</span><span title=${fullTime(v)}><${When} at=${v} /></span></div>`)}
          ${Object.entries(c.meta || {}).map(([k, v]) => html`<div key=${`m-${k}`}><span>${label(k)}</span><span title=${show(v)}>${show(v)}</span></div>`)}
        </div></div>
        <div class="card ath-pad"><h2 class="h3">Engineering</h2>
          ${issues.length === 0 ? html`<p class="sub">No engineering issues.</p>` : html`<ul class="ath-plain">${issues.map((x, i) => {
            const href = webUrl(x.url);
            // Athena says whether the update is late (a ticket brought in already waiting has none late); older servers don't.
            const late = x.late ?? (x.next_update_due && epoch(x.next_update_due) < Date.now() / 1000 && !['verified', 'closed'].includes(x.state));
            return html`<li key=${i}>
              ${href ? html`<a href=${href} target="_blank" rel="noopener noreferrer">${x.title || x.url}</a>` : html`<span>${x.title || x.url || 'Issue'}</span>`}
              <span class="ath-line ath-wrap"><${Pill} value=${x.state} />${x.owner && html`<span class="meta">${x.owner}</span>`}
                ${x.next_update_due && html`<span class=${cx('meta', late && 'ath-late')}>${late ? 'Update overdue' : 'Update due'} <${When} at=${x.next_update_due} /></span>`}</span>
            </li>`;
          })}</ul>`}
        </div>
        <div class="card ath-pad"><h2 class="h3">Recent activity</h2>
          ${activity.length === 0 ? html`<p class="sub">Nothing yet.</p>` : html`<ul class="ath-plain ath-activity">${activity.map((a, i) => html`<li key=${i}>
            <span>${ACTIVITY[a.action] || label(String(a.action).replace(/\./g, ' '))}</span><span class="meta">${actor(a.actor)} · <${When} at=${a.at} /></span></li>`)}</ul>`}
        </div>
      </aside>
    </div>`;
}


// --- incidents ---
const incidentWords = (n) => (n.status === 'recovering' ? 'Recovering' : n.status === 'resolved' ? 'Resolved'
  : ['sev1', 'sev2'].includes(n.severity) ? 'Outage' : 'Incident');

export function IncidentRow({ n }) {
  const words = incidentWords(n);
  return html`<a class="ath-row" href=${incidentHref(n.id)}>
    <span class=${cx('ib-kind', words === 'Outage' ? 'bad' : words === 'Resolved' ? 'ok' : 'warn')} aria-hidden="true"><${Icon} name="unverified" size=${16} /></span>
    <div class="ath-row-main">
      <span class="ath-row-title">${n.title || 'Untitled incident'}</span>
      <span class="ath-row-sub"><span>${words}</span>
        ${n.resources_total ? html`<span>${n.resources_down ?? 0} of ${n.resources_total} down</span>` : null}
        ${n.case_count != null && html`<span>${n.case_count ? `${n.case_count} linked ${n.case_count === 1 ? 'case' : 'cases'}` : 'No linked cases'}</span>`}
        ${n.last_seen && html`<span>Last seen <${When} at=${n.last_seen} /></span>`}<span class="tn">${n.id}</span></span>
    </div>
    <span class="ath-row-side">${n.needs_attention && html`<${Attention} />`}<${Severity} value=${n.severity} /><${Pill} value=${n.status} /></span>
  </a>`;
}

export function Incidents() {
  const route = useStore((s) => s.route);
  const all = route.query?.status === 'all';
  const list = useAthena(all ? 'incidents?status=all' : 'incidents', { poll: true });
  return html`
    <${Title} title="Incidents" lead="Alerts with one root cause, grouped into one incident. Every incident is shown, whichever product it hits."
      action=${html`<div class="seg" role="radiogroup" aria-label="Which incidents">
        ${[[false, 'Not resolved'], [true, 'All']].map(([value, name]) => html`<button key=${name} role="radio" aria-checked=${all === value} class=${all === value ? 'on' : ''}
          onClick=${() => navigate(value ? '#/athena/incidents?status=all' : '#/athena/incidents')}>${name}</button>`)}</div>`} />
    ${!list.data && list.error ? html`<${Failure} error=${list.error} what="the incidents" onRetry=${list.reload} />` : html`
      <${Stale} error=${list.data && list.error} />
      ${!list.data ? html`<${Skeleton} rows=${3} />` : list.data.length === 0
        ? html`<${Empty} icon="success">${all ? 'No incidents yet. When alerts share one root cause, Athena groups them into one incident here.'
          : 'No open incidents. Athena watches your monitors and groups alerts with one root cause here.'}<//>`
        : html`<div class="card ath-list">${list.data.map((n) => html`<${IncidentRow} key=${n.id} n=${n} />`)}</div>`}`}`;
}

export function IncidentDetail({ id }) {
  const inc = useAthena(`incidents/${encodeURIComponent(id)}`, { poll: true });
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
      <div class="ath-line ath-wrap ath-pills"><span class=${cx('pill', incidentWords(n) === 'Outage' ? 'bad' : 'warn')}>${incidentWords(n)}</span>
        <${Severity} value=${n.severity} /><${Pill} value=${n.status} />${n.needs_attention && html`<${Attention} />`}<span class="tn">${n.id}</span></div>
    </div></div>
    <${Stale} error=${inc.error} />
    <div class="card ath-pad ath-stack-sm">
      ${n.summary ? html`<div><div class="cap">Summary</div><${Text}>${n.summary}<//></div>` : html`<p class="sub">No summary yet.</p>`}
      <div class="ath-kvgrid">
        <div><span class="cap">First seen</span><span title=${fullTime(n.first_seen)}><${When} at=${n.first_seen} /></span></div>
        <div><span class="cap">Last seen</span><span title=${fullTime(n.last_seen)}><${When} at=${n.last_seen} /></span></div>
        <div><span class="cap">Resolved</span><span title=${fullTime(n.resolved_at)}><${When} at=${n.resolved_at} empty="Not yet" /></span></div>
      </div>
    </div>
    <${Section} id="inc-resources" title="Resources" sub=${resources.length ? `${down} of ${resources.length} down` : ''}>
      ${resources.length === 0 ? html`<${Empty} icon="machine">No resources reported.<//>` : html`<div class="card ath-list">${resources.map((r, i) => html`<div class="ath-row" key=${i}>
        <div class="ath-row-main"><span class="ath-row-title mono">${r.resource}</span>${r.last_message && html`<${Text} class="ath-row-sub">${r.last_message}<//>`}</div>
        <span class="ath-row-side"><span class="meta"><${When} at=${r.updated_at} /></span><${Pill} value=${r.status} /></span></div>`)}</div>`}
    <//>
    <${Section} id="inc-cases" title="Linked cases" sub="Only the cases you may see.">
      ${cases.length === 0 ? html`<${Empty} icon="chat">No cases are linked.<//>` : html`<div class="card ath-list">${cases.map((c) => html`<${CaseRow} key=${c.id} c=${c} />`)}</div>`}
    <//>`;
}

// --- knowledge: what Athena cites; proposed entries wait for a lead ---
// One knowledge base per product: the view shows the product picked for Athena (the store's athenaProject, set by the
// app's product picker; this view only reads it) and adds to it. Admins also get Unassigned: older entries with no
// product, each with a product to pick.
const KNOWLEDGE_TABS = [['all', 'All'], ['verified', 'Verified'], ['proposed', 'Proposed'], ['needs_review', 'Needs review']];
const KINDS = [['faq', 'FAQ'], ['procedure', 'How-to'], ['known_issue', 'Known issue'], ['limit', 'Limit'], ['policy', 'Policy'], ['doc', 'Document']];

// The product picked for Athena, read from the store: the saved pick, else the person's first product.
function usePickedProduct() {
  const { products, current } = useStore((s) => ({ products: s.athenaProjects, current: s.athenaProject }));
  const list = Array.isArray(products) ? products : [];
  return { ready: products !== undefined, products: list, product: list.find((p) => p.id === current) || list[0] || null };
}

export function Knowledge() {
  const route = useStore((s) => s.route);
  const query = route.query || {};
  const picked = usePickedProduct();
  const unassigned = query.unassigned === '1';
  const status = KNOWLEDGE_TABS.some(([id]) => id === query.status) ? query.status : 'all';
  const q = (query.q || '').trim();
  const params = [status !== 'all' && `status=${status}`, unassigned ? 'unassigned=1' : picked.product && `product=${encodeURIComponent(picked.product.id)}`,
    q && `q=${encodeURIComponent(q)}`].filter(Boolean).join('&');
  const list = useAthena(picked.ready ? `knowledge/list${params ? `?${params}` : ''}` : null);
  const d = list.data;
  const [adding, setAdding] = useState(false);
  const [draft, setDraft] = useState(q);
  const go = (patch) => withQuery('#/athena/knowledge', query, patch);
  const product = unassigned ? null : d?.product || picked.product;
  const scopeWords = product ? ` in ${product.name}` : '';
  const lead = unassigned ? 'Older entries that belong to no product. Athena doesn’t search or cite them until you pick a product for each.'
    : `What Athena cites in its answers${product ? ` about ${product.name}` : ''}. Each product has its own knowledge. Athena proposes entries from resolved cases and changed pages; a lead verifies them.`;
  return html`
    <${Title} title="Knowledge" lead=${lead}
      action=${html`${product && html`<span class="ath-scope" title="Knowledge of the product picked for Athena"><span class="k">Product</span>${product.name}</span>`}
        ${d?.can_add && !adding && !unassigned && html`<button class="btn" onClick=${() => setAdding(true)}><${Icon} name="plus" />Add knowledge</button>`}`} />
    ${adding && d && html`<${AddKnowledge} products=${d.products || []} current=${product?.id || ''} lead=${d.can_verify} onClose=${() => setAdding(false)} onAdded=${list.reload} />`}
    <div class="ath-filters">
      <form class="ath-search" role="search" onSubmit=${(e) => { e.preventDefault(); go({ q: draft.trim() }); }}>
        <${Icon} name="search" /><label class="sr" for="ath-kb-q">Search knowledge</label>
        <input id="ath-kb-q" class="bare" type="search" placeholder="Search titles and text" value=${draft}
          onInput=${(e) => { setDraft(e.target.value); if (!e.target.value && q) go({ q: '' }); }} />
        <button class="btn btn-sm" type="submit" disabled=${!draft.trim()}>Search</button></form>
      <div class="ath-chips" role="group" aria-label="Which entries">${KNOWLEDGE_TABS.map(([id, name]) => html`<button key=${id}
        class=${cx('chip', !unassigned && status === id && 'on')} aria-pressed=${!unassigned && status === id} onClick=${() => go({ status: id === 'all' ? '' : id, unassigned: '' })}>
        ${name}${d && !unassigned && html`<span class="meta">${num(d.counts[id] ?? 0)}</span>`}</button>`)}
        ${d?.can_assign && (d.unassigned_count > 0 || unassigned) && html`<button class=${cx('chip', unassigned && 'on')} aria-pressed=${unassigned}
          title="Admins only: entries with no product" onClick=${() => go({ unassigned: unassigned ? '' : '1', status: '' })}>
          Unassigned<span class="meta">${num(d.unassigned_count)}</span></button>`}</div>
    </div>
    ${!d && list.error ? html`<${Failure} error=${list.error} what="the knowledge" onRetry=${list.reload} />` : html`
      <${Stale} error=${d && list.error} />
      ${!d ? (picked.ready && !picked.product && !unassigned ? html`<${Empty} icon="knowledge">Knowledge belongs to a product, and you have none yet. An Admin gives you one.<//>` : html`<${Skeleton} rows=${3} />`)
        : d.entries.length === 0
        ? html`<${Empty} icon="knowledge">${q ? html`Nothing matches “${q}”${status !== 'all' ? ' here' : scopeWords}.${status !== 'all' ? html` <a href=${hrefWith('#/athena/knowledge', query, { status: '' })}>Search everything${scopeWords}</a>` : ''}`
          : unassigned ? 'Every entry belongs to a product.'
          : !product ? 'Knowledge belongs to a product, and you have none yet. An Admin gives you one.'
          : status === 'proposed' || status === 'needs_review' ? `Nothing is waiting to be verified${scopeWords}.`
          : status === 'verified' ? `No verified entries yet${scopeWords}.` : `No knowledge yet${scopeWords}. Add an entry, or let Athena propose them from resolved cases.`}<//>`
        : html`<p class="meta ath-count" role="status">${q ? `${d.entries.length} ${d.entries.length === 1 ? 'entry matches' : 'entries match'} “${q}”` : `${d.entries.length} ${d.entries.length === 1 ? 'entry' : 'entries'}${unassigned ? ' with no product' : scopeWords}`}</p>
          <div class="ath-stack">${d.entries.map((k) => html`<${KnowledgeCard} key=${k.id} k=${k} lead=${d.can_verify} onChanged=${list.reload}
            assignTo=${unassigned && d.can_assign ? d.all_products || [] : null} />`)}</div>`}`}`;
}

function KnowledgeCard({ k, lead, onChanged, assignTo }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [target, setTarget] = useState('');
  const long = (k.body || '').length > 420 || (k.body || '').split('\n').length > 7;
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
  const assign = async (e) => {
    e.preventDefault();
    setBusy('assign');
    setError('');
    try {
      const done = await ath(`knowledge/${encodeURIComponent(k.id)}/product`, { method: 'POST', body: { product_id: target } });
      toast(`Moved “${k.title}” to ${done?.product || 'that product'}.`);
      onChanged();
    } catch (err) { if (err.status !== 401) setError(err.message); }
    finally { setBusy(''); }
  };
  const where = k.product || k.project;
  const waiting = k.status === 'proposed' || k.status === 'needs_review';
  const actions = long || waiting || (k.status === 'verified' && lead);
  const id = `kb-${k.id}`;
  return html`<article class="card ath-kb" aria-labelledby=${id}>
    <div class="ath-line ath-wrap"><h3 id=${id} class="ath-kb-title">${k.title || 'Untitled'}</h3>
      <${Pill} value=${k.status} title=${k.status_words} />${k.internal && html`<span class="pill warn" title="Helps the team; never quoted to customers">Internal</span>`}
      <span class="badge">${k.kind_words || label(k.kind)}</span></div>
    <div class="ath-row-sub">
      <span>${where ? where.name : `No product${k.was ? ` (was labelled “${k.was}”)` : ''}`}${k.version ? ` ${k.version}` : ''}</span>
      ${k.source_url ? html`<a href=${k.source_url} target="_blank" rel="noopener noreferrer" class="ath-ellipsis">${k.source_words}</a>` : html`<span class="ath-ellipsis">${k.source_words}</span>`}
      <span>Updated <${When} at=${k.updated_at || k.created_at} /></span>
      ${(k.case_ids || []).map((c) => html`<a key=${c} href=${caseHref(c)}>${c}</a>`)}<span class="tn">${k.id}</span></div>
    <${Text} class=${cx('ath-kb-body', long && !open && 'ath-clamp')}>${k.body}<//>
    ${error && html`<div class="nt err" role="alert"><${Icon} name="error" /><div><b>Couldn’t change it</b><p>${error}</p></div></div>`}
    ${assignTo && html`<form class="ath-line ath-wrap" onSubmit=${assign}>
      <label class="sr" for=${`assign-${k.id}`}>Product for ${k.title || 'this entry'}</label>
      <select id=${`assign-${k.id}`} class="sel" value=${target} onChange=${(e) => setTarget(e.target.value)} required>
        <option value="">Pick a product…</option>${assignTo.map((p) => html`<option key=${p.id} value=${p.id}>${p.name}</option>`)}</select>
      <button type="submit" class="btn btn-p btn-sm" disabled=${!target || !!busy}>${busy === 'assign' ? 'Moving…' : 'Move to product'}</button></form>`}
    ${actions && html`<div class="ath-line ath-wrap">
      ${long && html`<button class="btn btn-g btn-sm" aria-expanded=${open} onClick=${() => setOpen(!open)}>${open ? 'Show less' : 'Show all'}</button>`}
      <span class="ath-grow"></span>
      ${waiting && !lead && html`<span class="meta wrap">${k.status === 'needs_review' ? 'Its source page changed. A lead checks it before Athena cites it again.' : 'A lead verifies it before Athena cites it.'}</span>`}
      ${waiting && lead && html`
        <button class="btn btn-dq btn-sm" disabled=${!!busy} onClick=${() => setStatus('rejected')}>${busy === 'rejected' ? 'Rejecting…' : 'Reject'}</button>
        <button class="btn btn-p btn-sm" disabled=${!!busy} onClick=${() => setStatus('verified')}><${Icon} name="check" size=${14} />${busy === 'verified' ? 'Verifying…' : k.status === 'needs_review' ? 'Still right' : 'Verify'}</button>`}
      ${k.status === 'verified' && lead && html`<button class="btn btn-sm" disabled=${!!busy} onClick=${() => confirm({
        title: 'Deprecate this entry?', action: 'Deprecate', body: `Athena stops citing “${k.title}”. It stays in the history.`, onConfirm: () => setStatus('deprecated'),
      })}>${busy === 'deprecated' ? 'Deprecating…' : 'Deprecate…'}</button>`}
    </div>`}
  </article>`;
}

// Every entry belongs to one product: the picked one to start with.
function AddKnowledge({ products, current, lead, onClose, onAdded }) {
  const [title, setTitle] = useState('');
  const [kind, setKind] = useState('faq');
  const [product, setProduct] = useState(current || products[0]?.id || '');
  const [body, setBody] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const save = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError('');
    const name = products.find((p) => p.id === product)?.name || 'the product';
    try {
      const made = await ath('knowledge', { method: 'POST', body: { title: title.trim(), body, kind, product_id: product } });
      toast(made?.status === 'proposed' ? `Proposed “${title.trim()}” for ${name}. A lead verifies it before Athena cites it.` : `Added “${title.trim()}” to ${name}. Athena can cite it now.`);
      onAdded();
      onClose();
    } catch (err) { if (err.status !== 401) setError(err.message); }
    finally { setBusy(false); }
  };
  return html`<form class="card ath-pad ath-form" aria-labelledby="ath-add-h" onSubmit=${save} onKeyDown=${(e) => { if (e.key === 'Escape') { e.stopPropagation(); onClose(); } }}>
    <div><h2 id="ath-add-h" class="h2">Add knowledge</h2>
      <p class="sub">${lead ? 'You’re a lead, so it’s verified and Athena can cite it right away.' : 'It’s saved as proposed. A lead verifies it before Athena cites it.'} Athena never uses it on another product’s cases or chats.</p></div>
    <div class="f"><label for="ath-add-title">Title</label>
      <input id="ath-add-title" class="inp" value=${title} onInput=${(e) => setTitle(e.target.value)} autofocus required /></div>
    <div class="ath-form-row two">
      <div class="f"><label for="ath-add-kind">Kind</label>
        <select id="ath-add-kind" class="sel" value=${kind} onChange=${(e) => setKind(e.target.value)}>
          ${KINDS.map(([x, name]) => html`<option key=${x} value=${x}>${name}</option>`)}</select></div>
      <div class="f"><label for="ath-add-product">Product</label>
        <select id="ath-add-product" class="sel" value=${product} onChange=${(e) => setProduct(e.target.value)} required>
          ${products.map((p) => html`<option key=${p.id} value=${p.id}>${p.name}</option>`)}</select></div>
    </div>
    <div class="f"><label for="ath-add-body">Text</label>
      <textarea id="ath-add-body" class="inp ath-area" rows="8" value=${body} onInput=${(e) => setBody(e.target.value)} required></textarea>
      <small>Athena searches this and cites it by its id in its answers.</small></div>
    ${error && html`<div class="nt err" role="alert"><${Icon} name="error" /><div><b>Couldn’t add it</b><p>${error}</p></div></div>`}
    <div class="ath-line"><span class="ath-grow"></span><button type="button" class="btn btn-g" onClick=${onClose}>Cancel</button>
      <button type="submit" class="btn btn-p" disabled=${busy || !product || !title.trim() || !body.trim()}>${busy ? 'Saving…' : lead ? 'Add knowledge' : 'Propose it'}</button></div>
  </form>`;
}
