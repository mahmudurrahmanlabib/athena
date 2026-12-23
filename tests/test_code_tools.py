"""Plan 044 (issue #59): background drafts investigate with the tools they have, read-only code tools over the product
checkouts athena.yaml names, and MCP servers offered only to the runs their `origins` name.

No model is called: brain.run is replaced, or the tools are called through Toolbox.call as a run would call them.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from argon2 import PasswordHasher

from athena import access, code_tools, config_layer, permissions
from athena import ai_connections as ai
from athena.brain import RunResult
from athena.config import CodeCheckout, CodeConfig, McpServerConfig, run_origins
from athena.config_layer import ConfigError, ConfigLayer
from athena.connectors.mcp import McpConnection
from athena.identity import CLI
from athena.mcp_store import McpStore, McpStoreError
from athena.policy import Level
from athena.providers.cli import ClaudeCodeProvider
from athena.runtime import Athena
from athena.secretbox import SecretBox
from athena.tooling import Tool, ToolContext

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"


def checkout(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


FLYWP = {
    "src/Billing.php": "<?php\nclass Billing {\n    function chargeCard($amount) {\n        throw new Exception('Card declined: retry later');\n    }\n}\n",
    "src/settings.py": "MAX_SITES = 3\nDEBUG = False\n",
    ".env": "STRIPE_KEY=sk_live_abcdefghijklmnop\n",
    ".env.production": "chargeCard secret\n",
    "deploy/server.pem": "chargeCard\n",
    "node_modules/lib/index.js": "function chargeCard() {}\n",
    "vendor/autoload.php": "chargeCard();\n",
    "README.md": "FlyWP control panel.\n",
}


def build(tmp_path: Path, monkeypatch: Any, *, on: bool = True, accounts: bool = False, **code: Any) -> Athena:
    flywp = checkout(tmp_path / "code" / "flywp", FLYWP)
    klasio = checkout(tmp_path / "code" / "klasio", {"app/Classroom.php": "function chargeCard() { return 'klasio'; }\n"})
    cfg_code = CodeConfig(checkouts=[CodeCheckout(product="FlyWP", path=str(flywp)), CodeCheckout(product="Klasio", path=str(klasio))],
                          **code)
    features = {"code_search": on}
    if accounts:
        monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
        features |= {"accounts": True, "team_scope": True}
    athena = Athena(make_config(tmp_path / "data", products=["FlyWP", "Klasio"], features=features, code=cfg_code),
                    client=FakeClient([]))
    if accounts:
        athena.accounts.hasher = FAST  # type: ignore[union-attr]
        for email, role in (("ada@example.com", "admin"), ("sam@example.com", "engineer")):
            user, temp = athena.accounts.create(email=email, role=role, name=email.split("@")[0], by=CLI)  # type: ignore[union-attr]
            athena.accounts.change_password(user.id, temp, PW)  # type: ignore[union-attr]
    return athena


def pid(athena: Athena, name: str) -> str:
    return athena.products.resolve(name).id  # type: ignore[union-attr]


async def call(athena: Athena, name: str, args: dict[str, Any], ctx: ToolContext | None = None) -> Any:
    return await athena.toolbox.call(name, args, ctx or ToolContext(origin="proactive"))


@pytest.fixture
def no_rg(monkeypatch):
    real = code_tools.shutil.which
    monkeypatch.setattr(code_tools.shutil, "which", lambda name, *a, **k: None if name == "rg" else real(name, *a, **k))


# ----- the flag ----------------------------------------------------------------------------------------------------------


def test_with_the_flag_off_there_are_no_code_tools(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, on=False)
    names = {d["name"] for d in athena.toolbox.definitions()}
    assert "code_search" not in names and "read_file" not in names
    assert "source code" not in athena.draft_steps(ToolContext(origin="draft"))


def test_the_code_tools_only_read(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    tools = {n: t for n, t in athena.toolbox.tools.items() if t.source == "code"}
    assert set(tools) == {"code_search", "read_file"}
    assert all(t.level == Level.READ and t.kind in ("search", "read") for t in tools.values())


# ----- finding and reading code --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("with_rg", [True, False])
async def test_a_search_finds_where_an_error_comes_from(tmp_path, monkeypatch, with_rg):
    if with_rg and not code_tools.shutil.which("rg"):
        pytest.skip("rg isn't installed here")
    athena = build(tmp_path, monkeypatch)
    if not with_rg:
        real = code_tools.shutil.which
        monkeypatch.setattr(code_tools.shutil, "which", lambda name, *a, **k: None if name == "rg" else real(name, *a, **k))
    out = await call(athena, "code_search", {"query": "card declined", "product": "FlyWP"})
    assert not out.is_error
    assert out.content == "flywp:src/Billing.php:4: throw new Exception('Card declined: retry later');"


@pytest.mark.parametrize("with_rg", [True, False])
async def test_a_search_never_shows_secrets_keys_or_vendored_code(tmp_path, monkeypatch, with_rg):
    if with_rg and not code_tools.shutil.which("rg"):
        pytest.skip("rg isn't installed here")
    athena = build(tmp_path, monkeypatch)
    if not with_rg:
        real = code_tools.shutil.which
        monkeypatch.setattr(code_tools.shutil, "which", lambda name, *a, **k: None if name == "rg" else real(name, *a, **k))
    out = (await call(athena, "code_search", {"query": "chargeCard", "product": "FlyWP"})).content
    assert "src/Billing.php" in out
    for hidden in (".env", "server.pem", "node_modules", "vendor"):
        assert hidden not in out


async def test_read_file_shows_numbered_lines(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    out = (await call(athena, "read_file", {"path": "src/Billing.php", "start_line": 3, "end_line": 4, "product": "flywp"})).content
    assert out.splitlines()[0] == "flywp:src/Billing.php (lines 3-4 of 6)"
    assert "    3      function chargeCard($amount) {" in out and "[more: start_line=5]" in out


async def test_a_secret_in_a_file_is_redacted_like_any_tool_result(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    (Path(athena.code.checkouts()[0].root) / "src" / "keys.py").write_text("STRIPE = 'sk_live_abcdefghijklmnop'\n")
    out = (await call(athena, "read_file", {"path": "src/keys.py", "product": "FlyWP"})).content
    assert "sk_live_abcdefghijklmnop" not in out and "[REDACTED API KEY]" in out


@pytest.mark.parametrize("path", [".env", ".env.production", "deploy/server.pem", "node_modules/lib/index.js", "vendor/autoload.php",
                                  "/etc/passwd", "../klasio/app/Classroom.php", "src/../../klasio/app/Classroom.php", "C:/x"])
async def test_read_file_refuses_secrets_vendored_code_and_paths_outside(tmp_path, monkeypatch, path):
    athena = build(tmp_path, monkeypatch)
    out = await call(athena, "read_file", {"path": path, "product": "FlyWP"})
    assert out.is_error
    assert "STRIPE" not in out.content and "root:" not in out.content and "klasio'" not in out.content


async def test_a_link_out_of_the_checkout_is_refused(tmp_path, monkeypatch, no_rg):
    athena = build(tmp_path, monkeypatch)
    outside = tmp_path / "outside.txt"
    outside.write_text("chargeCard top secret\n")
    root = athena.code.checkouts()[0].root
    os.symlink(outside, root / "src" / "linked.txt")
    os.symlink(tmp_path, root / "src" / "up")
    for path in ("src/linked.txt", "src/up/outside.txt"):
        out = await call(athena, "read_file", {"path": path, "product": "FlyWP"})
        assert out.is_error and "top secret" not in out.content
    found = (await call(athena, "code_search", {"query": "top secret", "product": "FlyWP"})).content
    assert found.startswith("No matches")


async def test_a_link_inside_the_checkout_is_read_under_its_real_name(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    root = athena.code.checkouts()[0].root
    os.symlink(root / "src" / "settings.py", root / "settings_link.py")
    out = (await call(athena, "read_file", {"path": "settings_link.py", "product": "FlyWP"})).content
    assert out.startswith("flywp:src/settings.py") and "MAX_SITES = 3" in out
    os.symlink(root / ".env", root / "innocent.txt")  # a link to a denied file is denied too
    assert (await call(athena, "read_file", {"path": "innocent.txt", "product": "FlyWP"})).is_error


async def test_an_allow_list_narrows_a_checkout(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    athena.config.code.checkouts[0].allow = ["src/*.php"]
    assert not (await call(athena, "read_file", {"path": "src/Billing.php", "product": "FlyWP"})).is_error
    assert (await call(athena, "read_file", {"path": "src/settings.py", "product": "FlyWP"})).is_error


async def test_big_and_binary_files_are_left_out(tmp_path, monkeypatch, no_rg):
    athena = build(tmp_path, monkeypatch, max_file_bytes=1024)
    root = athena.code.checkouts()[0].root
    (root / "big.txt").write_text("needle\n" + "x" * 2000)
    (root / "blob.bin").write_bytes(b"needle\x00\x01\x02")
    out = await call(athena, "read_file", {"path": "big.txt", "product": "FlyWP"})
    assert out.is_error and "limit" in out.content
    assert (await call(athena, "read_file", {"path": "blob.bin", "product": "FlyWP"})).is_error
    assert (await call(athena, "code_search", {"query": "needle", "product": "FlyWP"})).content.startswith("No matches")


async def test_matches_and_output_are_capped(tmp_path, monkeypatch, no_rg):
    athena = build(tmp_path, monkeypatch, max_matches=5, max_read_lines=10)
    root = athena.code.checkouts()[0].root
    (root / "many.txt").write_text("".join(f"needle {n}\n" for n in range(50)))
    out = (await call(athena, "code_search", {"query": "needle", "product": "FlyWP"})).content
    assert out.count("flywp:many.txt:") == 5 and "[more matches not shown" in out
    read = (await call(athena, "read_file", {"path": "many.txt", "product": "FlyWP"})).content
    assert "needle 9" in read and "needle 10" not in read and "[more: start_line=11]" in read


async def test_a_bad_search_is_refused_plainly(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    assert "regular expression" in (await call(athena, "code_search", {"query": "(", "regex": True})).content
    assert "under 200" in (await call(athena, "code_search", {"query": "x" * 201})).content


async def test_without_ripgrep_a_search_is_plain_text_and_a_pattern_is_refused(tmp_path, monkeypatch, no_rg):
    athena = build(tmp_path, monkeypatch)
    root = athena.code.checkouts()[0].root
    (root / "slow.txt").write_text("a" * 5000 + "!\n")
    refused = await call(athena, "code_search", {"query": "(a+)+$", "regex": True, "product": "FlyWP"})
    assert refused.is_error and "ripgrep" in refused.content and "regex: false" in refused.content
    started = time.monotonic()
    out = await call(athena, "code_search", {"query": "(a+)+$", "product": "FlyWP"})  # the same words, read as text
    assert out.content.startswith("No matches") and time.monotonic() - started < 5
    (root / "odd.txt").write_text("see (a+)+$ here\n")
    assert "flywp:odd.txt:1:" in (await call(athena, "code_search", {"query": "(a+)+$", "product": "FlyWP"})).content


async def test_a_search_ripgrep_cannot_run_is_an_error_not_no_matches(tmp_path, monkeypatch):
    if not code_tools.shutil.which("rg"):
        pytest.skip("rg isn't installed here")
    athena = build(tmp_path, monkeypatch)
    out = await call(athena, "code_search", {"query": "charge(?=Card)", "regex": True, "product": "FlyWP"})
    assert out.is_error and "couldn't run" in out.content


@pytest.mark.parametrize("with_rg", [True, False])
async def test_a_folder_search_works_under_an_allow_list_of_files(tmp_path, monkeypatch, with_rg):
    if with_rg and not code_tools.shutil.which("rg"):
        pytest.skip("rg isn't installed here")
    athena = build(tmp_path, monkeypatch)
    if not with_rg:
        real = code_tools.shutil.which
        monkeypatch.setattr(code_tools.shutil, "which", lambda name, *a, **k: None if name == "rg" else real(name, *a, **k))
    for allow in (["src/*.php"], ["src/**"], ["docs/", "src/Billing.php"]):
        athena.config.code.checkouts[0].allow = allow
        out = await call(athena, "code_search", {"query": "card declined", "product": "FlyWP", "path": "src"})
        assert "flywp:src/Billing.php:4:" in out.content, allow
    athena.config.code.checkouts[0].allow = ["src/*.php"]
    assert (await call(athena, "code_search", {"query": "card", "product": "FlyWP", "path": "deploy"})).is_error


async def test_a_path_only_one_checkout_has_still_searches_that_one(tmp_path, monkeypatch, no_rg):
    athena = build(tmp_path, monkeypatch)
    out = await call(athena, "code_search", {"query": "chargeCard", "path": "app"})  # Klasio has app/, FlyWP doesn't
    assert out.content == "klasio:app/Classroom.php:1: function chargeCard() { return 'klasio'; }"
    assert (await call(athena, "code_search", {"query": "chargeCard", "path": "nowhere"})).is_error


@pytest.mark.parametrize("with_rg", [True, False])
async def test_a_search_glob_cannot_reach_a_denied_file(tmp_path, monkeypatch, with_rg):
    if with_rg and not code_tools.shutil.which("rg"):
        pytest.skip("rg isn't installed here")
    athena = build(tmp_path, monkeypatch)
    if not with_rg:
        real = code_tools.shutil.which
        monkeypatch.setattr(code_tools.shutil, "which", lambda name, *a, **k: None if name == "rg" else real(name, *a, **k))
    for glob in (".env*", "*.pem", "**/*"):
        out = (await call(athena, "code_search", {"query": "chargeCard", "product": "FlyWP", "glob": glob})).content
        assert ".env" not in out and "server.pem" not in out and "secret" not in out, glob


@pytest.mark.parametrize("path", ["infra/terraform.tfstate", "infra/terraform.tfstate.backup", "infra/prod.tfvars", "keys/deploy.ppk",
                                  "vpn/office.ovpn", "config/app_secrets.yml", "config/aws_credentials.json"])
async def test_infrastructure_state_and_secret_files_are_never_read(tmp_path, monkeypatch, path):
    athena = build(tmp_path, monkeypatch)
    root = athena.code.checkouts()[0].root
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text("chargeCard hidden value\n")
    assert (await call(athena, "read_file", {"path": path, "product": "FlyWP"})).is_error
    assert "hidden value" not in (await call(athena, "code_search", {"query": "chargeCard", "product": "FlyWP"})).content


# ----- whose code a run reads ----------------------------------------------------------------------------------------


async def test_a_case_run_searches_its_own_products_code(tmp_path, monkeypatch, no_rg):
    athena = build(tmp_path, monkeypatch)
    case_id = (await athena.ingest(message_event("Card declined", product="Klasio"))).case_id
    out = (await call(athena, "code_search", {"query": "chargeCard"}, ToolContext(origin="draft", case_id=case_id))).content
    assert out == "klasio:app/Classroom.php:1: function chargeCard() { return 'klasio'; }"


async def test_a_case_run_reads_only_its_cases_product(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    case_id = (await athena.ingest(message_event("Card declined", product="Klasio"))).case_id
    ctx = ToolContext(origin="draft", case_id=case_id)
    refused = await call(athena, "read_file", {"path": "src/Billing.php", "product": "FlyWP"}, ctx)
    assert refused.is_error and "only that case's product" in refused.content
    assert (await call(athena, "code_search", {"query": "chargeCard", "product": "FlyWP"}, ctx)).is_error
    athena.config.code.checkouts = athena.config.code.checkouts[:1]  # Klasio has no checkout now
    out = await call(athena, "code_search", {"query": "chargeCard"}, ctx)
    assert out.is_error and "no checkout of this case's product" in out.content
    assert "source code" not in athena.draft_steps(ctx)


async def test_reading_code_for_a_case_marks_it_for_a_person_to_check(tmp_path, monkeypatch, no_rg):
    athena = build(tmp_path, monkeypatch)
    case_id = (await athena.ingest(message_event("Card declined", product="FlyWP"))).case_id
    assert athena.db.kv_get(code_tools.READ_MARK, case_id) is None
    await call(athena, "code_search", {"query": "chargeCard"}, ToolContext(origin="draft", case_id=case_id))
    assert athena.db.kv_get(code_tools.READ_MARK, case_id) is not None
    other = (await athena.ingest(message_event("Hello", product="FlyWP", key="m2", thread="t2"))).case_id
    await call(athena, "read_file", {"path": "README.md"}, ToolContext(origin="draft", case_id=other))
    assert athena.db.kv_get(code_tools.READ_MARK, other) is not None


async def test_a_person_cannot_read_a_product_outside_their_scope(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, accounts=True)
    ada = athena.identity.get(athena.accounts.by_email("ada@example.com").id)  # type: ignore[union-attr]
    sam = athena.accounts.by_email("sam@example.com").id  # type: ignore[union-attr]
    athena.permissions.save({"engineer": {"perms": {"see_all": False}}}, actor=ada)
    access.set_user_projects(athena.db, sam, [pid(athena, "FlyWP")], by=CLI)
    permissions.invalidate()
    ctx = ToolContext(origin="draft", operator=sam)
    assert not (await call(athena, "read_file", {"path": "src/Billing.php", "product": "FlyWP"}, ctx)).is_error
    refused = await call(athena, "read_file", {"path": "app/Classroom.php", "product": "Klasio"}, ctx)
    assert refused.is_error and "klasio'" not in refused.content
    found = (await call(athena, "code_search", {"query": "chargeCard"}, ctx)).content
    assert "flywp:" in found and "klasio:" not in found
    # Athena's own background work reads every checkout.
    assert "klasio:" in (await call(athena, "code_search", {"query": "chargeCard"})).content


def test_a_checkout_that_is_missing_or_names_no_product_is_left_out(tmp_path, monkeypatch, caplog):
    athena = build(tmp_path, monkeypatch)
    athena.config.code.checkouts += [CodeCheckout(product="Nope", path=str(tmp_path)),
                                     CodeCheckout(product="FlyWP", path=str(tmp_path / "gone"))]
    with caplog.at_level(logging.WARNING, logger="athena.code"):
        assert [c.name for c in athena.code.checkouts()] == ["flywp", "klasio"]
    assert "no product named" in caplog.text and "isn't there" in caplog.text


def test_a_checkout_path_must_be_absolute(tmp_path, monkeypatch, caplog):
    athena = build(tmp_path, monkeypatch)
    athena.config.code.checkouts.append(CodeCheckout(product="FlyWP", path="code/flywp", name="relative"))
    with caplog.at_level(logging.WARNING, logger="athena.code"):
        assert "relative" not in [c.name for c in athena.code.checkouts()]
    assert "must be absolute" in caplog.text


# ----- checkouts are athena.yaml's alone -----------------------------------------------------------------------------------


def test_the_console_cannot_set_or_show_checkouts(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    layer = ConfigLayer(athena.config)
    with pytest.raises(ConfigError, match="athena.yaml"):
        layer.write({"code": {"checkouts": [{"product": "FlyWP", "path": "/"}]}}, by=CLI)
    assert not layer.override_file.exists()
    assert "code" not in [f.path for s in config_layer.sections() for f in s["fields"]]


def test_an_override_file_cannot_add_a_checkout():
    from athena.config import merge_config

    merged = merge_config({"code": {"checkouts": []}}, {"code": {"checkouts": [{"product": "FlyWP", "path": "/"}]}})
    assert merged["code"] == {"checkouts": []}


# ----- MCP servers by run ------------------------------------------------------------------------------------------------


def test_chat_stands_for_every_run_a_person_drives_by_chatting():
    assert run_origins(["chat"]) == frozenset({"web", "acp", "cli", "slack", "mattermost"})
    assert run_origins(["draft", "proactive"]) == frozenset({"draft", "proactive"})
    assert run_origins(None) is None


def mcp_tools(origins: list[str] | None) -> list[Tool]:
    conn = McpConnection(McpServerConfig(name="crm", url="https://crm.example", level=0, origins=origins))
    conn.tools = [SimpleNamespace(name="lookup", description="Find a customer", input_schema={"type": "object", "properties": {}},
                                  annotations=SimpleNamespace(readOnlyHint=True, destructiveHint=None))]
    return conn.as_tools()


async def test_a_chat_only_server_is_not_offered_to_background_work(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, on=False)
    for tool in mcp_tools(["chat"]):
        athena.toolbox.register(tool)
    names = lambda origin: {d["name"] for d in athena.toolbox.definitions(None, origin)}  # noqa: E731
    assert "mcp__crm__lookup" in names("web") and "mcp__crm__lookup" in names("acp")
    assert "mcp__crm__lookup" not in names("proactive") and "mcp__crm__lookup" not in names("draft")
    refused = await call(athena, "mcp__crm__lookup", {}, ToolContext(origin="proactive"))
    assert refused.is_error and "Unknown tool" in refused.content
    assert "crm" not in athena.draft_steps(ToolContext(origin="draft"))


async def test_a_draft_run_is_told_which_connected_tools_it_has(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    for tool in mcp_tools(None):
        athena.toolbox.register(tool)
    steps = athena.draft_steps(ToolContext(origin="draft"))
    assert "Investigate first" in steps and "crm (1 tool)" in steps and "`code_search`" in steps and "`draft_reply`" in steps


async def test_a_background_draft_on_the_owners_own_ai_is_told_to_investigate(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    for tool in mcp_tools(["draft"]):
        athena.toolbox.register(tool)
    monkeypatch.setattr(ai, "preferred", lambda *_: "claude-code")
    monkeypatch.setattr(ai, "run_env", lambda *_: {})
    seen: list[Any] = []

    async def run(task: str, *, ctx: ToolContext, **_: Any) -> RunResult:
        found = await athena.toolbox.call("code_search", {"query": "card declined"}, ctx)
        seen.append((task, ctx, found))
        return RunResult(text="", stop_reason="end_turn")

    monkeypatch.setattr(athena.brain, "run", run)
    case_id = (await athena.ingest(message_event("My card was declined", product="FlyWP"))).case_id
    await athena.draft_for(case_id, "agent", background=True)
    task, ctx, found = seen[0]
    assert ctx.origin == "draft" and "Investigate first" in task and "crm (1 tool)" in task and "source code" in task
    assert "flywp:src/Billing.php:4:" in found.content


def test_an_mcp_tools_kind_comes_from_its_hints():
    conn = McpConnection(McpServerConfig(name="crm", url="https://crm.example", level=0))
    schema = {"type": "object", "properties": {}}
    conn.tools = [SimpleNamespace(name=n, description="", input_schema=schema, annotations=a) for n, a in (
        ("lookup", SimpleNamespace(readOnlyHint=True, destructiveHint=None)),
        ("wipe", SimpleNamespace(readOnlyHint=False, destructiveHint=True)),
        ("plain", None))]
    assert {t.name: t.kind for t in conn.as_tools()} == {"mcp__crm__lookup": "read", "mcp__crm__wipe": "delete",
                                                        "mcp__crm__plain": "edit"}  # no hints: treated as a write


async def test_the_draft_task_names_only_tools_that_only_read(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, on=False)
    schema = {"type": "object", "properties": {}}
    for name, level, hints in (("crm", 0, SimpleNamespace(readOnlyHint=False, destructiveHint=True)),
                               ("billing", 3, SimpleNamespace(readOnlyHint=True, destructiveHint=None)), ("chat", 0, None),
                               ("logs", 1, SimpleNamespace(readOnlyHint=True, destructiveHint=None))):
        conn = McpConnection(McpServerConfig(name=name, url=f"https://{name}.example", level=level))
        conn.tools = [SimpleNamespace(name="go", description="", input_schema=schema, annotations=hints)]
        for tool in conn.as_tools():
            athena.toolbox.register(tool)
    steps = athena.draft_steps(ToolContext(origin="draft"))
    assert "logs (1 tool)" in steps and "crm" not in steps and "billing" not in steps and "chat (" not in steps


def test_the_console_keeps_which_runs_a_server_is_offered_to(tmp_path):
    from athena.db import Database

    db = Database(f"sqlite:///{tmp_path / 'a.db'}")
    db.create_all()
    store = McpStore(db, SecretBox(["k" * 40]), "t")
    store.add(McpServerConfig(name="crm", url="https://crm.example"), by="ada", taken=set())
    assert store.configs()[0].origins is None
    store.set_tools("crm", allow=None, levels={}, by="ada", origins=["chat", "draft"])
    assert store.list()[0]["origins"] == ["chat", "draft"] and store.configs()[0].origins == ["chat", "draft"]
    store.set_tools("crm", allow=None, levels={}, by="ada")  # left out: unchanged
    assert store.configs()[0].origins == ["chat", "draft"]
    with pytest.raises(McpStoreError):
        store.set_tools("crm", allow=None, levels={}, by="ada", origins=["everywhere"])
    store.set_tools("crm", allow=None, levels={}, by="ada", origins=None)
    assert store.configs()[0].origins is None


# ----- what reached the model --------------------------------------------------------------------------------------------


def test_the_start_of_a_claude_code_run_logs_which_tools_arrived(caplog):
    ev = {"type": "system", "subtype": "init",
          "tools": ["mcp__athena__search_knowledge", "mcp__athena__mcp__crm__lookup", "mcp__athena__code_search"],
          "mcp_servers": [{"name": "athena", "status": "connected"}]}
    req = SimpleNamespace(ctx=ToolContext(origin="draft", case_id="c1"))
    with caplog.at_level(logging.INFO, logger="athena.providers.cli"):
        ClaudeCodeProvider.note_init(ev, req)  # type: ignore[arg-type]
    assert "draft, case c1): 3 tools offered, 3 of Athena's, 1 from MCP servers; athena MCP connected" in caplog.text
