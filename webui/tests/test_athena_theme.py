"""Round 9: Athena's framed console pages follow this app's theme (static/js/athena-embed.js, athena-frame.js; the
console side is Athena's web/embed.py). The pure helpers run with node when it is installed."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "agentwebui" / "static"
FRAME = STATIC / "js" / "athena-frame.js"
EMBED = STATIC / "js" / "athena-embed.js"


def run_node(script: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node isn't installed; the frame helpers are plain JavaScript")
    done = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_light_themes_are_light_to_the_console_and_every_other_one_is_dark():
    # what getComputedStyle(root).colorScheme says for each theme in tokens.css (Paper and a light Custom are light)
    script = f"""
import {{ frameTheme }} from {json.dumps(FRAME.as_uri())};
console.log(JSON.stringify(['light', 'dark', 'normal', '', null, 'light dark'].map(frameTheme)));
"""
    assert json.loads(run_node(script)) == ["light", "dark", "dark", "dark", "dark", "light"]


def test_the_address_follows_the_page_without_the_parameters_this_app_added():
    script = f"""
import {{ pagePath }} from {json.dumps(FRAME.as_uri())};
console.log(JSON.stringify([
  pagePath('/goals?athena_project=p1&athena_theme=light'),
  pagePath('/settings/users?athena_theme=dark&athena_project='),
  pagePath('/settings/users?show=admins&athena_project=p1&athena_theme=light&q=sam'),
  pagePath('/settings/health'),
]));
"""
    assert json.loads(run_node(script)) == ["/goals", "/settings/users", "/settings/users?show=admins&q=sam",
                                            "/settings/health"]


def test_the_frame_carries_the_theme_and_posts_every_change():
    js = EMBED.read_text()
    assert "&athena_theme=${chatTheme()}" in js  # the first page is drawn in it
    assert "type: 'athena:theme'" in js and "postTheme(e.source)" in js  # each page the frame loads gets it again
    assert "new MutationObserver(" in js and "attributeFilter: ['class', 'style']" in js  # Settings · Appearance
