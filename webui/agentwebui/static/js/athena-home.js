// Athena on the chat's home and in its sidebar (ATHENA_URL, usually with AUTH_MODE=athena): the person's products
// (Athena's products, from me/projects; each one a chat project here, athena-product.js), the hero and Athena's
// commands as starters, and the parts of the person's day that athena-today.js puts around the composer (meetings,
// "Athena sends my replies"). Every number comes from Athena. A part Athena doesn't answer (an older Athena says 404)
// is left out rather than guessed. Athena-specific (this fork).
import { pageHref } from './athena-embed.js';
import { html, useState, store, useStore, cx, toast, local } from './lib.js';
import { Icon } from './icons.js';
import { send } from './actions.js';
import { startingConfig } from './composer.js';
import { ath, label, webUrl, epoch, firstName, ATHENA_AGENT, OwlMark } from './athena-kit.js';
import { selectionFor, chatProjectFor, followOpenChats } from './athena-product.js';
import { looksAfterAthena, triagesUnassigned } from './athena-can.js';
import { loadProductFolders } from './files.js';

// Who looks after Athena's setup: who changes Settings (Admins and Leads by default; Settings → Roles & permissions).
export const isAdmin = (user) => looksAfterAthena(user);
export const athenaAgent = (config = store.get().config) => config?.agents?.find((a) => a.id === ATHENA_AGENT) || null;

// --- loading: once after sign-in, again when the home shows newer numbers ---

// What the loader fetched, handed once to the home's first load of the same path (athena-today.js useLive), so the
// home doesn't ask Athena for it a second time. Only while fresh: a home opened much later asks again.
const handed = new Map(); // path -> { at, answer }
const HAND_FOR = 30000;
export function takeLoaded(path) {
  const hit = handed.get(path);
  handed.delete(path);
  return hit && Date.now() - hit.at < HAND_FOR ? hit.answer : null;
}
// Signing out: what was fetched for the last person is never handed to the next one.
export function forgetLoaded() { handed.clear(); asked = null; }

// Which morning the home showed last (all products, or one product's), so the loader asks for the one it will show.
const MORNING = 'athenaMorningPath';
export const rememberMorning = (path) => { if (path) local.set(MORNING, path); };
let asked = null; // the morning the loader asked for, which the home shows until the products are in
export const morningAsked = () => asked;
function morningPath() {
  const path = local.get(MORNING, '');
  return typeof path === 'string' && /^me\/morning(\?project=[\w%.~-]+)?$/.test(path) ? path : 'me/morning';
}

// The person's products, profile and own AI (me/ai: their Claude Code or Codex, which their chats run on), their
// morning, and the count beside the Athena tab, all asked at once. A missing route leaves its part out.
export async function loadAthena() {
  const get = (path) => {
    const answer = ath(path);
    handed.set(path, { at: Date.now(), answer });
    return answer.catch(() => null);
  };
  const mornings = asked = morningPath(); // the count beside the tab is all products' (needs_you_all), whichever this is
  const [projects, me, ai, morning] = await Promise.all([get('me/projects'), get('me/profile'), get('me/ai'), get(mornings)]);
  const list = Array.isArray(projects) ? projects.filter((p) => p && p.id != null && p.name) : null;
  const selection = selectionFor(list);
  store.set({ athenaProjects: list, athenaMe: me && typeof me === 'object' && !Array.isArray(me) ? me : null,
    athenaAi: ai && Array.isArray(ai.connected) ? ai : null, ...selection });
  followOpenChats();
  loadProductFolders(); // each product's folder (product_folders.py), made as the list above came through
  const current = list?.find((p) => p.id === selection.athenaProject);
  if (current) chatProjectFor(current).then((p) => p && store.set({ draftProject: store.get().draftProject ?? p.id })).catch(() => {});
  if (Number.isFinite(morning?.needs_you_all)) store.set({ athenaNeeds: morning.needs_you_all });
  else if (Array.isArray(morning?.needs_you) && mornings === 'me/morning') store.set({ athenaNeeds: morning.needs_you.length });
  else {
    const drafts = await get('drafts');
    if (Array.isArray(drafts)) store.set({ athenaNeeds: drafts.length });
  }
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
  const { config, admin } = useStore((s) => ({ config: s.config, admin: triagesUnassigned(s.athenaUser) }));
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

// "Athena sends my replies": the person's own choice, never more than their products allow, and only once an Admin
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
    : most === 0 ? 'None of your products lets Athena send replies yet.' : 'Allowed by your admin.';
  return html`<div class="auto">
    <div class="auto-line">
      <${Icon} name="send" size=${16} />
      <span>Athena sends my replies: <b>${short(effective)}</b></span>
      ${RANK[mine] > RANK[effective] && html`<span class="m">(you chose ${short(mine).toLowerCase()}; your products allow less)</span>`}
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
