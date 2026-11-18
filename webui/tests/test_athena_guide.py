"""Round 9 (this fork): "How Athena works", the in-app guide at #/athena/guide. Its text is Markdown shipped with the app
(static/guide/*.md) and rendered with the replies' renderer; the rules for splitting it and choosing the parts per role
are plain JavaScript (static/js/athena-guide-doc.js), run with node when it is installed. The rest checks the page's
own files: every link in the guide goes somewhere that exists, and the help and first-day places link to it."""
from __future__ import annotations

import json
import re

from .test_athena_home import STATIC, run_node

DOC = STATIC / "js" / "athena-guide-doc.js"
MARKDOWN = STATIC / "js" / "markdown.js"
GUIDE = STATIC / "guide"
JS = STATIC / "js"
FILES = ("overview.md", "engineers.md", "admins.md")
LINK = re.compile(r"\]\((#/[^)\s]*)\)")


def doc(expr: str):
    return json.loads(run_node(f"import * as g from {json.dumps(DOC.as_uri())};\nconsole.log(JSON.stringify({expr}));"))


def the_guide(role: str = "admin") -> list[dict]:
    """The guide as the page builds it for a role: its parts, each split into sections with their ids."""
    texts = {name: (GUIDE / name).read_text() for name in FILES}
    return doc(f"(() => {{ const taken = new Set(); const t = {json.dumps(texts)};"
               f" return g.partsFor({json.dumps(role)}).map((p) => ({{ id: p.id, ...g.splitPart(t[p.file], taken) }})); }})()")


def section_ids() -> set[str]:
    return {s["id"] for part in the_guide("admin") for s in part["sections"]}


# ----- the rules ------------------------------------------------------------------------------------------------------


def test_everyone_reads_the_overview_and_the_engineer_part_admins_and_leads_theirs_too():
    assert doc("['admin', 'lead', 'engineer', 'viewer', 'Lead', '', null].map((r) => g.partsFor(r).map((p) => p.id))") == [
        ["overview", "engineers", "admins"], ["overview", "engineers", "admins"], ["overview", "engineers"],
        ["overview", "engineers"], ["overview", "engineers", "admins"],
        ["overview", "engineers", "admins"], ["overview", "engineers", "admins"]]  # no role: no Athena account, all of it


def test_a_part_splits_into_its_sections_with_ids_for_links():
    source = ("# Part one\n\nIntro line.\n\n## What Athena is\nText.\n\n```md\n## not a heading\n```\n\n"
              "## Roles & levels\nMore.\n\n## What Leads can’t do\nLast.\n")
    part = doc(f"g.splitPart({json.dumps(source)}, new Set(['roles-and-levels']))")
    assert part["title"] == "Part one" and part["intro"] == "Intro line."
    assert [(s["id"], s["title"]) for s in part["sections"]] == [
        ("what-athena-is", "What Athena is"), ("roles-and-levels-2", "Roles & levels"), ("what-leads-cant-do", "What Leads can’t do")]
    assert "## not a heading" in part["sections"][0]["body"]


def test_the_flow_block_is_steps_with_who_does_them():
    steps = doc("g.parseFlow('Customer | A customer writes | It lands in a mailbox.\\n\\nYou | A person approves | Or edits it.\\nJust a title | text')")
    assert steps == [{"who": "Customer", "title": "A customer writes", "text": "It lands in a mailbox."},
                     {"who": "You", "title": "A person approves", "text": "Or edits it."},
                     {"who": "", "title": "Just a title", "text": "text"}]
    assert doc("['Athena', 'You', 'Customer', ''].map(g.flowTone)") == ["athena", "person", "other", "other"]


# ----- the text -------------------------------------------------------------------------------------------------------


def test_the_guide_has_its_parts_and_short_sections():
    parts = the_guide("admin")
    assert [p["title"] for p in parts] == ["The basics", "For Engineers", "For Admins & Leads"]
    titles = [[s["title"] for s in p["sections"]] for p in parts]
    assert titles[0][:2] == ["What Athena is", "How work flows"] and "Approval levels" in titles[0] and "Roles" in titles[0]
    assert "Chatting with Athena" in titles[0] and "Your first day" in titles[1] and "What Leads can't do" in titles[2]
    for part in parts:
        for s in part["sections"]:
            assert len(s["body"].split()) < 400, f"{s['title']} is too long to scan"
    assert len(section_ids()) == sum(len(p["sections"]) for p in parts)  # every id unique
    engineer = the_guide("engineer")
    assert [p["id"] for p in engineer] == ["overview", "engineers"]


def test_the_diagram_is_in_how_work_flows():
    flows = re.findall(r"```flow\n(.*?)```", (GUIDE / "overview.md").read_text(), re.S)
    assert len(flows) == 1
    steps = doc(f"g.parseFlow({json.dumps(flows[0])})")
    assert [s["title"] for s in steps] == ["A customer writes", "A case opens", "Triage", "Athena drafts", "A person approves",
                                           "Back to FreeScout", "Follow-ups"]
    assert all(s["who"] and s["text"] for s in steps)


def test_the_guide_says_product_never_project():
    for name in FILES:
        text = LINK.sub("]()", (GUIDE / name).read_text())  # an address may say /projects; the words never do
        assert not re.search(r"\bprojects?\b", text, re.I), name


def test_every_link_in_the_guide_goes_somewhere_that_exists():
    views = set(re.findall(r"^\s*\['(\w+)', '[\w-]+', '[^']+'", (JS / "athena.js").read_text(), re.M))
    assert {"overview", "inbox", "approvals", "knowledge", "people", "settings", "guide"} <= views
    ids = section_ids()
    for name in FILES:
        for href in LINK.findall((GUIDE / name).read_text()):
            route = href[2:].split("?")[0]
            if route == "":
                continue  # the home
            view = route.split("/")[1]
            assert route.startswith("athena/") and view in views, (name, href)
            if view == "guide":
                assert href.split("?s=")[1] in ids, (name, href)
    # and the places that link into the guide name sections that exist
    for path in [*JS.glob("*.js")]:
        for wanted in re.findall(r"#/athena/guide\?s=([\w-]+)", path.read_text()):
            assert wanted in ids, (path.name, wanted)


def test_every_link_renders_as_a_link_in_this_app():
    for name in FILES:
        source = (GUIDE / name).read_text()
        html = "".join(b.get("html", "") for b in json.loads(run_node(
            f"import {{ parse }} from {json.dumps(MARKDOWN.as_uri())};\nconsole.log(JSON.stringify(parse({json.dumps(source)})));")))
        assert "](#/" not in html, name  # the renderer accepted every place in this app
        assert html.count('<a href="#/') == len(LINK.findall(source)), name
        assert "<script" not in html
    assert all(any("<table>" in b.get("html", "") for b in json.loads(run_node(
        f"import {{ parse }} from {json.dumps(MARKDOWN.as_uri())};\nconsole.log(JSON.stringify(parse({json.dumps((GUIDE / n).read_text())})));")))
               for n in ("overview.md", "admins.md"))


# ----- the page and the places that link to it ------------------------------------------------------------------------


def test_the_guide_is_in_the_athena_tab_for_everyone():
    athena = (JS / "athena.js").read_text()
    assert "['guide', 'info', 'How it works']," in athena  # no roles: every role sees it
    assert "view[0] === 'guide' ? html`<${Guide} />`" in athena and "import { Guide } from './athena-guide.js';" in athena
    page = (JS / "athena-guide.js").read_text()
    assert "partsFor(role)" in page and "s.athenaUser?.role" in page and "new URL(`../guide/${file}`, import.meta.url)" in page
    assert "parse(source)" in page and "b.lang === 'flow'" in page


def test_the_help_and_first_day_places_link_to_the_guide():
    assert "to('#/athena/guide')}>How Athena works<" in (JS / "sidebar.js").read_text()  # the account menu
    assert "label: 'How Athena works', icon: 'info', run: () => navigate('#/athena/guide')" in (JS / "palette.js").read_text()
    today = (JS / "athena-today.js").read_text()
    assert 'New here? <a href="#/athena/guide?s=your-first-day">How Athena works</a>' in today  # Finish your setup
    assert '<a href="#/athena/guide?s=connect-your-ai-and-freescout">How it works</a>' in today  # Connect your AI
    assert '<a href="#/athena/guide?s=products-and-mailboxes">Setup guide</a>' in today  # Finish setting up (Admins)
    assert 'href="#/athena/guide?s=products-and-mailboxes"' in (JS / "athena-setup.js").read_text()  # the Setup tab


async def test_the_page_loads_the_guide_and_serves_its_text(settings_for, client_for):
    client = await client_for(settings_for())
    page = await (await client.get("/")).text()
    assert "/css/athena-guide.css" in page
    served = await client.get("/assets/js/athena-guide.js")
    assert served.status == 200 and "javascript" in served.headers["Content-Type"]
    for name in FILES:
        text = await client.get(f"/assets/guide/{name}")
        assert text.status == 200 and (await text.text()).startswith("# ")
