// The chat's home with Athena: the person's day around the composer, for every role. Right under the composer, tiny
// overview tiles (approvals waiting, cases and incidents that need them, follow-ups due, new tickets, live chats and
// queries today, quests left), each a link into the Athena tab or a question for Athena; below the starters, "What
// needs you" (most urgent first, each with a one-line reason and Ask Athena); then a compact "Finish setting up"
// (Admins) or "Finish your setup" (everyone else, while their own steps are open). Everything comes from Athena's
// GET /api/me/morning (its `glance`, `needs_you` and `my_setup`): numbers are never guessed, and a part Athena doesn't
// answer is left out. It follows the sidebar's project, reloads every minute and when a chat reply finishes.
// Athena-specific (this fork).
import { html, useState, useEffect, useRef, store, useStore, cx, local } from './lib.js';
import { Icon } from './icons.js';
import { ath, label } from './athena-kit.js';
import { useSetup, counts, startSetupChat, stepHref } from './athena-setup.js';
import { pageHref } from './athena-embed.js';
import { isAdmin, athenaAgent, startAthenaChat, itemLink, ProjectLogo, Meetings, AutoSend } from './athena-home.js';

const EVERY = 60000;
const REFRESH = 'awl:athena-refresh';

// --- live data: every minute while the page is visible, when it is shown again, and when a chat reply finishes ---

// Call `fn` shortly after any chat stops running (a reply here, or one the chat list says has finished elsewhere).
export function onReplyFinished(fn, delay = 1500) {
  const running = (s) => new Set([
    ...Object.entries(s.live || {}).filter(([, l]) => l?.running).map(([id]) => id),
    ...(s.chats || []).filter((c) => c.running).map((c) => c.id)]);
  let was = running(store.get());
  let timer = 0;
  const stop = store.subscribe((s) => {
    const now = running(s);
    const ended = [...was].some((id) => !now.has(id));
    was = now;
    if (ended) { clearTimeout(timer); timer = setTimeout(fn, delay); }
  });
  return () => { clearTimeout(timer); stop(); };
}

// One Athena path, kept fresh. A failed reload keeps what is on screen. A new path keeps the old answer until the new
// one arrives, so switching projects doesn't flash empty tiles.
export function useLive(path, every = EVERY) {
  const [state, setState] = useState({ data: null, error: null, path: null });
  const run = useRef(null);
  useEffect(() => {
    if (!path) { setState({ data: null, error: null, path: null }); return undefined; }
    let alive = true, latest = 0;
    const load = async () => {
      const mine = ++latest;
      try {
        const data = await ath(path);
        if (alive && mine === latest) setState({ data, error: null, path });
      } catch (e) {
        if (alive && mine === latest && e.status !== 401) setState((s) => ({ ...s, error: e }));
      }
    };
    run.current = load;
    load();
    const timer = setInterval(() => { if (!document.hidden) load(); }, every);
    const shown = () => { if (!document.hidden) load(); };
    document.addEventListener('visibilitychange', shown);
    window.addEventListener(REFRESH, load);
    const stop = onReplyFinished(load);
    return () => {
      alive = false;
      clearInterval(timer);
      document.removeEventListener('visibilitychange', shown);
      window.removeEventListener(REFRESH, load);
      stop();
    };
  }, [path, every]);
  return { ...state, reload: () => run.current?.() };
}

// --- where things open ---

// A console address (a notification's or a needs-you item's href) as a place in the Athena tab: its own view when
// the tab has one, else the console page framed in the tab (pageHref).
export function athenaRoute(href) {
  const text = String(href || '');
  if (text.startsWith('#/')) return text;
  if (!text.startsWith('/')) return null;
  const [path, fragment = ''] = text.split('#');
  const [base, query = ''] = path.split('?');
  const q = query ? `?${query}` : '';
  let m;
  if ((m = base.match(/^\/cases\/([\w-]+)$/))) return `#/athena/inbox/${m[1]}`;
  if ((m = base.match(/^\/incidents\/([\w-]+)$/))) return `#/athena/incidents/${m[1]}`;
  if (/^\/drafts\/[\w-]+$/.test(base) || base === '/approvals') return '#/athena/approvals';
  if (base === '/inbox' && fragment === 'incidents') return '#/athena/incidents';
  if (base === '/inbox' || base === '/cases') return `#/athena/inbox${q}`;
  if (base === '/knowledge') return `#/athena/knowledge${q}`;
  if (base === '/' || base === '/overview') return '#/athena/overview';
  return pageHref(text);
}

// --- asking Athena about something ---

const clip = (text, n = 70) => { const s = String(text || '').trim(); return s.length > n ? `${s.slice(0, n - 1)}…` : s; };

// A good first message about one needs-you item. Athena reads the ids; nothing is approved or sent from a chat on its own.
export function askAbout(item) {
  const title = clip(item?.title, 90);
  switch (item?.kind) {
    case 'draft': case 'approval':
      return `Walk me through draft ${item.id}${item.case_id ? ` on case ${item.case_id}` : ''}: what it says, the sources it cites, and anything I should check before I approve it. Don’t approve it for me.`;
    case 'case':
      return `Help me with case ${item.id} (“${title}”): what the customer needs, what has been tried, and a reply I can review before it goes out.`;
    case 'incident':
      return `Brief me on incident ${item.id} (“${title}”): what’s affected, which cases are linked, and what we should tell customers.`;
    case 'knowledge':
      return 'Show me the proposed knowledge entries waiting to be verified, each with its source, so I can verify or reject them.';
    default:
      return `Tell me about “${title}” and what I should do next.`;
  }
}

const ask = (text, project, title) => startAthenaChat(text, { project, title: title ? clip(title, 60) : undefined });

// --- the home's sections ---

const SCOPE_KEY = 'athenaHomeScope';

export function AthenaHomeSections({ project, temporary, starters }) {
  const { products, current, admin, agent } = useStore((s) => ({ products: s.athenaProjects, current: s.athenaProject,
    admin: isAdmin(s.athenaUser), agent: !!athenaAgent(s.config) }));
  const [scope, setScopeState] = useState(() => local.get(SCOPE_KEY, 'project'));
  const setScope = (next) => { setScopeState(next); local.set(SCOPE_KEY, next); };
  const several = (products?.length || 0) > 1;
  const product = several && scope !== 'all' ? products.find((p) => p.id === current) || null : null;
  const morning = useLive(temporary ? null : product ? `me/morning?project=${encodeURIComponent(product.id)}` : 'me/morning');
  const m = morning.data && typeof morning.data === 'object' && !Array.isArray(morning.data) ? morning.data : null;
  // The person's own Claude Code or Codex (Athena's GET /api/me/ai): an older Athena without it leaves this out.
  const ai = useLive(temporary ? null : 'me/ai', EVERY * 5).data;
  const noAi = !!ai && Array.isArray(ai.allowed) && ai.allowed.length > 0 && Array.isArray(ai.connected) && ai.connected.length === 0;
  const aiInMySetup = !admin && (m?.my_setup?.steps || []).some((st) => st.key === 'claude' && !st.state);
  // Round 5: their own FreeScout (the morning's `my_freescout`, null when the team hasn't set it up): missing, or needing
  // attention, and not already an open step of "Finish your setup".
  const fs = m?.my_freescout && typeof m.my_freescout === 'object' ? m.my_freescout : null;
  const mySetupShown = !admin && (m?.my_setup?.steps || []).length > 0 && m.my_setup.left > 0;
  const fsInMySetup = !admin && (m?.my_setup?.steps || []).some((st) => st.key === 'freescout' && (!st.state || mySetupShown));
  const fsRow = fs && !fsInMySetup && ['none', 'problem', 'missing'].includes(fs.state) ? fs : null;
  useEffect(() => {
    if (!m) return;
    store.set({ athenaMorning: m });
    const all = Number.isFinite(m.needs_you_all) ? m.needs_you_all : Array.isArray(m.needs_you) ? m.needs_you.length : null;
    if (all != null) store.set({ athenaNeeds: all });
  }, [m]);
  useEffect(() => () => store.set({ athenaMorning: null }), []);
  if (temporary) return starters || null;
  const loading = !m && !morning.error;
  return html`<div class="today-strip">
      ${m?.glance ? html`<${Glance} g=${m.glance} project=${project} agent=${agent} />`
        : loading ? html`<div class="glance" aria-busy="true" aria-label="Loading your day">${Array.from({ length: 8 }, (_, i) => html`<span key=${i} class="glance-tile skel"></span>`)}</div>` : null}
      ${starters}
    </div>
    ${m && html`<${NeedsYou} m=${m} project=${project} agent=${agent} product=${product} several=${several} scope=${scope} onScope=${setScope} />`}
    ${admin ? html`<${AdminSetup} agent=${agent} />` : m?.my_setup && html`<${MySetup} setup=${m.my_setup} project=${project} agent=${agent} fs=${fs} />`}
    ${((noAi && !aiInMySetup) || fsRow) && html`<${ConnectMine} ai=${noAi && !aiInMySetup} fs=${fsRow} />`}
    ${m?.meetings?.length > 0 && html`<${Meetings} meetings=${m.meetings} />`}
    ${!admin && m?.auto_send && html`<${AutoSend} auto=${m.auto_send} projects=${m.projects || []} onSaved=${morning.reload} />`}`;
}

// --- the tiles ---

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
const NEW_WORDS = { ticket: 'Tickets', live_chat: 'Live chats', query: 'Queries' };

function tilesOf(g) {
  const newToday = Object.fromEntries((g.new_today || []).map((k) => [k.kind, k]));
  const fresh = (kind) => {
    const k = newToday[kind] || { count: 0, slug: '' };
    return { key: kind, name: NEW_WORDS[kind], n: k.count, sub: 'New today', href: `#/athena/inbox?kind=${k.slug || kind}` };
  };
  const a = g.approvals || {}, c = g.cases || {}, i = g.incidents || {}, f = g.followups || {}, q = g.quests || {};
  return [
    { key: 'approvals', name: 'Approvals', n: a.count || 0, href: '#/athena/approvals', tone: a.count > 0 && 'ac',
      sub: a.count > 0 ? (a.oldest_words && a.oldest_words !== 'under a minute' ? `Longest wait ${a.oldest_words}` : 'Waiting for you') : 'None waiting' },
    { key: 'cases', name: 'Cases', n: c.count || 0, href: '#/athena/inbox?attention=1', tone: c.overdue > 0 ? 'bad' : c.count > 0 && 'warn',
      sub: c.overdue > 0 ? `${c.overdue} past first-response SLA` : c.count > 0 ? 'Need your words' : 'None need you' },
    { key: 'incidents', name: 'Incidents', n: i.count || 0, href: '#/athena/incidents', tone: i.count > 0 && (i.outages > 0 ? 'bad' : 'warn'),
      sub: i.outages > 0 ? plural(i.outages, 'outage', 'outages') : i.count > 0 ? 'Open now' : 'None open' },
    { key: 'followups', name: 'Follow-ups', n: f.count || 0, tone: f.overdue > 0 && 'warn',
      sub: f.overdue > 0 ? `${f.overdue} overdue` : 'Due in 24 hours',
      ask: 'Which follow-ups are due in the next 24 hours, and which are overdue? List each with its case, and tell me which ones need me.' },
    fresh('ticket'), fresh('live_chat'), fresh('query'),
    { key: 'quests', name: 'Quests', n: q.left || 0, href: pageHref('/goals'),
      sub: q.total > 0 ? `Left of ${q.total} today` : 'None today' },
  ];
}

function Glance({ g, project, agent }) {
  const tiles = tilesOf(g);
  return html`<nav class="glance" aria-label="Your day at a glance">${tiles.map((t) => {
    const inner = html`<span class="glance-l">${t.name}</span>
      <span class=${cx('glance-n', t.tone)}>${Number(t.n).toLocaleString()}</span>
      <span class="glance-s">${t.sub}</span>`;
    const what = `${t.name}: ${t.n}. ${t.sub}`;
    if (t.href) return html`<a key=${t.key} class="glance-tile" href=${t.href} aria-label=${what}>${inner}</a>`;
    if (t.ask && agent) {
      return html`<button key=${t.key} class="glance-tile" aria-label=${`${what}. Ask Athena`} title="Ask Athena"
        onClick=${() => ask(t.ask, project, t.name)}>${inner}<${Icon} name="chat" size=${12} class="glance-ask" /></button>`;
    }
    return html`<div key=${t.key} class="glance-tile" aria-label=${what}>${inner}</div>`;
  })}</nav>`;
}

// --- what needs you, most urgent first ---

const SHOWN = 5;
const minutes = (m) => (m >= 60 ? `${Math.floor(m / 60)} h${m % 60 ? ` ${Math.round(m % 60)} min` : ''}` : `${Math.round(m)} min`);
const KIND_WORDS = { case: 'Case', draft: 'Draft', incident: 'Incident', approval: 'Approval', knowledge: 'Knowledge' };

function NeedsYou({ m, project, agent, product, several, scope, onScope }) {
  const items = Array.isArray(m.needs_you) ? m.needs_you : [];
  const total = Number.isFinite(m.needs_you_total) ? m.needs_you_total : items.length;
  const elsewhere = product && Number.isFinite(m.needs_you_all) ? Math.max(0, m.needs_you_all - total) : 0;
  const shown = items.slice(0, SHOWN);
  const est = Number(m.est_minutes) || 0;
  const projects = Object.fromEntries((m.projects || []).map((p) => [String(p.id), p]));
  const done = Array.isArray(m.already_done) ? m.already_done : [];
  return html`<section class="needs" aria-labelledby="needs-h">
    <div class="today-head">
      <span class="ath-line"><h2 id="needs-h">What needs you</h2>${total > 0 && html`<span class="ncount">${total}</span>`}
        ${est > 0 && html`<span class="m">about ${minutes(est)}</span>`}</span>
      ${several && html`<div class="seg today-scope" role="radiogroup" aria-label="Show work from">
        ${[['project', product?.name || 'This project'], ['all', 'All projects']].map(([id, name]) => html`<button key=${id} role="radio"
          aria-checked=${String((scope === 'all' ? 'all' : 'project') === id)} class=${(scope === 'all' ? 'all' : 'project') === id ? 'on' : ''}
          onClick=${() => onScope(id)}>${name}</button>`)}</div>`}
    </div>
    ${shown.length === 0 ? html`<div class="card needs-empty"><${Icon} name="success" size=${18} />
        <span>${product ? `Nothing needs you on ${product.name} right now.` : 'Nothing needs you right now.'} Athena tells you here when something does.</span></div>`
      : html`<ol class="card needs-list">${shown.map((item, i) => {
        const link = itemLink(item);
        const p = !product && several ? projects[String(item.product_id)] : null;
        const main = html`<span class=${cx('num', i === 0 && 'first')}>${i + 1}</span>
          <span class="body"><span class="t">${item.title || KIND_WORDS[item.kind] || 'Something needs you'}</span>
            <span class="s">${item.timer && html`<span class=${cx('pill', item.tone || 'ac')}>${item.timer}</span>`}
              ${p && html`<span class="proj"><${ProjectLogo} project=${p} size=${16} />${p.name}</span>`}
              <span class="why">${item.why || ''}</span></span></span>`;
        return html`<li key=${`${item.kind}:${item.id}:${i}`}>
          ${link ? html`<a class="needs-main" href=${link.href} target=${link.external ? '_blank' : undefined} rel=${link.external ? 'noopener' : undefined}>${main}</a>`
            : html`<div class="needs-main">${main}</div>`}
          ${agent && html`<button class="btn btn-g btn-sm needs-ask" aria-label=${`Ask Athena about ${item.title || 'this'}`}
            onClick=${() => ask(askAbout(item), project, item.title)}><${Icon} name="chat" size=${14} /><span>Ask Athena</span></button>`}
        </li>`;
      })}</ol>`}
    ${(total > shown.length || elsewhere > 0) && html`<p class="needs-more">
      ${total > shown.length && html`<a href="#/athena/inbox?attention=1">${plural(total - shown.length, 'more thing', 'more things')} in the Inbox</a>`}
      ${total > shown.length && elsewhere > 0 && html`<span aria-hidden="true"> · </span>`}
      ${elsewhere > 0 && html`<button class="linkish" onClick=${() => onScope('all')}>${plural(elsewhere, 'more needs', 'more need')} you in other projects</button>`}
    </p>`}
    ${done.length > 0 && html`<p class="needs-done"><${Icon} name="success" size=${14} />
      <span><b>Athena already did${m.since_label ? `, ${m.since_label[0].toLowerCase()}${m.since_label.slice(1)}` : ''}:</b>${' '}${done.slice(0, 4).map((d) => d.title).join(' · ')}${done.length > 4 ? ` · and ${done.length - 4} more` : ''}</span></p>`}
  </section>`;
}

// --- setup: compact ---

function AdminSetup({ agent }) {
  const setup = useSetup({ poll: true });
  const s = setup.data;
  if (!s || s.complete) return null;
  const c = counts(s.steps);
  const next = s.steps.find((st) => st.id === s.next) || s.steps.find((st) => !st.state);
  const left = s.steps.filter((st) => !st.state).map((st) => (st.label || label(st.id)).toLowerCase());
  const text = `Finish setup: ${left.join(', ')}. Test each connection first, propose the settings, and wait for my approval before changing anything.`;
  return html`<section class="card setup-mini" aria-labelledby="setup-mini-h">
    <div class="setup-mini-top">
      <span class="ico ac"><${Icon} name="list" size=${16} /></span>
      <div class="setup-mini-t">
        <div class="ath-line ath-wrap"><h2 id="setup-mini-h">Finish setting up</h2><span class="badge">Admins</span></div>
        <p>${c.done} of ${c.total} done${c.skipped ? `, ${c.skipped} skipped` : ''}${next ? html` · Next: <a href=${stepHref(next)}>${next.label || label(next.id)}</a>` : ''}</p>
      </div>
      <div class="setup-mini-acts">
        ${agent && left.length > 0 && html`<button class="btn btn-sm" onClick=${() => startSetupChat(text)}><${Icon} name="chat" size=${14} />Do it in chat</button>`}
        <a class="btn btn-g btn-sm" href="#/athena/setup">Open setup</a>
      </div>
    </div>
    <div class="setup-bar" aria-hidden="true">${s.steps.map((st, i) => html`<span key=${i}
      class=${st.state === 'done' ? 'done' : st.state === 'skipped' ? 'skipped' : ''}></span>`)}</div>
  </section>`;
}

// A person's own steps after their password (the console's /welcome), each doable by chatting with Athena or on its page.
// Connect your AI (`claude`) and Connect your FreeScout (`freescout`) are page-only: a token or a sign-in never goes
// through a chat.
const MY_STEP_ASK = {
  crisp: 'Help me finish my Crisp setup: which of my Crisp inboxes are mine and which Crisp operator I am. Check it against Crisp, and save it only when I confirm.',
  hours: 'Set my working hours: ask me which days I work (any of the seven), the hours on each (a split shift is fine), where I work each day, and my time zone, then save them to my profile when I confirm.',
  slack: 'Help me link my Slack account to Athena, so my briefings and nudges come as Slack DMs.',
};
const STATE_WORDS = { done: 'Done', skipped: 'Skipped' };

// Round 4 and 5: connect your own Claude Code or Codex, and your own FreeScout, for anyone missing them whose "Finish your
// setup" doesn't already list them (Admins, and people who finished or skipped their other steps). Both are on Your
// accounts (/account/ai): a token, a password or a cookie never goes through a chat.
const FS_SUB = { none: 'Your own FreeScout account, so Athena works it as you', problem: 'Your sign-in doesn’t work any more' };
function ConnectMine({ ai, fs }) {
  const rows = [
    ai && { key: 'ai', n: 'Connect your AI', s: 'Claude Code or Codex, your own plan', todo: true },
    fs && { key: 'fs', n: fs.state === 'none' ? 'Connect your FreeScout' : 'Check your FreeScout',
      s: FS_SUB[fs.state] || fs.access_words || fs.words || '', todo: fs.state === 'none' },
  ].filter(Boolean);
  const lede = ai && fs ? 'Your own AI and your own FreeScout: each works only as you, in your chats.'
    : ai ? 'Chat with Athena on your own Claude or ChatGPT plan. It runs only your chats; background work stays on the team’s AI.'
      : 'Athena checks your FreeScout account sees your projects’ mailboxes, and works FreeScout as you in your chats.';
  return html`<section class="card setup-mine" aria-labelledby="setup-ai-h">
    <div class="setup-mini-top">
      <span class="ico ac"><${Icon} name=${ai ? 'sparkle' : 'person'} size=${16} /></span>
      <div class="setup-mini-t"><h2 id="setup-ai-h">Finish your setup</h2><p>${lede}</p></div>
    </div>
    <ul class="setup-steps" style="grid-template-columns: 1fr">${rows.map((r, i) => html`<li key=${r.key} class=${cx(i === 0 && 'next')}>
      <span class=${cx('st-mark', r.todo ? 'todo' : 'skipped')} style="width: 20px; height: 20px" aria-label=${r.todo ? 'To do' : 'Needs attention'}>${r.todo ? null : html`<${Icon} name="arrow-right" size=${12} />`}</span>
      <span class="t"><span class="n">${r.n}</span><span class="s">${r.s}</span></span>
      <span class="acts"><a class="btn btn-sm" href=${pageHref('/account/ai')} aria-label=${`Open ${r.n}`}>Open</a></span>
    </li>`)}</ul>
  </section>`;
}

function MySetup({ setup, project, agent, fs }) {
  const steps = Array.isArray(setup?.steps) ? setup.steps : [];
  if (!steps.length || !(setup.left > 0)) return null;
  const fsAttention = !!fs && ['problem', 'missing'].includes(fs.state);
  const done = steps.filter((st) => st.state === 'done' && !(st.key === 'freescout' && fsAttention)).length;
  return html`<section class="card setup-mine" aria-labelledby="setup-mine-h">
    <div class="setup-mini-top">
      <span class="ico ac"><${Icon} name="person" size=${16} /></span>
      <div class="setup-mini-t"><h2 id="setup-mine-h">Finish your setup</h2>
        <p>${done} of ${steps.length} done. Each step takes a minute, here in chat or on its page. Skipped steps stay open for later.</p></div>
    </div>
    <ul class="setup-steps">${steps.map((st) => {
      // Their FreeScout is connected but can't see a project's mailbox, or its sign-in stopped working: say so here.
      const attention = st.key === 'freescout' && st.state === 'done' && fsAttention;
      if (attention) st = { ...st, state: '', sub: fs.access_words || fs.words || st.sub, attention: true };
      const open = !st.state;
      const page = pageHref(st.key === 'claude' || st.key === 'freescout' ? '/account/ai' : st.href || `/welcome/${st.key}`);
      return html`<li key=${st.key} class=${cx(open && st.key === setup.next && 'next')}>
        <span class=${cx('st-mark', st.state === 'done' ? 'ok' : st.state === 'skipped' || st.attention ? 'skipped' : 'todo')} style="width: 20px; height: 20px"
          aria-label=${st.attention ? 'Needs attention' : STATE_WORDS[st.state] || 'To do'}>${st.state === 'done' ? html`<${Icon} name="check" size=${12} />` : st.state === 'skipped' || st.attention ? html`<${Icon} name="arrow-right" size=${12} />` : null}</span>
        <span class="t"><span class="n">${st.title}</span><span class="s">${STATE_WORDS[st.state] ? `${STATE_WORDS[st.state]} · ${st.sub}` : st.sub}</span></span>
        <span class="acts">
          ${open && agent && MY_STEP_ASK[st.key] && html`<button class="btn btn-g btn-sm btn-chat" aria-label=${`Do ${st.title} in chat`}
            onClick=${() => ask(MY_STEP_ASK[st.key], project, `Set up: ${st.title}`)}><${Icon} name="chat" size=${14} /><span>Do it in chat</span></button>`}
          <a class=${cx('btn btn-sm', !open && 'btn-g')} href=${page} aria-label=${`Open ${st.title}`}>${open ? 'Open' : 'Change'}</a>
        </span>
      </li>`;
    })}</ul>
  </section>`;
}
