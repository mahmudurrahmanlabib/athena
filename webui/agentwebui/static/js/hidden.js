// The model providers and agents a person hid from their own lists (Settings › Providers). Hiding is only about lists:
// the server keeps the provider, its key and its chats. No imports, so the server's tests can run it with node.

// `hidden` is chatPrefs.hiddenProviders: { 'provider:ollama': true, 'agent:codex': true }.
export const isHidden = (hidden, kind, id) => !!hidden?.[`${kind}:${id}`];

// A picker entry ('agent:codex' or 'model:ollama/llama3') is left out when its agent or its provider is hidden, unless
// it is the one in use: a picker must be able to show what is picked.
export function leavesPicker(hidden, value, provider, current) {
  if (value === current) return false;
  return value.startsWith('agent:') ? !!hidden?.[value] : isHidden(hidden, 'provider', provider);
}

// [shown, hidden] of a list of providers or agents.
export function split(list, hidden, kind) {
  return [list.filter((x) => !isHidden(hidden, kind, x.id)), list.filter((x) => isHidden(hidden, kind, x.id))];
}
