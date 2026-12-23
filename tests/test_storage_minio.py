"""The same storage round trips against a real S3 server. CI's `s3` job starts MinIO and sets ATHENA_TEST_S3_ENDPOINT,
ATHENA_TEST_S3_KEY and ATHENA_TEST_S3_SECRET; without them these tests are skipped (test_storage.py uses a fake)."""

from __future__ import annotations

import io
import json
import os
import uuid

import pytest

from athena.config import S3Config
from athena.runtime import Athena
from athena.storage import S3Storage, StorageError

from conftest import FakeClient, make_config

ENDPOINT = os.environ.get("ATHENA_TEST_S3_ENDPOINT", "")
pytestmark = pytest.mark.skipif(not ENDPOINT, reason="no S3 server (ATHENA_TEST_S3_ENDPOINT)")


@pytest.fixture
def bucket():
    name = f"athena-test-{uuid.uuid4().hex[:10]}"
    values = {"endpoint": ENDPOINT, "region": "us-east-1", "bucket": name, "prefix": "athena/",
              "access_key_id": os.environ.get("ATHENA_TEST_S3_KEY", ""), "secret_access_key": os.environ.get("ATHENA_TEST_S3_SECRET", "")}
    store = S3Storage(S3Config(**values), allow_private=True)
    store.client.make_bucket(bucket_name=name)
    yield values, store


def _athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    return Athena(make_config(tmp_path, products=["Klasio"], diagnostics_allow_private_targets=True), client=FakeClient([]))


def test_put_get_list_delete_and_a_signed_link(bucket):
    import urllib3

    _, store = bucket
    assert store.check()["versioning"] is False
    big = os.urandom(11_000_000)  # sent in parts
    store.put("test/originals/a", io.BytesIO(big), len(big))
    assert b"".join(store.get("test/originals/a")) == big and [f.size for f in store.list("test")] == [len(big)]
    signed = store.signed_url("test/originals/a", filename="a.pdf")
    answer = urllib3.request("GET", signed)
    assert answer.data == big and answer.headers["content-disposition"].startswith("attachment")
    assert urllib3.request("GET", signed.split("?")[0]).status == 403
    store.delete("test/originals/a")
    assert store.list() == []


def test_a_bucket_anyone_can_read_is_refused(bucket):
    values, store = bucket
    store.client.set_bucket_policy(bucket_name=values["bucket"], policy=json.dumps({"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Principal": {"AWS": ["*"]}, "Action": ["s3:GetObject"], "Resource": [f"arn:aws:s3:::{values['bucket']}/*"]}]}))
    with pytest.raises(StorageError, match="public"):
        S3Storage(S3Config(**values), allow_private=True).check()


@pytest.mark.parametrize("over, says", [({"secret_access_key": "wrong-secret-0000"}, "secret key is wrong"),
                                        ({"access_key_id": "NOBODY"}, "doesn't know this access key"), ({"bucket": "no-such-bucket-here"}, "doesn't exist")])
def test_wrong_settings_say_what_is_wrong(bucket, over, says):
    values, _ = bucket
    with pytest.raises(StorageError, match=says):
        S3Storage(S3Config(**{**values, **over}), allow_private=True).check()


async def test_an_upload_lives_in_the_bucket_and_moves_both_ways(bucket, tmp_path, monkeypatch):
    values, store = bucket
    athena = _athena(tmp_path, monkeypatch)
    athena.storage.save({"backend": "s3", "s3": values}, by="ada")
    entry = await athena.sources.import_upload(athena.products.find("Klasio").id, "a.md", b"# A\n\nText.", actor="ada")
    kept = athena.storage.original(entry.id)
    assert kept.backend == "s3" and athena.storage.read(kept) == b"# A\n\nText." and [f.key for f in store.list()] == [kept.key]
    assert athena.storage.migrate("local", remove_source=True) == {"moved": 1, "failed": 0} and store.list() == []
    assert athena.storage.migrate("s3") == {"moved": 1, "failed": 0}
    assert athena.storage.read(athena.storage.original(entry.id)) == b"# A\n\nText."
