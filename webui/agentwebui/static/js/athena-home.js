// Athena on the chat's home and in its sidebar (ATHENA_URL, usually with AUTH_MODE=athena): the person's projects
// (Athena's products, from me/projects) as chat projects, the hero and Athena's commands as starters, and the parts of
// the person's day that athena-today.js puts around the composer (meetings, "Athena sends my replies"). Every number
// comes from Athena. A part Athena doesn't answer (an older Athena says 404) is left out rather than guessed.
// Athena-specific (this fork).
import { pageHref } from './athena-embed.js';
import { html, useState, store, useStore, cx, api, local, toast } from './lib.js';
import { Icon } from './icons.js';
import { Menu, useToggle } from './ui.js';
import { send, loadProjects } from './actions.js';
import { startingConfig } from './composer.js';
import { ath, label, webUrl, consoleHref, epoch, firstName, ATHENA_AGENT, OwlMark } from './athena-kit.js';

export const isAdmin = (user) => user?.role === 'admin' || user?.role === 'lead'; // Leads can do all an Admin can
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
  const morning = await get('me/morning');
  if (Number.isFinite(morning?.needs_you_all)) store.set({ athenaNeeds: morning.needs_you_all });
  else if (Array.isArray(morning?.needs_you)) store.set({ athenaNeeds: morning.needs_you.length });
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

// A chat project with the product's name that isn't linked to anything yet (made by hand before Athena had the
// project) becomes the linked one, with its chats and instructions, instead of a second project with the same name.
const sameName = (product, projects = store.get().projects) => projects.find((c) => !c.config?.athena_product
  && String(c.name || '').trim().toLowerCase() === String(product.name || '').trim().toLowerCase()) || null;

export function chatProjectFor(product) {
  const found = linkedTo(product);
  if (found) return Promise.resolve(found);
  if (!linking.has(product.id)) {
    const agent = athenaAgent();
    const mine = sameName(product);
    linking.set(product.id, (mine
      ? api(`/api/projects/${mine.id}`, { method: 'PATCH', body: { config: { ...(mine.config || {}), athena_product: product.id },
        ...(!mine.target && agent ? { target: `agent:${ATHENA_AGENT}` } : {}) } })
      : api('/api/projects', { method: 'POST', body: { name: product.name, target: agent ? `agent:${ATHENA_AGENT}` : '',
        config: { athena_product: product.id } } }))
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
    <p>${morning ? 'Here’s your day. Athena started before you did.'
      : isAdmin(user) ? 'Ask Athena anything, hand it a case, or approve what it drafted overnight.' : 'Ask Athena anything, or hand it a case.'}</p>`;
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

// --- where a morning item opens ---

// Where an item opens, in the Athena tab: drafts on Approvals (each with its text and sources before Approve), cases
// in the Inbox, incidents on their page; any other console path framed in the tab; a web address in a new tab.
export function itemLink(item) {
  const id = item?.id != null ? encodeURIComponent(item.id) : '';
  if (item?.kind === 'draft' || item?.kind === 'approval') return { href: '#/athena/approvals' };
  if (item?.kind === 'case' && id) return { href: `#/athena/inbox/${id}` };
  if (item?.kind === 'incident' && id) return { href: `#/athena/incidents/${id}` };
  if (item?.kind === 'knowledge') return { href: '#/athena/knowledge' };
  const href = String(item?.href || '');
  if (href.startsWith('#/')) return { href };
  if (href.startsWith('/')) return { href: pageHref(href) };
  const out = webUrl(href);
  return out ? { href: out, external: true } : null;
}

// --- meetings today and "Athena sends my replies" (shown on the home by athena-today.js) ---

function clock(value) {
  if (!value) return '';
  if (/^\d{1,2}:\d{2}/.test(String(value))) return String(value).slice(0, 5);
  const t = epoch(value);
  return t == null ? '' : new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

export function Meetings({ meetings }) {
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

export function AutoSend({ auto, projects, onSaved }) {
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
