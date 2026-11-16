// Athena on the chat's home and in its sidebar (ATHENA_URL, usually with AUTH_MODE=athena): the person's projects
// (Athena's products, from me/projects) as chat projects, their morning (me/morning) or, for Admins, the drafts
// waiting for them and what's left of setup. Every number comes from Athena. A part Athena doesn't answer (an older
// Athena says 404) is left out rather than guessed. Athena-specific (this fork).
import { pageHref } from './athena-embed.js';
import { html, useState, useEffect, store, useStore, cx, api, local, ago, toast } from './lib.js';
import { Icon } from './icons.js';
import { Menu, useToggle } from './ui.js';
import { send, loadProjects } from './actions.js';
import { startingConfig } from './composer.js';
import { ath, useAthena, label, webUrl, consoleHref, epoch, When, firstName, ATHENA_AGENT, OwlMark } from './athena-kit.js';
import { SetupCard } from './athena-setup.js';

export const isAdmin = (user) => user?.role === 'admin';
export const athenaAgent = (config = store.get().config) => config?.agents?.find((a) => a.id === ATHENA_AGENT) || null;

// --- loading: once after sign-in, again when the home shows newer numbers ---

// The person's projects and profile, and the count beside the Athena tab. A missing route leaves its part out.
export async function loadAthena() {
  const get = (path) => ath(path).catch(() => null);
  const [projects, me] = await Promise.all([get('me/projects'), get('me/profile')]);
  const list = Array.isArray(projects) ? projects.filter((p) => p && p.id != null && p.name) : null;
  const saved = local.get('athenaProject', null);
  const current = list?.find((p) => p.id === saved) || list?.[0] || null;
  store.set({ athenaProjects: list, athenaMe: me && typeof me === 'object' && !Array.isArray(me) ? me : null,
    athenaProject: current?.id ?? null });
  if (current) chatProjectFor(current).then((p) => p && store.set({ draftProject: store.get().draftProject ?? p.id })).catch(() => {});
  const admin = isAdmin(store.get().athenaUser);
  const morning = admin ? null : await get('me/morning');
  if (Array.isArray(morning?.needs_you)) store.set({ athenaNeeds: morning.needs_you.length });
  else {
    const drafts = await get('drafts');
    if (Array.isArray(drafts)) store.set({ athenaNeeds: drafts.length });
  }
}

// --- projects: each Athena project has a chat project, so its chats stay together in the sidebar ---
// The link is the chat project's config.athena_product. The chat project carries no instructions: Athena reads a
// slash command (/inbox, /briefing) only when it starts the first message, and instructions would come before it.
const linking = new Map();
export const linkedTo = (product, projects = store.get().projects) => projects.find((c) => c.config?.athena_product === product.id) || null;

export function chatProjectFor(product) {
  const found = linkedTo(product);
  if (found) return Promise.resolve(found);
  if (!linking.has(product.id)) {
    const agent = athenaAgent();
    linking.set(product.id, api('/api/projects', { method: 'POST', body: { name: product.name, target: agent ? `agent:${ATHENA_AGENT}` : '',
      config: { athena_product: product.id } } })
      .then(async (made) => { await loadProjects(); return made; })
      .finally(() => linking.delete(product.id)));
  }
  return linking.get(product.id);
}

// Working in a project: the sidebar opens it, and new chats from the home start in it.
export async function pickProject(product) {
  local.set('athenaProject', product.id);
  store.set({ athenaProject: product.id });
  try {
    const chatProject = await chatProjectFor(product);
    if (chatProject && store.get().athenaProject === product.id) store.set({ draftProject: chatProject.id });
    return chatProject;
  } catch (e) {
    return null;
  }
}

// A project's logo: an http(s) address, or a path on the console (ATHENA_CONSOLE_URL); else its first letter.
export function ProjectLogo({ project, size = 20 }) {
  const [broken, setBroken] = useState(false);
  const logo = project?.logo ? String(project.logo) : '';
  const src = !broken && logo ? webUrl(logo) || (logo.startsWith('/') ? consoleHref(logo) : null) : null;
  const box = `width: ${size}px; height: ${size}px; border-radius: ${Math.round(size * 0.23)}px;`;
  if (src) return html`<img class="proj-logo" src=${src} alt="" width=${size} height=${size} style=${box} onError=${() => setBroken(true)} />`;
  return html`<span class="proj-logo letter" aria-hidden="true" style=${`${box} font-size: ${Math.round(size * 0.52)}px`}>
    ${(project?.name || '?').trim().slice(0, 1).toUpperCase()}</span>`;
}

// The sidebar's project switcher: the projects an Admin gave this person (Admins see every project).
export function ProjectSwitcher({ onPicked }) {
  const { projects, current, admin } = useStore((s) => ({ projects: s.athenaProjects, current: s.athenaProject, admin: isAdmin(s.athenaUser) }));
  const menu = useToggle();
  if (!projects?.length) return null;
  const cur = projects.find((p) => p.id === current) || projects[0];
  const add = admin && pageHref('/projects/new');
  return html`<div class="proj-switch">
    <button class="proj-btn" ref=${menu.ref} aria-haspopup="menu" aria-expanded=${menu.open} onClick=${menu.toggle}>
      <${ProjectLogo} project=${cur} size=${24} />
      <span class="proj-name"><span class="k">Project</span><span class="v">${cur.name}</span></span>
      <${Icon} name="chevrons-v" size=${15} />
    </button>
    ${menu.open && html`<${Menu} anchor=${menu.ref} onClose=${menu.close} label="Your projects" width=${248}>
      <div class="mh">Your projects</div>
      ${projects.map((p) => html`<button key=${p.id} class="mi proj-opt" role="menuitemradio" aria-checked=${String(p.id === cur.id)} data-close="1"
          onClick=${() => { pickProject(p); onPicked?.(p); }}>
        <${ProjectLogo} project=${p} size=${24} />
        <span class="proj-opt-t"><span>${p.name}</span>${p.needs_you > 0 && html`<span class="s">${p.needs_you} need${p.needs_you === 1 ? 's' : ''} you</span>`}</span>
        ${p.id === cur.id && html`<${Icon} name="check" style="color: var(--ac-tx)" />`}
      </button>`)}
      <div class="proj-note">${admin
        ? html`Projects are Athena’s products.${add && html` <a href=${add}>Add one</a>`}`
        : 'Your admin chooses your projects and inboxes.'}</div>
    <//>`}
  </div>`;
}

// --- the hero, the starters and what's below the composer ---

export function AthenaHero() {
  const { morning, user } = useStore((s) => ({ morning: s.athenaMorning, user: s.athenaUser }));
  const name = morning?.first_name || firstName();
  const hello = morning?.greeting || greetingNow();
  return html`<${OwlMark} size=${44} />
    <h1>${name ? `${hello}, ${name}` : hello}</h1>
    <p>${isAdmin(user) ? 'Ask Athena anything, hand it a case, or approve what it drafted overnight.'
      : morning ? 'Here’s your day. Athena started before you did.' : 'Ask Athena anything, or hand it a case.'}</p>`;
}

function greetingNow(date = new Date()) {
  const h = date.getHours();
  return h < 5 ? 'Good evening' : h < 12 ? 'Good morning' : h < 18 ? 'Good afternoon' : 'Good evening';
}

// Start a chat with Athena (AGENT_ATHENA_COMMAND) and send the first message. False when Athena isn't an agent here.
export function startAthenaChat(text, { project, title } = {}) {
  const agent = athenaAgent();
  if (!agent) return false;
  send(text, { target: `agent:${ATHENA_AGENT}`, cwd: agent.cwd, config: startingConfig(ATHENA_AGENT) || undefined,
    project: project || undefined, title });
  return true;
}

// The chips under the composer: Athena's own commands (athena.commands) and the questions people ask most.
export function AthenaStarters({ project }) {
  const { config, admin } = useStore((s) => ({ config: s.config, admin: isAdmin(s.athenaUser) }));
  if (!athenaAgent(config)) return null;
  const prefill = (text) => {
    store.set({ draftTarget: `agent:${ATHENA_AGENT}` });
    setTimeout(() => window.dispatchEvent(new CustomEvent('awl:prefill', { detail: text })), 30);
  };
  const go = (text) => startAthenaChat(text, { project });
  return html`<div class="starters">
    <button class="chip big" onClick=${() => go('What needs me today?')}><${Icon} name="notification" size=${15} />What needs me?</button>
    <button class="chip big" onClick=${() => go('/inbox')}><span class="cmd-chip">/inbox</span></button>
    <button class="chip big" onClick=${() => go('/approvals')}><span class="cmd-chip">/approvals</span></button>
    <button class="chip big" onClick=${() => go('/briefing')}><${Icon} name="sparkle" size=${15} />Brief me</button>
    ${admin && html`<button class="chip big" onClick=${() => prefill('/work ')} title="Type the case id after /work"><${Icon} name="chat" size=${15} />Work a case</button>`}
  </div>`;
}

export function AthenaHomeSections({ project }) {
  const admin = useStore((s) => isAdmin(s.athenaUser));
  return admin ? html`<${Waiting} /><${SetupCard} project=${project} />` : html`<${Morning} project=${project} />`;
}

// --- a support engineer's morning (me/morning) ---

const KIND_WORDS = { case: 'Case', draft: 'Draft', incident: 'Incident', approval: 'Approval', knowledge: 'Knowledge', release: 'Release', vuln: 'Vulnerability' };

// Where an item opens: drafts on Approvals (each with its text and sources before Approve), cases and incidents on
// their page here; anything else on the console when Athena gives a console path.
export function itemLink(item) {
  const id = item?.id != null ? encodeURIComponent(item.id) : '';
  if (item?.kind === 'draft' || item?.kind === 'approval') return { href: '#/athena/approvals' };
  if (item?.kind === 'case' && id) return { href: `#/athena/cases/${id}` };
  if (item?.kind === 'incident' && id) return { href: `#/athena/incidents/${id}` };
  if (item?.kind === 'knowledge') return { href: '#/athena/knowledge' };
  const href = String(item?.href || '');
  if (href.startsWith('#/')) return { href };
  if (href.startsWith('/')) return { href: pageHref(href) };
  const out = webUrl(href);
  return out ? { href: out, external: true } : null;
}

const minutes = (m) => (m >= 60 ? `${Math.floor(m / 60)} h${m % 60 ? ` ${Math.round(m % 60)} min` : ''}` : `${Math.round(m)} min`);

function clock(value) {
  if (!value) return '';
  if (/^\d{1,2}:\d{2}/.test(String(value))) return String(value).slice(0, 5);
  const t = epoch(value);
  return t == null ? '' : new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

const listWords = (names) => (names.length <= 1 ? names[0] || '' : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`);

function Morning({ project }) {
  const morning = useAthena('me/morning', { poll: true });
  const m = morning.data && typeof morning.data === 'object' && !Array.isArray(morning.data) ? morning.data : null;
  useEffect(() => {
    store.set({ athenaMorning: m });
    if (Array.isArray(m?.needs_you)) store.set({ athenaNeeds: m.needs_you.length });
  }, [m]);
  useEffect(() => () => store.set({ athenaMorning: null }), []);
  if (!m) return morning.error ? html`<${Waiting} />` : html`<div class="card ath-skel" aria-busy="true" aria-label="Loading your morning"><div class="skeleton"><span style="width: 45%"></span><span style="width: 70%"></span><span style="width: 60%"></span></div></div>`;
  return html`<${Brief} m=${m} project=${project} />
    ${m.meetings?.length > 0 && html`<${Meetings} meetings=${m.meetings} />`}
    ${m.auto_send && html`<${AutoSend} auto=${m.auto_send} projects=${m.projects || []} onSaved=${morning.reload} />`}`;
}

function Brief({ m, project }) {
  const needs = Array.isArray(m.needs_you) ? m.needs_you : [];
  const done = Array.isArray(m.already_done) ? m.already_done : [];
  const projects = Array.isArray(m.projects) ? m.projects : [];
  const byId = Object.fromEntries(projects.map((p) => [String(p.id), p]));
  const total = needs.reduce((n, item) => n + (Number(item.est_minutes) || 0), 0);
  const drafts = needs.some((item) => item.kind === 'draft' || item.kind === 'approval');
  const shift = m.shift && (m.shift.start || m.shift.end) ? `${m.shift.on_shift ? 'On shift' : 'Your shift'} ${clock(m.shift.start)}–${clock(m.shift.end)}` : '';
  const across = projects.length ? `across ${listWords(projects.map((p) => p.name))}` : '';
  return html`<section class="card brief" aria-labelledby="brief-h">
    <div class="brief-head">
      <div class="brief-title"><h2 id="brief-h">Your morning brief</h2>
        <p>${['Today', shift, across].filter(Boolean).join(' · ')}</p></div>
      ${needs.length > 0 && html`<div class="brief-total"><b>${needs.length} ${needs.length === 1 ? 'thing needs' : 'things need'} you</b>
        ${total > 0 && html`<span>· ~${minutes(total)}</span>`}</div>`}
    </div>
    ${needs.length === 0 ? html`<div class="brief-empty"><${Icon} name="success" size=${18} /><span>Nothing needs you right now. Athena tells you when something does.</span></div>`
      : html`<ol class="brief-list">${needs.map((item, i) => {
        const link = itemLink(item);
        const p = byId[String(item.product_id)];
        const inner = html`<span class=${cx('num', i === 0 && 'first')}>${i + 1}</span>
          <span class="body"><span class="t">${item.title || KIND_WORDS[item.kind] || 'Something needs you'}</span>
            <span class="s">${p && html`<span class="proj"><${ProjectLogo} project=${p} size=${20} />${p.name}</span>`}
              ${p && item.why && html`<span aria-hidden="true">·</span>`}${item.why && html`<span>${item.why}</span>`}
              ${item.due_at && html`<span>Due <${When} at=${item.due_at} /></span>`}</span></span>
          ${Number(item.est_minutes) > 0 && html`<span class="est" title="Estimated time">~${minutes(Number(item.est_minutes))}</span>`}`;
        return html`<li key=${`${item.kind}:${item.id}:${i}`}>${link
          ? html`<a class="brief-item" href=${link.href} target=${link.external ? '_blank' : undefined} rel=${link.external ? 'noopener' : undefined}>${inner}</a>`
          : html`<div class="brief-item">${inner}</div>`}</li>`;
      })}</ol>`}
    ${done.length > 0 && html`<div class="brief-done">
      <div class="brief-done-t"><${Icon} name="success" size=${16} />Athena already did</div>
      <ul>${done.slice(0, 6).map((item, i) => {
        const link = itemLink(item);
        const text = html`<span class="t">${item.title}</span><span class="s">${item.sub || ''}${item.at && html`${item.sub ? ' · ' : ''}<${When} at=${item.at} />`}</span>`;
        return html`<li key=${i}>${link ? html`<a href=${link.href} target=${link.external ? '_blank' : undefined} rel=${link.external ? 'noopener' : undefined}>${text}</a>` : text}</li>`;
      })}</ul>
      ${done.length > 6 && html`<p class="more">and ${done.length - 6} more since your last shift.</p>`}
    </div>`}
    <div class="brief-foot">
      ${drafts && html`<a class="btn btn-p" href="#/athena/approvals">Start with the drafts<${Icon} name="arrow-right" size=${15} /></a>`}
      ${athenaAgent() && html`<button class="btn btn-g" onClick=${() => startAthenaChat('/briefing', { project, title: 'Morning brief' })}>Open the brief in chat</button>`}
      <span class="note">SLAs and follow-ups keep running while you work.</span>
    </div>
  </section>`;
}

function Meetings({ meetings }) {
  return html`<section class="card brief" aria-labelledby="meet-h">
    <div class="brief-head"><div class="brief-title"><h2 id="meet-h">Meetings today</h2><p>From your calendar. Urgent approvals go to someone free meanwhile.</p></div></div>
    <ul class="meet-list">${meetings.map((mt, i) => html`<li key=${i}>
      <span class="when">${clock(mt.start)}${mt.end ? `–${clock(mt.end)}` : ''}</span>
      <span class="t">${mt.title || 'Busy'}</span>
      ${mt.source && html`<span class="badge">${label(mt.source)}</span>`}</li>`)}</ul>
  </section>`;
}

// "Athena sends my replies": the person's own choice, never more than their projects allow, and only once an Admin
// has allowed it for them. Sends wait 60 seconds and can be cancelled; risky work always waits for a person.
const MODES = [
  ['off', 'Off', 'Off', 'Every reply waits for you.'],
  ['routine', 'Routine replies only', 'Routine only', 'Verified answers that cite knowledge. No refunds, no promises.'],
  ['all', 'All my customer replies', 'All my customer replies', 'Customer replies go out without waiting for you.'],
];
const RANK = { off: 0, routine: 1, all: 2 };

function AutoSend({ auto, projects, onSaved }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState('');
  const allows = Object.entries(auto.project_allows || {});
  const most = allows.reduce((n, [, mode]) => Math.max(n, RANK[mode] ?? 0), 0);
  const ceiling = auto.permitted ? most : 0;
  const mine = RANK[auto.mine] != null ? auto.mine : 'off';
  const effective = RANK[auto.effective] != null ? auto.effective : 'off';
  const short = (id) => MODES.find(([m]) => m === id)?.[2] || 'Off';
  const names = Object.fromEntries(projects.map((p) => [String(p.id), p.name]));
  const pick = async (mode) => {
    if (mode === mine || busy) return;
    setBusy(mode);
    try {
      await ath('me/profile', { method: 'PUT', body: { auto_send: mode } });
      onSaved?.();
    } catch (e) {
      if (e.status !== 401) toast(e.message);
    } finally { setBusy(''); }
  };
  const why = !auto.permitted ? 'Your admin hasn’t allowed Athena to send replies for you yet.'
    : most === 0 ? 'None of your projects lets Athena send replies yet.' : 'Allowed by your admin.';
  return html`<div class="auto">
    <div class="auto-line">
      <${Icon} name="send" size=${16} />
      <span>Athena sends my replies: <b>${short(effective)}</b></span>
      ${RANK[mine] > RANK[effective] && html`<span class="m">(you chose ${short(mine).toLowerCase()}; your projects allow less)</span>`}
      <span class="m">· logged under your name, 60 s to undo</span>
      <button class="btn btn-g btn-sm auto-toggle" aria-expanded=${open} onClick=${() => setOpen(!open)}>${open ? 'Done' : 'Change'}</button>
    </div>
    ${open && html`<div class="card auto-box">
      <div role="radiogroup" aria-label="Athena sends my replies">
        ${MODES.map(([id, name, , desc]) => {
          const blocked = RANK[id] > ceiling;
          return html`<button key=${id} type="button" role="radio" aria-checked=${String(id === mine)} disabled=${blocked || !!busy}
            class=${cx('auto-opt', id === mine && 'on')} onClick=${() => pick(id)}>
            <span class="radio-dot" aria-hidden="true"></span>
            <span class="txt"><span class="n">${name}${busy === id ? ' · saving…' : ''}</span><span class="d">${blocked ? 'Not allowed for you yet.' : desc}</span></span>
          </button>`;
        })}
      </div>
      <div class="auto-foot">
        <p>Refunds, restarts and deletes always wait for a person. A reply sends 60 seconds after it’s ready, and you can cancel it before then. ${why}</p>
        ${allows.length > 0 && html`<p class="m">${allows.map(([id, mode]) => `${names[id] || id}: ${short(mode).toLowerCase()}`).join(' · ')}</p>`}
      </div>
    </div>`}
  </div>`;
}

// --- drafts waiting for a reviewer: an Admin's home, and anyone's when Athena has no morning page yet ---

function Waiting() {
  const drafts = useAthena('drafts', { poll: true });
  const list = Array.isArray(drafts.data) ? drafts.data : null;
  useEffect(() => { if (list) store.set({ athenaNeeds: list.length, athenaPending: list.length }); }, [list?.length]);
  if (!list) return null;
  return html`<section class="wait" aria-labelledby="wait-h">
    <div class="recent-head"><span class="ath-line"><span id="wait-h">Waiting for you</span>${list.length > 0 && html`<span class="ncount">${list.length}</span>`}</span>
      <a href="#/athena/approvals">All approvals</a></div>
    ${list.length === 0 ? html`<div class="card ath-empty"><${Icon} name="success" size=${18} /><span>No drafts are waiting for approval.</span></div>`
      : html`<div class="tiles">${list.slice(0, 3).map((d) => html`<a class="tile" key=${d.id} href="#/athena/approvals">
        <span class="tile-kind">${label(d.kind) || 'Draft'}${d.level != null && html`<span class="tn" title=${`Needs a reviewer cleared for L${d.level}`}>L${d.level}</span>`}</span>
        <span class="tile-title">${d.case_title || d.case_id || 'Untitled case'}</span>
        <span class="tile-sub">${[d.destination && `To ${d.destination}`, d.connector, d.created_at && ago(epoch(d.created_at))].filter(Boolean).join(' · ')}</span>
        <span class="tile-go">Review<${Icon} name="arrow-right" size=${13} /></span>
      </a>`)}</div>`}
  </section>`;
}
