"""The agents offered in Settings → Providers and agents → Add an agent: each one's command is the one `.env.example` and
the README give, and Antigravity has replaced Gemini CLI as the one we suggest."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .test_athena_home import STATIC, run_node

ROOT = Path(__file__).parents[1]
SETTINGS = (STATIC / "js" / "settings.js").read_text()
PRESETS = {m[0]: m[1] for m in re.findall(r"\{ id: '(\w+)', name: '[^']+', command: '([^']+)'", SETTINGS)}


def test_every_preset_uses_the_command_the_example_file_and_the_readme_give():
    example, readme = (ROOT / ".env.example").read_text(), (ROOT / "README.md").read_text()
    assert {"claude", "codex", "antigravity"} <= set(PRESETS)
    for agent, command in PRESETS.items():
        assert command in re.findall(rf"^# AGENT_{agent.upper()}_COMMAND=(.+?)(?:\s+#.*)?$", example, re.M), agent
        assert f"`{command}`" in readme, agent


def test_antigravity_is_offered_and_the_gemini_cli_is_only_in_the_docs():
    assert PRESETS["antigravity"] == "agy acp" and "gemini" not in PRESETS
    assert "AGENT_GEMINI_COMMAND=gemini --acp" in (ROOT / ".env.example").read_text()


def test_an_antigravity_agent_has_its_own_logo_and_the_gemini_cli_keeps_its_own():
    source = (STATIC / "js" / "logos.js").read_text()
    rules = source[source.index("const AGENTS ="):source.index("// Matched against a model's name")]
    named = "[['antigravity', 'agy acp'], ['google', '/usr/local/bin/agy acp'], ['gemini', 'gemini --acp'], ['magyar', 'x']]"
    found = run_node(f"{rules}\nconsole.log(JSON.stringify({named}.map((a) => (AGENTS.find(([re]) => re.test(a.join(' '))) || [])[1] || null)))")
    assert json.loads(found) == ["antigravity", "antigravity", "gemini-cli", None]
    assert (STATIC / "logos" / "antigravity.svg").is_file()
