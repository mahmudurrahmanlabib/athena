// Which product a new chat starts in, and on which of the person's own AI. One product selection for the whole chat
// app (the sidebar's switcher, the composer's chip, "What needs you" and the Athena tab's views): these are its rules,
// and athena-product.js keeps it in the store. A person's chats with Athena run only on their own Claude Code or Codex
// (`personal:claude-code`, `personal:codex`, `personal:antigravity`, from Athena's GET /api/me/ai). No imports, so the server's tests can run
// it with node. Athena-specific (this fork).

export const OWN_AI = ['personal:claude-code', 'personal:codex', 'personal:antigravity']; // Claude Code, Codex, then Antigravity
export const isOwnAi = (value) => OWN_AI.includes(String(value || ''));
const providerOf = (value) => String(value || '').replace(/^personal:/, '');

// The product that is selected: the one saved in this browser while the person still has it, else their first.
export function currentProduct(products, saved) {
  const list = Array.isArray(products) ? products : [];
  return list.find((p) => p.id === saved) || list[0] || null;
}

// The product a chat belongs to: the one its chat project is linked to (config.athena_product), when the person has it.
export function productOfChat(chat, chatProjects, products) {
  if (!chat?.project_id || !Array.isArray(products)) return null;
  const linked = (chatProjects || []).find((c) => c.id === chat.project_id)?.config?.athena_product;
  return linked == null ? null : products.find((p) => p.id === linked) || null;
}

// The chat project a new chat goes into. With products, always the selected product's, except a project of the
// person's own (not linked to a product) that they started this chat in on purpose. Without products, the draft's.
export function newChatProject({ draft, chatProjects, products, selected }) {
  const list = chatProjects || [];
  if (!Array.isArray(products) || !products.length) return draft || null;
  const own = list.find((c) => c.id === draft && c.config?.athena_product == null);
  if (own) return own.id;
  return list.find((c) => c.config?.athena_product != null && c.config.athena_product === selected)?.id || null;
}

// The model a new Athena chat starts on: the person's last pick in this browser while it's connected, else the one
// their chats use (Athena's `use`: their connected Claude Code, else Codex), else the first an Admin allows, so the
// chat says how to connect it. Null when Athena doesn't say (an older Athena): then nothing changes.
export function ownModelFor(ai, saved) {
  if (!ai || !Array.isArray(ai.connected)) return null;
  const connected = ai.connected.map((p) => `personal:${p}`);
  if (isOwnAi(saved) && connected.includes(saved)) return saved;
  if (ai.use && isOwnAi(`personal:${ai.use}`)) return `personal:${ai.use}`;
  if (connected.length) return connected[0];
  const allowed = offered(ai).map((p) => `personal:${p}`).filter(isOwnAi);
  return allowed[0] || OWN_AI[0];
}

// The AI Athena offers this person: allowed and not hidden (`listed`; an older Athena only says `allowed`).
export function offered(ai) {
  const listed = Array.isArray(ai?.listed) && ai.listed.length ? ai.listed : ai?.allowed;
  return Array.isArray(listed) ? listed : [];
}

// Nothing connected, and something to connect: AI that is hidden never counts as "not set up".
export const needsAi = (ai) => !!ai && Array.isArray(ai.connected) && ai.connected.length === 0
  && (Array.isArray(ai.listed) ? ai.listed : ai.allowed || []).length > 0;

// Left out of the model menu: hidden by the person or by an Admin, and not the one this chat uses.
export const ownAiHidden = (value, ai, current) => isOwnAi(value) && value !== current
  && (Array.isArray(ai?.connections) ? ai.connections : []).some((c) => c.hidden && c.provider === providerOf(value));

const STATE_WORDS = { none: 'Not connected', pending: 'Waiting for you to sign in', problem: 'Has a problem', off: 'Turned off by an Admin' };

// Where one of the person's own AI stands, for the model menu: { connected, words }. Null for anything else, or when
// Athena doesn't say.
export function ownAiState(value, ai) {
  if (!isOwnAi(value) || !ai || !Array.isArray(ai.connected)) return null;
  const provider = providerOf(value);
  const card = (Array.isArray(ai.connections) ? ai.connections : []).find((c) => c.provider === provider);
  const state = card?.state || (ai.connected.includes(provider) ? 'connected' : 'none');
  if (state === 'connected') return { connected: true, words: 'Connected' };
  return { connected: false, words: STATE_WORDS[state] || 'Not connected' };
}
