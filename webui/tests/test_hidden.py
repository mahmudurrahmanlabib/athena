"""Hiding model providers and agents from your own lists (static/js/hidden.js), run with node."""

import json

from .test_athena_home import STATIC, run_node

HIDDEN = STATIC / "js" / "hidden.js"
GONE = "{'provider:ollama': true, 'agent:codex': true, 'provider:openai': false}"


def js(expr: str):
    return json.loads(run_node(f"import * as h from {json.dumps(HIDDEN.as_uri())};\nconsole.log(JSON.stringify({expr}));"))


def test_a_hidden_provider_or_agent_leaves_the_pickers():
    assert js(f"[h.leavesPicker({GONE}, 'model:ollama/llama3', 'ollama', null), h.leavesPicker({GONE}, 'agent:codex', undefined, null),"
              f" h.leavesPicker({GONE}, 'model:openai/gpt', 'openai', null), h.leavesPicker({GONE}, 'agent:athena', undefined, null),"
              " h.leavesPicker(undefined, 'agent:codex', undefined, null)]") == [True, True, False, False, False]


def test_the_one_in_use_stays_in_the_picker_while_hidden():
    assert js(f"[h.leavesPicker({GONE}, 'model:ollama/llama3', 'ollama', 'model:ollama/llama3'),"
              f" h.leavesPicker({GONE}, 'agent:codex', undefined, 'agent:codex')]") == [False, False]


def test_the_settings_page_keeps_hidden_ones_in_their_own_list():
    assert js(f"h.split([{{id: 'ollama'}}, {{id: 'openai'}}], {GONE}, 'provider')") == [[{"id": "openai"}], [{"id": "ollama"}]]


# The browser things prefs.js and actions.js touch while they load.
BROWSER = """
const kept = {};
globalThis.localStorage = { getItem: (k) => kept[k] ?? null, setItem: (k, v) => { kept[k] = v; }, removeItem: (k) => { delete kept[k]; } };
const inert = new Proxy(function () {}, { get: (t, k) => (k === Symbol.toPrimitive ? () => '' : inert), apply: () => inert, construct: () => inert, set: () => true });
globalThis.window = globalThis;
for (const name of ['document', 'matchMedia', 'addEventListener', 'history', 'MutationObserver']) globalThis[name] = inert;
globalThis.location = { hash: '', origin: 'http://chat.example.com', pathname: '/', search: '' };
"""


def in_browser(script: str):
    js_dir = (STATIC / "js").as_uri()
    return json.loads(run_node(f"""{BROWSER}
const {{ store }} = await import('{js_dir}/lib.js');
const prefs = await import('{js_dir}/prefs.js');
const actions = await import('{js_dir}/actions.js');
{script}
process.exit(0);"""))


def test_what_one_person_hides_stays_theirs_when_someone_else_signs_in():
    assert in_browser("""
store.set({ athenaUser: { id: 'ada' } });
prefs.setChatPrefs({ hiddenModels: { 'model:ollama/llama3': true }, hiddenProviders: { 'agent:codex': true } });
const of = (id) => { const p = prefs.loadChatPrefs(id); return [p.hiddenModels, p.hiddenProviders]; };
console.log(JSON.stringify([of('ada'), of('lee')]));""") == [
        [{"model:ollama/llama3": True}, {"agent:codex": True}], [{}, {}]]


def test_someone_else_signing_in_after_a_session_ran_out_starts_from_a_blank_page():
    assert in_browser("""
const left = (id) => {
  store.set({ athenaUser: { id: 'ada' }, signedIn: false, live: { c1: { text: 'for Ada' } } });
  actions.signedInAs({ user: { id } });
  const s = store.get();
  return [s.athenaUser.id, s.signedIn, Object.keys(s.live)];
};
console.log(JSON.stringify([left('ada'), left('lee')]));""") == [["ada", True, ["c1"]], ["lee", True, []]]
