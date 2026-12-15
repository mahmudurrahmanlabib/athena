// The one product selection: which of Athena's products (me/projects) the person works in. The sidebar's switcher,
// the composer's chip, "What needs you" and the Athena tab's views all show it with ProductPicker and change it with
// pickProduct, so they always agree. "All products" (showAllProducts) widens "What needs you" and the views only: a new
// chat always goes into one product. Remembered in this browser (athenaProject, athenaHomeScope). Opening a chat that
// belongs to a product selects that product (followOpenChats). The rules are in athena-pick.js.
// Each product has a chat project here (its config.athena_product), so its chats stay together in the sidebar. The chat
// project carries no instructions: Athena reads a slash command (/inbox, /briefing) only when it starts the first
// message, and instructions would come before it. Athena-specific (this fork).
import { pageHref } from './athena-embed.js';
import { html, useState, store, useStore, cx, api, local, navigate } from './lib.js';
import { Icon } from './icons.js';
import { Menu, useToggle } from './ui.js';
import { loadProjects } from './actions.js';
import { webUrl, consoleHref, ATHENA_AGENT } from './athena-kit.js';
import { currentProduct, productOfChat } from './athena-pick.js';
import { can } from './athena-can.js';

const SAVED = 'athenaProject'; // the selected product's id

// "New product": with Athena on, a product is one of Athena's (her Add a product page), and only an Admin or a Lead
// adds one, so nobody else sees the button. Without Athena it is the chat app's own folder dialog, as upstream.
// "Adds and edits products" (Settings → Roles & permissions; Admins and Leads by default, and for an older Athena that
// sends no permissions: athena-can.js).
export const canAddProduct = (s = store.get()) => !s.config?.athena?.enabled || can(s.athenaUser, 'products');
export function addProduct(overlay = {}) {
  if (!store.get().config?.athena?.enabled) return store.set({ overlay: { type: 'project', ...overlay } });
  store.set({ overlay: null, drawer: false });
  navigate(pageHref('/projects/new'));
}
const SCOPE = 'athenaHomeScope'; // 'all' while "All products" is on, else 'project'

// The selection from a fresh list of products (me/projects): the saved one while the person still has it, else the
// first; "All products" only when there is more than one.
export function selectionFor(products) {
  const current = currentProduct(products, local.get(SAVED, null));
  return { athenaProject: current?.id ?? null, athenaAll: (products?.length || 0) > 1 && local.get(SCOPE, 'project') === 'all' };
}

// --- the chat project of each product ---
const linking = new Map();
export const linkedTo = (product, projects = store.get().projects) => projects.find((c) => c.config?.athena_product === product.id) || null;

// A chat project with the product's name that isn't linked to anything yet (made by hand before Athena had the
// product) becomes the linked one, with its chats and instructions, instead of a second one with the same name.
const sameName = (product, projects = store.get().projects) => projects.find((c) => !c.config?.athena_product
  && String(c.name || '').trim().toLowerCase() === String(product.name || '').trim().toLowerCase()) || null;

export function chatProjectFor(product) {
  const found = linkedTo(product);
  if (found) return Promise.resolve(found);
  if (!linking.has(product.id)) {
    const agent = store.get().config?.agents?.some((a) => a.id === ATHENA_AGENT);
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

// --- changing the selection ---

// Working in a product: every picker shows it, the views and "What needs you" narrow to it, and new chats start in it.
export async function pickProduct(product) {
  local.set(SAVED, product.id);
  local.set(SCOPE, 'project');
  store.set({ athenaProject: product.id, athenaAll: false });
  try {
    const chatProject = await chatProjectFor(product);
    if (chatProject && store.get().athenaProject === product.id) store.set({ draftProject: chatProject.id });
    return chatProject;
  } catch (e) {
    return null;
  }
}

// "All products": the views and "What needs you" show every product; the selected product stays where new chats go.
export function showAllProducts(on = true) {
  local.set(SCOPE, on ? 'all' : 'project');
  store.set({ athenaAll: !!on });
}

// Opening a chat that belongs to a product (its chat project is linked to one) selects that product. Once per chat
// opened, so picking another product while it is open sticks.
let following = false;
export function followOpenChats() {
  if (following) return;
  following = true;
  let seen = '';
  store.subscribe((s) => {
    const chat = s.chat;
    if (!chat) { seen = ''; return; }
    if (chat.loading || !chat.project_id) return;
    const key = `${chat.id}|${chat.project_id}`;
    if (key === seen) return;
    const product = productOfChat(chat, s.projects, s.athenaProjects);
    if (!product) return; // not a product's chat, or the lists aren't loaded yet
    seen = key;
    if (product.id !== s.athenaProject || s.athenaAll) queueMicrotask(() => pickProduct(product));
  });
}

// --- how a product looks ---

// A product's logo: an http(s) address, or a path on the console (ATHENA_CONSOLE_URL); else its first letter.
export function ProductLogo({ project, size = 20 }) {
  const [broken, setBroken] = useState(false);
  const logo = project?.logo ? String(project.logo) : '';
  const src = !broken && logo ? webUrl(logo) || (logo.startsWith('/') ? consoleHref(logo) : null) : null;
  const box = `width: ${size}px; height: ${size}px; border-radius: ${Math.round(size * 0.23)}px;`;
  if (src) return html`<img class="proj-logo" src=${src} alt="" width=${size} height=${size} style=${box} onError=${() => setBroken(true)} />`;
  return html`<span class="proj-logo letter" aria-hidden="true" style=${`${box} font-size: ${Math.round(size * 0.52)}px`}>
    ${(project?.name || '?').trim().slice(0, 1).toUpperCase()}</span>`;
}

const AllMark = ({ size }) => html`<span class="proj-logo prod-all" aria-hidden="true"
  style=${`width: ${size}px; height: ${size}px; border-radius: ${Math.round(size * 0.23)}px`}><${Icon} name="layers" size=${Math.round(size * 0.62)} /></span>`;

// The selected product and a menu of the person's products (the ones an Admin gave them; Admins see every product).
// `variant` "side" is the sidebar's switcher; "chip" the small one in the composer, "What needs you" and the views.
// `all` offers "All products" (views and "What needs you"). With one product the chip only shows it.
export function ProductPicker({ variant = 'chip', all = false, onPicked, up }) {
  const { products, current, allOn, admin } = useStore((s) => ({ products: s.athenaProjects, current: s.athenaProject,
    allOn: !!s.athenaAll, admin: can(s.athenaUser, 'products') }));
  const menu = useToggle();
  if (!products?.length) return null;
  const cur = currentProduct(products, current);
  const several = products.length > 1;
  const everything = all && allOn && several;
  const side = variant === 'side';
  const size = side ? 24 : 18;
  const face = everything ? html`<${AllMark} size=${size} />` : html`<${ProductLogo} project=${cur} size=${size} />`;
  const name = everything ? 'All products' : cur.name;
  if (!side && !several) return html`<span class="prod-chip still" title="Your product">${face}<span class="v">${name}</span></span>`;
  const pick = (product) => {
    if (product) pickProduct(product);
    else showAllProducts(true);
    onPicked?.(product);
  };
  const add = admin && pageHref('/projects/new');
  const button = side
    ? html`<button class="proj-btn" ref=${menu.ref} aria-haspopup="menu" aria-expanded=${menu.open} onClick=${menu.toggle}>
        ${face}<span class="proj-name"><span class="k">Product</span><span class="v">${name}</span></span>
        <${Icon} name="chevrons-v" size=${15} /></button>`
    : html`<button class=${cx('prod-chip', menu.open && 'open')} ref=${menu.ref} aria-haspopup="menu" aria-expanded=${menu.open}
        onClick=${menu.toggle} aria-label=${`Product: ${name}`} title="Change the product">
        ${face}<span class="v">${name}</span><${Icon} name="chevron-down" size=${13} /></button>`;
  const list = menu.open && html`<${Menu} anchor=${menu.ref} onClose=${menu.close} label="Your products" width=${256} up=${up}>
    <div class="mh">Your products</div>
    ${products.map((p) => {
      const on = !everything && p.id === cur.id;
      return html`<button key=${p.id} class="mi proj-opt" role="menuitemradio" aria-checked=${String(on)} data-close="1" onClick=${() => pick(p)}>
        <${ProductLogo} project=${p} size=${24} />
        <span class="proj-opt-t"><span>${p.name}</span>${p.needs_you > 0 && html`<span class="s">${p.needs_you} need${p.needs_you === 1 ? 's' : ''} you</span>`}</span>
        ${on && html`<${Icon} name="check" style="color: var(--ac-tx)" />`}
      </button>`;
    })}
    ${all && several && html`<button class="mi proj-opt" role="menuitemradio" aria-checked=${String(everything)} data-close="1" onClick=${() => pick(null)}>
      <${AllMark} size=${24} /><span class="proj-opt-t"><span>All products</span><span class="s">Every product you work on</span></span>
      ${everything && html`<${Icon} name="check" style="color: var(--ac-tx)" />`}
    </button>`}
    ${admin ? add && html`<div class="proj-note"><a href=${add}>Add a product</a></div>`
      : html`<div class="proj-note">Your admin chooses your products and inboxes.</div>`}
  <//>`;
  return side ? html`<div class="proj-switch">${button}${list}</div>` : html`<span class="prod-pick">${button}${list}</span>`;
}
