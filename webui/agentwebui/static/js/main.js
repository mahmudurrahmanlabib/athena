// Boot, layout and global keys. The page opens straight into chat; a password, when set in .env, comes first.
import { html, render, useEffect, store, useStore, local, cx, api } from './lib.js';
import { applyPrefs, loadPrefs, loadChatPrefs } from './prefs.js';
import { Sidebar, Rail } from './sidebar.js';
import { Home } from './home.js';
import { ChatScreen } from './chat.js';
import { Settings } from './settings.js';
import { ModelPicker } from './picker.js';
import { Palette, Shortcuts } from './palette.js';
import { Confirm, Toasts, Dialog, closeTopLayer } from './ui.js';
import { Icon } from './icons.js';
import { SignIn, Forgot, ChangePassword, SystemState, OfflineBanner, Loading } from './states.js';
import { FilesScreen, FilePicker } from './files.js';
import { AthenaScreen } from './athena.js';
import { ProjectDialog, MoveDialog } from './projects.js';
import { ShareDialog } from './athena-share.js';
import { loadAthena } from './athena-home.js';
import { loadVoice } from './athena-voice.js';
import { createLanding } from './athena-landing.js';
import { VoiceMode } from './voice.js';
import { followChecks, setChats, loadChats, onRoute, newChat, openPalette, openPicker, toggleSidebar, stop, renameChat, chatTarget, switchModel, resetSession } from './actions.js';

const prefs = loadPrefs();
store.set({ prefs, chatPrefs: loadChatPrefs(), sidebar: local.get('sidebar', 'open') });
applyPrefs(prefs);
// With Athena, signing in lands on the chat's home unless the page was opened with a deep link (athena-landing.js).
const landing = createLanding(location.hash);

function Overlay() {
  const overlay = useStore((s) => s.overlay);
  if (!overlay) return null;
  const close = () => store.set({ overlay: null });
  switch (overlay.type) {
    case 'picker': return html`<${ModelPicker} ...${overlay} onClose=${close} />`;
    case 'palette': return html`<${Palette} onClose=${close} />`;
    case 'shortcuts': return html`<${Shortcuts} onClose=${close} />`;
    case 'confirm': return html`<${Confirm} ...${overlay} onClose=${close} />`;
    case 'rename': return html`<${Rename} ...${overlay} onClose=${close} />`;
    case 'files': return html`<${FilePicker} ...${overlay} onClose=${() => store.set({ overlay: overlay.back || null })} />`;
    case 'save': return html`<${FilePicker} mode="save" start=${overlay.folder} name=${overlay.name} content=${overlay.content} onClose=${close} />`;
    case 'project': return html`<${ProjectDialog} project=${overlay.project} moveChat=${overlay.moveChat} onClose=${close} />`;
    case 'move': return html`<${MoveDialog} chat=${overlay.chat} onClose=${close} />`;
    case 'share': return html`<${ShareDialog} chat=${overlay.chat} onClose=${close} />`;
    case 'image': return html`<${Lightbox} ...${overlay} onClose=${close} />`;
    default: return null;
  }
}

// An image made in this page (blob:) keeps the page's origin when opened on its own, and an SVG opened as a page runs
// its script, so those never get Open (a data: address can't be opened from a link anyway).
function Lightbox({ src, alt, noOpen, onClose }) {
  const canOpen = !noOpen && !/^(blob|data):/i.test(String(src || ''));
  return html`<${Dialog} onClose=${onClose} label=${alt || 'Image'} width=${1100} class="lightbox">
    <div class="lb-head"><span class="g">${alt || 'Image'}</span>
      <a class="btn btn-g btn-sm" href=${src} download=${alt || 'image'}><${Icon} name="download" size=${14} />Download</a>
      ${canOpen && html`<a class="btn btn-g btn-sm" href=${src} target="_blank" rel="noopener">Open</a>`}
      <button class="ib" aria-label="Close" onClick=${onClose} data-autofocus><${Icon} name="close" /></button></div>
    <div class="lb-body"><img src=${src} alt=${alt || ''} /></div>
  <//>`;
}

function Voice() {
  const voice = useStore((s) => s.voice);
  if (!voice?.active) return null;
  return html`<${VoiceMode} target=${voice.target} onSend=${voice.send} onClose=${() => store.set({ voice: null })} />`;
}

function Rename({ id, title, onClose }) {
  let value = title;
  const save = () => { if (value.trim()) renameChat(id, value.trim()); onClose(); };
  return html`<${Dialog} onClose=${onClose} label="Rename chat" width=${420}>
    <div class="dh"><div><h3>Rename chat</h3></div></div>
    <div class="db"><div class="f"><label for="rename">Title</label>
      <input id="rename" class="inp" value=${title} data-autofocus onInput=${(e) => { value = e.target.value; }} onKeyDown=${(e) => e.key === 'Enter' && save()} /></div></div>
    <div class="df"><button class="btn btn-g" onClick=${onClose}>Cancel</button><button class="btn btn-p" onClick=${save}>Rename chat</button></div>
  <//>`;
}

function Shell() {
  const { route, sidebar, drawer } = useStore((s) => ({ route: s.route, sidebar: s.sidebar, drawer: s.drawer }));
  const screen = route.name === 'home' ? html`<${Home} />`
    : route.name === 'chat' ? html`<${ChatScreen} />`
    : route.name === 'settings' ? html`<${Settings} />`
    : route.name === 'files' ? html`<${FilesScreen} />`
    : route.name === 'athena' ? html`<${AthenaScreen} />`
    : html`<${SystemState} kind="missing" />`;
  if (route.name === 'settings') return html`<div class="shell">${screen}</div>`;
  return html`<div class=${cx('shell', sidebar === 'rail' && 'collapsed')}>
    <a class="skip" href="#composer" onClick=${(e) => { e.preventDefault(); document.getElementById('composer')?.focus(); }}>Skip to message box</a>
    <div class="side-slot">${sidebar === 'rail' ? html`<${Rail} />` : html`<${Sidebar} />`}</div>
    <div class="rail-slot"><${Rail} /></div>
    ${drawer && html`<div class="scrim drawer-scrim" onClick=${() => store.set({ drawer: false })}></div><${Sidebar} drawer=${true} />`}
    <main class="main" id="main">
      <${OfflineBanner} />
      ${screen}
    </main>
  </div>`;
}

function App() {
  const { signedIn, config, bootError, mustChange, changingPassword, authView } = useStore((s) => ({
    signedIn: s.signedIn, config: s.config, bootError: s.bootError, mustChange: s.mustChange, changingPassword: s.changingPassword,
    authView: s.authMode === 'athena' ? s.authView : null }));
  useEffect(() => { if (signedIn === false || (signedIn && mustChange)) landing.signingIn(); }, [signedIn, mustChange]);
  useEffect(() => {
    const onHash = () => onRoute();
    window.addEventListener('hashchange', onHash);
    window.addEventListener('awl:signed-in', boot);
    boot();
    return () => window.removeEventListener('hashchange', onHash);
  }, []);
  useEffect(() => {
    const onKey = (e) => {
      const mod = e.metaKey || e.ctrlKey;
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || e.target.isContentEditable;
      if (e.key === 'Escape') {
        if (closeTopLayer()) { e.preventDefault(); return; }
        const { chat, live, drawer } = store.get();
        if (drawer) { store.set({ drawer: false }); return; }
        if (chat && live[chat.id]?.running && !typing) { stop(chat.id); return; }
      }
      if (!store.get().signedIn) return;
      if (mod && e.key.toLowerCase() === 'k') { e.preventDefault(); store.get().overlay?.type === 'palette' ? store.set({ overlay: null }) : openPalette(); }
      else if (mod && e.key.toLowerCase() === 'n' && !e.shiftKey) { e.preventDefault(); store.set({ overlay: null }); newChat(); }
      else if (mod && e.key.toLowerCase() === 'm') {
        e.preventDefault();
        const chat = store.get().chat;
        const route = store.get().route.name;
        // An agent chat's ⌘M opens the agent's own model menu; elsewhere, the model picker.
        if ((chat?.kind === 'agent' && route === 'chat') || (route === 'home' && store.get().draftTarget?.startsWith('agent:'))) window.dispatchEvent(new Event('awl:model-menu'));
        else openPicker(chat && route === 'chat' ? { value: chatTarget(chat), chat, onPick: (t) => switchModel(chat.id, t) } : {});
      }
      else if (mod && e.key === '\\') { e.preventDefault(); toggleSidebar(); }
      else if (e.key === '?' && !typing && !mod) { e.preventDefault(); store.set({ overlay: { type: 'shortcuts' } }); }
    };
    window.addEventListener('keydown', onKey);
    const online = () => { store.set({ offline: false }); loadChats(); };
    const offline = () => store.set({ offline: true });
    window.addEventListener('online', online);
    window.addEventListener('offline', offline);
    const poll = setInterval(() => { if (store.get().signedIn && !document.hidden) loadChats(); }, 15000);
    return () => { window.removeEventListener('keydown', onKey); clearInterval(poll); };
  }, []);
  if (bootError) return html`<${SystemState} kind="error" detail=${bootError} />`;
  if (signedIn === false) return html`${authView === 'forgot' ? html`<${Forgot} />` : html`<${SignIn} />`}<${Toasts} />`;
  if (signedIn && (mustChange || changingPassword)) return html`<${ChangePassword} forced=${mustChange} /><${Toasts} />`;
  if (!config) return html`<${Loading} />`;
  return html`<${Shell} /><${Overlay} /><${Voice} /><${Toasts} />`;
}

// One request (GET /api/bootstrap) before the home screen: the sign-in state and, once signed in, the config, the
// chats and the projects. Each request is about a second on a distant link, so they are not asked one after another.
async function boot() {
  try {
    const { session, config, chats: listed, chats_etag: etag, projects } = await api('/api/bootstrap');
    // Someone else signed in on this browser (the last person's session ran out rather than being signed out): start
    // from a blank page, so nothing of theirs shows. The default instructions are each person's own (prefs.js).
    const before = store.get().athenaUser?.id ?? null;
    if (before !== null && before !== (session.user?.id ?? null)) resetSession();
    store.set({ passwordRequired: session.password_required, emailRequired: session.email_required, signedIn: session.signed_in,
      authMode: session.mode || 'password', athenaUser: session.user || null, consoleUrl: session.console_url || null,
      oneSignIn: !!session.one_sign_in, mustChange: !!session.must_change_password });
    if (session.signed_in) store.set({ authView: null, chatPrefs: loadChatPrefs() });
    if (!session.signed_in || session.must_change_password) return;
    setChats(listed, etag); // the list first, so the screens that the config opens never show an empty sidebar
    store.set({ projects, config });
    followChecks(config);
    brandDefaults(config.brand);
    if (config.athena?.enabled) loadAthena().catch(() => {}); // the person's projects, profile and what needs them; not waited for
    if (config.athena?.enabled) loadVoice(); // the team's ElevenLabs voice for read aloud and dictation, if set up
    const { chats, chatPrefs } = store.get();
    const landed = landing.arrive({ athena: !!config.athena?.enabled });
    if (landed && location.hash !== landed) history.replaceState(null, '', landed);
    const ask = (new URLSearchParams(location.hash.split('?')[1] || '').get('ask') || '').trim();
    if (ask && !location.hash.replace(/^#\/?/, '').split('?')[0]) {
      history.replaceState(null, '', '#/');
      store.set({ pendingAsk: ask.slice(0, 4000), pendingAskSend: false }); // a link fills the box, never sends
    } else if (!landed && !location.hash.replace(/^#\/?/, '') && chatPrefs.startPage === 'last' && chats.find((c) => !c.archived)) {
      history.replaceState(null, '', `#/c/${chats.find((c) => !c.archived).id}`);
    }
    await onRoute();
  } catch (e) {
    if (e.status === 401) return;
    store.set(e.status === 0 ? { offline: true, bootError: e.message } : { bootError: e.message });
  }
}

// BRAND_THEME and BRAND_ACCENT in .env are where a browser starts; its own appearance choice wins once made.
function brandDefaults(brand) {
  if (!brand || local.get('appearance', null)) return;
  const next = { ...store.get().prefs };
  if (['dark', 'light', 'system', 'graphite', 'terminal', 'paper', 'hc'].includes(brand.theme)) next.theme = brand.theme;
  if (/^#[0-9a-f]{6}$/i.test(brand.accent || '')) Object.assign(next, { theme: 'custom', base: brand.theme === 'light' ? 'light' : 'dark', custom: brand.accent.toLowerCase() });
  store.set({ prefs: next });
  applyPrefs(next);
}

window.addEventListener('error', (e) => console.error(e.error || e.message));
render(html`<${App} />`, document.getElementById('root'));
export { Icon };
