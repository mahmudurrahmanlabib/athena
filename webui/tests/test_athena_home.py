"""The chat's home with Athena (redesign round 3, slice "home"): where a sign-in lands (static/js/athena-landing.js, run
with node when it is installed; the app itself needs no build step) and the page's Athena files."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "agentwebui" / "static"
LANDING = STATIC / "js" / "athena-landing.js"

# Each case: the hash the page was opened with, then what happens, as steps:
#   "out"      the sign-in (or first-password) page shows
#   "in"       the app is ready for a signed-in person; the expected landing follows ("stay" = null)
CASES = [
    ("opened signed out at the bare address", "", [("out",), ("in", "#/")]),
    ("opened signed out at the home", "#/", [("out",), ("in", "#/")]),
    ("a deep link opened signed out survives the sign-in", "#/athena/approvals", [("out",), ("in", "#/athena/approvals")]),
    ("a case link too", "#/athena/inbox/case_1", [("out",), ("in", "#/athena/inbox/case_1")]),
    ("a question to ask is a deep link", "#/?ask=What%20needs%20me", [("out",), ("in", "#/?ask=What%20needs%20me")]),
    ("a reload while signed in stays where it is", "#/athena/overview", [("in", "stay")]),
    ("a session that ends mid-use lands home after signing in again", "#/athena/overview",
     [("in", "stay"), ("out",), ("in", "#/")]),
    ("the deep link counts once: the next sign-in lands home", "#/athena/incidents",
     [("out",), ("in", "#/athena/incidents"), ("out",), ("in", "#/")]),
    ("the first password then signing in lands home", "#/c/abc", [("in", "stay"), ("out",), ("out",), ("in", "#/")]),
    ("nothing to do without a sign-in", "", [("in", "stay"), ("in", "stay")]),
]


def run_node(script: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node isn't installed; the landing rules are plain JavaScript")
    done = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize("name, opened, steps", CASES, ids=[c[0] for c in CASES])
def test_where_a_sign_in_lands(name, opened, steps):
    script = f"""
import {{ createLanding }} from {json.dumps(LANDING.as_uri())};
const landing = createLanding({json.dumps(opened)});
const out = [];
for (const [what] of {json.dumps(steps)}) {{
  if (what === 'out') landing.signingIn();
  else out.push(landing.arrive({{ athena: true }}));
}}
console.log(JSON.stringify(out));
"""
    expected = [None if step[1] == "stay" else step[1] for step in steps if step[0] == "in"]
    assert json.loads(run_node(script)) == expected


def test_without_athena_a_sign_in_changes_nothing():
    script = f"""
import {{ createLanding, isDeepLink, routeOf }} from {json.dumps(LANDING.as_uri())};
const landing = createLanding('#/athena/overview');
landing.signingIn();
console.log(JSON.stringify([landing.arrive({{ athena: false }}), routeOf('#/athena/inbox?kind=tickets'), routeOf('#/'),
  isDeepLink(''), isDeepLink('#/'), isDeepLink('#/c/1'), isDeepLink('#/?ask=hi')]));
"""
    assert json.loads(run_node(script)) == [None, "athena/inbox", "", False, False, True, True]


async def test_the_page_loads_the_homes_files(settings_for, client_for):
    client = await client_for(settings_for())
    page = await (await client.get("/")).text()
    assert "/css/athena-home.css" in page
    for name in ("athena-today.js", "athena-bell.js", "athena-landing.js"):
        served = await client.get(f"/assets/js/{name}")
        assert served.status == 200 and "javascript" in served.headers["Content-Type"]
    main = (STATIC / "js" / "main.js").read_text()
    assert "createLanding(location.hash)" in main and "landing.arrive(" in main and "landing.signingIn()" in main
