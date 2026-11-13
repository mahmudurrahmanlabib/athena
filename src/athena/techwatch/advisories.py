"""Advisories from every source in one shape, and the in-code decision: does this one apply to us?"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from .stack import GO, NPM, PACKAGIST, PYPI, StackItem, normalize_name
from .versions import in_expression, in_nvd_bounds, in_osv_events

Severity = Literal["critical", "high", "medium", "low", "unknown"]
SEVERITY_TO_CASE = {"critical": "sev1", "high": "sev2", "medium": "sev3", "low": "sev4", "unknown": "sev3"}
_SEVERITY_WORDS = {"critical": "critical", "high": "high", "moderate": "medium", "medium": "medium", "low": "low"}

# GitHub's REST ecosystem names for OSV's.
GHSA_ECOSYSTEMS = {NPM: "npm", PACKAGIST: "composer", PYPI: "pip", GO: "go", "RubyGems": "rubygems",
                   "crates.io": "rust", "Maven": "maven", "NuGet": "nuget"}
_FROM_GHSA = {v: k for k, v in GHSA_ECOSYSTEMS.items()}


def severity_word(value: Any) -> Severity:
    return _SEVERITY_WORDS.get(str(value or "").strip().lower(), "unknown")  # type: ignore[return-value]


@dataclass
class Affected:
    """One package (or CPE) an advisory covers, and which of its versions."""

    ecosystem: str
    name: str
    expressions: list[str] = field(default_factory=list)  # GitHub: '>= 1.0, < 1.4.2'
    osv_ranges: list[list[dict[str, Any]]] = field(default_factory=list)  # OSV SEMVER/ECOSYSTEM events
    versions: list[str] = field(default_factory=list)  # explicitly listed affected versions
    nvd_matches: list[dict[str, Any]] = field(default_factory=list)  # NVD cpeMatch entries
    fixed: str | None = None
    cpe: str | None = None  # cpe:2.3:a:vendor:product, for NVD entries

    def describe(self) -> str:
        parts = list(self.expressions)
        for events in self.osv_ranges:
            bits = [f"{k} {v}" for e in events for k, v in e.items()]
            parts.append(", ".join(bits))
        for m in self.nvd_matches:
            bounds = [f"{k.removeprefix('version')} {m[k]}" for k in ("versionStartIncluding", "versionStartExcluding",
                                                                      "versionEndIncluding", "versionEndExcluding") if m.get(k)]
            parts.append(", ".join(bounds) or m.get("criteria", ""))
        if self.versions and not parts:
            parts.append("versions " + ", ".join(self.versions[:8]) + ("…" if len(self.versions) > 8 else ""))
        return "; ".join(p for p in parts if p) or "unspecified"

    def contains(self, version: str) -> bool | None:
        """True or False when the data decides it, None when it can't (no ranges, unreadable versions)."""
        answers: list[bool | None] = []
        if version in self.versions or version.lstrip("v") in self.versions:
            return True
        answers += [in_expression(version, e) for e in self.expressions]
        answers += [in_osv_events(version, r) for r in self.osv_ranges]
        answers += [in_nvd_bounds(version, m) for m in self.nvd_matches]
        if any(a is True for a in answers):
            return True
        if answers and all(a is False for a in answers):
            return False
        if self.versions and not answers:
            return False  # an explicit list of affected versions that doesn't name ours
        return None


@dataclass
class Advisory:
    source: str  # osv | ghsa | nvd | feed
    id: str  # the source's id
    title: str
    details: str = ""
    severity: Severity = "unknown"
    url: str = ""
    aliases: list[str] = field(default_factory=list)
    published: str | None = None
    modified: str | None = None
    affected: list[Affected] = field(default_factory=list)
    withdrawn: bool = False

    @property
    def canonical_id(self) -> str:
        """One id per vulnerability across sources: the CVE if there is one, else the GHSA id, else the source's."""
        ids = [self.id, *self.aliases]
        return next((i for i in ids if i.startswith("CVE-")), None) or next((i for i in ids if i.startswith("GHSA-")), None) or self.id


@dataclass
class Verdict:
    status: Literal["applies", "not_applicable", "needs_review"]
    reason: str
    affected: Affected | None = None


def classify(item: StackItem, adv: Advisory) -> Verdict:
    """Does `adv` affect this stack item? Decided from package identity and version ranges, never by a model."""
    if adv.withdrawn:
        return Verdict("not_applicable", f"{adv.canonical_id} was withdrawn by its publisher")
    matches = [a for a in adv.affected if _same_package(item, a)]
    if not matches:
        names = ", ".join(sorted({a.name for a in adv.affected})) or "no package"
        return Verdict("not_applicable", f"{adv.canonical_id} is about {names}, not {item.name}")
    if not item.version:
        return Verdict("needs_review", f"{item.name} has no declared version, so Athena can't check it against "
                                       f"{matches[0].describe()}", matches[0])
    undecided = None
    for a in matches:
        answer = a.contains(item.version)
        fix = f"; fixed in {a.fixed}" if a.fixed else ""
        if answer is True:
            return Verdict("applies", f"{item.label()} is inside the affected range {a.describe()}{fix}", a)
        if answer is None:
            undecided = a
    if undecided is not None:
        return Verdict("needs_review", f"Athena can't read the affected range ({undecided.describe()}) for "
                                       f"{item.label()}", undecided)
    return Verdict("not_applicable", f"{item.label()} is outside the affected range {matches[0].describe()}", matches[0])


def _same_package(item: StackItem, a: Affected) -> bool:
    if a.cpe:
        return bool(item.cpe) and item.cpe.lower() == a.cpe.lower()
    return item.ecosystem == a.ecosystem and normalize_name(item.ecosystem, item.name) == normalize_name(a.ecosystem, a.name)


# ----- parsers, one per source -------------------------------------------------------

def from_osv(v: dict[str, Any]) -> Advisory:
    """An OSV record (https://ossf.github.io/osv-schema/)."""
    affected = []
    for a in v.get("affected") or []:
        pkg = a.get("package") or {}
        eco = str(pkg.get("ecosystem") or "").split(":", 1)[0]  # "Debian:12" -> "Debian"
        ranges = [r.get("events") or [] for r in a.get("ranges") or [] if r.get("type") in ("SEMVER", "ECOSYSTEM")]
        fixed = next((str(e["fixed"]) for r in ranges for e in r if "fixed" in e), None)
        affected.append(Affected(ecosystem=eco, name=str(pkg.get("name") or ""), osv_ranges=ranges,
                                 versions=[str(x) for x in a.get("versions") or []], fixed=fixed))
    sev = severity_word((v.get("database_specific") or {}).get("severity"))
    refs = [r.get("url") for r in v.get("references") or [] if r.get("type") in ("ADVISORY", "WEB") and r.get("url")]
    return Advisory(source="osv", id=v["id"], title=v.get("summary") or v["id"], details=(v.get("details") or "")[:4000],
                    severity=sev, url=refs[0] if refs else f"https://osv.dev/vulnerability/{v['id']}",
                    aliases=list(v.get("aliases") or []), published=v.get("published"), modified=v.get("modified"),
                    affected=affected, withdrawn=bool(v.get("withdrawn")))


def from_ghsa(g: dict[str, Any]) -> Advisory:
    """A GitHub global security advisory (REST GET /advisories)."""
    affected = []
    for vuln in g.get("vulnerabilities") or []:
        pkg = vuln.get("package") or {}
        patched = vuln.get("first_patched_version")
        if isinstance(patched, dict):
            patched = patched.get("identifier")
        rng = vuln.get("vulnerable_version_range")
        affected.append(Affected(ecosystem=_FROM_GHSA.get(str(pkg.get("ecosystem") or "").lower(), str(pkg.get("ecosystem") or "")),
                                 name=str(pkg.get("name") or ""), expressions=[rng] if rng else [], fixed=patched or None))
    aliases = [x for x in [g.get("cve_id")] if x]
    aliases += [i.get("value") for i in g.get("identifiers") or [] if i.get("value") and i.get("value") != g.get("ghsa_id")]
    return Advisory(source="ghsa", id=g["ghsa_id"], title=g.get("summary") or g["ghsa_id"], details=(g.get("description") or "")[:4000],
                    severity=severity_word(g.get("severity")), url=g.get("html_url") or "", aliases=sorted(set(aliases)),
                    published=g.get("published_at"), modified=g.get("updated_at"), affected=affected,
                    withdrawn=bool(g.get("withdrawn_at")))


def from_nvd(item: dict[str, Any]) -> Advisory:
    """One entry of the NVD CVE API 2.0's `vulnerabilities` list."""
    cve = item.get("cve") or item
    desc = next((d["value"] for d in cve.get("descriptions") or [] if d.get("lang") == "en"), "")
    metrics = cve.get("metrics") or {}
    sev: Severity = "unknown"
    for key in ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
        if metrics.get(key):
            m = metrics[key][0]
            sev = severity_word((m.get("cvssData") or {}).get("baseSeverity") or m.get("baseSeverity"))
            break
    by_cpe: dict[str, Affected] = {}
    for conf in cve.get("configurations") or []:
        for node in conf.get("nodes") or []:
            for match in node.get("cpeMatch") or []:
                if not match.get("vulnerable"):
                    continue
                parts = str(match.get("criteria", "")).split(":")
                if len(parts) < 5:
                    continue
                cpe = ":".join(parts[:5])
                a = by_cpe.setdefault(cpe, Affected(ecosystem="platform", name=parts[4], cpe=cpe))
                a.nvd_matches.append(match)
                a.fixed = a.fixed or match.get("versionEndExcluding")
    return Advisory(source="nvd", id=cve["id"], title=(desc.split(". ")[0] or cve["id"])[:300], details=desc[:4000], severity=sev,
                    url=f"https://nvd.nist.gov/vuln/detail/{cve['id']}", published=cve.get("published"),
                    modified=cve.get("lastModified"), affected=list(by_cpe.values()),
                    withdrawn=str(cve.get("vulnStatus", "")).lower() == "rejected")
