// Setup from the chat app, for Admins: the Athena › Setup tab, the "Finish setting up" card on the home, and the
// checklist above a "Finish setup" chat with Athena. Progress is Athena's own (/api/setup through the bridge), and
// Health (health/details) says which connectors work; each step opens its page in the console (ATHENA_CONSOLE_URL).
// Nothing here changes a setting: Athena proposes changes in the chat, and a reviewer approves each one.
// Athena-specific (this fork).
import { html, useState, useRef, store, useStore, cx, toast } from './lib.js';
import { Icon } from './icons.js';
import { ath, useAthena, label, consoleHref, When, Section, Skeleton, Failure, Stale, OwlMark, ATHENA_AGENT } from './athena-kit.js';
import { send } from './actions.js';
import { startingConfig } from './composer.js';

export const SETUP_TITLE = 'Finish setup';

// Each step's page in the console's setup wizard. Athena's own `href` wins when it sends one.
const PAGES = {
  admin: '/setup/account', account: '/setup/account', model: '/setup/brain', brain: '/setup/brain',
  organization: '/setup/workspace', users: '/setup/workspace', workspace: '/setup/workspace', people: '/setup/workspace',
  team_channel: '/setup/connections', customer_channel: '/setup/connections', connections: '/setup/connections',
  tools: '/setup/tools', mcp: '/setup/tools', product: '/setup/product',
};
export const stepHref = (step) => consoleHref(typeof step?.href === 'string' && step.href ? step.href : PAGES[step?.id] || '/setup');

const STATE = {
  done: { word: 'Done', tone: 'ok' },
  skipped: { word: 'Skipped', tone: '' },
};
const stateOf = (step) => STATE[step?.state] || { word: 'To do', tone: 'todo' };

// The setup answer, or null when this person can't see setup (not an Admin) or Athena has no /api/setup.
export function useSetup({ poll = false, off = false } = {}) {
  const setup = useAthena(off ? null : 'setup', { poll });
  const s = setup.data;
  const ok = s && Array.isArray(s.steps);
  return { ...setup, data: ok ? s : null, missing: !ok && !!setup.error && !s };
}

export function counts(steps) {
  const done = steps.filter((st) => st.state === 'done').length;
  const skipped = steps.filter((st) => st.state === 'skipped').length;
  return { done, skipped, left: steps.length - done - skipped, total: steps.length };
}

function remainingText(steps) {
  const left = steps.filter((st) => !st.state).map((st) => (st.label || label(st.id)).toLowerCase());
  return left.length ? `Finish setup: ${left.join(', ')}. Test each connection first, propose the settings, and wait for my approval before changing anything.`
    : 'Check that setup is complete: test every connector and tell me what needs attention.';
}

// A chat with Athena about setup: titled "Finish setup", so the chat shows the checklist above it.
export function startSetupChat(text) {
  const agent = store.get().config?.agents?.find((a) => a.id === ATHENA_AGENT);
  if (!agent) return false;
  send(text, { target: `agent:${ATHENA_AGENT}`, cwd: agent.cwd, config: startingConfig(ATHENA_AGENT) || undefined, title: SETUP_TITLE });
  return true;
}

export const isSetupChat = (chat) => chat?.kind === 'agent' && chat.target === ATHENA_AGENT && String(chat.title || '').startsWith(SETUP_TITLE);

function StepMark({ step, size = 18 }) {
  const st = stateOf(step);
  if (step.state === 'done') return html`<span class="st-mark ok" style=${`width: ${size}px; height: ${size}px`} aria-label="Done"><${Icon} name="check" size=${Math.round(size * 0.6)} /></span>`;
  if (step.state === 'skipped') return html`<span class="st-mark skipped" style=${`width: ${size}px; height: ${size}px`} aria-label="Skipped"><${Icon} name="arrow-right" size=${Math.round(size * 0.6)} /></span>`;
  return html`<span class="st-mark todo" style=${`width: ${size}px; height: ${size}px`} aria-label=${st.word}></span>`;
}

const Bar = ({ steps }) => html`<div class="setup-bar" aria-hidden="true">${steps.map((st, i) => html`<span key=${i}
  class=${st.state === 'done' ? 'done' : st.state === 'skipped' ? 'skipped' : ''}></span>`)}</div>`;

const OpenLink = ({ step, primary }) => {
  const href = stepHref(step);
  return href && html`<a class=${cx('btn btn-sm', !primary && 'btn-g')} href=${href} target="_blank" rel="noopener"
    aria-label=${`Open ${step.label || label(step.id)} in the console`}>Open</a>`;
};

// --- the home's card (Admins, until every step is done or skipped) ---
export function SetupCard() {
  const setup = useSetup();
  const s = setup.data;
  const agent = useStore((st) => !!st.config?.agents?.some((a) => a.id === ATHENA_AGENT));
  if (!s || s.complete) return null;
  const c = counts(s.steps);
  return html`<section class="card setup-card" aria-labelledby="setup-h">
    <div class="setup-head">
      <span class="ico ac"><${Icon} name="list" size=${16} /></span>
      <div class="brief-title">
        <div class="ath-line ath-wrap"><h2 id="setup-h">Finish setting up</h2><span class="badge">Admins</span></div>
        <p>${c.done} of ${c.total} done${c.skipped ? `, ${c.skipped} skipped` : ''}. Athena is already working: SLAs, follow-ups and
          alerts run in plain code meanwhile. Shown to Admins until every step is done or skipped.</p>
      </div>
      <a class="btn btn-sm" href="#/athena/setup">Open setup</a>
    </div>
    <${Bar} steps=${s.steps} />
    <div class="setup-grid">${s.steps.map((step) => {
      const next = step.id === s.next;
      const name = step.label || label(step.id);
      return next ? html`<div class="setup-next" key=${step.id}>
          <${StepMark} step=${step} />
          <span class="t"><span class="n">${name}</span><span class="s">Next step</span></span>
          <span class="acts"><${OpenLink} step=${step} primary />
            ${agent && html`<button class="btn btn-g btn-sm" onClick=${() => startSetupChat(remainingText(s.steps))}>Do it in chat</button>`}</span>
        </div>`
        : html`<div class="setup-row" key=${step.id}><${StepMark} step=${step} /><span class="n">${name}</span>
          ${stepHref(step) ? html`<a class="go" href=${stepHref(step)} target="_blank" rel="noopener" aria-label=${`Open ${name} in the console`}>Open</a>`
            : html`<span class="go">${stateOf(step).word}</span>`}</div>`;
    })}</div>
  </section>`;
}

// --- above a "Finish setup" chat: the same steps, live, so the chat never claims progress Athena didn't record ---
export function ChatSetupPanel({ chat }) {
  const [open, setOpen] = useState(false);
  const setup = useSetup({ poll: true });
  if (!isSetupChat(chat) || !setup.data) return null;
  const s = setup.data;
  const c = counts(s.steps);
  return html`<div class="chat-setup">
    <button class="chat-setup-head" aria-expanded=${open} aria-controls="chat-setup-steps" onClick=${() => setOpen(!open)}>
      <${Icon} name="list" size=${15} />
      <span class="t">Setup · ${s.complete ? 'every step is done or skipped' : `${c.done} of ${c.total} done`}</span>
      <${Bar} steps=${s.steps} />
      <${Icon} name="chevron-down" size=${14} style=${open ? 'transform: rotate(180deg)' : ''} />
    </button>
    ${open && html`<ul id="chat-setup-steps" class="chat-setup-list">${s.steps.map((step) => html`<li key=${step.id}>
      <${StepMark} step=${step} size=${16} /><span class="n">${step.label || label(step.id)}</span>
      <span class="meta">${stateOf(step).word}</span><${OpenLink} step=${step} /></li>`)}</ul>`}
  </div>`;
}

// --- Athena › Setup ---

// A connector's health in words: its last test, else its last poll.
function health(conn) {
  const test = conn.last_test, poll = conn.last_poll;
  if (test?.ok === false) return { word: 'Test failed', tone: 'bad', why: test.summary, at: test.checked_at };
  if (poll && poll.ok === false) return { word: 'Last poll failed', tone: 'bad', why: poll.error, at: poll.at };
  if (test?.ok) return { word: 'Healthy', tone: 'ok', why: test.summary, at: test.checked_at };
  if (poll?.ok) return { word: 'Healthy', tone: 'ok', why: `Polled${poll.events != null ? `, ${poll.events} new` : ''}`, at: poll.at };
  return { word: 'Not tested yet', tone: '', why: '', at: null };
}

export function SetupTab() {
  const setup = useSetup();
  const details = useAthena('health/details');
  const agent = useStore((st) => !!st.config?.agents?.some((a) => a.id === ATHENA_AGENT));
  const ask = useRef(null);
  const s = setup.data;
  if (!s) {
    if (setup.error) return html`<${Failure} error=${setup.error} what="setup" onRetry=${setup.reload} />`;
    return html`<${Skeleton} rows=${4} />`;
  }
  const h = details.data && Array.isArray(details.data.connectors) ? details.data : null;
  const c = counts(s.steps);
  const conns = h ? h.connectors : [];
  const failing = conns.filter((x) => health(x).tone === 'bad');
  const healthy = conns.filter((x) => health(x).tone === 'ok').length;
  const mcp = Array.isArray(h?.mcp_servers) ? h.mcp_servers : [];
  const nextStep = s.steps.find((st) => st.id === s.next);
  const healthPage = consoleHref('/settings/health');
  const toAsk = () => { ask.current?.scrollIntoView({ behavior: 'smooth', block: 'center' }); ask.current?.querySelector('textarea')?.focus({ preventScroll: true }); };
  return html`
    <div class="ath-title"><div class="ath-grow"><h1>Setup</h1>
      <p class="lead">What’s done, what’s left, and what Athena is connected to. Every step after the first can be skipped and revisited.</p></div>
      <div class="ath-actions">
        ${healthPage && html`<a class="btn" href=${healthPage} target="_blank" rel="noopener"><${Icon} name="gauge" size=${15} />Health checks</a>`}
        ${agent && !s.complete && html`<button class="btn btn-p" onClick=${toAsk}><${Icon} name="sparkle" size=${15} />Ask Athena to finish</button>`}
      </div></div>
    <${Stale} error=${setup.error} />
    <div class="nt info" role="status"><${Icon} name="shield" /><div><b>Athena is already on duty</b>
      <p>${`SLAs, follow-ups and alerts run in plain code, with or without a model${conns.length ? `, on the ${conns.length} connector${conns.length === 1 ? '' : 's'} below` : ''}. `}${s.complete ? 'Every setup step is done or skipped.' : `${c.left} step${c.left === 1 ? ' is' : 's are'} left.`}</p></div></div>
    <${Section} id="su-now" title="Where setup stands">
      <div class="ath-tiles four">
        <a class="card ath-tile" href="#setup-checklist" onClick=${(e) => { e.preventDefault(); document.getElementById('setup-checklist')?.scrollIntoView({ behavior: 'smooth' }); }}>
          <span class="ath-tile-l">Steps done</span><span class=${cx('ath-tile-v', !s.complete && 'ac')}>${c.done} of ${c.total}</span>
          <span class="ath-tile-s">${s.complete ? 'Setup is complete' : nextStep ? `Next: ${nextStep.label || label(nextStep.id)}` : `${c.skipped} skipped`}</span></a>
        ${h && html`<div class="card ath-tile"><span class="ath-tile-l">Connectors healthy</span>
          <span class=${cx('ath-tile-v', failing.length > 0 && 'warn')}>${healthy} of ${conns.length}</span>
          <span class="ath-tile-s">${failing.length ? `${failing[0].name}: ${health(failing[0]).word.toLowerCase()}` : conns.length ? 'Nothing failing' : 'None connected yet'}</span></div>
        <div class="card ath-tile"><span class="ath-tile-l">Model</span>
          <span class=${cx('ath-tile-v', h.model?.available === false && 'warn')}>${h.model?.available === false ? 'Unavailable' : 'Available'}</span>
          <span class="ath-tile-s">${h.model?.available === false ? h.model.reason || 'Athena runs on plain code until it’s back' : h.model?.describe || ''}</span></div>
        <div class="card ath-tile"><span class="ath-tile-l">MCP servers</span>
          <span class=${cx('ath-tile-v', mcp.some((m) => !m.connected) && 'warn')}>${mcp.filter((m) => m.connected).length} of ${mcp.length}</span>
          <span class="ath-tile-s">${mcp.length ? `${mcp.reduce((n, m) => n + (m.tools || 0), 0)} tools` : 'None set up'}</span></div>`}
      </div>
    <//>
    <div class="setup-cols">
      <${Section} id="setup-checklist" title="Checklist" sub=${s.complete ? 'Every step is done or skipped.' : `${c.done} done, ${c.left} left${c.skipped ? `, ${c.skipped} skipped` : ''}.`}>
        <div class="card ath-list">${s.steps.map((step) => {
          const st = stateOf(step);
          return html`<div class="ath-row" key=${step.id}>
            <${StepMark} step=${step} size=${22} />
            <div class="ath-row-main"><span class="ath-row-title">${step.label || label(step.id)}</span>
              ${step.id === s.next && html`<span class="ath-row-sub">Next step</span>`}</div>
            <span class="ath-row-side"><span class=${cx('pill', st.tone === 'ok' && 'ok')}>${st.word}</span><${OpenLink} step=${step} primary=${step.id === s.next} /></span>
          </div>`;
        })}</div>
      <//>
      ${agent && html`<div class="setup-side" ref=${ask}><${AskAthena} steps=${s.steps} failing=${failing} complete=${s.complete} /></div>`}
    </div>
    ${h && html`<${Connectors} details=${h} onTested=${details.reload} />`}`;
}

function AskAthena({ steps, failing, complete }) {
  const [text, setText] = useState(() => remainingText(steps));
  const go = (message) => { if (message.trim()) startSetupChat(message.trim()); };
  return html`<section class="card setup-ask" aria-labelledby="su-ask">
    <div class="ath-line"><${OwlMark} size=${28} /><h2 id="su-ask" class="h2">Ask Athena to ${complete ? 'check setup' : 'finish setup'}</h2></div>
    <p class="sub">Athena tests each connection, proposes the settings and waits: production changes are L4, so a reviewer cleared for L4 approves each one.</p>
    <form class="setup-compose" onSubmit=${(e) => { e.preventDefault(); go(text); }}>
      <label class="sr" for="su-text">Message Athena</label>
      <textarea id="su-text" rows="4" value=${text} onInput=${(e) => setText(e.target.value)}
        onKeyDown=${(e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); go(text); } }}></textarea>
      <div class="setup-compose-foot"><span class="who"><${OwlMark} size=${16} />Athena</span><span class="ath-grow"></span>
        <button class="send-round" type="submit" aria-label="Send to Athena" disabled=${!text.trim()}><${Icon} name="arrow-up" size=${16} /></button></div>
    </form>
    <div class="ath-line ath-wrap">
      <button class="chip" onClick=${() => go('What’s left to set up?')}>What’s left?</button>
      ${failing[0] && html`<button class="chip" onClick=${() => go(`Why is ${failing[0].name} failing?`)}>Why is ${failing[0].name} failing?</button>`}
      <button class="chip" onClick=${() => go('Test every connector and tell me what needs attention.')}>Test every connector</button>
    </div>
    <p class="meta wrap">Nothing changes on its own. Each change shows up as an approval card, and the decision is recorded under the reviewer who made it.</p>
  </section>`;
}

function Connectors({ details, onTested }) {
  const [busy, setBusy] = useState({}); // name -> true while its test runs
  const [all, setAll] = useState(null); // { at, of } while Test all runs
  const conns = details.connectors;
  const test = async (name) => {
    setBusy((b) => ({ ...b, [name]: true }));
    try { const r = await ath(`connectors/${encodeURIComponent(name)}/test`, { method: 'POST', body: {} }); return r; }
    catch (e) { if (e.status !== 401) toast(`${name}: ${e.message}`); return null; }
    finally { setBusy((b) => ({ ...b, [name]: false })); }
  };
  const testAll = async () => {
    for (let i = 0; i < conns.length; i++) { setAll({ at: i + 1, of: conns.length }); await test(conns[i].name); }
    setAll(null);
    onTested?.();
    toast('Tested every connector.');
  };
  const fix = consoleHref('/settings/health');
  return html`<${Section} id="su-conn" title="Connectors and companion services"
      sub="Each test is one cheap, read-only call. Secrets stay encrypted on Athena’s server."
      action=${conns.length > 0 && html`<button class="btn btn-sm" disabled=${!!all} onClick=${testAll}><${Icon} name="refresh" size=${14} />${all ? `Testing ${all.at} of ${all.of}…` : 'Test all'}</button>`}>
    <div class="card ath-list">
      ${conns.length === 0 && html`<div class="ath-row"><div class="ath-row-main"><span class="ath-row-title">No connectors yet</span>
        <span class="ath-row-sub">Connect a team channel and a customer channel in the console’s setup.</span></div></div>`}
      ${conns.map((conn) => {
        const st = health(conn);
        return html`<div class="ath-row" key=${conn.name}>
          <div class="ath-row-main"><div class="ath-line"><span class="ath-row-title">${conn.name}</span><span class="badge">${conn.type}</span></div>
            <span class="ath-row-sub">${st.why && html`<span class="ath-clip">${st.why}</span>`}${st.at && html`<span><${When} at=${st.at} /></span>`}</span></div>
          <span class="ath-row-side"><span class=${cx('pill', st.tone)}>${st.word}</span>
            <button class="btn btn-sm" disabled=${!!busy[conn.name] || !!all} onClick=${async () => { await test(conn.name); onTested?.(); }}>${busy[conn.name] ? 'Testing…' : 'Test'}</button>
            ${st.tone === 'bad' && fix && html`<a class="btn btn-g btn-sm" href=${fix} target="_blank" rel="noopener">Fix</a>`}</span>
        </div>`;
      })}
      <div class="ath-row"><div class="ath-row-main"><div class="ath-line"><span class="ath-row-title">Model</span></div>
        <span class="ath-row-sub">${details.model?.describe || '—'}${details.model?.reason ? ` · ${details.model.reason}` : ''}</span></div>
        <span class="ath-row-side"><span class=${cx('pill', details.model?.available === false ? 'warn' : 'ok')}>${details.model?.available === false ? 'Unavailable' : 'Available'}</span></span></div>
      ${(details.mcp_servers || []).map((m) => html`<div class="ath-row" key=${`mcp:${m.name}`}>
        <div class="ath-row-main"><div class="ath-line"><span class="ath-row-title">${m.name}</span><span class="badge">MCP</span></div>
          <span class="ath-row-sub">${m.tools || 0} tool${m.tools === 1 ? '' : 's'}</span></div>
        <span class="ath-row-side"><span class=${cx('pill', m.connected ? 'ok' : 'bad')}>${m.connected ? 'Connected' : 'Not connected'}</span></span></div>`)}
    </div>
  <//>`;
}
