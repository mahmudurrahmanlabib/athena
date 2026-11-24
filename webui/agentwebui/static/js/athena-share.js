// Private chats (Athena, round 10): with Athena sign-in a chat is its owner's. Its owner can share it with teammates,
// who may read it and make their own copy; they never write in it. People come from Athena's people/directory.
import { html, useState, useEffect, store, useStore, cx, api, toast, navigate } from './lib.js';
import { Icon } from './icons.js';
import { Dialog } from './ui.js';
import { loadChats } from './actions.js';

let asked = null;
// Everyone a chat can be shared with: [{id, name, email}], kept in store.people. Asked once per page load.
export function loadPeople(force = false) {
  if (asked && !force) return asked;
  const mine = asked = api('/api/athena/people/directory')
    .then((d) => { if (asked === mine) store.set({ people: d.people || [] }); return d.people || []; })
    .catch(() => { if (asked === mine) asked = null; return store.get().people || []; });
  return mine;
}

// Signing out: the next person asks for the directory again, as themselves.
export function forget() { asked = null; }

export const personName = (id, people = store.get().people) => people?.find((p) => p.id === id)?.name || id;

// Whether chats can be shared here: per-person sign-in (each chat has an owner).
export const canShare = (chat) => !!chat && chat.mine !== false && !chat.temporary && Array.isArray(chat.shared_with);

export async function leaveChat(chat) {
  try {
    await api(`/api/chats/${chat.id}/leave`, { method: 'POST' });
    if (store.get().route.id === chat.id) navigate('#/');
    await loadChats();
    toast('Removed from your list. The owner still has it.');
  } catch (e) { toast(e.message); }
}

export function ShareDialog({ chat, onClose }) {
  const { people, me } = useStore((s) => ({ people: s.people, me: s.athenaUser?.id }));
  const [picked, setPicked] = useState(() => new Set(chat.shared_with || []));
  const [query, setQuery] = useState('');
  const [saving, setSaving] = useState(false);
  useEffect(() => { loadPeople(true); }, []);
  const others = (people || []).filter((p) => p.id !== me && p.id !== chat.owner);
  const q = query.trim().toLowerCase();
  const shown = q ? others.filter((p) => `${p.name} ${p.email}`.toLowerCase().includes(q)) : others;
  const toggle = (id) => { const next = new Set(picked); next.has(id) ? next.delete(id) : next.add(id); setPicked(next); };
  const save = async () => {
    setSaving(true);
    try {
      const { shared_with: shared } = await api(`/api/chats/${chat.id}/shares`, { method: 'PUT', body: { people: [...picked] } });
      const current = store.get().chat;
      if (current?.id === chat.id) store.set({ chat: { ...current, shared_with: shared } });
      await loadChats();
      toast(shared.length ? `Shared with ${shared.map((id) => personName(id)).join(', ')}. They can read it, not change it.` : 'Only you can see this chat now.');
      onClose();
    } catch (e) { toast(e.message); setSaving(false); }
  };
  return html`<${Dialog} onClose=${onClose} label="Share chat" width=${440}>
    <div class="dh"><span class="ico"><${Icon} name="users" /></span><div style="min-width: 0"><h3>Share this chat</h3>
      <p>${chat.title || 'New chat'}</p></div></div>
    <div class="db" style="gap: 8px">
      <p class="meta" style="margin: 0; white-space: normal; line-height: 1.45">Your chats are private. People you pick here can read this chat and make their own copy to continue it. They can’t write in it, and nobody else sees it.</p>
      ${others.length > 6 && html`<input class="inp" type="search" placeholder="Find a person" aria-label="Find a person" value=${query} onInput=${(e) => setQuery(e.target.value)} data-autofocus />`}
      <div role="group" aria-label="People" style="display: flex; flex-direction: column; gap: 2px; max-height: 320px; overflow: auto">
        ${people == null && html`<div class="side-empty" style="padding: 16px">Loading people…</div>`}
        ${people != null && !others.length && html`<div class="side-empty" style="padding: 16px">Nobody else has an account yet.</div>`}
        ${shown.map((p) => html`<label key=${p.id} class=${cx('fm-row', picked.has(p.id) && 'on')} style="cursor: pointer">
          <input type="checkbox" checked=${picked.has(p.id)} onChange=${() => toggle(p.id)} />
          <span class="t">${p.name}</span><span class="meta">${p.email}</span></label>`)}
      </div>
    </div>
    <div class="df">
      ${picked.size > 0 && html`<button class="btn btn-g" style="margin-right: auto" onClick=${() => setPicked(new Set())}>Stop sharing</button>`}
      <button class="btn" onClick=${onClose}>Cancel</button>
      <button class="btn btn-p" disabled=${saving} onClick=${save}>${saving ? 'Saving…' : 'Save'}</button>
    </div>
  <//>`;
}

// Above a chat someone shared with you: whose it is, that it's read-only, and a copy to continue it.
export function SharedBanner({ chat, onCopy }) {
  const people = useStore((s) => s.people);
  useEffect(() => { loadPeople(); }, []);
  return html`<div class="banner shared"><${Icon} name="users" />
    <span>${personName(chat.owner, people)} shared this chat with you. You can read it; make a copy to continue it.</span>
    <button class="btn btn-sm" onClick=${onCopy}><${Icon} name="clone" size=${14} />Make a copy</button>
    <button class="btn btn-g btn-sm" onClick=${() => leaveChat(chat)}>Remove from my list</button>
  </div>`;
}
