"""Where Athena keeps files: this server's data folder (the default), or an S3-compatible bucket.

One small interface (`Storage`: put, get, list, delete, signed_url) with two backends, `LocalStorage` and `S3Storage`.
`StorageService` chooses between them from Settings → Storage (kept in the database, credentials encrypted) or, when
nobody saved anything there, from `storage:` in athena.yaml. It also looks after the original files of knowledge uploads.

What always holds
- Athena makes every key (`<organization>/originals/<random>`); an uploaded name is only a label in the database.
- Objects are private. Before the first write to a bucket, Athena stores a tiny probe and asks for it with no
  credentials: a bucket that hands it over is refused.
- Endpoints are https. Plain http, and private or link-local addresses, need `diagnostics_allow_private_targets`; the
  address is checked on the connection itself, so a name that changes its answer doesn't get through.
- `secret.key` and the SQLite files never go to a bucket (backups.py leaves them out too).

The S3 client is optional (`pip install ".[s3]"` in Athena's folder; the Docker image has it): a
local-only install never imports it.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import ipaddress
import json
import logging
import os
import re
import socket
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.parse import quote, urlsplit

from sqlalchemy import func, select

from .config import Config, S3Config, StorageConfig
from .db import Database, Knowledge, now
from .db_backups import Backup
from .db_storage import StoredFile
from .redact import forget_known, remember
from .secretbox import SecretBox, SecretBoxError, mask

if TYPE_CHECKING:
    from minio import Minio

log = logging.getLogger("athena.storage")

CHUNK = 256 * 1024
MAX_SIGNED_SECONDS = 300
CHECK_EVERY = timedelta(hours=1)  # how often a bucket is checked while Athena runs
UNATTACHED_FOR = timedelta(days=1)  # an upload whose reading never finished is cleaned up after this
NS = "storage"
BACKENDS = {"local": "This server", "s3": "S3-compatible bucket"}
NO_CLIENT = 'the S3 client isn\'t installed: run pip install ".[s3]" in Athena\'s folder (the Docker image has it)'
_KEY = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*(?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)*")
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_NO_SSE = {"NotImplemented", "InvalidArgument", "InvalidRequest", "KMSNotConfigured", "XMinioKMSNotConfigured",
           "InvalidEncryptionAlgorithmError"}  # how providers without SSE-S3 refuse its header


class StorageError(Exception):
    """A file that couldn't be stored or read, in words for a person (never a credential)."""


class MissingFile(StorageError):
    pass


@dataclass(frozen=True)
class Stored:
    key: str
    size: int
    modified: datetime | None = None


def check_key(key: str) -> str:
    """Only keys shaped like the ones Athena makes: no absolute paths, no `..`, no dot files."""
    if len(key) > 300 or not _KEY.fullmatch(key):
        raise StorageError("that is not one of Athena's storage keys")
    return key


def org_folder(org_id: str) -> str:
    """The organization's folder in every backend. An id with other characters keeps a readable part and a hash."""
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", org_id):
        return org_id
    readable = re.sub(r"[^A-Za-z0-9_-]+", "-", org_id).strip("-")[:40] or "org"
    return f"{readable}-{hashlib.sha256(org_id.encode()).hexdigest()[:12]}"


def attachment(filename: str) -> dict[str, str]:
    """Headers that make a browser save a file under its name, never open or guess at it."""
    plain = re.sub(r"[^A-Za-z0-9._ -]", "_", filename) or "file"
    return {"Content-Disposition": f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(filename, safe='')}",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
            "Content-Security-Policy": "default-src 'none'; sandbox"}


def sha256_of(chunks: Iterator[bytes]) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    for chunk in chunks:
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


# ----- backends --------------------------------------------------------------------------------------------------------


class Storage:
    """The one interface every caller uses."""

    name = ""

    def put(self, key: str, data: BinaryIO, size: int, content_type: str = "application/octet-stream") -> None:
        raise NotImplementedError

    def get(self, key: str) -> Iterator[bytes]:
        raise NotImplementedError

    def list(self, prefix: str = "") -> list[Stored]:
        raise NotImplementedError

    def delete(self, key: str) -> None:
        """Deleting a file that is already gone is fine."""
        raise NotImplementedError

    def signed_url(self, key: str, seconds: int = MAX_SIGNED_SECONDS, filename: str = "") -> str | None:
        """A link that opens one file for at most five minutes, or None when the backend has none (local files are
        streamed by Athena). It is a credential: never log it or show it to the model."""
        raise NotImplementedError

    def check(self) -> dict[str, Any]:
        """Write, read back and delete a tiny file. Raises StorageError; returns what an Admin may want to know."""
        raise NotImplementedError


class LocalStorage(Storage):
    name = "local"

    def __init__(self, root: Path):
        self.root = root.expanduser().resolve()

    def path(self, key: str) -> Path:
        found = (self.root / check_key(key)).resolve()  # resolved, so a link planted in the folder can't lead out of it
        if not found.is_relative_to(self.root) or found == self.root:
            raise StorageError("that file is outside the storage folder")
        return found

    def put(self, key: str, data: BinaryIO, size: int, content_type: str = "application/octet-stream") -> None:
        target = self.path(key)
        partial = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.partial")
        try:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                written = 0
                while chunk := data.read(CHUNK):
                    out.write(chunk)
                    written += len(chunk)
                out.flush()
                os.fsync(out.fileno())
            if written != size:
                raise StorageError("the file changed while it was being stored")
            partial.replace(target)
        except OSError as e:
            raise StorageError(f"couldn't write to the storage folder: {e.strerror or type(e).__name__}") from e
        finally:
            partial.unlink(missing_ok=True)

    def get(self, key: str) -> Iterator[bytes]:
        try:
            f = self.path(key).open("rb")  # opened now, so a missing file is an error here and not mid-download
        except FileNotFoundError:
            raise MissingFile("the file isn't in the storage folder any more") from None
        except OSError as e:
            raise StorageError(f"couldn't read the storage folder: {e.strerror or type(e).__name__}") from e

        def chunks() -> Iterator[bytes]:
            with f:
                while chunk := f.read(CHUNK):
                    yield chunk

        return chunks()

    def list(self, prefix: str = "") -> list[Stored]:
        folder = self.path(prefix.rstrip("/")) if prefix else self.root
        out = []

        def failed(e: OSError) -> None:
            if not isinstance(e, FileNotFoundError):  # an empty answer would read as "the files are gone"
                raise StorageError(f"couldn't read the storage folder: {e.strerror or type(e).__name__}") from e

        for here, folders, files in os.walk(folder, onerror=failed):
            folders[:] = [d for d in folders if not d.startswith(".")]  # work in progress
            for path in (Path(here) / name for name in files if not name.startswith(".")):
                try:
                    if path.is_file() and not path.is_symlink():
                        stat = path.stat()
                        out.append(Stored(path.relative_to(self.root).as_posix(), stat.st_size, datetime.fromtimestamp(stat.st_mtime)))
                except FileNotFoundError:  # deleted a moment ago
                    continue
        return sorted(out, key=lambda f: f.key)

    def delete(self, key: str) -> None:
        try:
            self.path(key).unlink(missing_ok=True)
        except OSError as e:
            raise StorageError(f"couldn't delete from the storage folder: {e.strerror or type(e).__name__}") from e

    def signed_url(self, key: str, seconds: int = MAX_SIGNED_SECONDS, filename: str = "") -> str | None:
        return None

    def check(self) -> dict[str, Any]:
        key = f"probe/{uuid.uuid4().hex}"
        self.put(key, io.BytesIO(b"athena"), 6)
        try:
            if b"".join(self.get(key)) != b"athena":
                raise StorageError("the storage folder gave back something else than was written")
        finally:
            self.delete(key)
        return {"encryption": "", "versioning": False}


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


def _http_client(allow_private: bool) -> Any:
    """urllib3 with short timeouts that never follows a redirect (it could lead to plain http or another server, with the
    temporary token in the headers). Unless private addresses are allowed, it looks the name up itself and connects only to
    the public addresses it found, so there is no gap between checking an address and using it."""
    import certifi
    import urllib3
    from urllib3.connection import HTTPConnection, HTTPSConnection
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
    from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError

    def guarded(base: type) -> type:
        class Guarded(base):  # type: ignore[misc, valid-type]
            def _new_conn(self) -> socket.socket:
                name = self._dns_host
                try:
                    found = list(dict.fromkeys(str(i[4][0]) for i in socket.getaddrinfo(name.strip("[]"), self.port, type=socket.SOCK_STREAM)))
                except OSError as e:
                    raise NameResolutionError(name, self, e) from e  # type: ignore[arg-type]
                if not all(_is_public(a) for a in found):
                    raise PermissionError("private address")
                try:
                    for n, address in enumerate(found):
                        self._dns_host = address
                        try:
                            return super()._new_conn()
                        except (NewConnectionError, ConnectTimeoutError):
                            if n == len(found) - 1:
                                raise
                    raise PermissionError("no address")  # getaddrinfo never answers with an empty list
                finally:
                    self._dns_host = name  # the certificate is checked against the name

        return Guarded

    pool = urllib3.PoolManager(timeout=urllib3.Timeout(connect=5, read=60), maxsize=8, cert_reqs="CERT_REQUIRED",
                               ca_certs=os.environ.get("SSL_CERT_FILE") or certifi.where(),
                               retries=urllib3.Retry(total=2, redirect=False, backoff_factor=0.3, status_forcelist=[500, 502, 503, 504]))
    if not allow_private:
        http = type("GuardedHTTPPool", (HTTPConnectionPool,), {"ConnectionCls": guarded(HTTPConnection)})
        https = type("GuardedHTTPSPool", (HTTPSConnectionPool,), {"ConnectionCls": guarded(HTTPSConnection)})
        pool.pool_classes_by_scheme = {"http": http, "https": https}
    return pool


def _s3_problem(error: Exception) -> str:
    """An S3 or network error in a sentence that says what to fix."""
    from minio.error import S3Error

    if isinstance(error, S3Error):
        words = {
            "NoSuchBucket": "the bucket doesn't exist, or it is in another region",
            "AccessDenied": "the credentials may not do this: they need to read, write, list and delete objects in the bucket",
            "InvalidAccessKeyId": "the provider doesn't know this access key",
            "SignatureDoesNotMatch": "the secret key is wrong (or a proxy changed the request)",
            "AuthorizationHeaderMalformed": "the region is wrong for this bucket",
            "PermanentRedirect": "the bucket is in another region",
            "RequestTimeTooSkewed": "this server's clock is wrong",
            "ExpiredToken": "the server's temporary credentials have expired",
        }
        return words.get(error.code or "", f"the storage provider refused: {error.code}")
    text = f"{type(error).__name__}: {error}"
    if "private address" in text:
        return "that address is private, and diagnostics_allow_private_targets is off"
    if "169.254." in text or "credentials" in text.lower():
        return "this server has no identity of its own (IAM role) for the bucket: enter an access key"
    if "CERTIFICATE_VERIFY_FAILED" in text or "SSLError" in text:
        return "the endpoint's certificate isn't trusted"
    if "NameResolutionError" in text or "getaddrinfo" in text:
        return "the endpoint's name doesn't resolve"
    if "Timeout" in text or "timed out" in text:
        return "the endpoint didn't answer in time"
    return f"the endpoint can't be reached ({type(error).__name__})"


class S3Storage(Storage):
    name = "s3"

    def __init__(self, cfg: S3Config, *, allow_private: bool = False):
        if importlib.util.find_spec("minio") is None:
            raise StorageError(NO_CLIENT)
        self.cfg = cfg
        self.allow_private = allow_private
        self.prefix = cfg.prefix.strip("/") + "/" if cfg.prefix.strip("/") else ""
        self._plain = False  # the provider has no SSE-S3 header (it encrypts on its own terms)
        self._private: bool | None = None  # whether the bucket was seen to refuse strangers
        self.client = self._client()

    def _client(self) -> Minio:
        from minio import Minio
        from minio.credentials import ChainedProvider, EnvAWSProvider, IamAwsProvider, StaticProvider

        url = urlsplit(self.cfg.endpoint or "https://s3.amazonaws.com")
        if self.cfg.access_key_id and self.cfg.secret_access_key:
            who: Any = StaticProvider(self.cfg.access_key_id, self.cfg.secret_access_key)
        else:  # the server's own identity: AWS_* variables, then a web identity, ECS, EKS or EC2 role
            import urllib3

            quick = urllib3.PoolManager(timeout=urllib3.Timeout(connect=2, read=5), retries=urllib3.Retry(total=1, backoff_factor=0.2))
            who = ChainedProvider([EnvAWSProvider(), IamAwsProvider(http_client=quick)])
        return Minio(endpoint=url.netloc, secure=url.scheme != "http", region=self.cfg.region or None, credentials=who,
                     http_client=_http_client(self.allow_private))

    def _name(self, key: str) -> str:
        return self.prefix + check_key(key)

    def _call(self, run: Callable[[], Any]) -> Any:
        from minio.error import MinioException, S3Error
        from urllib3.exceptions import HTTPError

        try:
            return run()
        except S3Error as e:
            if e.code in ("NoSuchKey", "NoSuchObject"):
                raise MissingFile("the file isn't in the bucket any more") from None
            raise StorageError(_s3_problem(e)) from e
        except (MinioException, HTTPError, OSError, ValueError) as e:
            raise StorageError(_s3_problem(e)) from e

    def _sse(self) -> Any:
        from minio.sse import SseKMS, SseS3

        if self.cfg.encryption == "sse-kms":
            return SseKMS(self.cfg.kms_key_id, {})
        return None if self._plain else SseS3()

    def put(self, key: str, data: BinaryIO, size: int, content_type: str = "application/octet-stream") -> None:
        if self._private is None:
            self._probe()
        self._put(self._name(key), data, size, content_type)

    def _put(self, name: str, data: BinaryIO, size: int, content_type: str) -> None:
        from minio.error import S3Error

        def send() -> None:
            self.client.put_object(bucket_name=self.cfg.bucket, object_name=name, data=data, length=size,
                                   content_type=content_type, sse=self._sse())

        start = data.tell()
        try:
            send()
        except S3Error as e:
            # "auto" asks for encryption at rest and goes on without the header where a provider doesn't have it.
            if self.cfg.encryption != "auto" or self._plain or e.code not in _NO_SSE:
                raise StorageError(_s3_problem(e)) from e
            self._plain = True
            data.seek(start)
            self._call(send)
        except StorageError:
            raise
        except Exception as e:  # noqa: BLE001 - the network, or a file that ended early
            raise StorageError(_s3_problem(e)) from e

    def get(self, key: str) -> Iterator[bytes]:
        name = self._name(key)
        answer = self._call(lambda: self.client.get_object(bucket_name=self.cfg.bucket, object_name=name))

        def chunks() -> Iterator[bytes]:
            from urllib3.exceptions import HTTPError

            try:
                yield from answer.stream(CHUNK)
            except (HTTPError, OSError) as e:
                raise StorageError(_s3_problem(e)) from e
            finally:
                answer.close()
                answer.release_conn()

        return chunks()

    def list(self, prefix: str = "") -> list[Stored]:
        start = self.prefix + (check_key(prefix.rstrip("/")) + "/" if prefix else "")

        def read() -> list[Stored]:
            found = self.client.list_objects(bucket_name=self.cfg.bucket, prefix=start, recursive=True)
            return [Stored(o.object_name[len(self.prefix):], o.size or 0,
                           o.last_modified.replace(tzinfo=None) if o.last_modified else None)
                    for o in found if o.object_name and not o.is_dir]

        return self._call(read)

    def delete(self, key: str) -> None:
        name = self._name(key)
        self._call(lambda: self.client.remove_object(bucket_name=self.cfg.bucket, object_name=name))

    def signed_url(self, key: str, seconds: int = MAX_SIGNED_SECONDS, filename: str = "") -> str | None:
        name = self._name(key)
        headers = {"response-content-disposition": attachment(filename)["Content-Disposition"]} if filename else None
        return self._call(lambda: self.client.presigned_get_object(
            bucket_name=self.cfg.bucket, object_name=name, expires=timedelta(seconds=max(1, min(seconds, MAX_SIGNED_SECONDS))),
            response_headers=headers))

    def versioning(self) -> bool:
        """Whether the bucket keeps earlier versions. Providers without the question count as no."""
        try:
            return self._call(lambda: self.client.get_bucket_versioning(bucket_name=self.cfg.bucket)).status == "Enabled"
        except StorageError:
            return False

    def _probe(self) -> None:
        """A tiny object goes in, comes back, and must not be readable without credentials. Raises StorageError."""
        name = f"{self.prefix}probe/{uuid.uuid4().hex}"
        self._put(name, io.BytesIO(b"athena"), 6, "text/plain")
        try:
            answer = self._call(lambda: self.client.get_object(bucket_name=self.cfg.bucket, object_name=name))
            try:
                if answer.data != b"athena":
                    raise StorageError("the bucket gave back something else than was written")
            finally:
                answer.release_conn()
            signed = self._call(lambda: self.client.presigned_get_object(bucket_name=self.cfg.bucket, object_name=name,
                                                                          expires=timedelta(seconds=60)))
            stranger = self._call(lambda: _http_client(self.allow_private).request("GET", signed.split("?", 1)[0], redirect=False))
            if stranger.status == 200:
                raise StorageError("this bucket is public: anyone can read what is in it. Turn public access off, then try again")
            if stranger.status not in (400, 401, 403, 404):  # a redirect may lead to a public copy, and a busy server says nothing
                raise StorageError(f"the bucket didn't clearly refuse a request without credentials (it answered {stranger.status}), so "
                                   "it may be public")
        finally:
            self._call(lambda: self.client.remove_object(bucket_name=self.cfg.bucket, object_name=name))
        self._private = True

    def check(self) -> dict[str, Any]:
        self._probe()
        self.list("probe")
        words = {"sse-kms": "SSE-KMS"}.get(self.cfg.encryption, "the provider's own" if self._plain else "SSE-S3")
        return {"encryption": words, "versioning": self.versioning()}


def clean_s3(values: dict[str, Any], *, allow_private: bool = False) -> S3Config:
    """Bucket settings as a person typed them, checked. Raises StorageError with what to change."""
    v = {k: str(values.get(k) or "").strip() for k in S3Config.model_fields}
    v["encryption"] = v["encryption"] or "auto"
    if v["encryption"] not in ("auto", "sse-kms"):
        raise StorageError("encryption is auto or sse-kms")
    if not _BUCKET.fullmatch(v["bucket"]):
        raise StorageError("enter the bucket's name: lower-case letters, digits, dots and hyphens")
    if v["prefix"]:
        v["prefix"] = check_key(v["prefix"].strip("/")) + "/"
    if v["region"] and not re.fullmatch(r"[A-Za-z0-9-]{1,40}", v["region"]):
        raise StorageError("that doesn't look like a region (for example eu-central-1, or auto)")
    if bool(v["access_key_id"]) != bool(v["secret_access_key"]):
        raise StorageError("enter both the access key ID and the secret access key, or neither")
    if v["encryption"] == "sse-kms" and not v["kms_key_id"]:
        raise StorageError("SSE-KMS needs the key's ID")
    if v["endpoint"]:
        url = urlsplit(v["endpoint"] if "://" in v["endpoint"] else f"https://{v['endpoint']}")
        try:
            port = url.port
        except ValueError:
            raise StorageError("the endpoint's port isn't a number") from None
        if url.scheme not in ("https", "http") or not url.hostname or url.username or url.password or url.query or url.fragment \
                or url.path.strip("/"):
            raise StorageError("the endpoint is only an address, like https://s3.example.com (the bucket goes in its own field)")
        if url.scheme == "http" and not allow_private:
            raise StorageError("the endpoint must start with https:// (http only works for a private address, with "
                               "diagnostics_allow_private_targets on)")
        if url.scheme == "http" and any(_is_public(a) for a in _addresses(url.hostname)):
            raise StorageError("http is only for a private address: this one is public, so use https://")
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        v["endpoint"] = f"{url.scheme}://{host}" + (f":{port}" if port else "")
    return S3Config(**v)


def _addresses(host: str) -> list[str]:
    try:
        return [str(i[4][0]) for i in socket.getaddrinfo(host, None)]
    except OSError:
        raise StorageError("the endpoint's name doesn't resolve") from None


# ----- the service -----------------------------------------------------------------------------------------------------


class StorageService:
    """Which storage is in use, and the originals kept in it. Works without a running Athena (the command line)."""

    def __init__(self, db: Database, config: Config, box: Callable[[], SecretBox]):
        self.db, self.config, self._box = db, config, box
        self.org_id = config.organization_id
        self.local = LocalStorage(Path(config.data_dir) / "storage")
        self._s3: tuple[str, S3Storage] | None = None
        self._lock = threading.Lock()
        self._checking: threading.Thread | None = None

    # settings

    def settings(self) -> StorageConfig:
        """What is in force: Settings → Storage when an Admin saved it, else athena.yaml's `storage:`."""
        saved = self.db.kv_get(NS, "settings")
        if not saved:
            remember(self.config.storage.s3.secret_access_key)
            return self.config.storage
        try:
            keys = self._box().decrypt_json(saved.get("credentials"))
        except SecretBoxError as e:
            raise StorageError(f"the bucket's saved credentials can't be read: {e}") from None
        remember(keys.get("secret_access_key"))
        return StorageConfig(backend=saved["backend"], s3=S3Config(**{**(saved.get("s3") or {}), **keys}))

    def _known(self) -> StorageConfig:
        """The settings, or all but the credentials when those can't be read (another server key): both keys must be typed
        again, but which bucket holds the files is still known."""
        try:
            return self.settings()
        except StorageError:
            saved = self.db.kv_get(NS, "settings") or {}
            return StorageConfig(backend=saved.get("backend", "local"), s3=S3Config(**(saved.get("s3") or {})))

    def source(self) -> str:
        return "console" if self.db.kv_get(NS, "settings") else "athena.yaml"

    def public(self) -> dict[str, Any]:
        """The settings with credentials masked, for the page and the API."""
        try:
            cfg, problem = self.settings(), ""
        except StorageError as e:
            cfg, problem = self._known(), str(e)
        s3 = cfg.s3.model_dump()
        for k in ("access_key_id", "secret_access_key"):
            s3[k] = mask(s3[k])
        return {"backend": cfg.backend, "s3": s3, "source": self.source(), "problem": problem,
                "identity": "keys" if s3["access_key_id"] or problem else "server"}

    def propose(self, values: dict[str, Any]) -> StorageConfig:
        """Settings from the form or the API. A blank (or still masked) key keeps the saved one; `identity: server`
        drops both keys and uses the server's own role."""
        backend = str(values.get("backend") or "local")
        if backend not in BACKENDS:
            raise StorageError("storage is local or s3")
        current = self._known()
        s3 = dict(values.get("s3") or {})
        if backend == "local" and not str(s3.get("bucket") or "").strip():
            return StorageConfig(backend="local", s3=current.s3)  # still known, so files left in the bucket can be read
        for k in ("access_key_id", "secret_access_key"):
            typed = str(s3.get(k) or "").strip()
            s3[k] = "" if values.get("identity") == "server" else getattr(current.s3, k) if not typed or "•" in typed else typed
        return StorageConfig(backend=backend, s3=clean_s3(s3, allow_private=self.config.diagnostics_allow_private_targets))

    def save(self, values: dict[str, Any], *, by: str, moved: bool = False) -> StorageConfig:
        """Save the settings. A bucket is only saved after a round trip to it worked. Changing the bucket while files are
        still in the old one is refused, unless the person says they moved them (`moved`)."""
        cfg = self.propose(values)
        old = self._known()
        place = ("endpoint", "bucket", "prefix")
        if any(getattr(old.s3, k) != getattr(cfg.s3, k) for k in place) and (n := self.in_bucket()) and not moved:
            raise StorageError(f"{n} file{'s are' if n != 1 else ' is'} still in the current bucket. Bring them home first with "
                               "`athena storage migrate --to local`, or tick that you copied them yourself")
        if cfg.backend == "s3":
            self.test(cfg)
        keys = {k: getattr(cfg.s3, k) for k in ("access_key_id", "secret_access_key") if getattr(cfg.s3, k)}
        remember(cfg.s3.secret_access_key)
        public = cfg.s3.model_dump(exclude={"access_key_id", "secret_access_key"})
        self.db.kv_set(NS, "settings", {"backend": cfg.backend, "s3": public, "credentials": self._box().encrypt_json(keys) if keys else None,
                                        "by": by, "at": now().isoformat() + "Z"})
        self.db.audit(self.org_id, by, "storage.settings_changed", backend=cfg.backend, bucket=cfg.s3.bucket, endpoint=cfg.s3.endpoint,
                      prefix=cfg.s3.prefix, credentials="keys" if keys else "server identity", moved=moved)
        self._record(cfg.backend, True, "")
        return cfg

    def forget(self, *, by: str) -> None:
        """Back to what athena.yaml says."""
        if self.in_bucket() and not self.config.storage.s3.bucket:
            raise StorageError("files are still in the bucket these settings name. Bring them home first with "
                               "`athena storage migrate --to local`")
        self.db.kv_set(NS, "settings", None)
        self.db.audit(self.org_id, by, "storage.settings_changed", backend=self.config.storage.backend, source="athena.yaml")

    def rotate_key(self) -> int:
        """Re-encrypt the bucket's credentials with the first key in ATHENA_SECRET_KEY."""
        saved = self.db.kv_get(NS, "settings")
        if not saved or not saved.get("credentials"):
            return 0
        self.db.kv_set(NS, "settings", {**saved, "credentials": self._box().rotate(saved["credentials"])})
        return 1

    # backends

    def backend(self, name: str | None = None) -> Storage:
        """The storage in use, or the one a file says it is in."""
        cfg = self.settings() if name != "local" else None
        name = name or (cfg.backend if cfg else "local")
        if name == "local" or cfg is None:
            return self.local
        return self.open_s3(cfg.s3)

    def open_s3(self, s3: S3Config) -> S3Storage:
        if not s3.bucket:
            raise StorageError("no bucket is set up in Settings → Storage")
        s3 = clean_s3(s3.model_dump(), allow_private=self.config.diagnostics_allow_private_targets)
        mark = hashlib.sha256(json.dumps(s3.model_dump(), sort_keys=True).encode()).hexdigest()
        with self._lock:  # one client per settings: it keeps its connections, and remembers the bucket is private
            if self._s3 is None or self._s3[0] != mark:
                self._s3 = (mark, S3Storage(s3, allow_private=self.config.diagnostics_allow_private_targets))
            return self._s3[1]

    def test(self, cfg: StorageConfig | None = None) -> dict[str, Any]:
        """Settings → Storage → Test connection: write, read back, make sure strangers can't, delete."""
        cfg = cfg or self.settings()
        started = time.monotonic()
        store: Storage = self.open_s3(cfg.s3) if cfg.backend == "s3" else self.local
        return {"backend": cfg.backend, **store.check(), "ms": round((time.monotonic() - started) * 1000)}

    # health

    def _record(self, backend: str, ok: bool, detail: str) -> dict[str, Any]:
        row = {"ok": ok, "backend": backend, "detail": forget_known(detail)[:300], "at": now().isoformat() + "Z"}
        self.db.kv_set(NS, "check", row)
        return row

    def check(self) -> dict[str, Any]:
        """Whether the storage in use answers, kept for the Health page. Never raises."""
        try:
            backend = self.settings().backend
        except StorageError as e:
            return self._record("s3", False, str(e))
        try:
            self.backend().check()
        except StorageError as e:
            return self._record(backend, False, str(e))
        return self._record(backend, True, "")

    def last_check(self) -> dict[str, Any] | None:
        return self.db.kv_get(NS, "check")

    def tick(self) -> None:
        """Once an hour, whether the bucket still answers; once a day, files nobody points at any more go. On its own
        thread: a dead endpoint must not hold the loop."""
        if self._checking and self._checking.is_alive():
            return
        saved, last, today = self.db.kv_get(NS, "settings") or {}, self.last_check(), now().date().isoformat()
        remote = (saved.get("backend") or self.config.storage.backend) == "s3"
        check = remote and not (last and last["backend"] == "s3"
                                and now() - datetime.fromisoformat(last["at"].rstrip("Z")) < CHECK_EVERY)
        sweep = self.db.kv_get(NS, "swept") != today
        if not check and not sweep:
            return

        def work() -> None:
            try:
                if check:
                    self.check()
                if sweep:
                    self.db.kv_set(NS, "swept", today)
                    self.sweep()
            except Exception:  # noqa: BLE001 - housekeeping: the next hour tries again
                log.exception("the storage check failed")

        if not self._bucket_known():
            return work()  # only this server's folder: quick, and nothing to wait for
        self._checking = threading.Thread(target=work, name="athena-storage-check", daemon=True)
        self._checking.start()

    # originals

    def counts(self) -> dict[str, int]:
        """How many originals are in each place."""
        with self.db.session() as s:
            rows = s.execute(select(StoredFile.backend, func.count()).where(StoredFile.org_id == self.org_id)
                             .group_by(StoredFile.backend)).all()
        return {"local": 0, "s3": 0, **{b: n for b, n in rows}}

    def in_bucket(self) -> int:
        """Everything Athena still needs from the bucket: originals and backups."""
        with self.db.session() as s:
            backups = s.scalar(select(func.count()).select_from(Backup).where(
                Backup.org_id == self.org_id, Backup.destination == "s3", Backup.status == "ok")) or 0
        return self.counts()["s3"] + backups

    def keep(self, filename: str, data: bytes, *, content_type: str, by: str) -> StoredFile:
        """Store an uploaded file. attach() then ties it to the entry made from it, or discard() drops it."""
        store = self.backend()
        key = f"{org_folder(self.org_id)}/originals/{uuid.uuid4().hex}"
        store.put(key, io.BytesIO(data), len(data), content_type)
        row = StoredFile(org_id=self.org_id, backend=store.name, key=key, filename=filename[:300], content_type=content_type, size=len(data),
                         sha256=hashlib.sha256(data).hexdigest(), created_by=by[:100])
        with self.db.session() as s:
            s.add(row)
        return row

    def attach(self, file_id: str, knowledge_id: str) -> None:
        """This file is the entry's original now; the one before it goes."""
        with self.db.session() as s:
            old = list(s.scalars(select(StoredFile).where(StoredFile.knowledge_id == knowledge_id, StoredFile.org_id == self.org_id)))
            for f in old:
                f.knowledge_id = None  # if deleting it fails below, sweep() finds it
            row = s.get(StoredFile, file_id)
            if row is not None:
                row.knowledge_id = knowledge_id
        for f in old:
            if f.id != file_id:
                self.discard(f)

    def discard(self, f: StoredFile) -> bool:
        """Delete a file wherever a copy may be (`storage migrate` leaves the old one). When its own storage can't be
        reached the row stays, so sweep() tries again."""
        try:
            self.backend(f.backend).delete(f.key)
        except StorageError as e:
            log.warning("couldn't delete stored file %s: %s", f.id, e)
            return False
        other = "s3" if f.backend == "local" else "local"
        try:
            if other == "local" or self.settings().s3.bucket:
                self.backend(other).delete(f.key)
        except StorageError as e:
            log.info("no copy of %s deleted from %s: %s", f.id, other, e)
        with self.db.session() as s:
            row = s.get(StoredFile, f.id)
            if row is not None:
                s.delete(row)
        return True

    def original(self, knowledge_id: str) -> StoredFile | None:
        with self.db.session() as s:
            return s.scalars(select(StoredFile).where(StoredFile.knowledge_id == knowledge_id, StoredFile.org_id == self.org_id)
                             .order_by(StoredFile.created_at.desc())).first()

    def with_original(self, knowledge_ids: list[str]) -> set[str]:
        """Which of these entries have an original file to download."""
        if not knowledge_ids:
            return set()
        with self.db.session() as s:
            return set(s.scalars(select(StoredFile.knowledge_id).where(StoredFile.org_id == self.org_id,
                                                                       StoredFile.knowledge_id.in_(knowledge_ids))))

    def read(self, f: StoredFile) -> bytes:
        """An original, checked against the checksum taken when it was uploaded."""
        data = b"".join(self.backend(f.backend).get(f.key))
        if hashlib.sha256(data).hexdigest() != f.sha256:
            raise StorageError("the stored file is damaged: it isn't what was uploaded")
        return data

    def sweep(self) -> int:
        """Delete originals whose knowledge entry is gone (a deleted customer's), and uploads that never became one."""
        with self.db.session() as s:
            gone = list(s.scalars(select(StoredFile).outerjoin(Knowledge, Knowledge.id == StoredFile.knowledge_id).where(
                StoredFile.org_id == self.org_id, Knowledge.id.is_(None),
                StoredFile.knowledge_id.is_not(None) | (StoredFile.created_at < now() - UNATTACHED_FOR))))
        return sum(self.discard(f) for f in gone)

    def _bucket_known(self) -> bool:
        saved = self.db.kv_get(NS, "settings")
        return bool(((saved or {}).get("s3") or {}).get("bucket") if saved else self.config.storage.s3.bucket)

    def sweep_soon(self) -> None:
        """sweep() after deleting data: at once with only local files, else at the next tick, off the web request (a
        bucket that doesn't answer must not hold the console)."""
        if self._bucket_known():
            self.db.kv_set(NS, "swept", None)
        else:
            self.sweep()

    def migrate(self, to: str, *, by: str = "cli", remove_source: bool = False, say: Callable[[str], None] = lambda _: None) -> dict[str, int]:
        """Copy every original to the other storage. Each copy is read back and must match the checksum taken at upload
        before Athena uses it. The old copies stay unless `remove_source`."""
        if to not in BACKENDS:
            raise StorageError("migrate to local or s3")
        target = self.backend(to)
        with self.db.session() as s:
            rows = list(s.scalars(select(StoredFile).where(StoredFile.org_id == self.org_id, StoredFile.backend != to)))
        done = failed = 0
        for f in rows:
            try:
                copy_checked(self.backend(f.backend), target, f.key, f.sha256, f.content_type)
            except StorageError as e:
                failed += 1
                say(f"{f.id}: {e}")
                continue
            source = f.backend
            with self.db.session() as s:
                row = s.get(StoredFile, f.id)
                if row is None:  # deleted meanwhile: the copy goes too
                    delete_or_say(target, f.key, f.id, say)
                    continue
                row.backend = to
            done += 1
            if remove_source:
                delete_or_say(self.backend(source), f.key, f.id, say)
        self.db.audit(self.org_id, by, "storage.migrated", to=to, files=done, failed=failed, removed_source=remove_source)
        return {"moved": done, "failed": failed}


def delete_or_say(store: Storage, key: str, what: str, say: Callable[[str], None]) -> None:
    """Delete a copy nobody needs any more. One that can't be deleted must not stop the files after it."""
    try:
        store.delete(key)
    except StorageError as e:
        say(f"{what}: the copy that isn't used any more is still in {BACKENDS[store.name]}: {e}")


def copy_checked(source: Storage, target: Storage, key: str, sha256: str, content_type: str = "application/octet-stream", *,
                 to_key: str = "") -> None:
    """Copy one file and read the copy back. Both reads must match the checksum, or the copy is removed again. `to_key`
    when the file is called something else over there."""
    to_key = to_key or key
    with tempfile.TemporaryFile() as held:
        digest, size = hashlib.sha256(), 0
        for chunk in source.get(key):
            held.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        if digest.hexdigest() != sha256:
            raise StorageError("the stored file is damaged, so it wasn't copied")
        held.seek(0)
        target.put(to_key, held, size, content_type)  # type: ignore[arg-type]
    if sha256_of(target.get(to_key))[0] != sha256:
        target.delete(to_key)
        raise StorageError("the copy didn't match, so it wasn't used")
