// New chat home (Home board): greeting, the big composer, starters and recent chats. A temporary chat starts here too.
// With Athena (ATHENA_URL), the home is Athena's: the owl, Athena's commands as starters, and around the composer the
// person's day: tiny overviews, what needs them, and what's left of setup (athena-today.js); the bell is Athena's. A
// new chat starts in the selected product (athena-product.js) and on the person's own AI (athena-pick.js).
import { html, useState, useEffect, store, useStore, greeting, ago, navigate, basename, cx, local } from './lib.js';
import { Icon } from './icons.js';
import { Logo, targetLogo } from './logos.js';
import { BrandLogo } from './brand.js';
import { Composer, startingConfig } from './composer.js';
import { defaultTarget, describeTarget, openPalette } from './actions.js';
import { AthenaHero, AthenaStarters, athenaAgent } from './athena-home.js';
import { AthenaHomeSections } from './athena-today.js';
import { AthenaBell } from './athena-bell.js';
import { newChatProject, isOwnAi } from './athena-pick.js';
import { ATHENA_AGENT } from './athena-kit.js';

const STARTERS = [
  ['pencil', 'Write', 'Help me write '],
  ['workspace', 'Code', 'Help me with this code: '],
  ['file-text', 'Analyze a file', null],
  ['sparkle', 'Brainstorm', 'Brainstorm ideas for '],
  ['list', 'Make a plan', 'Make a step-by-step plan for '],
];

export function Home() {
  const { config, chats, draftTarget, draftTemporary, draftProject, draftCwd, projects, products, selected, ai } = useStore((s) => ({
    config: s.config, chats: s.chats, draftTarget: s.draftTarget, draftTemporary: s.draftTemporary, draftProject: s.draftProject,
    draftCwd: s.draftCwd, projects: s.projects, products: s.config?.athena?.enabled ? s.athenaProjects : null,
    selected: s.athenaProject, ai: s.athenaAi }));
  const [target, setTarget] = useState(() => draftTarget || defaultTarget());
  const info = describeTarget(target, config);
  const [cwd, setCwd] = useState(draftCwd || info?.agent?.cwd || config?.workspace || '');
  const [agentConfig, setAgentConfig] = useState(() => (info?.agent ? startingConfig(info.agent.id) : null));
  const [draft, setProject] = useState(draftProject || null);
  // With Athena's products, the selected product's chat project (unless the person started this chat in one of their
  // own projects from the sidebar); without, whatever the chip says.
  const project = newChatProject({ draft, chatProjects: projects, products, selected });
  const temporary = !!draftTemporary;
  const chosen = projects.find((p) => p.id === project);
  useEffect(() => { if (draftTarget) setTarget(draftTarget); }, [draftTarget]);
  useEffect(() => { if (draftProject !== undefined) setProject(draftProject); }, [draftProject]);
  // A product's chats work in its folder (product_folders.py): another product selected brings its folder along.
  useEffect(() => { if (info?.agent && chosen?.folder) setCwd(chosen.folder); }, [chosen?.id, chosen?.folder]);
  useEffect(() => {
    if (!info?.agent) return;
    setCwd(store.get().draftCwd || chosen?.folder || info.agent.cwd);
    setAgentConfig(startingConfig(info.agent.id));
    store.set({ draftCwd: null });
  }, [target]);
  useEffect(() => { if (!target && config) setTarget(defaultTarget()); }, [config]);
  // Athena's own AI arrived after this draft was set up (or the draft still names a team model): start on theirs.
  useEffect(() => {
    if (!ai || info?.agent?.id !== ATHENA_AGENT) return;
    setAgentConfig((c) => (isOwnAi(c?.model) ? c : startingConfig(ATHENA_AGENT)));
  }, [ai]);
  // A product (a chat project) brings its folder and its default agent or model.
  const pickProject = (id) => {
    setProject(id);
    store.set({ draftProject: id });
    const p = projects.find((x) => x.id === id);
    if (p?.target && describeTarget(p.target, config) && !describeTarget(p.target, config).missing) setTarget(p.target);
    if (p?.folder) setCwd(p.folder);
  };
  const setDraft = (next) => { setAgentConfig(next); if (info?.agent) local.set(`agentConfig:${info.agent.id}`, next); };
  const nothing = config && config.models.length === 0 && config.agents.length === 0;
  const name = config?.user_name;
  const brand = config?.brand || {};
  const athena = !!config?.athena?.enabled;
  // In an Athena product, its own chats; elsewhere the latest ones.
  const recent = chats.filter((c) => !c.archived && (!athena || !chosen?.config?.athena_product || c.project_id === chosen.id)).slice(0, 3);
  const starter = ([, , text]) => (text
    ? () => window.dispatchEvent(new CustomEvent('awl:prefill', { detail: text }))
    : () => window.dispatchEvent(new Event('awl:upload')));
  // With Athena, the person's day sits around the composer: tiles right under it, then these (athena-today.js).
  const starters = nothing ? null : athena && athenaAgent(config) ? html`<${AthenaStarters} project=${project} />`
    : html`<div class="starters">${STARTERS.map((s) => html`<button class="chip big" key=${s[1]} onClick=${starter(s)}><${Icon} name=${s[0]} size=${15} />${s[1]}</button>`)}</div>`;
  return html`<div class=${cx('home', temporary && 'temporary')}>
    <header class="home-header">
      <button class="ib phone-only" aria-label="Open menu" onClick=${() => store.set({ drawer: true })}><${Icon} name="menu" /></button>
      <span style="flex: 1"></span>
      <button class=${cx('btn', temporary ? 'btn-p' : 'btn-g')} aria-pressed=${temporary} onClick=${() => store.set({ draftTemporary: !temporary })}
        title=${temporary ? 'Turn off temporary chat' : 'Start a chat that isn’t saved'}><${Icon} name="temporary" size=${15} />Temporary chat</button>
      ${athena ? html`<${AthenaBell} />`
        : html`<button class="ib" aria-label="Notifications" onClick=${() => navigate('#/settings/notifications')}><${Icon} name="notification" /></button>`}
    </header>
    <div class="home-scroll">
      <div class="home-inner">
        <div class="hero">
          ${temporary
            ? html`<span class="ico" style="width: 40px; height: 40px; border-radius: 12px"><${Icon} name="temporary" size=${20} /></span>
              <h1>Temporary chat</h1><p>Not saved, not in your history, and gone when you leave it. Agents still change files they’re allowed to.</p>`
            : athena && !nothing ? html`<${AthenaHero} />`
            : html`<${BrandLogo} size=${40} />
              <h1>${brand.greeting || `${greeting()}${name ? `, ${name}` : ''}`}</h1>
              <p>${nothing ? 'Connect a model or an agent in .env to start.' : 'Ask anything, or hand a task to an agent.'}</p>`}
        </div>
        ${nothing ? html`<${NoModels} />` : html`
          <${Composer} big target=${target} onTarget=${(t) => { setTarget(t); store.set({ draftTarget: t }); }} cwd=${cwd} onCwd=${setCwd}
            agentConfig=${agentConfig} onAgentConfig=${setDraft} project=${project} onProject=${pickProject} temporary=${temporary} />`}
        ${athena ? html`<${AthenaHomeSections} project=${project} temporary=${temporary} starters=${starters} />` : starters}
        ${recent.length > 0 && !temporary && html`<div class="recent">
          <div class="recent-head"><span class="ath-line"><span>Jump back in</span>${athena && chosen?.config?.athena_product && html`<span class="proj-chip">${chosen.name}</span>`}</span>
            <a href="#" onClick=${(e) => { e.preventDefault(); openPalette(); }}>All chats</a></div>
          <div class="tiles">${recent.map((chat) => html`<a class="tile" key=${chat.id} href=${`#/c/${chat.id}`}>
            <span class="tile-kind"><${Logo} name=${targetLogo(`${chat.kind}:${chat.target}`, config)} size=${14} icon=${chat.kind === 'agent' ? 'agent' : 'chat'} />
              ${chat.kind === 'agent' ? `${describeTarget(`agent:${chat.target}`, config)?.name || 'Agent'} · ${basename(chat.cwd)}` : describeTarget(`model:${chat.target}`, config)?.name || 'Chat'}</span>
            <span class="tile-title">${chat.title || 'New chat'}</span>
            <span class="tile-sub">${chat.waiting ? 'Waiting for you' : chat.running ? 'Replying now' : ago(chat.updated_at)}</span>
          </a>`)}</div>
        </div>`}
      </div>
    </div>
  </div>`;
}

function NoModels() {
  return html`<div class="no-models">
    <span class="ico" style="width: 44px; height: 44px; border-radius: 12px"><${Icon} name="model" size=${20} /></span>
    <div><div style="font-size: 16px; font-weight: 600">No models or agents yet</div>
      <div style="font-size: 13.5px; color: var(--tx-3); max-width: 420px">Add a model provider (PROVIDER_*) or an agent (AGENT_*) to the server’s .env file, then restart it.</div></div>
    <div style="display: flex; gap: 8px"><button class="btn btn-p" onClick=${() => navigate('#/settings/providers')}>See how to connect one</button></div>
  </div>`;
}
