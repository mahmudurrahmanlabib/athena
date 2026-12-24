"""Where advisories come from: OSV, GitHub Security Advisories, NVD, RSS/Atom advisory feeds, and repo manifests."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from ..connectors.feeds import parse_feed
from .advisories import GHSA_ECOSYSTEMS, Advisory, from_ghsa, from_nvd, from_osv
from .stack import MANIFEST_NAMES, PLATFORM, StackItem

log = logging.getLogger("athena.techwatch")

OSV_API = "https://api.osv.dev/v1"
GITHUB_API = "https://api.github.com"
NVD_API = "https://services.nvd.nist.gov/rest/json/cves/2.0"
OSV_ECOSYSTEMS = ("npm", "Packagist", "PyPI", "Go", "RubyGems", "crates.io", "Maven", "NuGet")
NVD_MAX_DAYS = 120  # the NVD API refuses longer lastMod windows
GHSA_CHUNK = 40
MAX_PAGES = 5


class SourceError(RuntimeError):
    pass


class Sources:
    """HTTP clients for each advisory source. One instance per run; the httpx client is the caller's."""

    def __init__(self, http: httpx.AsyncClient, *, github_token: str | None = None, nvd_api_key: str | None = None):
        self.http = http
        self.github_token = github_token
        self.nvd_api_key = nvd_api_key
        self._osv_cache: dict[str, Advisory] = {}

    # ----- OSV ----------------------------------------------------------------------

    async def osv(self, items: list[StackItem], *, known: set[str]) -> list[Advisory]:
        """Advisories OSV says affect these exact versions. Records already seen (`known` ids) aren't fetched again."""
        queries = [i for i in items if i.ecosystem in OSV_ECOSYSTEMS and i.version]
        ids: list[str] = []
        for start in range(0, len(queries), 500):
            chunk = queries[start:start + 500]
            body = {"queries": [{"package": {"ecosystem": i.ecosystem, "name": i.name}, "version": i.version} for i in chunk]}
            r = await self.http.post(f"{OSV_API}/querybatch", json=body)
            _check(r, "OSV")
            for result in r.json().get("results") or []:
                ids += [v["id"] for v in result.get("vulns") or [] if v.get("id")]
        out = []
        for vid in dict.fromkeys(ids):
            if vid in known:
                continue
            if vid not in self._osv_cache:
                r = await self.http.get(f"{OSV_API}/vulns/{vid}")
                _check(r, "OSV")
                self._osv_cache[vid] = from_osv(r.json())
            out.append(self._osv_cache[vid])
        return out

    # ----- GitHub Security Advisories ---------------------------------------------------

    async def ghsa(self, items: list[StackItem], *, known: set[str]) -> list[Advisory]:
        by_eco: dict[str, list[str]] = {}
        for i in items:
            if i.ecosystem in GHSA_ECOSYSTEMS and i.version:
                by_eco.setdefault(GHSA_ECOSYSTEMS[i.ecosystem], []).append(f"{i.name}@{i.version}")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        out: dict[str, Advisory] = {}
        for eco, affects in by_eco.items():
            for start in range(0, len(affects), GHSA_CHUNK):
                url: str | None = f"{GITHUB_API}/advisories"
                params: dict[str, Any] | None = {"ecosystem": eco, "affects": ",".join(affects[start:start + GHSA_CHUNK]),
                                                 "per_page": 100}
                for _ in range(MAX_PAGES):
                    if url is None:
                        break
                    r = await self.http.get(url, params=params, headers=headers)
                    _check(r, "GitHub advisories")
                    for g in r.json():
                        if g.get("ghsa_id") and g["ghsa_id"] not in known:
                            out[g["ghsa_id"]] = from_ghsa(g)
                    url, params = _next_link(r.headers.get("link")), None
        return list(out.values())

    # ----- NVD ----------------------------------------------------------------------

    async def nvd(self, items: list[StackItem], *, since: datetime, until: datetime, known: set[str]) -> list[Advisory]:
        """CVEs NVD changed in the window for each item with a CPE. The version check happens in code afterwards."""
        since = max(since, until - timedelta(days=NVD_MAX_DAYS))
        headers = {"apiKey": self.nvd_api_key} if self.nvd_api_key else {}
        out: dict[str, Advisory] = {}
        for cpe in dict.fromkeys(i.cpe for i in items if i.cpe):
            params = {"virtualMatchString": cpe, "lastModStartDate": _nvd_time(since), "lastModEndDate": _nvd_time(until)}
            r = await self.http.get(NVD_API, params=params, headers=headers)
            _check(r, "NVD")
            for entry in r.json().get("vulnerabilities") or []:
                adv = from_nvd(entry)
                if adv.id not in known:
                    out[adv.id] = adv
        return list(out.values())

    # ----- advisory feeds (RSS / Atom) --------------------------------------------------------

    async def feeds(self, feeds: list[dict[str, Any]], items: list[StackItem], *, known: set[str]) -> list[tuple[Advisory, StackItem]]:
        """Free-text feed entries that name a package in the stack. Code can't read their version ranges, so each
        one goes to a case for review."""
        patterns = [(i, _name_pattern(i)) for i in items]
        patterns = [(i, p) for i, p in patterns if p is not None]
        hits: list[tuple[Advisory, StackItem]] = []
        for feed in feeds:
            r = await self.http.get(feed["url"], follow_redirects=True)
            _check(r, f"feed {feed['url']}")
            for entry in parse_feed(r.text):
                fid = entry["id"] or entry["url"]
                if not fid or f"feed:{fid}" in known:
                    continue
                text = f"{entry['title']}\n{entry['body']}"
                for item, pattern in patterns:
                    if pattern.search(text):
                        hits.append((Advisory(source="feed", id=f"feed:{fid}", title=entry["title"][:300] or fid,
                                              details=entry["body"][:4000], url=entry["url"]), item))
                        break
        return hits


# ----- repo manifests through GitHub ---------------------------------------------------

def manifest_path(path: str) -> str | None:
    """A manifest's path inside its repository, or None when it could lead somewhere else (another repository, another request)."""
    clean = path.strip().lstrip("/")
    return clean if clean and not re.search(r"[%?#\\\x00-\x1f]", clean) and not {".", ".."} & set(clean.split("/")) else None


async def fetch_manifests(http: httpx.AsyncClient, repo: str, *, token: str | None, paths: list[str] | None = None,
                          ref: str | None = None) -> dict[str, str]:
    """Raw text of each manifest the repo has (root-level ones by default). Missing files are skipped."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or {".", ".."} & set(repo.split("/")):
        raise SourceError(f"'{repo}' is not an owner/repo name")
    headers = {"Accept": "application/vnd.github.raw+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    files: dict[str, str] = {}
    for path in paths or list(MANIFEST_NAMES):
        clean = manifest_path(path)
        if clean is None:
            continue
        r = await http.get(f"{GITHUB_API}/repos/{repo}/contents/{quote(clean)}", params={"ref": ref} if ref else None, headers=headers)
        if r.status_code == 404:
            continue
        _check(r, f"GitHub {repo}/{clean}")
        files[clean] = r.text
    return files


def _check(r: httpx.Response, what: str) -> None:
    if r.status_code >= 400:
        raise SourceError(f"{what} answered HTTP {r.status_code}: {r.text[:200]}")


def _next_link(link: str | None) -> str | None:
    for part in (link or "").split(","):
        m = re.search(r'<([^>]+)>;\s*rel="next"', part)
        if m:
            return m.group(1)
    return None


def _nvd_time(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000")


def _name_pattern(item: StackItem) -> re.Pattern[str] | None:
    """A whole-word match on the package's own name. Short or generic names would match everything, so they're skipped."""
    names = {item.name}
    if "/" in item.name:  # vendor/package, @scope/package
        names.add(item.name.rsplit("/", 1)[1])
    names = {n for n in names if len(n) >= 4 and n.lower() not in _GENERIC}
    if item.ecosystem == PLATFORM and item.name.lower() in ("php", "go", "node", "python"):
        return None  # every feed entry mentions these
    if not names:
        return None
    alts = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<![\w/-])(?:{alts})(?![\w-])", re.I)


_GENERIC = {"core", "utils", "util", "common", "test", "tests", "http", "json", "yaml", "plugin", "admin", "client", "server"}
