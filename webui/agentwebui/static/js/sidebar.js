// Sidebar (Main, Home, Sidebar states and Organize chats boards), the 56px rail when collapsed, and the drawer on
// small screens. With Athena (ATHENA_URL) it carries the owl, the person's product switcher (the one product
// selection, athena-product.js), the Athena tab with what needs them, and their products as the chat's products.
import { pageHref } from './athena-embed.js';
import { html, useState, useRef, useEffect, store, useStore, cx, dayGroup, navigate, mod, api, toast, local } from './lib.js';
import { Icon } from './icons.js';
import { Logo, targetLogo } from './logos.js';
import { BrandLogo } from './brand.js';
import { Menu, MenuItem, MenuSep, confirm, useToggle } from './ui.js';
import { renameChat, deleteChat, openPalette, openPicker, toggleSidebar, newChat, pinChat, archiveChat, cloneChat, exportChat, resetSession } from './actions.js';
import { startInProject } from './projects.js';
import { OwlMark, consoleHref } from './athena-kit.js';
import { ProductPicker, ProductLogo, pickProduct, chatProjectFor, linkedTo } from './athena-product.js';
import { canShare, leaveChat, personName, loadPeople } from './athena-share.js';
import { productOfChat } from './athena-pick.js';
import { split } from './hidden.js';

// Of the replies under way, only what the list shows: whether each is running or waiting for you, as a short string per
// chat id. A streaming reply changes the store every frame, and this stays equal, so the sidebar doesn't re-render.
function liveFlags(s) {
  const flags = {};
  for (const [id, l] of Object.entries(s.live || {})) {
    if (l?.running || l?.waiting) flags[id] = `${l.running ? 'running' : ''} ${l.waiting ? 'waiting' : ''}`.trim();
  }
  return flags;
}

export function Sidebar({ drawer = false }) {
  const { chats, route, config, projects, athenaProjects, athenaProject, needs } = useStore((s) => ({ chats: s.chats, route: s.route,
    config: s.config, projects: s.projects, athenaProjects: s.config?.athena?.enabled ? s.athenaProjects : null,
    athenaProject: s.athenaProject, needs: s.athenaNeeds ?? s.athenaPending }));
  const live = useStore(liveFlags);
  const gone = useStore((s) => s.chatPrefs?.hiddenProviders);
  const folders = useStore((s) => s.productFolders?.products);
  const [showArchived, setShowArchived] = useState(false);
  const [open, setOpen] = useState(() => local.get('openProjects', {}));
  const close = () => store.set({ drawer: false });
  const go = (hash) => { close(); navigate(hash); };
  // Athena: chats someone shared with this person get their own list, apart from their own chats.
  const shared = chats.filter((c) => c.mine === false);
  useEffect(() => { if (shared.length) loadPeople(); }, [shared.length > 0]);
  const own = chats.filter((c) => c.mine !== false);
  const active = own.filter((c) => !c.archived);
  const archived = own.filter((c) => c.archived);
  const pinned = active.filter((c) => c.pinned);
  const projectIds = new Set(projects.map((p) => p.id));
  // Athena's products come first, each with the chat project linked to it; a chat project linked to a product this
  // person can't see is left out, and so are its chats.
  const athenaRows = (athenaProjects || []).map((product) => ({ product, chatProject: linkedTo(product, projects) }));
  const mine = new Set(athenaRows.map((r) => r.chatProject?.id).filter(Boolean));
  const ownProjects = projects.filter((p) => !p.config?.athena_product || (!athenaProjects && !mine.has(p.id)));
  const hidden = new Set(projects.filter((p) => p.config?.athena_product && athenaProjects && !mine.has(p.id)).map((p) => p.id));
  const loose = active.filter((c) => !c.pinned && !projectIds.has(c.project_id) && !hidden.has(c.project_id));
  const groups = [];
  for (const chat of loose) {
    const name = dayGroup(chat.updated_at);
    let group = groups.find((g) => g.name === name);
    if (!group) groups.push(group = { name, chats: [] });
    group.chats.push(chat);
  }
  const current = route.name === 'chat' ? route.id : null;
  const [agents] = split(config?.agents || [], gone, 'agent'); // without the ones this person hid
  const brand = config?.brand || {};
  const toggleProject = (id, was = !!open[id]) => { const next = { ...open, [id]: !was }; setOpen(next); local.set('openProjects', next); };
  // A chat outside its product's list (Pinned, Shared with you, Archived) shows its product's logo, so it's clear
  // which product it is in; inside the product's list it shows its agent.
  const row = (chat, _i, _all, nested = false) => html`<${ChatRow} key=${chat.id} chat=${chat} on=${chat.id === current} live=${live[chat.id]}
    product=${nested ? null : productOfChat(chat, projects, athenaProjects)} go=${() => go(`#/c/${chat.id}`)} />`;
  const nestedRow = (chat) => row(chat, 0, null, true);
  return html`<aside class=${cx('side', drawer && 'drawer')} aria-label=${drawer ? 'Menu' : 'Sidebar'}>
    <div class="side-head">
      ${config?.athena?.enabled ? html`<${OwlMark} size=${26} />` : html`<${BrandLogo} size=${22} />`}
      <span class="brand">${brand.name || 'AgentWebUI'}</span>
      ${drawer
        ? html`<button class="ib" aria-label="Close menu" onClick=${close}><${Icon} name="close" /></button>`
        : html`<button class="ib" aria-label="Collapse sidebar" title=${`Collapse sidebar  ${mod}\\`} onClick=${toggleSidebar}><${Icon} name="panel" /></button>`}
    </div>
    ${config?.athena?.enabled && html`<${ProductPicker} variant="side" onPicked=${(p) => p && setOpen((o) => ({ ...o, [`athena:${p.id}`]: true }))} />`}
    <div class="side-group" style="margin-top: 6px">
      <button class=${cx('nav', route.name === 'home' && 'on')} style="color: var(--tx)" aria-current=${route.name === 'home' ? 'page' : undefined}
        onClick=${() => { close(); newChat(undefined, { project: null }); }}><${Icon} name="new-chat" /><span class="t">New chat</span><span class="kbd">${mod}N</span></button>
      <button class="nav" onClick=${() => { close(); openPalette(); }}><${Icon} name="search" /><span class="t">Search</span><span class="kbd">${mod}K</span></button>
    </div>
    <div class="side-group" style="margin-top: 10px">
      ${config?.athena?.enabled && html`<button class=${cx('nav', route.name === 'athena' && 'on')} aria-current=${route.name === 'athena' ? 'page' : undefined} onClick=${() => go('#/athena')}>
        <${OwlMark} size=${18} /><span class="t">Athena</span>${needs > 0 && html`<span class="ncount" aria-label=${`${needs} need${needs === 1 ? 's' : ''} you`}>${needs}</span>`}</button>`}
      ${config?.roots?.length > 0 && html`<button class=${cx('nav', route.name === 'files' && 'on')} onClick=${() => go('#/files')}><${Icon} name="folder" /><span class="t">Files</span></button>`}
      <button class="nav" onClick=${() => { close(); openPicker({ tab: 'agents' }); }}><${Icon} name="agent" /><span class="t">Agents</span>${agents.length > 0 && html`<span class="count">${agents.length}</span>`}</button>
    </div>
    <div class="side-list">
      ${drawer && agents.length > 0 && html`<div class="lbl">Agents</div>
        ${agents.map((a) => html`<button class="nav" key=${a.id} onClick=${() => { close(); newChat(`agent:${a.id}`); }}>
          <span class="dot" style=${`animation: none; background: ${a.running ? 'var(--ok)' : 'var(--tx-3)'}`}></span>
          <span class="t">${a.name}</span><span class="count">${a.running ? 'running' : 'idle'}</span></button>`)}`}
      ${showArchived ? html`
        <div class="lbl" style="display: flex; align-items: center"><span style="flex: 1">Archived</span>
          <button class="btn btn-g btn-sm" style="height: 22px; padding: 0 6px" onClick=${() => setShowArchived(false)}>Done</button></div>
        ${archived.length === 0 && html`<div class="side-empty"><${Icon} name="archive" size=${18} />Nothing archived.</div>`}
        ${archived.map(row)}` : html`
        ${athenaRows.length + ownProjects.length > 0 && html`<div class="lbl">Products</div>`}
        ${athenaRows.map(({ product, chatProject }) => {
          const key = `athena:${product.id}`;
          const inside = chatProject ? active.filter((c) => c.project_id === chatProject.id && !c.pinned) : [];
          const shown = open[key] ?? product.id === athenaProject;
          return html`<div key=${key}>
            <${AthenaProjectRow} product=${product} current=${product.id === athenaProject} open=${shown} count=${inside.length} folder=${config?.roots?.length > 0 && (folders?.find((f) => f.id === product.id)?.path || chatProject?.folder)}
              onToggle=${() => { if (product.id !== athenaProject) pickProduct(product); toggleProject(key, shown); }}
              onNew=${async () => { close(); const p = await chatProjectFor(product).catch(() => null); if (p) { pickProduct(product); startInProject(p); } }} />
            ${shown && html`<div class="side-nest">${inside.map(nestedRow)}${!inside.length && html`<div class="side-empty" style="padding: 6px 10px; align-items: flex-start">No chats yet.</div>`}</div>`}
          </div>`;
        })}
        ${ownProjects.length > 0 && html`
          ${ownProjects.map((p) => {
            const inside = active.filter((c) => c.project_id === p.id && !c.pinned);
            return html`<div key=${p.id}>
              <${ProjectRow} project=${p} open=${!!open[p.id]} count=${inside.length} onToggle=${() => toggleProject(p.id)} onNew=${() => { close(); startInProject(p); }} />
              ${open[p.id] && html`<div class="side-nest">${inside.map(row)}${!inside.length && html`<div class="side-empty" style="padding: 6px 10px; align-items: flex-start">No chats yet.</div>`}</div>`}
            </div>`;
          })}`}
        ${pinned.length > 0 && html`<div class="lbl">Pinned</div>${pinned.map(row)}`}
        ${shared.length > 0 && html`<div class="lbl">Shared with you</div>${shared.map(row)}`}
        ${active.length === 0 && html`<div class="side-empty"><${Icon} name="chat" size=${18} />Your chats will show up here.</div>`}
        ${groups.map((g) => html`<div key=${g.name}><div class="lbl">${g.name}</div>${g.chats.map(row)}</div>`)}
        ${archived.length > 0 && html`<button class="nav" style="margin-top: 8px; color: var(--tx-3)" onClick=${() => setShowArchived(true)}><${Icon} name="archive" /><span class="t">Archived</span><span class="count">${archived.length}</span></button>`}`}
    </div>
    <${Account} />
  </aside>`;
}

function ProjectRow({ project, open, count, onToggle, onNew }) {
  const menu = useToggle();
  return html`<div class=${cx('row-wrap', menu.open && 'menu-open')}>
    <button class="nav" aria-expanded=${open} onClick=${onToggle} title=${project.folder || project.name}>
      <${Icon} name="chevron-right" size=${14} class="chev" style=${open ? 'transform: rotate(90deg)' : ''} />
      <${Icon} name="layers" size=${15} /><span class="t">${project.name}</span>${count > 0 && html`<span class="count">${count}</span>`}</button>
    <button class="row-more" ref=${menu.ref} aria-label=${`Actions for ${project.name}`} aria-haspopup="menu" onClick=${menu.toggle}><${Icon} name="more" size=${14} /></button>
    ${menu.open && html`<${Menu} anchor=${menu.ref} onClose=${menu.close} label="Product actions" width=${210}>
      <${MenuItem} icon="new-chat" onClick=${onNew}>New chat in product<//>
      ${project.folder && store.get().config?.roots?.length > 0 && html`<${MenuItem} icon="folder-open" onClick=${() => navigate(`#/files?path=${encodeURIComponent(project.folder)}`)}>Open its folder<//>`}
      <${MenuItem} icon="edit" onClick=${() => store.set({ overlay: { type: 'project', project } })}>Edit product…<//>
    <//>`}
  </div>`;
}

// An Athena product in the sidebar: its logo, its chats here, a new chat in it, and its folder (product_folders.py).
// The product itself is Athena's, so it's changed in the console, not here.
function AthenaProjectRow({ product, current, open, count, folder, onToggle, onNew }) {
  const menu = useToggle();
  const page = pageHref(`/products/${encodeURIComponent(product.id)}`);
  return html`<div class=${cx('row-wrap', menu.open && 'menu-open')}>
    <button class=${cx('nav', current && 'on')} aria-expanded=${open} aria-current=${current ? 'true' : undefined} onClick=${onToggle} title=${product.name}>
      <${Icon} name="chevron-right" size=${14} class="chev" style=${open ? 'transform: rotate(90deg)' : ''} />
      <${ProductLogo} project=${product} size=${20} /><span class="t">${product.name}</span>${count > 0 && html`<span class="count">${count}</span>`}</button>
    <button class="row-more" ref=${menu.ref} aria-label=${`Actions for ${product.name}`} aria-haspopup="menu" onClick=${menu.toggle}><${Icon} name="more" size=${14} /></button>
    ${menu.open && html`<${Menu} anchor=${menu.ref} onClose=${menu.close} label="Product actions" width=${220}>
      <${MenuItem} icon="new-chat" onClick=${onNew}>New chat in product<//>
      ${folder && html`<${MenuItem} icon="folder-open" onClick=${() => { store.set({ drawer: false }); navigate(`#/files?path=${encodeURIComponent(folder)}`); }}>Open files<//>`}
      ${page && html`<${MenuItem} icon="layers" onClick=${() => { store.set({ drawer: false }); navigate(page); }}>Product settings<//>`}
    <//>`}
  </div>`;
}

// `live`: what liveFlags says of this chat's reply ('running', 'waiting', both, or nothing).
function ChatRow({ chat, on, live = '', go, product }) {
  const menu = useToggle();
  const [renaming, setRenaming] = useState(false);
  // What is typed in the rename box is its own: the list re-renders on every poll, and must not put the old title back.
  const [draft, setDraft] = useState('');
  const ended = useRef(false); // Enter or Escape ends it, and the blur that follows must not end it a second time
  const input = useRef(null);
  useEffect(() => { if (renaming) { input.current?.focus(); input.current?.select(); } }, [renaming]);
  const running = chat.running || live.includes('running');
  const waiting = (chat.waiting || live.includes('waiting')) && chat.mine !== false; // a shared chat waits on its owner, not you
  const people = useStore((s) => s.people);
  const startRename = () => { setDraft(chat.title || ''); ended.current = false; setRenaming(true); };
  const finish = async (save) => {
    if (ended.current) return;
    ended.current = true;
    const title = draft.trim();
    setRenaming(false);
    if (save && title && title !== chat.title) await renameChat(chat.id, title);
  };
  if (renaming) {
    return html`<div class="rename">
      <label class="sr" for=${`rn-${chat.id}`}>Chat title</label>
      <input id=${`rn-${chat.id}`} ref=${input} class="bare" value=${draft} onInput=${(e) => setDraft(e.target.value)}
        onKeyDown=${(e) => { if (e.key === 'Enter') finish(true); if (e.key === 'Escape') { e.stopPropagation(); finish(false); } }}
        onBlur=${() => finish(true)} />
    </div>`;
  }
  return html`<div class=${cx('row-wrap', menu.open && 'menu-open')}>
    <a class=${cx('nav', on && 'on')} href=${`#/c/${chat.id}`} aria-current=${on ? 'page' : undefined}
      onClick=${(e) => { e.preventDefault(); go(); }} title=${chat.title || 'New chat'}>
      <span class="row-mark" title=${product ? product.name : undefined}>${product
        ? html`<${ProductLogo} project=${product} size=${14} />`
        : html`<${Logo} name=${targetLogo(`${chat.kind}:${chat.target}`, store.get().config)} size=${14} icon=${chat.kind === 'agent' ? 'agent' : 'chat'} />`}</span>
      <span class="t">${chat.title || 'New chat'}</span>
      ${chat.mine === false && html`<span class="count" title=${`Shared by ${personName(chat.owner, people)}`}>${personName(chat.owner, people).split(' ')[0]}</span>`}
      ${chat.shared_with?.length > 0 && html`<span title=${`Shared with ${chat.shared_with.length}`} style="display: inline-flex; color: var(--tx-3)"><${Icon} name="users" size=${13} /></span>`}
      ${waiting
        ? html`<span class="dot" title="Waiting for you" style="background: var(--warn)"></span>`
        : running && html`<span class="dot" title="Replying" style="background: var(--ac-tx)"></span>`}
    </a>
    <button class="row-more" ref=${menu.ref} aria-label=${`Actions for ${chat.title || 'New chat'}`} aria-haspopup="menu"
      aria-expanded=${menu.open} onClick=${menu.toggle}><${Icon} name="more" size=${14} /></button>
    ${menu.open && chat.mine === false && html`<${Menu} anchor=${menu.ref} onClose=${menu.close} label="Chat actions" width=${210}>
      <${MenuItem} icon="clone" onClick=${() => cloneChat(chat.id)}>Make a copy<//>
      <${MenuItem} icon="export" onClick=${() => exportChat(chat.id, 'md')}>Export as Markdown<//>
      <${MenuSep} />
      <${MenuItem} icon="close" onClick=${() => leaveChat(chat)}>Remove from my list<//>
    <//>`}
    ${menu.open && chat.mine !== false && html`<${Menu} anchor=${menu.ref} onClose=${menu.close} label="Chat actions" width=${210}>
      <${MenuItem} icon="edit" onClick=${startRename}>Rename<//>
      ${canShare(chat) && html`<${MenuItem} icon="users" onClick=${() => store.set({ overlay: { type: 'share', chat } })}>${chat.shared_with.length ? `Shared with ${chat.shared_with.length}…` : 'Share…'}<//>`}
      <${MenuItem} icon="pin" onClick=${() => pinChat(chat.id, !chat.pinned)}>${chat.pinned ? 'Unpin' : 'Pin'}<//>
      <${MenuItem} icon="layers" onClick=${() => store.set({ overlay: { type: 'move', chat } })}>Move to product…<//>
      <${MenuItem} icon="clone" onClick=${() => cloneChat(chat.id)}>Clone<//>
      <${MenuItem} icon="export" onClick=${() => exportChat(chat.id, 'md')}>Export as Markdown<//>
      <${MenuItem} icon="archive" onClick=${() => archiveChat(chat.id, !chat.archived)}>${chat.archived ? 'Unarchive' : 'Archive'}<//>
      <${MenuSep} />
      <${MenuItem} icon="delete" danger onClick=${() => confirm({
        title: 'Delete this chat?', danger: true, action: 'Delete chat',
        body: `“${chat.title || 'New chat'}” and its messages are removed for good.`,
        onConfirm: () => deleteChat(chat.id),
      })}>Delete…<//>
    <//>`}
  </div>`;
}

function Account() {
  const { config, passwordRequired, athenaUser, consoleUrl, me } = useStore((s) => ({
    config: s.config, passwordRequired: s.passwordRequired, athenaUser: s.athenaUser, consoleUrl: s.consoleUrl, me: s.athenaMe }));
  const menu = useToggle();
  const [noPhoto, setNoPhoto] = useState(false);
  const name = athenaUser?.name || athenaUser?.email || config?.user_name || 'You';
  // The photo from Athena's profile (me/profile): a web address, or a path on the console; else initials.
  const photo = !noPhoto && me?.avatar_url ? (/^https?:\/\//i.test(me.avatar_url) ? me.avatar_url : String(me.avatar_url).startsWith('/') ? consoleHref(me.avatar_url) : null) : null;
  const initials = String(me?.initials || name.slice(0, 1)).slice(0, 2).toUpperCase();
  const profile = athenaUser && pageHref('/account/profile');
  const signOut = async () => {
    await api('/api/logout', { method: 'POST' }).catch(() => {});
    resetSession(); // the next person on this browser starts from a blank page
    store.set({ signedIn: false });
    toast('Signed out.');
  };
  const to = (hash) => { store.set({ drawer: false }); navigate(hash); };
  return html`<div class="side-foot">
    <button class="account" ref=${menu.ref} aria-haspopup="menu" aria-expanded=${menu.open} onClick=${menu.toggle}>
      ${photo ? html`<img class="avatar" src=${photo} alt="" onError=${() => setNoPhoto(true)} />` : html`<span class="avatar">${initials}</span>`}
      <span class="who"><span class="n">${name}</span><span class="r">${athenaUser?.role_label || (passwordRequired ? 'Signed in' : 'On this computer')}</span></span>
      <${Icon} name="chevrons-v" style="color: var(--tx-3)" />
    </button>
    ${menu.open && html`<${Menu} anchor=${menu.ref} onClose=${menu.close} label="Account" width=${240} up=${true}>
      <${MenuItem} icon="settings" onClick=${() => to('#/settings/chat')}>Settings<//>
      <${MenuItem} icon="palette" onClick=${() => to('#/settings/appearance')}>Appearance<//>
      <${MenuItem} icon="plug" onClick=${() => to('#/settings/providers')}>Providers and agents<//>
      ${config?.roots?.length > 0 && html`<${MenuItem} icon="folder" onClick=${() => to('#/files')}>Files<//>`}
      <${MenuItem} icon="key" keys="?" onClick=${() => store.set({ overlay: { type: 'shortcuts' } })}>Keyboard shortcuts<//>
      ${(athenaUser || consoleUrl) && html`<${MenuSep} />`}
      ${profile && html`<${MenuItem} icon="person" onClick=${() => { store.set({ drawer: false }); navigate(profile); }}>Your profile<//>`}
      ${athenaUser && html`<${MenuItem} icon="sparkle" onClick=${() => to(pageHref('/account/ai'))}>Your accounts<//>`}
      ${config?.athena?.enabled && html`<${MenuItem} icon="info" onClick=${() => to('#/athena/guide')}>How Athena works<//>`}
      ${consoleUrl && html`<${MenuItem} icon="link" onClick=${() => window.open(consoleUrl, '_blank', 'noopener')}>Open console<//>`}
      ${athenaUser && html`<${MenuItem} icon="locked" onClick=${() => store.set({ changingPassword: true })}>Change password<//>`}
      ${passwordRequired && html`<${MenuSep} /><${MenuItem} icon="signout" onClick=${signOut}>Sign out<//>`}
    <//>`}
  </div>`;
}

export function Rail() {
  const { route, config } = useStore((s) => ({ route: s.route, config: s.config }));
  return html`<nav class="rail" aria-label="Sidebar (collapsed)">
    ${config?.athena?.enabled ? html`<span style="margin: 7px 0 8px; display: inline-flex"><${OwlMark} size=${26} label=${config?.brand?.name || 'Athena'} /></span>`
      : html`<${BrandLogo} size=${22} alt=${config?.brand?.name || 'AgentWebUI'} style="margin: 9px 0 10px" />`}
    <button class="ib" aria-label="Expand sidebar" title=${`Expand sidebar  ${mod}\\`} onClick=${toggleSidebar}><${Icon} name="panel" /></button>
    <button class=${cx('ib', route.name === 'home' && 'on')} aria-label="New chat" title=${`New chat  ${mod}N`} onClick=${() => newChat()}><${Icon} name="new-chat" /></button>
    <button class="ib" aria-label="Search" title=${`Search  ${mod}K`} onClick=${openPalette}><${Icon} name="search" /></button>
    ${config?.athena?.enabled && html`<button class=${cx('ib', route.name === 'athena' && 'on')} aria-label="Athena" title="Athena" onClick=${() => navigate('#/athena')}><${OwlMark} size=${20} /></button>`}
    ${config?.roots?.length > 0 && html`<button class=${cx('ib', route.name === 'files' && 'on')} aria-label="Files" title="Files" onClick=${() => navigate('#/files')}><${Icon} name="folder" /></button>`}
    <button class="ib" aria-label="Agents" title="Agents" onClick=${() => openPicker({ tab: 'agents' })}><${Icon} name="agent" /></button>
    <span style="flex: 1"></span>
    <button class="ib" aria-label="Settings" title="Settings" onClick=${() => navigate('#/settings/chat')}><${Icon} name="settings" /></button>
  </nav>`;
}
