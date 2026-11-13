"""A product's stack: what it is built on, declared by a person or read from the repo's manifests."""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import asdict, dataclass, replace
from pathlib import PurePosixPath
from typing import Any

from .versions import minimum_version

# Ecosystem names follow OSV (https://ossf.github.io/osv-schema/#affectedpackage-field).
NPM, PACKAGIST, PYPI, GO = "npm", "Packagist", "PyPI", "Go"
PLATFORM = "platform"  # PHP, WordPress core, Node.js, Python, Go itself: checked through NVD by CPE
WORDPRESS_PLUGIN = "WordPress plugin"
ECOSYSTEMS = (NPM, PACKAGIST, PYPI, GO, "RubyGems", "crates.io", "Maven", "NuGet", PLATFORM, WORDPRESS_PLUGIN)

# NVD product ids for platforms, so a declared `php` or `wordpress` can be matched by CPE.
PLATFORM_CPES = {
    "php": "cpe:2.3:a:php:php",
    "wordpress": "cpe:2.3:a:wordpress:wordpress",
    "node": "cpe:2.3:a:nodejs:node.js",
    "python": "cpe:2.3:a:python:python",
    "go": "cpe:2.3:a:golang:go",
}

MANIFEST_NAMES = ("package.json", "package-lock.json", "composer.json", "composer.lock", "requirements.txt",
                  "requirements-dev.txt", "pyproject.toml", "go.mod")


@dataclass(frozen=True)
class StackItem:
    ecosystem: str
    name: str
    version: str | None = None  # the version the watch checks: exact, or the lowest the constraint allows
    constraint: str | None = None  # as written in the manifest
    pinned: bool = False  # version is exactly what's installed (a lockfile, go.mod, ==)
    source: str = "declared"  # declared | <repo>:<path>
    cpe: str | None = None  # cpe:2.3:part:vendor:product, for NVD
    dev: bool = False  # a development-only dependency

    @property
    def key(self) -> tuple[str, str]:
        return self.ecosystem, normalize_name(self.ecosystem, self.name)

    def label(self) -> str:
        v = self.version or "unknown version"
        how = "" if self.pinned or not self.constraint else f" (lowest allowed by {self.constraint})"
        return f"{self.name} {v}{how}"

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v not in (None, False, "")}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StackItem:
        eco, name = str(data.get("ecosystem") or "").strip(), str(data.get("name") or "").strip()
        if not eco or not name:
            raise ValueError("a stack item needs an ecosystem and a name")
        if eco not in ECOSYSTEMS:
            raise ValueError(f"unknown ecosystem '{eco}'. Known: {', '.join(ECOSYSTEMS)}")
        version = data.get("version")
        pinned = bool(data.get("pinned", version is not None and data.get("constraint") is None))
        cpe = data.get("cpe") or (PLATFORM_CPES.get(name.lower()) if eco == PLATFORM else None)
        if cpe and not re.fullmatch(r"cpe:2\.3:[aho]:[^:\s]+:[^:\s]+", cpe):
            raise ValueError(f"cpe should look like cpe:2.3:a:vendor:product, not '{cpe}'")
        return cls(ecosystem=eco, name=name, version=str(version) if version else None, constraint=data.get("constraint"),
                   pinned=pinned, source=str(data.get("source") or "declared"), cpe=cpe, dev=bool(data.get("dev")))


def normalize_name(ecosystem: str, name: str) -> str:
    n = name.strip()
    if ecosystem == PYPI:
        return re.sub(r"[-_.]+", "-", n).lower()
    if ecosystem in (NPM, PACKAGIST, PLATFORM, WORDPRESS_PLUGIN):
        return n.lower()
    return n


def _item(ecosystem: str, name: str, constraint: str | None, source: str, *, dev: bool = False) -> StackItem:
    version, pinned = minimum_version(constraint)
    return StackItem(ecosystem=ecosystem, name=name, version=version, constraint=constraint, pinned=pinned, source=source, dev=dev)


def _platform(name: str, constraint: str | None, source: str) -> StackItem:
    version, _ = minimum_version(constraint)
    return StackItem(ecosystem=PLATFORM, name=name, version=version, constraint=constraint, source=source,
                     cpe=PLATFORM_CPES.get(name))


# ----- one parser per manifest --------------------------------------------------------

def parse_package_json(text: str, source: str) -> list[StackItem]:
    data = json.loads(text)
    items = [_item(NPM, n, str(c), source) for n, c in (data.get("dependencies") or {}).items()]
    items += [_item(NPM, n, str(c), source, dev=True) for n, c in (data.get("devDependencies") or {}).items()]
    if (data.get("engines") or {}).get("node"):
        items.append(_platform("node", str(data["engines"]["node"]), source))
    return items


def parse_package_lock(text: str) -> dict[str, str]:
    """name -> installed version, for top-level packages (lockfile v2/v3, or v1's `dependencies`)."""
    data = json.loads(text)
    out: dict[str, str] = {}
    for path, info in (data.get("packages") or {}).items():
        if path.startswith("node_modules/") and "/node_modules/" not in path and info.get("version"):
            out[path.removeprefix("node_modules/").lower()] = str(info["version"])
    for name, info in (data.get("dependencies") or {}).items():
        if isinstance(info, dict) and info.get("version"):
            out.setdefault(name.lower(), str(info["version"]))
    return out


def parse_composer_json(text: str, source: str) -> list[StackItem]:
    data = json.loads(text)
    items: list[StackItem] = []
    for section, dev in (("require", False), ("require-dev", True)):
        for name, c in (data.get(section) or {}).items():
            if name == "php":
                items.append(_platform("php", str(c), source))
            elif "/" in name:  # skips ext-*, lib-*, composer-plugin-api
                items.append(_item(PACKAGIST, name, str(c), source, dev=dev))
    return items


def parse_composer_lock(text: str) -> dict[str, str]:
    data = json.loads(text)
    return {p["name"].lower(): str(p["version"]).lstrip("v") for section in ("packages", "packages-dev")
            for p in data.get(section) or [] if p.get("name") and p.get("version")}


_REQ = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(.*)$")


def _pep508(line: str, source: str, *, dev: bool = False) -> StackItem | None:
    line = line.split("#", 1)[0].split(";", 1)[0].strip()
    if not line or line.startswith(("-", "git+", "http:", "https:", "file:")) or " @ " in line:
        return None
    m = _REQ.match(line)
    if not m:
        return None
    constraint = m.group(2).strip().strip("()") or None
    return _item(PYPI, m.group(1), constraint, source, dev=dev)


def parse_requirements(text: str, source: str, *, dev: bool = False) -> list[StackItem]:
    return [i for i in (_pep508(line, source, dev=dev) for line in text.splitlines()) if i]


def parse_pyproject(text: str, source: str) -> list[StackItem]:
    data = tomllib.loads(text)
    items: list[StackItem] = []
    project = data.get("project") or {}
    items += [i for i in (_pep508(d, source) for d in project.get("dependencies") or []) if i]
    for group in (project.get("optional-dependencies") or {}).values():
        items += [i for i in (_pep508(d, source, dev=True) for d in group) if i]
    if project.get("requires-python"):
        items.append(_platform("python", str(project["requires-python"]), source))
    poetry = ((data.get("tool") or {}).get("poetry") or {})
    for section, dev in (("dependencies", False), ("dev-dependencies", True)):
        for name, spec in (poetry.get(section) or {}).items():
            constraint = spec.get("version") if isinstance(spec, dict) else spec
            if name == "python":
                items.append(_platform("python", str(constraint), source))
            elif isinstance(constraint, str):
                items.append(_item(PYPI, name, constraint, source, dev=dev))
    return items


def parse_go_mod(text: str, source: str) -> list[StackItem]:
    items: list[StackItem] = []
    in_block = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("require ("):
            in_block = True
            continue
        if in_block and line == ")":
            in_block = False
            continue
        if line.startswith("go ") and not in_block:
            items.append(_platform("go", line.split()[1], source))
            continue
        if line.startswith("require "):
            line = line.removeprefix("require ").strip()
        elif not in_block:
            continue
        parts = line.split("//", 1)[0].split()
        if len(parts) >= 2:
            items.append(StackItem(ecosystem=GO, name=parts[0], version=parts[1].lstrip("v"), constraint=None, pinned=True,
                                   source=source, dev="indirect" in line))
    return items


_HEADER = re.compile(r"^[\s*#@/]*(Plugin Name|Version|Requires at least|Requires PHP|Text Domain)\s*:\s*(.+?)\s*$", re.M | re.I)


def parse_wordpress_plugin(text: str, source: str, slug: str) -> list[StackItem]:
    """A plugin's main PHP file header: the plugin itself, and the WordPress and PHP versions it still supports."""
    head = {k.lower(): v for k, v in _HEADER.findall(text[:8192])}
    if "plugin name" not in head:
        return []
    items = [StackItem(ecosystem=WORDPRESS_PLUGIN, name=head.get("text domain") or slug, version=head.get("version"),
                       pinned=bool(head.get("version")), source=source)]
    if head.get("requires at least"):
        items.append(_platform("wordpress", f">={head['requires at least']}", source))
    if head.get("requires php"):
        items.append(_platform("php", f">={head['requires php']}", source))
    return items


def stack_from_files(files: dict[str, str], *, source: str = "") -> list[StackItem]:
    """Every dependency the manifests name. Lockfiles next to a manifest pin its direct dependencies' versions."""
    items: list[StackItem] = []
    locks: dict[str, dict[str, str]] = {}
    for path, text in files.items():
        name = PurePosixPath(path).name
        where = f"{source}:{path}" if source else path
        try:
            if name == "package.json":
                items += parse_package_json(text, where)
            elif name == "package-lock.json":
                locks[NPM] = {**locks.get(NPM, {}), **parse_package_lock(text)}
            elif name == "composer.json":
                items += parse_composer_json(text, where)
            elif name == "composer.lock":
                locks[PACKAGIST] = {**locks.get(PACKAGIST, {}), **parse_composer_lock(text)}
            elif name.startswith("requirements") and name.endswith(".txt"):
                items += parse_requirements(text, where, dev="dev" in name or "test" in name)
            elif name == "pyproject.toml":
                items += parse_pyproject(text, where)
            elif name == "go.mod":
                items += parse_go_mod(text, where)
            elif name.endswith(".php"):
                items += parse_wordpress_plugin(text, where, PurePosixPath(path).stem)
        except (ValueError, KeyError, TypeError, AttributeError) as e:  # json, toml and shape errors
            raise ManifestError(f"{where}: {e}") from e
    pinned = []
    for item in items:
        installed = locks.get(item.ecosystem, {}).get(item.name.lower())
        pinned.append(replace(item, version=installed, pinned=True) if installed else item)
    return merge([], pinned)


class ManifestError(ValueError):
    pass


def merge(declared: list[StackItem], found: list[StackItem]) -> list[StackItem]:
    """One item per package. A person's declaration wins over a manifest; a pinned version over a constraint."""
    out: dict[tuple[str, str], StackItem] = {}
    for item in [*found, *declared]:
        have = out.get(item.key)
        if have is None or item.source == "declared" or (item.pinned and not have.pinned and have.source != "declared"):
            out[item.key] = item
    return sorted(out.values(), key=lambda i: (i.ecosystem, i.key[1]))
