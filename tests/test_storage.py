"""Where original uploads are kept (#47): this server or an S3-compatible bucket, who may download them, the bucket's
credentials, the checks before a bucket is used, and moving files both ways. The bucket is a fake (fake_s3.py) here; CI
runs the same round trips against MinIO (test_storage_minio.py)."""

from __future__ import annotations

import io
import logging
import os
import socket
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import cli, redact, storage
from athena.config import S3Config, StorageConfig
from athena.db import AuditEvent, Customer, Knowledge
from athena.db_storage import StoredFile
from athena.identity import CLI
from athena.runtime import Athena
from athena.secretbox import SecretBox
from athena.sources import SourceError
from athena.storage import LocalStorage, MissingFile, S3Storage, StorageError, check_key, clean_s3, org_folder
from athena.web.app import create_app
from fake_s3 import running

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"
SECRET = "fake-secret-for-tests-0001"
DOC = b"# Refund window\n\nRefunds are open for 14 days."


@pytest.fixture
def s3():
    with running() as fake:
        yield fake


def _athena(tmp_path, monkeypatch, *, features=None, **over) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], features={"accounts": True, **(features or {})},
                      diagnostics_allow_private_targets=True, **over)
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST
    return athena


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    return _athena(tmp_path, monkeypatch)


def _person(athena: Athena, role: str, name: str) -> str:
    user, temp = athena.accounts.create(email=f"{name}@example.com", role=role, name=name.title(), by=CLI)
    athena.accounts.change_password(user.id, temp, GOOD)
    return user.id


def _client(app, name: str) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"email": f"{name}@example.com", "password": GOOD})
    assert r.status_code == 200, r.text
    c.headers["X-CSRF-Token"] = r.json().get("csrf", "")
    return c


async def _upload(athena: Athena, product: str = "Klasio", name: str = "refunds.md", data: bytes = DOC, **kw) -> Knowledge:
    return await athena.sources.import_upload(athena.products.find(product).id, name, data, actor="lead", **kw)


def _files(athena: Athena) -> list[StoredFile]:
    with athena.db.session() as s:
        return list(s.scalars(select(StoredFile).order_by(StoredFile.created_at)))


def _audits(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))


# ----- the local folder ------------------------------------------------------------------------------------------------


async def test_an_upload_keeps_its_original_on_this_server_by_default(athena, tmp_path):
    entry = await _upload(athena)
    kept = athena.storage.original(entry.id)
    path = tmp_path / "storage" / kept.key
    assert kept.backend == "local" and kept.filename == "refunds.md" and athena.storage.read(kept) == DOC
    assert path.read_bytes() == DOC and oct(path.stat().st_mode & 0o777) == "0o600"
    assert "refunds" not in kept.key and kept.key.startswith("test/originals/")  # never the uploaded name


async def test_uploading_a_file_again_replaces_its_original(athena, tmp_path):
    first = await _upload(athena)
    again = await _upload(athena, data=DOC + b" Ask support.")
    files = [p for p in (tmp_path / "storage").rglob("*") if p.is_file()]
    assert again.id == first.id and len(_files(athena)) == 1 and len(files) == 1
    assert athena.storage.read(athena.storage.original(first.id)).endswith(b"Ask support.")


@pytest.mark.parametrize("key", ["../secret.key", "/etc/passwd", "a/../../b", "a//b", ".hidden", "a/.env", "", "a\\b", "a/b\n", "é"])
def test_a_key_athena_would_not_make_is_refused(key, tmp_path):
    with pytest.raises(StorageError):
        check_key(key)
    with pytest.raises(StorageError):
        LocalStorage(tmp_path / "s").get(key)


def test_a_link_planted_in_the_folder_does_not_lead_out_of_it(tmp_path):
    (tmp_path / "secret.key").write_text("k")
    (tmp_path / "s").mkdir()
    os.symlink(tmp_path / "secret.key", tmp_path / "s" / "a")
    store = LocalStorage(tmp_path / "s")
    with pytest.raises(StorageError):
        store.get("a")
    assert store.list() == []


def test_a_failed_write_leaves_no_partial_file(tmp_path):
    class Broken(io.BytesIO):
        def read(self, n: int = -1) -> bytes:  # type: ignore[override]
            raise OSError(28, "No space left on device")

    with pytest.raises(StorageError, match="No space left"):
        LocalStorage(tmp_path / "s").put("org/a", Broken(b"x"), 1)
    assert [p for p in (tmp_path / "s").rglob("*") if p.is_file()] == []


def test_listing_skips_work_folders_and_files_that_vanish_meanwhile(tmp_path, monkeypatch):
    store = LocalStorage(tmp_path)
    for key in ("test/a", "test/b"):
        store.put(key, io.BytesIO(b"x"), 1)
    (tmp_path / ".work-1").mkdir()
    (tmp_path / ".work-1" / "athena.db").write_bytes(b"x")
    real = Path.stat

    def stat(self, **kw):
        if self.name == "a":
            raise FileNotFoundError(self)
        return real(self, **kw)

    monkeypatch.setattr(Path, "stat", stat)
    assert [f.key for f in store.list()] == ["test/b"]


def test_an_organization_id_never_becomes_a_path():
    assert org_folder("acme") == "acme"
    odd = org_folder("../acme corp")
    assert check_key(odd) and "/" not in odd and odd != org_folder("..-acme corp")


# ----- who may download ------------------------------------------------------------------------------------------------


async def test_only_people_who_can_open_an_entry_can_download_its_original(tmp_path, monkeypatch):
    athena = _athena(tmp_path, monkeypatch, features={"team_scope": True})
    klasio, dokan = athena.products.find("Klasio").id, athena.products.find("Dokan").id
    _person(athena, "admin", "ada")
    _person(athena, "lead", "leo")
    _person(athena, "viewer", "vic")
    erin, omar = _person(athena, "engineer", "erin"), _person(athena, "engineer", "omar")
    athena.access.set_user_projects(erin, [klasio], by="ada")
    athena.access.set_user_projects(omar, [dokan], by="ada")
    ours, theirs = await _upload(athena, "Klasio"), await _upload(athena, "Dokan", name="payouts.md", data=b"# Payouts\n\nFridays.")
    with athena.db.session() as s:
        loose = Knowledge(org_id="test", title="Old", body="old")
        s.add(loose)
    unassigned = athena.storage.keep("old.txt", b"old", content_type="text/plain", by="test")
    athena.storage.attach(unassigned.id, loose.id)
    app = create_app(athena, run_loop=False)
    allowed = {"ada": (200, 200, 200), "leo": (200, 200, 200), "vic": (200, 200, 200), "erin": (200, 404, 404), "omar": (404, 200, 404)}
    for name, want in allowed.items():
        c = _client(app, name)
        got = tuple(c.get(f"/knowledge/{e.id}/original").status_code for e in (ours, theirs, loose))
        assert got == want, name
        read = tuple(c.get(f"/api/knowledge/{e.id}/versions").status_code for e in (ours, theirs, loose))
        assert got == read, name  # exactly who may read the entry itself
        for e, ok in zip((ours, theirs, loose), want, strict=True):  # knowing the storage key or the file's id doesn't help
            f = athena.storage.original(e.id)
            if ok != 200:
                assert DOC not in c.get(f"/knowledge/{f.id}/original").content
                assert c.get(f"/knowledge/{f.key}/original").status_code == 404
    stranger = TestClient(app)
    assert stranger.get(f"/knowledge/{ours.id}/original", follow_redirects=False).status_code in (303, 401)


async def test_a_download_is_an_attachment_the_browser_never_opens(athena):
    _person(athena, "admin", "ada")
    entry = await _upload(athena, name='re"funds\n é.md')
    c = _client(create_app(athena, run_loop=False), "ada")
    r = c.get(f"/knowledge/{entry.id}/original")
    assert r.content == DOC and r.headers["x-content-type-options"] == "nosniff"
    said = r.headers["content-disposition"]
    assert said.startswith('attachment; filename="re_funds_ _.md"') and "%C3%A9" in said and "\n" not in said
    assert r.headers["cache-control"] == "private, no-store"
    page = c.get("/knowledge?tab=all", params={"project": ""}).text
    assert "storage/test/originals" not in page


async def test_an_entry_with_no_original_says_so_and_a_damaged_one_is_not_served(athena, tmp_path):
    _person(athena, "admin", "ada")
    entry = await _upload(athena)
    c = _client(create_app(athena, run_loop=False), "ada")
    (tmp_path / "storage" / athena.storage.original(entry.id).key).write_bytes(b"tampered")
    r = c.get(f"/knowledge/{entry.id}/original")
    assert r.status_code == 502 and b"tampered" not in r.content
    athena.storage.discard(athena.storage.original(entry.id))
    assert c.get(f"/knowledge/{entry.id}/original").status_code == 404


# ----- cleaning up -----------------------------------------------------------------------------------------------------


async def test_deleting_a_customer_deletes_the_originals_kept_about_them(athena, tmp_path):
    from athena.retention import Retention

    entry, other = await _upload(athena), await _upload(athena, name="other.md", data=b"# Other\n\nStays.")
    with athena.db.session() as s:
        customer = Customer(org_id="test", email="cy@example.com", name="Cy")
        s.add(customer)
        s.flush()
        s.get(Knowledge, entry.id).customer_id = customer.id
        cid = customer.id
    key = athena.storage.original(entry.id).key
    Retention(athena).delete_customer(cid, by="lead", confirm="cy@example.com")
    assert not (tmp_path / "storage" / key).exists()
    assert [f.knowledge_id for f in _files(athena)] == [other.id]


async def test_an_import_that_fails_leaves_no_file_behind(athena, tmp_path, monkeypatch):
    monkeypatch.setattr(athena.sources, "_store", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        await _upload(athena)
    assert _files(athena) == [] and [p for p in (tmp_path / "storage").rglob("*") if p.is_file()] == []


# ----- a bucket --------------------------------------------------------------------------------------------------------


def _use(athena: Athena, s3, **over) -> None:
    athena.storage.save({"backend": "s3", "s3": s3.settings(**over)}, by="ada")


async def test_uploads_go_to_the_bucket_and_come_back_from_it(athena, s3, tmp_path):
    _use(athena, s3)
    entry = await _upload(athena)
    kept = athena.storage.original(entry.id)
    assert kept.backend == "s3" and s3.objects == {f"athena/{kept.key}": DOC} and not (tmp_path / "storage").exists()
    assert athena.storage.read(kept) == DOC
    put = next(h for m, p, h in s3.requests if m == "PUT" and "originals" in p)
    assert {k.lower(): v for k, v in put.items()}["x-amz-server-side-encryption"] == "AES256"


async def test_a_bucket_that_refuses_the_upload_adds_nothing(athena, s3):
    _use(athena, s3)
    s3.full = True
    with pytest.raises(SourceError, match="wasn't added"):
        await _upload(athena)
    with athena.db.session() as s:
        assert s.scalars(select(Knowledge)).all() == []
    assert _files(athena) == []


def test_a_public_bucket_is_refused(athena, s3):
    s3.public = True
    with pytest.raises(StorageError, match="public"):
        _use(athena, s3)
    assert athena.storage.settings().backend == "local" and s3.objects == {}
    with pytest.raises(StorageError, match="public"):  # athena.yaml's bucket too, at its first write
        S3Storage(S3Config(**s3.settings()), allow_private=True).put("test/a", io.BytesIO(b"x"), 1)
    assert s3.objects == {}


@pytest.mark.parametrize("status", [206, 301, 307, 429])
def test_a_bucket_that_does_not_clearly_refuse_strangers_is_refused(s3, status):
    s3.strangers = status  # a redirect may lead to a public copy
    with pytest.raises(StorageError, match="without credentials"):
        S3Storage(S3Config(**s3.settings()), allow_private=True).check()


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_every_way_a_provider_refuses_strangers_is_fine(s3, status):
    s3.strangers = status  # some answer 400 to a request that isn't signed
    assert S3Storage(S3Config(**s3.settings()), allow_private=True).check()


def test_a_provider_without_sse_s3_still_works(s3):
    s3.no_sse = True
    store = S3Storage(S3Config(**s3.settings()), allow_private=True)
    assert store.check()["encryption"] == "the provider's own"
    store.put("test/a", io.BytesIO(b"x"), 1)
    assert s3.objects == {"athena/test/a": b"x"}
    with pytest.raises(StorageError):  # but a KMS key somebody asked for is never quietly dropped
        S3Storage(S3Config(**s3.settings(encryption="sse-kms", kms_key_id="k1")), allow_private=True).check()


def test_list_delete_and_a_missing_file(s3):
    store = S3Storage(S3Config(**s3.settings()), allow_private=True)
    s3.objects["other-app/x"] = b"not ours"
    big = os.urandom(6_000_000)  # sent in parts
    store.put("test/a", io.BytesIO(big), len(big))
    assert b"".join(store.get("test/a")) == big and [f.key for f in store.list()] == ["test/a"]
    store.delete("test/a")
    store.delete("test/a")
    with pytest.raises(MissingFile):
        store.get("test/a")
    assert s3.objects == {"other-app/x": b"not ours"}


def test_a_signed_link_lasts_five_minutes_at_most_and_never_reaches_the_log(s3, caplog):
    store = S3Storage(S3Config(**s3.settings()), allow_private=True)
    url = store.signed_url("test/a", 86_400, "a.md")
    assert "X-Amz-Expires=300" in url and "attachment" in url
    signature = url.split("X-Amz-Signature=")[1].split("&")[0]
    redact.install_log_redaction()
    with caplog.at_level(logging.WARNING):
        logging.getLogger("x").warning("GET %s", url)
    assert signature not in caplog.text


@pytest.mark.parametrize("over, says", [
    ({"endpoint": "http://203.0.113.7"}, "https"), ({"endpoint": "ftp://x.example.com"}, "only an address"),
    ({"endpoint": "https://user:pw@x.example.com"}, "only an address"), ({"endpoint": "https://x.example.com/bucket"}, "only an address"),
    ({"bucket": "Bad_Bucket"}, "bucket"), ({"bucket": ""}, "bucket"), ({"prefix": "../up"}, "keys"), ({"secret_access_key": ""}, "both"),
    ({"encryption": "sse-kms"}, "SSE-KMS")])
def test_bucket_settings_that_cannot_work_are_refused(over, says):
    base = {"endpoint": "https://s3.example.com", "bucket": "athena-data", "access_key_id": "FAKE", "secret_access_key": SECRET}
    with pytest.raises(StorageError, match=says):
        clean_s3({**base, **over})


def test_a_private_address_is_refused_unless_allowed(s3, monkeypatch):
    for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:10.0.0.1", "fd00::1"):
        assert not storage._is_public(address), address
    monkeypatch.setattr(storage, "clean_s3", lambda v, **k: S3Config(**v))
    # The guard is on the connection itself, so a public name that answers with a private address is refused as well.
    with pytest.raises(StorageError, match="private"):
        S3Storage(S3Config(**s3.settings()), allow_private=False).check()
    assert s3.requests == []


def test_a_private_address_is_not_even_connected_to():
    """Otherwise the time or the words of the answer say which ports are open inside the network."""
    with socket.create_server(("127.0.0.1", 0)) as inside:
        inside.setblocking(False)
        with pytest.raises(Exception, match="private address"):
            storage._http_client(False).request("GET", f"http://127.0.0.1:{inside.getsockname()[1]}/", retries=False)
        with pytest.raises(BlockingIOError):
            inside.accept()


def test_a_redirect_is_not_followed(s3):
    """It could lead to plain http or another server, with the temporary token in the headers."""
    with running() as other:
        s3.redirect = other.endpoint
        with pytest.raises(StorageError):
            S3Storage(S3Config(**s3.settings()), allow_private=True).list()
        assert s3.requests and other.requests == []


def test_private_targets_are_refused_by_the_page_when_the_setting_is_off(tmp_path, monkeypatch, s3):
    athena = _athena(tmp_path, monkeypatch)
    athena.config.diagnostics_allow_private_targets = False
    with pytest.raises(StorageError, match="https"):
        _use(athena, s3)
    with pytest.raises(StorageError, match="private"):
        _use(athena, s3, endpoint=s3.endpoint.replace("http://", "https://"))
    assert s3.requests == []


# ----- credentials and settings ----------------------------------------------------------------------------------------


def test_the_buckets_keys_are_encrypted_masked_and_never_shown(athena, s3):
    _person(athena, "admin", "ada")
    c = _client(create_app(athena, run_loop=False), "ada")
    r = c.put("/api/storage", json={"backend": "s3", "s3": s3.settings()})
    assert r.status_code == 200 and SECRET not in r.text and r.json()["s3"]["secret_access_key"].endswith("0001")
    assert SECRET not in str(athena.db.kv_get("storage", "settings"))
    for path in ("/settings/storage", "/api/storage", "/settings/config", "/api/health"):
        assert SECRET not in c.get(path).text, path
    assert redact.redact(f"key {SECRET}") == "key [REDACTED SECRET]"
    row = _audits(athena, "storage.settings_changed")[0]
    assert row.actor != "" and SECRET not in str(row.detail) and "FAKEACCESSKEY01" not in str(row.detail)
    # Saving again with the keys left blank keeps them.
    again = c.put("/api/storage", json={"backend": "s3", "s3": s3.settings(access_key_id="", secret_access_key="")})
    assert again.status_code == 200 and athena.storage.settings().s3.secret_access_key == SECRET


def test_rotating_the_secret_key_re_encrypts_the_buckets_keys(athena, s3, tmp_path, monkeypatch, capsys):
    _use(athena, s3)
    config = tmp_path / "athena.yaml"
    config.write_text(f"organization_id: test\ndata_dir: {tmp_path}\n")
    monkeypatch.setenv("ATHENA_SECRET_KEY", "n" * 40 + "," + "k" * 40)
    cli.main(["--config", str(config), "secret-key", "--rotate"])
    monkeypatch.setenv("ATHENA_SECRET_KEY", "n" * 40)
    fresh = Athena(make_config(tmp_path), client=FakeClient([]))
    assert fresh.storage.settings().s3.secret_access_key == SECRET


def test_only_admins_reach_storage_settings(athena):
    app = create_app(athena, run_loop=False)
    for role, name, want in (("admin", "ada", 200), ("lead", "leo", 403), ("engineer", "erin", 403), ("viewer", "vic", 403)):
        _person(athena, role, name)
        c = _client(app, name)
        assert c.get("/settings/storage").status_code == want and c.get("/api/storage").status_code == want
        assert ("/settings/storage" in c.get("/settings").text) is (want == 200), role
        if want == 403:
            assert c.put("/api/storage", json={"backend": "local"}).status_code == 403
            assert c.post("/api/storage/test", json={}).status_code == 403


def test_storage_cannot_be_changed_from_configuration():
    from athena.config import YAML_ONLY

    assert "storage" in YAML_ONLY


def test_the_page_saves_tests_and_keeps_what_was_typed(athena, s3):
    _person(athena, "admin", "ada")
    c = _client(create_app(athena, run_loop=False), "ada")
    page = c.get("/settings/storage").text
    assert "This server" in page and "In use" in page
    token = page.split('name="token" value="')[1].split('"')[0]
    form = {"token": token, "backend": "s3", "identity": "keys", **s3.settings()}
    tested = c.post("/settings/storage/test", data=form)
    assert tested.status_code == 200 and "It works" in tested.text and athena.storage.settings().backend == "local"
    bad = c.post("/settings/storage", data={**form, "bucket": "missing-bucket"})
    assert bad.status_code == 400 and "bucket doesn&#39;t exist" in bad.text.replace("&#x27;", "&#39;") and 'value="missing-bucket"' in bad.text
    assert SECRET not in bad.text
    assert c.post("/settings/storage", data={**form, "token": "wrong"}).status_code in (400, 403)
    saved = c.post("/settings/storage", data=form, follow_redirects=True)
    assert "Saved." in saved.text and athena.storage.settings().backend == "s3"


async def test_the_bucket_cannot_change_under_files_that_are_still_in_it(athena, s3):
    s3.buckets["second"] = {}
    _use(athena, s3)
    await _upload(athena)
    with pytest.raises(StorageError, match="still in the current bucket"):
        _use(athena, s3, bucket="second")
    with pytest.raises(StorageError, match="still in the bucket"):
        athena.storage.forget(by="ada")
    athena.storage.save({"backend": "local"}, by="ada")  # back to this server: the old file still opens from the bucket
    entry = await _upload(athena, name="new.md", data=b"# New\n\nHere.")
    assert athena.storage.original(entry.id).backend == "local" and athena.storage.counts() == {"local": 1, "s3": 1}
    assert athena.storage.read(_files(athena)[0]) == DOC


async def test_the_bucket_stays_known_when_its_credentials_cannot_be_read(athena, s3):
    s3.buckets["second"] = {}
    _use(athena, s3)
    await _upload(athena)
    athena.storage._box = lambda: SecretBox(["z" * 40])  # another server key
    with pytest.raises(StorageError, match="can't be read"):
        athena.storage.settings()
    with pytest.raises(StorageError, match="still in the current bucket"):
        _use(athena, s3, bucket="second")
    athena.storage.save({"backend": "local"}, by="ada")
    assert athena.storage.settings().s3.bucket == "athena-data"  # the file in it isn't forgotten
    _use(athena, s3)  # the same bucket, with both keys typed again
    assert athena.storage.read(_files(athena)[0]) == DOC


def test_storage_from_athena_yaml_is_used_until_the_page_saves_something(tmp_path, monkeypatch, s3):
    athena = _athena(tmp_path, monkeypatch, storage=StorageConfig(backend="s3", s3=S3Config(**s3.settings())))
    assert athena.storage.backend().name == "s3" and athena.storage.source() == "athena.yaml"
    assert SECRET not in str(athena.storage.public())
    _person(athena, "admin", "ada")
    c = _client(create_app(athena, run_loop=False), "ada")
    for path in ("/settings/storage", "/settings/config", "/settings/config?view=raw", "/api/config", "/api/health"):
        assert SECRET not in c.get(path).text, path
    athena.storage.save({"backend": "local"}, by="ada")
    assert athena.storage.backend().name == "local"


# ----- moving files ----------------------------------------------------------------------------------------------------


async def test_files_move_to_the_bucket_and_back(athena, s3, tmp_path):
    entry = await _upload(athena)
    key = athena.storage.original(entry.id).key
    _use(athena, s3)
    assert athena.storage.migrate("s3", by="cli") == {"moved": 1, "failed": 0}
    assert athena.storage.original(entry.id).backend == "s3" and s3.objects[f"athena/{key}"] == DOC
    assert (tmp_path / "storage" / key).exists()  # the old copy stays until --remove-source
    assert athena.storage.migrate("s3") == {"moved": 0, "failed": 0}
    assert athena.storage.migrate("local", remove_source=True) == {"moved": 1, "failed": 0}
    assert athena.storage.read(athena.storage.original(entry.id)) == DOC and s3.objects == {}
    assert len(_audits(athena, "storage.migrated")) == 3


async def test_a_damaged_file_is_not_moved(athena, s3, tmp_path):
    entry = await _upload(athena)
    _use(athena, s3)
    (tmp_path / "storage" / athena.storage.original(entry.id).key).write_bytes(b"rotten")
    said: list[str] = []
    assert athena.storage.migrate("s3", remove_source=True, say=said.append) == {"moved": 0, "failed": 1}
    assert "damaged" in said[0] and s3.objects == {} and athena.storage.original(entry.id).backend == "local"


async def test_the_migrate_command_says_what_it_moved(athena, tmp_path, s3, monkeypatch, capsys):
    await _upload(athena)
    _use(athena, s3)
    config = tmp_path / "athena.yaml"
    config.write_text(f"organization_id: test\ndata_dir: {tmp_path}\ndiagnostics_allow_private_targets: true\n")
    cli.main(["--config", str(config), "storage", "migrate", "--to", "s3"])
    assert "Moved 1 file to s3" in capsys.readouterr().out
    cli.main(["--config", str(config), "storage", "test"])
    assert "works" in capsys.readouterr().out
    s3.down = True
    with pytest.raises(SystemExit, match="failed"):
        cli.main(["--config", str(config), "storage", "test"])


# ----- health ----------------------------------------------------------------------------------------------------------


def test_health_shows_where_files_go_and_whether_it_answers(tmp_path, monkeypatch, s3):
    athena = _athena(tmp_path, monkeypatch, features={"setup_ui": True})
    _person(athena, "lead", "leo")
    c = _client(create_app(athena, run_loop=False), "leo")
    assert "File storage" in c.get("/settings/health").text
    _use(athena, s3)
    s3.down = True
    assert athena.storage.check()["ok"] is False
    page = c.get("/settings/health").text
    assert "not reachable" in page and "athena-data" not in page and s3.endpoint not in page


def test_the_tick_checks_a_bucket_once_an_hour(athena, s3):
    _use(athena, s3)
    athena.db.kv_set("storage", "check", None)
    athena.db.kv_set("storage", "swept", None)
    athena.storage.tick()
    athena.storage._checking.join(10)
    assert athena.storage.last_check()["ok"]
    before = len(s3.requests)
    athena.storage.tick()
    assert len(s3.requests) == before


def test_without_the_s3_client_a_local_install_works_and_a_bucket_says_what_to_install(athena, s3, monkeypatch):
    monkeypatch.setattr(storage.importlib.util, "find_spec", lambda name: None)
    assert athena.storage.test()["backend"] == "local"
    with pytest.raises(StorageError, match="S3 client"):
        _use(athena, s3)
    assert Path(athena.storage.local.root).name == "storage"
