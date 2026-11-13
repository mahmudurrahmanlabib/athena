"""Version comparison and affected-range checks, in code, for the version schemes advisories use.

One tolerant ordering covers semver (npm, Go, Composer), PEP 440 (PyPI) and WordPress-style versions well enough to
place a version inside or outside an affected range. When a version or range can't be read, the answer is None
("can't tell"), never a guess.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_RELEASE = re.compile(r"(\d+(?:\.\d+)*)(.*)")
_TOKENS = re.compile(r"[a-z]+|\d+")
# Pre-releases sort below the release they lead to; post-releases above it.
_PRE = {"dev": -5, "snapshot": -5, "alpha": -4, "a": -4, "beta": -3, "b": -3, "pre": -2, "preview": -2, "c": -1, "rc": -1}
_POST = {"post", "p", "patch", "pl", "r", "rev"}
_WIDTH = 6


class VersionError(ValueError):
    pass


def version_key(version: str) -> tuple[int, ...]:
    """A sortable key. Raises VersionError for things that aren't versions (dev-main, a commit hash, '*')."""
    s = str(version).strip().lower()
    s = s.lstrip("v=").split("+", 1)[0]  # build metadata never changes precedence
    if s.startswith("dev-"):
        raise VersionError(f"'{version}' is a branch, not a version")
    m = _RELEASE.match(s)
    if not m:
        raise VersionError(f"'{version}' is not a version")
    release = [int(x) for x in m.group(1).split(".")][:_WIDTH]
    release += [0] * (_WIDTH - len(release))
    rank, number = 0, 0
    tokens = _TOKENS.findall(m.group(2))
    if tokens:
        tag = tokens[0]
        if tag.isdigit():
            rank = 1  # 1.0.0-1: a packaging revision of 1.0.0
        elif tag in _PRE:
            rank = _PRE[tag]
        elif tag in _POST:
            rank = 1
        else:
            rank = -3  # semver: any other pre-release label still sorts below the release
        digits = [int(t) for t in tokens if t.isdigit()]
        number = digits[0] if digits else 0
    return (*release, rank, number)


def parse(version: str | None) -> tuple[int, ...] | None:
    if not version:
        return None
    try:
        return version_key(version)
    except VersionError:
        return None


def compare(a: str, b: str) -> int:
    ka, kb = version_key(a), version_key(b)
    return (ka > kb) - (ka < kb)


# ----- ranges -----------------------------------------------------------------------

_COMPARATOR = re.compile(r"^\s*(>=|<=|>|<|==|=|!=)?\s*v?([0-9][^\s,]*)\s*$")


def in_expression(version: str, expression: str) -> bool | None:
    """GitHub's vulnerable_version_range: '>= 1.0.0, < 1.0.5', '< 4.17.21', '= 2.1.0'. All parts must hold."""
    v = parse(version)
    if v is None or not expression or not expression.strip():
        return None
    for part in expression.split(","):
        m = _COMPARATOR.match(part)
        if not m:
            return None
        bound = parse(m.group(2))
        if bound is None:
            return None
        op = m.group(1) or "="
        ok = {">=": v >= bound, "<=": v <= bound, ">": v > bound, "<": v < bound,
              "==": v == bound, "=": v == bound, "!=": v != bound}[op]
        if not ok:
            return False
    return True


def in_osv_events(version: str, events: Iterable[dict[str, Any]]) -> bool | None:
    """An OSV SEMVER/ECOSYSTEM range: introduced, fixed and last_affected events, in any order."""
    v = parse(version)
    if v is None:
        return None
    marks: list[tuple[tuple[int, ...], int, str]] = []
    for event in events:
        for kind, order in (("introduced", 0), ("fixed", 1), ("last_affected", 2), ("limit", 3)):
            if kind not in event:
                continue
            raw = str(event[kind])
            key = (0,) * (_WIDTH + 2) if kind == "introduced" and raw == "0" else parse(raw)
            if key is None:
                return None
            marks.append((key, order, kind))
    if not marks:
        return None
    affected = False
    for key, _order, kind in sorted(marks):
        if key > v:
            break
        if kind == "introduced":
            affected = True
        elif kind == "fixed":
            affected = False
        elif kind == "last_affected" and key < v:
            affected = False
    return affected


def in_nvd_bounds(version: str, match: dict[str, Any]) -> bool | None:
    """An NVD cpeMatch: versionStart/End Including/Excluding, or the version written into the CPE itself."""
    v = parse(version)
    if v is None:
        return None
    bounds = {k: match.get(k) for k in ("versionStartIncluding", "versionStartExcluding",
                                        "versionEndIncluding", "versionEndExcluding") if match.get(k)}
    if not bounds:
        parts = str(match.get("criteria", "")).split(":")
        exact = parts[5] if len(parts) > 5 else "*"
        if exact in ("*", "-", ""):
            return None  # every version of the product: the advisory text has to say which
        e = parse(exact)
        return None if e is None else v == e
    checks = []
    for k, raw in bounds.items():
        b = parse(raw)
        if b is None:
            return None
        checks.append({"versionStartIncluding": v >= b, "versionStartExcluding": v > b,
                       "versionEndIncluding": v <= b, "versionEndExcluding": v < b}[k])
    return all(checks)


# ----- manifest constraints ---------------------------------------------------------

_CONSTRAINT_VERSION = re.compile(r"v?(\d+(?:\.\d+)*(?:[-.]?[a-z]+\.?\d*)?)", re.I)


def minimum_version(constraint: str | None) -> tuple[str | None, bool]:
    """The lowest version a manifest constraint allows, and whether it is pinned to exactly that version.

    '^4.17.0' -> ('4.17.0', False); '==2.31.0' -> ('2.31.0', True); '1.2.*' -> ('1.2.0', False); '*' -> (None, False).
    The watch checks this lowest version: if it is affected, the manifest allows an affected install.
    """
    if constraint is None:
        return None, False
    c = str(constraint).strip()
    if not c or c in ("*", "latest", "x") or c.lower().startswith(("dev-", "git", "http", "file:", "link:", "workspace:")):
        return None, False
    best: str | None = None
    for alternative in re.split(r"\|\|?", c):
        alt = alternative.strip()
        lowered = re.sub(r"(\d+(?:\.\d+)*)\.[x*]", lambda m: m.group(1) + ".0", alt.lower())
        lower = None
        for part in re.split(r"[,\s]+", lowered):
            if not part or part.startswith(("<", "!=")):
                continue
            m = _CONSTRAINT_VERSION.search(part)
            if m:
                lower = m.group(1)
                break
        if lower is None:
            continue
        if best is None or (parse(lower) or ()) < (parse(best) or ()):
            best = lower
    wildcard = re.search(r"(?:^|\.)[x*](?:\.|$)", c, re.I)
    pinned = bool(best) and bool(_PINNED.fullmatch(c)) and not wildcard
    return best, pinned


_PINNED = re.compile(r"(?:==|=)?\s*v?\d+(?:\.\d+)*(?:[-.+]?[A-Za-z][0-9A-Za-z.\-]*)?")
