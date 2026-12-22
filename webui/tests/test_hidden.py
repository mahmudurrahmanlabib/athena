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
