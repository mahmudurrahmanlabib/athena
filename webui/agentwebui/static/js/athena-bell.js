// The bell in the chat's header, with Athena (ATHENA_URL): the person's notifications from Athena (GET
// /api/me/notifications through the bridge: drafts waiting for them, new tickets, live chats and queries, cases
// assigned to them, incidents, auto-sends, failed sends, knowledge to verify, expiring passwords), the unread count,
// and "Mark all read" (POST /api/me/notifications/seen). Each item opens its place in the Athena tab; "Ask Athena what
// changed" starts a chat. This browser's own alerts (a reply that finishes in the background) stay at the bottom.
// Athena-specific (this fork).
import { html, useStore, cx, toast, navigate } from './lib.js';
import { Icon } from './icons.js';
import { Menu, useToggle } from './ui.js';
import { ath, When, OwlMark } from './athena-kit.js';
import { useLive, athenaRoute } from './athena-today.js';
import { startAthenaChat, athenaAgent } from './athena-home.js';

const ICONS = { approval: 'verified', new_cases: 'chat', assigned: 'person', incident: 'unverified', auto_send: 'send',
  send_failed: 'error', withdrawn: 'unverified', knowledge: 'knowledge', password: 'key' };

// Where a notification opens. Incidents open on their own page; the rest follow Athena's own address.
export function notificationRoute(item) {
  const [kind, ...rest] = String(item?.id || '').split(':');
  const rid = rest.join(':');
  if (kind === 'incident' && /^[\w-]+$/.test(rid)) return `#/athena/incidents/${rid}`;
  return athenaRoute(item?.href) || '#/athena/overview';
}

export function AthenaBell({ class: klass }) {
  const bell = useToggle();
  const notes = useLive('me/notifications?limit=20');
  const data = notes.data && Array.isArray(notes.data.items) ? notes.data : null;
  const unread = data ? Number(data.unread) || 0 : 0;
  const name = unread ? `Notifications, ${unread} unread` : 'Notifications';
  return html`<button class=${cx('ib bell', klass, bell.open && 'on')} ref=${bell.ref} aria-label=${name} title=${name}
      aria-haspopup="menu" aria-expanded=${bell.open} onClick=${bell.toggle}>
      <${Icon} name="notification" />${unread > 0 && html`<span class="bell-n" aria-hidden="true">${unread > 9 ? '9+' : unread}</span>`}
    </button>
    ${bell.open && html`<${BellMenu} anchor=${bell.ref} onClose=${bell.close} data=${data} error=${notes.error} onChanged=${notes.reload} />`}`;
}

function BellMenu({ anchor, onClose, data, error, onChanged }) {
  const agent = useStore((s) => !!athenaAgent(s.config));
  const items = data?.items || [];
  const unread = data ? Number(data.unread) || 0 : 0;
  const markAll = async () => {
    const newest = items.reduce((t, i) => (i.at && i.at > t ? i.at : t), '');
    try {
      await ath('me/notifications/seen', { method: 'POST', body: newest ? { at: newest } : {} });
      onChanged?.();
    } catch (e) {
      if (e.status !== 401) toast(e.message);
    }
  };
  const askChanged = () => startAthenaChat('What changed since I last looked? Go through my notifications, most urgent first, and tell me what needs me.',
    { title: 'What changed' });
  return html`<${Menu} anchor=${anchor} onClose=${onClose} label="Notifications" width=${Math.min(380, innerWidth - 16)} align="end" class="bell-menu">
    <div class="bell-head">
      <span class="t">Notifications</span>${unread > 0 && html`<span class="ncount">${unread} new</span>`}
      <span class="ath-grow"></span>
      ${data && html`<button class="btn btn-g btn-sm" disabled=${unread === 0} onClick=${markAll}>Mark all read</button>`}
    </div>
    <div class="bell-list">
      ${!data && !error ? html`<div class="bell-empty" aria-busy="true">Loading…</div>`
        : !data ? html`<div class="bell-empty">${error?.status === 404 ? 'This Athena has no notifications yet.' : `Couldn’t load your notifications. ${error?.message || ''}`}</div>`
        : items.length === 0 ? html`<div class="bell-empty"><${Icon} name="success" size=${16} />Nothing new. Athena tells you here when something needs you.</div>`
        : items.map((item) => html`<a key=${item.id} role="menuitem" class=${cx('bell-item', item.unread && 'unread')} href=${notificationRoute(item)} data-close="1">
          <span class=${cx('bell-ico', item.tone)}><${Icon} name=${ICONS[item.kind] || 'notification'} size=${15} /></span>
          <span class="body"><span class="t">${item.title}</span>${item.detail && html`<span class="s">${item.detail}</span>`}
            <span class="w"><${When} at=${item.at} /></span></span>
          ${item.unread && html`<span class="dot" aria-label="Unread"></span>`}
        </a>`)}
    </div>
    <div class="bell-foot">
      ${agent && html`<button class="mi" role="menuitem" data-close="1" onClick=${askChanged}><${OwlMark} size=${18} />Ask Athena what changed</button>`}
      <${BrowserAlerts} />
    </div>
  <//>`;
}

// This browser's alerts for chat replies (Settings › Notifications), as one line.
function BrowserAlerts() {
  const supported = 'Notification' in window;
  const state = supported ? Notification.permission : 'unsupported';
  const turnOn = async () => {
    const result = await Notification.requestPermission();
    toast(result === 'granted' ? 'This browser tells you when a reply needs you or finishes in the background.' : 'Browser alerts stay off. You can allow them in your browser’s site settings.');
  };
  return html`<div class="bell-alerts">
    <${Icon} name="notification" size=${14} />
    <span class="ath-grow">${state === 'granted' ? 'Browser alerts are on' : state === 'denied' ? 'Browser alerts are blocked' : state === 'unsupported' ? 'No browser alerts here' : 'Browser alerts are off'}</span>
    ${state === 'default' && html`<button class="btn btn-g btn-sm" data-close="1" onClick=${turnOn}>Turn on</button>`}
    <button class="btn btn-g btn-sm" data-close="1" onClick=${() => navigate('#/settings/notifications')}>Settings</button>
  </div>`;
}
