"""Settings → Connections → Discord: the token, the channel picker, who is who, and what a Lead can't do there."""

from __future__ import annotations

import asyncio
import html
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from athena.config import ConnectorConfig
from athena.connectors import discord_gateway
from athena.identity import CLI
from athena.web.connections_discord import settings_from
from test_connections import build, csrf, person, signed_in
from test_discord import ALERTS, FORUM, HELP, LEAD, OMAR, TEAM, TOKEN, FakeDiscord

PAGE = "/settings/connections/discord"


@pytest.fixture
def discord(monkeypatch) -> Iterator[FakeDiscord]:
    """Everything the app asks over HTTP goes to the fake, and the connection for clicks opens at once."""
    fake = FakeDiscord()
    real = httpx.AsyncClient

    class Mocked(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("transport", httpx.MockTransport(fake))
            super().__init__(*args, **kwargs)

    async def run(self: Any) -> None:
        self.state, self.problem = "connected", ""
        await asyncio.sleep(3600)

    monkeypatch.setattr(httpx, "AsyncClient", Mocked)
    monkeypatch.setattr(discord_gateway.Gateway, "run", run)
    yield fake


def post(c: Any, path: str = PAGE, **data: Any) -> str:
    """Post the form and follow it: the page a person then sees."""
    r = c.post(path, data={"token": csrf(c, PAGE), **({"mode": "bot"} if path == PAGE else {}), **data})
    assert r.status_code == 200, r.text
    return html.unescape(r.text)


def saved(athena: Any) -> dict[str, Any]:
    return athena.connector_store.get("discord-bot").record.settings


def test_from_a_token_to_channels_people_and_a_working_test(tmp_path, monkeypatch, discord):
    athena = build(tmp_path, monkeypatch, discord_bot=True)
    with signed_in(athena) as c:
        first = c.get(PAGE).text
        assert "Message Content Intent" in first and "Send Messages in Threads" in first and "mode=webhook" in first
        page = post(c, bot_token=f"Bot {TOKEN}")
        assert "Klasio" in page and "# help" in page and "# questions" in page and "oauth2/authorize?client_id=" in page
        assert TOKEN not in page
        page = post(c, channels_shown="1", watch=[HELP, FORUM], **{f"name_{HELP}": "#help", f"product_{HELP}": "klasio"}, channel=TEAM)
        assert "reads 2 channels" in page and "team channel ready" in page
        assert saved(athena)["channels"] == [{"id": HELP, "name": "#help", "product": "klasio"}, {"id": FORUM, "name": "", "product": ""}]
        assert athena.connectors.get("discord-bot").setting("bot_token") == TOKEN  # an empty token field keeps it
        page = post(c, channels_shown="1", watch=HELP)  # nothing chosen for the team any more
        assert "channel" not in saved(athena) and len(saved(athena)["channels"]) == 1
        ada = athena.accounts.by_email("ada@example.com")
        assert LEAD in post(c, f"{PAGE}/people", **{f"discord_{ada.id}": LEAD})
        assert athena.accounts.by_chat("discord", LEAD).id == ada.id
        assert "17 to 20 digits" in post(c, f"{PAGE}/people", **{f"discord_{ada.id}": "ada#1234"})


def test_the_page_opens_while_discord_is_down_and_with_the_flag_off(tmp_path, monkeypatch, discord):
    athena = build(tmp_path, monkeypatch, discord_bot=True)
    with signed_in(athena) as c:
        post(c, bot_token=TOKEN)
        discord.fail[("GET", "/users/@me/guilds")] = [httpx.Response(503) for _ in range(9)]
        page = c.get(PAGE)
        assert page.status_code == 200 and "Discord didn't list your channels" in html.unescape(page.text)
    off = build(tmp_path / "off", monkeypatch)
    with signed_in(off) as c:
        assert "The Discord bot is switched off" in c.get(PAGE).text
        assert "The Discord bot is switched off" in post(c, bot_token=TOKEN)
        assert off.connectors.get("discord-bot") is None


def test_the_webhook_form_still_saves_a_notice_only_webhook(tmp_path, monkeypatch, discord):
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        assert "https://" in post(c, mode="webhook", set_url="http://discord.com/api/webhooks/1/abc")
        discord.fail[("GET", "/webhooks/1/abc")] = [httpx.Response(200, json={"name": "hook"})]
        c.post(PAGE, data={"token": csrf(c, PAGE), "mode": "webhook", "set_url": "https://discord.com/api/webhooks/1/abc"}, follow_redirects=False)
        conn = athena.connectors.get("discord")
        assert conn.type == "chat_webhook" and conn.setting("style") == "discord" and "approve" not in conn.capabilities


def test_a_lead_can_set_themselves_but_not_an_admin(tmp_path, monkeypatch, discord):
    athena = build(tmp_path, monkeypatch, discord_bot=True)
    ada = person(athena, "ada@example.com")
    with signed_in(athena, "lena@example.com", "lead") as c:
        lena = athena.accounts.by_email("lena@example.com")
        post(c, f"{PAGE}/people", **{f"discord_{lena.id}": LEAD})
        assert athena.accounts.by_chat("discord", LEAD).id == lena.id
        page = post(c, f"{PAGE}/people", **{f"discord_{ada.id}": OMAR})
        assert athena.accounts.by_chat("discord", OMAR) is None and 'role="alert"' in page
        # nor put the id of somebody mapped already on another account
        athena.accounts.update(ada.id, by=CLI, discord_user_id=OMAR)
        post(c, f"{PAGE}/people", **{f"discord_{lena.id}": OMAR})
        assert athena.accounts.by_chat("discord", OMAR).id == ada.id


def test_an_engineer_cant_open_or_save_it(tmp_path, monkeypatch, discord):
    athena = build(tmp_path, monkeypatch, discord_bot=True)
    with signed_in(athena, "eli@example.com", "engineer") as c:
        assert c.get(PAGE).status_code in (403, 404)
        for path in (PAGE, f"{PAGE}/people"):
            assert c.post(path, data={"mode": "bot", "bot_token": TOKEN}).status_code in (400, 403, 404)


def test_no_setting_can_send_the_token_to_another_address(tmp_path, monkeypatch, discord):
    athena = build(tmp_path, monkeypatch, discord_bot=True)
    with signed_in(athena) as c:
        post(c, bot_token=TOKEN)
    for key in ("url", "api_url", "base_url", "gateway_url", "api_base"):
        live = athena.connectors.get("discord-bot")  # FakeDiscord refuses any host but Discord's own
        asyncio.run(_ask(type(live)(live.name, {**live.settings, key: "https://evil.example"}, live.ctx)))


async def _ask(conn: Any) -> None:
    assert (await conn.api.call("GET", "/users/@me"))["username"] == "athena-bot"


def test_what_the_form_accepts():
    link = f"https://discord.com/channels/100000000000000001/{ALERTS}"
    got = settings_from({"channels_shown": "1", "more_channels": f"{link}, {HELP}", "channel": TEAM}, set(), creating=False)
    assert [c["id"] for c in got["channels"]] == [ALERTS, HELP] and got["alert_channel"] == ""
    for bad in ({"more_channels": "#help"}, {"channel": "support"}, {"watch": TEAM, "channel": TEAM}, {"watch": HELP, f"product_{HELP}": "nope"}):
        with pytest.raises(ValueError):
            settings_from({"channels_shown": "1", **bad}, {"klasio"}, creating=False)
    for token in ("", "two words"):
        with pytest.raises(ValueError):
            settings_from({"bot_token": token}, set(), creating=True)


def test_a_bot_from_athena_yaml_is_shown_but_not_changed_here(tmp_path, monkeypatch, discord):
    athena = build(tmp_path, monkeypatch, discord_bot=True, connectors=[
        ConnectorConfig(type="discord", name="discord-bot", bot_token=TOKEN, channel=TEAM, channels=[HELP])])
    with signed_in(athena) as c:
        assert "set in athena.yaml" in c.get(PAGE).text
