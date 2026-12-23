// Command palette ⌘K (Command palette board): actions, Athena's records (athena-search.js), chats (titles and message
// text), and settings.
import { html, useState, useEffect, useRef, store, useStore, api, navigate, dayGroup, mod, cx } from './lib.js';
import { split } from './hidden.js';
import { Icon } from './icons.js';
import { Dialog } from './ui.js';
import { newChat, openPicker, toggleSidebar, exportChat } from './actions.js';
import { setPrefs } from './prefs.js';
import { canAddProduct, addProduct } from './athena-product.js';
import { useAthenaSearch, resultHref, resultMeta, plain, holdFirst, SEARCH_ICONS } from './athena-search.js';

export function Palette({ onClose }) {
  const { chats, prefs, config } = useStore((s) => ({ chats: s.chats, prefs: s.prefs, config: s.config }));
  const [q, setQ] = useState('');
  const [found, setFound] = useState(null);
  const [picked, setPicked] = useState('');  // the row chosen with the arrows or the pointer; none: holdFirst()
  const held = useRef({ q: '', key: '' });
  const athena = useAthenaSearch(q, !!config?.athena?.enabled);
  const list = useRef(null);
  useEffect(() => {
    const needle = q.trim();
    if (needle.length < 2) { setFound(null); return undefined; }
    let live = true;  // an earlier search's answer can come after a later one's
    const timer = setTimeout(() => api('/api/search', { method: 'POST', body: { q: needle } })
      .then((d) => { if (live) setFound({ q: needle, chats: d }); }).catch(() => { if (live) setFound(null); }), 150);
    return () => { live = false; clearTimeout(timer); };
  }, [q]);
  const what = config?.athena?.enabled ? 'Search cases, knowledge, chats and settings' : 'Search chats, actions and settings';
  const light = ['light', 'paper'].includes(prefs.theme);
  const n = q.trim().toLowerCase();
  const actions = [
    { label: 'New chat', keys: `${mod}N`, icon: 'plus', run: () => newChat() },
    ...split(config?.agents || [], store.get().chatPrefs?.hiddenProviders, 'agent')[0].map((a) => ({ id: a.id, label: `New chat with ${a.name}`, icon: 'agent', run: () => newChat(`agent:${a.id}`) })),
    { label: 'New temporary chat', icon: 'temporary', run: () => newChat(undefined, { temporary: true }) },
    ...(canAddProduct() ? [{ label: 'New product', icon: 'layers', run: () => addProduct() }] : []),
    ...(config?.athena?.enabled ? [{ label: 'Open Athena', icon: 'shield', run: () => navigate('#/athena') },
      { label: 'How Athena works', icon: 'info', run: () => navigate('#/athena/guide') }] : []),
    ...(config?.roots?.length ? [{ label: 'Open files', icon: 'folder', run: () => navigate('#/files') }] : []),
    ...(store.get().chat && store.get().route.name === 'chat' ? [{ label: 'Export this chat as Markdown', icon: 'export', run: () => exportChat(store.get().chat.id, 'md') }] : []),
    { label: 'Switch model', keys: `${mod}M`, icon: 'sparkle', run: () => openPicker() },
    { label: 'Toggle sidebar', keys: `${mod}\\`, icon: 'panel', run: toggleSidebar },
    { label: light ? 'Switch to dark theme' : 'Switch to light theme', icon: light ? 'moon' : 'sun', run: () => setPrefs({ theme: light ? 'dark' : 'light' }) },
  ];
  const settings = [
    { label: 'Chat settings and defaults', icon: 'chat', run: () => navigate('#/settings/chat') },
    { label: 'Providers and agents', icon: 'plug', run: () => navigate('#/settings/providers') },
    { label: 'Voice', icon: 'mic', run: () => navigate('#/settings/voice') },
    { label: 'Notifications', icon: 'notification', run: () => navigate('#/settings/notifications') },
    { label: 'Workspaces & Git', icon: 'workspace', run: () => navigate('#/settings/workspaces') },
    { label: 'Appearance', icon: 'sun', run: () => navigate('#/settings/appearance') },
    { label: 'Keyboard shortcuts', keys: '?', icon: 'key', run: () => store.set({ overlay: { type: 'shortcuts' } }) },
  ];
  const match = (label) => !n || label.toLowerCase().includes(n);
  const chatItems = (found?.chats || chats.filter((c) => match(c.title || 'New chat')).slice(0, n ? 20 : 6)).map((c) => ({
    label: c.title || 'New chat', hint: c.snippet ? `  ·  ${c.snippet}` : `  ·  ${dayGroup(c.updated_at)}`, icon: c.kind === 'agent' ? 'agent' : 'chat',
    id: c.id, stale: !!found && found.q !== q.trim(), run: () => navigate(`#/c/${c.id}`),
  }));
  const records = athena.groups.map((g) => ({
    title: g.label,
    items: [...g.results.map((r) => ({
      key: `${g.type}-${r.id}`, label: plain(r.title), pieces: r.title, icon: SEARCH_ICONS[g.type], snippet: r.snippet, where: r.in, meta: resultMeta(r),
      stale: athena.stale, run: () => navigate(resultHref(r)),
    })), ...(g.more ? [{ key: `${g.type}-more`, label: `Show more ${g.label.toLowerCase()}`, icon: 'chevron-down', stays: true, stale: athena.stale, run: () => athena.more(g) }] : [])],
  }));
  const sections = [
    { title: 'Actions', items: actions.filter((a) => match(a.label)) },
    ...records,
    { title: 'Chats', items: chatItems },
    { title: 'Settings', items: settings.filter((a) => match(a.label)) },
  ].filter((s) => s.items.length);
  for (const s of sections) for (const it of s.items) it.key = it.key || `${s.title}-${it.id || it.label}`;
  const flat = sections.flatMap((s) => s.items);
  // By its key, not its place: Athena's results and chats arrive one after the other and push rows down.
  held.current = holdFirst(held.current, q, flat);
  const hot = Math.max(0, flat.findIndex((it) => it.key === (picked || held.current.key)));
  const step = (by) => {  // to the next row found for these words
    let i = hot + by;
    while (flat[i]?.stale) i += by;
    if (flat[i]) setPicked(flat[i].key);
  };
  useEffect(() => setPicked(''), [q]);
  useEffect(() => { list.current?.querySelector('[data-hot="1"]')?.scrollIntoView({ block: 'nearest' }); }, [hot]);
  const run = (item) => {
    if (item.stale) return;  // found for the words before the last keystroke
    if (item.stays) { item.run(); return; }
    onClose(); item.run();
  };
  const onKey = (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); step(1); }
    if (e.key === 'ArrowUp') { e.preventDefault(); step(-1); }
    if (e.key === 'Enter') {
      e.preventDefault();
      if (flat[hot]) run(flat[hot]);
      else if (q.trim() && !['busy', 'failed', 'short'].includes(athena.state)) { onClose(); newChat(); setTimeout(() => window.dispatchEvent(new CustomEvent('awl:prefill', { detail: q.trim() })), 50); }
    }
  };
  let index = -1;
  return html`<${Dialog} onClose=${onClose} label="Command palette" width=${640} top=${120}>
    <div onKeyDown=${onKey}>
      <div class="pal-search">
        <${Icon} name="search" size=${18} style="color: var(--tx-3)" />
        <label for="cq" class="sr">${what}</label>
        <input id="cq" class="bare" value=${q} onInput=${(e) => setQ(e.target.value)} placeholder=${`${what}…`} autocomplete="off" maxlength="200" data-autofocus
          role="combobox" aria-expanded="true" aria-controls="pal-list" aria-autocomplete="list" aria-activedescendant=${flat.length ? `pal-${hot}` : undefined} />
        <span class="kbd">Esc</span>
      </div>
      <div class="sr" role="status">${athena.state === 'done' && q.trim() ? `${flat.length} ${flat.length === 1 ? 'result' : 'results'}` : ''}</div>
      <div class="pal-list" id="pal-list" ref=${list} role="listbox" aria-label="Results" aria-busy=${athena.state === 'busy'}
        onMouseDown=${(e) => e.preventDefault() /* the cursor stays in the box, so typing goes on after "Show more" */}>
        ${sections.map((s) => html`<div key=${s.title} role="group" aria-label=${s.title}>
          <div class="pal-title" aria-hidden="true">${s.title}</div>
          ${s.items.map((it) => { index += 1; const i = index; return html`<button key=${it.key} id=${`pal-${i}`} class=${cx('row pal-row', it.meta && 'pal-rec', it.stale && 'pal-stale')} role="option" tabindex="-1" aria-selected=${i === hot}
            data-hot=${i === hot ? '1' : '0'} style=${i === hot ? 'background: var(--bg-active)' : ''} onMouseEnter=${() => !it.stale && setPicked(it.key)} onClick=${() => run(it)}>
            <span class="pal-ico"><${Icon} name=${it.icon} size=${15} /></span>
            ${it.meta ? html`<span class="pal-label"><b><${Marked} pieces=${it.pieces} /></b>
              ${it.snippet?.length > 0 && html`<small>${it.where ? `${it.where}: ` : ''}<${Marked} pieces=${it.snippet} /></small>`}<small class="pal-meta">${it.meta}</small></span>`
              : html`<span class="pal-label">${it.label}<span style="color: var(--tx-3)">${it.hint || ''}</span></span>`}
            ${it.keys && html`<span class="kbd">${it.keys}</span>`}
          </button>`; })}
        </div>`)}
        ${athena.state === 'busy' && !records.length && html`<div class="pal-note">Searching Athena…</div>`}
        ${athena.state === 'failed' && html`<div class="pal-note">Athena’s search didn’t work just now. <button class="linkish" onClick=${athena.retry}>Try again</button></div>`}
        ${athena.state === 'short' && flat.length === 0 && html`<div class="pal-note">Type one more letter to search.</div>`}
        ${flat.length === 0 && !['busy', 'failed', 'short'].includes(athena.state) && html`<div class="pal-empty">Nothing matches. Press <span class="kbd">↵</span> to ask about “${q}” in a new chat.</div>`}
      </div>
      <div class="pal-foot">
        <span><span class="kbd">↑↓</span>Move</span><span><span class="kbd">↵</span>Open</span>
        <span style="margin-left: auto"><span class="kbd">?</span>All shortcuts</span>
      </div>
    </div>
  <//>`;
}

// Text from Athena in pieces, the matching ones marked. Always as text: Preact escapes it.
const Marked = ({ pieces }) => (pieces || []).map((p) => (p.match ? html`<mark>${p.text}</mark>` : p.text));

export function Shortcuts({ onClose }) {
  const rows = [
    [`${mod}N`, 'New chat'], [`${mod}K`, 'Search'], [`${mod}M`, 'Switch model'],
    [`${mod}\\`, 'Collapse or expand the sidebar'], ['↵', 'Send, or allow the waiting request'], ['⇧↵', 'New line'],
    ['Esc', 'Stop the reply, or close the top layer'], ['?', 'This list'],
  ];
  return html`<${Dialog} onClose=${onClose} label="Keyboard shortcuts" width=${460}>
    <div class="dh"><span class="ico"><${Icon} name="key" /></span><div><h3>Keyboard shortcuts</h3><p>Work without the mouse.</p></div></div>
    <div class="db" style="gap: 0">${rows.map(([k, d]) => html`<div class="pr" key=${k}><span class="kbd" style="min-width: 52px; text-align: center">${k}</span><span>${d}</span></div>`)}</div>
    <div class="df"><button class="btn btn-p" data-autofocus onClick=${onClose}>Done</button></div>
  <//>`;
}
