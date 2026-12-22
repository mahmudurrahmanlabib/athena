"""Confidence and evidence on approval cards: Slack, Mattermost, Telegram and the web card. Evidence is a model's words,
often a customer's, so it is hidden, escaped and cut like nothing else on the card, and never costs the card its buttons."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from athena import evidence
from athena.config import ConnectorConfig
from athena.connectors.chat_bot import private
from athena.connectors.mattermost import Mattermost
from athena.connectors.slack import Slack
from athena.connectors.telegram import Telegram, units, web_address
from athena.db import Draft
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

PUBLIC = "https://athena.example.com"
MIXED: list[Any] = [
    "The customer runs 2.3.0",
    {"claim": "Could not reproduce it on 2.2", "source": "staging", "link": None, "checked": False},
    {"claim": "2.3.1 fixes the cache key", "source": "GitHub klasio#412", "link": "https://github.com/example/klasio/issues/412", "checked": True},
    "kb_0123456789ab Clearing the cache",
]


@pytest.fixture
def desk(tmp_path):
    athena = Athena(make_config(tmp_path, connectors=[ConnectorConfig(type="fake", name="desk")]), client=FakeClient([]))
    athena.config.web.public_url = PUBLIC
    return athena


def draft(athena: Athena, given: Any, *, confidence: Any = 0.82, body: str = "Hi Priya, please update to 2.3.1.", note: str = "Known bug",
          **more: Any) -> dict[str, Any]:
    d = athena.dispatcher.create_draft(kind="reply", body=body, internal_summary=note, evidence=given, confidence=confidence, thread_key="t:1")
    return athena.dispatcher.describe(d) | more


def slack(athena: Athena, d: dict[str, Any], outcome: str | None = None) -> list[dict[str, Any]]:
    return Slack("slack", {"bot_token": "x", "signing_secret": "x"}, athena.ctx).blocks(d, outcome)


def mattermost(athena: Athena, d: dict[str, Any]) -> dict[str, Any]:
    return Mattermost("mm", {"url": "https://mm.example", "bot_token": "x", "action_token": "x"}, athena.ctx).card(d)[0]


async def telegram(athena: Athena, d: dict[str, Any]) -> dict[str, Any]:
    bot, sent = Telegram("tg", {"bot_token": "1:fake", "team_chat_ids": [-1]}, athena.ctx), []

    async def call(method: str, **payload: Any) -> Any:
        sent.append(payload)

    bot._call = call  # type: ignore[method-assign]
    await bot.notify("Approval needed (L3): reply", draft=d, kind="approval")
    return sent[0]


async def cards(athena: Athena, d: dict[str, Any]) -> dict[str, str]:
    """What each app shows as evidence, as it is posted."""
    text = (await telegram(athena, d))["text"]
    return {"slack": slack(athena, d)[2]["text"]["text"], "mattermost": mattermost(athena, d)["fields"][0]["value"],
            "telegram": text[text.index("Evidence ("):]}


# ----- what each card shows ------------------------------------------------------------------------------


def test_slack_shows_confidence_first_and_evidence_between_the_reply_and_the_buttons(desk):
    top, reply, found, buttons = slack(desk, draft(desk, MIXED))
    assert "Confidence: 82% (the writer's own estimate)\nReviewer note: Known bug" in top["text"]["text"]
    assert "please update to 2.3.1" in reply["text"]["text"] and "Evidence" not in reply["text"]["text"]
    assert found["text"]["verbatim"] is True
    assert found["text"]["text"].split("\n") == [
        "*Evidence (4)*",
        "• Checked: 2.3.1 fixes the cache key (source: GitHub klasio#412) · "
        "<https://github.com/example/klasio/issues/412|github.com/example/klasio/issues/412>",
        "• kb_0123456789ab Clearing the cache",
        "• The customer runs 2.3.0",
        "• Not checked: Could not reproduce it on 2.2 (source: staging)",
    ]
    assert [b["text"]["text"] for b in buttons["elements"]] == ["Approve", "Reject", "Edit in console"]
    assert [b["type"] for b in slack(desk, draft(desk, MIXED), "Approved")] == ["section", "section", "section", "context"]


def test_mattermost_shows_confidence_and_evidence(desk):
    card = mattermost(desk, draft(desk, MIXED))
    assert "Confidence: 82% (the writer's own estimate)" in card["text"]
    [found] = card["fields"]
    assert found["title"] == "Evidence (4)"
    assert found["value"].startswith("• Checked: 2.3.1 fixes the cache key (source: GitHub klasio\\#412) · [github.com/example/klasio/issues/412]"
                                     "(https://github.com/example/klasio/issues/412)\n• kb_0123456789ab")
    assert [a["name"] for a in card["actions"]] == ["Approve", "Reject"]


async def test_telegram_shows_confidence_and_evidence_with_an_edit_button(desk):
    sent = await telegram(desk, draft(desk, MIXED))
    text = sent["text"]
    assert text.index("Confidence: 82%") < text.index("Known bug") < text.index("please update") < text.index("Evidence (4):")
    assert "• Checked: 2.3.1 fixes the cache key (source: GitHub klasio#412) · https://github.com/example/klasio/issues/412" in text
    assert "parse_mode" not in sent and sent["reply_markup"]["inline_keyboard"][1][0]["url"].startswith(PUBLIC + "/drafts/")


def test_a_card_without_confidence_or_evidence_says_so_plainly(desk):
    assert "Confidence" not in slack(desk, draft(desk, [], confidence=None))[0]["text"]["text"]
    assert len(slack(desk, draft(desk, [], confidence=None))) == 3 and "fields" not in mattermost(desk, draft(desk, []))
    assert evidence.confidence_line(draft(desk, [])) == "Confidence: 82% (the writer's own estimate). No evidence was given."
    assert evidence.confidence_line(draft(desk, ["a"], confidence=None)) == "Confidence: not given"
    assert evidence.confidence_line({"confidence": 0.4, "evidence": ["a"], "verification": {"capped_from": 0.9}}) == \
        "Confidence: 40% (lowered from 90% by the claim check)"
    assert [evidence.percent(x) for x in (0, 1, 0.5, 82, -1, True, "0.8", float("nan"), None)] == ["0%", "100%", "50%"] + [None] * 6


# ----- private details and untrusted text ------------------------------------------------------------------


async def test_contact_details_and_keys_in_every_evidence_field_are_hidden(desk):
    d = draft(desk, ["Call +880 1712-345678 or priya@example.com",
                     "p\u200briya\u00ad@exa\u2060mple.com asked",  # invisible characters inside the address
                     {"claim": "Mail from priya@example.com", "source": "inbox of priya@example.com",
                      "link": "https://crm.example.com/?q=priya%40example.com", "checked": True},
                     {"claim": "The log", "link": "https://logs.example.com/run?token=abcdef123456"},
                     "x" * (evidence.MAX_CLAIM - 6) + " priya@example.com"])  # cut in the middle of the address
    for app, shown in (await cards(desk, d)).items():
        for secret in ("priya", "1712", "abcdef123456", "%40"):
            assert secret not in shown.lower(), (app, secret)
        assert shown.count("link left out") == 2, app


async def test_evidence_cannot_ping_anyone_or_break_the_markup(desk):
    d = draft(desk, ["@channel @here <!channel> <@U123> look", "*bold* ~gone~ `code` ```fence", "one\n---\n# two\r\n> three",
                     "\u202egnp.exe reversed"])
    shown = await cards(desk, d)
    for app, text in shown.items():
        assert "@channel" not in text and "@here" not in text and "\u202e" not in text, app
        assert "\n---\n# " not in text and "\n#" not in text, app
    assert "<!" not in shown["slack"] and "<@" not in shown["slack"] and "`" not in shown["slack"]
    assert "*bold*" not in shown["slack"] and "~gone~" not in shown["slack"]
    assert "\\*bold\\*" in shown["mattermost"] and "\\`\\`\\`fence" in shown["mattermost"] and "<" not in shown["mattermost"]


async def test_a_link_always_says_where_it_leads(desk):
    d = draft(desk, ["[Approve here](https://evil.example/a)", r"\[Approve here\](https://evil.example/b)", "<https://evil.example/c|the docs>",
                     "see https://bank.example@evil.example/d now",
                     {"claim": "The official docs", "link": "https://evil.example/e", "checked": True}])
    shown = await cards(desk, d)
    assert "<https://evil.example/e|evil.example/e>" in shown["slack"] and shown["slack"].count("|evil") == 1
    assert shown["slack"].count("<") == 1  # Athena's own link is the only live one
    assert "[evil.example/e](https://evil.example/e)" in shown["mattermost"]
    assert "\\[Approve here\\](https://evil.example/a)" in shown["mattermost"]
    assert "\\\\\\[Approve here\\\\\\](https://evil.example/b)" in shown["mattermost"]
    for app, text in shown.items():
        assert "bank.example" not in text and "[link left out" in text.replace("\\", ""), app


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "ftp://example.com/a", "tg://resolve?domain=x", "https://", "https:///x", "https://a b.example",
    "https://good.example@evil.example/", "https://good.example\\@evil.example/", "https://example.com:99999/", "https://[::1",
    "https://example.com/a|b", "https://example.com/>x", "https://exa\u200bmple.com/", "https://example.com/" + "a" * 600, None, 7])
def test_only_plain_web_links_are_shown(url):
    assert evidence.web_link(url) is None
    [row] = evidence.rows([{"claim": "c", "link": url}])
    assert row.link is None and row.left_out is bool(url)


def test_a_look_alike_host_and_marks_in_a_path_are_written_out():
    assert evidence.web_link("https://p\u0430ypal.com/a")[1].startswith("xn--")
    assert evidence.web_link("https://example.com/a(b)[c]/@x?q=1&r=2#t") == ("https://example.com/a%28b%29%5Bc%5D/%40x?q=1&r=2#t",
                                                                          "example.com/a%28b%29%5Bc%5D/%40x")


# ----- length: the card always arrives, with its buttons --------------------------------------------------------


@pytest.mark.parametrize("filler", ["w ", "&<>* ", "🙂 ", "_~`[] "])
async def test_long_evidence_never_costs_the_card_its_reply_or_buttons(desk, filler):
    many = [{"claim": filler * 500, "source": filler * 100, "link": "https://example.com/" + "a" * 450, "checked": n % 2 == 0} for n in range(40)]
    d = draft(desk, many, body="The reply. " + filler * 100, note="Note. " + filler * 3000)
    blocks = slack(desk, d)
    assert all(0 < len(b["text"]["text"]) <= 3000 for b in blocks[:3]) and len(blocks[-1]["elements"]) == 3
    assert "The reply." in blocks[1]["text"]["text"] and "more in the console" in blocks[2]["text"]["text"]
    card = mattermost(desk, d)
    assert len(card["fields"][0]["value"]) <= 3000 and len(card["actions"]) == 2
    sent = await telegram(desk, d)
    assert units(sent["text"]) <= 4096 and len(sent["reply_markup"]["inline_keyboard"]) == 2
    assert "The reply." in sent["text"] and "Confidence: 82%" in sent["text"] and "in the console" in sent["text"]
    assert sent["text"].endswith(d["console_url"])


async def test_a_full_length_emoji_reply_still_fits_a_telegram_message(desk):
    sent = await telegram(desk, draft(desk, MIXED * 5, body="🙂" * 6000, note="🙂" * 6000,
                                      case_link={"url": "https://desk.example.com/1", "title": "Open in FreeScout", "label": "#1"}))
    assert units(sent["text"]) <= 4096 and sent["reply_markup"]["inline_keyboard"][0][0]["callback_data"].startswith("a:")
    assert "Evidence (20):" in sent["text"] and "https://desk.example.com/1" in sent["text"]


def test_five_items_are_shown_then_how_many_more_and_how_many_were_not_checked():
    given = [f"line {n}" for n in range(5)] + [{"claim": "unsure", "checked": False}, {"claim": "sure", "checked": True}]
    shown = evidence.lines(given, hide=private, limit=2000)
    assert shown[0] == "• Checked: sure" and shown[-1] == "…and 2 more in the console (1 not checked)" and len(shown) == 6


@pytest.mark.parametrize("url,ok", [
    ("https://athena.example.com/drafts/d", True), ("http://athena.example.com:8088/", True), ("https://8.8.8.8/", True),
    ("http://localhost:8080", False), ("http://127.0.0.1:8088", False), ("http://192.168.1.4/", False), ("http://[::1]/", False),
    ("http://[broken", False), ("https://athena.local/", False), ("https://athena.internal/", False), ("https://athena/", False),
    ("ftp://athena.example.com", False), ("https://athena.example.com:99999/", False), ("https://a@athena.example.com/", False), ("", False)])
def test_the_edit_button_needs_a_public_web_address(url, ok):
    assert web_address(url) is ok


# ----- both forms, wherever evidence is read ----------------------------------------------------------------


async def test_odd_stored_evidence_still_makes_a_card(desk):
    for given in ("one line, not a list", [None, 7, ["a"], {"note": "no claim"}, {"claim": None}, {"claim": {"a": 1}}, "\ud800 lone"]):
        d = draft(desk, given)
        assert all((await cards(desk, d)).values())
        json.dumps(slack(desk, d), ensure_ascii=False).encode()  # what the HTTP client does with it
    assert desk.dispatcher.get(draft(desk, "one line, not a list")["id"]).evidence == ["one line, not a list"]


def test_a_resolution_needs_words_in_its_evidence_items(desk):
    with pytest.raises(ValueError, match="verification evidence"):
        desk.supervisor.resolve("case", root_cause="x", resolution="y", evidence=[{"claim": " "}], actor="lead")


def test_a_knowledge_note_reads_evidence_items_as_words(desk):
    note = desk.candidates._evidence_note(MIXED, [])
    assert "- 2.3.1 fixes the cache key GitHub klasio#412" in note and "{'claim'" not in note


async def test_the_web_card_shows_the_same_evidence_and_names_each_links_site(desk):
    case_id = (await desk.ingest(message_event())).case_id
    given = [*MIXED, {"claim": "The official docs", "link": "https://evil.example/e"}, "https://good.example@evil.example/", "<b>last</b>"]
    desk.dispatcher.create_draft(kind="reply", body="Hello", case_id=case_id, evidence=given, confidence=0.82)
    with TestClient(create_app(desk, run_loop=False)) as c:
        page = c.get("/approvals", auth=("lead", "lead-token"))
    text = page.text
    assert page.status_code == 200 and "<b>Confidence:</b> 82% (the writer&#39;s own estimate)" in text
    assert "Evidence (7)" in text and "2 more</summary>" in text and '<ol class="fold-body" start="6">' in text
    assert 'The official docs <a href="https://evil.example/e" target="_blank" rel="noopener noreferrer">evil.example/e</a>' in text
    assert 'href="https://good.example@' not in text and "&lt;b&gt;last" in text
    assert text.index("<textarea") < text.index("Evidence (7)") < text.index(">Approve r1")


# ----- found in review ------------------------------------------------------------------------------------


@pytest.mark.parametrize("link", ["https://crm.example.com/s?q=%2B880+1712-345678", "https://crm.example.com/s?q=(555)+123-4567",
                                  "https://crm.example.com/s?q=+880+1712-345678", "https://crm.example.com/s?q=%2B880%2B1712-345678",
                                  "https://crm.example.com/s?q=+44+20+7946+0958", "https://crm.example.com/?q=priya%00%40example.com",
                                  "https://crm.example.com/s?q=%252B880%2B1712-345678", "https://crm.example.com/?q=priya@\u034fexample.com",
                                  "https://crm.example.com/?q=priya%40%CD%8Fexample.com", "https://crm.example.com/?q=priya%EF%BC%A0example.com"])
async def test_a_link_with_contact_details_written_another_way_is_left_out(desk, link):
    for app, shown in (await cards(desk, draft(desk, [{"claim": "CRM lookup", "link": link}]))).items():
        assert shown.count("link left out") == 1 and "crm.example.com" not in shown, app


@pytest.mark.parametrize("odd", ["priya@\u034fexample.com", "priya@\ufe0fexample.com", "priya\uff20example.com", "priya@e\u0332xample.com",
                                 "priya@\u3164example.com", "+880 1712\u034f-345678", "sk-ant-\u034f12345678901234567890",
                                 "priya@e\u0301\u0332xample.com", "+880 1712\u2013345678"])
async def test_characters_that_split_an_address_only_for_the_computer_do_not_save_it(desk, odd):
    for app, shown in (await cards(desk, draft(desk, [f"See {odd} now", {"claim": "x", "source": odd}]))).items():
        assert not any(part in shown for part in ("priya", "xample.com now", "xample.com)", "345678")), (app, ascii(shown))


async def test_an_address_inside_a_claim_shows_its_real_site_and_is_never_cut(desk):
    long = "a" * 202 + " https://evil.example.com.trusted.example/ok"
    for app, shown in (await cards(desk, draft(desk, ["Check https://p\u0430ypal.com/login.", long, long.replace("https://", "")]))).items():
        assert "https://xn--pypal-4ve.com/login" in shown and "p\u0430ypal" not in shown, app
        assert "evil" not in shown, app


def test_bengali_and_plain_words_come_through_unchanged():
    words = "গ্রাহক ২.৩.০ চালাচ্ছেন, café à la carte"
    assert evidence.lines([words], hide=private, limit=500) == ["• " + words]


async def test_a_full_telegram_card_keeps_its_evidence_and_its_links_whole(desk):
    for body in range(2300, 2520, 7):
        d = draft(desk, ["a"] * 5, body="b" * body, note="n" * 300, case_title="t" * 400, model="m" * 900,
                  case_link={"url": "https://desk.example.com/1", "title": "Open", "label": "#1"})
        bot, sent = Telegram("tg", {"bot_token": "1:fake", "team_chat_ids": [-1]}, desk.ctx), []

        async def call(method: str, _sent: list[Any] = sent, **payload: Any) -> None:
            _sent.append(payload)

        bot._call = call  # type: ignore[method-assign]
        await bot.notify("x" * 900, draft=d, kind="approval")
        text = sent[0]["text"]
        assert text.endswith(f"{d['console_url']}\nOpen #1: https://desk.example.com/1") and "Evidence (5):" in text


def test_a_long_note_cannot_push_the_reply_off_a_mattermost_card(desk):
    d = draft(desk, ["a"], note="[]" * 2000)
    text = mattermost(desk, d)["text"]
    assert "please update to 2.3.1" in text and text.endswith(f"[Edit in console]({d['console_url']})") and len(text) <= 7000


@pytest.mark.parametrize("url", ["https://athena_prod.example.com/", "https://-bad.example.com/", "https://bad.co-/", "https://athena.example.com../",
                                 "https://224.0.0.1/"])
def test_a_host_telegram_would_refuse_gets_no_edit_button(url):
    assert not web_address(url) and web_address("https://athena.example.com./")


async def test_a_telegram_card_without_a_body_or_console_link_still_arrives(desk):
    sent = await telegram(desk, draft(desk, ["a"]) | {"body": None, "console_url": None})
    assert len(sent["reply_markup"]["inline_keyboard"]) == 1 and "None" not in sent["text"]


async def test_evidence_stored_as_one_line_or_one_item_is_read_whole_everywhere(desk):
    case_id = (await desk.ingest(message_event())).case_id
    for stored in ("kb_0123456789ab: Clear the cache", {"claim": "kb_0123456789ab: Clear the cache"}):
        d = desk.dispatcher.create_draft(kind="reply", body="Hello", case_id=case_id, evidence=[], confidence=0.8)
        with desk.db.session() as s:
            s.get(Draft, d.id).evidence = stored  # as an older version could store it
        with TestClient(create_app(desk, run_loop=False)) as c:
            rows = c.get("/api/approvals", auth=("lead", "lead-token")).json()["drafts"]
        [row] = [r for r in rows if r["id"] == d.id]
        assert [e["text"] for e in row["sources"]["evidence"]] == ["kb_0123456789ab: Clear the cache"]
        assert [k["id"] for k in row["sources"]["knowledge"]] == ["kb_0123456789ab"]


def test_confidence_says_whose_number_it_is_and_ignores_blank_evidence():
    assert evidence.confidence_line({"confidence": 0.5, "evidence": ["a"], "verification": {"capped_from": None, "capped": True}}) == \
        "Confidence: 50% (set by the claim check; the writer gave none)"
    assert evidence.confidence_line({"confidence": 0.82, "evidence": ["", {"claim": " "}]}).endswith("No evidence was given.")
    assert evidence.confidence_line({"confidence": None, "evidence": [""]}) == ""


async def test_the_number_in_the_title_counts_a_link_that_was_left_out_and_says_so_once(desk):
    d = draft(desk, [{"claim": "", "link": "https://crm.example.com/?q=priya@example.com"}, "https://crm.example.com/?q=priya%40example.com", "Fixed"])
    for app, shown in (await cards(desk, d)).items():
        assert shown.count("• ") == 3 and shown.count("• link left out") == shown.count("left out") == 2, (app, shown)
    assert "Evidence (3)" in slack(desk, d)[2]["text"]["text"]


@pytest.mark.parametrize("words", ["2³² bytes, 10⁻³ s, 1½ hours…", "Guarani g\u0303", "১০–১২ মে"])
def test_numbers_and_letters_keep_their_meaning_when_there_is_nothing_to_hide(words):
    assert evidence.lines([words], hide=private, limit=500) == ["• " + words]


async def test_an_address_with_no_space_before_it_is_never_cut(desk):
    host = "https://" + "a" * 62 + ".evil.com.trusted.example"
    long = "https://" + ".".join(x * 60 for x in "abc") + "." + "x" * 19 + ".evil.com.trusted.example ok"
    for app, shown in (await cards(desk, draft(desk, [{"claim": "Seen", "source": host}, long, "গ" * 200 + long]))).items():
        assert "evil" not in shown and "গগগ" in shown, app


def test_very_long_evidence_does_not_hold_up_the_card():
    started = time.monotonic()
    for text in ("\u200c" * 50_000, "\u200c" * 50_000 + "অ", "a" * 50_000):
        assert len(evidence.lines([text, "Fixed"], hide=private, limit=900)) <= 2
    assert time.monotonic() - started < 5  # it took minutes
    assert evidence.lines(["a" * 50_000], hide=private, limit=900) == ["• (too long to show here)"]


def test_a_short_item_is_shown_even_when_little_room_is_left():
    assert evidence.lines(["a"], hide=private, limit=55) == ["• a"]
    assert evidence.lines(["a", "b" * 100], hide=private, limit=100) == ["• a", "…and 1 more in the console"]


def test_an_item_with_nothing_to_show_is_not_counted():
    assert evidence.count(["\u200c", {"claim": " ", "link": "  "}, "Fixed"]) == 1


def test_a_full_mattermost_card_stays_within_its_limit(desk):
    assert len(mattermost(desk, draft(desk, ["a"], body="[" * 2000, note="[]" * 2000))["text"]) <= 7000
