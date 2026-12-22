"""Athena's records in the ⌘K palette (static/js/athena-search.js, Athena's search.py): the bridge lets a search
through as a POST and nothing else by that name, the page asks for it that way, and results are shown as text."""
from __future__ import annotations

import re

from agentwebui.athena import ALLOWED

from .test_athena import athena_settings, fake_athena  # noqa: F401
from .test_athena_home import STATIC


def test_the_bridge_allows_a_search_as_a_post_only():
    assert ALLOWED["POST"].fullmatch("search")
    for method in ("GET", "PUT"):
        assert not ALLOWED[method].fullmatch("search")
    assert not ALLOWED["POST"].fullmatch("search/anything")


async def test_a_search_with_its_words_in_the_address_never_reaches_athena(settings_for, client_for, fake_athena):  # noqa: F811
    client = await client_for(athena_settings(settings_for, fake_athena))
    assert (await client.get("/api/athena/search", params={"q": "priya"})).status == 404
    assert fake_athena.seen == []


def test_the_palette_sends_the_words_in_the_body_and_shows_results_as_text():
    search, palette = ((STATIC / "js" / name).read_text() for name in ("athena-search.js", "palette.js"))
    assert "'/api/athena/search', { method: 'POST'" in search and "search?q=" not in search
    assert "'/api/search', { method: 'POST'" in palette and "search?q=" not in palette
    assert "dangerouslySetInnerHTML" not in search + palette
    for state in ("Searching Athena…", "didn’t work just now", "Try again", "Nothing matches"):
        assert state in palette, state


def test_the_palette_opens_from_a_framed_console_page():
    embed = (STATIC / "js" / "athena-embed.js").read_text()
    handler = embed[embed.index("window.addEventListener('message'"):]
    assert re.search(r"m\.type === 'athena:search'\) \{ openPalette\(\)", handler)
    assert handler.index("e.origin !== origin") < handler.index("athena:search")  # only Athena's console may ask
