"""Round 9 (this fork): a folder for every one of Athena's products (product_folders.py). Made on start and whenever a
product list comes through, kept by product id, never deleted; the product's chat project and chats work there; and
each person opens only the folders of the products Athena lists for them, checked on the server."""
from __future__ import annotations

import asyncio
import base64
import shutil
import subprocess

import pytest
from aiohttp import web

from agentwebui import config, product_folders, server
from agentwebui.config import Settings
from agentwebui.store import Store

from .conftest import events
from .test_athena_home import STATIC

JS = STATIC / "js"
KLASIO = {"id": "prd_a", "slug": "klasio", "name": "Klasio", "logo": "/products/prd_a/logo"}
FLYWP = {"id": "prd_b", "slug": "flywp", "name": "FlyWP", "logo": None}


@pytest.fixture
async def athena(aiohttp_server):
    """Athena's sign-in check and me/projects: an Admin, a Lead, an Engineer on Klasio only, and a Viewer, by session
    token; the server's own reviewer (lead) by Basic. Products can be added, renamed and removed between requests."""
    products = {p["id"]: dict(p) for p in (KLASIO, FLYWP)}
    people = {"tok-admin": ("ada", "admin", None), "tok-lead": ("lee", "lead", None),
              "tok-eng": ("eli", "engineer", ["prd_a"]), "tok-viewer": ("vic", "viewer", None),
              # round 9: what a role may do is configured in Athena (Settings → Roles & permissions) and comes with
              # the session as `can`; these two have permissions their role's defaults wouldn't give
              "tok-eng-all": ("eve", "engineer", ["prd_a"]), "tok-lead-ro": ("lou", "lead", None)}
    can = {"tok-eng-all": {"see_all": True, "change": True}, "tok-lead-ro": {"see_all": True, "change": False}}
    seen: list[tuple[str, str]] = []

    async def handle(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        seen.append((request.path, auth))
        if auth == "Basic " + base64.b64encode(b"lead:secret-token").decode():
            person = ("reviewer", "lead", None)
        else:
            person = people.get(auth[7:]) if auth.startswith("Bearer ") else None
        if person is None:
            return web.json_response({"error": "sign in first"}, status=401)
        who, role, mine = person
        if request.path == "/api/auth/session":
            user = {"id": who, "name": who.title(), "role": role, **({"can": can[auth[7:]]} if auth[7:] in can else {})}
            return web.json_response({"signed_in": True, "must_change_password": False, "user": user})
        if request.path == "/api/me/projects":  # Admins, Leads and Viewers: every product; Engineers: theirs
            return web.json_response([{**products[i], "needs_you": 0} for i in (mine or list(products)) if i in products])
        return web.json_response({"detail": "Not Found"}, status=404)

    app = web.Application()
    app.router.add_route("*", "/api/{tail:.+}", handle)
    srv = await aiohttp_server(app)
    srv.products, srv.seen = products, seen
    return srv


def folder_settings(settings_for, athena, tmp_path, **kw) -> Settings:
    return settings_for(**{"athena_url": str(athena.make_url("")).rstrip("/"), "athena_reviewer": "lead",
                           "athena_reviewer_token": "secret-token", "products_dir": str(tmp_path / "products"),
                           "auth_mode": "athena", **kw})


class Person:
    """One signed-in person: their Athena session as this server's cookie."""

    def __init__(self, client, token: str) -> None:
        self.client, self.headers = client, {"Cookie": f"{server.COOKIE}={token}"}

    def get(self, url: str, **params):
        return self.client.get(url, params=params, headers=self.headers)

    def post(self, url: str, body: dict):
        return self.client.post(url, json=body, headers=self.headers)

    def patch(self, url: str, body: dict):
        return self.client.patch(url, json=body, headers=self.headers)

    async def json(self, url: str, **params):
        response = await self.get(url, **params)
        assert response.status == 200, await response.text()
        return await response.json()


async def until(check, seconds: float = 5) -> bool:
    for _ in range(int(seconds / 0.02)):
        if check():
            return True
        await asyncio.sleep(0.02)
    return check()


@pytest.fixture
async def started(settings_for, client_for, athena, tmp_path):
    """The app with product folders on, once its first look at Athena's products made their folders."""
    client = await client_for(folder_settings(settings_for, athena, tmp_path))
    assert await until(lambda: (tmp_path / "products" / "flywp").is_dir())
    return client


def store_of(client) -> Store:
    return client.server.app[server.STORE]


def base(tmp_path):
    return (tmp_path / "products").resolve()


# ----- making the folders -------------------------------------------------------------------------------------------


async def test_every_product_gets_a_folder_on_start(started, athena, tmp_path):
    rows = {r["product_id"]: r for r in store_of(started).product_folders()}
    assert {pid: r["path"] for pid, r in rows.items()} == {"prd_a": str(base(tmp_path) / "klasio"),
                                                          "prd_b": str(base(tmp_path) / "flywp")}
    assert rows["prd_a"]["name"] == "Klasio" and rows["prd_a"]["logo"] == "/products/prd_a/logo"
    asked = [auth for path, auth in athena.seen if path == "/api/me/projects"]
    assert asked and asked[0].startswith("Basic ")  # on start, as the server's own reviewer, who sees every product


async def test_a_product_added_later_gets_its_folder_when_the_list_comes_through(started, athena, tmp_path):
    athena.products["prd_c"] = {"id": "prd_c", "slug": "weforms", "name": "weForms", "logo": None}
    eng, admin = Person(started, "tok-eng"), Person(started, "tok-admin")
    await eng.json("/api/athena/me/projects")
    assert not (tmp_path / "products" / "weforms").exists()  # not on the Engineer's list: not made for them
    listed = await admin.json("/api/athena/me/projects")
    assert [p["name"] for p in listed] == ["Klasio", "FlyWP", "weForms"]  # Athena's answer, as it was
    assert (tmp_path / "products" / "weforms").is_dir()
    assert store_of(started).product_folder("prd_c")["path"] == str(base(tmp_path) / "weforms")


async def test_renamed_products_keep_their_folder_and_gone_ones_are_never_deleted(started, athena, tmp_path):
    (tmp_path / "products" / "flywp" / "notes.md").write_text("keep me\n")
    athena.products["prd_a"].update(name="Klasio LMS", slug="klasio-lms")
    del athena.products["prd_b"]
    admin = Person(started, "tok-admin")
    await admin.json("/api/athena/me/projects")
    row = store_of(started).product_folder("prd_a")
    assert row["path"] == str(base(tmp_path) / "klasio") and row["name"] == "Klasio LMS"  # same folder, new name
    assert not (tmp_path / "products" / "klasio-lms").exists()
    assert (tmp_path / "products" / "flywp" / "notes.md").read_text() == "keep me\n"  # its product went; it stays
    assert store_of(started).product_folder("prd_b") is not None
    shown = (await admin.json("/api/fs/products"))["products"]
    assert [(p["name"], p["path"]) for p in shown] == [("Klasio LMS", str(base(tmp_path) / "klasio"))]


def test_making_folders_twice_changes_nothing_and_never_removes_one(tmp_path):
    settings = Settings(data_dir=tmp_path / "data", workspace=str(tmp_path), products_dir=str(tmp_path / "products"))
    store = Store(":memory:")
    first = product_folders.ensure(settings, store, [KLASIO, FLYWP])
    (first["prd_a"] / "plan.md").write_text("plan\n")
    again = product_folders.ensure(settings, store, [KLASIO, FLYWP])
    assert again == first and len(store.product_folders()) == 2
    assert (first["prd_a"] / "plan.md").read_text() == "plan\n"
    assert product_folders.ensure(settings, store, []) == {} and first["prd_b"].is_dir()  # an empty list removes nothing
    shutil.rmtree(first["prd_b"])  # removed behind the server's back: made again
    assert product_folders.ensure(settings, store, [FLYWP]) == {"prd_b": first["prd_b"]} and first["prd_b"].is_dir()
    assert product_folders.ensure(settings, store, ["junk", {"id": ""}, {"name": "No id"}, None]) == {}


def test_a_new_folder_never_takes_another_products_folder_or_a_file(tmp_path):
    settings = Settings(data_dir=tmp_path / "data", workspace=str(tmp_path), products_dir=str(tmp_path / "products"))
    store = Store(":memory:")
    (tmp_path / "products").mkdir()
    (tmp_path / "products" / "docs").write_text("a file")
    (tmp_path / "products" / "klasio").mkdir()  # made by hand before: the product takes it
    made = product_folders.ensure(settings, store, [
        KLASIO, {"id": "prd_x99", "slug": "klasio", "name": "Klasio again"}, {"id": "prd_d", "slug": "docs"},
        {"id": "prd_e", "slug": "", "name": "Café & Co!"}, {"id": "prd_f", "slug": "", "name": "অ্যাথেনা"}])
    base_path = base(tmp_path)
    assert made == {"prd_a": base_path / "klasio", "prd_x99": base_path / "klasio-prd-x99", "prd_d": base_path / "docs-prd-d",
                    "prd_e": base_path / "caf-co", "prd_f": base_path / "prd-f"}
    moved = Settings(data_dir=tmp_path / "data", workspace=str(tmp_path), products_dir=str(tmp_path / "elsewhere"))
    assert product_folders.ensure(moved, store, [KLASIO]) == {"prd_a": (tmp_path / "elsewhere" / "klasio").resolve()}
    assert (base_path / "klasio").is_dir()  # PRODUCTS_DIR moved: a new folder there, the old one kept


async def test_a_restart_finds_the_same_folders(settings_for, client_for, athena, tmp_path, started):
    shutil.rmtree(tmp_path / "products" / "klasio")
    again = await client_for(folder_settings(settings_for, athena, tmp_path))
    assert await until(lambda: (tmp_path / "products" / "klasio").is_dir())
    assert sorted(p.name for p in (tmp_path / "products").iterdir()) == ["flywp", "klasio"]
    assert len(store_of(again).product_folders()) == 2


# ----- the product's chat project and its chats ---------------------------------------------------------------------


async def test_a_products_chat_project_takes_its_folder(started, tmp_path):
    admin = Person(started, "tok-admin")
    made = await (await admin.post("/api/projects", {"name": "Klasio", "config": {"athena_product": "prd_a"}})).json()
    assert made["folder"] == str(base(tmp_path) / "klasio")
    own = tmp_path / "repo"
    own.mkdir()
    kept = await (await admin.post("/api/projects", {"name": "FlyWP", "folder": str(own), "config": {"athena_product": "prd_b"}})).json()
    assert kept["folder"] == str(own.resolve())  # one of its own already: kept
    plain = await (await admin.post("/api/projects", {"name": "Notes"})).json()
    assert plain["folder"] == ""  # not a product: as before
    linked = await (await admin.patch(f"/api/projects/{plain['id']}", {"config": {"athena_product": "prd_b"}})).json()
    assert linked["folder"] == str(base(tmp_path) / "flywp")  # linked later (athena-product.js chatProjectFor)
    store_of(started).save_project(None, name="Old", config={"athena_product": "prd_a"})  # from before the folders
    await admin.json("/api/athena/me/projects")
    assert next(p for p in store_of(started).list_projects() if p["name"] == "Old")["folder"] == str(base(tmp_path) / "klasio")


async def test_a_products_chats_work_in_its_folder(started, tmp_path):
    admin, eng = Person(started, "tok-admin"), Person(started, "tok-eng")
    klasio = await (await admin.post("/api/projects", {"name": "Klasio", "config": {"athena_product": "prd_a"}})).json()
    flywp = await (await admin.post("/api/projects", {"name": "FlyWP", "config": {"athena_product": "prd_b"}})).json()
    chat = await (await eng.post("/api/chats", {"target": "agent:fake", "cwd": str(tmp_path), "project_id": klasio["id"]})).json()
    assert chat["cwd"] == str(base(tmp_path) / "klasio")  # the agent's default folder gives way to the product's
    (tmp_path / "products" / "klasio" / "site").mkdir()
    inside = await (await eng.post("/api/chats", {"target": "agent:fake", "cwd": str(tmp_path / "products" / "klasio" / "site"),
                                                  "project_id": klasio["id"]})).json()
    assert inside["cwd"] == str(base(tmp_path) / "klasio" / "site")  # a folder inside it is fine
    elsewhere = await (await eng.post("/api/chats", {"target": "agent:fake"})).json()
    assert elsewhere["cwd"] == str(tmp_path)  # no product: the agent's folder, as before
    refused = await eng.post("/api/chats", {"target": "agent:fake", "project_id": flywp["id"]})
    assert refused.status == 403 and (await refused.json())["error"] == product_folders.NOT_YOURS
    sneaky = await eng.post("/api/chats", {"target": "agent:fake", "cwd": str(tmp_path / "products" / "flywp")})
    assert sneaky.status == 403


async def test_files_attached_or_sent_in_a_products_chat_land_in_its_folder(started, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "media")  # answers with an image, and writes chart.svg in its folder
    admin, viewer = Person(started, "tok-admin"), Person(started, "tok-viewer")
    klasio = await (await admin.post("/api/projects", {"name": "Klasio", "config": {"athena_product": "prd_a"}})).json()
    folder = tmp_path / "products" / "klasio"

    async def say(person, chat, name):
        attached = await (await person.post("/api/files", {"name": name, "type": "text/plain",
                                                           "data": base64.b64encode(b"hello").decode()})).json()
        response = await person.post(f"/api/chats/{chat['id']}/messages", {"text": "Look", "files": [attached["id"]]})
        assert response.status == 200
        await events(response)

    chat = await (await admin.post("/api/chats", {"target": "agent:fake", "project_id": klasio["id"]})).json()
    await say(admin, chat, "brief.txt")
    assert (folder / "brief.txt").read_bytes() == b"hello"  # attached
    assert (folder / "chart.svg").is_file()  # the agent wrote it in its folder
    assert sorted(p.name for p in folder.glob("image-*.png"))  # the agent sent it
    await say(admin, chat, "brief.txt")
    assert (folder / "brief (2).txt").is_file()  # never over another file
    older = store_of(started).create_chat("agent", "fake", str(tmp_path), "From before the folders", {}, klasio["id"],
                                          owner=chat["owner"])
    await say(admin, older, "older.txt")
    assert (folder / "older.txt").is_file()  # a chat of the product that works elsewhere: still its folder
    temporary = await (await admin.post("/api/chats", {"target": "agent:fake", "project_id": klasio["id"], "temporary": True})).json()
    await say(admin, temporary, "secret.txt")
    assert not (folder / "secret.txt").exists()  # a temporary chat keeps nothing
    other = await (await admin.post("/api/chats", {"target": "agent:fake"})).json()
    await say(admin, other, "loose.txt")
    assert not list(tmp_path.rglob("loose.txt"))  # not a product's chat: as before
    looking = await (await viewer.post("/api/chats", {"target": "agent:fake", "project_id": klasio["id"]})).json()
    await say(viewer, looking, "viewer.txt")
    assert not (folder / "viewer.txt").exists()  # Viewers change nothing


# ----- who may open what --------------------------------------------------------------------------------------------


async def test_an_engineer_opens_only_their_products_folders(started, tmp_path):
    (tmp_path / "products" / "klasio" / "faq.md").write_text("Klasio FAQ: refunds\n")
    (tmp_path / "products" / "flywp" / "secret.md").write_text("FlyWP plans: refunds\n")
    eng = Person(started, "tok-eng")
    listing = await eng.json("/api/fs/list", path=str(tmp_path / "products"))
    assert [(e["name"], e["product"]) for e in listing["entries"]] == [
        ("klasio", {"id": "prd_a", "name": "Klasio", "logo": "/products/prd_a/logo"})]
    assert listing["read_only"] is False
    root = await eng.json("/api/fs/list", path=str(tmp_path))
    assert next(e for e in root["entries"] if e["name"] == "products")["products"] is True
    mine = await eng.json("/api/fs/list", path=str(tmp_path / "products" / "klasio"))
    assert mine["product"]["name"] == "Klasio" and [e["name"] for e in mine["entries"]] == ["faq.md"]
    other = str(tmp_path / "products" / "flywp")
    for url, params in (("/api/fs/list", {"path": other}), ("/api/fs/read", {"path": f"{other}/secret.md"}),
                        ("/api/fs/raw", {"path": f"{other}/secret.md"}), ("/api/fs/find", {"path": other, "q": "s"}),
                        ("/api/git/status", {"path": other})):
        refused = await eng.get(url, **params)
        assert refused.status == 403 and (await refused.json())["error"] == product_folders.NOT_YOURS, url
    for path, body in (("/api/fs/write", {"path": f"{other}/new.md", "content": "x"}),
                       ("/api/fs/upload", {"folder": other, "name": "x.txt", "data": "eA=="}),
                       ("/api/fs/mkdir", {"path": f"{other}/sub"}), ("/api/fs/delete", {"path": f"{other}/secret.md"}),
                       ("/api/fs/rename", {"path": str(tmp_path / "products" / "klasio" / "faq.md"), "to": f"{other}/faq.md"}),
                       ("/api/files", {"path": f"{other}/secret.md"})):
        refused = await eng.post(path, body)
        assert refused.status == 403, path
    assert (tmp_path / "products" / "flywp" / "secret.md").is_file() and (tmp_path / "products" / "klasio" / "faq.md").is_file()
    found = await eng.json("/api/fs/find", path=str(tmp_path), q="md")
    assert [f["name"] for f in found] == ["faq.md"]  # a search from above leaves other products out
    grep = await eng.json("/api/fs/grep", path=str(tmp_path), q="refunds")
    assert [f["rel"] for f in grep["files"]] == ["products/klasio/faq.md"]
    (tmp_path / "products" / "klasio" / "link.md").symlink_to(tmp_path / "products" / "flywp" / "secret.md")
    inside = await eng.json("/api/fs/grep", path=str(tmp_path / "products" / "klasio"), q="refunds")
    assert [f["rel"] for f in inside["files"]] == ["faq.md"]  # a link into another product's folder leads nowhere
    assert (await eng.get("/api/fs/read", path=str(tmp_path / "products" / "klasio" / "link.md"))).status == 403
    (tmp_path / "products" / "klasio" / "link.md").unlink()
    assert [p["name"] for p in (await eng.json("/api/fs/products"))["products"]] == ["Klasio"]
    # Their own product's folder is theirs to change, and the rest of the workspace works as before.
    assert (await eng.post("/api/fs/write", {"path": str(tmp_path / "products" / "klasio" / "faq.md"), "content": "new"})).status == 200
    assert (await eng.post("/api/fs/upload", {"folder": str(tmp_path / "products" / "klasio"), "name": "a.txt", "data": "eA=="})).status == 201
    assert (await eng.post("/api/fs/mkdir", {"path": str(tmp_path / "products" / "klasio" / "docs")})).status == 201
    assert (await eng.post("/api/fs/write", {"path": str(tmp_path / "mine.md"), "content": "x", "create": True})).status == 200
    assert (await eng.post("/api/fs/delete", {"path": str(tmp_path / "mine.md")})).status == 204


async def test_nobody_adds_to_the_products_folder_or_removes_a_products_folder(started, tmp_path):
    admin = Person(started, "tok-admin")
    products = str(tmp_path / "products")
    for path, body, why in (
            ("/api/fs/upload", {"folder": products, "name": "x.txt", "data": "eA=="}, product_folders.ONLY_FOLDERS),
            ("/api/fs/mkdir", {"path": f"{products}/new"}, product_folders.ONLY_FOLDERS),
            ("/api/fs/write", {"path": f"{products}/x.md", "content": "x", "create": True}, product_folders.ONLY_FOLDERS),
            ("/api/fs/delete", {"path": f"{products}/klasio"}, product_folders.KEEP_FOLDER),
            ("/api/fs/rename", {"path": f"{products}/klasio", "to": f"{products}/klasio2"}, product_folders.KEEP_FOLDER),
            ("/api/fs/rename", {"path": f"{products}/klasio", "to": str(tmp_path / "moved")}, product_folders.KEEP_FOLDER),
            ("/api/fs/delete", {"path": products}, product_folders.HOLDS_ALL)):
        refused = await admin.post(path, body)
        assert refused.status == 403 and (await refused.json())["error"] == why, (path, body)
    assert (tmp_path / "products" / "klasio").is_dir() and not (tmp_path / "products" / "new").exists()
    (tmp_path / "products" / "klasio" / "old.md").write_text("x")
    assert (await admin.post("/api/fs/delete", {"path": f"{products}/klasio/old.md"})).status == 204  # what's in it: yes


async def test_admins_and_leads_open_every_products_folder_and_viewers_only_look(started, tmp_path):
    (tmp_path / "products" / "by-hand").mkdir()  # not a product's: Admins, Leads and Viewers only
    (tmp_path / "products" / "flywp" / "plan.md").write_text("plan\n")
    for token in ("tok-admin", "tok-lead"):
        person = Person(started, token)
        listing = await person.json("/api/fs/list", path=str(tmp_path / "products"))
        assert [e["name"] for e in listing["entries"]] == ["by-hand", "flywp", "klasio"]
        assert [e["product"] and e["product"]["name"] for e in listing["entries"]] == [None, "FlyWP", "Klasio"]
        assert (await person.post("/api/fs/write", {"path": str(tmp_path / "products" / "flywp" / "plan.md"), "content": token})).status == 200
    assert [e["name"] for e in (await Person(started, "tok-eng").json("/api/fs/list", path=str(tmp_path / "products")))["entries"]] == ["klasio"]
    assert (await Person(started, "tok-eng").get("/api/fs/list", path=str(tmp_path / "products" / "by-hand"))).status == 403
    viewer = Person(started, "tok-viewer")
    listing = await viewer.json("/api/fs/list", path=str(tmp_path / "products" / "flywp"))
    assert listing["read_only"] is True and [e["name"] for e in listing["entries"]] == ["plan.md"]
    assert (await viewer.json("/api/fs/read", path=str(tmp_path / "products" / "flywp" / "plan.md")))["text"] == "tok-lead"
    refused = await viewer.post("/api/fs/write", {"path": str(tmp_path / "products" / "flywp" / "plan.md"), "content": "x"})
    assert refused.status == 403 and (await refused.json())["error"] == product_folders.LOOK_ONLY
    for path, body in (("/api/fs/upload", {"folder": str(tmp_path / "products" / "flywp"), "name": "x.txt", "data": "eA=="}),
                       ("/api/fs/delete", {"path": str(tmp_path / "products" / "flywp" / "plan.md")})):
        assert (await viewer.post(path, body)).status == 403
    shown = await viewer.json("/api/fs/products")
    assert shown["read_only"] is True and [p["name"] for p in shown["products"]] == ["Klasio", "FlyWP"]
    assert shown["base"] == str(base(tmp_path)) and shown["products"][0]["logo"] == "/products/prd_a/logo"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
async def test_git_in_a_repository_that_holds_every_product_stays_within_the_persons_products(started, tmp_path):
    git = ["git", "-C", str(tmp_path), "-c", "user.email=t@example.com", "-c", "user.name=T"]
    subprocess.run([*git, "init", "-q"], check=True)
    (tmp_path / "products" / "klasio" / "a.md").write_text("a\n")
    (tmp_path / "products" / "flywp" / "b.md").write_text("b\n")
    eng, admin = Person(started, "tok-eng"), Person(started, "tok-admin")
    changed = await eng.json("/api/git/status", path=str(tmp_path / "products" / "klasio"))
    assert [c["rel"] for c in changed["changes"] if c["rel"].startswith("products/")] == ["products/klasio/a.md"]
    refused = await eng.post("/api/git/commit", {"path": str(tmp_path / "products" / "klasio"), "message": "mine"})
    assert refused.status == 403
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "FlyWP plans"], check=True)
    assert await eng.json("/api/git/log", path=str(tmp_path / "products" / "klasio")) == []  # others' history too
    assert [c["subject"] for c in await admin.json("/api/git/log", path=str(tmp_path))] == ["FlyWP plans"]
    every = await admin.json("/api/git/status", path=str(tmp_path))
    assert {"products/klasio/a.md", "products/flywp/b.md"} <= {c["rel"] for c in every["changes"]}


async def test_with_one_shared_password_every_products_folder_is_open(settings_for, client_for, athena, tmp_path):
    client = await client_for(folder_settings(settings_for, athena, tmp_path, auth_mode="password", password="pw"))
    assert await until(lambda: (tmp_path / "products" / "flywp").is_dir())  # made on start, as the reviewer
    assert (await client.post("/api/login", json={"password": "pw"})).status == 200
    shown = await (await client.get("/api/fs/products")).json()
    assert [p["name"] for p in shown["products"]] == ["Klasio", "FlyWP"] and shown["read_only"] is False
    listing = await (await client.get("/api/fs/list", params={"path": str(tmp_path / "products")})).json()
    assert [e["name"] for e in listing["entries"]] == ["flywp", "klasio"]
    wrote = await client.post("/api/fs/write", json={"path": str(tmp_path / "products" / "flywp" / "x.md"), "content": "x",
                                                     "create": True})
    assert wrote.status == 200
    assert (await (await client.get("/api/config")).json())["product_folders"] is True


async def test_without_product_folders_nothing_changes(settings_for, client_for, tmp_path):
    client = await client_for(settings_for())
    assert (await (await client.get("/api/fs/products")).json()) == {"base": None, "products": [], "read_only": False}
    assert (await (await client.get("/api/config")).json())["product_folders"] is False
    assert not (tmp_path / "products").exists()


def test_products_dir_is_read_from_env(tmp_path):
    none = tmp_path / "none"
    work = tmp_path / "work"
    athena_env = {"ATHENA_URL": "http://athena:8088", "ATHENA_REVIEWER_TOKEN": "t", "WORKSPACE_DIR": str(work)}
    assert config.load(none, environ=athena_env).products_dir == str((work / "products").resolve())
    assert config.load(none, environ={**athena_env, "PRODUCTS_DIR": "off"}).products_dir == ""
    assert config.load(none, environ={"WORKSPACE_DIR": str(work)}).products_dir == ""  # no Athena, no products
    custom = config.load(none, environ={**athena_env, "PRODUCTS_DIR": str(tmp_path / "shared"), "FILES_ROOTS": str(work)})
    assert custom.products_dir == str((tmp_path / "shared").resolve())
    assert custom.roots == (str(work.resolve()), custom.products_dir)  # outside FILES_ROOTS: shared too
    inside = config.load(none, environ={**athena_env, "FILES_ROOTS": str(work)})
    assert inside.roots == (str(work.resolve()),)


# ----- the page -----------------------------------------------------------------------------------------------------


def test_the_files_page_shows_product_folders_by_name_and_the_sidebar_opens_them():
    files = (JS / "files.js").read_text()
    assert "/api/fs/products" in files and "ProductLogo" in files and "read_only" in files
    sidebar = (JS / "sidebar.js").read_text()
    assert "Open files" in sidebar
    example = (STATIC.parent.parent / ".env.example").read_text()
    assert "PRODUCTS_DIR" in example


async def test_folder_access_follows_the_roles_permissions_athena_sends(started, tmp_path):
    """Round 9: an Engineer whose role an Admin let see every product opens every product's folder; a Lead whose role
    may change nothing only looks. The role's name alone decides only when Athena sends no permissions."""
    (tmp_path / "products" / "flywp" / "plan.md").write_text("plan\n")
    eve = Person(started, "tok-eng-all")
    assert [e["name"] for e in (await eve.json("/api/fs/list", path=str(tmp_path / "products")))["entries"]] == ["flywp", "klasio"]
    assert (await eve.post("/api/fs/write", {"path": str(tmp_path / "products" / "flywp" / "plan.md"), "content": "eve"})).status == 200
    lou = Person(started, "tok-lead-ro")
    listing = await lou.json("/api/fs/list", path=str(tmp_path / "products" / "flywp"))
    assert listing["read_only"] is True
    refused = await lou.post("/api/fs/write", {"path": str(tmp_path / "products" / "flywp" / "plan.md"), "content": "x"})
    assert refused.status == 403 and (await refused.json())["error"] == product_folders.LOOK_ONLY


async def test_a_refused_reviewer_stops_the_background_look_and_people_still_get_folders(settings_for, client_for, athena,
                                                                                          tmp_path, monkeypatch, caplog):
    """Round 9 (production): ATHENA_REVIEWER named a reviewer Athena no longer has, and the background look at the
    products asked again every 30 seconds, refused each time. One refusal stops it with one clear warning; folders are
    then made from each person's own product list when they open the app."""
    monkeypatch.setattr(product_folders, "RETRY_SECONDS", 0.01)
    caplog.set_level("WARNING")
    client = await client_for(folder_settings(settings_for, athena, tmp_path, athena_reviewer_token="old-token"))
    assert await until(lambda: any("refuses ATHENA_REVIEWER" in r.message for r in caplog.records))
    await asyncio.sleep(0.1)
    reviewer_asks = [path for path, auth in athena.seen if path == "/api/me/projects" and auth.startswith("Basic ")]
    assert len(reviewer_asks) == 1 and not (tmp_path / "products" / "flywp").exists()
    assert not [r for r in caplog.records if "answered 401 for the product list" in r.message]
    assert (await Person(client, "tok-admin").get("/api/fs/products")).status == 200  # someone opens the app
    assert await until(lambda: (tmp_path / "products" / "flywp").is_dir() and (tmp_path / "products" / "klasio").is_dir())
