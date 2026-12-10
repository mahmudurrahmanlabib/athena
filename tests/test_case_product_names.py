"""Round 11 production fixes: a case shows its product's own name (not a FreeScout mailbox's slug), knowledge uploads
skip macOS's ._ files, and a Telegram team chat id missing its minus sign gets a hint."""

from __future__ import annotations

import importlib

import pytest
from sqlalchemy import select

from athena.connector_forms import parse, telegram_minus_hint
from athena.db import Case
from athena.runtime import Athena
from athena.sources import SourceError, hidden_upload

from conftest import FakeClient, make_config, message_event


def build(tmp_path) -> Athena:
    return Athena(make_config(tmp_path, products=["FlyWP"]), client=FakeClient([]))


async def test_a_case_tagged_by_slug_keeps_the_products_name(tmp_path):
    athena = build(tmp_path)
    case_id = (await athena.ingest(message_event(product="flywp"))).case_id  # FreeScout's mailbox_products holds slugs
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert (case.product, case.product_id) == ("FlyWP", athena.products.resolve("flywp").id)


async def test_the_migration_names_old_cases_by_their_product_once(tmp_path):
    athena = build(tmp_path)
    tagged = (await athena.ingest(message_event(product="flywp"))).case_id
    loose = (await athena.ingest(message_event(thread="t2", key="m2"))).case_id
    with athena.db.session() as s:
        s.get(Case, tagged).product = "flywp"  # as intake stored it before
        s.get(Case, loose).product = "something else"  # no product id: left alone
    migration = importlib.import_module("athena.migrations.1205_case_product_names")
    migration.upgrade(athena.db.engine)
    migration.upgrade(athena.db.engine)  # safe to run twice
    with athena.db.session() as s:
        names = {c.id: c.product for c in s.scalars(select(Case))}
    assert names == {tagged: "FlyWP", loose: "something else"}


async def test_an_upload_skips_macos_dot_underscore_files(tmp_path):
    athena = build(tmp_path)
    product = athena.products.resolve("flywp")
    assert hidden_upload("._Getting started.md") and hidden_upload("docs/.DS_Store") and not hidden_upload("Getting started.md")
    with pytest.raises(SourceError, match="hidden file"):
        await athena.sources.import_upload(product.id, "._Getting started.md", b"\x00\x05\x16\x07 Mac OS X")
    entry = await athena.sources.import_upload(product.id, "Getting started.md", b"# Getting started\n\nInstall it.")
    assert entry.title == "Getting started"


def test_a_supergroup_id_without_its_minus_sign_gets_a_hint():
    assert telegram_minus_hint([-1001234567890, 12345678, "-100123"]) is None
    hint = telegram_minus_hint([1001234567890])
    assert hint is not None and "-1001234567890" in hint
    with pytest.raises(ValueError, match="missing its minus sign: use -1001234567890"):
        parse("telegram", {"bot_token": "1:fake", "team_chat_ids": "1001234567890"})
    assert parse("telegram", {"bot_token": "1:fake", "team_chat_ids": "-1001234567890"})["team_chat_ids"] == [-1001234567890]
