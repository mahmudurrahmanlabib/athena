"""The proxy every browser context goes through: pages, redirects, subresources, WebSockets, iframes and popups alike.

Each context gets its own listener on 127.0.0.1 with its own policy. Chromium never looks up a name or opens a direct
connection itself; the proxy does, after netguard has checked the address it then connects to."""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from dataclasses import replace
from urllib.parse import urlsplit

from .netguard import Policy, Refused, allowed_site, clean_host, resolve

MAX_HEAD = 64 * 1024
IDLE = 60.0
HOP = {"connection", "proxy-connection", "proxy-authorization", "keep-alive", "te", "trailer", "upgrade", "transfer-encoding"}
OWN_PORTS: set[int] = set()  # the API's port and every open listener: never a target, even with private addresses on


class PolicyProxy:
    """One listener for one browser context. `policy=None` refuses everything (for the browser's own background traffic)."""

    def __init__(self, policy: Policy | None, *, max_bytes: int, max_connections: int = 100):
        self.tls_only = False
        self.policy, self.max_bytes, self.max_connections = policy, max_bytes, max_connections
        self.bytes = 0
        self.over = False
        self.blocked: deque[dict[str, str]] = deque(maxlen=50)
        self.port = 0
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._to: dict[asyncio.Task[None], str] = {}  # each connection and the site it goes to

    async def start(self) -> PolicyProxy:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=MAX_HEAD)
        self.port = self._server.sockets[0].getsockname()[1]
        OWN_PORTS.add(self.port)
        return self

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def reset(self) -> None:
        """A new page: its size is counted from zero."""
        self.bytes, self.over = 0, False

    def confine(self, domains: tuple[str, ...], *, tls_only: bool = False) -> None:
        """From now on nothing on this page reaches any site but these: not a script, a redirect, a WebSocket or a worker, and
        connections already open to other sites are cut. `tls_only`: nor over plain http, where anyone on the way could read it.
        It only ever narrows, and lasts as long as the page."""
        self.tls_only = self.tls_only or tls_only
        if self.policy is None or domains in self.policy.domains:
            return
        self.policy = replace(self.policy, domains=(*self.policy.domains, domains))
        for task, host in list(self._to.items()):
            if not allowed_site(host, self.policy):
                task.cancel()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        OWN_PORTS.discard(self.port)

    def _block(self, target: str, reason: str) -> None:
        self.blocked.append({"target": target[:300], "reason": reason})

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            if len(self._tasks) > self.max_connections:
                return
            await self._serve(reader, writer)
        except (TimeoutError, OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            self._tasks.discard(task)
            self._to.pop(task, None)
            with contextlib.suppress(Exception):
                writer.close()

    @staticmethod
    async def _head(reader: asyncio.StreamReader) -> tuple[str, list[tuple[str, str]]]:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), IDLE)
        first, *lines = raw.decode("latin-1")[:-4].split("\r\n")
        headers = []
        for line in lines:
            name, sep, value = line.partition(":")
            if not sep or not name or name != name.strip() or "\n" in line or "\r" in line:
                raise ValueError("bad header")
            headers.append((name, value.strip()))
        return first, headers

    async def _refuse(self, writer: asyncio.StreamWriter, target: str, reason: str, status: str = "403 Forbidden") -> None:
        self._block(target, reason)
        body = b"Blocked by Athena's browser service."
        writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                     "Connection: close\r\n\r\n".encode() + body)
        await writer.drain()

    async def _connect(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self.policy is None:
            raise Refused("the browser's own traffic is off")
        if self.over:
            raise Refused("the page is larger than the limit")
        last: Exception | None = None
        for address in (await resolve(host, port, self.policy, OWN_PORTS))[:4]:
            try:  # an address, never a name: what was checked is what is connected to
                return await asyncio.wait_for(asyncio.open_connection(address, port, limit=MAX_HEAD), 10)
            except (TimeoutError, OSError) as e:
                last = e
        raise ConnectionError(f"{host} didn't answer") from last

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        first, headers = await self._head(reader)
        method, target, version = first.split(" ")
        if not version.startswith("HTTP/1."):
            raise ValueError("bad request")
        if method == "CONNECT":
            host, _, port = target.rpartition(":")
            path = ""
            where = target
        else:
            parts = urlsplit(target)
            if parts.scheme != "http" or not parts.hostname:
                return await self._refuse(writer, target, "only http and https addresses can be opened")
            host, port = parts.hostname, str(parts.port or 80)
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            where = f"{host}:{port}"
            if self.tls_only:
                return await self._refuse(writer, where, "no plain http after a stored password was typed")
        if not port.isdigit():
            raise ValueError("bad port")
        if task := asyncio.current_task():
            with contextlib.suppress(Refused):  # `resolve` refuses such a name below
                self._to[task] = clean_host(host)
        try:
            up_reader, up_writer = await self._connect(host, int(port))
        except Refused as e:
            return await self._refuse(writer, where, str(e))
        except OSError as e:
            return await self._refuse(writer, where, str(e), "502 Bad Gateway")
        try:
            if method == "CONNECT":  # https and every WebSocket: the bytes pass through as they are
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                if self.tls_only:  # a tunnel can carry plain text too: only one that starts as TLS goes on
                    start = await asyncio.wait_for(reader.read(65536), IDLE)
                    if start[:1] != b"\x16":
                        return self._block(where, "nothing but https after a stored password was typed")
                    if self._too_much(len(start)):
                        return
                    up_writer.write(start)
                    await up_writer.drain()
                await self._both(reader, writer, up_reader, up_writer)
            else:
                await self._forward(method, path, parts.netloc, headers, reader, writer, up_reader, up_writer)
        finally:
            with contextlib.suppress(Exception):
                up_writer.close()

    async def _forward(self, method: str, path: str, netloc: str, headers: list[tuple[str, str]], reader: asyncio.StreamReader,
                       writer: asyncio.StreamWriter, up_reader: asyncio.StreamReader, up_writer: asyncio.StreamWriter) -> None:
        """One plain http request and its answer, then the connection closes. Chromium shares proxy connections between
        sites, so keeping one open would let a site answer the next site's request."""
        names = {n.lower(): v for n, v in headers}
        if "transfer-encoding" in names:
            return await self._refuse(writer, netloc, "an upload of unknown size", "411 Length Required")
        length = int(names.get("content-length") or 0)
        sent = [f"{n}: {v}" for n, v in headers if n.lower() not in HOP and n.lower() != "host"]
        host = netloc.rpartition("@")[2]  # never a user name or password from the address
        up_writer.write("\r\n".join([f"{method} {path} HTTP/1.1", f"Host: {host}", *sent, "Connection: close", "", ""]).encode("latin-1"))

        async def upload() -> None:
            left = length
            while left > 0 and (chunk := await asyncio.wait_for(reader.read(min(left, 65536)), IDLE)):
                left -= len(chunk)
                if self._too_much(len(chunk)):
                    up_writer.close()  # the site won't get the rest, so don't wait for its answer
                    return
                up_writer.write(chunk)
                await up_writer.drain()

        uploading = asyncio.create_task(upload())
        try:
            while True:
                first, answer = await self._head(up_reader)
                status = first.split(" ")[1]
                if not status.startswith("1"):
                    break
                if status == "101":
                    raise ValueError("no upgrades here")
            kept = [f"{n}: {v}" for n, v in answer if n.lower() not in HOP or n.lower() == "transfer-encoding"]
            writer.write("\r\n".join([first, *kept, "Connection: close", "", ""]).encode("latin-1"))
            await self._copy(up_reader, writer)
        finally:
            uploading.cancel()
            await asyncio.gather(uploading, return_exceptions=True)

    def _too_much(self, more: int) -> bool:
        """Count what a page loads and sends. Past the limit, nothing else goes through until the next page."""
        self.bytes += more
        if self.bytes > self.max_bytes and not self.over:
            self.over = True
            self._block("page", "the page is larger than the limit")
        return self.over

    async def _copy(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, idle: float = IDLE) -> None:
        while chunk := await asyncio.wait_for(reader.read(65536), idle):
            if self._too_much(len(chunk)):
                return
            writer.write(chunk)
            await writer.drain()

    async def _both(self, a: asyncio.StreamReader, a_out: asyncio.StreamWriter, b: asyncio.StreamReader, b_out: asyncio.StreamWriter) -> None:
        # Quiet WebSockets are normal, so a tunnel may be idle for longer; it ends with its context at the latest.
        tasks = [asyncio.create_task(self._copy(a, b_out, 600)), asyncio.create_task(self._copy(b, a_out, 600))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
