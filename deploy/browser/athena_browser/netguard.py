"""Which addresses and sites the browser may reach. The proxy asks here for every connection it makes.

The rule matches Athena's own (`_guard_host` in src/athena/tools.py) and is stricter where a browser needs it: any
address that isn't public is refused, and so are IPv6 addresses that carry a private IPv4 one inside."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
HOST = re.compile(r"^[a-z0-9_]([a-z0-9_.-]{0,251}[a-z0-9_])?$")


class Refused(Exception):
    """This address or site is off limits. The text is shown to the AI and to people."""


@dataclass(frozen=True)
class Policy:
    """What one browser context may reach, fixed when it opens. Each list in `domains` must allow the host."""

    allow_private: bool = False
    domains: tuple[tuple[str, ...], ...] = ()

    @classmethod
    def of(cls, raw: object) -> Policy:
        data = raw if isinstance(raw, dict) else {}
        lists = tuple(tuple(str(d).strip().lower().rstrip(".") for d in group if str(d).strip()) for group in data.get("domains") or [])
        return cls(allow_private=data.get("allow_private") is True, domains=tuple(g for g in lists if g))


def embedded(ip: IPAddress) -> list[IPAddress]:
    """The address itself and any IPv4 address inside it (mapped, 6to4, Teredo, NAT64, IPv4-compatible)."""
    out: list[IPAddress] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return [ip.ipv4_mapped]
        if ip.sixtofour:
            out.append(ip.sixtofour)
        if ip.teredo:
            out.extend(ip.teredo)
        if any(ip in net for net in NAT64) or (int(ip) >> 32 == 0 and int(ip) > 1):
            out.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return out


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    return all(a.is_global and not (a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_multicast
                                    or a.is_unspecified) for a in embedded(ip))


def is_this_machine(address: str) -> bool:
    """Whether the address is one of this container's own: only then can a socket be bound to it."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.bind((address, 0))
        return True
    except OSError:
        return False


def clean_host(host: str) -> str:
    host = (host or "").strip().lower().strip("[]").rstrip(".")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if not HOST.match(host):
        raise Refused("that isn't a valid host name")
    return host


def allowed_site(host: str, policy: Policy) -> bool:
    """`example.com` allows that host only; `*.example.com` allows its subdomains."""
    def match(pattern: str) -> bool:
        return host.endswith(pattern[1:]) if pattern.startswith("*.") else host == pattern

    return all(any(match(p) for p in group) for group in policy.domains)


def check_url(url: str) -> str:
    """The host of an address the browser may open. Only http and https; everything else is refused."""
    url = (url or "").strip()
    if len(url) > 4000 or re.search(r"[\x00-\x20\x7f\\]", url):
        raise Refused("that isn't a valid web address")
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port
    except ValueError as e:
        raise Refused("that isn't a valid web address") from e
    if parts.scheme.lower() not in ("http", "https"):
        raise Refused("only http and https addresses can be opened")
    if not host:
        raise Refused("that isn't a valid web address")
    if parts.username is not None or parts.password is not None:
        raise Refused("an address with a user name or password in it can't be opened")
    return host


async def lookup(host: str, port: int) -> list[str]:
    infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), 8)
    return list(dict.fromkeys(str(i[4][0]) for i in infos))


async def resolve(host: str, port: int, policy: Policy, own_ports: set[int]) -> list[str]:
    """Look the host up once and return its addresses, all of them checked. The caller connects to one of these and never
    looks the name up again, so a name that changes its answer afterwards (DNS rebinding) changes nothing."""
    host = clean_host(host)
    if not allowed_site(host, policy):
        raise Refused(f"{host} is not on the list of allowed sites")
    if not 0 < port < 65536:
        raise Refused("that port isn't valid")
    try:
        addresses = await lookup(host, port)
    except (TimeoutError, OSError, UnicodeError) as e:
        raise Refused(f"{host} has no address") from e
    if not addresses:
        raise Refused(f"{host} has no address")
    for address in addresses:
        if not policy.allow_private and not is_public(address):
            raise Refused(f"{host} is a private or internal address")
        if port in own_ports and is_this_machine(address):
            raise Refused(f"{host}:{port} is the browser service itself")
    return addresses
