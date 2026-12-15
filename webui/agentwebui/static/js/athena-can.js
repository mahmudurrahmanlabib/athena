// What the signed-in person may do in Athena (Settings → Roles & permissions, round 9). Athena's /api/auth/session
// sends it as user.can = { see_all, work_cases, approve, chat_tools, knowledge, goals, products, people, settings,
// connections, change, cap }, read on every request there, so the chat app shows tabs and controls by permission, never
// by role name. An older Athena sends only the role: round 8's defaults stand in for it. Plain JavaScript (no imports),
// so the tests run it in node.

const ALL = ['see_all', 'work_cases', 'approve', 'chat_tools', 'knowledge', 'goals', 'products', 'people', 'settings', 'connections', 'change'];
const DEFAULTS = {
  admin: Object.fromEntries(ALL.map((k) => [k, true])),
  lead: Object.fromEntries(ALL.map((k) => [k, true])),
  engineer: { work_cases: true, approve: true, chat_tools: true, change: true },
  viewer: { see_all: true },
};

// can(user, 'people'): whether this person may do it. An Admin always may; nobody signed in may not.
export function can(user, perm) {
  if (!user) return false;
  if (user.role === 'admin') return true;
  if (user.can && typeof user.can === 'object' && perm in user.can) return !!user.can[perm];
  return !!(DEFAULTS[user.role] || {})[perm];
}

// The Athena tab's views that need something: the person sees one when they hold any of these (the console page opens
// for those who see every product, or who may change what it shows). Views not listed are everyone's.
export const VIEW_NEEDS = {
  projects: ['see_all', 'products'],
  people: ['see_all', 'people'],
  watched: ['see_all', 'goals'],
  settings: ['see_all', 'settings', 'connections', 'people', 'goals', 'products'], // any Settings page they may open
};

// Whether a view of the Athena tab shows for this person. Without a person (Athena off, or not signed in yet) every
// view shows, as before.
export function seesView(user, view) {
  const needs = VIEW_NEEDS[view];
  return !needs || !user || needs.some((p) => can(user, p));
}

// Looks after Athena's setup (the home's setup card instead of their own first steps): who changes Settings.
export const looksAfterAthena = (user) => can(user, 'settings');

// Also takes the cases nobody is assigned to ("Work a case" on the home): sees every product and works cases.
export const triagesUnassigned = (user) => can(user, 'see_all') && can(user, 'work_cases');
