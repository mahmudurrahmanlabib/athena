"""Round 8 (this fork): one product selection for the whole chat app, "product" on screen instead of "project", and a
person's chats with Athena only on their own Claude Code or Codex. The rules are plain JavaScript
(static/js/athena-pick.js), run with node when it is installed; the rest checks the page's own files."""
from __future__ import annotations

import json
import re

from .test_athena_home import STATIC, run_node

PICK = STATIC / "js" / "athena-pick.js"
JS = STATIC / "js"


def pick(expr: str):
    return json.loads(run_node(f"import * as p from {json.dumps(PICK.as_uri())};\nconsole.log(JSON.stringify({expr}));"))


PRODUCTS = '[{id: "flywp", name: "FlyWP"}, {id: "flycommerce", name: "FlyCommerce"}]'
CHATS = ('[{id: "c1", config: {athena_product: "flywp"}}, {id: "c2", config: {athena_product: "flycommerce"}},'
         ' {id: "mine", config: {}}]')


def test_the_selected_product_is_the_saved_one_while_the_person_has_it():
    assert pick(f"[p.currentProduct({PRODUCTS}, 'flycommerce').id, p.currentProduct({PRODUCTS}, 'gone').id,"
                " p.currentProduct([], 'x'), p.currentProduct(null, 'x')]") == ["flycommerce", "flywp", None, None]


def test_a_chat_belongs_to_the_product_its_chat_project_is_linked_to():
    assert pick(f"[p.productOfChat({{project_id: 'c2'}}, {CHATS}, {PRODUCTS})?.id,"
                f" p.productOfChat({{project_id: 'mine'}}, {CHATS}, {PRODUCTS}),"
                f" p.productOfChat({{project_id: ''}}, {CHATS}, {PRODUCTS}),"
                f" p.productOfChat({{project_id: 'c1'}}, {CHATS}, null)]") == ["flycommerce", None, None, None]


def test_a_new_chat_starts_in_the_selected_product():
    def start(draft: str, selected: str = "flycommerce", products: str = PRODUCTS):
        return pick(f"p.newChatProject({{draft: {draft}, chatProjects: {CHATS}, products: {products}, selected: {json.dumps(selected)}}})")

    assert start("null") == "c2"  # "New chat": the selected product, never "no product"
    assert start("'c1'") == "c2"  # a draft left in another product follows the selection
    assert start("'mine'") == "mine"  # one of the person's own projects, started on purpose from the sidebar
    assert start("'c1'", products="[]") == "c1"  # without products, whatever the chip says
    assert start("null", selected="nope") is None  # not linked yet


def test_a_new_athena_chat_starts_on_the_persons_own_ai():
    both = "{allowed: ['claude-code', 'codex'], connected: ['claude-code', 'codex'], use: 'claude-code'}"
    codex = "{allowed: ['claude-code', 'codex'], connected: ['codex'], use: 'codex'}"
    none = "{allowed: ['claude-code', 'codex'], connected: [], use: null}"
    only_codex_allowed = "{allowed: ['codex'], connected: [], use: null}"
    assert pick(f"[p.ownModelFor({both}, 'personal:codex'), p.ownModelFor({both}, 'sonnet'), p.ownModelFor({codex}, 'personal:claude-code'),"
                f" p.ownModelFor({none}, 'sonnet'), p.ownModelFor({only_codex_allowed}, null), p.ownModelFor(null, 'sonnet')]") == [
        "personal:codex", "personal:claude-code", "personal:codex", "personal:claude-code", "personal:codex", None]


def test_the_model_menu_marks_own_ai_that_isnt_connected():
    ai = ("{connected: ['claude-code'], connections: [{provider: 'claude-code', state: 'connected'},"
          " {provider: 'codex', state: 'pending'}]}")
    assert pick(f"[p.ownAiState('personal:claude-code', {ai}), p.ownAiState('personal:codex', {ai}),"
                f" p.ownAiState('personal:codex', {{connected: []}}), p.ownAiState('sonnet', {ai}), p.ownAiState('personal:codex', null)]") == [
        {"connected": True, "words": "Connected"}, {"connected": False, "words": "Waiting for you to sign in"},
        {"connected": False, "words": "Not connected"}, None, None]


def test_hidden_ai_leaves_the_model_menu_and_the_not_set_up_note():
    none = "{allowed: ['claude-code', 'codex'], listed: ['codex'], connected: [], use: null}"
    gone = "{allowed: ['codex'], listed: [], connected: [], use: null}"
    assert pick(f"[p.ownModelFor({none}, null), p.ownModelFor({gone}, null), p.needsAi({none}), p.needsAi({gone}),"
                " p.needsAi({allowed: ['codex'], connected: []}), p.needsAi({allowed: ['codex'], connected: ['codex']}), p.needsAi(null)]") == [
        "personal:codex", "personal:codex", True, False, True, False, False]
    ai = "{connections: [{provider: 'claude-code', hidden: 'team'}, {provider: 'codex', hidden: null}]}"
    assert pick(f"[p.ownAiHidden('personal:claude-code', {ai}, 'personal:codex'), p.ownAiHidden('personal:claude-code', {ai}, 'personal:claude-code'),"
                f" p.ownAiHidden('personal:codex', {ai}, null), p.ownAiHidden('sonnet', {ai}, null), p.ownAiHidden('personal:codex', null, null)]") == [
        True, False, False, False, False]  # the one a chat uses is never left out


def test_every_picker_is_the_one_product_picker():
    product = (JS / "athena-product.js").read_text()
    assert "Projects are Athena" not in product and "Add a product" in product
    assert "Your admin chooses your products and inboxes." in product and "All products" in product
    assert '<${ProductPicker} variant="side"' in (JS / "sidebar.js").read_text()
    assert "<${ProductPicker} onPicked=" in (JS / "composer.js").read_text()
    assert "<${ProductPicker} all />" in (JS / "athena-today.js").read_text()
    assert "<${ProductPicker} all onPicked=" in (JS / "athena-kit.js").read_text()
    home = (JS / "athena-home.js").read_text()
    assert "followOpenChats()" in home and "get('me/ai')" in home
    assert "ProjectSwitcher" not in home and "<select" not in (JS / "athena-kit.js").read_text().split("useProjectScope")[1]


# What a person reads in the chat app: menus, headings, buttons, empty states, toasts and aria labels.
SHOWN = re.compile(r"""(?:'[^'\n]*\bProjects?\b[^'\n]*'|"[^"\n]*\bProjects?\b[^"\n]*"|>[^<>{}$`\n]*\b[Pp]rojects?\b[^<>{}$`\n]*<)""")


def test_the_chat_app_says_product_not_project():
    found = []
    for path in sorted(JS.glob("*.js")):
        if path.name == "athena-records.js":  # its Knowledge view is being reworked per product elsewhere (round 8)
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if line.lstrip().startswith("//"):
                continue
            found += [f"{path.name}:{n}: {m}" for m in SHOWN.findall(line)]
    assert found == []
    for words in ("'No product'", "New product…", "'Products'", ">Move to product…<", "New chat in product"):
        assert any(words in p.read_text() for p in JS.glob("*.js")), words


def test_the_chat_apps_settings_offer_no_openrouter_preset():
    settings = (JS / "settings.js").read_text()
    assert "openrouter.ai" not in settings and "OPENROUTER_API_KEY" not in settings
    assert "id: 'ollama'" in settings  # the other presets stay


def test_connect_your_ai_in_a_reply_is_a_link_that_opens_here():
    """Athena's "You haven't connected Codex yet. Connect your Codex in [Connect your AI](#/athena/settings?…)" is a
    link to a place in this app (same tab); anything but http(s), mailto and #/ places stays text."""
    md = STATIC / "js" / "markdown.js"
    text = "Connect it in [Connect your AI](#/athena/settings?p=/account/ai). [x](javascript:alert(1)) [y](https://a.example)"
    out = json.loads(run_node(f"import {{ parse }} from {json.dumps(md.as_uri())};\n"
                              f"console.log(JSON.stringify(parse({json.dumps(text)})));"))[0]["html"]
    assert '<a href="#/athena/settings?p=/account/ai">Connect your AI</a>' in out
    assert "[x](javascript:alert(1))" in out and 'href="https://a.example" target="_blank"' in out


def test_new_product_opens_athenas_add_a_product_for_admins_and_leads_only():
    """With Athena on, a product is one of Athena's: "New product" (sidebar, composer, palette, Move to product) opens
    her Add a product page, for an Admin or a Lead, and is hidden from everyone else. It never makes a chat folder."""
    product = (JS / "athena-product.js").read_text()
    assert "can(s.athenaUser, 'products')" in product and "navigate(pageHref('/projects/new'))" in product  # round 9: by permission
    sidebar = (JS / "sidebar.js").read_text()
    assert "New product" not in sidebar, "the sidebar has no New product under Agents (the product picker's Add a product is the way)"
    for name in ("composer.js", "palette.js", "projects.js"):
        src = (JS / name).read_text()
        assert "canAddProduct" in src and "addProduct(" in src, name
        assert "overlay: { type: 'project' } })}>New product" not in src and "label: 'New product', icon: 'layers', run: () => store.set" not in src, name


def test_setup_is_never_offered_as_a_chat_on_ones_own_ai():
    """Round 9: chats run on the person's own Claude Code or Codex, which can't show approval cards, so a change asked
    for in chat is refused. Nothing offers "Do it in chat" for setup; the Setup tab's box asks questions only."""
    for name in ("athena-today.js", "athena-setup.js"):
        assert "Do it in chat" not in (JS / name).read_text(), name
    setup = (JS / "athena-setup.js").read_text()
    assert "Each change shows up as an approval card" not in setup and "doesn’t change settings from chat" in setup
