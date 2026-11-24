"""The script policy on the chat app's pages: only the app's own scripts and the one inline theme script run, so text
from a reply, a shared chat or a file can never run as script in the app."""
from __future__ import annotations

import base64
import hashlib
import re

import pytest

from agentwebui import server


def _directives(header: str) -> dict[str, str]:
    return {part.split()[0]: part for part in (p.strip() for p in header.split(";")) if part}


async def test_pages_carry_a_script_policy_that_matches_the_inline_script(settings_for, client_for):
    client = await client_for(settings_for())
    response = await client.get("/")
    page = await response.text()
    inline = re.findall(r"<script>(.*?)</script>", page, flags=re.DOTALL)
    assert len(inline) == 1
    digest = base64.b64encode(hashlib.sha256(inline[0].encode("utf-8")).digest()).decode("ascii")
    policy = _directives(response.headers["Content-Security-Policy"])
    assert policy["script-src"] == f"script-src 'self' 'sha256-{digest}'"
    assert policy["object-src"] == "object-src 'none'"
    assert policy["base-uri"] == "base-uri 'none'"
    assert policy["default-src"] == "default-src 'self'"
    assert policy["connect-src"] == "connect-src 'self'"
    assert policy["frame-src"] == "frame-src 'self'"
    assert policy["frame-ancestors"] == "frame-ancestors 'self'"
    assert "unsafe-eval" not in response.headers["Content-Security-Policy"]
    # Every module the page loads is a file of this server's, never inline.
    assert not re.search(r"\son[a-z]+=", page)


async def test_the_athena_console_is_the_one_other_site_the_page_may_frame(settings_for, client_for):
    client = await client_for(settings_for(athena_console_url="https://console.example.com/some/path"))
    policy = _directives((await client.get("/")).headers["Content-Security-Policy"])
    assert policy["frame-src"] == "frame-src 'self' https://console.example.com"


async def test_the_frame_rule_still_follows_frame_ancestors(settings_for, client_for):
    client = await client_for(settings_for(frame_ancestors=("https://app.example.com",)))
    header = (await client.get("/")).headers["Content-Security-Policy"]
    assert _directives(header)["frame-ancestors"] == "frame-ancestors 'self' https://app.example.com"
    assert "script-src 'self'" in header


async def test_a_served_file_keeps_its_own_stricter_policy(settings_for, client_for):
    client = await client_for(settings_for())
    data = base64.b64encode(b"<script>alert(1)</script>").decode()
    response = await client.post("/api/files", json={"name": "x.html", "data": data, "type": "text/html"})
    assert response.status == 201
    saved = await response.json()
    header = (await client.get(f"/api/files/{saved['id']}")).headers["Content-Security-Policy"]
    assert header.startswith("sandbox; default-src 'none'")
    assert "script-src" not in header
    assert header.endswith("frame-ancestors 'self'")


async def test_api_answers_carry_only_the_frame_rule(settings_for, client_for):
    client = await client_for(settings_for())
    assert (await client.get("/api/health")).headers["Content-Security-Policy"] == "frame-ancestors 'self'"


def test_the_policy_follows_an_edit_to_the_inline_script(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<head><script>var a = 1;</script></head>", encoding="utf-8")
    monkeypatch.setattr(server, "STATIC", tmp_path)
    expected = base64.b64encode(hashlib.sha256(b"var a = 1;").digest()).decode("ascii")
    assert server._inline_script_hash() == f"sha256-{expected}"
    (tmp_path / "index.html").write_text("<script>a()</script><script>b()</script>", encoding="utf-8")
    with pytest.raises(RuntimeError, match="exactly one inline script"):
        server._inline_script_hash()


async def test_a_code_preview_runs_its_scripts_only_in_a_sandbox_of_its_own(settings_for, client_for):
    client = await client_for(settings_for(password="secret"))  # a fixed page with nothing of anyone's: no sign-in
    response = await client.get("/preview")
    header = response.headers["Content-Security-Policy"]
    assert response.status == 200 and response.content_type == "text/html"
    assert header.startswith("sandbox allow-scripts;") and "allow-same-origin" not in header
    assert "script-src 'self' 'sha256-" not in header  # its own policy, not the app's
    assert header.endswith("frame-ancestors 'self'")
