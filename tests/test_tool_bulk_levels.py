"""Setup → Tools & MCP, many tools at once: what a bulk change does, what it says first, and what it leaves alone."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import mcp_store
from athena.config import McpServerConfig
from athena.connectors.mcp import McpConnection
from athena.db import AuditEvent
from athena.web.tool_levels import matcher
from test_setup_wizard import PW, csrf_of, fresh, schema, signed_in


def tool_called(name: str, read_only: bool = False, destructive: bool = False) -> SimpleNamespace:
    return SimpleNamespace(name=name, description=name.replace("_", " "), input_schema=schema(),
                           annotations=SimpleNamespace(readOnlyHint=read_only, destructiveHint=destructive))


TOOLS = [tool_called(f"list_{n}", read_only=True) for n in ("sites", "users")] \
    + [tool_called(f"update_{n}") for n in ("site", "user", "plan")] \
    + [tool_called("delete_site", destructive=True)]
URL = "/setup/tools/hosting/tools"


@pytest.fixture
def hosting(tmp_path, monkeypatch):
    async def fake_open(self, timeout: float = 30.0) -> None:
        self.tools = list(TOOLS)

    monkeypatch.setattr(McpConnection, "open", fake_open)
    athena = fresh(tmp_path, monkeypatch)
    c = signed_in(athena)
    c.athena, c.csrf = athena, csrf_of(c.get("/setup/tools").text)
    c.post("/setup/tools/check", data={"token": c.csrf, "name": "hosting", "url": "https://mcp.example.com/mcp", "level": "3"})
    r = c.post("/setup/tools/add", data=table(c, None), follow_redirects=False)
    assert "added" in r.headers["location"], r.text
    yield c
    c.__exit__(None, None, None)


def mark(c: TestClient, query: str) -> str:
    """The page's own mark of what was saved when it was opened."""
    return hidden(c.get(f"/setup/tools?{query}").text, "opened")[0]


def table(c: TestClient, stored: dict | None, **changes: str) -> dict:
    """The whole table as the page posts it: every tool on, at its saved level unless `changes` says otherwise."""
    levels = stored["levels"] if stored else {"list_sites": 1, "list_users": 1, "update_site": 3, "update_user": 3, "update_plan": 3,
                                              "delete_site": 5}
    return {"token": c.csrf, "do": "save", "opened": mark(c, "server=hosting" if stored else "review=1"), "allow": list(levels), **{f"level:{t}": str(n) for t, n in levels.items()},
            **{f"level:{t}": v for t, v in changes.items()}}


def saved(c: TestClient) -> dict:
    return c.athena.setup.mcp.get("hosting")


def hidden(page: str, name: str) -> list[str]:
    return re.findall(rf'name="{re.escape(name)}" value="([^"]*)"', page)


def follow(c: TestClient, page: str, form: dict) -> dict:
    """The form as the page answered a preview with it: the levels it shows, and what it has shown losing a reviewer."""
    levels = dict(re.findall(r'name="level:([^"]+)" value="(\d)" form="[^"]+" checked', page))
    bulk = dict(re.findall(r'name="bulk:([^"]+)" value="(\d)"', page))
    return {"token": c.csrf, "do": "save", "allow": form["allow"], **{f"level:{t}": n for t, n in levels.items()},
            **{f"bulk:{t}": n for t, n in bulk.items()}, "seen": hidden(page, "seen"), "opened": hidden(page, "opened")[0],
            "new_default": hidden(page, "new_default")[:1]}


def last_audit(c: TestClient, action: str) -> dict:
    with c.athena.db.session() as s:
        return s.scalars(select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.id.desc())).first().detail


def test_names_match_whole_with_a_star_and_anywhere_without():
    assert [t.name for t in TOOLS if matcher("list_*")(t.name)] == ["list_sites", "list_users"]
    assert [t.name for t in TOOLS if matcher("SITE")(t.name)] == ["list_sites", "update_site", "delete_site"]
    assert [t.name for t in TOOLS if matcher("*_plan, delete_*")(t.name)] == ["update_plan", "delete_site"]
    assert all(matcher("  ")(t.name) for t in TOOLS) and not matcher("[a-z]")("list_sites")


def test_a_preview_says_which_tools_lose_a_reviewer_and_saves_nothing(hosting):
    before = saved(hosting)
    form = {**table(hosting, before), "do": "bulk", "bulk_to": "1"}
    page = hosting.post(URL, data=form).text
    assert "4 tools lose a reviewer" in page and "two people → no reviewer" in page and "one reviewer → no reviewer" in page
    assert "Not saved: 4 levels changed · 4 lose a reviewer" in page
    assert page.index("delete_site</span>") < page.index("update_plan</span>")  # the one that deletes comes first
    assert saved(hosting) == before
    r = hosting.post(URL, data=follow(hosting, page, form), follow_redirects=False)
    assert r.headers["location"] == "/setup/tools?done=saved%3Ahosting"
    assert set(saved(hosting)["levels"].values()) == {1} and saved(hosting)["by_hand"] == []
    assert hosting.athena.toolbox.tools["mcp__hosting__delete_site"].level == 1
    log = last_audit(hosting, "mcp.tools_changed")
    assert log["changed"] == {"delete_site": [5, 1], "update_plan": [3, 1], "update_site": [3, 1], "update_user": [3, 1]}
    assert set(log["lost_reviewer"]) == set(log["changed"])


def test_the_server_holds_back_a_save_that_lowers_many_tools_unseen(hosting):
    before = saved(hosting)
    form = table(hosting, before, update_site="0", update_user="1")
    page = hosting.post(URL, data=form, follow_redirects=False)
    assert page.status_code == 200 and "Not saved yet. Check what this lowers" in page.text and saved(hosting) == before
    # Agreeing to that list doesn't agree to a longer or a lower one.
    more = {**follow(hosting, page.text, form), "level:delete_site": "0", "level:update_plan": "0"}
    assert "4 tools lose a reviewer" in hosting.post(URL, data=more).text and saved(hosting) == before
    assert hosting.post(URL, data=follow(hosting, page.text, form), follow_redirects=False).status_code == 303
    assert saved(hosting)["levels"]["update_site"] == 0


def test_one_tool_lowered_by_hand_saves_at_once_and_counts_as_set_by_hand(hosting):
    r = hosting.post(URL, data=table(hosting, saved(hosting), update_site="2"), follow_redirects=False)
    assert r.status_code == 303 and saved(hosting)["by_hand"] == ["update_site"]
    assert "set by hand" in hosting.get("/setup/tools?server=hosting").text


def test_levels_set_by_hand_are_kept_unless_asked(hosting):
    hosting.post(URL, data=table(hosting, saved(hosting), update_site="4"))
    form = {**table(hosting, saved(hosting)), "do": "bulk", "bulk_to": "5"}
    page = hosting.post(URL, data=form).text
    assert "Kept 1 level set by hand." in page
    hosting.post(URL, data=follow(hosting, page, form))
    assert saved(hosting)["levels"] == {**dict.fromkeys(saved(hosting)["levels"], 5), "update_site": 4}
    assert saved(hosting)["by_hand"] == ["update_site"]
    form = {**table(hosting, saved(hosting)), "do": "bulk", "bulk_to": "5", "bulk_by_hand": "1"}
    hosting.post(URL, data=follow(hosting, hosting.post(URL, data=form).text, form))
    assert set(saved(hosting)["levels"].values()) == {5} and saved(hosting)["by_hand"] == []


def test_an_edit_not_saved_yet_survives_a_bulk_change(hosting):
    form = {**table(hosting, saved(hosting), update_site="4"), "do": "bulk", "bulk_to": "5", "bulk_names": "update_*"}
    page = hosting.post(URL, data=form).text
    assert 'name="level:update_site" value="4" form="edit-form" checked' in page and "2 tools set to L5, not saved yet." in page


def test_a_server_added_before_hand_set_levels_were_kept_works_them_out(hosting):
    rows = hosting.athena.db.kv_get("mcp", "servers")
    rows[0].pop("by_hand")
    rows[0]["levels"]["update_user"] = 4
    hosting.athena.db.kv_set("mcp", "servers", rows)
    hosting.athena.apply_setup()
    assert hosting.get("/setup/tools?server=hosting").text.count("set by hand</span>") == 1


def test_hints_and_on_and_off_for_the_tools_that_match(hosting):
    form = {**table(hosting, saved(hosting), delete_site="4", update_plan="0"), "do": "bulk", "bulk_to": "hints", "bulk_by_hand": "1"}
    hosting.post(URL, data=follow(hosting, hosting.post(URL, data=form).text, form))
    assert saved(hosting)["levels"] == {"list_sites": 1, "list_users": 1, "update_site": 3, "update_user": 3, "update_plan": 3,
                                        "delete_site": 5}
    page = hosting.post(URL, data={**table(hosting, saved(hosting)), "do": "bulk", "bulk_to": "off", "bulk_names": "delete"}).text
    assert "1 tool turned off, not saved yet." in page and "5 of 6 allowed" in page and len(saved(hosting)["allow"]) == 6


def test_a_bulk_change_left_unpreviewed_is_previewed_not_dropped(hosting):
    before = saved(hosting)
    page = hosting.post(URL, data={**table(hosting, before), "do": "save", "bulk_to": "0"}).text
    assert "lose a reviewer" in page and saved(hosting) == before


def test_a_bulk_change_that_makes_no_sense_says_so(hosting):
    form = {**table(hosting, saved(hosting)), "do": "bulk"}
    for change, words in (({}, "Choose what to set the tools to."), ({"bulk_to": "9"}, "Choose what"),
                          ({"bulk_to": "1", "bulk_names": "nope_*"}, "No tool&#39;s name matches")):
        r = hosting.post(URL, data={**form, **change})
        assert r.status_code == 422 and words in r.text, change


def test_a_save_that_leaves_a_tool_out_keeps_its_level(hosting):
    hosting.post(URL, data={"token": hosting.csrf, "opened": mark(hosting, "server=hosting"), "allow": ["update_site"]})
    assert saved(hosting)["allow"] == ["update_site"] and saved(hosting)["levels"]["delete_site"] == 5


def test_a_new_server_is_not_added_until_lowered_levels_are_shown(hosting):
    hosting.post("/setup/tools/check", data={"token": hosting.csrf, "name": "crm", "url": "https://crm.example.com/mcp", "level": "3"})
    form = {**table(hosting, None), "do": "bulk", "bulk_to": "1"}
    page = hosting.post("/setup/tools/add", data=form).text
    assert "Found 6 tools on crm" in page and "4 tools lose a reviewer" in page and hosting.athena.setup.mcp.get("crm") is None
    r = hosting.post("/setup/tools/add", data={**table(hosting, None), "bulk_to": "", **{f"level:{t.name}": "1" for t in TOOLS}})
    assert "Not saved yet" in r.text and hosting.athena.setup.mcp.get("crm") is None
    r = hosting.post("/setup/tools/add", data=follow(hosting, page, form), follow_redirects=False)
    assert r.headers["location"] == "/setup/tools?done=added%3Acrm"
    assert set(hosting.athena.setup.mcp.get("crm")["levels"].values()) == {1} and len(last_audit(hosting, "mcp.server_added")["lost_reviewer"]) == 4


def test_a_bulk_change_cannot_lower_crisps_customer_facing_tools(hosting):
    tools = [tool_called("send_conversation_message_text"), tool_called("get_conversation")]
    hosting.athena.setup.mcp.add(McpServerConfig(name="crisp", url="https://api.crisp.chat/mcp/", level=3, allow=[t.name for t in tools]),
                                 by="ada", taken=set())
    hosting.athena.apply_setup()
    hosting.portal.call(mcp_store.start, hosting.athena, hosting.athena.setup.mcp.config("crisp"))
    mcp_store.connection(hosting.athena, "crisp").tools = tools
    page = hosting.post("/setup/tools/crisp/tools", data={"token": hosting.csrf, "do": "bulk", "bulk_to": "0",
                                                          "allow": [t.name for t in tools]}).text
    assert 'name="level:send_conversation_message_text" value="3" form="edit-form" checked' in page and "stays at L3 or above" in page
    assert 'name="level:get_conversation" value="0" form="edit-form" checked' in page


def sign_in(c: TestClient, role: str) -> tuple[TestClient, str]:
    """Someone else, with their own session and their own form token (so a refusal is about the role, not the token)."""
    email = f"{role}@example.com"
    c.athena.accounts.create(email=email, role=role, by="ada", password=PW, must_change=False)
    other = TestClient(c.app)
    assert other.post("/api/auth/login", json={"email": email, "password": PW}).status_code == 200
    return other, csrf_of(other.get("/account").text)


@pytest.mark.parametrize("role", ["lead", "engineer", "viewer"])
def test_without_the_settings_permission_nobody_changes_levels(hosting, role):
    if role == "lead":  # a Lead holds it by default; here an Admin took it away
        hosting.athena.permissions.save({"lead": {"perms": {"settings": False}}}, actor=hosting.athena.identity.get("ada"))
    before, (other, token) = saved(hosting), sign_in(hosting, role)
    form = {**table(hosting, before), "token": token, "do": "bulk", "bulk_to": "0"}
    for path, data in ((URL, form), (URL, {**form, "do": "save", "bulk_to": ""}), (URL, {**form, "do": "default", "default_to": "0"}),
                       ("/setup/tools/add", form)):
        r = other.post(path, data=data)
        assert r.status_code == 403 and "token" not in r.text.lower(), (role, path, r.text)
    assert saved(hosting) == before


def test_a_lead_with_the_settings_permission_sees_what_a_change_lowers_too(hosting):
    """The rule from before: Setup belongs to whoever holds the settings permission. They get the same check as an Admin."""
    lead, token = sign_in(hosting, "lead")
    r = lead.post(URL, data={**table(hosting, saved(hosting), update_site="0", delete_site="0"), "token": token})
    assert r.status_code == 200 and "2 tools lose a reviewer, 1 of them destructive" in r.text
    assert saved(hosting)["levels"]["delete_site"] == 5


def test_a_page_opened_before_someone_elses_save_never_undoes_it_unseen(hosting):
    opened = hidden(hosting.get("/setup/tools?server=hosting").text, "opened")[0]
    old = {**table(hosting, saved(hosting)), "opened": opened, "new_default": "3", "default_to": "3"}
    up = {**table(hosting, saved(hosting), update_site="5"), "do": "default", "default_to": "5", "default_for": "later"}
    assert hosting.post(URL, data=follow(hosting, hosting.post(URL, data=up).text, up), follow_redirects=False).status_code == 303
    assert (saved(hosting)["level"], saved(hosting)["levels"]["update_site"]) == (5, 5)

    r = hosting.post(URL, data={**old, "allow": [t for t in old["allow"] if t != "list_sites"]})
    assert r.status_code == 200 and "saved again after you opened this page" in r.text and "1 tool loses a reviewer" in r.text
    assert (saved(hosting)["level"], saved(hosting)["levels"]["update_site"]) == (5, 5)
    # an error in between shows no effect, so the page is still the old one
    wrong = hosting.post(URL, data={**old, "do": "bulk", "bulk_to": "1", "bulk_names": "nope_*"})
    assert wrong.status_code == 422 and hidden(wrong.text, "opened") == [opened]
    # seen now: pressing Save again keeps this version
    again = {**follow(hosting, r.text, old), "opened": hidden(r.text, "opened")[0]}
    assert hosting.post(URL, data=again, follow_redirects=False).status_code == 303
    assert saved(hosting)["levels"]["update_site"] == 3


def test_a_page_opened_before_someone_changed_who_gets_the_tools_says_so_first(hosting):
    old = {**table(hosting, saved(hosting)), "origins_shown": "1", "origins": list(mcp_store.ORIGIN_CHOICES)}
    assert hosting.post(URL, data={**old, "origins": ["chat", "draft"]}, follow_redirects=False).status_code == 303
    r = hosting.post(URL, data=old)
    assert "saved again after you opened this page" in r.text and "“Offered to” changes too" in r.text
    assert saved(hosting)["origins"] == ["chat", "draft"]
    again = {**follow(hosting, r.text, old), "origins_shown": "1", "origins": old["origins"]}
    assert hosting.post(URL, data=again, follow_redirects=False).status_code == 303 and saved(hosting)["origins"] is None


def test_a_page_without_its_mark_counts_as_an_old_one(hosting):
    form = table(hosting, saved(hosting), update_site="2")
    for lost in ({k: v for k, v in form.items() if k != "opened"}, {**form, "opened": ""}):
        r = hosting.post(URL, data=lost)
        assert r.status_code == 200 and "can&#39;t tell whether these tools were saved again" in r.text
        assert saved(hosting)["levels"]["update_site"] == 3


@pytest.mark.parametrize("name", ["prod", "staging"])
def test_add_never_adds_another_server_than_the_page_shows(hosting, name):
    def find(name: str, url: str) -> None:
        hosting.post("/setup/tools/check", data={"token": hosting.csrf, "name": name, "url": url, "level": "3"})

    find("staging", "https://staging.example.com/mcp")
    form = table(hosting, None)
    find(name, "https://prod.example.com/mcp")  # in another tab
    r = hosting.post("/setup/tools/add", data=form)
    assert r.status_code == 200 and "https://prod.example.com/mcp" in r.text and "found another server's tools" in r.text.replace("&#39;", "'")
    assert hosting.athena.setup.mcp.get(name) is None
    assert "added" in hosting.post("/setup/tools/add", data=follow(hosting, r.text, form), follow_redirects=False).headers["location"]


def test_a_tool_someone_turned_off_is_marked_where_this_page_has_it_on(hosting):
    old = table(hosting, saved(hosting))
    hosting.post(URL, data={**old, "allow": [t for t in old["allow"] if t != "list_sites"]})
    page = hosting.post(URL, data=old).text
    assert page.count(">was off<") == 1 and page.index('data-tool="list_sites"') < page.index(">was off<") < page.index('data-tool="list_users"')


def test_a_default_level_without_a_choice_of_tools_leaves_the_ones_set_by_hand(hosting):
    hosting.post(URL, data=table(hosting, saved(hosting), update_site="4"))
    page = hosting.post(URL, data={**table(hosting, saved(hosting)), "do": "default", "default_to": "1"}).text
    assert 'name="level:update_site" value="4" form="edit-form" checked' in page and "Kept 1 level set by hand" in page


def test_a_connected_server_that_starts_listing_a_name_twice_shows_and_keeps_one(hosting):
    mcp_store.connection(hosting.athena, "hosting").tools = [*TOOLS, tool_called("delete_site", read_only=True)]
    assert hosting.get("/setup/tools?server=hosting").text.count('data-tool="delete_site"') == 1
    r = hosting.post(URL, data=table(hosting, saved(hosting), update_site="4"), follow_redirects=False)
    assert "saved" in r.headers["location"] and hosting.athena.toolbox.tools["mcp__hosting__delete_site"].kind == "delete"


def test_a_page_nobody_saved_over_saves_at_once(hosting):
    opened = hidden(hosting.get("/setup/tools?server=hosting").text, "opened")[0]
    r = hosting.post(URL, data={**table(hosting, saved(hosting), update_site="2"), "opened": opened}, follow_redirects=False)
    assert r.status_code == 303 and saved(hosting)["levels"]["update_site"] == 2


def default_choices(page: str) -> list[str]:
    return re.findall(r'<option value="(\w+)"', page.split('name="default_for"', 1)[1].split("</select>", 1)[0])


def test_the_first_choice_for_a_default_level_never_changes_a_level_set_by_hand(hosting):
    assert default_choices(hosting.get("/setup/tools?server=hosting").text) == ["kept", "later", "all"]
    # changed in the table and not saved yet: still set by hand
    form = {**table(hosting, saved(hosting), update_site="4"), "do": "default", "default_to": "1", "default_for": "kept"}
    page = hosting.post(URL, data=form).text
    assert 'name="level:update_site" value="4" form="edit-form" checked' in page and "Kept 1 level set by hand" in page
    by_hand = table(hosting, saved(hosting), list_sites="0", list_users="0", update_site="4", update_user="4", update_plan="4")
    assert hosting.post(URL, data=by_hand, follow_redirects=False).status_code == 303
    form = {**table(hosting, saved(hosting), delete_site="4")}
    page = hosting.post(URL, data=form, follow_redirects=False)
    page = page if page.status_code == 200 else hosting.get("/setup/tools?server=hosting")
    assert default_choices(page.text) == ["later", "all"]


def test_an_error_leaves_the_unsaved_changes_counted_in_the_bar(hosting):
    form = {**table(hosting, saved(hosting), update_site="4", update_user="4"), "do": "bulk", "bulk_to": "0", "bulk_names": "nope_*"}
    r = hosting.post(URL, data=form)
    assert r.status_code == 422 and "Not saved: 2 levels changed" in r.text


def test_a_server_with_no_tools_can_change_its_default_level(hosting):
    mcp_store.connection(hosting.athena, "hosting").tools = []
    assert default_choices(hosting.get("/setup/tools?server=hosting").text) == ["later"]
    for which in ("later", "all"):
        r = hosting.post(URL, data={"token": hosting.csrf, "do": "default", "default_to": "4", "default_for": which})
        assert r.status_code == 200 and "Default level L3 → L4" in r.text


def test_a_server_with_two_tools_of_one_name_is_refused_before_it_is_added(hosting, monkeypatch):
    async def two(self, timeout: float = 30.0) -> None:
        self.tools = [tool_called("sync", read_only=True), tool_called("sync", destructive=True)]

    monkeypatch.setattr(McpConnection, "open", two)
    r = hosting.post("/setup/tools/check", data={"token": hosting.csrf, "name": "crm", "url": "https://crm.example.com/mcp", "level": "3"})
    assert "more than one tool named sync" in r.text and hosting.athena.setup.mcp.pending("ada") is None


def test_reloading_a_preview_goes_back_to_the_saved_tools(hosting):
    assert hosting.get(URL, follow_redirects=False).headers["location"] == "/setup/tools?server=hosting"
    assert hosting.get("/setup/tools/add", follow_redirects=False).headers["location"] == "/setup/tools?review=1"


# ----- a connected server's default level ----------------------------------------------------------------


def test_the_default_level_applies_to_the_tools_not_set_by_hand(hosting):
    hosting.post(URL, data=table(hosting, saved(hosting), update_site="2"))
    page = hosting.get("/setup/tools?server=hosting").text
    assert "5 tools not set by hand" in page and "All 6, by hand too" in page and "Default L3" in page
    form = {**table(hosting, saved(hosting)), "do": "default", "default_to": "4", "default_for": "kept", "new_default": "3"}
    page = hosting.post(URL, data=form).text
    assert "Default level L3 → L4. 2 tools set to L4, or to what their own hints say, not saved yet." in page and "Kept 1 level set by hand." in page and saved(hosting)["level"] == 3
    assert hosting.post(URL, data=follow(hosting, page, form), follow_redirects=False).status_code == 303
    assert saved(hosting)["level"] == 4 and saved(hosting)["levels"] == {
        "list_sites": 1, "list_users": 1, "update_site": 2, "update_user": 4, "update_plan": 4, "delete_site": 5}
    assert last_audit(hosting, "mcp.tools_changed")["default_level"] == [3, 4]
    assert "Default L4" in hosting.get("/setup/tools").text


def test_the_default_level_can_be_for_every_tool_or_only_later_ones(hosting):
    hosting.post(URL, data=table(hosting, saved(hosting), update_site="2"))
    before = saved(hosting)["levels"]
    form = {**table(hosting, saved(hosting)), "do": "default", "default_to": "1", "default_for": "later", "new_default": "3"}
    page = hosting.post(URL, data=form).text
    assert "Tools added later would start with no reviewer instead of one reviewer." in page
    hosting.post(URL, data=follow(hosting, page, form))
    assert saved(hosting)["level"] == 1 and saved(hosting)["levels"] == before
    form = {**table(hosting, saved(hosting)), "do": "default", "default_to": "4", "default_for": "all", "new_default": "1"}
    hosting.post(URL, data=follow(hosting, hosting.post(URL, data=form).text, form))
    assert saved(hosting)["levels"] == {"list_sites": 1, "list_users": 1, "update_site": 4, "update_user": 4, "update_plan": 4, "delete_site": 5}
    assert saved(hosting)["by_hand"] == []


@pytest.mark.parametrize("which", ["kept", "all"])
def test_a_lower_default_level_never_takes_the_reviewers_from_a_destructive_tool(hosting, which):
    form = {**table(hosting, saved(hosting)), "do": "default", "default_to": "1", "default_for": which, "new_default": "3"}
    page = hosting.post(URL, data=form).text
    assert "3 tools lose a reviewer:" in page and "destructive:" not in page
    hosting.post(URL, data=follow(hosting, page, form))
    assert saved(hosting)["levels"] == {**dict.fromkeys(saved(hosting)["levels"], 1), "delete_site": 5}


def test_a_preview_counts_the_destructive_tools_that_lose_a_reviewer(hosting):
    page = hosting.post(URL, data={**table(hosting, saved(hosting)), "do": "bulk", "bulk_to": "1"}).text
    assert "4 tools lose a reviewer, 1 of them destructive:" in page


def test_each_preview_button_says_what_it_previews(hosting):
    page = hosting.get("/setup/tools?server=hosting").text
    assert 'aria-label="Preview the change to many tools"' in page and 'aria-label="Preview the default level"' in page


def test_a_long_preview_opens_its_list_when_a_destructive_tool_is_on_it(hosting):
    mcp_store.connection(hosting.athena, "hosting").tools = [*TOOLS, *(tool_called(f"change_{n}") for n in range(9))]
    page = hosting.post(URL, data={**table(hosting, saved(hosting)), "do": "bulk", "bulk_to": "0"}).text
    assert "13 tools lose a reviewer, 1 of them destructive:" in page
    assert '<details class="lowered" open>' in page


def test_the_page_says_what_each_level_means_above_the_tools(hosting):
    page = hosting.get("/setup/tools?server=hosting").text
    words = page.index("Who says yes before Athena uses a tool: <b>L0–L2</b> no reviewer")
    assert words < page.index('data-tool="list_sites"') and "<b>L5</b> two people." in page[words:words + 400]


def test_save_with_a_new_default_level_picked_shows_it_first(hosting):
    form = {**table(hosting, saved(hosting)), "default_to": "0", "default_for": "all", "new_default": "3", "bulk_to": "5",
            "bulk_names": "delete_*"}
    page = hosting.post(URL, data=form).text
    # Both were filled in, so both are shown: neither is dropped.
    assert "Default level L3 → L0" in page and "5 levels changed · 3 lose a reviewer" in page
    assert 'name="level:delete_site" value="5" form="edit-form" checked' in page and saved(hosting)["level"] == 3


def test_a_tool_the_server_adds_later_is_off_and_starts_from_its_hints(hosting):
    rows = hosting.athena.db.kv_get("mcp", "servers")
    rows[0]["level"] = 0
    hosting.athena.db.kv_set("mcp", "servers", rows)
    hosting.athena.apply_setup()
    mcp_store.connection(hosting.athena, "hosting").tools = [*TOOLS, tool_called("delete_everything", destructive=True)]
    page = hosting.get("/setup/tools?server=hosting").text
    assert "6 of 7 allowed" in page and 'name="level:delete_everything" value="5" form="edit-form" checked' in page


def test_a_server_from_athena_yaml_shows_its_default_and_no_controls(hosting):
    hosting.athena.config.mcp_servers.append(McpServerConfig(name="wiki", url="https://wiki.example.com/mcp", level=2))
    hosting.portal.call(mcp_store.start, hosting.athena, hosting.athena.config.mcp_servers[-1])
    page = hosting.get("/setup/tools?server=wiki").text
    assert "Default L2" in page and 'name="default_to"' not in page and 'name="bulk_to"' not in page
    r = hosting.post("/setup/tools/wiki/tools", data={"token": hosting.csrf, "do": "default", "default_to": "0"}, follow_redirects=False)
    assert "added%20here" in r.headers["location"] and hosting.athena.config.mcp_servers[-1].level == 2
