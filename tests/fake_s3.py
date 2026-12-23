"""A tiny S3-compatible server for tests, on 127.0.0.1. Enough of the protocol for athena/storage.py: put (also in
parts), get, delete, list, versioning. It checks that requests are signed, not that the signature is right; CI runs the
same round trips against MinIO (test_storage_minio.py)."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

NS = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'


class FakeS3:
    def __init__(self) -> None:
        self.buckets: dict[str, dict[str, bytes]] = {"athena-data": {}}
        self.public = False  # answers strangers, like a bucket with public access on
        self.strangers = 403  # what a request without credentials gets
        self.no_sse = False  # refuses the SSE-S3 header, like some providers
        self.full = False  # refuses writes
        self.down = False  # refuses everything
        self.redirect = ""  # sends everybody to this address
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.parts: dict[str, dict[int, bytes]] = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def answer(self, status: int, body: bytes = b"", **headers: str) -> None:
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k.replace("_", "-"), v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def refuse(self, status: int, code: str) -> None:
                self.answer(status, f"<Error><Code>{code}</Code><Message>no</Message></Error>".encode(), Content_Type="application/xml")

            def handle_any(self) -> None:
                url = urlsplit(self.path)
                q = parse_qs(url.query, keep_blank_values=True)
                bucket, _, key = unquote(url.path).lstrip("/").partition("/")
                body = self.body()
                fake.requests.append((self.command, self.path, dict(self.headers)))
                if fake.redirect:
                    return self.answer(307, Location=fake.redirect + self.path)
                if fake.down:
                    return self.refuse(403, "AccessDenied")
                signed = "Authorization" in self.headers or "X-Amz-Signature" in q
                if not signed and not fake.public:
                    return self.refuse(fake.strangers, "AccessDenied")
                if "location" in q:
                    return self.answer(200, f"<LocationConstraint {NS}></LocationConstraint>".encode(), Content_Type="application/xml")
                store = fake.buckets.get(bucket)
                if store is None:
                    return self.refuse(404, "NoSuchBucket")
                if self.command in ("PUT", "POST") and fake.full:
                    return self.refuse(507, "QuotaExceeded")
                if self.command in ("PUT", "POST") and fake.no_sse and "x-amz-server-side-encryption" in {k.lower() for k in self.headers}:
                    return self.refuse(501, "NotImplemented")
                if self.command == "POST" and "uploads" in q:
                    fake.parts["up1"] = {}
                    return self.answer(200, f"<InitiateMultipartUploadResult {NS}><Bucket>{bucket}</Bucket><Key>{escape(key)}</Key>"
                                            "<UploadId>up1</UploadId></InitiateMultipartUploadResult>".encode())
                if self.command == "PUT" and "uploadId" in q:
                    fake.parts["up1"][int(q["partNumber"][0])] = body
                    return self.answer(200, ETag=f'"{hashlib.md5(body).hexdigest()}"')
                if self.command == "POST" and "uploadId" in q:
                    parts = fake.parts.pop("up1")
                    store[key] = b"".join(parts[n] for n in sorted(parts))
                    return self.answer(200, f"<CompleteMultipartUploadResult {NS}><Bucket>{bucket}</Bucket><Key>{escape(key)}</Key>"
                                            '<ETag>"x"</ETag></CompleteMultipartUploadResult>'.encode())
                if self.command == "PUT":
                    store[key] = body
                    return self.answer(200, ETag=f'"{hashlib.md5(body).hexdigest()}"')
                if self.command == "DELETE":
                    store.pop(key, None)
                    return self.answer(204)
                if "versioning" in q:
                    return self.answer(200, f"<VersioningConfiguration {NS}><Status>Enabled</Status></VersioningConfiguration>".encode())
                if not key:
                    prefix = q.get("prefix", [""])[0]
                    rows = "".join(f"<Contents><Key>{escape(k)}</Key><LastModified>2026-12-01T00:00:00.000Z</LastModified><ETag>&quot;x&quot;</ETag>"
                                   f"<Size>{len(v)}</Size><StorageClass>STANDARD</StorageClass></Contents>"
                                   for k, v in sorted(store.items()) if k.startswith(prefix))
                    return self.answer(200, f"<ListBucketResult {NS}><Name>{bucket}</Name><Prefix>{escape(prefix)}</Prefix><IsTruncated>false"
                                            f"</IsTruncated>{rows}</ListBucketResult>".encode(), Content_Type="application/xml")
                if key not in store:
                    return self.refuse(404, "NoSuchKey")
                self.answer(200, store[key], ETag='"x"', Last_Modified="Tue, 01 Dec 2026 00:00:00 GMT")

            def body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"

    @property
    def objects(self) -> dict[str, bytes]:
        return self.buckets["athena-data"]

    def settings(self, **over: str) -> dict[str, str]:
        return {"endpoint": self.endpoint, "region": "us-east-1", "bucket": "athena-data", "prefix": "athena/",
                "access_key_id": "FAKEACCESSKEY01", "secret_access_key": "fake-secret-for-tests-0001", **over}


@contextmanager
def running() -> Iterator[FakeS3]:
    fake = FakeS3()
    threading.Thread(target=fake.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    try:
        yield fake
    finally:
        fake.server.shutdown()
        fake.server.server_close()
