// The Athena tab's Overview, Approvals and Usage, read from Athena through the server's /api/athena bridge as the
// signed-in person. Overview and Approvals follow the one product selection (athena-product.js). Every number comes from Athena; an empty
// part says so. Athena-specific (this fork); the Inbox, cases, incidents and knowledge are in athena-records.js.
import { html, useState, useEffect, store, useStore, cx, navigate, toast } from './lib.js';
import { Icon } from './icons.js';
import { useAthena, label, num, short, show, Section, Empty, Skeleton, Failure, Stale, DraftCard, Pill, When, Title,
  KindGlyph, LevelWords, ProjectScope, useProjectScope, chatHref, CaseLink, ath, refresh } from './athena-kit.js';
import { CaseRow, IncidentRow, Delta } from './athena-records.js';
import { Columns, Meter } from './athena-charts.js';
import { pageHref } from './athena-embed.js';

// The count on the Approvals tab: whatever Overview or Approvals loaded last.
function usePending(count) {
  useEffect(() => { if (count != null) store.set({ athenaPending: count }); }, [count]);
}

const plural = (n, one, many) => `${num(n)} ${n === 1 ? one : many}`;

// --- Overview: what needs a person now, and how the week went ---
export function Overview() {
  const scope = useProjectScope();
  const now = useAthena(scope.ready ? `me/now${scope.param ? `?${scope.param}` : ''}` : null, { poll: true });
  const d = now.data;
  usePending(d?.now?.pending);
  const where = scope.project ? ` in ${scope.project.name}` : '';
  return html`
    <${Title} title="Overview" lead=${`What needs you now${where}, and how the week went.`}
      action=${html`<${ProjectScope} scope=${scope} base="#/athena/overview" />`} />
    ${d?.model_available === false && html`<div class="nt warn" role="status"><${Icon} name="unverified" />
      <div><b>${d.model_callout?.title || 'Athena’s model is unavailable'}</b><p>${d.model_callout?.text || 'Nothing new is investigated or drafted until it is back. SLAs, follow-ups and approvals keep running. Usage says why.'}</p></div></div>`}
    ${!d && now.error ? html`<${Failure} error=${now.error} what="the overview" onRetry=${now.reload} />`
      : !d ? html`<${Skeleton} rows=${2} /><div class="ov-grid three">${[0, 1, 2].map((i) => html`<${Skeleton} key=${i} rows=${2} />`)}</div>`
      : html`<${Stale} error=${now.error} /><${OverviewBody} d=${d} where=${where} />`}`;
}

function OverviewBody({ d, where }) {
  const n = d.now;
  const cells = [
    { name: 'Waiting for your approval', value: n.approvals, href: '#/athena/approvals', tone: n.approvals > 0 && 'ac',
      sub: n.approvals ? `Oldest waits ${n.approvals_oldest}` : d.can_approve ? 'Nothing waits for you' : 'Your role doesn’t approve' },
    { name: 'Cases need attention', value: n.attention, href: '#/athena/inbox', tone: n.attention > 0 && 'warn',
      sub: n.attention ? 'Flagged for a person' : 'None flagged' },
    { name: 'Open incidents', value: n.incidents, href: '#/athena/incidents', tone: n.incidents > 0 && 'bad',
      sub: n.incidents ? 'Every product' : 'All clear' },
    { name: 'Follow-ups due', value: n.followups, href: '#/athena/inbox', tone: n.followups_overdue > 0 && 'warn',
      sub: n.followups_overdue ? `${num(n.followups_overdue)} overdue` : 'In the next 24 hours' },
    { name: 'Engineering updates overdue', value: n.engineering_overdue, href: '#/athena/inbox', tone: n.engineering_overdue > 0 && 'warn',
      sub: n.engineering_overdue ? 'Customers wait for news' : 'All on time' },
  ];
  const outages = d.goals ? d.incidents.filter((i) => i.words === 'Outage') : [];
  const fr = d.first_response;
  const week = [fr.median != null ? `Median first response ${fr.words} (target ${fr.target_words})` : 'No first responses yet this week',
    `${plural(d.resolved.count, 'case', 'cases')} resolved, ${d.resolved.delta.words.charAt(0).toLowerCase()}${d.resolved.delta.words.slice(1)}`].join(' · ');
  return html`
    ${outages.map((i) => html`<a class="nt err ov-alert" key=${i.id} href=${`#/athena/incidents/${encodeURIComponent(i.id)}`}><${Icon} name="unverified" />
      <div class="ath-grow"><b>${i.words}: ${i.title}</b><p>Last seen ${i.last_seen_words} ago · ${i.severity_code}</p></div><${Icon} name="chevron-right" /></a>`)}
    <${Section} id="ov-now" title="Right now">
      <div class="card ov-now">${cells.map((c) => html`<a key=${c.name} class="ov-cell" href=${c.href}>
        <span class="ov-cell-l">${c.name}</span><span class=${cx('ov-cell-v', c.tone)}>${num(c.value)}</span><span class="ov-cell-s">${c.sub}</span></a>`)}</div>
    <//>
    <${Section} id="ov-week" title="This week" sub=${week}
      action=${html`<a class="btn btn-g btn-sm" href="#/athena/inbox">Open the inbox<${Icon} name="arrow-right" size=${14} /></a>`}>
      <div class="ov-grid three">${d.channels.map((k) => html`<a key=${k.key} class="card ov-card ov-channel" href=${`#/athena/inbox?kind=${k.slug}`}>
        <div class="ib-head"><span class="ib-tile"><${KindGlyph} kind=${k.key} size=${17} /></span><span class="ib-label">${k.label}</span><${Icon} name="chevron-right" size=${16} class="ov-go" /></div>
        <div class="ib-value"><b>${num(k.count)}</b><${Delta} d=${k.delta} /></div>
        <${Columns} series=${k.series} title=${`${k.label}, last ${d.chart_days} days`} noun=${k.noun} height=${40} axis=${false}
          empty=${`None in ${d.chart_days} days`} />
      </a>`)}</div>
    <//>
    <div class="ov-grid two">
      <section class="card ov-card" aria-labelledby="ov-att">
        <div class="ov-card-head"><h2 id="ov-att" class="h2">Needs attention</h2><span class="meta">${plural(n.attention, 'case', 'cases')}</span></div>
        ${!d.can_see_cases ? html`<p class="ov-empty">Your role doesn’t see cases.</p>`
          : d.attention.length ? html`<div class="ath-list ov-list">${d.attention.map((c) => html`<${CaseRow} key=${c.id} c=${c} compact />`)}</div>`
          : html`<p class="ov-empty"><${Icon} name="success" size=${16} />No case needs a person${where}.</p>`}
        <a class="ov-foot" href="#/athena/inbox">All open cases<${Icon} name="arrow-right" size=${14} /></a>
      </section>
      ${d.goals ? html`<${Quests} quests=${d.quests || []} />` : html`<section class="card ov-card" aria-labelledby="ov-inc">
        <div class="ov-card-head"><h2 id="ov-inc" class="h2">Open incidents</h2><span class="meta">${plural(n.incidents, 'incident', 'incidents')}</span></div>
        ${d.incidents.length ? html`<div class="ath-list ov-list">${d.incidents.map((i) => html`<${IncidentRow} key=${i.id} n=${i} />`)}</div>`
          : html`<p class="ov-empty"><${Icon} name="success" size=${16} />No open incidents. Athena watches your monitors.</p>`}
        <a class="ov-foot" href="#/athena/incidents">All incidents<${Icon} name="arrow-right" size=${14} /></a>
      </section>`}
    </div>
    <${WaitingOnUs} />
    ${d.team && (d.team.owners.length || d.team.replies.length) && html`<${TeamNow} team=${d.team} where=${where} />`}
    <${Section} id="ov-recent" title="Recent activity" sub=${`Work on the cases you may see${where}, newest first.`}>
      ${d.recent.length ? html`<ol class="card ath-list ov-recent">${d.recent.map((a) => html`<li key=${a.id}><a class="ath-row" href=${`#/athena/inbox/${encodeURIComponent(a.case_id)}`}>
        <span class=${cx('ov-dot', a.tone)} aria-hidden="true"></span>
        <div class="ath-row-main"><span class="ath-row-title">${a.title}</span><span class="ath-row-sub"><span class="ath-ellipsis">${a.case_title}</span></span></div>
        <span class="meta"><${When} at=${a.at} /></span></a></li>`)}</ol>`
        : html`<${Empty} icon="history">Nothing has happened on your cases yet${where}.<//>`}
    <//>`;
}

// Round 10 (owner_sla.queue): "Waiting on us": every waiting ticket in the person's inboxes, least time left first,
// with who has it. Take it / I'm on it / Not me act at once; Athena nudges one person at a time, and this list is
// where everyone sees the rest. Hidden while Athena's SLA is off (`on: false`) or nothing waits.
function WaitingOnUs() {
  const q = useAthena('sla/queue', { poll: true });
  const [busy, setBusy] = useState('');
  const d = q.data;
  if (!d || !d.on || !d.rows.length) return null;
  const press = async (id, verb) => {
    setBusy(`${id}:${verb}`);
    try {
      const out = await ath(`cases/${encodeURIComponent(id)}/sla/${verb}`, { method: 'POST' });
      toast(out.said);
      refresh();
    } catch (e) {
      toast(e.message);
    } finally {
      setBusy('');
    }
  };
  return html`<${Section} id="ov-waiting" title="Waiting on us" sub=${d.words}>
    <ul class="card ath-list ov-waiting">${d.rows.slice(0, 12).map((r) => html`<li key=${r.id} class=${cx('ath-row', 'sla-row', `tone-${r.tone}`)}>
      <div class="ath-row-main">
        <span class="ath-row-title">${r.link ? html`<${CaseLink} link=${r.link} /> ` : ''}${r.title}</span>
        <span class="ath-row-sub"><span>${r.customer}</span>${r.product && html`<span>${r.product}</span>`}<span>${r.severity_words}</span>
          <span class=${cx(r.tone === 'bad' && 'ath-late')}>${r.words} · ${r.left_words}</span>
          <span>${r.holder ? (r.mine ? 'You have it' : `${r.holder_name} ${r.claimed ? 'is on it' : 'owns it'}`) : 'Nobody owns it'}</span>
          ${r.draft_ready && html`<span class="pill ok">Draft ready</span>`}
          ${r.drafting_by && html`<span>${r.drafting_by} is drafting in the helpdesk</span>`}</span>
      </div>
      ${!r.mine && html`<span class="sla-actions">
        <button class="btn btn-sm btn-p" disabled=${!!busy} onClick=${() => press(r.id, 'take')}>Take it</button>
        <button class="btn btn-sm btn-g" disabled=${!!busy} onClick=${() => press(r.id, 'claim')}>I'm on it</button>
        <button class="btn btn-sm btn-g" disabled=${!!busy} onClick=${() => press(r.id, 'pass')}>Not me</button></span>`}
    </li>`)}</ul>
  <//>`;
}

// Round 10 (overview.whos_on_what): who has which waiting customers, oldest wait first and nobody's on top; and who
// replied over the last days, with the median wait they answered and how many were inside the target.
function TeamNow({ team, where }) {
  return html`<${Section} id="ov-team" title="Who's on what" sub=${`Customers waiting now${where}, and replies in the last ${team.days} days.`}>
    <div class="card ov-team">
      <ul class="ath-list ov-owners">${team.owners.length ? team.owners.map((r) => html`<li key=${r.who || 'nobody'} class="ath-row">
        <div class="ath-row-main"><span class="ath-row-title">${r.name}</span><span class="ath-row-sub">${r.waiting} waiting · oldest ${r.oldest_words}</span></div>
        ${!r.who && html`<span class="pill warn">Nobody owns these</span>`}</li>`)
        : html`<li class="ath-row"><span class="ath-row-title">Nobody is waiting on the team</span></li>`}</ul>
      ${team.replies.length > 0 && html`<table class="ov-replies"><thead><tr><th>Replied</th><th>Replies</th><th>Median wait</th><th>Inside target</th></tr></thead>
        <tbody>${team.replies.map((r) => html`<tr key=${r.who}><td>${r.name}</td><td>${r.replies}</td><td>${r.median_words || '—'}</td>
          <td>${r.within_pct == null ? '—' : `${r.within_pct}%`}</td></tr>`)}</tbody></table>`}
    </div>
  <//>`;
}

// Today's quests (goals.quests_for): what to do, from the records. Done comes from the record, not a checkbox.
function Quests({ quests }) {
  const done = quests.filter((q) => q.done).length;
  return html`<section class="card ov-card" aria-labelledby="ov-quests">
    <div class="ov-card-head"><h2 id="ov-quests" class="h2">Today’s quests</h2><span class="meta">${done} of ${quests.length} done</span></div>
    ${quests.length ? html`<ul class="ath-list ov-list ov-quests">${quests.slice(0, 5).map((q) => {
      const href = chatHref(q.href);
      const inner = html`<span class=${cx('ov-check', q.done && 'on')} aria-hidden="true">${q.done && html`<${Icon} name="check" size=${12} />`}</span>
        <div class="ath-row-main"><span class=${cx('ath-row-title', q.done && 'ov-done')}>${q.title}</span>
          <span class="ath-row-sub">${q.meta && html`<span>${q.meta}</span>`}<span class=${cx(q.urgent && 'ath-late')}>${q.due === 'today' ? 'Today' : q.due}</span>
          ${q.points > 0 && html`<span>${q.points} points${q.when ? ` ${q.when}` : ''}</span>`}</span></div>
        <span class="sr">${q.done ? 'Done' : 'Not done yet'}</span>`;
      return html`<li key=${q.id}>${href ? html`<a class="ath-row" href=${href}>${inner}</a>` : html`<div class="ath-row">${inner}</div>`}</li>`;
    })}</ul>` : html`<p class="ov-empty"><${Icon} name="success" size=${16} />No quests today. Athena adds them as work comes in.</p>`}
    <a class="ov-foot" href=${pageHref('/goals')}>Goals and quests<${Icon} name="arrow-right" size=${14} /></a>
  </section>`;
}

// --- Approvals: every draft opens with its text and sources before Approve; nothing is approved in bulk. Check again and
// Dismiss work on a selection or on everything the filter shows; neither sends or approves anything ---
export function Approvals() {
  const route = useStore((s) => s.route);
  const query = route.query || {};
  const scope = useProjectScope();
  const kind = query.kind || '';
  const params = [scope.param, kind && `kind=${encodeURIComponent(kind)}`].filter(Boolean).join('&');
  const list = useAthena(scope.ready ? `approvals${params ? `?${params}` : ''}` : null, { poll: true });
  const d = list.data;
  const inProject = d ? d.kinds.reduce((t, k) => t + k.count, 0) : null;
  usePending(inProject);
  const [opened, setOpened] = useState(query.open ? [query.open] : []);
  const isOpen = (id) => opened.includes(id) || (d?.drafts.length === 1 && !opened.includes(`-${id}`));
  const toggle = (id) => setOpened((o) => (isOpen(id) ? [...o.filter((x) => x !== id), `-${id}`] : [...o.filter((x) => x !== `-${id}`), id]));
  const setKind = (k) => {
    const q = new URLSearchParams(Object.entries({ ...query, kind: k, open: '' }).filter(([, v]) => v)).toString();
    navigate(`#/athena/approvals${q ? `?${q}` : ''}`);
  };
  const where = scope.project ? ` in ${scope.project.name}` : '';
  const [picked, setPicked] = useState([]);
  const shownIds = d ? d.drafts.map((x) => x.id) : [];
  const chosen = picked.filter((x) => shownIds.includes(x));
  const pick = (id, on) => setPicked((o) => (on ? [...o.filter((x) => x !== id), id] : o.filter((x) => x !== id)));
  const done = () => { setPicked([]); list.reload(); };
  return html`
    <${Title} title="Approvals" lead="Nothing reaches a customer until a person approves the exact revision shown. Open a draft to read it and its sources, then decide."
      action=${html`<${ProjectScope} scope=${scope} base="#/athena/approvals" />`} />
    ${!d && list.error ? html`<${Failure} error=${list.error} what="the drafts" onRetry=${list.reload} />` : !d ? html`<${Skeleton} rows=${4} />` : html`
      <${Stale} error=${list.error} />
      ${inProject > 0 && html`<div class="ath-chips" role="group" aria-label="Which drafts">
        <button class=${cx('chip', !kind && 'on')} aria-pressed=${!kind} onClick=${() => setKind('')}>All<span class="meta">${num(inProject)}</span></button>
        ${d.kinds.map((k) => html`<button key=${k.key} class=${cx('chip', kind === k.key && 'on')} aria-pressed=${kind === k.key} onClick=${() => setKind(k.key)}>
          ${k.label}<span class="meta">${num(k.count)}</span></button>`)}</div>`}
      ${d.drafts.length === 0 ? html`<${Empty} icon="success">${kind && inProject ? html`Nothing of that kind waits${where}. <a href="#/athena/approvals" onClick=${(e) => { e.preventDefault(); setKind(''); }}>Show all</a>`
          : `Nothing waits for approval${where}. Athena asks here when it needs a person.`}${!scope.all && scope.projects.length > 1 && d.total > 0 ? html` <a href="#/athena/approvals?project=all">${plural(d.total, 'draft waits', 'drafts wait')} across your products</a>` : ''}<//>`
        : html`${d.can_act && html`<${RecheckBar} count=${d.drafts.length} chosen=${chosen} filter=${{ project: scope.project?.id || '', kind }} onDone=${done} />`}
          <div class="ap-list">${d.drafts.map((x) => html`<${ApprovalItem} key=${x.id} d=${x} open=${isOpen(x.id)} onToggle=${() => toggle(x.id)}
            onChanged=${list.reload} canAct=${d.can_act} picked=${chosen.includes(x.id)} onPick=${(on) => pick(x.id, on)} />`)}</div>`}`}`;
}

// Check again (and redraft) or Dismiss: on the ticked drafts, or else on every draft this filter shows. Dismissing a whole
// filter says how many first, and Athena refuses when the list changed since (it compares the count).
function RecheckBar({ count, chosen, filter, onDone }) {
  const [busy, setBusy] = useState(null);
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState('');
  const [said, setSaid] = useState(null);
  const n = chosen.length || count;
  const what = chosen.length ? plural(n, 'ticked draft', 'ticked drafts') : `all ${plural(n, 'draft', 'drafts')} shown`;
  const target = chosen.length ? { draft_ids: chosen } : { filter, expect: count };
  const run = async (verb, body) => {
    setBusy(verb); setSaid(null);
    try {
      const out = await ath(`approvals/${verb === 'dismiss' ? 'dismiss' : 'check'}`, { method: 'POST', body });
      setSaid({ ok: true, text: out.words });
      setAsking(false); setReason('');
      onDone();
    } catch (e) { setSaid({ ok: false, text: e.message }); }
    setBusy(null);
  };
  const check = (mode) => run(mode, { mode, ...(chosen.length ? { draft_ids: chosen } : { filter }) });
  return html`<div class="ap-bar">
    <div class="ath-actions">
      <button class="btn btn-sm" disabled=${!!busy} onClick=${() => check('check')} title="Withdraws the drafts that no longer apply, with the reason. Nothing is sent.">
        <${Icon} name="history" size=${14} />${busy === 'check' ? 'Checking…' : `Check again (${num(n)})`}</button>
      <button class="btn btn-sm" disabled=${!!busy} onClick=${() => check('redraft')} title="Also asks the AI for a new draft where one was withdrawn and the customer still waits. Budgets apply.">
        ${busy === 'redraft' ? 'Checking…' : 'Check and redraft'}</button>
      <button class="btn btn-sm btn-g" disabled=${!!busy} aria-expanded=${asking} onClick=${() => setAsking(!asking)}><${Icon} name="close" size=${14} />Dismiss ${num(n)}…</button>
    </div>
    ${asking && html`<div class="ath-draft-foot ap-dismiss">
      <label class="sr" for="ap-dismiss-why">Why dismiss ${what}</label>
      <input id="ap-dismiss-why" class="inp ath-grow" placeholder=${`Why dismiss ${what}? Kept on each case with your name`} value=${reason}
        onInput=${(e) => setReason(e.target.value)} onKeyDown=${(e) => { if (e.key === 'Escape') setAsking(false); }} />
      <button class="btn btn-dq" disabled=${!!busy || !reason.trim()} onClick=${() => run('dismiss', { ...target, reason })}>
        ${busy === 'dismiss' ? 'Dismissing…' : `Dismiss ${plural(n, 'draft', 'drafts')}`}</button>
      <button class="btn btn-g" onClick=${() => setAsking(false)}>Cancel</button></div>`}
    ${said && html`<div class=${cx('nt ath-inline', said.ok ? 'info' : 'err')} role=${said.ok ? 'status' : 'alert'}><${Icon} name=${said.ok ? 'success' : 'error'} />
      <div class="ath-grow"><p>${said.text}</p></div></div>`}
  </div>`;
}

const DRAFT_ICON = { reply: 'chat', followup: 'history', ack: 'chat', community_reply: 'globe', dev_issue: 'branch', dev_issue_comment: 'branch',
  action: 'tool', notice: 'megaphone', resolution: 'success', info_request: 'chat' };

function ApprovalItem({ d, open, onToggle, onChanged, canAct, picked, onPick }) {
  const id = `ap-${d.id}`;
  const [checking, setChecking] = useState(false);
  const [said, setSaid] = useState(null);
  const checkOne = async () => {
    setChecking(true); setSaid(null);
    try {
      const out = await ath('approvals/check', { method: 'POST', body: { mode: 'check', draft_ids: [d.id] } });
      setSaid({ ok: true, text: out.words });
      onChanged?.();
    } catch (e) { setSaid({ ok: false, text: e.message }); }
    setChecking(false);
  };
  return html`<article class=${cx('card ap-item', open && 'open', canAct && 'pickable')} aria-labelledby=${`${id}-t`}>
    ${canAct && html`<label class="ap-pick"><input type="checkbox" checked=${picked} onChange=${(e) => onPick(e.target.checked)} /><span class="sr">Tick ${d.title}</span></label>`}
    <button class="ap-head" aria-expanded=${open} aria-controls=${id} onClick=${onToggle}>
      <span class="ib-tile"><${Icon} name=${DRAFT_ICON[d.kind] || 'file-text'} size=${16} /></span>
      <span class="ap-main">
        <span id=${`${id}-t`} class="ap-title">${d.title}</span>
        <span class="ath-row-sub">${d.case_title && html`<span class="ath-ellipsis ap-case">${d.case_title}</span>`}${d.project && html`<span>${d.project.name}</span>`}
          <span>by ${d.created_by}${d.investigation ? '’s agent, outside Athena' : ''}</span>
          ${d.checked && html`<span>Checked <${When} at=${d.checked.at} /></span>`}</span>
      </span>
      <span class="ap-side">
        <${LevelWords} level=${d.level} words=${d.level_words} />
        <span class=${cx('ib-wait', d.waiting_tone)}><${Icon} name="waiting" size=${13} />Waiting ${d.waiting_words}</span>
        <${Icon} name="chevron-down" size=${16} class="chev" />
      </span>
    </button>
    ${open && html`<div id=${id} class="ap-body">
      ${d.case_id && html`<div class="ath-line ath-case-line"><a class="ath-case-link ap-open-case" href=${`#/athena/inbox/${encodeURIComponent(d.case_id)}`}>
        <${Icon} name="chat" size=${14} /><span class="ath-ellipsis">Open the case: ${d.case_title || 'Untitled case'}</span><span class="tn">${d.case_id}</span></a><${CaseLink} link=${d.case_link} /></div>`}
      ${canAct && html`<div class="ath-line ap-check"><button class="btn btn-sm" disabled=${checking} onClick=${checkOne}><${Icon} name="history" size=${14} />
        ${checking ? 'Checking…' : 'Check again'}</button><span class="meta">${d.checked ? html`Last checked <${When} at=${d.checked.at} />, still applies.` : 'Withdraws it if the case moved on. Nothing is sent.'}</span></div>`}
      ${said && html`<div class=${cx('nt ath-inline', said.ok ? 'info' : 'err')} role=${said.ok ? 'status' : 'alert'}><${Icon} name=${said.ok ? 'success' : 'error'} /><div><p>${said.text}</p></div></div>`}
      <${DraftCard} draft=${d} head=${false} withCase=${false} onChanged=${onChanged} />
    </div>`}
  </article>`;
}

// --- Usage: this month's model use and budget, the models, runs by window, connectors and the approval policy ---
export function UsageStatus() {
  const route = useStore((s) => s.route);
  const days = route.query?.days === '30' ? 30 : 7;
  const status = useAthena('status');
  const usage = useAthena(`usage?days=${days}`);
  const month = useAthena('usage/month', { poll: true });
  const s = status.data, u = usage.data, m = month.data;
  const pick = (dd) => navigate(dd === 7 ? '#/athena/usage' : `#/athena/usage?days=${dd}`);
  return html`
    <${Title} title="Usage" lead=${s?.organization ? `What Athena’s models did for ${s.organization}, and the rules Athena works by.` : 'What Athena’s models did, and the rules Athena works by.'} />
    ${month.error && !m ? html`<div class="nt err" role="alert"><${Icon} name="error" /><div class="ath-grow"><b>Couldn’t load this month’s usage</b><p>${month.error.message}</p></div>
        <button class="btn btn-sm" onClick=${month.reload}>Try again</button></div>`
      : !m ? html`<div class="ov-grid two">${[0, 1].map((i) => html`<${Skeleton} key=${i} rows=${3} />`)}</div>` : html`<${ThisMonth} m=${m} />`}
    ${status.error && !s ? html`<${Failure} error=${status.error} what="Athena’s status" onRetry=${status.reload} />` : !s ? html`<${Skeleton} />` : html`
      <${Stale} error=${status.error} />
      <${Section} id="us-models" title="Models" sub="The default model answers unless a run asks for another.">
        ${s.model && html`<div class=${cx('nt', s.model.available ? 'ok' : 'warn')} role="status"><${Icon} name=${s.model.available ? 'success' : 'unverified'} />
          <div><b>${s.model.label || s.model.id} is ${s.model.available ? 'available' : 'unavailable'}</b>
          <p>${[s.model.provider, s.model.name].filter(Boolean).join(' · ')}${s.model.reason ? ` · ${s.model.reason}` : ''}</p></div></div>`}
        ${s.models?.length > 0 && html`<div class="card ath-tablewrap"><table class="tbl ath-models">
          <thead><tr><th scope="col">Model</th><th scope="col">Provider</th><th scope="col">Available</th><th scope="col">Why</th></tr></thead>
          <tbody>${s.models.map((x) => html`<tr key=${x.id}>
            <td><span class="ath-line"><span>${x.label || x.id}</span>${x.default && html`<span class="pill ac">Default</span>`}</span><div class="ath-cell-sub mono">${x.name || x.id}</div></td>
            <td>${x.provider || '—'}</td>
            <td><${Pill} value=${x.available ? 'Available' : 'Unavailable'} tone=${x.available ? 'ok' : 'bad'} /></td>
            <td class="ath-cell-wrap">${x.reason || '—'}</td></tr>`)}</tbody></table></div>`}
      <//>`}
    <${Section} id="us-usage" title="Runs and tokens" sub=${`Agent runs over the last ${days} days, by model, by what started them, and by day.`}
      action=${html`<div class="seg" role="radiogroup" aria-label="Window">${[7, 30].map((x) => html`<button key=${x} role="radio" aria-checked=${x === days}
        class=${x === days ? 'on' : ''} onClick=${() => pick(x)}>${x} days</button>`)}</div>`}>
      ${usage.error && !u ? html`<div class="nt err" role="alert"><${Icon} name="error" /><div class="ath-grow"><b>Couldn’t load the usage</b><p>${usage.error.message}</p></div>
          <button class="btn btn-sm" onClick=${usage.reload}>Try again</button></div>`
        : !u ? html`<${Skeleton} rows=${2} />` : html`
        <div class="ath-tiles four">
          <${Tile} name="Runs" value=${num(u.total?.runs)} />
          <${Tile} name="Errors" value=${num(u.total?.errors)} tone=${u.total?.errors > 0 && 'warn'} />
          <${Tile} name="Input tokens" value=${short(u.total?.input_tokens)} sub=${num(u.total?.input_tokens)} />
          <${Tile} name="Output tokens" value=${short(u.total?.output_tokens)} sub=${num(u.total?.output_tokens)} />
        </div>
        <${UsageTable} caption="By model" first="Model" rows=${u.by_model} name=${(r) => r.model} errors />
        <${UsageTable} caption="By what started them" first="Started by" rows=${u.by_origin} name=${(r) => ORIGINS[r.origin] || label(r.origin)} />
        <${UsageTable} caption="Per day" first="Day" rows=${[...(u.daily || [])].reverse()} name=${(r) => day(r.date)} />`}
    <//>
    ${s && html`
      <${Section} id="us-connectors" title="Connectors" sub="Where Athena reads signals and sends what reviewers approve.">
        ${s.connectors?.length ? html`<div class="card ath-list">${s.connectors.map((c) => html`<div class="ath-row" key=${c.name}>
          <div class="ath-row-main"><div class="ath-line"><span class="ath-row-title">${c.name}</span><span class="badge">${label(c.type)}</span></div>
            ${c.capabilities?.length > 0 && html`<div class="ath-row-sub">${c.capabilities.map((cap) => html`<span key=${cap}>${CAPS[cap] || label(cap)}</span>`)}</div>`}</div></div>`)}</div>`
          : html`<${Empty} icon="plug">No connectors are set up.<//>`}
      <//>
      <${Section} id="us-policy" title="Policy" sub="Autonomy levels are enforced in Athena’s code, not in its prompts.">
        <div class="card ath-pad"><div class="kv-list">
          <div><span>Needs a reviewer from</span><span>${s.policy?.human_approval_from != null ? `Level ${s.policy.human_approval_from}` : '—'}</span></div>
          <div><span>Runs on its own up to</span><span>${s.policy?.auto_allowed_up_to != null ? `Level ${s.policy.auto_allowed_up_to}` : '—'}</span></div>
          <div><span>Acknowledges new cases itself</span><span>${s.policy?.auto_acknowledge == null ? '—' : s.policy.auto_acknowledge ? 'Yes' : 'No'}</span></div>
          <div><span>Proactive cycle</span><span>${every(s.proactive?.interval_seconds)}</span></div>
          <div><span>You approve up to</span><span>${s.reviewer?.max_level != null ? `Level ${s.reviewer.max_level}` : '—'}</span></div>
        </div></div>
      <//>`}`;
}

const ORIGINS = { proactive: 'Athena on its own', acp: 'Chat', cli: 'Command line', voice: 'Voice', mcp: 'Your own Claude (MCP)' };
const CAPS = { webhook: 'Takes webhooks', deliver: 'Sends replies', notify: 'Notifies the team', poll: 'Checks for new messages', fetch: 'Reads pages' };

// This month (UTC): the tokens against the background budget, and tokens per day.
function ThisMonth({ m }) {
  const u = m.usage, b = m.background;
  const budget = b.on ? b.token_budget : null;
  const series = m.days.map((x) => ({ ...x, label: day(x.date), short: String(x.day), value: x.tokens, current: true, today: x.day === m.days.length }));
  return html`<${Section} id="us-month" title="This month" sub=${`${m.month_label} so far, UTC. Every model run counts: chat, proactive work and your own Claude.`}>
    <div class="ov-grid two">
      <section class="card ov-card us-card" aria-labelledby="us-month-h">
        <div class="ov-card-head"><h3 id="us-month-h" class="h2">Model usage</h3>${b.on && html`<span class="pill">${b.mode_label}</span>`}</div>
        <div class="us-total"><b>${num(u.tokens)}</b><span>${budget ? `of ${num(budget)} tokens` : 'tokens'}</span></div>
        ${b.on && b.used != null ? html`<${Meter} used=${b.used} label="Budget used this month" />
            <p class="us-note">${Math.round(b.used * 100)}% of the budget${b.usd_budget ? ` (the larger of tokens and $${b.usd_budget.toLocaleString()})` : ''}. The team hears at 80% and at 100%${b.pause_when_over ? '; over it, background work waits for people' : ''}.</p>`
          : html`<${Meter} used=${0} label="No budget set" /><p class="us-note">${b.on ? 'No monthly budget. ' : ''}${b.can_change
              ? html`Set one with “Org key + budget” in <a href=${pageHref('/settings/background')}>Background work</a>.` : 'An Admin can set a monthly budget in Settings.'}</p>`}
        <dl class="us-stats">
          <div><dt>Runs</dt><dd>${num(u.runs)}</dd></div>
          <div><dt>Errors</dt><dd class=${cx(u.errors > 0 && 'warn')}>${num(u.errors)}</dd></div>
          <div><dt>Input</dt><dd>${short(u.input_tokens)}</dd></div>
          <div><dt>Output</dt><dd>${short(u.output_tokens)}</dd></div>
        </dl>
        <p class="us-note">${u.usd != null ? `About $${u.usd.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} at the prices set in Background work.` : 'No prices are set, so no cost is shown.'}</p>
      </section>
      <section class="card ov-card us-card" aria-labelledby="us-days-h">
        <div class="ov-card-head"><h3 id="us-days-h" class="h2">Tokens per day</h3><span class="meta">${plural(u.runs, 'run', 'runs')}${m.by_model.length > 1 ? ` · ${m.by_model.length} models` : ''}</span></div>
        <${Columns} series=${series} title=${`Tokens per day, ${m.month_label}`} noun=${['token', 'tokens']} height=${120}
          tip=${(x, v) => `${x.label}: ${num(v)} tokens in ${x.runs} run${x.runs === 1 ? '' : 's'}`} empty="No model runs yet this month" />
        <p class="us-note">${m.peak ? `Busiest day: ${num(m.peak)} tokens.` : 'Usage shows here once Athena has worked a case or answered in chat.'}</p>
        ${b.on && html`<p class="us-note us-mode"><b>Background work:</b> ${b.mode_words}${b.can_change ? html` <a href=${pageHref('/settings/background')}>Change</a>` : ''}</p>`}
      </section>
    </div>
  <//>`;
}

function Tile({ name, value, sub, href, tone }) {
  const inner = html`<span class="ath-tile-l">${name}</span><span class=${cx('ath-tile-v', tone)}>${value}</span>${sub && html`<span class="ath-tile-s">${sub}</span>`}`;
  return href ? html`<a class="card ath-tile" href=${href}>${inner}</a>` : html`<div class="card ath-tile">${inner}</div>`;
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
